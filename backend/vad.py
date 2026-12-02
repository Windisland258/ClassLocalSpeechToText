"""Streaming voice activity detection.

Primary: Silero VAD (ONNX shipped inside faster-whisper, run with onnxruntime) — robust against page
turning, keyboard noise, chairs and projector fans. Fallback: adaptive energy detector.
Frame = 512 samples @ 16 kHz (32 ms).
"""

from __future__ import annotations

import logging
import math
from pathlib import Path

import numpy as np

logger = logging.getLogger("classscribe.vad")

FRAME = 512
CONTEXT = 64
SR = 16000


def _find_silero_model() -> Path | None:
    try:
        from faster_whisper.utils import get_assets_path

        assets = Path(get_assets_path())
        for name in ("silero_vad_v6.onnx", "silero_vad_v5.onnx", "silero_vad.onnx"):
            if (assets / name).exists():
                return assets / name
        found = sorted(assets.glob("silero*.onnx"))
        if found:
            return found[-1]
    except Exception:
        pass
    return None


class _SileroStream:
    def __init__(self, path: Path) -> None:
        import onnxruntime

        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.log_severity_level = 4
        self.session = onnxruntime.InferenceSession(str(path), providers=["CPUExecutionProvider"], sess_options=opts)
        names = {i.name for i in self.session.get_inputs()}
        self.style = "hc" if {"h", "c"} <= names else "state"
        self.reset()

    # Silero's recurrent state drifts during hour-long streams: after ~10 min the model reports only
    # ~35 % of clearly audible lecture speech as speech (measured on a real 100-min class), which cut
    # sentences into fragments and lost quiet phrases. Refreshing the state every few seconds of
    # non-speech keeps it as sensitive as at the start of a recording.
    REFRESH_FRAMES = 250  # 8 s
    FORCE_REFRESH_FRAMES = 625  # 20 s

    def reset(self) -> None:
        self.since_reset = 0
        self.h = np.zeros((1, 1, 128), dtype=np.float32)
        self.c = np.zeros((1, 1, 128), dtype=np.float32)
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.context = np.zeros(CONTEXT, dtype=np.float32)

    def __call__(self, frame: np.ndarray) -> float:
        x = np.concatenate([self.context, frame]).astype(np.float32)[None, :]
        self.context = frame[-CONTEXT:].copy()
        if self.style == "hc":
            out, self.h, self.c = self.session.run(None, {"input": x, "h": self.h, "c": self.c})
        else:
            out, self.state = self.session.run(None, {"input": x, "state": self.state, "sr": np.array(SR, dtype=np.int64)})
        p = float(np.asarray(out).reshape(-1)[0])
        self.since_reset += 1
        if (self.since_reset >= self.REFRESH_FRAMES and p < 0.15) or self.since_reset >= self.FORCE_REFRESH_FRAMES:
            context = self.context
            self.reset()
            self.context = context
        return p


class _EnergyStream:
    """Adaptive-noise-floor energy detector, output mapped to a pseudo-probability."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.floor_db = -60.0

    def __call__(self, frame: np.ndarray) -> float:
        rms = float(np.sqrt(np.mean(frame * frame)) + 1e-9)
        db = 20 * math.log10(rms)
        if db < self.floor_db:
            self.floor_db = 0.7 * self.floor_db + 0.3 * db
        else:
            self.floor_db += 0.02  # creep up slowly in continuous noise
        snr = db - self.floor_db
        return 1.0 / (1.0 + math.exp(-(snr - 9.0) / 2.0))


class StreamingVAD:
    def __init__(self, prefer_silero: bool = True) -> None:
        self.backend = "energy"
        self._impl = None
        if prefer_silero:
            path = _find_silero_model()
            if path is not None:
                try:
                    self._impl = _SileroStream(path)
                    self.backend = "silero"
                except Exception:
                    logger.exception("Silero VAD unavailable, using energy VAD")
        if self._impl is None:
            self._impl = _EnergyStream()
        self._residual = np.zeros(0, dtype=np.float32)

    def reset(self) -> None:
        self._impl.reset()
        self._residual = np.zeros(0, dtype=np.float32)

    def process(self, x16k: np.ndarray) -> list[float]:
        """Feed audio; returns one speech probability per completed 32 ms frame."""
        buf = np.concatenate([self._residual, x16k.astype(np.float32)])
        n = buf.size // FRAME
        probs = [self._impl(buf[i * FRAME:(i + 1) * FRAME]) for i in range(n)]
        self._residual = buf[n * FRAME:]
        return probs

