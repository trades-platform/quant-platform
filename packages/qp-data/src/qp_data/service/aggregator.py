"""Single authoritative seven-period bar aggregator, completeness rules A/B, and WATERMARK/DEADLINE sealer.

All seven bar periods are always aggregated straight from quotes (never rolled up from 1m) and only on
unadjusted prices. A window is incomplete when either rule hits it before it is sealed:

- Rule A (one source per window): a source / `src_gen` change at `ts` numerically inside a window
  (`start < ts < end`) truncates it there; it takes no input from the new source.
- Rule B (possible lost trades): per symbol a closed interval `[lo, hi]`; every window owning some in-session
  instant of it is incomplete. Triggers: observation starting mid-day (`[day open, first quote]`, reported as
  PARTIAL_START with no bar), source change / reconnect (`[gap start, first quote of the new source]`), and
  sequence drops / over-long quote gaps (`[previous quote, current quote]`). Until the closing quote arrives
  `hi` is +inf, so every window sealed meanwhile is affected.

Observation is per symbol and sticky within the trading day: the takeover point is when the symbol entered
the quote subscription (service start for symbols subscribed at start). Windows ending at or before it are not
the live layer's responsibility. Only tracks established before the day's open start from a known zero baseline.
Every input whose trading day differs from the current day D is dropped before any state is touched; the
router rolls days via `reset_day`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from qp_contracts.enums import Derivation
from qp_contracts.ids import SourceId, Symbol, TradingDay
from qp_contracts.model.market import Bar, DataStatusEvent, Quote, TradingCalendar
from qp_contracts.model.trigger import Missing, MissingReason, PeriodSlice, SealReason, TriggerPeriod
from qp_contracts.rules import (
    BAR_PERIODS,
    TRIGGER_PERIOD_MINUTES,
    bar_windows,
    cn_a_sessions,
    is_bar_period,
    periods_due_at,
    trading_day_of_us,
    windows_enclosing,
    windows_for_event_us,
    windows_touched,
)
from qp_data.client.protocol import read_anchor_day

SUPPORTED_PERIODS: tuple[TriggerPeriod, ...] = BAR_PERIODS
WindowKey = tuple[TradingDay, TriggerPeriod, int, int]
Mark = Literal["PARTIAL", "GAP"]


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
    last_source: SourceId | None = None
    last_src_gen: int | None = None
    last_src_seq: int | None = None
    last_exch_ts_ms: int | None = None
    # None = baseline unknown: the next quote only establishes it (its cumulative volume is never counted).
    cum_baseline: tuple[int, int] | None = (0, 0)
    stale_active: bool = False
    # Open rule-B intervals `[lo, +inf)` closed by the quote that re-establishes the baseline.
    pending: dict[Mark, int] = field(default_factory=dict)


def _baseline_known(track: _SymbolTrack) -> bool:
    return track.cum_baseline is not None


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
    # Observation started mid-day for these symbols: no bar, PARTIAL_START.
    partial_start: frozenset[Symbol] = frozenset()
    # Symbols the aggregator knew when sealing; unknown symbols take the `default_*` verdicts.
    known: frozenset[Symbol] = frozenset()
    default_partial: bool = False
    default_gap: bool = False

    def is_partial(self, symbol: Symbol) -> bool:
        return symbol in self.partial_start or (symbol not in self.known and self.default_partial)

    def is_gapped(self, symbol: Symbol) -> bool:
        return self.window_gapped or symbol in self.gapped or (symbol not in self.known and self.default_gap)


@dataclass
class SourceSealStats:
    sealed_watermark: int = 0
    sealed_deadline: int = 0
    late_count: int = 0
    gap_count: int = 0


@dataclass
class BarAggregator:
    """Sole platform seven-period bar aggregator and window sealer for the current trading day D.

    Enforces:
    - CN_A session-anchored windows: regular [start, end), 11:30/15:00 tail [start, end]; daily = both sessions
    - Single (source, src_gen) per window — zero cross-source mixing
    - Source switch -> SOURCE_CHANGED + GAP; same-source reconnect -> GAP only; both apply rules A and B
    - WATERMARK seal (tail requires inclusive coverage to T) vs DEADLINE seal at T + allowed_lateness_us,
      advanced by a boundary cursor; periods closing at the same boundary seal together, short to long
    """

    calendar: TradingCalendar
    started_us: int
    allowed_lateness_us: int = 3_000_000
    max_quote_gap_ms: int | None = None
    active_source: SourceId | None = None
    active_src_gen: int = 0
    dropped_off_day: int = 0
    rejected_bars: int = 0
    _day: TradingDay | None = None
    _open_us: int = 0
    _session_ends: frozenset[int] = frozenset()
    _boundaries: list[tuple[int, tuple[TriggerPeriod, ...]]] = field(default_factory=list)
    _cursor: int = 0
    _default_takeover_us: int = 0
    _takeover: dict[Symbol, int] = field(default_factory=dict)
    _global_gap_lo: int | None = None
    _supports_watermark: dict[SourceId, bool] = field(default_factory=dict)
    _tracks: dict[Symbol, _SymbolTrack] = field(default_factory=dict)
    _accs: dict[WindowKey, dict[Symbol, _WindowAcc]] = field(default_factory=dict)
    _interrupted_windows: dict[WindowKey, set[Symbol] | None] = field(default_factory=dict)
    _marks: dict[WindowKey, dict[Symbol, Mark]] = field(default_factory=dict)
    _sealed: dict[WindowKey, SealedWindow] = field(default_factory=dict)
    _suspended: set[Symbol] = field(default_factory=set)
    _explicit_no_trade: set[tuple[Symbol, TriggerPeriod, int]] = field(default_factory=set)
    _pending_source_changed: dict[tuple[Symbol, TriggerPeriod], SourceId] = field(default_factory=dict)
    _global_source_changed_source: SourceId | None = None
    _source_changed_emitted: set[tuple[Symbol, TriggerPeriod, SourceId]] = field(default_factory=set)
    _last_bar_end: dict[tuple[Symbol, TriggerPeriod], int] = field(default_factory=dict)
    _stats: dict[SourceId, SourceSealStats] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.allowed_lateness_us <= 0:
            raise ValueError(f"allowed_lateness_us must be > 0, got {self.allowed_lateness_us}")
        self._enter_day(read_anchor_day(self.calendar, self.started_us), self.started_us)

    # ------------------------------------------------------------------ day handling

    @property
    def day(self) -> TradingDay | None:
        """Current trading day D (None when the calendar does not cover today)."""
        return self._day

    def _enter_day(self, day: TradingDay | None, takeover_us: int) -> None:
        self._day = day
        self._default_takeover_us = takeover_us
        self._cursor = 0
        self._boundaries = []
        self._session_ends = frozenset()
        self._open_us = 0
        if day is None or not self.calendar.is_trading_day(day):
            return
        sessions = cn_a_sessions(day)
        self._open_us = sessions[0][0]
        self._session_ends = frozenset(end for _, end in sessions)
        ends = sorted({end for p in BAR_PERIODS for _, end in bar_windows(day, p)})
        self._boundaries = [(end, periods_due_at(day, end)) for end in ends]

    def reset_day(self, day: TradingDay | None, *, now_us: int) -> None:
        """Day barrier: drop all window state and every symbol track; keep the bound source and pending
        `source_changed` marks. Symbols observed from `now_us` on must be re-registered via `observe`."""
        self._tracks.clear()
        self._accs.clear()
        self._interrupted_windows.clear()
        self._marks.clear()
        self._sealed.clear()
        self._suspended.clear()
        self._explicit_no_trade.clear()
        self._last_bar_end.clear()
        self._takeover.clear()
        self._global_gap_lo = None
        self._enter_day(day, now_us)

    def _accepts_day(self, ts_us: int) -> TradingDay | None:
        day = trading_day_of_us(ts_us)
        if self._day is None or day != self._day:
            self.dropped_off_day += 1
            return None
        return day

    def observe(self, symbols: Sequence[Symbol], ts_us: int) -> None:
        """Record when symbols entered the quote subscription (sticky within the trading day)."""
        if self._day is None:
            return
        for sym in symbols:
            if sym not in self._takeover and sym not in self._tracks:
                self._takeover[sym] = ts_us

    def takeover_us(self, symbol: Symbol) -> int:
        return self._takeover.get(symbol, self._default_takeover_us)

    def observed_takeover_us(self, symbol: Symbol) -> int | None:
        """Takeover point of a symbol the live layer observes today; None for symbols it does not observe."""
        if symbol in self._takeover or symbol in self._tracks:
            return self.takeover_us(symbol)
        return None

    # ------------------------------------------------------------------ configuration

    def set_watermark_capability(self, source_id: SourceId, *, supports_watermark: bool) -> None:
        self._supports_watermark[source_id] = supports_watermark

    def supports_watermark(self, source_id: SourceId) -> bool:
        return self._supports_watermark.get(source_id, False)

    def stats_for(self, source_id: SourceId) -> SourceSealStats:
        return self._stats.setdefault(source_id, SourceSealStats())

    def peek_stats(self, source_id: SourceId) -> SourceSealStats:
        """Seal counters of a source without registering it (read-only)."""
        return self._stats.get(source_id) or SourceSealStats()

    @property
    def observed_symbols(self) -> int:
        """Symbols the live layer observes today."""
        return len(set(self._takeover) | set(self._tracks))

    def set_suspended(self, symbol: Symbol, suspended: bool) -> None:
        if suspended:
            self._suspended.add(symbol)
        else:
            self._suspended.discard(symbol)

    def is_suspended(self, symbol: Symbol) -> bool:
        return symbol in self._suspended

    def mark_no_trade(self, symbol: Symbol, period: TriggerPeriod, end_us: int) -> None:
        self._explicit_no_trade.add((symbol, period, end_us))

    def bind_active_source(self, source_id: SourceId, src_gen: int = 1) -> None:
        """Initial static binding before quotes flow (emits no transition events)."""
        self.active_source = source_id
        self.active_src_gen = src_gen
        self._stats.setdefault(source_id, SourceSealStats())

    # ------------------------------------------------------------------ rule B bookkeeping

    def _track(self, symbol: Symbol) -> _SymbolTrack:
        track = self._tracks.get(symbol)
        if track is not None:
            return track
        track = _SymbolTrack()
        if self.takeover_us(symbol) > self._open_us:
            track.cum_baseline = None
            track.pending["PARTIAL"] = self._open_us
        if self._global_gap_lo is not None:
            track.cum_baseline = None
            track.pending["GAP"] = self._global_gap_lo
        self._tracks[symbol] = track
        return track

    def _is_tail(self, end_us: int) -> bool:
        return end_us in self._session_ends

    def _touched_from(self, lo_us: int, end_us: int) -> bool:
        """Whether `[lo, +inf)` reaches the window ending at `end_us`."""
        return lo_us < end_us or (lo_us == end_us and self._is_tail(end_us))

    def _mark_touched(self, symbol: Symbol, lo_us: int, hi_us: int, kind: Mark) -> None:
        day = self._day
        if day is None:
            return
        lo, hi = min(lo_us, hi_us), max(lo_us, hi_us)
        takeover = self.takeover_us(symbol)
        for period, (start, end) in windows_touched(day, lo, hi):
            wkey: WindowKey = (day, period, start, end)
            if wkey in self._sealed or (kind == "PARTIAL" and end <= takeover):
                continue
            marks = self._marks.setdefault(wkey, {})
            if marks.get(symbol) != "PARTIAL":
                marks[symbol] = kind
            acc = self._accs.get(wkey, {}).get(symbol)
            if acc is not None:
                acc.has_gap = True
                acc.complete = False

    def _resolve_pending(self, symbol: Symbol, track: _SymbolTrack, ts_us: int) -> None:
        for kind, lo in track.pending.items():
            self._mark_touched(symbol, lo, ts_us, kind)
        track.pending.clear()

    # ------------------------------------------------------------------ interruptions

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
        """Vendor switch (SOURCE_CHANGED + GAP) or reconnect (GAP only): rule A truncation, rule B interval."""
        if kind == "SOURCE_CHANGED" and new_source == self.active_source:
            raise ValueError("SOURCE_CHANGED requires a different source_id; use RECONNECT for same source")
        if kind == "RECONNECT" and self.active_source is not None and new_source != self.active_source:
            raise ValueError("RECONNECT requires the same source_id; use SOURCE_CHANGED for vendor change")

        affected_syms: set[Symbol] | None = set(symbols) if symbols else None
        lo = ts_us if gap_start_us is None else gap_start_us

        # Rule A: truncate every unsealed window numerically enclosing the change.
        if self._day is not None and trading_day_of_us(ts_us) == self._day:
            for period, (start, end) in windows_enclosing(self._day, ts_us):
                wkey: WindowKey = (self._day, period, start, end)
                if wkey not in self._sealed:
                    self._mark_window_interrupted(wkey, affected_syms)

        # Rule B: [old source's last trusted quote of the symbol, first quote of the new source], with an unknown
        # baseline until then; trades between that last quote and the change may have been lost.
        for sym, track in self._tracks.items():
            if affected_syms is None or sym in affected_syms:
                sym_lo = lo
                if gap_start_us is None and track.last_exch_ts_ms is not None:
                    sym_lo = min(ts_us, track.last_exch_ts_ms * 1000)
                track.cum_baseline = None
                track.last_src_seq = None
                track.stale_active = False
                track.pending["GAP"] = min(sym_lo, track.pending.get("GAP", sym_lo))
        if affected_syms is None:
            self._global_gap_lo = lo if self._global_gap_lo is None else min(lo, self._global_gap_lo)
        else:
            for sym in affected_syms - set(self._tracks):
                self._track(sym).pending["GAP"] = lo
                self._tracks[sym].cum_baseline = None

        self.active_source = new_source
        self.active_src_gen = new_src_gen
        self._stats.setdefault(new_source, SourceSealStats()).gap_count += 1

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
                gap_start_us=lo,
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
        for sym, acc in self._accs.get(wkey, {}).items():
            if symbols is None or sym in symbols:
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
        """Ingest one live Quote into the seven-period accumulators; returns any status events."""
        events: list[DataStatusEvent] = []
        exch_ts_us = quote.exch_ts_ms * 1000
        day = self._accepts_day(exch_ts_us)
        if day is None:
            return events

        if self.active_source is None:
            self.bind_active_source(quote.source, quote.src_gen)
        elif quote.source != self.active_source:
            events.extend(
                self.interrupt(
                    kind="SOURCE_CHANGED",
                    new_source=quote.source,
                    new_src_gen=quote.src_gen,
                    ts_us=exch_ts_us,
                )
            )
        elif quote.src_gen < self.active_src_gen:
            return events
        elif quote.src_gen > self.active_src_gen:
            events.extend(
                self.interrupt(
                    kind="RECONNECT",
                    new_source=quote.source,
                    new_src_gen=quote.src_gen,
                    ts_us=exch_ts_us,
                )
            )

        track = self._track(quote.symbol)
        if track.last_source == quote.source and track.last_src_gen is not None and quote.src_gen < track.last_src_gen:
            return events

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
                self._mark_touched(quote.symbol, gap_start, exch_ts_us, "GAP")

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

        if (
            self.max_quote_gap_ms is not None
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
            self._mark_touched(quote.symbol, track.last_exch_ts_ms * 1000, exch_ts_us, "GAP")

        wins = windows_for_event_us(day, exch_ts_us)
        if not wins:
            # Outside the sessions: only (re)establishes an unknown baseline, never counted in any bar.
            if track.cum_baseline is None:
                self._compute_delta(track, quote)
                if _baseline_known(track) or quote.volume is None:
                    self._resolve_pending(quote.symbol, track, exch_ts_us)
            self._remember(track, quote)
            return events

        delta_vol, delta_amt, trade_activity = self._compute_delta(track, quote)
        if track.pending and (_baseline_known(track) or quote.volume is None):
            self._resolve_pending(quote.symbol, track, exch_ts_us)
        self._remember(track, quote)

        late = False
        for period, (start_us, end_us) in wins:
            wkey: WindowKey = (day, period, start_us, end_us)
            if wkey in self._sealed:
                late = True
                continue
            if self._is_window_interrupted(wkey, quote.symbol):
                continue
            bucket = self._accs.setdefault(wkey, {})
            acc = bucket.get(quote.symbol)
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
                if self._marks.get(wkey, {}).get(quote.symbol) is not None:
                    acc.has_gap = True
                    acc.complete = False
                bucket[quote.symbol] = acc
            elif acc.source != quote.source or acc.src_gen != quote.src_gen:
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
        if late:
            self._stats.setdefault(quote.source, SourceSealStats()).late_count += 1
        return events

    @staticmethod
    def _remember(track: _SymbolTrack, quote: Quote) -> None:
        track.last_source = quote.source
        track.last_src_gen = quote.src_gen
        if quote.src_seq is not None:
            track.last_src_seq = quote.src_seq
        track.last_exch_ts_ms = quote.exch_ts_ms

    def _compute_delta(self, track: _SymbolTrack, quote: Quote) -> tuple[int, int, bool]:
        if quote.volume is None:
            return 0, 0, quote.last_e4 is not None and quote.last_e4 > 0
        amt = 0 if quote.amount_e4 is None else quote.amount_e4
        if track.cum_baseline is None:
            # Baseline-establishing quote: its cumulative volume, amount and price belong to no bar.
            track.cum_baseline = (quote.volume, amt)
            return 0, 0, False
        prev_vol, prev_amt = track.cum_baseline
        if quote.volume < prev_vol:
            track.cum_baseline = (quote.volume, amt)
            return 0, 0, False
        delta_vol = quote.volume - prev_vol
        delta_amt = max(0, amt - prev_amt)
        track.cum_baseline = (quote.volume, amt)
        return delta_vol, delta_amt, delta_vol > 0

    def _in_same_session(self, day: TradingDay, ts1_us: int, ts2_us: int) -> bool:
        return any(s <= ts1_us <= e and s <= ts2_us <= e for s, e in cn_a_sessions(day))

    # ------------------------------------------------------------------ Native Bar ingestion

    def on_bar(self, bar: Bar) -> list[DataStatusEvent]:
        """Ingest a native upstream Bar of one of the seven periods, taken as-is.

        Bars of another day, unknown periods, not finalised (`final is not True`) or off the session windows are
        rejected before touching any state.
        """
        events: list[DataStatusEvent] = []
        day = self._accepts_day(bar.bar_start_us)
        if day is None:
            return events
        period = bar.period
        if not is_bar_period(period):
            self.rejected_bars += 1
            return events
        if bar.final is not True:
            self.rejected_bars += 1
            return events
        valid_wins = bar_windows(day, period)
        if (bar.bar_start_us, bar.bar_end_us) not in valid_wins:
            self.rejected_bars += 1
            return events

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

        wkey: WindowKey = (day, period, bar.bar_start_us, bar.bar_end_us)
        if wkey in self._sealed:
            self._stats.setdefault(bar.source, SourceSealStats()).late_count += 1
            return events

        prev_end = self._last_bar_end.get((bar.symbol, period))
        if prev_end is not None and prev_end < bar.bar_start_us:
            skipped = [(s, e) for s, e in valid_wins if prev_end <= s and e <= bar.bar_start_us]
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
                    sk_key: WindowKey = (day, period, sk_s, sk_e)
                    if sk_key not in self._sealed:
                        self._mark_window_interrupted(sk_key, {bar.symbol})
        self._last_bar_end[(bar.symbol, period)] = bar.bar_end_us

        if self._is_window_interrupted(wkey, bar.symbol):
            return events

        bucket = self._accs.setdefault(wkey, {})
        existing = bucket.get(bar.symbol)
        if existing is not None and (existing.source != bar.source or existing.src_gen != bar.src_gen):
            existing.interrupted = True
            existing.complete = False
            return events

        bucket[bar.symbol] = _WindowAcc(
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
            complete=bar.complete and self._marks.get(wkey, {}).get(bar.symbol) is None,
            has_gap=self._marks.get(wkey, {}).get(bar.symbol) is not None,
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
        partial: set[Symbol] = set()
        window_gapped = wkey in self._interrupted_windows and self._interrupted_windows[wkey] is None
        interrupted_syms = self._interrupted_windows.get(wkey)
        if interrupted_syms is not None:
            gapped.update(interrupted_syms)
        for sym, mark in self._marks.pop(wkey, {}).items():
            (partial if mark == "PARTIAL" else gapped).add(sym)
        # Open intervals (hi = +inf, first quote still missing) affect every window sealed meanwhile.
        for sym, track in self._tracks.items():
            for kind, lo in track.pending.items():
                if not self._touched_from(lo, end_us):
                    continue
                if kind == "PARTIAL":
                    if end_us > self.takeover_us(sym):
                        partial.add(sym)
                else:
                    gapped.add(sym)
        for sym, takeover in self._takeover.items():
            if sym not in self._tracks and takeover > self._open_us and end_us > takeover:
                partial.add(sym)

        for sym, acc in self._accs.pop(wkey, {}).items():
            if sym in partial:
                continue
            if acc.has_gap or acc.interrupted or sym in gapped:
                gapped.add(sym)
                acc.complete = False
            if acc.has_bar() and acc.source is not None:
                sc = (
                    self._consume_source_changed(sym, period, acc.source)
                    if not acc.interrupted and acc.source == self.active_source
                    else False
                )
                bars[sym] = acc.to_bar(source_changed=sc)
            elif sym not in gapped and (
                acc.explicit_no_trade or (acc.had_non_stale_quote and not acc.had_trade_activity)
            ):
                no_trade.add(sym)

        for sym, p, e in list(self._explicit_no_trade):
            if p == period and e == end_us:
                no_trade.add(sym)

        default_takeover = self._default_takeover_us
        sealed = SealedWindow(
            day=day,
            period=period,
            start_us=start_us,
            end_us=end_us,
            released_us=released_us,
            seal_reason=seal_reason,
            bars=bars,
            no_trade=frozenset(no_trade - partial),
            gapped=frozenset(gapped - partial),
            window_gapped=window_gapped,
            partial_start=frozenset(partial),
            known=frozenset(self._tracks) | frozenset(self._takeover),
            default_partial=default_takeover > self._open_us and end_us > default_takeover,
            default_gap=self._global_gap_lo is not None and self._touched_from(self._global_gap_lo, end_us),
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
        effective_from_us: int | None = None,
    ) -> PeriodSlice:
        """Project a SealedWindow into a PeriodSlice with exact 1-to-1 Bar or explicit Missing per symbol.

        PARTIAL_START follows the data service's own per-symbol observation, never the subscription time:
        `effective_from_us` only decides (at the caller) whether the boundary is pushed at all.
        """
        del effective_from_us
        bars: list[Bar] = []
        missing: list[Missing] = []
        for sym in sorted(symbols):
            if sealed.is_partial(sym):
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
            elif sealed.is_gapped(sym):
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

    def _seal_boundary(self, idx: int, seal_reason: SealReason, released_us: int) -> list[SealedWindow]:
        day = self._day
        end_us, periods = self._boundaries[idx]
        if day is None or end_us <= self._default_takeover_us:
            return []
        out: list[SealedWindow] = []
        for period in periods:
            start_us = self._open_us if period == "1d" else end_us - TRIGGER_PERIOD_MINUTES[period] * 60_000_000
            out.append(
                self.seal_window(day, period, start_us, end_us, seal_reason=seal_reason, released_us=released_us)
            )
        return out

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
        if self._accepts_day(watermark_us) is None:
            return []
        sealed_list: list[SealedWindow] = []
        while self._cursor < len(self._boundaries):
            end_us, _ = self._boundaries[self._cursor]
            proven = (
                (watermark_us > end_us or (watermark_us == end_us and covers_inclusive))
                if self._is_tail(end_us)
                else watermark_us >= end_us
            )
            if not proven:
                break
            rel = now_us if now_us > end_us else end_us + 1
            sealed_list.extend(self._seal_boundary(self._cursor, "WATERMARK", rel))
            self._cursor += 1
        return sealed_list

    def check_deadline_seals(self, now_us: int) -> list[SealedWindow]:
        """Seal all unsealed windows whose deadline `end_us + allowed_lateness_us <= now_us` has arrived."""
        sealed_list: list[SealedWindow] = []
        while self._cursor < len(self._boundaries):
            end_us, _ = self._boundaries[self._cursor]
            if now_us < end_us + self.allowed_lateness_us:
                break
            sealed_list.extend(self._seal_boundary(self._cursor, "DEADLINE", now_us))
            self._cursor += 1
        return sealed_list
