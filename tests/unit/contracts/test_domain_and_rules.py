"""Unit tests for ids, money, rules, algo, lifecycle, and strategy_api."""

from __future__ import annotations

from decimal import Decimal

import msgspec
import pytest

from qp_contracts.algo import AlgoContext, remaining_qty
from qp_contracts.enums import (
    AccountType,
    BizGroup,
    ExecLifecycleState,
    InstrumentClass,
    OrderBiz,
    PauseKind,
    PriceType,
    RiskClass,
    Side,
)
from qp_contracts.ids import (
    INT64_MAX,
    INT64_MIN,
    format_cancel_key,
    format_cid,
    is_valid,
    parse_client_key,
)
from qp_contracts.lifecycle import ShutdownDrainCheck, decide_drain_commit, plan_cold_start
from qp_contracts.model.market import InstrumentMeta
from qp_contracts.model.order import OrderRequest
from qp_contracts.model.target import (
    DirectLimitParams,
    ExecProfile,
    StrategyTarget,
    TargetLeg,
)
from qp_contracts.money import (
    CENT_E4,
    E4,
    E8,
    MAX_VALID_LIMIT_PRICE_E4,
    MoneyError,
    apply_slippage_buy_e4,
    apply_slippage_sell_e4,
    avg_price_e4,
    ceil_to_cent_e4,
    is_tick_aligned,
    notional_e4,
    ratio_bp,
    round_half_up_cent_e4,
    to_e4,
    trunc_div,
)
from qp_contracts.rules import (
    FeeComponent,
    FeeSchedule,
    PriceCheck,
    RuleError,
    biz_risk_class,
    biz_side,
    check_buy_qty,
    check_limit_price,
    check_order_request,
    check_order_tags,
    check_sell_qty,
    check_target_structure,
    classify_symbol,
    fee_est_e4,
    fee_upper_bound_e4,
    limits_valid,
    notional_to_shares,
    reference_block,
    resolve_biz,
    round_buy_qty,
    t1_applies,
    validate_price_fields,
    weight_to_shares,
)
from qp_contracts.strategy_api import MAX_PARAMS_BYTES, params_json_schema, validate_strategy_params


def test_ids_strict_ascii_and_client_keys() -> None:
    assert is_valid("symbol", "600519.SH")
    assert not is_valid("symbol", "600519.SH\n")
    assert not is_valid("symbol", "430047.BJ")
    assert not is_valid("short_str", "ok\x00bad")
    assert not is_valid("short_str", "ok\x7fbad")
    assert not is_valid("strategy_id", 123)
    assert is_valid("hex16", "0123456789abcdef" * 2)
    assert not is_valid("hex16", "0123456789abcdef")
    assert is_valid("run_id", "1:1")
    assert not is_valid("run_id", "0:1")

    cid = format_cid("20260401", 1, 42)
    ck = format_cancel_key("20260401", 1, 42)
    assert cid == "20260401:1:000042"
    assert ck == "c:20260401:1:000042"
    assert parse_client_key(cid) == ("cid", "20260401", 1, 42)
    assert parse_client_key(ck) == ("cancel", "20260401", 1, 42)

    with pytest.raises(ValueError, match="actor_no"):
        format_cid("20260401", 0, 1)
    with pytest.raises(ValueError, match="actor_no"):
        format_cid("20260401", True, 1)
    with pytest.raises(ValueError, match="seq"):
        format_cid("20260401", 1, 0)
    with pytest.raises(ValueError, match="unrecognized"):
        parse_client_key("20260401:0:000001")


def test_money_conversion_and_arithmetic() -> None:
    assert to_e4("12.3456") == 123_456
    assert to_e4("0.00000") == 0
    assert to_e4(Decimal("-0.0001")) == -1
    assert to_e4("922337203685477.5807") == INT64_MAX
    assert to_e4("-922337203685477.5808") == INT64_MIN

    for bad, kind in [
        (12.34, "TYPE"),
        (True, "TYPE"),
        ("abc", "INVALID"),
        ("NaN", "NON_FINITE"),
        ("Infinity", "NON_FINITE"),
        ("1.23456", "PRECISION"),
        ("922337203685477.5808", "RANGE"),
    ]:
        with pytest.raises(MoneyError) as exc_info:
            to_e4(bad)  # type: ignore[arg-type]
        assert exc_info.value.kind == kind

    assert notional_e4(100_000, 300) == 30_000_000
    assert avg_price_e4(100_001, 2) == 50_001
    assert avg_price_e4(-100_001, 2) == -50_001
    assert avg_price_e4(100_000, 0) is None
    assert is_tick_aligned(100_000, 100)
    assert not is_tick_aligned(100_050, 100)
    assert apply_slippage_buy_e4(100_000, 15) == 100_150
    assert apply_slippage_sell_e4(100_000, 15) == 99_850
    assert ratio_bp(1, 20_000) == 1
    assert ratio_bp(-1, 20_000) == -1
    assert ratio_bp(1, 0) is None
    assert ceil_to_cent_e4(1, E8) == CENT_E4
    assert round_half_up_cent_e4(49 * E8, E8) == 0
    assert round_half_up_cent_e4(50 * E8, E8) == CENT_E4
    assert trunc_div(-7, 2) == -3
    with pytest.raises(ZeroDivisionError):
        trunc_div(1, 0)


def test_rules_lots_limits_price_matrix_and_biz() -> None:
    assert classify_symbol("688981.SH") is InstrumentClass.STAR
    assert classify_symbol("688981.SH", overrides={"688981.SH": InstrumentClass.MAIN}) is InstrumentClass.MAIN
    with pytest.raises(ValueError, match="invalid"):
        classify_symbol("430047.BJ")

    assert check_buy_qty(InstrumentClass.STAR, 199) is not None
    assert check_buy_qty(InstrumentClass.STAR, 200) is None
    assert check_buy_qty(InstrumentClass.STAR, 201) is None
    assert round_buy_qty(InstrumentClass.STAR, 199) == 0
    assert round_buy_qty(InstrumentClass.MAIN, 250) == 200
    assert check_sell_qty(InstrumentClass.MAIN, 50, 50) is None
    assert check_sell_qty(InstrumentClass.MAIN, 50, 150) is not None

    assert limits_valid(90_000, 110_000)
    assert not limits_valid(90_000, MAX_VALID_LIMIT_PRICE_E4)
    err = check_limit_price(100_000, None, 90_000, 110_000)
    assert err is not None and err.code == "REF_UNAVAILABLE"
    assert check_limit_price(100_000, 100, 90_000, 110_000) is None

    cb_mkt = validate_price_fields(
        PriceCheck(price_type=PriceType.SZ_IOC, exchange="SZ", inst_class=InstrumentClass.CB, tick_e4=10)
    )
    assert isinstance(cb_mkt, RuleError)
    star_no_prot = validate_price_fields(
        PriceCheck(price_type=PriceType.SH_BEST5_IOC, exchange="SH", inst_class=InstrumentClass.STAR, tick_e4=100)
    )
    assert isinstance(star_no_prot, RuleError)
    star_ok = validate_price_fields(
        PriceCheck(
            price_type=PriceType.SH_BEST5_IOC,
            exchange="SH",
            inst_class=InstrumentClass.STAR,
            tick_e4=100,
            protect_price_e4=100_000,
        )
    )
    assert star_ok == (None, 100_000)

    assert resolve_biz(AccountType.STOCK, BizGroup.OPEN_LONG_CASH) is OrderBiz.BUY
    assert resolve_biz(AccountType.CREDIT, BizGroup.OPEN_LONG_CASH) is OrderBiz.COLLATERAL_BUY
    assert isinstance(resolve_biz(AccountType.STOCK, BizGroup.OPEN_LONG_MARGIN), RuleError)
    assert biz_side(OrderBiz.DIRECT_REPAY) is Side.NONE
    assert biz_risk_class(OrderBiz.SHORT_SELL) is RiskClass.OPEN_SHORT
    assert weight_to_shares(50_000_000, 1_000_000 * E4, 100 * E4) == 5000
    assert notional_to_shares(-100_000 * E4, 33 * E4) == -3030


def test_rules_orders_targets_reference_and_fees() -> None:
    repay_ok = OrderRequest(
        cid="20260401:1:000001", account_id="acct_1", biz=OrderBiz.DIRECT_REPAY, symbol="", amount_e4=500 * E4
    )
    assert check_order_request(repay_ok, repay_amount_unit_e4=CENT_E4) is None
    assert check_order_request(repay_ok, repay_amount_unit_e4=None) is not None
    assert check_order_tags({"k": "v"}) is None
    assert check_order_tags({f"k{i}": "v" for i in range(9)}) is not None

    base_target = StrategyTarget(
        strategy_id="alpha_1",
        book="main",
        generation=1,
        target_id=1,
        mode="FULL",
        legs=(TargetLeg(symbol="600519.SH", qty=100),),
        asof_us=1,
        ttl_ms=5000,
    )
    assert check_target_structure(base_target) is None
    delta_t = msgspec.structs.replace(base_target, mode="DELTA")
    err_d = check_target_structure(delta_t, milestone="M1")
    assert err_d is not None and err_d.code == "E_UNSUPPORTED"
    assert check_target_structure(delta_t, milestone="M2") is None

    short_t = msgspec.structs.replace(base_target, legs=(TargetLeg(symbol="600519.SH", qty=-100),))
    err_s = check_target_structure(short_t, milestone="M1")
    assert err_s is not None and err_s.code == "E_UNSUPPORTED"

    empty_t = msgspec.structs.replace(base_target, legs=(), allow_flatten=False)
    assert check_target_structure(empty_t) is not None
    assert check_target_structure(msgspec.structs.replace(empty_t, allow_flatten=True)) is None

    lim_t = msgspec.structs.replace(
        base_target, exec=ExecProfile(name="p1", params=DirectLimitParams(price_anchor="LIMIT"))
    )
    assert check_target_structure(lim_t) is not None
    bad_pid = msgspec.structs.replace(
        base_target, exec=ExecProfile(name="p1", params=DirectLimitParams(), profile_id="injected")
    )
    assert check_target_structure(bad_pid) is not None

    meta_ok = InstrumentMeta(
        symbol="600519.SH",
        exchange="SH",
        inst_class=InstrumentClass.MAIN,
        tick_e4=100,
        up_limit_e4=110_000,
        down_limit_e4=90_000,
        suspended=False,
        lot=100,
        t0=False,
        source="qmt-ref",
    )
    assert reference_block(meta_ok) is None
    assert t1_applies(meta_ok) is True
    assert reference_block(msgspec.structs.replace(meta_ok, suspended=True)) == "SUSPENDED"
    assert reference_block(msgspec.structs.replace(meta_ok, tick_e4=None)) == "REF_UNAVAILABLE"

    sched = FeeSchedule(
        schedule_id="std",
        components=(
            FeeComponent(name="COMMISSION", side="BOTH", rate_e8=25_000, min_e4=5 * E4),
            FeeComponent(name="STAMP_DUTY", side="SELL", rate_e8=50_000, min_e4=0),
        ),
    )
    ub = fee_upper_bound_e4(sched, "BUY", 10 * E4, 5100, n_orders=2)
    actual_split = fee_est_e4(sched, "BUY", 10 * E4, 100) + fee_est_e4(sched, "BUY", 10 * E4, 5000)
    assert ub >= actual_split


def test_algo_remaining_qty_and_lifecycle_pure_decisions() -> None:
    ctx = AlgoContext(
        parent_id="p1",
        account_id="acct_1",
        symbol="600519.SH",
        side=Side.BUY,
        params=DirectLimitParams(),
        profile=ExecProfile(name="default", params=DirectLimitParams()),
        parent_qty=1000,
        filled_qty=300,
        in_flight_qty=200,
        unsettled_fill_qty=100,
        unknown_qty=50,
        open_slots_left=2,
        lot=100,
        tick_e4=100,
        limit_px_e4=100_000,
        up_limit_e4=110_000,
        down_limit_e4=90_000,
        start_us=0,
        abs_deadline_us=1000,
        now_us=100,
    )
    assert remaining_qty(ctx) == 350

    chk = ShutdownDrainCheck(
        callback_boot_seq=2,
        callback_attempt=1,
        current_boot_seq=2,
        current_attempt=1,
        lifecycle_state=ExecLifecycleState.DRAINING,
        session_unchanged=True,
        mailbox_empty=True,
        open_orders_cnt=0,
        unknown_orders_cnt=0,
        unsettled_fills_cnt=0,
        pending_cancels_cnt=0,
        open_anomalies_cnt=0,
    )
    assert decide_drain_commit(chk).outcome == "COMMIT_STOPPING"
    assert decide_drain_commit(msgspec.structs.replace(chk, callback_attempt=2)).outcome == "IGNORE_STALE_ROUND"
    assert decide_drain_commit(msgspec.structs.replace(chk, unknown_orders_cnt=1)).outcome == "KEEP_DRAINING"

    p_clean = plan_cold_start("STOPPED_CLEAN", "1", frozenset())
    assert p_clean.case == "CLEAN" and p_clean.insert_global_pause is None and not p_clean.manual_hold_all_accounts

    p_int = plan_cold_start("STOPPING", "0", frozenset())
    assert p_int.case == "INTERRUPTED" and p_int.insert_global_pause is PauseKind.SHUTDOWN
    p_int_dup = plan_cold_start("STOPPING", "0", frozenset({PauseKind.SHUTDOWN}))
    assert p_int_dup.case == "INTERRUPTED" and p_int_dup.insert_global_pause is None

    p_unc = plan_cold_start("RUNNING", "0", frozenset())
    assert p_unc.case == "UNCLEAN" and p_unc.insert_global_pause is PauseKind.EMERGENCY
    p_unc_dup = plan_cold_start("RUNNING", "0", frozenset({PauseKind.EMERGENCY}))
    assert p_unc_dup.case == "UNCLEAN" and p_unc_dup.insert_global_pause is None


class _DemoParams(msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True):
    lookback: int = 20
    symbol: str


def test_strategy_api_params_schema_and_validation() -> None:
    schema = params_json_schema(_DemoParams)
    assert schema["$ref"].endswith("_DemoParams")
    assert "lookback" in schema["$defs"]["_DemoParams"]["properties"]

    obj, canon, digest = validate_strategy_params(_DemoParams, '{"symbol":"600519.SH"}')
    assert obj == _DemoParams(lookback=20, symbol="600519.SH")
    assert canon == '{"lookback":20,"symbol":"600519.SH"}'
    assert len(digest) == 64

    obj2, canon2, digest2 = validate_strategy_params(_DemoParams, {"symbol": "600519.SH", "lookback": 20})
    assert (obj2, canon2, digest2) == (obj, canon, digest)

    with pytest.raises(msgspec.ValidationError):
        validate_strategy_params(_DemoParams, '{"symbol":"600519.SH","extra":1}')
    with pytest.raises(ValueError, match="exceeds"):
        validate_strategy_params(_DemoParams, b"x" * (MAX_PARAMS_BYTES + 1))
    with pytest.raises(TypeError, match="msgspec.Struct"):
        params_json_schema(dict)  # type: ignore[arg-type]
