"""Recordings are compressed after stopping and unpacked again when a note is continued."""

import wave

import numpy as np

from backend import audio_store
from backend import database as db
from backend.config import AUDIO_DIR, SAMPLE_RATE


def _speechlike(seconds: float) -> np.ndarray:
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    x = 0.3 * np.sin(2 * np.pi * 220 * t) * (0.5 + 0.5 * np.sin(2 * np.pi * 3 * t))
    return (x * 32767).astype("<i2")


def _make_note_with_wav(seconds: float = 12.0):
    s = db.create_session(title="録音テスト")
    sid = s["id"]
    with wave.open(str(AUDIO_DIR / f"{sid}.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(_speechlike(seconds).tobytes())
    db.update_session(sid, audio_file=f"{sid}.wav")
    return sid


def test_compress_replaces_wav_with_opus(events):
    sid = _make_note_with_wav(12.0)
    wav = AUDIO_DIR / f"{sid}.wav"
    before = wav.stat().st_size
    out = audio_store.compress_now(sid)
    assert out is not None and out.suffix == ".opus" and out.exists()
    assert not wav.exists()
    assert db.get_session_meta(sid)["audio_file"] == out.name
    assert out.stat().st_size < before / 4
    assert abs(audio_store._decoded_seconds(out) - 12.0) < 0.1
    ev = [e for e in events if e["type"] == "audio_compressed"]
    assert ev and ev[0]["audio_file"] == out.name
    assert audio_store.media_type(out) == "audio/ogg"


def test_restore_gives_back_the_same_length():
    sid = _make_note_with_wav(7.5)
    audio_store.compress_now(sid)
    assert audio_store.restore_wav(sid)
    with wave.open(str(AUDIO_DIR / f"{sid}.wav")) as w:
        assert w.getframerate() == SAMPLE_RATE and w.getnchannels() == 1
        assert abs(w.getnframes() - 7.5 * SAMPLE_RATE) < SAMPLE_RATE * 0.05


def test_flac_fallback_when_no_opus(monkeypatch):
    monkeypatch.setattr(audio_store, "_encoder", lambda: ("flac", "flac", ".flac"))
    sid = _make_note_with_wav(3.0)
    out = audio_store.compress_now(sid)
    assert out.suffix == ".flac" and audio_store.media_type(out) == "audio/flac"
    assert audio_store.restore_wav(sid)
    with wave.open(str(AUDIO_DIR / f"{sid}.wav")) as w:
        restored = np.frombuffer(w.readframes(w.getnframes()), "<i2")
    assert np.array_equal(restored, _speechlike(3.0))  # lossless


def test_no_encoder_keeps_wav(monkeypatch):
    monkeypatch.setattr(audio_store, "_encoder", lambda: None)
    sid = _make_note_with_wav(2.0)
    assert audio_store.compress_now(sid) is None
    assert (AUDIO_DIR / f"{sid}.wav").exists()


def test_uploaded_source_and_active_recording_are_left_alone():
    from backend.recovery import ACTIVE_MARKER

    sid = _make_note_with_wav(2.0)
    db.update_session(sid, audio_file=f"{sid}_source.mp3")
    assert audio_store.compress_now(sid) is None
    sid2 = _make_note_with_wav(2.0)
    ACTIVE_MARKER.write_text('{"session_id": "%s"}' % sid2, encoding="utf-8")
    try:
        assert audio_store.compress_now(sid2) is None
    finally:
        ACTIVE_MARKER.unlink()


def test_cancel_stops_a_running_compression():
    import threading

    sid = _make_note_with_wav(30.0)
    cancel = threading.Event()
    cancel.set()
    assert audio_store.compress_now(sid, cancel) is None
    assert (AUDIO_DIR / f"{sid}.wav").exists()
    assert not list(AUDIO_DIR.glob(f"{sid}*.part"))


def test_startup_sweep_removes_replaced_wav():
    sid = _make_note_with_wav(2.0)
    out = audio_store.compress_now(sid)
    (AUDIO_DIR / f"{sid}.wav").write_bytes(b"left over because it was open in the player")
    (AUDIO_DIR / "abc.opus.part").write_bytes(b"half")
    audio_store.startup_sweep()
    assert not (AUDIO_DIR / f"{sid}.wav").exists() and out.exists()
    assert not (AUDIO_DIR / "abc.opus.part").exists()


def test_storage_summary_and_compress_all(events):
    import time

    ids = [_make_note_with_wav(2.0) for _ in range(2)]
    s = audio_store.storage_summary()
    assert s["compressible"] >= 2 and s["encoder"] == "opus"
    assert audio_store.compress_all_async() >= 2
    deadline = time.time() + 30
    while time.time() < deadline and not any(e["type"] == "audio_storage" for e in events):
        time.sleep(0.1)
    for sid in ids:
        assert db.get_session_meta(sid)["audio_file"].endswith(".opus")


def test_audio_endpoint_serves_opus_with_type():
    from starlette.testclient import TestClient

    from backend.main import app

    sid = _make_note_with_wav(2.0)
    out = audio_store.compress_now(sid)
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 1)) as c:
        r = c.get(f"/api/audio/file/{out.name}")
        assert r.status_code == 200 and r.headers["content-type"] == "audio/ogg"


def _encode_m4a(src_wav, dst):
    """A phone-style AAC .m4a lecture recording, made with PyAV."""
    import av

    with wave.open(str(src_wav)) as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), "<i2")
        rate = w.getframerate()
    out = av.open(str(dst), "w", format="mp4")
    st = out.add_stream("aac", rate=44100)
    st.codec_context.layout = "stereo"
    res = av.AudioResampler(format="fltp", layout="stereo", rate=44100)
    frame = av.AudioFrame.from_ndarray(pcm.reshape(1, -1), format="s16", layout="mono")
    frame.sample_rate = rate
    for f in res.resample(frame) + res.resample(None):
        for pkt in st.encode(f):
            out.mux(pkt)
    for pkt in st.encode(None):
        out.mux(pkt)
    out.close()


def test_decode_without_system_ffmpeg(monkeypatch, tmp_path):
    """faster-whisper 1.2 + PyAV 19 broke decoding on PCs without ffmpeg (TypeError: metadata_errors)."""
    from backend import transcriber
    from backend.transcriber import engine

    monkeypatch.setattr(transcriber.shutil, "which", lambda name: None)  # like a fresh Windows PC
    sid = _make_note_with_wav(3.0)
    wav = AUDIO_DIR / f"{sid}.wav"
    m4a = tmp_path / "授業 録音.m4a"
    _encode_m4a(wav, m4a)
    def check(path):
        x = engine.load_audio_file(path)
        assert x.dtype == np.float32 and abs(x.size / SAMPLE_RATE - 3.0) < 0.1, path
        assert 0.05 < float(np.abs(x).max()) <= 1.0

    check(wav)
    check(m4a)
    check(audio_store.compress_now(sid))  # .opus (replaces the WAV)
