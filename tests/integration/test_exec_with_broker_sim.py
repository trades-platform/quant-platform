"""End-to-end integration tests connecting real qp_exec with real qp_broker_sim."""

from __future__ import annotations

import asyncio
from pathlib import Path

from qp_broker_sim import (
    SimAccountConfig,
    SimBrokerConfig,
    SimBrokerPort,
    SimClock,
    SimDataset,
    SimExchange,
    SimMarketDataSource,
)
from qp_contracts.enums import AccountType, InstrumentClass, OrderBiz
from qp_contracts.model.common import ExecDomain as ContractDomain
from qp_contracts.model.market import Bar, InstrumentMeta, Quote, TradingCalendar
from qp_contracts.model.target import (
    BookConfig,
    DirectLimitParams,
    ExecProfile,
    ProfileBounds,
    RouteEntry,
    StrategyTarget,
    TargetLeg,
    TwapFixedParams,
    UniverseConfig,
)
from qp_contracts.money import E4, E8
from qp_contracts.rules import FeeComponent, FeeSchedule, at_us
from qp_exec.actor import AccountActor, AccountTargetBatch, AccountTargetLeg, ActorConfig, ActorDeps
from qp_exec.journal import (
    ExecDomain,
    Journal,
    JournalIdentity,
    barriers,
    initialize_database,
    orders,
    strategies,
    streams,
)
from qp_exec.ledger import get_book_cash, get_book_position, init_book_cash
from qp_exec.ref import RefCache
from qp_exec.reserve import AccountCashSnapshot
from qp_exec.router import AccountRouter, LedgerView, RefView, RouteOptions

DAY = "20260401"
SYM = "600519.SH"
FEE = FeeSchedule(
    schedule_id="cn_a",
    components=(FeeComponent(name="COMMISSION", side="BOTH", rate_e8=25_000, min_e4=5 * E4),),
)
META = InstrumentMeta(
    symbol=SYM,
    exchange="SH",
    inst_class=InstrumentClass.MAIN,
    tick_e4=100,
    up_limit_e4=110_000,
    down_limit_e4=90_000,
    suspended=False,
    lot=100,
    t0=False,
    source="sim",
)


def _bar(start_us: int, end_us: int, px: int, volume: int) -> Bar:
    return Bar(
        symbol=SYM,
        period="1m",
        bar_start_us=start_us,
        bar_end_us=end_us,
        open_e4=px,
        high_e4=px + 200,
        low_e4=px - 200,
        close_e4=px,
        volume=volume,
        amount_e4=px * volume,
        source="sim",
        src_gen=0,
        derivation="NATIVE",
        final=True,
        complete=True,
    )


def _quote(ts_us: int, px: int) -> Quote:
    return Quote(
        symbol=SYM,
        exch_ts_ms=ts_us // 1000,
        recv_us=ts_us,
        last_e4=px,
        bid_px_e4=(px,),
        ask_px_e4=(px + 100,),
        source="sim",
        src_gen=0,
    )


def _setup_stack(
    tmp_path: Path,
    *,
    account_type: AccountType = AccountType.STOCK,
    max_participation_bp: int = 1000,
    cancel_propagation_ms: int = 1900,
) -> tuple[SimClock, SimExchange, SimBrokerPort, RefCache, Journal, AccountActor]:
    t0 = at_us(DAY, "09:30:00")
    clk = SimClock(t0)
    c_dom = ContractDomain(broker_id="sim", gateway_id="gw1", identity="qpx-g1")
    j_dom = ExecDomain("sim", "gw1", "qpx-g1")
    cfg = SimBrokerConfig(
        domain=c_dom,
        monitor_identity="qpm-g1",
        trading_day=DAY,
        accounts=(SimAccountConfig("a1", 500_000 * E4, account_type),),
        instruments={SYM: META},
        fees=FEE,
        max_participation_bp=max_participation_bp,
        cancel_propagation_ms=cancel_propagation_ms,
        exec_period="1m",
    )
    ex = SimExchange(cfg, clk)
    port = SimBrokerPort(ex)
    clk.add_pump(port.drain)

    ds = SimDataset(calendar=TradingCalendar(market="CN_A", days=(DAY,)), instruments={SYM: META})
    ref_src = SimMarketDataSource(ds, clk, roles=frozenset({"REFERENCE"}))
    ref = RefCache(ref_src)

    db = tmp_path / "exec.db"
    ident = JournalIdentity(j_dom)
    initialize_database(db, ident, DAY)
    j = Journal.open(db, ident, clock=clk.now_us)
    with j.transaction() as uow:
        orders.register_actor(uow, "a1")
        streams.init_domain(uow, "a1", observe_all=False, epoch="e1")
        strategies.ensure_strategy(uow, "s1")
        ph = strategies.put_blob(uow, "PARAMS", "{}")
        bh = strategies.put_blob(
            uow, "BOOK_CONFIG", f'{{"book":"main","routes":[{{"account_id":"a1","allocation_e4":{500_000 * E4}}}]}}'
        )
        strategies.register_generation(uow, "s1", strategies.GenerationSpec("ep", "a" * 64, "e" * 64, ph, bh), None)
        strategies.activate_generation(uow, strategies.ActivationRequest("s1", 1, None, None, {"a1": 500_000 * E4}))
        init_book_cash(uow, "a1", "s1", "main", 500_000 * E4)

    actor = AccountActor(
        ActorConfig("a1", account_type, "E1", DAY, FEE),
        ActorDeps(j, port, ref, clk.now_us, lambda sid: "cg:s1" if sid == "s1" else None),
    )
    return clk, ex, port, ref, j, actor


async def _sync_cash_from_broker(port: SimBrokerPort, actor: AccountActor) -> None:
    av = await port.account_view(account_id="a1", max_age_ms=5000)
    asset = av.asset.value
    assert asset is not None
    actor.update_cash_snapshot(
        AccountCashSnapshot(
            account_type=asset.account_type,
            cash_e4=asset.cash_e4,
            frozen_cash_e4=asset.frozen_cash_e4,
            collateral_buy_available_e4=asset.collateral_buy_available_e4,
            obs_us=av.asset.obs_us,
            fetched_us=av.asset.fetched_us,
            freshness=av.asset.freshness,
            complete=av.asset.complete,
        )
    )


def test_e2e_direct_limit_stock_and_credit_lifecycle(tmp_path: Path) -> None:
    async def _run(acct_type: AccountType, subdir: str) -> None:
        d = tmp_path / subdir
        d.mkdir()
        clk, ex, port, ref, j, actor = _setup_stack(d, account_type=acct_type)
        try:
            await ref.ensure_instruments([SYM])
            await ref.subscribe([SYM])
            await port.open(actor, ["a1"], "EARLIEST")
            assert actor.state == "READY"

            q0 = _quote(clk.now_us(), 100_000)
            await ref.on_quote(q0)
            await _sync_cash_from_broker(port, actor)

            enabled_biz = (
                (OrderBiz.BUY, OrderBiz.SELL)
                if acct_type is AccountType.STOCK
                else (OrderBiz.COLLATERAL_BUY, OrderBiz.COLLATERAL_SELL)
            )
            book_cfg = BookConfig(
                book="main",
                capital_e4=500_000 * E4,
                routes=(RouteEntry(account_id="a1", share_e8=E8, allocation_e4=500_000 * E4),),
                universe=UniverseConfig(),
                enabled_biz=enabled_biz,
                exec_default=ExecProfile(name="dl", params=DirectLimitParams(price_anchor="LIMIT")),
                exec_allowed={"dl": ProfileBounds(algo="DirectLimit")},
                max_gross_e4=500_000 * E4,
                max_name_e4=500_000 * E4,
                max_daily_buy_e4=500_000 * E4,
                max_orders_per_min=60,
                max_open_orders=20,
                max_cancels_per_min=60,
                max_signal_age_ms=5000,
                max_ttl_ms=60_000,
            )
            target = StrategyTarget(
                strategy_id="s1",
                book="main",
                generation=1,
                target_id=1,
                mode="FULL",
                legs=(TargetLeg(symbol=SYM, qty=200, limit_px_e4=100_000),),
                asof_us=clk.now_us(),
                ttl_ms=60_000,
            )
            routed = AccountRouter.route(
                target,
                LedgerView(
                    account_caps={"a1": port.caps("a1")},
                    account_gate_open={"a1": True},
                    expected_conn_gen="cg:s1",
                    active_generation=1,
                ),
                RefView(metas={SYM: META}, quotes={SYM: q0}, healthy=True, ref_gen=ref.ref_gen),
                book_cfg,
                RouteOptions(now_us=clk.now_us(), conn_gen="cg:s1", abs_deadline_us=clk.now_us() + 60_000_000),
            )
            assert routed.accepted and len(routed.routed_legs) == 1 and routed.routed_legs[0].blocked == ()

            batch = AccountTargetBatch(
                strategy_id="s1",
                book_id="main",
                generation=1,
                target_id=1,
                conn_gen="cg:s1",
                asof_us=clk.now_us(),
                ttl_ms=60_000,
                abs_deadline_us=clk.now_us() + 60_000_000,
                allocation_e4=500_000 * E4,
                profile=book_cfg.exec_default,
                legs=(AccountTargetLeg(SYM, routed.routed_legs[0].desired_qty, limit_px_e4=100_000),),
            )
            res = await actor.submit_target_batch(batch)
            assert res.status == "FAST_PATH_SENT"
            await port.drain()

            ex.schedule_bars([_bar(at_us(DAY, "09:30:00"), at_us(DAY, "09:31:00"), 100_000, 10_000)])
            await clk.run_until(at_us(DAY, "09:31:00"))

            pos = get_book_position(j.conn, "a1", "s1", "main", SYM)
            cash = get_book_cash(j.conn, "a1", "s1", "main")
            assert pos is not None and pos.total_qty == 200 and pos.today_bought_qty == 200
            assert cash is not None and cash.settled_cash_e4 == (500_000 - 2_005) * E4
            assert j.conn.execute("SELECT COUNT(*) FROM reservations WHERE state != 'RELEASED'").fetchone() == (0,)
            assert j.conn.execute("SELECT COUNT(*) FROM symbol_direction_locks").fetchone() == (0,)
            av_after = await port.account_view(account_id="a1", max_age_ms=5000)
            assert av_after.asset.value is not None and av_after.asset.value.cash_e4 == cash.settled_cash_e4
        finally:
            j.close()

    asyncio.run(_run(AccountType.STOCK, "stock"))
    asyncio.run(_run(AccountType.CREDIT, "credit"))


def test_e2e_twap_fixed_partial_fill_cancel_rollover_and_reissue(tmp_path: Path) -> None:
    async def _run() -> None:
        clk, ex, port, ref, j, actor = _setup_stack(tmp_path, max_participation_bp=1000, cancel_propagation_ms=1900)
        try:
            await ref.ensure_instruments([SYM])
            await ref.subscribe([SYM])
            await port.open(actor, ["a1"], "EARLIEST")
            await ref.on_quote(_quote(clk.now_us(), 100_000))
            await _sync_cash_from_broker(port, actor)

            t0 = clk.now_us()
            twap = ExecProfile(
                name="twap",
                params=TwapFixedParams(
                    duration_ms=120_000, num_slices=2, catch_up_cap_bp=15000, cancel_unfilled_prev=True
                ),
            )
            res = await actor.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    1,
                    "cg:s1",
                    t0,
                    300_000,
                    t0 + 300_000_000,
                    500_000 * E4,
                    twap,
                    (AccountTargetLeg(SYM, 400, limit_px_e4=100_500),),
                )
            )
            assert res.status == "FAST_PATH_SENT"
            await port.drain()

            # Bar 1 (09:30-09:31): vol=1000 -> 10% pool = 100 shares -> partial fill of 100/200 on slice 1!
            ex.schedule_bars([_bar(at_us(DAY, "09:30:00"), at_us(DAY, "09:31:00"), 100_000, 1_000)])
            await clk.run_until(at_us(DAY, "09:31:00"))
            pos1 = get_book_position(j.conn, "a1", "s1", "main", SYM)
            assert pos1 is not None and pos1.total_qty == 100

            # Slot 1 wakeup at 09:31:00 -> P2 CANCEL_SLICE on partial slice 1
            await actor.on_quote(_quote(clk.now_us(), 100_000))
            await actor.on_timer(clk.now_us())
            assert actor.cancel_scheduler.pending_count == 1
            assert (await actor.process_next_cancel()) == "ACK:SENT"

            # Advance past 1.9s cancel propagation -> slice 1 CANCELLED -> auto-emits slice 2 (300 shares)
            await clk.run_until(at_us(DAY, "09:31:01"))
            await actor.on_quote(_quote(clk.now_us(), 100_000))
            await clk.run_until(at_us(DAY, "09:31:03"))
            assert j.conn.execute("SELECT COUNT(*) FROM outbound_orders").fetchone() == (2,)
            row2 = j.conn.execute("SELECT qty, dispatch_state FROM outbound_orders WHERE slice_idx = 2").fetchone()
            assert row2 == (300, "ACKED")

            # Bar 2 fills remaining 300 shares -> total 400, all reservations released, zero open orders
            ex.schedule_bars([_bar(at_us(DAY, "09:32:00"), at_us(DAY, "09:33:00"), 100_000, 10_000)])
            await clk.run_until(at_us(DAY, "09:33:00"))
            pos_final = get_book_position(j.conn, "a1", "s1", "main", SYM)
            assert pos_final is not None and pos_final.total_qty == 400
            assert j.conn.execute("SELECT COUNT(*) FROM reservations WHERE state != 'RELEASED'").fetchone() == (0,)
            assert j.conn.execute("SELECT COUNT(*) FROM outbound_orders WHERE is_closed = 0").fetchone() == (0,)
        finally:
            j.close()

    asyncio.run(_run())


def test_e2e_disconnect_replay_and_changed_epoch_resync_fail_closed(tmp_path: Path) -> None:
    async def _run() -> None:
        clk, ex, port, ref, j, actor = _setup_stack(tmp_path)
        try:
            await ref.ensure_instruments([SYM])
            await ref.subscribe([SYM])
            await port.open(actor, ["a1"], "EARLIEST")
            await ref.on_quote(_quote(clk.now_us(), 100_000))
            await _sync_cash_from_broker(port, actor)

            prof = ExecProfile(name="dl", params=DirectLimitParams(price_anchor="LIMIT"))
            res = await actor.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    1,
                    "cg:s1",
                    clk.now_us(),
                    300_000,
                    clk.now_us() + 300_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg(SYM, 100, limit_px_e4=100_000),),
                )
            )
            assert res.status == "FAST_PATH_SENT"
            await port.drain()

            # 1) Disconnect -> actor FROZEN, RefCache ref_gen bumped; order fills while disconnected
            gen_before = ref.ref_gen
            port.disconnect()
            await port.drain()
            assert actor.state == "FROZEN" and ref.ref_gen > gen_before

            ex.schedule_bars([_bar(at_us(DAY, "09:30:00"), at_us(DAY, "09:31:00"), 100_000, 10_000)])
            await clk.run_until(at_us(DAY, "09:31:00"))
            assert get_book_position(j.conn, "a1", "s1", "main", SYM) is None

            # 2) Same-epoch reconnect replays OrderFact(FILLED) + TradeFact -> READY, 0 leaked reservations
            await port.reconnect(epoch="same")
            assert actor.state == "READY"
            pos = get_book_position(j.conn, "a1", "s1", "main", SYM)
            assert pos is not None and pos.total_qty == 100
            assert j.conn.execute("SELECT COUNT(*) FROM reservations WHERE state != 'RELEASED'").fetchone() == (0,)

            # 3) Changed-epoch reconnect -> ResyncFact(SERVER_RESYNC) opens MANUAL_HOLD barrier, fails closed
            await port.reconnect(epoch="changed")
            assert actor.state in ("FROZEN", "RECONCILING")
            assert not orders.account_gate(j.conn, "a1").open
            assert any(
                b.reason == "SERVER_RESYNC" and b.state == "MANUAL_HOLD" for b in barriers.open_barriers(j.conn, "a1")
            )

            # Subsequent VISIBILITY_CHANGED takes a fresh (segment, seq) without event_inbox collision
            port.inject_visibility_changed("a1")
            await port.drain()
            assert any(b.reason == "VISIBILITY_CHANGED" for b in barriers.open_barriers(j.conn, "a1"))

            # Any new order while frozen MUST be blocked
            await ref.on_quote(_quote(clk.now_us(), 100_000))
            blocked = await actor.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    2,
                    "cg:s1",
                    clk.now_us(),
                    30_000,
                    clk.now_us() + 30_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg(SYM, 200, limit_px_e4=100_000),),
                )
            )
            assert blocked.status == "BLOCKED"
        finally:
            j.close()

    asyncio.run(_run())


def test_e2e_supersede_cancel_replan_fill(tmp_path: Path) -> None:
    """T1 rests below the market; T2 supersedes it -> P1 cancel (1.9s propagation) -> re-plan -> fill on the first
    bar starting at or after the re-planned send, at that bar's end."""

    async def _run() -> None:
        clk, ex, port, ref, j, actor = _setup_stack(tmp_path)
        try:
            await ref.ensure_instruments([SYM])
            await ref.subscribe([SYM])
            await port.open(actor, ["a1"], "EARLIEST")
            await clk.run_until(at_us(DAY, "09:31:03"))
            await ref.on_quote(_quote(clk.now_us(), 100_000))
            await _sync_cash_from_broker(port, actor)
            prof = ExecProfile(name="dl", params=DirectLimitParams(price_anchor="LIMIT"))

            def batch(tid: int, qty: int, px: int) -> AccountTargetBatch:
                now = clk.now_us()
                return AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    tid,
                    "cg:s1",
                    now,
                    180_000,
                    now + 180_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg(SYM, qty, limit_px_e4=px),),
                )

            t1 = await actor.submit_target_batch(batch(1, 100, 99_000))  # below every later low: never fills
            assert t1.status == "FAST_PATH_SENT"
            ex.schedule_bars(
                [
                    _bar(at_us(DAY, "09:31:00"), at_us(DAY, "09:32:00"), 100_000, 10_000),
                    _bar(at_us(DAY, "09:32:00"), at_us(DAY, "09:33:00"), 100_000, 10_000),
                ]
            )
            t2 = await actor.submit_target_batch(batch(2, 200, 100_000))
            assert t2.status == "SUPERSEDING"
            assert await actor.on_timer(clk.now_us()) == []  # old order still live
            assert (await actor.process_next_cancel()) == "ACK:SENT"

            await clk.run_until(at_us(DAY, "09:31:05"))  # past the 1.9s cancel propagation
            old = orders.get_outbound(j.conn, t1.local_order_ids[0])
            assert old is not None and old.is_closed == 1 and old.gateway_state == "CANCELLED"
            await ref.on_quote(_quote(clk.now_us(), 100_000))
            replanned = await actor.on_timer(clk.now_us())
            assert [r.status for r in replanned] == ["QUEUED"]
            sent_us = clk.now_us()
            (oid,) = replanned[0].local_order_ids
            assert (await actor.dispatch_prepared(oid)).status == "FAST_PATH_SENT"

            await clk.run_until(at_us(DAY, "09:33:00"))
            trades = [t for t in ex.trades if t.order.symbol == SYM]
            assert len(trades) == 1 and trades[0].qty == 200
            # 09:31 started before the send; the 09:32 bar is the first eligible one and fills at its end.
            assert sent_us > at_us(DAY, "09:31:00") and trades[0].trade_us == at_us(DAY, "09:33:00")
            pos = get_book_position(j.conn, "a1", "s1", "main", SYM)
            assert pos is not None and pos.total_qty == 200
            state = j.conn.execute("SELECT state FROM strategy_targets WHERE target_id = 2").fetchone()
            assert state == ("WORKING",)
            assert barriers.open_barriers(j.conn, "a1") == [] and orders.account_gate(j.conn, "a1").open
        finally:
            j.close()

    asyncio.run(_run())
