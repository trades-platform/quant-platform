"""Unit tests for qp_data.sources, HeavyGateGuard, MemoryBarCache, and SourceRouter (doc/05 §2.1-§2.2)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Literal

import pytest

from qp_contracts.ids import Symbol, TradingDay
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.market import (
    Bar,
    BarBatch,
    DividendFactor,
    DownloadJob,
    DownloadRequest,
    HistoryRequest,
    InstrumentMeta,
    Quote,
    TickBatch,
    TradingCalendar,
)
from qp_contracts.rules import at_us
from qp_data.client.errors import MixedSourceError
from qp_data.service import HeavyGateConfig, HeavyGateGuard, SourceRouter
from qp_data.sources import (
    DataSourceError,
    ReferenceRoleForbiddenError,
    TickFlowConfig,
    TickFlowSource,
)
from qp_data.store import (
    ColumnarStoreUnavailableError,
    MemoryBarCache,
    ParquetDuckDbStoreStub,
    build_bar_batch,
)

DAY: TradingDay = "20261216"
SYM: Symbol = "600000.SH"
CAL = TradingCalendar(market="CN_A", days=(DAY, "20261217"))


class FakeClock:
    def __init__(self, now_us: int) -> None:
        self.t = now_us

    def now_us(self) -> int:
        return self.t


class FakeTransport:
    def __init__(self, responses: Mapping[str, dict[str, Any]]) -> None:
        self._responses = dict(responses)
        self.calls: list[tuple[str, dict[str, str]]] = []

    async def get_json(self, path: str, params: Mapping[str, str]) -> dict[str, Any]:
        self.calls.append((path, dict(params)))
        return self._responses[path]


class _FakeSub:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeMarketSource:
    def __init__(
        self,
        source_id: str,
        *,
        roles: frozenset[Literal["SIGNAL", "REFERENCE"]] = frozenset({"SIGNAL"}),
        heavy_gate: bool = False,
        max_symbols: int = 500,
        history_bars: tuple[Bar, ...] = (),
        history_delay_s: float = 0.0,
    ) -> None:
        self._source_id = source_id
        self._roles = roles
        self._heavy_gate = heavy_gate
        self._max_symbols = max_symbols
        self._history_bars = history_bars
        self._history_delay_s = history_delay_s
        self.active_history_calls = 0
        self.max_concurrent_history = 0
        self.closed = False

    def caps(self) -> DataCaps:
        return DataCaps(
            source_id=self._source_id,
            roles=self._roles,
            heavy_gate=self._heavy_gate,
            max_symbols_per_call=self._max_symbols,
            supports_download=True,
        )

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        self.active_history_calls += 1
        self.max_concurrent_history = max(self.max_concurrent_history, self.active_history_calls)
        try:
            if self._history_delay_s > 0:
                await asyncio.sleep(self._history_delay_s)
            return build_bar_batch(req.symbols[0], req.period, self._history_bars)
        finally:
            self.active_history_calls -= 1

    async def subscribe_quotes(
        self,
        symbols: Sequence[Symbol],
        on_quote: Callable[[Quote], Awaitable[None]],
    ) -> _FakeSub:
        return _FakeSub()

    async def dividend_factors(
        self,
        *,
        symbols: Sequence[Symbol],
        start_day: TradingDay,
        end_day: TradingDay,
    ) -> tuple[DividendFactor, ...]:
        return ()

    async def calendar(self, *, market: str) -> TradingCalendar:
        return CAL

    async def instrument(self, *, symbol: Symbol) -> InstrumentMeta:
        raise NotImplementedError

    async def snapshot(self, *, symbols: Sequence[Symbol]) -> tuple[Quote, ...]:
        return ()

    async def download_history(self, req: DownloadRequest) -> DownloadJob:
        return DownloadJob(job_id="job-1", state="QUEUED")

    async def download_status(self, *, job_id: str) -> DownloadJob:
        return DownloadJob(job_id=job_id, state="DONE")

    async def close(self) -> None:
        self.closed = True


def _sample_bar(source: str, start_hms: str, end_hms: str, close_e4: int = 100_000) -> Bar:
    return Bar(
        symbol=SYM,
        period="5m",
        bar_start_us=at_us(DAY, start_hms),
        bar_end_us=at_us(DAY, end_hms),
        open_e4=100_000,
        high_e4=close_e4,
        low_e4=100_000,
        close_e4=close_e4,
        volume=1000,
        amount_e4=100_000_000,
        source=source,
        src_gen=1,
        derivation="NATIVE",
    )


def test_tickflow_refuses_reference_role_and_fails_closed() -> None:
    with pytest.raises(ReferenceRoleForbiddenError):
        TickFlowConfig(roles=frozenset({"SIGNAL", "REFERENCE"}))

    src = TickFlowSource(TickFlowConfig(), transport=FakeTransport({}))
    assert src.caps().roles == frozenset({"SIGNAL"})
    assert src.caps().has_native_seq is False  # live quotes carry no sequence number

    async def check_ref() -> None:
        with pytest.raises(ReferenceRoleForbiddenError):
            await src.calendar(market="CN_A")
        with pytest.raises(ReferenceRoleForbiddenError):
            await src.instrument(symbol=SYM)
        with pytest.raises(ReferenceRoleForbiddenError):
            await src.snapshot(symbols=[SYM])
        with pytest.raises(DataSourceError) as exc:
            await src.download_history(DownloadRequest(symbols=(SYM,), period="5m", start_day=DAY, end_day=DAY))
        assert exc.value.code == "E_UNSUPPORTED"
        await src.close()

    asyncio.run(check_ref())


def test_tickflow_parses_klines_quotes_and_ex_factors_without_floats() -> None:
    start_us = at_us(DAY, "09:30:00")
    end_us = at_us(DAY, "09:35:00")
    # The transport hands JSON floats over as their source text (json parse_float=str).
    transport = FakeTransport(
        {
            "v1/klines": {
                "data": {
                    "timestamp": [start_us // 1000],
                    "open": ["10.1234"],
                    "high": ["10.2"],
                    "low": ["10.0"],
                    "close": ["10.15"],
                    "volume": [500],
                    "amount": ["5075.0"],
                }
            },
            "v1/quotes": {
                "data": [
                    {
                        "symbol": SYM,
                        "timestamp": start_us // 1000 + 5000,
                        "last_price": "10.15",
                        "prev_close": "10.0",
                        "volume": 500,
                        "amount": "5075.0",
                    }
                ]
            },
            "v1/klines/ex-factors": {
                "data": {SYM: [{"ex_factor": "1.0465191932", "timestamp": at_us(DAY, "00:00:00") // 1000}]},
            },
        }
    )
    clock = FakeClock(at_us(DAY, "16:00:00"))
    src = TickFlowSource(TickFlowConfig(), transport=transport, now_us_fn=clock.now_us)
    seen: list[Quote] = []

    async def scenario() -> None:
        batch = await src.history(HistoryRequest(symbols=(SYM,), period="5m", start_us=start_us, end_us=end_us))
        assert isinstance(batch, BarBatch)
        assert batch.columns["open_e4"] == (101_234,)
        assert batch.columns["close_e4"] == (101_500,)
        assert batch.columns["amount_e4"] == (50_750_000,)
        assert batch.columns["bar_end_us"] == (end_us,) and batch.columns["final"] == (1,)
        assert batch.sources == ("tickflow",)
        assert batch.derivations == ("NATIVE",)
        call = transport.calls[-1]
        assert call[0] == "v1/klines" and call[1]["adjust"] == "none" and call[1]["start_time"] == str(start_us // 1000)

        async def on_q(q: Quote) -> None:
            seen.append(q)

        sub = await src.subscribe_quotes([SYM], on_q)
        await src.poll_quotes_once()
        assert len(seen) == 1
        assert seen[0].src_gen == 1 and seen[0].src_seq is None and seen[0].last_e4 == 101_500
        assert seen[0].prev_close_e4 == 100_000
        sub.close()

        divs = await src.dividend_factors(symbols=[SYM], start_day=DAY, end_day=DAY)
        assert len(divs) == 1 and divs[0].factor_e8 == 104_651_919 and divs[0].ex_date == DAY

        with pytest.raises(DataSourceError) as no_tick:
            await src.history(HistoryRequest(symbols=(SYM,), period="tick", start_us=start_us, end_us=end_us))
        assert no_tick.value.code == "E_UNSUPPORTED"

    asyncio.run(scenario())


def test_source_router_refuses_external_source_claiming_reference_at_startup() -> None:
    clock = FakeClock(at_us(DAY, "09:29:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    rogue = FakeMarketSource("ext_rogue", roles=frozenset({"SIGNAL", "REFERENCE"}))
    with pytest.raises(ReferenceRoleForbiddenError):
        router.register_source(rogue, is_external=True, role="SIGNAL")

    qpd = FakeMarketSource("qmt_qpd", roles=frozenset({"SIGNAL", "REFERENCE"}), heavy_gate=True)
    reg = router.register_source(qpd, is_external=False, role="SIGNAL", is_fallback=True)
    assert reg.source_id == "qmt_qpd"
    assert isinstance(reg.source, HeavyGateGuard)


def test_heavy_gate_guard_enforces_concurrency_symbols_ranges_and_intraday_block() -> None:
    intraday_clock = FakeClock(at_us(DAY, "10:00:00"))
    after_hours_clock = FakeClock(at_us(DAY, "16:00:00"))
    inner = FakeMarketSource(
        "qmt_qpd",
        roles=frozenset({"SIGNAL", "REFERENCE"}),
        heavy_gate=True,
        history_delay_s=0.03,
    )
    guard = HeavyGateGuard(inner, config=HeavyGateConfig(), clock=intraday_clock, calendar=CAL)

    async def scenario() -> None:
        too_many = tuple(f"{600000 + i:06d}.SH" for i in range(51))
        with pytest.raises(DataSourceError) as exc:
            await guard.history(
                HistoryRequest(
                    symbols=too_many,
                    period="5m",
                    start_us=at_us(DAY, "09:30:00"),
                    end_us=at_us(DAY, "10:00:00"),
                )
            )
        assert exc.value.code == "E_HEAVY_LIMIT"

        day_us = 86_400 * 1_000_000
        t0 = at_us(DAY, "09:30:00")
        for period, bad_days in (("tick", 2), ("5m", 32), ("1d", 3661)):
            with pytest.raises(DataSourceError) as exc2:
                await guard.history(
                    HistoryRequest(symbols=(SYM,), period=period, start_us=t0, end_us=t0 + bad_days * day_us)
                )
            assert exc2.value.code == "E_HEAVY_LIMIT"

        req = HistoryRequest(symbols=(SYM,), period="5m", start_us=t0, end_us=t0 + 300_000_000)
        await asyncio.gather(guard.history(req), guard.history(req), guard.history(req), guard.history(req))
        assert inner.max_concurrent_history == 2

        dl_req = DownloadRequest(symbols=(SYM,), period="5m", start_day=DAY, end_day=DAY)
        with pytest.raises(DataSourceError) as exc3:
            await guard.download_history(dl_req)
        assert exc3.value.code == "E_INTRADAY_DOWNLOAD_FORBIDDEN"

        guard_after = HeavyGateGuard(inner, config=HeavyGateConfig(), clock=after_hours_clock, calendar=CAL)
        job = await guard_after.download_history(dl_req)
        assert job.state == "QUEUED"

    asyncio.run(scenario())


def test_source_router_switch_vs_reconnect_and_require_single_source() -> None:
    clock = FakeClock(at_us(DAY, "09:32:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    mixed_bars = (
        _sample_bar("vendor_a", "09:30:00", "09:35:00"),
        _sample_bar("vendor_b", "09:35:00", "09:40:00"),
    )
    src_a = FakeMarketSource("vendor_a", history_bars=mixed_bars)
    src_b = FakeMarketSource("vendor_b")
    router.register_source(src_a, is_external=True, role="SIGNAL", make_active=True)
    router.register_source(src_b, is_external=True, role="SIGNAL")

    async def scenario() -> None:
        req = HistoryRequest(
            symbols=(SYM,),
            period="5m",
            start_us=at_us(DAY, "09:30:00"),
            end_us=at_us(DAY, "09:40:00"),
        )
        with pytest.raises(MixedSourceError):
            await router.history(req, require_single_source=True)
        allowed = await router.history(req, require_single_source=False)
        assert isinstance(allowed, BarBatch) and len(allowed.segments) == 2

        rec_evs = await router.reconnect_signal_source()
        assert [e.kind for e in rec_evs] == ["GAP"]

        sw_evs = await router.switch_signal_source("vendor_b")
        assert [e.kind for e in sw_evs] == ["SOURCE_CHANGED", "GAP"]
        assert router.active_signal_source_id == "vendor_b"

    asyncio.run(scenario())


class _SubscribingSource(FakeMarketSource):
    """Records subscriptions; `fail_next` makes the next subscribe raise; `close_error` makes close() raise."""

    def __init__(self, source_id: str, **kw: Any) -> None:
        super().__init__(source_id, **kw)
        self.subs: list[_FakeSub] = []
        self.fail_next = False
        self.close_error = False

    async def subscribe_quotes(
        self, symbols: Sequence[Symbol], on_quote: Callable[[Quote], Awaitable[None]]
    ) -> _FakeSub:
        if self.fail_next:
            self.fail_next = False
            raise DataSourceError("E_SESSION_CLOSED", "gateway down")
        sub = _FakeSub()
        self.subs.append(sub)
        return sub

    async def close(self) -> None:
        self.closed = True
        if self.close_error:
            raise RuntimeError("close failed")


def _live_quote(source: str, *, stale: bool = False) -> Quote:
    return Quote(
        symbol=SYM, exch_ts_ms=at_us(DAY, "09:31:00") // 1000, recv_us=at_us(DAY, "09:31:00"), last_e4=100_000,
        source=source, src_gen=1, stale=stale,
    )


def test_router_mark_source_stale_until_first_non_stale_quote_and_trusted_signal_only_role() -> None:
    clock = FakeClock(at_us(DAY, "09:31:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    both = FakeMarketSource("qmt_both", roles=frozenset({"SIGNAL", "REFERENCE"}))
    with pytest.raises(DataSourceError) as exc:
        router.register_source(both, is_external=False, role="SIGNAL", exclusive_role=True)
    assert exc.value.code == "E_ROLE"
    src = _SubscribingSource("qmt_qpd", heavy_gate=True)
    reg = router.register_source(src, is_external=False, role="SIGNAL", make_active=True, exclusive_role=True)
    assert reg.status == "OK" and router.active_signal_source_id == "qmt_qpd"
    router.mark_source_stale("qmt_qpd", "awaiting subscription")
    assert [(m.health.status, m.health.last_error) for m in router.source_metrics()] == [
        ("STALE", "awaiting subscription")
    ]

    async def scenario() -> None:
        await router.subscribe_signal_quotes([SYM])
        assert router.source_metrics()[0].health.status == "STALE"  # subscribed is not healthy yet
        await router.ingest_quote(_live_quote("qmt_qpd", stale=True))
        assert router.source_metrics()[0].health.status == "STALE"
        await router.ingest_quote(_live_quote("qmt_qpd"))
        assert router.source_metrics()[0].health.status == "OK"
        assert router.active_signal_source_id == "qmt_qpd"  # no failover side effect

    asyncio.run(scenario())


def test_router_resubscribe_is_make_before_break_and_close_reaches_every_source() -> None:
    clock = FakeClock(at_us(DAY, "09:31:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    src = _SubscribingSource("vendor_a")
    other = _SubscribingSource("vendor_b")
    router.register_source(src, is_external=True, role="SIGNAL", make_active=True)
    router.register_source(other, is_external=True, role="SIGNAL")

    async def scenario() -> None:
        await router.subscribe_signal_quotes([SYM])
        first = src.subs[0]
        src.fail_next = True
        with pytest.raises(DataSourceError):
            await router.subscribe_signal_quotes([SYM])
        assert not first.closed  # the failed resubscribe keeps the existing subscription
        await router.subscribe_signal_quotes([SYM])
        assert first.closed and not src.subs[1].closed
        src.close_error = True
        await router.close()
        assert src.closed and other.closed and src.subs[1].closed

    asyncio.run(scenario())


def test_memory_bar_cache_seq_frozen_reads_and_m2_store_stub() -> None:
    cache = MemoryBarCache(max_bars_per_series=10)
    b1 = _sample_bar("vendor_a", "09:30:00", "09:35:00", close_e4=100_000)
    b2 = _sample_bar("vendor_b", "09:35:00", "09:40:00", close_e4=101_000)
    cache.put_bar(b1, publish_seq=1)
    cache.put_bar(b2, publish_seq=2)

    s1 = cache.bars(symbol=SYM, period="5m", count=10, max_seq=1, require_single_source=True)
    assert s1.sources == ("vendor_a",)

    with pytest.raises(MixedSourceError):
        cache.bars(symbol=SYM, period="5m", count=10, max_seq=2, require_single_source=True)

    stub = ParquetDuckDbStoreStub("unused-m2-store")
    with pytest.raises(ColumnarStoreUnavailableError):
        stub.open()
