"""Background recording pipeline — completely decoupled from any window, browser tab or focus state.

    capture thread (PortAudio/WASAPI callback)  ──► in_q ──► pipeline thread ──► asr thread
                                                             │ resample/denoise/AGC      │ faster-whisper
                                                             │ crash-safe WAV            │ SQLite + journal
                                                             │ Silero VAD segmentation   │ events → UI/overlay
                                                             └ level meter events        └ draft previews

While recording, the process is kept awake (SetThreadExecutionState), opted out of Windows EcoQoS
throttling and raised to ABOVE_NORMAL priority, so switching to PPT/PDF/games or minimising the window
does not slow down or stop transcription.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np

from . import audio_store
from . import database as db
from . import power
from .audio_capture import CaptureError, _com_init, default_device_name, open_capture
from .config import AUDIO_DIR, SAMPLE_RATE
from .dsp import Preprocessor, level_dbfs
from .events import bus
from .glossary import clean_topic, glossary
from .recovery import Journal, WavAppender
from .sentences import AudioRing, Chunk, Sentence, SentenceAssembler
from .settings import settings
from .textclean import worth_saving
from .transcriber import DecodeOptions, LanguageTracker, Result, engine, polish_is_plausible
from .vad import FRAME, StreamingVAD

logger = logging.getLogger("classscribe.recorder")

FRAME_SEC = FRAME / SAMPLE_RATE  # 32 ms
CHUNK_MAX_SEC = 10.0  # the segmenter's longest chunk; whole sentences are assembled from chunks
CHUNK_PAUSE_SEC = 0.4  # a pause this long ends a chunk (the sentence may still continue)
WHISPER_PAUSE_SEC, WHISPER_MAX_SEC = 0.8, 15.0  # fallback when SenseVoice is unavailable
DEVICE_CHECK_SEC = 2.0  # how often the device watchdog looks at the capture stream
MIC_STALL_SEC = 4.0  # a working WASAPI microphone delivers blocks even in silence; none for this long = lost


@dataclass
class Utterance:
    audio: np.ndarray
    start_sample: int  # absolute, relative to the session audio start
    end_sample: int
    speech_ratio: float


class Segmenter:
    """Silero-VAD driven sentence segmentation with pre-roll, end padding and smart long-speech splitting."""

    # A laptop microphone at the back of a classroom rarely gives Silero more than 0.4–0.6 for the
    # lecturer's voice; 0.5 lost quiet phrases. Noise-only frames stay below 0.05 (measured).
    TH_ON = 0.4
    TH_OFF = 0.25
    PREROLL_FRAMES = 10  # 320 ms, keeps soft initial consonants
    PAD_FRAMES = 6  # 190 ms after the last speech frame
    MIN_SPEECH_SEC = 0.25

    def __init__(self, pause_sec: float, max_sec: float, vad: StreamingVAD) -> None:
        self.pause_sec = pause_sec
        self.max_sec = max_sec
        self.vad = vad
        self.pending = np.zeros(0, dtype=np.float32)
        self.abs_frame = 0  # index of the next frame to be processed
        self.preroll: deque[np.ndarray] = deque(maxlen=self.PREROLL_FRAMES)
        self.in_speech = False
        self.frames: list[np.ndarray] = []
        self.probs: list[float] = []
        self.utt_start_frame = 0
        self.silence_run = 0
        self.last_prob = 0.0

    def set_base(self, abs_sample: int) -> None:
        self.abs_frame = abs_sample // FRAME

    def feed(self, x: np.ndarray) -> list[Utterance]:
        out: list[Utterance] = []
        self.pending = np.concatenate([self.pending, x])
        n = self.pending.size // FRAME
        for i in range(n):
            frame = self.pending[i * FRAME:(i + 1) * FRAME]
            p = self.vad.process(frame)[0]
            self.last_prob = p
            u = self._step(frame, p)
            if u is not None:
                out.append(u)
            self.abs_frame += 1
        self.pending = self.pending[n * FRAME:]
        return out

    def _step(self, frame: np.ndarray, p: float) -> Utterance | None:
        if not self.in_speech:
            if p >= self.TH_ON:
                self.in_speech = True
                self.frames = list(self.preroll) + [frame]
                self.probs = [0.0] * len(self.preroll) + [p]
                self.utt_start_frame = self.abs_frame - len(self.preroll)
                self.silence_run = 0
                self.preroll.clear()
            else:
                self.preroll.append(frame)
            return None

        self.frames.append(frame)
        self.probs.append(p)
        self.silence_run = 0 if p >= self.TH_OFF else self.silence_run + 1
        dur = len(self.frames) * FRAME_SEC
        # As a sentence grows long, accept shorter pauses as boundaries (lecturers rarely stop fully)
        if dur < self.max_sec * 0.55:
            need = self.pause_sec
        else:
            need = max(0.2, self.pause_sec * 0.45)
        if self.silence_run * FRAME_SEC >= need:
            return self._emit(len(self.frames) - self.silence_run + self.PAD_FRAMES, keep_rest=False)
        if dur >= self.max_sec:
            return self._split_long()
        return None

    def _emit(self, end_idx: int, keep_rest: bool) -> Utterance | None:
        end_idx = max(1, min(end_idx, len(self.frames)))
        frames, probs = self.frames[:end_idx], self.probs[:end_idx]
        start_frame = self.utt_start_frame
        if keep_rest:
            self.frames = self.frames[end_idx:]
            self.probs = self.probs[end_idx:]
            self.utt_start_frame += end_idx
            self.silence_run = 0
        else:
            tail = self.frames[end_idx:]
            self.in_speech = False
            self.frames, self.probs = [], []
            self.preroll.clear()
            for f in tail[-self.PREROLL_FRAMES:]:
                self.preroll.append(f)
        speech_frames = sum(1 for q in probs if q >= self.TH_ON)
        if speech_frames * FRAME_SEC < self.MIN_SPEECH_SEC:
            return None
        audio = np.concatenate(frames)
        return Utterance(
            audio=audio,
            start_sample=start_frame * FRAME,
            end_sample=(start_frame + len(frames)) * FRAME,
            speech_ratio=speech_frames / max(1, len(frames)),
        )

    def _split_long(self) -> Utterance | None:
        """Cut at the least speech-like point of the last ~3 s; the remainder continues as the next sentence."""
        n = len(self.probs)
        lo = max(1, n - int(3.0 / FRAME_SEC))
        window = np.asarray(self.probs[lo:n - 2]) if n - 2 > lo else np.asarray([0.0])
        cut = lo + int(np.argmin(window)) + 1 if window.size > 1 else n - 1
        return self._emit(cut, keep_rest=True)

    def flush(self) -> Utterance | None:
        if not self.in_speech or not self.frames:
            return None
        return self._emit(len(self.frames) - max(0, self.silence_run - self.PAD_FRAMES), keep_rest=False)

    def current_audio(self, min_sec: float = 0.8) -> tuple[np.ndarray, int] | None:
        if not self.in_speech or len(self.frames) * FRAME_SEC < min_sec:
            return None
        return np.concatenate(self.frames), self.utt_start_frame * FRAME


class Recorder:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.state = "idle"  # idle | recording | paused | stopping
        self.session_id: str | None = None
        self.source = settings.get("source")
        self.device_id = ""
        self.device_label = ""
        self.backend = ""
        self.error = ""
        self._capture = None
        self._in_q: queue.Queue = queue.Queue()
        self._asr_q: queue.Queue = queue.Queue()
        self._draft_q: queue.Queue = queue.Queue()
        self._pipeline_thread: threading.Thread | None = None
        self._asr_thread: threading.Thread | None = None
        self._draft_thread: threading.Thread | None = None
        self._watch_thread: threading.Thread | None = None
        self._running = threading.Event()
        self._default_at_open = ""  # OS default device name when the stream was opened ("" = not following)
        self.reconnecting = False
        self._preview_req: tuple[np.ndarray, int] | None = None
        self._preview_lock = threading.Lock()
        self._pre: Preprocessor | None = None
        self._wav: WavAppender | None = None
        self._journal: Journal | None = None
        self._segmenter: Segmenter | None = None
        self._ring = AudioRing(60.0)
        self._assembler: SentenceAssembler | None = None
        self._tracker = LanguageTracker()
        self._previous: dict[str, str] = {}
        self._last_utt_end = 0
        self._base_samples = 0
        self._capture_rate = 48000
        self._reset_clock()
        self._last_status_pub = 0.0
        self._last_preview_snap = 0.0
        self._flush_req = threading.Event()
        settings.on_change(self._on_settings)

    # ------------------------------------------------------------------ public API
    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "session_id": self.session_id,
            "source": self.source,
            "device_id": self.device_id,
            "device_label": self.device_label,
            "backend": self.backend,
            "elapsed": round(self.elapsed_sec(), 2),
            "pending": self._asr_q.qsize(),
            "error": self.error,
            "reconnecting": self.reconnecting,
        }

    def elapsed_sec(self) -> float:
        if self._wav is not None:
            return self._wav.samples / SAMPLE_RATE
        return self._base_samples / SAMPLE_RATE

    def start(self, session_id: str, source: str | None = None, device_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self.state in ("recording", "paused"):
                if session_id == self.session_id:
                    return self.status()
                raise RuntimeError("already_recording")
            if self.state == "stopping":
                raise RuntimeError("busy_stopping")
            if engine.file_job_running:
                raise RuntimeError("file_job_running")
            sess = db.get_session_meta(session_id)
            if not sess:
                raise RuntimeError("session_not_found")
            self.source = source or settings.get("source")
            self.device_id = device_id if device_id is not None else settings.get("mic_device" if self.source == "mic" else "loopback_device")
            if not engine.is_ready() and engine.status in ("idle", "error"):
                engine.reload_async(settings.get("compute_mode"), settings.get("model"))

            self.session_id = session_id
            self._tracker = LanguageTracker()
            mode = sess.get("language_mode") or settings.get("language_mode")
            if mode in ("ja", "zh", "en"):
                self._tracker.weights = {k: (0.8 if k == mode else 0.1) for k in self._tracker.weights}
            self._previous = {}
            wav_path = AUDIO_DIR / f"{session_id}.wav"
            audio_store.cancel_and_wait(session_id)  # a compression of this note may still be running
            if not wav_path.exists() and audio_store.compressed_path(session_id) is not None:
                # continuing a note whose recording was compressed: unpack it so the timeline continues
                bus.publish("toast", level="info", key="toast.restoring_audio")
                if not audio_store.restore_wav(session_id):
                    # never start a fresh WAV at 0:00 here: compressing it later would replace the old recording
                    self.session_id = None
                    raise RuntimeError("audio_restore_failed")
            self._wav = WavAppender(wav_path)
            self._base_samples = self._wav.samples
            self._last_utt_end = self._base_samples
            db.update_session(session_id, audio_file=wav_path.name)
            self._journal = Journal(session_id)
            self._segmenter = Segmenter(CHUNK_PAUSE_SEC, CHUNK_MAX_SEC, StreamingVAD())
            self._segmenter.set_base(self._base_samples)
            self._ring.reset(self._base_samples)
            self._assembler = None
            self.error = ""
            try:
                self._open_capture()
            except Exception:
                self._wav.close()
                self._journal.close(clean=True)
                self._wav = self._journal = None
                self.session_id = None
                raise
            self._running.set()
            self.state = "recording"
            self._pipeline_thread = threading.Thread(target=self._pipeline_loop, name="rec-pipeline", daemon=True)
            self._asr_thread = threading.Thread(target=self._asr_loop, name="rec-asr", daemon=True)
            self._draft_thread = threading.Thread(target=self._draft_loop, name="rec-draft", daemon=True)
            self._watch_thread = threading.Thread(target=self._watch_loop, name="rec-devwatch", daemon=True)
            self._pipeline_thread.start()
            self._asr_thread.start()
            self._draft_thread.start()
            self._watch_thread.start()
            power.keep_awake(True)
            power.set_high_priority(True)
            settings.update(source=self.source)
            self._publish_state()
            logger.info("Recording started: session=%s source=%s device=%s via %s", session_id, self.source, self.device_label, self.backend)
            return self.status()

    def pause(self) -> dict[str, Any]:
        with self._lock:
            if self.state != "recording":
                return self.status()
            self._close_capture()
            self._flush_req.set()
            self.state = "paused"
            self._publish_state()
            return self.status()

    def resume(self) -> dict[str, Any]:
        with self._lock:
            if self.state != "paused":
                return self.status()
            self._open_capture()
            self.state = "recording"
            self._publish_state()
            return self.status()

    def switch_source(self, source: str, device_id: str | None = None) -> dict[str, Any]:
        if source not in ("mic", "loopback"):
            raise ValueError("bad_source")
        with self._lock:
            if device_id is None:
                device_id = settings.get("mic_device" if source == "mic" else "loopback_device")
            if self.state == "idle":
                self.source, self.device_id = source, device_id
                settings.update(source=source)
                self._publish_state()
                return self.status()
            was_recording = self.state == "recording"
            if was_recording:
                self._close_capture()
                self._flush_req.set()
            old = (self.source, self.device_id)
            self.source, self.device_id = source, device_id
            settings.update(source=source)
            if was_recording:
                try:
                    self._open_capture()
                except Exception:
                    self.source, self.device_id = old
                    self._open_capture()
                    self._publish_state()
                    raise
            self._publish_state()
            return self.status()

    def flush(self) -> None:
        self._flush_req.set()

    def stop(self, wait: bool = False) -> dict[str, Any]:
        with self._lock:
            if self.state not in ("recording", "paused"):
                return self.status()
            self.state = "stopping"
            self._close_capture()
            self._publish_state()
        t = threading.Thread(target=self._finish, name="rec-finish", daemon=True)
        t.start()
        if wait:
            t.join(timeout=180)
        return self.status()

    # ------------------------------------------------------------------ internals
    def _reset_clock(self) -> None:
        self._t_resume = time.monotonic()
        self._produced_since_resume = 0
        self._last_data_t = time.monotonic()
        self._last_cb_t = time.monotonic()  # last block from the audio driver (capture thread)

    def _open_capture(self, quiet: bool = False) -> None:
        try:
            cap = open_capture(self.source, self.device_id)
        except CaptureError as exc:
            self.error = str(exc)
            if not quiet:
                bus.publish("toast", level="error", key="toast.capture_failed", error=str(exc)[:200])
            raise
        # follow the OS default device only when the user did not pick a specific one
        self._default_at_open = default_device_name(self.source) if not self.device_id else ""
        self._capture_rate = int(cap.rate)
        self._pre = Preprocessor(
            cap.rate,
            self.source,
            settings.get("gain_db"),
            settings.get("auto_gain"),
            settings.get("noise_reduction"),
        )
        # drop stale blocks from a previous device
        while not self._in_q.empty():
            try:
                self._in_q.get_nowait()
            except queue.Empty:
                break
        self._reset_clock()
        cap.start(self._on_audio)
        self._capture = cap
        self.device_label = getattr(cap, "label", "")
        self.backend = getattr(cap, "backend", "")
        self.reconnecting = False

    # ------------------------------------------------------------------ device watchdog
    def _capture_problem(self, now: float) -> str:
        """Why the current capture should be reopened ("" = healthy)."""
        cap = self._capture
        if cap is None:
            return "no_stream"
        alive = getattr(cap, "alive", None)
        if callable(alive) and not alive():
            return "stream_lost"
        if self.source == "mic" and now - self._last_cb_t > MIC_STALL_SEC:
            return "no_data"
        if self._default_at_open:
            cur = default_device_name(self.source)
            if cur and cur != self._default_at_open:
                return "default_changed"
        return ""

    def _check_capture(self) -> None:
        with self._lock:
            if self.state != "recording":
                return
            reason = self._capture_problem(time.monotonic())
            if not reason:
                return
            if not self.reconnecting:
                logger.warning("Capture problem (%s) on %s: reopening", reason, self.device_label or self.source)
            self._close_capture()
            self._flush_req.set()  # finish the sentence that was cut off
            try:
                self._open_capture(quiet=True)
            except Exception as exc:
                if not self.reconnecting:
                    self.reconnecting = True
                    bus.publish("toast", level="warn", key="toast.device_lost", error=str(exc)[:160])
                    self._publish_state()
                return
            was_reconnecting, self.reconnecting = self.reconnecting, False
            self.error = ""
            key = "toast.device_switched" if reason == "default_changed" else "toast.device_reconnected"
            bus.publish("toast", level="info" if reason == "default_changed" else "warn", key=key, device=self.device_label)
            logger.info("Capture reopened on %s (%s, was_reconnecting=%s)", self.device_label, reason, was_reconnecting)
            self._publish_state()

    def _watch_loop(self) -> None:
        _com_init()  # default_device_name() talks to the Windows audio service through COM
        while self._running.is_set():
            time.sleep(DEVICE_CHECK_SEC)
            try:
                self._check_capture()
            except Exception:
                logger.exception("device watchdog failed")

    def _close_capture(self) -> None:
        cap, self._capture = self._capture, None
        if cap is not None:
            try:
                cap.stop()
            except Exception:
                logger.exception("capture stop failed")

    def _on_audio(self, block: np.ndarray) -> None:
        self._last_cb_t = time.monotonic()
        self._in_q.put((self._capture_rate, block))

    def _on_settings(self, changed: dict[str, Any], _all: dict[str, Any]) -> None:
        if self._pre is not None and ({"gain_db", "auto_gain"} & changed.keys()):
            self._pre.update(settings.get("gain_db"), settings.get("auto_gain"))
        if self._assembler is not None and "max_sentence_sec" in changed:
            self._assembler.max_sec = changed["max_sentence_sec"]
            self._assembler.hard_max_sec = max(30.0, changed["max_sentence_sec"])
        if self._assembler is not None and "pause_sec" in changed:
            self._assembler.hold = changed["pause_sec"]
            self._assembler.hold_cont = changed["pause_sec"] + 2.0

    def _publish_state(self) -> None:
        bus.publish("recorder", sticky=True, recorder=self.status())

    def _abs_sample(self) -> int:
        return self._wav.samples if self._wav else self._base_samples

    def _process(self, x: np.ndarray) -> None:
        if x.size == 0:
            return
        pcm = (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        assert self._wav is not None and self._segmenter is not None
        self._wav.write(pcm)
        self._ring.append(x)
        self._produced_since_resume += x.size
        if engine.has_quick_draft:
            self._segmenter.pause_sec, self._segmenter.max_sec = CHUNK_PAUSE_SEC, CHUNK_MAX_SEC
        else:  # Whisper only (no SenseVoice): every chunk is a sentence, so cut at real pauses only
            self._segmenter.pause_sec, self._segmenter.max_sec = WHISPER_PAUSE_SEC, WHISPER_MAX_SEC
        for utt in self._segmenter.feed(x):
            self._emit_final(utt)
            with self._preview_lock:
                self._preview_req = None
        now = time.monotonic()
        if now - self._last_preview_snap >= (0.2 if engine.has_quick_draft else 0.3):
            cur = self._segmenter.current_audio()
            if cur is not None:
                self._last_preview_snap = now
                with self._preview_lock:
                    self._preview_req = cur

    def _pipeline_loop(self) -> None:
        last_level = 0.0
        silence_warned = False
        while self._running.is_set():
            try:
                rate, block = self._in_q.get(timeout=0.1)
            except queue.Empty:
                rate, block = None, None
            now = time.monotonic()
            pre = self._pre
            if self.state == "recording" and pre is not None:
                if block is not None:
                    if rate != pre.resampler.in_rate:
                        continue  # block from a device we already switched away from
                    self._last_data_t = now
                    silence_warned = False
                    x = pre.process(block)
                    self._process(x)
                    if now - last_level > 0.066:
                        db_rms, db_peak = level_dbfs(x)
                        bus.publish(
                            "level",
                            rms_db=round(db_rms, 1),
                            peak_db=round(db_peak, 1),
                            vad=round(self._segmenter.last_prob, 2) if self._segmenter else 0,
                            speaking=bool(self._segmenter and self._segmenter.in_speech),
                        )
                        last_level = now
                else:
                    # WASAPI loopback delivers nothing while the PC is silent: insert digital silence so the
                    # timeline (timestamps, audio file) stays aligned with wall-clock time.
                    expected = int((now - self._t_resume) * SAMPLE_RATE)
                    gap = expected - self._produced_since_resume
                    if now - self._last_data_t > 0.3 and gap > int(0.3 * SAMPLE_RATE):
                        self._process(np.zeros(gap, dtype=np.float32))
                        if now - last_level > 0.066:
                            bus.publish("level", rms_db=-90.0, peak_db=-90.0, vad=0.0, speaking=False)
                            last_level = now
                    if self.source == "mic" and now - self._last_data_t > 8 and not silence_warned:
                        silence_warned = True
                        bus.publish("toast", level="warn", key="toast.no_audio_data")
            if self._flush_req.is_set():
                self._flush_req.clear()
                if self._segmenter is not None:
                    u = self._segmenter.flush()
                    if u is not None:
                        self._emit_final(u)
                    self._draft_q.put(("flush", None, None))  # pause / source switch: finish the sentence
                    with self._preview_lock:
                        self._preview_req = None
            if now - self._last_status_pub > 1.0:
                self._last_status_pub = now
                self._publish_state()
        # drain after stop
        if self._segmenter is not None:
            u = self._segmenter.flush()
            if u is not None:
                self._emit_final(u)
        self._draft_q.put(("end", None, None))

    def _emit_final(self, utt: Utterance) -> None:
        """A speech chunk ended (short pause). With SenseVoice, chunks are assembled into whole sentences
        in the draft thread. Without SenseVoice (Whisper only), every chunk is a sentence."""
        if engine.has_quick_draft:
            self._draft_q.put(("chunk", utt, None))
            return
        seg_id = db.new_segment_id()
        # a long silence (break, end of class) starts a fresh context: no stale text in the prompt
        if utt.start_sample - self._last_utt_end > SAMPLE_RATE * 15:
            self._previous = {}
        self._last_utt_end = utt.end_sample
        self._asr_q.put(("final", utt, seg_id, None))

    def _decode_options(self) -> DecodeOptions:
        sess_mode = settings.get("language_mode")
        topic = ""
        if self.session_id:
            s = db.get_session_meta(self.session_id)
            if s and s.get("language_mode"):
                sess_mode = s["language_mode"]
            if s:
                topic = clean_topic(s.get("title", ""), s.get("course", ""))
        return DecodeOptions(
            language_mode=sess_mode,
            simplify_zh=settings.get("simplify_zh"),
            domains=settings.get("glossary_domains"),
            previous=dict(self._previous),
            use_context=settings.get("use_context"),
            topic=topic,
        )

    def _preview_interval(self) -> float:
        if engine.preview_backend == "sensevoice":
            return 0.6
        if engine.plan and engine.plan.device == "cuda":
            return max(0.6, engine.last_latency * 1.5)
        return max(1.6, engine.last_latency * 2.5)

    def _asr_loop(self) -> None:
        last_preview = 0.0
        sid = self.session_id
        while True:
            try:
                kind, utt, seg_id, draft = self._asr_q.get(timeout=0.15)
            except queue.Empty:
                kind, utt, seg_id, draft = None, None, None, None
            if kind == "end":
                break
            if kind == "final" and utt is not None:
                self._handle_final(sid, utt, seg_id)
                continue
            if kind == "polish" and utt is not None:
                self._handle_polish(sid, utt, seg_id, draft)
                continue
            # idle and no SenseVoice: produce Whisper draft subtitles for the sentence in progress
            if engine.has_quick_draft or not settings.get("fast_preview") or not engine.is_ready() or self.state != "recording":
                continue
            now = time.monotonic()
            if now - last_preview < self._preview_interval():
                continue
            with self._preview_lock:
                req, self._preview_req = self._preview_req, None
            if req is None:
                continue
            audio, start_sample = req
            try:
                res = engine.preview(audio, self._decode_options(), self._tracker)
            except Exception:
                logger.debug("preview failed", exc_info=True)
                res = None
            last_preview = time.monotonic()
            if res and res.text and self._asr_q.empty():
                bus.publish("partial", session_id=sid, text=res.text, language=res.language, start_time=round((start_sample) / SAMPLE_RATE, 2))

    def _new_assembler(self) -> SentenceAssembler:
        def decode(audio: np.ndarray, speech_ratio: float):
            res = engine.quick_draft(audio, self._decode_options(), self._tracker, speech_ratio=speech_ratio)
            return None if res is None else (res.text, res.language, res.confidence)

        max_sec = float(settings.get("max_sentence_sec"))
        hold = float(settings.get("pause_sec"))
        return SentenceAssembler(decode, self._ring, max_sec=max_sec, hard_max_sec=max(30.0, max_sec),
                                 hold=hold, hold_cont=hold + 2.0, language_hint=lambda: self._tracker.dominant()[0])

    def _draft_loop(self) -> None:
        """Word-dictation-like live text with SenseVoice.

        Speech chunks are merged into whole sentences (see sentences.py); the sentence in progress is shown
        live and grows as the lecturer speaks, and it is saved once the lecturer has finished it."""
        sid = self.session_id
        last = 0.0
        interval = 0.25  # live-text refresh; grows automatically on slow PCs
        shown = ""
        asm = self._assembler = self._new_assembler()

        def show(partial: str = "") -> None:
            nonlocal shown
            pending = asm.pending_text
            is_en = bool(asm.cur and asm.cur.language == "en")
            if pending and partial and not is_en:
                pending = pending.rstrip("。．.")  # the sentence goes on: no full stop in the middle of it
            joiner = " " if (pending and partial and is_en) else ""
            text = (pending + joiner + partial).strip()
            if text == shown:
                return
            shown = text
            start = asm.pending_start
            bus.publish("partial", session_id=sid, text=text,
                        language=(asm.cur.language if asm.cur and asm.cur.language else self._tracker.dominant()[0]),
                        start_time=round((start or 0) / SAMPLE_RATE, 2))

        def commit(sentences: list[Sentence]) -> None:
            for snt in sentences:
                self._commit_sentence(sid, snt)

        while True:
            try:
                kind, utt, _ = self._draft_q.get(timeout=0.05)
            except queue.Empty:
                kind, utt = None, None
            if kind == "end":
                commit(asm.flush())
                show()
                self._asr_q.put(("end", None, None, None))  # after all sentences have queued their polish
                break
            if kind == "chunk" and utt is not None:
                with self._preview_lock:
                    self._preview_req = None
                commit(asm.add(Chunk(utt.audio, utt.start_sample, utt.end_sample, utt.speech_ratio)))
                show()
                continue
            if kind == "flush":
                commit(asm.flush())
                show()
                continue
            seg = self._segmenter
            if seg is not None and self.state == "recording":
                done = asm.tick(self._abs_sample(), seg.in_speech)
                if done:
                    commit(done)
                    show()
            if not settings.get("fast_preview") or self.state != "recording":
                continue
            now = time.monotonic()
            if now - last < interval:
                continue
            with self._preview_lock:
                req, self._preview_req = self._preview_req, None
            if req is None:
                continue
            last = now
            audio, _start_sample = req
            res = engine.quick_draft(audio, self._decode_options(), self._tracker)
            took = time.monotonic() - now
            interval = min(1.5, max(0.25, took * 3))  # keep live text ≤ ~25 % of one CPU core
            if res and res.text:
                show(res.text)

    def _commit_sentence(self, sid: str | None, snt: Sentence) -> None:
        """A whole sentence is finished: save SenseVoice's text at once, then let Whisper polish it in the
        background when the PC can keep up."""
        if not sid or not worth_saving(snt.text, snt.language):
            return  # a lone 「と」「で」 left between pauses
        # a long silence (break, end of class) starts a fresh context: no stale text in the prompt
        if snt.start_sample - self._last_utt_end > SAMPLE_RATE * 15:
            self._previous = {}
        self._last_utt_end = snt.end_sample
        audio = snt.audio if snt.audio is not None else np.concatenate([c.audio for c in snt.chunks])
        utt = Utterance(audio=audio, start_sample=snt.start_sample, end_sample=snt.end_sample, speech_ratio=snt.speech_ratio)
        res = Result(snt.text, snt.language, snt.confidence)
        self._tracker.update(res.language, min(1.0, snt.duration / 4))
        polish = engine.has_whisper and self._asr_q.qsize() < 2
        seg_id = db.new_segment_id()
        self._save_segment(sid, utt, res, seg_id, refining=polish)
        if polish:
            self._asr_q.put(("polish", utt, seg_id, res))
        else:
            self._remember(res, self._decode_options())

    def _save_segment(self, sid: str, utt: Utterance, res, seg_id: str | None, refining: bool = False) -> dict:
        seg = db.add_segment(
            session_id=sid,
            start_time=round(utt.start_sample / SAMPLE_RATE, 2),
            end_time=round(utt.end_sample / SAMPLE_RATE, 2),
            text=res.text,
            language=res.language,
            confidence=res.confidence,
            seg_id=seg_id,
        )
        if self._journal is not None:
            self._journal.append(seg)
        bus.publish("segment", session_id=sid, segment={**seg, "refining": refining})
        return seg

    def _remember(self, res, opts) -> None:
        # only clean, substantial sentences become context for the next one (prevents feedback loops)
        if len(res.text) >= 6 and res.confidence >= 0.45:
            self._previous[res.language] = (self._previous.get(res.language, "") + res.text)[-300:]
        glossary.observe(res.text, opts.domains)

    def _handle_polish(self, sid: str | None, utt: Utterance, seg_id: str, draft) -> None:
        opts = self._decode_options()
        t0 = time.monotonic()
        try:
            res = engine.transcribe_utterance(utt.audio, opts, self._tracker, speech_ratio=utt.speech_ratio)
        except Exception:
            logger.exception("Whisper polish failed")
            res = None
        else:
            engine.note_polish(utt.audio.size / SAMPLE_RATE, time.monotonic() - t0)
        final = draft
        if res is not None and res.text and res.text != draft.text and polish_is_plausible(res.text, draft.text):
            final = res
            seg = db.update_segment(seg_id, text=res.text, language=res.language, confidence=res.confidence)
        else:
            seg = db.get_segment(seg_id)
        self._remember(final, opts)
        if seg is None:
            seg = {"id": seg_id, "session_id": sid, "text": final.text, "language": final.language,
                   "start_time": round(utt.start_sample / SAMPLE_RATE, 2), "end_time": round(utt.end_sample / SAMPLE_RATE, 2)}
        if self._journal is not None and final is res:
            self._journal.append(seg)
        bus.publish("segment_updated", session_id=sid, segment={**seg, "refining": False})

    def _handle_final(self, sid: str | None, utt: Utterance, seg_id: str | None = None) -> None:
        opts = self._decode_options()
        if self._asr_q.qsize() >= 2:
            opts.beam_size = 1  # catch up when the machine is falling behind
        try:
            res = engine.transcribe_utterance(utt.audio, opts, self._tracker, speech_ratio=utt.speech_ratio)
        except Exception as exc:
            logger.exception("Transcription failed")
            bus.publish("toast", level="error", key="toast.asr_failed", error=str(exc)[:200])
            res = None
        if not engine.has_quick_draft:
            bus.publish("partial", session_id=sid, text="", language="", start_time=0)
        if res is None or not sid:
            if seg_id:
                bus.publish("draft_drop", session_id=sid, segment_id=seg_id)
            return
        start = utt.start_sample / SAMPLE_RATE
        end = utt.end_sample / SAMPLE_RATE
        seg = db.add_segment(
            session_id=sid,
            start_time=round(start, 2),
            end_time=round(end, 2),
            text=res.text,
            language=res.language,
            confidence=res.confidence,
            seg_id=seg_id,
        )
        if self._journal is not None:
            self._journal.append(seg)
        self._remember(res, opts)
        bus.publish("segment", session_id=sid, segment=seg)

    def _finish(self) -> None:
        sid = self.session_id
        self._running.clear()
        if self._pipeline_thread:
            self._pipeline_thread.join(timeout=10)
        if self._asr_thread:
            self._asr_thread.join(timeout=170)
        if self._draft_thread:
            self._draft_thread.join(timeout=5)
        if self._watch_thread:
            self._watch_thread.join(timeout=DEVICE_CHECK_SEC + 1)
        with self._lock:
            duration = self.elapsed_sec()
            if self._wav is not None:
                self._wav.close()
            if self._journal is not None:
                self._journal.close(clean=True)
            if sid:
                db.update_session(sid, duration=round(duration, 2))
            self._wav = self._journal = None
            self._segmenter = None
            self._assembler = None
            self._pre = None
            self._base_samples = 0
            self.reconnecting = False
            self.state = "idle"
            power.keep_awake(False)
            power.set_high_priority(False)
            self._publish_state()
            bus.publish("stopped", session_id=sid, duration=round(duration, 2), audio_file=f"{sid}.wav" if sid else "")
            logger.info("Recording stopped: session=%s duration=%.1fs", sid, duration)
        if sid and settings.get("compress_audio"):
            audio_store.compress_async(sid)  # WAV → Opus in the background (≈ 1/8 of the size)


recorder = Recorder()
