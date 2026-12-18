"""Stdio control frames (`ready` and 1 Hz `health`) reported by qp-data to parent qp-exec (doc/05 §2.3)."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

import msgspec

from qp_contracts.enums import ProcState
from qp_contracts.ids import RunId, is_valid
from qp_contracts.model.base import validate
from qp_contracts.model.ctl_views import (
    DataCacheBriefView,
    DataSourceHealthView,
    DataSubscribersPage,
    DataSubscriberView,
    ObsStatus,
    RuntimeDataView,
)
from qp_contracts.ports.datafeed import Clock
from qp_contracts.wire.errors import WireCode, WireError
from qp_data.service.router import SourceHealthMetrics

MAX_STDIO_LINE_BYTES: int = 256 * 1024
MAX_MAINT_OPS = 16
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def check_config_sha256(value: object) -> str | None:
    """`config_sha256` of a frame: None or 64 lowercase hex digits."""
    if value is None:
        return None
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise WireError(WireCode.E_BAD_FRAME, "config_sha256 must be 64 lowercase hex digits")
    return value


@dataclass(frozen=True, slots=True)
class ReadyFrame:
    feed_addr: str
    feed_instance: str
    run_id: RunId
    ts_us: int
    # Data config fingerprint this qp-data instance was started with (optional, backward compatible).
    config_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class HealthFrame:
    run_id: RunId
    feed_instance: str
    feed_addr: str
    sampled_us: int
    sources: tuple[SourceHealthMetrics, ...]
    subscribers: tuple[DataSubscriberView, ...]
    config_sha256: str | None = None
    # Optional (absent from older qp-data): fixed cache counters and the maintenance ops this instance serves.
    cache: DataCacheBriefView | None = None
    maint_ops: tuple[str, ...] = ()

    def to_runtime_data_view(self, *, proc_state: ProcState = "LIVE") -> RuntimeDataView:
        return RuntimeDataView(
            obs=ObsStatus(state="OK", sampled_us=self.sampled_us),
            proc_state=proc_state,
            run_id=self.run_id,
            feed_addr=self.feed_addr,
            sources=tuple(m.health for m in self.sources[:16]),
            config_sha256=self.config_sha256,
            feed_instance=self.feed_instance,
            cache=self.cache,
            maint_ops=self.maint_ops,
        )

    def paginate_subscribers(self, *, after: str | None = None, limit: int = 100) -> DataSubscribersPage:
        return paginate_subscribers(self.subscribers, after=after, limit=limit)


MAINT_COUNT_KEYS: tuple[str, ...] = (
    "match",
    "conflict",
    "uncached",
    "loaded",
    "already",
    "not_cached_guard",
    "unavailable",
)


@dataclass(frozen=True, slots=True)
class MaintAckFrame:
    """qp-data took a maintenance command off its queue and started it."""

    op_id: str
    feed_instance: str
    ts_us: int


@dataclass(frozen=True, slots=True)
class MaintResultFrame:
    """Final outcome of one maintenance command (per-day details: `maint_result_req` on the DataFeed)."""

    op_id: str
    feed_instance: str
    state: Literal["SUCCEEDED", "FAILED"]
    summary: str
    counts: tuple[tuple[str, int], ...]
    ts_us: int
    code: str | None = None


StdioFrame = ReadyFrame | HealthFrame | MaintAckFrame | MaintResultFrame


class StdioControlWriter:
    """The single writer of qp-data's stdout control channel: one whole line per frame, never interleaved."""

    def __init__(self, write_fn: Callable[[bytes], Awaitable[None] | None]) -> None:
        self._write_fn = write_fn
        self._lock = asyncio.Lock()

    async def write(self, data: bytes) -> None:
        async with self._lock:
            res = self._write_fn(data)
            if res is not None:
                await res


class UnknownStdioFrameKind(WireError):
    """A well-formed JSON object frame of a kind this build does not know (newer peer): skipped, never fatal."""

    def __init__(self, kind: object) -> None:
        super().__init__(WireCode.E_BAD_FRAME, f"unknown stdio frame kind: {kind!r}")
        self.kind = kind


def paginate_subscribers(
    subscribers: Sequence[DataSubscriberView],
    *,
    after: str | None = None,
    limit: int = 100,
) -> DataSubscribersPage:
    """Cursor-paginated DataSubscribersPage ordered lexicographically by strategy_id."""
    if limit < 1:
        raise ValueError("limit must be >= 1")
    ordered = sorted(subscribers, key=lambda s: s.strategy_id)
    if after is not None:
        ordered = [s for s in ordered if s.strategy_id > after]
    page_items = tuple(ordered[:limit])
    next_cursor = page_items[-1].strategy_id if len(ordered) > limit else None
    return DataSubscribersPage(items=page_items, next_cursor=next_cursor)


def _reject_float(raw: str) -> Any:
    raise WireError(WireCode.E_BAD_FRAME, f"float forbidden in stdio frame: {raw}")


def _source_metrics_to_dict(m: SourceHealthMetrics) -> dict[str, Any]:
    h = m.health
    return {
        "source_id": h.source_id,
        "role": h.role,
        "status": h.status,
        "src_gen": h.src_gen,
        "last_recv_us": h.last_recv_us,
        "lag_ms": h.lag_ms,
        "reconnects": h.reconnects,
        "subscribed_symbols": h.subscribed_symbols,
        "last_error": h.last_error,
        "supports_watermark": m.supports_watermark,
        "sealed_watermark": m.sealed_watermark,
        "sealed_deadline": m.sealed_deadline,
        "late_count": m.late_count,
    }


def _source_metrics_from_dict(d: dict[str, Any]) -> SourceHealthMetrics:
    role = d.get("role")
    status = d.get("status")
    if role not in ("SIGNAL", "REFERENCE"):
        raise WireError(WireCode.E_BAD_FRAME, f"invalid role: {role!r}")
    if status not in ("OK", "STALE", "GAP", "DOWN"):
        raise WireError(WireCode.E_BAD_FRAME, f"invalid status: {status!r}")
    hv = validate(
        DataSourceHealthView(
            source_id=str(d["source_id"]),
            role=cast(Literal["SIGNAL", "REFERENCE"], role),
            status=cast(Literal["OK", "STALE", "GAP", "DOWN"], status),
            src_gen=int(d["src_gen"]),
            last_recv_us=d.get("last_recv_us"),
            lag_ms=d.get("lag_ms"),
            reconnects=int(d.get("reconnects", 0)),
            subscribed_symbols=int(d.get("subscribed_symbols", 0)),
            last_error=d.get("last_error"),
        )
    )
    return SourceHealthMetrics(
        health=hv,
        supports_watermark=bool(d["supports_watermark"]),
        sealed_watermark=int(d["sealed_watermark"]),
        sealed_deadline=int(d["sealed_deadline"]),
        late_count=int(d["late_count"]),
    )


def _sub_to_dict(sub: DataSubscriberView) -> dict[str, Any]:
    return {
        "strategy_id": sub.strategy_id,
        "queue_depth": sub.queue_depth,
        "dropped_cnt": sub.dropped_cnt,
        "last_delivered_us": sub.last_delivered_us,
    }


def _sub_from_dict(d: dict[str, Any]) -> DataSubscriberView:
    return validate(
        DataSubscriberView(
            strategy_id=str(d["strategy_id"]),
            queue_depth=int(d["queue_depth"]),
            dropped_cnt=int(d["dropped_cnt"]),
            last_delivered_us=d.get("last_delivered_us"),
        )
    )


def encode_stdio_frame(frame: StdioFrame) -> bytes:
    """Serialize one control frame as a compact newline-delimited UTF-8 JSON line."""
    obj: dict[str, Any]
    if isinstance(frame, MaintAckFrame):
        obj = {"kind": "maint_ack", "op_id": frame.op_id, "feed_instance": frame.feed_instance, "ts_us": frame.ts_us}
        return _line(obj)
    if isinstance(frame, MaintResultFrame):
        obj = {
            "kind": "maint_result",
            "op_id": frame.op_id,
            "feed_instance": frame.feed_instance,
            "state": frame.state,
            "summary": frame.summary,
            "counts": dict(frame.counts),
            "ts_us": frame.ts_us,
        }
        if frame.code is not None:
            obj["code"] = frame.code
        return _line(obj)
    if isinstance(frame, ReadyFrame):
        obj = {
            "kind": "ready",
            "feed_addr": frame.feed_addr,
            "feed_instance": frame.feed_instance,
            "run_id": frame.run_id,
            "ts_us": frame.ts_us,
        }
    else:
        obj = {
            "kind": "health",
            "run_id": frame.run_id,
            "feed_instance": frame.feed_instance,
            "feed_addr": frame.feed_addr,
            "sampled_us": frame.sampled_us,
            "sources": [_source_metrics_to_dict(m) for m in frame.sources],
            "subscribers": [_sub_to_dict(s) for s in frame.subscribers],
        }
    if frame.config_sha256 is not None:
        # Omitted when unknown: frames stay byte-identical to those of a qp-data without the field.
        obj["config_sha256"] = frame.config_sha256
    if isinstance(frame, HealthFrame):
        # Same rule for the optional health fields.
        if frame.cache is not None:
            obj["cache"] = msgspec.to_builtins(frame.cache)
        if frame.maint_ops:
            obj["maint_ops"] = list(frame.maint_ops)
    return _line(obj)


def _line(obj: dict[str, Any]) -> bytes:
    raw = json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(raw) + 1 > MAX_STDIO_LINE_BYTES:
        raise WireError(WireCode.E_FRAME_TOO_LARGE, f"stdio frame exceeds {MAX_STDIO_LINE_BYTES} bytes")
    return raw + b"\n"


def decode_stdio_frame(line: bytes) -> StdioFrame:
    """Parse one newline-delimited UTF-8 JSON stdio control frame (strict zero-float)."""
    if len(line) > MAX_STDIO_LINE_BYTES:
        raise WireError(WireCode.E_FRAME_TOO_LARGE, "stdio frame too large")
    try:
        raw = json.loads(line.decode("utf-8").strip(), parse_float=_reject_float)
    except WireError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WireError(WireCode.E_BAD_FRAME, f"invalid stdio JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise WireError(WireCode.E_BAD_FRAME, "stdio frame must be JSON object")
    kind = raw.get("kind")
    if kind == "ready":
        return ReadyFrame(
            feed_addr=str(raw["feed_addr"]),
            feed_instance=str(raw["feed_instance"]),
            run_id=str(raw["run_id"]),
            ts_us=int(raw["ts_us"]),
            config_sha256=check_config_sha256(raw.get("config_sha256")),
        )
    if kind == "health":
        raw_sources = raw.get("sources", [])
        raw_subs = raw.get("subscribers", [])
        if not isinstance(raw_sources, list) or not isinstance(raw_subs, list):
            raise WireError(WireCode.E_BAD_FRAME, "health sources/subscribers must be lists")
        return HealthFrame(
            run_id=str(raw["run_id"]),
            feed_instance=str(raw["feed_instance"]),
            feed_addr=str(raw["feed_addr"]),
            sampled_us=int(raw["sampled_us"]),
            sources=tuple(_source_metrics_from_dict(s) for s in raw_sources),
            subscribers=tuple(_sub_from_dict(s) for s in raw_subs),
            config_sha256=check_config_sha256(raw.get("config_sha256")),
            cache=_cache_from(raw.get("cache")),
            maint_ops=_maint_ops_from(raw.get("maint_ops")),
        )
    if kind == "maint_ack":
        return MaintAckFrame(
            op_id=_short(raw, "op_id"), feed_instance=_short(raw, "feed_instance"), ts_us=_int(raw, "ts_us")
        )
    if kind == "maint_result":
        state = raw.get("state")
        counts = raw.get("counts")
        if state not in ("SUCCEEDED", "FAILED"):
            raise WireError(WireCode.E_BAD_FRAME, f"invalid maint_result state: {state!r}")
        if (
            not isinstance(counts, dict)
            or set(counts) != set(MAINT_COUNT_KEYS)
            or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in counts.values())
        ):
            raise WireError(WireCode.E_BAD_FRAME, "maint_result counts must hold the seven non-negative counters")
        code = raw.get("code")
        if code is not None and (not isinstance(code, str) or not is_valid("short_str", code)):
            raise WireError(WireCode.E_BAD_FRAME, "invalid maint_result code")
        return MaintResultFrame(
            op_id=_short(raw, "op_id"),
            feed_instance=_short(raw, "feed_instance"),
            state=cast(Literal["SUCCEEDED", "FAILED"], state),
            summary=_short(raw, "summary"),
            counts=tuple((k, int(counts[k])) for k in MAINT_COUNT_KEYS),
            ts_us=_int(raw, "ts_us"),
            code=code,
        )
    raise UnknownStdioFrameKind(kind)


def _short(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not is_valid("short_str", value):
        raise WireError(WireCode.E_BAD_FRAME, f"invalid {key}: {value!r}")
    return value


def _int(raw: dict[str, Any], key: str) -> int:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise WireError(WireCode.E_BAD_FRAME, f"invalid {key}: {value!r}")
    return value


def _cache_from(raw: object) -> DataCacheBriefView | None:
    if raw is None:
        return None
    try:
        return msgspec.convert(raw, DataCacheBriefView, strict=True)
    except (msgspec.ValidationError, TypeError) as exc:
        raise WireError(WireCode.E_BAD_FRAME, f"invalid cache: {exc}") from exc


def _maint_ops_from(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if (
        not isinstance(raw, list)
        or len(raw) > MAX_MAINT_OPS
        or not all(isinstance(op, str) and is_valid("short_str", op) for op in raw)
    ):
        raise WireError(WireCode.E_BAD_FRAME, "maint_ops must be a short list of short strings")
    return tuple(raw)


class StdioFrameDecoder:
    """Incremental line decoder for qp-data -> qp-exec stdio control frames.

    Each line stands alone: a malformed line (bad UTF-8/JSON, a float, wrong fields) or an over-long one is dropped
    and counted in `rejected`, a well-formed frame of an unknown kind is skipped and counted in `unknown`, and the
    other lines of the same chunk are still decoded. `feed` never raises. An over-long line is discarded up to its
    terminating newline, so the decoder never buffers more than one line limit.
    """

    __slots__ = ("_buf", "_discarding", "_max_line_bytes", "last_error", "rejected", "unknown")

    def __init__(self, max_line_bytes: int = MAX_STDIO_LINE_BYTES) -> None:
        self._buf = bytearray()
        self._max_line_bytes = max_line_bytes
        self._discarding = False
        self.rejected = 0
        self.unknown = 0
        self.last_error: str | None = None

    def feed(self, chunk: bytes) -> list[StdioFrame]:
        self._buf.extend(chunk)
        out: list[StdioFrame] = []
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                if len(self._buf) > self._max_line_bytes:
                    if not self._discarding:
                        self._reject("stdio line exceeds limit without newline")
                    self._discarding = True
                    self._buf.clear()
                break
            line = bytes(self._buf[: nl + 1])
            del self._buf[: nl + 1]
            if self._discarding:
                self._discarding = False
                continue
            if not line.strip():
                continue
            if len(line) > self._max_line_bytes:
                self._reject("stdio line exceeds limit")
                continue
            try:
                out.append(decode_stdio_frame(line))
            except UnknownStdioFrameKind as exc:
                self.unknown += 1
                self.last_error = str(exc)
            except (WireError, KeyError, TypeError, ValueError) as exc:
                self._reject(str(exc))
        return out

    def _reject(self, error: str) -> None:
        self.rejected += 1
        self.last_error = error[:200]


class StdioHealthReporter:
    """Emits `ready` on startup and 1 Hz `health` frames over qp-data's stdio control channel."""

    def __init__(
        self,
        *,
        run_id: RunId,
        feed_instance: str,
        feed_addr: str,
        clock: Clock,
        sources_fn: Callable[[], tuple[SourceHealthMetrics, ...]],
        subscribers_fn: Callable[[], tuple[DataSubscriberView, ...]],
        write_fn: Callable[[bytes], Awaitable[None] | None],
        interval_s: float = 1.0,
        config_sha256: str | None = None,
        cache_fn: Callable[[], DataCacheBriefView | None] | None = None,
        maint_ops: Sequence[str] = (),
    ) -> None:
        if interval_s <= 0:
            raise ValueError("interval_s must be > 0")
        try:
            self._config_sha256 = check_config_sha256(config_sha256)
        except WireError as exc:
            raise ValueError(str(exc)) from None
        self._run_id = run_id
        self._feed_instance = feed_instance
        self._feed_addr = feed_addr
        self._clock = clock
        self._sources_fn = sources_fn
        self._subscribers_fn = subscribers_fn
        self._write_fn = write_fn
        self._interval_s = interval_s
        self._cache_fn = cache_fn
        self._maint_ops = tuple(maint_ops)
        self._task: asyncio.Task[None] | None = None

    async def _emit_bytes(self, data: bytes) -> None:
        res = self._write_fn(data)
        if res is not None:
            await res

    async def emit_ready(self) -> ReadyFrame:
        frame = ReadyFrame(
            feed_addr=self._feed_addr,
            feed_instance=self._feed_instance,
            run_id=self._run_id,
            ts_us=self._clock.now_us(),
            config_sha256=self._config_sha256,
        )
        await self._emit_bytes(encode_stdio_frame(frame))
        return frame

    async def emit_health(self) -> HealthFrame:
        frame = HealthFrame(
            run_id=self._run_id,
            feed_instance=self._feed_instance,
            feed_addr=self._feed_addr,
            sampled_us=self._clock.now_us(),
            sources=self._sources_fn(),
            subscribers=self._subscribers_fn(),
            config_sha256=self._config_sha256,
            cache=None if self._cache_fn is None else self._cache_fn(),
            maint_ops=self._maint_ops,
        )
        await self._emit_bytes(encode_stdio_frame(frame))
        return frame

    async def start(self) -> ReadyFrame:
        ready = await self.emit_ready()
        self._task = asyncio.create_task(self._loop())
        return ready

    async def _loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._interval_s)
                await self.emit_health()
        except asyncio.CancelledError:
            raise

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
