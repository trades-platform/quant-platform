"""History layer, day barrier, unified read path, anchor guard and the live TickFlow klines adapter."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import pytest
from msgspec.structs import replace as msgspec_replace

from qp_contracts.ids import Symbol, TradingDay
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.market import (
    Bar,
    BarBatch,
    DataStatusEvent,
    DividendFactor,
    DownloadJob,
    DownloadRequest,
    HistoryRequest,
    InstrumentMeta,
    Quote,
    TickBatch,
    TradingCalendar,
)
from qp_contracts.model.trigger import FeedStatus, WindowClose
from qp_contracts.rules import at_us, bar_windows
from qp_data.client import TcpDataClient
from qp_data.client.errors import DataClientError
from qp_data.service import DataFeedServer, SourceRouter
from qp_data.service.read_path import HistoryConfig
from qp_data.sources import DataSourceError, TickFlowConfig, TickFlowSource
from qp_data.store import DayBlock, HistoryStore, StoreError, build_bar_batch

P: TradingDay = "20261215"
D: TradingDay = "20261216"
NEXT: TradingDay = "20261217"
SYM: Symbol = "510880.SH"
CAL = TradingCalendar(market="CN_A", days=("20261211", "20261214", P, D, NEXT, "20261218"))
SRC = "vendor"


def t(hms: str, day: str = D) -> int:
    return at_us(day, hms)


class FakeClock:
    def __init__(self, now_us: int) -> None:
        self.t = now_us

    def now_us(self) -> int:
        return self.t


class _Sub:
    def close(self) -> None:
        pass


def caps(**kw: Any) -> DataCaps:
    base: dict[str, Any] = {
        "source_id": SRC,
        "roles": frozenset({"SIGNAL"}),
        "heavy_gate": False,
        "max_symbols_per_call": 50,
        "native_bar_periods": frozenset({"5m", "60m", "1d"}),
        "rollup_pairs": frozenset({("120m", "60m")}),
        "supported_adjust_modes": frozenset({"NONE", "FRONT_RATIO"}),
    }
    base.update(kw)
    return DataCaps(**base)


def day_bars(day: str, period: str, px: int, *, final: bool = True, skip: Sequence[str] = ()) -> list[Bar]:
    out: list[Bar] = []
    for start, end in bar_windows(day, period):
        if any(at_us(day, hms) == start for hms in skip):
            continue
        out.append(
            Bar(
                symbol=SYM,
                period=period,
                bar_start_us=start,
                bar_end_us=end,
                open_e4=px,
                high_e4=px,
                low_e4=px,
                close_e4=px,
                volume=10,
                amount_e4=10 * px,
                source=SRC,
                src_gen=1,
                derivation="NATIVE",
                final=final,
            )
        )
    return out


class HistorySource:
    """Upstream with adjusted history per (adjust_mode, period); records every request."""

    def __init__(self, data: dict[tuple[str, str], list[Bar]], *, caps_: DataCaps | None = None) -> None:
        self.data = data
        self._caps = caps_ or caps()
        self.requests: list[HistoryRequest] = []
        self.factors: tuple[DividendFactor, ...] = ()
        self.gate: asyncio.Event | None = None

    def caps(self) -> DataCaps:
        return self._caps

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        self.requests.append(req)
        if self.gate is not None:
            await self.gate.wait()
        rows = [
            b
            for b in self.data.get((req.adjust_mode, req.period), [])
            if b.symbol == req.symbols[0] and req.start_us <= b.bar_start_us < req.end_us
        ]
        anchored = req.adjust_mode in ("FRONT", "FRONT_RATIO")
        return build_bar_batch(
            req.symbols[0], req.period, rows, adjust_mode=req.adjust_mode, anchor_day=D if anchored else None
        )

    async def subscribe_quotes(self, symbols: Sequence[Symbol], on_quote: Callable[[Quote], Awaitable[None]]) -> _Sub:
        return _Sub()

    async def dividend_factors(
        self, *, symbols: Sequence[Symbol], start_day: TradingDay, end_day: TradingDay
    ) -> tuple[DividendFactor, ...]:
        return self.factors

    async def calendar(self, *, market: str) -> TradingCalendar:
        raise NotImplementedError

    async def instrument(self, *, symbol: Symbol) -> InstrumentMeta:
        raise NotImplementedError

    async def snapshot(self, *, symbols: Sequence[Symbol]) -> tuple[Quote, ...]:
        raise NotImplementedError

    async def download_history(self, req: DownloadRequest) -> DownloadJob:
        raise NotImplementedError

    async def download_status(self, *, job_id: str) -> DownloadJob:
        raise NotImplementedError

    async def close(self) -> None:
        pass


def market() -> dict[tuple[str, str], list[Bar]]:
    """P closes at 10.00 unadjusted; D pays 1.00, so the source's FRONT_RATIO history of P reads 9.00."""
    data: dict[tuple[str, str], list[Bar]] = {}
    for period in ("5m", "60m", "1d"):
        data[("NONE", period)] = day_bars("20261214", period, 100_000) + day_bars(P, period, 100_000)
        data[("FRONT_RATIO", period)] = day_bars("20261214", period, 90_000) + day_bars(P, period, 90_000)
    return data


def quote(hms: str, px: int, vol: int, *, prev_close: int | None = None, day: str = D) -> Quote:
    ms = t(hms, day) // 1000
    return Quote(
        symbol=SYM,
        exch_ts_ms=ms,
        recv_us=ms * 1000,
        last_e4=px,
        volume=vol,
        amount_e4=vol * px,
        prev_close_e4=prev_close,
        source=SRC,
        src_gen=1,
    )


def make_router(clock: FakeClock, source: HistorySource, **cfg: Any) -> SourceRouter:
    router = SourceRouter(calendar=CAL, clock=clock, history_config=HistoryConfig(**cfg))
    router.register_source(source, make_active=True)
    return router


async def live_morning(router: SourceRouter, clock: FakeClock, *, prev_close: int | None = 90_000) -> int:
    """Observe SYM pre-open, trade at 9.00 until 10:00 and publish the seals at seq 1..30; returns the last seq."""
    await router.subscribe_signal_quotes([SYM])
    await router.ingest_quote(quote("09:30:30", 90_000, 100, prev_close=prev_close))
    await router.ingest_quote(quote("09:50:00", 90_000, 300))
    clock.t = t("10:00:03")
    seq = 0
    for sw in router.aggregator.check_deadline_seals(clock.t):
        seq += 1
        router.publish_sealed(sw, publish_seq=seq)
    return seq


async def read(router: SourceRouter, **kw: Any) -> BarBatch:
    defaults: dict[str, Any] = {"symbol": SYM, "t_us": router.clock.now_us(), "max_seq": None, "gen": router.generation}
    return await router.history_service.read(**{**defaults, **kw})


# ---------------------------------------------------------------- three-segment stitch


def test_three_segment_stitch_none_and_front_ratio_with_anchor_day() -> None:
    clock = FakeClock(t("09:00:00"))
    source = HistorySource(market())
    router = make_router(clock, source)

    async def scenario() -> None:
        await live_morning(router, clock)
        rng = {"start_us": t("09:30:00", P), "end_us": t("10:00:00")}
        none = await read(router, period="5m", adjust_mode="NONE", **rng)
        fr = await read(router, period="5m", adjust_mode="FRONT_RATIO", **rng)
        p_rows = len(bar_windows(P, "5m"))
        assert none.adjust_mode == "NONE" and none.anchor_day is None
        assert fr.adjust_mode == "FRONT_RATIO" and fr.anchor_day == D
        assert none.columns["close_e4"][:p_rows] == (100_000,) * p_rows
        assert fr.columns["close_e4"][:p_rows] == (90_000,) * p_rows
        # D is served from Live(D) unadjusted for both modes: FRONT_RATIO's factor on D is 1.0.
        # (09:30-09:35 and 09:50-09:55 traded; the other windows have no bar)
        assert none.columns["close_e4"][p_rows:] == fr.columns["close_e4"][p_rows:] == (90_000,) * 2
        assert none.columns["bar_start_us"] == fr.columns["bar_start_us"]
        # bars(count) and history() agree on the overlap; derivations differ, sources do not (single source ok).
        tail = await read(router, period="5m", adjust_mode="FRONT_RATIO", count=10, require_single_source=True)
        assert tail.columns["bar_start_us"] == fr.columns["bar_start_us"][-10:]
        assert tail.columns["close_e4"] == fr.columns["close_e4"][-10:]
        assert set(tail.derivations) == {"NATIVE", "AGGREGATED"} and tail.anchor_day == D
        # Live rows only: no history needed, so no upstream call for a short count.
        calls = len(source.requests)
        assert len((await read(router, period="5m", adjust_mode="NONE", count=2)).sources) == 2
        assert len(source.requests) == calls

    asyncio.run(scenario())


def test_admission_order_and_m1_ceiling() -> None:
    clock = FakeClock(t("09:00:00"))

    async def code(router: SourceRouter, **kw: Any) -> str:
        with pytest.raises(DataSourceError) as exc:
            await read(router, **kw)
        return exc.value.code

    async def scenario() -> None:
        wide = HistorySource(
            market(), caps_=caps(supported_adjust_modes=frozenset({"NONE", "FRONT_RATIO", "BACK_RATIO"}))
        )
        router = make_router(clock, wide)
        await live_morning(router, clock)
        hist = {"start_us": t("09:30:00", P), "end_us": t("15:00:00", P)}
        assert await code(router, period="5m", adjust_mode="BACK_RATIO", **hist) == "E_ADJUST_UNSUPPORTED"
        assert await code(router, period="5m", adjust_mode="FRONT", **hist) == "E_ADJUST_UNSUPPORTED"
        assert await code(router, period="15m", adjust_mode="NONE", **hist) == "E_UNSUPPORTED"

        # The period capability alone admits history: cross-day bars(count) and history() are served.
        plain = HistorySource(market(), caps_=caps())
        router2 = make_router(FakeClock(t("09:00:00")), plain)
        await live_morning(router2, router2.clock)  # type: ignore[arg-type]
        assert await code(router2, period="15m", adjust_mode="NONE", **hist) == "E_UNSUPPORTED"
        crossed = await read(router2, period="5m", adjust_mode="NONE", count=50)
        assert len(crossed.columns["bar_start_us"]) == 50 and crossed.columns["bar_start_us"][0] < t("00:00:00")
        ranged = await read(router2, period="5m", adjust_mode="NONE", **hist)
        assert ranged.columns["close_e4"] == (100_000,) * len(bar_windows(P, "5m"))
        assert plain.requests

    asyncio.run(scenario())


def test_rollup_120m_from_60m_keeps_the_adjust_mode_and_gaps_untiled_windows() -> None:
    data = market()
    data[("FRONT_RATIO", "60m")] = day_bars(P, "60m", 90_000, skip=("13:00:00",))
    source = HistorySource(data)
    clock = FakeClock(t("09:00:00"))
    router = make_router(clock, source)

    async def scenario() -> None:
        await live_morning(router, clock)
        batch = await read(
            router, period="120m", adjust_mode="FRONT_RATIO", start_us=t("09:30:00", P), end_us=t("15:00:00", P)
        )
        assert [(r.period, r.adjust_mode) for r in source.requests if r.period != "1d"] == [("60m", "FRONT_RATIO")]
        assert batch.columns["bar_start_us"] == (t("09:30:00", P),)
        assert batch.columns["close_e4"] == (90_000,) and batch.derivations == ("AGGREGATED",)
        assert (t("13:00:00", P), t("15:00:00", P)) in batch.gaps

    asyncio.run(scenario())


# ---------------------------------------------------------------- day prefix


def test_day_prefix_is_frozen_by_the_snapshot_and_refused_when_unfinalised() -> None:
    data = market()
    data[("NONE", "5m")] += day_bars(D, "5m", 91_000)[:6]  # 09:30..10:00 finalised upstream
    source = HistorySource(data)
    clock = FakeClock(t("10:02:00"))  # qp-data starts mid-session
    router = make_router(clock, source)

    async def scenario() -> None:
        await router.subscribe_signal_quotes([SYM])
        await router.ingest_quote(quote("10:02:30", 91_000, 5000, prev_close=90_000))
        clock.t = t("10:05:03")
        for sw in router.aggregator.check_deadline_seals(clock.t):
            router.publish_sealed(sw, publish_seq=1)
        rng = {"start_us": t("09:30:00"), "end_us": t("10:30:00")}
        first = await read(router, period="5m", adjust_mode="NONE", t_us=t("10:05:00"), max_seq=1, **rng)
        # cut = min(T(s), takeover 10:02): prefix 09:30..10:00, then the straddling window is a gap.
        assert first.columns["bar_end_us"] == tuple(
            t(h) for h in ("09:35:00", "09:40:00", "09:45:00", "09:50:00", "09:55:00", "10:00:00")
        )
        assert (t("10:00:00"), t("10:05:00")) in first.gaps
        clock.t = t("10:20:00")  # wall clock moves on; the same snapshot reads the same rows
        again = await read(router, period="5m", adjust_mode="NONE", t_us=t("10:05:00"), max_seq=1, **rng)
        assert again.columns == first.columns and again.gaps == first.gaps

        bad = market()
        bad[("NONE", "5m")] += day_bars(D, "5m", 91_000, final=False)[:6]
        router2 = make_router(FakeClock(t("10:02:00")), HistorySource(bad))
        await router2.subscribe_signal_quotes([SYM])
        with pytest.raises(DataSourceError) as exc:
            await read(router2, period="5m", adjust_mode="NONE", t_us=t("10:05:00"), **rng)
        assert exc.value.code == "E_HISTORY_UNAVAILABLE"

    asyncio.run(scenario())


# ---------------------------------------------------------------- anchor guard


def test_anchor_guard_mismatch_clears_front_and_refuses() -> None:
    clock = FakeClock(t("09:00:00"))
    source = HistorySource(market())
    router = make_router(clock, source)
    svc = router.history_service
    hist = {"start_us": t("09:30:00", P), "end_us": t("15:00:00", P)}

    async def scenario() -> None:
        await live_morning(router, clock, prev_close=95_000)  # quote says P closed at 9.50 on D's basis
        with pytest.raises(DataSourceError) as exc:
            await read(router, period="5m", adjust_mode="FRONT_RATIO", **hist)
        assert exc.value.code == "E_HISTORY_UNAVAILABLE"
        assert not svc.store.has_front(SRC, SYM) and svc.guard_failures == 1
        # Unadjusted reads are unaffected; nothing falls back to NONE for FRONT_RATIO.
        assert (await read(router, period="5m", adjust_mode="NONE", **hist)).columns["close_e4"][0] == 100_000

    asyncio.run(scenario())


def test_anchor_guard_before_first_quote_then_quote_mismatch() -> None:
    clock = FakeClock(t("08:50:00"))
    source = HistorySource(market())
    router = make_router(clock, source)
    svc = router.history_service
    hist = {"start_us": t("09:30:00", P), "end_us": t("15:00:00", P)}

    async def scenario() -> None:
        # An ex-date today and no quote yet: served, but never cached.
        source.factors = (DividendFactor(symbol=SYM, ex_date=D, factor_e8=110_000_000, source=SRC),)
        first = await read(router, period="5m", adjust_mode="FRONT_RATIO", **hist)
        assert first.anchor_day == D and not svc.store.has_front(SRC, SYM)
        # No pending ex-date: provisionally verified and cached.
        source.factors = ()
        await read(router, period="5m", adjust_mode="FRONT_RATIO", **hist)
        assert svc.store.has_front(SRC, SYM)
        # The first quote disagrees with the cached P close: every FRONT* block of the symbol goes, reads refuse.
        await router.subscribe_signal_quotes([SYM])
        await router.ingest_quote(quote("09:25:00", 99_000, 0, prev_close=95_000))
        assert not svc.store.has_front(SRC, SYM)
        with pytest.raises(DataSourceError) as exc:
            await read(router, period="5m", adjust_mode="FRONT_RATIO", **hist)
        assert exc.value.code == "E_HISTORY_UNAVAILABLE"

    asyncio.run(scenario())


# ---------------------------------------------------------------- store: eviction, conflict, capacity


def test_none_eviction_digest_conflict_and_capacity() -> None:
    clock = FakeClock(t("09:00:00"))
    source = HistorySource(market())
    rows_per_day = len(bar_windows(P, "5m"))
    router = make_router(clock, source, history_max_rows=rows_per_day)
    one_day = {"start_us": t("09:30:00", P), "end_us": t("15:00:00", P)}

    async def scenario() -> None:
        await live_morning(router, clock)
        await read(router, period="5m", adjust_mode="NONE", **one_day)
        await read(router, period="60m", adjust_mode="NONE", **one_day)  # evicts the 5m series, keeps its digest
        assert router.history_service.store.digest_count == 1
        source.data[("NONE", "5m")] = day_bars("20261214", "5m", 100_000) + day_bars(P, "5m", 101_000)
        with pytest.raises(DataSourceError) as exc:
            await read(router, period="5m", adjust_mode="NONE", **one_day)
        assert exc.value.code == "E_HISTORY_CONFLICT"

        tight = make_router(
            FakeClock(t("09:00:00")), HistorySource(market()), history_max_rows=rows_per_day, max_digests=1
        )
        await live_morning(tight, tight.clock)  # type: ignore[arg-type]
        await read(tight, period="5m", adjust_mode="NONE", **one_day)
        await read(tight, period="60m", adjust_mode="NONE", **one_day)
        # Room is needed again, but evicting the 60m series would overflow the one-entry digest table.
        with pytest.raises(DataSourceError) as cap:
            await read(
                tight,
                period="5m",
                adjust_mode="NONE",
                start_us=t("09:30:00", "20261214"),
                end_us=t("15:00:00", "20261214"),
            )
        assert cap.value.code == "E_CAPACITY"

    asyncio.run(scenario())


# ---------------------------------------------------------------- day barrier


def test_post_close_stage_needs_only_the_period_capability() -> None:
    clock = FakeClock(t("09:00:00"))
    data = market()
    data[("NONE", "5m")] += day_bars(D, "5m", 92_000)
    router = make_router(clock, HistorySource(data, caps_=caps()))
    svc = router.history_service

    async def scenario() -> None:
        await live_morning(router, clock)
        await read(router, period="5m", adjust_mode="NONE", count=50)
        clock.t = t("15:31:00")
        assert await svc.post_close_stage(router.generation) == 1
        assert (SRC, SYM, "5m", "NONE", D) in svc.staged()

    asyncio.run(scenario())


def test_roll_drops_live_promotes_staging_and_clears_front_without_false_conflicts() -> None:
    clock = FakeClock(t("09:00:00"))
    data = market()
    data[("NONE", "5m")] += day_bars(D, "5m", 92_000)
    source = HistorySource(data)
    router = make_router(clock, source, history_max_rows=10_000)
    svc = router.history_service
    p_rng = {"start_us": t("09:30:00", P), "end_us": t("15:00:00", P)}

    async def scenario() -> None:
        await live_morning(router, clock)
        await read(router, period="5m", adjust_mode="FRONT_RATIO", **p_rng)
        await read(router, period="5m", adjust_mode="NONE", **p_rng)
        assert svc.store.has_front(SRC, SYM)
        # Post-close: stage D's finalised unadjusted block; it stays invisible until the barrier.
        clock.t = t("15:31:00")
        assert await svc.post_close_stage(router.generation) == 1
        assert svc.store.get((SRC, SYM, "5m", "NONE", D)) is None
        before = router.generation

        clock.t = t("00:00:01", NEXT)
        assert router.ensure_day() == NEXT and router.generation != before
        assert router.cache.visible(SYM, "5m", None) == ([], [])  # Live(P) dropped
        promoted = svc.store.get((SRC, SYM, "5m", "NONE", D))
        assert promoted is not None and promoted.rows[0].close_e4 == 92_000 and svc.promoted == 1
        assert not svc.store.has_front(SRC, SYM) and svc.staged() == {}
        # New basis after the barrier (D's dividend now part of the history): no false conflict.
        source.data[("FRONT_RATIO", "5m")] = day_bars(P, "5m", 85_000) + day_bars(D, "5m", 87_000)
        await router.subscribe_signal_quotes([SYM])
        await router.ingest_quote(quote("09:30:10", 87_000, 10, prev_close=87_000, day=NEXT))
        reread = await read(
            router, period="5m", adjust_mode="FRONT_RATIO", start_us=t("09:30:00", P), end_us=t("15:00:00", D)
        )
        assert reread.anchor_day == NEXT and set(reread.columns["close_e4"]) == {85_000, 87_000}

    asyncio.run(scenario())


def test_async_read_crossing_midnight_expires() -> None:
    clock = FakeClock(t("23:59:59"))
    source = HistorySource(market())
    router = make_router(clock, source)
    source.gate = asyncio.Event()

    async def scenario() -> None:
        gen = router.generation
        task = asyncio.create_task(
            read(router, period="5m", adjust_mode="NONE", gen=gen, start_us=t("09:30:00", P), end_us=t("15:00:00", P))
        )
        await asyncio.sleep(0.01)
        clock.t = t("00:00:01", NEXT)  # nothing runs the barrier before the upstream answer returns
        source.gate.set()
        with pytest.raises(DataSourceError) as exc:
            await task
        assert exc.value.code == "E_SNAPSHOT_EXPIRED"
        assert router.day == NEXT

    asyncio.run(scenario())


def test_epoch_seq_watermark_snapshot_expiry_and_recovered_order() -> None:
    clock = FakeClock(t("14:58:00"))
    source = HistorySource(market())
    router = make_router(clock, source)
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-epoch")
    client = TcpDataClient(client_id="strat_epoch", now_us_fn=clock.now_us)
    seen_upto: list[int] = []

    async def on_status(fs: FeedStatus) -> None:
        if fs.event.kind == "RECOVERED":
            seen_upto.append(client.delivered_upto)

    async def on_close(wc: WindowClose) -> None:
        return None

    async def scenario() -> None:
        addr = await server.start(host="127.0.0.1", port=0)
        await client.connect(addr, expected_instance="inst-epoch")
        try:
            await client.subscribe_windows(
                group_id="g", symbols=[SYM], periods=["1d"], on_close=on_close, on_status=on_status
            )
            await server.seal_due_deadline(t("15:00:03"))
            await asyncio.sleep(0.05)
            last_day_seq = client.delivered_upto
            assert last_day_seq == server.current_seq
            old_snap = client.snapshot()

            clock.t = t("00:00:05", NEXT)
            router.ensure_day()
            epoch = server.epoch_seq
            assert epoch == last_day_seq + 1 and server.current_seq == epoch
            # The epoch seq carries no window: it inherits the market time of the previous seq.
            assert server._t_of(epoch) == server._t_of(last_day_seq) == t("15:00:00")
            with pytest.raises(DataClientError) as exc:
                await old_snap.bars(symbol=SYM, period="5m", count=1)
            assert exc.value.code == "E_SNAPSHOT_EXPIRED"

            # RECOVERED is preceded by a watermark that already includes epoch_seq(D).
            await router._broadcast_status(
                [DataStatusEvent(kind="RECOVERED", source=SRC, src_gen=1, ts_us=clock.t, symbols=(SYM,))]
            )
            await asyncio.sleep(0.05)
            assert seen_upto == [epoch]
            fresh = client.snapshot()
            assert fresh.visible_seq == epoch
            assert (await fresh.bars(symbol=SYM, period="5m", count=1)).sources == ()

            late = TcpDataClient(client_id="late", now_us_fn=clock.now_us)
            await late.connect(addr, expected_instance="inst-epoch")
            assert late.delivered_upto == epoch
            await late.close()
        finally:
            await client.close()
            await server.stop()

    asyncio.run(scenario())


# ---------------------------------------------------------------- TickFlow live klines API


class Transport:
    def __init__(self, routes: Mapping[str, Any]) -> None:
        self.routes = dict(routes)
        self.calls: list[tuple[str, dict[str, str]]] = []

    async def get_json(self, path: str, params: Mapping[str, str]) -> dict[str, Any]:
        self.calls.append((path, dict(params)))
        route = self.routes[path]
        return route(params) if callable(route) else route


def klines(day: str, period: str, closes: Sequence[str], *, starts: Sequence[str] | None = None) -> dict[str, Any]:
    if period == "1d":
        stamps = [at_us(day, "00:00:00") // 1000]
    else:
        wins = bar_windows(day, period)
        chosen = [at_us(day, s) for s in starts] if starts is not None else [s for s, _ in wins][: len(closes)]
        stamps = [s // 1000 for s in chosen]
    return {
        "data": {
            "timestamp": stamps,
            "open": list(closes),
            "high": list(closes),
            "low": list(closes),
            "close": list(closes),
            "volume": [100] * len(closes),
            "amount": ["1234.5"] * len(closes),
        }
    }


def tf(routes: Mapping[str, Any], now: int, **cfg: Any) -> tuple[TickFlowSource, Transport]:
    transport = Transport(routes)
    return TickFlowSource(TickFlowConfig(**cfg), transport=transport, now_us_fn=lambda: now), transport


def test_tickflow_klines_columnar_adjust_and_strict_numbers() -> None:
    now = t("16:00:00", P)

    async def hist(src: TickFlowSource, period: str, mode: str = "NONE", day: str = P) -> BarBatch:
        out = await src.history(
            HistoryRequest(
                symbols=(SYM,),
                period=period,
                start_us=t("00:00:00", day),
                end_us=t("23:59:59", day),
                adjust_mode=mode,  # type: ignore[arg-type]
            )
        )
        assert isinstance(out, BarBatch)
        return out

    async def scenario() -> None:
        src, transport = tf({"v1/klines": klines(P, "5m", ["3.27823", "3.27825"])}, now)
        fr = await hist(src, "5m", "FRONT_RATIO")
        assert transport.calls[-1][1]["adjust"] == "forward" and transport.calls[-1][1]["count"] == "10000"
        assert fr.columns["close_e4"] == (32_782, 32_783) and fr.adjust_mode == "FRONT_RATIO"
        assert fr.columns["bar_end_us"] == (t("09:35:00", P), t("09:40:00", P))
        assert fr.columns["amount_e4"] == (12_345_000, 12_345_000)

        daily, _ = tf({"v1/klines": klines(P, "1d", ["3.43"])}, now)
        d1 = await hist(daily, "1d")
        assert d1.columns["bar_start_us"] == (t("09:30:00", P),) and d1.columns["bar_end_us"] == (t("15:00:00", P),)
        assert transport.calls[-1][1]["adjust"] == "forward"

        bad_cases: list[tuple[dict[str, Any], str, str]] = [
            ({"code": 0}, "NONE", "E_BAD_DATA"),  # no data object: a failed load, not empty
            (klines(P, "5m", ["3.27823"]), "NONE", "E_BAD_DATA"),  # raw price beyond 4 places
            (klines(P, "5m", ["0"]), "FRONT_RATIO", "E_ADJUST_RANGE"),
            (klines(P, "5m", ["-1.2"]), "NONE", "E_BAD_DATA"),
            (klines(P, "5m", ["3.2"], starts=["09:31:00"]), "NONE", "E_BAD_DATA"),  # not a window start
            (klines(P, "5m", ["3.2", "3.3"], starts=["09:35:00", "09:30:00"]), "NONE", "E_BAD_DATA"),
        ]
        nan = klines(P, "5m", ["3.2"])
        nan["data"]["close"] = [float("nan")]
        bad_cases.append((nan, "NONE", "E_BAD_DATA"))
        short = klines(P, "5m", ["3.2", "3.3"])
        short["data"]["volume"] = [1]
        bad_cases.append((short, "NONE", "E_BAD_DATA"))
        for payload, mode, code in bad_cases:
            bad, _ = tf({"v1/klines": payload}, now)
            with pytest.raises(DataSourceError) as exc:
                await hist(bad, "5m", mode)
            assert exc.value.code == code, payload

        src120, _ = tf({"v1/klines": klines(P, "60m", ["3.2"])}, now)
        with pytest.raises(DataSourceError) as no120:
            await hist(src120, "120m")
        assert no120.value.code == "E_UNSUPPORTED"
        caps_ = src120.caps()
        assert caps_.rollup_pairs == frozenset({("120m", "60m")}) and "FRONT_RATIO" in caps_.supported_adjust_modes
        assert caps_.native_bar_periods == frozenset({"1m", "5m", "15m", "30m", "60m", "1d"})

        # Today's newest bar is not final until final_lag_us after its window end.
        live_now = t("09:40:30", D)
        today, _ = tf({"v1/klines": klines(D, "5m", ["3.2", "3.3"])}, live_now)
        fresh = await hist(today, "5m", day=D)
        assert fresh.columns["final"] == (1, 0)

    asyncio.run(scenario())


def test_tickflow_120m_front_ratio_rollup_through_the_read_path() -> None:
    hours = [s for s, _ in bar_windows(P, "60m")]

    def route(params: Mapping[str, str]) -> dict[str, Any]:
        assert params["period"] == "60m" and params["adjust"] == "forward"
        return klines(
            P,
            "60m",
            ["3.1", "3.2", "3.3", "3.4"],
            starts=[f"{h}" for h in ("09:30:00", "10:30:00", "13:00:00", "14:00:00")],
        )

    assert len(hours) == 4
    clock = FakeClock(t("09:00:00"))
    src, transport = tf({"v1/klines": route, "v1/klines/ex-factors": {"data": {}}}, t("09:00:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    router.register_source(src, make_active=True)

    async def scenario() -> None:
        batch = await router.history_service.read(
            symbol=SYM,
            period="120m",
            adjust_mode="FRONT_RATIO",
            t_us=clock.t,
            max_seq=None,
            gen=router.generation,
            start_us=t("09:30:00", P),
            end_us=t("15:00:00", P),
        )
        assert batch.anchor_day == D and batch.columns["bar_start_us"] == (t("09:30:00", P), t("13:00:00", P))
        assert batch.columns["open_e4"] == (31_000, 33_000) and batch.columns["close_e4"] == (32_000, 34_000)
        assert [c[0] for c in transport.calls] == ["v1/klines", "v1/klines/ex-factors"]

    asyncio.run(scenario())


# ---------------------------------------------------------------- review regressions


def test_quote_integer_json_prices_are_yuan_not_prescaled_e4() -> None:
    raw = json.loads(
        '{"symbol":"510880.SH","timestamp":1797384600000,"last_price":10,"prev_close":10,"open":10,'
        '"high":11,"low":9,"volume":100,"amount":5000}',
        parse_float=str,
    )
    src, _ = tf({}, t("10:00:00"))
    q = src.parse_quote(raw)
    assert (q.last_e4, q.prev_close_e4, q.open_e4, q.high_e4, q.low_e4) == (100_000, 100_000, 100_000, 110_000, 90_000)
    assert q.amount_e4 == 50_000_000
    # Fields already in e4 units are taken verbatim; decimal text is scaled exactly.
    pre = src.parse_quote({"symbol": SYM, "timestamp": 1797384600000, "last_e4": 101_234, "amount": "5075.12345"})
    assert pre.last_e4 == 101_234 and pre.amount_e4 == 50_751_235
    with pytest.raises(DataSourceError):
        src.parse_quote({"symbol": SYM, "timestamp": 1797384600000, "last_price": "10.12345"})


def test_tick_adjusted_is_adjust_unsupported_and_daily_klines_start_at_midnight() -> None:
    src, transport = tf({"v1/klines": klines(P, "1d", ["3.43"])}, t("16:00:00", P))

    async def scenario() -> None:
        with pytest.raises(DataSourceError) as exc:
            await src.history(
                HistoryRequest(symbols=(SYM,), period="tick", start_us=0, end_us=1, adjust_mode="FRONT_RATIO")
            )
        assert exc.value.code == "E_ADJUST_UNSUPPORTED"
        out = await src.history(
            HistoryRequest(symbols=(SYM,), period="1d", start_us=t("09:30:00", P), end_us=t("15:00:00", P))
        )
        assert isinstance(out, BarBatch) and len(out.sources) == 1
        assert transport.calls[-1][1]["start_time"] == str(t("00:00:00", P) // 1000)

    asyncio.run(scenario())


def test_connection_after_midnight_gets_the_epoch_in_its_handshake() -> None:
    clock = FakeClock(t("14:58:00"))
    router = make_router(clock, HistorySource(market()))
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-hs")

    async def scenario() -> None:
        addr = await server.start(host="127.0.0.1", port=0)
        try:
            await server.seal_due_deadline(t("15:00:03"))
            clock.t = t("00:01:00", NEXT)  # nothing has run the barrier yet
            late = TcpDataClient(client_id="late", now_us_fn=clock.now_us)
            try:
                await late.connect(addr, expected_instance="inst-hs")
                assert server.epoch_seq > 0 and late.delivered_upto == server.epoch_seq
                snap = late.snapshot()
                assert (await snap.bars(symbol=SYM, period="5m", count=1)).sources == ()
                with pytest.raises(DataClientError) as bad:
                    await late.fetch_bars(
                        feed_instance="inst-hs", visible_seq=snap.visible_seq, symbol=SYM, period="5m", count=0
                    )
                assert bad.value.code == "E_BAD_REQUEST"
            finally:
                await late.close()
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_uncovered_calendar_never_rolls_and_reads_fail_with_e_calendar() -> None:
    short_cal = TradingCalendar(market="CN_A", days=("20261214", P, D))
    clock = FakeClock(t("09:00:00"))
    data = market()
    data[("NONE", "5m")] += day_bars(D, "5m", 92_000)
    router = SourceRouter(calendar=short_cal, clock=clock)
    router.register_source(HistorySource(data), make_active=True)
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-cal")
    client = TcpDataClient(client_id="strat_cal", now_us_fn=clock.now_us)
    svc = router.history_service

    async def scenario() -> None:
        addr = await server.start(host="127.0.0.1", port=0)
        await client.connect(addr, expected_instance="inst-cal")
        try:
            await router.subscribe_signal_quotes([SYM])
            await server.ingest_quote(quote("09:30:30", 90_000, 100, prev_close=90_000))
            await server.seal_due_deadline(t("09:35:03"))
            await read(router, period="5m", adjust_mode="NONE", start_us=t("09:30:00", P), end_us=t("15:00:00", P))
            clock.t = t("15:31:00")
            assert await svc.post_close_stage(router.generation) == 1
            await server.send_heartbeats()
            await asyncio.sleep(0.05)
            snap = client.snapshot()
            rolls, epoch = router.day_rolls, server.epoch_seq

            clock.t = t("10:00:00", NEXT)  # past the calendar's last day: no read anchor
            with pytest.raises(DataClientError) as exc:
                await snap.bars(symbol=SYM, period="5m", count=1)
            assert exc.value.code == "E_CALENDAR"
            assert router.day_rolls == rolls and server.epoch_seq == epoch and not router.anchor_covered
            assert router.cache.visible(SYM, "5m", None)[0] and len(svc.staged()) == 1
            assert await router.ingest_quote(quote("10:00:00", 91_000, 200, day=NEXT)) == []
            assert router.dropped_off_day >= 1
        finally:
            await client.close()
            await server.stop()

    asyncio.run(scenario())


def test_rollup_prefix_does_not_need_children_of_an_unclosed_parent() -> None:
    data = market()
    hours = day_bars(D, "60m", 91_000)
    data[("NONE", "60m")] += hours[:2] + [msgspec_replace(hours[2], final=False)]
    clock = FakeClock(t("14:00:00"))
    router = make_router(clock, HistorySource(data))

    async def scenario() -> None:
        out = await read(
            router, period="120m", adjust_mode="NONE", t_us=t("14:00:00"), start_us=t("09:30:00"), end_us=t("11:30:00")
        )
        assert out.columns["bar_start_us"] == (t("09:30:00"),) and out.columns["close_e4"] == (91_000,)

    asyncio.run(scenario())


def test_roll_frees_front_blocks_before_promoting_and_promotes_none_only() -> None:
    clock = FakeClock(t("09:00:00"))
    router = make_router(clock, HistorySource(market()), history_max_rows=2, max_digests=1)
    svc = router.history_service

    async def scenario() -> None:
        await live_morning(router, clock)
        await read(
            router, period="1d", adjust_mode="FRONT_RATIO", start_us=t("09:30:00", "20261214"), end_us=t("15:00:00", P)
        )
        assert svc.store.rows == 2 and svc.store.has_front(SRC, SYM)
        none_block = DayBlock(
            source_id=SRC,
            symbol=SYM,
            period="1d",
            adjust_mode="NONE",
            day=D,
            rows=tuple(day_bars(D, "1d", 92_000)),
            gaps=(),
        )
        front_block = DayBlock(
            source_id=SRC, symbol=SYM, period="1d", adjust_mode="FRONT_RATIO", day=D, rows=(), gaps=(), anchor_day=D
        )
        svc._staging[none_block.key] = none_block
        svc._staging[front_block.key] = front_block
        clock.t = t("00:00:01", NEXT)
        router.ensure_day()
        assert svc.promoted == 1 and svc.stage_rejected == 1
        assert svc.store.get(none_block.key) is not None and not svc.store.has_front(SRC, SYM)

    asyncio.run(scenario())


def test_staging_task_resuming_after_midnight_discards_its_result() -> None:
    clock = FakeClock(t("15:40:00"))
    data = market()
    data[("NONE", "5m")] += day_bars(D, "5m", 92_000)
    source = HistorySource(data)
    router = make_router(clock, source)
    svc = router.history_service

    async def scenario() -> None:
        await read(router, period="5m", adjust_mode="NONE", start_us=t("09:30:00", P), end_us=t("15:00:00", P))
        clock.t = t("23:59:59")
        source.gate = asyncio.Event()
        task = asyncio.create_task(svc.post_close_stage(router.generation))
        await asyncio.sleep(0.01)
        clock.t = t("00:00:05", NEXT)
        source.gate.set()
        assert await task == 0
        assert router.day == NEXT and svc.staged() == {}

    asyncio.run(scenario())


def test_pre_open_backfills_unstaged_none_blocks_of_the_previous_day() -> None:
    clock = FakeClock(t("10:00:00", P))
    data = market()
    source = HistorySource(data)
    router = make_router(clock, source)
    svc = router.history_service

    async def scenario() -> None:
        await read(
            router,
            period="5m",
            adjust_mode="NONE",
            start_us=t("09:30:00", "20261214"),
            end_us=t("15:00:00", "20261214"),
        )
        clock.t = t("08:50:00")  # D, before the open; P's post-close staging never ran
        router.ensure_day()
        assert svc.store.get((SRC, SYM, "5m", "NONE", P)) is None
        assert await svc.pre_open_warm(router.generation) >= 1
        assert svc.store.get((SRC, SYM, "5m", "NONE", P)) is not None

    asyncio.run(scenario())


def test_five_minute_only_source_quote_mismatch_never_serves_provisional_blocks() -> None:
    clock = FakeClock(t("08:50:00"))
    data = {("FRONT_RATIO", "5m"): day_bars("20261214", "5m", 100_000) + day_bars(P, "5m", 100_000)}
    source = HistorySource(data, caps_=caps(native_bar_periods=frozenset({"5m"}), rollup_pairs=frozenset()))
    router = make_router(clock, source)
    svc = router.history_service
    p0 = {"start_us": t("09:30:00", "20261214"), "end_us": t("15:00:00", "20261214")}

    async def scenario() -> None:
        await read(router, period="5m", adjust_mode="FRONT_RATIO", **p0)  # provisional: cached before any quote
        assert svc.store.has_front(SRC, SYM)
        await router.subscribe_signal_quotes([SYM])
        await router.ingest_quote(quote("09:25:00", 90_000, 0, prev_close=90_000))
        assert not svc.store.has_front(SRC, SYM)  # P's close is not cached: cannot be checked, so dropped
        with pytest.raises(DataSourceError) as exc:
            await read(router, period="5m", adjust_mode="FRONT_RATIO", **p0)
        assert exc.value.code == "E_HISTORY_UNAVAILABLE"  # P's 5m close 10.00 on file vs quote prev_close 9.00

    asyncio.run(scenario())


def test_count_must_be_positive_and_store_eviction_is_all_or_nothing() -> None:
    clock = FakeClock(t("09:00:00"))
    router = make_router(clock, HistorySource(market()))
    with pytest.raises(ValueError):
        asyncio.run(read(router, period="5m", adjust_mode="NONE", count=0))

    store = HistoryStore(max_rows=2, max_digests=1)

    def block(period: str, day: str, n: int) -> DayBlock:
        return DayBlock(
            source_id=SRC,
            symbol=SYM,
            period=period,
            adjust_mode="NONE",
            day=day,
            rows=tuple(day_bars(day, period, 1)[:n]),
            gaps=(),
        )

    store.put(block("1d", P, 1))
    store.put(block("1d", D, 1))
    store.put(block("60m", P, 0))
    with pytest.raises(StoreError) as exc:
        store.put(block("5m", P, 2))  # would evict both 1d blocks: two digests, table holds one
    assert exc.value.code == "E_CAPACITY"
    assert store.rows == 2 and store.digest_count == 0
    assert store.get((SRC, SYM, "1d", "NONE", P)) is not None

    parent_rows = tuple(day_bars(P, "120m", 1))
    a = DayBlock(SRC, SYM, "120m", "NONE", P, parent_rows, (), child_digest=b"a" * 8)
    b = DayBlock(SRC, SYM, "120m", "NONE", P, parent_rows, (), child_digest=b"b" * 8)
    assert a.digest() != b.digest()
