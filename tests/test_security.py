"""The local server must not be readable or controllable by other web pages or other devices."""

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend import security
from backend.main import app

LOCAL = "http://127.0.0.1:8765"


@pytest.fixture
def client():
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 50000)) as c:
        yield c


def test_same_origin_app_works(client):
    assert client.get("/api/config").status_code == 200
    r = client.post("/api/sessions", json={"title": "x"}, headers={"Origin": LOCAL})
    assert r.status_code == 200


def test_cross_site_post_is_refused(client):
    """v0.68: a form on any web page could stop your recording (POST /api/recorder/stop → 200)."""
    r = client.post("/api/recorder/stop", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert r.json()["detail"]["key"] == "error.forbidden"
    r = client.post("/api/recorder/stop", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    r = client.post("/api/recorder/stop", headers={"Origin": "null"})
    assert r.status_code == 403


def test_non_browser_clients_without_origin_work(client):
    # launcher / selfcheck / scripts send no Origin header
    assert client.post("/api/recorder/stop").status_code == 200


def test_dns_rebinding_host_is_refused():
    with TestClient(app, base_url="http://evil.example:8765", client=("127.0.0.1", 50000)) as c:
        assert c.get("/api/sessions").status_code == 403
        assert c.get("/").status_code == 403


def test_websocket_foreign_origin_refused(client):
    """v0.68: any web page could read the live transcript through ws://127.0.0.1:8765/ws/events."""
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("ws://127.0.0.1:8765/ws/events", headers={"Origin": "https://evil.example"}) as ws:
            ws.receive_json()
    assert exc.value.code == 4403


def test_websocket_same_origin_and_no_origin_allowed(client):
    for headers in ({"Origin": LOCAL}, {}):
        with client.websocket_connect("ws://127.0.0.1:8765/ws/events?role=check", headers=headers) as ws:
            ev = ws.receive_json()
            assert "type" in ev


def test_health_has_no_note_data(client):
    data = client.get("/api/health").json()
    assert data["ok"] is True and data["app"] == "ClassScribe"
    assert "recorder" not in data and "engine" not in data


# ------------------------------------------------------------------ LAN mode


@pytest.fixture
def lan(monkeypatch, tmp_path):
    monkeypatch.setattr(security, "ACCESS_CODE_PATH", tmp_path / "access_code.txt")
    code = security.configure("0.0.0.0")
    yield code
    security.configure("127.0.0.1")


def test_lan_requires_code_for_other_devices(lan):
    phone = ("192.168.1.23", 40000)
    with TestClient(app, base_url="http://192.168.1.5:8765", client=phone, follow_redirects=False) as c:
        assert c.get("/api/sessions").status_code == 403
        page = c.get("/")
        assert page.status_code == 401 and b"xxxx-xxxx" in page.content  # sign-in page
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("ws://192.168.1.5:8765/ws/events") as ws:
                ws.receive_json()
        assert c.get("/api/health").status_code == 200  # liveness stays open
        assert c.get("/?key=wrong-code").status_code == 401
        r = c.get(f"/?key={security.pretty_code(lan).upper()}")  # dash and case do not matter
        assert r.status_code == 303 and "cs_key=" in r.headers["set-cookie"] and "HttpOnly" in r.headers["set-cookie"]
        c.cookies.set("cs_key", lan)
        assert c.get("/api/sessions").status_code == 200
        with c.websocket_connect("ws://192.168.1.5:8765/ws/events", headers={"Origin": "http://192.168.1.5:8765"}) as ws:
            assert "type" in ws.receive_json()


def test_lan_this_pc_needs_no_code(lan):
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 1)) as c:
        assert c.get("/api/sessions").status_code == 200


def test_access_code_persists_and_env_override(monkeypatch, tmp_path):
    monkeypatch.setattr(security, "ACCESS_CODE_PATH", tmp_path / "code.txt")
    a = security.configure("0.0.0.0")
    b = security.configure("0.0.0.0")
    assert a == b and len(a) == 8 and (tmp_path / "code.txt").read_text() == a
    monkeypatch.setenv("CLASSSCRIBE_ACCESS_CODE", "My-Own-Code")
    assert security.configure("0.0.0.0") == "myowncode"
    assert security.configure("127.0.0.1") == ""
