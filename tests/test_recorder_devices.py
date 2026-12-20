"""Recording keeps going when the audio device disappears, comes back or the Windows default changes."""

import threading
import time
import wave

import numpy as np
import pytest

from backend import database as db
from backend import recorder as rec_mod
from backend.config import AUDIO_DIR, SAMPLE_RATE
from backend.settings import settings
from backend.transcriber import engine


class FakeCapture:
    """Delivers 50 ms blocks of quiet room noise at 48 kHz in real time, like a WASAPI device."""

    def __init__(self, name: str):
        self.rate = 48000
        self.label = name
        self.backend = "fake"
        self._alive = True
        self.deliver = True
        self._stop = threading.Event()
        self._t = None

    def start(self, on_data):
        def run():
            rng = np.random.default_rng(0)
            nxt = time.monotonic()
            while not self._stop.is_set():
                if self.deliver and self._alive:
                    on_data((rng.standard_normal((2400, 1)) * 1e-4).astype(np.float32))
                nxt += 0.05
                time.sleep(max(0.0, nxt - time.monotonic()))

        self._t = threading.Thread(target=run, daemon=True)
        self._t.start()

    def alive(self):
        return self._alive

    def stop(self):
        self._stop.set()


class Devices:
    """Stands in for the OS: which device is the default, which can be opened."""

    def __init__(self):
        self.default = "Speakers (Realtek)"
        self.unplugged = False
        self.opened: list[FakeCapture] = []

    def open_capture(self, kind, device_id=""):
        if self.unplugged:
            raise rec_mod.CaptureError("no_device")
        cap = FakeCapture(device_id.split("::", 1)[-1] if device_id else self.default)
        self.opened.append(cap)
        return cap

    def default_name(self, kind):
        return self.default


@pytest.fixture
def devices(monkeypatch):
    d = Devices()
    monkeypatch.setattr(rec_mod, "open_capture", d.open_capture)
    monkeypatch.setattr(rec_mod, "default_device_name", d.default_name)
    monkeypatch.setattr(rec_mod, "DEVICE_CHECK_SEC", 0.2)
    monkeypatch.setattr(rec_mod, "MIC_STALL_SEC", 0.6)
    monkeypatch.setattr(engine, "reload_async", lambda *a, **k: None)
    old = settings.get("compress_audio")
    settings.update(compress_audio=False)
    yield d
    if rec_mod.recorder.state != "idle":
        rec_mod.recorder.stop(wait=True)
    settings.update(compress_audio=old)


def _wait(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _toasts(events, key):
    return [e for e in events if e["type"] == "toast" and e.get("key") == key]


def _wav_seconds(sid):
    with wave.open(str(AUDIO_DIR / f"{sid}.wav")) as w:
        return w.getnframes() / SAMPLE_RATE


def test_lost_stream_is_reopened(devices, events):
    sid = db.create_session(title="t")["id"]
    r = rec_mod.recorder
    r.start(sid, "loopback", "")
    assert _wait(lambda: len(devices.opened) == 1)
    devices.opened[0]._alive = False  # driver stopped the stream (unplugged USB headset, driver reset)
    assert _wait(lambda: len(devices.opened) == 2), "stream was not reopened"
    assert _wait(lambda: _toasts(events, "toast.device_reconnected"))
    r.stop(wait=True)
    assert r.state == "idle"


def test_unplugged_device_retries_until_it_is_back(devices, events):
    sid = db.create_session(title="t")["id"]
    r = rec_mod.recorder
    r.start(sid, "mic", "")
    t0 = time.monotonic()
    devices.unplugged = True
    devices.opened[0]._alive = False
    assert _wait(lambda: _toasts(events, "toast.device_lost"))
    assert r.status()["reconnecting"] is True
    time.sleep(1.0)
    assert len(_toasts(events, "toast.device_lost")) == 1  # told once, not every 2 s
    devices.unplugged = False
    assert _wait(lambda: _toasts(events, "toast.device_reconnected"))
    assert r.status()["reconnecting"] is False
    time.sleep(0.5)
    r.stop(wait=True)
    elapsed = time.monotonic() - t0
    # the timeline kept running through the outage (silence was recorded, timestamps stay aligned)
    assert abs(_wav_seconds(sid) - elapsed) < 0.8


def test_mic_that_stops_delivering_is_reopened(devices, events):
    sid = db.create_session(title="t")["id"]
    r = rec_mod.recorder
    r.start(sid, "mic", "")
    devices.opened[0].deliver = False  # stream "alive" but silent: WASAPI mic should never do this
    assert _wait(lambda: len(devices.opened) >= 2)
    r.stop(wait=True)


def test_follows_windows_default_device(devices, events):
    sid = db.create_session(title="t")["id"]
    r = rec_mod.recorder
    r.start(sid, "loopback", "")
    assert r.device_label == "Speakers (Realtek)"
    devices.default = "Headphones (USB)"  # headphones plugged in during a Zoom lecture
    assert _wait(lambda: r.device_label == "Headphones (USB)"), "did not follow the new default device"
    assert _toasts(events, "toast.device_switched")
    r.stop(wait=True)


def test_chosen_device_is_not_switched(devices, events):
    sid = db.create_session(title="t")["id"]
    r = rec_mod.recorder
    r.start(sid, "loopback", "fake::Monitor (HDMI)")
    devices.default = "Headphones (USB)"
    time.sleep(0.8)
    assert len(devices.opened) == 1 and r.device_label == "Monitor (HDMI)"
    r.stop(wait=True)


def test_recording_refused_while_a_file_is_transcribed(devices):
    sid = db.create_session(title="t")["id"]
    engine.begin_file_job()
    try:
        with pytest.raises(RuntimeError, match="file_job_running"):
            rec_mod.recorder.start(sid, "mic", "")
    finally:
        engine.end_file_job()
    rec_mod.recorder.start(sid, "mic", "")
    assert rec_mod.recorder.state == "recording"
    rec_mod.recorder.stop(wait=True)


def test_api_maps_refusal_to_message(devices):
    from starlette.testclient import TestClient

    from backend.main import app

    sid = db.create_session(title="t")["id"]
    engine.begin_file_job()
    try:
        with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 1)) as c:
            r = c.post("/api/recorder/start", json={"session_id": sid, "source": "mic"})
            assert r.status_code == 409 and r.json()["detail"]["key"] == "error.file_job_running"
            r = c.post("/api/recorder/source", json={"source": "bogus"})
            assert r.status_code == 400 and r.json()["detail"]["key"] == "error.bad_source"
    finally:
        engine.end_file_job()


def test_unrecoverable_recording_is_never_overwritten(devices):
    from backend.config import AUDIO_DIR

    sid = db.create_session(title="t")["id"]
    broken = AUDIO_DIR / f"{sid}.opus"
    broken.write_bytes(b"OggS not really an opus file")
    db.update_session(sid, audio_file=broken.name)
    with pytest.raises(RuntimeError, match="audio_restore_failed"):
        rec_mod.recorder.start(sid, "mic", "")
    assert rec_mod.recorder.state == "idle" and rec_mod.recorder.session_id is None
    assert broken.read_bytes() == b"OggS not really an opus file"
    assert not (AUDIO_DIR / f"{sid}.wav").exists()
