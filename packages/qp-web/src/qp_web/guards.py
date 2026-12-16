"""Browser cross-site protections and security response headers (pure ASGI middleware).

These are not authentication. They stop *other* web pages running in a local
browser from driving or framing the console (doc/06 §4):

* only ``Host: 127.0.0.1:<port>`` / ``localhost:<port>`` (DNS-rebinding guard);
* only GET/HEAD everywhere, POST only under ``/api/``; no CORS preflight;
* POST requires ``Content-Type: application/json``, ``X-QP-Web: 1`` and, when an
  ``Origin`` header is present, the exact same origin;
* every response carries the fixed CSP and ``nosniff`` headers, and never a
  cookie or CORS allowance.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from typing import Final

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_log = logging.getLogger("qp_web")

CSP: Final[str] = "default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; object-src 'none'"

SECURITY_HEADERS: Final[tuple[tuple[bytes, bytes], ...]] = (
    (b"content-security-policy", CSP.encode("ascii")),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
)

_STRIPPED: Final[frozenset[bytes]] = frozenset({b"set-cookie", b"server", *(name for name, _ in SECURITY_HEADERS)})

_READ_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD"})


def allowed_hosts(port: int) -> frozenset[str]:
    return frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})


def _header_values(scope: Scope, name: bytes) -> list[str]:
    raw: Iterable[tuple[bytes, bytes]] = scope.get("headers", ())
    return [v.decode("latin-1") for k, v in raw if k.lower() == name]


def _single(scope: Scope, name: bytes) -> str | None:
    values = _header_values(scope, name)
    if len(values) != 1:
        return None if not values else "\0multiple"
    return values[0]


def _is_json_content_type(value: str | None) -> bool:
    if value is None:
        return False
    media, _, params = value.partition(";")
    if media.strip().lower() != "application/json":
        return False
    params = params.strip().lower()
    return params in {"", "charset=utf-8"}


def _reject_reason(scope: Scope, hosts: frozenset[str]) -> tuple[int, str] | None:
    host = _single(scope, b"host")
    if host is None or host not in hosts:
        return 421, "E_BAD_HOST"
    method: str = scope.get("method", "")
    path: str = scope.get("path", "")
    if method in _READ_METHODS:
        return None
    if method != "POST":
        return 405, "E_METHOD"
    if not path.startswith("/api/"):
        return 405, "E_METHOD"
    origin = _single(scope, b"origin")
    if origin is not None and origin != f"http://{host}":
        return 403, "E_BAD_ORIGIN"
    if _single(scope, b"x-qp-web") != "1":
        return 403, "E_MISSING_HEADER"
    if not _is_json_content_type(_single(scope, b"content-type")):
        return 415, "E_CONTENT_TYPE"
    return None


def _with_security_headers(message: Message) -> Message:
    headers = [(k, v) for k, v in message.get("headers", ()) if k.lower() not in _STRIPPED]
    headers.extend(SECURITY_HEADERS)
    return {**message, "headers": headers}


def error_body(code: str) -> bytes:
    return json.dumps({"origin": "web", "code": code}, separators=(",", ":")).encode("utf-8")


class GuardMiddleware:
    """Reject cross-site/rebinding requests and stamp security headers on every HTTP response."""

    def __init__(self, app: ASGIApp, *, port: int) -> None:
        self._app = app
        self._hosts = allowed_hosts(port)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        started = False

        async def secured_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message = _with_security_headers(message)
            await send(message)

        rejected = _reject_reason(scope, self._hosts)
        if rejected is not None:
            status, code = rejected
            body = error_body(code)
            await secured_send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                        (b"cache-control", b"no-store"),
                    ],
                }
            )
            await secured_send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})
            return
        try:
            await self._app(scope, receive, secured_send)
        except Exception:
            # Starlette's own 500 page is produced outside this middleware and would lack the security headers.
            if started:
                raise
            _log.exception("unhandled error in %s %s", scope.get("method"), scope.get("path"))
            body = error_body("E_INTERNAL")
            await secured_send(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                        (b"cache-control", b"no-store"),
                    ],
                }
            )
            await secured_send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})
