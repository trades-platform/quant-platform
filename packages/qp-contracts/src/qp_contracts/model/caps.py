"""BrokerCaps (zero-float integer rates), DataCaps, and Visibility DTOs (doc/02 §6.1)."""

from __future__ import annotations

from typing import Literal, get_args

from qp_contracts.enums import AdjustMode, BarPeriod, InstrumentClass, OrderBiz, PriceType
from qp_contracts.ids import NonNegI64, PosI64, SourceId
from qp_contracts.model.base import QpStruct


class BrokerCaps(QpStruct, frozen=True, kw_only=True):
    """In-process broker capability declaration (frozenset fields sorted before wire export)."""

    biz: frozenset[OrderBiz]
    price_types: frozenset[PriceType]
    markets: frozenset[Literal["SH", "SZ"]]
    instrument_classes: frozenset[InstrumentClass]
    repay_amount_unit_e4: Literal[100, 10000] | None
    lookup_by_cid: Literal["NATIVE", "SCAN", "NONE"]
    stream_replay: bool
    snapshot_watermark: bool
    debts_observed_at: bool
    empty_list_watermark: bool
    session_bound_send: Literal["VERIFIED", "UNVERIFIED"]
    auth_metadata_before_replay: Literal["VERIFIED", "UNVERIFIED"]
    external_order_visibility: Literal["FULL", "PARTIAL", "NONE"]
    orders_per_min: PosI64
    cancels_per_min: PosI64
    cancel_propagation_ms: NonNegI64
    cancel_all_idempotent: bool = False


_BAR_PERIOD_ORDER: dict[str, int] = {p: i for i, p in enumerate(get_args(BarPeriod))}


class DataCaps(QpStruct, frozen=True, kw_only=True):
    """In-process market data source capability declaration.

    History capabilities default closed and are opened per source only after verification:
    - `native_bar_periods`: periods `history()` serves natively with `bar_windows` boundaries.
    - `rollup_pairs`: explicit `(target, child)` same-day history rollups; never inferred from native children,
      at most one per target, child strictly shorter than target.
    - `stable_final_history`: finalised history never changes (admission rule of the history layer).
    - `supported_adjust_modes`: served modes; reads are further capped by `M1_ADJUST_MODES`.
    Any wrapper re-building DataCaps must carry all four fields through.
    """

    source_id: SourceId
    roles: frozenset[Literal["SIGNAL", "REFERENCE"]]
    heavy_gate: bool
    max_symbols_per_call: PosI64
    has_native_seq: bool = False
    supports_tick_history: bool = False
    supports_download: bool = False
    native_bar_periods: frozenset[BarPeriod] = frozenset()
    rollup_pairs: frozenset[tuple[BarPeriod, BarPeriod]] = frozenset()
    stable_final_history: bool = False
    supported_adjust_modes: frozenset[AdjustMode] = frozenset({"NONE"})

    def __post_init__(self) -> None:
        targets: set[str] = set()
        for target, child in sorted(self.rollup_pairs):
            if target not in _BAR_PERIOD_ORDER or child not in _BAR_PERIOD_ORDER:
                raise ValueError(f"rollup pair ({target!r}, {child!r}) uses an unknown bar period")
            if _BAR_PERIOD_ORDER[child] >= _BAR_PERIOD_ORDER[target]:
                raise ValueError(f"rollup pair ({target!r}, {child!r}): child must be shorter than target")
            if target in targets:
                raise ValueError(f"rollup target {target!r} is licensed more than once")
            targets.add(target)
        if "NONE" not in self.supported_adjust_modes:
            raise ValueError("supported_adjust_modes must include 'NONE'")


class Visibility(QpStruct, frozen=True, kw_only=True):
    observe_all: bool
    external_orders: Literal["FULL", "PARTIAL", "NONE"]
    unlinked_fills: Literal["VISIBLE", "HIDDEN_IN_STREAM"]
