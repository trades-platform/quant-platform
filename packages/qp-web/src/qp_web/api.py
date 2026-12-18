"""HTTP API: views, subscriptions, SSE, explicit write routes, preview/receipt, platform start, deploy tools and
account onboarding (delegated to the operator-configured `qp account` command) and the config overview and its audited
Tier 2-D writes (delegated to `qp config`; restarting qp-data stays a separate `data-restart` action)."""

from __future__ import annotations

import datetime
import json
import re
import secrets
from dataclasses import dataclass
from typing import Any, TypeGuard, get_args
from urllib.parse import parse_qsl

import msgspec
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from qp_contracts.ctl.actions import (
    ACTIONS,
    AuditReceiptParams,
    AuditReceiptView,
    EmptyParams,
    FreezeParams,
    InstanceCtx,
    PauseParams,
    ResumePreviewParams,
    StratValidateParams,
    check_scope,
    is_external_request_key,
)
from qp_contracts.ctl.canonical import ctl_params_digest, resume_preview_digest
from qp_contracts.ctl.client import CtlRequestMeta
from qp_contracts.ctl.scope import parse_scope_key
from qp_contracts.enums import M1_ADJUST_MODES, AdjustMode, BarPeriod, ExecLifecycleState, FreezeReason, PauseKind
from qp_contracts.ids import REQUEST_KEY_PATTERN, SHORT_STR_PATTERN, SOURCE_ID_PATTERN, SYMBOL_PATTERN
from qp_contracts.model.ctl_views import PlatformConfigView, ResumePreviewView, RuntimeInfoView
from qp_contracts.model.data_inspect import (
    BLOCKS_PAGE_MAX,
    DATA_MAINT_OP_ID_PATTERN,
    ROWS_DAYS_MAX,
    SERIES_PAGE_MAX,
    CachedRowsView,
    DataBlocksPage,
    DataInspectSummary,
    DataMaintResultView,
    DataSeriesPage,
)
from qp_web.ctlconn import CtlDisconnected
from qp_web.datafeed import DataFeedBusy, DataFeedError, browser_batch
from qp_web.intcodec import IntCodecError, from_wire, to_wire
from qp_web.meta import dec
from qp_web.offline import read_json
from qp_web.runtime import (
    DEPLOY_TOOLS,
    TOOL_REFUSED_EXIT,
    SubError,
    ViewError,
    WebRuntime,
    run_tool,
    to_wire_job,
    tool_argv,
)
from qp_web.settings import EXPLORER_SYMBOLS_MAX, GATEWAY_URL_MAX, SettingsError, Snapshot, os_user
from qp_web.settings import to_wire as settings_to_wire
from qp_web.views import BadKey, parse_full_key, parse_view_key

_REQUEST_KEY = re.compile(REQUEST_KEY_PATTERN)
_DEC = re.compile(r"^(0|[1-9][0-9]*)$")
NO_STORE = {"cache-control": "no-store"}
# `qp config` write bodies (ctx is checked here and stripped; the rest goes verbatim to `qp config <op> --request -`).
CONFIG_WRITE_BODIES: dict[str, set[str]] = {
    "stage": {"ctx", "request_key", "expected", "changes"},
    "apply": {"ctx", "request_key", "expected", "scope"},
    "discard": {"ctx", "request_key", "expected"},
    "revert": {"ctx", "request_key", "expected", "key"},
    "rollback": {"ctx", "request_key", "expected", "scope"},
}
CONFIG_ACCEPT_BODY = {"ctx", "request_key", "expected", "manual", "confirm_text", "gateway_authorized_confirmed"}
_CONFIG_REQUEST_KEY = re.compile(r"^web\.[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def jresp(payload: Any, status: int = 200, headers: dict[str, str] | None = None) -> Response:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return Response(body, status_code=status, media_type="application/json", headers={**NO_STORE, **(headers or {})})


def web_error(status: int, code: str, **extra: Any) -> Response:
    headers = {}
    if "retry_after" in extra:
        headers["retry-after"] = str(extra.pop("retry_after"))
    return jresp({"origin": "web", "forwarded": False, "code": code, **extra}, status, headers)


def view_error(exc: ViewError) -> Response:
    extra: dict[str, Any] = {}
    if exc.retry_after is not None:
        extra["retry_after"] = exc.retry_after
    if exc.capability is not None:
        extra.update(capability=exc.capability, advice="CLI")
    return web_error(exc.status, exc.code, **extra)


async def read_json_body(request: Request, limit: int = 1 << 20) -> Any:
    body = await request.body()
    if len(body) > limit:
        raise _BodyError("E_TOO_LARGE")
    try:
        return json.loads(body)
    except ValueError as exc:
        raise _BodyError("E_BAD_JSON") from exc


class _BodyError(Exception):
    pass


# ---------------------------------------------------------------------------------------------- write routes


@dataclass(frozen=True, slots=True)
class WriteRoute:
    path: str
    action: str
    capabilities: tuple[str, ...] = ("scoped_writes",)


WRITE_ROUTES: tuple[WriteRoute, ...] = (
    WriteRoute("pause", "pause"),
    WriteRoute("freeze", "freeze"),
    WriteRoute("withdraw", "withdraw"),
    WriteRoute("shutdown", "shutdown"),
    WriteRoute("shutdown-abort", "shutdown_abort"),
    WriteRoute("data-restart", "data_restart"),
    WriteRoute("data-maint", "data_maint", ("scoped_writes", "data_maint")),
    WriteRoute("resume-manual", "resume", ("scoped_writes", "resume_preview")),
    WriteRoute("strat-deploy", "strat_deploy"),
    WriteRoute("strat-switch", "strat_switch", ("scoped_writes", "switch_cas")),
    WriteRoute("strat-start", "strat_start"),
    WriteRoute("strat-stop", "strat_stop"),
    WriteRoute("strat-restart", "strat_restart"),
)


@dataclass(frozen=True, slots=True)
class ParsedWrite:
    route: WriteRoute
    ctx: InstanceCtx
    request_key: str
    scope_key: str
    params: msgspec.Struct


class WriteRejected(Exception):
    def __init__(self, status: int, code: str, **extra: Any) -> None:
        super().__init__(code)
        self.status, self.code, self.extra = status, code, extra


def parse_write(route: WriteRoute, body: Any) -> ParsedWrite:
    if not isinstance(body, dict) or set(body) != {"ctx", "request_key", "scope_key", "params"}:
        raise WriteRejected(400, "E_INVALID_BODY", field="body")
    rk, sk = body["request_key"], body["scope_key"]
    if not isinstance(rk, str) or not _REQUEST_KEY.fullmatch(rk) or not is_external_request_key(rk):
        raise WriteRejected(400, "E_INVALID_PARAMS", field="request_key")
    if not isinstance(sk, str):
        raise WriteRejected(400, "E_SCOPE", field="scope_key")
    try:
        scope = parse_scope_key(sk)
    except ValueError as exc:
        raise WriteRejected(400, "E_SCOPE", field="scope_key") from exc
    spec = ACTIONS[route.action]
    raw_params = body["params"]
    if not isinstance(raw_params, dict):
        raise WriteRejected(400, "E_INVALID_PARAMS", field="params")
    if route.action == "resume":
        if "require_kind" in raw_params or "verify_audit_id" in raw_params:
            raise WriteRejected(400, "E_INVALID_PARAMS", field="params.require_kind")
        raw_params = {**raw_params, "require_kind": PauseKind.MANUAL.value}
    try:
        ctx = from_wire(body["ctx"], InstanceCtx)
        params = from_wire(raw_params, spec.params_type)
    except IntCodecError as exc:
        raise WriteRejected(400, "E_INVALID_PARAMS", field=exc.path) from exc
    except (msgspec.ValidationError, TypeError) as exc:
        raise WriteRejected(400, "E_INVALID_PARAMS", field="params", reason=str(exc)[:200]) from exc
    if isinstance(params, FreezeParams) and (params.reason != FreezeReason.OPERATOR or params.evidence is not None):
        raise WriteRejected(400, "E_INVALID_PARAMS", field="params.reason")
    if not check_scope(spec, scope, params):
        raise WriteRejected(400, "E_SCOPE", field="scope_key")
    return ParsedWrite(route, ctx, rk, sk, params)


def required_caps(pw: ParsedWrite) -> tuple[str, ...]:
    caps = pw.route.capabilities
    if isinstance(pw.params, PauseParams) and pw.params.cancel_open:
        caps = (*caps, "pause_cancel_open")
    return caps


# ---------------------------------------------------------------------------------------------- cached-bar view

_SYMBOL = re.compile(SYMBOL_PATTERN)
_UINT = re.compile(r"^(0|[1-9][0-9]{0,18})$")
_COUNT = re.compile(r"^[1-9][0-9]{0,2}$")
BAR_PERIODS: frozenset[str] = frozenset(get_args(BarPeriod))
ADJUST_MODES: frozenset[str] = frozenset(get_args(AdjustMode))
BARS_COUNT_MAX = 500
BARS_COUNT_DEFAULT = "100"
HISTORY_SPAN_MAX_US = 31 * 86_400_000_000
_DATA_KEYS = {
    "bars": frozenset({"mode", "symbol", "period", "adjust_mode", "count"}),
    "history": frozenset({"mode", "symbol", "period", "adjust_mode", "start_us", "end_us"}),
}

# qp-data code -> (HTTP status, Retry-After seconds). Anything else is a protocol error (502 E_DATA_PROTOCOL).
DATA_ERROR_MAP: dict[str, tuple[int, int | None]] = {
    "E_ADJUST_UNSUPPORTED": (422, None),
    "E_UNSUPPORTED": (422, None),
    "E_ADJUST_RANGE": (422, None),
    "E_BAD_REQUEST": (400, None),
    "E_HISTORY_CONFLICT": (409, None),
    "E_CALENDAR": (503, None),
    **dict.fromkeys(
        ("E_HISTORY_UNAVAILABLE", "E_CAPACITY", "E_HEAVY_LIMIT", "E_NO_SOURCE", "E_UPSTREAM_IO", "E_UPSTREAM_HTTP"),
        (503, 5),
    ),
    **dict.fromkeys(("E_INSTANCE_MISMATCH", "E_SNAPSHOT_EXPIRED", "E_SNAPSHOT_AHEAD"), (503, 1)),
}
DATA_DETAIL_MAX = 500


class DataParamError(Exception):
    def __init__(self, status: int, code: str, field: str | None = None) -> None:
        super().__init__(code)
        self.status, self.code, self.field = status, code, field


@dataclass(frozen=True, slots=True)
class DataQuery:
    req_type: str
    payload: dict[str, Any]
    echo: dict[str, str]
    symbol: str
    period: str
    adjust_mode: str


def parse_data_query(raw_q: str) -> DataQuery:
    """Whitelist the query string of `GET /api/data/bars`; nothing outside it ever reaches qp-data."""
    try:
        pairs = parse_qsl(raw_q, keep_blank_values=True, strict_parsing=bool(raw_q), max_num_fields=8)
    except ValueError as exc:
        raise DataParamError(400, "E_INVALID_PARAMS", "query") from exc
    q: dict[str, str] = {}
    for k, v in pairs:
        if k in q:
            raise DataParamError(400, "E_INVALID_PARAMS", k)
        q[k] = v
    mode = q.get("mode", "bars")
    if mode not in _DATA_KEYS:
        raise DataParamError(400, "E_INVALID_PARAMS", "mode")
    extra = sorted(set(q) - _DATA_KEYS[mode])
    if extra:
        raise DataParamError(400, "E_INVALID_PARAMS", extra[0])
    symbol = q.get("symbol", "")
    if not _SYMBOL.fullmatch(symbol):
        raise DataParamError(400, "E_INVALID_PARAMS", "symbol")
    period = q.get("period", "")
    if period not in BAR_PERIODS:
        raise DataParamError(400, "E_INVALID_PARAMS", "period")
    adjust = q.get("adjust_mode", "NONE")
    if adjust not in ADJUST_MODES:
        raise DataParamError(400, "E_INVALID_PARAMS", "adjust_mode")
    if adjust not in M1_ADJUST_MODES:
        raise DataParamError(422, "E_ADJUST_UNSUPPORTED", "adjust_mode")
    echo = {"mode": mode, "symbol": symbol, "period": period, "adjust_mode": adjust}
    if mode == "bars":
        count = q.get("count", BARS_COUNT_DEFAULT)
        if not _COUNT.fullmatch(count) or int(count) > BARS_COUNT_MAX:
            raise DataParamError(400, "E_INVALID_PARAMS", "count")
        payload: dict[str, Any] = {
            "symbol": symbol,
            "period": period,
            "count": int(count),
            "require_single_source": False,
            "adjust_mode": adjust,
        }
        return DataQuery("bars_req", payload, {**echo, "count": count}, symbol, period, adjust)
    bounds: list[int] = []
    for name in ("start_us", "end_us"):
        val = q.get(name, "")
        if not _UINT.fullmatch(val) or int(val) >= 2**63:
            raise DataParamError(400, "E_INVALID_PARAMS", name)
        bounds.append(int(val))
    start, end = bounds
    if start >= end:
        raise DataParamError(400, "E_INVALID_PARAMS", "end_us")
    if end - start > HISTORY_SPAN_MAX_US:
        raise DataParamError(400, "E_INVALID_PARAMS", "end_us")
    payload = {
        "request": {"symbols": [symbol], "period": period, "start_us": start, "end_us": end, "adjust_mode": adjust},
        "require_single_source": False,
    }
    return DataQuery(
        "history_req", payload, {**echo, "start_us": str(start), "end_us": str(end)}, symbol, period, adjust
    )


# Inspection reads add one code to the cached-bar mapping; `E_UNKNOWN_MSG` (an older qp-data) is answered by web.
INSPECT_ERROR_MAP: dict[str, tuple[int, int | None]] = {**DATA_ERROR_MAP, "E_NOT_FOUND": (404, None)}
_OP_ID = re.compile(DATA_MAINT_OP_ID_PATTERN)


def data_error(code: str, detail: Any, table: dict[str, tuple[int, int | None]] = DATA_ERROR_MAP) -> Response:
    status, retry_after = table[code]
    headers = None if retry_after is None else {"retry-after": str(retry_after)}
    text = detail[:DATA_DETAIL_MAX] if isinstance(detail, str) else None
    return jresp({"origin": "data", "code": code, "detail": text}, status, headers)


def _is_int(v: Any) -> TypeGuard[int]:
    return isinstance(v, int) and not isinstance(v, bool)


@dataclass(frozen=True, slots=True)
class _Read:
    """One validated inspection answer and the instance / generation it came from."""

    body: Any
    raw: Any
    feed_instance: str
    run_id: str | None
    as_of_us: int
    day: str | None
    rolls: int

    def envelope(self, request: dict[str, str], body: Any) -> Response:
        return jresp(
            {
                "origin": "data",
                "feed_instance": self.feed_instance,
                "run_id": self.run_id,
                "as_of_us": str(self.as_of_us),
                "generation": {"day": self.day, "rolls": str(self.rolls)},
                "request": request,
                "body": body,
            }
        )


# Inspection query strings: one whitelist per request (and per tier); anything else is 400 E_INVALID_PARAMS{field}.
_SOURCE_ID = re.compile(SOURCE_ID_PATTERN)
_SYMBOL_PREFIX = re.compile(r"^[0-9]{1,6}(?:\.(?:SH|SZ))?$")
_CURSOR = re.compile(SHORT_STR_PATTERN)
_LIMIT = re.compile(r"^[1-9][0-9]{0,2}$")
INSPECT_TIERS: tuple[str, ...] = ("HISTORY", "LIVE", "STAGING", "PREFIX")
_FILTERS = frozenset({"symbol", "symbol_prefix", "period", "after", "limit"})
_SERIES_KEYS: dict[str, frozenset[str]] = {
    "HISTORY": _FILTERS | {"tier", "source_id", "adjust_mode"},
    "LIVE": _FILTERS | {"tier"},  # Live(D) is not partitioned by source or adjust mode
    "STAGING": _FILTERS | {"tier", "source_id", "adjust_mode"},
    "PREFIX": _FILTERS | {"tier", "source_id"},  # day prefixes are unadjusted
}
_SERIES_REQUIRED = frozenset({"source_id", "symbol", "period"})
_BLOCKS_KEYS = _SERIES_REQUIRED | {"adjust_mode", "after", "limit"}
_RANGED_REQUIRED = _SERIES_REQUIRED | {"start_day", "end_day"}
_ROWS_KEYS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "HISTORY": (_RANGED_REQUIRED | {"tier", "adjust_mode"}, _RANGED_REQUIRED),
    "STAGING": (_RANGED_REQUIRED | {"tier", "adjust_mode"}, _RANGED_REQUIRED),
    "LIVE": (frozenset({"tier", "symbol", "period"}), frozenset({"symbol", "period"})),
    "PREFIX": (_SERIES_REQUIRED | {"tier"}, _SERIES_REQUIRED),
}


def _calendar_day(v: str) -> datetime.date | None:
    if not re.fullmatch(r"[0-9]{8}", v):
        return None
    try:
        return datetime.date(int(v[:4]), int(v[4:6]), int(v[6:8]))
    except ValueError:
        return None


def _field_ok(name: str, v: str, kind: str) -> bool:
    if name == "tier":
        return v in INSPECT_TIERS
    if name == "source_id":
        return _SOURCE_ID.fullmatch(v) is not None
    if name == "symbol":
        return _SYMBOL.fullmatch(v) is not None
    if name == "symbol_prefix":
        return _SYMBOL_PREFIX.fullmatch(v) is not None
    if name == "period":
        return v in BAR_PERIODS
    if name == "adjust_mode":
        return v in ADJUST_MODES
    if name == "after":
        return _calendar_day(v) is not None if kind == "blocks" else _CURSOR.fullmatch(v) is not None
    if name == "limit":
        ceiling = BLOCKS_PAGE_MAX if kind == "blocks" else SERIES_PAGE_MAX
        return _LIMIT.fullmatch(v) is not None and int(v) <= ceiling
    if name in ("start_day", "end_day"):
        return _calendar_day(v) is not None
    return False


def parse_inspect_query(kind: str, raw_q: str) -> tuple[dict[str, Any], dict[str, str]]:
    """Whitelist one inspection query string (`series` / `blocks` / `rows`): `(payload for qp-data, echo)`.

    Nothing outside the whitelist ever reaches qp-data; `limit` goes out as an integer, everything else as given.
    """
    try:
        pairs = parse_qsl(raw_q, keep_blank_values=True, strict_parsing=bool(raw_q), max_num_fields=12)
    except ValueError as exc:
        raise DataParamError(400, "E_INVALID_PARAMS", "query") from exc
    q: dict[str, str] = {}
    for k, v in pairs:
        if k in q:
            raise DataParamError(400, "E_INVALID_PARAMS", k)
        q[k] = v
    if kind == "blocks":
        allowed, required = _BLOCKS_KEYS, _SERIES_REQUIRED
    else:
        tier = q.get("tier", "")
        if tier not in INSPECT_TIERS:
            raise DataParamError(400, "E_INVALID_PARAMS", "tier")
        if kind == "series":
            allowed, required = _SERIES_KEYS[tier], frozenset()
        else:
            allowed, required = _ROWS_KEYS[tier]
    extra = sorted(set(q) - allowed)
    if extra:
        raise DataParamError(400, "E_INVALID_PARAMS", extra[0])
    missing = sorted(required - set(q))
    if missing:
        raise DataParamError(400, "E_INVALID_PARAMS", missing[0])
    for name in sorted(q):
        if not _field_ok(name, q[name], kind):
            raise DataParamError(400, "E_INVALID_PARAMS", name)
    if "symbol" in q and "symbol_prefix" in q:
        raise DataParamError(400, "E_INVALID_PARAMS", "symbol_prefix")
    if kind == "rows" and "start_day" in q:
        start, end = _calendar_day(q["start_day"]), _calendar_day(q["end_day"])
        assert start is not None and end is not None  # noqa: S101 - checked above
        if start > end:
            raise DataParamError(400, "E_INVALID_PARAMS", "end_day")
        if q["period"] != "1d" and start != end:
            raise DataParamError(400, "E_INVALID_PARAMS", "end_day")  # minute periods: one day at a time
        if (end - start).days + 1 > ROWS_DAYS_MAX:
            raise DataParamError(400, "E_INVALID_PARAMS", "end_day")
    payload: dict[str, Any] = {k: (int(v) if k == "limit" else v) for k, v in q.items()}
    return payload, q


def _rows_echo_ok(view: CachedRowsView, q: dict[str, str]) -> bool:
    if (view.tier, view.symbol, view.period) != (q["tier"], q["symbol"], q["period"]):
        return False
    if view.adjust_mode != q.get("adjust_mode", "NONE"):
        return False
    if "source_id" in q and view.source_id != q["source_id"]:
        return False
    return (view.start_day, view.end_day) == (q.get("start_day"), q.get("end_day"))


class Api:
    def __init__(self, rt: WebRuntime) -> None:
        self.rt = rt

    # ---------------- views
    async def view(self, request: Request) -> Response:
        name = request.path_params["name"]
        raw_q = request.scope.get("query_string", b"").decode("latin-1")
        try:
            parsed = parse_view_key(name, raw_q)
        except KeyError:
            return web_error(404, "E_NOT_FOUND")
        except BadKey as exc:
            return web_error(400, "E_BAD_KEY", detail=str(exc)[:200])
        fresh = request.headers.get("qp-read")
        try:
            if fresh is not None:
                if fresh != "fresh" or name != "resume_preview":
                    return web_error(400, "E_BAD_REQUEST")
                entry, _ = await self.rt.cache.fresh_read(parsed)
            else:
                entry = await self.rt.cache.read_through(parsed)
        except ViewError as exc:
            return view_error(exc)
        cache = self.rt.cache
        meta = cache.meta(entry)
        etag = cache.etag(entry)
        headers = {
            "etag": etag,
            "cache-control": "no-cache",
            "qp-cache-epoch": meta["cache_epoch"],
            "qp-view-ver": meta["ver"] or "",
            "qp-as-of-us": meta["as_of_us"] or "",
            "qp-stale": "true" if meta["stale"] else "false",
        }
        inm = request.headers.get("if-none-match")
        if fresh is None and inm is not None and inm.strip() == etag:
            return Response(status_code=304, headers=headers)
        assert entry.data is not None  # noqa: S101 - read_through raises when no data exists
        body = b'{"meta":' + json.dumps(meta, separators=(",", ":")).encode() + b',"data":' + entry.data + b"}"
        return Response(body, media_type="application/json", headers=headers)

    # ---------------- cached-bar view (read-only, one short DataFeed connection per query)
    async def data_bars(self, request: Request) -> Response:
        if request.headers.getlist("x-qp-web") != ["1"]:
            return web_error(403, "E_MISSING_HEADER")
        try:
            q = parse_data_query(request.scope.get("query_string", b"").decode("latin-1"))
        except DataParamError as exc:
            return web_error(exc.status, exc.code, **({} if exc.field is None else {"field": exc.field}))
        rt = self.rt
        if rt.inspector.busy or not rt.data_bucket.take():
            return web_error(503, "E_VIEW_PENDING", retry_after=1)
        try:
            target = rt.data_target()
        except ViewError as exc:
            return view_error(exc)
        try:
            answer = await rt.inspector.query(target.feed_addr, q.req_type, q.payload)
        except DataFeedBusy:
            return web_error(503, "E_VIEW_PENDING", retry_after=1)
        except DataFeedError as exc:
            return web_error(exc.status, exc.code)
        p = answer.p
        if p.get("status") == "ERR":
            code = p.get("code")
            if isinstance(code, str) and code in DATA_ERROR_MAP:
                return data_error(code, p.get("detail"))
            return web_error(502, "E_DATA_PROTOCOL")
        if p.get("status") != "OK":
            return web_error(502, "E_DATA_PROTOCOL")
        if q.req_type == "bars_req":
            raw = p.get("batch")
        elif p.get("tick_batch") is not None:
            return web_error(502, "E_DATA_PROTOCOL")
        else:
            raw = p.get("bar_batch")
        try:
            batch = browser_batch(raw, symbol=q.symbol, period=q.period, adjust_mode=q.adjust_mode)
        except DataFeedError as exc:
            return web_error(exc.status, exc.code)
        return jresp(
            {
                "origin": "data",
                "feed_instance": answer.feed_instance,
                "run_id": target.run_id,
                "request": q.echo,
                "batch": batch,
            }
        )

    # ---------------- qp-data inspection (read-only, cache direct; same short-connection channel as data_bars)
    async def data_inspect_summary(self, request: Request) -> Response:
        return await self._inspect_simple(request, "inspect_summary_req", {}, "summary", DataInspectSummary, {})

    async def data_inspect_maint(self, request: Request) -> Response:
        op_id = request.path_params["op_id"]
        if not _OP_ID.fullmatch(op_id):
            return web_error(400, "E_INVALID_PARAMS", field="op_id")
        return await self._inspect_simple(
            request, "maint_result_req", {"op_id": op_id}, "result", DataMaintResultView, {"op_id": op_id}
        )

    async def data_inspect_series(self, request: Request) -> Response:
        return await self._inspect_query(request, "series", "inspect_series_req", "page", DataSeriesPage)

    async def data_inspect_blocks(self, request: Request) -> Response:
        return await self._inspect_query(request, "blocks", "inspect_blocks_req", "page", DataBlocksPage)

    async def data_inspect_rows(self, request: Request) -> Response:
        return await self._inspect_query(request, "rows", "inspect_rows_req", "rows", CachedRowsView)

    async def _inspect_simple(
        self, request: Request, req_type: str, payload: dict[str, Any], key: str, dto: type[Any], echo: dict[str, str]
    ) -> Response:
        """Summary / maintenance result: no query parameters at all."""
        if request.headers.getlist("x-qp-web") != ["1"]:
            return web_error(403, "E_MISSING_HEADER")
        if request.scope.get("query_string", b""):
            return web_error(400, "E_INVALID_PARAMS", field="query")
        got = await self._inspect_read(req_type, payload, key, dto)
        if isinstance(got, Response):
            return got
        body = got.body
        if isinstance(body, DataInspectSummary) and body.feed_instance != got.feed_instance:
            return web_error(502, "E_DATA_PROTOCOL")
        if any(getattr(body, k) != v for k, v in echo.items()):
            return web_error(502, "E_DATA_PROTOCOL")
        return got.envelope(echo, to_wire(body))

    async def _inspect_query(self, request: Request, kind: str, req_type: str, key: str, dto: type[Any]) -> Response:
        """Series / blocks / rows: a whitelisted query string, then the answer is checked against what was asked."""
        if request.headers.getlist("x-qp-web") != ["1"]:
            return web_error(403, "E_MISSING_HEADER")
        try:
            payload, echo = parse_inspect_query(kind, request.scope.get("query_string", b"").decode("latin-1"))
        except DataParamError as exc:
            return web_error(exc.status, exc.code, **({} if exc.field is None else {"field": exc.field}))
        got = await self._inspect_read(req_type, payload, key, dto)
        if isinstance(got, Response):
            return got
        body = got.body
        if isinstance(body, DataSeriesPage):
            if body.tier != echo["tier"]:
                return web_error(502, "E_DATA_PROTOCOL")
            return got.envelope(echo, to_wire(body))
        if isinstance(body, CachedRowsView):
            if not _rows_echo_ok(body, echo):
                return web_error(502, "E_DATA_PROTOCOL")
            raw_batch = got.raw.get("batch") if isinstance(got.raw, dict) else None
            try:
                batch = browser_batch(raw_batch, symbol=body.symbol, period=body.period, adjust_mode=body.adjust_mode)
            except DataFeedError as exc:
                return web_error(exc.status, exc.code)
            return got.envelope(echo, {**to_wire(body), "batch": batch})
        return got.envelope(echo, to_wire(body))

    async def _inspect_read(self, req_type: str, payload: dict[str, Any], key: str, dto: type[Any]) -> Response | _Read:
        rt = self.rt
        if rt.inspector.busy or not rt.inspect_bucket.take():
            return web_error(503, "E_VIEW_PENDING", retry_after=1)
        try:
            target = rt.data_target()
        except ViewError as exc:
            return view_error(exc)
        try:
            answer = await rt.inspector.query(target.feed_addr, req_type, payload)
        except DataFeedBusy:
            return web_error(503, "E_VIEW_PENDING", retry_after=1)
        except DataFeedError as exc:
            return web_error(exc.status, exc.code)
        p = answer.p
        if p.get("status") == "ERR":
            code = p.get("code")
            if code == "E_UNKNOWN_MSG":
                return web_error(501, "E_DATA_INSPECT_UNSUPPORTED")
            if isinstance(code, str) and code in INSPECT_ERROR_MAP:
                return data_error(code, p.get("detail"), INSPECT_ERROR_MAP)
            return web_error(502, "E_DATA_PROTOCOL")
        gen, as_of = p.get("generation"), p.get("as_of_us")
        if p.get("status") != "OK" or not isinstance(gen, dict) or not _is_int(as_of):
            return web_error(502, "E_DATA_PROTOCOL")
        day, rolls = gen.get("day"), gen.get("rolls")
        if (day is not None and not isinstance(day, str)) or not _is_int(rolls):
            return web_error(502, "E_DATA_PROTOCOL")
        raw = p.get(key)
        try:
            body = msgspec.convert(raw, dto, strict=True)
        except (msgspec.ValidationError, TypeError, ValueError):
            return web_error(502, "E_DATA_PROTOCOL")
        return _Read(body, raw, answer.feed_instance, target.run_id, as_of, day, rolls)

    # ---------------- subscriptions & events
    async def subscriptions(self, request: Request) -> Response:
        try:
            body = await read_json_body(request)
        except _BodyError as exc:
            return web_error(400, str(exc))
        if not isinstance(body, dict) or set(body) != {"client_id", "rev", "keys"}:
            return web_error(400, "E_INVALID_BODY")
        cid, rev, keys = body["client_id"], body["rev"], body["keys"]
        if not isinstance(cid, str) or not isinstance(rev, str) or not _DEC.fullmatch(rev):
            return web_error(400, "E_INVALID_BODY")
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            return web_error(400, "E_INVALID_BODY")
        try:
            n = await self.rt.set_subscriptions(cid, int(rev), keys)
        except SubError as exc:
            extra = {} if exc.detail is None else {"detail": exc.detail}
            return web_error(exc.status, exc.code, **extra)
        return jresp({"rev": rev, "keys_accepted": str(n)})

    async def events(self, request: Request) -> Response:
        return StreamingResponse(
            self.rt.hub.stream(request.is_disconnected),
            media_type="text/event-stream",
            headers={"cache-control": "no-store", "x-accel-buffering": "no"},
        )

    async def meta(self, request: Request) -> Response:
        return jresp(self.rt.meta())

    # ---------------- writes
    def _gate(self, pw: ParsedWrite) -> Response | None:
        link = self.rt.link
        if not link.connected or link.write is None:
            return web_error(503, "E_EXEC_UNAVAILABLE", advice="CLI")
        for cap in required_caps(pw):
            if cap not in link.capabilities:
                return web_error(503, "E_CAPABILITY", capability=cap, advice="CLI")
        return None

    async def write(self, request: Request, route: WriteRoute) -> Response:
        try:
            body = await read_json_body(request)
            pw = parse_write(route, body)
        except _BodyError as exc:
            return web_error(400, str(exc))
        except WriteRejected as exc:
            return web_error(exc.status, exc.code, **exc.extra)
        gated = self._gate(pw)
        if gated is not None:
            return gated
        bucket = self.rt.write_buckets.get(route.path)
        if bucket is not None and not bucket.take():
            return web_error(429, "E_RATE", retry_after=bucket.retry_after_s())
        conn = self.rt.link.write
        assert conn is not None  # noqa: S101 - checked by _gate
        meta = CtlRequestMeta(scope_key=pw.scope_key, ctx=pw.ctx, request_key=pw.request_key)
        try:
            answer = await conn.request(
                route.action, pw.params, meta=meta, timeout_s=self.rt.cfg.timing.write_timeout_s
            )
        except (CtlDisconnected, TimeoutError):
            return jresp({"origin": "web", "forwarded": True, "code": "E_DELIVERY_UNKNOWN"}, 502)
        return self._exec_answer(route.action, answer.resp)

    @staticmethod
    def _exec_answer(action: str, resp: Any) -> Response:
        if resp.status == "OK":
            result: Any = None
            if not isinstance(resp.result, msgspec.UnsetType):
                try:
                    result = to_wire(msgspec.msgpack.decode(resp.result, type=ACTIONS[action].result_type))
                except (msgspec.DecodeError, msgspec.ValidationError):
                    return jresp({"origin": "exec", "status": "OK", "code": "E_INTERNAL", "result": None}, 502)
            return jresp({"origin": "exec", "status": "OK", "result": result})
        detail = None if resp.detail is None else to_wire(resp.detail)
        code = resp.code.value if resp.code is not None else "E_INTERNAL"
        status = 502 if code == "E_INTERNAL" else 409
        return jresp({"origin": "exec", "status": "ERR", "code": code, "field": resp.field, "detail": detail}, status)

    # ---------------- read-only actions
    async def _read_action(self, action: str, params: msgspec.Struct, cap: str | None) -> Any:
        link = self.rt.link
        if not link.connected or link.read is None:
            raise WriteRejected(503, "E_EXEC_UNAVAILABLE")
        if cap is not None and cap not in link.capabilities:
            raise WriteRejected(501 if cap == "audit_receipt" else 503, "E_CAPABILITY", capability=cap)
        if not self.rt.budget.take("P1"):
            raise WriteRejected(503, "E_VIEW_PENDING", retry_after=1)
        try:
            answer = await link.read.request(action, params, timeout_s=self.rt.cfg.timing.read_through_wait_s)
        except (CtlDisconnected, TimeoutError) as exc:
            raise WriteRejected(503, "E_EXEC_UNAVAILABLE") from exc
        resp = answer.resp
        if resp.status != "OK" or isinstance(resp.result, msgspec.UnsetType):
            raise WriteRejected(409, resp.code.value if resp.code else "E_INTERNAL", origin="exec")
        try:
            return msgspec.msgpack.decode(resp.result, type=ACTIONS[action].result_type)
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            raise WriteRejected(502, "E_EXEC_BAD_RESULT", origin="exec") from exc

    async def receipt(self, request: Request) -> Response:
        key = request.path_params["request_key"]
        if not _REQUEST_KEY.fullmatch(key) or not is_external_request_key(key):
            return web_error(400, "E_INVALID_PARAMS", field="request_key")
        try:
            view = await self._read_action("audit_receipt", AuditReceiptParams(request_key=key), "audit_receipt")
        except WriteRejected as exc:
            return self._rejected(exc)
        return jresp({"origin": "exec", "receipt": to_wire(view)})

    async def audit_receipt(self, request: Request) -> Response:
        """Receipt plus a same-digest check against the original request (detects a reused request key)."""
        try:
            body = await read_json_body(request)
        except _BodyError as exc:
            return web_error(400, str(exc))
        route = next((r for r in WRITE_ROUTES if isinstance(body, dict) and r.path == body.get("route")), None)
        if route is None or not isinstance(body, dict):
            return web_error(400, "E_INVALID_BODY")
        try:
            pw = parse_write(route, {k: body.get(k) for k in ("ctx", "request_key", "scope_key", "params")})
            view = await self._read_action(
                "audit_receipt", AuditReceiptParams(request_key=pw.request_key), "audit_receipt"
            )
        except WriteRejected as exc:
            return self._rejected(exc)
        assert isinstance(view, AuditReceiptView)  # noqa: S101 - decoded with the registered result type
        _, digest = ctl_params_digest(route.action, pw.scope_key, pw.params)
        if view.state == "NOT_FOUND":
            outcome = "NOT_FOUND"
        elif view.digest != digest:
            outcome = "KEY_REUSED"
        elif view.same_boot is False:
            outcome = "PRIOR_BOOT"
        else:
            outcome = "COMMITTED"
        return jresp({"origin": "exec", "outcome": outcome, "expected_digest": digest, "receipt": to_wire(view)})

    async def resume_preview(self, request: Request) -> Response:
        """Fresh (cache-bypassing) preview read with producer digest verification and optional expected digest."""
        try:
            body = await read_json_body(request)
        except _BodyError as exc:
            return web_error(400, str(exc))
        if not isinstance(body, dict) or not {"pause_id", "pause_ver"} <= set(body) <= {
            "pause_id",
            "pause_ver",
            "expect_digest",
        }:
            return web_error(400, "E_INVALID_BODY")
        try:
            params = from_wire({"pause_id": body["pause_id"], "pause_ver": body["pause_ver"]}, ResumePreviewParams)
        except (IntCodecError, msgspec.ValidationError):
            return web_error(400, "E_INVALID_PARAMS", field="params")
        key = parse_full_key(f"resume_preview?pause_id={_q(params.pause_id)}&pause_ver={params.pause_ver}")
        try:
            entry, view = await self.rt.cache.fresh_read(key)
        except ViewError as exc:
            return view_error(exc)
        assert isinstance(view, ResumePreviewView)  # noqa: S101 - decoded with the registered result type
        digest_ok = resume_preview_digest(view) == view.evidence_digest
        expect = body.get("expect_digest")
        return jresp(
            {
                "origin": "exec",
                "meta": self.rt.cache.meta(entry),
                "digest_ok": digest_ok,
                "match": expect is not None and digest_ok and expect == view.evidence_digest,
                "view": to_wire(view),
            }
        )

    async def validate(self, request: Request) -> Response:
        try:
            body = await read_json_body(request)
            params = from_wire(body, StratValidateParams)
            result = await self._read_action("strat_validate", params, None)
        except _BodyError as exc:
            return web_error(400, str(exc))
        except IntCodecError as exc:
            return web_error(400, "E_INVALID_PARAMS", field=exc.path)
        except msgspec.ValidationError as exc:
            return web_error(400, "E_INVALID_PARAMS", reason=str(exc)[:200])
        except WriteRejected as exc:
            return self._rejected(exc)
        return jresp({"origin": "exec", "result": to_wire(result)})

    @staticmethod
    def _rejected(exc: WriteRejected) -> Response:
        extra = dict(exc.extra)
        origin = extra.pop("origin", "web")
        headers = {}
        if "retry_after" in extra:
            headers["retry-after"] = str(extra.pop("retry_after"))
        return jresp({"origin": origin, "forwarded": origin == "exec", "code": exc.code, **extra}, exc.status, headers)

    # ---------------- platform start
    async def platform_start(self, request: Request) -> Response:
        try:
            body = await read_json_body(request)
        except _BodyError as exc:
            return web_error(400, str(exc))
        if not isinstance(body, dict) or set(body) != {"launch_key", "observed_boot_seq"}:
            return web_error(400, "E_INVALID_BODY")
        lk, obs = body["launch_key"], body["observed_boot_seq"]
        if not isinstance(lk, str) or not _REQUEST_KEY.fullmatch(lk):
            return web_error(400, "E_INVALID_PARAMS", field="launch_key")
        if obs is not None and (not isinstance(obs, str) or not _DEC.fullmatch(obs)):
            return web_error(400, "E_INVALID_PARAMS", field="observed_boot_seq")
        async with self.rt.launcher.lock:
            if self.rt.launcher.in_flight:
                return web_error(409, "E_START_BLOCKED", reason="LAUNCH_IN_FLIGHT")
            meta_exec = self.rt.meta()["exec"]
            if not meta_exec["start"]["allowed"]:
                return web_error(409, "E_START_BLOCKED", reason=meta_exec["start"]["reason"])
            if obs != meta_exec["observed_boot_seq"]:
                return web_error(409, "E_STALE_BOOT", observed_boot_seq=meta_exec["observed_boot_seq"])
            try:
                rec = self.rt.launcher.spawn(lk)
            except SubError as exc:
                return web_error(exc.status, exc.code)
            except OSError as exc:
                return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
        return jresp({"origin": "web", "launch_key_tail": lk[-6:], "pid": str(rec["pid"])}, 202)

    # ---------------- deploy
    async def deploy_jobs(self, request: Request) -> Response:
        if request.method == "GET":
            return jresp({"jobs": [to_wire_job(j) for j in self.rt.jobs.list_jobs()]})
        try:
            body = await read_json_body(request)
        except _BodyError as exc:
            return web_error(400, str(exc))
        if (
            not isinstance(body, dict)
            or body.get("kind") not in ("build-env",)
            or not isinstance(body.get("request"), dict)
        ):
            return web_error(400, "E_INVALID_BODY")
        try:
            state = self.rt.jobs.create(body["kind"], body["request"])
        except SubError as exc:
            return tool_error(exc)
        except OSError as exc:
            return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
        return jresp({"job": to_wire_job(state)}, 202)

    async def deploy_job(self, request: Request) -> Response:
        try:
            job = await self.rt.jobs.get(request.path_params["job_id"])
        except SubError as exc:
            return tool_error(exc)
        except OSError as exc:
            return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
        if job is None:
            return web_error(404, "E_NOT_FOUND")
        return jresp({"job": to_wire_job(job)})

    async def deploy_cancel(self, request: Request) -> Response:
        try:
            cancelled = await self.rt.jobs.cancel(request.path_params["job_id"])
        except SubError as exc:
            return tool_error(exc)
        except OSError as exc:
            return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
        if not cancelled:
            return web_error(404, "E_NOT_FOUND")
        return jresp({"cancel_requested": True}, 202)

    async def deploy_tool(self, request: Request) -> Response:
        sub = request.path_params["tool"]
        if sub not in DEPLOY_TOOLS:
            return web_error(404, "E_NOT_FOUND")
        cmd = self.rt.cfg.deploy_command
        if cmd is None:
            return web_error(501, "E_DEPLOY_UNCONFIGURED")
        if sub != "check-params":
            if request.method != "GET":
                return web_error(405, "E_METHOD")
            try:
                out = await run_tool(cmd, tool_argv(sub))
            except SubError as exc:
                return tool_error(exc)
            except OSError as exc:
                return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
            return jresp({"origin": "tool", "result": _ints(out)})
        if request.method != "POST":
            return web_error(405, "E_METHOD")
        run_dir = self.rt.cfg.run_dir
        if run_dir is None:
            return web_error(501, "E_DEPLOY_UNCONFIGURED")
        try:
            body = await read_json_body(request)
        except _BodyError as exc:
            return web_error(400, str(exc))
        if not isinstance(body, dict) or not isinstance(body.get("params_text"), str):
            return web_error(400, "E_INVALID_BODY")
        params_file = (run_dir / "web" / f"check-params-{secrets.token_hex(8)}.json").resolve()
        try:
            args = tool_argv(
                sub, env_id=body.get("env_id"), entry_point=body.get("entry_point"), params_file=params_file
            )
        except ValueError as exc:
            return web_error(400, "E_INVALID_PARAMS", field=str(exc))
        try:
            params_file.parent.mkdir(parents=True, exist_ok=True)
            params_file.write_bytes(body["params_text"].encode("utf-8"))
            out = await run_tool(cmd, args, ok_codes=(0, TOOL_REFUSED_EXIT), timeout_s=120.0)
        except SubError as exc:
            return tool_error(exc)
        except OSError as exc:
            return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
        finally:
            params_file.unlink(missing_ok=True)
        return jresp({"origin": "tool", "result": _ints(out)})


    # ---------------- account onboarding (qp account ...; never a qp-ctl action)
    async def _live_config(self) -> PlatformConfigView | None:
        link = self.rt.link
        if not link.connected or link.read is None:
            return None
        try:
            view = await self._read_action("platform_config", EmptyParams(), None)
        except WriteRejected:
            return None
        return view if isinstance(view, PlatformConfigView) else None

    async def account_state(self, request: Request) -> Response:
        cmd = self.rt.cfg.account_command
        if cmd is None:
            return web_error(501, "E_ACCOUNT_ONBOARD_UNCONFIGURED")
        try:
            out = await run_tool(cmd, ["onboard-state"])
        except SubError as exc:
            return tool_error(exc)
        except OSError as exc:
            return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
        if not isinstance(out, dict) or not isinstance(out.get("disk_config_sha256"), str):
            return web_error(502, "E_TOOL_OUTPUT")
        state = self.rt.exec_link_state()
        live = await self._live_config()
        live_sha = None if live is None else live.config_sha256
        # qp-exec reports the exec-scope fingerprint of the config it booted with (not the qp.toml bytes).
        disk_exec = out.get("disk_exec_config_sha256")
        out.update(
            exec_state=state,
            live_config_sha256=live_sha,
            live_accounts=None if live is None else to_wire(live.accounts),
            pending_restart=state in ("live", "unresponsive")
            and live_sha is not None
            and isinstance(disk_exec, str)
            and live_sha != disk_exec,
        )
        return jresp({"origin": "tool", "result": _ints(out)})

    async def _onboard_gate(self, raw_ctx: Any, *, lifecycle_lock: bool = True) -> Response | None:
        """`ctx` must match what qp-web sees now (online: the live triple; offline: null); no exec-scope writes
        mid-shutdown (`lifecycle_lock`)."""
        state, _, _, reason = self.rt.resolve()
        if state == "live":
            w = self.rt.link.welcome
            if raw_ctx is None or w is None:
                return web_error(409, "E_STALE_CTX", exec_state=state)
            try:
                ctx = from_wire(raw_ctx, InstanceCtx)
            except (IntCodecError, msgspec.ValidationError, TypeError):
                return web_error(400, "E_INVALID_PARAMS", field="ctx")
            if (ctx.env, ctx.execution_group, ctx.db_id, ctx.boot_seq) != (
                w.env,
                w.execution_group,
                w.db_id,
                w.boot_seq,
            ):
                return web_error(409, "E_STALE_CTX", exec_state=state)
            if not lifecycle_lock:
                return None
            try:
                info = await self._read_action("runtime_info", EmptyParams(), None)
            except WriteRejected as exc:
                return self._rejected(exc)
            lifecycle = info.lifecycle.state if isinstance(info, RuntimeInfoView) else None
            if lifecycle in (ExecLifecycleState.DRAINING, ExecLifecycleState.STOPPING):
                return web_error(409, "E_LIFECYCLE_LOCKED", lifecycle_state=lifecycle.value)
            return None
        if state in ("stopped_clean", "not_running") and reason is None:
            if raw_ctx is not None:
                return web_error(409, "E_STALE_CTX", exec_state=state)
            return None
        # unresponsive / connecting / lost / launch in flight / identity uncertain: the outcome cannot be judged.
        return web_error(409, "E_LIFECYCLE_LOCKED", exec_state=state, reason=reason)

    async def account_onboard(self, request: Request) -> Response:
        cmd = self.rt.cfg.account_command
        if cmd is None:
            return web_error(501, "E_ACCOUNT_ONBOARD_UNCONFIGURED")
        try:
            body = await read_json_body(request)
        except _BodyError as exc:
            return web_error(400, str(exc))
        if not isinstance(body, dict) or set(body) != {"ctx", "request_key", "expected_config_sha256", "params"}:
            return web_error(400, "E_INVALID_BODY", field="body")
        gated = await self._onboard_gate(body["ctx"])
        if gated is not None:
            return gated
        request_doc = {k: body[k] for k in ("request_key", "expected_config_sha256", "params")}
        payload = json.dumps(request_doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        try:
            async with self.rt.config_lock:
                out = await run_tool(
                    cmd, ["onboard"], ok_codes=(0, TOOL_REFUSED_EXIT), timeout_s=60.0, stdin_data=payload
                )
        except SubError as exc:
            return tool_error(exc)
        except OSError as exc:
            return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
        return tool_answer(out)

    # ---------------- web acceptance of exec-scope changes ([web].config_management = "web_accept" only)
    async def config_accept(self, request: Request) -> Response:
        cmd = self.rt.cfg.config_command
        if cmd is None or self.rt.cfg.config_management != "web_accept":
            return web_error(404, "E_NOT_FOUND")
        try:
            body = await read_json_body(request, limit=64 * 1024)
        except _BodyError as exc:
            return web_error(400, str(exc))
        if not isinstance(body, dict) or set(body) != CONFIG_ACCEPT_BODY:
            return web_error(400, "E_INVALID_BODY", field="body")
        rk = body["request_key"]
        if not isinstance(rk, str) or not _CONFIG_REQUEST_KEY.fullmatch(rk):
            return web_error(400, "E_INVALID_PARAMS", field="request_key")
        # Acceptance only while qp-exec is cleanly offline; the CLI re-checks under launch.lock -> config.lock.
        if body["ctx"] is not None:
            return web_error(409, "E_STALE_CTX", exec_state=self.rt.exec_link_state())
        async with self.rt.launcher.lock:
            state, _, _, reason = self.rt.resolve()
            if state not in ("stopped_clean", "not_running") or reason is not None:
                return web_error(409, "E_EXEC_RUNNING", exec_state=state, reason=reason)
            if self.rt.launcher.in_flight:
                return web_error(409, "E_START_BLOCKED", reason="LAUNCH_IN_FLIGHT")
            request_doc = {k: v for k, v in body.items() if k != "ctx"}
            payload = json.dumps(request_doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            try:
                async with self.rt.config_lock:
                    out = await run_tool(
                        cmd,
                        ["accept", "--request", "-", "--origin", "web"],
                        ok_codes=(0, TOOL_REFUSED_EXIT),
                        timeout_s=60.0,
                        stdin_data=payload,
                    )
            except SubError as exc:
                return tool_error(exc)
            except OSError as exc:
                return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
        return tool_answer(out)

    async def boot_refusal(self, request: Request) -> Response:
        """run/boot_refusal.json (why the last qp-exec start was refused) and the archived previous one."""
        run_dir = self.rt.cfg.run_dir
        if run_dir is None:
            return web_error(501, "E_SETTINGS_UNCONFIGURED")
        current = read_json(run_dir / "boot_refusal.json")
        last = read_json(run_dir / "boot_refusal.last.json")
        return jresp({"origin": "web", "refusal": _ints(current), "last": _ints(last)})

    # ---------------- Tier 1 qp-web settings (<qp_home>/web/settings.json; never a qp-ctl action)
    def _settings_payload(self, snap: Snapshot) -> dict[str, Any]:
        return {
            "origin": "web",
            "etag": snap.etag,
            "settings": settings_to_wire(snap.settings),
            "updated_us": None if snap.updated_us is None else dec(snap.updated_us),
            "load_error": snap.load_error,
            "fallback": {"gateway_url": self.rt.cfg.gateway_url},
            "limits": {
                "gateway_url_max": dec(GATEWAY_URL_MAX),
                "bars_count_max": dec(BARS_COUNT_MAX),
                "explorer_symbols_max": dec(EXPLORER_SYMBOLS_MAX),
            },
        }

    async def web_settings(self, request: Request) -> Response:
        store = self.rt.settings
        if not store.configured:
            return web_error(501, "E_SETTINGS_UNCONFIGURED")
        if request.method != "POST":
            return jresp(self._settings_payload(store.snapshot()))
        try:
            body = await read_json_body(request, limit=64 * 1024)
        except _BodyError as exc:
            return web_error(400, str(exc))
        if not isinstance(body, dict) or set(body) != {"expected_etag", "settings"}:
            return web_error(400, "E_INVALID_BODY", field="body")
        try:
            snap = store.update(body["expected_etag"], body["settings"], os_user=os_user())
        except SettingsError as exc:
            extra = dict(exc.extra)
            if exc.field is not None:
                extra["field"] = exc.field
            return web_error(exc.status, exc.code, **extra)
        except OSError as exc:
            return web_error(500, "E_SETTINGS_WRITE", detail=str(exc)[:200])
        return jresp(self._settings_payload(snap))

    # ---------------- read-only config overview (delegated to `qp config`; qp-web never parses qp.toml)
    async def config_schema(self, request: Request) -> Response:
        if self.rt.cfg.config_command is None:
            return jresp({"origin": "web", "configured": False, "code": "E_CONFIG_UNCONFIGURED", "schema": None})
        try:
            schema = await self.rt.load_config_schema()
        except SubError as exc:
            return tool_error(exc)
        except OSError as exc:
            return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
        return jresp({"origin": "tool", "configured": True, "schema": _ints(schema)})

    async def _running(self, state_doc: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """(running summary, running value per key) from the live platform_config and runtime_info."""
        state = self.rt.exec_link_state()
        live = await self._live_config()
        running_data = self.rt.running_data_config_sha256()
        values: dict[str, Any] = {}
        if live is not None:
            values["exec.enabled_algos"] = list(live.enabled_algos)
            values["exec.max_strategies"] = live.max_strategies
            for acc in to_wire(live.accounts):
                for name in ("account_type", "entity_id", "capital_cap_e4", "enabled_biz"):
                    values[f"exec.accounts.{acc['account_id']}.{name}"] = acc.get(name)
        live_sha = None if live is None else live.config_sha256
        # Only a merged (loadable) config has fingerprints qp-exec/qp-data could be running with.
        merged = state_doc.get("merged", True) is not False
        exec_sha = state_doc.get("exec_config_sha256") if merged else None
        data_sha = state_doc.get("data_config_sha256") if merged else None
        summary = {
            "exec_state": state,
            # qp-exec reports the exec-scope fingerprint (exec_config_sha256) of the config it booted with, so a
            # data-only (2-D) change never shows up as an exec restart.
            "config_sha256": live_sha,
            "pending_restart": state in ("live", "unresponsive")
            and live_sha is not None
            and exec_sha is not None
            and live_sha != exec_sha,
            "data_config_sha256": running_data,
            "data_pending_restart": running_data is not None and data_sha is not None and running_data != data_sha,
        }
        return summary, values

    async def config_state(self, request: Request) -> Response:
        if self.rt.cfg.config_command is None:
            live = await self._live_config()
            exp = self.rt.cfg.expected
            degraded = {
                "env": exp.env,
                "execution_group": exp.execution_group,
                "exec_state": self.rt.exec_link_state(),
                "gateway_url": self.rt.gateway_url(),
                "account_onboarding": self.rt.cfg.account_command is not None,
                "platform_config": None if live is None else to_wire(live),
                "data_config_sha256": self.rt.running_data_config_sha256(),
            }
            return jresp({"origin": "web", "configured": False, "code": "E_CONFIG_UNCONFIGURED", "degraded": degraded})
        try:
            out = await self.rt.load_config_state()
        except SubError as exc:
            return tool_error(exc)
        except OSError as exc:
            return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
        running, values = await self._running(out)
        for item in out["keys"]:
            if isinstance(item, dict):
                key = item.get("key")
                item["running_value"] = values.get(key) if isinstance(key, str) else None
        out["running"] = running
        return jresp({"origin": "tool", "configured": True, "result": _ints(out)})

    # ---------------- audited Tier 2-D writes (qp config stage/apply/...; never a qp-ctl action, never data_restart)
    async def config_write(self, request: Request, op: str) -> Response:
        cmd = self.rt.cfg.config_command
        if cmd is None:
            return web_error(501, "E_CONFIG_UNCONFIGURED")
        try:
            body = await read_json_body(request, limit=256 * 1024)
        except _BodyError as exc:
            return web_error(400, str(exc))
        if not isinstance(body, dict) or set(body) != CONFIG_WRITE_BODIES[op]:
            return web_error(400, "E_INVALID_BODY", field="body")
        rk = body["request_key"]
        if not isinstance(rk, str) or not _CONFIG_REQUEST_KEY.fullmatch(rk):
            return web_error(400, "E_INVALID_PARAMS", field="request_key")
        # Data-scope writes are not gated by qp-exec's lifecycle (ctx must still be current); exec-scope ones are
        # refused while qp-exec drains or stops, like account onboarding.
        gated = await self._onboard_gate(body["ctx"], lifecycle_lock=config_write_scope(op, body) == "exec")
        if gated is not None:
            return gated
        request_doc = {k: v for k, v in body.items() if k != "ctx"}
        payload = json.dumps(request_doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        try:
            async with self.rt.config_lock:
                out = await run_tool(
                    cmd, [op, "--request", "-"], ok_codes=(0, TOOL_REFUSED_EXIT), timeout_s=60.0, stdin_data=payload
                )
        except SubError as exc:
            return tool_error(exc)
        except OSError as exc:
            return web_error(500, "E_SPAWN_FAILED", detail=str(exc)[:200])
        return tool_answer(out)


def tool_error(exc: SubError) -> Response:
    if exc.code == "E_INVALID_PARAMS" and exc.detail is not None:
        return web_error(exc.status, exc.code, field=exc.detail)
    if exc.detail is not None:
        return web_error(exc.status, exc.code, detail=exc.detail)
    return web_error(exc.status, exc.code)


def _exec_scope_key(key: Any) -> bool:
    # Mirror of qp_cli.config.is_exec_scope_key (qp-web never imports qp_cli).
    return isinstance(key, str) and (key == "data.enabled" or key.split(".", 1)[0] in ("platform", "exec", "sim"))


def config_write_scope(op: str, body: dict[str, Any]) -> str:
    """The scope a `qp config` write touches; anything that cannot be told counts as exec (the stricter gate)."""
    if op == "stage":
        changes = body.get("changes")
        if isinstance(changes, list) and changes and all(isinstance(c, dict) for c in changes):
            return "exec" if any(_exec_scope_key(c.get("key")) for c in changes) else "data"
        return "exec"
    if op == "revert":
        return "exec" if _exec_scope_key(body.get("key")) or not isinstance(body.get("key"), str) else "data"
    if op == "discard":
        return "data"
    return "data" if body.get("scope") == "data" else "exec"


def tool_answer(out: Any) -> Response:
    """A `qp account|config` write answer: `{"ok": true, ...}` -> 200, `{"ok": false, "status": 4xx, ...}` verbatim."""
    if not isinstance(out, dict):
        return web_error(502, "E_TOOL_OUTPUT")
    if out.get("ok") is True:
        return jresp({"origin": "tool", "result": _ints(out)})
    status = out.get("status")
    code = out.get("code")
    if not isinstance(status, int) or not 400 <= status <= 499 or not isinstance(code, str):
        return web_error(502, "E_TOOL_OUTPUT")
    extra = {k: v for k, v in out.items() if k not in ("ok", "status", "code")}
    return jresp({"origin": "tool", "forwarded": False, "code": code, **_ints(extra)}, status)


def _ints(value: Any) -> Any:
    from qp_web.intcodec import ints_to_str

    return ints_to_str(value)


def _q(text: str) -> str:
    from urllib.parse import quote

    return quote(text, safe="-._~")


def routes(api: Api) -> list[Route]:
    out: list[Route] = [
        Route("/api/meta", api.meta, methods=["GET", "HEAD"]),
        Route("/api/views/{name}", api.view, methods=["GET"]),
        Route("/api/events", api.events, methods=["GET"]),
        Route("/api/data/bars", api.data_bars, methods=["GET", "HEAD"]),
        Route("/api/data/inspect/summary", api.data_inspect_summary, methods=["GET", "HEAD"]),
        Route("/api/data/inspect/maint/{op_id}", api.data_inspect_maint, methods=["GET", "HEAD"]),
        Route("/api/data/inspect/series", api.data_inspect_series, methods=["GET", "HEAD"]),
        Route("/api/data/inspect/blocks", api.data_inspect_blocks, methods=["GET", "HEAD"]),
        Route("/api/data/inspect/rows", api.data_inspect_rows, methods=["GET", "HEAD"]),
        Route("/api/subscriptions", api.subscriptions, methods=["POST"]),
        Route("/api/receipts/{request_key}", api.receipt, methods=["GET"]),
        Route("/api/actions/audit-receipt", api.audit_receipt, methods=["POST"]),
        Route("/api/actions/resume-preview", api.resume_preview, methods=["POST"]),
        Route("/api/validate/strategy-spec", api.validate, methods=["POST"]),
        Route("/api/platform/start", api.platform_start, methods=["POST"]),
        Route("/api/deploy/jobs", api.deploy_jobs, methods=["GET", "POST"]),
        Route("/api/deploy/jobs/{job_id}", api.deploy_job, methods=["GET"]),
        Route("/api/deploy/jobs/{job_id}/cancel", api.deploy_cancel, methods=["POST"]),
        Route("/api/deploy/{tool}", api.deploy_tool, methods=["GET", "POST"]),
        Route("/api/accounts/onboard-state", api.account_state, methods=["GET"]),
        Route("/api/accounts/onboard", api.account_onboard, methods=["POST"]),
        Route("/api/web/settings", api.web_settings, methods=["GET", "HEAD", "POST"]),
        Route("/api/config/schema", api.config_schema, methods=["GET", "HEAD"]),
        Route("/api/config/state", api.config_state, methods=["GET", "HEAD"]),
    ]
    for op in CONFIG_WRITE_BODIES:

        async def config_handler(request: Request, _op: str = op) -> Response:
            return await api.config_write(request, _op)

        out.append(Route(f"/api/config/{op}", config_handler, methods=["POST"]))
    out.append(Route("/api/config/accept", api.config_accept, methods=["POST"]))
    out.append(Route("/api/config/boot-refusal", api.boot_refusal, methods=["GET", "HEAD"]))
    for wr in WRITE_ROUTES:

        async def handler(request: Request, _wr: WriteRoute = wr) -> Response:
            return await api.write(request, _wr)

        out.append(Route(f"/api/actions/{wr.path}", handler, methods=["POST"]))
    return out
