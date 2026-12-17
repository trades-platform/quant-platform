"""HTTP shell: CSP/security headers, Host/Origin/X-QP-Web guards, routing, MIME table, meta skeleton."""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path
from typing import Any

import pytest

PORT = 18780  # must match conftest.PORT
HOST = f"127.0.0.1:{PORT}"
STATIC = Path(__file__).resolve().parents[3] / "packages" / "qp-web" / "src" / "qp_web" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
INDEX_REFS = re.findall(r'(?:href|src)="(/static/[^"]+)"', INDEX_HTML)
ENTRY_JS = next(r for r in INDEX_REFS if r.endswith(".js") and "/assets/" in r)
ENTRY_CSS = next(r for r in INDEX_REFS if r.endswith(".css"))
Caller = Any
Reply = Any

CSP = "default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; object-src 'none'"
JSON_POST = [("content-type", "application/json"), ("x-qp-web", "1"), ("origin", f"http://{HOST}")]
SPA_PATHS = [
    "/",
    "/strategies",
    "/strategies/new",
    "/strategies/@new",
    "/strategies/alpha_1",
    "/strategies/alpha_1/deploy",
    "/strategies/new/deploy",
    "/accounts",
    "/accounts/acc_a",
    "/orders",
    "/modules",
    "/control",
    "/no/such/page",
]


def assert_secured(reply: Reply) -> None:
    assert reply.header_all("content-security-policy") == [CSP]
    assert reply.header_all("x-content-type-options") == ["nosniff"]
    assert reply.header("set-cookie") is None
    assert reply.header("server") is None
    assert not [k for k, _ in reply.headers if k.startswith("access-control-")]


# ---------------------------------------------------------------- security headers on every response class


@pytest.mark.parametrize(
    ("method", "path", "kwargs", "status"),
    [
        ("GET", "/", {}, 200),
        ("GET", ENTRY_JS, {}, 200),
        ("GET", "/static/nope.js", {}, 404),
        ("GET", "/api/nope", {}, 404),
        ("GET", "/api/meta", {}, 200),
        ("GET", "/", {"host": "evil.example:18780"}, 421),
        ("POST", "/api/x", {}, 403),
        ("OPTIONS", "/api/meta", {}, 405),
        ("POST", "/api/x", {"headers": [("x-qp-web", "1"), ("content-type", "text/plain")]}, 415),
    ],
)
def test_every_response_carries_security_headers(
    call: Caller, method: str, path: str, kwargs: dict[str, Any], status: int
) -> None:
    reply = call(method, path, **kwargs)
    assert reply.status == status
    assert_secured(reply)


def test_not_modified_carries_security_headers(call: Caller) -> None:
    first = call("GET", "/static/theme-init.js")
    etag = first.header("etag")
    assert etag is not None
    again = call("GET", "/static/theme-init.js", headers=[("if-none-match", etag)])
    assert again.status == 304
    assert again.body == b""
    assert_secured(again)


# ---------------------------------------------------------------- Host (DNS rebinding)


@pytest.mark.parametrize("host", [f"127.0.0.1:{PORT}", f"localhost:{PORT}"])
def test_allowed_hosts(call: Caller, host: str) -> None:
    assert call("GET", "/api/health", host=host).status == 200


@pytest.mark.parametrize(
    "host",
    [
        None,
        "127.0.0.1",
        "localhost",
        f"127.0.0.1:{PORT + 1}",
        f"evil.example:{PORT}",
        f"[::1]:{PORT}",
        f"0.0.0.0:{PORT}",
    ],
)
def test_rejected_hosts(call: Caller, host: str | None) -> None:
    reply = call("GET", "/api/health", host=host)
    assert reply.status == 421
    assert reply.json() == {"origin": "web", "code": "E_BAD_HOST"}


def test_duplicate_host_header_rejected(call: Caller) -> None:
    reply = call("GET", "/", headers=[("host", f"evil.example:{PORT}")])
    assert reply.status == 421


# ---------------------------------------------------------------- write-request guards


def test_valid_post_reaches_the_explicit_write_route(call: Caller) -> None:
    reply = call("POST", "/api/actions/pause", headers=JSON_POST, body=b"{}")
    assert reply.status == 400
    assert reply.json() == {"origin": "web", "forwarded": False, "code": "E_INVALID_BODY", "field": "body"}


@pytest.mark.parametrize(
    "path",
    [
        "/api/actions/barrier-close",
        "/api/actions/barrier_close",
        "/api/actions/unfreeze",
        "/api/actions/shutdown-verify",
        "/api/actions/resume",
        "/api/actions/anything",
    ],
)
def test_cli_only_and_unregistered_actions_are_404(call: Caller, path: str) -> None:
    reply = call("POST", path, headers=JSON_POST, body=b"{}")
    assert reply.status == 404
    assert reply.headers.count(("content-type", "application/json")) == 1


def test_post_charset_utf8_accepted(call: Caller) -> None:
    hdrs = [("content-type", "application/json; charset=utf-8"), ("x-qp-web", "1")]
    assert call("POST", "/api/x", headers=hdrs, body=b"{}").status == 404


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ([("content-type", "application/json")], 403, "E_MISSING_HEADER"),
        ([("content-type", "application/json"), ("x-qp-web", "0")], 403, "E_MISSING_HEADER"),
        ([("content-type", "application/json"), ("x-qp-web", "1"), ("x-qp-web", "1")], 403, "E_MISSING_HEADER"),
        ([("x-qp-web", "1")], 415, "E_CONTENT_TYPE"),
        ([("x-qp-web", "1"), ("content-type", "text/plain")], 415, "E_CONTENT_TYPE"),
        ([("x-qp-web", "1"), ("content-type", "application/x-www-form-urlencoded")], 415, "E_CONTENT_TYPE"),
        ([*JSON_POST[:2], ("origin", "http://evil.example")], 403, "E_BAD_ORIGIN"),
        ([*JSON_POST[:2], ("origin", f"http://localhost:{PORT}")], 403, "E_BAD_ORIGIN"),
        ([*JSON_POST[:2], ("origin", "null")], 403, "E_BAD_ORIGIN"),
        ([*JSON_POST[:2], ("origin", f"https://{HOST}")], 403, "E_BAD_ORIGIN"),
    ],
)
def test_post_guard_rejections(call: Caller, headers: list[tuple[str, str]], status: int, code: str) -> None:
    reply = call("POST", "/api/actions/pause", headers=headers, body=b"{}")
    assert (reply.status, reply.json()["code"]) == (status, code)


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "CONNECT"])
def test_other_methods_rejected(call: Caller, method: str) -> None:
    reply = call(method, "/api/meta", headers=JSON_POST)
    assert reply.status == 405
    assert_secured(reply)


def test_post_outside_api_rejected(call: Caller) -> None:
    assert call("POST", "/strategies", headers=JSON_POST, body=b"{}").status == 405


def test_websocket_is_closed() -> None:
    pytest.importorskip("starlette")
    from qp_web.guards import GuardMiddleware

    sent: list[dict[str, Any]] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("must not reach the app")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    asyncio.run(GuardMiddleware(inner, port=PORT)({"type": "websocket", "headers": []}, receive, send))
    assert sent == [{"type": "websocket.close", "code": 1008}]


# ---------------------------------------------------------------- routing and static files


@pytest.mark.parametrize("path", SPA_PATHS)
def test_spa_fallback_serves_index(call: Caller, path: str) -> None:
    reply = call("GET", path)
    assert reply.status == 200
    assert reply.header("content-type") == "text/html; charset=utf-8"
    assert reply.header("cache-control") == "no-cache"
    assert reply.body == INDEX_HTML.encode("utf-8")


@pytest.mark.parametrize("path", ["/api", "/api/", "/api/views/runtime_info", "/api/events/x", "/api/views/x/y"])
def test_api_paths_never_fall_back(call: Caller, path: str) -> None:
    reply = call("GET", path)
    assert reply.status in (404, 503)
    assert b"<html" not in reply.body
    assert reply.header("content-type") == "application/json"


@pytest.mark.parametrize(
    "path",
    [
        "/static",
        "/static/",
        "/static/missing.js",
        "/static/../server.py",
        "/static/%2e%2e/server.py",
        "/static/assets/../../meta.py",
        "/static/assets/../../assets.py",
        "/static/index.html/",
        "/static/.hidden.js",
        "/static/assets",
    ],
)
def test_static_misses_are_404_not_fallback(call: Caller, path: str) -> None:
    reply = call("GET", path)
    assert reply.status == 404
    assert b"<html" not in reply.body


@pytest.mark.parametrize(
    ("path", "ctype"),
    [
        ("/static/index.html", "text/html; charset=utf-8"),
        ("/static/theme-init.js", "text/javascript; charset=utf-8"),
        ("/static/favicon.svg", "image/svg+xml"),
        (ENTRY_JS, "text/javascript; charset=utf-8"),
        (ENTRY_CSS, "text/css; charset=utf-8"),
        ("/static/build-manifest.json", "application/json"),
        ("/static/THIRD-PARTY-LICENSES.md", "text/markdown; charset=utf-8"),
    ],
)
def test_fixed_mime_table(call: Caller, path: str, ctype: str) -> None:
    reply = call("GET", path)
    assert reply.status == 200
    assert reply.header("content-type") == ctype
    assert reply.header("cache-control") == "no-cache"


def test_static_etag_is_content_sha256(call: Caller) -> None:
    reply = call("GET", ENTRY_JS)
    body = (STATIC / ENTRY_JS.removeprefix("/static/")).read_bytes()
    assert reply.header("etag") == f'"{hashlib.sha256(body).hexdigest()}"'
    assert reply.body == body
    assert call("GET", ENTRY_JS, headers=[("if-none-match", '"other"')]).status == 200


@pytest.mark.parametrize("ref", INDEX_REFS)
def test_every_index_reference_is_served_as_an_asset_not_the_spa_fallback(call: Caller, ref: str) -> None:
    reply = call("GET", ref)
    assert reply.status == 200
    assert reply.header("content-type") != "text/html; charset=utf-8"
    assert reply.body == (STATIC / ref.removeprefix("/static/")).read_bytes()


@pytest.mark.parametrize("path", ["/theme-init.js", "/favicon.svg"])
def test_root_level_asset_paths_are_spa_routes(call: Caller, path: str) -> None:
    # Public assets live only under /static/; the same names at the root are SPA routes (and never referenced).
    assert path not in INDEX_REFS and f'"{path}"' not in INDEX_HTML
    reply = call("GET", path)
    assert reply.header("content-type") == "text/html; charset=utf-8"


def test_head_request(call: Caller) -> None:
    reply = call("HEAD", "/api/meta")
    assert reply.status == 200
    assert_secured(reply)


# ---------------------------------------------------------------- /api/meta and /api/health

DEC = re.compile(r"^-?(0|[1-9][0-9]*)$")


def _walk_ints(value: Any, path: str = "") -> list[str]:
    bad: list[str] = []
    if isinstance(value, bool):
        return bad
    if isinstance(value, int | float):
        bad.append(path)
    elif isinstance(value, dict):
        for k, v in value.items():
            bad.extend(_walk_ints(v, f"{path}.{k}"))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            bad.extend(_walk_ints(v, f"{path}[{i}]"))
    return bad


def test_meta_skeleton_shape(call: Caller, web_app: Any) -> None:
    reply = call("GET", "/api/meta")
    assert reply.status == 200
    assert reply.header("cache-control") == "no-store"
    meta = reply.json()
    assert _walk_ints(meta) == []
    web = meta["web"]
    assert web["build_id"] == web_app.state.assets.build_id
    assert re.fullmatch(r"[0-9a-f]{64}", web["build_id"])
    assert re.fullmatch(r"[0-9a-f]{32}", web["web_instance"])
    for key in ("started_us", "server_us", "sse_clients", "sse_clients_max", "cache_entries", "exec_reconnects"):
        assert DEC.fullmatch(web[key]), key
    assert web["sse_clients_max"] == "4"
    assert meta["expected"] == {"env": "sim", "execution_group": "g1", "db_id": "ab" * 16}
    meta_exec = meta["exec"]
    assert meta_exec["state"] == "connecting"
    assert meta_exec["start"] == {"allowed": False, "reason": "CONNECTING"}
    assert meta_exec["connected"] is None and meta_exec["last_known"] is None and meta_exec["observed_boot_seq"] is None
    assert meta["launch"] is None


def test_health(call: Caller, web_app: Any) -> None:
    body = call("GET", "/api/health").json()
    assert body["ok"] is True
    assert body["web_instance"] == web_app.state.identity.web_instance


def test_meta_dec_rejects_non_int() -> None:
    from qp_web.meta import dec

    assert dec(2**63 - 1) == "9223372036854775807"
    with pytest.raises(TypeError):
        dec(True)
    with pytest.raises(TypeError):
        dec(1.0)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("kwargs", "ok"),
    [
        ({"env": "sim", "execution_group": "g1"}, True),
        ({"env": "sim", "execution_group": "g1", "db_id": "0" * 32}, True),
        ({"env": "sim", "execution_group": "g1", "db_id": "A" * 32}, False),
        ({"env": "sim", "execution_group": "g1", "db_id": "0" * 31}, False),
        ({"env": "", "execution_group": "g1"}, False),
    ],
)
def test_expected_identity_validation(kwargs: dict[str, Any], ok: bool) -> None:
    from qp_web.meta import Expected

    if ok:
        Expected(**kwargs)
    else:
        with pytest.raises(ValueError):
            Expected(**kwargs)


def test_main_rejects_bad_db_id_and_port(capsys: pytest.CaptureFixture[str]) -> None:
    from qp_web.main import EXIT_USAGE, main

    assert main(["--env", "sim", "--execution-group", "g1", "--db-id", "XYZ"]) == EXIT_USAGE
    with pytest.raises(SystemExit):
        main(["--env", "sim", "--execution-group", "g1", "--port", "0"])
    with pytest.raises(SystemExit):
        main(["--env", "sim"])
    capsys.readouterr()


def test_main_binds_loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("uvicorn")
    import uvicorn

    from qp_web import main as main_mod

    captured: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured.update(kw))
    assert main_mod.main(["--port", "18999", "--env", "sim", "--execution-group", "g1"]) == 0
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 18999
    assert captured["workers"] == 1 and captured["reload"] is False and captured["http"] == "h11"
    assert captured["server_header"] is False and captured["proxy_headers"] is False
