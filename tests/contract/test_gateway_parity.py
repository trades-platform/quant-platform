"""Bit-exact contract parity between qp_contracts and the pinned qmt-gateway-sdk (doc/02 §2.2, §3)."""

from __future__ import annotations

import os
from decimal import Decimal
from enum import StrEnum
from typing import Any, get_args

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from qp_contracts import enums as qp_enums
from qp_contracts import ids as qp_ids
from qp_contracts import money as qp_money
from qp_contracts import rules as qp_rules


def _require_sdk() -> tuple[Any, Any, Any, Any, Any]:
    """Import pinned qmt_gateway domain modules; fail hard in CI when QP_REQUIRE_GATEWAY_PARITY=1."""
    require = os.environ.get("QP_REQUIRE_GATEWAY_PARITY") == "1"
    try:
        from qmt_gateway.domain import enums as gw_enums
        from qmt_gateway.domain import money as gw_money
        from qmt_gateway.domain import nb_wire as gw_nb_wire
        from qmt_gateway.domain import symbols as gw_symbols
        from qmt_gateway.errors import GatewayError
    except ImportError as exc:
        if require:
            pytest.fail(f"QP_REQUIRE_GATEWAY_PARITY=1 but qmt_gateway SDK could not be imported: {exc}")
        pytest.importorskip("qmt_gateway")
        raise
    return gw_money, gw_symbols, gw_enums, gw_nb_wire, GatewayError


gw_money, gw_symbols, gw_enums, gw_nb_wire, GatewayError = _require_sdk()


# ---------------------------------------------------------------------------
# 1. Fixed-point money constants and arithmetic
# ---------------------------------------------------------------------------


def test_money_constants_parity() -> None:
    assert qp_money.E4 == gw_money.E4
    assert qp_money.E8 == gw_money.E8
    assert qp_money.MAX_VALID_LIMIT_PRICE_E4 == gw_money.MAX_VALID_LIMIT_PRICE_E4
    assert qp_ids.INT64_MIN == gw_money.INT64_MIN
    assert qp_ids.INT64_MAX == gw_money.INT64_MAX


@pytest.mark.parametrize(
    "raw",
    [
        "0",
        "-0",
        "0.0000",
        "0.0001",
        "-0.0001",
        "12.34",
        "-12.3456",
        " 100.50 ",
        "999999.9999",
        "1000000",
        "922337203685477.5807",
        "-922337203685477.5808",
        Decimal("0"),
        Decimal("12.34000"),
        Decimal("-0.0001"),
        Decimal("922337203685477.5807"),
    ],
)
def test_to_e4_valid_boundary_parity(raw: str | Decimal) -> None:
    assert qp_money.to_e4(raw) == gw_money.to_e4(raw)


@pytest.mark.parametrize(
    "bad",
    [
        True,
        False,
        10,
        10.5,
        None,
        "",
        "abc",
        "NaN",
        "Infinity",
        "-Infinity",
        Decimal("NaN"),
        Decimal("Infinity"),
        "0.00001",
        "-1.23456",
        "922337203685477.5808",
        "-922337203685477.5809",
    ],
)
def test_to_e4_error_parity(bad: Any) -> None:
    with pytest.raises(qp_money.MoneyError):
        qp_money.to_e4(bad)
    with pytest.raises(GatewayError):
        gw_money.to_e4(bad)


@settings(max_examples=200)
@given(
    scaled=st.integers(min_value=qp_ids.INT64_MIN, max_value=qp_ids.INT64_MAX),
    trailing_zeros=st.integers(min_value=0, max_value=3),
)
def test_to_e4_property_parity(scaled: int, trailing_zeros: int) -> None:
    dec = Decimal(scaled) / Decimal(10_000)
    text = f"{dec:.{4 + trailing_zeros}f}"
    assert qp_money.to_e4(dec) == gw_money.to_e4(dec) == scaled
    assert qp_money.to_e4(text) == gw_money.to_e4(text) == scaled


@pytest.mark.parametrize(
    ("amount_e4", "qty"),
    [
        (0, 0),
        (100, -1),
        (0, 100),
        (1, 2),
        (-1, 2),
        (3, 2),
        (-3, 2),
        (1_234_567, 100),
        (-1_234_567, 100),
        (10_000_000_000, 300),
    ],
)
def test_avg_price_e4_boundary_parity(amount_e4: int, qty: int) -> None:
    assert qp_money.avg_price_e4(amount_e4, qty) == gw_money.avg_price_e4(amount_e4, qty)


@settings(max_examples=200)
@given(
    amount_e4=st.integers(min_value=-10**15, max_value=10**15),
    qty=st.integers(min_value=-10, max_value=10**7),
)
def test_avg_price_e4_property_parity(amount_e4: int, qty: int) -> None:
    assert qp_money.avg_price_e4(amount_e4, qty) == gw_money.avg_price_e4(amount_e4, qty)


@settings(max_examples=200)
@given(
    price_e4=st.integers(min_value=-10**8, max_value=10**10),
    tick_e4=st.integers(min_value=-10, max_value=1000),
    slippage_bp=st.integers(min_value=0, max_value=5000),
    qty=st.integers(min_value=0, max_value=10**6),
)
def test_tick_notional_slippage_property_parity(price_e4: int, tick_e4: int, slippage_bp: int, qty: int) -> None:
    assert qp_money.notional_e4(price_e4, qty) == gw_money.notional_e4(price_e4, qty)
    assert qp_money.is_tick_aligned(price_e4, tick_e4) == gw_money.is_tick_aligned(price_e4, tick_e4)
    assert qp_money.apply_slippage_buy_e4(price_e4, slippage_bp) == gw_money.apply_slippage_buy_e4(
        price_e4, slippage_bp
    )
    assert qp_money.apply_slippage_sell_e4(price_e4, slippage_bp) == gw_money.apply_slippage_sell_e4(
        price_e4, slippage_bp
    )


@pytest.mark.parametrize(
    ("delta_e4", "base_e4"),
    [
        (100, 0),
        (100, -100),
        (0, 10_000),
        (1, 20_000),
        (-1, 20_000),
        (3, 20_000),
        (-3, 20_000),
        (123_456, 789_012),
        (-123_456, 789_012),
    ],
)
def test_ratio_bp_boundary_parity(delta_e4: int, base_e4: int) -> None:
    assert qp_money.ratio_bp(delta_e4, base_e4) == gw_money.ratio_bp(delta_e4, base_e4)


@settings(max_examples=200)
@given(
    delta_e4=st.integers(min_value=-10**12, max_value=10**12),
    base_e4=st.integers(min_value=-100, max_value=10**12),
)
def test_ratio_bp_property_parity(delta_e4: int, base_e4: int) -> None:
    assert qp_money.ratio_bp(delta_e4, base_e4) == gw_money.ratio_bp(delta_e4, base_e4)


# ---------------------------------------------------------------------------
# 2. Symbol classification, lot rules, and price limit cage sanity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "symbol",
    [
        "600000.SH",
        "601318.SH",
        "603288.SH",
        "605111.SH",
        "688981.SH",
        "689009.SH",
        "510300.SH",
        "560010.SH",
        "588000.SH",
        "110059.SH",
        "111001.SH",
        "113050.SH",
        "118001.SH",
        "900901.SH",
        "000001.SZ",
        "001289.SZ",
        "002594.SZ",
        "003816.SZ",
        "300750.SZ",
        "301269.SZ",
        "159915.SZ",
        "123044.SZ",
        "127005.SZ",
        "128039.SZ",
        "200002.SZ",
    ],
)
def test_classify_symbol_boundary_parity(symbol: str) -> None:
    assert qp_rules.classify_symbol(symbol).value == gw_symbols.classify_symbol(symbol).value


def test_classify_symbol_overrides_parity() -> None:
    qp_res = qp_rules.classify_symbol("600000.SH", overrides={"600000.SH": qp_enums.InstrumentClass.ETF})
    gw_res = gw_symbols.classify_symbol("600000.SH", overrides={"600000.SH": gw_enums.InstrumentClass.ETF})
    assert qp_res.value == gw_res.value == "ETF"


@settings(max_examples=200)
@given(
    code=st.integers(min_value=0, max_value=999_999),
    exch=st.sampled_from(["SH", "SZ"]),
)
def test_classify_symbol_property_parity(code: int, exch: str) -> None:
    sym = f"{code:06d}.{exch}"
    assert qp_rules.classify_symbol(sym).value == gw_symbols.classify_symbol(sym).value


@pytest.mark.parametrize("inst_name", [m.name for m in qp_enums.InstrumentClass])
@pytest.mark.parametrize("qty", [-100, 0, 1, 9, 10, 11, 50, 99, 100, 150, 199, 200, 201, 210, 300, 1000])
def test_buy_qty_lot_rules_parity(inst_name: str, qty: int) -> None:
    qp_cls = qp_enums.InstrumentClass[inst_name]
    gw_cls = gw_enums.InstrumentClass[inst_name]

    qp_ok = qp_rules.check_buy_qty(qp_cls, qty) is None
    try:
        gw_symbols.validate_buy_qty(gw_cls, qty)
    except GatewayError:
        gw_ok = False
    else:
        gw_ok = True

    assert qp_ok == gw_ok
    rule = qp_rules.lot_rule(qp_cls)
    assert qp_ok == (qty >= rule.min_buy_qty and qty % rule.lot == 0)


@settings(max_examples=200)
@given(
    inst_name=st.sampled_from([m.name for m in qp_enums.InstrumentClass]),
    qty=st.integers(min_value=-50, max_value=1000),
)
def test_buy_qty_property_parity(inst_name: str, qty: int) -> None:
    qp_ok = qp_rules.check_buy_qty(qp_enums.InstrumentClass[inst_name], qty) is None
    try:
        gw_symbols.validate_buy_qty(gw_enums.InstrumentClass[inst_name], qty)
    except GatewayError:
        gw_ok = False
    else:
        gw_ok = True
    assert qp_ok == gw_ok


@pytest.mark.parametrize(
    ("down_e4", "up_e4"),
    [
        (None, None),
        (None, 100_000),
        (90_000, None),
        (0, 100_000),
        (-1, 100_000),
        (100_000, 100_000),
        (110_000, 100_000),
        (90_000, qp_money.MAX_VALID_LIMIT_PRICE_E4),
        (90_000, qp_money.MAX_VALID_LIMIT_PRICE_E4 + 1),
        (90_000, qp_money.MAX_VALID_LIMIT_PRICE_E4 - 1),
        (1, 2),
        (90_000, 110_000),
    ],
)
def test_limit_prices_sanity_parity(down_e4: int | None, up_e4: int | None) -> None:
    sanitized = gw_symbols.sanitize_limit_prices(down_e4, up_e4)
    gw_valid = sanitized != (None, None)
    assert qp_rules.limits_valid(down_e4, up_e4) == gw_valid
    if gw_valid:
        assert sanitized == (down_e4, up_e4)


@settings(max_examples=200)
@given(
    down_e4=st.one_of(st.none(), st.integers(min_value=-100, max_value=qp_money.MAX_VALID_LIMIT_PRICE_E4 + 100)),
    up_e4=st.one_of(st.none(), st.integers(min_value=-100, max_value=qp_money.MAX_VALID_LIMIT_PRICE_E4 + 100)),
)
def test_limit_prices_property_parity(down_e4: int | None, up_e4: int | None) -> None:
    gw_valid = gw_symbols.sanitize_limit_prices(down_e4, up_e4) != (None, None)
    assert qp_rules.limits_valid(down_e4, up_e4) == gw_valid


# ---------------------------------------------------------------------------
# 3. Domain enumeration parity (names and string values)
# ---------------------------------------------------------------------------


ENUM_PAIRS: tuple[tuple[type[StrEnum], type[StrEnum]], ...] = (
    (qp_enums.AccountType, gw_enums.AccountType),
    (qp_enums.Side, gw_enums.Side),
    (qp_enums.OrderBiz, gw_enums.OrderBiz),
    (qp_enums.RiskClass, gw_enums.RiskClass),
    (qp_enums.PriceType, gw_enums.PriceType),
    (qp_enums.InstrumentClass, gw_enums.InstrumentClass),
    (qp_enums.OrderState, gw_enums.OrderState),
    (qp_enums.StateSource, gw_enums.StateSource),
    (qp_enums.CancelState, gw_enums.CancelState),
    (qp_enums.Readiness, gw_enums.AccountReadiness),
)


@pytest.mark.parametrize(("qp_enum", "gw_enum"), ENUM_PAIRS, ids=lambda e: e.__name__)
def test_enum_members_and_values_parity(qp_enum: type[StrEnum], gw_enum: type[StrEnum]) -> None:
    qp_map = {m.name: m.value for m in qp_enum}
    gw_map = {m.name: m.value for m in gw_enum}
    assert qp_map == gw_map


def test_order_state_is_terminal_parity() -> None:
    for member in qp_enums.OrderState:
        assert member.is_terminal == gw_enums.OrderState[member.name].is_terminal


# ---------------------------------------------------------------------------
# 4. Wire protocol market-data constants alignment
# ---------------------------------------------------------------------------


def test_dividend_type_and_adjust_mode_alignment() -> None:
    qp_adjust_modes = get_args(qp_enums.AdjustMode)
    gw_dividend_types = get_args(gw_nb_wire.DividendType)
    assert tuple(gw_dividend_types) == tuple(gw_nb_wire.DIVIDEND_TYPES)
    assert len(gw_dividend_types) == 5
    assert tuple(m.lower() for m in qp_adjust_modes) == tuple(gw_dividend_types)
    assert {m.lower() for m in qp_enums.M1_ADJUST_MODES} <= set(gw_dividend_types)


def test_bar_periods_alignment() -> None:
    qp_bar_periods = set(get_args(qp_enums.BarPeriod))
    gw_periods = set(gw_nb_wire.PERIODS)
    expected_native = qp_bar_periods - {"120m"}
    assert expected_native == {"1m", "5m", "15m", "30m", "60m", "1d"}
    assert expected_native <= gw_periods
    assert "120m" not in gw_periods
    assert "tick" in gw_periods
