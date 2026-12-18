"""QmtMarketDataSource (qpd): caps, adjust-mode gating, QMT query formats/chunking, canonical windows, quotes."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
from qmt_gateway.domain import models as gw_models
from qmt_gateway.domain import nb_wire as w
from qmt_gateway.errors import GatewayError
from qmt_gateway.sdk.types import ClientHandlers, ClientState

from qp_broker_qmt import QmtDataConfig
from qp_broker_qmt import mapping as m
from qp_broker_qmt.data_source import QmtDataSourceError, QmtMarketDataSource, day_chunks, query_times
from qp_contracts import rules
from qp_contracts.enums import AdjustMode
from qp_contracts.model.market import BarBatch, DownloadRequest, HistoryRequest, Quote, TickBatch

SYM = "600000.SH"
TODAY = "20261217"  # a Thursday; D = TODAY


def _cfg(**over: Any) -> QmtDataConfig:
    kw: dict[str, Any] = {
        "url": "tcp://127.0.0.1:9001",
        "identity": "qpd-main",
        "secret": "synthetic-test-val-00",
        "gateway_id": "gw-1",
        "accounts": ("acc_stock_1",),
    }
    kw.update(over)
    return QmtDataConfig(**kw)


def _table(stamps: Sequence[str], rows: Sequence[Sequence[Any]]) -> w.NbMarketTable:
    return w.NbMarketTable(
        columns=["open", "high", "low", "close", "volume", "amount"], index=list(stamps), rows=[list(r) for r in rows]
    )


@dataclass
class FakeClient:
    handlers: ClientHandlers
    tables: dict[str, w.NbMarketTable] = field(default_factory=dict)
    md_error: BaseException | None = None
    dates: tuple[str, ...] = ("20261218", "20261215", "20261216", "20261217", "20261221")
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    started: bool = False
    closed: bool = False
    state: ClientState = ClientState.CONNECTING
    sub_error: BaseException | None = None
    sub_failed: dict[str, str] = field(default_factory=dict)
    unsub_error: BaseException | None = None

    async def start(self) -> None:
        self.started = True

    async def close(self) -> None:
        self.closed = True

    async def get_market_data(self, **kw: Any) -> w.NbMarketData:
        self.calls.append(("get_market_data", kw))
        if self.md_error is not None:
            raise self.md_error
        key = f"{kw['start_time']}-{kw['end_time']}"
        table = self.tables.get(key, self.tables.get("*"))
        return w.NbMarketData(data={SYM: table} if table is not None else {})

    async def subscribe_quotes(self, symbols: Sequence[str]) -> w.SubscribeQuotesResultDTO:
        self.calls.append(("subscribe_quotes", {"symbols": list(symbols)}))
        if self.sub_error is not None:
            raise self.sub_error
        ok = [s for s in symbols if s not in self.sub_failed]
        failed = {s: r for s, r in self.sub_failed.items() if s in symbols}
        return w.SubscribeQuotesResultDTO(subscribed=ok, newly_subscribed=ok, failed=failed)

    async def unsubscribe_quotes(self, symbols: Sequence[str]) -> w.UnsubscribeQuotesResultDTO:
        self.calls.append(("unsubscribe_quotes", {"symbols": list(symbols)}))
        if self.unsub_error is not None:
            await asyncio.sleep(0)
            raise self.unsub_error
        return w.UnsubscribeQuotesResultDTO(unsubscribed=list(symbols))

    async def get_snapshot(self, **kw: Any) -> w.GetSnapshotResultDTO:
        self.calls.append(("get_snapshot", kw))
        return w.GetSnapshotResultDTO(
            entries={
                SYM: w.SnapshotEntryDTO(q=_quote(stale=False), age_ms=1500, stale=True),
                "000001.SZ": w.SnapshotEntryDTO(q=None, stale=True),
            }
        )

    async def get_instrument_detail(self, **kw: Any) -> w.GetInstrumentDetailResultDTO:
        self.calls.append(("get_instrument_detail", kw))
        return w.GetInstrumentDetailResultDTO(
            detail=w.NbInstrumentDetail(symbol=SYM, exchange="SH", price_tick_e4=100, suspended=False)
        )

    async def get_trading_dates(self, **kw: Any) -> w.GetTradingDatesResultDTO:
        self.calls.append(("get_trading_dates", kw))
        return w.GetTradingDatesResultDTO(dates=list(self.dates))

    async def get_divid_factors(self, **kw: Any) -> w.GetDividFactorsResultDTO:
        self.calls.append(("get_divid_factors", kw))
        return w.GetDividFactorsResultDTO(
            factors=[
                gw_models.DividendFactor(
                    ex_date="20260615",
                    ex_ts_ms=1_781_481_600_000,
                    interest_e4=3_200,
                    allot_price_e4=0,
                    stock_bonus_bp=0,
                    stock_gift_bp=0,
                    allot_num_bp=0,
                    dr_e8=98_500_000,
                )
            ]
        )

    async def download_history_data(self, **kw: Any) -> w.DownloadJobResultDTO:
        self.calls.append(("download_history_data", kw))
        return w.DownloadJobResultDTO(
            job=w.NbDownloadJob(job_id="dl-1", state="QUEUED", total=1, done=0, failed=[], queued_us=1)
        )

    async def download_status(self, **kw: Any) -> w.DownloadJobResultDTO:
        self.calls.append(("download_status", kw))
        return w.DownloadJobResultDTO(
            job=w.NbDownloadJob(job_id="dl-1", state="DONE", total=1, done=1, failed=[], queued_us=1)
        )

    def md_calls(self) -> list[dict[str, Any]]:
        return [kw for name, kw in self.calls if name == "get_market_data"]


def _quote(*, stale: bool) -> gw_models.QuoteSnapshot:
    return gw_models.QuoteSnapshot(
        symbol=SYM,
        level="LEVEL_1",
        exch_ts_ms=1_700_000_000_000,
        recv_us=1_700_000_000_123_000,
        last_e4=105_000,
        pre_close_e4=104_000,
        bid_px_e4=[104_900],
        bid_vol=[500],
        ask_px_e4=[105_000],
        ask_vol=[600],
        stale=stale,
    )


def _source(cfg: QmtDataConfig | None = None, **client_kw: Any) -> tuple[QmtMarketDataSource, list[FakeClient]]:
    made: list[FakeClient] = []

    def factory(_cfg: QmtDataConfig, handlers: ClientHandlers) -> FakeClient:
        c = FakeClient(handlers=handlers, **client_kw)
        made.append(c)
        return c

    src = QmtMarketDataSource(cfg or _cfg(), client_factory=factory, now_us=lambda: rules.at_us(TODAY, "10:00:00"))
    return src, made


def _req(period: str, start_day: str, end_day: str, mode: AdjustMode = "NONE", **kw: Any) -> HistoryRequest:
    return HistoryRequest(
        symbols=(SYM,),
        period=period,
        start_us=kw.get("start_us", rules.at_us(start_day, "00:00:00")),
        end_us=kw.get("end_us", rules.at_us(end_day, "00:00:00")),
        adjust_mode=mode,
    )


def _bars(batch: BarBatch | TickBatch) -> list[tuple[int, int]]:
    assert isinstance(batch, BarBatch)
    return list(zip(batch.columns["bar_start_us"], batch.columns["bar_end_us"], strict=True))


# ---------------------------------------------------------------------------
# caps & gating
# ---------------------------------------------------------------------------


def test_caps_declare_native_periods_rollup_and_m1_capped_adjust_modes() -> None:
    src, _ = _source(_cfg(stable_final_history=True, supported_adjust_modes=frozenset({"NONE", "FRONT_RATIO", "BACK"})))
    caps = src.caps()
    assert caps.native_bar_periods == frozenset({"1m", "5m", "15m", "30m", "60m", "1d"})
    assert caps.rollup_pairs == frozenset({("120m", "60m")})
    assert caps.stable_final_history is True
    assert caps.supported_adjust_modes == frozenset({"NONE", "FRONT_RATIO"})
    assert (caps.source_id, caps.heavy_gate, caps.max_symbols_per_call) == ("qmt_qpd", True, 50)
    assert caps.supports_tick_history and caps.supports_download and not caps.has_native_seq
    default = _source()[0].caps()
    assert default.stable_final_history is False and default.supported_adjust_modes == frozenset({"NONE"})


@pytest.mark.parametrize("identity", ["qpx-main", "qpm-main", "main", "qpd-"])
def test_data_config_requires_qpd_prefixed_identity(identity: str) -> None:
    with pytest.raises(ValueError, match="qpd-"):
        _cfg(identity=identity)
    assert _cfg(identity="qpd-g1").identity == "qpd-g1"


@pytest.mark.parametrize(
    ("cfg_modes", "period", "mode", "code"),
    [
        (frozenset({"NONE"}), "1d", "FRONT_RATIO", "E_ADJUST_UNSUPPORTED"),
        (frozenset({"NONE", "BACK"}), "1d", "BACK", "E_ADJUST_UNSUPPORTED"),
        (frozenset({"NONE", "FRONT_RATIO"}), "tick", "FRONT_RATIO", "E_ADJUST_UNSUPPORTED"),
        (frozenset({"NONE"}), "120m", "NONE", "E_UNSUPPORTED"),
        (frozenset({"NONE"}), "1w", "NONE", "E_UNSUPPORTED"),
        # The adjust mode is checked before the period.
        (frozenset({"NONE"}), "120m", "FRONT_RATIO", "E_ADJUST_UNSUPPORTED"),
        (frozenset({"NONE", "FRONT_RATIO"}), "1w", "FRONT_RATIO", "E_ADJUST_UNSUPPORTED"),
    ],
)
def test_history_rejects_ungated_modes_and_non_native_periods_before_any_call(
    cfg_modes: frozenset[AdjustMode], period: str, mode: AdjustMode, code: str
) -> None:
    src, made = _source(_cfg(supported_adjust_modes=cfg_modes))
    with pytest.raises(QmtDataSourceError) as exc:
        asyncio.run(src.history(_req(period, "20261201", TODAY, mode)))
    assert exc.value.code == code
    assert all(not c.md_calls() for c in made)


# ---------------------------------------------------------------------------
# query formats, chunking and fill_data
# ---------------------------------------------------------------------------


def test_span_chunking_and_query_time_formats() -> None:
    assert day_chunks("20261201", "20261201", 1) == [("20261201", "20261201")]
    assert day_chunks("20261101", "20261215", 31) == [("20261101", "20261201"), ("20261202", "20261215")]
    long_range = day_chunks("20150101", "20261217", 3660)
    assert long_range == [("20150101", "20250107"), ("20250108", "20261217")]
    assert query_times("1d", "20261201", "20261217") == ("20261201", "20261217")
    assert query_times("5m", "20261201", "20261217") == ("20261201000000", "20261217235959")
    assert query_times("tick", "20261217", "20261217") == ("20261217000000", "20261217235959")


def test_daily_history_8_digit_chunks_fill_data_off_and_canonical_windows() -> None:
    cfg = _cfg(supported_adjust_modes=frozenset({"NONE", "FRONT_RATIO"}))
    table = _table(
        ["20261216", TODAY], [[10.0, 10.5, 9.9, 10.2, 1000.0, 10200.0], [10.2, 10.6, 10.1, 10.4, 900.0, 9300.0]]
    )
    src, made = _source(cfg, tables={"*": table})
    batch = asyncio.run(src.history(_req("1d", "20150101", "20261218", "FRONT_RATIO")))
    calls = made[0].md_calls()
    assert [(c["start_time"], c["end_time"]) for c in calls] == [("20150101", "20250107"), ("20250108", TODAY)]
    for c in calls:
        assert (c["dividend_type"], c["fill_data"], c["count"], c["symbols"]) == ("front_ratio", False, -1, [SYM])
    assert isinstance(batch, BarBatch)
    assert batch.adjust_mode == "FRONT_RATIO" and batch.anchor_day == TODAY
    # 1d rows land on rules.bar_windows(day, "1d") = (09:30, 15:00); final only for days before D.
    assert _bars(batch) == [rules.bar_windows("20261216", "1d")[0], rules.bar_windows(TODAY, "1d")[0]]
    assert batch.columns["final"] == (1, 0)
    assert batch.columns["open_e4"] == (100_000, 102_000)


def test_minute_history_14_digit_31_day_chunks_end_labelled_stamps_and_auction_fold() -> None:
    table = _table(
        ["20261216093000", "20261216093100", "20261216093200", "20261216113000", "20261216130100"],
        [
            [10.00, 10.00, 10.00, 10.00, 300.0, 3000.0],  # opening auction bar, folded into 09:30-09:31
            [10.01, 10.20, 9.90, 10.10, 500.0, 5050.0],
            [10.10, 10.15, 10.05, 10.12, 200.0, 2024.0],
            [10.30, 10.35, 10.25, 10.32, 100.0, 1032.0],
            [10.40, 10.45, 10.35, 10.41, 100.0, 1041.0],
        ],
    )
    src, made = _source(tables={"*": table})
    batch = asyncio.run(
        src.history(
            _req(
                "1m",
                "20261107",
                TODAY,
                start_us=rules.at_us("20261107", "00:00:00"),
                end_us=rules.at_us("20261216", "13:00:00"),
            )
        )
    )
    calls = made[0].md_calls()
    assert [(c["start_time"], c["end_time"]) for c in calls] == [
        ("20261107000000", "20261207235959"),
        ("20261208000000", "20261216235959"),
    ]
    assert all(c["fill_data"] is False and c["dividend_type"] == "none" for c in calls)
    windows = rules.bar_windows("20261216", "1m")
    # 13:01 closes 13:00-13:01, whose start equals end_us and is therefore excluded.
    assert _bars(batch) == [windows[0], windows[1], windows[119]]
    assert isinstance(batch, BarBatch)
    assert batch.columns["open_e4"][0] == 100_000 and batch.columns["close_e4"][0] == 101_000
    assert batch.columns["high_e4"][0] == 102_000 and batch.columns["low_e4"][0] == 99_000
    assert batch.columns["volume"][0] == 800 and batch.columns["amount_e4"][0] == 80_500_000
    assert batch.adjust_mode == "NONE" and batch.anchor_day is None


def test_daily_and_hourly_rows_map_onto_rules_bar_windows() -> None:
    daily = m.map_market_table_bars(SYM, "1d", _table([TODAY], [[10, 11, 9, 10.5, 1, 1]]), source="qmt_qpd", src_gen=1)
    assert (daily[0].bar_start_us, daily[0].bar_end_us) == rules.bar_windows(TODAY, "1d")[0]
    assert daily[0].bar_end_us - daily[0].bar_start_us != 86_400_000_000
    hourly = m.map_market_table_bars(
        SYM,
        "60m",
        _table([f"{TODAY}{t}" for t in ("103000", "113000", "140000", "150000")], [[10, 11, 9, 10.5, 1, 1]] * 4),
        source="qmt_qpd",
        src_gen=1,
    )
    assert [(b.bar_start_us, b.bar_end_us) for b in hourly] == list(rules.bar_windows(TODAY, "60m"))
    with pytest.raises(m.MappingError) as exc:
        m.map_market_table_bars(SYM, "5m", _table([f"{TODAY}093300"], [[10, 11, 9, 10.5, 1, 1]]), source="s", src_gen=1)
    assert exc.value.code == "E_BAD_DATA"


def test_tick_history_one_day_chunks_and_columns() -> None:
    tick_table = w.NbMarketTable(
        columns=["time", "lastPrice", "volume", "amount"],
        index=["a", "b"],
        rows=[[1_797_398_100_000, 10.5, 100.0, 1050.0], [1_797_398_103_000, 10.51, 150.0, 1575.5]],
    )
    src, made = _source(tables={"*": tick_table})
    batch = asyncio.run(src.history(_req("tick", "20261215", TODAY)))
    calls = made[0].md_calls()
    assert [(c["start_time"], c["end_time"]) for c in calls] == [
        ("20261215000000", "20261215235959"),
        ("20261216000000", "20261216235959"),
    ]
    assert isinstance(batch, TickBatch)
    assert batch.columns["last_e4"] == (105_000, 105_100)
    assert batch.columns["amount_e4"] == (10_500_000, 15_755_000)
    assert batch.sources == ("qmt_qpd", "qmt_qpd")


def test_history_bad_cells_and_gateway_failures_map_to_data_error_codes() -> None:
    cfg = _cfg(supported_adjust_modes=frozenset({"NONE", "FRONT_RATIO"}))
    nan = _source(cfg, tables={"*": _table([TODAY], [[float("nan"), 1, 1, 1, 1, 1]])})[0]
    with pytest.raises(m.MappingError) as e1:
        asyncio.run(nan.history(_req("1d", "20261201", "20261218")))
    assert e1.value.code == "E_BAD_DATA"
    neg = _source(cfg, tables={"*": _table([TODAY], [[-0.5, 1, -0.8, 0.2, 1, 1]])})[0]
    with pytest.raises(m.MappingError) as e2:
        asyncio.run(neg.history(_req("1d", "20261201", "20261218", "FRONT_RATIO")))
    assert e2.value.code == "E_ADJUST_RANGE"
    for failure in (GatewayError("E_TIMEOUT", "slow"), TimeoutError(), ConnectionResetError()):
        down = _source(cfg, md_error=failure)[0]
        with pytest.raises(QmtDataSourceError) as e3:
            asyncio.run(down.history(_req("1d", "20261201", "20261218")))
        assert e3.value.code == "E_HISTORY_UNAVAILABLE"
    no_volume = w.NbMarketTable(
        columns=["open", "high", "low", "close", "amount"], index=[TODAY], rows=[[1, 1, 1, 1, 1]]
    )
    with pytest.raises(m.MappingError) as e4:
        asyncio.run(_source(cfg, tables={"*": no_volume})[0].history(_req("1d", "20261201", "20261218")))
    assert e4.value.code == "E_BAD_DATA"
    no_amount = w.NbMarketTable(
        columns=["time", "lastPrice", "volume"], index=["a"], rows=[[1_797_398_100_000, 1.0, 1.0]]
    )
    with pytest.raises(m.MappingError) as e5:
        asyncio.run(_source(cfg, tables={"*": no_amount})[0].history(_req("tick", "20261216", TODAY)))
    assert e5.value.code == "E_BAD_DATA"


@pytest.mark.parametrize("period", ["1d", "5m", "tick"])
def test_missing_symbol_table_is_unavailable_but_a_zero_row_table_is_empty(period: str) -> None:
    src, _ = _source()  # the fake answers without a table for the symbol
    with pytest.raises(QmtDataSourceError) as exc:
        asyncio.run(src.history(_req(period, "20261216", TODAY)))
    assert exc.value.code == "E_HISTORY_UNAVAILABLE"
    columns = ["time", "lastPrice", "volume", "amount"] if period == "tick" else list(_table([], []).columns)
    empty, _ = _source(tables={"*": w.NbMarketTable(columns=columns, index=[], rows=[])})
    batch = asyncio.run(empty.history(_req(period, "20261216", TODAY)))
    assert all(len(col) == 0 for col in batch.columns.values())


@pytest.mark.parametrize("dates", [(), ("20261201", "20261210")])
def test_calendar_not_covering_today_has_no_anchor_day(dates: tuple[str, ...]) -> None:
    src, _ = _source(dates=dates)  # now = 20261217
    with pytest.raises(QmtDataSourceError) as exc:
        asyncio.run(src.anchor_day())
    assert exc.value.code == "E_CALENDAR"
    stale, made = _source(dates=dates, tables={"*": _table([TODAY], [[10, 11, 9, 10.5, 1, 1]])})
    with pytest.raises(QmtDataSourceError) as exc2:
        asyncio.run(stale.history(_req("1d", "20261201", "20261218")))
    assert exc2.value.code == "E_CALENDAR"
    assert not made[0].md_calls()
    # A holiday today still resolves to the latest earlier trading day when the calendar runs past today.
    holiday, _ = _source(dates=("20261215", "20261216", "20261218"))
    assert asyncio.run(holiday.anchor_day()) == "20261216"


# ---------------------------------------------------------------------------
# quotes and reference data
# ---------------------------------------------------------------------------


def test_subscribe_quotes_bumps_src_gen_on_each_reconnect_and_passes_stale() -> None:
    async def main() -> None:
        src, made = _source()
        got: list[Quote] = []

        async def on_quote(q: Quote) -> None:
            got.append(q)

        sub = await src.subscribe_quotes([SYM], on_quote)
        client = made[0]
        on_state = client.handlers.on_connection_state
        on_q = client.handlers.on_quote
        assert on_state is not None and on_q is not None
        on_state(ClientState.REPLAYING, None)
        on_state(ClientState.LIVE, None)
        await on_q(_quote(stale=False))
        for st in (ClientState.BACKOFF, ClientState.CONNECTING, ClientState.REPLAYING, ClientState.LIVE):
            on_state(st, None)
        await on_q(_quote(stale=True))
        assert [(q.src_gen, q.stale, q.source) for q in got] == [(1, False, "qmt_qpd"), (2, True, "qmt_qpd")]
        sub.close()
        await asyncio.sleep(0)
        await on_q(_quote(stale=False))
        assert len(got) == 2
        assert ("unsubscribe_quotes", {"symbols": [SYM]}) in client.calls
        await src.close()
        assert client.closed

    asyncio.run(main())


def _capture_loop_errors() -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: errors.append(ctx))
    return errors


def test_failed_first_subscription_retries_leave_no_background_task_or_unretrieved_error() -> None:
    async def main() -> list[dict[str, Any]]:
        errors = _capture_loop_errors()
        src, made = _source(sub_error=GatewayError("E_SESSION_CLOSED", "no session within the call timeout"))

        async def on_quote(_q: Quote) -> None:
            return None

        for _ in range(5):
            with pytest.raises(GatewayError):
                await src.subscribe_quotes([SYM, "000001.SZ"], on_quote)
            assert len(src._bg) == 0 and not src._subs
        client = made[0]
        assert len(made) == 1 and not [c for c in client.calls if c[0] == "unsubscribe_quotes"]
        await src.close()
        assert len(src._bg) == 0 and client.closed
        return errors

    errors = asyncio.run(main())
    import gc

    gc.collect()
    assert errors == []


def test_partially_rejected_subscription_unsubscribes_only_confirmed_symbols_and_swallows_failures() -> None:
    async def main() -> list[dict[str, Any]]:
        errors = _capture_loop_errors()
        src, made = _source(sub_failed={"000001.SZ": "E_INVALID_PARAM"}, unsub_error=GatewayError("E_TIMEOUT", "t"))

        async def on_quote(_q: Quote) -> None:
            return None

        with pytest.raises(QmtDataSourceError):
            await src.subscribe_quotes([SYM, "000001.SZ"], on_quote)
        client = made[0]
        # The background unsubscribe fails and is logged, never left unretrieved. Wait for it deterministically,
        # then yield once so its done-callback (which discards it from `_bg`) has run on every event loop.
        await asyncio.gather(*list(src._bg), return_exceptions=True)
        await asyncio.sleep(0)
        assert [kw for name, kw in client.calls if name == "unsubscribe_quotes"] == [{"symbols": [SYM]}]
        assert len(src._bg) == 0
        sub = await src.subscribe_quotes([SYM], on_quote)
        sub.close()
        assert len(src._bg) == 1
        await src.close()  # cancels and awaits the pending background unsubscribe
        assert len(src._bg) == 0
        return errors

    errors = asyncio.run(main())
    import gc

    gc.collect()
    assert errors == []


def test_connection_listener_and_terminal_client_replacement_keep_subscriptions() -> None:
    async def main() -> None:
        src, made = _source()
        seen: list[tuple[str, bool]] = []
        src.add_connection_listener(lambda state, terminal: seen.append((state, terminal)))
        got: list[Quote] = []

        async def on_quote(q: Quote) -> None:
            got.append(q)

        sub1 = await src.subscribe_quotes([SYM], on_quote)
        first = made[0]
        on_state = first.handlers.on_connection_state
        assert on_state is not None
        on_state(ClientState.LIVE, None)
        on_state(ClientState.BACKOFF, None)
        on_state(ClientState.LIVE, None)
        # A reconnect inside the session keeps the local subscription: quotes still reach the callback.
        assert first.handlers.on_quote is not None
        await first.handlers.on_quote(_quote(stale=False))
        assert [q.src_gen for q in got] == [2]
        first.state = ClientState.FAILED
        on_state(ClientState.FAILED, "no_progress")
        # Make-before-break resubscription on a fresh client: the same callback is delivered once per quote.
        sub2 = await src.subscribe_quotes([SYM], on_quote)
        sub1.close()
        assert len(made) == 2 and first.closed and made[1].started
        on_state(ClientState.LIVE, None)  # stale client: ignored
        second_state = made[1].handlers.on_connection_state
        assert second_state is not None
        second_state(ClientState.LIVE, None)
        assert made[1].handlers.on_quote is not None
        await made[1].handlers.on_quote(_quote(stale=False))
        assert [q.src_gen for q in got] == [2, 3]
        assert not [c for c in made[1].calls if c[0] == "unsubscribe_quotes"]
        assert seen == [("LIVE", False), ("BACKOFF", False), ("LIVE", False), ("FAILED", True), ("LIVE", False)]
        sub2.close()
        await src.close()

    asyncio.run(main())


def test_reference_methods_calendar_instrument_snapshot_dividends_downloads() -> None:
    async def main() -> None:
        src, made = _source()
        cal = await src.calendar(market="CN_A")
        assert cal.market == "CN_A" and cal.days == ("20261215", "20261216", TODAY, "20261218", "20261221")
        assert await src.anchor_day() == TODAY
        client = made[0]
        (tdc,) = [kw for name, kw in client.calls if name == "get_trading_dates"]
        assert tdc["market"] == "SH"
        meta = await src.instrument(symbol=SYM)
        assert meta.tick_e4 == 100 and meta.source == "qmt_qpd"
        quotes = await src.snapshot(symbols=[SYM, "000001.SZ"])
        assert [(q.symbol, q.age_ms, q.stale) for q in quotes] == [(SYM, 1500, True)]
        (snap_call,) = [kw for name, kw in client.calls if name == "get_snapshot"]
        assert (snap_call["level"], snap_call["fallback"]) == ("LEVEL_1", False)
        divs = await src.dividend_factors(symbols=[SYM], start_day="20260101", end_day=TODAY)
        assert [(d.ex_date, d.factor_e8) for d in divs] == [("20260615", 98_500_000)]
        job = await src.download_history(
            DownloadRequest(symbols=(SYM,), period="1d", start_day="20260101", end_day=TODAY)
        )
        assert job.state == "QUEUED"
        assert (await src.download_status(job_id="dl-1")).state == "DONE"
        with pytest.raises(QmtDataSourceError) as exc:
            await src.download_history(
                DownloadRequest(symbols=(SYM,), period="120m", start_day="20260101", end_day=TODAY)
            )
        assert exc.value.code == "E_UNSUPPORTED"

    asyncio.run(main())
