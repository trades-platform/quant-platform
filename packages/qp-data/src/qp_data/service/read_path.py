"""Unified read path for the seven bar periods, the history layer, staging, day prefix and the anchor guard.

`bars()` and `history()` are served by one function (`HistoryService.read`). A result is stitched from three
segments that never overlap in time and need no local adjustment math (the FRONT_RATIO factor of the current trading
day D is 1.0, so D's unadjusted prices are already on D's basis):

- history: whole-day blocks of days before D from `HistoryStore`, keyed by
  `(source_id, symbol, period, adjust_mode, trading_day)`, loaded through the single loader on a miss;
- day prefix: D's windows ending at or before `cut = min(T(s), the symbol's takeover point)` from the same
  source's finalised unadjusted history (never the request's wall-clock time);
- live: Live(D) rows and gaps published at or before the snapshot's `visible_seq`.

Check order is fixed: adjust mode (`E_ADJUST_UNSUPPORTED`) -> period source (`E_UNSUPPORTED`). After every await the
day barrier runs first and then the generation is compared (`E_SNAPSHOT_EXPIRED`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, cast

from qp_contracts.enums import AdjustMode
from qp_contracts.ids import SourceId, Symbol, TradingDay
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.data_inspect import DataMaintDayView
from qp_contracts.model.market import Bar, BarBatch, TradingCalendar
from qp_contracts.ports.data_source import MarketDataSource
from qp_contracts.ports.datafeed import Clock
from qp_contracts.rules import (
    at_us,
    bar_windows,
    check_adjust_mode,
    history_period_source,
    requires_anchor_day,
    trading_day_of_us,
)
from qp_data.service.aggregator import BarAggregator
from qp_data.service.loader import HistoryLoader, LoaderLimits, windows_per_day
from qp_data.sources.base import DataSourceError
from qp_data.store.memory import (
    FRONT_MODES,
    BlockKey,
    DayBlock,
    HistoryStore,
    LiveDayStore,
    StoreError,
    build_bar_batch,
)

_INF = 1 << 62
Generation = tuple[TradingDay | None, int]
SeriesRef = tuple[SourceId, Symbol, str]


class RouterView(Protocol):
    """What the read path needs from the SourceRouter (kept as a protocol to avoid an import cycle)."""

    @property
    def calendar(self) -> TradingCalendar: ...

    @property
    def clock(self) -> Clock: ...

    @property
    def day(self) -> TradingDay | None: ...

    @property
    def generation(self) -> Generation: ...

    @property
    def aggregator(self) -> BarAggregator: ...

    @property
    def cache(self) -> LiveDayStore: ...

    def ensure_day(self, now_us: int | None = None) -> TradingDay | None: ...

    def signal_source(self) -> tuple[SourceId, MarketDataSource] | None: ...

    def prev_close(self, symbol: Symbol) -> int | None: ...


@dataclass(frozen=True, slots=True)
class HistoryConfig:
    history_max_rows: int = 4_000_000
    max_digests: int = 1_000_000
    max_read_rows: int = 200_000
    history_warm_days: int = 5
    post_close_delay_us: int = 30 * 60 * 1_000_000
    pre_open_ready_hms: str = "08:45:00"
    front_warm_series: frozenset[tuple[Symbol, str]] = frozenset()
    loader: LoaderLimits = field(default_factory=LoaderLimits)


def _already(day: TradingDay, block: DayBlock) -> DataMaintDayView:
    digest = block.digest().hex()
    return DataMaintDayView(day=day, outcome="ALREADY", cached_digest=digest, rows=len(block.rows))


def _err(code: str, message: str) -> DataSourceError:
    return DataSourceError(code, message)


class HistoryService:
    """History layer + unified read path owned by the SourceRouter."""

    def __init__(self, view: RouterView, config: HistoryConfig | None = None) -> None:
        self._view = view
        self.config = config or HistoryConfig()
        self.store = HistoryStore(max_rows=self.config.history_max_rows, max_digests=self.config.max_digests)
        self.loader = HistoryLoader(self.config.loader)
        self._staging: dict[BlockKey, DayBlock] = {}
        self._prefix: dict[SeriesRef, tuple[DayBlock, int]] = {}
        self._guard: dict[tuple[SourceId, Symbol], str] = {}
        self._recent_none: dict[SeriesRef, TradingDay] = {}
        self._recent_front: dict[SeriesRef, TradingDay] = {}
        self._post_done: TradingDay | None = None
        self._pre_done: TradingDay | None = None
        self._tasks: set[asyncio.Task[object]] = set()
        self.promoted = 0
        self.stage_rejected = 0
        self.guard_failures = 0

    # ------------------------------------------------------------------ day barrier

    def on_roll(self, prev: TradingDay | None, day: TradingDay | None) -> None:
        """Synchronous part of `roll_to(D)`: no I/O, never fails.

        Front-adjusted blocks (on P's basis) are dropped first so they never take room from the promotion.
        """
        self._prefix.clear()
        self.store.clear_front()
        self._guard.clear()
        for block in list(self._staging.values()):
            if block.adjust_mode != "NONE":
                self.stage_rejected += 1
                continue
            if prev is not None and day is not None and block.day == prev and prev < day:
                try:
                    self.store.put(block)
                    self.promoted += 1
                except StoreError:
                    self.stage_rejected += 1
        self._staging.clear()

    def staged(self) -> dict[BlockKey, DayBlock]:
        return dict(self._staging)

    # ------------------------------------------------------------------ read-only inspection (never mutates)

    def staged_block(self, key: BlockKey) -> DayBlock | None:
        return self._staging.get(key)

    def prefix_entries(self) -> dict[SeriesRef, tuple[DayBlock, int]]:
        """Copy of the cached day prefixes: `(source, symbol, period) -> (block, cut_us)`."""
        return dict(self._prefix)

    def guard_state(self, source_id: SourceId, symbol: Symbol) -> str | None:
        """FRONT_RATIO anchor guard of a symbol: `VERIFIED`, `PROVISIONAL`, or None (not checked yet)."""
        return self._guard.get((source_id, symbol))

    def guard_counts(self) -> tuple[int, int]:
        """`(verified, provisional)` symbols of the anchor guard."""
        states = list(self._guard.values())
        return states.count("VERIFIED"), states.count("PROVISIONAL")

    @property
    def schedule_days(self) -> tuple[TradingDay | None, TradingDay | None]:
        """Trading days on which the post-close staging and the pre-open warm-up last ran."""
        return self._post_done, self._pre_done

    def _stale(self, gen: Generation) -> bool:
        """Barrier first, then the generation comparison (an async task may resume after midnight)."""
        self._view.ensure_day()
        return self._view.generation != gen

    def _check_gen(self, gen: Generation) -> None:
        self._view.ensure_day()
        if self._view.generation != gen:
            raise _err("E_SNAPSHOT_EXPIRED", "the trading day changed during the read")

    # ------------------------------------------------------------------ the read

    async def read(
        self,
        *,
        symbol: Symbol,
        period: str,
        adjust_mode: str,
        t_us: int,
        max_seq: int | None,
        gen: Generation,
        start_us: int | None = None,
        end_us: int | None = None,
        count: int | None = None,
        require_single_source: bool = False,
    ) -> BarBatch:
        """Serve `bars(count)` (count set) or `history([start, end))` for one of the seven periods."""
        view = self._view
        day = view.day
        if day is None:
            raise _err("E_CALENDAR", "the trading calendar does not cover today: no read anchor day")
        src = view.signal_source()
        if src is None:
            raise _err("E_NO_SOURCE", "no SIGNAL source registered")
        sid, source = src
        caps = source.caps()
        code = check_adjust_mode(caps, period, adjust_mode)
        if code is not None:
            raise _err(code, f"{sid} does not serve {period} as {adjust_mode}")
        mode = cast(AdjustMode, adjust_mode)
        if count is not None and count < 1:
            raise ValueError("count must be >= 1")
        if count is not None and count > self.config.max_read_rows:
            raise _err("E_CAPACITY", f"count {count} exceeds {self.config.max_read_rows}")

        takeover = view.aggregator.observed_takeover_us(symbol)
        cut = min(t_us, _INF if takeover is None else takeover)
        live_rows, live_gaps = view.cache.visible(symbol, period, max_seq)
        live_rows = [r for r in live_rows if r.bar_end_us > cut]
        live_gaps = [g for g in live_gaps if g[1] > cut]
        prefix_windows = [w for w in bar_windows(day, period) if w[1] <= cut]

        rows: dict[int, Bar] = {}
        gaps: set[tuple[int, int]] = set(live_gaps)
        if count is None:
            lo = start_us if start_us is not None else 0
            hi = end_us if end_us is not None else _INF
            hist_days = self._days_in(lo, hi, before=day)
            need_prefix = any(lo <= w[0] < hi for w in prefix_windows)
            if hist_days or need_prefix:
                self._admit(caps, period)
                if len(hist_days) * windows_per_day(day, period) > self.config.max_read_rows:
                    raise _err("E_CAPACITY", "history range exceeds the per-read row limit")
            if hist_days:
                for block in (await self._blocks(sid, source, symbol, period, adjust_mode, hist_days, gen)).values():
                    self._absorb(block.rows, block.gaps, rows, gaps)
            if need_prefix:
                p_rows, p_gaps = await self._prefix_rows(sid, source, symbol, period, day, cut, gen)
                self._absorb(p_rows, p_gaps, rows, gaps)
            self._absorb(live_rows, (), rows, gaps)
            ordered = [rows[k] for k in sorted(rows) if lo <= k < hi]
            out_gaps = sorted(g for g in gaps if g[0] < hi and lo < g[1])
        else:
            self._absorb(live_rows, (), rows, gaps)
            if len(rows) < count and prefix_windows:
                self._admit(caps, period)
                p_rows, p_gaps = await self._prefix_rows(sid, source, symbol, period, day, cut, gen)
                self._absorb(p_rows, p_gaps, rows, gaps)
            cursor: TradingDay | None = day
            while len(rows) < count and cursor is not None:
                need = count - len(rows)
                k = max(1, -(-need // windows_per_day(day, period)))
                back: list[TradingDay] = []
                while len(back) < k and cursor is not None:
                    cursor = view.calendar.prev_day(cursor)
                    if cursor is not None:
                        back.append(cursor)
                if not back:
                    break
                self._admit(caps, period)
                blocks = await self._blocks(sid, source, symbol, period, adjust_mode, back, gen)
                got = 0
                for block in blocks.values():
                    got += len(block.rows)
                    self._absorb(block.rows, block.gaps, rows, gaps)
                if got == 0:
                    break  # the source has no earlier history (e.g. newly listed)
            ordered = [rows[k] for k in sorted(rows)][-count:]
            first = ordered[0].bar_start_us if ordered else _INF
            out_gaps = sorted(g for g in gaps if g[1] > first)

        self._check_gen(gen)
        if adjust_mode in FRONT_MODES:
            self._recent_front[(sid, symbol, period)] = day
        else:
            self._recent_none[(sid, symbol, period)] = day
        return build_bar_batch(
            symbol,
            period,
            ordered,
            gaps=tuple(out_gaps),
            require_single_source=require_single_source,
            adjust_mode=mode,
            anchor_day=day if requires_anchor_day(mode) else None,
        )

    @staticmethod
    def _absorb(
        src_rows: Sequence[Bar],
        src_gaps: Sequence[tuple[int, int]],
        rows: dict[int, Bar],
        gaps: set[tuple[int, int]],
    ) -> None:
        for r in src_rows:
            rows[r.bar_start_us] = r
        gaps.update(src_gaps)

    @staticmethod
    def _admit(caps: DataCaps, period: str) -> None:
        if history_period_source(caps, period) is None:
            raise _err("E_UNSUPPORTED", f"{period} history is neither native nor a licensed rollup")

    def _days_in(self, lo: int, hi: int, *, before: TradingDay) -> list[TradingDay]:
        if hi <= lo:
            return []
        first = trading_day_of_us(lo) if lo > 0 else ""
        last = trading_day_of_us(hi - 1)
        return [d for d in self._view.calendar.days if first <= d <= last and d < before]

    # ------------------------------------------------------------------ history blocks

    async def _blocks(
        self,
        sid: SourceId,
        source: MarketDataSource,
        symbol: Symbol,
        period: str,
        mode: str,
        days: Sequence[TradingDay],
        gen: Generation,
    ) -> dict[TradingDay, DayBlock]:
        anchor = self._view.day if mode in FRONT_MODES else None
        out: dict[TradingDay, DayBlock] = {}
        missing: list[TradingDay] = []
        for d in days:
            cached = self.store.get((sid, symbol, period, mode, d))
            if cached is None:
                missing.append(d)
            else:
                out[d] = cached
        loaded: dict[TradingDay, DayBlock] = {}
        if missing:
            loaded = await self.loader.load_blocks(
                source,
                source_id=sid,
                symbol=symbol,
                period=period,
                adjust_mode=mode,
                days=missing,
                anchor_day=anchor,
            )
            self._check_gen(gen)
        cache_ok = True
        if mode in FRONT_MODES:
            cache_ok = await self._verify_front(sid, source, symbol, period, {**out, **loaded}, gen)
        for d, block in loaded.items():
            try:
                out[d] = self.store.put(block) if cache_ok else block
                if not cache_ok:
                    self.store.check(block)
            except StoreError as exc:
                raise _err(exc.code, str(exc)) from exc
        return dict(sorted(out.items()))

    async def _prefix_rows(
        self,
        sid: SourceId,
        source: MarketDataSource,
        symbol: Symbol,
        period: str,
        day: TradingDay,
        cut: int,
        gen: Generation,
    ) -> tuple[list[Bar], list[tuple[int, int]]]:
        """D's unadjusted windows ending at or before `cut`; anything short of the whole range is refused."""
        ref: SeriesRef = (sid, symbol, period)
        cached = self._prefix.get(ref)
        if cached is not None and cached[0].day == day and cached[1] >= cut:
            block = cached[0]
        else:
            blocks = await self.loader.load_blocks(
                source,
                source_id=sid,
                symbol=symbol,
                period=period,
                adjust_mode="NONE",
                days=[day],
                anchor_day=None,
                upto_us=cut,
            )
            self._check_gen(gen)
            block = blocks[day]
            self._prefix[ref] = (block, cut)
        return (
            [r for r in block.rows if r.bar_end_us <= cut],
            [g for g in block.gaps if g[1] <= cut],
        )

    # ------------------------------------------------------------------ manual maintenance (one chunk at a time)

    async def verify_days(
        self,
        sid: SourceId,
        source: MarketDataSource,
        symbol: Symbol,
        period: str,
        mode: str,
        days: Sequence[TradingDay],
        gen: Generation,
    ) -> list[DataMaintDayView]:
        """Re-fetch whole days from upstream and compare each digest with the cached block or the digest an evicted
        block left behind. Writes nothing: no cache, no LRU touch, no recent-read set, no anchor guard."""
        anchor = self._view.day if mode in FRONT_MODES else None
        try:
            loaded = await self.loader.load_blocks(
                source, source_id=sid, symbol=symbol, period=period, adjust_mode=mode, days=days, anchor_day=anchor
            )
        except DataSourceError as exc:
            # A failed call may also have outlived the day: the barrier comes first, then the outcome.
            self._check_gen(gen)
            return [DataMaintDayView(day=d, outcome="UNAVAILABLE", code=exc.code) for d in days]
        self._check_gen(gen)
        out: list[DataMaintDayView] = []
        for day in days:
            block = loaded.get(day)
            if block is None:
                out.append(DataMaintDayView(day=day, outcome="UNAVAILABLE", code="E_HISTORY_UNAVAILABLE"))
                continue
            upstream = block.digest()
            known = self.store.digest_of((sid, symbol, period, mode, day))
            outcome: Literal["MATCH", "CONFLICT", "UNCACHED"]
            outcome = "UNCACHED" if known is None else ("MATCH" if known == upstream else "CONFLICT")
            out.append(
                DataMaintDayView(
                    day=day,
                    outcome=outcome,
                    cached_digest=None if known is None else known.hex(),
                    upstream_digest=upstream.hex(),
                    rows=len(block.rows),
                )
            )
        return out

    async def prefetch_days(
        self,
        sid: SourceId,
        source: MarketDataSource,
        symbol: Symbol,
        period: str,
        mode: str,
        days: Sequence[TradingDay],
        gen: Generation,
    ) -> tuple[list[DataMaintDayView], str | None]:
        """Load the uncached days of one chunk under exactly the read-through rules (validation, digest conflict check
        and, for FRONT_RATIO, the anchor guard), day by day. Returns the per-day outcomes and, when the operation must
        stop (store full, wrong anchor), its error code. Never registers the series as recently read and never
        touches the LRU order of the days already cached."""
        cached: dict[TradingDay, DayBlock] = {}
        for day in days:
            block = self.store.peek((sid, symbol, period, mode, day))
            if block is not None:
                cached[day] = block
        missing = [d for d in days if d not in cached]
        loaded: dict[TradingDay, DayBlock] = {}
        if missing:
            anchor = self._view.day if mode in FRONT_MODES else None
            try:
                loaded = await self.loader.load_blocks(
                    source,
                    source_id=sid,
                    symbol=symbol,
                    period=period,
                    adjust_mode=mode,
                    days=missing,
                    anchor_day=anchor,
                )
            except DataSourceError as exc:
                self._check_gen(gen)
                return [
                    _already(d, cached[d])
                    if d in cached
                    else DataMaintDayView(day=d, outcome="UNAVAILABLE", code=exc.code)
                    for d in days
                ], None
            self._check_gen(gen)
        cache_ok = True
        if mode in FRONT_MODES:
            try:
                cache_ok = await self._verify_front(sid, source, symbol, period, {**cached, **loaded}, gen)
            except DataSourceError as exc:
                if exc.code == "E_SNAPSHOT_EXPIRED":
                    raise
                return [], exc.code
        out: list[DataMaintDayView] = []
        for day in days:
            if day in cached:
                out.append(_already(day, cached[day]))
                continue
            block = loaded.get(day)
            if block is None:
                out.append(DataMaintDayView(day=day, outcome="UNAVAILABLE", code="E_HISTORY_UNAVAILABLE"))
                continue
            upstream = block.digest()
            known = self.store.digest_of(block.key)
            if known is not None and known != upstream:
                out.append(
                    DataMaintDayView(
                        day=day,
                        outcome="CONFLICT",
                        cached_digest=known.hex(),
                        upstream_digest=upstream.hex(),
                        rows=len(block.rows),
                    )
                )
                continue
            if not cache_ok:
                out.append(
                    DataMaintDayView(
                        day=day, outcome="NOT_CACHED_GUARD", upstream_digest=upstream.hex(), rows=len(block.rows)
                    )
                )
                continue
            try:
                self.store.put(block)
            except StoreError as exc:
                return out, exc.code
            out.append(
                DataMaintDayView(day=day, outcome="LOADED", upstream_digest=upstream.hex(), rows=len(block.rows))
            )
        return out, None

    # ------------------------------------------------------------------ FRONT_RATIO anchor guard

    def _fail_front(self, sid: SourceId, symbol: Symbol) -> None:
        self.guard_failures += 1
        self.store.clear_front_symbol(sid, symbol)
        self._guard.pop((sid, symbol), None)

    @staticmethod
    def _close_of(prev: TradingDay | None, blocks: Sequence[DayBlock]) -> int | None:
        """Close of trading day P from front-adjusted blocks: the daily bar, else P's session-closing bar."""
        if prev is None:
            return None
        close_us = at_us(prev, "15:00:00")
        candidates = [b for b in blocks if b.day == prev and b.rows]
        for block in sorted(candidates, key=lambda b: b.period != "1d"):
            last = block.rows[-1]
            if last.bar_end_us == close_us:
                return last.close_e4
        return None

    async def _verify_front(
        self,
        sid: SourceId,
        source: MarketDataSource,
        symbol: Symbol,
        period: str,
        blocks: dict[TradingDay, DayBlock],
        gen: Generation,
    ) -> bool:
        """Check-only guard against a wrong anchor; never computes any factor.

        True: verified, the blocks may be cached. False: unverifiable for now, serve uncached.
        Raises `E_HISTORY_UNAVAILABLE` (after clearing the symbol's FRONT* blocks) on a mismatch.
        """
        state = self._guard.get((sid, symbol))
        if state == "VERIFIED":
            return True
        view = self._view
        day = view.day
        prev = view.calendar.prev_day(day) if day is not None else None
        prev_close = view.prev_close(symbol)
        if prev_close is not None:
            pool = list(blocks.values()) + self.store.front_blocks(sid, symbol)
            close_p = self._close_of(prev, pool)
            if close_p is None and prev is not None:
                # P's close on D's basis: the daily bar when served, else P's session-closing bar of this period.
                check_period = "1d" if history_period_source(source.caps(), "1d") is not None else period
                loaded_p = await self.loader.load_blocks(
                    source,
                    source_id=sid,
                    symbol=symbol,
                    period=check_period,
                    adjust_mode="FRONT_RATIO",
                    days=[prev],
                    anchor_day=day,
                )
                self._check_gen(gen)
                close_p = self._close_of(prev, list(loaded_p.values()))
            if close_p is None:
                # Unverifiable although a quote exists: nothing unverified may stay cached.
                self.store.clear_front_symbol(sid, symbol)
                self._guard.pop((sid, symbol), None)
                return False
            if close_p != prev_close:
                self._fail_front(sid, symbol)
                raise _err(
                    "E_HISTORY_UNAVAILABLE",
                    f"{symbol} FRONT_RATIO close of {prev} is {close_p} but prev_close is {prev_close}: wrong anchor",
                )
            self._guard[(sid, symbol)] = "VERIFIED"
            return True
        if state == "PROVISIONAL":
            return True
        if day is None:
            return False
        try:
            factors = await source.dividend_factors(symbols=[symbol], start_day=day, end_day=day)
        except DataSourceError:
            return False
        self._check_gen(gen)
        if any(f.symbol == symbol and f.ex_date == day for f in factors):
            return False  # an ex-date today: wait for the first quote before caching anything
        self._guard[(sid, symbol)] = "PROVISIONAL"
        return True

    def on_prev_close(self, symbol: Symbol, prev_close: int) -> None:
        """First quote of the day: re-check every cached FRONT* block of the symbol against its prev_close."""
        src = self._view.signal_source()
        if src is None:
            return
        sid = src[0]
        if self._guard.get((sid, symbol)) == "VERIFIED" or not self.store.has_front(sid, symbol):
            return
        day = self._view.day
        prev = self._view.calendar.prev_day(day) if day is not None else None
        close_p = self._close_of(prev, self.store.front_blocks(sid, symbol))
        if close_p is None:
            # Cannot be checked against the quote right now: drop the provisional blocks; the next read reloads and
            # verifies them against this prev_close before anything is cached again.
            self.store.clear_front_symbol(sid, symbol)
            self._guard.pop((sid, symbol), None)
        elif close_p != prev_close:
            self._fail_front(sid, symbol)
        else:
            self._guard[(sid, symbol)] = "VERIFIED"

    # ------------------------------------------------------------------ post-close staging / pre-open warm-up

    def maybe_schedule(self, now_us: int) -> None:
        """Start the post-close staging and pre-open warm-up tasks once per trading day when they are due."""
        day = self._view.day
        if day is None or trading_day_of_us(now_us) != day:
            return
        gen = self._view.generation
        if self._post_done != day and now_us >= at_us(day, "15:00:00") + self.config.post_close_delay_us:
            self._post_done = day
            self._spawn(self.post_close_stage(gen))
        if self._pre_done != day and at_us(day, self.config.pre_open_ready_hms) <= now_us < at_us(day, "15:00:00"):
            self._pre_done = day
            self._spawn(self.pre_open_warm(gen))

    def _spawn(self, coro: Coroutine[Any, Any, object]) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _recent(self, table: dict[SeriesRef, TradingDay]) -> list[SeriesRef]:
        day = self._view.day
        if day is None:
            return []
        days = [d for d in self._view.calendar.days if d <= day][-self.config.history_warm_days :]
        floor = days[0] if days else day
        return [ref for ref, last in table.items() if last >= floor]

    async def post_close_stage(self, gen: Generation) -> int:
        """Stage D's finalised unadjusted blocks for recently read series; invisible until the day barrier."""
        day = self._view.day
        src = self._view.signal_source()
        if day is None or src is None or self._stale(gen):
            return 0
        sid, source = src
        caps = source.caps()
        staged = 0
        for ref_sid, symbol, period in self._recent(self._recent_none):
            if ref_sid != sid or history_period_source(caps, period) is None:
                continue
            try:
                blocks = await self.loader.load_blocks(
                    source,
                    source_id=sid,
                    symbol=symbol,
                    period=period,
                    adjust_mode="NONE",
                    days=[day],
                    anchor_day=None,
                )
            except DataSourceError:
                continue
            if self._stale(gen):
                return staged
            for block in blocks.values():
                self._staging[block.key] = block
                staged += 1
        return staged

    async def pre_open_warm(self, gen: Generation) -> int:
        """Fetch FRONT_RATIO history on D's basis for the active warm set only (guarded, never blind-wide)."""
        day = self._view.day
        src = self._view.signal_source()
        if day is None or src is None or self._stale(gen):
            return 0
        sid, source = src
        caps = source.caps()
        warmed = 0
        # (2) P's unadjusted blocks whose post-close staging did not make it.
        prev = self._view.calendar.prev_day(day)
        for ref_sid, symbol, period in self._recent(self._recent_none):
            if ref_sid != sid or prev is None or history_period_source(caps, period) is None:
                continue
            try:
                await self._blocks(sid, source, symbol, period, "NONE", [prev], gen)
                warmed += 1
            except DataSourceError:
                if self._stale(gen):
                    return warmed
        # (1) FRONT_RATIO on D's basis for the active warm set only (guarded).
        if "FRONT_RATIO" not in caps.supported_adjust_modes:
            return warmed
        days = [d for d in self._view.calendar.days if d < day][-self.config.history_warm_days :]
        series = {(symbol, period) for ref_sid, symbol, period in self._recent(self._recent_front) if ref_sid == sid}
        series |= set(self.config.front_warm_series)
        for symbol, period in sorted(series):
            try:
                await self._blocks(sid, source, symbol, period, "FRONT_RATIO", days, gen)
                warmed += 1
            except DataSourceError:
                if self._stale(gen):
                    return warmed
        return warmed
