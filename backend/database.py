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
    sess = get_session(session_id)
    if not sess:
        return False
    audio_file = sess.get("audio_file")
    if audio_file:
        audio_path = Path(AUDIO_DIR) / audio_file
        if audio_path.exists():
            try:
                audio_path.unlink()
            except OSError:
                pass
    with get_conn() as conn:
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    return True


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
