"""Database, crash recovery, glossary, sentence assembly and DSP building blocks."""

import json
import wave

import numpy as np

from backend import database as db
from backend.config import AUDIO_DIR, RECOVERY_DIR, SAMPLE_RATE


# ------------------------------------------------------------------ database
def test_session_meta_has_no_segments():
    s = db.create_session(title="計量経済学")
    db.add_segment(s["id"], 0, 1, "こんにちは")
    meta = db.get_session_meta(s["id"])
    assert meta["title"] == "計量経済学" and "segments" not in meta
    assert db.get_session_meta("nope") is None


def test_search_across_notes_ranks_and_escapes():
    a = db.create_session(title="ミクロ経済学")
    b = db.create_session(title="マクロ経済学")
    db.add_segment(a["id"], 1, 2, "需要曲線は右下がりです。")
    db.add_segment(a["id"], 5, 6, "需要の価格弾力性を考えます。")
    db.add_segment(b["id"], 3, 4, "総需要と総供給のモデルです。")
    db.add_segment(b["id"], 7, 8, "金利は 5%_ です。", note="")
    marker = db.add_segment(b["id"], 9, 9, "需要の章", is_marker=True)
    res = db.search_segments("需要")
    assert [r["session_id"] for r in res[:2]] == [a["id"], b["id"]]  # more hits first
    assert res[0]["hits"] == 2 and res[0]["snippets"][0]["start_time"] == 1
    assert all(sn["segment_id"] != marker["id"] for r in res for sn in r["snippets"])
    assert [r["session_id"] for r in db.search_segments("5%_")] == [b["id"]]
    # % and _ are literal characters, not LIKE wildcards (unescaped, they would match every note)
    assert [r["session_id"] for r in db.search_segments("%")] == [b["id"]]
    assert [r["session_id"] for r in db.search_segments("_")] == [b["id"]]
    assert db.search_segments("   ") == []


def test_search_is_case_insensitive_and_matches_notes():
    s = db.create_session(title="Econometrics")
    db.add_segment(s["id"], 0, 1, "We estimate OLS.", note="Heteroskedasticity robust SE")
    assert db.search_segments("ols")[0]["session_id"] == s["id"]
    assert db.search_segments("heteroskedasticity")[0]["snippets"][0]["text"] == "Heteroskedasticity robust SE"


def test_delete_session_removes_every_audio_file():
    s = db.create_session(title="del")
    sid = s["id"]
    for name in (f"{sid}.wav", f"{sid}.opus", f"{sid}_source.mp3", f"{sid}.old123.wav"):
        (AUDIO_DIR / name).write_bytes(b"x")
    db.update_session(sid, audio_file=f"{sid}.opus")
    other = AUDIO_DIR / "someoneelse.wav"
    other.write_bytes(b"x")
    assert db.delete_session(sid)
    assert not list(AUDIO_DIR.glob(f"{sid}*"))
    assert other.exists()
    other.unlink()


# ------------------------------------------------------------------ recovery
def test_wav_appender_survives_power_cut(tmp_path):
    from backend.recovery import WavAppender, repair_wav

    p = tmp_path / "a.wav"
    w = WavAppender(p, sync_interval=0)
    w.write((np.zeros(1600, dtype="<i2")).tobytes())
    w.f.flush()
    # simulate a power cut: more audio reached the disk, header still says 1600 samples
    with open(p, "ab") as f:
        f.write(np.ones(800, dtype="<i2").tobytes())
    w.f.close()
    assert repair_wav(p)
    with wave.open(str(p)) as r:
        assert r.getnframes() == 2400
    w2 = WavAppender(p)  # continuing the same note appends
    assert w2.samples == 2400
    w2.close()


def test_recovery_keeps_polished_version(events):
    from backend.recovery import ACTIVE_MARKER, recover_on_startup

    s = db.create_session(title="停電テスト")
    sid = s["id"]
    lines = [
        {"id": "seg1", "start_time": 0, "end_time": 2, "text": "えーと発展途両国", "language": "ja", "confidence": 0.6},
        {"id": "seg1", "start_time": 0, "end_time": 2, "text": "発展途上国の話です。", "language": "ja", "confidence": 0.9},
        {"id": "seg2", "start_time": 3, "end_time": 4, "text": "次の文。", "language": "ja", "confidence": 0.6},
    ]
    (RECOVERY_DIR / f"{sid}.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n{torn", encoding="utf-8")
    ACTIVE_MARKER.write_text(json.dumps({"session_id": sid}), encoding="utf-8")
    summary = recover_on_startup()
    assert summary["restored"] == 2
    texts = [x["text"] for x in db.get_session(sid)["segments"]]
    assert texts == ["発展途上国の話です。", "次の文。"]
    assert not ACTIVE_MARKER.exists()


# ------------------------------------------------------------------ glossary
def test_glossary_fuzzy_fix_and_cache_invalidation():
    from backend.glossary import glossary

    assert glossary.fuzzy_fix("発展途両国への援助", ["politics", "macro", "micro", "finance", "business", "law", "china_politics", "econometrics", "classroom"], "ja") == "発展途上国への援助"
    assert glossary.fuzzy_fix("文化財革命が始まった", ["china_politics"], "ja") == "文化大革命が始まった"
    glossary.save_custom("人民公社\n")
    assert glossary.fuzzy_fix("人金公社の制度", [], "ja") == "人民公社の制度"
    # same number of custom terms, different term: v0.68 kept using the old one
    glossary.save_custom("国家計画\n")
    assert glossary.fuzzy_fix("国家計面の話", [], "ja") == "国家計画の話"
    assert glossary.fuzzy_fix("人金公社の制度", [], "ja") == "人金公社の制度"
    glossary.save_custom("発展途両国 => 発展途上国\n")
    assert glossary.apply_rules("発展途両国") == "発展途上国"
    glossary.save_custom("")


# ------------------------------------------------------------------ sentences
def test_audio_ring_wraps():
    from backend.sentences import AudioRing

    ring = AudioRing(1.0)
    ring.reset(1000)
    x = np.arange(SAMPLE_RATE * 1.5, dtype=np.float32)
    ring.append(x)
    end = 1000 + x.size
    got = ring.get(end - 100, end)
    assert np.array_equal(got, x[-100:])
    assert ring.get(1000, 1100) is None  # overwritten


def test_sentence_assembler_waits_for_end():
    from backend.sentences import Chunk, SentenceAssembler

    texts = iter(["発展途上国は", "発展途上国は援助を受けています。"])
    asm = SentenceAssembler(lambda a, r: (next(texts), "ja", 0.6), None, hold=1.0, hold_cont=3.0)
    c1 = Chunk(np.zeros(SAMPLE_RATE, np.float32), 0, SAMPLE_RATE, 0.9)
    assert asm.add(c1) == [] and asm.state == "cont"
    assert asm.tick(SAMPLE_RATE * 3, False) == []  # 2 s pause after 「は」: keep waiting
    c2 = Chunk(np.zeros(SAMPLE_RATE, np.float32), SAMPLE_RATE * 3, SAMPLE_RATE * 4, 0.9)
    done = asm.add(c2)
    assert len(done) == 1 and done[0].text.endswith("ています。")


# ------------------------------------------------------------------ dsp
def test_resampler_keeps_pitch_and_length():
    from backend.dsp import StreamResampler

    sr_in = 48000
    t = np.arange(sr_in * 2) / sr_in
    x = np.sin(2 * np.pi * 440 * t).astype(np.float32)
    rs = StreamResampler(sr_in)
    y = np.concatenate([rs.process(x[i:i + 2400]) for i in range(0, x.size, 2400)])
    assert abs(y.size - 32000) <= 2
    spec = np.abs(np.fft.rfft(y[2000:18000]))
    peak_hz = np.argmax(spec) * SAMPLE_RATE / 16000
    assert abs(peak_hz - 440) < 3


def test_level_meter():
    from backend.dsp import level_dbfs

    rms, peak = level_dbfs(np.full(1000, 0.5, np.float32))
    assert abs(rms - (-6.02)) < 0.1 and abs(peak - (-6.02)) < 0.1
    assert level_dbfs(np.zeros(0, np.float32)) == (-90.0, -90.0)
