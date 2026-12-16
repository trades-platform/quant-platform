"""Cancel: 1.9s propagation with fills inside the window, DEFERRED before acceptance, idempotent keys, Rule 11."""

from __future__ import annotations

from types import ModuleType

from qp_broker_sim import GatewayRiskConfig
from qp_contracts.enums import CancelState, OrderState
from qp_contracts.model.facts import CancelResultFact
from qp_contracts.model.order import CancelAck, NotSent


def test_cancel_propagates_after_1900ms_and_fills_inside_window_count(kit: ModuleType) -> None:
    env = kit.make_env(start="10:00:00")

    async def scenario() -> None:
        await env.open()
        await env.broker.place(kit.buy(1, qty=500), session=env.token())
        env.ex.schedule_bars([kit.bar("10:00:00", volume=2000)])  # ends 10:01:00, inside the 1.9s window
        await env.clock.run_until(kit.t("10:00:59") + 500_000)
        ack = await env.broker.cancel(kit.cancel_req(1), session=env.token())
        assert isinstance(ack, CancelAck) and ack.cancel_state is CancelState.SENT
        assert ack.order.cancel_state is CancelState.SENT and ack.order.state is OrderState.ACCEPTED
        effective = kit.t("10:00:59") + 500_000 + 1_900_000
        await env.clock.run_until(effective - 1)
        order = env.ex.orders[1]
        assert order.filled_qty == 200 and order.state is OrderState.PARTIALLY_FILLED
        await env.clock.run_until(effective)
        assert order.state is OrderState.CANCELLED and order.cancel_state is CancelState.DONE
        results = [f for f in env.sink.facts if isinstance(f, CancelResultFact)]
        assert [(r.accepted, r.cancel_state) for r in results] == [(True, CancelState.DONE)]
        assert env.ex.available_cash_e4(kit.ACC) == env.ex.accounts[kit.ACC].cash_e4

    kit.run(scenario())


def test_cancel_before_broker_accept_is_deferred_then_sent(kit: ModuleType) -> None:
    env = kit.make_env(start="10:00:00", order_latency_us=300_000)

    async def scenario() -> None:
        await env.open()
        await env.broker.place(kit.buy(1), session=env.token())
        ack = await env.broker.cancel(kit.cancel_req(1), session=env.token())
        assert isinstance(ack, CancelAck) and ack.cancel_state is CancelState.DEFERRED
        await env.clock.run_until(kit.t("10:00:00") + 300_000)
        assert env.ex.orders[1].cancel_state is CancelState.SENT
        await env.clock.run_until(kit.t("10:00:00") + 300_000 + 1_900_000)
        assert env.ex.orders[1].state is OrderState.CANCELLED
        states = [(o.state, o.cancel_state) for o in env.sink.orders(kit.cid(1))]
        assert states == [
            (OrderState.SUBMITTED, CancelState.NONE),
            (OrderState.SUBMITTED, CancelState.DEFERRED),
            (OrderState.ACCEPTED, CancelState.DEFERRED),
            (OrderState.ACCEPTED, CancelState.SENT),
            (OrderState.CANCELLED, CancelState.DONE),
        ]

    kit.run(scenario())


def test_cancel_key_idempotent_terminal_refused_and_filled_race(kit: ModuleType) -> None:
    env = kit.make_env(start="10:00:00")

    async def scenario() -> None:
        await env.open()
        tok = env.token()
        await env.broker.place(kit.buy(1), session=tok)
        env.ex.schedule_bars([kit.bar("10:00:00")])  # fully fills before the cancel lands
        await env.clock.run_until(kit.t("10:00:59") + 500_000)
        first = await env.broker.cancel(kit.cancel_req(1, 7), session=tok)
        again = await env.broker.cancel(kit.cancel_req(1, 7), session=tok)
        assert isinstance(first, CancelAck) and isinstance(again, CancelAck)
        assert first.cancel_uid == again.cancel_uid
        other_key = await env.broker.cancel(kit.cancel_req(1, 9), session=tok)  # cancel already in flight
        assert isinstance(other_key, CancelAck) and other_key.cancel_uid == first.cancel_uid
        await env.clock.run_until(kit.t("10:01:05"))
        assert env.ex.orders[1].state is OrderState.FILLED
        res = [f for f in env.sink.facts if isinstance(f, CancelResultFact)]
        assert [(r.accepted, r.cancel_state, r.reason_code) for r in res] == [
            (False, CancelState.FAILED, "E_ORDER_TERMINAL")
        ]
        late = await env.broker.cancel(kit.cancel_req(1, 8), session=tok)
        assert isinstance(late, NotSent) and late.code == "E_ORDER_TERMINAL" and not late.retryable

    kit.run(scenario())


def test_cancel_rate_limit_is_retryable_not_sent(kit: ModuleType) -> None:
    env = kit.make_env(start="10:00:00", risk=GatewayRiskConfig(cancels_per_min=30, cancel_burst=1))

    async def scenario() -> None:
        await env.open()
        tok = env.token()
        await env.broker.place(kit.buy(1), session=tok)
        await env.broker.place(kit.buy(2), session=tok)
        assert isinstance(await env.broker.cancel(kit.cancel_req(1), session=tok), CancelAck)
        limited = await env.broker.cancel(kit.cancel_req(2), session=tok)
        assert isinstance(limited, NotSent) and limited.code == "E_RISK_CANCEL_RATE" and limited.retryable
        await env.clock.run_until(kit.t("10:00:02"))  # 30/min -> one token every 2s
        assert isinstance(await env.broker.cancel(kit.cancel_req(2), session=env.token()), CancelAck)

    kit.run(scenario())
