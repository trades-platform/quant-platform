"""Read-only, short-lived DataFeed client for qp-web's cached-bar view (stdlib + qp_contracts only).

qp-web may not import qp_data (R1/R9), so this speaks the loopback DataFeed wire directly: a 4-byte big-endian body
length followed by a strict UTF-8 JSON envelope ``{"v": 1, "t", "ts_us", "p"}`` (no floats, no duplicate keys).
A contract test keeps it byte-for-byte equivalent to ``qp_data.client.protocol``.

Every query is exactly one connection, bounded by ``QUERY_TIMEOUT_S`` end to end:

1. connect to ``127.0.0.1:<port>`` and send ``hello{client_id="qp-web-inspector", expected_instance=None}``;
2. the first frame must be ``welcome`` (``reject`` -> unavailable) and names the instance to address;
3. send exactly one read-only request (``bars_req`` / ``history_req`` / ``inspect_*_req`` / ``maint_result_req``)
   with ``req_id=1`` and ``visible_seq=None`` (never subscribe);
4. skip ``heartbeat`` frames until the matching ``*_resp`` (an ``ERR`` status is still the answer);
5. close the connection ourselves at once: the server never hangs up after answering.

There is no pool and no resident connection: a connection that stops reading would stall the server's serial
heartbeat / window fan-out to every strategy. ``Semaphore(1)`` keeps at most one inspector connection open.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import struct
import time
from dataclasses import dataclass
from typing import Any, Final

import msgspec

from qp_contracts.model.market import BarBatch
from qp_contracts.wire.frame import MAX_FRAME_BYTES

CLIENT_ID: Final[str] = "qp-web-inspector"
PROTO_VERSION: Final[int] = 1
PROTO_MINOR: Final[int] = 1
REQ_ID: Final[int] = 1
QUERY_TIMEOUT_S: Final[float] = 2.0
CLOSE_WAIT_S: Final[float] = 0.2
MAX_JSON_DEPTH: Final[int] = 32
INT64_MIN: Final[int] = -(2**63)
INT64_MAX: Final[int] = 2**63 - 1
# Read-only requests only: bars/history (cached-bar view) and the qp-data inspection reads (never a read-through).
REQUEST_TYPES: Final[frozenset[str]] = frozenset(
    {
        "bars_req",
        "history_req",
        "inspect_summary_req",
        "inspect_series_req",
        "inspect_blocks_req",
        "inspect_rows_req",
        "maint_result_req",
    }
)

INT_COLUMNS: Final[tuple[str, ...]] = (
    "bar_start_us",
    "bar_end_us",
    "open_e4",
    "high_e4",
    "low_e4",
    "close_e4",
    "volume",
    "amount_e4",
)
FLAG_COLUMNS: Final[tuple[str, ...]] = ("final", "complete", "source_changed")
_FLAG_DEFAULTS: Final[dict[str, int]] = {"complete": 1, "source_changed": 0}

_HEADER = struct.Struct(">I")
_ANCHOR_DAY = re.compile(r"^[0-9]{8}$")
_LOOPBACK = re.compile(r"^127\.0\.0\.1:([1-9][0-9]{0,4})$")


class DataFeedError(Exception):
    """A query that produced no usable answer: ``E_DATA_UNAVAILABLE`` (503) or ``E_DATA_PROTOCOL`` (502)."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.status = 502 if code == "E_DATA_PROTOCOL" else 503


class DataFeedBusy(Exception):
    """Another inspector query is still in flight."""


def _unavailable(detail: str) -> DataFeedError:
    return DataFeedError("E_DATA_UNAVAILABLE", detail)


def _protocol(detail: str) -> DataFeedError:
    return DataFeedError("E_DATA_PROTOCOL", detail)


@dataclass(frozen=True, slots=True)
class Envelope:
    t: str
    ts_us: int
    p: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Answer:
    """The target response of one query and the instance that served it."""

    feed_instance: str
    t: str
    p: dict[str, Any]


def parse_loopback_addr(addr: str) -> tuple[str, int]:
    m = _LOOPBACK.fullmatch(addr)
    if m is None or int(m.group(1)) > 65535:
        raise ValueError(f"feed address must be 127.0.0.1:<port>, got {addr!r}")
    return "127.0.0.1", int(m.group(1))


# ------------------------------------------------------------------------------------------------ wire codec


def _check_tree(obj: Any, depth: int = 0) -> None:
    if depth > MAX_JSON_DEPTH:
        raise _protocol(f"nesting depth exceeds {MAX_JSON_DEPTH}")
    if obj is None or isinstance(obj, bool):
        return
    if isinstance(obj, int):
        if not INT64_MIN <= obj <= INT64_MAX:
            raise _protocol("integer out of int64 bounds")
        return
    if isinstance(obj, float):
        raise _protocol("float forbidden on wire")
    if isinstance(obj, str):
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in obj):
            raise _protocol("ASCII control character forbidden in wire string")
        return
    if isinstance(obj, list):
        for item in obj:
            _check_tree(item, depth + 1)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            _check_tree(k, depth + 1)
            _check_tree(v, depth + 1)
        return
    raise _protocol(f"unsupported wire value type: {type(obj).__name__}")


def encode_frame(t: str, payload: dict[str, Any], *, ts_us: int) -> bytes:
    env = {"v": PROTO_VERSION, "t": t, "ts_us": ts_us, "p": payload}
    _check_tree(env)
    body = json.dumps(env, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(body) > MAX_FRAME_BYTES:
        raise _protocol(f"encoded frame {len(body)} > {MAX_FRAME_BYTES}")
    return _HEADER.pack(len(body)) + body


def _reject_float(raw: str) -> Any:
    raise _protocol(f"floating-point value forbidden on wire: {raw}")


def _reject_constant(raw: str) -> Any:
    raise _protocol(f"non-standard JSON constant forbidden: {raw}")


def _no_dup(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise _protocol(f"duplicate map key: {k!r}")
        out[k] = v
    return out


def decode_body(body: bytes) -> Envelope:
    try:
        raw = json.loads(
            body.decode("utf-8"),
            parse_float=_reject_float,
            parse_constant=_reject_constant,
            object_pairs_hook=_no_dup,
        )
    except DataFeedError:
        raise
    except ValueError as exc:  # UnicodeDecodeError and JSONDecodeError are both ValueError
        raise _protocol(f"invalid frame body: {exc}") from exc
    _check_tree(raw)
    if not isinstance(raw, dict) or raw.get("v") != PROTO_VERSION:
        raise _protocol("not a v1 envelope")
    t, ts_us, p = raw.get("t"), raw.get("ts_us"), raw.get("p")
    if not isinstance(t, str) or not t:
        raise _protocol("envelope missing string 't'")
    if isinstance(ts_us, bool) or not isinstance(ts_us, int):
        raise _protocol("envelope missing int 'ts_us'")
    if not isinstance(p, dict):
        raise _protocol("envelope missing dict 'p'")
    return Envelope(t=t, ts_us=ts_us, p=p)


async def _read_frame(reader: asyncio.StreamReader) -> Envelope:
    header = await reader.readexactly(_HEADER.size)
    (n,) = _HEADER.unpack(header)
    if n == 0 or n > MAX_FRAME_BYTES:
        raise _protocol(f"invalid frame length {n}")
    return decode_body(await reader.readexactly(n))


def _now_us() -> int:
    return time.time_ns() // 1000


# ------------------------------------------------------------------------------------------------ client


async def _close(writer: asyncio.StreamWriter, wait_s: float | None) -> None:
    writer.close()
    with contextlib.suppress(OSError, TimeoutError):
        if wait_s is None:
            await writer.wait_closed()
        else:
            await asyncio.wait_for(writer.wait_closed(), wait_s)


async def query_once(addr: str, t: str, payload: dict[str, Any], *, timeout_s: float = QUERY_TIMEOUT_S) -> Answer:
    """One short-lived connection: hello -> welcome -> one request -> its response -> client-side close."""
    if t not in REQUEST_TYPES:
        raise ValueError(f"unsupported request type {t!r}")
    try:
        host, port = parse_loopback_addr(addr)
    except ValueError as exc:
        raise _unavailable(str(exc)) from exc
    want = t[: -len("_req")] + "_resp"
    writer: asyncio.StreamWriter | None = None
    try:
        async with asyncio.timeout(timeout_s):
            reader, writer = await asyncio.open_connection(host, port)
            hello = {"client_id": CLIENT_ID, "proto_minor": PROTO_MINOR, "expected_instance": None}
            writer.write(encode_frame("hello", hello, ts_us=_now_us()))
            await writer.drain()
            first = await _read_frame(reader)
            if first.t == "reject":
                raise _unavailable(f"qp-data rejected the connection: {first.p.get('code')!s}")
            if first.t != "welcome":
                raise _protocol(f"expected welcome, got {first.t!r}")
            inst = first.p.get("feed_instance")
            if not isinstance(inst, str) or not inst:
                raise _protocol("welcome carries no feed_instance")
            body = {**payload, "req_id": REQ_ID, "feed_instance": inst, "visible_seq": None}
            writer.write(encode_frame(t, body, ts_us=_now_us()))
            await writer.drain()
            while True:
                env = await _read_frame(reader)
                if env.t == "heartbeat":
                    continue
                rid = env.p.get("req_id")
                if env.t != want or isinstance(rid, bool) or rid != REQ_ID:
                    raise _protocol(f"unexpected frame {env.t!r} (req_id={rid!r}) while waiting for {want}")
                break
            done, writer = writer, None
            await _close(done, None)
        return Answer(feed_instance=inst, t=env.t, p=env.p)
    except TimeoutError as exc:
        raise _unavailable(f"no answer within {timeout_s:g}s") from exc
    except (OSError, asyncio.IncompleteReadError) as exc:
        raise _unavailable(f"connection failed: {type(exc).__name__}") from exc
    finally:
        if writer is not None:
            await _close(writer, CLOSE_WAIT_S)


class InspectorClient:
    """Serialises inspector queries: at most one short connection exists at any time."""

    def __init__(self, *, timeout_s: float = QUERY_TIMEOUT_S) -> None:
        self.timeout_s = timeout_s
        self._sem = asyncio.Semaphore(1)

    @property
    def busy(self) -> bool:
        return self._sem.locked()

    async def query(self, addr: str, t: str, payload: dict[str, Any]) -> Answer:
        if self._sem.locked():
            raise DataFeedBusy
        async with self._sem:
            return await query_once(addr, t, payload, timeout_s=self.timeout_s)


# ------------------------------------------------------------------------------------------------ batch check


def browser_batch(raw: Any, *, symbol: str, period: str, adjust_mode: str) -> dict[str, Any]:
    """Validate a ``BarBatch`` wire dict against what was asked and turn it into rows for the browser.

    Only what qp-web can prove is checked: the contract shape, the echoed symbol / period / adjust_mode, and an
    ``anchor_day`` that is either null or ``YYYYMMDD`` (and present for FRONT_RATIO). The read anchor itself is not
    recomputed here (it needs the trading calendar). Every integer leaves as a decimal string.
    """
    if not isinstance(raw, dict):
        raise _protocol("response carries no bar batch")
    anchor = raw.get("anchor_day")
    if anchor is not None and (not isinstance(anchor, str) or not _ANCHOR_DAY.fullmatch(anchor)):
        raise _protocol("anchor_day is neither null nor YYYYMMDD")
    if raw.get("adjust_mode", "NONE") != adjust_mode:
        raise _protocol(f"requested adjust_mode {adjust_mode} but the feed answered {raw.get('adjust_mode')!r}")
    if adjust_mode == "FRONT_RATIO" and anchor is None:
        raise _protocol("a FRONT_RATIO batch must carry anchor_day")
    try:
        batch = msgspec.convert(raw, BarBatch, strict=True)
    except (msgspec.ValidationError, TypeError, ValueError) as exc:
        raise _protocol(f"invalid BarBatch: {exc}") from exc
    if batch.symbol != symbol or batch.period != period:
        raise _protocol("batch symbol/period does not echo the request")
    n = len(batch.sources)
    cols = batch.columns
    missing = [c for c in (*INT_COLUMNS, "final") if c not in cols]
    if missing:
        raise _protocol(f"batch lacks columns {missing}")
    flags = {f: cols.get(f, (_FLAG_DEFAULTS.get(f, 0),) * n) for f in FLAG_COLUMNS}
    if (
        len(batch.derivations) != n
        or any(len(cols[c]) != n for c in INT_COLUMNS)
        or any(len(v) != n for v in flags.values())
    ):
        raise _protocol("batch columns have unequal lengths")
    if any(x not in (0, 1) for v in flags.values() for x in v):
        raise _protocol("flag columns must be 0/1")
    for seg in batch.segments:
        if not 0 <= seg.start_idx <= seg.end_idx <= n:
            raise _protocol("segment outside the batch")
    rows = [
        {
            **{c: str(cols[c][i]) for c in INT_COLUMNS},
            **{f: bool(flags[f][i]) for f in FLAG_COLUMNS},
            "source": batch.sources[i],
            "derivation": batch.derivations[i],
        }
        for i in range(n)
    ]
    return {
        "symbol": batch.symbol,
        "period": batch.period,
        "adjust_mode": batch.adjust_mode,
        "anchor_day": batch.anchor_day,
        "rows": rows,
        "segments": [
            {"start_idx": str(s.start_idx), "end_idx": str(s.end_idx), "source": s.source, "derivation": s.derivation}
            for s in batch.segments
        ],
        "gaps": [[str(a), str(b)] for a, b in batch.gaps],
    }
