"""End to end with the real SenseVoice model: live recording pipeline, file upload, compression, resume.

Run with:  CLASSSCRIBE_TEST_MODELS=<folder containing sensevoice-small> python -m pytest tests/test_e2e_sensevoice.py
"""

import threading
import time
import wave

import numpy as np
import pytest

from conftest import MODELS, requires_model

pytestmark = requires_model


def _wav(name):
    with wave.open(str(MODELS / "sensevoice-small" / "test_wavs" / f"{name}.wav")) as w:
        assert w.getframerate() == 16000
        return np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768


class WavCapture:
    """Plays a lecture (ja → zh → en with pauses) into the recorder like a microphone, 2× real time."""

    def __init__(self, audio, speed=2.0):
        self.rate, self.label, self.backend = 16000, "test lecture", "fake"
        self.audio, self.speed = audio, speed
        self._stop = threading.Event()
        self.done = threading.Event()

    def start(self, on_data):
        def run():
            step = 800  # 50 ms
            for i in range(0, self.audio.size, step):
                if self._stop.is_set():
                    return
                on_data(self.audio[i:i + step].reshape(-1, 1))
                time.sleep(0.05 / self.speed)
            self.done.set()
            while not self._stop.is_set():  # keep delivering room silence like a real microphone
                on_data(np.zeros((step, 1), np.float32))
                time.sleep(0.05 / self.speed)

        threading.Thread(target=run, daemon=True).start()

    def alive(self):
        return True

    def stop(self):
        self._stop.set()


@pytest.fixture(scope="module")
def ready_engine():
    from backend.transcriber import engine

    engine.load("cpu", "auto")
    assert engine.has_quick_draft
    return engine


def _lecture():
    gap = np.zeros(int(16000 * 2.5), np.float32)
    return np.concatenate([gap[:8000], _wav("ja"), gap, _wav("zh"), gap, _wav("en"), gap, gap])


def _record(sid, monkeypatch, audio, events=None):
    from backend import recorder as rec_mod

    cap = WavCapture(audio)
    monkeypatch.setattr(rec_mod, "open_capture", lambda kind, device_id="": cap)
    rec_mod.recorder.start(sid, "mic", "")
    assert cap.done.wait(60)
    time.sleep(4.0)  # let the last sentence end
    rec_mod.recorder.stop(wait=True)
    assert rec_mod.recorder.state == "idle"


def test_live_lecture_is_transcribed(ready_engine, monkeypatch, events):
    from backend import database as db
    from backend.settings import settings

    settings.update(compress_audio=True)
    sid = db.create_session(title="多言語の講義", language_mode="auto_cjk_en")["id"]
    _record(sid, monkeypatch, _lecture())
    segs = db.get_session(sid)["segments"]
    text = " ".join(s["text"] for s in segs)
    print("\n".join(f"[{s['start_time']:6.2f}] {s['language']} {s['text']}" for s in segs))
    assert "弁当" in text and "50円" in text  # no 「50 円」 space any more
    assert "开放时间" in text
    assert "chieftain" in text.lower() or "gold" in text.lower()
    langs = {s["language"] for s in segs}
    assert {"ja", "zh", "en"} <= langs
    starts = [s["start_time"] for s in segs]
    assert starts == sorted(starts) and starts[0] < 1.5
    assert any(e["type"] == "partial" and e.get("text") for e in events), "no live text while speaking"

    # stop → compressed in the background
    from backend import audio_store

    deadline = time.time() + 30
    while time.time() < deadline and not db.get_session_meta(sid)["audio_file"].endswith(".opus"):
        time.sleep(0.2)
    out = audio_store.compressed_path(sid)
    assert out is not None and db.get_session_meta(sid)["audio_file"] == out.name

    # continue the same note: the earlier recording is unpacked and the timeline continues after it
    first_end = max(s["end_time"] for s in segs)
    _record(sid, monkeypatch, np.concatenate([np.zeros(8000, np.float32), _wav("zh"), np.zeros(32000, np.float32)]))
    segs2 = db.get_session(sid)["segments"]
    new = [s for s in segs2 if s["id"] not in {x["id"] for x in segs}]
    assert new and min(s["start_time"] for s in new) > first_end
    print("resumed:", [(s["start_time"], s["text"]) for s in new])
    assert any("9点至下午5点" in s["text"] for s in new)


def test_file_upload_transcription(ready_engine, events):
    from starlette.testclient import TestClient

    from backend import database as db
    from backend.main import app

    path = MODELS / "sensevoice-small" / "test_wavs" / "ja.wav"
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 1)) as c:
        r = c.post("/api/transcribe/file", files={"file": ("授業 録音.wav", path.read_bytes(), "audio/wav")},
                   data={"language_mode": "auto_cjk_en"})
        assert r.status_code == 200, r.text
        job_id, sid = r.json()["job_id"], r.json()["session_id"]
        deadline = time.time() + 60
        while time.time() < deadline:
            job = c.get(f"/api/transcribe/jobs/{job_id}").json()
            if job["status"] != "processing":
                break
            time.sleep(0.2)
        assert job["status"] == "completed", job
        assert "弁当" in " ".join(s["text"] for s in db.get_session(sid)["segments"])
        hits = c.get("/api/search", params={"q": "弁当"}).json()["results"]
        assert sid in {h["session_id"] for h in hits}
        assert c.delete(f"/api/sessions/{sid}").status_code == 200
