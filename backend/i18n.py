"""Tiny i18n layer shared by the backend, exporters and the desktop overlay.

Language packs live in locales/<lang>.json as flat "dot.key": "text {param}" maps.
The web UI loads the same files through /api/i18n/<lang>.
"""

from __future__ import annotations

import json
import locale
import logging
import sys
from functools import lru_cache
from typing import Any

from .config import LOCALES_DIR, UI_LANGUAGES

logger = logging.getLogger("classscribe.i18n")

FALLBACK = "en-US"


@lru_cache(maxsize=8)
def load_pack(lang: str) -> dict[str, str]:
    path = LOCALES_DIR / f"{lang}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.exception("Cannot load language pack %s", path)
        return {}


def detect_os_language() -> str:
    """Map the OS UI language to one of our packs (ja → ja-JP, zh → zh-CN, else en-US)."""
    code = ""
    if sys.platform == "win32":
        try:
            import ctypes

            lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            primary = lcid & 0x3FF
            code = {0x11: "ja", 0x04: "zh", 0x09: "en"}.get(primary, "")
        except Exception:
            code = ""
    if not code:
        try:
            loc = locale.getlocale()[0] or ""
        except Exception:
            loc = ""
        loc = loc.lower()
        if loc.startswith(("ja", "japanese")):
            code = "ja"
        elif loc.startswith(("zh", "chinese")):
            code = "zh"
    return {"ja": "ja-JP", "zh": "zh-CN"}.get(code, "en-US")


def current_language() -> str:
    from .settings import settings

    lang = settings.get("ui_lang") or ""
    if lang not in UI_LANGUAGES:
        lang = detect_os_language()
        settings.update(ui_lang=lang)
    return lang


def t(key: str, lang: str | None = None, **params: Any) -> str:
    lang = lang or current_language()
    text = load_pack(lang).get(key)
    if text is None:
        text = load_pack(FALLBACK).get(key, key)
    if params:
        try:
            return text.format(**params)
        except (KeyError, IndexError, ValueError):
            return text
    return text


def missing_keys() -> dict[str, list[str]]:
    """For the self-check: keys present in any pack but missing in another."""
    packs = {lang: load_pack(lang) for lang in UI_LANGUAGES}
    all_keys: set[str] = set()
    for p in packs.values():
        all_keys |= set(p)
    return {lang: sorted(all_keys - set(p)) for lang, p in packs.items() if all_keys - set(p)}
