"""Streaming DSP (numpy only, no scipy): resampling to 16 kHz, high-pass, light noise reduction, AGC, level meter."""

from __future__ import annotations

import math

import numpy as np

TARGET_SR = 16000


def _lowpass_taps(cutoff_norm: float, numtaps: int) -> np.ndarray:
    """Windowed-sinc low-pass. cutoff_norm is relative to Nyquist (0..1)."""
    n = np.arange(numtaps) - (numtaps - 1) / 2.0
    h = cutoff_norm * np.sinc(cutoff_norm * n)
    h *= np.blackman(numtaps)
    h /= np.sum(h)
    return h.astype(np.float32)


class StreamResampler:
    """Anti-aliased, phase-continuous resampler for arbitrary in_rate → out_rate (block streaming)."""

    def __init__(self, in_rate: int, out_rate: int = TARGET_SR) -> None:
        self.in_rate = int(in_rate)
        self.out_rate = int(out_rate)
        self.passthrough = self.in_rate == self.out_rate
        self.step = self.in_rate / self.out_rate  # input samples per output sample
        if not self.passthrough and self.in_rate > self.out_rate:
            ratio = self.in_rate / self.out_rate
            numtaps = int(min(255, max(31, 24 * ratio))) | 1
            self.taps = _lowpass_taps(0.92 / ratio, numtaps)
        else:
            self.taps = np.array([1.0], dtype=np.float32)
        self._hist = np.zeros(len(self.taps) - 1, dtype=np.float32)
        self._pos = 0.0  # fractional read position into the (prev_last + filtered) buffer
        self._prev_last = np.zeros(1, dtype=np.float32)

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float32)
        if self.passthrough or x.size == 0:
            return x
        if len(self.taps) > 1:
            buf = np.concatenate([self._hist, x])
            y = np.convolve(buf, self.taps, mode="valid").astype(np.float32)
            self._hist = buf[-(len(self.taps) - 1):]
        else:
            y = x
        z = np.concatenate([self._prev_last, y])  # z[0] = last filtered sample of previous block
        # Read positions are relative to z[1] == first new sample, stored as offset from z[0]
        limit = len(z) - 1
        if self._pos > limit:
            self._pos -= len(y)
            self._prev_last = z[-1:].copy()
            return np.zeros(0, dtype=np.float32)
        count = int(math.floor((limit - self._pos) / self.step)) + 1
        idx = self._pos + np.arange(count) * self.step
        i0 = np.floor(idx).astype(np.int64)
        frac = (idx - i0).astype(np.float32)
        i1 = np.minimum(i0 + 1, limit)
        out = z[i0] * (1.0 - frac) + z[i1] * frac
        self._pos = idx[-1] + self.step - len(y)
        self._prev_last = z[-1:].copy()
        return out.astype(np.float32)


def to_mono(block: np.ndarray) -> np.ndarray:
    block = np.asarray(block, dtype=np.float32)
    if block.ndim == 2:
        if block.shape[1] == 1:
            return block[:, 0]
        return block.mean(axis=1)
    return block


class HighPass:
    """FIR high-pass (~80 Hz) to remove desk thumps, projector hum and HVAC rumble."""

    def __init__(self, cutoff_hz: float = 80.0, sr: int = TARGET_SR, numtaps: int = 401) -> None:
        lp = _lowpass_taps(cutoff_hz / (sr / 2), numtaps)
        hp = -lp
        hp[(numtaps - 1) // 2] += 1.0
        self.taps = hp.astype(np.float32)
        self._hist = np.zeros(numtaps - 1, dtype=np.float32)

    def process(self, x: np.ndarray) -> np.ndarray:
        if x.size == 0:
            return x
        buf = np.concatenate([self._hist, x])
        y = np.convolve(buf, self.taps, mode="valid").astype(np.float32)
        self._hist = buf[-(len(self.taps) - 1):]
        return y


class SpectralDenoiser:
    """Mild streaming spectral gate (STFT 512/256, sqrt-Hann, perfect reconstruction).

    Noise PSD = minimum statistics over a sliding ~1.5 s window (catches the gaps between syllables),
    so speech that starts immediately is not mistaken for noise. Deliberately gentle: aggressive
    denoising hurts Whisper more than the noise does. Adds 16 ms latency.
    """

    WINDOW = 48  # frames (~1.5 s at 16 ms hop)
    BIAS = 1.6  # minimum underestimates the mean noise power

    def __init__(self, n_fft: int = 512, strength: float = 1.0, floor: float = 0.3) -> None:
        self.n = n_fft
        self.hop = n_fft // 2
        self.win = np.sqrt(np.hanning(n_fft + 1)[:-1]).astype(np.float32)
        self.strength = strength
        self.floor = floor
        self._in = np.zeros(0, dtype=np.float32)
        self._ola = np.zeros(n_fft, dtype=np.float32)
        self._smooth: np.ndarray | None = None
        self._hist: list[np.ndarray] = []
        self._gain_prev: np.ndarray | None = None

    def process(self, x: np.ndarray) -> np.ndarray:
        self._in = np.concatenate([self._in, x.astype(np.float32)])
        out_chunks: list[np.ndarray] = []
        while self._in.size >= self.n:
            frame = self._in[: self.n] * self.win
            self._in = self._in[self.hop:]
            spec = np.fft.rfft(frame)
            power = (spec.real**2 + spec.imag**2).astype(np.float32) + 1e-10
            self._smooth = power if self._smooth is None else 0.7 * self._smooth + 0.3 * power
            self._hist.append(self._smooth)
            if len(self._hist) > self.WINDOW:
                self._hist.pop(0)
            if len(self._hist) < 16:
                gain = np.ones_like(power)
            else:
                noise = np.min(np.stack(self._hist), axis=0) * self.BIAS
                gain = np.clip(1.0 - self.strength * noise / power, self.floor, 1.0)
                if self._gain_prev is not None:
                    gain = np.maximum(gain, 0.6 * self._gain_prev)  # fast attack, smooth release (less musical noise)
            self._gain_prev = gain
            frame_out = np.fft.irfft(spec * gain, n=self.n).astype(np.float32) * self.win
            self._ola += frame_out
            out_chunks.append(self._ola[: self.hop].copy())
            self._ola = np.concatenate([self._ola[self.hop:], np.zeros(self.hop, dtype=np.float32)])
        if not out_chunks:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(out_chunks)


class AutoGain:
    """Slow AGC towards ~-24 dBFS speech level with a soft limiter. Only adapts on loud-enough blocks."""

    def __init__(self, target_rms: float = 0.063, max_gain_db: float = 24.0) -> None:
        self.target = target_rms
        self.max_gain = 10 ** (max_gain_db / 20)
        self.gain = 1.0

    def process(self, x: np.ndarray, manual_gain: float, auto: bool) -> np.ndarray:
        if x.size == 0:
            return x
        y = x * manual_gain
        if auto:
            rms = float(np.sqrt(np.mean(y * y)) + 1e-9)
            peak_in = float(np.max(np.abs(y)) + 1e-9)
            if rms > 0.002:  # ignore silence so we never pump noise up
                desired = min(self.max_gain, max(0.25, self.target / rms), 0.7 / peak_in)
                rate = 0.25 if desired < self.gain else 0.04  # fast attack, slow release
                self.gain += (desired - self.gain) * rate
            y = y * self.gain
        peak = float(np.max(np.abs(y))) if y.size else 0.0
        if peak > 0.89:
            y = np.tanh(y)
        return y.astype(np.float32)


class Preprocessor:
    """Per-source processing chain producing clean 16 kHz mono float32."""

    def __init__(self, in_rate: int, source: str, gain_db: float, auto_gain: bool, noise_reduction: bool) -> None:
        self.resampler = StreamResampler(in_rate, TARGET_SR)
        self.source = source
        self.highpass = HighPass() if source == "mic" else None
        self.denoiser = SpectralDenoiser() if (source == "mic" and noise_reduction) else None
        self.agc = AutoGain()
        self.update(gain_db, auto_gain)

    def update(self, gain_db: float, auto_gain: bool) -> None:
        self.manual_gain = 10 ** (float(gain_db) / 20)
        # Loopback is already a clean digital signal: AGC only lifts very quiet video audio.
        self.auto_gain = bool(auto_gain)

    def process(self, block: np.ndarray) -> np.ndarray:
        x = self.resampler.process(to_mono(block))
        if self.highpass is not None:
            x = self.highpass.process(x)
        if self.denoiser is not None:
            x = self.denoiser.process(x)
        return self.agc.process(x, self.manual_gain, self.auto_gain)


def level_dbfs(x: np.ndarray) -> tuple[float, float]:
    """(rms dBFS, peak dBFS), clamped to -90."""
    if x.size == 0:
        return -90.0, -90.0
    rms = float(np.sqrt(np.mean(x * x)))
    peak = float(np.max(np.abs(x)))
    return max(-90.0, 20 * math.log10(rms + 1e-9)), max(-90.0, 20 * math.log10(peak + 1e-9))
