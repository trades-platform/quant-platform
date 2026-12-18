"""The single upstream history loader and the admission checks every history block passes (§6.1, §6.2).

Every upstream `history` call of the service (post-close staging, pre-open warm-up, read-through) goes through
`HistoryLoader`: identical requests share one call, concurrency is bounded (heavy-gate sources are additionally
throttled by their `HeavyGateGuard`), only the bound SIGNAL source is ever asked, the requested `adjust_mode` is
passed through unchanged and echoed back, and a block is admitted only whole:

1. source / symbol / period / adjust_mode equal the request;
2. equal column lengths, rows strictly increasing, OHLC prices positive (`E_ADJUST_RANGE` for adjusted modes);
3. every row is a `bar_windows(day, period)` window;
4. every row carries a boolean `final == 1` (missing column / not finalised -> rejected);
5. a failed or partial answer is a failed load, never an empty block;
6. windows of the responsibility range missing from the data are recorded as gaps; others are left alone.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import cast

from qp_contracts.enums import AdjustMode
from qp_contracts.ids import SourceId, Symbol, TradingDay
from qp_contracts.model.market import Bar, BarBatch, HistoryRequest
from qp_contracts.ports.data_source import MarketDataSource
from qp_contracts.rules import (
    TRIGGER_PERIOD_MINUTES,
    at_us,
    bar_windows,
    history_period_source,
    rollup_bar,
    rollup_child,
    trading_day_of_us,
)
from qp_data.sources.base import DataSourceError
from qp_data.store.memory import DayBlock

_DAY_US = 86_400_000_000
# Upstream codes that keep their meaning; everything else is "the upstream history could not be fetched".
_PASSTHROUGH_CODES = frozenset(
    {"E_BAD_DATA", "E_ADJUST_RANGE", "E_ADJUST_UNSUPPORTED", "E_UNSUPPORTED", "E_HISTORY_UNAVAILABLE"}
)
_REQUIRED_COLUMNS = (
    "bar_start_us",
    "bar_end_us",
    "open_e4",
    "high_e4",
    "low_e4",
    "close_e4",
    "volume",
    "amount_e4",
    "final",
)
LoadKey = tuple[SourceId, Symbol, str, str, int, int]


@dataclass(frozen=True, slots=True)
class LoaderLimits:
    concurrency: int = 4
    max_minute_days: int = 31
    max_daily_days: int = 3660


def _days_span_limit(period: str, limits: LoaderLimits) -> int:
    return limits.max_daily_days if period == "1d" else limits.max_minute_days


def _chunks(days: Sequence[TradingDay], period: str, limits: LoaderLimits) -> list[list[TradingDay]]:
    """Contiguous runs of requested days whose calendar span stays inside the upstream range limits."""
    span = _days_span_limit(period, limits) * _DAY_US
    out: list[list[TradingDay]] = []
    for day in sorted(days):
        if out and at_us(day, "00:00:00") - at_us(out[-1][0], "00:00:00") < span:
            out[-1].append(day)
        else:
            out.append([day])
    return out


def _bad(mode: str, message: str, *, price: bool = False) -> DataSourceError:
    return DataSourceError("E_ADJUST_RANGE" if price and mode != "NONE" else "E_BAD_DATA", message)


def validate_rows(
    batch: BarBatch,
    *,
    source_id: SourceId,
    symbol: Symbol,
    period: str,
    adjust_mode: str,
) -> list[Bar]:
    """Rules 1-3 and the structure of rule 4 for a whole upstream answer; returns the rows as Bars."""
    if batch.symbol != symbol or batch.period != period:
        raise DataSourceError("E_BAD_DATA", f"answer for {batch.symbol}/{batch.period}, asked {symbol}/{period}")
    if batch.adjust_mode != adjust_mode:
        raise DataSourceError("E_BAD_DATA", f"answer adjust_mode {batch.adjust_mode}, asked {adjust_mode}")
    cols = batch.columns
    missing = [c for c in _REQUIRED_COLUMNS if c not in cols]
    if missing:
        raise DataSourceError("E_BAD_DATA", f"history answer lacks columns {missing}")
    n = len(cols["bar_start_us"])
    if any(len(v) != n for v in cols.values()) or len(batch.sources) != n or len(batch.derivations) != n:
        raise DataSourceError("E_BAD_DATA", "history answer columns differ in length")
    complete = cols.get("complete", (1,) * n)
    rows: list[Bar] = []
    for i in range(n):
        if batch.sources[i] != source_id:
            raise DataSourceError("E_BAD_DATA", f"row from {batch.sources[i]!r}, bound source is {source_id!r}")
        o, h, lo, c = cols["open_e4"][i], cols["high_e4"][i], cols["low_e4"][i], cols["close_e4"][i]
        if min(o, h, lo, c) < 1:
            raise _bad(adjust_mode, f"non-positive price in row {i}", price=True)
        if cols["volume"][i] < 0 or cols["amount_e4"][i] < 0:
            raise _bad(adjust_mode, f"negative volume or amount in row {i}")
        final, comp = cols["final"][i], complete[i]
        if final not in (0, 1) or comp not in (0, 1):
            raise DataSourceError("E_BAD_DATA", f"row {i}: final/complete must be boolean")
        start, end = cols["bar_start_us"][i], cols["bar_end_us"][i]
        if rows and start <= rows[-1].bar_start_us:
            raise DataSourceError("E_BAD_DATA", "rows must be strictly increasing by bar_start_us")
        if (start, end) not in bar_windows(trading_day_of_us(start), period):
            raise DataSourceError("E_BAD_DATA", f"row ({start}, {end}) is not a {period} window")
        rows.append(
            Bar(
                symbol=symbol,
                period=period,
                bar_start_us=start,
                bar_end_us=end,
                open_e4=o,
                high_e4=h,
                low_e4=lo,
                close_e4=c,
                volume=cols["volume"][i],
                amount_e4=cols["amount_e4"][i],
                source=source_id,
                src_gen=0,
                derivation=batch.derivations[i],
                final=final == 1,
                complete=comp == 1,
            )
        )
    return rows


def assemble_block(
    rows: Sequence[Bar],
    *,
    source_id: SourceId,
    symbol: Symbol,
    period: str,
    adjust_mode: str,
    day: TradingDay,
    responsible: Callable[[tuple[int, int]], bool],
    anchor_day: TradingDay | None,
    not_final_code: str,
) -> DayBlock:
    """Rules 4 and 6 for one day: every responsible row finalised; responsible windows without a row are gaps."""
    windows = [w for w in bar_windows(day, period) if responsible(w)]
    by_window = {(r.bar_start_us, r.bar_end_us): r for r in rows}
    kept: list[Bar] = []
    gaps: list[tuple[int, int]] = []
    for w in windows:
        row = by_window.get(w)
        if row is None:
            gaps.append(w)
            continue
        if not row.final:
            raise DataSourceError(not_final_code, f"{symbol} {period} {day}: window {w} is not finalised upstream")
        kept.append(row)
    return DayBlock(
        source_id=source_id,
        symbol=symbol,
        period=period,
        adjust_mode=adjust_mode,
        day=day,
        rows=tuple(kept),
        gaps=tuple(gaps),
        anchor_day=anchor_day,
    )


def rollup_block(child: DayBlock, *, period: str, responsible: Callable[[tuple[int, int]], bool]) -> DayBlock:
    """Same-day rollup of a child block; a parent window not exactly tiled by complete children is a gap."""
    child_gaps = set(child.gaps)
    kept: list[Bar] = []
    gaps: list[tuple[int, int]] = []
    for start, end in bar_windows(child.day, period):
        if not responsible((start, end)):
            continue
        kids = [r for r in child.rows if start <= r.bar_start_us and r.bar_end_us <= end]
        if any(start <= gs and ge <= end for gs, ge in child_gaps):
            gaps.append((start, end))
            continue
        try:
            kept.append(rollup_bar(kids, period=period, start_us=start, end_us=end))
        except ValueError:
            gaps.append((start, end))
    return DayBlock(
        source_id=child.source_id,
        symbol=child.symbol,
        period=period,
        adjust_mode=child.adjust_mode,
        day=child.day,
        rows=tuple(kept),
        gaps=tuple(gaps),
        anchor_day=child.anchor_day,
        child_digest=child.digest(),
    )


class HistoryLoader:
    """Sole issuer of upstream `history` calls (§6.2)."""

    def __init__(self, limits: LoaderLimits | None = None) -> None:
        self._limits = limits or LoaderLimits()
        self._sem = asyncio.Semaphore(self._limits.concurrency)
        self._inflight: dict[LoadKey, asyncio.Future[BarBatch]] = {}
        self.upstream_calls = 0

    @property
    def limits(self) -> LoaderLimits:
        return self._limits

    @property
    def inflight(self) -> int:
        """Distinct upstream history calls in flight."""
        return len(self._inflight)

    async def fetch(self, source: MarketDataSource, source_id: SourceId, req: HistoryRequest) -> BarBatch:
        """One upstream call per distinct `(source, symbol, period, adjust_mode, span)`; concurrent askers share it."""
        key: LoadKey = (source_id, req.symbols[0], req.period, req.adjust_mode, req.start_us, req.end_us)
        shared = self._inflight.get(key)
        if shared is not None:
            return await asyncio.shield(shared)
        fut: asyncio.Future[BarBatch] = asyncio.get_running_loop().create_future()
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())
        self._inflight[key] = fut
        try:
            async with self._sem:
                self.upstream_calls += 1
                answer = await source.history(req)
        except DataSourceError as exc:
            err = exc if exc.code in _PASSTHROUGH_CODES else DataSourceError("E_HISTORY_UNAVAILABLE", str(exc))
            fut.set_exception(err)
            raise err from exc
        except asyncio.CancelledError:
            fut.cancel()
            raise
        except Exception as exc:
            err = DataSourceError("E_HISTORY_UNAVAILABLE", f"history load failed: {exc}")
            fut.set_exception(err)
            raise err from exc
        finally:
            self._inflight.pop(key, None)
        if not isinstance(answer, BarBatch):
            err = DataSourceError("E_BAD_DATA", "expected a BarBatch from upstream history")
            fut.set_exception(err)
            raise err
        fut.set_result(answer)
        return answer

    async def load_blocks(
        self,
        source: MarketDataSource,
        *,
        source_id: SourceId,
        symbol: Symbol,
        period: str,
        adjust_mode: str,
        days: Sequence[TradingDay],
        anchor_day: TradingDay | None,
        upto_us: int | None = None,
    ) -> dict[TradingDay, DayBlock]:
        """Validated blocks for `days` (whole days, or windows ending at or before `upto_us` for a day prefix).

        Periods come natively or from an explicitly licensed same-day rollup; anything else is `E_UNSUPPORTED`.
        """
        caps = source.caps()
        kind = history_period_source(caps, period)
        if kind is None:
            raise DataSourceError("E_UNSUPPORTED", f"{period} history is neither native nor a licensed rollup")
        fetch_period = period if kind == "NATIVE" else rollup_child(caps, period)
        assert fetch_period is not None  # noqa: S101 - history_period_source guarantees the licensed child
        if kind == "ROLLUP" and upto_us is not None:
            # A prefix of a rolled-up period is responsible only for whole parent windows: stop the child range at
            # the end of the last closed parent window so unclosed parents never require finalised children.
            parent_ends = [w[1] for d in days for w in bar_windows(d, period) if w[1] <= upto_us]
            if not parent_ends:
                return {
                    d: DayBlock(
                        source_id=source_id,
                        symbol=symbol,
                        period=period,
                        adjust_mode=adjust_mode,
                        day=d,
                        rows=(),
                        gaps=(),
                        anchor_day=anchor_day,
                    )
                    for d in days
                }
            upto_us = max(parent_ends)

        def responsible(window: tuple[int, int]) -> bool:
            return upto_us is None or window[1] <= upto_us

        not_final = "E_HISTORY_UNAVAILABLE" if upto_us is not None else "E_BAD_DATA"
        out: dict[TradingDay, DayBlock] = {}
        for chunk in _chunks(days, fetch_period, self._limits):
            start = at_us(chunk[0], "00:00:00")
            end = at_us(chunk[-1], "00:00:00") + _DAY_US
            if upto_us is not None:
                end = min(end, upto_us)
            req = HistoryRequest(
                symbols=(symbol,),
                period=fetch_period,
                start_us=start,
                end_us=end,
                adjust_mode=cast(AdjustMode, adjust_mode),
            )
            batch = await self.fetch(source, source_id, req)
            rows = validate_rows(
                batch, source_id=source_id, symbol=symbol, period=fetch_period, adjust_mode=adjust_mode
            )
            wanted = set(chunk)
            by_day: dict[TradingDay, list[Bar]] = {d: [] for d in chunk}
            for row in rows:
                day = trading_day_of_us(row.bar_start_us)
                if day in wanted:
                    by_day[day].append(row)
            for day in chunk:
                block = assemble_block(
                    by_day[day],
                    source_id=source_id,
                    symbol=symbol,
                    period=fetch_period,
                    adjust_mode=adjust_mode,
                    day=day,
                    responsible=responsible,
                    anchor_day=anchor_day,
                    not_final_code=not_final,
                )
                out[day] = block if kind == "NATIVE" else rollup_block(block, period=period, responsible=responsible)
        return out


def chunk_days(days: Sequence[TradingDay], fetch_period: str, limits: LoaderLimits) -> list[list[TradingDay]]:
    """The contiguous day runs `load_blocks` asks upstream for in one call each (same range limits)."""
    return _chunks(days, fetch_period, limits)


def windows_per_day(day: TradingDay, period: str) -> int:
    if period not in TRIGGER_PERIOD_MINUTES:
        return 1
    return len(bar_windows(day, period))
