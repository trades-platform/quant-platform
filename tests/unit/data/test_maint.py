"""Manual history maintenance over qp-data's stdin: commands, VERIFY / PREFETCH, the executor and its wiring."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import msgspec
import pytest
from tests.unit.data.test_cache_inspect import (
    CAL,
    D1,
    D2,
    SRC,
    SYM,
    D,
    FakeClock,
    P,
    Source,
    bars,
    populated,
    quote,
    state_of,
    t,
)

from qp_contracts.model.data_inspect import DataInspectSummary, DataMaintResultView
from qp_contracts.model.market import BarBatch, HistoryRequest, TickBatch, TradingCalendar
from qp_contracts.wire.errors import WireError
from qp_data.service import SourceRouter
from qp_data.service.inspect import InspectContext, handle
from qp_data.service.loader import LoaderLimits
from qp_data.service.maint import (
    CommandError,
    LineSplitter,
    MaintCancel,
    MaintCommand,
    MaintService,
    parse_command,
)
from qp_data.service.read_path import HistoryConfig
from qp_data.service.stdio_health import (
    MaintAckFrame,
    MaintResultFrame,
    StdioControlWriter,
    StdioFrameDecoder,
    decode_stdio_frame,
    encode_stdio_frame,
)
from qp_data.sources import DataSourceError
from qp_data.store import DayBlock

INSTANCE = "inst-maint"


def op_id(n: int) -> str:
    return f"dm-{n:024x}"


def command(n: int = 1, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "kind": "maint",
        "op_id": op_id(n),
        "feed_instance": INSTANCE,
        "op": "VERIFY",
        "source_id": SRC,
        "symbol": SYM,
        "period": "5m",
        "adjust_mode": "NONE",
        "start_day": D2,
        "end_day": P,
    }
    base.update(kw)
    return base


def line(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj).encode()


class Gated(Source):
    """Upstream that can hold calls on a gate, fail chosen symbols and serve revised prices for chosen days."""

    def __init__(self) -> None:
        super().__init__()
        self.gate: asyncio.Event | None = None
        self.entered = asyncio.Event()
        self.fail: set[str] = set()

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if req.symbols[0] in self.fail:
            raise DataSourceError("E_UPSTREAM_HTTP", "upstream down")
        return await super().history(req)

    def revise(self, day: str, period: str, mode: str, px: int) -> None:
        starts = {b.bar_start_us for b in bars(SYM, day, period, 1)}
        key = (mode, period)
        kept = [b for b in self.data[key] if not (b.symbol == SYM and b.bar_start_us in starts)]
        self.data[key] = sorted(kept + bars(SYM, day, period, px), key=lambda b: (b.symbol, b.bar_start_us))


class Frames:
    """Collects the stdout frames the service writes."""

    def __init__(self) -> None:
        self.raw = bytearray()

    async def write(self, data: bytes) -> None:
        self.raw.extend(data)

    def decoded(self) -> list[Any]:
        return StdioFrameDecoder().feed(bytes(self.raw))

    def results(self) -> list[MaintResultFrame]:
        return [f for f in self.decoded() if isinstance(f, MaintResultFrame)]


def service(router: SourceRouter, frames: Frames, clock: FakeClock, **kw: Any) -> MaintService:
    return MaintService(router, feed_instance=INSTANCE, clock=clock, write=frames.write, **kw)


async def run_one(svc: MaintService, raw: dict[str, Any]) -> DataMaintResultView | None:
    cmd = parse_command(line(raw))
    assert isinstance(cmd, MaintCommand)
    return await svc.execute(cmd)


# ---------------------------------------------------------------- lines, commands and frames


def test_line_splitter_drops_over_long_lines_alone() -> None:
    sp = LineSplitter(max_line_bytes=8)
    assert sp.feed(b"ab\ncd") == [b"ab"]
    assert sp.feed(b"\n\n") == [b"cd"]
    assert sp.feed(b"x" * 20) == [] and sp.feed(b"yyy") == []
    assert sp.feed(b"\nok\n") == [b"ok"]
    assert sp.feed(b"z" * 9 + b"\nnext\n") == [b"next"]
    assert sp.dropped == 2


def test_commands_are_strict() -> None:
    assert isinstance(parse_command(line(command())), MaintCommand)
    cancel = parse_command(line({"kind": "maint_cancel", "op_id": op_id(2)}))
    assert isinstance(cancel, MaintCancel) and cancel.op_id == op_id(2)
    bad: list[tuple[bytes, str | None]] = [
        (line(command(op="EVICT")), op_id(1)),
        (line(command(period="1m", end_day="20261231", start_day="20261101")), op_id(1)),
        (line({**command(), "extra": 1}), op_id(1)),
        (b'{"kind":"maint","op_id":"dm-1","x":1.5}', None),
        (b'{"kind":"maint","kind":"maint"}', None),
        (line({"kind": "evict", "op_id": op_id(3)}), op_id(3)),
        (b"\xff", None),
        (b"[]", None),
    ]
    for raw, named in bad:
        with pytest.raises(CommandError) as exc:
            parse_command(raw)
        assert exc.value.op_id == named, raw


def test_maint_frames_roundtrip_and_are_known_to_the_exec_decoder() -> None:
    ack = MaintAckFrame(op_id=op_id(1), feed_instance=INSTANCE, ts_us=5)
    counts = (
        ("match", 2),
        ("conflict", 1),
        ("uncached", 0),
        ("loaded", 0),
        ("already", 0),
        ("not_cached_guard", 0),
        ("unavailable", 0),
    )
    res = MaintResultFrame(
        op_id=op_id(1), feed_instance=INSTANCE, state="SUCCEEDED", summary="VERIFY d=3", counts=counts, ts_us=6
    )
    failed = MaintResultFrame(
        op_id=op_id(2), feed_instance=INSTANCE, state="FAILED", summary="x", counts=counts, ts_us=7, code="E_BUSY"
    )
    decoder = StdioFrameDecoder()
    assert decoder.feed(b"".join(encode_stdio_frame(f) for f in (ack, res, failed))) == [ack, res, failed]
    assert (decoder.rejected, decoder.unknown) == (0, 0)
    for broken in (
        {
            "kind": "maint_result",
            "op_id": op_id(1),
            "feed_instance": "i",
            "state": "RUNNING",
            "summary": "s",
            "counts": dict(counts),
            "ts_us": 1,
        },
        {
            "kind": "maint_result",
            "op_id": op_id(1),
            "feed_instance": "i",
            "state": "FAILED",
            "summary": "s",
            "counts": {"match": 1},
            "ts_us": 1,
        },
        {"kind": "maint_ack", "op_id": op_id(1), "ts_us": 1},
    ):
        with pytest.raises(WireError):
            decode_stdio_frame(json.dumps(broken).encode())


def test_control_writer_never_interleaves_frames() -> None:
    out = bytearray()

    async def slow_write(data: bytes) -> None:
        for byte in data:
            out.append(byte)
            await asyncio.sleep(0)

    async def scenario() -> None:
        writer = StdioControlWriter(slow_write)
        await asyncio.gather(*(writer.write(f"frame-{i}-{'x' * 50}\n".encode()) for i in range(5)))

    asyncio.run(scenario())
    assert sorted(bytes(out).splitlines()) == [f"frame-{i}-{'x' * 50}".encode() for i in range(5)]


# ---------------------------------------------------------------- VERIFY


def test_verify_compares_digests_and_changes_nothing() -> None:
    clock = FakeClock(t("09:00:00"))
    source = Gated()

    async def scenario() -> None:
        router = await populated(clock, source)
        frames = Frames()
        svc = service(router, frames, clock)
        store = router.history_service.store
        before = state_of(router, source)

        res = await run_one(svc, command(1))
        assert res is not None and res.state == "SUCCEEDED" and res.anchor_day is None
        assert [d.outcome for d in res.days] == ["MATCH"] * 3
        assert res.summary == "VERIFY d=3 m=3 c=0 u=0 x=0"
        after = state_of(router, source)
        assert after["upstream_calls"] > before["upstream_calls"]
        for key in ("lru", "digests", "recent_none", "recent_front", "guard", "staging", "prefix", "live"):
            assert after[key] == before[key], key

        # The vendor revised P: CONFLICT for P only, the cached block is untouched.
        cached_p = store.peek((SRC, SYM, "5m", "NONE", P))
        source.revise(P, "5m", "NONE", 123_400)
        res = await run_one(svc, command(2))
        assert res is not None and {d.day: d.outcome for d in res.days} == {D2: "MATCH", D1: "MATCH", P: "CONFLICT"}
        conflict = res.days[-1]
        assert cached_p is not None and conflict.cached_digest == cached_p.digest().hex() != conflict.upstream_digest
        assert store.peek((SRC, SYM, "5m", "NONE", P)) is cached_p

        # Evicted days compare against the digest they left; never-loaded days are UNCACHED.
        store._make_room(store.max_rows, keep=("x", "x", "x", "x"))
        res = await run_one(svc, command(3, period="1d"))
        assert res is not None and [d.outcome for d in res.days] == ["MATCH"] * 3
        res = await run_one(svc, command(4, period="60m"))
        assert res is not None and [d.outcome for d in res.days] == ["UNCACHED"] * 3

        # An upstream failure marks the chunk's days UNAVAILABLE and the operation still succeeds.
        source.fail.add(SYM)
        res = await run_one(svc, command(5))
        assert res is not None and res.state == "SUCCEEDED"
        assert {(d.outcome, d.code) for d in res.days} == {("UNAVAILABLE", "E_HISTORY_UNAVAILABLE")}

    asyncio.run(scenario())


# ---------------------------------------------------------------- PREFETCH


def test_prefetch_loads_like_a_read_through_but_never_marks_recent_reads() -> None:
    clock = FakeClock(t("09:00:00"))
    source = Gated()

    async def scenario() -> None:
        router = await populated(clock, source)
        hs = router.history_service
        store = hs.store
        frames = Frames()
        svc = service(router, frames, clock)
        recent = (dict(hs._recent_none), dict(hs._recent_front))

        res = await run_one(svc, command(1, op="PREFETCH", period="60m"))
        assert res is not None and [d.outcome for d in res.days] == ["LOADED"] * 3
        loaded = store.peek((SRC, SYM, "60m", "NONE", P))
        assert loaded is not None
        # The same block a strategy read-through stores (same digest rule), nothing registered as recently read.
        series = (SRC, SYM, "60m", "NONE")
        assert store.series_stats(series) is not None and (dict(hs._recent_none), dict(hs._recent_front)) == recent

        lru = list(store._series)
        res = await run_one(svc, command(2, op="PREFETCH", period="60m"))
        assert res is not None and [d.outcome for d in res.days] == ["ALREADY"] * 3
        assert list(store._series) == lru  # already-cached days are not touched

        # A revised day conflicts and is skipped; the other days still load.
        store._make_room(store.max_rows, keep=("x", "x", "x", "x"))
        source.revise(P, "60m", "NONE", 77_700)
        res = await run_one(svc, command(3, op="PREFETCH", period="60m"))
        assert res is not None and res.state == "SUCCEEDED"
        assert {d.day: d.outcome for d in res.days} == {D2: "LOADED", D1: "LOADED", P: "CONFLICT"}
        assert store.peek((SRC, SYM, "60m", "NONE", P)) is None

    asyncio.run(scenario())


def test_prefetch_stops_when_the_store_is_full_and_runs_the_anchor_guard() -> None:
    clock = FakeClock(t("09:00:00"))

    async def full() -> None:
        # Room for one 60m day (4 rows) but not two of the same series: the second day cannot be stored.
        source = Gated()
        router = SourceRouter(calendar=CAL, clock=clock, history_config=HistoryConfig(history_max_rows=5))
        router.register_source(source, make_active=True)  # type: ignore[arg-type]
        frames = Frames()
        res = await run_one(service(router, frames, clock), command(1, op="PREFETCH", period="60m"))
        assert res is not None and res.state == "FAILED" and res.code == "E_CAPACITY"
        assert [(d.day, d.outcome) for d in res.days] == [(D2, "LOADED")]  # what was stored stays visible
        assert [r.code for r in frames.results()] == ["E_CAPACITY"]

    asyncio.run(full())

    async def guarded(prev_close: int) -> tuple[DataMaintResultView | None, SourceRouter]:
        source = Gated()
        router = SourceRouter(calendar=CAL, clock=FakeClock(t("09:00:00")), history_config=HistoryConfig())
        router.register_source(source, make_active=True)  # type: ignore[arg-type]
        await router.subscribe_signal_quotes([SYM])
        await router.ingest_quote(quote("09:30:30", 90_000, 100, prev_close=prev_close))
        router.history_service.store.put(
            DayBlock(
                source_id=SRC,
                symbol=SYM,
                period="1d",
                adjust_mode="FRONT_RATIO",
                day=D1,
                rows=tuple(bars(SYM, D1, "1d", 90_000)),
                gaps=(),
                anchor_day=D,
            )
        )
        svc = MaintService(router, feed_instance=INSTANCE, clock=router.clock, write=Frames().write)
        res = await run_one(svc, command(1, op="PREFETCH", period="5m", adjust_mode="FRONT_RATIO"))
        return res, router

    res, router = asyncio.run(guarded(90_000))
    assert res is not None and res.state == "SUCCEEDED" and res.anchor_day == D
    assert [d.outcome for d in res.days] == ["LOADED"] * 3
    assert router.history_service.guard_state(SRC, SYM) == "VERIFIED"
    res, router = asyncio.run(guarded(80_000))
    assert res is not None and (res.state, res.code) == ("FAILED", "E_HISTORY_UNAVAILABLE")
    assert not router.history_service.store.has_front(SRC, SYM)  # the wrong-anchor blocks were cleared


# ---------------------------------------------------------------- the executor


def test_admission_errors_are_reported_as_failed_results() -> None:
    clock = FakeClock(t("09:00:00"))

    async def scenario() -> None:
        router = await populated(clock, Gated())
        frames = Frames()
        svc = service(router, frames, clock)
        cases = [
            (command(1, source_id="other_src"), "E_NOT_BOUND_SOURCE"),
            (command(2, end_day=D), "E_BAD_REQUEST"),
            (command(3, period="15m"), "E_UNSUPPORTED"),
        ]
        for raw, code in cases:
            res = await run_one(svc, raw)
            assert res is not None and (res.state, res.code, res.days) == ("FAILED", code, ()), code
        decoded = frames.decoded()
        assert [type(f).__name__ for f in decoded] == ["MaintAckFrame", "MaintResultFrame"] * 3
        assert [f.code for f in frames.results()] == [code for _, code in cases]

    asyncio.run(scenario())


def test_heavy_gate_sources_refuse_maintenance_during_the_session() -> None:
    clock = FakeClock(t("10:00:00"))
    source = Gated()
    source.caps = lambda: msgspec.structs.replace(Source.caps(source), heavy_gate=True)  # type: ignore[method-assign]

    async def scenario() -> list[str | None]:
        router = SourceRouter(calendar=CAL, clock=clock)
        router.register_source(source, make_active=True, is_external=False)  # type: ignore[arg-type]
        svc = service(router, Frames(), clock)
        codes = []
        for i, hms in enumerate(("09:14:59", "09:15:00", "15:29:59", "15:30:00")):
            clock.t = t(hms)
            res = await run_one(svc, command(i + 1, period="1d"))
            assert res is not None
            codes.append(res.code)
        return codes

    assert asyncio.run(scenario()) == [None, "E_MAINT_WINDOW", "E_MAINT_WINDOW", None]


def test_queue_busy_duplicates_bad_lines_and_the_result_ring() -> None:
    clock = FakeClock(t("09:00:00"))

    async def scenario() -> None:
        source = Gated()
        router = await populated(clock, source)
        frames = Frames()
        svc = service(router, frames, clock, queue_depth=1, ring_size=2)
        svc.submit_line(line(command(1)))
        svc.submit_line(line(command(1)))  # already queued: ignored
        svc.submit_line(line(command(2)))  # queue full
        svc.submit_line(line(command(3, op="EVICT")))  # malformed but names its op
        svc.submit_line(b'{"kind":"maint"')  # malformed, anonymous
        await asyncio.sleep(0)
        assert [(r.op_id, r.code) for r in frames.results()] == [(op_id(2), "E_BUSY"), (op_id(3), "E_BAD_REQUEST")]
        assert svc.rejected_lines == 2

        stop = asyncio.Event()
        runner = asyncio.ensure_future(svc.run(stop))
        while svc.result(op_id(1)) is None or svc.result(op_id(1)).state == "RUNNING":  # type: ignore[union-attr]
            await asyncio.sleep(0.01)
        calls = router.history_service.loader.upstream_calls
        svc.submit_line(line(command(1)))  # finished op: answered again, not executed again
        await asyncio.sleep(0.05)
        assert router.history_service.loader.upstream_calls == calls
        assert [r.op_id for r in frames.results()][-2:] == [op_id(1), op_id(1)]
        for n in (4, 5):  # one at a time: the queue holds a single command
            svc.submit_line(line(command(n)))
            while svc.result(op_id(n)) is None or svc.result(op_id(n)).state == "RUNNING":  # type: ignore[union-attr]
                await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(runner, 2)
        assert svc.result(op_id(1)) is None and svc.result(op_id(4)) is not None  # ring of two
        assert [b.op_id for b in svc.recent()] == [op_id(5), op_id(4)]

        ctx = InspectContext(
            router=router,
            feed_instance=INSTANCE,
            run_id="1:1",
            current_seq=0,
            t_cut_us=0,
            isolated_conns=0,
            now_us=clock.t,
            maint=svc,
        )
        key, body = handle(ctx, "maint_result_req", {"feed_instance": INSTANCE, "op_id": op_id(5)})
        assert key == "result" and msgspec.convert(body, DataMaintResultView, strict=True).op_id == op_id(5)
        _, summary = handle(ctx, "inspect_summary_req", {"feed_instance": INSTANCE})
        got = msgspec.convert(summary, DataInspectSummary, strict=True)
        assert got.maint_ops == ("VERIFY", "PREFETCH") and got.maint_active is None
        assert [b.op_id for b in got.maint_recent] == [op_id(5), op_id(4)]

    asyncio.run(scenario())


def _long_calendar() -> TradingCalendar:
    days = [f"202612{d:02d}" for d in range(1, 16) if d not in (5, 6, 12, 13)]
    return TradingCalendar(market="CN_A", days=(*days, D, "20261217"))


def test_cancel_takes_effect_between_chunks_without_cancelling_the_upstream_call() -> None:
    clock = FakeClock(t("09:00:00"))

    async def scenario() -> None:
        source = Gated()
        source.data[("NONE", "5m")] += [b for day in _long_calendar().days[:8] for b in bars(SYM, day, "5m", 100_000)]
        router = SourceRouter(
            calendar=_long_calendar(),
            clock=clock,
            history_config=HistoryConfig(loader=LoaderLimits(max_minute_days=2)),
        )
        router.register_source(source, make_active=True)  # type: ignore[arg-type]
        frames = Frames()
        svc = service(router, frames, clock)
        source.gate = asyncio.Event()
        cmd = parse_command(line(command(1, start_day="20261201", end_day="20261211")))
        assert isinstance(cmd, MaintCommand)
        task = asyncio.ensure_future(svc.execute(cmd))
        await source.entered.wait()
        assert svc.active_op_id == op_id(1)
        svc.submit_line(line({"kind": "maint_cancel", "op_id": op_id(1)}))
        source.gate.set()
        res = await asyncio.wait_for(task, 2)
        assert res is not None and (res.state, res.code) == ("FAILED", "E_CANCELLED")
        assert [d.outcome for d in res.days] == ["UNCACHED", "UNCACHED"]  # the first chunk finished normally
        assert len(source.requests) == 1

    asyncio.run(scenario())


def test_a_day_barrier_during_the_operation_fails_it() -> None:
    clock = FakeClock(t("15:40:00", P))

    async def scenario() -> None:
        source = Gated()
        router = SourceRouter(calendar=CAL, clock=clock)
        router.register_source(source, make_active=True)  # type: ignore[arg-type]
        svc = service(router, Frames(), clock)
        source.gate = asyncio.Event()
        cmd = parse_command(line(command(1, start_day=D2, end_day=D1)))
        assert isinstance(cmd, MaintCommand)
        task = asyncio.ensure_future(svc.execute(cmd))
        await source.entered.wait()
        clock.t = t("00:00:05", D)  # midnight: the read anchor moves from P to D
        source.gate.set()
        res = await asyncio.wait_for(task, 2)
        assert res is not None and (res.state, res.code) == ("FAILED", "E_SNAPSHOT_EXPIRED")

    asyncio.run(scenario())


# ---------------------------------------------------------------- qp data run wiring


def test_stdin_reader_hands_lines_to_the_loop_and_stops_at_eof() -> None:
    from qp_cli.commands.data import start_stdin_reader

    async def scenario() -> list[bytes]:
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        got: list[bytes] = []
        rfd, wfd = os.pipe()
        start_stdin_reader(loop, stop, got.append, fd=rfd)
        os.write(wfd, b"one\n" + b"x" * 5000 + b"\ntwo\n")
        os.close(wfd)
        await asyncio.wait_for(stop.wait(), 5)
        await asyncio.sleep(0)
        os.close(rfd)
        return got

    assert asyncio.run(scenario()) == [b"one", b"two"]


def test_a_command_for_another_instance_is_refused_before_touching_the_cache() -> None:
    clock = FakeClock(t("09:00:00"))

    async def scenario() -> None:
        source = Gated()
        router = SourceRouter(calendar=CAL, clock=clock)
        router.register_source(source, make_active=True)  # type: ignore[arg-type]
        frames = Frames()
        svc = service(router, frames, clock)
        for n, op in ((1, "PREFETCH"), (2, "VERIFY")):
            res = await run_one(svc, command(n, op=op, feed_instance="inst-before-restart"))
            assert res is not None and (res.state, res.code, res.days) == ("FAILED", "E_INSTANCE_MISMATCH", ())
        assert source.requests == [] and router.history_service.store.block_count == 0
        assert [r.code for r in frames.results()] == ["E_INSTANCE_MISMATCH"] * 2

    asyncio.run(scenario())


@pytest.mark.parametrize("op", ["VERIFY", "PREFETCH"])
def test_a_day_barrier_during_a_failing_upstream_call_fails_the_operation(op: str) -> None:
    clock = FakeClock(t("15:40:00", P))

    async def scenario() -> DataMaintResultView | None:
        source = Gated()
        source.fail.add(SYM)
        router = SourceRouter(calendar=CAL, clock=clock)
        router.register_source(source, make_active=True)  # type: ignore[arg-type]
        svc = service(router, Frames(), clock)
        source.gate = asyncio.Event()
        cmd = parse_command(line(command(1, op=op, start_day=D2, end_day=D1)))
        assert isinstance(cmd, MaintCommand)
        task = asyncio.ensure_future(svc.execute(cmd))
        await source.entered.wait()
        clock.t = t("00:00:05", D)  # the call fails only after midnight
        source.gate.set()
        return await asyncio.wait_for(task, 2)

    res = asyncio.run(scenario())
    assert res is not None and (res.state, res.code) == ("FAILED", "E_SNAPSHOT_EXPIRED")
    assert all(d.outcome != "UNAVAILABLE" for d in res.days)


def test_a_repeated_op_id_while_starting_is_acknowledged_not_queued() -> None:
    clock = FakeClock(t("09:00:00"))

    async def scenario() -> None:
        router = await populated(clock, Gated())
        frames = Frames()
        release = asyncio.Event()

        async def slow_write(data: bytes) -> None:
            await release.wait()
            await frames.write(data)

        svc = MaintService(router, feed_instance=INSTANCE, clock=clock, write=slow_write)
        cmd = parse_command(line(command(1)))
        assert isinstance(cmd, MaintCommand)
        task = asyncio.ensure_future(svc.execute(cmd))
        await asyncio.sleep(0)
        assert svc.active_op_id == op_id(1) and svc.result(op_id(1)) is None  # still sending its ack
        svc.submit_line(line(command(1)))
        assert svc._queue.empty()
        release.set()
        res = await asyncio.wait_for(task, 2)
        await asyncio.sleep(0.01)
        assert res is not None and res.state == "SUCCEEDED"
        kinds = [type(f).__name__ for f in frames.decoded()]
        assert kinds.count("MaintAckFrame") == 2 and kinds.count("MaintResultFrame") == 1

    asyncio.run(scenario())


def test_maintenance_never_disturbs_strategy_subscribers_or_their_bars() -> None:
    """VERIFY / PREFETCH (including a vendor revision) leave a subscribed strategy's link and reads untouched."""
    from qp_contracts.model.trigger import FeedStatus, WindowClose
    from qp_data.client import TcpDataClient
    from qp_data.service import DataFeedServer

    clock = FakeClock(t("09:00:00"))
    source = Gated()
    statuses: list[FeedStatus] = []

    async def on_close(wc: WindowClose) -> None:
        return None

    async def on_status(fs: FeedStatus) -> None:
        statuses.append(fs)

    async def scenario() -> None:
        router = await populated(clock, source)
        server = DataFeedServer(router=router, clock=clock, feed_instance=INSTANCE, run_id="1:1")
        client = TcpDataClient(client_id="strat_m", now_us_fn=clock.now_us)
        await client.connect(await server.start(port=0), expected_instance=INSTANCE)
        try:
            await client.subscribe_windows(
                group_id="g1", symbols=[SYM], periods=["5m"], on_close=on_close, on_status=on_status
            )
            reads = (("5m", "NONE"), ("5m", "FRONT_RATIO"), ("1d", "NONE"))

            async def snapshot() -> list[bytes]:
                out = []
                for period, mode in reads:
                    batch = await client.fetch_bars(
                        feed_instance=INSTANCE, visible_seq=None, symbol=SYM, period=period, count=60, adjust_mode=mode
                    )
                    assert len(batch.columns["bar_start_us"]) > 1
                    out.append(msgspec.msgpack.encode(batch))
                return out

            before, gen = await snapshot(), router.generation
            svc = service(router, Frames(), clock)
            source.revise(P, "5m", "NONE", 123_400)
            res = [
                await run_one(svc, command(1)),
                await run_one(svc, command(2, op="PREFETCH", period="60m")),
                await run_one(svc, command(3, op="PREFETCH", period="5m", adjust_mode="FRONT_RATIO")),
            ]
            assert [r.state if r else None for r in res] == ["SUCCEEDED"] * 3
            assert res[0] is not None and {d.day: d.outcome for d in res[0].days}[P] == "CONFLICT"
            await asyncio.sleep(0.1)
            assert await snapshot() == before
            assert statuses == [] and router.generation == gen and client.feed_instance == INSTANCE
        finally:
            await client.close()
            await server.stop()

    asyncio.run(scenario())
