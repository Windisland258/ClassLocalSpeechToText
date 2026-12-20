"""FastAPI backend for ClassScribe (课堂语记).

The browser/app window is only a *viewer and remote control*: audio capture, VAD and ASR run in backend
threads (see recorder.py), so the UI can be minimised, hidden or closed without stopping a recording.
All live updates are pushed through one WebSocket: /ws/events.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import audio_store
from . import database as db
from .audio_capture import CaptureError, list_devices
from .config import APP_VERSION, AUDIO_DIR, FRONTEND_DIR, LANGUAGE_MODES, LOG_DIR, UI_LANGUAGES, WHISPER_MODELS
from .downloader import is_model_downloaded
from .events import bus
from .exporter import export_docx, export_markdown, export_srt, export_txt
from .glossary import clean_topic, glossary
from .i18n import current_language, load_pack, t
from .recorder import recorder
from .recovery import recover_on_startup
from .security import GuardMiddleware
from .settings import settings
from .transcriber import DecodeOptions, engine

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(name)s: %(message)s")
try:
    _fh = RotatingFileHandler(LOG_DIR / "classscribe.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(name)s %(threadName)s: %(message)s"))
    logging.getLogger().addHandler(_fh)
except OSError:
    pass
logger = logging.getLogger("classscribe.api")

@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    current_language()  # resolves OS language on first run
    try:
        summary = recover_on_startup()
        if summary:
            bus.publish("recovered", sticky=True, **summary)
    except Exception:
        logger.exception("Recovery check failed")
    try:
        audio_store.startup_sweep()  # finish compressions / deletions an earlier run could not complete
    except Exception:
        logger.exception("Audio sweep failed")
    if not os.environ.get("CLASSSCRIBE_NO_AUTOLOAD"):
        engine.reload_async(settings.get("compute_mode"), settings.get("model"))
    bus.publish("recorder", sticky=True, recorder=recorder.status())
    yield
    if recorder.state in ("recording", "paused"):
        recorder.stop(wait=True)


app = FastAPI(title="ClassScribe", version=APP_VERSION, lifespan=lifespan)
app.add_middleware(GuardMiddleware)  # Host / Origin / LAN access-code checks for HTTP and WebSocket (security.py)

def _broadcast_settings(changed: dict[str, Any], all_settings: dict[str, Any]) -> None:
    if "ui_lang" in changed:
        bus.publish("ui_lang", sticky=True, lang=changed["ui_lang"])
    bus.publish("settings", settings=all_settings, changed=list(changed))


settings.on_change(_broadcast_settings)

# Hooks the desktop launcher installs (open overlay / bring main window / quit). Empty in web mode.
desktop_hooks: dict[str, Any] = {}
file_jobs: dict[str, dict[str, Any]] = {}
FILE_JOB_KEEP_SEC = 3600  # finished jobs are forgotten after an hour


def _prune_jobs() -> None:
    now = time.time()
    for jid in [j for j, job in file_jobs.items() if job["status"] != "processing" and now - job.get("finished_at", now) > FILE_JOB_KEEP_SEC]:
        file_jobs.pop(jid, None)


class SessionCreate(BaseModel):
    title: str = ""
    course: str = ""
    language_mode: str | None = None


class SessionUpdate(BaseModel):
    title: str | None = None
    course: str | None = None
    language_mode: str | None = None


class SegmentCreate(BaseModel):
    start_time: float = 0.0
    end_time: float = 0.0
    text: str
    language: str = "auto"
    is_starred: bool = False
    is_marker: bool = False
    note: str = ""


class SegmentUpdate(BaseModel):
    text: str | None = None
    language: str | None = None
    is_starred: bool | None = None
    note: str | None = None


class RecorderStart(BaseModel):
    session_id: str
    source: str | None = None
    device_id: str | None = None


class RecorderSwitch(BaseModel):
    source: str
    device_id: str | None = None


class EngineReload(BaseModel):
    compute_mode: str | None = None
    model: str | None = None


class GlossaryBody(BaseModel):
    text: str


def _err(key: str, status: int = 400, **params: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"key": key, "params": params, "message": t(key, **params)})


# ------------------------------------------------------------------ system


@app.get("/api/health")
async def health() -> dict[str, Any]:
    # Open to everyone (liveness probe): no session ids or note content here. Details: /api/config.
    return {"ok": True, "app": "ClassScribe", "version": APP_VERSION, "ffmpeg": shutil.which("ffmpeg") is not None}


@app.get("/api/config")
async def get_config() -> dict[str, Any]:
    return {
        "version": APP_VERSION,
        "engine": engine.info,
        "models": [{**m, "downloaded": is_model_downloaded(m["id"])} for m in WHISPER_MODELS],
        "language_modes": LANGUAGE_MODES,
        "ui_languages": UI_LANGUAGES,
        "ui_lang": current_language(),
        "settings": settings.all(),
        "glossary_domains": glossary.domains(),
        "recorder": recorder.status(),
        "desktop": bool(desktop_hooks),
    }


@app.get("/api/i18n/{lang}")
async def get_i18n(lang: str) -> JSONResponse:
    if lang not in UI_LANGUAGES:
        raise HTTPException(404, "unknown language")
    return JSONResponse(load_pack(lang))


@app.get("/api/settings")
async def get_settings() -> dict[str, Any]:
    return settings.all()


@app.patch("/api/settings")
async def patch_settings(body: dict[str, Any]) -> dict[str, Any]:
    changed = settings.update(**body)
    if {"compute_mode", "model"} & changed.keys():
        if recorder.state in ("recording", "paused"):
            bus.publish("toast", level="info", key="toast.engine_reload_after_stop")
        else:
            engine.reload_async(settings.get("compute_mode"), settings.get("model"))
    return {"settings": settings.all(), "changed": list(changed)}


@app.get("/api/hardware")
async def get_hardware(refresh: bool = False) -> dict[str, Any]:
    from .hardware import plan_inference

    hw = await asyncio.to_thread(engine.hardware, refresh)
    return {
        "hardware": hw.to_dict(),
        "plans": {mode: plan_inference(hw, mode, settings.get("model")).to_dict() for mode in ("auto", "gpu", "cpu")},
        "engine": engine.info,
    }


@app.post("/api/engine/reload")
async def reload_engine(body: EngineReload) -> dict[str, Any]:
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    if updates:
        settings.update(**updates)
    if recorder.state in ("recording", "paused"):
        raise _err("error.stop_recording_first", 409)
    engine.reload_async(settings.get("compute_mode"), settings.get("model"))
    return {"ok": True}


# ------------------------------------------------------------------ audio / recorder


@app.get("/api/audio/devices")
async def api_devices() -> dict[str, Any]:
    return await asyncio.to_thread(list_devices)


@app.get("/api/recorder")
async def api_recorder_state() -> dict[str, Any]:
    return recorder.status()


def _recorder_call(fn, *args, **kwargs) -> dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except CaptureError as exc:
        raise _err("error.capture_failed", 500, error=str(exc)[:200])
    except ValueError as exc:
        raise _err(f"error.{exc}", 400)
    except RuntimeError as exc:
        raise _err(f"error.{exc}", 409)
    except Exception as exc:
        raise _err("error.capture_failed", 500, error=str(exc)[:200])


@app.post("/api/recorder/start")
async def api_recorder_start(body: RecorderStart) -> dict[str, Any]:
    return await asyncio.to_thread(_recorder_call, recorder.start, body.session_id, body.source, body.device_id)


@app.post("/api/recorder/pause")
async def api_recorder_pause() -> dict[str, Any]:
    return await asyncio.to_thread(_recorder_call, recorder.pause)


@app.post("/api/recorder/resume")
async def api_recorder_resume() -> dict[str, Any]:
    return await asyncio.to_thread(_recorder_call, recorder.resume)


@app.post("/api/recorder/stop")
async def api_recorder_stop() -> dict[str, Any]:
    return await asyncio.to_thread(_recorder_call, recorder.stop)


@app.post("/api/recorder/flush")
async def api_recorder_flush() -> dict[str, Any]:
    recorder.flush()
    return recorder.status()


@app.post("/api/recorder/source")
async def api_recorder_source(body: RecorderSwitch) -> dict[str, Any]:
    if body.device_id is not None:
        settings.update(**{("mic_device" if body.source == "mic" else "loopback_device"): body.device_id})
    return await asyncio.to_thread(_recorder_call, recorder.switch_source, body.source, body.device_id)


# ------------------------------------------------------------------ desktop window helpers


@app.post("/api/app/overlay")
async def api_overlay(show: bool = True) -> dict[str, Any]:
    hook = desktop_hooks.get("overlay")
    if not hook:
        raise _err("error.desktop_only", 400)
    hook(show)
    return {"ok": True}


@app.post("/api/app/open_main")
async def api_open_main() -> dict[str, Any]:
    """A second launch of ClassScribe.exe asks the running instance to show its main window."""
    hook = desktop_hooks.get("open_main")
    if not hook:
        raise _err("error.desktop_only", 400)
    await asyncio.to_thread(hook)
    return {"ok": True}


# ------------------------------------------------------------------ glossary


@app.get("/api/glossary")
async def api_glossary() -> dict[str, Any]:
    return {"domains": glossary.domains(), "custom": glossary.custom_text(), "selected": settings.get("glossary_domains")}


@app.get("/api/glossary/domain/{domain}")
async def api_glossary_domain(domain: str) -> list[dict[str, str]]:
    return [{"zh": x.zh, "ja": x.ja, "en": x.en} for x in glossary.domain_terms(domain)]


@app.put("/api/glossary/custom")
async def api_glossary_save(body: GlossaryBody) -> dict[str, Any]:
    return glossary.save_custom(body.text)


@app.post("/api/glossary/import")
async def api_glossary_import(file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await file.read()
    for enc in ("utf-8-sig", "utf-16", "cp932", "gbk"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise _err("error.glossary_encoding")
    merged = (glossary.custom_text().rstrip() + "\n" + text.strip() + "\n").lstrip()
    res = glossary.save_custom(merged)
    return {**res, "custom": merged}


# ------------------------------------------------------------------ sessions / segments


@app.get("/api/sessions")
async def api_list_sessions() -> list[dict[str, Any]]:
    return db.list_sessions()


@app.post("/api/sessions")
async def api_create_session(req: SessionCreate) -> dict[str, Any]:
    return db.create_session(
        title=req.title,
        course=req.course,
        language_mode=req.language_mode or settings.get("language_mode"),
        model_name=engine.info.get("model") or "",
    )


@app.get("/api/sessions/{session_id}")
async def api_get_session(session_id: str) -> dict[str, Any]:
    sess = db.get_session(session_id)
    if not sess:
        raise _err("error.session_not_found", 404)
    return sess


@app.patch("/api/sessions/{session_id}")
async def api_update_session(session_id: str, req: SessionUpdate) -> dict[str, Any]:
    if req.language_mode and req.language_mode not in LANGUAGE_MODES:
        raise _err("error.bad_request")
    sess = db.update_session(session_id, **req.model_dump())
    if not sess:
        raise _err("error.session_not_found", 404)
    if req.language_mode:
        settings.update(language_mode=req.language_mode)
    return sess


@app.delete("/api/sessions/{session_id}")
async def api_delete_session(session_id: str) -> dict[str, Any]:
    if recorder.session_id == session_id and recorder.state != "idle":
        raise _err("error.stop_recording_first", 409)
    if not db.delete_session(session_id):
        raise _err("error.session_not_found", 404)
    return {"ok": True}


@app.post("/api/sessions/{session_id}/segments")
async def api_add_segment(session_id: str, req: SegmentCreate) -> dict[str, Any]:
    if not db.get_session_meta(session_id):
        raise _err("error.session_not_found", 404)
    seg = db.add_segment(
        session_id=session_id,
        start_time=req.start_time,
        end_time=req.end_time,
        text=req.text,
        language=req.language,
        is_starred=req.is_starred,
        is_marker=req.is_marker,
        note=req.note,
    )
    bus.publish("segment", session_id=session_id, segment=seg)
    return seg


@app.patch("/api/segments/{segment_id}")
async def api_update_segment(segment_id: str, req: SegmentUpdate) -> dict[str, Any]:
    seg = db.update_segment(segment_id, **req.model_dump())
    if not seg:
        raise _err("error.segment_not_found", 404)
    bus.publish("segment_updated", session_id=seg["session_id"], segment=seg)
    return seg


@app.delete("/api/segments/{segment_id}")
async def api_delete_segment(segment_id: str) -> dict[str, Any]:
    if not db.delete_segment(segment_id):
        raise _err("error.segment_not_found", 404)
    return {"ok": True}


@app.get("/api/audio/file/{filename}")
async def api_get_audio(filename: str) -> FileResponse:
    path = AUDIO_DIR / Path(filename).name
    if not path.exists():
        raise _err("error.audio_not_found", 404)
    return FileResponse(path, media_type=audio_store.media_type(path))


@app.get("/api/audio/storage")
async def api_audio_storage() -> dict[str, Any]:
    return await asyncio.to_thread(audio_store.storage_summary)


@app.post("/api/audio/compress_all")
async def api_audio_compress_all() -> dict[str, Any]:
    """Compress the recordings of earlier notes (Settings → Audio). Runs in the background."""
    return {"queued": audio_store.compress_all_async()}


@app.get("/api/search")
async def api_search(q: str = Query("", max_length=100), limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    """Full-text search across all notes (sentence text and notes)."""
    q = q.strip()
    if not q:
        return {"q": q, "results": []}
    return {"q": q, "results": await asyncio.to_thread(db.search_segments, q, limit)}


# ------------------------------------------------------------------ export


@app.get("/api/sessions/{session_id}/export")
async def api_export_session(
    session_id: str,
    fmt: str = Query("md", pattern="^(docx|md|txt|srt)$"),
    starred_only: bool = Query(False),
    timestamps: bool = Query(True),
    style: str = Query("document", pattern="^(document|timeline)$"),
    group_sec: int = Query(30, ge=0, le=300),
    lang: str | None = Query(None),
) -> Response:
    sess = db.get_session(session_id)
    if not sess:
        raise _err("error.session_not_found", 404)
    lang = lang if lang in UI_LANGUAGES else current_language()
    base_name = (sess.get("title") or t("export.untitled", lang)).strip()
    for ch in '/\\:*?"<>|':
        base_name = base_name.replace(ch, "_")
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{urllib.parse.quote(f'{base_name}.{fmt}')}"}

    if fmt == "docx":
        content = export_docx(sess, starred_only=starred_only, style=style, group_sec=group_sec, include_timestamps=timestamps, lang=lang)
        return Response(content, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document", headers=headers)
    if fmt == "md":
        body = export_markdown(sess, starred_only=starred_only, style=style, group_sec=group_sec, lang=lang)
        return PlainTextResponse(body, media_type="text/markdown; charset=utf-8", headers=headers)
    if fmt == "srt":
        return PlainTextResponse(export_srt(sess, starred_only=starred_only), media_type="application/x-subrip; charset=utf-8", headers=headers)
    body = export_txt(sess, starred_only=starred_only, include_timestamps=timestamps, style=style, group_sec=group_sec, lang=lang)
    # BOM so Windows Notepad / Excel always detect UTF-8 for Japanese text
    return Response(("﻿" + body).encode("utf-8"), media_type="text/plain; charset=utf-8", headers=headers)


# ------------------------------------------------------------------ file transcription


@app.post("/api/transcribe/file")
async def api_upload_file(
    file: UploadFile = File(...),
    language_mode: str = Form("auto_cjk_en"),
    title: str = Form(""),
) -> dict[str, Any]:
    if not file.filename:
        raise _err("error.bad_request")
    if recorder.state in ("recording", "paused"):
        raise _err("error.stop_recording_first", 409)
    if language_mode not in LANGUAGE_MODES:
        raise _err("error.bad_request")
    _prune_jobs()
    engine.begin_file_job()  # from now on live recording is refused until this file is done (Recorder.start)
    try:
        stem = Path(file.filename).stem
        sess = db.create_session(title=title or stem, language_mode=language_mode, model_name=engine.info.get("model") or "")
        sid = sess["id"]
        suffix = "".join(ch for ch in Path(file.filename).suffix.lower() if ch.isascii() and (ch.isalnum() or ch == "."))[:10] or ".audio"
        raw_path = AUDIO_DIR / f"{sid}_source{suffix}"

        def _save() -> None:
            with raw_path.open("wb") as f:
                shutil.copyfileobj(file.file, f, 1024 * 1024)

        await asyncio.to_thread(_save)  # big lecture videos must not block the event loop
        db.update_session(sid, audio_file=raw_path.name)
    except BaseException:
        engine.end_file_job()
        raise

    job_id = uuid.uuid4().hex[:12]
    job = {"job_id": job_id, "session_id": sid, "status": "processing", "progress": 0.0, "segments": 0, "key": "job.preparing", "params": {}}
    file_jobs[job_id] = job

    def _pub() -> None:
        bus.publish("job", job=dict(job))

    def _run() -> None:
        try:
            job["key"] = "job.waiting_engine"
            _pub()
            opts = DecodeOptions(
                language_mode=language_mode,
                simplify_zh=settings.get("simplify_zh"),
                domains=settings.get("glossary_domains"),
                topic=clean_topic(sess.get("title", ""), sess.get("course", "")),
            )
            last = [0.0]

            def _progress(cur: float, total: float, res, start: float, end: float) -> None:
                if total > 0:
                    job["progress"] = min(99.0, round(cur / total * 100, 1))
                if res is not None:
                    seg = db.add_segment(sid, start, end, res.text, res.language, res.confidence)
                    job["segments"] += 1
                    bus.publish("segment", session_id=sid, segment=seg)
                job["key"] = "job.progress"
                job["params"] = {"n": job["segments"], "cur": int(cur), "total": int(total)}
                if time.time() - last[0] > 0.5:
                    last[0] = time.time()
                    _pub()

            duration, primary = engine.transcribe_file(raw_path, opts, _progress)
            db.update_session(sid, duration=round(duration, 2))
            job.update(status="completed", progress=100.0, key="job.done", params={"n": job["segments"], "lang": primary.upper()})
        except Exception as exc:
            logger.exception("File transcription job %s failed", job_id)
            job.update(status="error", key="job.failed", params={"error": str(exc)[:200]})
        finally:
            engine.end_file_job()
        job["finished_at"] = time.time()
        _pub()

    threading.Thread(target=_run, name=f"file-job-{job_id}", daemon=True).start()
    return {"job_id": job_id, "session_id": sid}


@app.get("/api/transcribe/jobs/{job_id}")
async def api_job_status(job_id: str) -> dict[str, Any]:
    job = file_jobs.get(job_id)
    if not job:
        raise _err("error.bad_request", 404)
    return job


# ------------------------------------------------------------------ live events


@app.websocket("/ws/events")
async def ws_events(websocket: WebSocket) -> None:
    await websocket.accept()
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=1000)
    role = websocket.query_params.get("role", "ui")

    def _cb(ev: dict[str, Any]) -> None:
        def _put() -> None:
            if q.full():
                if ev.get("type") == "level":
                    return
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(ev)

        loop.call_soon_threadsafe(_put)

    sub = bus.subscribe(_cb)
    if role == "ui":
        bus.ui_connected(+1)

    async def _sender() -> None:
        while True:
            ev = await q.get()
            await websocket.send_text(json.dumps(ev, ensure_ascii=False, default=str))

    sender = asyncio.create_task(_sender())
    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                bus.ui_connected(0)
                await websocket.send_text('{"type":"pong"}')
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        sender.cancel()
        bus.unsubscribe(sub)
        if role == "ui":
            bus.ui_connected(-1)


# ------------------------------------------------------------------ frontend

if FRONTEND_DIR.exists():
    app.mount("/css", StaticFiles(directory=FRONTEND_DIR / "css"), name="css")
    app.mount("/js", StaticFiles(directory=FRONTEND_DIR / "js"), name="js")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html", headers={"Cache-Control": "no-store"})
