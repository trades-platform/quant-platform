"""Strict zero-float loopback wire protocol shared by qp_data.client and qp_data.service.

Uses 4-byte big-endian length framing and strict UTF-8 JSON (stdlib only + qp_contracts):
- Rejects zero-length or > max_frame_bytes headers before allocating body memory
- Rejects floats, duplicate keys, control characters, and excessive nesting depth
- Validates all qp_contracts DTOs through qp_contracts.model.base.validate
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass
from typing import Any, Literal, cast, get_args

from qp_contracts.enums import AdjustMode, Derivation
from qp_contracts.ids import INT64_MAX, INT64_MIN, Symbol, TradingDay
from qp_contracts.model.base import validate
from qp_contracts.model.market import (
    Bar,
    BarBatch,
    DataStatusEvent,
    HistoryRequest,
    SourceSegment,
    TickBatch,
    TradingCalendar,
)
from qp_contracts.model.trigger import (
    FeedStatus,
    Missing,
    MissingReason,
    PeriodSlice,
    SealReason,
    TriggerId,
    TriggerPeriod,
    WindowClose,
    WindowSubscribeAck,
)
from qp_contracts.rules import is_bar_period, trading_day_of_us
from qp_contracts.wire.errors import WireCode, WireError
from qp_contracts.wire.frame import MAX_FRAME_BYTES

DATA_PROTO_VERSION: int = 1
# Minor 1: `adjust_mode` on bars_req / history_req and `adjust_mode` / `anchor_day` on BarBatch, seven bar periods.
DATA_PROTO_MINOR: int = 1
MAX_JSON_DEPTH: int = 32
ADJUST_MODES: frozenset[str] = frozenset(get_args(AdjustMode))
_HEADER_STRUCT = struct.Struct(">I")


def read_anchor_day(calendar: TradingCalendar, now_us: int) -> TradingDay | None:
    """The data service's current trading day D (the read anchor), not `SessionCalendar.trading_day()`.

    - The exchange-local (UTC+8) date is a trading day: D is that date (from 00:00).
    - Otherwise D is the latest trading day before it (weekends read Friday, on Friday's basis).
    - The calendar does not cover the date (before its first or after its last day): None, there is no anchor.
    """
    if not calendar.days:
        return None
    date = trading_day_of_us(now_us)
    if date < calendar.days[0] or date > calendar.days[-1]:
        return None
    if calendar.is_trading_day(date):
        return date
    return calendar.prev_day(date)


def _reject_float(raw: str) -> Any:
    raise WireError(WireCode.E_BAD_FRAME, f"floating-point value forbidden on wire: {raw}")


def _reject_constant(raw: str) -> Any:
    raise WireError(WireCode.E_BAD_FRAME, f"non-standard JSON constant forbidden: {raw}")


def _no_dup_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise WireError(WireCode.E_BAD_FRAME, f"duplicate map key: {key!r}")
        out[key] = val
    return out


def _check_tree(obj: Any, *, depth: int = 0, max_depth: int = MAX_JSON_DEPTH) -> None:
    if depth > max_depth:
        raise WireError(WireCode.E_BAD_FRAME, f"nesting depth exceeds {max_depth}")
    if obj is None or isinstance(obj, bool):
        return
    if isinstance(obj, int):
        if obj < INT64_MIN or obj > INT64_MAX:
            raise WireError(WireCode.E_BAD_FRAME, f"integer out of int64 bounds: {obj}")
        return
    if isinstance(obj, float):
        raise WireError(WireCode.E_BAD_FRAME, "float forbidden on wire")
    if isinstance(obj, str):
        for ch in obj:
            code = ord(ch)
            if code < 0x20 or code == 0x7F:
                raise WireError(WireCode.E_BAD_FRAME, "ASCII control character forbidden in wire string")
        return
    if isinstance(obj, list):
        for item in obj:
            _check_tree(item, depth=depth + 1, max_depth=max_depth)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise WireError(WireCode.E_BAD_FRAME, "map key must be a string")
            _check_tree(k, depth=depth + 1, max_depth=max_depth)
            _check_tree(v, depth=depth + 1, max_depth=max_depth)
        return
    raise WireError(WireCode.E_BAD_FRAME, f"unsupported wire value type: {type(obj).__name__}")


def encode_data_frame(
    msg_type: str,
    payload: dict[str, Any],
    *,
    ts_us: int,
    max_frame_bytes: int = MAX_FRAME_BYTES,
) -> bytes:
    """Encode a wire envelope as [4B big-endian length][UTF-8 canonical JSON]."""
    env: dict[str, Any] = {"v": DATA_PROTO_VERSION, "t": msg_type, "ts_us": ts_us, "p": payload}
    _check_tree(env)
    body = json.dumps(env, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(body) > max_frame_bytes:
        raise WireError(WireCode.E_FRAME_TOO_LARGE, f"encoded frame {len(body)} > {max_frame_bytes}")
    return _HEADER_STRUCT.pack(len(body)) + body


@dataclass(frozen=True, slots=True)
class DataEnvelope:
    t: str
    ts_us: int
    p: dict[str, Any]


def decode_data_body(body: bytes) -> DataEnvelope:
    """Strictly parse and validate a raw UTF-8 JSON envelope body."""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WireError(WireCode.E_BAD_FRAME, f"invalid UTF-8: {exc}") from exc
    try:
        raw = json.loads(
            text,
            parse_float=_reject_float,
            parse_constant=_reject_constant,
            object_pairs_hook=_no_dup_object_pairs,
        )
    except WireError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise WireError(WireCode.E_BAD_FRAME, f"invalid JSON: {exc}") from exc
    _check_tree(raw)
    if not isinstance(raw, dict):
        raise WireError(WireCode.E_BAD_FRAME, "envelope must be a JSON object")
    if raw.get("v") != DATA_PROTO_VERSION:
        raise WireError(WireCode.E_PROTOCOL, f"unsupported protocol version: {raw.get('v')!r}")
    msg_type = raw.get("t")
    ts_us = raw.get("ts_us")
    payload = raw.get("p")
    if not isinstance(msg_type, str) or not msg_type:
        raise WireError(WireCode.E_BAD_FRAME, "envelope missing string 't'")
    if isinstance(ts_us, bool) or not isinstance(ts_us, int):
        raise WireError(WireCode.E_BAD_FRAME, "envelope missing int 'ts_us'")
    if not isinstance(payload, dict):
        raise WireError(WireCode.E_BAD_FRAME, "envelope missing dict 'p'")
    return DataEnvelope(t=msg_type, ts_us=ts_us, p=payload)


class DataFrameDecoder:
    """Incremental 4B big-endian frame decoder rejecting oversize headers before buffering body."""

    __slots__ = ("_buf", "_expected_len", "_max_frame_bytes")

    def __init__(self, max_frame_bytes: int = MAX_FRAME_BYTES) -> None:
        if max_frame_bytes < 1:
            raise ValueError("max_frame_bytes must be >= 1")
        self._max_frame_bytes = max_frame_bytes
        self._buf = bytearray()
        self._expected_len: int | None = None

    def feed(self, data: bytes) -> list[bytes]:
        frames: list[bytes] = []
        offset = 0
        total = len(data)
        while offset < total:
            if self._expected_len is None:
                need = 4 - len(self._buf)
                take = min(need, total - offset)
                self._buf.extend(data[offset : offset + take])
                offset += take
                if len(self._buf) < 4:
                    break
                body_len: int = _HEADER_STRUCT.unpack_from(self._buf, 0)[0]
                self._buf.clear()
                if body_len == 0:
                    raise WireError(WireCode.E_BAD_FRAME, "zero-length frame")
                if body_len > self._max_frame_bytes:
                    raise WireError(
                        WireCode.E_FRAME_TOO_LARGE,
                        f"frame length {body_len} exceeds limit {self._max_frame_bytes}",
                    )
                self._expected_len = body_len
            else:
                need = self._expected_len - len(self._buf)
                take = min(need, total - offset)
                self._buf.extend(data[offset : offset + take])
                offset += take
                if len(self._buf) == self._expected_len:
                    frames.append(bytes(self._buf))
                    self._buf.clear()
                    self._expected_len = None
        return frames


# ---------------------------------------------------------------------------
# Strict DTO serialization / deserialization helpers (zero msgspec imports)
# ---------------------------------------------------------------------------


def _req_str(d: dict[str, Any], key: str) -> str:
    val = d.get(key)
    if not isinstance(val, str):
        raise WireError(WireCode.E_BAD_FRAME, f"field '{key}' must be str")
    return val


def _opt_str(d: dict[str, Any], key: str) -> str | None:
    val = d.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise WireError(WireCode.E_BAD_FRAME, f"field '{key}' must be str or null")
    return val


def _req_int(d: dict[str, Any], key: str) -> int:
    val = d.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise WireError(WireCode.E_BAD_FRAME, f"field '{key}' must be int")
    return val


def _opt_int(d: dict[str, Any], key: str) -> int | None:
    val = d.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise WireError(WireCode.E_BAD_FRAME, f"field '{key}' must be int or null")
    return val


def _req_bool(d: dict[str, Any], key: str) -> bool:
    val = d.get(key)
    if not isinstance(val, bool):
        raise WireError(WireCode.E_BAD_FRAME, f"field '{key}' must be bool")
    return val


def _req_list(d: dict[str, Any], key: str) -> list[Any]:
    val = d.get(key)
    if not isinstance(val, list):
        raise WireError(WireCode.E_BAD_FRAME, f"field '{key}' must be list")
    return val


def _req_dict(d: dict[str, Any], key: str) -> dict[str, Any]:
    val = d.get(key)
    if not isinstance(val, dict):
        raise WireError(WireCode.E_BAD_FRAME, f"field '{key}' must be dict")
    return val


def _req_str_tuple(d: dict[str, Any], key: str) -> tuple[str, ...]:
    items = _req_list(d, key)
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise WireError(WireCode.E_BAD_FRAME, f"field '{key}' items must be str")
        out.append(item)
    return tuple(out)


def _req_int_tuple(raw: Any, key: str) -> tuple[int, ...]:
    if not isinstance(raw, list):
        raise WireError(WireCode.E_BAD_FRAME, f"field '{key}' must be list[int]")
    out: list[int] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise WireError(WireCode.E_BAD_FRAME, f"field '{key}' items must be int")
        out.append(item)
    return tuple(out)


def _validate_dto(obj: Any) -> Any:
    try:
        return validate(obj)
    except Exception as exc:
        raise WireError(WireCode.E_BAD_FRAME, f"contract validation failed: {exc}") from exc


def bar_to_dict(bar: Bar) -> dict[str, Any]:
    return {
        "symbol": bar.symbol,
        "period": bar.period,
        "bar_start_us": bar.bar_start_us,
        "bar_end_us": bar.bar_end_us,
        "open_e4": bar.open_e4,
        "high_e4": bar.high_e4,
        "low_e4": bar.low_e4,
        "close_e4": bar.close_e4,
        "volume": bar.volume,
        "amount_e4": bar.amount_e4,
        "source": bar.source,
        "src_gen": bar.src_gen,
        "derivation": bar.derivation,
        "final": bar.final,
        "complete": bar.complete,
        "source_changed": bar.source_changed,
    }


def bar_from_dict(d: dict[str, Any]) -> Bar:
    deriv = _req_str(d, "derivation")
    if deriv not in ("NATIVE", "AGGREGATED", "STORE"):
        raise WireError(WireCode.E_BAD_FRAME, f"invalid derivation: {deriv!r}")
    bar = Bar(
        symbol=_req_str(d, "symbol"),
        period=_req_str(d, "period"),
        bar_start_us=_req_int(d, "bar_start_us"),
        bar_end_us=_req_int(d, "bar_end_us"),
        open_e4=_req_int(d, "open_e4"),
        high_e4=_req_int(d, "high_e4"),
        low_e4=_req_int(d, "low_e4"),
        close_e4=_req_int(d, "close_e4"),
        volume=_req_int(d, "volume"),
        amount_e4=_req_int(d, "amount_e4"),
        source=_req_str(d, "source"),
        src_gen=_req_int(d, "src_gen"),
        derivation=cast(Derivation, deriv),
        final=_req_bool(d, "final"),
        complete=_req_bool(d, "complete"),
        source_changed=_req_bool(d, "source_changed"),
    )
    return cast(Bar, _validate_dto(bar))


def segment_to_dict(seg: SourceSegment) -> dict[str, Any]:
    return {
        "start_idx": seg.start_idx,
        "end_idx": seg.end_idx,
        "source": seg.source,
        "derivation": seg.derivation,
    }


def segment_from_dict(d: dict[str, Any]) -> SourceSegment:
    deriv = _req_str(d, "derivation")
    if deriv not in ("NATIVE", "AGGREGATED", "STORE"):
        raise WireError(WireCode.E_BAD_FRAME, f"invalid derivation: {deriv!r}")
    seg = SourceSegment(
        start_idx=_req_int(d, "start_idx"),
        end_idx=_req_int(d, "end_idx"),
        source=_req_str(d, "source"),
        derivation=cast(Derivation, deriv),
    )
    return cast(SourceSegment, _validate_dto(seg))


def _gaps_to_list(gaps: tuple[tuple[int, int], ...]) -> list[list[int]]:
    return [[a, b] for a, b in gaps]


def _gaps_from_list(raw: list[Any]) -> tuple[tuple[int, int], ...]:
    out: list[tuple[int, int]] = []
    for item in raw:
        pair = _req_int_tuple(item, "gaps[]")
        if len(pair) != 2:
            raise WireError(WireCode.E_BAD_FRAME, "gap entry must have length 2")
        out.append((pair[0], pair[1]))
    return tuple(out)


def bar_batch_to_dict(batch: BarBatch) -> dict[str, Any]:
    return {
        "symbol": batch.symbol,
        "period": batch.period,
        "columns": {k: list(v) for k, v in batch.columns.items()},
        "sources": list(batch.sources),
        "derivations": list(batch.derivations),
        "segments": [segment_to_dict(s) for s in batch.segments],
        "gaps": _gaps_to_list(batch.gaps),
        "adjust_mode": batch.adjust_mode,
        "anchor_day": batch.anchor_day,
    }


def _adjust_mode(d: dict[str, Any]) -> AdjustMode:
    """Absent (older peers) means NONE; anything outside the five modes is a malformed frame."""
    raw = _opt_str(d, "adjust_mode")
    mode = "NONE" if raw is None else raw
    if mode not in ADJUST_MODES:
        raise WireError(WireCode.E_BAD_FRAME, f"invalid adjust_mode: {mode!r}")
    return cast(AdjustMode, mode)


def bar_batch_from_dict(d: dict[str, Any]) -> BarBatch:
    raw_cols = _req_dict(d, "columns")
    cols: dict[str, tuple[int, ...]] = {k: _req_int_tuple(v, f"columns.{k}") for k, v in raw_cols.items()}
    raw_derivs = _req_str_tuple(d, "derivations")
    for drv in raw_derivs:
        if drv not in ("NATIVE", "AGGREGATED", "STORE"):
            raise WireError(WireCode.E_BAD_FRAME, f"invalid derivation: {drv!r}")
    segs = tuple(segment_from_dict(_ensure_dict(s, "segments[]")) for s in _req_list(d, "segments"))
    gaps = _gaps_from_list(_req_list(d, "gaps"))
    try:
        batch = BarBatch(
            symbol=_req_str(d, "symbol"),
            period=_req_str(d, "period"),
            columns=cols,
            sources=_req_str_tuple(d, "sources"),
            derivations=cast(tuple[Derivation, ...], raw_derivs),
            segments=segs,
            gaps=gaps,
            adjust_mode=_adjust_mode(d),
            anchor_day=_opt_str(d, "anchor_day"),
        )
    except ValueError as exc:
        raise WireError(WireCode.E_BAD_FRAME, f"invalid BarBatch: {exc}") from exc
    return cast(BarBatch, _validate_dto(batch))


def tick_batch_to_dict(batch: TickBatch) -> dict[str, Any]:
    return {
        "symbol": batch.symbol,
        "columns": {k: list(v) for k, v in batch.columns.items()},
        "sources": list(batch.sources),
        "segments": [segment_to_dict(s) for s in batch.segments],
        "gaps": _gaps_to_list(batch.gaps),
    }


def tick_batch_from_dict(d: dict[str, Any]) -> TickBatch:
    raw_cols = _req_dict(d, "columns")
    cols: dict[str, tuple[int, ...]] = {k: _req_int_tuple(v, f"columns.{k}") for k, v in raw_cols.items()}
    segs = tuple(segment_from_dict(_ensure_dict(s, "segments[]")) for s in _req_list(d, "segments"))
    gaps = _gaps_from_list(_req_list(d, "gaps"))
    batch = TickBatch(
        symbol=_req_str(d, "symbol"),
        columns=cols,
        sources=_req_str_tuple(d, "sources"),
        segments=segs,
        gaps=gaps,
    )
    return cast(TickBatch, _validate_dto(batch))


def history_req_to_dict(req: HistoryRequest) -> dict[str, Any]:
    return {
        "symbols": list(req.symbols),
        "period": req.period,
        "start_us": req.start_us,
        "end_us": req.end_us,
        "adjust_mode": req.adjust_mode,
    }


def history_req_from_dict(d: dict[str, Any]) -> HistoryRequest:
    req = HistoryRequest(
        symbols=_req_str_tuple(d, "symbols"),
        period=_req_str(d, "period"),
        start_us=_req_int(d, "start_us"),
        end_us=_req_int(d, "end_us"),
        adjust_mode=_adjust_mode(d),
    )
    return cast(HistoryRequest, _validate_dto(req))


def calendar_to_dict(cal: TradingCalendar) -> dict[str, Any]:
    return {"market": cal.market, "days": list(cal.days)}


def calendar_from_dict(d: dict[str, Any]) -> TradingCalendar:
    market = _req_str(d, "market")
    if market not in ("CN_A", "SH", "SZ"):
        raise WireError(WireCode.E_BAD_FRAME, f"invalid market: {market!r}")
    cal = TradingCalendar(market=cast(Literal["CN_A", "SH", "SZ"], market), days=_req_str_tuple(d, "days"))
    return cast(TradingCalendar, _validate_dto(cal))


def data_status_to_dict(ev: DataStatusEvent) -> dict[str, Any]:
    return {
        "kind": ev.kind,
        "source": ev.source,
        "src_gen": ev.src_gen,
        "ts_us": ev.ts_us,
        "symbols": list(ev.symbols),
        "gap_start_us": ev.gap_start_us,
        "gap_end_us": ev.gap_end_us,
        "detail": ev.detail,
    }


def data_status_from_dict(d: dict[str, Any]) -> DataStatusEvent:
    kind = _req_str(d, "kind")
    if kind not in ("SOURCE_CHANGED", "GAP", "STALE", "RECOVERED"):
        raise WireError(WireCode.E_BAD_FRAME, f"invalid DataStatusEvent kind: {kind!r}")
    ev = DataStatusEvent(
        kind=cast(Literal["SOURCE_CHANGED", "GAP", "STALE", "RECOVERED"], kind),
        source=_req_str(d, "source"),
        src_gen=_req_int(d, "src_gen"),
        ts_us=_req_int(d, "ts_us"),
        symbols=_req_str_tuple(d, "symbols"),
        gap_start_us=_opt_int(d, "gap_start_us"),
        gap_end_us=_opt_int(d, "gap_end_us"),
        detail=_opt_str(d, "detail"),
    )
    return cast(DataStatusEvent, _validate_dto(ev))


def window_ack_to_dict(ack: WindowSubscribeAck) -> dict[str, Any]:
    return {
        "subscription_id": ack.subscription_id,
        "feed_instance": ack.feed_instance,
        "base_feed_seq": ack.base_feed_seq,
        "symbols": list(ack.symbols),
        "periods": list(ack.periods),
        "session_template_ver": ack.session_template_ver,
        "effective_from_us": ack.effective_from_us,
    }


def window_ack_from_dict(d: dict[str, Any]) -> WindowSubscribeAck:
    periods = _parse_periods(_req_str_tuple(d, "periods"))
    ack = WindowSubscribeAck(
        subscription_id=_req_str(d, "subscription_id"),
        feed_instance=_req_str(d, "feed_instance"),
        base_feed_seq=_req_int(d, "base_feed_seq"),
        symbols=_req_str_tuple(d, "symbols"),
        periods=periods,
        session_template_ver=_req_str(d, "session_template_ver"),
        effective_from_us=_req_int(d, "effective_from_us"),
    )
    return cast(WindowSubscribeAck, _validate_dto(ack))


def period_slice_to_dict(sl: PeriodSlice) -> dict[str, Any]:
    return {
        "period": sl.period,
        "start_us": sl.start_us,
        "end_us": sl.end_us,
        "bars": [bar_to_dict(b) for b in sl.bars],
        "missing": [{"symbol": m.symbol, "reason": m.reason} for m in sl.missing],
        "complete": sl.complete,
        "seal_reason": sl.seal_reason,
    }


def period_slice_from_dict(d: dict[str, Any]) -> PeriodSlice:
    period = _req_str(d, "period")
    if not is_bar_period(period):
        raise WireError(WireCode.E_BAD_FRAME, f"invalid period: {period!r}")
    seal_reason = _req_str(d, "seal_reason")
    if seal_reason not in ("WATERMARK", "DEADLINE"):
        raise WireError(WireCode.E_BAD_FRAME, f"invalid seal_reason: {seal_reason!r}")
    missing: list[Missing] = []
    for raw_m in _req_list(d, "missing"):
        md = _ensure_dict(raw_m, "missing[]")
        reason = _req_str(md, "reason")
        if reason not in ("SUSPENDED", "NO_TRADE", "NO_DATA", "GAP", "PARTIAL_START"):
            raise WireError(WireCode.E_BAD_FRAME, f"invalid missing reason: {reason!r}")
        missing.append(Missing(symbol=_req_str(md, "symbol"), reason=cast(MissingReason, reason)))
    sl = PeriodSlice(
        period=period,
        start_us=_req_int(d, "start_us"),
        end_us=_req_int(d, "end_us"),
        bars=tuple(bar_from_dict(_ensure_dict(b, "bars[]")) for b in _req_list(d, "bars")),
        missing=tuple(missing),
        complete=_req_bool(d, "complete"),
        seal_reason=cast(SealReason, seal_reason),
    )
    return cast(PeriodSlice, _validate_dto(sl))


def window_close_to_dict(wc: WindowClose) -> dict[str, Any]:
    return {
        "subscription_id": wc.subscription_id,
        "feed_instance": wc.feed_instance,
        "feed_seq": wc.feed_seq,
        "delivered_upto": wc.delivered_upto,
        "group_id": wc.group_id,
        "trading_day": wc.trading_day,
        "end_us": wc.end_us,
        "released_us": wc.released_us,
        "slices": [period_slice_to_dict(s) for s in wc.slices],
        "complete": wc.complete,
    }


def window_close_from_dict(d: dict[str, Any]) -> WindowClose:
    wc = WindowClose(
        subscription_id=_req_str(d, "subscription_id"),
        feed_instance=_req_str(d, "feed_instance"),
        feed_seq=_req_int(d, "feed_seq"),
        delivered_upto=_req_int(d, "delivered_upto"),
        group_id=_req_str(d, "group_id"),
        trading_day=_req_str(d, "trading_day"),
        end_us=_req_int(d, "end_us"),
        released_us=_req_int(d, "released_us"),
        slices=tuple(period_slice_from_dict(_ensure_dict(s, "slices[]")) for s in _req_list(d, "slices")),
        complete=_req_bool(d, "complete"),
    )
    return cast(WindowClose, _validate_dto(wc))


def feed_status_to_dict(fs: FeedStatus) -> dict[str, Any]:
    return {
        "subscription_id": fs.subscription_id,
        "feed_instance": fs.feed_instance,
        "event": data_status_to_dict(fs.event),
        "affected_periods": list(fs.affected_periods),
        "affected_start_us": fs.affected_start_us,
        "affected_end_us": fs.affected_end_us,
    }


def feed_status_from_dict(d: dict[str, Any]) -> FeedStatus:
    fs = FeedStatus(
        subscription_id=_req_str(d, "subscription_id"),
        feed_instance=_req_str(d, "feed_instance"),
        event=data_status_from_dict(_req_dict(d, "event")),
        affected_periods=_parse_periods(_req_str_tuple(d, "affected_periods")),
        affected_start_us=_opt_int(d, "affected_start_us"),
        affected_end_us=_opt_int(d, "affected_end_us"),
    )
    return cast(FeedStatus, _validate_dto(fs))


def _parse_periods(raw: tuple[str, ...]) -> tuple[TriggerPeriod, ...]:
    for p in raw:
        if not is_bar_period(p):
            raise WireError(WireCode.E_BAD_FRAME, f"invalid TriggerPeriod: {p!r}")
    return cast(tuple[TriggerPeriod, ...], raw)


def _ensure_dict(val: Any, label: str) -> dict[str, Any]:
    if not isinstance(val, dict):
        raise WireError(WireCode.E_BAD_FRAME, f"{label} must be dict")
    return val


def parse_loopback_addr(addr: str) -> tuple[str, int]:
    """Parse '127.0.0.1:<port>' and refuse any non-loopback host."""
    host, sep, port_s = addr.rpartition(":")
    if not sep or host != "127.0.0.1":
        raise ValueError(f"feed address must be loopback 127.0.0.1:<port>, got {addr!r}")
    try:
        port = int(port_s)
    except ValueError as exc:
        raise ValueError(f"invalid port in feed address {addr!r}") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"port out of range in feed address {addr!r}")
    return host, port


__all__ = [
    "ADJUST_MODES",
    "DATA_PROTO_MINOR",
    "DATA_PROTO_VERSION",
    "MAX_FRAME_BYTES",
    "MAX_JSON_DEPTH",
    "DataEnvelope",
    "DataFrameDecoder",
    "Symbol",
    "TradingDay",
    "TriggerId",
    "TriggerPeriod",
    "bar_batch_from_dict",
    "bar_batch_to_dict",
    "bar_from_dict",
    "bar_to_dict",
    "calendar_from_dict",
    "calendar_to_dict",
    "data_status_from_dict",
    "data_status_to_dict",
    "decode_data_body",
    "encode_data_frame",
    "feed_status_from_dict",
    "feed_status_to_dict",
    "history_req_from_dict",
    "history_req_to_dict",
    "parse_loopback_addr",
    "read_anchor_day",
    "period_slice_from_dict",
    "period_slice_to_dict",
    "segment_from_dict",
    "segment_to_dict",
    "tick_batch_from_dict",
    "tick_batch_to_dict",
    "window_ack_from_dict",
    "window_ack_to_dict",
    "window_close_from_dict",
    "window_close_to_dict",
]
