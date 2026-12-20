"""Request guard for the local web server (HTTP + WebSocket), implemented as plain ASGI middleware.

Threats it closes (all verified against v0.68):
- Cross-site WebSocket hijacking: browsers do not apply the same-origin policy to WebSockets, so any web
  page could connect to ws://127.0.0.1:8765/ws/events and read the live transcript. → Origin must match.
- CSRF: a web page could submit a form to /api/recorder/stop (no preflight for form posts). → unsafe
  methods with a foreign Origin, or Sec-Fetch-Site: cross-site, are rejected.
- DNS rebinding: evil.example resolving to 127.0.0.1 makes requests "same-origin". → in desktop mode
  only loopback host names are accepted.
- LAN mode (run.bat web / Docker, bound to 0.0.0.0) had no authentication at all: anyone on the same
  Wi-Fi could list, download and delete notes. → clients other than this PC need an access code; it is
  printed in the console, kept in data/access_code.txt and can be set with CLASSSCRIBE_ACCESS_CODE.
"""

from __future__ import annotations

import hmac
import html
import os
import secrets
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .config import DATA_DIR

COOKIE = "cs_key"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
LOOPBACK_CLIENTS = {"127.0.0.1", "::1"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
OPEN_PATHS = {"/api/health"}  # liveness probe (launcher, Docker healthcheck); returns no notes
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i
ACCESS_CODE_PATH = DATA_DIR / "access_code.txt"


class _State:
    lan = False  # True when bound to a non-loopback address
    code = ""
    extra_hosts: set[str] = set()


state = _State()


def normalize_code(code: str) -> str:
    return "".join(ch for ch in (code or "").lower() if ch.isalnum())


def _new_code() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(8))


def load_or_create_code() -> str:
    env = normalize_code(os.environ.get("CLASSSCRIBE_ACCESS_CODE", ""))
    if env:
        return env
    try:
        saved = normalize_code(ACCESS_CODE_PATH.read_text(encoding="utf-8"))
        if len(saved) >= 6:
            return saved
    except OSError:
        pass
    code = _new_code()
    try:
        ACCESS_CODE_PATH.write_text(code, encoding="utf-8")
    except OSError:
        pass
    return code


def pretty_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}" if len(code) == 8 else code


def configure(bind_host: str, extra_hosts: set[str] | None = None) -> str:
    """Call before the server starts. Returns the LAN access code ("" in local-only mode)."""
    host = (bind_host or "").strip("[]").lower()
    state.lan = host not in LOOPBACK_HOSTS
    state.code = load_or_create_code() if state.lan else ""
    state.extra_hosts = {h.lower() for h in (extra_hosts or set())}
    return state.code


# ---------------------------------------------------------------------------- helpers


def _headers(scope: dict) -> dict[str, str]:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}


def _hostname(host_header: str) -> str:
    try:
        return (urlsplit("//" + host_header).hostname or "").lower()
    except ValueError:
        return ""


def _client_is_local(scope: dict) -> bool:
    client = scope.get("client") or ("", 0)
    return str(client[0]) in LOOPBACK_CLIENTS


def _cookie_code(headers: dict[str, str]) -> str:
    raw = headers.get("cookie", "")
    if not raw:
        return ""
    try:
        c = SimpleCookie()
        c.load(raw)
        return c[COOKIE].value if COOKIE in c else ""
    except Exception:
        return ""


def _code_ok(candidate: str) -> bool:
    return bool(state.code) and hmac.compare_digest(normalize_code(candidate), state.code)


def check(scope: dict) -> tuple[bool, str]:
    """(allowed, reason). Pure function of the request scope, unit-tested."""
    headers = _headers(scope)
    host = headers.get("host", "")
    hostname = _hostname(host)
    if not state.lan and hostname not in LOOPBACK_HOSTS and hostname not in state.extra_hosts:
        return False, "bad_host"

    origin = headers.get("origin")
    method = scope.get("method", "GET").upper() if scope["type"] == "http" else "WEBSOCKET"
    needs_same_origin = scope["type"] == "websocket" or method not in SAFE_METHODS
    if needs_same_origin:
        if origin is not None:
            o = urlsplit(origin)
            if origin == "null" or (o.netloc or "").lower() != host.lower():
                return False, "cross_origin"
        elif headers.get("sec-fetch-site", "") == "cross-site":
            return False, "cross_origin"

    if state.lan and not _client_is_local(scope) and scope.get("path") not in OPEN_PATHS:
        if not _code_ok(_cookie_code(headers)):
            return False, "need_code"
    return True, ""


LOGIN_TEXT = {
    "title": "ClassScribe",
    "zh": "请输入访问码（显示在运行 ClassScribe 的电脑上）",
    "ja": "アクセスコードを入力してください（ClassScribe を動かしている PC に表示されています）",
    "en": "Enter the access code shown on the PC running ClassScribe",
    "wrong": "访问码不正确 / アクセスコードが違います / Wrong code",
}


def login_page(wrong: bool = False) -> bytes:
    msg = f'<p class="err">{html.escape(LOGIN_TEXT["wrong"])}</p>' if wrong else ""
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ClassScribe</title><style>
body{{font-family:system-ui,"Hiragino Sans","Yu Gothic UI","Microsoft YaHei UI",sans-serif;background:#0f172a;color:#f8fafc;
display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}}
form{{box-sizing:border-box;background:#1e293b;padding:28px 26px;border-radius:14px;max-width:360px;width:90%;box-shadow:0 10px 40px #0006}}
h1{{font-size:20px;margin:0 0 14px}} p{{font-size:13px;color:#94a3b8;line-height:1.6;margin:4px 0}}
input{{width:100%;box-sizing:border-box;margin:16px 0 12px;padding:12px;font-size:20px;letter-spacing:3px;text-align:center;
border-radius:10px;border:1px solid #334155;background:#0f172a;color:#f8fafc}}
button{{width:100%;padding:11px;border:0;border-radius:10px;background:#6366f1;color:#fff;font-size:15px}}
.err{{color:#fda4af}}</style></head><body><form method="get" action="/">
<h1>🔒 ClassScribe</h1><p>{html.escape(LOGIN_TEXT["zh"])}</p><p>{html.escape(LOGIN_TEXT["ja"])}</p><p>{html.escape(LOGIN_TEXT["en"])}</p>
{msg}<input name="key" autocomplete="off" autocapitalize="off" placeholder="xxxx-xxxx" autofocus>
<button type="submit">OK</button></form></body></html>""".encode("utf-8")


class GuardMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)

        # LAN sign-in: GET /?key=CODE sets the cookie and redirects to the app
        if scope["type"] == "http" and state.lan and scope.get("path") == "/" and scope.get("query_string"):
            qs = parse_qs(scope["query_string"].decode("latin-1"))
            if "key" in qs:
                ok = _code_ok(qs["key"][0])
                if ok:
                    cookie = f"{COOKIE}={state.code}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000"
                    await send({"type": "http.response.start", "status": 303,
                                "headers": [(b"location", b"/"), (b"set-cookie", cookie.encode()), (b"cache-control", b"no-store")]})
                    await send({"type": "http.response.body", "body": b""})
                    return
                return await self._html(send, login_page(wrong=True), 401)

        allowed, reason = check(scope)
        if allowed:
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4403})
            return
        if reason == "need_code" and scope.get("method", "GET") == "GET" and not scope.get("path", "").startswith(("/api/", "/ws/")):
            return await self._html(send, login_page(), 401)
        body = ('{"detail":{"key":"error.forbidden","params":{"reason":"%s"},"message":"forbidden (%s)"}}' % (reason, reason)).encode()
        await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _html(send, body: bytes, status: int) -> None:
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"text/html; charset=utf-8"), (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})
