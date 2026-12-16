"""`SimMarketDataSource`: replayed REFERENCE + SIGNAL market data with source switch / reconnect faults.

Nothing is visible before it could have arrived: a bar is visible once `bar_end_us + allowed_lateness_us`
has passed and a quote once its `recv_us` has passed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from qp_broker_sim.clock import Phase, SimClock, TieBreak
from qp_contracts.enums import Derivation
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

Role = Literal["SIGNAL", "REFERENCE"]
SwitchKind = Literal["START", "SOURCE_CHANGED", "RECONNECT"]
StatusListener = Callable[[DataStatusEvent], None]


class SimDataError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class SimDataset:
    """Replay input. `no_trade` holds `(symbol, period, window_end_us)` with positive no-trade evidence."""

    calendar: TradingCalendar
    instruments: Mapping[str, InstrumentMeta]
    bars: tuple[Bar, ...] = ()
    quotes: tuple[Quote, ...] = ()
    dividends: tuple[DividendFactor, ...] = ()
    no_trade: frozenset[tuple[str, str, int]] = frozenset()
    gaps: tuple[tuple[str, int, int], ...] = ()
    _index: dict[tuple[str, str], dict[tuple[int, int], Bar]] = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self) -> None:
        for bar in self.bars:
            self._index.setdefault((bar.symbol, bar.period), {})[(bar.bar_start_us, bar.bar_end_us)] = bar

    def bar_at(self, symbol: str, period: str, start_us: int, end_us: int) -> Bar | None:
        return self._index.get((symbol, period), {}).get((start_us, end_us))

    def series(self, symbol: str, period: str) -> list[Bar]:
        return sorted(self._index.get((symbol, period), {}).values(), key=lambda b: b.bar_start_us)

    def in_gap(self, symbol: str, start_us: int, end_us: int) -> bool:
        return any(s == symbol and gs < end_us and start_us < ge for s, gs, ge in self.gaps)


@dataclass(frozen=True)
class SourceEpoch:
    since_us: int
    source: str
    src_gen: int
    kind: SwitchKind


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


def bar_batch(symbol: str, period: str, bars: Sequence[Bar], gaps: tuple[tuple[int, int], ...] = ()) -> BarBatch:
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

    def effective_bar(self, bar: Bar) -> Bar:
        """Apply source history: one window never mixes sources; interrupted windows are incomplete."""
        ep = self.epoch_at(bar.bar_start_us)
        interrupted = any(bar.bar_start_us < e.since_us < bar.bar_end_us for e in self.epochs[1:])
        span = bar.bar_end_us - bar.bar_start_us
        first_after_change = ep.kind == "SOURCE_CHANGED" and ep.since_us <= bar.bar_start_us < ep.since_us + span
        complete = (
            bar.complete and not interrupted and not self.dataset.in_gap(bar.symbol, bar.bar_start_us, bar.bar_end_us)
        )
        return copy_bar(bar, source=ep.source, src_gen=ep.src_gen, complete=complete, source_changed=first_after_change)

    def is_suspended(self, symbol: str) -> bool:
        inst = self.dataset.instruments.get(symbol)
        return symbol in self.suspended or bool(inst is not None and inst.suspended)

    def _switch(
        self, kind: Literal["SOURCE_CHANGED", "RECONNECT"], source: str, gap_start_us: int | None
    ) -> list[DataStatusEvent]:
        now = self.clock.now_us()
        ep = SourceEpoch(now, source, self.current.src_gen + 1, kind)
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
        return DataCaps(
            source_id=self.current.source,
            roles=self.roles,
            heavy_gate=False,
            max_symbols_per_call=self.max_symbols_per_call,
        )

    def _require(self, *roles: Role) -> None:
        """Fail closed unless the source holds at least one of `roles`."""
        if self._closed:
            raise SimDataError("E_CLOSED", "data source closed")
        if not self.roles.intersection(roles):
            wanted = "/".join(roles)
            raise SimDataError("E_ROLE", f"{wanted} method unavailable on a source with roles {sorted(self.roles)}")

    def visible_bars(self, symbol: str, period: str, *, as_of_us: int) -> list[Bar]:
        return [
            self.effective_bar(b)
            for b in self.dataset.series(symbol, period)
            if b.bar_end_us + self.allowed_lateness_us <= as_of_us
        ]

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        self._require("SIGNAL")
        if len(req.symbols) != 1:
            raise SimDataError("E_BAD_REQUEST", "history() serves exactly one symbol per request")
        if req.period == "tick":
            raise SimDataError("E_UNSUPPORTED", "tick history is not simulated")
        sym = req.symbols[0]
        rows = [
            b
            for b in self.visible_bars(sym, req.period, as_of_us=self.clock.now_us())
            if req.start_us <= b.bar_start_us < req.end_us
        ]
        gaps = tuple((gs, ge) for s, gs, ge in self.dataset.gaps if s == sym and gs < req.end_us and req.start_us < ge)
        return bar_batch(sym, req.period, rows, gaps)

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
