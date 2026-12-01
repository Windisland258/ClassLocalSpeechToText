"""ClassScribe launcher.

desktop (default): backend + recorder in this process, main window = Edge/Chrome "--app" window,
                   always-on-top caption overlay (Tk) in the main thread.
web:               headless server (LAN viewing of live captions, file transcription, remote control).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

if getattr(sys, "frozen", False):
    # windowed exe has no console: make print() harmless
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

# Never crash on printing Japanese/Chinese/symbols when output goes to a GBK/Shift_JIS file or pipe
for _stream in (sys.stdout, sys.stderr):
    try:
        if _stream is not None and not _stream.isatty():
            _stream.reconfigure(encoding="utf-8", errors="replace")
        elif _stream is not None:
            _stream.reconfigure(errors="replace")
    except Exception:
        pass

logger = logging.getLogger("classscribe.launcher")
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _ensure_ffmpeg_in_path() -> None:
    if shutil.which("ffmpeg"):
        return
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet"
    for cand in [base / "Links"] + list((base / "Packages").glob("Gyan.FFmpeg*/**/bin")):
        if (cand / "ffmpeg.exe").exists():
            os.environ["PATH"] = str(cand) + os.pathsep + os.environ.get("PATH", "")
            return


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _existing_instance(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.5) as r:
            return json.loads(r.read().decode("utf-8")).get("ok") is True
    except Exception:
        return False


def _find_free_port(preferred: int) -> int:
    for port in range(preferred, preferred + 40):
        if _port_free(port):
            return port
    return preferred


def _wait_for_server(url: str, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/api/health", timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def _find_app_browser() -> str | None:
    if sys.platform != "win32":
        for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                return found
        mac = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        return str(mac) if mac.exists() else None
    for p in (
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles", "")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ):
        if p.exists():
            return str(p)
    return None


def _focus_window_with_title(fragment: str, exclude: str = "CS-Overlay") -> bool:
    """Bring an existing top-level window (the app window) to the front. Windows only."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if fragment in buf.value and exclude not in buf.value:
                    found.append(hwnd)
                    return False
            return True

        user32.EnumWindows(_enum, 0)
        if not found:
            return False
        hwnd = found[0]
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


class DesktopApp:
    def __init__(self, port: int, data_dir: Path) -> None:
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self.data_dir = data_dir
        self.browser = _find_app_browser()
        self.main_proc: subprocess.Popen | None = None
        self.server = None
        self.server_thread: threading.Thread | None = None
        self.root = None
        self.overlay = None
        self._quit = threading.Event()

    # ---- main window
    def open_main(self) -> None:
        if self.main_proc is not None and self.main_proc.poll() is None:
            if _focus_window_with_title("ClassScribe"):
                return
        if self.browser:
            profile = self.data_dir / "app_window_profile"
            profile.mkdir(parents=True, exist_ok=True)
            cmd = [
                self.browser,
                f"--app={self.url}",
                f"--user-data-dir={profile}",
                "--window-size=1320,860",
                "--no-first-run",
                "--no-default-browser-check",
                # the page is only a viewer, but keep it lively when hidden / covered
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
                "--autoplay-policy=no-user-gesture-required",
            ]
            proc = subprocess.Popen(cmd, creationflags=_NO_WINDOW)
            if self.main_proc is None or self.main_proc.poll() is not None:
                self.main_proc = proc
        else:
            webbrowser.open(self.url)

    def overlay_hook(self, show: bool = True) -> None:
        # called from server threads: hand over to the Tk thread through the event bus
        from backend.events import bus

        bus.publish("overlay_cmd", show=bool(show))

    def quit(self) -> None:
        self._quit.set()
        if self.root is not None:
            self.root.after(0, self.root.quit)

    # ---- lifecycle
    def start_server(self) -> None:
        import uvicorn

        from backend.main import app, desktop_hooks

        desktop_hooks.update(overlay=self.overlay_hook, open_main=self.open_main, quit=self.quit)
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning", log_config=None)
        self.server = uvicorn.Server(config)
        self.server_thread = threading.Thread(target=self.server.run, name="uvicorn", daemon=True)
        self.server_thread.start()

    def _monitor(self, state: dict) -> None:
        """Auto-quit when the main window is closed and nothing else needs the app."""
        from backend.events import bus
        from backend.recorder import recorder

        if self._quit.is_set():
            return
        now = time.time()
        if bus.ui_clients > 0:
            state["seen_ui"] = True
            state["no_ui_since"] = None
        elif state.get("seen_ui"):
            state["no_ui_since"] = state.get("no_ui_since") or now
            gone = now - state["no_ui_since"]
            active = recorder.state in ("recording", "paused", "stopping")
            if active and gone > 3 and self.overlay is not None and not self.overlay.visible:
                self.overlay.show()  # never leave a recording without any visible control
            browser_closed = self.main_proc is not None and self.main_proc.poll() is not None
            overlay_visible = self.overlay is not None and self.overlay.visible
            if gone > 5 and not active and not overlay_visible and browser_closed:
                self.quit()
                return
        if self.root is not None:
            self.root.after(1000, lambda: self._monitor(state))

    def run(self) -> None:
        from backend import power

        power.disable_background_throttling()
        if sys.platform == "win32":
            try:
                import ctypes

                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass

        self.start_server()
        if not _wait_for_server(self.url):
            logger.error("Backend did not start; see data/logs/classscribe.log")
            return
        self.open_main()

        try:
            import tkinter as tk

            from backend.overlay import Overlay

            self.root = tk.Tk()
            self.root.withdraw()
            self.root.title("CS-Overlay")
            self.overlay = Overlay(self.root, {"open_main": self.open_main, "quit": self.quit})
            self.overlay.win.title("CS-Overlay")
            if not self.browser:
                self.overlay.show()
            self.root.after(1500, lambda: self._monitor({}))
            self.root.mainloop()
        except Exception:
            logger.exception("Overlay unavailable; running without it")
            try:
                while not self._quit.is_set():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass
        self.shutdown()

    def shutdown(self) -> None:
        from backend.recorder import recorder

        if recorder.state in ("recording", "paused"):
            recorder.stop(wait=True)
        if self.server is not None:
            self.server.should_exit = True
        if self.server_thread is not None:
            self.server_thread.join(timeout=5)
        if self.root is not None:
            try:
                self.root.destroy()
            except Exception:
                pass


def run_web(host: str, port: int) -> None:
    import uvicorn

    from backend.main import app

    print("=" * 60)
    print("  ClassScribe — web / LAN mode")
    print(f"  http://127.0.0.1:{port}")
    if host == "0.0.0.0":
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                print(f"  LAN: http://{s.getsockname()[0]}:{port}")
        except OSError:
            pass
    print("  Audio is captured on THIS computer; browsers only view / control.")
    print("=" * 60)
    uvicorn.run(app, host=host, port=port, log_level="info")


def main() -> None:
    _ensure_ffmpeg_in_path()
    parser = argparse.ArgumentParser(description="ClassScribe launcher")
    parser.add_argument("--mode", choices=["desktop", "web"], default="desktop")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--selfcheck", action="store_true", help="run diagnostics and open the report")
    args, extra = parser.parse_known_args()

    if args.selfcheck:
        import selfcheck  # sets a temporary data folder before backend modules load

        report = Path(selfcheck.APP_DIR) / "selfcheck_report.txt"
        code = selfcheck.main(extra + ["--report", str(report)])
        if sys.platform == "win32" and getattr(sys, "frozen", False) and not os.environ.get("CLASSSCRIBE_NO_OPEN"):
            os.startfile(str(report))  # type: ignore[attr-defined]
        sys.exit(code)

    if args.mode == "web":
        run_web(args.host, args.port)
        return

    if _existing_instance(args.port):
        # Already running: just bring up its window
        app = DesktopApp(args.port, Path("."))
        from backend.config import DATA_DIR

        app.data_dir = DATA_DIR
        if not _focus_window_with_title("ClassScribe"):
            app.open_main()
        return

    from backend.config import DATA_DIR

    port = args.port if _port_free(args.port) else _find_free_port(args.port + 1)
    DesktopApp(port, DATA_DIR).run()


if __name__ == "__main__":
    main()
