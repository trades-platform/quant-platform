"""SourceRouter: SIGNAL/REFERENCE separation, startup refusal of external REFERENCE, routing and the day barrier.

Every entry first confirms the current trading day D (`ensure_day`); inputs of another day are dropped and counted
before any health / `src_gen` state is written.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from qp_contracts.enums import ProcState
from qp_contracts.ids import RunId, SourceId, Symbol, TradingDay
from qp_contracts.model.ctl_views import DataSourceHealthView, ObsStatus, RuntimeDataView
from qp_contracts.model.market import (
    Bar,
    BarBatch,
    DataStatusEvent,
    DividendFactor,
    HistoryRequest,
    Quote,
    TickBatch,
    TradingCalendar,
)
from qp_contracts.ports.data_source import MarketDataSource, Subscription
from qp_contracts.ports.datafeed import Clock
from qp_contracts.rules import check_adjust_mode, trading_day_of_us
from qp_data.client.protocol import read_anchor_day
from qp_data.service.aggregator import BarAggregator, SealedWindow
from qp_data.service.heavy_gate import HeavyGateConfig, HeavyGateGuard
from qp_data.service.read_path import Generation, HistoryConfig, HistoryService
from qp_data.sources.base import DataSourceError, ReferenceRoleForbiddenError
from qp_data.store.memory import MemoryBarCache, assert_single_source

_LOG = logging.getLogger("qp.data.router")

StatusListener = Callable[[DataStatusEvent], Awaitable[None]]
# Synchronous, I/O-free hook run inside the day barrier (the feed server allocates epoch_seq(D) there).
RollListener = Callable[[TradingDay | None], None]


@dataclass(frozen=True, slots=True)
class SourceHealthMetrics:
    """Extended per-source health telemetry emitted on qp-data stdio 1Hz frames (doc/05 §2.3)."""

    health: DataSourceHealthView
    supports_watermark: bool
    sealed_watermark: int
    sealed_deadline: int
    late_count: int


@dataclass
class SourceRegistration:
    source_id: SourceId
    source: MarketDataSource
    role: Literal["SIGNAL", "REFERENCE"]
    is_external: bool
    supports_watermark: bool
    status: Literal["OK", "STALE", "GAP", "DOWN"] = "OK"
    src_gen: int = 1
    last_recv_us: int | None = None
    lag_ms: int | None = None
    reconnects: int = 0
    subscribed_symbols: int = 0
    last_error: str | None = None


class SourceRouter:
    """Routes SIGNAL & optional trusted qmt_qpd fallback sources while enforcing strict role isolation."""

    def __init__(
        self,
        *,
        calendar: TradingCalendar,
        clock: Clock,
        allowed_lateness_us: int = 3_000_000,
        max_quote_gap_ms: int | None = None,
        cache: MemoryBarCache | None = None,
        heavy_gate_config: HeavyGateConfig | None = None,
        history_config: HistoryConfig | None = None,
    ) -> None:
        self._calendar = calendar
        self._clock = clock
        self._cache = cache or MemoryBarCache()
        self._heavy_cfg = heavy_gate_config or HeavyGateConfig()
        self._aggregator = BarAggregator(
            calendar=calendar,
            started_us=clock.now_us(),
            allowed_lateness_us=allowed_lateness_us,
            max_quote_gap_ms=max_quote_gap_ms,
        )
        self._sources: dict[SourceId, SourceRegistration] = {}
        self._active_signal_id: SourceId | None = None
        self._fallback_source_id: SourceId | None = None
        self._quote_sub: Subscription | None = None
        self._subscribed_symbols: tuple[Symbol, ...] = ()
        self._status_listeners: list[StatusListener] = []
        self._day: TradingDay | None = self._aggregator.day
        self._anchor_covered: bool = self._day is not None
        self.dropped_off_day: int = 0
        self.day_rolls: int = 0
        self.epoch_seq: int = 0
        self._roll_listeners: list[RollListener] = []
        self._prev_close: dict[Symbol, int] = {}
        self.history_service = HistoryService(self, history_config)

    @property
    def calendar(self) -> TradingCalendar:
        return self._calendar

    @property
    def cache(self) -> MemoryBarCache:
        return self._cache

    @property
    def aggregator(self) -> BarAggregator:
        return self._aggregator

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def generation(self) -> Generation:
        """Changes at every day barrier; reads and async tasks compare it after each await."""
        return (self._day, self.day_rolls)

    def add_roll_listener(self, listener: RollListener) -> None:
        self._roll_listeners.append(listener)

    def signal_source(self) -> tuple[SourceId, MarketDataSource] | None:
        """The bound SIGNAL source (history never uses the fallback)."""
        if self._active_signal_id is None:
            return None
        return self._active_signal_id, self._sources[self._active_signal_id].source

    def prev_close(self, symbol: Symbol) -> int | None:
        """`Quote.prev_close_e4` of the symbol's first quote of the current trading day, if any."""
        return self._prev_close.get(symbol)

    @property
    def active_signal_source_id(self) -> SourceId | None:
        return self._active_signal_id

    @property
    def fallback_source_id(self) -> SourceId | None:
        return self._fallback_source_id

    @property
    def subscribed_symbol_count(self) -> int:
        return len(self._subscribed_symbols)

    def registrations(self) -> list[SourceRegistration]:
        """Registered sources sorted by id (read-only use)."""
        return [self._sources[sid] for sid in sorted(self._sources)]

    @property
    def day(self) -> TradingDay | None:
        """Current trading day D (read anchor); None while the calendar does not cover today."""
        return self._day if self._anchor_covered else None

    @property
    def anchor_covered(self) -> bool:
        """False while the calendar does not cover today: no anchor, inputs dropped, bar-period reads E_CALENDAR."""
        return self._anchor_covered

    def ensure_day(self, now_us: int | None = None) -> TradingDay | None:
        """Idempotent day barrier run first by every entry; rolls synchronously when D changed (no I/O).

        An uncovered calendar never rolls: the previous day's state, epoch and staging stay as they are, and nothing
        is aggregated into that day any more until the calendar covers today again.
        """
        now = self._clock.now_us() if now_us is None else now_us
        day = read_anchor_day(self._calendar, now)
        if day is None:
            self._anchor_covered = False
            return None
        self._anchor_covered = True
        if day != self._day:
            self.roll_to(day, now_us=now)
        return day

    def roll_to(self, day: TradingDay | None, *, now_us: int) -> None:
        """Day barrier, synchronous and independent of any upstream call:

        1. reset the aggregator; 2. drop Live(P) and P's prefix; 3. promote re-validated NONE staging blocks of P;
        4. drop every FRONT / FRONT_RATIO history block and digest; 5. allocate epoch_seq(D) (roll listeners);
        6. re-observe the quote subscription from now. The pre-open task starts when due (`maybe_schedule`).
        """
        prev = self._day
        self._aggregator.reset_day(day, now_us=now_us)
        self._cache.clear()
        self.history_service.on_roll(prev, day)
        self._prev_close.clear()
        self._day = day
        self.day_rolls += 1
        for listener in tuple(self._roll_listeners):
            listener(day)
        self._aggregator.observe(self._subscribed_symbols, now_us)

    def _same_day(self, ts_us: int) -> bool:
        day = self.ensure_day()
        if day is None or trading_day_of_us(ts_us) != day:
            self.dropped_off_day += 1
            return False
        return True

    def add_status_listener(self, listener: StatusListener) -> None:
        self._status_listeners.append(listener)

    def register_source(
        self,
        source: MarketDataSource,
        *,
        is_external: bool = True,
        role: Literal["SIGNAL", "REFERENCE"] = "SIGNAL",
        supports_watermark: bool = False,
        make_active: bool = False,
        is_fallback: bool = False,
        exclusive_role: bool = False,
    ) -> SourceRegistration:
        """Register a market data source; refuses any external source claiming REFERENCE at startup.

        `exclusive_role` additionally requires the source to declare `role` and nothing else (a trusted gateway
        source serving qp-data as SIGNAL only must never carry REFERENCE).
        """
        caps = source.caps()
        if exclusive_role and caps.roles != frozenset({role}):
            raise DataSourceError(
                "E_ROLE", f"source {caps.source_id!r} must declare only the {role!r} role, got {sorted(caps.roles)}"
            )
        if is_external and "REFERENCE" in caps.roles:
            raise ReferenceRoleForbiddenError(
                caps.source_id,
                "external source claiming REFERENCE role refused at startup",
            )
        if is_external and role == "REFERENCE":
            raise ReferenceRoleForbiddenError(
                caps.source_id,
                "external source cannot be assigned REFERENCE role",
            )
        if role not in caps.roles:
            raise DataSourceError("E_ROLE", f"source {caps.source_id!r} lacks required role {role!r}")
        if caps.source_id in self._sources:
            raise DataSourceError("E_DUPLICATE_SOURCE", f"source {caps.source_id!r} already registered")

        wrapped: MarketDataSource = (
            HeavyGateGuard(source, config=self._heavy_cfg, clock=self._clock, calendar=self._calendar)
            if caps.heavy_gate
            else source
        )
        reg = SourceRegistration(
            source_id=caps.source_id,
            source=wrapped,
            role=role,
            is_external=is_external,
            supports_watermark=supports_watermark,
        )
        self._sources[caps.source_id] = reg
        self._aggregator.set_watermark_capability(caps.source_id, supports_watermark=supports_watermark)

        if is_fallback:
            if is_external:
                raise ReferenceRoleForbiddenError(caps.source_id, "fallback strategy reference must be trusted gateway")
            self._fallback_source_id = caps.source_id

        if role == "SIGNAL" and (make_active or self._active_signal_id is None):
            self._active_signal_id = caps.source_id
            self._aggregator.bind_active_source(caps.source_id, reg.src_gen)
        return reg

    def get_registration(self, source_id: SourceId) -> SourceRegistration:
        reg = self._sources.get(source_id)
        if reg is None:
            raise DataSourceError("E_UNKNOWN_SOURCE", f"unknown source {source_id!r}")
        return reg

    async def subscribe_signal_quotes(self, symbols: Sequence[Symbol]) -> None:
        if self._active_signal_id is None:
            raise DataSourceError("E_NO_SOURCE", "no active SIGNAL source registered")
        reg = self._sources[self._active_signal_id]
        unique = tuple(dict.fromkeys(symbols))
        self.ensure_day()
        self._subscribed_symbols = unique
        self._aggregator.observe(unique, self._clock.now_us())
        reg.subscribed_symbols = len(unique)
        # Make before break: the previous subscription is closed only once the new one is in place (a resubscribe
        # after a reconnect never unsubscribes the symbols it keeps); it stays in place if the new one fails.
        old = self._quote_sub
        if unique:
            self._quote_sub = await reg.source.subscribe_quotes(unique, self._on_source_quote)
        else:
            self._quote_sub = None
        if old is not None:
            old.close()

    async def _on_source_quote(self, quote: Quote) -> None:
        await self.ingest_quote(quote)

    async def ingest_quote(self, quote: Quote) -> list[DataStatusEvent]:
        if not self._same_day(quote.exch_ts_ms * 1000):
            return []
        if (
            quote.prev_close_e4 is not None
            and quote.prev_close_e4 > 0
            and not quote.stale
            and quote.source == self._active_signal_id
            and quote.symbol not in self._prev_close
        ):
            self._prev_close[quote.symbol] = quote.prev_close_e4
            self.history_service.on_prev_close(quote.symbol, quote.prev_close_e4)
        reg = self._sources.get(quote.source)
        now = self._clock.now_us()
        if reg is not None:
            reg.last_recv_us = quote.recv_us
            reg.lag_ms = max(0, (now - quote.exch_ts_ms * 1000) // 1000)
            if quote.stale:
                reg.status = "STALE"
            elif reg.status in ("STALE", "GAP"):
                reg.status = "OK"
            if quote.src_gen > reg.src_gen:
                reg.src_gen = quote.src_gen
                reg.reconnects += 1
        events = self._aggregator.on_quote(quote)
        await self._broadcast_status(events)
        return events

    async def ingest_bar(self, bar: Bar) -> list[DataStatusEvent]:
        if not self._same_day(bar.bar_start_us):
            return []
        reg = self._sources.get(bar.source)
        if reg is not None:
            reg.last_recv_us = self._clock.now_us()
            if bar.src_gen > reg.src_gen:
                reg.src_gen = bar.src_gen
                reg.reconnects += 1
        events = self._aggregator.on_bar(bar)
        await self._broadcast_status(events)
        return events

    async def switch_signal_source(
        self,
        new_source_id: SourceId,
        *,
        ts_us: int | None = None,
        gap_start_us: int | None = None,
    ) -> list[DataStatusEvent]:
        """Switch active SIGNAL vendor: emits SOURCE_CHANGED + GAP and rebinds live quote subscription."""
        reg = self.get_registration(new_source_id)
        if reg.role != "SIGNAL":
            raise DataSourceError("E_ROLE", f"source {new_source_id!r} is not a SIGNAL source")
        if new_source_id == self._active_signal_id:
            raise ValueError("switch_signal_source requires a different source_id; use reconnect_signal_source")
        self.ensure_day()
        now = self._clock.now_us() if ts_us is None else ts_us
        reg.src_gen += 1
        reg.status = "GAP"
        self._active_signal_id = new_source_id
        events = self._aggregator.interrupt(
            kind="SOURCE_CHANGED",
            new_source=new_source_id,
            new_src_gen=reg.src_gen,
            ts_us=now,
            gap_start_us=gap_start_us,
        )
        if self._subscribed_symbols:
            await self.subscribe_signal_quotes(self._subscribed_symbols)
        await self._broadcast_status(events)
        return events

    async def reconnect_signal_source(
        self,
        source_id: SourceId | None = None,
        *,
        new_src_gen: int | None = None,
        ts_us: int | None = None,
        gap_start_us: int | None = None,
    ) -> list[DataStatusEvent]:
        """Same-source reconnect: bumps src_gen and emits GAP ONLY (never SOURCE_CHANGED)."""
        sid = source_id or self._active_signal_id
        if sid is None:
            raise DataSourceError("E_NO_SOURCE", "no active SIGNAL source to reconnect")
        reg = self.get_registration(sid)
        self.ensure_day()
        now = self._clock.now_us() if ts_us is None else ts_us
        next_gen = (reg.src_gen + 1) if new_src_gen is None else new_src_gen
        if next_gen <= reg.src_gen:
            raise ValueError(f"new_src_gen ({next_gen}) must exceed current src_gen ({reg.src_gen})")
        reg.src_gen = next_gen
        reg.reconnects += 1
        reg.status = "GAP"
        events = self._aggregator.interrupt(
            kind="RECONNECT",
            new_source=sid,
            new_src_gen=next_gen,
            ts_us=now,
            gap_start_us=gap_start_us,
        )
        await self._broadcast_status(events)
        return events

    def mark_source_down(self, source_id: SourceId, error: str) -> None:
        reg = self.get_registration(source_id)
        reg.status = "DOWN"
        reg.last_error = error[:64]

    def mark_source_stale(self, source_id: SourceId, error: str) -> None:
        """Not (or no longer) delivering: the first non-stale quote turns the source back to OK (`ingest_quote`)."""
        reg = self.get_registration(source_id)
        reg.status = "STALE"
        reg.last_error = error[:64]

    def _select_source_id(self, *, use_fallback: bool) -> SourceId | None:
        if use_fallback and self._fallback_source_id is not None:
            return self._fallback_source_id
        return self._active_signal_id

    async def history(
        self,
        req: HistoryRequest,
        *,
        require_single_source: bool = False,
        use_fallback: bool = False,
    ) -> BarBatch | TickBatch:
        sid = self._select_source_id(use_fallback=use_fallback)
        if sid is None:
            raise DataSourceError("E_NO_SOURCE", "no SIGNAL source available for history")
        reg = self._sources[sid]
        code = check_adjust_mode(reg.source.caps(), req.period, req.adjust_mode)
        if code is not None:
            raise DataSourceError(code, f"source {sid!r} does not serve {req.period} history as {req.adjust_mode}")
        batch = await reg.source.history(req)
        if isinstance(batch, BarBatch) and batch.adjust_mode != req.adjust_mode:
            raise DataSourceError(
                "E_BAD_DATA", f"source {sid!r} answered adjust_mode {batch.adjust_mode} for {req.adjust_mode}"
            )
        if require_single_source:
            assert_single_source(batch)
        return batch

    async def dividend_factors(
        self,
        *,
        symbols: Sequence[Symbol],
        start_day: TradingDay,
        end_day: TradingDay,
        use_fallback: bool = False,
    ) -> tuple[DividendFactor, ...]:
        """Read-only passthrough (reference queries, anchor-integrity checks); never cached or applied locally."""
        sid = self._select_source_id(use_fallback=use_fallback)
        if sid is None:
            raise DataSourceError("E_NO_SOURCE", "no source available for dividend_factors")
        return await self._sources[sid].source.dividend_factors(
            symbols=symbols,
            start_day=start_day,
            end_day=end_day,
        )

    def publish_sealed(self, sealed: SealedWindow, *, publish_seq: int) -> None:
        """Persist sealed bars and gap markers (incl. PARTIAL_START windows, which have no bar) under publish_seq."""
        self._cache.put_bars(tuple(sealed.bars.values()), publish_seq=publish_seq)
        missing = set(sealed.gapped) | set(sealed.partial_start)
        if sealed.window_gapped:
            missing |= set(sealed.known)
        for sym in sorted(missing):
            self._cache.record_gap(sym, sealed.period, sealed.start_us, sealed.end_us, publish_seq=publish_seq)

    def source_metrics(self) -> tuple[SourceHealthMetrics, ...]:
        out: list[SourceHealthMetrics] = []
        for sid in sorted(self._sources):
            reg = self._sources[sid]
            st = self._aggregator.stats_for(sid)
            hv = DataSourceHealthView(
                source_id=reg.source_id,
                role=reg.role,
                status=reg.status,
                src_gen=reg.src_gen,
                last_recv_us=reg.last_recv_us,
                lag_ms=reg.lag_ms,
                reconnects=reg.reconnects,
                subscribed_symbols=reg.subscribed_symbols,
                last_error=reg.last_error,
            )
            out.append(
                SourceHealthMetrics(
                    health=hv,
                    supports_watermark=reg.supports_watermark,
                    sealed_watermark=st.sealed_watermark,
                    sealed_deadline=st.sealed_deadline,
                    late_count=st.late_count,
                )
            )
        return tuple(out)

    def runtime_data_view(
        self,
        *,
        proc_state: ProcState = "LIVE",
        run_id: RunId | None = None,
        feed_addr: str | None = None,
        sampled_us: int | None = None,
        config_sha256: str | None = None,
    ) -> RuntimeDataView:
        now = self._clock.now_us() if sampled_us is None else sampled_us
        metrics = self.source_metrics()[:16]
        return RuntimeDataView(
            obs=ObsStatus(state="OK", sampled_us=now),
            proc_state=proc_state,
            run_id=run_id,
            feed_addr=feed_addr,
            sources=tuple(m.health for m in metrics),
            config_sha256=config_sha256,
        )

    async def close(self) -> None:
        """Close the quote subscription, then every registered source (one failing close never skips the rest)."""
        if self._quote_sub is not None:
            sub, self._quote_sub = self._quote_sub, None
            try:
                sub.close()
            except Exception:
                _LOG.exception("closing the quote subscription failed")
        for reg in self._sources.values():
            try:
                await reg.source.close()
            except Exception:
                _LOG.exception("closing source %s failed", reg.source_id)

    async def _broadcast_status(self, events: Sequence[DataStatusEvent]) -> None:
        for ev in events:
            for listener in tuple(self._status_listeners):
                await listener(ev)
