"""Crash / power-loss protection.

- WavAppender: appends 16-bit mono PCM and rewrites the RIFF header + fsyncs every ~2 s, so a WAV that was
  being written when the power failed is still playable (at most ~2 s lost). Broken headers are repaired.
- Journal: every confirmed sentence is appended (fsync) to data/recovery/<session>.jsonl in addition to SQLite.
  data/recovery/active.json marks a running recording; if it still exists at the next start, the app restores
  any sentences missing from the database and repairs the audio file.
"""

from __future__ import annotations

import json
import logging
import os
import struct
import time
from pathlib import Path
from typing import Any

from .config import AUDIO_DIR, RECOVERY_DIR, SAMPLE_RATE

logger = logging.getLogger("classscribe.recovery")

HEADER_SIZE = 44
ACTIVE_MARKER = RECOVERY_DIR / "active.json"


def _header(data_bytes: int, sr: int = SAMPLE_RATE) -> bytes:
    return b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVE" + b"fmt " + struct.pack(
        "<IHHIIHH", 16, 1, 1, sr, sr * 2, 2, 16
    ) + b"data" + struct.pack("<I", data_bytes)


def _find_data_chunk(f) -> tuple[int, int, int] | None:
    """Return (data_offset, declared_size, sample_rate) for a PCM16 mono WAV, else None."""
    f.seek(0)
    head = f.read(12)
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    sr = SAMPLE_RATE
    fmt_ok = False
    while True:
        hdr = f.read(8)
        if len(hdr) < 8:
            return None
        cid, size = hdr[:4], struct.unpack("<I", hdr[4:])[0]
        if cid == b"fmt ":
            fmt = f.read(size)
            audio_fmt, ch, sr, _, _, bits = struct.unpack("<HHIIHH", fmt[:16])
            fmt_ok = audio_fmt == 1 and ch == 1 and bits == 16
        elif cid == b"data":
            return (f.tell(), size, sr) if fmt_ok else None
        else:
            f.seek(size + (size & 1), 1)


def repair_wav(path: Path) -> bool:
    """Fix RIFF/data sizes from the real file length. Returns True if a fix was written."""
    if not path.exists() or path.stat().st_size < HEADER_SIZE:
        return False
    with open(path, "r+b") as f:
        found = _find_data_chunk(f)
        if not found:
            return False
        offset, declared, _ = found
        actual = path.stat().st_size - offset
        actual -= actual % 2
        if declared == actual:
            return False
        f.seek(4)
        f.write(struct.pack("<I", offset - 8 + actual))
        f.seek(offset - 4)
        f.write(struct.pack("<I", actual))
        f.flush()
        os.fsync(f.fileno())
    logger.info("Repaired WAV header of %s (%d bytes of audio)", path.name, actual)
    return True


class WavAppender:
    def __init__(self, path: Path, sync_interval: float = 2.0) -> None:
        self.path = path
        self.sync_interval = sync_interval
        self._last_sync = time.monotonic()
        compatible = False
        if path.exists() and path.stat().st_size >= HEADER_SIZE:
            repair_wav(path)
            with open(path, "rb") as f:
                found = _find_data_chunk(f)
            if found and found[2] == SAMPLE_RATE:
                compatible = True
                self._data_offset = found[0]
        if not compatible:
            if path.exists():
                path.replace(path.with_suffix(f".old{int(time.time())}.wav"))
            with open(path, "wb") as f:
                f.write(_header(0))
            self._data_offset = HEADER_SIZE
        self.f = open(path, "r+b")
        self.f.seek(0, os.SEEK_END)
        self.data_bytes = self.f.tell() - self._data_offset
        self.data_bytes -= self.data_bytes % 2

    @property
    def samples(self) -> int:
        return self.data_bytes // 2

    def write(self, pcm16: bytes) -> None:
        self.f.write(pcm16)
        self.data_bytes += len(pcm16)
        now = time.monotonic()
        if now - self._last_sync >= self.sync_interval:
            self.sync()
            self._last_sync = now

    def sync(self) -> None:
        try:
            pos = self.f.tell()
            self.f.seek(4)
            self.f.write(struct.pack("<I", self._data_offset - 8 + self.data_bytes))
            self.f.seek(self._data_offset - 4)
            self.f.write(struct.pack("<I", self.data_bytes))
            self.f.seek(pos)
            self.f.flush()
            os.fsync(self.f.fileno())
        except OSError:
            logger.exception("WAV sync failed")

    def close(self) -> None:
        if self.f.closed:
            return
        self.sync()
        self.f.close()


class Journal:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.path = RECOVERY_DIR / f"{session_id}.jsonl"
        ACTIVE_MARKER.write_text(json.dumps({"session_id": session_id, "started_at": time.time()}), encoding="utf-8")
        self.f = open(self.path, "a", encoding="utf-8")

    def append(self, segment: dict[str, Any]) -> None:
        try:
            self.f.write(json.dumps(segment, ensure_ascii=False) + "\n")
            self.f.flush()
            os.fsync(self.f.fileno())
        except OSError:
            logger.exception("journal write failed")

    def close(self, clean: bool = True) -> None:
        try:
            self.f.close()
        except OSError:
            pass
        if clean:
            for p in (self.path, ACTIVE_MARKER):
                try:
                    p.unlink()
                except OSError:
                    pass


def recover_on_startup() -> dict[str, Any] | None:
    """Called once at startup. Returns a summary if an interrupted recording was found."""
    from . import database as db

    if not ACTIVE_MARKER.exists():
        return None
    try:
        marker = json.loads(ACTIVE_MARKER.read_text(encoding="utf-8"))
        sid = marker["session_id"]
    except Exception:
        ACTIVE_MARKER.unlink(missing_ok=True)
        return None

    restored = 0
    journal = RECOVERY_DIR / f"{sid}.jsonl"
    sess = db.get_session(sid)
    if sess is not None and journal.exists():
        existing = {s["id"] for s in sess.get("segments", [])}
        # a sentence is journaled twice (instant text, then Whisper's polished text): keep the last version
        latest: dict[str, dict] = {}
        for line in journal.read_text(encoding="utf-8").splitlines():
            try:
                seg = json.loads(line)
            except json.JSONDecodeError:
                continue  # last line may be torn by the power cut
            if seg.get("id"):
                latest[seg["id"]] = seg
        for seg in latest.values():
            if seg.get("id") in existing:
                continue
            db.add_segment(
                session_id=sid,
                start_time=seg.get("start_time", 0.0),
                end_time=seg.get("end_time", 0.0),
                text=seg.get("text", ""),
                language=seg.get("language", "auto"),
                confidence=seg.get("confidence", 1.0),
                seg_id=seg.get("id"),
            )
            restored += 1

    wav = AUDIO_DIR / f"{sid}.wav"
    duration = 0.0
    if wav.exists():
        repair_wav(wav)
        duration = max(0.0, (wav.stat().st_size - HEADER_SIZE) / 2 / SAMPLE_RATE)
        if sess is not None:
            db.update_session(sid, audio_file=wav.name, duration=round(duration, 2))

    journal.unlink(missing_ok=True)
    ACTIVE_MARKER.unlink(missing_ok=True)
    if sess is None:
        return None
    logger.warning("Recovered interrupted session %s (%d sentences restored, %.0fs audio)", sid, restored, duration)
    return {"session_id": sid, "title": sess.get("title", ""), "restored": restored, "duration": round(duration, 1)}
