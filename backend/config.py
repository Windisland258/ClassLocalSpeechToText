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
APP_VERSION = "0.69.1"

# Recognition models.
# - sensevoice-small: SenseVoice-Small (sherpa-onnx, int8). Non-autoregressive, ~0.1 s per sentence on an
#   ordinary business laptop, zh/ja/en/ko/yue, never "loops" or invents text on silence. Always used for
#   instant text; it is the only engine on weaker PCs.
# - large-v3-turbo: Whisper large-v3-turbo (faster-whisper). Used on GPUs and powerful CPUs to polish each
#   sentence in the background (glossary hotwords, lecture context).
MODELS: list[dict] = [
    {"id": "sensevoice-small", "size_mb": 228, "kind": "fast"},
    {"id": "large-v3-turbo", "size_mb": 1620, "kind": "accurate"},
]
MODEL_IDS = [m["id"] for m in MODELS]
WHISPER_MODELS = MODELS  # backwards-compatible name used by the API
WHISPER_MODEL_IDS = ["large-v3-turbo"]

# Instant-text model (also the fallback engine).
PREVIEW_MODEL_ID = "sensevoice-small"

# Recognition language modes. Display names live in locales/*.json ("langmode.<id>").
LANGUAGE_MODES = ["auto_cjk_en", "ja", "zh", "en", "auto"]

UI_LANGUAGES = ["zh-CN", "ja-JP", "en-US"]
