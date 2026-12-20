"""Sentence assembly: turns pause-separated speech chunks into whole sentences.

Lecturers pause in the middle of sentences (「えーと」, writing on the board, looking at slides).
Cutting at every pause produced fragments such as 「と。」「えと、基本的に。」「の集会で位置する…」 and
the model, seeing only 1–2 s of audio, also guessed words worse. Instead, chunks are collected
until the sentence is really over, and the whole sentence audio is decoded again in one pass:

* the speaker finished the sentence (「…です。」「…ました。」) → commit right after the pause
* the text clearly continues (「…は」「…して、」「…けど」)  → wait up to ``hold_cont`` seconds
* otherwise                                                 → wait ``hold`` seconds
* never longer than ``max_sec`` of audio

Re-decoding 5–20 s of audio with SenseVoice takes 0.1–0.6 s on an ordinary laptop CPU, and on the
real class recording it recovered words that 1-s fragments lost (「平和共ぞごけ語元し」 →
「平和共存原則」).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import numpy as np

from .config import SAMPLE_RATE
from .textclean import sentence_state


class AudioRing:
    """The last ``seconds`` of processed audio, addressable by absolute sample index."""

    def __init__(self, seconds: float = 60.0) -> None:
        self.size = int(seconds * SAMPLE_RATE)
        self.buf = np.zeros(self.size, dtype=np.float32)
        self.end = 0  # absolute index one past the newest sample

    def reset(self, abs_start: int) -> None:
        self.buf[:] = 0
        self.end = abs_start

    def append(self, x: np.ndarray) -> None:
        n = x.size
        if n == 0:
            return
        if n >= self.size:  # e.g. silence inserted after the PC woke from sleep
            tail = x[-self.size:]
            self.end += n
            i = self.end % self.size  # slot of the oldest sample still kept
            self.buf[i:] = tail[: self.size - i]
            self.buf[:i] = tail[self.size - i:]
            return
        i = self.end % self.size
        first = min(n, self.size - i)
        self.buf[i:i + first] = x[:first]
        if first < n:
            self.buf[:n - first] = x[first:]
        self.end += n

    def get(self, a: int, b: int) -> np.ndarray | None:
        if a < self.end - self.size or b > self.end or b <= a:
            return None
        i, n = a % self.size, b - a
        if i + n <= self.size:
            return self.buf[i:i + n].copy()
        return np.concatenate([self.buf[i:], self.buf[:n - (self.size - i)]])


class ArraySource:
    """Whole-file audio with the same ``get`` interface as AudioRing (file transcription)."""

    def __init__(self, audio: np.ndarray) -> None:
        self.audio = audio

    def get(self, a: int, b: int) -> np.ndarray | None:
        if a < 0 or b > self.audio.size or b <= a:
            return None
        return self.audio[a:b]


@dataclass
class Chunk:
    audio: np.ndarray
    start_sample: int
    end_sample: int
    speech_ratio: float


@dataclass
class Sentence:
    chunks: list[Chunk] = field(default_factory=list)
    text: str = ""
    language: str = ""
    confidence: float = 0.6
    audio: np.ndarray | None = None

    @property
    def start_sample(self) -> int:
        return self.chunks[0].start_sample

    @property
    def end_sample(self) -> int:
        return self.chunks[-1].end_sample

    @property
    def duration(self) -> float:
        return (self.end_sample - self.start_sample) / SAMPLE_RATE

    @property
    def speech_ratio(self) -> float:
        tot = sum(c.end_sample - c.start_sample for c in self.chunks)
        return sum(c.speech_ratio * (c.end_sample - c.start_sample) for c in self.chunks) / max(1, tot)


# decode(audio, speech_ratio) -> (text, language, confidence) or None
DecodeFn = Callable[[np.ndarray, float], "tuple[str, str, float] | None"]


class SentenceAssembler:
    MAX_INNER_GAP = 0.6  # longer pauses inside a sentence are shortened to this in the decoded audio

    def __init__(
        self,
        decode: DecodeFn,
        ring: AudioRing | None = None,
        max_sec: float = 20.0,
        hard_max_sec: float = 30.0,
        hold: float = 1.1,
        hold_cont: float = 3.0,
        language_hint: Callable[[], str] | None = None,
    ) -> None:
        self.decode = decode
        self.ring = ring
        self.max_sec = max_sec
        self.hard_max_sec = max(hard_max_sec, max_sec)
        self.hold = hold
        self.hold_cont = hold_cont
        self.language_hint = language_hint or (lambda: "ja")
        self.cur: Sentence | None = None
        self.state = "short"

    # ------------------------------------------------------------------ public
    @property
    def pending_text(self) -> str:
        return self.cur.text if self.cur else ""

    @property
    def pending_start(self) -> int | None:
        return self.cur.start_sample if self.cur else None

    def add(self, chunk: Chunk) -> list[Sentence]:
        out: list[Sentence] = []
        if self.cur is not None:
            gap = (chunk.start_sample - self.cur.end_sample) / SAMPLE_RATE
            total = (chunk.end_sample - self.cur.start_sample) / SAMPLE_RATE
            # a chunk that follows without any pause was split by the segmenter in running speech:
            # cutting the sentence there would cut a word in half, so allow some overflow
            too_long = total > (self.hard_max_sec if gap < 0.15 else self.max_sec)
            if too_long or gap >= self.wait_time():
                out += self._commit()
        if self.cur is None:
            self.cur = Sentence()
        self.cur.chunks.append(chunk)
        self._redecode()
        if (
            self.state == "end"
            or self.cur.duration >= self.hard_max_sec
            or (self.cur.duration >= self.max_sec and self.state != "cont")
        ):
            out += self._commit()
        return out

    def tick(self, now_sample: int, in_speech: bool) -> list[Sentence]:
        """Called regularly while recording: commits a sentence once the pause is long enough."""
        if self.cur is None or in_speech:
            return []
        wait = self.wait_time()
        if self.cur.duration >= self.max_sec:
            wait = min(wait, 0.3)  # long enough already: end it at the first real pause
        if (now_sample - self.cur.end_sample) / SAMPLE_RATE >= wait:
            return self._commit()
        return []

    def flush(self) -> list[Sentence]:
        return self._commit() if self.cur is not None else []

    def wait_time(self) -> float:
        if self.state == "end":
            return 0.0
        if self.state in ("cont", "short"):
            return self.hold_cont
        return self.hold

    # ------------------------------------------------------------------ internals
    def _audio(self) -> np.ndarray:
        s = self.cur
        assert s is not None
        pieces: list[np.ndarray] = []
        max_gap = int(self.MAX_INNER_GAP * SAMPLE_RATE)
        prev_end = None
        for c in s.chunks:
            if prev_end is None:
                pieces.append(c.audio)
            else:
                gap = c.start_sample - prev_end
                if gap >= 0:
                    real = self.ring.get(prev_end, prev_end + min(gap, max_gap)) if (self.ring and gap > 0) else None
                    if real is None and gap > 0:
                        real = np.zeros(min(gap, max_gap), dtype=np.float32)
                    if real is not None:
                        pieces.append(real)
                    pieces.append(c.audio)
                else:
                    pieces.append(c.audio[-gap:])  # chunks overlap (pre-roll): skip the duplicated part
            prev_end = c.end_sample
        return np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)

    def _redecode(self) -> None:
        s = self.cur
        assert s is not None
        s.audio = self._audio()
        res = None
        try:
            res = self.decode(s.audio, s.speech_ratio)
        except Exception:
            res = None
        if res is None:
            s.text, s.language = "", s.language or self.language_hint()
        else:
            s.text, s.language, s.confidence = res
        self.state = sentence_state(s.text, s.language)

    def _commit(self) -> list[Sentence]:
        s, self.cur, self.state = self.cur, None, "short"
        if s is None or not s.text.strip():
            return []
        return [s]
