"""Application paths & static configuration for ClassScribe (课堂语记).

Works both from source and from a PyInstaller bundle:
- RESOURCE_DIR: read-only resources (frontend, locales, glossary). Inside the bundle = sys._MEIPASS.
- APP_DIR: writable data (data/, models/). Next to the exe; falls back to %LOCALAPPDATA% if not writable.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

FROZEN = bool(getattr(sys, "frozen", False))

if FROZEN:
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    _default_app_dir = Path(sys.executable).resolve().parent
else:
    RESOURCE_DIR = Path(__file__).resolve().parent.parent
    _default_app_dir = RESOURCE_DIR


def _writable(p: Path) -> bool:
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _pick_app_dir() -> Path:
    env = os.environ.get("CLASSSCRIBE_HOME")
    if env:
        return Path(env)
    if _writable(_default_app_dir / "data"):
        return _default_app_dir
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "ClassScribe"


APP_DIR = _pick_app_dir()
DATA_DIR = Path(os.environ.get("CLASSSCRIBE_DATA_DIR", APP_DIR / "data"))
AUDIO_DIR = DATA_DIR / "audio"
RECOVERY_DIR = DATA_DIR / "recovery"
LOG_DIR = DATA_DIR / "logs"
MODELS_DIR = Path(os.environ.get("CLASSSCRIBE_MODELS_DIR", APP_DIR / "models"))
DB_PATH = DATA_DIR / "lectures.db"
SETTINGS_PATH = DATA_DIR / "settings.json"
CUSTOM_GLOSSARY_PATH = DATA_DIR / "custom_glossary.txt"

FRONTEND_DIR = RESOURCE_DIR / "frontend"
LOCALES_DIR = RESOURCE_DIR / "locales"
GLOSSARY_DIR = RESOURCE_DIR / "glossary"

for _d in (DATA_DIR, AUDIO_DIR, RECOVERY_DIR, LOG_DIR, MODELS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

SAMPLE_RATE = 16000
APP_NAME = "ClassScribe"
APP_VERSION = "0.67"

# Whisper model catalog (CTranslate2 conversions on Hugging Face).
# size_mb = download size, ram_gb = rough working memory needed with int8 on CPU.
WHISPER_MODELS: list[dict] = [
    {"id": "tiny", "size_mb": 75, "ram_gb": 1, "quality": 1, "speed": 5},
    {"id": "base", "size_mb": 145, "ram_gb": 1, "quality": 2, "speed": 4},
    {"id": "small", "size_mb": 484, "ram_gb": 2, "quality": 3, "speed": 3},
    {"id": "medium", "size_mb": 1530, "ram_gb": 4, "quality": 4, "speed": 2},
    {"id": "large-v3-turbo", "size_mb": 1620, "ram_gb": 4, "quality": 5, "speed": 3},
    {"id": "large-v3", "size_mb": 3090, "ram_gb": 7, "quality": 5, "speed": 1},
]
WHISPER_MODEL_IDS = [m["id"] for m in WHISPER_MODELS]

# Optional ultra-fast preview (draft subtitle) model for CPU machines.
PREVIEW_MODEL_ID = "sensevoice-small"

# Recognition language modes. Display names live in locales/*.json ("langmode.<id>").
LANGUAGE_MODES = ["auto_cjk_en", "ja", "zh", "en", "auto"]

UI_LANGUAGES = ["zh-CN", "ja-JP", "en-US"]
