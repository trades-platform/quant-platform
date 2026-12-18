"""`QmtMarketDataSource`: MarketDataSource over its own `qpd-<execution_group>` qmt-gateway session.

Prices are fetched already adjusted by QMT (`dividend_type`) and never adjusted here; the adapter only gates the
mode, converts float64 cells to fixed point on canonical bar windows and splits ranges to the Gateway span caps.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections.abc import Awaitable, Callable, Sequence, Set
from datetime import date, timedelta
from typing import Any, Literal, Protocol

from qmt_gateway.domain import models as gw_models
from qmt_gateway.domain import nb_wire as w
from qmt_gateway.errors import GatewayError
from qmt_gateway.sdk.client import GatewayClient
from qmt_gateway.sdk.types import TERMINAL_STATES, ClientHandlers, ClientState

from qp_broker_qmt.config import QmtDataConfig
from qp_broker_qmt.mapping import (
    MINUTE_BAR_PERIODS,
    NATIVE_BAR_PERIODS,
    MappingError,
    map_dividend_factor,
    map_download_job,
    map_instrument_detail,
    map_market_table_bars,
    map_market_table_ticks,
    map_quote,
    to_gw_dividend_type,
)
from qp_contracts import rules as qp_rules
from qp_contracts.enums import M1_ADJUST_MODES, AdjustMode, BarPeriod, Derivation
from qp_contracts.ids import is_valid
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
    SourceSegment,
    TickBatch,
    TradingCalendar,
)

QPD_NATIVE_BAR_PERIODS: frozenset[BarPeriod] = frozenset({"1m", "5m", "15m", "30m", "60m", "1d"})
QPD_ROLLUP_PAIRS: frozenset[tuple[BarPeriod, BarPeriod]] = frozenset({("120m", "60m")})
# `get_market_data` count=-1 range caps in inclusive calendar days (qmt-gateway northbound span_cap_days).
SPAN_CAP_DAYS: dict[str, int] = {"tick": 1, **{p: 31 for p in MINUTE_BAR_PERIODS}, "1d": 3660}
_BAR_FIELDS: tuple[str, ...] = ("time", "open", "high", "low", "close", "volume", "amount")
_TICK_FIELDS: tuple[str, ...] = ("time", "lastPrice", "volume", "amount")
CalendarMarket = Literal["CN_A", "SH", "SZ"]
# The Gateway knows exchanges only (VALID_MARKETS = {"SH", "SZ"}); the A-share calendar is the SH one.
_GATEWAY_MARKET: dict[CalendarMarket, str] = {"CN_A": "SH", "SH": "SH", "SZ": "SZ"}
_CALENDAR_BACK_DAYS = 3660
_CALENDAR_AHEAD_DAYS = 366
_LOG = logging.getLogger("qp.broker_qmt.qpd")

# (state, terminal): `state` is the SDK `ClientState` value ("LIVE", "BACKOFF", ...); `terminal` is True for states
# the client never leaves (REPLACED / FAILED / CLOSED) -- the next call then opens a fresh client.
ConnectionListener = Callable[[str, bool], None]


class QmtDataSourceError(MappingError):
    """Structured read error (`E_ADJUST_UNSUPPORTED`, `E_UNSUPPORTED`, `E_HISTORY_UNAVAILABLE`, ...)."""


class _DataClient(Protocol):
    """Read-only subset of `GatewayClient` used by the qpd adapter (tests inject fakes)."""

    @property
    def state(self) -> ClientState: ...

    async def start(self) -> None: ...

    async def close(self) -> None: ...

    async def get_market_data(
        self,
        *,
        symbols: Sequence[str],
        period: str,
        start_time: str = "",
        end_time: str = "",
        count: int = -1,
        fields: Sequence[str] | None = None,
        dividend_type: str = "none",
        fill_data: bool = True,
        timeout: float | None = None,
    ) -> w.NbMarketData: ...

    async def subscribe_quotes(self, symbols: Sequence[str]) -> w.SubscribeQuotesResultDTO: ...

    async def unsubscribe_quotes(self, symbols: Sequence[str]) -> w.UnsubscribeQuotesResultDTO: ...

    async def get_snapshot(
        self, *, symbols: Sequence[str], level: str = "LEVEL_1", fallback: bool = False
    ) -> w.GetSnapshotResultDTO: ...

    async def get_instrument_detail(self, *, symbol: str) -> w.GetInstrumentDetailResultDTO: ...

    async def get_trading_dates(self, *, market: str, start_date: str, end_date: str) -> w.GetTradingDatesResultDTO: ...

    async def get_divid_factors(
        self, *, symbol: str, start_date: str = "", end_date: str = ""
    ) -> w.GetDividFactorsResultDTO: ...

    async def download_history_data(
        self, *, symbols: Sequence[str], period: str, start_date: str, end_date: str
    ) -> w.DownloadJobResultDTO: ...

    async def download_status(self, *, job_id: str) -> w.DownloadJobResultDTO: ...


DataClientFactory = Callable[[QmtDataConfig, ClientHandlers], _DataClient]


def _default_client(cfg: QmtDataConfig, handlers: ClientHandlers) -> _DataClient:
    client: _DataClient = GatewayClient(
        cfg.url, cfg.identity, cfg.secret, accounts=cfg.accounts, handlers=handlers, **cfg.client_kwargs()
    )
    return client


def _wall_us() -> int:
    return time.time_ns() // 1000


def _day(text: str) -> date:
    return date(int(text[0:4]), int(text[4:6]), int(text[6:8]))


def _fmt(day: date) -> str:
    return day.strftime("%Y%m%d")


def day_chunks(first_day: str, last_day: str, cap_days: int) -> list[tuple[str, str]]:
    """Split the inclusive calendar-day range into consecutive chunks of at most `cap_days` days."""
    out: list[tuple[str, str]] = []
    cur, last = _day(first_day), _day(last_day)
    while cur <= last:
        end = min(cur + timedelta(days=cap_days - 1), last)
        out.append((_fmt(cur), _fmt(end)))
        cur = end + timedelta(days=1)
    return out


def query_times(period: str, first_day: str, last_day: str) -> tuple[str, str]:
    """`1d` takes 8-digit `YYYYMMDD`; minute periods and ticks take 14-digit times (an 8-digit end would truncate the
    last day to 00:00:00)."""
    if period == "1d":
        return first_day, last_day
    return f"{first_day}000000", f"{last_day}235959"


def build_bar_batch(
    symbol: str, period: str, bars: Sequence[Bar], *, adjust_mode: AdjustMode, anchor_day: str | None
) -> BarBatch:
    columns: dict[str, tuple[int, ...]] = {
        "bar_start_us": tuple(b.bar_start_us for b in bars),
        "bar_end_us": tuple(b.bar_end_us for b in bars),
        "open_e4": tuple(b.open_e4 for b in bars),
        "high_e4": tuple(b.high_e4 for b in bars),
        "low_e4": tuple(b.low_e4 for b in bars),
        "close_e4": tuple(b.close_e4 for b in bars),
        "volume": tuple(b.volume for b in bars),
        "amount_e4": tuple(b.amount_e4 for b in bars),
        "final": tuple(int(b.final) for b in bars),
        "complete": tuple(int(b.complete) for b in bars),
        "source_changed": tuple(int(b.source_changed) for b in bars),
    }
    derivations: tuple[Derivation, ...] = tuple(b.derivation for b in bars)
    segments = (
        (SourceSegment(start_idx=0, end_idx=len(bars), source=bars[0].source, derivation=bars[0].derivation),)
        if bars
        else ()
    )
    return BarBatch(
        symbol=symbol,
        period=period,
        columns=columns,
        sources=tuple(b.source for b in bars),
        derivations=derivations,
        segments=segments,
        adjust_mode=adjust_mode,
        anchor_day=anchor_day,
    )


class _QuoteSubscription:
    def __init__(self, owner: QmtMarketDataSource, sub_id: int) -> None:
        self._owner = owner
        self._sub_id = sub_id

    def close(self) -> None:
        self._owner._drop_subscription(self._sub_id)


class QmtMarketDataSource:
    """REFERENCE (+ optional SIGNAL) market data from QMT through an independent `qpd-` Gateway session."""

    def __init__(
        self,
        cfg: QmtDataConfig,
        *,
        client_factory: DataClientFactory | None = None,
        now_us: Callable[[], int] | None = None,
        anchor_day_fn: Callable[[], Awaitable[str]] | None = None,
    ) -> None:
        self._cfg = cfg
        self._factory = client_factory or _default_client
        self._now_us = now_us or _wall_us
        self._anchor_day_fn = anchor_day_fn
        self._client: _DataClient | None = None
        self._start_lock = asyncio.Lock()
        self._src_gen = 0
        self._last_state: ClientState | None = None
        self._subs: dict[int, tuple[frozenset[str], Callable[[Quote], Awaitable[None]]]] = {}
        self._sub_ids = itertools.count(1)
        self._bg: set[asyncio.Task[Any]] = set()
        self._client_token: object | None = None
        self._conn_listeners: list[ConnectionListener] = []
        self._calendar_cache: tuple[str, TradingCalendar] | None = None
        self._caps = DataCaps(
            source_id=cfg.source_id,
            roles=cfg.roles,
            heavy_gate=True,
            max_symbols_per_call=cfg.max_symbols_per_call,
            has_native_seq=False,
            supports_tick_history=True,
            supports_download=True,
            native_bar_periods=QPD_NATIVE_BAR_PERIODS,
            rollup_pairs=QPD_ROLLUP_PAIRS,
            stable_final_history=cfg.stable_final_history,
            supported_adjust_modes=cfg.supported_adjust_modes & M1_ADJUST_MODES,
        )

    @property
    def identity(self) -> str:
        return self._cfg.identity

    @property
    def src_gen(self) -> int:
        return self._src_gen

    def caps(self) -> DataCaps:
        return self._caps

    # ------------------------------------------------------------------ session

    def add_connection_listener(self, listener: ConnectionListener) -> None:
        """Synchronous, fast hook called on every connection state change of the current client."""
        self._conn_listeners.append(listener)

    def _on_connection_state(self, state: ClientState, _detail: str | None) -> None:
        # Every (re)entry into LIVE starts a new source generation: quotes before and after a reconnect never mix.
        if state is ClientState.LIVE and self._last_state is not ClientState.LIVE:
            self._src_gen += 1
        self._last_state = state
        for listener in tuple(self._conn_listeners):
            try:
                listener(state.value, state in TERMINAL_STATES)
            except Exception:
                _LOG.exception("qpd connection listener failed")

    def _client_handlers(self) -> ClientHandlers:
        # State changes of a client that was already replaced or closed are ignored.
        token = object()
        self._client_token = token

        def on_state(state: ClientState, detail: str | None) -> None:
            if self._client_token is token:
                self._on_connection_state(state, detail)

        return ClientHandlers(on_quote=self._on_quote, on_connection_state=on_state)

    async def _on_quote(self, snap: gw_models.QuoteSnapshot) -> None:
        # Deduplicated: a make-before-break resubscription briefly holds the same callback twice.
        targets = list(dict.fromkeys(cb for symbols, cb in list(self._subs.values()) if snap.symbol in symbols))
        if not targets:
            return
        quote = map_quote(snap, source=self._cfg.source_id, src_gen=self._src_gen)
        for cb in targets:
            await cb(quote)

    async def start(self) -> None:
        await self._ensure_client()

    async def _ensure_client(self) -> _DataClient:
        """The current client; a client in a terminal state (REPLACED / FAILED / CLOSED) is closed and replaced.

        Subscriptions survive in-session reconnects (the SDK re-subscribes its desired set on every new session and
        `_subs` is kept); after a replacement the owner re-subscribes (qp-data's subscribe loop does).
        """
        async with self._start_lock:
            client = self._client
            if client is not None and client.state in TERMINAL_STATES:
                self._client, self._client_token = None, None
                try:
                    await client.close()
                except Exception as exc:
                    _LOG.warning("closing terminal qpd client failed: %s", type(exc).__name__)
                client = None
            if client is None:
                client = self._factory(self._cfg, self._client_handlers())
                await client.start()
                self._client = client
            return client

    async def close(self) -> None:
        for task in list(self._bg):
            task.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        self._subs.clear()
        client, self._client, self._client_token = self._client, None, None
        if client is not None:
            await client.close()

    # ------------------------------------------------------------------ history

    def _check_request(self, req: HistoryRequest) -> str:
        if len(req.symbols) != 1:
            raise QmtDataSourceError("E_BAD_REQUEST", "history() serves exactly one symbol per batch")
        # The adjust mode is checked first: ticks and periods outside the seven bar periods are NONE-only.
        if qp_rules.check_adjust_mode(self._caps, req.period, req.adjust_mode) is not None:
            raise QmtDataSourceError(
                "E_ADJUST_UNSUPPORTED", f"adjust_mode {req.adjust_mode} not served for period {req.period!r}"
            )
        if req.period != "tick" and req.period not in NATIVE_BAR_PERIODS:
            raise QmtDataSourceError("E_UNSUPPORTED", f"QMT has no native history for period {req.period!r}")
        return req.symbols[0]

    async def _fetch_tables(self, symbol: str, req: HistoryRequest, fields: tuple[str, ...]) -> list[w.NbMarketTable]:
        client = await self._ensure_client()
        first_day = qp_rules.trading_day_of_us(req.start_us)
        last_day = qp_rules.trading_day_of_us(req.end_us - 1)
        dividend_type = to_gw_dividend_type(req.adjust_mode)
        tables: list[w.NbMarketTable] = []
        for lo, hi in day_chunks(first_day, last_day, SPAN_CAP_DAYS[req.period]):
            start_time, end_time = query_times(req.period, lo, hi)
            try:
                res = await client.get_market_data(
                    symbols=[symbol],
                    period=req.period,
                    start_time=start_time,
                    end_time=end_time,
                    count=-1,
                    fields=list(fields),
                    dividend_type=dividend_type,
                    fill_data=False,
                )
            except (GatewayError, OSError) as exc:  # OSError covers TimeoutError / connection errors
                code = exc.code if isinstance(exc, GatewayError) else type(exc).__name__
                raise QmtDataSourceError("E_HISTORY_UNAVAILABLE", f"get_market_data {lo}..{hi}: {code}") from exc
            table = res.data.get(symbol)
            if table is None:
                # No table for the symbol is "not fetched", never an empty block: only a zero-row table is empty.
                raise QmtDataSourceError("E_HISTORY_UNAVAILABLE", f"get_market_data {lo}..{hi}: no table for {symbol}")
            tables.append(table)
        return tables

    async def anchor_day(self) -> str:
        """Read anchor day D: today (UTC+8) when it is a trading day, else the latest earlier trading day."""
        if self._anchor_day_fn is not None:
            return await self._anchor_day_fn()
        today = qp_rules.trading_day_of_us(self._now_us())
        cal = await self.calendar(market="CN_A")
        # The calendar is requested through today + _CALENDAR_AHEAD_DAYS, so a last day before today means it does not
        # cover today (a holiday would still have later days): there is no read anchor day then.
        if not cal.days or cal.days[-1] < today:
            last = cal.days[-1] if cal.days else None
            raise QmtDataSourceError("E_CALENDAR", f"trading calendar does not cover {today} (last day {last})")
        past = [d for d in cal.days if d <= today]
        if not past:
            raise QmtDataSourceError("E_CALENDAR", f"trading calendar has no day on or before {today}")
        return past[-1]

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        """Upstream history in `req.adjust_mode`, one symbol per batch.

        History bars carry `src_gen` = the source generation current when they were read (the quote session
        generation, 0 before the first LIVE session); it identifies the read, not the session the bar was formed in.
        """
        symbol = self._check_request(req)
        if req.period == "tick":
            by_ms: dict[int, tuple[int, int, int]] = {}
            if req.end_us > req.start_us:
                for table in await self._fetch_tables(symbol, req, _TICK_FIELDS):
                    part = map_market_table_ticks(table, start_us=req.start_us, end_us=req.end_us)
                    for i, ts in enumerate(part["exch_ts_ms"]):
                        by_ms[ts] = (part["last_e4"][i], part["volume"][i], part["amount_e4"][i])
            stamps = sorted(by_ms)
            cols: dict[str, tuple[int, ...]] = {
                "exch_ts_ms": tuple(stamps),
                "last_e4": tuple(by_ms[t][0] for t in stamps),
                "volume": tuple(by_ms[t][1] for t in stamps),
                "amount_e4": tuple(by_ms[t][2] for t in stamps),
            }
            n = len(stamps)
            seg = (SourceSegment(start_idx=0, end_idx=n, source=self._cfg.source_id, derivation="NATIVE"),) if n else ()
            return TickBatch(symbol=symbol, columns=cols, sources=(self._cfg.source_id,) * n, segments=seg)

        anchor = await self.anchor_day()
        by_start: dict[int, Bar] = {}
        if req.end_us > req.start_us:
            for table in await self._fetch_tables(symbol, req, _BAR_FIELDS):
                for bar in map_market_table_bars(
                    symbol,
                    req.period,
                    table,
                    source=self._cfg.source_id,
                    src_gen=self._src_gen,
                    adjust_mode=req.adjust_mode,
                    start_us=req.start_us,
                    end_us=req.end_us,
                    final_before_day=anchor,
                    require_volume_amount=True,
                ):
                    by_start[bar.bar_start_us] = bar
        bars = [by_start[k] for k in sorted(by_start)]
        anchored = req.adjust_mode in ("FRONT", "FRONT_RATIO")
        return build_bar_batch(
            symbol, req.period, bars, adjust_mode=req.adjust_mode, anchor_day=anchor if anchored else None
        )

    # ------------------------------------------------------------------ quotes

    async def subscribe_quotes(
        self,
        symbols: Sequence[str],
        on_quote: Callable[[Quote], Awaitable[None]],
    ) -> _QuoteSubscription:
        syms = frozenset(symbols)
        if not syms:
            raise QmtDataSourceError("E_BAD_REQUEST", "subscribe_quotes needs at least one symbol")
        client = await self._ensure_client()
        sub_id = next(self._sub_ids)
        self._subs[sub_id] = (syms, on_quote)
        sub = _QuoteSubscription(self, sub_id)
        failed: dict[str, str] = {}
        confirmed: set[str] = set()
        try:
            for chunk in _chunks(sorted(syms), self._cfg.max_symbols_per_call):
                res = await client.subscribe_quotes(chunk)
                failed.update(res.failed)
                confirmed.update(s for s in chunk if s not in res.failed)
        except BaseException:
            # Failed first subscription (session possibly down): drop it locally only -- an unsubscribe RPC for
            # unconfirmed symbols would just leave one more background task per retry.
            self._drop_subscription(sub_id, unsubscribe=frozenset())
            raise
        if failed:
            self._drop_subscription(sub_id, unsubscribe=frozenset(confirmed))
            raise QmtDataSourceError("E_BAD_REQUEST", f"quote subscription rejected: {sorted(failed)}")
        return sub

    def _drop_subscription(self, sub_id: int, *, unsubscribe: Set[str] | None = None) -> None:
        """Remove the local subscription; unsubscribe its no longer wanted symbols (only `unsubscribe` if given)."""
        entry = self._subs.pop(sub_id, None)
        client = self._client
        if entry is None or client is None:
            return
        still = set().union(*(s for s, _ in self._subs.values())) if self._subs else set()
        wanted = entry[0] if unsubscribe is None else entry[0] & unsubscribe
        orphaned = sorted(wanted - still)
        if orphaned:
            task = asyncio.get_running_loop().create_task(self._unsubscribe(client, orphaned))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)

    @staticmethod
    async def _unsubscribe(client: _DataClient, symbols: list[str]) -> None:
        try:
            await client.unsubscribe_quotes(symbols)
        except Exception as exc:  # best effort: never an unretrieved task exception
            code = exc.code if isinstance(exc, GatewayError) else type(exc).__name__
            _LOG.warning("unsubscribe_quotes(%d symbols) failed: %s", len(symbols), code)

    # ------------------------------------------------------------------ reference data

    async def calendar(self, *, market: str) -> TradingCalendar:
        cal_market = next((m for m in _GATEWAY_MARKET if m == market), None)
        if cal_market is None:
            raise QmtDataSourceError("E_BAD_REQUEST", f"unsupported market {market!r}")
        gw_market = _GATEWAY_MARKET[cal_market]
        today = qp_rules.trading_day_of_us(self._now_us())
        key = f"{market}:{today}"
        if self._calendar_cache is not None and self._calendar_cache[0] == key:
            return self._calendar_cache[1]
        client = await self._ensure_client()
        try:
            res = await client.get_trading_dates(
                market=gw_market,
                start_date=_fmt(_day(today) - timedelta(days=_CALENDAR_BACK_DAYS)),
                end_date=_fmt(_day(today) + timedelta(days=_CALENDAR_AHEAD_DAYS)),
            )
        except GatewayError as exc:
            raise QmtDataSourceError("E_CALENDAR", f"get_trading_dates({gw_market}): {exc.code}") from exc
        days = sorted(set(res.dates))
        bad = [d for d in days if not is_valid("trading_day", d)]
        if bad:
            raise QmtDataSourceError("E_BAD_DATA", f"invalid trading dates from gateway: {bad[:3]}")
        cal = TradingCalendar(market=cal_market, days=tuple(days))
        self._calendar_cache = (key, cal)
        return cal

    async def instrument(self, *, symbol: str) -> InstrumentMeta:
        client = await self._ensure_client()
        res = await client.get_instrument_detail(symbol=symbol)
        return map_instrument_detail(res.detail, source=self._cfg.source_id)

    async def snapshot(self, *, symbols: Sequence[str]) -> tuple[Quote, ...]:
        client = await self._ensure_client()
        out: list[Quote] = []
        for chunk in _chunks(list(dict.fromkeys(symbols)), self._cfg.max_symbols_per_call):
            res = await client.get_snapshot(symbols=chunk, level="LEVEL_1", fallback=False)
            for sym in chunk:
                entry = res.entries.get(sym)
                if entry is None or entry.q is None:
                    continue
                out.append(
                    map_quote(
                        entry.q,
                        source=self._cfg.source_id,
                        src_gen=self._src_gen,
                        age_ms=entry.age_ms,
                        stale_override=entry.stale,
                    )
                )
        return tuple(out)

    async def dividend_factors(
        self,
        *,
        symbols: Sequence[str],
        start_day: str,
        end_day: str,
    ) -> tuple[DividendFactor, ...]:
        client = await self._ensure_client()
        out: list[DividendFactor] = []
        for sym in dict.fromkeys(symbols):
            res = await client.get_divid_factors(symbol=sym, start_date=start_day, end_date=end_day)
            for rec in res.factors:
                mapped = map_dividend_factor(sym, rec, source=self._cfg.source_id)
                if mapped is not None:
                    out.append(mapped)
        return tuple(out)

    async def download_history(self, req: DownloadRequest) -> DownloadJob:
        if req.period not in w.PERIODS:
            raise QmtDataSourceError("E_UNSUPPORTED", f"QMT cannot download period {req.period!r}")
        client = await self._ensure_client()
        res = await client.download_history_data(
            symbols=list(req.symbols), period=req.period, start_date=req.start_day, end_date=req.end_day
        )
        return map_download_job(res.job)

    async def download_status(self, *, job_id: str) -> DownloadJob:
        client = await self._ensure_client()
        res = await client.download_status(job_id=job_id)
        return map_download_job(res.job)


def _chunks(items: Sequence[str], size: int) -> list[list[str]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


__all__ = [
    "QPD_NATIVE_BAR_PERIODS",
    "QPD_ROLLUP_PAIRS",
    "SPAN_CAP_DAYS",
    "ConnectionListener",
    "DataClientFactory",
    "QmtDataSourceError",
    "QmtMarketDataSource",
    "build_bar_batch",
    "day_chunks",
    "query_times",
]
