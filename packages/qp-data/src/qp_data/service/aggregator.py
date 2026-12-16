"""Single authoritative 5m/60m bar aggregator, anti-mixing protocol, and WATERMARK/DEADLINE sealer (doc/05 §2.2)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from qp_contracts.enums import Derivation
from qp_contracts.ids import SourceId, Symbol, TradingDay
from qp_contracts.model.market import Bar, DataStatusEvent, Quote, TradingCalendar
from qp_contracts.model.trigger import Missing, MissingReason, PeriodSlice, SealReason, TriggerPeriod
from qp_contracts.rules import TRIGGER_PERIOD_MINUTES, bar_windows, cn_a_sessions, window_for_event_us
from qp_data.client.calendar import exchange_trading_day

SUPPORTED_PERIODS: tuple[TriggerPeriod, ...] = ("5m", "60m")
WindowKey = tuple[TradingDay, TriggerPeriod, int, int]


@dataclass
class _WindowAcc:
    symbol: Symbol
    period: TriggerPeriod
    start_us: int
    end_us: int
    source: SourceId | None = None
    src_gen: int | None = None
    derivation: Derivation = "AGGREGATED"
    open_e4: int | None = None
    high_e4: int | None = None
    low_e4: int | None = None
    close_e4: int | None = None
    volume: int = 0
    amount_e4: int = 0
    had_non_stale_quote: bool = False
    had_trade_activity: bool = False
    complete: bool = True
    interrupted: bool = False
    has_gap: bool = False
    explicit_no_trade: bool = False

    def has_bar(self) -> bool:
        return (
            self.source is not None
            and self.src_gen is not None
            and self.open_e4 is not None
            and self.high_e4 is not None
            and self.low_e4 is not None
            and self.close_e4 is not None
            and self.had_trade_activity
        )

    def to_bar(self, *, source_changed: bool) -> Bar:
        if (
            self.source is None
            or self.src_gen is None
            or self.open_e4 is None
            or self.high_e4 is None
            or self.low_e4 is None
            or self.close_e4 is None
        ):
            raise RuntimeError("incomplete window accumulator cannot produce Bar")
        return Bar(
            symbol=self.symbol,
            period=self.period,
            bar_start_us=self.start_us,
            bar_end_us=self.end_us,
            open_e4=self.open_e4,
            high_e4=self.high_e4,
            low_e4=self.low_e4,
            close_e4=self.close_e4,
            volume=self.volume,
            amount_e4=self.amount_e4,
            source=self.source,
            src_gen=self.src_gen,
            derivation=self.derivation,
            final=True,
            complete=self.complete and not self.interrupted and not self.has_gap,
            source_changed=source_changed,
        )


@dataclass
class _SymbolTrack:
    last_day: TradingDay | None = None
    last_source: SourceId | None = None
    last_src_gen: int | None = None
    last_src_seq: int | None = None
    last_exch_ts_ms: int | None = None
    cum_baseline: tuple[int, int] | None = (0, 0)
    stale_active: bool = False


@dataclass(frozen=True, slots=True)
class SealedWindow:
    day: TradingDay
    period: TriggerPeriod
    start_us: int
    end_us: int
    released_us: int
    seal_reason: SealReason
    bars: dict[Symbol, Bar]
    no_trade: frozenset[Symbol]
    gapped: frozenset[Symbol]
    window_gapped: bool


@dataclass
class SourceSealStats:
    sealed_watermark: int = 0
    sealed_deadline: int = 0
    late_count: int = 0
    gap_count: int = 0


@dataclass
class BarAggregator:
    """Sole platform multi-period (5m/60m) bar aggregator and window sealer.

    Enforces:
    - CN_A session-anchored windows: regular [start, end), 11:30/15:00 tail [start, end]
    - Single (source, src_gen) per window — zero cross-source mixing
    - Source switch -> SOURCE_CHANGED + GAP, truncate open windows (5m + enclosing 60m),
      reset cumulative diff baseline, mark interrupted complete=False, first clean bar source_changed=True
    - Same-source reconnect -> GAP ONLY (never SOURCE_CHANGED), truncate & reset baseline
    - WATERMARK seal (tail requires inclusive coverage to T) vs DEADLINE seal at T + allowed_lateness_us
    """

    calendar: TradingCalendar
    started_us: int
    allowed_lateness_us: int = 3_000_000
    max_quote_gap_ms: int | None = None
    active_source: SourceId | None = None
    active_src_gen: int = 0
    _supports_watermark: dict[SourceId, bool] = field(default_factory=dict)
    _tracks: dict[Symbol, _SymbolTrack] = field(default_factory=dict)
    _accs: dict[tuple[WindowKey, Symbol], _WindowAcc] = field(default_factory=dict)
    _interrupted_windows: dict[WindowKey, set[Symbol] | None] = field(default_factory=dict)
    _sealed: dict[WindowKey, SealedWindow] = field(default_factory=dict)
    _suspended: set[Symbol] = field(default_factory=set)
    _explicit_no_trade: set[tuple[Symbol, TriggerPeriod, int]] = field(default_factory=set)
    _pending_source_changed: dict[tuple[Symbol, TriggerPeriod], SourceId] = field(default_factory=dict)
    _global_source_changed_source: SourceId | None = None
    _source_changed_emitted: set[tuple[Symbol, TriggerPeriod, SourceId]] = field(default_factory=set)
    _last_bar_end: dict[tuple[Symbol, TriggerPeriod], int] = field(default_factory=dict)
    _known_days: set[TradingDay] = field(default_factory=set)
    _stats: dict[SourceId, SourceSealStats] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.allowed_lateness_us <= 0:
            raise ValueError(f"allowed_lateness_us must be > 0, got {self.allowed_lateness_us}")
        start_day = exchange_trading_day(self.started_us)
        if self.calendar.is_trading_day(start_day):
            self._known_days.add(start_day)

    def set_watermark_capability(self, source_id: SourceId, *, supports_watermark: bool) -> None:
        self._supports_watermark[source_id] = supports_watermark

    def supports_watermark(self, source_id: SourceId) -> bool:
        return self._supports_watermark.get(source_id, False)

    def stats_for(self, source_id: SourceId) -> SourceSealStats:
        return self._stats.setdefault(source_id, SourceSealStats())

    def set_suspended(self, symbol: Symbol, suspended: bool) -> None:
        if suspended:
            self._suspended.add(symbol)
        else:
            self._suspended.discard(symbol)

    def is_suspended(self, symbol: Symbol) -> bool:
        return symbol in self._suspended

    def mark_no_trade(self, symbol: Symbol, period: TriggerPeriod, end_us: int) -> None:
        self._explicit_no_trade.add((symbol, period, end_us))

    def track_day(self, day: TradingDay) -> None:
        if self.calendar.is_trading_day(day):
            self._known_days.add(day)

    def bind_active_source(self, source_id: SourceId, src_gen: int = 1) -> None:
        """Initial static binding before quotes flow (emits no transition events)."""
        self.active_source = source_id
        self.active_src_gen = src_gen
        self._stats.setdefault(source_id, SourceSealStats())

    def interrupt(
        self,
        *,
        kind: Literal["SOURCE_CHANGED", "RECONNECT"],
        new_source: SourceId,
        new_src_gen: int,
        ts_us: int,
        symbols: Sequence[Symbol] = (),
        gap_start_us: int | None = None,
    ) -> list[DataStatusEvent]:
        """Four-step anti-mixing transition for vendor switch (SOURCE_CHANGED+GAP) or reconnect (GAP only)."""
        if kind == "SOURCE_CHANGED" and new_source == self.active_source:
            raise ValueError("SOURCE_CHANGED requires a different source_id; use RECONNECT for same source")
        if kind == "RECONNECT" and self.active_source is not None and new_source != self.active_source:
            raise ValueError("RECONNECT requires the same source_id; use SOURCE_CHANGED for vendor change")

        day = exchange_trading_day(ts_us)
        if self.calendar.is_trading_day(day):
            self._known_days.add(day)

        affected_syms: set[Symbol] | None = set(symbols) if symbols else None

        # Step 1 & 2: Truncate open windows containing ts_us (both 5m and enclosing 60m),
        # lock them against new-source mixing, and reset cumulative diff baselines.
        if self.calendar.is_trading_day(day):
            for period in SUPPORTED_PERIODS:
                for start_us, end_us in bar_windows(day, period):
                    if start_us < ts_us < end_us:
                        wkey: WindowKey = (day, period, start_us, end_us)
                        self._mark_window_interrupted(wkey, affected_syms)

        for sym, track in self._tracks.items():
            if affected_syms is None or sym in affected_syms:
                track.cum_baseline = None
                track.last_src_seq = None
                track.stale_active = False

        self.active_source = new_source
        self.active_src_gen = new_src_gen
        self._stats.setdefault(new_source, SourceSealStats()).gap_count += 1

        # Step 3: Emit status events (SOURCE_CHANGED + GAP for vendor change; GAP only for reconnect).
        sym_tuple = tuple(sorted(affected_syms)) if affected_syms is not None else ()
        events: list[DataStatusEvent] = []
        if kind == "SOURCE_CHANGED":
            events.append(
                DataStatusEvent(
                    kind="SOURCE_CHANGED",
                    source=new_source,
                    src_gen=new_src_gen,
                    ts_us=ts_us,
                    symbols=sym_tuple,
                )
            )
            if affected_syms is None:
                self._global_source_changed_source = new_source
                self._source_changed_emitted.clear()
                self._pending_source_changed.clear()
            else:
                for sym in affected_syms:
                    for period in SUPPORTED_PERIODS:
                        self._pending_source_changed[(sym, period)] = new_source
                        self._source_changed_emitted.discard((sym, period, new_source))
        events.append(
            DataStatusEvent(
                kind="GAP",
                source=new_source,
                src_gen=new_src_gen,
                ts_us=ts_us,
                symbols=sym_tuple,
                gap_start_us=ts_us if gap_start_us is None else gap_start_us,
                gap_end_us=ts_us,
            )
        )
        return events

    def _mark_window_interrupted(self, wkey: WindowKey, symbols: set[Symbol] | None) -> None:
        existing = self._interrupted_windows.get(wkey)
        if symbols is None:
            self._interrupted_windows[wkey] = None
        elif existing is not None or wkey not in self._interrupted_windows:
            merged = set(existing) if existing is not None else set()
            merged.update(symbols)
            self._interrupted_windows[wkey] = merged
        for (acc_wkey, sym), acc in self._accs.items():
            if acc_wkey == wkey and (symbols is None or sym in symbols):
                acc.interrupted = True
                acc.complete = False
                acc.has_gap = True

    def _is_window_interrupted(self, wkey: WindowKey, symbol: Symbol) -> bool:
        if wkey not in self._interrupted_windows:
            return False
        syms = self._interrupted_windows[wkey]
        return syms is None or symbol in syms

    # ------------------------------------------------------------------ Quote ingestion

    def on_quote(self, quote: Quote) -> list[DataStatusEvent]:
        """Ingest one live Quote into authoritative 5m & 60m accumulators; returns any status events."""
        events: list[DataStatusEvent] = []
        exch_ts_us = quote.exch_ts_ms * 1000

        # Auto-bind initial source or detect vendor change / same-source reconnect
        if self.active_source is None:
            self.bind_active_source(quote.source, quote.src_gen)
        elif quote.source != self.active_source:
            events.extend(
                self.interrupt(
                    kind="SOURCE_CHANGED",
                    new_source=quote.source,
                    new_src_gen=quote.src_gen,
                    ts_us=exch_ts_us,
                    gap_start_us=exch_ts_us,
                )
            )
        elif quote.src_gen < self.active_src_gen:
            # Drop stale generation quote
            return events
        elif quote.src_gen > self.active_src_gen:
            events.extend(
                self.interrupt(
                    kind="RECONNECT",
                    new_source=quote.source,
                    new_src_gen=quote.src_gen,
                    ts_us=exch_ts_us,
                    gap_start_us=exch_ts_us,
                )
            )

        track = self._tracks.setdefault(quote.symbol, _SymbolTrack())

        # Drop stale per-symbol generation
        if track.last_source == quote.source and track.last_src_gen is not None and quote.src_gen < track.last_src_gen:
            return events

        # Native sequence monotonicity & drop detection
        if (
            quote.src_seq is not None
            and track.last_source == quote.source
            and track.last_src_gen == quote.src_gen
            and track.last_src_seq is not None
        ):
            if quote.src_seq <= track.last_src_seq:
                return events
            if quote.src_seq > track.last_src_seq + 1:
                gap_start = (track.last_exch_ts_ms * 1000) if track.last_exch_ts_ms is not None else exch_ts_us
                events.append(
                    DataStatusEvent(
                        kind="GAP",
                        source=quote.source,
                        src_gen=quote.src_gen,
                        ts_us=exch_ts_us,
                        symbols=(quote.symbol,),
                        gap_start_us=gap_start,
                        gap_end_us=exch_ts_us,
                        detail=f"seq_drop:{track.last_src_seq}->{quote.src_seq}",
                    )
                )
                self._stats.setdefault(quote.source, SourceSealStats()).gap_count += 1
                self._flag_symbol_gap_at(quote.symbol, exch_ts_us)

        # Stale quote filter: never aggregate stale=True into bars
        if quote.stale:
            if not track.stale_active:
                track.stale_active = True
                events.append(
                    DataStatusEvent(
                        kind="STALE",
                        source=quote.source,
                        src_gen=quote.src_gen,
                        ts_us=quote.recv_us,
                        symbols=(quote.symbol,),
                    )
                )
            track.last_source = quote.source
            track.last_src_gen = quote.src_gen
            if quote.src_seq is not None:
                track.last_src_seq = quote.src_seq
            return events

        if track.stale_active:
            track.stale_active = False
            events.append(
                DataStatusEvent(
                    kind="RECOVERED",
                    source=quote.source,
                    src_gen=quote.src_gen,
                    ts_us=quote.recv_us,
                    symbols=(quote.symbol,),
                )
            )

        day = exchange_trading_day(exch_ts_us)
        if not self.calendar.is_trading_day(day):
            return events
        self._known_days.add(day)

        # New trading day cleanly starts cumulative baseline at (0, 0)
        if track.last_day is not None and day != track.last_day:
            track.cum_baseline = (0, 0)
            track.last_exch_ts_ms = None

        # Non-native intra-session time gap check (excluding lunch/overnight)
        if (
            self.max_quote_gap_ms is not None
            and track.last_day == day
            and track.last_source == quote.source
            and track.last_src_gen == quote.src_gen
            and track.last_exch_ts_ms is not None
            and quote.exch_ts_ms > track.last_exch_ts_ms
            and self._in_same_session(day, track.last_exch_ts_ms * 1000, exch_ts_us)
            and (quote.exch_ts_ms - track.last_exch_ts_ms) > self.max_quote_gap_ms
        ):
            events.append(
                DataStatusEvent(
                    kind="GAP",
                    source=quote.source,
                    src_gen=quote.src_gen,
                    ts_us=exch_ts_us,
                    symbols=(quote.symbol,),
                    gap_start_us=track.last_exch_ts_ms * 1000,
                    gap_end_us=exch_ts_us,
                    detail="exch_ts_gap",
                )
            )
            self._stats.setdefault(quote.source, SourceSealStats()).gap_count += 1
            self._flag_symbol_gap_at(quote.symbol, exch_ts_us)

        # Verify quote falls inside a valid trading window (drops pre-open, lunch, post-close)
        win_5m = window_for_event_us(day, "5m", exch_ts_us)
        win_60m = window_for_event_us(day, "60m", exch_ts_us)
        if win_5m is None or win_60m is None:
            return events

        # Compute cumulative volume / amount_e4 diff delta against baseline
        delta_vol, delta_amt, trade_activity = self._compute_delta(track, quote)
        track.last_day = day
        track.last_source = quote.source
        track.last_src_gen = quote.src_gen
        if quote.src_seq is not None:
            track.last_src_seq = quote.src_seq
        track.last_exch_ts_ms = quote.exch_ts_ms

        period_wins: tuple[tuple[TriggerPeriod, tuple[int, int]], ...] = (("5m", win_5m), ("60m", win_60m))
        for period, (start_us, end_us) in period_wins:
            wkey: WindowKey = (day, period, start_us, end_us)
            if wkey in self._sealed:
                self._stats.setdefault(quote.source, SourceSealStats()).late_count += 1
                continue
            # Anti-mixing: never feed quotes into an already-interrupted window
            if self._is_window_interrupted(wkey, quote.symbol):
                continue
            acc_key = (wkey, quote.symbol)
            acc = self._accs.get(acc_key)
            if acc is None:
                acc = _WindowAcc(
                    symbol=quote.symbol,
                    period=period,
                    start_us=start_us,
                    end_us=end_us,
                    source=quote.source,
                    src_gen=quote.src_gen,
                    derivation="AGGREGATED",
                )
                self._accs[acc_key] = acc
            elif acc.source != quote.source or acc.src_gen != quote.src_gen:
                # Single (source, src_gen) per window — refuse cross-source mixing
                acc.interrupted = True
                acc.complete = False
                continue

            acc.had_non_stale_quote = True
            if trade_activity and quote.last_e4 is not None and quote.last_e4 > 0:
                acc.had_trade_activity = True
                px = quote.last_e4
                if acc.open_e4 is None or acc.high_e4 is None or acc.low_e4 is None:
                    acc.open_e4 = px
                    acc.high_e4 = px
                    acc.low_e4 = px
                else:
                    if px > acc.high_e4:
                        acc.high_e4 = px
                    if px < acc.low_e4:
                        acc.low_e4 = px
                acc.close_e4 = px
                acc.volume += delta_vol
                acc.amount_e4 += delta_amt
        return events

    def _compute_delta(self, track: _SymbolTrack, quote: Quote) -> tuple[int, int, bool]:
        if quote.volume is None:
            return 0, 0, quote.last_e4 is not None and quote.last_e4 > 0
        amt = 0 if quote.amount_e4 is None else quote.amount_e4
        if track.cum_baseline is None:
            # Post-reset anchor quote: establish new baseline without dumping cumulative volume
            track.cum_baseline = (quote.volume, amt)
            return 0, 0, quote.last_e4 is not None and quote.last_e4 > 0
        prev_vol, prev_amt = track.cum_baseline
        if quote.volume < prev_vol:
            track.cum_baseline = (quote.volume, amt)
            return 0, 0, quote.last_e4 is not None and quote.last_e4 > 0
        delta_vol = quote.volume - prev_vol
        delta_amt = max(0, amt - prev_amt)
        track.cum_baseline = (quote.volume, amt)
        return delta_vol, delta_amt, delta_vol > 0

    def _in_same_session(self, day: TradingDay, ts1_us: int, ts2_us: int) -> bool:
        return any(s <= ts1_us <= e and s <= ts2_us <= e for s, e in cn_a_sessions(day))

    def _flag_symbol_gap_at(self, symbol: Symbol, ts_us: int) -> None:
        day = exchange_trading_day(ts_us)
        if not self.calendar.is_trading_day(day):
            return
        for period in SUPPORTED_PERIODS:
            win = window_for_event_us(day, period, ts_us)
            if win is None:
                continue
            wkey: WindowKey = (day, period, win[0], win[1])
            acc = self._accs.get((wkey, symbol))
            if acc is not None:
                acc.has_gap = True
                acc.complete = False
            else:
                self._mark_window_interrupted(wkey, {symbol})

    # ------------------------------------------------------------------ Native Bar ingestion

    def on_bar(self, bar: Bar) -> list[DataStatusEvent]:
        """Ingest a native upstream Bar; checks calendar continuity, src_gen monotonicity, and late drops."""
        events: list[DataStatusEvent] = []
        if bar.period not in TRIGGER_PERIOD_MINUTES:
            return events
        period: TriggerPeriod = "5m" if bar.period == "5m" else "60m"
        day = exchange_trading_day(bar.bar_start_us)
        if not self.calendar.is_trading_day(day):
            return events
        self._known_days.add(day)

        if self.active_source is None:
            self.bind_active_source(bar.source, bar.src_gen)
        elif bar.source != self.active_source:
            events.extend(
                self.interrupt(
                    kind="SOURCE_CHANGED",
                    new_source=bar.source,
                    new_src_gen=bar.src_gen,
                    ts_us=bar.bar_start_us,
                    symbols=(bar.symbol,),
                    gap_start_us=bar.bar_start_us,
                )
            )
        elif bar.src_gen < self.active_src_gen:
            return events
        elif bar.src_gen > self.active_src_gen:
            events.extend(
                self.interrupt(
                    kind="RECONNECT",
                    new_source=bar.source,
                    new_src_gen=bar.src_gen,
                    ts_us=bar.bar_start_us,
                    symbols=(bar.symbol,),
                    gap_start_us=bar.bar_start_us,
                )
            )

        valid_wins = bar_windows(day, period)
        if (bar.bar_start_us, bar.bar_end_us) not in valid_wins:
            return events

        wkey: WindowKey = (day, period, bar.bar_start_us, bar.bar_end_us)
        if wkey in self._sealed:
            self._stats.setdefault(bar.source, SourceSealStats()).late_count += 1
            return events

        # Check calendar-aware window continuity for native bar streams
        prev_end = self._last_bar_end.get((bar.symbol, period))
        if prev_end is not None and prev_end < bar.bar_start_us:
            skipped = [
                (s, e)
                for s, e in valid_wins
                if prev_end <= s and e <= bar.bar_start_us
            ]
            if skipped:
                events.append(
                    DataStatusEvent(
                        kind="GAP",
                        source=bar.source,
                        src_gen=bar.src_gen,
                        ts_us=bar.bar_start_us,
                        symbols=(bar.symbol,),
                        gap_start_us=skipped[0][0],
                        gap_end_us=skipped[-1][1],
                        detail="bar_window_gap",
                    )
                )
                self._stats.setdefault(bar.source, SourceSealStats()).gap_count += 1
                for sk_s, sk_e in skipped:
                    self._mark_window_interrupted((day, period, sk_s, sk_e), {bar.symbol})
        self._last_bar_end[(bar.symbol, period)] = bar.bar_end_us

        if self._is_window_interrupted(wkey, bar.symbol):
            return events

        acc_key = (wkey, bar.symbol)
        existing = self._accs.get(acc_key)
        if existing is not None and (existing.source != bar.source or existing.src_gen != bar.src_gen):
            existing.interrupted = True
            existing.complete = False
            return events

        self._accs[acc_key] = _WindowAcc(
            symbol=bar.symbol,
            period=period,
            start_us=bar.bar_start_us,
            end_us=bar.bar_end_us,
            source=bar.source,
            src_gen=bar.src_gen,
            derivation=bar.derivation,
            open_e4=bar.open_e4,
            high_e4=bar.high_e4,
            low_e4=bar.low_e4,
            close_e4=bar.close_e4,
            volume=bar.volume,
            amount_e4=bar.amount_e4,
            had_non_stale_quote=True,
            had_trade_activity=True,
            complete=bar.complete,
        )
        return events

    # ------------------------------------------------------------------ Window Sealing

    def _consume_source_changed(self, symbol: Symbol, period: TriggerPeriod, source: SourceId) -> bool:
        pending = self._pending_source_changed.get((symbol, period))
        if pending == source:
            del self._pending_source_changed[(symbol, period)]
            return True
        if (
            self._global_source_changed_source == source
            and (symbol, period, source) not in self._source_changed_emitted
        ):
            self._source_changed_emitted.add((symbol, period, source))
            return True
        return False

    def seal_window(
        self,
        day: TradingDay,
        period: TriggerPeriod,
        start_us: int,
        end_us: int,
        *,
        seal_reason: SealReason,
        released_us: int,
    ) -> SealedWindow:
        """Seal one authoritative window (idempotent); guarantees released_us > end_us."""
        wkey: WindowKey = (day, period, start_us, end_us)
        already = self._sealed.get(wkey)
        if already is not None:
            return already
        if released_us <= end_us:
            raise ValueError(f"released_us ({released_us}) must be > end_us ({end_us})")

        bars: dict[Symbol, Bar] = {}
        no_trade: set[Symbol] = set()
        gapped: set[Symbol] = set()
        window_gapped = wkey in self._interrupted_windows and self._interrupted_windows[wkey] is None
        interrupted_syms = self._interrupted_windows.get(wkey)
        if interrupted_syms is not None:
            gapped.update(interrupted_syms)

        matching_keys = [k for k in self._accs if k[0] == wkey]
        for acc_key in matching_keys:
            acc = self._accs.pop(acc_key)
            sym = acc.symbol
            if acc.has_gap or acc.interrupted:
                gapped.add(sym)
            if acc.has_bar() and acc.source is not None:
                # Only clean (non-interrupted) bars from the new vendor consume source_changed=True
                sc = (
                    self._consume_source_changed(sym, period, acc.source)
                    if not acc.interrupted and acc.source == self.active_source
                    else False
                )
                bars[sym] = acc.to_bar(source_changed=sc)
            elif acc.explicit_no_trade or (acc.had_non_stale_quote and not acc.had_trade_activity):
                no_trade.add(sym)

        for sym, p, e in list(self._explicit_no_trade):
            if p == period and e == end_us:
                no_trade.add(sym)

        sealed = SealedWindow(
            day=day,
            period=period,
            start_us=start_us,
            end_us=end_us,
            released_us=released_us,
            seal_reason=seal_reason,
            bars=bars,
            no_trade=frozenset(no_trade),
            gapped=frozenset(gapped),
            window_gapped=window_gapped,
        )
        self._sealed[wkey] = sealed

        stat_src = self.active_source
        if stat_src is not None:
            st = self._stats.setdefault(stat_src, SourceSealStats())
            if seal_reason == "WATERMARK":
                st.sealed_watermark += 1
            else:
                st.sealed_deadline += 1
        return sealed

    def build_slice(
        self,
        sealed: SealedWindow,
        *,
        symbols: Sequence[Symbol],
        effective_from_us: int,
    ) -> PeriodSlice:
        """Project a SealedWindow into a PeriodSlice with exact 1-to-1 Bar or explicit Missing per symbol."""
        bars: list[Bar] = []
        missing: list[Missing] = []
        for sym in sorted(symbols):
            if sealed.start_us < effective_from_us:
                missing.append(Missing(symbol=sym, reason="PARTIAL_START"))
                continue
            if self.is_suspended(sym):
                missing.append(Missing(symbol=sym, reason="SUSPENDED"))
                continue
            bar = sealed.bars.get(sym)
            if bar is not None:
                bars.append(bar)
                continue
            reason: MissingReason
            if sym in sealed.no_trade or (sym, sealed.period, sealed.end_us) in self._explicit_no_trade:
                reason = "NO_TRADE"
            elif sealed.window_gapped or sym in sealed.gapped:
                reason = "GAP"
            else:
                reason = "NO_DATA"
            missing.append(Missing(symbol=sym, reason=reason))
        return PeriodSlice(
            period=sealed.period,
            start_us=sealed.start_us,
            end_us=sealed.end_us,
            bars=tuple(bars),
            missing=tuple(missing),
            complete=(len(missing) == 0 and all(b.complete for b in bars)),
            seal_reason=sealed.seal_reason,
        )

    def check_watermark_seals(
        self,
        source_id: SourceId,
        src_gen: int,
        watermark_us: int,
        *,
        covers_inclusive: bool = False,
        now_us: int,
    ) -> list[SealedWindow]:
        """Seal all unsealed windows proven complete by upstream watermark (tail requires coverage of T itself)."""
        if not self.supports_watermark(source_id):
            return []
        if source_id != self.active_source or src_gen != self.active_src_gen:
            return []
        day = exchange_trading_day(watermark_us)
        if self.calendar.is_trading_day(day):
            self._known_days.add(day)

        sealed_list: list[SealedWindow] = []
        for d in sorted(self._known_days):
            session_ends = {e for _, e in cn_a_sessions(d)}
            for period in SUPPORTED_PERIODS:
                for start_us, end_us in bar_windows(d, period):
                    wkey: WindowKey = (d, period, start_us, end_us)
                    if wkey in self._sealed or end_us <= self.started_us:
                        continue
                    is_tail = end_us in session_ends
                    proven = (
                        (watermark_us > end_us or (watermark_us == end_us and covers_inclusive))
                        if is_tail
                        else (watermark_us >= end_us)
                    )
                    if proven:
                        rel = now_us if now_us > end_us else end_us + 1
                        sealed_list.append(
                            self.seal_window(
                                d,
                                period,
                                start_us,
                                end_us,
                                seal_reason="WATERMARK",
                                released_us=rel,
                            )
                        )
        sealed_list.sort(key=lambda sw: (sw.end_us, TRIGGER_PERIOD_MINUTES[sw.period]))
        return sealed_list

    def check_deadline_seals(self, now_us: int) -> list[SealedWindow]:
        """Seal all unsealed windows whose deadline `end_us + allowed_lateness_us <= now_us` has arrived."""
        cur_day = exchange_trading_day(now_us)
        if self.calendar.is_trading_day(cur_day):
            self._known_days.add(cur_day)

        sealed_list: list[SealedWindow] = []
        for d in sorted(self._known_days):
            for period in SUPPORTED_PERIODS:
                for start_us, end_us in bar_windows(d, period):
                    wkey: WindowKey = (d, period, start_us, end_us)
                    if wkey in self._sealed or end_us <= self.started_us:
                        continue
                    if now_us >= end_us + self.allowed_lateness_us:
                        sealed_list.append(
                            self.seal_window(
                                d,
                                period,
                                start_us,
                                end_us,
                                seal_reason="DEADLINE",
                                released_us=now_us,
                            )
                        )
        sealed_list.sort(key=lambda sw: (sw.end_us, TRIGGER_PERIOD_MINUTES[sw.period]))
        return sealed_list
