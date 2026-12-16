"""TwapFixed execution algorithm — fixed-slot slicing with P2 rollover & catch-up cap (doc/03 §4.2)."""

from __future__ import annotations

from collections.abc import Sequence

from qp_contracts.algo import AlgoAction, AlgoContext, SliceEvent, remaining_qty
from qp_contracts.enums import PriceType
from qp_contracts.model.market import Quote
from qp_contracts.model.target import TwapFixedParams
from qp_exec.algo._pricing import compute_guarded_price_e4, round_slice_qty


class TwapFixedAlgo:
    """Divide parent_qty across `num_slices` evenly spaced slots over `duration_ms`."""

    name: str = "TwapFixed"

    def __init__(self) -> None:
        self._emitted_slot: int = -1
        self._active_cids: list[str] = []
        self._waiting_cancel: bool = False
        self._last_quote: Quote | None = None

    def _slot_index(self, ctx: AlgoContext, params: TwapFixedParams, now_us: int) -> tuple[int, int | None]:
        dur_us = params.duration_ms * 1000
        slot_us = max(1, dur_us // params.num_slices)
        elapsed = max(0, now_us - ctx.start_us)
        idx = min(params.num_slices - 1, elapsed // slot_us)
        next_wake = ctx.start_us + (idx + 1) * slot_us if idx + 1 < params.num_slices else None
        return idx, next_wake

    def _slot_qty(self, ctx: AlgoContext, params: TwapFixedParams, slot_idx: int) -> int:
        rem = remaining_qty(ctx)
        if rem <= 0:
            return 0
        cum_target = (ctx.parent_qty * (slot_idx + 1)) // params.num_slices
        committed = ctx.parent_qty - rem
        raw_need = max(0, cum_target - committed)
        base_slice = max(1, (ctx.parent_qty + params.num_slices - 1) // params.num_slices)
        cap = (base_slice * params.catch_up_cap_bp + 9_999) // 10_000
        return round_slice_qty(ctx, min(rem, raw_need, cap))

    def _step(self, ctx: AlgoContext, quote: Quote | None, now_us: int) -> list[AlgoAction]:
        params = ctx.params
        if not isinstance(params, TwapFixedParams):
            raise TypeError(f"TwapFixedAlgo requires TwapFixedParams, got {type(params).__name__}")
        if remaining_qty(ctx) == 0 and ctx.in_flight_qty == 0 and ctx.unsettled_fill_qty == 0:
            return [AlgoAction(kind="FINISH", reason="filled")]
        slot_idx, next_wake = self._slot_index(ctx, params, now_us)
        if self._waiting_cancel or slot_idx <= self._emitted_slot:
            return []
        if params.cancel_unfilled_prev and self._active_cids:
            self._waiting_cancel = True
            return [
                AlgoAction(kind="CANCEL_SLICE", slice_cid=cid, cancel_priority=2, reason="slot_roll")
                for cid in self._active_cids
            ]

        # Independently check order-slot capacity (>= 1) BEFORE share qty — never min(slots, shares).
        px = (
            compute_guarded_price_e4(ctx, quote, params.price_anchor, params.offset_ticks)
            if ctx.open_slots_left >= 1
            else None
        )
        if px is None:
            return []
        qty = self._slot_qty(ctx, params, slot_idx)
        actions: list[AlgoAction] = []
        if qty > 0:
            self._emitted_slot = slot_idx
            actions.append(AlgoAction(kind="EMIT_SLICE", qty=qty, price_type=PriceType.LIMIT, price_e4=px))
        if next_wake is not None and next_wake < ctx.abs_deadline_us:
            actions.append(AlgoAction(kind="SCHEDULE_WAKEUP", wakeup_at_us=next_wake))
        return actions

    def on_start(self, ctx: AlgoContext) -> Sequence[AlgoAction]:
        return self._step(ctx, self._last_quote, ctx.now_us)

    def on_quote(self, ctx: AlgoContext, quote: Quote) -> Sequence[AlgoAction]:
        self._last_quote = quote
        return self._step(ctx, quote, ctx.now_us)

    def on_timer(self, ctx: AlgoContext, now_us: int) -> Sequence[AlgoAction]:
        if now_us >= ctx.abs_deadline_us:
            if self._active_cids:
                return [
                    AlgoAction(kind="CANCEL_SLICE", slice_cid=cid, cancel_priority=1, reason="ttl")
                    for cid in self._active_cids
                ]
            return [AlgoAction(kind="FINISH", reason="ttl_expired")]
        return self._step(ctx, self._last_quote, now_us)

    def on_slice_update(self, ctx: AlgoContext, ev: SliceEvent) -> Sequence[AlgoAction]:
        if ev.state.is_terminal:
            if ev.slice_cid in self._active_cids:
                self._active_cids.remove(ev.slice_cid)
            if not ev.reservation_released:
                return []
            if not self._active_cids:
                self._waiting_cancel = False
            return self._step(ctx, self._last_quote, ctx.now_us)
        if ev.slice_cid not in self._active_cids:
            self._active_cids.append(ev.slice_cid)
        return []

    def on_superseded(self, ctx: AlgoContext, new_target_qty: int) -> Sequence[AlgoAction]:
        _ = (ctx, new_target_qty)
        if self._active_cids:
            return [
                AlgoAction(kind="CANCEL_SLICE", slice_cid=cid, cancel_priority=1, reason="superseded")
                for cid in self._active_cids
            ]
        return [AlgoAction(kind="FINISH", reason="superseded")]
