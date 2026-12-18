"""M1 live-day and history bar stores, and the M2 columnar store boundary (doc/05 §2.3).

- `LiveDayStore` holds exactly one trading day of sealed unadjusted bars and gaps, each stamped with its
  `publish_seq`; it is emptied at the day barrier.
- `HistoryStore` holds immutable whole-day blocks of finalised upstream history for days before the read anchor,
  partitioned by `(source_id, symbol, period, adjust_mode, trading_day)`. Front-adjusted blocks carry the anchor day
  and are dropped (with their eviction digests) at every day barrier.

qp-data never caches, converts or applies dividend factors: adjusted prices come only from the upstream source.
"""

from __future__ import annotations

import bisect
import hashlib
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from qp_contracts.enums import AdjustMode, Derivation
from qp_contracts.ids import SourceId, Symbol, TradingDay
from qp_contracts.model.market import (
    Bar,
    BarBatch,
    HistoryRequest,
    SourceSegment,
    TickBatch,
)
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
    adjust_mode: AdjustMode = "NONE",
    anchor_day: TradingDay | None = None,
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
        "final": tuple(int(b.final) for b in bars),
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
        adjust_mode=adjust_mode,
        anchor_day=anchor_day,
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
            segments.append(SourceSegment(start_idx=start, end_idx=idx, source=src_tuple[start], derivation=derivation))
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


class BarStore(Protocol):
    """Storage interface for seq-frozen raw unadjusted bars and their gaps."""

    def put_bar(self, bar: Bar, *, publish_seq: int = 0) -> None: ...

    def put_bars(self, bars: Sequence[Bar], *, publish_seq: int = 0) -> None: ...

    def record_gap(self, symbol: Symbol, period: str, start_us: int, end_us: int, *, publish_seq: int = 0) -> None: ...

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


@dataclass(frozen=True, slots=True)
class _StoredBar:
    publish_seq: int
    bar: Bar


class LiveDayStore:
    """Live(D): the current trading day's sealed unadjusted bars and gaps, supporting seq-frozen reads.

    Gaps carry the `publish_seq` of the seal that recorded them, so a snapshot sees a missing window exactly when it
    sees the bars sealed at the same boundary. One trading day holds at most 240 rows per series.
    """

    def __init__(self, *, max_bars_per_series: int = 10_000) -> None:
        if max_bars_per_series < 1:
            raise ValueError("max_bars_per_series must be >= 1")
        self._max_bars = max_bars_per_series
        self._series: dict[tuple[str, str], dict[int, _StoredBar]] = {}
        self._gaps: dict[tuple[str, str], dict[tuple[int, int], int]] = {}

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

    def clear(self) -> None:
        """Day barrier: Live(P) is dropped wholesale."""
        self._series.clear()
        self._gaps.clear()

    # ---------------------------------------------------------------- read-only inspection (never mutates)

    @property
    def max_bars_per_series(self) -> int:
        return self._max_bars

    def inventory(self) -> list[tuple[str, str]]:
        """Every `(symbol, period)` holding a row or a gap, sorted."""
        return sorted(set(self._series) | set(self._gaps))

    def totals(self) -> tuple[int, int, int]:
        """`(series, rows, gaps)` over the whole store."""
        series = len(set(self._series) | set(self._gaps))
        return series, sum(len(b) for b in self._series.values()), sum(len(g) for g in self._gaps.values())

    def peek_rows(self, symbol: Symbol, period: str) -> tuple[list[Bar], list[int], list[tuple[int, int]]]:
        """All rows of a series in time order, the `publish_seq` of each row (same length, same order) and its gaps."""
        bucket = self._series.get((symbol, period), {})
        ordered = [bucket[k] for k in sorted(bucket)]
        gaps = sorted(self._gaps.get((symbol, period), {}))
        return [e.bar for e in ordered], [e.publish_seq for e in ordered], gaps

    def gap_count(self, symbol: Symbol, period: str) -> int:
        return len(self._gaps.get((symbol, period), ()))

    def series_entries(self, symbol: Symbol, period: str) -> list[tuple[int, Bar]]:
        """`(publish_seq, bar)` of every row of a series (unordered)."""
        return [(e.publish_seq, e.bar) for e in self._series.get((symbol, period), {}).values()]

    def visible(self, symbol: Symbol, period: str, max_seq: int | None) -> tuple[list[Bar], list[tuple[int, int]]]:
        """Rows and gaps published at or before `max_seq` (all when None), in time order."""
        return self._visible_rows(symbol, period, max_seq), self._visible_gaps(symbol, period, max_seq)

    def record_gap(self, symbol: Symbol, period: str, start_us: int, end_us: int, *, publish_seq: int = 0) -> None:
        if publish_seq < 0:
            raise ValueError(f"publish_seq must be >= 0, got {publish_seq}")
        gaps = self._gaps.setdefault((symbol, period), {})
        gaps.setdefault((start_us, end_us), publish_seq)

    def _visible_gaps(self, symbol: Symbol, period: str, max_seq: int | None) -> list[tuple[int, int]]:
        gaps = self._gaps.get((symbol, period), {})
        return sorted(pair for pair, seq in gaps.items() if max_seq is None or seq <= max_seq)

    def _visible_rows(self, symbol: Symbol, period: str, max_seq: int | None) -> list[Bar]:
        bucket = self._series.get((symbol, period))
        if not bucket:
            return []
        return [entry.bar for _, entry in sorted(bucket.items()) if max_seq is None or entry.publish_seq <= max_seq]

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
        all_gaps = self._visible_gaps(symbol, period, max_seq)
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
        rows = [b for b in self._visible_rows(sym, req.period, max_seq) if req.start_us <= b.bar_start_us < req.end_us]
        all_gaps = self._visible_gaps(sym, req.period, max_seq)
        gaps = tuple((gs, ge) for gs, ge in all_gaps if gs < req.end_us and req.start_us < ge)
        return build_bar_batch(
            sym,
            req.period,
            rows,
            gaps=gaps,
            require_single_source=require_single_source,
        )


MemoryBarCache = LiveDayStore

FRONT_MODES: frozenset[str] = frozenset({"FRONT", "FRONT_RATIO"})
DIGEST_BYTES = 8
BlockKey = tuple[SourceId, Symbol, str, str, TradingDay]
SeriesKey = tuple[SourceId, Symbol, str, str]


class StoreError(RuntimeError):
    """Structured history-store failure (`E_HISTORY_CONFLICT`, `E_CAPACITY`)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def block_digest(rows: Iterable[Bar], gaps: Iterable[tuple[int, int]], child_digest: bytes = b"") -> bytes:
    """Canonical 8-byte digest of a day block: covered rows, gaps, (implicitly) the empty flag and, for a rolled-up
    block, the digest of the child block it was built from."""
    h = hashlib.sha256(child_digest)
    for b in rows:
        h.update(
            f"{b.bar_start_us},{b.bar_end_us},{b.open_e4},{b.high_e4},{b.low_e4},{b.close_e4},{b.volume},"
            f"{b.amount_e4},{b.source},{b.derivation},{int(b.complete)};".encode()
        )
    h.update(b"|")
    for start, end in gaps:
        h.update(f"{start},{end};".encode())
    return h.digest()[:DIGEST_BYTES]


@dataclass(frozen=True, slots=True)
class DayBlock:
    """One validated, immutable trading day of finalised upstream history (rows and gap windows)."""

    source_id: SourceId
    symbol: Symbol
    period: str
    adjust_mode: str
    day: TradingDay
    rows: tuple[Bar, ...]
    gaps: tuple[tuple[int, int], ...]
    anchor_day: TradingDay | None = None
    child_digest: bytes = b""
    _digest: bytes | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def key(self) -> BlockKey:
        return (self.source_id, self.symbol, self.period, self.adjust_mode, self.day)

    @property
    def series(self) -> SeriesKey:
        return (self.source_id, self.symbol, self.period, self.adjust_mode)

    def digest(self) -> bytes:
        """Canonical digest of the (immutable) block, computed once."""
        cached = self._digest
        if cached is None:
            cached = block_digest(self.rows, self.gaps, self.child_digest)
            object.__setattr__(self, "_digest", cached)
        return cached


class _LruRanks:
    """Order statistics of the LRU sequence: the rank of a cached series is how many were used less recently.

    Every touch stamps the series with a new increasing clock value in a Fenwick tree, so a touch and a rank query
    both cost O(log n). Repeated touches of the most recent series are free, and when the clock reaches the tree's
    capacity the stamps are reassigned in LRU order in linear time.
    """

    def __init__(self) -> None:
        self._stamp: dict[SeriesKey, int] = {}
        self._clock = 0
        self._cap = 1024
        self._tree = [0] * (self._cap + 1)

    def touch(self, series: SeriesKey, order: OrderedDict[SeriesKey, set[TradingDay]]) -> None:
        """Record `series` as the most recent one; `order` must already end with it."""
        old = self._stamp.get(series)
        if old is not None and old == self._clock:
            return
        if self._clock >= self._cap:
            self._rebuild(order)
            return
        if old is not None:
            self._add(old, -1)
        self._clock += 1
        self._stamp[series] = self._clock
        self._add(self._clock, 1)

    def remove(self, series: SeriesKey) -> None:
        old = self._stamp.pop(series, None)
        if old is not None:
            self._add(old, -1)

    def rank(self, series: SeriesKey) -> int | None:
        stamp = self._stamp.get(series)
        if stamp is None:
            return None
        total, i = 0, stamp - 1
        while i > 0:
            total += self._tree[i]
            i -= i & -i
        return total

    def _add(self, i: int, delta: int) -> None:
        while i <= self._cap:
            self._tree[i] += delta
            i += i & -i

    def _rebuild(self, order: OrderedDict[SeriesKey, set[TradingDay]]) -> None:
        n = len(order)
        self._cap = max(1024, 4 * n)
        tree = [0] * (self._cap + 1)
        self._stamp = {}
        for i, series in enumerate(order, start=1):
            self._stamp[series] = i
            tree[i] = 1
        for i in range(1, self._cap + 1):
            j = i + (i & -i)
            if j <= self._cap:
                tree[j] += tree[i]
        self._tree = tree
        self._clock = n


@dataclass(frozen=True, slots=True)
class SeriesStats:
    """Inventory of one history series: cached rows/gaps/days and the days that only left a digest behind."""

    rows: int
    gaps: int
    cached_days: int
    evicted_days: int
    first_day: TradingDay | None
    last_day: TradingDay | None


class HistoryStore:
    """Bounded whole-day history blocks for days before the read anchor D.

    - Blocks are immutable; whole series are evicted least-recently-used once `max_rows` would be exceeded.
    - Every evicted block leaves its digest; reloading a different block under the same key raises
      `E_HISTORY_CONFLICT`. The digest table never evicts: when it is full nothing more is evicted and loads that
      need room raise `E_CAPACITY`.
    - `clear_front()` (day barrier) drops every FRONT / FRONT_RATIO block and digest; NONE survives.

    Inspection keeps per-series indexes in step with every mutation so that listing a page never scans the whole
    store: a sorted index of every known series (cached or digest-only), per-series row/gap counts and known-day span,
    the digest-only days of each series, and the digest of every cached block.
    """

    def __init__(self, *, max_rows: int = 4_000_000, max_digests: int = 1_000_000) -> None:
        if max_rows < 1 or max_digests < 1:
            raise ValueError("max_rows and max_digests must be >= 1")
        self._max_rows = max_rows
        self._max_digests = max_digests
        self._blocks: dict[BlockKey, DayBlock] = {}
        self._block_digests: dict[BlockKey, bytes] = {}
        self._series: OrderedDict[SeriesKey, set[TradingDay]] = OrderedDict()
        self._digests: dict[BlockKey, bytes] = {}
        self._rows = 0
        self._series_rows: dict[SeriesKey, int] = {}
        self._series_gaps: dict[SeriesKey, int] = {}
        self._evicted_days: dict[SeriesKey, set[TradingDay]] = {}
        self._span: dict[SeriesKey, tuple[TradingDay, TradingDay]] = {}
        self._lru = _LruRanks()
        self._indexed: set[SeriesKey] = set()
        self._by_triple: dict[tuple[SourceId, str, str], list[SeriesKey]] = {}

    @property
    def rows(self) -> int:
        return self._rows

    @property
    def max_rows(self) -> int:
        return self._max_rows

    @property
    def max_digests(self) -> int:
        return self._max_digests

    @property
    def digest_count(self) -> int:
        return len(self._digests)

    @property
    def block_count(self) -> int:
        return len(self._blocks)

    def get(self, key: BlockKey) -> DayBlock | None:
        block = self._blocks.get(key)
        if block is not None:
            self._touch(block.series)
        return block

    def _touch(self, series: SeriesKey) -> None:
        self._series.move_to_end(series)
        self._lru.touch(series, self._series)

    def check(self, block: DayBlock) -> None:
        """Raise `E_HISTORY_CONFLICT` if the block differs from the one stored or evicted under its key."""
        self._check_digest(block.key, block.digest())

    def _check_digest(self, key: BlockKey, digest: bytes) -> None:
        expected = self._block_digests.get(key)
        if expected is None:
            expected = self._digests.get(key)
        if expected is not None and expected != digest:
            raise StoreError("E_HISTORY_CONFLICT", f"history block {key} changed since it was first loaded")

    def put(self, block: DayBlock) -> DayBlock:
        """Insert (or confirm) a block; returns the stored block."""
        digest = block.digest()
        self._check_digest(block.key, digest)
        existing = self._blocks.get(block.key)
        if existing is not None:
            self._touch(block.series)
            return existing
        series = block.series
        self._make_room(len(block.rows), keep=series)
        self._blocks[block.key] = block
        self._block_digests[block.key] = digest
        self._series.setdefault(series, set()).add(block.day)
        self._touch(series)
        self._series_rows[series] = self._series_rows.get(series, 0) + len(block.rows)
        self._series_gaps[series] = self._series_gaps.get(series, 0) + len(block.gaps)
        if self._digests.pop(block.key, None) is not None:
            self._discard_evicted(series, block.day)
        span = self._span.get(series)
        self._span[series] = (
            (block.day, block.day) if span is None else (min(span[0], block.day), max(span[1], block.day))
        )
        self._rows += len(block.rows)
        self._sync_index(series)
        return block

    def _make_room(self, need: int, *, keep: SeriesKey) -> None:
        """Evict whole series LRU-first, all or nothing: the plan is checked against both limits before any block
        is evicted, so a load that cannot fit leaves the store untouched."""
        rows = self._rows
        digests = len(self._digests)
        victims: list[SeriesKey] = []
        for series, days in self._series.items():
            if rows + need <= self._max_rows:
                break
            if series == keep:
                continue
            victims.append(series)
            rows -= self._series_rows.get(series, 0)
            digests += len(days)
        if rows + need > self._max_rows:
            raise StoreError("E_CAPACITY", f"history store cannot hold {need} more rows")
        if digests > self._max_digests:
            raise StoreError("E_CAPACITY", "history digest table is full: no further eviction")
        for series in victims:
            evicted = self._evicted_days.setdefault(series, set())
            self._lru.remove(series)
            for day in self._series.pop(series):
                key = (*series, day)
                block = self._blocks.pop(key)
                self._digests[key] = self._block_digests.pop(key)
                evicted.add(day)
                self._rows -= len(block.rows)
            self._series_rows.pop(series, None)
            self._series_gaps.pop(series, None)

    def _discard_evicted(self, series: SeriesKey, day: TradingDay) -> None:
        days = self._evicted_days.get(series)
        if days is not None:
            days.discard(day)
            if not days:
                del self._evicted_days[series]

    def _sync_index(self, series: SeriesKey) -> None:
        present = series in self._series or series in self._evicted_days
        triple = (series[0], series[2], series[3])
        if present and series not in self._indexed:
            self._indexed.add(series)
            bisect.insort(self._by_triple.setdefault(triple, []), series)
        elif not present and series in self._indexed:
            self._indexed.discard(series)
            bucket = self._by_triple[triple]
            del bucket[bisect.bisect_left(bucket, series)]
            if not bucket:
                del self._by_triple[triple]
            self._span.pop(series, None)

    def _drop(self, pred: Callable[[BlockKey], bool]) -> None:
        touched: set[SeriesKey] = set()
        for key in [k for k in self._blocks if pred(k)]:
            block = self._blocks.pop(key)
            self._block_digests.pop(key, None)
            series = block.series
            touched.add(series)
            self._rows -= len(block.rows)
            self._series_rows[series] -= len(block.rows)
            self._series_gaps[series] -= len(block.gaps)
            days = self._series.get(series)
            if days is not None:
                days.discard(block.day)
                if not days:
                    del self._series[series]
                    self._lru.remove(series)
                    del self._series_rows[series]
                    del self._series_gaps[series]
        for key in [k for k in self._digests if pred(k)]:
            del self._digests[key]
            series = key[:4]
            touched.add(series)
            self._discard_evicted(series, key[4])
        for series in touched:
            known = self._series.get(series, set()) | self._evicted_days.get(series, set())
            if known:
                self._span[series] = (min(known), max(known))
            self._sync_index(series)

    def clear_front(self) -> None:
        self._drop(lambda key: key[3] in FRONT_MODES)

    def clear_front_symbol(self, source_id: SourceId, symbol: Symbol) -> None:
        self._drop(lambda key: key[0] == source_id and key[1] == symbol and key[3] in FRONT_MODES)

    def has_front(self, source_id: SourceId, symbol: Symbol) -> bool:
        return any(k[0] == source_id and k[1] == symbol and k[3] in FRONT_MODES for k in self._blocks)

    def front_blocks(self, source_id: SourceId, symbol: Symbol) -> list[DayBlock]:
        return [b for k, b in self._blocks.items() if k[0] == source_id and k[1] == symbol and k[3] in FRONT_MODES]

    # ---------------------------------------------------------------- read-only inspection (never mutates)

    def peek(self, key: BlockKey) -> DayBlock | None:
        """The cached block under `key` without touching the LRU order."""
        return self._blocks.get(key)

    def digest_of(self, key: BlockKey) -> bytes | None:
        """Digest of the cached block, or of the block evicted from `key`; None for a day never loaded."""
        digest = self._block_digests.get(key)
        return self._digests.get(key) if digest is None else digest

    @property
    def series_count(self) -> int:
        """Known series: cached, or digest-only after eviction."""
        return len(self._indexed)

    @property
    def cached_series_count(self) -> int:
        return len(self._series)

    def series_by_triple(self) -> dict[tuple[SourceId, str, str], Sequence[SeriesKey]]:
        """Known series grouped by `(source, period, adjust_mode)`, each group sorted. Callers must not mutate them."""
        return dict(self._by_triple)

    def series_stats(self, series: SeriesKey) -> SeriesStats | None:
        if series not in self._indexed:
            return None
        span = self._span.get(series)
        return SeriesStats(
            rows=self._series_rows.get(series, 0),
            gaps=self._series_gaps.get(series, 0),
            cached_days=len(self._series.get(series, ())),
            evicted_days=len(self._evicted_days.get(series, ())),
            first_day=None if span is None else span[0],
            last_day=None if span is None else span[1],
        )

    def series_days(self, series: SeriesKey) -> tuple[set[TradingDay], set[TradingDay]]:
        """Copies of the cached and the digest-only days of a series."""
        return set(self._series.get(series, ())), set(self._evicted_days.get(series, ()))

    def lru_ranks(self, wanted: Iterable[SeriesKey]) -> dict[SeriesKey, int]:
        """LRU position (0 = evicted first) of the cached series among `wanted`; digest-only series have none."""
        out: dict[SeriesKey, int] = {}
        for series in wanted:
            rank = self._lru.rank(series)
            if rank is not None:
                out[series] = rank
        return out


class ColumnarStoreUnavailableError(RuntimeError):
    """Raised when M2 Parquet/DuckDB columnar store is requested in M1 stdlib-only mode."""


class ParquetDuckDbStoreStub:
    """M2 placeholder for the raw unadjusted Parquet + DuckDB history store (no heavy imports in M1)."""

    def __init__(self, root_dir: str) -> None:
        self.root_dir = root_dir

    def open(self) -> None:
        raise ColumnarStoreUnavailableError(
            "Parquet/DuckDB columnar store is deferred to M2 (install qp-data[store] in M2)"
        )
