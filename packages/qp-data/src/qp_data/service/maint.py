"""Manual history maintenance commanded by qp-exec over qp-data's stdin (doc/05 §2.8).

qp-exec relays an audited `data_maint` write as one stdin line; qp-data answers on stdout with `maint_ack` when it
starts the command and `maint_result` when it is done. Only two operations exist and both act on whole finalised
history days before the read anchor D of the bound SIGNAL source:

- `VERIFY` re-fetches the days and compares each digest with the cached block or the digest an evicted block left
  behind. It changes nothing (no cache write, no LRU touch, no recent-read set, no anchor guard).
- `PREFETCH` loads the uncached days under the read-through rules (validation, digest conflict check and, for
  FRONT_RATIO, the anchor guard), never registering the series as recently read.

One command runs at a time and its chunks go upstream one after another, so strategy read-throughs keep the rest of
the loader's concurrency. A cancel takes effect between chunks only: an in-flight upstream call is never cancelled,
because concurrent readers may be sharing it. A day barrier during the command fails it with `E_SNAPSHOT_EXPIRED`.
The last results (with per-day details) stay in a bounded ring keyed by `op_id`; a command repeating a known
`op_id` gets the known answer and is never executed twice.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

import msgspec

from qp_contracts.enums import BarPeriod
from qp_contracts.ids import ShortStr, SourceId, Symbol, TradingDay
from qp_contracts.model.data_inspect import (
    DataMaintAdjustMode,
    DataMaintBriefView,
    DataMaintDayView,
    DataMaintOp,
    DataMaintOpId,
    DataMaintResultView,
    maint_range_error,
    tally_outcomes,
)
from qp_contracts.ports.datafeed import Clock
from qp_contracts.rules import at_us, check_adjust_mode, history_period_source, rollup_child, trading_day_of_us
from qp_data.service.loader import chunk_days
from qp_data.service.router import SourceRouter
from qp_data.service.stdio_health import (
    MAINT_COUNT_KEYS,
    MaintAckFrame,
    MaintResultFrame,
    encode_stdio_frame,
)
from qp_data.sources.base import DataSourceError
from qp_data.store.memory import FRONT_MODES

_LOG = logging.getLogger("qp.data.maint")

MAINT_OPS: tuple[DataMaintOp, ...] = ("VERIFY", "PREFETCH")
MAX_COMMAND_LINE_BYTES = 4096
QUEUE_DEPTH = 8
RING_SIZE = 32
MAX_CHUNKS = 12
# Heavy-gate sources (the gateway's qpd identity) refuse maintenance from the call auction to after the close.
HEAVY_WINDOW = ("09:15:00", "15:30:00")


class MaintCommand(msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True):
    kind: Literal["maint"]
    op_id: DataMaintOpId
    feed_instance: ShortStr
    op: DataMaintOp
    source_id: SourceId
    symbol: Symbol
    period: BarPeriod
    adjust_mode: DataMaintAdjustMode
    start_day: TradingDay
    end_day: TradingDay

    def __post_init__(self) -> None:
        err = maint_range_error(self.period, self.start_day, self.end_day)
        if err is not None:
            raise ValueError(err)


class MaintCancel(msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True):
    kind: Literal["maint_cancel"]
    op_id: DataMaintOpId


class CommandError(ValueError):
    """A stdin line that is not a valid command; `op_id` is set when the line named a well-formed one."""

    def __init__(self, detail: str, op_id: str | None) -> None:
        super().__init__(detail)
        self.op_id = op_id


class _Stop(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------------------------------------- stdin lines


class LineSplitter:
    """Split stdin bytes into lines; a line longer than `max_line_bytes` is dropped up to its newline (counted)."""

    def __init__(self, max_line_bytes: int = MAX_COMMAND_LINE_BYTES) -> None:
        self._buf = bytearray()
        self._max = max_line_bytes
        self._discarding = False
        self.dropped = 0

    def feed(self, chunk: bytes) -> list[bytes]:
        self._buf.extend(chunk)
        out: list[bytes] = []
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                if len(self._buf) > self._max:
                    if not self._discarding:
                        self.dropped += 1
                    self._discarding = True
                    self._buf.clear()
                return out
            line = bytes(self._buf[:nl])
            del self._buf[: nl + 1]
            if self._discarding:
                self._discarding = False
                continue
            if len(line) > self._max:
                self.dropped += 1
                continue
            if line.strip():
                out.append(line)


def _reject_float(raw: str) -> Any:
    raise ValueError(f"float forbidden: {raw}")


def _reject_constant(raw: str) -> Any:
    raise ValueError(f"non-standard constant forbidden: {raw}")


def _no_dup(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def parse_command(line: bytes) -> MaintCommand | MaintCancel:
    """Strict JSON (no floats, no duplicate keys, no unknown fields) into a command; raises `CommandError`."""
    try:
        raw = json.loads(
            line.decode("utf-8"),
            parse_float=_reject_float,
            parse_constant=_reject_constant,
            object_pairs_hook=_no_dup,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise CommandError(f"invalid command line: {exc}", None) from None
    if not isinstance(raw, dict):
        raise CommandError("a command is a JSON object", None)
    op_id = raw.get("op_id")
    named = op_id if isinstance(op_id, str) and _is_op_id(op_id) else None
    kind = raw.get("kind")
    target: type[MaintCommand] | type[MaintCancel]
    if kind == "maint":
        target = MaintCommand
    elif kind == "maint_cancel":
        target = MaintCancel
    else:
        raise CommandError(f"unknown command kind {kind!r}", named)
    try:
        return msgspec.convert(raw, target, strict=True)
    except (msgspec.ValidationError, ValueError) as exc:
        raise CommandError(f"invalid {kind}: {exc}", named) from None


def _is_op_id(value: str) -> bool:
    try:
        msgspec.convert(value, DataMaintOpId, strict=True)
    except msgspec.ValidationError:
        return False
    return True


# ---------------------------------------------------------------------------------------------- the service


def _summary(op: str, counts: dict[str, int], n: int) -> str:
    keys: tuple[tuple[str, str], ...]
    if op == "VERIFY":
        keys = (("m", "match"), ("c", "conflict"), ("u", "uncached"), ("x", "unavailable"))
    else:
        keys = (("l", "loaded"), ("a", "already"), ("g", "not_cached_guard"), ("c", "conflict"), ("x", "unavailable"))
    return " ".join([op, f"d={n}", *(f"{short}={counts[name]}" for short, name in keys)])


class MaintService:
    """Queue, executor and result ring of the manual maintenance commands of one qp-data instance."""

    def __init__(
        self,
        router: SourceRouter,
        *,
        feed_instance: str,
        clock: Clock,
        write: Callable[[bytes], Awaitable[None]],
        queue_depth: int = QUEUE_DEPTH,
        ring_size: int = RING_SIZE,
    ) -> None:
        self._router = router
        self._feed_instance = feed_instance
        self._clock = clock
        self._write = write
        self._queue: asyncio.Queue[MaintCommand] = asyncio.Queue(maxsize=queue_depth)
        self._ring: OrderedDict[str, DataMaintResultView] = OrderedDict()
        self._ring_size = ring_size
        self._queued: set[str] = set()
        self._cancelled: set[str] = set()
        self._active: str | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.rejected_lines = 0

    # ------------------------------------------------------------------ status (read-only)

    @property
    def ops(self) -> tuple[str, ...]:
        return MAINT_OPS

    @property
    def active_op_id(self) -> str | None:
        return self._active

    def result(self, op_id: str) -> DataMaintResultView | None:
        return self._ring.get(op_id)

    def recent(self, limit: int = 16) -> tuple[DataMaintBriefView, ...]:
        """The latest results, newest first."""
        out: list[DataMaintBriefView] = []
        for res in reversed(self._ring.values()):
            out.append(
                DataMaintBriefView(
                    op_id=res.op_id,
                    op=res.op,
                    source_id=res.source_id,
                    symbol=res.symbol,
                    period=res.period,
                    adjust_mode=res.adjust_mode,
                    start_day=res.start_day,
                    end_day=res.end_day,
                    state=res.state,
                    summary=res.summary,
                    started_us=res.started_us,
                    finished_us=res.finished_us,
                )
            )
            if len(out) == limit:
                break
        return tuple(out)

    # ------------------------------------------------------------------ intake (event loop thread, never blocks)

    def submit_line(self, line: bytes) -> None:
        """One stdin line. A full queue or a malformed command is answered at once with a FAILED result."""
        try:
            cmd = parse_command(line)
        except CommandError as exc:
            self.rejected_lines += 1
            _LOG.warning("maintenance command refused: %s", exc)
            if exc.op_id is not None and exc.op_id not in self._ring and exc.op_id not in self._queued:
                self._answer(exc.op_id, "E_BAD_REQUEST", "bad command")
            return
        if isinstance(cmd, MaintCancel):
            if cmd.op_id == self._active or cmd.op_id in self._queued:
                self._cancelled.add(cmd.op_id)
            return
        known = self._ring.get(cmd.op_id)
        if known is not None:
            if known.state == "RUNNING":
                self._spawn(self._send_ack(cmd.op_id))
            else:
                self._spawn(self._send_result(known))
            return
        if cmd.op_id == self._active:
            # Started but not yet in the ring: acknowledge again, never run twice.
            self._spawn(self._send_ack(cmd.op_id))
            return
        if cmd.op_id in self._queued:
            return
        try:
            self._queue.put_nowait(cmd)
        except asyncio.QueueFull:
            self._answer(cmd.op_id, "E_BUSY", f"{cmd.op} busy")
            return
        self._queued.add(cmd.op_id)

    def _answer(self, op_id: str, code: str, summary: str) -> None:
        frame = MaintResultFrame(
            op_id=op_id,
            feed_instance=self._feed_instance,
            state="FAILED",
            summary=summary,
            counts=tuple((k, 0) for k in MAINT_COUNT_KEYS),
            ts_us=self._clock.now_us(),
            code=code,
        )
        self._spawn(self._write(encode_stdio_frame(frame)))

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------ executor

    async def run(self, stop: asyncio.Event) -> None:
        """Execute queued commands one at a time until `stop`."""
        while not stop.is_set():
            getter = asyncio.ensure_future(self._queue.get())
            stopper = asyncio.ensure_future(stop.wait())
            done, _ = await asyncio.wait({getter, stopper}, return_when=asyncio.FIRST_COMPLETED)
            stopper.cancel()
            if getter not in done:
                getter.cancel()
                return
            await self.execute(getter.result())

    async def execute(self, cmd: MaintCommand) -> DataMaintResultView | None:
        """Run one command to completion and report it; returns the stored result (None if it could not be stored)."""
        self._queued.discard(cmd.op_id)
        self._active = cmd.op_id
        try:
            return await self._execute(cmd)
        finally:
            self._active = None
            self._cancelled.discard(cmd.op_id)

    async def _execute(self, cmd: MaintCommand) -> DataMaintResultView | None:
        started = self._clock.now_us()
        await self._send_ack(cmd.op_id)
        days: list[DataMaintDayView] = []
        code: str | None = None
        anchor: TradingDay | None = None
        router = self._router
        day = router.ensure_day()
        anchor = day if cmd.adjust_mode in FRONT_MODES else None
        try:
            if cmd.op_id in self._cancelled:
                raise _Stop("E_CANCELLED")
            if cmd.feed_instance != self._feed_instance:
                # Meant for another qp-data instance (e.g. the one before a restart): never act on it.
                raise _Stop("E_INSTANCE_MISMATCH")
            if day is None:
                raise _Stop("E_CALENDAR")
            gen = router.generation
            sid, source, chunks = self._plan(cmd, day)
            self._store(self._view(cmd, "RUNNING", days, None, started, None, anchor))
            hs = router.history_service
            for i, chunk in enumerate(chunks):
                if i and cmd.op_id in self._cancelled:
                    raise _Stop("E_CANCELLED")
                if cmd.op == "VERIFY":
                    days.extend(await hs.verify_days(sid, source, cmd.symbol, cmd.period, cmd.adjust_mode, chunk, gen))
                else:
                    got, stop_code = await hs.prefetch_days(
                        sid, source, cmd.symbol, cmd.period, cmd.adjust_mode, chunk, gen
                    )
                    days.extend(got)
                    if stop_code is not None:
                        raise _Stop(stop_code)
                self._store(self._view(cmd, "RUNNING", days, None, started, None, anchor))
        except _Stop as stop:
            code = stop.code
        except DataSourceError as exc:
            code = exc.code
        except Exception:  # the qp-data process must outlive one failing command
            _LOG.exception("maintenance command %s failed", cmd.op_id)
            code = "E_INTERNAL"
        try:
            result = self._view(
                cmd, "FAILED" if code else "SUCCEEDED", days, code, started, self._clock.now_us(), anchor
            )
        except ValueError:
            # Not representable (a FRONT_RATIO command without any read anchor): answer, keep nothing.
            self._ring.pop(cmd.op_id, None)
            self._answer(cmd.op_id, code or "E_INTERNAL", f"{cmd.op} failed")
            return None
        stored = self._store(result)
        await self._send_result(result)
        _LOG.info("maintenance %s %s: %s", cmd.op_id, result.state, result.summary)
        return stored

    def _plan(self, cmd: MaintCommand, day: TradingDay) -> tuple[SourceId, Any, list[list[TradingDay]]]:
        router = self._router
        bound = router.signal_source()
        if bound is None:
            raise _Stop("E_NO_SOURCE")
        sid, source = bound
        if sid != cmd.source_id:
            raise _Stop("E_NOT_BOUND_SOURCE")
        caps = source.caps()
        refused = check_adjust_mode(caps, cmd.period, cmd.adjust_mode)
        if refused is not None:
            raise _Stop(refused)
        kind = history_period_source(caps, cmd.period)
        if kind is None:
            raise _Stop("E_UNSUPPORTED")
        if cmd.end_day >= day:
            raise _Stop("E_BAD_REQUEST")
        if caps.heavy_gate and self._in_heavy_window():
            raise _Stop("E_MAINT_WINDOW")
        days = [d for d in router.calendar.days if cmd.start_day <= d <= cmd.end_day]
        fetch_period = cmd.period if kind == "NATIVE" else rollup_child(caps, cmd.period)
        chunks = chunk_days(days, fetch_period or cmd.period, router.history_service.loader.limits)
        if len(chunks) > MAX_CHUNKS:
            raise _Stop("E_BAD_REQUEST")
        return sid, source, chunks

    def _in_heavy_window(self) -> bool:
        now = self._clock.now_us()
        today = trading_day_of_us(now)
        if not self._router.calendar.is_trading_day(today):
            return False
        return at_us(today, HEAVY_WINDOW[0]) <= now < at_us(today, HEAVY_WINDOW[1])

    def _view(
        self,
        cmd: MaintCommand,
        state: Literal["RUNNING", "SUCCEEDED", "FAILED"],
        days: Sequence[DataMaintDayView],
        code: str | None,
        started: int,
        finished: int | None,
        anchor: TradingDay | None,
    ) -> DataMaintResultView:
        frozen = tuple(days)
        counts = tally_outcomes(frozen)
        summary = _summary(cmd.op, msgspec.structs.asdict(counts), len(frozen))
        if code is not None:
            summary = f"{summary} {code}"[:64]
        return DataMaintResultView(
            op_id=cmd.op_id,
            op=cmd.op,
            state=state,
            source_id=cmd.source_id,
            symbol=cmd.symbol,
            period=cmd.period,
            adjust_mode=cmd.adjust_mode,
            start_day=cmd.start_day,
            end_day=cmd.end_day,
            anchor_day=anchor,
            days=frozen,
            counts=counts,
            code=code,
            summary=summary,
            started_us=started,
            finished_us=finished,
        )

    def _store(self, view: DataMaintResultView) -> DataMaintResultView:
        self._ring[view.op_id] = view
        self._ring.move_to_end(view.op_id)
        while len(self._ring) > self._ring_size:
            self._ring.popitem(last=False)
        return view

    async def _send_ack(self, op_id: str) -> None:
        frame = MaintAckFrame(op_id=op_id, feed_instance=self._feed_instance, ts_us=self._clock.now_us())
        await self._write(encode_stdio_frame(frame))

    async def _send_result(self, view: DataMaintResultView) -> None:
        counts = msgspec.structs.asdict(view.counts)
        frame = MaintResultFrame(
            op_id=view.op_id,
            feed_instance=self._feed_instance,
            state="FAILED" if view.state == "FAILED" else "SUCCEEDED",
            summary=view.summary or view.op,
            counts=tuple((k, counts[k]) for k in MAINT_COUNT_KEYS),
            ts_us=self._clock.now_us(),
            code=view.code,
        )
        await self._write(encode_stdio_frame(frame))
