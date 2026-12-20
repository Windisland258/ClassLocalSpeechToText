"""Engine bookkeeping (polish speed, file jobs) and the model downloader's integrity checks."""

import hashlib
import http.server
import threading

import numpy as np
import pytest

from backend import downloader
from backend.hardware import InferencePlan
from backend.transcriber import engine

from conftest import requires_model


@pytest.fixture
def fake_cpu_whisper(monkeypatch):
    monkeypatch.setattr(engine, "model", object())
    monkeypatch.setattr(engine, "_sv", object())
    monkeypatch.setattr(engine, "plan", InferencePlan("cpu", "int8", "large-v3-turbo", 8, "cpu_strong", 2))
    monkeypatch.setattr(engine, "_model_auto", True)
    monkeypatch.setattr(engine, "_polish_stats", [])
    yield
    engine._sv = None


def test_slow_cpu_polish_is_switched_off(fake_cpu_whisper, events):
    for _ in range(engine.POLISH_WINDOW - 1):
        assert engine.note_polish(4.0, 3.9) is False  # not enough evidence yet
    assert engine.note_polish(4.0, 3.9) is True
    assert engine.model is None and engine.plan.model == "sensevoice-small"
    assert any(e.get("key") == "toast.polish_disabled" for e in events)


def test_fast_cpu_polish_stays(fake_cpu_whisper):
    for _ in range(20):
        assert engine.note_polish(4.0, 1.2) is False
    assert engine.model is not None


def test_gpu_or_chosen_model_is_never_switched_off(fake_cpu_whisper, monkeypatch):
    monkeypatch.setattr(engine, "plan", InferencePlan("cuda", "float16", "large-v3-turbo", 4, "gpu_high", 5))
    for _ in range(10):
        assert engine.note_polish(2.0, 5.0) is False
    monkeypatch.setattr(engine, "plan", InferencePlan("cpu", "int8", "large-v3-turbo", 8, "cpu_strong", 2))
    monkeypatch.setattr(engine, "_model_auto", False)  # the user chose large-v3-turbo explicitly
    for _ in range(10):
        assert engine.note_polish(2.0, 5.0) is False


def test_file_job_counter():
    assert not engine.file_job_running
    engine.begin_file_job()
    engine.begin_file_job()
    engine.end_file_job()
    assert engine.file_job_running
    engine.end_file_job()
    engine.end_file_job()  # never negative
    assert not engine.file_job_running


# ------------------------------------------------------------------ downloader
class _HF(http.server.BaseHTTPRequestHandler):
    """Mimics huggingface.co: /resolve/ answers 302 + X-Linked-Etag (SHA-256), the CDN serves bytes."""

    files: dict[str, bytes] = {}
    etag: dict[str, str] = {}

    def log_message(self, *a):
        pass

    def _send(self, head: bool):
        name = self.path.rsplit("/", 1)[-1]
        if "/resolve/" in self.path:
            self.send_response(302)
            self.send_header("Location", f"/cdn/{name}")
            if name in self.etag:
                self.send_header("X-Linked-Etag", f'"{self.etag[name]}"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = self.files[name]
        rng = self.headers.get("Range")
        if rng:
            a, b = (int(x) for x in rng.split("=")[1].split("-"))
            part = data[a:b + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
        else:
            part = data
            self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(part) if rng else len(data)))
        self.end_headers()
        if not head:
            self.wfile.write(part)

    def do_HEAD(self):
        self._send(True)

    def do_GET(self):
        self._send(False)


@pytest.fixture
def hf_server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HF)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.mark.parametrize("size", [3000, 7 * 1024 * 1024 + 123])  # single request / parallel ranges
def test_download_verified(hf_server, tmp_path, size):
    data = np.random.default_rng(size).integers(0, 256, size, dtype=np.uint8).tobytes()
    _HF.files = {"model.bin": data}
    _HF.etag = {"model.bin": hashlib.sha256(data).hexdigest()}
    dst = tmp_path / "model.bin"
    downloader._download_single_file(hf_server, "org/repo", "model.bin", dst, workers=4)
    assert dst.read_bytes() == data


def test_corrupted_download_is_rejected(hf_server, tmp_path):
    data = b"x" * 5000
    _HF.files = {"model.bin": data}
    _HF.etag = {"model.bin": hashlib.sha256(b"something else").hexdigest()}
    dst = tmp_path / "model.bin"
    with pytest.raises(IOError, match="checksum"):
        downloader._download_single_file(hf_server, "org/repo", "model.bin", dst)
    assert not dst.exists() and not (tmp_path / "model.bin.part").exists()


def test_files_without_sha_still_download(hf_server, tmp_path):
    _HF.files = {"config.json": b"{}"}
    _HF.etag = {}
    dst = tmp_path / "config.json"
    downloader._download_single_file(hf_server, "org/repo", "config.json", dst)
    assert dst.read_bytes() == b"{}"


# ------------------------------------------------------------------ real model (optional)
@requires_model
def test_read_only_audio_is_accepted_by_sensevoice():
    """load_audio_file now returns a read-only view instead of a second copy."""
    from conftest import MODELS
    from backend.transcriber import DecodeOptions, LanguageTracker

    engine.load("cpu", "sensevoice-small")
    audio = engine.load_audio_file(MODELS / "sensevoice-small" / "test_wavs" / "zh.wav")
    ro = np.frombuffer(audio.astype(np.float32).tobytes(), dtype=np.float32)
    assert not ro.flags.writeable
    res = engine.quick_draft(ro, DecodeOptions(language_mode="auto_cjk_en"), LanguageTracker())
    assert res is not None and "9点至下午5点" in res.text
