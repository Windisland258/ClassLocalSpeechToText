"""Recording storage: compress finished recordings, unpack them again when a note is continued.

A 16 kHz mono WAV is ~1.9 MB per minute (a 90-min lecture ≈ 173 MB, a semester tens of GB). After a
recording stops, the WAV is re-encoded with Opus at 32 kbit/s (≈ 22 MB per 90 min, transparent for
speech and for re-transcription) through PyAV, which faster-whisper already ships — no extra download.
FLAC (lossless, ≈ 1/2) is used if this PyAV build has no Opus encoder. The WAV is deleted only after the
compressed file was written completely and its duration matches.

Continuing a compressed note (record again into the same note) restores the WAV first, so the timeline,
the crash-safe WAV appender and the timestamps keep working exactly as before.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import wave
from pathlib import Path
from typing import Any

import numpy as np

from .config import AUDIO_DIR, SAMPLE_RATE
from .events import bus

logger = logging.getLogger("classscribe.audio_store")

OPUS_BITRATE = 32_000
COMPRESSED_EXTS = (".opus", ".flac")
_MEDIA_TYPES = {
    ".opus": "audio/ogg", ".ogg": "audio/ogg", ".flac": "audio/flac", ".wav": "audio/wav", ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4", ".aac": "audio/aac", ".mp4": "video/mp4", ".webm": "audio/webm", ".wma": "audio/x-ms-wma",
}
CHUNK = SAMPLE_RATE * 20  # samples per encode step (20 s)

_lock = threading.Lock()
_running: dict[str, threading.Event] = {}  # session id → cancel flag of a running compression
_threads: dict[str, threading.Thread] = {}


def media_type(path: Path) -> str | None:
    return _MEDIA_TYPES.get(path.suffix.lower())


def wav_path(session_id: str) -> Path:
    return AUDIO_DIR / f"{session_id}.wav"


def compressed_path(session_id: str) -> Path | None:
    for ext in COMPRESSED_EXTS:
        p = AUDIO_DIR / f"{session_id}{ext}"
        if p.exists() and p.stat().st_size > 0:
            return p
    return None


def _recording_now(session_id: str) -> bool:
    from .recovery import ACTIVE_MARKER

    try:
        return json.loads(ACTIVE_MARKER.read_text(encoding="utf-8")).get("session_id") == session_id
    except (OSError, ValueError):
        return False


def _below_normal_priority() -> None:
    if sys.platform == "win32":
        try:
            import ctypes

            k32 = ctypes.windll.kernel32
            k32.SetThreadPriority(k32.GetCurrentThread(), -1)  # THREAD_PRIORITY_BELOW_NORMAL
        except Exception:
            pass


def _encoder() -> tuple[str, str, str] | None:
    """(codec, container format, extension) available in this PyAV build."""
    try:
        import av
    except Exception:
        return None
    codecs = getattr(av, "codecs_available", set())
    if "libopus" in codecs:
        return "libopus", "ogg", ".opus"
    if "flac" in codecs:
        return "flac", "flac", ".flac"
    return None


def _encode(src: Path, dst: Path, codec: str, fmt: str, cancel: threading.Event) -> float:
    """Encode a PCM16 mono WAV. Returns the encoded duration in seconds (from the container)."""
    import av

    with wave.open(str(src), "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise ValueError("unexpected WAV format")
        rate = w.getframerate()
        out = av.open(str(dst), "w", format=fmt)
        try:
            stream = out.add_stream(codec, rate=rate)
            cc = stream.codec_context
            cc.layout = "mono"
            cc.format = "s16"
            if codec == "libopus":
                cc.bit_rate = OPUS_BITRATE
            pts = 0
            while True:
                if cancel.is_set():
                    raise InterruptedError("cancelled")
                raw = w.readframes(CHUNK)
                if not raw:
                    break
                arr = np.frombuffer(raw[: len(raw) - len(raw) % 2], dtype="<i2").reshape(1, -1)
                frame = av.AudioFrame.from_ndarray(arr, format="s16", layout="mono")
                frame.sample_rate = rate
                frame.pts = pts
                pts += arr.shape[1]
                for pkt in stream.encode(frame):
                    out.mux(pkt)
            for pkt in stream.encode(None):
                out.mux(pkt)
        finally:
            out.close()
    with av.open(str(dst)) as check:
        if check.duration:
            return check.duration / 1_000_000
        return _decoded_seconds(dst)


def decode_to_array(path: str | Path, rate: int = SAMPLE_RATE) -> np.ndarray:
    """Any audio/video file → mono float32 at ``rate`` with PyAV (no system ffmpeg needed).

    faster-whisper 1.2's own decode_audio() passes ``metadata_errors=`` to av.open(), which PyAV 19
    removed, so on a PC without ffmpeg every uploaded m4a/mp3/mp4 failed with a TypeError."""
    import av

    resampler = av.AudioResampler(format="flt", layout="mono", rate=rate)
    buf = bytearray()  # grows in place; the result is a view on it (one copy of the audio in memory)
    with av.open(str(path)) as c:
        if not c.streams.audio:
            raise ValueError("no audio stream")
        for frame in c.decode(audio=0):
            frame.pts = None
            for f in resampler.resample(frame):
                buf += f.to_ndarray().astype(np.float32, copy=False).tobytes()
        for f in resampler.resample(None):
            buf += f.to_ndarray().astype(np.float32, copy=False).tobytes()
    return np.frombuffer(buf, dtype=np.float32)


def _decoded_seconds(path: Path) -> float:
    import av

    n = 0
    rate = SAMPLE_RATE
    with av.open(str(path)) as c:
        for frame in c.decode(audio=0):
            n += frame.samples
            rate = frame.sample_rate or rate
    return n / rate


def compress_now(session_id: str, cancel: threading.Event | None = None) -> Path | None:
    """WAV → Opus/FLAC for one note. Returns the new file, or None if nothing was done."""
    from . import database as db

    cancel = cancel or threading.Event()
    src = wav_path(session_id)
    if not src.exists() or src.stat().st_size <= 44 or _recording_now(session_id):
        return None
    sess = db.get_session_meta(session_id)
    if sess is None or (sess.get("audio_file") or src.name) != src.name:
        return None  # a note made from an uploaded file keeps its source
    enc = _encoder()
    if enc is None:
        logger.info("No Opus/FLAC encoder in PyAV: keeping %s", src.name)
        return None
    codec, fmt, ext = enc
    dst = AUDIO_DIR / f"{session_id}{ext}"
    tmp = AUDIO_DIR / f"{session_id}{ext}.part"
    with wave.open(str(src), "rb") as w:
        wav_sec = w.getnframes() / w.getframerate()
    try:
        got = _encode(src, tmp, codec, fmt, cancel)
        if abs(got - wav_sec) > max(1.0, wav_sec * 0.002):
            raise ValueError(f"duration mismatch: wav {wav_sec:.2f}s vs {ext} {got:.2f}s")
        if cancel.is_set() or _recording_now(session_id):
            raise InterruptedError("cancelled")
        os.replace(tmp, dst)
    except InterruptedError:
        tmp.unlink(missing_ok=True)
        return None
    except Exception:
        tmp.unlink(missing_ok=True)
        logger.exception("Compressing %s failed; the WAV is kept", src.name)
        return None
    db.update_session(session_id, audio_file=dst.name)
    before = src.stat().st_size
    try:
        src.unlink()
    except OSError:  # still being played in the window (Windows keeps open files): removed at next start
        logger.info("%s is in use; it will be removed at the next start", src.name)
    after = dst.stat().st_size
    logger.info("Compressed %s → %s (%.1f MB → %.1f MB)", src.name, dst.name, before / 1e6, after / 1e6)
    bus.publish("audio_compressed", session_id=session_id, audio_file=dst.name,
                before_mb=round(before / 1e6, 1), after_mb=round(after / 1e6, 1))
    return dst


def compress_async(session_id: str) -> threading.Thread | None:
    with _lock:
        if session_id in _running:
            return _threads.get(session_id)
        cancel = threading.Event()
        _running[session_id] = cancel

    def run() -> None:
        _below_normal_priority()
        try:
            compress_now(session_id, cancel)
        finally:
            with _lock:
                _running.pop(session_id, None)
                _threads.pop(session_id, None)

    t = threading.Thread(target=run, name=f"compress-{session_id}", daemon=True)
    with _lock:
        _threads[session_id] = t
    t.start()
    return t


def cancel_and_wait(session_id: str, timeout: float = 30.0) -> None:
    """Recording into this note again: stop a compression of it that is still running."""
    with _lock:
        cancel = _running.get(session_id)
        t = _threads.get(session_id)
    if cancel is not None:
        cancel.set()
    if t is not None and t is not threading.current_thread():
        t.join(timeout)


def restore_wav(session_id: str) -> bool:
    """Decode the compressed recording back to the 16 kHz PCM16 WAV the recorder appends to."""
    import av

    src = compressed_path(session_id)
    dst = wav_path(session_id)
    if src is None or dst.exists():
        return False
    tmp = dst.with_suffix(".wav.part")
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    try:
        with av.open(str(src)) as c, wave.open(str(tmp), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            for frame in c.decode(audio=0):
                frame.pts = None
                for f in resampler.resample(frame):
                    w.writeframes(f.to_ndarray().astype("<i2").tobytes())
            for f in resampler.resample(None):
                w.writeframes(f.to_ndarray().astype("<i2").tobytes())
        os.replace(tmp, dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        logger.exception("Restoring %s failed", src.name)
        return False
    logger.info("Restored %s from %s to continue recording", dst.name, src.name)
    return True


def storage_summary() -> dict[str, Any]:
    from . import database as db

    out = {"wav_count": 0, "wav_mb": 0.0, "compressed_count": 0, "compressed_mb": 0.0, "compressible": 0}
    for p in AUDIO_DIR.iterdir():
        if not p.is_file():
            continue
        mb = p.stat().st_size / 1e6
        if p.suffix.lower() == ".wav" and "_source" not in p.stem:
            out["wav_count"] += 1
            out["wav_mb"] += mb
            sess = db.get_session_meta(p.stem)
            if sess and (sess.get("audio_file") or p.name) == p.name and not _recording_now(p.stem):
                out["compressible"] += 1
        elif p.suffix.lower() in COMPRESSED_EXTS:
            out["compressed_count"] += 1
            out["compressed_mb"] += mb
    out["wav_mb"] = round(out["wav_mb"], 1)
    out["compressed_mb"] = round(out["compressed_mb"], 1)
    out["encoder"] = (_encoder() or ("", "", ""))[2].lstrip(".")
    return out


def compress_all_async() -> int:
    """Compress the recordings of earlier notes (asked for by the user in Settings). Returns how many."""
    ids = [p.stem for p in sorted(AUDIO_DIR.glob("*.wav")) if "_source" not in p.stem and "." not in p.stem]

    def run() -> None:
        _below_normal_priority()
        for sid in ids:
            with _lock:
                if sid in _running:
                    continue
                cancel = threading.Event()
                _running[sid] = cancel
                _threads[sid] = threading.current_thread()
            try:
                compress_now(sid, cancel)
            finally:
                with _lock:
                    _running.pop(sid, None)
                    _threads.pop(sid, None)
        bus.publish("audio_storage", **storage_summary())

    threading.Thread(target=run, name="compress-all", daemon=True).start()
    return len(ids)


def startup_sweep() -> None:
    """Finish what an earlier run could not: remove WAVs already replaced by a compressed file
    (the file was open in the window), and half-written .part files."""
    from . import database as db

    for part in AUDIO_DIR.glob("*.part"):
        part.unlink(missing_ok=True)
    for p in AUDIO_DIR.glob("*.wav"):
        sid = p.stem
        if "_source" in sid or _recording_now(sid):
            continue
        sess = db.get_session_meta(sid)
        if sess and Path(sess.get("audio_file") or "").suffix.lower() in COMPRESSED_EXTS and compressed_path(sid):
            try:
                p.unlink()
                logger.info("Removed %s (replaced by %s)", p.name, sess["audio_file"])
            except OSError:
                pass
