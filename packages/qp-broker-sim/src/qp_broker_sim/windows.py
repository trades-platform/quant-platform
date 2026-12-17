"""`SimWindowFeed` (host-side window subscriptions), snapshot-bound `SimDataFeed`, and `SimSessionCalendar`.

Every sealed batch gets a dense `feed_seq`; `delivered_upto` only advances over a contiguous, fully sent
prefix, so a later batch delivered early never makes an earlier, still-unsent batch look delivered.
Windows are sealed by deadline at `end_us + allowed_lateness_us`, so `released_us > end_us` always holds.

All seven bar periods are served. Boundaries are scheduled only for periods that some subscription asks for or the
dataset has bars in. Completeness follows the data service's own observation of each symbol (rules A and B), not
the host's subscription time. Pushed bars are always unadjusted; FRONT_RATIO is a pull-only read on the anchor day.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from qp_broker_sim.clock import Phase, SimClock
from qp_broker_sim.market import SimDataError, SimMarketDataSource, bar_batch
from qp_contracts.enums import AdjustMode
from qp_contracts.model.market import Bar, BarBatch, DataStatusEvent, HistoryRequest, TickBatch, TradingCalendar
from qp_contracts.model.trigger import (
    FeedStatus,
    Missing,
    MissingReason,
    PeriodSlice,
    TriggerPeriod,
    TriggerPlanLimits,
    WindowClose,
    WindowSubscribeAck,
)
from qp_contracts.rules import (
    BAR_PERIODS,
    CN_A_SESSION_TEMPLATE_VER,
    TRIGGER_PERIOD_MINUTES,
    at_us,
    bar_windows,
    cn_a_sessions,
    is_bar_period,
    trading_day_of_us,
)

CloseCallback = Callable[[WindowClose], Awaitable[None]]
StatusCallback = Callable[[FeedStatus], Awaitable[None]]

RANK_STATUS = (0, 0, "")
RANK_CLOSE = (1, 0, "")
MAX_WINDOW_CELLS = TriggerPlanLimits().max_window_cells


@dataclass
class _Sub:
    ack: WindowSubscribeAck
    group_id: str
    on_close: CloseCallback
    on_status: StatusCallback
    closed: bool = False


class SimWindowSubscription:
    def __init__(self, sub: _Sub) -> None:
        self._sub = sub

    @property
    def ack(self) -> WindowSubscribeAck:
        return self._sub.ack

    async def close(self) -> None:
        self._sub.closed = True


_day_of = trading_day_of_us


class SimWindowFeed:
    """One host connection to the simulated data service (all its window subscriptions share `feed_seq`)."""

    def __init__(
        self,
        source: SimMarketDataSource,
        clock: SimClock,
        *,
        feed_instance: str = "simfeed-1",
    ) -> None:
        self.source = source
        self.clock = clock
        self.feed_instance = feed_instance
        self.allowed_lateness_us = source.allowed_lateness_us
        self.start_us = clock.now_us()
        self.published: list[tuple[int, Bar]] = []
        self.reorder_same_instant = False
        self._subs: list[_Sub] = []
        self._seq = 0
        self._sent: set[int] = set()
        self._delivered_upto = 0
        self._scheduled: set[int] = set()
        self._n_sub = 0
        # Every bar sealed after this connection started is published under some feed_seq, whether or not a
        # window subscription covers it, so schedule-only hosts still see a moving watermark and intraday bars.
        self._unpublished: list[Bar] = sorted(
            (b for b in source.dataset.bars if b.bar_end_us + self.allowed_lateness_us > self.start_us),
            key=lambda b: (b.bar_end_us, b.symbol, b.period, b.bar_start_us),
        )
        self._next_unpublished = 0
        self._published_keys: set[tuple[str, str, int]] = set()
        source.status_listeners.append(self._on_source_status)
        self.schedule_day(_day_of(self.start_us))

    # ------------------------------------------------------------------ WindowFeed

    async def subscribe_windows(
        self,
        *,
        group_id: str,
        symbols: Sequence[str],
        periods: Sequence[TriggerPeriod],
        on_close: CloseCallback,
        on_status: StatusCallback,
    ) -> SimWindowSubscription:
        if not symbols or len(set(symbols)) != len(symbols):
            raise SimDataError("E_BAD_REQUEST", "symbols must be non-empty and unique")
        if not periods or len(set(periods)) != len(periods) or not all(is_bar_period(p) for p in periods):
            raise SimDataError("E_UNSUPPORTED", f"unsupported trigger periods {tuple(periods)!r}")
        if len(symbols) * len(periods) > MAX_WINDOW_CELLS:
            raise SimDataError(
                "E_CAPACITY", f"{len(symbols)} symbols x {len(periods)} periods exceed {MAX_WINDOW_CELLS} window cells"
            )
        self._n_sub += 1
        now = self.clock.now_us()
        ack = WindowSubscribeAck(
            subscription_id=f"sub-{self._n_sub}",
            feed_instance=self.feed_instance,
            base_feed_seq=self._delivered_upto,
            symbols=tuple(sorted(symbols)),
            periods=tuple(sorted(periods, key=lambda p: TRIGGER_PERIOD_MINUTES[p])),
            session_template_ver=CN_A_SESSION_TEMPLATE_VER,
            effective_from_us=now,
        )
        sub = _Sub(ack=ack, group_id=group_id, on_close=on_close, on_status=on_status)
        self._subs.append(sub)
        self.schedule_day(_day_of(now))
        return SimWindowSubscription(sub)

    async def calendar(self) -> TradingCalendar:
        return self.source.dataset.calendar

    async def sessions(self, day: str) -> tuple[tuple[int, int], ...]:
        return cn_a_sessions(day)

    def delivered_upto(self) -> int:
        """Heartbeat delivery watermark for this connection."""
        return self._delivered_upto

    def snapshot(self, visible_seq: int) -> SimDataFeed:
        if visible_seq > self._delivered_upto:
            raise SimDataError("E_SNAPSHOT_AHEAD", f"visible_seq {visible_seq} > delivered {self._delivered_upto}")
        return SimDataFeed(self, visible_seq)

    # ------------------------------------------------------------------ scheduling

    def scheduled_periods(self) -> tuple[TriggerPeriod, ...]:
        """Periods that get boundaries: asked for by an open subscription or present in the dataset."""
        wanted = {p for sub in self._subs if not sub.closed for p in sub.ack.periods}
        wanted.update(p for p in self.source.dataset.periods() if is_bar_period(p))
        return tuple(p for p in BAR_PERIODS if p in wanted)

    def schedule_day(self, day: str) -> None:
        """Schedule deadline seals for every boundary of `day` not yet scheduled and still in the future."""
        if not self.source.dataset.calendar.is_trading_day(day):
            return
        now = self.clock.now_us()
        boundaries = sorted({end for p in self.scheduled_periods() for _, end in bar_windows(day, p)})
        for end in boundaries:
            release = end + self.allowed_lateness_us
            if end in self._scheduled or end <= now:
                continue
            self._scheduled.add(end)
            self.clock.schedule(release, Phase.MARKET, self._releaser(day, end), label=f"seal {end}", rank=RANK_CLOSE)

    def _releaser(self, day: str, end_us: int) -> Callable[[], Awaitable[None]]:
        async def release() -> None:
            await self._release(day, end_us)

        return release

    async def _release(self, day: str, end_us: int) -> None:
        released = self.clock.now_us()
        batches: list[tuple[_Sub, WindowClose]] = []
        for sub in sorted(self._subs, key=lambda s: s.group_id):
            if sub.closed or end_us <= sub.ack.effective_from_us:
                continue
            due = [p for p in sub.ack.periods if any(e == end_us for _, e in bar_windows(day, p))]
            if not due:
                continue
            slices = tuple(self._slice(sub, day, p, end_us) for p in due)
            self._seq += 1
            seq = self._seq
            for sl in slices:
                self._publish(seq, sl.bars)
            batches.append(
                (
                    sub,
                    WindowClose(
                        subscription_id=sub.ack.subscription_id,
                        feed_instance=self.feed_instance,
                        feed_seq=seq,
                        delivered_upto=0,
                        group_id=sub.group_id,
                        trading_day=day,
                        end_us=end_us,
                        released_us=released,
                        slices=slices,
                        complete=all(s.complete for s in slices),
                    ),
                )
            )
        rest: list[Bar] = []
        while self._next_unpublished < len(self._unpublished):
            bar = self._unpublished[self._next_unpublished]
            if bar.bar_end_us > end_us:
                break
            self._next_unpublished += 1
            if (bar.symbol, bar.period, bar.bar_start_us) not in self._published_keys:
                live = self.source.live_bar(bar)
                if live is not None:  # a partial-start window is a gap, never a bar
                    rest.append(live)
        if rest:
            # Not addressed to any subscription on this connection: counts as delivered once published.
            self._seq += 1
            self._publish(self._seq, rest)
            self._mark_sent(self._seq)
        if self.reorder_same_instant:
            batches.reverse()
        for sub, batch in batches:
            self._mark_sent(batch.feed_seq)
            await sub.on_close(_with_upto(batch, self._delivered_upto))

    def _publish(self, seq: int, bars: Sequence[Bar]) -> None:
        for bar in bars:
            self._published_keys.add((bar.symbol, bar.period, bar.bar_start_us))
            self.published.append((seq, bar))

    def _mark_sent(self, seq: int) -> None:
        self._sent.add(seq)
        while self._delivered_upto + 1 in self._sent:
            self._delivered_upto += 1

    def _slice(self, sub: _Sub, day: str, period: TriggerPeriod, end_us: int) -> PeriodSlice:
        start_us = next(s for s, e in bar_windows(day, period) if e == end_us)
        bars: list[Bar] = []
        missing: list[Missing] = []
        src = self.source
        ds = src.dataset
        for sym in sub.ack.symbols:
            reason: MissingReason | None = None
            raw = ds.bar_at(sym, period, start_us, end_us)
            if src.partial_start(sym, period, start_us, end_us):
                reason = "PARTIAL_START"
            elif src.is_suspended(sym):
                reason = "SUSPENDED"
            elif raw is not None:
                bars.append(self.source.effective_bar(raw))
                continue
            elif (sym, period, end_us) in ds.no_trade:
                reason = "NO_TRADE"
            elif ds.in_gap(sym, start_us, end_us) or src.window_interrupted(sym, period, start_us, end_us):
                reason = "GAP"
            else:
                reason = "NO_DATA"
            missing.append(Missing(symbol=sym, reason=reason))
        return PeriodSlice(
            period=period,
            start_us=start_us,
            end_us=end_us,
            bars=tuple(bars),
            missing=tuple(missing),
            complete=not missing and all(b.complete for b in bars),
            seal_reason="DEADLINE",
        )

    # ------------------------------------------------------------------ status

    def _on_source_status(self, ev: DataStatusEvent) -> None:
        ts = ev.ts_us
        phase_ts = ts if self.clock.can_schedule(ts, Phase.MARKET) else ts + 1
        for sub in self._subs:
            if sub.closed:
                continue
            start, end = self._affected(sub, ts)
            status = FeedStatus(
                subscription_id=sub.ack.subscription_id,
                feed_instance=self.feed_instance,
                event=ev,
                affected_periods=sub.ack.periods,
                affected_start_us=start,
                affected_end_us=end,
            )
            self.clock.schedule(
                phase_ts, Phase.MARKET, self._status_sender(sub, status), label=f"status {ev.kind}", rank=RANK_STATUS
            )

    @staticmethod
    def _status_sender(sub: _Sub, status: FeedStatus) -> Callable[[], Awaitable[None]]:
        async def send() -> None:
            if not sub.closed:
                await sub.on_status(status)

        return send

    @staticmethod
    def _affected(sub: _Sub, ts_us: int) -> tuple[int | None, int | None]:
        day = _day_of(ts_us)
        hits = [(s, e) for p in sub.ack.periods for s, e in bar_windows(day, p) if s <= ts_us < e]
        if not hits:
            return None, None
        return min(s for s, _ in hits), max(e for _, e in hits)


def _with_upto(batch: WindowClose, upto: int) -> WindowClose:
    return WindowClose(
        subscription_id=batch.subscription_id,
        feed_instance=batch.feed_instance,
        feed_seq=batch.feed_seq,
        delivered_upto=upto,
        group_id=batch.group_id,
        trading_day=batch.trading_day,
        end_us=batch.end_us,
        released_us=batch.released_us,
        slices=batch.slices,
        complete=batch.complete,
    )


class SimDataFeed:
    """Strategy pull port frozen at `visible_seq`: published batches with a larger seq are never visible.

    Data that already existed when the feed connection was created counts as sequence 0.
    """

    def __init__(self, feed: SimWindowFeed, visible_seq: int) -> None:
        self._feed = feed
        self.visible_seq = visible_seq
        self.feed_instance = feed.feed_instance
        # The read anchor day D this snapshot belongs to; FRONT_RATIO reads after the day rolls are expired.
        self.anchor_day = feed.source.anchor_day_or_none()

    def _rows(self, symbol: str, period: str) -> list[Bar]:
        rows: dict[int, Bar] = {
            b.bar_start_us: b for b in self._feed.source.observed_bars(symbol, period, as_of_us=self._feed.start_us)
        }
        for seq, bar in self._feed.published:
            if seq <= self.visible_seq and bar.symbol == symbol and bar.period == period:
                rows[bar.bar_start_us] = bar
        return [rows[k] for k in sorted(rows)]

    async def bars(
        self,
        *,
        symbol: str,
        period: str,
        count: int,
        require_single_source: bool = False,
        adjust_mode: AdjustMode = "NONE",
    ) -> BarBatch:
        if count < 1:
            raise ValueError("count must be >= 1")
        rows, anchor = self._mode_rows(symbol, period, adjust_mode)
        rows = rows[-count:]
        if require_single_source and len({b.source for b in rows}) > 1:
            raise SimDataError("E_MIXED_SOURCE", f"{symbol} {period} spans sources {sorted({b.source for b in rows})}")
        return bar_batch(symbol, period, rows, adjust_mode=adjust_mode, anchor_day=anchor)

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        if len(req.symbols) != 1:
            raise SimDataError("E_BAD_REQUEST", "history() serves exactly one symbol per request")
        sym = req.symbols[0]
        rows, anchor = self._mode_rows(sym, req.period, req.adjust_mode)
        rows = [b for b in rows if req.start_us <= b.bar_start_us < req.end_us]
        return bar_batch(sym, req.period, rows, adjust_mode=req.adjust_mode, anchor_day=anchor)

    def _mode_rows(self, symbol: str, period: str, mode: AdjustMode) -> tuple[list[Bar], str | None]:
        """NONE: the snapshot's rows. FRONT_RATIO: served only on the snapshot's own anchor day D (fail closed)."""
        src = self._feed.source
        src.check_adjust(period, mode)
        rows = self._rows(symbol, period)
        if mode == "NONE":
            return rows, None
        if self.anchor_day is None:
            raise SimDataError("E_CALENDAR", "the trading calendar does not cover the snapshot day")
        if src.anchor_day_or_none() != self.anchor_day:
            raise SimDataError("E_SNAPSHOT_EXPIRED", f"snapshot anchored at {self.anchor_day} is from an earlier day")
        return src.front_ratio_rows(symbol, period, self.anchor_day, rows), self.anchor_day


class SimSessionCalendar:
    """Read-only `SessionCalendar` over a trusted calendar snapshot and the fixed UTC+8 session template."""

    def __init__(self, calendar: TradingCalendar, clock: SimClock) -> None:
        self._cal = calendar
        self._clock = clock

    def trading_day(self) -> str | None:
        day = _day_of(self._clock.now_us())
        return day if self._cal.is_trading_day(day) else None

    def is_trading_day(self, day: str) -> bool:
        return self._cal.is_trading_day(day)

    def next_trading_day(self, day: str) -> str | None:
        return self._cal.next_day(day)

    def prev_trading_day(self, day: str) -> str | None:
        return self._cal.prev_day(day)

    def at_us(self, day: str, hms: str) -> int:
        return at_us(day, hms)

    def sessions(self, day: str) -> tuple[tuple[int, int], ...]:
        return cn_a_sessions(day) if self._cal.is_trading_day(day) else ()

    def windows(self, day: str, period: TriggerPeriod) -> tuple[tuple[int, int], ...]:
        return bar_windows(day, period) if self._cal.is_trading_day(day) else ()
