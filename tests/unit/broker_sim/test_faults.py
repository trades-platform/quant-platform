"""Fault matrix: lost ACKs, unknown cancels, late trade reports, disconnect/resync epochs, visibility, encroachment."""

from __future__ import annotations

from types import ModuleType

import msgspec

from qp_contracts.enums import CancelState, OrderState, Side
from qp_contracts.model.account import PageReq
from qp_contracts.model.facts import ExtOrderKey, OrderFact, ResyncFact, TradeFact
from qp_contracts.model.order import Placed, Unknown


def test_dropped_place_ack_persisted_vs_lost(kit: ModuleType) -> None:
    env = kit.make_env()

    async def scenario() -> None:
        await env.open()
        env.ex.faults.place_ack.extend(["persisted", "lost"])
        r1 = await env.broker.place(kit.buy(1), session=env.token())
        r2 = await env.broker.place(kit.buy(2), session=env.token())
        assert isinstance(r1, Unknown) and isinstance(r2, Unknown)
        l1 = await env.broker.lookup_order(account_id=kit.ACC, cid=kit.cid(1), trading_days=[kit.DAY])
        l2 = await env.broker.lookup_order(account_id=kit.ACC, cid=kit.cid(2), trading_days=[kit.DAY])
        assert l1.status == "FOUND" and l2.status == "NOT_FOUND_IN_SCOPE"
        retry = await env.broker.place(kit.buy(1), session=env.token())
        assert isinstance(retry, Placed) and retry.duplicate
        await env.broker.drain()
        assert [o.state for o in env.sink.orders(kit.cid(1))] == [OrderState.SUBMITTED, OrderState.ACCEPTED]

    kit.run(scenario())


def test_unknown_cancel_outcome_both_branches(kit: ModuleType) -> None:
    env = kit.make_env(start="10:00:00")

    async def scenario() -> None:
        await env.open()
        await env.broker.place(kit.buy(1), session=env.token())
        await env.broker.place(kit.buy(2), session=env.token())
        env.ex.faults.cancel_ack.extend(["persisted", "lost"])
        assert isinstance(await env.broker.cancel(kit.cancel_req(1), session=env.token()), Unknown)
        assert isinstance(await env.broker.cancel(kit.cancel_req(2), session=env.token()), Unknown)
        await env.clock.run_until(kit.t("10:00:02"))
        assert env.ex.orders[1].state is OrderState.CANCELLED
        assert env.ex.orders[2].state is OrderState.ACCEPTED and env.ex.orders[2].cancel_state is CancelState.NONE

    kit.run(scenario())


def test_late_trade_report_after_terminal_cancel(kit: ModuleType) -> None:
    env = kit.make_env(start="10:00:00")

    async def scenario() -> None:
        await env.open()
        env.ex.faults.trade_report_delay_us = 5_000_000
        await env.broker.place(kit.buy(1, qty=500), session=env.token())
        env.ex.schedule_bars([kit.bar("10:00:00", volume=2000)])
        await env.clock.run_until(kit.t("10:00:59") + 500_000)
        await env.broker.cancel(kit.cancel_req(1), session=env.token())
        await env.clock.run_until(kit.t("10:01:10"))
        facts = env.sink.facts
        cancelled = next(i for i, f in enumerate(facts) if isinstance(f, OrderFact) and f.state is OrderState.CANCELLED)
        trade = next(i for i, f in enumerate(facts) if isinstance(f, TradeFact))
        assert cancelled < trade
        assert facts[cancelled].filled_qty == 200 and facts[trade].qty == 200  # type: ignore[union-attr]
        assert facts[trade].trade_us == kit.t("10:01:00")  # type: ignore[union-attr]

    kit.run(scenario())


def _missed_fills_scenario(kit: ModuleType, epoch: str) -> tuple[list[object], object]:
    env = kit.make_env(start="10:00:00")
    out: list[object] = []

    async def scenario() -> None:
        await env.open()
        await env.broker.place(kit.buy(1), session=env.token())
        await env.clock.run_until(kit.t("10:00:01"))
        env.broker.disconnect()
        env.ex.schedule_bars([kit.bar("10:01:00")])
        await env.clock.run_until(kit.t("10:02:00"))  # fill happens while disconnected
        before = len(env.sink.facts)
        await env.broker.reconnect(epoch=epoch)  # type: ignore[arg-type]
        out.extend(env.sink.facts[before:])
        await env.broker.place(kit.buy(2), session=env.token())
        await env.broker.drain()
        out.append(env.sink.facts[-1])

    kit.run(scenario())
    return out, env.broker


def test_reconnect_same_epoch_replays_missed_facts(kit: ModuleType) -> None:
    facts, _ = _missed_fills_scenario(kit, "same")
    kinds = [type(f).__name__ for f in facts]
    assert "ResyncFact" not in kinds
    assert kinds[:3] == ["SessionFact", "OrderFact", "TradeFact"]
    assert facts[1].state is OrderState.FILLED  # type: ignore[attr-defined]


def test_reconnect_changed_epoch_resyncs_without_replay(kit: ModuleType) -> None:
    facts, broker = _missed_fills_scenario(kit, "changed")
    resync = [f for f in facts if isinstance(f, ResyncFact)]
    assert len(resync) == 1 and resync[0].reason == "SERVER_RESYNC" and resync[0].coord.epoch == "e2"
    assert not any(isinstance(f, TradeFact) for f in facts[:-1])  # missed fills must be recovered by scanning
    last = facts[-1]
    assert isinstance(last, OrderFact) and last.coord.epoch == "e2" and last.coord.segment == 1
    meta = broker.session_metadata()  # type: ignore[attr-defined]
    assert meta.seq_epoch == "e2"


def test_reconnect_null_epoch_resyncs_and_marks_metadata_unverified(kit: ModuleType) -> None:
    facts, broker = _missed_fills_scenario(kit, "null")
    resync = [f for f in facts if isinstance(f, ResyncFact)]
    assert len(resync) == 1 and resync[0].coord.epoch is None
    assert broker.session_metadata().seq_epoch is None  # type: ignore[attr-defined]
    assert broker.caps(kit.ACC).auth_metadata_before_replay == "UNVERIFIED"  # type: ignore[attr-defined]


def test_visibility_changed_resync(kit: ModuleType) -> None:
    env = kit.make_env()

    async def scenario() -> None:
        await env.open()
        env.broker.inject_visibility_changed(kit.ACC)
        await env.broker.drain()
        last = env.sink.facts[-1]
        assert isinstance(last, ResyncFact) and last.reason == "VISIBILITY_CHANGED"
        assert last.next_seq == env.ex.logs["broker"][kit.ACC].last_seq + 1

    kit.run(scenario())


def test_external_order_encroaches_sellable_and_is_monitor_only(kit: ModuleType) -> None:
    env = kit.make_env()

    async def scenario() -> None:
        await env.open()
        env.ex.inject_external_order(kit.ACC, kit.SYM, Side.SELL, 600, kit.PX)
        assert env.pos().available == 400
        await env.broker.place(kit.sell(1, qty=500), session=env.token())
        assert env.ex.orders[2].reject_code == "E_SELLABLE"
        await env.broker.drain()
        await env.monitor.drain()
        assert not any(isinstance(f, OrderFact) and isinstance(f.order_key, ExtOrderKey) for f in env.sink.facts)
        ext = [f for f in env.msink.orders() if isinstance(f.order_key, ExtOrderKey)]
        assert len(ext) == 1 and ext[0].owner == "manual"
        own_scan = await env.broker.scan_orders(account_id=kit.ACC, trading_day=kit.DAY, page=PageReq())
        mon_scan = await env.monitor.scan_orders(account_id=kit.ACC, trading_day=kit.DAY, page=PageReq())
        assert len(own_scan.items) == 1 and len(mon_scan.items) == 2

    kit.run(scenario())


def test_monitor_faults_unauthorized_forced_liquidation_and_debt(kit: ModuleType) -> None:
    env = kit.make_env()

    async def scenario() -> None:
        await env.open()
        vis = env.monitor.visibility()
        assert (vis.observe_all, vis.external_orders, vis.unlinked_fills) == (True, "PARTIAL", "HIDDEN_IN_STREAM")
        env.ex.inject_unauthorized_owner_event(
            kit.ACC, owner="qpx-rogue", cid=kit.cid(77), symbol=kit.SYM, qty=100, price_e4=kit.PX
        )
        env.ex.inject_forced_liquidation(kit.ACC, kit.SYM, 300, 95_000)
        assert (env.pos().total, env.pos().available, env.pos().frozen) == (700, 700, 0)
        env.ex.inject_unexplained_debt(kit.ACC, 1_234_500)
        await env.broker.drain()
        await env.monitor.drain()
        assert any(f.owner == "qpx-rogue" for f in env.msink.orders())
        assert not any(isinstance(f, OrderFact) and f.owner == "qpx-rogue" for f in env.sink.facts)
        assert not any(isinstance(f, TradeFact) for f in env.msink.facts)  # unlinked fill hidden in stream
        trades = await env.monitor.scan_trades(account_id=kit.ACC, trading_day=kit.DAY, page=PageReq())
        assert [(t.qty, t.owner, t.coord.seq) for t in trades.items] == [(300, "broker", 0)]
        view = await env.monitor.account_view(account_id=kit.ACC, max_age_ms=1000)
        assert view.positions.value is not None and view.positions.value[0].total_qty == 700
        assert view.debts.value is not None and view.debts.value[0].remaining_amount_e4 == 1_234_500

    kit.run(scenario())


def test_full_scenario_replays_bit_identically(kit: ModuleType) -> None:
    def once() -> list[object]:
        env = kit.make_env(start="10:00:00", order_latency_us=200_000)

        async def scenario() -> None:
            await env.open()
            env.ex.faults.place_ack.append("persisted")
            for n in range(1, 6):
                await env.broker.place(kit.buy(n, qty=200, px=kit.PX - n * 100), session=env.token())
            await env.broker.place(kit.sell(6, qty=300), session=env.token())
            env.ex.schedule_bars([kit.bar(f"10:0{m}:00", volume=1500) for m in range(1, 5)])
            await env.clock.run_until(kit.t("10:01:30"))
            await env.broker.cancel(kit.cancel_req(3), session=env.token())
            await env.clock.run_until(kit.t("10:06:00"))

        kit.run(scenario())
        return [msgspec.to_builtins(f) for f in env.sink.facts + env.msink.facts]

    first, second = once(), once()
    assert first == second and len(first) > 20


def test_resync_facts_take_fresh_stream_coordinates(kit: ModuleType) -> None:
    env = kit.make_env()

    async def scenario() -> None:
        await env.open()
        await env.broker.place(kit.buy(1), session=env.token())
        await env.broker.drain()
        env.broker.inject_visibility_changed(kit.ACC)
        await env.broker.drain()
        await env.broker.reconnect(epoch="changed")
        await env.broker.place(kit.buy(2), session=env.token())
        await env.broker.drain()

    kit.run(scenario())
    stream = [f for f in env.sink.facts if isinstance(f, (OrderFact, TradeFact, ResyncFact))]
    coords = [(f.coord.segment, f.coord.seq) for f in stream]
    assert len(coords) == len(set(coords))
    resyncs = [f for f in stream if isinstance(f, ResyncFact)]
    assert [r.reason for r in resyncs] == ["VISIBILITY_CHANGED", "SERVER_RESYNC"]
    assert all(r.next_seq == r.coord.seq + 1 for r in resyncs)
    seqs = [f.coord.seq for f in stream]
    assert seqs == sorted(seqs) and seqs == list(range(1, len(seqs) + 1))
