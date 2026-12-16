"""Unit tests for qp_monitor MonitorReconciler & MonitorSeqStore (doc/05 §3.1)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import pytest

from qp_broker_sim import (
    SimAccountConfig,
    SimBrokerConfig,
    SimClock,
    SimExchange,
    SimMonitorEventPort,
    SimPosition,
)
from qp_contracts.enums import (
    AccountType,
    CancelState,
    DispatchState,
    FreezeReason,
    InstrumentClass,
    OrderBiz,
    OrderState,
    Side,
    StateSource,
)
from qp_contracts.ids import AccountId, Symbol, TradingDay
from qp_contracts.model.account import (
    AccountView,
    AssetView,
    DebtView,
    OrderPage,
    PageReq,
    PositionView,
    TradePage,
)
from qp_contracts.model.caps import Visibility
from qp_contracts.model.common import ExecDomain, Observed, StreamCoord
from qp_contracts.model.ctl_views import (
    AccountGateView,
    BookLedgerView,
    BookPositionRowView,
    Evidence,
    FreezeAck,
    FreezeScope,
    OpenIntentView,
    UnallocatedView,
)
from qp_contracts.model.facts import (
    CancelResultFact,
    ExtOrderKey,
    OrderFact,
    OwnOrderKey,
    ReplayDoneFact,
    ResyncFact,
    SessionFact,
    TradeFact,
    TradeKey,
)
from qp_contracts.model.market import InstrumentMeta
from qp_contracts.ports.monitor import MonitorSink
from qp_contracts.rules import FeeSchedule, at_us
from qp_monitor import (
    MonitorConfig,
    MonitorConfigError,
    MonitorReconciler,
    MonitorSeqStore,
    ReservationSnapshot,
)

DAY: TradingDay = "20261216"
ACC: AccountId = "acc_main"
SYM: Symbol = "600000.SH"
QPM_DOMAIN = ExecDomain(broker_id="sim", gateway_id="gw1", identity="qpm-grp1")
QPX_DOMAIN = ExecDomain(broker_id="sim", gateway_id="gw1", identity="qpx-grp1")


class FakeClock:
    def __init__(self, t: int = 1_000_000) -> None:
        self.t = t

    def now_us(self) -> int:
        return self.t


class FreezeOnlyControlSpy:
    """Strictly implements ExecControlPort.freeze ONLY (no unfreeze/resume/place/cancel)."""

    def __init__(self, *, fail_next: bool = False) -> None:
        self.calls: list[tuple[FreezeScope, FreezeReason, Evidence]] = []
        self.fail_next = fail_next
        self._id = 0

    async def freeze(self, scope: FreezeScope, reason: FreezeReason, evidence: Evidence) -> FreezeAck:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("injected freeze failure")
        self._id += 1
        self.calls.append((scope, reason, evidence))
        return FreezeAck(barrier_id=self._id, barrier_state_ver=1, audit_id=self._id)


class FakeMonitorPort:
    def __init__(
        self,
        *,
        domain: ExecDomain = QPM_DOMAIN,
        observe_all: bool = True,
        view: AccountView | None = None,
        trades: tuple[TradeFact, ...] = (),
    ) -> None:
        self.domain = domain
        self._observe_all = observe_all
        self.view = view or _make_view(positions=())
        self.trades = trades
        self.sink: MonitorSink | None = None
        self.closed = False

    def visibility(self) -> Visibility:
        return Visibility(observe_all=self._observe_all, external_orders="PARTIAL", unlinked_fills="HIDDEN_IN_STREAM")

    async def subscribe(
        self,
        sink: MonitorSink,
        accounts: Sequence[AccountId],
        start: Literal["STORED", "EARLIEST"],
    ) -> None:
        self.sink = sink

    async def scan_orders(self, *, account_id: AccountId, trading_day: TradingDay, page: PageReq) -> OrderPage:
        return OrderPage(items=(), next_offset=None, truncated=False, obs_us=1_000_000)

    async def scan_trades(self, *, account_id: AccountId, trading_day: TradingDay, page: PageReq) -> TradePage:
        return TradePage(items=self.trades, next_offset=None, truncated=False, obs_us=1_000_000)

    async def account_view(self, *, account_id: AccountId, max_age_ms: int) -> AccountView:
        return self.view

    async def close(self) -> None:
        self.closed = True


class FakeLedger:
    def __init__(
        self,
        *,
        positions: tuple[BookPositionRowView, ...] = (),
        intents: tuple[OpenIntentView, ...] = (),
        reservations: tuple[ReservationSnapshot, ...] = (),
        unallocated: tuple[tuple[Symbol, int], ...] = (),
        debts: tuple[DebtView, ...] = (),
    ) -> None:
        self.positions = positions
        self.intents = intents
        self.reservations = reservations
        self.unalloc_positions = unallocated
        self.debts = debts

    async def account_gates(self, *, account_id: AccountId | None = None) -> tuple[AccountGateView, ...]:
        return ()

    async def book_ledger(self, *, account_id: AccountId) -> BookLedgerView:
        return BookLedgerView(account_id=account_id, cash_rows=(), position_rows=self.positions)

    async def open_intents(self, *, account_id: AccountId) -> tuple[OpenIntentView, ...]:
        return self.intents

    async def active_reservations(self, *, account_id: AccountId) -> tuple[ReservationSnapshot, ...]:
        return self.reservations

    async def unallocated(self, *, account_id: AccountId) -> UnallocatedView:
        return UnallocatedView(account_id=account_id, cash_delta_e4=0, positions=self.unalloc_positions)

    async def known_debts(self, *, account_id: AccountId) -> tuple[DebtView, ...]:
        return self.debts


def _make_view(
    *,
    positions: tuple[PositionView, ...],
    debts: tuple[DebtView, ...] = (),
    freshness: Literal["FRESH", "CACHED", "UNKNOWN"] = "FRESH",
    complete: bool = True,
    obs_us: int = 1_000_000,
) -> AccountView:
    return AccountView(
        account_id=ACC,
        asset=Observed(
            value=AssetView(account_type=AccountType.STOCK, cash_e4=1_000_000_000),
            obs_us=obs_us,
            fetched_us=obs_us,
            freshness=freshness,
            complete=complete,
        ),
        positions=Observed(value=positions, obs_us=obs_us, fetched_us=obs_us, freshness=freshness, complete=complete),
        debts=Observed(value=debts, obs_us=obs_us, fetched_us=obs_us, freshness=freshness, complete=complete),
    )


def _coord(seq: int, *, segment: int = 0) -> StreamCoord:
    return StreamCoord(
        domain=QPM_DOMAIN, session_gen="1:1", account_id=ACC, epoch="e1", segment=segment, seq=seq
    )


def _book_pos(
    total: int,
    *,
    sellable: int | None = None,
    reserved_sell: int = 0,
    pending: int = 0,
) -> BookPositionRowView:
    return BookPositionRowView(
        account_id=ACC,
        strategy_id="strat_a",
        book="main",
        symbol=SYM,
        total_qty=total,
        yesterday_sellable_qty=total if sellable is None else sellable,
        today_bought_qty=0,
        reserved_sell_qty=reserved_sell,
        pending_fill_signed_qty=pending,
        avg_cost_e4=100_000,
    )


def test_reconciler_enforces_independent_qpm_identity_and_observe_all() -> None:
    cfg = MonitorConfig(execution_group="grp1", accounts=(ACC,))
    clock = FakeClock()
    ctrl = FreezeOnlyControlSpy()
    ledger = FakeLedger()

    with pytest.raises(MonitorConfigError):
        MonitorReconciler(
            config=cfg,
            monitor_port=FakeMonitorPort(domain=QPX_DOMAIN),
            ledger=ledger,
            control=ctrl,
            clock=clock,
        )

    with pytest.raises(MonitorConfigError):
        MonitorReconciler(
            config=cfg,
            monitor_port=FakeMonitorPort(domain=QPM_DOMAIN, observe_all=False),
            ledger=ledger,
            control=ctrl,
            clock=clock,
        )


def test_independent_monitor_seq_store_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "qpm_seq.db"
    store = MonitorSeqStore(db_path)
    assert store.record_coord(_coord(1), updated_us=100) is True
    assert store.record_coord(_coord(1), updated_us=101) is False
    assert store.record_coord(_coord(5), updated_us=200) is True
    store.record_resync(_coord(6), next_seq=7, updated_us=300)
    store.record_replay_done(
        ReplayDoneFact(coord=_coord(7), account_id=ACC, start_cursor_seq=1, cursor_seq=7),
        updated_us=400,
    )
    store.close()

    reopened = MonitorSeqStore(db_path)
    wm = reopened.get_watermark(QPM_DOMAIN, ACC)
    assert wm is not None and wm.last_seq == 6 and wm.resync_next_seq == 7
    reopened.close()


def test_unauthorized_northbound_owner_triggers_immediate_p0_freeze_and_isolation() -> None:
    cfg = MonitorConfig(execution_group="grp1", accounts=(ACC,), max_events_per_tick=2)
    clock = FakeClock(2_000_000)
    ctrl = FreezeOnlyControlSpy()
    port = FakeMonitorPort()
    recon = MonitorReconciler(
        config=cfg, monitor_port=port, ledger=FakeLedger(), control=ctrl, clock=clock
    )

    legit = OrderFact(
        coord=_coord(1),
        order_key=OwnOrderKey(domain=QPX_DOMAIN, account_id=ACC, cid="20261216:1:000001"),
        cid="20261216:1:000001",
        owner="qpx-grp1",
        version=1,
        state=OrderState.ACCEPTED,
        state_source=StateSource.BROKER,
        filled_qty=0,
        filled_amount_e4=0,
        cancel_state=CancelState.NONE,
        symbol=SYM,
    )
    rogue_domain = ExecDomain(broker_id="sim", gateway_id="gw1", identity="qpx-rogue")
    rogue_order = OrderFact(
        coord=_coord(2),
        order_key=OwnOrderKey(domain=rogue_domain, account_id=ACC, cid="20261216:9:000001"),
        cid="20261216:9:000001",
        owner="qpx-rogue",
        version=1,
        state=OrderState.ACCEPTED,
        state_source=StateSource.BROKER,
        filled_qty=0,
        filled_amount_e4=0,
        cancel_state=CancelState.NONE,
        symbol=SYM,
    )
    rogue_trade = TradeFact(
        coord=_coord(3),
        trade_key=TradeKey(
            domain=rogue_domain,
            account_id=ACC,
            trading_day=DAY,
            exchange="SH",
            broker_trade_id="TR1",
            broker_order_id="OR1",
        ),
        order_key=OwnOrderKey(domain=rogue_domain, account_id=ACC, cid="20261216:9:000001"),
        cid="20261216:9:000001",
        owner="qpx-rogue",
        symbol=SYM,
        price_e4=100_000,
        qty=100,
        amount_e4=10_000_000,
        trade_us=2_000_000,
    )
    rogue_cancel = CancelResultFact(
        coord=_coord(4),
        cancel_uid=99,
        cancel_key="c:20261216:9:000001",
        cid="20261216:9:000001",
        owner="qpx-rogue",
        accepted=True,
        cancel_state=CancelState.DONE,
    )

    async def scenario() -> None:
        await recon.start()
        recon.enqueue_fact(legit)
        recon.enqueue_fact(rogue_order)
        recon.enqueue_fact(rogue_trade)
        n1 = await recon.drain_tick()
        assert n1 == 2
        assert len(ctrl.calls) == 1
        scope, reason, ev = ctrl.calls[0]
        assert scope == FreezeScope(account_id=ACC, symbol=None)
        assert reason is FreezeReason.EXTERNAL_DIFF and ev.kind == "UNAUTHORIZED_OWNER"

        ctrl.fail_next = True
        recon.enqueue_fact(rogue_cancel)
        n2 = await recon.drain_all()
        assert n2 == 2
        assert recon.error_count == 1
        assert len(ctrl.calls) == 2
        await recon.close()

    asyncio.run(scenario())


def test_covered_by_broker_obs_sellable_encroachment_deduplication() -> None:
    cfg = MonitorConfig(execution_group="grp1", accounts=(ACC,))
    clock = FakeClock(5_000_000)

    # Case 1 (NO false freeze): 600 covered + 400 uncovered; phys.available=400 >= 400 -> OK
    ctrl1 = FreezeOnlyControlSpy()
    ledger1 = FakeLedger(
        positions=(_book_pos(1000, reserved_sell=1000),),
        reservations=(
            ReservationSnapshot(
                account_id=ACC, symbol=SYM, side=Side.SELL, reserved_sell_qty=600, covered_by_broker_obs=True
            ),
            ReservationSnapshot(
                account_id=ACC, symbol=SYM, side=Side.SELL, reserved_sell_qty=400, covered_by_broker_obs=False
            ),
        ),
    )
    view1 = _make_view(positions=(PositionView(symbol=SYM, total_qty=1000, available_qty=400, frozen_qty=600),))
    recon1 = MonitorReconciler(
        config=cfg,
        monitor_port=FakeMonitorPort(view=view1),
        ledger=ledger1,
        control=ctrl1,
        clock=clock,
        reservations=ledger1,
        unallocated=ledger1,
    )

    # Case 2 (TRUE encroachment): phys.available=300 < uncovered=400 -> SELLABLE_ENCROACHED
    ctrl2 = FreezeOnlyControlSpy()
    view2 = _make_view(positions=(PositionView(symbol=SYM, total_qty=1000, available_qty=300, frozen_qty=700),))
    recon2 = MonitorReconciler(
        config=cfg,
        monitor_port=FakeMonitorPort(view=view2),
        ledger=ledger1,
        control=ctrl2,
        clock=clock,
        reservations=ledger1,
        unallocated=ledger1,
    )

    # Case 3 (Total shortage including unallocated): book=500 + unalloc=300 > phys.total=700
    ctrl3 = FreezeOnlyControlSpy()
    ledger3 = FakeLedger(positions=(_book_pos(500),), unallocated=((SYM, 300),))
    view3 = _make_view(positions=(PositionView(symbol=SYM, total_qty=700, available_qty=700),))
    recon3 = MonitorReconciler(
        config=cfg,
        monitor_port=FakeMonitorPort(view=view3),
        ledger=ledger3,
        control=ctrl3,
        clock=clock,
        reservations=ledger3,
        unallocated=ledger3,
    )

    # Case 4 (In-flight unsettled sell fill): book=1000, pending=-200, phys.total=800 -> OK
    ctrl4 = FreezeOnlyControlSpy()
    ledger4 = FakeLedger(positions=(_book_pos(1000, pending=-200),))
    view4 = _make_view(positions=(PositionView(symbol=SYM, total_qty=800, available_qty=800),))
    recon4 = MonitorReconciler(
        config=cfg,
        monitor_port=FakeMonitorPort(view=view4),
        ledger=ledger4,
        control=ctrl4,
        clock=clock,
        reservations=ledger4,
        unallocated=ledger4,
    )

    # Case 5 (Stale Observed skipped without false freeze or updating last_verify_us)
    ctrl5 = FreezeOnlyControlSpy()
    view5 = _make_view(positions=(PositionView(symbol=SYM, total_qty=0, available_qty=0),), freshness="CACHED")
    recon5 = MonitorReconciler(
        config=cfg,
        monitor_port=FakeMonitorPort(view=view5),
        ledger=ledger1,
        control=ctrl5,
        clock=clock,
        reservations=ledger1,
    )

    async def scenario() -> None:
        r1 = await recon1.reconcile_account(ACC)
        assert r1.status == "OK" and not ctrl1.calls and recon1.last_verify_us == 5_000_000

        r2 = await recon2.reconcile_account(ACC)
        assert r2.status == "ANOMALY" and len(ctrl2.calls) == 1
        assert ctrl2.calls[0][1] is FreezeReason.SELLABLE_ENCROACHED
        assert ctrl2.calls[0][0] == FreezeScope(account_id=ACC, symbol=SYM)

        r3 = await recon3.reconcile_account(ACC)
        assert r3.status == "ANOMALY" and ctrl3.calls[0][1] is FreezeReason.SELLABLE_ENCROACHED

        r4 = await recon4.reconcile_account(ACC)
        assert r4.status == "OK" and not ctrl4.calls

        r5 = await recon5.reconcile_account(ACC)
        assert r5.status == "SKIPPED_STALE" and not ctrl5.calls and recon5.last_verify_us is None

    asyncio.run(scenario())


def test_external_diff_forced_liquidation_unexplained_debt_and_fallback_intents() -> None:
    cfg = MonitorConfig(execution_group="grp1", accounts=(ACC,), trading_day=DAY)
    clock = FakeClock(6_000_000)

    forced_trade = TradeFact(
        coord=_coord(0),
        trade_key=TradeKey(
            domain=QPM_DOMAIN,
            account_id=ACC,
            trading_day=DAY,
            exchange="SH",
            broker_trade_id="TF1",
            broker_order_id="BF1",
        ),
        order_key=ExtOrderKey(domain=QPM_DOMAIN, account_id=ACC, scope="forced", order_uid="X1"),
        cid=None,
        owner="broker",
        symbol="000001.SZ",
        price_e4=95_000,
        qty=200,
        amount_e4=19_000_000,
        trade_us=5_500_000,
    )
    view = _make_view(
        positions=(PositionView(symbol=SYM, total_qty=1300, available_qty=1300),),
        debts=(DebtView(kind="FIN", remaining_amount_e4=500_000),),
        obs_us=5_900_000,
    )
    acked_intent = OpenIntentView(
        cid="20261216:1:000001",
        account_id=ACC,
        strategy_id="strat_a",
        book="main",
        generation=1,
        target_id=1,
        symbol=SYM,
        biz=OrderBiz.SELL,
        side=Side.SELL,
        qty=500,
        dispatch_state=DispatchState.ACKED,
        created_us=5_000_000,
    )
    ctrl = FreezeOnlyControlSpy()
    recon = MonitorReconciler(
        config=cfg,
        monitor_port=FakeMonitorPort(view=view, trades=(forced_trade,)),
        ledger=FakeLedger(positions=(_book_pos(1000),), intents=(acked_intent,)),
        control=ctrl,
        clock=clock,
    )

    async def scenario() -> None:
        res = await recon.reconcile_account(ACC)
        assert res.status == "ANOMALY"
        reasons = {reason for _, reason, _ in ctrl.calls}
        assert reasons == {
            FreezeReason.FORCED_LIQUIDATION,
            FreezeReason.EXTERNAL_DIFF,
            FreezeReason.UNEXPLAINED_DEBT,
        }
        rv = recon.runtime_recon_view()
        assert rv.open_anomalies == 3

    asyncio.run(scenario())


def test_reconciler_end_to_end_against_sim_monitor_event_port() -> None:
    """Verify MonitorReconciler integrates seamlessly with SimExchange + SimMonitorEventPort."""
    clock = SimClock(at_us(DAY, "09:30:00"))
    inst = InstrumentMeta(
        symbol=SYM,
        exchange="SH",
        inst_class=InstrumentClass.MAIN,
        tick_e4=100,
        up_limit_e4=110_000,
        down_limit_e4=90_000,
        suspended=False,
        lot=100,
        min_buy_qty=100,
        source="sim",
    )
    sim_cfg = SimBrokerConfig(
        domain=ExecDomain(broker_id="sim", gateway_id="gw1", identity="qpx-main"),
        monitor_identity="qpm-main",
        trading_day=DAY,
        accounts=(
            SimAccountConfig(
                account_id=ACC,
                account_type=AccountType.STOCK,
                cash_e4=1_000_000_000,
                positions=(SimPosition(symbol=SYM, total_qty=1000, available_qty=1000),),
            ),
        ),
        instruments={SYM: inst},
        fees=FeeSchedule(schedule_id="zero", components=()),
    )
    ex = SimExchange(sim_cfg, clock)
    mport = SimMonitorEventPort(ex)
    ctrl = FreezeOnlyControlSpy()
    ledger = FakeLedger(
        positions=(_book_pos(1000),),
        reservations=(
            ReservationSnapshot(
                account_id=ACC, symbol=SYM, side=Side.SELL, reserved_sell_qty=500, covered_by_broker_obs=False
            ),
        ),
    )
    recon = MonitorReconciler(
        config=MonitorConfig(execution_group="main", accounts=(ACC,), trading_day=DAY),
        monitor_port=mport,
        ledger=ledger,
        control=ctrl,
        clock=clock,
        reservations=ledger,
    )

    async def scenario() -> None:
        await recon.start(start="EARLIEST")
        ex.inject_unauthorized_owner_event(
            ACC, owner="qpx-rogue", cid="20261216:9:000001", symbol=SYM, qty=100, price_e4=100_000
        )
        ex.inject_external_order(ACC, SYM, Side.SELL, 600, 100_000)
        ex.inject_forced_liquidation(ACC, SYM, 200, 99_000)
        ex.inject_unexplained_debt(ACC, 777_000)
        await mport.drain()
        await recon.drain_all()

        await recon.reconcile_account(ACC)

        reasons = {r for _, r, _ in ctrl.calls}
        assert FreezeReason.EXTERNAL_DIFF in reasons
        assert FreezeReason.FORCED_LIQUIDATION in reasons
        assert FreezeReason.SELLABLE_ENCROACHED in reasons
        assert FreezeReason.UNEXPLAINED_DEBT in reasons
        assert len(recon.external_orders(ACC)) == 1
        assert recon.session_state == "LIVE"
        await recon.close()

    asyncio.run(scenario())


def test_resync_fact_recorded_in_monitor_seq_store() -> None:
    cfg = MonitorConfig(execution_group="grp1", accounts=(ACC,))
    clock = FakeClock(3_000_000)
    recon = MonitorReconciler(
        config=cfg,
        monitor_port=FakeMonitorPort(),
        ledger=FakeLedger(),
        control=FreezeOnlyControlSpy(),
        clock=clock,
    )

    async def scenario() -> None:
        await recon.on_fact(SessionFact(domain=QPM_DOMAIN, session_gen="1:1", state="LIVE"))
        await recon.on_fact(ResyncFact(coord=_coord(10), next_seq=11, reason="SERVER_RESYNC"))
        wm = recon.seq_store.get_watermark(QPM_DOMAIN, ACC)
        assert wm is not None and wm.resync_next_seq == 11
        await recon.close()

    asyncio.run(scenario())
