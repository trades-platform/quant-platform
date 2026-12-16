"""Gateway risk Rules 1-2 (NotSent) vs Rules 3-10 (persisted REJECTED) and unsupported requests."""

from __future__ import annotations

from types import ModuleType

import pytest

from qp_broker_sim import GatewayRiskConfig, SimAccountConfig
from qp_contracts.enums import AccountType, OrderBiz, OrderState, PriceType
from qp_contracts.model.order import NotSent, OrderRequest, Placed


def test_rules_1_and_2_are_not_sent(kit: ModuleType) -> None:
    env = kit.make_env(risk=GatewayRiskConfig(orders_per_min=60, order_burst=1))

    async def scenario() -> None:
        await env.open()
        env.ex.risk.paused_accounts.add(kit.ACC)
        paused = await env.broker.place(kit.buy(1), session=env.token())
        assert isinstance(paused, NotSent) and paused.code == "E_RISK_PAUSED"
        env.ex.risk.paused_accounts.clear()
        assert isinstance(await env.broker.place(kit.buy(2), session=env.token()), Placed)
        rate = await env.broker.place(kit.buy(3), session=env.token())
        assert isinstance(rate, NotSent) and rate.code == "E_RISK_RATE" and rate.retryable
        assert env.ex.find_order(kit.ACC, kit.cid(1)) is None and env.ex.find_order(kit.ACC, kit.cid(3)) is None

    kit.run(scenario())


@pytest.mark.parametrize(
    ("risk", "req_kw", "code"),
    [
        (GatewayRiskConfig(blacklist=frozenset({"600000.SH"})), {}, "E_RISK_BLACKLIST"),
        (GatewayRiskConfig(max_order_qty=100), {"qty": 200}, "E_RISK_QTY"),
        (GatewayRiskConfig(max_order_notional_e4=1_000_000), {}, "E_RISK_NOTIONAL"),
        (GatewayRiskConfig(), {"px": 111_000}, "E_RISK_PRICE_BAND"),
        (GatewayRiskConfig(max_daily_buy_notional_e4=5_000_000), {}, "E_RISK_DAILY_BUY"),
        (GatewayRiskConfig(max_gross_exposure_e4=50_000_000), {}, "E_RISK_EXPOSURE"),
        (GatewayRiskConfig(max_open_orders=0), {}, "E_RISK_OPEN_ORDERS"),
    ],
)
def test_rules_3_to_10_persist_rejected(
    kit: ModuleType, risk: GatewayRiskConfig, req_kw: dict[str, int], code: str
) -> None:
    env = kit.make_env(risk=risk)

    async def scenario() -> None:
        await env.open()
        env.ex.last_px[kit.SYM] = kit.PX  # held 1000 shares count toward gross exposure at market value
        res = await env.broker.place(kit.buy(1, **req_kw), session=env.token())
        assert isinstance(res, Placed) and res.order.state is OrderState.REJECTED and res.order.reject_code == code
        await env.broker.drain()
        assert env.sink.orders(kit.cid(1))[-1].reject_code == code
        assert env.ex.available_cash_e4(kit.ACC) == kit.CASH  # nothing reserved

    kit.run(scenario())


def test_rule_9_maintenance_ratio_and_counter_unsupported_biz(kit: ModuleType) -> None:
    accounts = (
        SimAccountConfig(
            account_id=kit.ACC, cash_e4=kit.CASH, account_type=AccountType.CREDIT, maintenance_ratio_bp=12_000
        ),
    )
    env = kit.make_env(accounts=accounts, risk=GatewayRiskConfig(min_maintenance_ratio_bp=13_000))

    async def scenario() -> None:
        await env.open()
        res = await env.broker.place(kit.buy(1, biz=OrderBiz.MARGIN_BUY), session=env.token())
        assert isinstance(res, Placed) and res.order.reject_code == "E_RISK_MARGIN_RATIO"
        ok = await env.broker.place(kit.buy(2, biz=OrderBiz.COLLATERAL_BUY), session=env.token())
        assert isinstance(ok, Placed) and env.ex.orders[2].state is OrderState.ACCEPTED
        stock_biz = await env.broker.place(kit.buy(3), session=env.token())
        assert isinstance(stock_biz, Placed) and env.ex.orders[3].reject_code == "E_UNSUPPORTED_BIZ"

    kit.run(scenario())


def test_invalid_and_unsupported_requests_never_sent(kit: ModuleType) -> None:
    env = kit.make_env()

    async def scenario() -> None:
        await env.open()
        bad = OrderRequest(cid=kit.cid(1), account_id=kit.ACC, biz=OrderBiz.BUY, symbol=kit.SYM, qty=100)
        res = await env.broker.place(bad, session=env.token())
        assert isinstance(res, NotSent) and res.code == "INVALID_PRICE" and not res.retryable
        market = OrderRequest(
            cid=kit.cid(2), account_id=kit.ACC, biz=OrderBiz.BUY, symbol=kit.SYM, qty=100, price_type=PriceType.LATEST
        )
        res2 = await env.broker.place(market, session=env.token())
        assert isinstance(res2, NotSent) and res2.code == "E_UNSUPPORTED_PRICE_TYPE"
        assert env.broker.caps(kit.ACC).price_types == frozenset({PriceType.LIMIT})

    kit.run(scenario())
