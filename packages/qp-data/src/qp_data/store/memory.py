"""M1 on-demand raw unadjusted bar cache, dividend factors, and M2 columnar store boundary (doc/05 §2.3)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from qp_contracts.enums import Derivation
from qp_contracts.ids import Symbol, TradingDay
from qp_contracts.model.market import (
    Bar,
    BarBatch,
    DividendFactor,
    HistoryRequest,
    SourceSegment,
    TickBatch,
)
from qp_contracts.money import E8
from qp_data.client.errors import MixedSourceError


def assert_single_source(batch: BarBatch | TickBatch) -> None:
    """Fail closed if a batch mixes rows or segments from more than one source."""
    distinct = set(batch.sources) | {seg.source for seg in batch.segments}
    if len(distinct) > 1:
        raise MixedSourceError(f"{batch.symbol} spans multiple sources: {sorted(distinct)}")


def build_bar_batch(
    symbol: Symbol,
    period: str,
    bars: Sequence[Bar],
    *,
    gaps: tuple[tuple[int, int], ...] = (),
    require_single_source: bool = False,
) -> BarBatch:
    """Build a columnar BarBatch with per-row sources, derivations, contiguous segments, and gaps."""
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
        "source_changed": tuple(int(b.source_changed) for b in bars),
    }
    segments: list[SourceSegment] = []
    start = 0
    for idx in range(1, len(bars) + 1):
        if idx == len(bars) or (bars[idx].source, bars[idx].derivation) != (bars[start].source, bars[start].derivation):
            segments.append(
                SourceSegment(
                    start_idx=start,
                    end_idx=idx,
                    source=bars[start].source,
                    derivation=bars[start].derivation,
                )
            )
            start = idx
    derivations: tuple[Derivation, ...] = tuple(b.derivation for b in bars)
    batch = BarBatch(
        symbol=symbol,
        period=period,
        columns=columns,
        sources=tuple(b.source for b in bars),
        derivations=derivations,
        segments=tuple(segments),
        gaps=gaps,
    )
    if require_single_source:
        assert_single_source(batch)
    return batch


def build_tick_batch(
    symbol: Symbol,
    columns: dict[str, tuple[int, ...]],
    sources: Sequence[str],
    *,
    derivation: Derivation = "NATIVE",
    gaps: tuple[tuple[int, int], ...] = (),
    require_single_source: bool = False,
) -> TickBatch:
    """Build a columnar TickBatch with contiguous source segments and optional single-source check."""
    src_tuple = tuple(sources)
    segments: list[SourceSegment] = []
    start = 0
    for idx in range(1, len(src_tuple) + 1):
        if idx == len(src_tuple) or src_tuple[idx] != src_tuple[start]:
            segments.append(
                SourceSegment(start_idx=start, end_idx=idx, source=src_tuple[start], derivation=derivation)
            )
            start = idx
    batch = TickBatch(
        symbol=symbol,
        columns=columns,
        sources=src_tuple,
        segments=tuple(segments),
        gaps=gaps,
    )
    if require_single_source:
        assert_single_source(batch)
    return batch


def adjust_price_e4(price_e4: int, factor_e8: int) -> int:
    """Exact integer dynamic adjustment using fixed-point factor_e8 (ROUND_HALF_UP, zero float)."""
    if price_e4 < 0 or factor_e8 <= 0:
        raise ValueError(f"invalid inputs: price_e4={price_e4}, factor_e8={factor_e8}")
    return (price_e4 * factor_e8 + E8 // 2) // E8


class BarStore(Protocol):
    """Storage interface for raw unadjusted bars and independent dividend-factor tables."""

    def put_bar(self, bar: Bar, *, publish_seq: int = 0) -> None: ...

    def put_bars(self, bars: Sequence[Bar], *, publish_seq: int = 0) -> None: ...

    def record_gap(self, symbol: Symbol, period: str, start_us: int, end_us: int) -> None: ...

    def bars(
        self,
        *,
        symbol: Symbol,
        period: str,
        count: int,
        max_seq: int | None = None,
        require_single_source: bool = False,
    ) -> BarBatch: ...

    def history(
        self,
        req: HistoryRequest,
        *,
        max_seq: int | None = None,
        require_single_source: bool = False,
    ) -> BarBatch: ...

    def put_dividend_factors(self, factors: Sequence[DividendFactor]) -> None: ...

    def dividend_factors(
        self,
        *,
        symbols: Sequence[Symbol],
        start_day: TradingDay,
        end_day: TradingDay,
    ) -> tuple[DividendFactor, ...]: ...


@dataclass(frozen=True, slots=True)
class _StoredBar:
    publish_seq: int
    bar: Bar


class MemoryBarCache:
    """M1 bounded in-memory raw unadjusted bar & dividend-factor cache supporting seq-frozen reads."""

    def __init__(self, *, max_bars_per_series: int = 10_000) -> None:
        if max_bars_per_series < 1:
            raise ValueError("max_bars_per_series must be >= 1")
        self._max_bars = max_bars_per_series
        self._series: dict[tuple[str, str], dict[int, _StoredBar]] = {}
        self._gaps: dict[tuple[str, str], list[tuple[int, int]]] = {}
        self._dividends: dict[tuple[str, str], DividendFactor] = {}

    def put_bar(self, bar: Bar, *, publish_seq: int = 0) -> None:
        if publish_seq < 0:
            raise ValueError(f"publish_seq must be >= 0, got {publish_seq}")
        key = (bar.symbol, bar.period)
        bucket = self._series.setdefault(key, {})
        bucket[bar.bar_start_us] = _StoredBar(publish_seq=publish_seq, bar=bar)
        if len(bucket) > self._max_bars:
            oldest = sorted(bucket)[: len(bucket) - self._max_bars]
            for ts in oldest:
                del bucket[ts]

    def put_bars(self, bars: Sequence[Bar], *, publish_seq: int = 0) -> None:
        for bar in bars:
            self.put_bar(bar, publish_seq=publish_seq)

    def record_gap(self, symbol: Symbol, period: str, start_us: int, end_us: int) -> None:
        gaps = self._gaps.setdefault((symbol, period), [])
        pair = (start_us, end_us)
        if pair not in gaps:
            gaps.append(pair)
            gaps.sort()

    def _visible_rows(self, symbol: Symbol, period: str, max_seq: int | None) -> list[Bar]:
        bucket = self._series.get((symbol, period))
        if not bucket:
            return []
        return [
            entry.bar
            for _, entry in sorted(bucket.items())
            if max_seq is None or entry.publish_seq <= max_seq
        ]

    def bars(
        self,
        *,
        symbol: Symbol,
        period: str,
        count: int,
        max_seq: int | None = None,
        require_single_source: bool = False,
    ) -> BarBatch:
        if count < 1:
            raise ValueError("count must be >= 1")
        rows = self._visible_rows(symbol, period, max_seq)[-count:]
        all_gaps = self._gaps.get((symbol, period), ())
        if rows:
            lo, hi = rows[0].bar_start_us, rows[-1].bar_end_us
            gaps = tuple((gs, ge) for gs, ge in all_gaps if gs < hi and lo < ge)
        else:
            gaps = ()
        return build_bar_batch(
            symbol,
            period,
            rows,
            gaps=gaps,
            require_single_source=require_single_source,
        )

    def history(
        self,
        req: HistoryRequest,
        *,
        max_seq: int | None = None,
        require_single_source: bool = False,
    ) -> BarBatch:
        if len(req.symbols) != 1:
            raise ValueError("history() serves exactly one symbol per request")
        sym = req.symbols[0]
        rows = [
            b
            for b in self._visible_rows(sym, req.period, max_seq)
            if req.start_us <= b.bar_start_us < req.end_us
        ]
        all_gaps = self._gaps.get((sym, req.period), ())
        gaps = tuple((gs, ge) for gs, ge in all_gaps if gs < req.end_us and req.start_us < ge)
        return build_bar_batch(
            sym,
            req.period,
            rows,
            gaps=gaps,
            require_single_source=require_single_source,
        )

    def put_dividend_factors(self, factors: Sequence[DividendFactor]) -> None:
        for factor in factors:
            self._dividends[(factor.symbol, factor.ex_date)] = factor

    def dividend_factors(
        self,
        *,
        symbols: Sequence[Symbol],
        start_day: TradingDay,
        end_day: TradingDay,
    ) -> tuple[DividendFactor, ...]:
        wanted = set(symbols)
        out = [
            f
            for (sym, ex_date), f in sorted(self._dividends.items())
            if sym in wanted and start_day <= ex_date <= end_day
        ]
        return tuple(out)


class ColumnarStoreUnavailableError(RuntimeError):
    """Raised when M2 Parquet/DuckDB columnar store is requested in M1 stdlib-only mode."""


class ParquetDuckDbStoreStub:
    """M2 placeholder for raw unadjusted Parquet + DuckDB dynamic adjustment store (no heavy imports in M1)."""

    def __init__(self, root_dir: str) -> None:
        self.root_dir = root_dir

    def open(self) -> None:
        raise ColumnarStoreUnavailableError(
            "Parquet/DuckDB columnar store is deferred to M2 (install qp-data[store] in M2)"
        )
