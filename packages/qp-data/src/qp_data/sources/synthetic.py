"""Pure deterministic synthetic market and SIGNAL-only data source adapter (doc/05 §4).

Generates tick-aligned, limit-clamped CN_A minute bars and four strictly positive-volume intraday reveal
trades per minute from a seeded local integer PRNG (stdlib + qp_contracts only, no `random` module).
"""

from __future__ import annotations

import asyncio
import bisect
import hashlib
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from qp_contracts.enums import AdjustMode, BarPeriod
from qp_contracts.ids import SourceId, Symbol, TradingDay, is_valid
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.market import (
    Bar,
    BarBatch,
    DividendFactor,
    HistoryRequest,
    Quote,
    TradingCalendar,
)
from qp_contracts.money import notional_e4
from qp_contracts.rules import (
    bar_windows,
    check_adjust_mode,
    cn_a_sessions,
    is_bar_period,
    trading_day_of_us,
)
from qp_data.sources.base import (
    DataSourceError,
    ExternalSignalSourceMixin,
    SourceRole,
    ensure_signal_only_roles,
)
from qp_data.store.memory import build_bar_batch

_LOG = logging.getLogger("qp.data.synthetic")

_MASK64: int = (1 << 64) - 1
_REVEAL_OFFSETS_US: tuple[int, int, int, int] = (0, 15_000_000, 30_000_000, 59_000_000)
_SYNTHETIC_NATIVE: frozenset[BarPeriod] = frozenset({"1m", "5m", "15m", "30m", "60m", "1d"})
_SYNTHETIC_ROLLUPS: frozenset[tuple[BarPeriod, BarPeriod]] = frozenset({("120m", "60m")})


def _default_now_us() -> int:
    return time.time_ns() // 1000


class _Xorshift64:
    """Deterministic local 64-bit integer PRNG seeded from SHA-256 bytes."""

    __slots__ = ("_state",)

    def __init__(self, seed_bytes: bytes) -> None:
        state = int.from_bytes(seed_bytes[:8], "big")
        self._state = state if state != 0 else 0x9E3779B97F4A7C15

    def next_u64(self) -> int:
        x = self._state
        x ^= (x << 13) & _MASK64
        x ^= x >> 7
        x ^= (x << 17) & _MASK64
        self._state = x & _MASK64
        return self._state

    def rand_range(self, lo: int, hi: int) -> int:
        span = hi - lo + 1
        return lo + (self.next_u64() % span)


@dataclass(frozen=True, slots=True)
class SyntheticInstrument:
    """Static price grid and limits of one synthetic instrument."""

    symbol: Symbol
    ref_px_e4: int
    tick_e4: int
    up_limit_e4: int
    down_limit_e4: int

    def __post_init__(self) -> None:
        if not is_valid("symbol", self.symbol):
            raise ValueError(f"invalid symbol: {self.symbol!r}")
        if self.tick_e4 < 1:
            raise ValueError(f"tick_e4 must be >= 1, got {self.tick_e4}")
        if self.ref_px_e4 < 1:
            raise ValueError(f"ref_px_e4 must be >= 1, got {self.ref_px_e4}")
        if self.down_limit_e4 < 1 or self.up_limit_e4 < self.down_limit_e4:
            raise ValueError(f"invalid price limits [{self.down_limit_e4}, {self.up_limit_e4}]")


@dataclass(frozen=True, slots=True)
class Bar1m:
    """One deterministic 1-minute synthetic bar."""

    symbol: Symbol
    day: TradingDay
    bar_start_us: int
    bar_end_us: int
    open_e4: int
    high_e4: int
    low_e4: int
    close_e4: int
    volume: int
    amount_e4: int


@dataclass(frozen=True, slots=True)
class Reveal:
    """One intraday trade reveal with cumulative day volume and amount."""

    exch_us: int
    last_e4: int
    cum_volume: int
    cum_amount_e4: int


@dataclass(frozen=True, slots=True)
class _DayPath:
    prev_close_e4: int
    bars: tuple[Bar1m, ...]
    reveals: tuple[Reveal, ...]
    reveal_ts: tuple[int, ...]


def _price_band(inst: SyntheticInstrument, max_dev_bp: int) -> tuple[int, int, int]:
    """Return tick-aligned `(lo_e4, hi_e4, ref_aligned_e4)` inside both limits and deviation band."""
    tick = inst.tick_e4
    lim_lo = ((inst.down_limit_e4 + tick - 1) // tick) * tick
    lim_hi = (inst.up_limit_e4 // tick) * tick
    if lim_lo > lim_hi:
        raise ValueError(
            f"{inst.symbol}: no tick-aligned price in [{inst.down_limit_e4}, {inst.up_limit_e4}] for tick={tick}"
        )
    ref_rounded = max(tick, ((inst.ref_px_e4 + tick // 2) // tick) * tick)
    ref_aligned = min(lim_hi, max(lim_lo, ref_rounded))

    dev_lo_raw = max(1, (inst.ref_px_e4 * (10_000 - max_dev_bp) + 9_999) // 10_000)
    dev_hi_raw = (inst.ref_px_e4 * (10_000 + max_dev_bp)) // 10_000
    lo_raw = max(inst.down_limit_e4, dev_lo_raw)
    hi_raw = min(inst.up_limit_e4, dev_hi_raw)
    lo_aligned = ((lo_raw + tick - 1) // tick) * tick
    hi_aligned = (hi_raw // tick) * tick
    if lo_aligned > hi_aligned:
        return ref_aligned, ref_aligned, ref_aligned
    ref_in_band = min(hi_aligned, max(lo_aligned, ref_aligned))
    return lo_aligned, hi_aligned, ref_in_band


class SyntheticMarket:
    """Pure deterministic price path shared by synthetic quotes, history and sim matching."""

    def __init__(
        self,
        seed: int,
        instruments: Sequence[SyntheticInstrument],
        *,
        max_dev_bp: int = 500,
        calendar: TradingCalendar,
        max_cache_days: int = 512,
    ) -> None:
        if not 1 <= max_dev_bp <= 10_000:
            raise ValueError(f"max_dev_bp must be in [1, 10000], got {max_dev_bp}")
        if max_cache_days < 1:
            raise ValueError(f"max_cache_days must be >= 1, got {max_cache_days}")
        by_sym: dict[Symbol, SyntheticInstrument] = {}
        bands: dict[Symbol, tuple[int, int, int]] = {}
        for inst in instruments:
            if inst.symbol in by_sym:
                raise ValueError(f"duplicate synthetic instrument: {inst.symbol!r}")
            by_sym[inst.symbol] = inst
            bands[inst.symbol] = _price_band(inst, max_dev_bp)
        self._seed = seed
        self._max_dev_bp = max_dev_bp
        self._calendar = calendar
        self._instruments = by_sym
        self._bands = bands
        self._day_index: dict[TradingDay, int] = {d: i for i, d in enumerate(calendar.days)}
        self._max_cache_days = max_cache_days
        self._cache: OrderedDict[tuple[Symbol, TradingDay], _DayPath] = OrderedDict()

    @property
    def seed(self) -> int:
        return self._seed

    @property
    def calendar(self) -> TradingCalendar:
        return self._calendar

    def has_symbol(self, symbol: Symbol) -> bool:
        return symbol in self._instruments

    def instrument(self, symbol: Symbol) -> SyntheticInstrument:
        try:
            return self._instruments[symbol]
        except KeyError:
            raise KeyError(f"unknown synthetic symbol: {symbol!r}") from None

    def _get_cached(self, symbol: Symbol, day: TradingDay) -> _DayPath | None:
        key = (symbol, day)
        dp = self._cache.get(key)
        if dp is not None:
            self._cache.move_to_end(key)
        return dp

    def _put_cached(self, symbol: Symbol, day: TradingDay, dp: _DayPath) -> _DayPath:
        key = (symbol, day)
        self._cache[key] = dp
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_cache_days:
            self._cache.popitem(last=False)
        return dp

    def _build_day(self, symbol: Symbol, day: TradingDay, prev_close_e4: int) -> _DayPath:
        inst = self._instruments[symbol]
        lo_e4, hi_e4, _ref_e4 = self._bands[symbol]
        tick = inst.tick_e4
        digest = hashlib.sha256(f"{self._seed}|{symbol}|{day}".encode()).digest()
        rng = _Xorshift64(digest)

        sessions = cn_a_sessions(day)
        minute_wins = bar_windows(day, "1m", sessions=sessions)

        bars: list[Bar1m] = []
        reveals: list[Reveal] = []
        reveal_ts: list[int] = []
        cur_open = min(hi_e4, max(lo_e4, prev_close_e4))
        cum_vol = 0
        cum_amt = 0

        for start_us, end_us in minute_wins:
            open_px = cur_open
            close_step = rng.rand_range(-3, 3)
            high_step = rng.rand_range(0, 3)
            low_step = rng.rand_range(0, 3)
            high_first = (rng.next_u64() & 1) == 0

            close_px = min(hi_e4, max(lo_e4, open_px + close_step * tick))
            high_px = min(hi_e4, max(lo_e4, max(open_px, close_px) + high_step * tick))
            low_px = min(hi_e4, max(lo_e4, min(open_px, close_px) - low_step * tick))

            prices = (
                open_px,
                high_px if high_first else low_px,
                low_px if high_first else high_px,
                close_px,
            )
            bar_vol = 0
            bar_amt = 0
            for offset_us, px in zip(_REVEAL_OFFSETS_US, prices, strict=True):
                # Strictly positive multiple of 100 (>= 300 shares per reveal -> >= 1200 shares/min) so every
                # reveal triggers BarAggregator trade activity and 10% participation holds at least one lot.
                vol = rng.rand_range(3, 25) * 100
                amt = notional_e4(px, vol)
                cum_vol += vol
                cum_amt += amt
                bar_vol += vol
                bar_amt += amt
                ts = start_us + offset_us
                reveals.append(Reveal(exch_us=ts, last_e4=px, cum_volume=cum_vol, cum_amount_e4=cum_amt))
                reveal_ts.append(ts)

            bars.append(
                Bar1m(
                    symbol=symbol,
                    day=day,
                    bar_start_us=start_us,
                    bar_end_us=end_us,
                    open_e4=open_px,
                    high_e4=high_px,
                    low_e4=low_px,
                    close_e4=close_px,
                    volume=bar_vol,
                    amount_e4=bar_amt,
                )
            )
            cur_open = close_px

        return _DayPath(
            prev_close_e4=prev_close_e4,
            bars=tuple(bars),
            reveals=tuple(reveals),
            reveal_ts=tuple(reveal_ts),
        )

    def _day_data(self, symbol: Symbol, day: TradingDay) -> _DayPath:
        if symbol not in self._instruments:
            raise KeyError(f"unknown synthetic symbol: {symbol!r}")
        cached = self._get_cached(symbol, day)
        if cached is not None:
            return cached
        idx = self._day_index.get(day)
        if idx is None:
            raise ValueError(f"{day!r} is not a trading day in calendar")

        # Walk back to the nearest cached predecessor, then compute forward iteratively (bounded stack depth).
        start_idx = idx
        prev_close = self._bands[symbol][2]
        while start_idx > 0:
            pred_day = self._calendar.days[start_idx - 1]
            pred = self._get_cached(symbol, pred_day)
            if pred is not None:
                prev_close = pred.bars[-1].close_e4
                break
            start_idx -= 1

        dp: _DayPath | None = None
        for i in range(start_idx, idx + 1):
            d = self._calendar.days[i]
            dp = self._put_cached(symbol, d, self._build_day(symbol, d, prev_close))
            prev_close = dp.bars[-1].close_e4
        assert dp is not None  # noqa: S101 - loop always runs at least once for i == idx
        return dp

    def prev_close_e4(self, symbol: Symbol, day: TradingDay) -> int:
        """Previous trading day's close (or tick-aligned `ref_px_e4` on the first calendar day)."""
        return self._day_data(symbol, day).prev_close_e4

    def minute_bars(self, symbol: Symbol, day: TradingDay) -> tuple[Bar1m, ...]:
        """All 240 session 1-minute bars of `symbol` on trading day `day`."""
        return self._day_data(symbol, day).bars

    def state_at(self, symbol: Symbol, t_us: int) -> Reveal | None:
        """Latest reveal at or before `t_us` on that trading day; None before first open or off-calendar."""
        if symbol not in self._instruments:
            raise KeyError(f"unknown synthetic symbol: {symbol!r}")
        day = trading_day_of_us(t_us)
        if day not in self._day_index:
            return None
        dp = self._day_data(symbol, day)
        pos = bisect.bisect_right(dp.reveal_ts, t_us) - 1
        return None if pos < 0 else dp.reveals[pos]

    def reveals_between(self, symbol: Symbol, after_us: int, upto_us: int) -> tuple[Reveal, ...]:
        """Every reveal of `symbol` with `after_us < exch_us <= upto_us`, in chronological order."""
        if symbol not in self._instruments:
            raise KeyError(f"unknown synthetic symbol: {symbol!r}")
        if upto_us <= after_us or not self._calendar.days:
            return ()
        first_day = trading_day_of_us(after_us)
        last_day = trading_day_of_us(upto_us)
        days = self._calendar.days
        lo_day = bisect.bisect_left(days, first_day)
        hi_day = bisect.bisect_right(days, last_day)
        out: list[Reveal] = []
        for i in range(lo_day, hi_day):
            dp = self._day_data(symbol, days[i])
            lo = bisect.bisect_right(dp.reveal_ts, after_us)
            hi = bisect.bisect_right(dp.reveal_ts, upto_us)
            if lo < hi:
                out.extend(dp.reveals[lo:hi])
        return tuple(out)

    def bar(
        self,
        symbol: Symbol,
        period: BarPeriod,
        start_us: int,
        end_us: int,
        *,
        source: SourceId = "sim_signal",
        src_gen: int = 1,
        final: bool = True,
    ) -> Bar:
        """Roll up the 1-minute bars of `symbol` over one `bar_windows(day, period)` window."""
        if not is_bar_period(period):
            raise ValueError(f"unsupported bar period: {period!r}")
        day = trading_day_of_us(start_us)
        wins = bar_windows(day, period)
        if (start_us, end_us) not in wins:
            raise ValueError(f"({start_us}, {end_us}) is not a valid {period} window on {day}")
        dp = self._day_data(symbol, day)
        kids = [b for b in dp.bars if start_us <= b.bar_start_us and b.bar_end_us <= end_us]
        if not kids:
            raise ValueError(f"no minute bars found for {symbol} {period} ({start_us}, {end_us})")
        return Bar(
            symbol=symbol,
            period=period,
            bar_start_us=start_us,
            bar_end_us=end_us,
            open_e4=kids[0].open_e4,
            high_e4=max(b.high_e4 for b in kids),
            low_e4=min(b.low_e4 for b in kids),
            close_e4=kids[-1].close_e4,
            volume=sum(b.volume for b in kids),
            amount_e4=sum(b.amount_e4 for b in kids),
            source=source,
            src_gen=src_gen,
            derivation="NATIVE",
            final=final,
            complete=True,
        )


@dataclass(frozen=True, slots=True)
class SyntheticSourceConfig:
    """Configuration for the SIGNAL-only synthetic market data source."""

    source_id: SourceId = "sim_signal"
    roles: frozenset[SourceRole] = field(default_factory=lambda: frozenset({"SIGNAL"}))
    max_symbols_per_call: int = 500
    quote_interval_ms: int = 1000
    native_bar_periods: frozenset[BarPeriod] = _SYNTHETIC_NATIVE
    rollup_pairs: frozenset[tuple[BarPeriod, BarPeriod]] = _SYNTHETIC_ROLLUPS
    supported_adjust_modes: frozenset[AdjustMode] = frozenset({"NONE"})

    def __post_init__(self) -> None:
        if not is_valid("source_id", self.source_id):
            raise ValueError(f"invalid source_id: {self.source_id!r}")
        ensure_signal_only_roles(self.source_id, self.roles)
        if self.max_symbols_per_call < 1:
            raise ValueError("max_symbols_per_call must be >= 1")
        if self.quote_interval_ms < 1:
            raise ValueError("quote_interval_ms must be >= 1")
        if not self.native_bar_periods <= _SYNTHETIC_NATIVE:
            raise ValueError(f"SyntheticSource serves natively only {sorted(_SYNTHETIC_NATIVE)}")
        if self.supported_adjust_modes != frozenset({"NONE"}):
            raise ValueError("SyntheticSource supports only adjust_mode 'NONE'")


class _SyntheticSubscription:
    def __init__(
        self,
        owner: SyntheticSource,
        symbols: tuple[Symbol, ...],
        on_quote: Callable[[Quote], Awaitable[None]],
    ) -> None:
        self._owner = owner
        self.symbols = symbols
        self.on_quote = on_quote
        self.last_us: int | None = None
        self.closed = False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._owner._on_sub_closed(self)


class SyntheticSource(ExternalSignalSourceMixin):
    """External SIGNAL-only synthetic MarketDataSource backed by a deterministic SyntheticMarket."""

    def __init__(
        self,
        config: SyntheticSourceConfig,
        *,
        market: SyntheticMarket,
        now_us_fn: Callable[[], int] | None = None,
    ) -> None:
        ensure_signal_only_roles(config.source_id, config.roles)
        self._config = config
        self._source_id: SourceId = config.source_id
        self._market = market
        self._now_us = now_us_fn or _default_now_us
        self._src_gen: int = 1
        self._subs: list[_SyntheticSubscription] = []
        self._task: asyncio.Task[None] | None = None
        self._retired_tasks: set[asyncio.Task[None]] = set()
        self._emit_lock = asyncio.Lock()
        self._closed: bool = False

    @property
    def market(self) -> SyntheticMarket:
        return self._market

    @property
    def src_gen(self) -> int:
        return self._src_gen

    def caps(self) -> DataCaps:
        base = self._make_signal_caps(
            max_symbols_per_call=self._config.max_symbols_per_call,
            has_native_seq=False,
            supports_tick_history=False,
        )
        fields: dict[str, Any] = {name: getattr(base, name) for name in DataCaps.__struct_fields__}
        fields.update(
            native_bar_periods=self._config.native_bar_periods,
            rollup_pairs=self._config.rollup_pairs,
            supported_adjust_modes=self._config.supported_adjust_modes,
        )
        return DataCaps(**fields)

    def _check_open(self) -> None:
        if self._closed:
            raise DataSourceError("E_CLOSED", f"source {self._source_id!r} is closed")

    def _active_subs(self) -> tuple[_SyntheticSubscription, ...]:
        return tuple(s for s in self._subs if not s.closed)

    async def history(self, req: HistoryRequest) -> BarBatch:
        """Return finalised unadjusted bars overlapping `[start_us, end_us)` up to `now`."""
        self._check_open()
        if len(req.symbols) != 1:
            raise DataSourceError("E_BAD_REQUEST", "history() serves one symbol per request")
        symbol = req.symbols[0]
        code = check_adjust_mode(self.caps(), req.period, req.adjust_mode)
        if code is not None:
            raise DataSourceError(code, f"{req.period} history as {req.adjust_mode} is not served")
        if req.period == "tick":
            raise DataSourceError("E_UNSUPPORTED", "SyntheticSource does not serve tick history")
        if req.period not in self._config.native_bar_periods:
            raise DataSourceError("E_UNSUPPORTED", f"SyntheticSource has no native {req.period} bars")
        if req.end_us <= req.start_us:
            raise DataSourceError("E_BAD_REQUEST", "history end_us must be > start_us")
        if not self._market.has_symbol(symbol):
            raise DataSourceError("E_BAD_REQUEST", f"unknown synthetic symbol: {symbol!r}")

        now = self._now_us()
        today = trading_day_of_us(now)
        first_day = trading_day_of_us(req.start_us)
        last_day = min(today, trading_day_of_us(req.end_us - 1))
        days = self._market.calendar.days
        bars: list[Bar] = []
        if first_day <= last_day and days:
            lo = bisect.bisect_left(days, first_day)
            hi = bisect.bisect_right(days, last_day)
            period = req.period
            assert is_bar_period(period)  # noqa: S101 - checked against native_bar_periods above
            for i in range(lo, hi):
                day = days[i]
                for w_start, w_end in bar_windows(day, period):
                    if not req.start_us <= w_start < req.end_us:
                        continue
                    if day == today and w_end > now:
                        continue
                    bars.append(
                        self._market.bar(
                            symbol,
                            period,
                            w_start,
                            w_end,
                            source=self._source_id,
                            src_gen=self._src_gen,
                            final=day < today or w_end <= now,
                        )
                    )
        return build_bar_batch(symbol, req.period, bars, adjust_mode=req.adjust_mode)

    async def dividend_factors(
        self,
        *,
        symbols: Sequence[Symbol],
        start_day: TradingDay,
        end_day: TradingDay,
    ) -> tuple[DividendFactor, ...]:
        self._check_open()
        return ()

    def _quote_for_reveal(self, symbol: Symbol, reveal: Reveal, *, recv_us: int) -> Quote:
        day = trading_day_of_us(reveal.exch_us)
        return Quote(
            symbol=symbol,
            exch_ts_ms=reveal.exch_us // 1000,
            recv_us=recv_us,
            last_e4=reveal.last_e4,
            prev_close_e4=self._market.prev_close_e4(symbol, day),
            volume=reveal.cum_volume,
            amount_e4=reveal.cum_amount_e4,
            source=self._source_id,
            src_gen=self._src_gen,
            stale=False,
        )

    async def emit_once(self) -> int:
        """Emit every reveal crossed since each subscription's last tick; returns emitted quote count."""
        async with self._emit_lock:
            now = self._now_us()
            emitted = 0
            for sub in self._active_subs():
                if sub.last_us is None:
                    # Initial attach: emit latest revealed state (None before open) so intraday starts turn OK at once.
                    sub.last_us = now
                    for sym in sub.symbols:
                        if sub.closed:
                            break
                        snap = self._market.state_at(sym, now)
                        if snap is not None:
                            await sub.on_quote(self._quote_for_reveal(sym, snap, recv_us=now))
                            emitted += 1
                    continue
                if now <= sub.last_us:
                    continue
                pending: list[tuple[int, Symbol, Reveal]] = []
                for sym in sub.symbols:
                    for rev in self._market.reveals_between(sym, sub.last_us, now):
                        pending.append((rev.exch_us, sym, rev))
                pending.sort(key=lambda item: (item[0], item[1]))
                sub.last_us = now
                for _ts, sym, rev in pending:
                    if sub.closed:
                        break
                    await sub.on_quote(self._quote_for_reveal(sym, rev, recv_us=now))
                    emitted += 1
            return emitted

    def _ensure_task(self) -> None:
        if self._task is None or self._task.done():
            task = asyncio.get_running_loop().create_task(self._run_loop(), name=f"qp-data-{self._source_id}")
            self._task = task
            task.add_done_callback(self._retired_tasks.discard)

    def _on_sub_closed(self, sub: _SyntheticSubscription) -> None:
        if sub in self._subs:
            self._subs.remove(sub)
        if not self._active_subs() and self._task is not None and not self._task.done():
            task = self._task
            self._task = None
            self._retired_tasks.add(task)
            task.cancel()

    def _running(self) -> bool:
        return not self._closed and bool(self._active_subs())

    async def _run_loop(self) -> None:
        interval_s = self._config.quote_interval_ms / 1000.0
        try:
            while self._running():
                try:
                    await self.emit_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _LOG.exception("synthetic quote loop tick failed for %s", self._source_id)
                if not self._running():
                    break
                await asyncio.sleep(interval_s)
        except asyncio.CancelledError:
            raise
        finally:
            if self._task is asyncio.current_task():
                self._task = None

    async def subscribe_quotes(
        self,
        symbols: Sequence[Symbol],
        on_quote: Callable[[Quote], Awaitable[None]],
    ) -> _SyntheticSubscription:
        self._check_open()
        unique = tuple(dict.fromkeys(symbols))
        if not unique or len(unique) > self._config.max_symbols_per_call:
            raise DataSourceError(
                "E_BAD_REQUEST",
                f"symbols count {len(unique)} outside [1, {self._config.max_symbols_per_call}]",
            )
        unknown = [s for s in unique if not self._market.has_symbol(s)]
        if unknown:
            raise DataSourceError("E_BAD_REQUEST", f"unknown synthetic symbol(s): {unknown!r}")
        sub = _SyntheticSubscription(self, unique, on_quote)
        self._subs.append(sub)
        self._ensure_task()
        return sub

    async def close(self) -> None:
        self._closed = True
        for sub in tuple(self._subs):
            sub.closed = True
        self._subs.clear()
        tasks: list[asyncio.Task[None]] = list(self._retired_tasks)
        if self._task is not None:
            tasks.append(self._task)
            self._task = None
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._retired_tasks.clear()
