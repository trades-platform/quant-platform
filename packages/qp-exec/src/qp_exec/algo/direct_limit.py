"""DirectLimit execution algorithm — M1 default, single active slice (doc/03 §4.2)."""

from __future__ import annotations

from collections.abc import Sequence

from qp_contracts.algo import AlgoAction, AlgoContext, SliceEvent, remaining_qty
from qp_contracts.enums import PriceType
from qp_contracts.model.market import Quote
from qp_contracts.model.target import DirectLimitParams
from qp_exec.algo._pricing import compute_guarded_price_e4, round_slice_qty


class DirectLimitAlgo:
    """Emit at most one active limit slice at a time; sequential when capped by max_slice_qty."""

    name: str = "DirectLimit"

    def __init__(self) -> None:
        self._active_cid: str | None = None
        self._last_quote: Quote | None = None

    def _try_emit(self, ctx: AlgoContext, quote: Quote | None) -> list[AlgoAction]:
        rem = remaining_qty(ctx)
        busy = ctx.in_flight_qty > 0 or ctx.unsettled_fill_qty > 0 or ctx.unknown_qty > 0
        if rem == 0:
            return [] if busy else [AlgoAction(kind="FINISH", reason="filled")]
        if busy or ctx.open_slots_left < 1:
            return []
        params = ctx.params
        if not isinstance(params, DirectLimitParams):
            raise TypeError(f"DirectLimitAlgo requires DirectLimitParams, got {type(params).__name__}")
        px = compute_guarded_price_e4(ctx, quote, params.price_anchor, params.offset_ticks)
        if px is None:
            return []
        cap = params.max_slice_qty if params.max_slice_qty is not None else rem
        qty = round_slice_qty(ctx, min(rem, cap))
        if qty <= 0:
            return [AlgoAction(kind="FINISH", reason="below_lot")]
        return [AlgoAction(kind="EMIT_SLICE", qty=qty, price_type=PriceType.LIMIT, price_e4=px)]

    def on_start(self, ctx: AlgoContext) -> Sequence[AlgoAction]:
        return self._try_emit(ctx, self._last_quote)

    def on_quote(self, ctx: AlgoContext, quote: Quote) -> Sequence[AlgoAction]:
        self._last_quote = quote
        return self._try_emit(ctx, quote)

    def on_timer(self, ctx: AlgoContext, now_us: int) -> Sequence[AlgoAction]:
        if now_us >= ctx.abs_deadline_us:
            if self._active_cid is not None:
                return [AlgoAction(kind="CANCEL_SLICE", slice_cid=self._active_cid, cancel_priority=1, reason="ttl")]
            return [AlgoAction(kind="FINISH", reason="ttl_expired")]
        return self._try_emit(ctx, self._last_quote)

    def on_slice_update(self, ctx: AlgoContext, ev: SliceEvent) -> Sequence[AlgoAction]:
        if ev.state.is_terminal:
            if ev.slice_cid == self._active_cid:
                self._active_cid = None
            if not ev.reservation_released:
                return []
            return self._try_emit(ctx, self._last_quote)
        self._active_cid = ev.slice_cid
        return []

    def on_superseded(self, ctx: AlgoContext, new_target_qty: int) -> Sequence[AlgoAction]:
        _ = (ctx, new_target_qty)
        if self._active_cid is not None:
            return [AlgoAction(kind="CANCEL_SLICE", slice_cid=self._active_cid, cancel_priority=1, reason="superseded")]
        return [AlgoAction(kind="FINISH", reason="superseded")]
