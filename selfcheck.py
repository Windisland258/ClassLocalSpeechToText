"""ClassScribe self-check.

    python selfcheck.py              # imports, i18n, hardware, audio devices, VAD, exports, API server, overlay
    python selfcheck.py --audio      # + record 2 s from the default microphone and PC audio (loopback)
    python selfcheck.py --asr [wav]  # + real speech recognition with a downloaded model (uses your own audio)
    python selfcheck.py --ui         # + show the floating caption window for a few seconds

Runs against a temporary data folder, so your notes are never touched (models are shared).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
_TMP = tempfile.mkdtemp(prefix="classscribe_check_")
os.environ["CLASSSCRIBE_HOME"] = _TMP
os.environ.setdefault("CLASSSCRIBE_MODELS_DIR", str(APP_DIR / "models"))
os.environ["CLASSSCRIBE_NO_AUTOLOAD"] = "1"  # never start a model download from the self-check
sys.path.insert(0, str(HERE))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:
        pass

RESULTS: list[tuple[str, str, str]] = []


def check(name: str):
    def deco(fn):
        def run(*a, **kw):
            t0 = time.time()
            try:
                detail = fn(*a, **kw) or ""
                status = "WARN" if str(detail).startswith("WARN") else "PASS"
            except Exception as exc:
                status, detail = "FAIL", f"{type(exc).__name__}: {exc}"
                traceback.print_exc()
            RESULTS.append((status, name, f"{detail}  ({time.time() - t0:.1f}s)"))
            print(f"[{status}] {name}: {detail}", flush=True)

        return run

    return deco


@check("imports")
def c_imports():
    mods = ["numpy", "fastapi", "uvicorn", "pydantic", "docx", "zhconv", "onnxruntime", "ctranslate2", "faster_whisper"]
    missing = []
    for m in mods:
        try:
            __import__(m)
        except Exception as exc:
            missing.append(f"{m} ({exc})")
    if missing:
        raise RuntimeError("missing: " + ", ".join(missing))
    import ctranslate2
    import faster_whisper

    opt = []
    for m in ("pyaudiowpatch", "soundcard", "sounddevice", "sherpa_onnx", "tkinter"):
        try:
            __import__(m)
            opt.append(f"{m}:ok")
        except Exception:
            opt.append(f"{m}:missing")
    return f"faster-whisper {faster_whisper.__version__}, ctranslate2 {ctranslate2.__version__}, python {sys.version.split()[0]} | optional: {' '.join(opt)}"


@check("i18n language packs (zh-CN / ja-JP / en-US)")
def c_i18n():
    from backend import i18n
    from backend.config import UI_LANGUAGES

    sizes = {lang: len(i18n.load_pack(lang)) for lang in UI_LANGUAGES}
    missing = i18n.missing_keys()
    if missing:
        raise RuntimeError(f"missing keys: {json.dumps(missing, ensure_ascii=False)[:400]}")
    samples = {lang: i18n.t("rec.start", lang) for lang in UI_LANGUAGES}
    return f"{sizes} {samples} (OS language → {i18n.detect_os_language()})"


@check("hardware detection")
def c_hw():
    from backend.hardware import detect, plan_inference

    hw = detect()
    plans = {m: plan_inference(hw, m) for m in ("auto", "gpu", "cpu")}
    gpu = f"{hw.gpu_name} {hw.vram_gb} GB VRAM" if hw.cuda_devices else "no CUDA GPU"
    p = plans["auto"]
    notes = f" notes={hw.notes}" if hw.notes else ""
    return f"{hw.cpu_name} {hw.cpu_physical}C/{hw.cpu_logical}T, {hw.ram_gb} GB RAM, {gpu} → auto: {p.model} {p.device}/{p.compute_type} x{p.cpu_threads} [{p.tier}]{notes}"


@check("audio device enumeration")
def c_devices():
    from backend.audio_capture import list_devices

    d = list_devices()
    if not d["mic"] and not d["loopback"]:
        raise RuntimeError(f"no devices. backends={d['backends']}")
    mics = ", ".join(x["name"] + ("★" if x["is_default"] else "") for x in d["mic"][:4])
    loops = ", ".join(x["name"] + ("★" if x["is_default"] else "") for x in d["loopback"][:3])
    msg = f"backends={d['backends']['available']} | mic: {mics or '-'} | loopback: {loops or '-'}"
    return msg if d["loopback_supported"] else "WARN " + msg + " (PC-audio loopback unavailable)"


@check("audio capture test (2 s mic + 2 s PC audio)")
def c_capture():
    import numpy as np

    from backend.audio_capture import open_capture
    from backend.dsp import Preprocessor, level_dbfs

    out = []
    for kind in ("mic", "loopback"):
        try:
            cap = open_capture(kind, "")
        except Exception as exc:
            out.append(f"{kind}: open failed ({exc})")
            continue
        blocks: list = []
        cap.start(lambda b: blocks.append(b))
        time.sleep(2.0)
        cap.stop()
        if not blocks:
            out.append(f"{kind}: {cap.label} @{cap.rate}Hz — no data (normal for loopback if nothing is playing)")
            continue
        pre = Preprocessor(cap.rate, kind, 0.0, False, False)
        x = np.concatenate([pre.process(b) for b in blocks])
        rms, peak = level_dbfs(x)
        out.append(f"{kind}: {cap.label} via {cap.backend} @{cap.rate}Hz, {len(x)/16000:.1f}s, level {rms:.0f} dBFS")
    return " | ".join(out)


@check("Silero VAD")
def c_vad():
    import numpy as np

    from backend.vad import StreamingVAD

    v = StreamingVAD()
    probs = v.process(np.zeros(16000, dtype=np.float32))
    if v.backend != "silero":
        return f"WARN fallback energy VAD in use ({len(probs)} frames)"
    return f"silero OK ({len(probs)} frames, silence prob {max(probs):.2f})"


@check("database + exports (.txt / .md / .srt / .docx)")
def c_export():
    from backend import database as db
    from backend.exporter import export_docx, export_markdown, export_srt, export_txt

    db.init_db()
    s = db.create_session(title="selfcheck 自己診断", course="ECON")
    db.add_segment(s["id"], 0.0, 2.5, "今日はGDPとインフレ率について説明します。", "ja", 0.9)
    db.add_segment(s["id"], 2.6, 5.0, "需求曲线向右移动。", "zh", 0.9, is_starred=True)
    db.add_segment(s["id"], 5.1, 7.0, "This is the IS-LM model.", "en", 0.9)
    sess = db.get_session(s["id"])
    sizes = {}
    for lang in ("zh-CN", "ja-JP", "en-US"):
        sizes[lang] = (len(export_txt(sess, lang=lang)), len(export_markdown(sess, style="timeline", lang=lang)), len(export_docx(sess, lang=lang)))
    srt = export_srt(sess)
    assert "00:00:02,600 --> 00:00:05,000" in srt
    out = Path(_TMP) / "selfcheck.md"
    out.write_text(export_markdown(sess, style="timeline", lang="ja-JP"), encoding="utf-8")
    return f"sizes(txt, md, docx) per language: {sizes}"


@check("API server (HTTP + WebSocket)")
def c_server():
    import socket
    import urllib.request

    import uvicorn

    from backend.main import app

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/api/health", timeout=1)
            break
        except Exception:
            time.sleep(0.1)

    def get(path):
        with urllib.request.urlopen(base + path, timeout=5) as r:
            return json.loads(r.read().decode("utf-8")) if "json" in r.headers.get("content-type", "") else r.read()

    def patch(path, body):
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="PATCH", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    cfg = get("/api/config")
    html = get("/")
    assert b"app.js" in html
    switched = []
    for lang in ("ja-JP", "en-US", "zh-CN"):
        patch("/api/settings", {"ui_lang": lang})
        switched.append(get("/api/config")["ui_lang"])
    ws_ok = "skipped"
    try:
        from websockets.sync.client import connect

        with connect(f"ws://127.0.0.1:{port}/ws/events?role=check") as ws:
            first = json.loads(ws.recv(timeout=5))
            ws_ok = f"ok (first event: {first['type']})"
    except ImportError:
        pass
    server.should_exit = True
    th.join(timeout=5)
    return f"port {port}, engine={cfg['engine']['status']}, ui_lang switch {switched}, websocket {ws_ok}"


@check("floating caption window (Tk)")
def c_overlay(show_seconds: float):
    import tkinter as tk

    from backend.events import bus
    from backend.overlay import Overlay
    from backend.settings import settings

    root = tk.Tk()
    root.withdraw()
    ov = Overlay(root, {})
    if show_seconds > 0:
        ov.show()
    bus.publish("recorder", recorder={"state": "recording", "session_id": "selfcheck", "source": "mic", "elapsed": 12.0})
    bus.publish("segment", session_id="selfcheck", segment={"text": "今日はIS-LMモデルについて説明します。", "language": "ja"})
    bus.publish("segment", session_id="selfcheck", segment={"text": "需求曲线向右移动的时候，均衡价格会上升。", "language": "zh"})
    bus.publish("partial", session_id="selfcheck", text="So the multiplier effect", language="en")
    langs = []
    for lang in ("ja-JP", "en-US", "zh-CN"):
        settings.update(ui_lang=lang)
        bus.publish("ui_lang", lang=lang)
        end = time.time() + max(0.3, show_seconds / 3)
        while time.time() < end:
            root.update()
            time.sleep(0.03)
        langs.append(ov.b_source.cget("text"))
    bus.publish("recorder", recorder={"state": "idle", "session_id": None, "source": "mic", "elapsed": 0})
    root.update()
    lines = len(ov.text_labels)
    root.destroy()
    return f"created OK, {lines} caption lines rendered, source label per language: {langs}"


@check("Japanese environment (ja-JP UI, fonts, exports, Japanese paths)")
def c_japanese():
    import re

    from backend import database as db
    from backend import i18n
    from backend.exporter import export_markdown, export_txt
    from backend.settings import settings

    pack = i18n.load_pack("ja-JP")
    simplified_only = set("们这说转录识别设导时间开关结项语码标题笔记换显删复选击简数频错误认闭载进运动单为发现实应该对话请")
    leaks = [k for k, v in pack.items() if not k.startswith("glossary.placeholder") and set(v) & simplified_only]
    if leaks:
        raise RuntimeError(f"Chinese characters in Japanese UI: {leaks[:5]}")
    # files under the app must also be readable as UTF-8 on a cp932 (Shift_JIS) system
    for path in list((HERE / "locales").glob("*.json")) + list((HERE / "glossary").glob("*.txt")) + list((HERE / "frontend").rglob("*.*")):
        path.read_text(encoding="utf-8")
    settings.update(ui_lang="ja-JP")
    db.init_db()
    s = db.create_session()
    assert s["title"].startswith("講義ノート"), s["title"]
    db.add_segment(s["id"], 0, 3, "今日は需要曲線のシフトについて説明します。", "ja", 0.9, note="試験に出る")
    sess = db.get_session(s["id"])
    md, txt = export_markdown(sess, style="timeline", lang="ja-JP"), export_txt(sess, lang="ja-JP")
    assert "記録日時" in md and "メモ：試験に出る" in txt, "export headers not Japanese"
    # a Japanese folder name with spaces (typical: デスクトップ / ドキュメント)
    jp_dir = Path(_TMP) / "日本語 フォルダ" / "ノート"
    jp_dir.mkdir(parents=True)
    (jp_dir / "テスト.md").write_text(md, encoding="utf-8")
    fonts = ""
    if sys.platform == "win32":
        fdir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        have = {name: (fdir / f).exists() for name, f in (("Yu Gothic", "YuGothM.ttc"), ("Meiryo", "meiryo.ttc"), ("Microsoft YaHei", "msyh.ttc"))}
        fonts = f", fonts {have}"
        if not (have["Yu Gothic"] or have["Meiryo"]):
            return "WARN no Japanese UI font found" + fonts
    detected = i18n.detect_os_language()
    return f"{len(pack)} strings OK, title「{s['title']}」, exports in Japanese, Japanese paths OK, OS language → {detected}{fonts}"


@check("speech recognition (real model)")
def c_asr(wav: str | None):
    from backend.transcriber import DecodeOptions, LanguageTracker, engine

    path = Path(wav) if wav else next(iter(sorted((APP_DIR / "data" / "audio").glob("*.wav"), key=lambda p: p.stat().st_size)), None)
    if path is None or not path.exists():
        return "WARN no audio file to test (pass --asr path\\to\\file.wav)"
    full = engine.load_audio_file(path)
    audio = full[16000 * 30: 16000 * 50] if len(full) > 16000 * 60 else full[: 16000 * 20]
    t0 = time.time()
    engine.load("auto", "auto")
    load_s = time.time() - t0
    opts = DecodeOptions(language_mode="ja", domains=["classroom", "politics", "china_politics", "law"])
    out = [f"engine {engine.engine_label} on {engine.plan.device} [{engine.plan.tier}] loaded in {load_s:.0f}s"]
    t0 = time.time()
    fast = engine.quick_draft(audio, opts, LanguageTracker())
    out.append(f"instant: {time.time() - t0:.2f}s for {len(audio)/16000:.0f}s → {(fast.text if fast else '(none)')[:80]}")
    if engine.has_whisper:
        t0 = time.time()
        res = engine.transcribe_utterance(audio, opts, LanguageTracker())
        out.append(f"polished: {time.time() - t0:.2f}s → {(res.text if res else '(none)')[:80]}")
    if engine.has_quick_draft and len(full) > 16000 * 30:
        # whole-sentence assembly on up to 2 minutes of the recording (same code path as live recording)
        part = full[16000 * 30: 16000 * 150] if len(full) > 16000 * 160 else full[: 16000 * 120]
        sents: list[str] = []
        t0 = time.time()
        engine._transcribe_file_fast(part, len(part) / 16000, opts, lambda e, tot, r, s0, s1: r and sents.append(r.text))
        took = time.time() - t0
        frag = sum(1 for x in sents if len(x) < 6)
        out.append(f"sentences: {len(sents)} in {len(part)/16000:.0f}s audio, {frag} fragments, {took:.1f}s "
                   f"({len(part)/16000/max(took, 0.01):.0f}x realtime); e.g. 「{(max(sents, key=len) if sents else '')[:60]}」")
    return " | ".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", action="store_true")
    ap.add_argument("--asr", nargs="?", const="", default=None)
    ap.add_argument("--ui", action="store_true")
    ap.add_argument("--ja", action="store_true", help="Japanese-environment checks")
    ap.add_argument("--report", default="")
    args = ap.parse_args(argv)

    c_imports()
    c_i18n()
    c_hw()
    c_devices()
    if args.audio:
        c_capture()
    c_vad()
    c_export()
    c_server()
    c_overlay(4.0 if args.ui else 0.0)
    if args.ja:
        c_japanese()
    if args.asr is not None:
        c_asr(args.asr or None)

    fails = [r for r in RESULTS if r[0] == "FAIL"]
    summary = f"\n==== ClassScribe self-check: {len(RESULTS) - len(fails)}/{len(RESULTS)} passed ===="
    print(summary)
    report = "\n".join(f"[{s}] {n}: {d}" for s, n, d in RESULTS) + summary + "\n"
    if args.report:
        Path(args.report).write_text(report, encoding="utf-8")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
