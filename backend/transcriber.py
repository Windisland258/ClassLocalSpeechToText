"""Hardware-adaptive recognition engine: SenseVoice-Small for instant text, Whisper large-v3-turbo to polish.

- SenseVoice-Small (sherpa-onnx, int8) is always loaded. It produces the live text and the saved sentence
  on every PC, and it is the only engine on ordinary laptops (fast, never loops on silence).
- On NVIDIA GPUs and strong CPUs, faster-whisper large-v3-turbo re-decodes each finished sentence in the
  background ("polish") with glossary hotwords and the previous sentences as context. On CPUs the real
  polishing speed is measured while recording; if it cannot keep up, Whisper is unloaded (note_polish).
- Language is chosen per sentence from the model's probabilities, restricted to zh/ja/en and combined with
  a "sticky" prior from recent sentences (short utterances inherit the lecture language).
- Silero-VAD-gated input, so silence never reaches the decoder (main source of 「ご視聴ありがとうございました」
  style hallucinations); known hallucinations and prompt echoes are dropped.
- GPU (CUDA float16) is verified by a real warm-up decode; any CUDA/cuDNN/cuBLAS failure falls back to the CPU.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .config import MODELS_DIR, PREVIEW_MODEL_ID, SAMPLE_RATE
from .downloader import ensure_model_downloaded, is_model_downloaded
from .events import bus
from .glossary import glossary
from .textclean import remove_fillers, remove_stutters, tidy_punctuation
from .hardware import HardwareInfo, InferencePlan, cpu_fallback_plan, detect, plan_inference

logger = logging.getLogger("classscribe.transcriber")

TARGET_LANGS = ("ja", "zh", "en")

try:
    import zhconv  # type: ignore
except Exception:  # pragma: no cover
    zhconv = None

# Phrases that are virtually always hallucinations in a lecture (video-outro artefacts of Whisper training data)
ALWAYS_DROP = [
    re.compile(r"ご視聴(いただき)?ありがとう"),
    re.compile(r"チャンネル登録"),
    re.compile(r"高評価"),
    re.compile(r"字幕(は|を)?(自動)?(生成|作成|提供)"),
    re.compile(r"(请不吝|点赞|订阅|转发|打赏)"),
    re.compile(r"(字幕由|字幕组|索兰娅|优优独播|明镜与点点)"),
    re.compile(r"(thanks|thank you) for watching", re.I),
    re.compile(r"(please )?(like and )?subscribe", re.I),
    re.compile(r"subtitles? (by|created|provided)", re.I),
    re.compile(r"amara\.org", re.I),
]
# Phrases that are real in class but also common hallucinations: drop only when the audio looks like non-speech
SUSPECT = {
    "ありがとうございました", "ありがとうございます", "お疲れ様でした", "はい", "うん",
    "谢谢", "谢谢大家", "谢谢观看", "感谢收看", "嗯",
    "thank you", "thanks", "bye", "you", "okay", "ok",
}
PUNCT_ONLY = re.compile(r"^[\s\.,!?;:、。！？…\-—~～♪♫・「」『』（）()]+$")
CJK_SPACE_RE = re.compile(
    r"(?<=[぀-ヿ㐀-䶿一-鿿　-〿＀-￯])\s+"
    r"(?=[぀-ヿ㐀-䶿一-鿿　-〿＀-￯])"
)
KANA_RE = re.compile(r"[぀-ゟ゠-ヿ]")
HAN_RE = re.compile(r"[一-鿿]")
LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
REPEAT_RE = re.compile(r"(.{1,24}?)(?:[、，,。．.!?！？\s]*\1){3,}")
SENT_SPLIT_RE = re.compile(r"(?<=[。！？!?])")


@dataclass
class DecodeOptions:
    language_mode: str = "auto_cjk_en"
    simplify_zh: bool = True
    domains: list[str] = field(default_factory=list)
    previous: dict[str, str] = field(default_factory=dict)  # last final text per language
    use_context: bool = True
    beam_size: int | None = None
    topic: str = ""  # note title / course tag, e.g. "政治学史２"


@dataclass
class Result:
    text: str
    language: str
    confidence: float
    avg_logprob: float = 0.0
    no_speech_prob: float = 0.0


class LanguageTracker:
    """Exponential moving average of recent sentence languages (the lecture's 'current' language)."""

    def __init__(self) -> None:
        self.weights = {"ja": 1 / 3, "zh": 1 / 3, "en": 1 / 3}
        self.observations = 0

    def prior(self) -> dict[str, float]:
        return dict(self.weights)

    def dominant(self) -> tuple[str, float]:
        lang = max(self.weights, key=self.weights.get)
        return lang, self.weights[lang]

    def confident(self) -> bool:
        return self.observations >= 2 and self.dominant()[1] >= 0.6

    def update(self, lang: str, weight: float) -> None:
        if lang not in self.weights:
            return
        a = max(0.1, min(0.5, 0.35 * weight))
        for k in self.weights:
            self.weights[k] = (1 - a) * self.weights[k] + (a if k == lang else 0.0)
        self.observations += 1


def guess_language_from_text(text: str, fallback: str = "auto") -> str:
    if KANA_RE.search(text):
        return "ja"
    han = len(HAN_RE.findall(text))
    latin = sum(len(w) for w in LATIN_WORD_RE.findall(text))
    if han and han * 2 >= latin:
        return "zh"
    if latin:
        return "en"
    return fallback


_NUMERIC_UNIT = re.compile(r"[\d０-９.,，．]+")


def collapse_repeats(text: str) -> str:
    def repl(m: re.Match) -> str:
        unit = m.group(1)
        if _NUMERIC_UNIT.fullmatch(unit):  # 10000 / 1,000,000 / 0.0001 are numbers, not decoder loops
            return m.group(0)
        return unit * 2 if len(unit) <= 2 else unit
    return REPEAT_RE.sub(repl, text)


def clean_text(text: str, lang: str, simplify_zh: bool, fillers: bool = True, domains: list[str] | None = None) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    text = CJK_SPACE_RE.sub("", text)
    text = re.sub(r"\s+([，。！？；：、,.!?;:])", r"\1", text)
    if lang == "zh" and simplify_zh and zhconv is not None:
        text = zhconv.convert(text, "zh-cn")
    text = glossary.apply_rules(text)
    if domains is not None:
        text = glossary.fuzzy_fix(text, domains, lang)
    text = collapse_repeats(text)
    # drop a sentence repeated back-to-back (「2014 シナレ。2014 シナレ。」)
    parts = [x for x in SENT_SPLIT_RE.split(text) if x.strip()]
    deduped = [x for i, x in enumerate(parts) if i == 0 or x.strip() != parts[i - 1].strip()]
    text = (" " if lang == "en" else "").join(x.strip() for x in deduped)
    if fillers:
        text = remove_stutters(remove_fillers(text, lang))
    return tidy_punctuation(text, lang)


def is_hallucination(text: str, no_speech_prob: float, duration: float, speech_ratio: float) -> bool:
    t = text.strip()
    if not t or PUNCT_ONLY.match(t):
        return True
    for pat in ALWAYS_DROP:
        if pat.search(t):
            return True
    key = t.lower().strip(" .。!！?？、,，")
    if key in SUSPECT and (no_speech_prob > 0.35 or speech_ratio < 0.45 or duration < 0.8):
        return True
    if len(t) >= 10 and len(set(t.replace(" ", ""))) <= 2:
        return True
    return False


def _bigrams(s: str) -> set[str]:
    s = _norm(s)
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else set(s)


def polish_is_plausible(polished: str, draft: str) -> bool:
    """Whisper's polished sentence must still look like what SenseVoice heard. Whisper hallucinations
    (「2014 アキュレミオープラ」, prompt echoes, loops) share almost nothing with the draft."""
    d, p = _bigrams(draft), _bigrams(polished)
    if len(d) < 3 or not p:
        return True
    overlap = len(d & p) / max(1, min(len(d), len(p)))
    return overlap >= 0.2


def _norm(s: str) -> str:
    return re.sub(r"[\s、。，,.!?！？「」『』《》（）()・/]", "", s or "").lower()


def is_prompt_echo(text: str, prompt: str | None, hotwords: str | None) -> bool:
    """Whisper repeats its prompt / hotword list on unclear audio (e.g. the old
    「日本語の漢字の句読点で文字起こしをしています」). Drop such output."""
    t = _norm(text)
    if len(t) < 4:
        return False
    p = _norm(prompt or "")
    if p and t in p:
        return True
    if hotwords:
        words = {_norm(w) for w in re.split(r"[、,]", hotwords) if w.strip()}
        pieces = [_norm(x) for x in re.split(r"[、,，\s]+", text) if x.strip()]
        if len(pieces) >= 3 and sum(1 for x in pieces if x in words) >= 0.8 * len(pieces):
            return True
    return False


class TranscriptionEngine:
    def __init__(self) -> None:
        self._lock = threading.RLock()  # serialises decoder access
        self._load_lock = threading.Lock()
        self.model = None
        self.plan: InferencePlan | None = None
        self.hw: HardwareInfo | None = None
        self.status = "idle"  # idle | detecting | downloading | loading | ready | error
        self.detail_key = "engine.waiting"
        self.detail_params: dict[str, Any] = {}
        self.error = ""
        self.fallback_used = False
        self.download: dict[str, Any] | None = None
        self.preview_backend = "whisper"
        self._sv = None  # optional SenseVoice recognizer for instant drafts
        self._sv_by_lang: dict = {}
        self._sv_lock = threading.Lock()
        self._ready = threading.Event()
        self.last_latency = 0.0
        self._model_auto = True
        self._polish_stats: list[tuple[float, float]] = []  # (audio seconds, decode seconds) of recent polishes
        self._jobs_lock = threading.Lock()
        self._file_jobs = 0

    # ------------------------------------------------------------------ file jobs
    # A file transcription holds the Whisper lock for the whole file, so live recording must not start
    # meanwhile (its polishing would stall until the file is done).
    def begin_file_job(self) -> None:
        with self._jobs_lock:
            self._file_jobs += 1

    def end_file_job(self) -> None:
        with self._jobs_lock:
            self._file_jobs = max(0, self._file_jobs - 1)

    @property
    def file_job_running(self) -> bool:
        return self._file_jobs > 0

    # ------------------------------------------------------------------ status
    @property
    def info(self) -> dict[str, Any]:
        p = self.plan
        return {
            "status": self.status,
            "detail_key": self.detail_key,
            "detail_params": self.detail_params,
            "error": self.error,
            "model": self.engine_label if p else "",
            "polish": self.model is not None,
            "device": p.device if p else "",
            "compute_type": p.compute_type if p else "",
            "tier": p.tier if p else "",
            "cpu_threads": p.cpu_threads if p else 0,
            "beam_size": p.beam_size if p else 0,
            "fallback": self.fallback_used,
            "preview_backend": self.preview_backend,
            "download": self.download,
            "hardware": self.hw.to_dict() if self.hw else None,
        }

    def _set(self, status: str, key: str, **params: Any) -> None:
        self.status, self.detail_key, self.detail_params = status, key, params
        bus.publish("engine", sticky=True, engine=self.info)

    def is_ready(self) -> bool:
        return self._ready.is_set()

    def wait_ready(self, timeout: float | None = None) -> bool:
        return self._ready.wait(timeout)

    # ------------------------------------------------------------------ loading
    def hardware(self, refresh: bool = False) -> HardwareInfo:
        if self.hw is None or refresh:
            self.hw = detect()
        return self.hw

    def reload_async(self, compute_mode: str, model: str) -> None:
        threading.Thread(target=self._safe_load, args=(compute_mode, model), name="engine-load", daemon=True).start()

    def _safe_load(self, compute_mode: str, model: str) -> None:
        try:
            self.load(compute_mode, model)
        except Exception:
            logger.exception("Engine load failed")

    def load(self, compute_mode: str = "auto", model: str = "auto") -> dict[str, Any]:
        with self._load_lock:
            self._ready.clear()
            self.error = ""
            self.fallback_used = False
            self._set("detecting", "engine.detecting")
            hw = self.hardware()
            plan = plan_inference(hw, compute_mode, model)
            if plan.reason == "gpu_requested_but_unavailable":
                bus.publish("toast", level="warn", key="toast.gpu_unavailable")
            try:
                # SenseVoice first: it is the instant-text engine everywhere and the whole engine on weaker PCs
                self._ensure_files(PREVIEW_MODEL_ID)
                with self._sv_lock:
                    self._load_preview_engine(plan)
                new_model, plan = self._create_with_fallback(plan, hw, model)
                if new_model is None and self._sv is None:
                    raise RuntimeError("sensevoice_unavailable (install sherpa-onnx)")
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                self._set("error", "engine.error", error=self.error)
                raise
            with self._lock:
                self.model = new_model
                self.plan = plan
                self._model_auto = model == "auto"
                self._polish_stats = []
            self._ready.set()
            self._set("ready", "engine.ready", model=self.engine_label, device=plan.device.upper(), compute=plan.compute_type)
            return self.info

    @property
    def has_whisper(self) -> bool:
        return self.model is not None

    @property
    def engine_label(self) -> str:
        if self.model is not None and self._sv is not None:
            return f"SenseVoice + {self.plan.model}"
        return self.plan.model if self.model is not None else "SenseVoice-Small"

    # Whisper polishing on a CPU must keep up with the lecturer. v0.68 measured this once at start-up by
    # decoding random noise, which Whisper either ends at once or loops on, so the result said little.
    # Now the real polishing speed on real sentences is measured while recording.
    POLISH_WINDOW = 6  # sentences
    POLISH_MAX_RATIO = 0.85  # decode time / sentence duration above this → cannot keep up

    def note_polish(self, audio_sec: float, took: float) -> bool:
        """Record one polishing pass. Returns True if Whisper was just switched off because it is too slow."""
        p = self.plan
        if p is None or p.device != "cpu" or not self._model_auto or self.model is None or self._sv is None or audio_sec <= 0:
            return False
        stats = self._polish_stats
        stats.append((audio_sec, took))
        del stats[:-self.POLISH_WINDOW]
        if len(stats) < self.POLISH_WINDOW:
            return False
        ratio = sum(t for _, t in stats) / sum(a for a, _ in stats)
        if ratio <= self.POLISH_MAX_RATIO:
            return False
        logger.warning("Whisper polishing too slow on this CPU (%.2f s per s of speech): SenseVoice only", ratio)
        with self._lock:
            self.model = None
            self.plan = InferencePlan("cpu", "int8", PREVIEW_MODEL_ID, p.cpu_threads, "cpu_fast", 1, reason="polish_too_slow")
            self._polish_stats = []
        bus.publish("toast", level="info", key="toast.polish_disabled")
        self._set("ready", "engine.ready", model=self.engine_label, device="CPU", compute="int8")
        return True

    def _ensure_files(self, model_id: str) -> Path:
        if is_model_downloaded(model_id):
            return MODELS_DIR / model_id

        def _progress(p: dict) -> None:
            self.download = p
            self.status = "downloading"
            self.detail_key = "engine.downloading"
            self.detail_params = {"model": model_id, "pct": p.get("pct", 0)}
            bus.publish("engine", sticky=True, engine=self.info)

        self._set("downloading", "engine.downloading", model=model_id, pct=0)
        try:
            return ensure_model_downloaded(model_id, on_progress=_progress)
        finally:
            self.download = None

    def _create_with_fallback(self, plan: InferencePlan, hw: HardwareInfo, model_override: str):
        attempts: list[InferencePlan] = [plan]
        if plan.device == "cuda":
            if plan.compute_type == "float16":
                attempts.append(InferencePlan("cuda", "int8_float16", plan.model, plan.cpu_threads, plan.tier, plan.beam_size))
            attempts.append(cpu_fallback_plan(hw, model_override))
        last_exc: Exception | None = None
        for i, p in enumerate(attempts):
            if p.model == PREVIEW_MODEL_ID:  # SenseVoice-only plan: nothing more to load
                if i > 0:
                    self.fallback_used = True
                    bus.publish("toast", level="warn", key="toast.gpu_fallback", error=str(last_exc)[:160])
                return None, p
            try:
                path = self._ensure_files(p.model)
                self._set("loading", "engine.loading", model=p.model, device=p.device.upper(), compute=p.compute_type)
                m = self._create_whisper(path, p)
                if i > 0 and p.device == "cpu" and plan.device == "cuda":
                    self.fallback_used = True
                    bus.publish("toast", level="warn", key="toast.gpu_fallback", error=str(last_exc)[:160])
                return m, p
            except Exception as exc:
                last_exc = exc
                logger.warning("Engine attempt %s/%s/%s failed: %s", p.device, p.compute_type, p.model, exc)
                if p.device == "cpu":
                    raise
        raise last_exc or RuntimeError("engine_load_failed")

    def _create_whisper(self, path: Path, plan: InferencePlan):
        from faster_whisper import WhisperModel

        kwargs: dict[str, Any] = dict(device=plan.device, compute_type=plan.compute_type, local_files_only=True)
        if plan.device == "cpu":
            kwargs["cpu_threads"] = plan.cpu_threads
        model = WhisperModel(str(path), **kwargs)
        # Real warm-up decode: CUDA/cuDNN/cuBLAS DLL problems only surface at first inference.
        warm = (np.random.default_rng(0).standard_normal(SAMPLE_RATE) * 0.01).astype(np.float32)
        segs, _ = model.transcribe(warm, language="en", beam_size=1, without_timestamps=True, vad_filter=False, condition_on_previous_text=False)
        list(segs)
        return model

    def _load_preview_engine(self, plan: InferencePlan | None = None) -> None:
        """SenseVoice-Small (ONNX int8, ~0.1 s per sentence on a laptop CPU) produces the instant draft
        text, like Word dictation's live words; Whisper then replaces it with the accurate version."""
        self._sv = None
        self._sv_by_lang = {}
        self.preview_backend = "whisper"
        if not is_model_downloaded(PREVIEW_MODEL_ID):
            return
        try:
            import sherpa_onnx  # noqa: F401

            self._sv = self._sv_recognizer("auto")
            self.preview_backend = "sensevoice"
        except Exception:
            logger.info("SenseVoice draft engine not available", exc_info=True)

    def _sv_recognizer(self, lang: str):
        import sherpa_onnx

        key = lang if lang in TARGET_LANGS else "auto"
        rec = self._sv_by_lang.get(key)
        if rec is None:
            d = MODELS_DIR / PREVIEW_MODEL_ID
            rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(d / "model.int8.onnx"),
                tokens=str(d / "tokens.txt"),
                num_threads=2,
                language=key,
                use_itn=True,
                debug=False,
            )
            self._sv_by_lang[key] = rec
        return rec

    def ensure_draft_model_async(self) -> None:
        """Fetch the 228 MB draft model in the background the first time (only if sherpa-onnx is installed)."""
        if self._sv is not None or is_model_downloaded(PREVIEW_MODEL_ID):
            return
        try:
            import sherpa_onnx  # noqa: F401
        except Exception:
            return

        def run() -> None:
            try:
                ensure_model_downloaded(PREVIEW_MODEL_ID)
                with self._sv_lock:
                    self._load_preview_engine()
                bus.publish("engine", sticky=True, engine=self.info)
            except Exception:
                logger.info("Draft model download failed (live drafts fall back to Whisper)", exc_info=True)

        threading.Thread(target=run, name="draft-model-dl", daemon=True).start()

    @property
    def has_quick_draft(self) -> bool:
        return self._sv is not None

    def quick_draft(self, audio: np.ndarray, opts: DecodeOptions, tracker: LanguageTracker, speech_ratio: float | None = None) -> Result | None:
        """Instant draft with SenseVoice. Independent of the Whisper lock, so drafts keep flowing while
        Whisper is busy polishing the previous sentence."""
        if self._sv is None:
            return None
        audio = audio[-SAMPLE_RATE * 40:]
        mode = opts.language_mode
        with self._sv_lock:
            try:
                rec = self._sv_recognizer(mode if mode in TARGET_LANGS else "auto")
                stream = rec.create_stream()
                stream.accept_waveform(SAMPLE_RATE, audio)
                rec.decode_stream(stream)
                raw = stream.result.text or ""
                raw_lang = (getattr(stream.result, "lang", "") or "").strip("<|>").lower()
            except Exception:
                logger.debug("SenseVoice draft failed", exc_info=True)
                return None
        if mode in TARGET_LANGS:
            lang = mode
        elif KANA_RE.search(raw):
            lang = "ja"
        elif raw_lang in ("zh", "yue"):
            lang = "zh"
        elif raw_lang in TARGET_LANGS:
            lang = raw_lang
        else:
            lang = tracker.dominant()[0]
        text = clean_text(raw, lang, opts.simplify_zh, domains=opts.domains)
        if not text or PUNCT_ONLY.match(text):
            return None
        if speech_ratio is not None and is_hallucination(text, 0.0, audio.size / SAMPLE_RATE, speech_ratio):
            return None
        return Result(text, lang, 0.6)

    # ------------------------------------------------------------------ helpers
    def count_tokens(self, text: str) -> int:
        tok = getattr(self.model, "hf_tokenizer", None)
        if tok is not None:
            try:
                return len(tok.encode(text, add_special_tokens=False).ids)
            except Exception:
                pass
        return max(1, int(len(text.encode("utf-8")) / 2.2))

    @staticmethod
    def _pick_from_probs(all_probs, tracker: LanguageTracker, dur: float) -> tuple[str, float]:
        """Combine Whisper's language probabilities (restricted to zh/ja/en) with the lecture's
        recent language; short utterances lean more on the context."""
        probs = {code: float(p) for code, p in (all_probs or []) if code in TARGET_LANGS}
        for code, p in all_probs or []:
            if code == "yue":  # Cantonese leaks probability from Chinese
                probs["zh"] = probs.get("zh", 0.0) + float(p)
        total = sum(probs.values()) or 1.0
        prior = tracker.prior()
        power = 0.8 if dur < 3 else 0.4
        score = {k: (probs.get(k, 0.0) / total + 1e-4) * (prior[k] ** power) for k in TARGET_LANGS}
        z = sum(score.values())
        lang = max(score, key=score.get)
        return lang, score[lang] / z

    # ------------------------------------------------------------------ live decoding
    def transcribe_utterance(
        self,
        audio: np.ndarray,
        opts: DecodeOptions,
        tracker: LanguageTracker,
        speech_ratio: float = 1.0,
        fast: bool = False,
    ) -> Result | None:
        if not self._ready.wait(timeout=600):
            raise RuntimeError("engine_not_ready")
        if self.model is None:
            return self.quick_draft(audio, opts, tracker)
        t0 = time.time()
        try:
            return self._transcribe_locked(audio, opts, tracker, speech_ratio, fast)
        except RuntimeError as exc:
            msg = str(exc).lower()
            if self.plan and self.plan.device == "cuda" and any(k in msg for k in ("cuda", "cublas", "cudnn", "out of memory")):
                logger.error("CUDA failure during decoding, falling back to SenseVoice on the CPU: %s", exc)
                self._runtime_cpu_fallback(str(exc))
                return self.quick_draft(audio, opts, tracker)
            raise
        finally:
            self.last_latency = time.time() - t0

    def _runtime_cpu_fallback(self, err: str) -> None:
        plan = cpu_fallback_plan(self.hardware())
        with self._lock:
            self.model, self.plan = None, plan
        self.fallback_used = True
        bus.publish("toast", level="warn", key="toast.gpu_fallback", error=err[:160])
        self._set("ready", "engine.ready", model=plan.model, device="CPU", compute=plan.compute_type)

    def _transcribe_locked(self, audio, opts: DecodeOptions, tracker: LanguageTracker, speech_ratio: float, fast: bool) -> Result | None:
        dur = audio.size / SAMPLE_RATE
        mode = opts.language_mode
        with self._lock:
            model, plan = self.model, self.plan
            dom, dom_w = tracker.dominant()
            if mode in TARGET_LANGS:
                lang, lang_conf = mode, 1.0
            elif mode == "auto_cjk_en" and dur < 1.2 and tracker.confident():
                lang, lang_conf = dom, dom_w  # too short to identify reliably: follow the lecture
            else:
                lang, lang_conf = None, 0.0  # let Whisper detect while encoding (no extra encoder pass)
            hint_lang = lang or dom
            hotwords = glossary.build_hotwords(hint_lang, opts.domains, self.count_tokens, budget_tokens=60 if fast else 90, topic=opts.topic)
            prev = opts.previous.get(hint_lang, "") if opts.use_context else ""
            prompt = glossary.build_prompt(hint_lang, prev, opts.topic)
            beam = 1 if fast else (opts.beam_size or plan.beam_size)

            def run(language):
                segments, info = model.transcribe(
                    audio,
                    language=language,
                    task="transcribe",
                    beam_size=beam,
                    best_of=max(1, beam),
                    temperature=[0.0] if fast else [0.0, 0.2, 0.4, 0.6],
                    compression_ratio_threshold=2.4,
                    log_prob_threshold=-1.0,
                    no_speech_threshold=0.6,
                    condition_on_previous_text=False,
                    initial_prompt=prompt or None,
                    hotwords=hotwords or None,
                    without_timestamps=True,
                    vad_filter=False,
                    suppress_blank=True,
                )
                return list(segments), info

            segs, info = run(lang)
            if lang is None:
                if mode == "auto_cjk_en":
                    chosen, lang_conf = self._pick_from_probs(getattr(info, "all_language_probs", None), tracker, dur)
                    if chosen != info.language:
                        segs, info = run(chosen)  # rare: Whisper's pick disagreed with zh/ja/en + context
                    lang = chosen
                else:
                    joined = " ".join(x.text for x in segs)
                    lang = info.language if info.language in TARGET_LANGS else guess_language_from_text(joined, "en")
                    lang_conf = float(info.language_probability or 0.0)

        texts, logps, nsp = [], [], []
        for s in segs:
            if s.no_speech_prob > 0.6 and s.avg_logprob < -1.0:
                continue
            texts.append(s.text)
            logps.append(s.avg_logprob)
            nsp.append(s.no_speech_prob)
        if not texts:
            return None
        joiner = " " if lang == "en" else ""
        text = clean_text(joiner.join(t.strip() for t in texts), lang, opts.simplify_zh, domains=opts.domains)
        avg_lp = float(np.mean(logps))
        max_nsp = float(np.max(nsp))
        if is_hallucination(text, max_nsp, dur, speech_ratio) or is_prompt_echo(text, prompt, hotwords):
            return None
        if lang == "zh" and KANA_RE.search(text):
            lang = "ja"
        if not fast:
            tracker.update(lang, weight=min(1.0, dur / 4.0) * (1.0 if avg_lp > -0.8 else 0.5))
        conf = float(max(0.0, min(1.0, np.exp(avg_lp)))) * (0.5 + 0.5 * float(lang_conf or 0.0))
        return Result(text=text, language=lang, confidence=round(conf, 3), avg_logprob=round(avg_lp, 3), no_speech_prob=round(max_nsp, 3))

    def preview(self, audio: np.ndarray, opts: DecodeOptions, tracker: LanguageTracker) -> Result | None:
        """Draft text for the sentence still being spoken (cheap; never updates the language tracker)."""
        if not self.is_ready():
            return None
        audio = audio[-SAMPLE_RATE * 12:]
        if self._sv is not None:
            return self.quick_draft(audio, opts, tracker)
        mode = opts.language_mode
        if mode == "auto_cjk_en":
            fixed = DecodeOptions(**{**opts.__dict__, "language_mode": tracker.dominant()[0]}) if tracker.observations else opts
        else:
            fixed = opts
        return self.transcribe_utterance(audio, fixed, tracker, speech_ratio=1.0, fast=True)

    # ------------------------------------------------------------------ files
    def load_audio_file(self, file_path: str | Path) -> np.ndarray:
        path_str = str(file_path)
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            proc = subprocess.run(
                [ffmpeg, "-nostdin", "-v", "error", "-i", path_str, "-f", "f32le", "-ac", "1", "-ar", str(SAMPLE_RATE), "pipe:1"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
            )
            if proc.returncode == 0 and proc.stdout:
                # read-only view, no second copy: a 90-min lecture is ~350 MB of float32 already
                return np.frombuffer(proc.stdout, dtype=np.float32)
        # faster-whisper bundles PyAV, which decodes mp3/m4a/mp4/... without a system ffmpeg
        from faster_whisper.audio import decode_audio

        return decode_audio(path_str, sampling_rate=SAMPLE_RATE)

    def transcribe_file(
        self,
        file_path: str | Path,
        opts: DecodeOptions,
        on_progress: Callable[[float, float, Result | None, float, float], None] | None = None,
    ) -> tuple[float, str]:
        if not self._ready.wait(timeout=3600):
            raise RuntimeError("engine_not_ready")
        audio = self.load_audio_file(file_path)
        total = len(audio) / SAMPLE_RATE
        if self.model is None:
            return self._transcribe_file_fast(audio, total, opts, on_progress)
        lang = opts.language_mode if opts.language_mode in TARGET_LANGS else None
        seed_lang = lang or "ja"
        counts: dict[str, int] = {}
        with self._lock:
            model, plan = self.model, self.plan
            hotwords = glossary.build_hotwords(seed_lang, opts.domains, self.count_tokens, topic=opts.topic)
            segments, info = model.transcribe(
                audio,
                language=lang,
                beam_size=max(plan.beam_size, 5 if plan.device == "cuda" else 2),
                vad_filter=True,
                vad_parameters={"threshold": 0.45, "min_silence_duration_ms": 500, "speech_pad_ms": 300, "max_speech_duration_s": 25},
                condition_on_previous_text=True,
                initial_prompt=glossary.build_prompt(seed_lang, "", opts.topic) or None,
                hotwords=hotwords or None,
                multilingual=lang is None,
                no_speech_threshold=0.6,
                log_prob_threshold=-1.0,
                compression_ratio_threshold=2.4,
                temperature=[0.0, 0.2, 0.4, 0.6],
            )
            for s in segments:
                seg_lang = lang or guess_language_from_text(s.text, info.language if info.language in TARGET_LANGS else "en")
                if opts.language_mode == "auto_cjk_en" and seg_lang not in TARGET_LANGS:
                    seg_lang = guess_language_from_text(s.text, "ja")
                text = clean_text(s.text, seg_lang, opts.simplify_zh, domains=opts.domains)
                if is_hallucination(text, s.no_speech_prob, s.end - s.start, 1.0) or is_prompt_echo(text, None, hotwords):
                    if on_progress:
                        on_progress(float(s.end), total, None, s.start, s.end)
                    continue
                counts[seg_lang] = counts.get(seg_lang, 0) + 1
                res = Result(text, seg_lang, round(float(np.exp(s.avg_logprob)), 3), s.avg_logprob, s.no_speech_prob)
                if on_progress:
                    on_progress(float(s.end), total, res, float(s.start), float(s.end))
        primary = max(counts, key=counts.get) if counts else (info.language or "auto")
        return total, primary

    def _transcribe_file_fast(self, audio, total, opts, on_progress):
        """SenseVoice-only file transcription: Silero-VAD chunks assembled into whole sentences."""
        from .recorder import CHUNK_MAX_SEC, CHUNK_PAUSE_SEC, Segmenter
        from .sentences import ArraySource, Chunk, SentenceAssembler
        from .vad import StreamingVAD

        seg = Segmenter(CHUNK_PAUSE_SEC, CHUNK_MAX_SEC, StreamingVAD())
        tracker = LanguageTracker()
        counts: dict[str, int] = {}

        def decode(x, speech_ratio):
            res = self.quick_draft(x, opts, tracker, speech_ratio=speech_ratio)
            return None if res is None else (res.text, res.language, res.confidence)

        asm = SentenceAssembler(decode, ArraySource(audio), language_hint=lambda: tracker.dominant()[0])

        def emit(sentences):
            from .textclean import worth_saving

            for s in sentences:
                if not worth_saving(s.text, s.language):
                    continue
                start, end = s.start_sample / SAMPLE_RATE, s.end_sample / SAMPLE_RATE
                counts[s.language] = counts.get(s.language, 0) + 1
                tracker.update(s.language, min(1.0, (end - start) / 4))
                if on_progress:
                    on_progress(end, total, Result(s.text, s.language, s.confidence), start, end)

        for k in range(0, len(audio), SAMPLE_RATE):
            for u in seg.feed(audio[k:k + SAMPLE_RATE]):
                emit(asm.add(Chunk(u.audio, u.start_sample, u.end_sample, u.speech_ratio)))
        last = seg.flush()
        if last is not None:
            emit(asm.add(Chunk(last.audio, last.start_sample, last.end_sample, last.speech_ratio)))
        emit(asm.flush())
        primary = max(counts, key=counts.get) if counts else "auto"
        return total, primary


engine = TranscriptionEngine()
