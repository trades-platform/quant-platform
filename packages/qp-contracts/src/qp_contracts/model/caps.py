"""BrokerCaps (zero-float integer rates), DataCaps, and Visibility DTOs (doc/02 §6.1)."""

from __future__ import annotations

from typing import Literal

from qp_contracts.enums import InstrumentClass, OrderBiz, PriceType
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


class DataCaps(QpStruct, frozen=True, kw_only=True):
    """In-process market data source capability declaration."""

    source_id: SourceId
    roles: frozenset[Literal["SIGNAL", "REFERENCE"]]
    heavy_gate: bool
    max_symbols_per_call: PosI64
    has_native_seq: bool = False
    supports_tick_history: bool = False
    supports_download: bool = False


class Visibility(QpStruct, frozen=True, kw_only=True):
    observe_all: bool
    external_orders: Literal["FULL", "PARTIAL", "NONE"]
    unlinked_fills: Literal["VISIBLE", "HIDDEN_IN_STREAM"]
