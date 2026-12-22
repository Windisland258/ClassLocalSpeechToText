"""PortAudio must never be initialised / terminated by two threads at once (access violation on Windows)."""

import sys
import threading
import time
import types

import numpy as np
import pytest

from backend import audio_capture as ac


@pytest.fixture
def fake_pa(monkeypatch):
    """A pyaudiowpatch stand-in that records overlapping native calls."""
    state = types.SimpleNamespace(busy=0, overlaps=0, live=0, guard=threading.Lock())

    def native():
        with state.guard:
            state.busy += 1
            if state.busy > 1:
                state.overlaps += 1
        time.sleep(0.002)
        with state.guard:
            state.busy -= 1

    class Stream:
        def __init__(self, cb):
            self.cb, self.on = cb, False

        def start_stream(self):
            native()
            self.on = True
            self.cb(np.zeros(512, np.float32).tobytes(), 256, None, 0)

        def is_active(self):
            return self.on

        def stop_stream(self):
            native()
            self.on = False

        def close(self):
            native()

    devs = [
        {"index": 0, "name": "Mic", "hostApi": 0, "maxInputChannels": 2, "defaultSampleRate": 48000},
        {"index": 1, "name": "Speakers [Loopback]", "hostApi": 0, "maxInputChannels": 2, "defaultSampleRate": 48000, "isLoopbackDevice": True},
    ]

    class PyAudio:
        def __init__(self):
            native()
            state.live += 1

        def terminate(self):
            native()
            state.live -= 1

        def get_host_api_info_by_type(self, _t):
            native()
            return {"index": 0, "defaultInputDevice": 0, "defaultOutputDevice": 1}

        def get_device_count(self):
            return len(devs)

        def get_device_info_by_index(self, i):
            return devs[i]

        def get_default_wasapi_loopback(self):
            return devs[1]

        def open(self, stream_callback=None, **_kw):
            native()
            return Stream(stream_callback)

    mod = types.SimpleNamespace(PyAudio=PyAudio, paWASAPI=13, paFloat32=1, paContinue=0)
    monkeypatch.setitem(sys.modules, "pyaudiowpatch", mod)
    monkeypatch.setattr(ac, "_BACKEND_CLASSES", [ac._PyAudioWPatchBackend])
    monkeypatch.setattr(ac, "_backends_cache", None)
    return state


def _together(*jobs):
    errors, gate = [], threading.Barrier(len(jobs))

    def run(job):
        gate.wait()
        try:
            job()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    ts = [threading.Thread(target=run, args=(j,)) for j in jobs]
    [t.start() for t in ts]
    [t.join(20) for t in ts]
    assert not any(t.is_alive() for t in ts), "deadlock"
    assert not errors, errors


def test_parallel_device_lists_take_turns(fake_pa):
    results = []
    _together(*[lambda: results.append(ac.list_devices())] * 8)
    assert fake_pa.overlaps == 0 and fake_pa.live == 0
    assert len(results) == 8 and all(r["mic"] and r["loopback"] for r in results)


def test_device_list_while_recording_starts_and_stops(fake_pa):
    got = []

    def record():
        for _ in range(5):
            s = ac.open_capture("mic")
            s.start(got.append)
            assert s.alive()
            s.stop()

    _together(record, record, ac.list_devices, ac.list_devices, ac.list_devices)
    assert fake_pa.overlaps == 0 and fake_pa.live == 0 and len(got) == 10
