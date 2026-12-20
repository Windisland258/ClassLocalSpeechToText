"""SQLite database layer for storing lecture sessions and transcript segments."""

from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .config import AUDIO_DIR, DB_PATH


def init_db() -> None:
    with get_conn() as conn:
        # WAL: the UI can read while the recorder writes; synchronous=FULL keeps committed sentences on power loss
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                course TEXT DEFAULT '',
                language_mode TEXT DEFAULT 'auto_cjk_en',
                model_name TEXT DEFAULT 'small',
                audio_file TEXT DEFAULT '',
                duration REAL DEFAULT 0.0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS segments (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                start_time REAL NOT NULL,
                end_time REAL NOT NULL,
                language TEXT DEFAULT 'auto',
                confidence REAL DEFAULT 1.0,
                text TEXT NOT NULL,
                is_starred INTEGER DEFAULT 0,
                is_marker INTEGER DEFAULT 0,
                note TEXT DEFAULT '',
                created_at REAL NOT NULL,
                FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_segments_session
                ON segments(session_id, start_time, created_at);
            """
        )


@contextmanager
def get_conn():
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def create_session(
    title: str = "",
    course: str = "",
    language_mode: str = "auto_cjk_en",
    model_name: str = "small",
) -> dict[str, Any]:
    now = time.time()
    sid = uuid.uuid4().hex[:12]
    if not title.strip():
        from .i18n import t

        title = t("session.default_title", date=time.strftime("%Y-%m-%d %H:%M", time.localtime(now)))
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sessions (id, title, course, language_mode, model_name, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (sid, title.strip(), course.strip(), language_mode, model_name, now, now),
        )
    return get_session(sid)  # type: ignore[return-value]


def list_sessions() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT s.*,
                   COUNT(seg.id) AS segment_count,
                   SUM(CASE WHEN seg.is_starred = 1 THEN 1 ELSE 0 END) AS starred_count
            FROM sessions s
            LEFT JOIN segments seg ON seg.session_id = s.id AND seg.is_marker = 0
            GROUP BY s.id
            ORDER BY s.updated_at DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def get_session_meta(session_id: str) -> dict[str, Any] | None:
    """The session row without its sentences. The recorder asks for this several times a second;
    get_session() would read every sentence of a 90-minute lecture each time."""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return dict(row) if row else None


def get_session(session_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if not row:
            return None
        segs = conn.execute(
            "SELECT * FROM segments WHERE session_id = ? ORDER BY start_time ASC, created_at ASC",
            (session_id,),
        ).fetchall()
    data = dict(row)
    data["segments"] = [dict(s) for s in segs]
    return data


def update_session(session_id: str, **fields: Any) -> dict[str, Any] | None:
    allowed = {"title", "course", "language_mode", "model_name", "audio_file", "duration"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not updates:
        return get_session(session_id)
    updates["updated_at"] = time.time()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [session_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE sessions SET {set_clause} WHERE id = ?", values)
    return get_session(session_id)


def new_segment_id() -> str:
    return uuid.uuid4().hex[:12]


def delete_session(session_id: str) -> bool:
    sess = get_session_meta(session_id)
    if not sess:
        return False
    with get_conn() as conn:
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    # every audio file of this note: recording (.wav / compressed), uploaded source, leftovers
    names = {sess.get("audio_file") or ""}
    names |= {p.name for p in Path(AUDIO_DIR).glob(f"{session_id}.*")}
    names |= {p.name for p in Path(AUDIO_DIR).glob(f"{session_id}_source*")}
    for name in filter(None, names):
        try:
            (Path(AUDIO_DIR) / Path(name).name).unlink(missing_ok=True)
        except OSError:
            pass
    return True


def _like_escape(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_segments(query: str, limit: int = 50, per_session: int = 3) -> list[dict[str, Any]]:
    """Notes whose sentences or notes contain ``query`` (case-insensitive for Latin letters), best first.
    LIKE scans ~100k sentences in a few ms, enough for years of lectures, and works for 1-character CJK
    queries that an FTS trigram index cannot match."""
    q = (query or "").strip()
    if not q:
        return []
    pattern = f"%{_like_escape(q)}%"
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT seg.session_id, seg.id, seg.start_time, seg.text, seg.note
            FROM segments seg
            WHERE seg.is_marker = 0 AND (seg.text LIKE ? ESCAPE '\\' OR seg.note LIKE ? ESCAPE '\\')
            ORDER BY seg.session_id, seg.start_time
            """,
            (pattern, pattern),
        ).fetchall()
        sessions = {r["id"]: dict(r) for r in conn.execute("SELECT id, title, course, updated_at FROM sessions").fetchall()}
    grouped: dict[str, dict[str, Any]] = {}
    for r in rows:
        sess = sessions.get(r["session_id"])
        if sess is None:
            continue
        g = grouped.setdefault(r["session_id"], {"session_id": r["session_id"], "title": sess["title"], "course": sess["course"],
                                                  "updated_at": sess["updated_at"], "hits": 0, "snippets": []})
        g["hits"] += 1
        if len(g["snippets"]) < per_session:
            g["snippets"].append({"segment_id": r["id"], "start_time": r["start_time"], "text": r["text"] if q.lower() in (r["text"] or "").lower() else r["note"]})
    out = sorted(grouped.values(), key=lambda g: (-g["hits"], -g["updated_at"]))
    return out[:limit]


def add_segment(
    session_id: str,
    start_time: float,
    end_time: float,
    text: str,
    language: str = "auto",
    confidence: float = 1.0,
    is_starred: bool = False,
    is_marker: bool = False,
    note: str = "",
    seg_id: str | None = None,
) -> dict[str, Any]:
    now = time.time()
    seg_id = seg_id or uuid.uuid4().hex[:12]
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO segments (id, session_id, start_time, end_time, language, confidence, text, is_starred, is_marker, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                seg_id,
                session_id,
                float(start_time),
                float(end_time),
                language,
                float(confidence),
                text.strip(),
                1 if is_starred else 0,
                1 if is_marker else 0,
                note.strip(),
                now,
            ),
        )
        conn.execute(
            "UPDATE sessions SET updated_at = ?, duration = MAX(duration, ?) WHERE id = ?",
            (now, float(end_time), session_id),
        )
        row = conn.execute("SELECT * FROM segments WHERE id = ?", (seg_id,)).fetchone()
    return dict(row)


def get_segment(segment_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
    return dict(row) if row else None


def update_segment(segment_id: str, **fields: Any) -> dict[str, Any] | None:
    allowed = {"text", "language", "is_starred", "note", "confidence"}
    updates = {}
    for k, v in fields.items():
        if k in allowed and v is not None:
            if k == "is_starred":
                updates[k] = 1 if v else 0
            else:
                updates[k] = v
    if not updates:
        return None
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [segment_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE segments SET {set_clause} WHERE id = ?", values)
        row = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
        if row:
            conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (time.time(), row["session_id"]),
            )
    return dict(row) if row else None


def delete_segment(segment_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM segments WHERE id = ?", (segment_id,))
    return cur.rowcount > 0
