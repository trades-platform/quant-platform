"""LimitWithChase execution algorithm — P3 cancel-and-wait reprice (doc/03 §4.2)."""

from __future__ import annotations

from collections.abc import Sequence

from qp_contracts.algo import AlgoAction, AlgoContext, SliceEvent, remaining_qty
from qp_contracts.enums import PriceType, Side
from qp_contracts.model.market import Quote
from qp_contracts.model.target import LimitWithChaseParams
from qp_contracts.money import apply_slippage_buy_e4, apply_slippage_sell_e4
from qp_exec.algo._pricing import compute_guarded_price_e4, round_slice_qty


def worst_buy_reserve_price_e4(ctx: AlgoContext) -> int:
    """Worst reachable buy price for upfront reservation: min(limit_px_e4, up_limit_e4)."""
    if ctx.limit_px_e4 is not None:
        return min(ctx.limit_px_e4, ctx.up_limit_e4)
    return ctx.up_limit_e4


class LimitWithChaseAlgo:
    """Limit order with P3 chase repricing; strictly waits for terminal + released reserve before re-placing."""

    name: str = "LimitWithChase"

    def __init__(self) -> None:
        self._active_cid: str | None = None
        self._active_px_e4: int | None = None
        self._init_px_e4: int | None = None
        self._last_place_us: int = 0
        self._chase_count: int = 0
        self._waiting_cancel: bool = False
        self._pending_reprice_px: int | None = None
        self._last_quote: Quote | None = None

    def _emit_at(self, ctx: AlgoContext, px_e4: int) -> list[AlgoAction]:
        if ctx.open_slots_left < 1:
            return []
        qty = round_slice_qty(ctx, remaining_qty(ctx))
        if qty <= 0:
            return [AlgoAction(kind="FINISH", reason="below_lot")]
        if self._init_px_e4 is None:
            self._init_px_e4 = px_e4
        self._active_px_e4 = px_e4
        self._last_place_us = ctx.now_us
        return [AlgoAction(kind="EMIT_SLICE", qty=qty, price_type=PriceType.LIMIT, price_e4=px_e4)]

    def _next_chase_price(self, ctx: AlgoContext, params: LimitWithChaseParams, quote: Quote) -> int | None:
        if self._active_px_e4 is None or self._init_px_e4 is None:
            return None
        market_px = compute_guarded_price_e4(ctx, quote, "OWN_BEST", 0)
        if market_px is None:
            return None
        drift = (market_px - self._active_px_e4) if ctx.side is Side.BUY else (self._active_px_e4 - market_px)
        if drift < params.trigger_ticks * ctx.tick_e4:
            return None

        step = params.chase_step_ticks * ctx.tick_e4
        cand = (self._active_px_e4 + step) if ctx.side is Side.BUY else (self._active_px_e4 - step)
        if ctx.side is Side.BUY:
            slip_cap = apply_slippage_buy_e4(self._init_px_e4, params.max_slippage_bp)
            upper = min(ctx.up_limit_e4, slip_cap)
            if ctx.limit_px_e4 is not None:
                upper = min(upper, ctx.limit_px_e4)
            cand = min(cand, (upper // ctx.tick_e4) * ctx.tick_e4)
            return cand if cand > self._active_px_e4 and cand >= ctx.down_limit_e4 else None

        slip_floor = apply_slippage_sell_e4(self._init_px_e4, params.max_slippage_bp)
        lower = max(ctx.down_limit_e4, slip_floor)
        if ctx.limit_px_e4 is not None:
            lower = max(lower, ctx.limit_px_e4)
        cand = max(cand, ((lower + ctx.tick_e4 - 1) // ctx.tick_e4) * ctx.tick_e4)
        return cand if cand < self._active_px_e4 and cand <= ctx.up_limit_e4 else None

    def _evaluate(self, ctx: AlgoContext, quote: Quote | None, now_us: int) -> list[AlgoAction]:
        params = ctx.params
        if not isinstance(params, LimitWithChaseParams):
            raise TypeError(f"LimitWithChaseAlgo requires LimitWithChaseParams, got {type(params).__name__}")
        if remaining_qty(ctx) == 0 and ctx.in_flight_qty == 0 and ctx.unsettled_fill_qty == 0:
            return [AlgoAction(kind="FINISH", reason="filled")]
        if self._waiting_cancel or ctx.unsettled_fill_qty > 0 or ctx.unknown_qty > 0:
            return []

        if self._active_cid is None and ctx.in_flight_qty == 0:
            if self._pending_reprice_px is not None:
                px = self._pending_reprice_px
                self._pending_reprice_px = None
                return self._emit_at(ctx, px)
            init_px = compute_guarded_price_e4(ctx, quote, "OWN_BEST", params.init_offset_ticks)
            return [] if init_px is None else self._emit_at(ctx, init_px)

        if (
            self._active_cid is not None
            and quote is not None
            and self._chase_count < params.max_chase_times
            and now_us - self._last_place_us >= params.reprice_interval_ms * 1000
        ):
            nxt = self._next_chase_price(ctx, params, quote)
            if nxt is not None:
                self._waiting_cancel = True
                self._pending_reprice_px = nxt
                return [
                    AlgoAction(
                        kind="CANCEL_SLICE",
                        slice_cid=self._active_cid,
                        cancel_priority=3,
                        reason="chase_reprice",
                    )
                ]
        return []

    def on_start(self, ctx: AlgoContext) -> Sequence[AlgoAction]:
        return self._evaluate(ctx, self._last_quote, ctx.now_us)

    def on_quote(self, ctx: AlgoContext, quote: Quote) -> Sequence[AlgoAction]:
        self._last_quote = quote
        return self._evaluate(ctx, quote, ctx.now_us)

    def on_timer(self, ctx: AlgoContext, now_us: int) -> Sequence[AlgoAction]:
        if now_us >= ctx.abs_deadline_us:
            if self._active_cid is not None:
                return [AlgoAction(kind="CANCEL_SLICE", slice_cid=self._active_cid, cancel_priority=1, reason="ttl")]
            return [AlgoAction(kind="FINISH", reason="ttl_expired")]
        return self._evaluate(ctx, self._last_quote, now_us)

    def on_slice_update(self, ctx: AlgoContext, ev: SliceEvent) -> Sequence[AlgoAction]:
        if ev.state.is_terminal:
            if ev.slice_cid == self._active_cid:
                self._active_cid = None
                self._active_px_e4 = None
            # Strictly wait for reservation release and settled fills before re-placing!
            if not ev.reservation_released or ctx.unsettled_fill_qty > 0:
                return []
            if self._waiting_cancel:
                self._waiting_cancel = False
                self._chase_count += 1
            return self._evaluate(ctx, self._last_quote, ctx.now_us)
        self._active_cid = ev.slice_cid
        return []

    def on_superseded(self, ctx: AlgoContext, new_target_qty: int) -> Sequence[AlgoAction]:
        _ = (ctx, new_target_qty)
        if self._active_cid is not None:
            return [AlgoAction(kind="CANCEL_SLICE", slice_cid=self._active_cid, cancel_priority=1, reason="superseded")]
        return [AlgoAction(kind="FINISH", reason="superseded")]
