"""Starlette application shell: static assets, SPA fallback and the read-only API skeleton."""

from __future__ import annotations

import json

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from qp_web.assets import AssetTable, load_assets
from qp_web.guards import GuardMiddleware, error_body
from qp_web.meta import JSON, Expected, WebIdentity, health_payload, meta_payload

NO_STORE = {"cache-control": "no-store"}


def _json(payload: JSON, status: int = 200) -> Response:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return Response(body, status_code=status, media_type="application/json", headers=NO_STORE)


def _api_error(status: int, code: str) -> Response:
    return Response(error_body(code), status_code=status, media_type="application/json", headers=NO_STORE)


def _etag_matches(request: Request, etag: str) -> bool:
    header = request.headers.get("if-none-match")
    if header is None:
        return False
    return header.strip() == "*" or etag in (part.strip() for part in header.split(","))


def _asset_response(request: Request, table: AssetTable, key: str) -> Response:
    asset = table.get(key)
    if asset is None:
        return Response(b"", status_code=404, headers={"cache-control": "no-store"})
    headers = {"cache-control": "no-cache", "etag": asset.etag}
    if _etag_matches(request, asset.etag):
        return Response(status_code=304, headers=headers)
    return Response(asset.body, media_type=asset.content_type, headers=headers)


def create_app(*, port: int, expected: Expected, assets: AssetTable | None = None) -> Starlette:
    table = assets if assets is not None else load_assets()
    ident = WebIdentity(build_id=table.build_id)

    async def health(request: Request) -> Response:
        return _json(health_payload(ident))

    async def meta(request: Request) -> Response:
        return _json(meta_payload(ident, expected))

    async def api_not_found(request: Request) -> Response:
        return _api_error(404, "E_NOT_FOUND")

    async def static(request: Request) -> Response:
        return _asset_response(request, table, request.path_params["path"])

    async def spa(request: Request) -> Response:
        if request.url.path == "/api":
            return _api_error(404, "E_NOT_FOUND")
        if request.url.path == "/static":
            return Response(b"", status_code=404, headers={"cache-control": "no-store"})
        return _asset_response(request, table, "index.html")

    read: list[str] = ["GET", "HEAD"]
    routes = [
        Route("/api/health", health, methods=read),
        Route("/api/meta", meta, methods=read),
        Route("/api/{rest:path}", api_not_found, methods=[*read, "POST"]),
        Route("/static/{path:path}", static, methods=read),
        Route("/{rest:path}", spa, methods=read),
    ]
    app = Starlette(routes=routes, middleware=[Middleware(GuardMiddleware, port=port)])
    app.state.identity = ident
    app.state.assets = table
    return app
