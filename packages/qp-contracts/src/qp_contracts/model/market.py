"""Market data, reference instrument, calendar, and DataStatusEvent DTOs (doc/02 §6.3, doc/05 §2)."""

from __future__ import annotations

from bisect import bisect_left
from typing import Literal

from qp_contracts.enums import AdjustMode, Derivation, InstrumentClass
from qp_contracts.ids import Int64, NonNegI64, PosI64, ShortStr, SourceId, Symbol, TradingDay
from qp_contracts.model.base import QpStruct


class Quote(QpStruct, frozen=True, kw_only=True):
    symbol: Symbol
    exch_ts_ms: Int64
    recv_us: Int64
    last_e4: NonNegI64 | None = None
    open_e4: NonNegI64 | None = None
    high_e4: NonNegI64 | None = None
    low_e4: NonNegI64 | None = None
    prev_close_e4: NonNegI64 | None = None
    volume: NonNegI64 | None = None
    amount_e4: NonNegI64 | None = None
    bid_px_e4: tuple[NonNegI64, ...] = ()
    bid_vol: tuple[NonNegI64, ...] = ()
    ask_px_e4: tuple[NonNegI64, ...] = ()
    ask_vol: tuple[NonNegI64, ...] = ()
    source: SourceId
    src_gen: NonNegI64
    src_seq: NonNegI64 | None = None
    ref_gen: NonNegI64 | None = None
    age_ms: NonNegI64 | None = None
    stale: bool = False
    source_changed: bool = False


class Bar(QpStruct, frozen=True, kw_only=True):
    symbol: Symbol
    period: ShortStr
    bar_start_us: Int64
    bar_end_us: Int64
    open_e4: PosI64
    high_e4: PosI64
    low_e4: PosI64
    close_e4: PosI64
    volume: NonNegI64
    amount_e4: NonNegI64
    source: SourceId
    src_gen: NonNegI64
    derivation: Derivation
    final: bool = True
    complete: bool = True
    source_changed: bool = False


class SourceSegment(QpStruct, frozen=True, kw_only=True):
    start_idx: NonNegI64
    end_idx: NonNegI64
    source: SourceId
    derivation: Derivation


_ANCHORED_ADJUST_MODES: frozenset[str] = frozenset({"FRONT", "FRONT_RATIO"})


class BarBatch(QpStruct, frozen=True, kw_only=True):
    """Columnar bar read result.

    `adjust_mode` echoes the requested mode. Front-adjusted batches (`FRONT` / `FRONT_RATIO`) must carry
    `anchor_day` = the read anchor trading day D whose basis the prices use; every other mode carries None.
    """

    symbol: Symbol
    period: ShortStr
    columns: dict[ShortStr, tuple[Int64, ...]]
    sources: tuple[SourceId, ...]
    derivations: tuple[Derivation, ...]
    segments: tuple[SourceSegment, ...]
    gaps: tuple[tuple[Int64, Int64], ...] = ()
    adjust_mode: AdjustMode = "NONE"
    anchor_day: TradingDay | None = None

    def __post_init__(self) -> None:
        anchored = self.adjust_mode in _ANCHORED_ADJUST_MODES
        if anchored and self.anchor_day is None:
            raise ValueError(f"BarBatch adjust_mode={self.adjust_mode} requires anchor_day")
        if not anchored and self.anchor_day is not None:
            raise ValueError(f"BarBatch adjust_mode={self.adjust_mode} must not carry anchor_day")


class TickBatch(QpStruct, frozen=True, kw_only=True):
    symbol: Symbol
    columns: dict[ShortStr, tuple[Int64, ...]]
    sources: tuple[SourceId, ...]
    segments: tuple[SourceSegment, ...]
    gaps: tuple[tuple[Int64, Int64], ...] = ()


class InstrumentMeta(QpStruct, frozen=True, kw_only=True):
    symbol: Symbol
    exchange: Literal["SH", "SZ"]
    inst_class: InstrumentClass
    tick_e4: PosI64 | None = None
    up_limit_e4: PosI64 | None = None
    down_limit_e4: PosI64 | None = None
    suspended: bool | None = None
    lot: PosI64 | None = None
    min_buy_qty: PosI64 | None = None
    t0: bool = False
    rule_ver: ShortStr = "rules/1"
    source: SourceId


class DataStatusEvent(QpStruct, frozen=True, kw_only=True):
    kind: Literal["SOURCE_CHANGED", "GAP", "STALE", "RECOVERED"]
    source: SourceId
    src_gen: NonNegI64
    ts_us: Int64
    symbols: tuple[Symbol, ...] = ()
    gap_start_us: Int64 | None = None
    gap_end_us: Int64 | None = None
    detail: ShortStr | None = None


class TradingCalendar(QpStruct, frozen=True, kw_only=True):
    market: Literal["CN_A", "SH", "SZ"]
    days: tuple[TradingDay, ...]

    def __post_init__(self) -> None:
        for idx in range(1, len(self.days)):
            if self.days[idx] <= self.days[idx - 1]:
                raise ValueError(f"TradingCalendar days must be strictly increasing at index {idx}")

    def is_trading_day(self, day: str) -> bool:
        pos = bisect_left(self.days, day)
        return pos < len(self.days) and self.days[pos] == day

    def next_day(self, day: str) -> TradingDay | None:
        pos = bisect_left(self.days, day)
        if pos < len(self.days) and self.days[pos] == day:
            pos += 1
        return self.days[pos] if pos < len(self.days) else None

    def prev_day(self, day: str) -> TradingDay | None:
        pos = bisect_left(self.days, day) - 1
        return self.days[pos] if pos >= 0 else None


class HistoryRequest(QpStruct, frozen=True, kw_only=True):
    """History read `start_us <= bar_start_us < end_us`. Non-NONE `adjust_mode` is only for the seven bar periods."""

    symbols: tuple[Symbol, ...]
    period: ShortStr
    start_us: Int64
    end_us: Int64
    adjust_mode: AdjustMode = "NONE"


class DividendFactor(QpStruct, frozen=True, kw_only=True):
    symbol: Symbol
    ex_date: TradingDay
    factor_e8: PosI64
    source: SourceId


class DownloadRequest(QpStruct, frozen=True, kw_only=True):
    symbols: tuple[Symbol, ...]
    period: ShortStr
    start_day: TradingDay
    end_day: TradingDay


class DownloadJob(QpStruct, frozen=True, kw_only=True):
    job_id: ShortStr
    state: Literal["QUEUED", "RUNNING", "DONE", "FAILED"]
    error: ShortStr | None = None
