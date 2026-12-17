"""`SimMarketDataSource`: replayed REFERENCE + SIGNAL market data with source switch / reconnect faults.

Nothing is visible before it could have arrived: a bar is visible once `bar_end_us + allowed_lateness_us`
has passed and a quote once its `recv_us` has passed.

Prices are never adjusted locally. `FRONT_RATIO` history is replayed from per-anchor-day series (what the
upstream source answers when asked on that day) and served only on its own anchor day, so a backtest can never
see an ex-dividend adjustment before it happens. Matching, ledgers and risk read the unadjusted `bars` only.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from qp_broker_sim.clock import Phase, SimClock, TieBreak
from qp_contracts.enums import AdjustMode, Derivation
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
    SourceSegment,
    TickBatch,
    TradingCalendar,
)
from qp_contracts.rules import check_adjust_mode, cn_a_sessions, is_bar_period, trading_day_of_us, windows_touched

Role = Literal["SIGNAL", "REFERENCE"]
SwitchKind = Literal["START", "SOURCE_CHANGED", "RECONNECT"]
StatusListener = Callable[[DataStatusEvent], None]


class SimDataError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class SimDataset:
    """Replay input. `no_trade` holds `(symbol, period, window_end_us)` with positive no-trade evidence.

    `bars` are unadjusted (NONE) prices: the only prices matching, ledgers and risk ever see.
    `front_ratio_bars[D]` is the FRONT_RATIO history the source answers on anchor day D: bars of trading days
    strictly before D, on D's basis. Day-D rows are never stored (D's own factor is 1.0, so D is served from the
    NONE bars); a row on or after its anchor day is rejected here, which makes look-ahead impossible by construction.
    """

    calendar: TradingCalendar
    instruments: Mapping[str, InstrumentMeta]
    bars: tuple[Bar, ...] = ()
    quotes: tuple[Quote, ...] = ()
    dividends: tuple[DividendFactor, ...] = ()
    no_trade: frozenset[tuple[str, str, int]] = frozenset()
    gaps: tuple[tuple[str, int, int], ...] = ()
    front_ratio_bars: Mapping[str, tuple[Bar, ...]] = field(default_factory=dict)
    _index: dict[tuple[str, str], dict[tuple[int, int], Bar]] = field(default_factory=dict, compare=False, repr=False)
    _fr_index: dict[tuple[str, str, str], list[Bar]] = field(default_factory=dict, compare=False, repr=False)
    _quote_us: dict[str, list[int]] = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self) -> None:
        for bar in self.bars:
            self._index.setdefault((bar.symbol, bar.period), {})[(bar.bar_start_us, bar.bar_end_us)] = bar
        for anchor, rows in self.front_ratio_bars.items():
            if not self.calendar.is_trading_day(anchor):
                raise ValueError(f"front_ratio_bars anchor {anchor!r} is not a calendar trading day")
            seen: set[tuple[str, str, int]] = set()
            for bar in rows:
                if not is_bar_period(bar.period):
                    raise ValueError(f"front_ratio_bars[{anchor}] has non bar period {bar.period!r}")
                if trading_day_of_us(bar.bar_start_us) >= anchor:
                    raise ValueError(f"front_ratio_bars[{anchor}] holds a bar on or after its anchor day (look-ahead)")
                key = (bar.symbol, bar.period, bar.bar_start_us)
                if key in seen:
                    raise ValueError(f"front_ratio_bars[{anchor}] repeats {key}")
                seen.add(key)
                self._fr_index.setdefault((anchor, bar.symbol, bar.period), []).append(bar)
        for series in self._fr_index.values():
            series.sort(key=lambda b: b.bar_start_us)
        for q in sorted(self.quotes, key=lambda x: x.recv_us):
            self._quote_us.setdefault(q.symbol, []).append(q.recv_us)

    def bar_at(self, symbol: str, period: str, start_us: int, end_us: int) -> Bar | None:
        return self._index.get((symbol, period), {}).get((start_us, end_us))

    def series(self, symbol: str, period: str) -> list[Bar]:
        return sorted(self._index.get((symbol, period), {}).values(), key=lambda b: b.bar_start_us)

    def in_gap(self, symbol: str, start_us: int, end_us: int) -> bool:
        return any(s == symbol and gs < end_us and start_us < ge for s, gs, ge in self.gaps)

    def periods(self) -> frozenset[str]:
        """Periods with at least one unadjusted bar."""
        return frozenset(period for _, period in self._index)

    def front_ratio_series(self, anchor_day: str, symbol: str, period: str) -> list[Bar] | None:
        """FRONT_RATIO history anchored at `anchor_day`; None when the dataset has no series for that day."""
        if anchor_day not in self.front_ratio_bars:
            return None
        return list(self._fr_index.get((anchor_day, symbol, period), ()))

    def first_quote_at_or_after(self, symbol: str, ts_us: int) -> int | None:
        """Receive time of the symbol's first quote at or after `ts_us` (None: no such quote, +inf)."""
        times = self._quote_us.get(symbol, [])
        pos = bisect_left(times, ts_us)
        return times[pos] if pos < len(times) else None

    def has_quotes(self, symbol: str) -> bool:
        return symbol in self._quote_us


@dataclass(frozen=True)
class SourceEpoch:
    since_us: int
    source: str
    src_gen: int
    kind: SwitchKind
    gap_start_us: int | None = None  # last trusted instant of the previous source (rule B `lo`)


def copy_bar(bar: Bar, *, source: str, src_gen: int, complete: bool, source_changed: bool) -> Bar:
    return Bar(
        symbol=bar.symbol,
        period=bar.period,
        bar_start_us=bar.bar_start_us,
        bar_end_us=bar.bar_end_us,
        open_e4=bar.open_e4,
        high_e4=bar.high_e4,
        low_e4=bar.low_e4,
        close_e4=bar.close_e4,
        volume=bar.volume,
        amount_e4=bar.amount_e4,
        source=source,
        src_gen=src_gen,
        derivation=bar.derivation,
        final=bar.final,
        complete=complete,
        source_changed=source_changed,
    )


def bar_batch(
    symbol: str,
    period: str,
    bars: Sequence[Bar],
    gaps: tuple[tuple[int, int], ...] = (),
    *,
    adjust_mode: AdjustMode = "NONE",
    anchor_day: str | None = None,
) -> BarBatch:
    """Columnar batch with per-row sources/derivations and contiguous (source, derivation) segments."""
    columns: dict[str, tuple[int, ...]] = {
        "bar_start_us": tuple(b.bar_start_us for b in bars),
        "bar_end_us": tuple(b.bar_end_us for b in bars),
        "open_e4": tuple(b.open_e4 for b in bars),
        "high_e4": tuple(b.high_e4 for b in bars),
        "low_e4": tuple(b.low_e4 for b in bars),
        "close_e4": tuple(b.close_e4 for b in bars),
        "volume": tuple(b.volume for b in bars),
        "amount_e4": tuple(b.amount_e4 for b in bars),
        "complete": tuple(int(b.complete) for b in bars),
    }
    segments: list[SourceSegment] = []
    start = 0
    for idx in range(1, len(bars) + 1):
        if idx == len(bars) or (bars[idx].source, bars[idx].derivation) != (bars[start].source, bars[start].derivation):
            segments.append(
                SourceSegment(
                    start_idx=start, end_idx=idx, source=bars[start].source, derivation=bars[start].derivation
                )
            )
            start = idx
    derivations: tuple[Derivation, ...] = tuple(b.derivation for b in bars)
    return BarBatch(
        symbol=symbol,
        period=period,
        columns=columns,
        sources=tuple(b.source for b in bars),
        derivations=derivations,
        segments=tuple(segments),
        gaps=gaps,
        adjust_mode=adjust_mode,
        anchor_day=anchor_day,
    )


class _QuoteSubscription:
    def __init__(self, owner: SimMarketDataSource, symbols: frozenset[str], cb: Callable[[Quote], Awaitable[None]]):
        self.symbols = symbols
        self.cb = cb
        self._owner = owner
        self.closed = False

    def close(self) -> None:
        self.closed = True


class SimMarketDataSource:
    def __init__(
        self,
        dataset: SimDataset,
        clock: SimClock,
        *,
        source_id: str = "sim",
        roles: frozenset[Role] = frozenset({"SIGNAL", "REFERENCE"}),
        allowed_lateness_us: int = 3_000_000,
        stale_ms: int = 5_000,
        ref_gen: int = 1,
        max_symbols_per_call: int = 500,
    ) -> None:
        if allowed_lateness_us <= 0:
            raise ValueError("allowed_lateness_us must be > 0")
        self.dataset = dataset
        self.clock = clock
        self.roles = roles
        self.allowed_lateness_us = allowed_lateness_us
        self.stale_ms = stale_ms
        self.ref_gen = ref_gen
        self.max_symbols_per_call = max_symbols_per_call
        self.epochs: list[SourceEpoch] = [SourceEpoch(clock.now_us(), source_id, 0, "START")]
        self.status_listeners: list[StatusListener] = []
        self.suspended: set[str] = set()
        self._subs: list[_QuoteSubscription] = []
        self._last_quote: dict[str, Quote] = {}
        self._changed_pending: set[str] = set()
        self._closed = False
        self._touched: dict[tuple[str, int, int | None], frozenset[tuple[str, tuple[int, int]]]] = {}

    # ------------------------------------------------------------------ source state

    @property
    def current(self) -> SourceEpoch:
        return self.epochs[-1]

    def epoch_at(self, ts_us: int) -> SourceEpoch:
        active = self.epochs[0]
        for ep in self.epochs:
            if ep.since_us <= ts_us:
                active = ep
        return active

    @property
    def observed_from_us(self) -> int:
        """When the simulated data service started observing; every dataset symbol is observed from then on."""
        return self.epochs[0].since_us

    def _baseline_us(self, symbol: str, since_us: int) -> int | None:
        """Rule B `hi`: the first valid quote at or after `since_us` (None = +inf, not yet).

        A bar-only replay (no quotes for the symbol) has its baseline at `since_us` itself.
        """
        if not self.dataset.has_quotes(symbol):
            return since_us
        return self.dataset.first_quote_at_or_after(symbol, since_us)

    def _touches(self, period: str, start_us: int, end_us: int, lo_us: int, hi_us: int | None) -> bool:
        day = trading_day_of_us(start_us)
        key = (day, lo_us, hi_us)
        hit = self._touched.get(key)
        if hit is None:
            hit = frozenset(windows_touched(day, lo_us, hi_us)) if hi_us is None or hi_us >= lo_us else frozenset()
            self._touched[key] = hit
        return (period, (start_us, end_us)) in hit

    def window_interrupted(self, symbol: str, period: str, start_us: int, end_us: int) -> bool:
        """Rule A (a source change strictly inside the window) or rule B (the window owns an in-session instant of
        `[gap_start, first quote of the new source]`) after any switch or reconnect.

        Both only touch windows still unsealed at the switch; a sealed window is never changed.
        """
        for ep in self.epochs[1:]:
            if start_us < ep.since_us < end_us:
                return True
            if not is_bar_period(period) or end_us + self.allowed_lateness_us <= ep.since_us:
                continue
            lo = ep.since_us if ep.gap_start_us is None else min(ep.gap_start_us, ep.since_us)
            if self._touches(period, start_us, end_us, lo, self._baseline_us(symbol, ep.since_us)):
                return True
        return False

    def partial_start(self, symbol: str, period: str, start_us: int, end_us: int) -> bool:
        """Rule B for observation that began mid-day: `[first session start, first quote]` on the observation day.

        Windows ending no later than the observation start are history (served as complete bars); a trajectory
        started before the open has a known zero baseline and marks nothing.
        """
        obs = self.observed_from_us
        day = trading_day_of_us(start_us)
        if not is_bar_period(period) or end_us <= obs or trading_day_of_us(obs) != day:
            return False
        open_us = cn_a_sessions(day)[0][0]
        if obs < open_us:
            return False
        return self._touches(period, start_us, end_us, open_us, self._baseline_us(symbol, obs))

    def effective_bar(self, bar: Bar) -> Bar:
        """Apply source history: one window never mixes sources; interrupted windows are incomplete."""
        ep = self.epoch_at(bar.bar_start_us)
        span = bar.bar_end_us - bar.bar_start_us
        first_after_change = ep.kind == "SOURCE_CHANGED" and ep.since_us <= bar.bar_start_us < ep.since_us + span
        complete = (
            bar.complete
            and not self.window_interrupted(bar.symbol, bar.period, bar.bar_start_us, bar.bar_end_us)
            and not self.dataset.in_gap(bar.symbol, bar.bar_start_us, bar.bar_end_us)
        )
        return copy_bar(bar, source=ep.source, src_gen=ep.src_gen, complete=complete, source_changed=first_after_change)

    def live_bar(self, bar: Bar) -> Bar | None:
        """The data service's own view of a sealed window: none for a partial-start window (it is a gap)."""
        if self.partial_start(bar.symbol, bar.period, bar.bar_start_us, bar.bar_end_us):
            return None
        return self.effective_bar(bar)

    # ------------------------------------------------------------------ read anchor day and FRONT_RATIO

    def anchor_day_or_none(self) -> str | None:
        """Read anchor day D: today when it trades, else the previous trading day; None when the calendar does
        not cover today (no anchor)."""
        cal = self.dataset.calendar
        today = trading_day_of_us(self.clock.now_us())
        if cal.is_trading_day(today):
            return today
        if not cal.days or today > cal.days[-1]:
            return None
        return cal.prev_day(today)

    def read_anchor_day(self) -> str:
        day = self.anchor_day_or_none()
        if day is None:
            raise SimDataError("E_CALENDAR", "the trading calendar does not cover today: no read anchor day")
        return day

    def check_adjust(self, period: str, mode: str) -> None:
        code = check_adjust_mode(self.caps(), period, mode)
        if code is not None:
            raise SimDataError(code, f"adjust_mode {mode} is not served for period {period!r}")

    def front_ratio_rows(self, symbol: str, period: str, anchor_day: str, none_rows: Sequence[Bar]) -> list[Bar]:
        """FRONT_RATIO rows on anchor day D: the series anchored at D (days before D) followed by D's own NONE rows
        (the factor on D is 1.0). Fails closed when the dataset has no series anchored at D, or when that series
        does not cover every pre-D window the unadjusted series has (never a silently shortened history)."""
        series = self.dataset.front_ratio_series(anchor_day, symbol, period)
        if series is None:
            raise SimDataError("E_HISTORY_UNAVAILABLE", f"no FRONT_RATIO history anchored at {anchor_day}")
        covered = {(b.bar_start_us, b.bar_end_us) for b in series}
        missing = sorted(
            {
                trading_day_of_us(b.bar_start_us)
                for b in self.dataset.series(symbol, period)
                if trading_day_of_us(b.bar_start_us) < anchor_day and (b.bar_start_us, b.bar_end_us) not in covered
            }
        )
        if missing:
            raise SimDataError(
                "E_HISTORY_UNAVAILABLE",
                f"FRONT_RATIO history anchored at {anchor_day} for {symbol} {period} misses days {missing}",
            )
        today = [b for b in none_rows if trading_day_of_us(b.bar_start_us) == anchor_day]
        return [self.effective_bar(b) for b in series] + today

    def is_suspended(self, symbol: str) -> bool:
        inst = self.dataset.instruments.get(symbol)
        return symbol in self.suspended or bool(inst is not None and inst.suspended)

    def _switch(
        self, kind: Literal["SOURCE_CHANGED", "RECONNECT"], source: str, gap_start_us: int | None
    ) -> list[DataStatusEvent]:
        now = self.clock.now_us()
        ep = SourceEpoch(now, source, self.current.src_gen + 1, kind, gap_start_us)
        self.epochs.append(ep)
        gap = DataStatusEvent(
            kind="GAP",
            source=ep.source,
            src_gen=ep.src_gen,
            ts_us=now,
            gap_start_us=now if gap_start_us is None else gap_start_us,
            gap_end_us=now,
        )
        events = [gap]
        if kind == "SOURCE_CHANGED":
            events.insert(0, DataStatusEvent(kind="SOURCE_CHANGED", source=ep.source, src_gen=ep.src_gen, ts_us=now))
            self._changed_pending = {q.symbol for q in self.dataset.quotes}
        for ev in events:
            for listener in tuple(self.status_listeners):
                listener(ev)
        return events

    def switch_source(self, new_source: str, *, gap_start_us: int | None = None) -> list[DataStatusEvent]:
        """Vendor change: `SOURCE_CHANGED` + `GAP`, `src_gen` bumped, first bar after marked `source_changed`."""
        if new_source == self.current.source:
            raise ValueError("switch_source requires a different source name; use reconnect() for the same source")
        return self._switch("SOURCE_CHANGED", new_source, gap_start_us)

    def reconnect(self, *, gap_start_us: int | None = None) -> list[DataStatusEvent]:
        """Same-source reconnect: only `GAP` (never `SOURCE_CHANGED`), `src_gen` bumped."""
        return self._switch("RECONNECT", self.current.source, gap_start_us)

    # ------------------------------------------------------------------ MarketDataSource

    def caps(self) -> DataCaps:
        modes: frozenset[AdjustMode] = (
            frozenset({"NONE", "FRONT_RATIO"}) if self.dataset.front_ratio_bars else frozenset({"NONE"})
        )
        return DataCaps(
            source_id=self.current.source,
            roles=self.roles,
            heavy_gate=False,
            max_symbols_per_call=self.max_symbols_per_call,
            supported_adjust_modes=modes,
        )

    def _require(self, *roles: Role) -> None:
        """Fail closed unless the source holds at least one of `roles`."""
        if self._closed:
            raise SimDataError("E_CLOSED", "data source closed")
        if not self.roles.intersection(roles):
            wanted = "/".join(roles)
            raise SimDataError("E_ROLE", f"{wanted} method unavailable on a source with roles {sorted(self.roles)}")

    def visible_bars(self, symbol: str, period: str, *, as_of_us: int) -> list[Bar]:
        """Upstream (vendor) history: every sealed window the source has, unadjusted."""
        return [
            self.effective_bar(b)
            for b in self.dataset.series(symbol, period)
            if b.bar_end_us + self.allowed_lateness_us <= as_of_us
        ]

    def observed_bars(self, symbol: str, period: str, *, as_of_us: int) -> list[Bar]:
        """The data service's sealed windows: as `visible_bars`, minus partial-start windows (gaps)."""
        out: list[Bar] = []
        for b in self.dataset.series(symbol, period):
            if b.bar_end_us + self.allowed_lateness_us <= as_of_us and (live := self.live_bar(b)) is not None:
                out.append(live)
        return out

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        self._require("SIGNAL")
        if len(req.symbols) != 1:
            raise SimDataError("E_BAD_REQUEST", "history() serves exactly one symbol per request")
        self.check_adjust(req.period, req.adjust_mode)
        if req.period == "tick":
            raise SimDataError("E_UNSUPPORTED", "tick history is not simulated")
        sym = req.symbols[0]
        rows = self.visible_bars(sym, req.period, as_of_us=self.clock.now_us())
        anchor: str | None = None
        if req.adjust_mode != "NONE":
            anchor = self.read_anchor_day()
            rows = self.front_ratio_rows(sym, req.period, anchor, rows)
        rows = [b for b in rows if req.start_us <= b.bar_start_us < req.end_us]
        gaps = tuple((gs, ge) for s, gs, ge in self.dataset.gaps if s == sym and gs < req.end_us and req.start_us < ge)
        return bar_batch(sym, req.period, rows, gaps, adjust_mode=req.adjust_mode, anchor_day=anchor)

    async def subscribe_quotes(
        self,
        symbols: Sequence[str],
        on_quote: Callable[[Quote], Awaitable[None]],
    ) -> _QuoteSubscription:
        self._require("SIGNAL", "REFERENCE")  # REFERENCE caches subscribe to quotes as well
        sub = _QuoteSubscription(self, frozenset(symbols), on_quote)
        self._subs.append(sub)
        return sub

    def schedule_quotes(self) -> None:
        """Publish every dataset quote at its `recv_us` (MARKET phase)."""
        for q in sorted(self.dataset.quotes, key=lambda x: (x.recv_us, x.symbol)):
            self.clock.schedule(
                q.recv_us,
                Phase.MARKET,
                self._publisher(q),
                label=f"quote {q.symbol} {q.recv_us}",
                tie=TieBreak("", "", "", q.symbol, ""),
            )

    def _publisher(self, q: Quote) -> Callable[[], Awaitable[None]]:
        async def publish() -> None:
            ep = self.epoch_at(q.recv_us)
            changed = ep.kind == "SOURCE_CHANGED" and q.symbol in self._changed_pending
            self._changed_pending.discard(q.symbol)
            live = _requote(q, ep.source, ep.src_gen, changed, self.ref_gen)
            self._last_quote[q.symbol] = live
            for sub in tuple(self._subs):
                if not sub.closed and q.symbol in sub.symbols:
                    await sub.cb(live)

        return publish

    async def dividend_factors(
        self,
        *,
        symbols: Sequence[str],
        start_day: str,
        end_day: str,
    ) -> tuple[DividendFactor, ...]:
        self._require("SIGNAL")
        wanted = set(symbols)
        return tuple(d for d in self.dataset.dividends if d.symbol in wanted and start_day <= d.ex_date <= end_day)

    async def calendar(self, *, market: str) -> TradingCalendar:
        self._require("REFERENCE")
        if market not in ("CN_A", "SH", "SZ"):
            raise SimDataError("E_BAD_REQUEST", f"unknown market {market!r}")
        return self.dataset.calendar

    async def instrument(self, *, symbol: str) -> InstrumentMeta:
        self._require("REFERENCE")
        inst = self.dataset.instruments.get(symbol)
        if inst is None:
            raise SimDataError("E_UNKNOWN_SYMBOL", symbol)
        return inst

    async def snapshot(self, *, symbols: Sequence[str]) -> tuple[Quote, ...]:
        """Latest received quote per symbol with outer `age_ms`/`stale` and the reference generation."""
        self._require("REFERENCE")
        if len(symbols) > self.max_symbols_per_call:
            raise SimDataError("E_TOO_MANY_SYMBOLS", f"at most {self.max_symbols_per_call} symbols per call")
        now = self.clock.now_us()
        out: list[Quote] = []
        for sym in symbols:
            q = self._last_quote.get(sym)
            if q is None:
                continue
            age_ms = max(0, now - q.recv_us) // 1000
            out.append(_requote(q, q.source, q.src_gen, q.source_changed, self.ref_gen, age_ms, age_ms > self.stale_ms))
        return tuple(out)

    async def download_history(self, req: DownloadRequest) -> DownloadJob:
        raise SimDataError("E_UNSUPPORTED", "offline download is not simulated")

    async def download_status(self, *, job_id: str) -> DownloadJob:
        raise SimDataError("E_UNSUPPORTED", "offline download is not simulated")

    async def close(self) -> None:
        self._closed = True
        for sub in self._subs:
            sub.close()


def _requote(
    q: Quote,
    source: str,
    src_gen: int,
    source_changed: bool,
    ref_gen: int,
    age_ms: int | None = None,
    stale: bool = False,
) -> Quote:
    return Quote(
        symbol=q.symbol,
        exch_ts_ms=q.exch_ts_ms,
        recv_us=q.recv_us,
        last_e4=q.last_e4,
        open_e4=q.open_e4,
        high_e4=q.high_e4,
        low_e4=q.low_e4,
        prev_close_e4=q.prev_close_e4,
        volume=q.volume,
        amount_e4=q.amount_e4,
        bid_px_e4=q.bid_px_e4,
        bid_vol=q.bid_vol,
        ask_px_e4=q.ask_px_e4,
        ask_vol=q.ask_vol,
        source=source,
        src_gen=src_gen,
        src_seq=q.src_seq,
        ref_gen=ref_gen,
        age_ms=age_ms,
        stale=stale,
        source_changed=source_changed,
    )
