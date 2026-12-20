"""Test setup: every test run gets its own empty data folder; nothing touches your real notes.

Optional end-to-end tests with the real SenseVoice model run when CLASSSCRIBE_TEST_MODELS points to a
folder that contains sensevoice-small/ (model.int8.onnx, tokens.txt; test_wavs/ from the sherpa-onnx
release archive are used as speech samples).
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_HOME = tempfile.mkdtemp(prefix="classscribe_test_")
os.environ["CLASSSCRIBE_HOME"] = _HOME
os.environ["CLASSSCRIBE_NO_AUTOLOAD"] = "1"
os.environ.pop("CLASSSCRIBE_ACCESS_CODE", None)
_models = os.environ.get("CLASSSCRIBE_TEST_MODELS", "")
os.environ["CLASSSCRIBE_MODELS_DIR"] = _models if _models else str(Path(_HOME) / "models")
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

MODELS = Path(_models) if _models else None
HAVE_SENSEVOICE = bool(MODELS and (MODELS / "sensevoice-small" / "model.int8.onnx").exists())
requires_model = pytest.mark.skipif(not HAVE_SENSEVOICE, reason="set CLASSSCRIBE_TEST_MODELS to run with the real model")


@pytest.fixture(autouse=True)
def _local_mode():
    """Each test starts in desktop (loopback-only) mode with a fresh database schema."""
    from backend import database as db
    from backend import security

    security.configure("127.0.0.1")
    db.init_db()
    yield
    security.configure("127.0.0.1")


@pytest.fixture
def events():
    """Collects everything published on the event bus during the test."""
    from backend.events import bus

    got: list[dict] = []
    sid = bus.subscribe(got.append, replay=False)
    yield got
    bus.unsubscribe(sid)
