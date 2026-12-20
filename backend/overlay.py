"""Always-on-top floating caption bar (Tkinter, stdlib — nothing extra to install or bundle).

- Borderless, translucent dark window that stays above PowerPoint / PDF viewers / browsers.
- Drag anywhere on the bar to move; drag the ◢ grip to resize. Position/size are remembered.
- Shows the last N confirmed sentences plus the draft (still-being-spoken) line in a dimmer colour.
- Mini controls: record/stop, pause/resume, mic ⇄ PC-audio, text size, opacity, open main window, hide, quit.
Runs in the main thread of the desktop launcher and talks to the recorder in-process.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
import tkinter as tk
from collections import deque
from typing import Any, Callable

from . import database as db
from .audio_capture import CaptureError
from .events import QueueSubscriber, bus
from .i18n import current_language, t

_t = t  # the caption renderer uses a local named `t` for the Text widget
from .recorder import recorder
from .settings import settings
from .transcriber import engine

logger = logging.getLogger("classscribe.overlay")

BG = "#0f172a"
BAR = "#1e293b"
FG = "#f8fafc"
DIM = "#94a3b8"
ACCENT = "#6366f1"
RED = "#ef4444"
GREEN = "#10b981"
LANG_COLORS = {"ja": "#fda4af", "zh": "#c7d2fe", "en": "#6ee7b7"}
UI_FONTS = {"ja-JP": "Yu Gothic UI", "zh-CN": "Microsoft YaHei UI", "en-US": "Segoe UI"}
TEXT_FONTS = {"ja": "Yu Gothic UI", "zh": "Microsoft YaHei UI", "en": "Segoe UI"}
if sys.platform == "darwin":
    UI_FONTS = {k: "Hiragino Sans" for k in UI_FONTS}
    TEXT_FONTS = {k: "Hiragino Sans" for k in TEXT_FONTS}
elif sys.platform.startswith("linux"):
    UI_FONTS = {k: "Noto Sans CJK JP" for k in UI_FONTS}
    TEXT_FONTS = {k: "Noto Sans CJK JP" for k in TEXT_FONTS}


def _round_corners(win: tk.Misc) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        pref = ctypes.c_int(2)  # DWMWCP_ROUND (Windows 11)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass


class Overlay:
    def __init__(self, root: tk.Tk, hooks: dict[str, Callable[..., Any]]) -> None:
        self.root = root
        self.hooks = hooks
        self.visible = False
        self.lines: deque[list] = deque(maxlen=6)  # [segment_id, lang, text, is_draft]
        self.partial: tuple[str, str] = ("", "")
        self.rec_state = "idle"
        self.rec_session: str | None = None
        self.elapsed = 0.0
        self.elapsed_at = time.time()
        self.lang = current_language()
        self.sub = QueueSubscriber(bus)
        self._drag = (0, 0)
        self._resize = None
        self._geom_save_after = None

        s = settings.all()
        self.font_size = int(s["overlay_font_size"])
        self.opacity = float(s["overlay_opacity"])
        self.max_lines = int(s["overlay_lines"])

        w = self.win = tk.Toplevel(root)
        w.withdraw()
        w.overrideredirect(True)
        w.configure(bg=BG)
        w.attributes("-topmost", True)
        w.attributes("-alpha", self.opacity)
        scale = max(1.0, w.winfo_fpixels("1i") / 96.0)  # 1.25 / 1.5 on high-DPI laptop screens
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        geom = s.get("overlay_geometry") or ""
        if not self._geometry_on_screen(geom, sw, sh):
            width = min(int(860 * scale), int(sw * 0.7))
            height = int((60 + self.font_size * 1.9 * self.max_lines) * scale)
            geom = f"{width}x{height}+{(sw - width) // 2}+{sh - height - int(80 * scale)}"
        w.geometry(geom)
        w.minsize(int(380 * scale), int(100 * scale))
        self._build()
        self._retranslate()
        self._render_text()
        self._update_controls()
        self.root.after(60, self._poll)
        self.root.after(2000, self._keep_on_top)

    # ------------------------------------------------------------------ UI
    def _btn(self, parent, text: str, cmd, fg: str = FG, width: int = 0) -> tk.Label:
        b = tk.Label(parent, text=text, bg=BAR, fg=fg, padx=7, pady=2, cursor="hand2", font=(self._ui_font(), 10))
        if width:
            b.configure(width=width)
        b.bind("<Button-1>", lambda e: cmd())
        b.bind("<Enter>", lambda e: b.configure(bg="#334155"))
        b.bind("<Leave>", lambda e: b.configure(bg=BAR))
        return b

    def _ui_font(self) -> str:
        return UI_FONTS.get(self.lang, "Segoe UI")

    def _build(self) -> None:
        bar = self.bar = tk.Frame(self.win, bg=BAR, height=30)
        bar.pack(fill="x", side="top")
        # Right-hand buttons are packed first so that, when the bar gets narrow,
        # the status text shrinks instead of the buttons being pushed out of the window.
        self.b_quit = self._btn(bar, "✕", self._quit, fg=DIM)
        self.b_quit.pack(side="right", padx=(0, 4))
        self.b_hide = self._btn(bar, "—", self.hide, fg=DIM)
        self.b_hide.pack(side="right")
        self.b_main = self._btn(bar, "⤢", lambda: self._call_hook("open_main"), fg=DIM)
        self.b_main.pack(side="right")
        self.b_opacity = self._btn(bar, "◐", self._cycle_opacity, fg=DIM)
        self.b_opacity.pack(side="right")
        self.b_bigger = self._btn(bar, "A+", lambda: self._font_step(2), fg=DIM)
        self.b_bigger.pack(side="right")
        self.b_smaller = self._btn(bar, "A−", lambda: self._font_step(-2), fg=DIM)
        self.b_smaller.pack(side="right")

        self.b_rec = self._btn(bar, "●", self._toggle_record, fg=RED)
        self.b_rec.pack(side="left", padx=(6, 0))
        self.b_pause = self._btn(bar, "❚❚", self._toggle_pause)
        self.b_pause.pack(side="left")
        self.b_source = self._btn(bar, "", self._toggle_source, fg="#a5b4fc")
        self.b_source.pack(side="left", padx=(4, 0))
        self.meter = tk.Canvas(bar, width=60, height=8, bg="#334155", highlightthickness=0)
        self.meter.pack(side="left", padx=8)
        self.meter_fill = self.meter.create_rectangle(0, 0, 0, 8, fill=GREEN, width=0)
        self.status = tk.Label(bar, text="", bg=BAR, fg=DIM, font=(self._ui_font(), 9), anchor="w")
        self.status.pack(side="left", padx=4, fill="x", expand=True)

        # Caption area: a read-only Text widget. It wraps long CJK lines itself (no wraplength guessing),
        # never pushes the newest line out of view, and redraws without flicker.
        self.body = tk.Frame(self.win, bg=BG)
        self.body.pack(fill="both", expand=True, padx=(14, 18), pady=(4, 10))
        self.text = tk.Text(
            self.body, bg=BG, fg=FG, bd=0, highlightthickness=0, wrap="word", cursor="arrow",
            padx=0, pady=0, spacing1=2, spacing3=4, takefocus=0, height=3,
        )
        self.text.pack(fill="both", expand=True)
        self.text_labels: list = []  # kept for the self-check: number of rendered caption lines
        self._configure_tags()

        grip = tk.Label(self.win, text="◢", bg=BG, fg="#475569", cursor="size_nw_se", font=("Segoe UI", 9))
        grip.place(relx=1.0, rely=1.0, anchor="se", x=-2, y=-1)
        grip.bind("<ButtonPress-1>", self._resize_start)
        grip.bind("<B1-Motion>", self._resize_move)
        grip.bind("<ButtonRelease-1>", lambda e: self._save_geometry())

        for widget in (bar, self.body, self.text, self.status, self.meter):
            widget.bind("<ButtonPress-1>", self._drag_start)
            widget.bind("<B1-Motion>", self._drag_move)
            widget.bind("<ButtonRelease-1>", lambda e: self._save_geometry())
        self.win.after(50, lambda: _round_corners(self.win))

    def _retranslate(self) -> None:
        self.lang = current_language()
        tips = {
            self.b_rec: "overlay.start" if self.rec_state == "idle" else "overlay.stop",
            self.b_pause: "overlay.pause",
            self.b_source: "overlay.source",
            self.b_bigger: "overlay.font_bigger",
            self.b_smaller: "overlay.font_smaller",
            self.b_opacity: "overlay.opacity",
            self.b_main: "overlay.open_main",
            self.b_hide: "overlay.hide",
            self.b_quit: "overlay.quit",
        }
        self._tips = {w: t(k) for w, k in tips.items()}
        for w in tips:
            w.configure(font=(self._ui_font(), 10))
            w.bind("<Enter>", lambda e, w=w: (w.configure(bg="#334155"), self.status.configure(text=self._tips[w])))
            w.bind("<Leave>", lambda e, w=w: (w.configure(bg=BAR), self._update_status()))
        self.status.configure(font=(self._ui_font(), 9))
        self._configure_tags()
        self._update_controls()
        self._render_text()

    def _update_controls(self) -> None:
        st = self.rec_state
        self.b_rec.configure(text="■" if st in ("recording", "paused") else "●", fg=FG if st in ("recording", "paused") else RED)
        self.b_pause.configure(text="▶" if st == "paused" else "❚❚", fg=FG if st in ("recording", "paused") else "#475569")
        src = recorder.source or settings.get("source")
        self.b_source.configure(text=t("source.mic") if src == "mic" else t("source.loopback"))
        self._update_status()

    def _update_status(self) -> None:
        st = self.rec_state
        if st == "recording":
            sec = self.elapsed + (time.time() - self.elapsed_at)
            txt = f"● REC {int(sec // 3600):02d}:{int(sec % 3600 // 60):02d}:{int(sec % 60):02d}" if sec >= 3600 else f"● REC {int(sec // 60):02d}:{int(sec % 60):02d}"
            self.status.configure(text=txt, fg=RED)
        elif st == "paused":
            self.status.configure(text=t("overlay.paused"), fg="#fbbf24")
        elif st == "stopping":
            self.status.configure(text=t("overlay.stopping"), fg=DIM)
        else:
            self.status.configure(text=t("overlay.title"), fg=DIM)

    def _configure_tags(self) -> None:
        size = self.font_size
        small = max(10, size - 3)
        for lang in ("ja", "zh", "en", ""):
            fam = TEXT_FONTS.get(lang, self._ui_font())
            self.text.tag_configure(f"old_{lang}", foreground="#94a3b8", font=(fam, small))
            self.text.tag_configure(f"new_{lang}", foreground=FG, font=(fam, size))
            self.text.tag_configure(f"part_{lang}", foreground=LANG_COLORS.get(lang, DIM), font=(fam, size))
        self.text.tag_configure("hint", foreground=DIM, font=(self._ui_font(), max(11, size - 4)))

    def _render_text(self) -> None:
        lines = list(self.lines)[-self.max_lines:]
        has_partial = bool(self.partial[1])
        if has_partial:
            lines = lines[-max(1, self.max_lines - 1):]
        t = self.text
        t.configure(state="normal")
        t.delete("1.0", "end")
        rows = 0
        if not lines and not has_partial:
            msg = _t("overlay.engine_loading") if not engine.is_ready() else _t("overlay.idle_hint")
            t.insert("end", msg, "hint")
            rows = 1
        for i, (_sid, lang, text, _draft) in enumerate(lines):
            newest = i == len(lines) - 1 and not has_partial
            if rows:
                t.insert("end", "\n")
            t.insert("end", text, (f"new_{lang}" if newest else f"old_{lang}") if lang in ("ja", "zh", "en") else ("new_" if newest else "old_"))
            rows += 1
        if has_partial:
            lang, text = self.partial
            if rows:
                t.insert("end", "\n")
            t.insert("end", text + " …", f"part_{lang}" if lang in ("ja", "zh", "en") else "part_")
            rows += 1
        t.see("end")
        t.configure(state="disabled")
        self.text_labels = list(range(rows))

    @staticmethod
    def _geometry_on_screen(geom: str, sw: int, sh: int) -> bool:
        import re as _re

        m = _re.match(r"^(\d+)x(\d+)\+(-?\d+)\+(-?\d+)$", geom or "")
        if not m:
            return False
        w, h, x, y = map(int, m.groups())
        return w >= 200 and h >= 80 and -w // 2 < x < sw - 80 and 0 <= y < sh - 40

    # ------------------------------------------------------------------ actions
    def _bg(self, fn: Callable[[], Any]) -> None:
        def run() -> None:
            try:
                fn()
            except Exception as exc:
                logger.exception("overlay action failed")
                key = f"error.{exc}"
                if isinstance(exc, (RuntimeError, ValueError)) and not isinstance(exc, CaptureError) and _t(key) != key:
                    bus.publish("toast", level="warn", key=key)  # e.g. 「ファイルの文字起こしが終わるまで録音できません」
                else:
                    bus.publish("toast", level="error", key="toast.capture_failed", error=str(exc)[:200])

        threading.Thread(target=run, daemon=True).start()

    def _toggle_record(self) -> None:
        if self.rec_state in ("recording", "paused"):
            self._bg(recorder.stop)
            return
        if self.rec_state == "stopping":
            return

        def start() -> None:
            sessions = db.list_sessions()
            target = None
            if sessions and (sessions[0].get("segment_count") or 0) == 0 and not sessions[0].get("duration"):
                target = sessions[0]["id"]  # reuse a fresh empty note
            if target is None:
                target = db.create_session(language_mode=settings.get("language_mode"))["id"]
            recorder.start(target)

        self._bg(start)

    def _toggle_pause(self) -> None:
        if self.rec_state == "recording":
            self._bg(recorder.pause)
        elif self.rec_state == "paused":
            self._bg(recorder.resume)

    def _toggle_source(self) -> None:
        cur = recorder.source or settings.get("source")
        self._bg(lambda: recorder.switch_source("loopback" if cur == "mic" else "mic"))

    def _font_step(self, d: int) -> None:
        settings.update(overlay_font_size=self.font_size + d)

    def _cycle_opacity(self) -> None:
        steps = [1.0, 0.86, 0.7, 0.55]
        cur = min(steps, key=lambda x: abs(x - self.opacity))
        settings.update(overlay_opacity=steps[(steps.index(cur) + 1) % len(steps)])

    def _call_hook(self, name: str) -> None:
        fn = self.hooks.get(name)
        if fn:
            threading.Thread(target=fn, daemon=True).start()

    def _quit(self) -> None:
        if self.rec_state in ("recording", "paused"):
            from tkinter import messagebox

            if not messagebox.askyesno(t("overlay.quit"), t("overlay.quit_confirm"), parent=self.win):
                return
        fn = self.hooks.get("quit")
        if fn:
            fn()

    # ------------------------------------------------------------------ window management
    def show(self) -> None:
        self.visible = True
        self.win.deiconify()
        self.win.attributes("-topmost", True)
        self.win.lift()

    def hide(self) -> None:
        self.visible = False
        self.win.withdraw()

    def _keep_on_top(self) -> None:
        if self.visible:
            try:
                self.win.attributes("-topmost", True)
                self.win.lift()
            except tk.TclError:
                return
        self.root.after(2000, self._keep_on_top)

    def _drag_start(self, e) -> None:
        self._drag = (e.x_root - self.win.winfo_x(), e.y_root - self.win.winfo_y())

    def _drag_move(self, e) -> None:
        self.win.geometry(f"+{e.x_root - self._drag[0]}+{e.y_root - self._drag[1]}")

    def _resize_start(self, e) -> None:
        self._resize = (e.x_root, e.y_root, self.win.winfo_width(), self.win.winfo_height())

    def _resize_move(self, e) -> None:
        if not self._resize:
            return
        x0, y0, w0, h0 = self._resize
        self.win.geometry(f"{max(380, w0 + e.x_root - x0)}x{max(100, h0 + e.y_root - y0)}")

    def _save_geometry(self) -> None:
        if self._geom_save_after:
            self.root.after_cancel(self._geom_save_after)
        self._geom_save_after = self.root.after(600, lambda: settings.update(overlay_geometry=self.win.geometry()))

    # ------------------------------------------------------------------ events
    def _poll(self) -> None:
        dirty = False
        try:
            for ev in self.sub.drain():
                dirty |= self._handle(ev)
        except Exception:
            logger.exception("overlay event handling failed")
        if dirty:
            self._render_text()
        if self.rec_state == "recording":
            self._update_status()
        self.root.after(60, self._poll)

    def _handle(self, ev: dict[str, Any]) -> bool:
        typ = ev.get("type")
        if typ in ("segment", "draft", "segment_updated"):
            seg = ev.get("segment") or {}
            if ev.get("session_id") == self.rec_session and not seg.get("is_marker") and seg.get("text"):
                draft = typ == "draft" or bool(seg.get("refining"))
                for item in self.lines:
                    if seg.get("id") and item[0] == seg.get("id"):  # Whisper's accurate text replaces the draft
                        if draft and not item[3]:
                            return False  # a late draft must never overwrite the final text
                        item[1], item[2], item[3] = seg.get("language", ""), seg["text"], draft
                        return True
                if typ == "segment_updated":
                    return False  # an edit of an older sentence that is no longer on the caption bar
                self.lines.append([seg.get("id"), seg.get("language", ""), seg["text"], draft])
                if draft:
                    self.partial = ("", "")
                return True
        elif typ == "draft_drop":
            before = len(self.lines)
            kept = [x for x in self.lines if x[0] != ev.get("segment_id")]
            self.lines.clear()
            self.lines.extend(kept)
            return len(kept) != before
        elif typ == "partial":
            if ev.get("session_id") == self.rec_session or not ev.get("text"):
                self.partial = (ev.get("language", ""), ev.get("text", ""))
                return True
        elif typ == "level":
            pct = max(0.0, min(1.0, (float(ev.get("rms_db", -90)) + 60) / 60))
            self.meter.coords(self.meter_fill, 0, 0, int(60 * pct), 8)
            self.meter.itemconfigure(self.meter_fill, fill=GREEN if ev.get("speaking") else "#64748b")
        elif typ == "recorder":
            r = ev.get("recorder") or {}
            prev = self.rec_state
            self.rec_state = r.get("state", "idle")
            self.elapsed = float(r.get("elapsed") or 0)
            self.elapsed_at = time.time()
            if r.get("session_id") and r.get("session_id") != self.rec_session and self.rec_state != "idle":
                self.rec_session = r.get("session_id")
                self.lines.clear()
                self.partial = ("", "")
            if prev != self.rec_state:
                if self.rec_state == "recording" and prev == "idle" and settings.get("overlay_auto_show"):
                    self.show()
                if self.rec_state != "recording":
                    self.meter.coords(self.meter_fill, 0, 0, 0, 8)
                self._retranslate()
                return True
            self._update_controls()
        elif typ == "ui_lang":
            self._retranslate()
            return True
        elif typ == "settings":
            s = ev.get("settings") or {}
            changed = set(ev.get("changed") or [])
            if "overlay_font_size" in changed:
                self.font_size = int(s["overlay_font_size"])
                self._configure_tags()
                return True
            if "overlay_opacity" in changed:
                self.opacity = float(s["overlay_opacity"])
                self.win.attributes("-alpha", self.opacity)
            if "overlay_lines" in changed:
                self.max_lines = int(s["overlay_lines"])
                return True
            if "source" in changed:
                self._update_controls()
        elif typ == "engine":
            return not self.lines
        elif typ == "overlay_cmd":
            self.show() if ev.get("show") else self.hide()
        return False
