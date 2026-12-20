"""Persistent user settings (data/settings.json), thread-safe, with change notifications."""

from __future__ import annotations

import copy
import json
import logging
import threading
from typing import Any, Callable

from .config import LANGUAGE_MODES, MODEL_IDS, SETTINGS_PATH, UI_LANGUAGES

logger = logging.getLogger("classscribe.settings")

DEFAULTS: dict[str, Any] = {
    # Interface
    "ui_lang": "",  # empty = detect from OS on first run
    "theme": "light",
    # Audio
    "source": "mic",  # mic | loopback
    "mic_device": "",  # "" = system default
    "loopback_device": "",  # "" = default speakers
    "gain_db": 0.0,  # manual pre-gain, -12..+24
    "auto_gain": True,
    "noise_reduction": False,  # mic only; off by default (Whisper copes well with steady noise)
    "pause_sec": 1.0,  # how long the lecturer must pause before a sentence counts as finished
    "max_sentence_sec": 20.0,
    "compress_audio": True,  # after a recording stops: WAV → Opus 32 kbit/s (≈ 1/8 of the size)
    # Recognition
    "compute_mode": "auto",  # auto | gpu | cpu
    "model": "auto",  # auto | <whisper model id>
    "language_mode": "auto_cjk_en",
    "simplify_zh": True,
    "use_context": True,  # feed previous sentence to the decoder as context
    "glossary_domains": ["classroom", "politics", "china_politics", "law", "micro", "macro", "econometrics", "finance", "business"],
    "fast_preview": True,  # draft subtitles while the sentence is still being spoken
    # Overlay
    "overlay_auto_show": True,
    "overlay_font_size": 18,
    "overlay_opacity": 0.86,
    "overlay_lines": 3,
    "overlay_geometry": "",  # "WxH+X+Y"
}

_VALIDATORS: dict[str, Callable[[Any], Any]] = {
    "ui_lang": lambda v: v if v in UI_LANGUAGES or v == "" else None,
    "theme": lambda v: v if v in ("light", "dark") else None,
    "source": lambda v: v if v in ("mic", "loopback") else None,
    "mic_device": lambda v: str(v),
    "loopback_device": lambda v: str(v),
    "gain_db": lambda v: max(-12.0, min(24.0, float(v))),
    "auto_gain": bool,
    "noise_reduction": bool,
    "pause_sec": lambda v: max(0.5, min(3.0, float(v))),
    "max_sentence_sec": lambda v: max(10.0, min(30.0, float(v))),
    "compress_audio": bool,
    "compute_mode": lambda v: v if v in ("auto", "gpu", "cpu") else None,
    "model": lambda v: v if v == "auto" or v in MODEL_IDS else None,  # old ids (small, medium…) → auto
    "language_mode": lambda v: v if v in LANGUAGE_MODES else None,
    "simplify_zh": bool,
    "use_context": bool,
    "glossary_domains": lambda v: [str(x) for x in v] if isinstance(v, list) else None,
    "fast_preview": bool,
    "overlay_auto_show": bool,
    "overlay_font_size": lambda v: max(10, min(48, int(v))),
    "overlay_opacity": lambda v: max(0.3, min(1.0, float(v))),
    "overlay_lines": lambda v: max(1, min(5, int(v))),
    "overlay_geometry": lambda v: str(v)[:64],
}


class Settings:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: dict[str, Any] = copy.deepcopy(DEFAULTS)
        self._listeners: list[Callable[[dict[str, Any], dict[str, Any]], None]] = []
        self._load()

    def _load(self) -> None:
        if not SETTINGS_PATH.exists():
            return
        try:
            raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            # v0.67: new subject glossaries are switched on for people who never customised the list
            old_default = {"classroom", "micro", "macro", "econometrics", "finance", "business"}
            # faster sentence turnaround: move untouched old defaults (0.6 s / 15 s) to the new ones
            if raw.get("model") not in (None, "auto", *MODEL_IDS):
                raw["model"] = "auto"
                self._data["model"] = "auto"
            # v0.68: sentences are assembled from chunks; the old "cut at every 0.5 s pause" values go
            if raw.get("pause_sec") in (0.5, 0.6):
                raw["pause_sec"] = DEFAULTS["pause_sec"]
            if raw.get("max_sentence_sec") in (12.0, 15.0):
                raw["max_sentence_sec"] = DEFAULTS["max_sentence_sec"]
            if set(raw.get("glossary_domains") or []) == old_default:
                raw["glossary_domains"] = DEFAULTS["glossary_domains"]
            self._apply(raw, save=False, notify=False)
        except Exception:
            logger.exception("settings.json is unreadable; using defaults")

    def _save(self) -> None:
        tmp = SETTINGS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_PATH)

    def _apply(self, updates: dict[str, Any], save: bool, notify: bool) -> dict[str, Any]:
        changed: dict[str, Any] = {}
        with self._lock:
            for key, value in updates.items():
                if key not in DEFAULTS:
                    continue
                try:
                    v = _VALIDATORS[key](value)
                except (TypeError, ValueError):
                    continue
                if v is None:
                    continue
                if self._data.get(key) != v:
                    self._data[key] = v
                    changed[key] = v
            if changed and save:
                try:
                    self._save()
                except OSError:
                    logger.exception("Failed to save settings")
            snapshot = copy.deepcopy(self._data)
        if changed and notify:
            for cb in list(self._listeners):
                try:
                    cb(changed, snapshot)
                except Exception:
                    logger.exception("settings listener failed")
        return changed

    def update(self, **updates: Any) -> dict[str, Any]:
        """Validate, persist and broadcast. Returns only the keys that actually changed."""
        return self._apply(updates, save=True, notify=True)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return copy.deepcopy(self._data.get(key, default))

    def all(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def on_change(self, cb: Callable[[dict[str, Any], dict[str, Any]], None]) -> None:
        self._listeners.append(cb)


settings = Settings()
