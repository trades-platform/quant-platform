"""qp-data cache inspection and history maintenance DTOs (doc/05 §2.5, doc/06 §2.2).

Inspection is read-only and observational: it never reads through to the upstream source, never touches the history
LRU order, the recent-read sets or the FRONT_RATIO anchor guard. Maintenance (`VERIFY` / `PREFETCH`) only ever
compares or loads whole finalised history days before the read anchor D; it never edits a bar or forgives a digest.

Block digests are the 8-byte canonical day-block digests of the history store, carried as 16 lowercase hex digits.
"""

from __future__ import annotations

import datetime
from typing import Annotated, Literal

from msgspec import Meta

from qp_contracts.enums import AdjustMode, BarPeriod
from qp_contracts.ids import (
    Hex8,
    Int64,
    NonNegI64,
    PosI64,
    RunId,
    ShortStr,
    SourceId,
    Symbol,
    TradingDay,
)
from qp_contracts.model.base import QpStruct
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.ctl_views import DataSourceHealthView
from qp_contracts.model.market import BarBatch

DataMaintOp = Literal["VERIFY", "PREFETCH"]
DATA_MAINT_OPS: tuple[DataMaintOp, ...] = ("PREFETCH", "VERIFY")
DataMaintAdjustMode = Literal["NONE", "FRONT_RATIO"]
DataMaintState = Literal["RUNNING", "SUCCEEDED", "FAILED"]
DataMaintOutcome = Literal["MATCH", "CONFLICT", "UNCACHED", "LOADED", "ALREADY", "NOT_CACHED_GUARD", "UNAVAILABLE"]

# `operation_id` of a data_maint long operation: derived from its request key (`dm-` + 24 lowercase hex digits).
DATA_MAINT_OP_ID_PATTERN = r"^dm-[0-9a-f]{24}$"
DataMaintOpId = Annotated[str, Meta(pattern=DATA_MAINT_OP_ID_PATTERN)]

# Inclusive calendar-day span of one maintenance request: minute periods (incl. 120m) and the daily period.
MAINT_MINUTE_SPAN_DAYS = 31
MAINT_DAILY_SPAN_DAYS = 366

SERIES_PAGE_MAX = 200
BLOCKS_PAGE_MAX = 400
ROWS_DAYS_MAX = 366
SUMMARY_SOURCES_MAX = 16
MAINT_RECENT_MAX = 16

_OUTCOMES_BY_OP: dict[str, frozenset[str]] = {
    "VERIFY": frozenset({"MATCH", "CONFLICT", "UNCACHED", "UNAVAILABLE"}),
    "PREFETCH": frozenset({"LOADED", "ALREADY", "NOT_CACHED_GUARD", "CONFLICT", "UNAVAILABLE"}),
}
_HMS = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$"


def _day(value: str) -> datetime.date:
    try:
        return datetime.date(int(value[:4]), int(value[4:6]), int(value[6:8]))
    except ValueError:
        raise ValueError(f"{value!r} is not a calendar day") from None


def maint_range_error(period: str, start_day: str, end_day: str) -> str | None:
    """Why `[start_day, end_day]` is not a valid maintenance range for `period` (None when it is).

    Both ends must be real calendar days, `start_day <= end_day`, and the inclusive span at most
    `MAINT_DAILY_SPAN_DAYS` for `1d` and `MAINT_MINUTE_SPAN_DAYS` for every minute period.
    """
    try:
        start, end = _day(start_day), _day(end_day)
    except ValueError as exc:
        return str(exc)
    if start > end:
        return f"start_day {start_day} is after end_day {end_day}"
    limit = MAINT_DAILY_SPAN_DAYS if period == "1d" else MAINT_MINUTE_SPAN_DAYS
    span = (end - start).days + 1
    if span > limit:
        return f"{span} calendar days exceed the {limit}-day limit for {period}"
    return None


class DataCapsView(QpStruct, frozen=True, kw_only=True):
    """Wire form of `DataCaps` (sorted tuples instead of sets)."""

    roles: tuple[Literal["SIGNAL", "REFERENCE"], ...]
    heavy_gate: bool
    max_symbols_per_call: PosI64
    has_native_seq: bool = False
    supports_tick_history: bool = False
    supports_download: bool = False
    native_bar_periods: tuple[BarPeriod, ...] = ()
    rollup_pairs: tuple[tuple[BarPeriod, BarPeriod], ...] = ()
    supported_adjust_modes: tuple[AdjustMode, ...] = ("NONE",)


def data_caps_view(caps: DataCaps) -> DataCapsView:
    return DataCapsView(
        roles=tuple(sorted(caps.roles)),
        heavy_gate=caps.heavy_gate,
        max_symbols_per_call=caps.max_symbols_per_call,
        has_native_seq=caps.has_native_seq,
        supports_tick_history=caps.supports_tick_history,
        supports_download=caps.supports_download,
        native_bar_periods=tuple(sorted(caps.native_bar_periods)),
        rollup_pairs=tuple(sorted(caps.rollup_pairs)),
        supported_adjust_modes=tuple(sorted(caps.supported_adjust_modes)),
    )


class DataSourceDetailView(QpStruct, frozen=True, kw_only=True):
    source_id: SourceId
    role: Literal["SIGNAL", "REFERENCE"]
    is_external: bool
    bound_signal: bool
    fallback: bool
    supports_watermark: bool
    health: DataSourceHealthView
    sealed_watermark: NonNegI64 = 0
    sealed_deadline: NonNegI64 = 0
    late_count: NonNegI64 = 0
    caps: DataCapsView


class HistoryStoreStatsView(QpStruct, frozen=True, kw_only=True):
    rows: NonNegI64
    max_rows: PosI64
    digests: NonNegI64
    max_digests: PosI64
    series: NonNegI64
    evicted_only_series: NonNegI64
    blocks: NonNegI64
    max_read_rows: PosI64
    staging_blocks: NonNegI64
    prefix_series: NonNegI64
    guard_verified: NonNegI64
    guard_provisional: NonNegI64
    guard_failures: NonNegI64
    promoted: NonNegI64
    stage_rejected: NonNegI64


class LiveStoreStatsView(QpStruct, frozen=True, kw_only=True):
    series: NonNegI64
    rows: NonNegI64
    gaps: NonNegI64
    max_bars_per_series: PosI64


class LoaderStatsView(QpStruct, frozen=True, kw_only=True):
    concurrency: PosI64
    inflight: NonNegI64
    upstream_calls: NonNegI64


class DataScheduleView(QpStruct, frozen=True, kw_only=True):
    history_warm_days: NonNegI64
    post_close_delay_us: NonNegI64
    pre_open_ready_hms: Annotated[str, Meta(pattern=_HMS)]
    front_warm_series: NonNegI64
    post_close_done_day: TradingDay | None = None
    pre_open_done_day: TradingDay | None = None


class DataMaintBriefView(QpStruct, frozen=True, kw_only=True):
    op_id: DataMaintOpId
    op: DataMaintOp
    source_id: SourceId
    symbol: Symbol
    period: BarPeriod
    adjust_mode: DataMaintAdjustMode
    start_day: TradingDay
    end_day: TradingDay
    state: DataMaintState
    summary: ShortStr | None = None
    started_us: Int64
    finished_us: Int64 | None = None


class DataInspectSummary(QpStruct, frozen=True, kw_only=True):
    """`inspect_summary_req`: one time-point snapshot of the qp-data instance (never a live view)."""

    feed_instance: ShortStr
    run_id: RunId
    as_of_us: Int64
    day: TradingDay | None = None
    day_rolls: NonNegI64
    epoch_seq: NonNegI64
    current_seq: NonNegI64
    t_cut_us: Int64
    allowed_lateness_us: NonNegI64
    bound_signal_source: SourceId | None = None
    sources: Annotated[tuple[DataSourceDetailView, ...], Meta(max_length=SUMMARY_SOURCES_MAX)] = ()
    history: HistoryStoreStatsView
    live: LiveStoreStatsView
    loader: LoaderStatsView
    schedule: DataScheduleView
    subscribed_symbols: NonNegI64 = 0
    observed_symbols: NonNegI64 = 0
    dropped_off_day: NonNegI64 = 0
    isolated_conns: NonNegI64 = 0
    maint_ops: tuple[ShortStr, ...] = ()
    maint_active: DataMaintOpId | None = None
    maint_recent: Annotated[tuple[DataMaintBriefView, ...], Meta(max_length=MAINT_RECENT_MAX)] = ()


DataSeriesTier = Literal["HISTORY", "LIVE", "STAGING", "PREFIX"]


class HistorySeriesRow(QpStruct, frozen=True, kw_only=True, tag_field="tier", tag="HISTORY"):
    """One `(source, symbol, period, adjust_mode)` series of the history store; an evicted-only series has
    `cached_days == 0` and no LRU rank."""

    source_id: SourceId
    symbol: Symbol
    period: BarPeriod
    adjust_mode: AdjustMode
    cached_days: NonNegI64
    evicted_days: NonNegI64
    rows: NonNegI64
    gaps: NonNegI64
    first_day: TradingDay | None = None
    last_day: TradingDay | None = None
    anchor_day: TradingDay | None = None
    lru_rank: NonNegI64 | None = None
    guard: Literal["VERIFIED", "PROVISIONAL"] | None = None

    def __post_init__(self) -> None:
        if self.cached_days == 0 and self.lru_rank is not None:
            raise ValueError("an evicted-only series has no LRU rank")


class LiveSeriesRow(QpStruct, frozen=True, kw_only=True, tag_field="tier", tag="LIVE"):
    symbol: Symbol
    period: ShortStr
    rows: NonNegI64
    gaps: NonNegI64
    first_start_us: Int64 | None = None
    last_end_us: Int64 | None = None
    min_publish_seq: NonNegI64 | None = None
    max_publish_seq: NonNegI64 | None = None
    incomplete: NonNegI64 = 0
    source_changed: NonNegI64 = 0
    sources: tuple[SourceId, ...] = ()
    takeover_us: Int64 | None = None


class StagingBlockRow(QpStruct, frozen=True, kw_only=True, tag_field="tier", tag="STAGING"):
    source_id: SourceId
    symbol: Symbol
    period: BarPeriod
    adjust_mode: AdjustMode
    day: TradingDay
    rows: NonNegI64
    gaps: NonNegI64
    digest_hex: Hex8


class PrefixSeriesRow(QpStruct, frozen=True, kw_only=True, tag_field="tier", tag="PREFIX"):
    source_id: SourceId
    symbol: Symbol
    period: BarPeriod
    day: TradingDay
    cut_us: Int64
    rows: NonNegI64
    gaps: NonNegI64


DataSeriesRow = HistorySeriesRow | LiveSeriesRow | StagingBlockRow | PrefixSeriesRow
_ROW_TIER: dict[type, str] = {
    HistorySeriesRow: "HISTORY",
    LiveSeriesRow: "LIVE",
    StagingBlockRow: "STAGING",
    PrefixSeriesRow: "PREFIX",
}


class DataSeriesPage(QpStruct, frozen=True, kw_only=True):
    tier: DataSeriesTier
    items: Annotated[tuple[DataSeriesRow, ...], Meta(max_length=SERIES_PAGE_MAX)] = ()
    next_cursor: ShortStr | None = None
    total_matched: NonNegI64 = 0

    def __post_init__(self) -> None:
        if any(_ROW_TIER[type(row)] != self.tier for row in self.items):
            raise ValueError(f"every item of a {self.tier} page must be a {self.tier} row")


class HistoryBlockRow(QpStruct, frozen=True, kw_only=True):
    """One trading day of a history series: a cached block, or only the digest an evicted block left behind."""

    day: TradingDay
    state: Literal["CACHED", "EVICTED"]
    rows: NonNegI64 | None = None
    gaps: NonNegI64 | None = None
    digest_hex: Hex8
    anchor_day: TradingDay | None = None


class DataBlocksPage(QpStruct, frozen=True, kw_only=True):
    items: Annotated[tuple[HistoryBlockRow, ...], Meta(max_length=BLOCKS_PAGE_MAX)] = ()
    next_cursor: ShortStr | None = None


class CachedDayMeta(QpStruct, frozen=True, kw_only=True):
    day: TradingDay
    state: Literal["CACHED", "EVICTED", "ABSENT", "STAGED"]
    digest_hex: Hex8 | None = None
    anchor_day: TradingDay | None = None
    rows: NonNegI64 | None = None
    gaps: NonNegI64 | None = None


class CachedRowsView(QpStruct, frozen=True, kw_only=True):
    """`inspect_rows_req`: rows read straight from one cache tier (never a read-through).

    HISTORY / STAGING cover `[start_day, end_day]`: `days` lists every day's state and `batch` merges only the
    rows of CACHED / STAGED days. LIVE carries one `publish_seq` per batch row; PREFIX carries its `cut_us`.
    """

    tier: DataSeriesTier
    source_id: SourceId | None = None
    symbol: Symbol
    period: ShortStr
    adjust_mode: AdjustMode = "NONE"
    start_day: TradingDay | None = None
    end_day: TradingDay | None = None
    days: Annotated[tuple[CachedDayMeta, ...], Meta(max_length=ROWS_DAYS_MAX)] = ()
    cut_us: Int64 | None = None
    batch: BarBatch
    publish_seqs: tuple[NonNegI64, ...] | None = None

    def __post_init__(self) -> None:
        if (self.batch.symbol, self.batch.period, self.batch.adjust_mode) != (
            self.symbol,
            self.period,
            self.adjust_mode,
        ):
            raise ValueError("batch symbol/period/adjust_mode must echo the view")
        ranged = self.tier in ("HISTORY", "STAGING")
        if ranged != (self.start_day is not None and self.end_day is not None):
            raise ValueError(f"{self.tier} rows {'need' if ranged else 'take no'} start_day/end_day")
        if ranged and self.start_day is not None and self.end_day is not None and self.start_day > self.end_day:
            raise ValueError("start_day is after end_day")
        if (self.tier == "LIVE") != (self.publish_seqs is not None):
            raise ValueError("publish_seqs are carried by LIVE rows only")
        if self.publish_seqs is not None and len(self.publish_seqs) != len(self.batch.sources):
            raise ValueError("one publish_seq per batch row")
        if (self.tier == "PREFIX") != (self.cut_us is not None):
            raise ValueError("cut_us is carried by PREFIX rows only")


class DataMaintCounts(QpStruct, frozen=True, kw_only=True):
    match: NonNegI64 = 0
    conflict: NonNegI64 = 0
    uncached: NonNegI64 = 0
    loaded: NonNegI64 = 0
    already: NonNegI64 = 0
    not_cached_guard: NonNegI64 = 0
    unavailable: NonNegI64 = 0


class DataMaintDayView(QpStruct, frozen=True, kw_only=True):
    day: TradingDay
    outcome: DataMaintOutcome
    code: ShortStr | None = None
    cached_digest: Hex8 | None = None
    upstream_digest: Hex8 | None = None
    rows: NonNegI64 | None = None


def tally_outcomes(days: tuple[DataMaintDayView, ...]) -> DataMaintCounts:
    counts = {o: 0 for o in ("MATCH", "CONFLICT", "UNCACHED", "LOADED", "ALREADY", "NOT_CACHED_GUARD", "UNAVAILABLE")}
    for d in days:
        counts[d.outcome] += 1
    return DataMaintCounts(**{k.lower(): v for k, v in counts.items()})


class DataMaintResultView(QpStruct, frozen=True, kw_only=True):
    """Per-day result of one data_maint operation, kept by qp-data in a bounded ring keyed by `op_id`."""

    op_id: DataMaintOpId
    op: DataMaintOp
    state: DataMaintState
    source_id: SourceId
    symbol: Symbol
    period: BarPeriod
    adjust_mode: DataMaintAdjustMode
    start_day: TradingDay
    end_day: TradingDay
    anchor_day: TradingDay | None = None
    days: Annotated[tuple[DataMaintDayView, ...], Meta(max_length=BLOCKS_PAGE_MAX)] = ()
    counts: DataMaintCounts = DataMaintCounts()
    code: ShortStr | None = None
    summary: ShortStr | None = None
    started_us: Int64
    finished_us: Int64 | None = None

    def __post_init__(self) -> None:
        if self.start_day > self.end_day:
            raise ValueError("start_day is after end_day")
        if (self.adjust_mode == "FRONT_RATIO") != (self.anchor_day is not None):
            raise ValueError("anchor_day is carried by FRONT_RATIO results only")
        allowed = _OUTCOMES_BY_OP[self.op]
        if any(d.outcome not in allowed for d in self.days):
            raise ValueError(f"{self.op} produces only {sorted(allowed)}")
        if any(not self.start_day <= d.day <= self.end_day for d in self.days):
            raise ValueError("every day must lie inside [start_day, end_day]")
        if self.counts != tally_outcomes(self.days):
            raise ValueError("counts must tally the per-day outcomes")
        if (self.state == "RUNNING") != (self.finished_us is None):
            raise ValueError("finished_us is set exactly when the operation is no longer RUNNING")
