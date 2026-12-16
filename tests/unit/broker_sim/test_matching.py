"""Matching: no look-ahead bar eating, shared liquidity pool, halts, limits, T+1, fees, reservations."""

from __future__ import annotations

from types import ModuleType

from qp_contracts.enums import OrderState
from qp_contracts.model.order import Placed


def test_order_never_eats_the_bar_it_was_submitted_in(kit: ModuleType) -> None:
    env = kit.make_env(start="10:29:30", order_latency_us=500_000)

    async def scenario() -> None:
        await env.open()
        res = await env.broker.place(kit.buy(1), session=env.token())
        assert isinstance(res, Placed) and res.order.state is OrderState.SUBMITTED
        env.ex.schedule_bars([kit.bar("10:29:00"), kit.bar("10:30:00"), kit.bar("10:31:00")])
        await env.clock.run_until(kit.t("10:30:00"))
        assert env.sink.orders(kit.cid(1))[-1].state is OrderState.ACCEPTED  # 10:29 bar ignored
        await env.clock.run_until(kit.t("10:31:00"))
        # placed 10:29:30 + 0.5s latency -> eligible from 10:29:30.5; first bar starting >= that is 10:30
        trades = env.sink.trades()
        assert len(trades) == 1 and trades[0].trade_us == kit.t("10:31:00")
        await env.clock.run_until(kit.t("10:32:00"))
        assert len(env.sink.trades()) == 1

    kit.run(scenario())


def test_shared_volume_pool_arrival_then_price_then_cid(kit: ModuleType) -> None:
    env = kit.make_env(start="10:00:00", max_participation_bp=1000)

    async def scenario() -> None:
        await env.open()
        tok = env.token()
        await env.broker.place(kit.buy(3, qty=300, px=100_000), session=tok)
        await env.broker.place(kit.buy(2, qty=300, px=101_000), session=tok)
        await env.clock.run_until(kit.t("10:00:10"))
        await env.broker.place(kit.buy(1, qty=300, px=102_000), session=env.token())
        # pool = 10% of 5000 = 500 shares for the whole bar, across all orders and periods
        env.ex.schedule_bars([kit.bar("10:01:00", volume=5000)])
        env.ex.match_bar(kit.bar("10:00:00", minutes=60, volume=1_000_000))  # derived 60m view: no liquidity
        await env.clock.run_until(kit.t("10:02:00"))
        filled = {o.cid: o.filled_qty for o in env.ex.orders.values()}
        # same arrival for 2 and 3 -> higher price first; order 1 arrived later and gets the remainder
        assert filled == {kit.cid(2): 300, kit.cid(3): 200, kit.cid(1): 0}
        assert env.ex.match_bar(kit.bar("10:01:00", volume=5000)) == 0  # replayed bar: pool exhausted

    kit.run(scenario())


def test_matching_halts_on_incomplete_suspended_gap_and_locked_limit(kit: ModuleType) -> None:
    env = kit.make_env(start="10:00:00")

    async def scenario() -> None:
        await env.open()
        await env.broker.place(kit.buy(1, px=110_000), session=env.token())
        assert env.ex.match_bar(kit.bar("10:01:00", complete=False)) == 0
        env.ex.gaps.append((kit.SYM, kit.t("10:02:00"), kit.t("10:02:30")))
        assert env.ex.match_bar(kit.bar("10:02:00")) == 0
        env.ex.suspended.add(kit.SYM)
        assert env.ex.match_bar(kit.bar("10:03:00")) == 0
        env.ex.suspended.clear()
        locked = kit.bar("10:04:00", o=110_000, h=110_000, lo=110_000, c=110_000)
        assert env.ex.match_bar(locked) == 0  # limit-up lock: buys cannot fill
        assert env.ex.match_bar(kit.bar("10:05:00")) == 100

    kit.run(scenario())


def test_t_plus_one_fees_and_cash_reservation(kit: ModuleType) -> None:
    env = kit.make_env(start="10:00:00")

    async def scenario() -> None:
        await env.open()
        tok = env.token()
        await env.broker.place(kit.buy(1, qty=1000, symbol=kit.SYM2), session=tok)
        reserved = env.ex.orders[1].reserved_cash_e4
        assert reserved == 1000 * kit.PX + 50_000  # notional + ceiling commission (min 5.00)
        assert env.ex.available_cash_e4(kit.ACC) == kit.CASH - reserved
        env.ex.match_bar(kit.bar("10:01:00", symbol=kit.SYM2, o=99_000))
        trade = env.ex.trades[-1]
        assert (trade.price_e4, trade.fee_e4) == (99_000, 50_000)
        assert env.ex.accounts[kit.ACC].cash_e4 == kit.CASH - 1000 * 99_000 - 50_000
        assert env.ex.available_cash_e4(kit.ACC) == env.ex.accounts[kit.ACC].cash_e4  # reservation released
        p = env.pos(kit.SYM2)
        assert (p.total, p.available, p.today) == (1000, 0, 1000)
        res = await env.broker.place(kit.sell(2, qty=100, symbol=kit.SYM2), session=tok)
        assert isinstance(res, Placed)
        assert env.ex.orders[2].state is OrderState.REJECTED and env.ex.orders[2].reject_code == "E_SELLABLE"
        env.ex.roll_day(kit.NEXT_DAY)
        assert env.pos(kit.SYM2).available == 1000
        # sell 10,000.00: commission 2.50 -> min 5.00, plus 0.05% stamp duty 5.00
        await env.broker.place(kit.sell(3, qty=1000, px=100_000, symbol=kit.SYM2), session=tok)
        env.ex.match_bar(kit.bar("10:01:00", symbol=kit.SYM2, day=kit.NEXT_DAY))
        assert env.ex.trades[-1].fee_e4 == 50_000 + 50_000

    kit.run(scenario())


def test_odd_lot_partial_rounding_and_lot_reject(kit: ModuleType) -> None:
    env = kit.make_env(start="10:00:00", max_participation_bp=10_000)

    async def scenario() -> None:
        await env.open()
        tok = env.token()
        await env.broker.place(kit.buy(1, qty=150), session=tok)
        assert env.ex.orders[1].reject_code == "E_LOT"
        await env.broker.place(kit.buy(2, qty=500), session=tok)
        assert env.ex.match_bar(kit.bar("10:01:00", volume=250)) == 200  # partial fill rounded down to lot
        assert env.ex.orders[2].state is OrderState.PARTIALLY_FILLED

    kit.run(scenario())
