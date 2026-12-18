"""Stdio control frames (`ready` and 1 Hz `health`) reported by qp-data to parent qp-exec (doc/05 §2.3)."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

from qp_contracts.enums import ProcState
from qp_contracts.ids import RunId
from qp_contracts.model.base import validate
from qp_contracts.model.ctl_views import (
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

    def to_runtime_data_view(self, *, proc_state: ProcState = "LIVE") -> RuntimeDataView:
        return RuntimeDataView(
            obs=ObsStatus(state="OK", sampled_us=self.sampled_us),
            proc_state=proc_state,
            run_id=self.run_id,
            feed_addr=self.feed_addr,
            sources=tuple(m.health for m in self.sources[:16]),
            config_sha256=self.config_sha256,
        )

    def paginate_subscribers(self, *, after: str | None = None, limit: int = 100) -> DataSubscribersPage:
        return paginate_subscribers(self.subscribers, after=after, limit=limit)


StdioFrame = ReadyFrame | HealthFrame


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
    """Serialize ReadyFrame or HealthFrame as a compact newline-delimited UTF-8 JSON line."""
    obj: dict[str, Any]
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
        )
    raise WireError(WireCode.E_BAD_FRAME, f"unknown stdio frame kind: {kind!r}")


class StdioFrameDecoder:
    """Incremental line decoder for qp-data -> qp-exec stdio control frames."""

    __slots__ = ("_buf", "_max_line_bytes")

    def __init__(self, max_line_bytes: int = MAX_STDIO_LINE_BYTES) -> None:
        self._buf = bytearray()
        self._max_line_bytes = max_line_bytes

    def feed(self, chunk: bytes) -> list[StdioFrame]:
        self._buf.extend(chunk)
        out: list[StdioFrame] = []
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                if len(self._buf) > self._max_line_bytes:
                    raise WireError(WireCode.E_FRAME_TOO_LARGE, "stdio line exceeds limit without newline")
                break
            line = bytes(self._buf[: nl + 1])
            del self._buf[: nl + 1]
            if line.strip():
                out.append(decode_stdio_frame(line))
        return out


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
