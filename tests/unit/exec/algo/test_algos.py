"""Unit tests for DirectLimit, TwapFixed, LimitWithChase, and profile bounds (doc/03 §4.2)."""

from __future__ import annotations

from qp_contracts.algo import AlgoContext, SliceEvent
from qp_contracts.enums import OrderState, Side
from qp_contracts.model.market import Quote
from qp_contracts.model.target import (
    DirectLimitParams,
    ExecProfile,
    LimitWithChaseParams,
    ProfileBounds,
    TwapFixedParams,
)
from qp_exec.algo import (
    DirectLimitAlgo,
    LimitWithChaseAlgo,
    TwapFixedAlgo,
    create_algo,
    validate_profile_bounds,
    worst_buy_reserve_price_e4,
)


def _quote(bid: int, ask: int, now_us: int = 1000) -> Quote:
    return Quote(
        symbol="600519.SH",
        exch_ts_ms=now_us // 1000,
        recv_us=now_us,
        last_e4=bid,
        bid_px_e4=(bid,),
        ask_px_e4=(ask,),
        source="qmt",
        src_gen=1,
    )


def _ctx(
    profile: ExecProfile,
    *,
    side: Side = Side.BUY,
    parent_qty: int = 1000,
    filled: int = 0,
    inflight: int = 0,
    unsettled: int = 0,
    slots: int = 5,
    limit_px_e4: int | None = 100_500,
    now_us: int = 1_000_000,
) -> AlgoContext:
    return AlgoContext(
        parent_id="p1",
        account_id="a1",
        symbol="600519.SH",
        side=side,
        params=profile.params,
        profile=profile,
        parent_qty=parent_qty,
        filled_qty=filled,
        in_flight_qty=inflight,
        unsettled_fill_qty=unsettled,
        unknown_qty=0,
        open_slots_left=slots,
        lot=100,
        tick_e4=100,
        limit_px_e4=limit_px_e4,
        up_limit_e4=110_000,
        down_limit_e4=90_000,
        start_us=1_000_000,
        abs_deadline_us=600_000_000,
        now_us=now_us,
    )


def test_direct_limit_clamp_wait_and_sequential_max_slice() -> None:
    prof_clamp = ExecProfile(
        name="dl",
        params=DirectLimitParams(price_anchor="COUNTER_BEST", offset_ticks=10, max_slice_qty=400),
        price_guard_mode="CLAMP",
    )
    algo = DirectLimitAlgo()
    # ask=100_100 + 10*100 = 101_100 > limit_px_e4=100_500 -> CLAMP to 100_500, qty capped to 400
    acts = algo.on_quote(_ctx(prof_clamp), _quote(100_000, 100_100))
    assert len(acts) == 1 and acts[0].kind == "EMIT_SLICE" and acts[0].price_e4 == 100_500 and acts[0].qty == 400

    # Under WAIT mode, out-of-guard price waits (no slice)
    prof_wait = ExecProfile(
        name="dlw",
        params=DirectLimitParams(price_anchor="COUNTER_BEST", offset_ticks=10),
        price_guard_mode="WAIT",
    )
    assert DirectLimitAlgo().on_quote(_ctx(prof_wait), _quote(100_000, 100_100)) == []

    # While slice 1 is active, no second slice is emitted; once terminal + released, emits next 400
    algo.on_slice_update(
        _ctx(prof_clamp, inflight=400),
        SliceEvent(
            slice_cid="20260401:1:000001",
            state=OrderState.ACCEPTED,
            filled_qty=0,
            open_qty=400,
            reservation_released=False,
            ts_us=10,
        ),
    )
    assert algo.on_quote(_ctx(prof_clamp, inflight=400), _quote(100_000, 100_100)) == []
    # Terminal but reservation NOT released yet -> still waits!
    assert (
        algo.on_slice_update(
            _ctx(prof_clamp, filled=400, unsettled=400),
            SliceEvent(
                slice_cid="20260401:1:000001",
                state=OrderState.FILLED,
                filled_qty=400,
                open_qty=0,
                reservation_released=False,
                ts_us=20,
            ),
        )
        == []
    )
    # Released -> emits next 400
    next_acts = algo.on_slice_update(
        _ctx(prof_clamp, filled=400),
        SliceEvent(
            slice_cid="20260401:1:000001",
            state=OrderState.FILLED,
            filled_qty=400,
            open_qty=0,
            reservation_released=True,
            ts_us=30,
        ),
    )
    assert len(next_acts) == 1 and next_acts[0].kind == "EMIT_SLICE" and next_acts[0].qty == 400


def test_twap_fixed_slots_p2_rollover_and_independent_slot_check() -> None:
    prof = ExecProfile(
        name="twap",
        params=TwapFixedParams(duration_ms=20_000, num_slices=2, catch_up_cap_bp=15000, cancel_unfilled_prev=True),
    )
    algo = TwapFixedAlgo()
    acts0 = algo.on_quote(_ctx(prof, parent_qty=1000, now_us=1_000_000), _quote(100_000, 100_100))
    assert any(a.kind == "EMIT_SLICE" and a.qty == 500 for a in acts0)
    assert any(a.kind == "SCHEDULE_WAKEUP" for a in acts0)

    # Register active slice, jump to slot 1 -> must emit P2 CANCEL_SLICE and wait for release
    algo.on_slice_update(
        _ctx(prof, inflight=500, now_us=2_000_000),
        SliceEvent(
            slice_cid="20260401:1:000001",
            state=OrderState.ACCEPTED,
            filled_qty=0,
            open_qty=500,
            reservation_released=False,
            ts_us=2_000_000,
        ),
    )
    acts1 = algo.on_timer(_ctx(prof, inflight=500, now_us=12_000_000), 12_000_000)
    assert len(acts1) == 1 and acts1[0].kind == "CANCEL_SLICE" and acts1[0].cancel_priority == 2

    # Once cancelled & released, emits catch-up capped at 500 * 1.5 = 750 -> floored to lot = 700
    acts2 = algo.on_slice_update(
        _ctx(prof, filled=0, inflight=0, now_us=12_500_000),
        SliceEvent(
            slice_cid="20260401:1:000001",
            state=OrderState.CANCELLED,
            filled_qty=0,
            open_qty=0,
            reservation_released=True,
            ts_us=12_500_000,
        ),
    )
    assert len(acts2) == 1 and acts2[0].kind == "EMIT_SLICE" and acts2[0].qty == 700

    # cancel_unfilled_prev=False: open_slots_left=1 allows emitting 500 shares (never min(slots, shares)!)
    prof_keep = ExecProfile(
        name="twap2",
        params=TwapFixedParams(duration_ms=20_000, num_slices=2, cancel_unfilled_prev=False),
    )
    a_keep = create_algo(prof_keep.params)
    acts_k = a_keep.on_quote(_ctx(prof_keep, parent_qty=1000, slots=1), _quote(100_000, 100_100))
    assert any(a.kind == "EMIT_SLICE" and a.qty == 500 for a in acts_k)
    assert (
        create_algo(prof_keep.params).on_quote(_ctx(prof_keep, parent_qty=1000, slots=0), _quote(100_000, 100_100))
        == []
    )


def test_limit_with_chase_p3_waits_for_terminal_and_reserve_release() -> None:
    prof = ExecProfile(
        name="chase",
        params=LimitWithChaseParams(
            init_offset_ticks=0,
            reprice_interval_ms=3000,
            trigger_ticks=2,
            chase_step_ticks=1,
            max_chase_times=2,
            max_slippage_bp=50,
        ),
    )
    assert worst_buy_reserve_price_e4(_ctx(prof, limit_px_e4=105_000)) == 105_000
    assert worst_buy_reserve_price_e4(_ctx(prof, limit_px_e4=None)) == 110_000

    algo = LimitWithChaseAlgo()
    acts0 = algo.on_quote(_ctx(prof, parent_qty=500, limit_px_e4=105_000, now_us=1_000_000), _quote(100_000, 100_100))
    assert len(acts0) == 1 and acts0[0].kind == "EMIT_SLICE" and acts0[0].price_e4 == 100_000
    algo.on_slice_update(
        _ctx(prof, parent_qty=500, inflight=500, now_us=1_100_000),
        SliceEvent(
            slice_cid="20260401:1:000001",
            state=OrderState.ACCEPTED,
            filled_qty=0,
            open_qty=500,
            reservation_released=False,
            ts_us=1_100_000,
        ),
    )

    # Before 3000ms interval: no chase
    assert algo.on_quote(_ctx(prof, parent_qty=500, inflight=500, now_us=3_000_000), _quote(100_300, 100_400)) == []
    # At >= 3000ms and drift >= 2 ticks: emits P3 CANCEL_SLICE
    acts_c = algo.on_quote(_ctx(prof, parent_qty=500, inflight=500, now_us=4_500_000), _quote(100_300, 100_400))
    assert len(acts_c) == 1 and acts_c[0].kind == "CANCEL_SLICE" and acts_c[0].cancel_priority == 3

    # While waiting cancel (unsettled or not released): MUST NOT re-place!
    assert algo.on_quote(_ctx(prof, parent_qty=500, inflight=500, now_us=5_000_000), _quote(100_400, 100_500)) == []
    assert (
        algo.on_slice_update(
            _ctx(prof, parent_qty=500, filled=100, unsettled=100, now_us=5_100_000),
            SliceEvent(
                slice_cid="20260401:1:000001",
                state=OrderState.CANCELLED,
                filled_qty=100,
                open_qty=0,
                reservation_released=False,
                ts_us=5_100_000,
            ),
        )
        == []
    )

    # After terminal + reservation_released + unsettled == 0: re-places remaining 400 at 100_100 (+1 tick)!
    acts_r = algo.on_slice_update(
        _ctx(prof, parent_qty=500, filled=100, unsettled=0, now_us=5_200_000),
        SliceEvent(
            slice_cid="20260401:1:000001",
            state=OrderState.CANCELLED,
            filled_qty=100,
            open_qty=0,
            reservation_released=True,
            ts_us=5_200_000,
        ),
    )
    assert (
        len(acts_r) == 1 and acts_r[0].kind == "EMIT_SLICE" and acts_r[0].price_e4 == 100_100 and acts_r[0].qty == 400
    )


def test_validate_profile_bounds_no_auto_downgrade() -> None:
    allowed = {"dl": ProfileBounds(algo="DirectLimit", min_offset_ticks=-2, max_offset_ticks=2, max_slice_qty_cap=500)}
    ok_p = ExecProfile(name="dl", params=DirectLimitParams(offset_ticks=1, max_slice_qty=500))
    assert validate_profile_bounds(ok_p, allowed) is None
    assert validate_profile_bounds(ExecProfile(name="unknown", params=DirectLimitParams()), allowed) is not None
    assert (
        validate_profile_bounds(ExecProfile(name="dl", params=DirectLimitParams(offset_ticks=5)), allowed) is not None
    )
    assert (
        validate_profile_bounds(ExecProfile(name="dl", params=DirectLimitParams(max_slice_qty=600)), allowed)
        is not None
    )
