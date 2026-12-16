"""Pure integer pricing, guardrail clamping, and lot-rounding helpers for ExecAlgo plugins."""

from __future__ import annotations

from qp_contracts.algo import AlgoContext, remaining_qty
from qp_contracts.enums import PriceAnchor, Side
from qp_contracts.model.market import Quote


def anchor_price_e4(ctx: AlgoContext, quote: Quote | None, anchor: PriceAnchor) -> int | None:
    """Resolve the raw anchor price in _e4 from LIMIT / OWN_BEST / COUNTER_BEST."""
    if anchor == "LIMIT":
        return ctx.limit_px_e4
    if quote is None or quote.stale:
        return None
    if anchor == "OWN_BEST":
        book = quote.bid_px_e4 if ctx.side is Side.BUY else quote.ask_px_e4
        return book[0] if book else quote.last_e4
    # COUNTER_BEST
    book = quote.ask_px_e4 if ctx.side is Side.BUY else quote.bid_px_e4
    return book[0] if book else quote.last_e4


def _align_inward(px_e4: int, tick_e4: int, side: Side) -> int:
    if px_e4 % tick_e4 == 0:
        return px_e4
    if side is Side.BUY:
        return (px_e4 // tick_e4) * tick_e4
    return ((px_e4 + tick_e4 - 1) // tick_e4) * tick_e4


def compute_guarded_price_e4(
    ctx: AlgoContext,
    quote: Quote | None,
    anchor: PriceAnchor,
    offset_ticks: int,
) -> int | None:
    """Apply signed tick offset and enforce limit_px_e4 + exchange limit cage under CLAMP/WAIT."""
    base = anchor_price_e4(ctx, quote, anchor)
    if base is None or base <= 0:
        return None
    signed = offset_ticks if ctx.side is Side.BUY else -offset_ticks
    raw_px = base + signed * ctx.tick_e4

    low = ctx.down_limit_e4
    high = ctx.up_limit_e4
    if ctx.limit_px_e4 is not None:
        if ctx.side is Side.BUY:
            high = min(high, ctx.limit_px_e4)
        else:
            low = max(low, ctx.limit_px_e4)
    if low > high:
        return None

    aligned = _align_inward(raw_px, ctx.tick_e4, ctx.side)
    if low <= aligned <= high:
        return aligned
    if ctx.profile.price_guard_mode == "WAIT":
        return None
    clamped = min(max(aligned, low), high)
    clamped = _align_inward(clamped, ctx.tick_e4, ctx.side)
    return clamped if low <= clamped <= high else None


def round_slice_qty(ctx: AlgoContext, raw_qty: int) -> int:
    """Floor slice qty to lot, permitting odd-lot final liquidation on SELL."""
    rem = remaining_qty(ctx)
    capped = min(raw_qty, rem)
    if capped <= 0:
        return 0
    if ctx.side is Side.SELL and capped == rem:
        return capped
    return (capped // ctx.lot) * ctx.lot
