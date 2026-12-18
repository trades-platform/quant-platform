"""Read-only cache inspection on the DataFeed: store indexes, purity, pages, rows and bounds."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import msgspec
import pytest

from qp_contracts.ids import Symbol, TradingDay
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.data_inspect import (
    CachedRowsView,
    DataBlocksPage,
    DataInspectSummary,
    DataSeriesPage,
)
from qp_contracts.model.market import (
    Bar,
    BarBatch,
    DividendFactor,
    HistoryRequest,
    InstrumentMeta,
    Quote,
    TickBatch,
    TradingCalendar,
)
from qp_contracts.rules import at_us, bar_windows
from qp_data.client.protocol import DataFrameDecoder, decode_data_body, encode_data_frame
from qp_data.service import DataFeedServer, SourceRouter
from qp_data.service.inspect import INSPECT_MAX_FRAME_BYTES, InspectContext, handle
from qp_data.service.read_path import HistoryConfig
from qp_data.store import DayBlock, HistoryStore, StoreError, build_bar_batch

D2: TradingDay = "20261211"
D1: TradingDay = "20261214"
P: TradingDay = "20261215"
D: TradingDay = "20261216"
SYM: Symbol = "510880.SH"
OTHER: Symbol = "600519.SH"
CAL = TradingCalendar(market="CN_A", days=(D2, D1, P, D, "20261217"))
SRC = "vendor"
DTOS: dict[str, type[msgspec.Struct]] = {
    "inspect_summary_req": DataInspectSummary,
    "inspect_series_req": DataSeriesPage,
    "inspect_blocks_req": DataBlocksPage,
    "inspect_rows_req": CachedRowsView,
}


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


def bars(symbol: str, day: str, period: str, px: int) -> list[Bar]:
    return [
        Bar(
            symbol=symbol,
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
            final=True,
        )
        for start, end in bar_windows(day, period)
    ]


class Source:
    """Upstream with NONE and FRONT_RATIO history for SYM and OTHER; records every request."""

    def __init__(self) -> None:
        self.data: dict[tuple[str, str], list[Bar]] = {}
        for period in ("5m", "60m", "1d"):
            for sym in (SYM, OTHER):
                for day in (D2, D1, P):
                    self.data.setdefault(("NONE", period), []).extend(bars(sym, day, period, 100_000))
                    self.data.setdefault(("FRONT_RATIO", period), []).extend(bars(sym, day, period, 90_000))
        self.requests: list[HistoryRequest] = []

    def caps(self) -> DataCaps:
        return DataCaps(
            source_id=SRC,
            roles=frozenset({"SIGNAL"}),
            heavy_gate=False,
            max_symbols_per_call=50,
            native_bar_periods=frozenset({"5m", "60m", "1d"}),
            rollup_pairs=frozenset({("120m", "60m")}),
            supported_adjust_modes=frozenset({"NONE", "FRONT_RATIO"}),
        )

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        self.requests.append(req)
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
        return ()

    async def calendar(self, *, market: str) -> TradingCalendar:
        raise NotImplementedError

    async def instrument(self, *, symbol: Symbol) -> InstrumentMeta:
        raise NotImplementedError

    async def close(self) -> None:
        pass


def quote(hms: str, px: int, vol: int, *, prev_close: int | None = None) -> Quote:
    ms = t(hms) // 1000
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


async def populated(clock: FakeClock, source: Source, **cfg: Any) -> SourceRouter:
    """Live(D) for SYM (sealed 09:30-10:00), NONE + FRONT_RATIO history, a day prefix for OTHER and a staged block."""
    router = SourceRouter(calendar=CAL, clock=clock, history_config=HistoryConfig(**cfg))
    router.register_source(source, make_active=True)  # type: ignore[arg-type]
    await router.subscribe_signal_quotes([SYM])
    await router.ingest_quote(quote("09:30:30", 90_000, 100, prev_close=90_000))
    await router.ingest_quote(quote("09:50:00", 90_000, 300))
    clock.t = t("10:00:03")
    seq = 0
    for sw in router.aggregator.check_deadline_seals(clock.t):
        seq += 1
        router.publish_sealed(sw, publish_seq=seq)
    hs = router.history_service
    span = {"start_us": t("00:00:00", D2), "end_us": t("15:00:00", P) + 1}
    for sym, period, mode in (
        (SYM, "5m", "NONE"),
        (SYM, "1d", "NONE"),
        (SYM, "5m", "FRONT_RATIO"),
        (OTHER, "5m", "NONE"),
    ):
        await hs.read(
            symbol=sym, period=period, adjust_mode=mode, t_us=clock.t, max_seq=None, gen=router.generation, **span
        )
    # OTHER is not subscribed: its read of D needs the day prefix.
    await hs.read(
        symbol=OTHER, period="5m", adjust_mode="NONE", t_us=clock.t, max_seq=None, gen=router.generation, count=60
    )
    await hs.post_close_stage(router.generation)
    return router


def state_of(router: SourceRouter, source: Source) -> dict[str, Any]:
    """Everything an inspection must leave untouched."""
    hs = router.history_service
    store = hs.store
    return {
        "upstream_calls": hs.loader.upstream_calls,
        "requests": len(source.requests),
        "lru": [(k, sorted(v)) for k, v in store._series.items()],
        "digests": dict(store._digests),
        "recent_none": dict(hs._recent_none),
        "recent_front": dict(hs._recent_front),
        "guard": dict(hs._guard),
        "staging": dict(hs._staging),
        "prefix": dict(hs._prefix),
        "live": {k: dict(v) for k, v in router.cache._series.items()},
        "seal_stats": set(router.aggregator._stats),
    }


class RawFeed:
    """Speaks the DataFeed wire directly (as qp-web's inspector does)."""

    def __init__(self) -> None:
        self.decoder = DataFrameDecoder()
        self.frames: list[Any] = []
        self.next_id = 0
        self.feed_instance = ""

    async def open(self, addr: str) -> None:
        host, port = addr.split(":")
        self.reader, self.writer = await asyncio.open_connection(host, int(port))
        hello = {"client_id": "qp-web-inspector", "proto_minor": 1, "expected_instance": None}
        self.writer.write(encode_data_frame("hello", hello, ts_us=0))
        welcome = await self._frame(lambda env: env.t == "welcome")
        self.feed_instance = welcome.p["feed_instance"]

    async def _frame(self, want: Callable[[Any], bool]) -> Any:
        while True:
            for i, env in enumerate(self.frames):
                if want(env):
                    return self.frames.pop(i)
            chunk = await asyncio.wait_for(self.reader.read(1 << 20), 2.0)
            assert chunk, "connection closed"
            self.frames.extend(decode_data_body(b) for b in self.decoder.feed(chunk))

    async def call(self, msg_type: str, payload: dict[str, Any], *, instance: str | None = None) -> dict[str, Any]:
        self.next_id += 1
        rid = self.next_id
        body = {**payload, "req_id": rid}
        if instance != "":
            body["feed_instance"] = self.feed_instance if instance is None else instance
        self.writer.write(encode_data_frame(msg_type, body, ts_us=0))
        resp = await self._frame(lambda env: env.t != "heartbeat" and env.p.get("req_id") == rid)
        return dict(resp.p)

    async def close(self) -> None:
        self.writer.close()
        await self.writer.wait_closed()


def recount(store: HistoryStore) -> dict[str, Any]:
    """Every inspection index, recomputed from the primary tables."""
    known = set(store._series) | {k[:4] for k in store._digests}
    stats = {}
    for series in known:
        cached = store._series.get(series, set())
        evicted = {k[4] for k in store._digests if k[:4] == series}
        blocks = [store._blocks[(*series, d)] for d in cached]
        days = cached | evicted
        stats[series] = (
            sum(len(b.rows) for b in blocks),
            sum(len(b.gaps) for b in blocks),
            len(cached),
            len(evicted),
            min(days),
            max(days),
        )
    by_triple: dict[tuple[str, str, str], list[Any]] = {}
    for series in sorted(known):
        by_triple.setdefault((series[0], series[2], series[3]), []).append(series)
    return {"stats": stats, "by_triple": by_triple, "rows": sum(len(b.rows) for b in store._blocks.values())}


def indexed(store: HistoryStore) -> dict[str, Any]:
    stats = {}
    for group in store.series_by_triple().values():
        for series in group:
            st = store.series_stats(series)
            assert st is not None
            stats[series] = (st.rows, st.gaps, st.cached_days, st.evicted_days, st.first_day, st.last_day)
    return {
        "stats": stats,
        "by_triple": {k: list(v) for k, v in store.series_by_triple().items()},
        "rows": store.rows,
    }


def block(symbol: str, day: str, *, period: str = "1d", mode: str = "NONE", px: int = 100_000) -> DayBlock:
    rows = tuple(bars(symbol, day, period, px))
    return DayBlock(
        source_id=SRC,
        symbol=symbol,
        period=period,
        adjust_mode=mode,
        day=day,
        rows=rows,
        gaps=(),
        anchor_day=D if mode == "FRONT_RATIO" else None,
    )


# ---------------------------------------------------------------- incremental indexes


def test_history_store_indexes_follow_every_mutation() -> None:
    store = HistoryStore(max_rows=4, max_digests=5)
    a, b, c = "000001.SZ", "000002.SZ", "000003.SZ"

    def check() -> None:
        assert indexed(store) == recount(store)
        assert store.series_count == len(recount(store)["stats"])

    store.put(block(a, D2))
    store.put(block(a, D1))
    store.put(block(b, D1, mode="FRONT_RATIO"))
    store.put(block(c, D1, period="1d", mode="FRONT_RATIO"))
    check()
    # Room for one more row evicts the least recently used series (a, two days) and keeps its digests.
    store.put(block(b, P, mode="FRONT_RATIO"))
    check()
    a_series = (SRC, a, "1d", "NONE")
    st = store.series_stats(a_series)
    assert st is not None and (st.cached_days, st.evicted_days, st.rows) == (0, 2, 0)
    assert store.lru_ranks([a_series]) == {}
    assert store.digest_of((*a_series, D2)) == block(a, D2).digest()

    # A load that cannot fit leaves every index untouched.
    before = indexed(store)
    with pytest.raises(StoreError) as exc:
        store.put(block(OTHER, D1, period="5m"))
    assert exc.value.code == "E_CAPACITY" and indexed(store) == before

    # Reloading an evicted day with the same content turns it back into a cached day; another content conflicts.
    store.put(block(a, D2))
    check()
    with pytest.raises(StoreError) as conflict:
        store.put(block(a, D1, px=1))
    assert conflict.value.code == "E_HISTORY_CONFLICT"
    check()

    store.clear_front_symbol(SRC, b)
    check()
    store.clear_front()
    check()
    assert all(k[3] == "NONE" for group in store.series_by_triple().values() for k in group)


def test_lru_ranks_follow_the_lru_order_across_rebuilds() -> None:
    store = HistoryStore()
    keys = [block(f"{i:06d}.SH", D1) for i in range(40)]
    for blk in keys:
        store.put(blk)
    for n in range(3000):  # more touches than the initial tree capacity: forces stamp rebuilds
        store.get(keys[(n * 7) % 40].key)
        if n % 997 == 0:
            expected = {s: i for i, s in enumerate(store._series)}
            assert store.lru_ranks(expected) == expected
    store.clear_front()
    expected = {s: i for i, s in enumerate(store._series)}
    assert store.lru_ranks(expected) == expected


# ---------------------------------------------------------------- purity over the DataFeed


def test_inspection_over_the_feed_is_pure_observation() -> None:
    clock = FakeClock(t("09:00:00"))
    source = Source()

    async def scenario() -> None:
        router = await populated(clock, source)
        assert router.history_service.prefix_entries() and router.history_service.staged()
        server = DataFeedServer(router=router, clock=clock, feed_instance="inst-1", run_id="3:2")
        feed = RawFeed()
        await feed.open(await server.start(port=0))
        try:
            before = state_of(router, source)
            requests: list[tuple[str, dict[str, Any]]] = [
                ("inspect_summary_req", {}),
                ("inspect_series_req", {"tier": "HISTORY"}),
                ("inspect_series_req", {"tier": "HISTORY", "symbol": SYM, "adjust_mode": "FRONT_RATIO"}),
                ("inspect_series_req", {"tier": "LIVE", "symbol_prefix": "5108"}),
                ("inspect_series_req", {"tier": "STAGING"}),
                ("inspect_series_req", {"tier": "PREFIX", "source_id": SRC}),
                ("inspect_blocks_req", {"source_id": SRC, "symbol": SYM, "period": "5m", "adjust_mode": "FRONT_RATIO"}),
                (
                    "inspect_rows_req",
                    {"tier": "HISTORY", "source_id": SRC, "symbol": SYM, "period": "5m", "start_day": P, "end_day": P},
                ),
                (
                    "inspect_rows_req",
                    {"tier": "HISTORY", "source_id": SRC, "symbol": SYM, "period": "1d", "start_day": D2, "end_day": D},
                ),
                ("inspect_rows_req", {"tier": "LIVE", "symbol": SYM, "period": "5m"}),
                (
                    "inspect_rows_req",
                    {"tier": "STAGING", "source_id": SRC, "symbol": SYM, "period": "5m", "start_day": D, "end_day": D},
                ),
                ("inspect_rows_req", {"tier": "PREFIX", "source_id": SRC, "symbol": OTHER, "period": "5m"}),
            ]
            day, rolls = router.generation
            for msg_type, payload in requests:
                resp = await feed.call(msg_type, payload)
                assert resp["status"] == "OK", (msg_type, resp)
                assert resp["as_of_us"] == clock.t and resp["generation"] == {"day": day, "rolls": rolls}
                key = next(k for k in resp if k not in ("req_id", "status", "as_of_us", "generation"))
                msgspec.convert(resp[key], DTOS[msg_type], strict=True)
            summary_resp = await feed.call("inspect_summary_req", {})
            summary = msgspec.convert(summary_resp["summary"], DataInspectSummary, strict=True)
            assert summary.as_of_us == summary_resp["as_of_us"] and summary.day_rolls == rolls
            assert (summary.feed_instance, summary.run_id, summary.bound_signal_source) == ("inst-1", "3:2", SRC)
            assert summary.history.series == router.history_service.store.series_count > 0
            assert summary.history.prefix_series == 1 and summary.history.staging_blocks >= 1
            assert summary.sources[0].caps.native_bar_periods == ("1d", "5m", "60m")

            missing = await feed.call("maint_result_req", {"op_id": "dm-" + "0" * 24})
            assert (missing["status"], missing["code"]) == ("ERR", "E_NOT_FOUND")
            assert (await feed.call("maint_result_req", {"op_id": "dm-1"}))["code"] == "E_BAD_REQUEST"
            for msg_type, payload in [*requests, ("maint_result_req", {"op_id": "dm-" + "0" * 24})]:
                refused = await feed.call(msg_type, payload, instance="inst-0")
                assert refused["code"] == "E_INSTANCE_MISMATCH" and "generation" not in refused
                assert (await feed.call(msg_type, payload, instance=""))["code"] == "E_BAD_REQUEST"
            for mutating in ("maint_req", "data_maint_req", "evict_req", "put_bar_req", "clear_cache_req"):
                assert (await feed.call(mutating, {}))["code"] == "E_UNKNOWN_MSG"

            assert state_of(router, source) == before

            # Prefixes are unadjusted: a FRONT_RATIO filter matches none, NONE matches the cached one.
            for mode, total in (("FRONT_RATIO", 0), ("NONE", 1)):
                page = (await feed.call("inspect_series_req", {"tier": "PREFIX", "adjust_mode": mode}))["page"]
                assert page.get("total_matched", 0) == total

            # A day barrier between two pages shows up as a new generation.
            clock.t = t("09:00:00", "20261217")
            rolled = await feed.call("inspect_series_req", {"tier": "HISTORY"})
            assert rolled["as_of_us"] == clock.t
            assert rolled["generation"] == {"day": "20261217", "rolls": rolls + 1}
        finally:
            await feed.close()
            await server.stop()

    asyncio.run(scenario())


def test_inspection_answers_above_512_kib_are_refused() -> None:
    clock = FakeClock(t("09:00:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    proto = bars(SYM, D, "1m", 100_000)[0]
    router.cache.put_bars(
        [
            msgspec.structs.replace(proto, bar_start_us=proto.bar_start_us + i, bar_end_us=proto.bar_end_us + i)
            for i in range(10_000)
        ],
        publish_seq=1,
    )

    async def scenario() -> None:
        server = DataFeedServer(router=router, clock=clock, feed_instance="inst-big")
        feed = RawFeed()
        await feed.open(await server.start(port=0))
        try:
            resp = await feed.call("inspect_rows_req", {"tier": "LIVE", "symbol": SYM, "period": "1m"})
            assert (resp["status"], resp["code"]) == ("ERR", "E_CAPACITY")
            assert (await feed.call("inspect_summary_req", {}))["status"] == "OK"  # the connection stays usable
        finally:
            await feed.close()
            await server.stop()

    asyncio.run(scenario())


# ---------------------------------------------------------------- pages and rows


def _ctx(router: SourceRouter) -> InspectContext:
    return InspectContext(
        router=router,
        feed_instance="i",
        run_id="1:1",
        current_seq=0,
        t_cut_us=0,
        isolated_conns=0,
        now_us=router.clock.now_us(),
    )


def _ask(router: SourceRouter, msg_type: str, **payload: Any) -> Any:
    key, body = handle(_ctx(router), msg_type, {**payload, "feed_instance": "i"})
    return msgspec.convert(body, DTOS[msg_type], strict=True)


def test_history_pages_cover_every_series_once_with_exact_totals() -> None:
    router = SourceRouter(
        calendar=CAL, clock=FakeClock(t("09:00:00")), history_config=HistoryConfig(history_max_rows=40)
    )
    store = router.history_service.store
    symbols = [f"{i:06d}.SZ" for i in range(30)]
    for sym in symbols:
        for mode in ("NONE", "FRONT_RATIO"):
            store.put(block(sym, D1, mode=mode))
    assert store.series_count == 60 and store.cached_series_count < 60  # the oldest ones are digest-only

    seen: list[tuple[str, str]] = []
    after: str | None = None
    while True:
        page = _ask(
            router, "inspect_series_req", tier="HISTORY", limit=7, **({} if after is None else {"after": after})
        )
        assert page.total_matched == 60
        seen += [(r.symbol, r.adjust_mode) for r in page.items]
        for row in page.items:
            assert (row.lru_rank is None) == (row.cached_days == 0)
            assert row.anchor_day == (D if row.adjust_mode == "FRONT_RATIO" else None)
        after = page.next_cursor
        if after is None:
            break
    assert seen == sorted((s, m) for s in symbols for m in ("FRONT_RATIO", "NONE"))
    front = _ask(router, "inspect_series_req", tier="HISTORY", adjust_mode="FRONT_RATIO", symbol_prefix="00001")
    assert front.total_matched == 10 and {r.symbol[:5] for r in front.items} == {"00001"}
    one = _ask(router, "inspect_series_req", tier="HISTORY", symbol=symbols[3])
    assert one.total_matched == 2 and len(one.items) == 2
    assert _ask(router, "inspect_series_req", tier="HISTORY", period="5m").total_matched == 0
    with pytest.raises(Exception, match="mutually exclusive"):
        _ask(router, "inspect_series_req", tier="HISTORY", symbol=symbols[0], symbol_prefix="0")


def test_rows_minute_single_day_daily_range_and_live_publish_seqs() -> None:
    clock = FakeClock(t("09:00:00"))
    source = Source()

    async def scenario() -> None:
        router = await populated(clock, source, history_max_rows=10_000)
        store = router.history_service.store
        base = {"tier": "HISTORY", "source_id": SRC, "symbol": SYM}

        five = _ask(router, "inspect_rows_req", **base, period="5m", start_day=P, end_day=P)
        assert [m.state for m in five.days] == ["CACHED"] and len(five.batch.sources) == len(bar_windows(P, "5m"))
        for start, end in ((D1, P), (P, D1)):
            with pytest.raises(Exception, match="start_day"):
                _ask(router, "inspect_rows_req", **base, period="5m", start_day=start, end_day=end)
        with pytest.raises(Exception, match="366"):
            _ask(router, "inspect_rows_req", **base, period="1d", start_day="20251215", end_day=D)
        with pytest.raises(Exception, match="calendar day"):
            _ask(router, "inspect_rows_req", **base, period="1d", start_day="20261131", end_day=D)

        front = _ask(router, "inspect_rows_req", **base, period="5m", adjust_mode="FRONT_RATIO", start_day=P, end_day=P)
        assert front.batch.anchor_day == D and front.batch.columns["close_e4"][0] == 90_000

        # Evict D2 of the daily series by hand (digest kept), then read the whole range back.
        series = (SRC, SYM, "1d", "NONE")
        kept = store.peek((*series, D2))
        assert kept is not None
        store._make_room(store.max_rows, keep=("x", "x", "x", "x"))
        store.put(store_block := block(SYM, D1))
        assert store_block.digest() == store.digest_of((*series, D1))
        daily = _ask(router, "inspect_rows_req", **base, period="1d", start_day=D2, end_day=D)
        states = {m.day: m.state for m in daily.days}
        assert states == {D2: "EVICTED", D1: "CACHED", P: "EVICTED", D: "ABSENT"}
        assert daily.batch.columns["bar_start_us"] == tuple(b.bar_start_us for b in bars(SYM, D1, "1d", 1))
        evicted = next(m for m in daily.days if m.day == D2)
        assert evicted.digest_hex == kept.digest().hex() and evicted.rows is None

        live = _ask(router, "inspect_rows_req", tier="LIVE", symbol=SYM, period="5m")
        stored = {b.bar_start_us: seq for seq, b in router.cache.series_entries(SYM, "5m")}
        assert live.publish_seqs is not None and len(live.publish_seqs) == len(live.batch.sources) == len(stored) > 0
        assert list(live.publish_seqs) == [stored[s] for s in live.batch.columns["bar_start_us"]]

    asyncio.run(scenario())


# ---------------------------------------------------------------- bounds


def test_inspection_cost_follows_the_page_not_the_store() -> None:
    """70 000 series (20 000 digest-only): every inspection stays below 5 ms (p99) and 512 KiB."""
    router = SourceRouter(
        calendar=CAL, clock=FakeClock(t("09:00:00")), history_config=HistoryConfig(history_max_rows=50_000)
    )
    store = router.history_service.store
    row = bars(SYM, D1, "1d", 100_000)
    for i in range(10_000):
        for period in ("1m", "5m", "15m", "30m", "60m", "120m", "1d"):
            store.put(
                DayBlock(
                    source_id=SRC,
                    symbol=f"{i:06d}.SH",
                    period=period,
                    adjust_mode="NONE",
                    day=D1,
                    rows=tuple(row),
                    gaps=(),
                )
            )
    assert (store.series_count, store.cached_series_count) == (70_000, 50_000)
    requests = [
        ("inspect_summary_req", {}),
        ("inspect_series_req", {"tier": "HISTORY", "limit": 200}),
        ("inspect_series_req", {"tier": "HISTORY", "limit": 200, "after": f"{SRC}|009990.SH|1m|NONE"}),
        ("inspect_series_req", {"tier": "HISTORY", "period": "1d", "limit": 200}),
        ("inspect_series_req", {"tier": "HISTORY", "adjust_mode": "FRONT_RATIO"}),
        ("inspect_series_req", {"tier": "HISTORY", "symbol_prefix": "0050", "period": "5m", "limit": 200}),
        ("inspect_blocks_req", {"source_id": SRC, "symbol": "009999.SH", "period": "1m"}),
        ("inspect_blocks_req", {"source_id": SRC, "symbol": "000001.SH", "period": "1m"}),
        (
            "inspect_rows_req",
            {
                "tier": "HISTORY",
                "source_id": SRC,
                "symbol": "009999.SH",
                "period": "1d",
                "start_day": "20251216",
                "end_day": P,
            },
        ),
    ]
    ctx = _ctx(router)
    for msg_type, payload in requests:
        timings = []
        for _ in range(100):
            start = time.perf_counter()
            key, body = handle(ctx, msg_type, {**payload, "feed_instance": "i"})
            timings.append(time.perf_counter() - start)
        timings.sort()
        assert timings[98] < 0.005, (msg_type, payload, timings[98])
        frame = encode_data_frame("r", {key: body}, ts_us=0, max_frame_bytes=INSPECT_MAX_FRAME_BYTES)
        assert len(frame) <= INSPECT_MAX_FRAME_BYTES
