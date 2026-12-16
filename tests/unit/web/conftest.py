"""Shared fixtures for qp-web tests: a minimal in-process ASGI driver (no httpx dependency)."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
# Lets test modules import the loopback kit (webkit.py) under --import-mode=importlib.
sys.path.insert(0, str(Path(__file__).resolve().parent))
WEB_SRC = REPO_ROOT / "packages" / "qp-web" / "src" / "qp_web"
STATIC = WEB_SRC / "static"
PORT = 18780  # test_web_server.PORT mirrors this
HOST = f"127.0.0.1:{PORT}"


@dataclass(frozen=True)
class Reply:
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str | None:
        values = self.header_all(name)
        return values[0] if values else None

    def header_all(self, name: str) -> list[str]:
        return [v for k, v in self.headers if k == name.lower()]

    def json(self) -> Any:
        return json.loads(self.body)


Caller = Callable[..., Reply]


def _call(app: Any, method: str, path: str, headers: list[tuple[str, str]], body: bytes) -> Reply:
    raw_path, _, query = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": raw_path,
        "raw_path": raw_path.encode("latin-1"),
        "query_string": query.encode("latin-1"),
        "root_path": "",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", PORT),
    }
    sent: list[dict[str, Any]] = []
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    hdrs = [(k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in start.get("headers", [])]
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return Reply(start["status"], hdrs, payload)


@pytest.fixture(scope="module")
def web_app() -> Any:
    pytest.importorskip("starlette", reason="qp-web[server] extra not installed")
    from qp_web.meta import Expected
    from qp_web.server import create_app

    return create_app(port=PORT, expected=Expected(env="sim", execution_group="g1", db_id="ab" * 16))


@pytest.fixture(scope="module")
def call(web_app: Any) -> Caller:
    def _do(
        method: str,
        path: str,
        *,
        headers: list[tuple[str, str]] | None = None,
        host: str | None = HOST,
        body: bytes = b"",
    ) -> Reply:
        hdrs = list(headers or [])
        if host is not None:
            hdrs.insert(0, ("host", host))
        return _call(web_app, method, path, hdrs, body)

    return _do
