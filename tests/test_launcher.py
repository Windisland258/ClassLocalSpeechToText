"""Second launch of ClassScribe.exe finds the running instance and asks it to show its window."""

import json
import socket
import threading
import time

import pytest

import launcher


def test_app_window_matching():
    # the Edge/Chrome --app window of ClassScribe
    assert launcher.is_app_window("ClassScribe", "Chrome_WidgetWin_1", 100, None)
    assert launcher.is_app_window("anything", "Chrome_WidgetWin_1", 4242, 4242)  # our own browser process
    # v0.68 matched these too: the Explorer window of the unzipped folder, a browser tab, the overlay
    assert not launcher.is_app_window("ClassScribe-win64", "CabinetWClass", 100, None)
    assert not launcher.is_app_window("ClassScribe", "CabinetWClass", 100, None)
    assert not launcher.is_app_window("Windisland258/ClassScribe - Google Chrome", "Chrome_WidgetWin_1", 100, None)
    assert not launcher.is_app_window("CS-Overlay", "TkTopLevel", 100, None)


@pytest.fixture
def running_desktop(tmp_path):
    import uvicorn

    from backend import security
    from backend.main import app, desktop_hooks

    calls = []
    desktop_hooks["open_main"] = lambda: calls.append(time.time())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    security.configure("127.0.0.1")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    assert launcher._wait_for_server(f"http://127.0.0.1:{port}", 15)
    yield port, calls
    server.should_exit = True
    th.join(5)
    desktop_hooks.clear()


def test_second_launch_reaches_instance_on_another_port(running_desktop, tmp_path):
    port, calls = running_desktop
    (tmp_path / "instance.json").write_text(json.dumps({"port": port, "pid": 1}))
    # 8765 is not where it runs (some other program had it): instance.json tells the second launch
    found = launcher._running_instance_port(tmp_path, 1)
    assert found == port
    assert launcher._ask_instance_to_show(found)
    assert len(calls) == 1


def test_stale_instance_file_is_ignored(tmp_path):
    (tmp_path / "instance.json").write_text(json.dumps({"port": 1, "pid": 1}))
    assert launcher._running_instance_port(tmp_path, 2) is None


def test_wait_until_running(running_desktop, tmp_path):
    port, _ = running_desktop
    assert launcher.wait_until_running(tmp_path, port, timeout=5)
    assert not launcher.wait_until_running(tmp_path, 1, timeout=1)


def test_no_console_is_harmless(tmp_path):
    """pythonw.exe has sys.stdout / sys.stderr = None: importing the launcher and logging must still work."""
    import subprocess
    import sys

    code = ("import sys; sys.stdout = None; sys.stderr = None; import launcher, logging; "
            "logging.basicConfig(level=20); launcher.logger.info('x'); print('y'); open(sys.argv[1], 'w').write('ok')")
    out = tmp_path / "ok.txt"
    subprocess.run([sys.executable, "-c", code, str(out)], cwd=str(launcher.Path(launcher.__file__).parent), check=True, timeout=60)
    assert out.read_text() == "ok"
