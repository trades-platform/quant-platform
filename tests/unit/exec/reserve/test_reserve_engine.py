"""Unit tests for two-tier conservative reservations (STOCK/CREDIT, T+1/T+0, covered_by_broker_obs)."""

from __future__ import annotations

from pathlib import Path

from qp_contracts.enums import AccountType, BlockedReason, OrderBiz, Side
from qp_contracts.money import E4
from qp_contracts.rules import FeeComponent, FeeSchedule
from qp_exec.journal import ExecDomain, Journal, JournalIdentity, initialize_database, orders
from qp_exec.reserve import (
    AccountCashSnapshot,
    ReserveRequest,
    evaluate_reservation,
    mark_covered_by_broker_obs,
    sync_reservation_after_terminal,
)

_FEE = FeeSchedule(
    schedule_id="std",
    components=(FeeComponent(name="COMMISSION", side="BOTH", rate_e8=25_000, min_e4=5 * E4),),
)


def _open_journal(tmp_path: Path) -> Journal:
    db = tmp_path / "exec.db"
    ident = JournalIdentity(ExecDomain("qmt", "gw1", "qpx-g1"))
    initialize_database(db, ident, "20260401")
    j = Journal.open(db, ident, clock=lambda: 1000)
    with j.transaction() as uow:
        orders.register_actor(uow, "a1")
    return j


def test_stock_buy_two_tier_and_covered_by_broker_obs_dedup(tmp_path: Path) -> None:
    j = _open_journal(tmp_path)
    try:
        req = ReserveRequest(
            account_id="a1",
            account_type=AccountType.STOCK,
            strategy_id="s1",
            book_id="main",
            symbol="600519.SH",
            biz=OrderBiz.BUY,
            side=Side.BUY,
            qty=100,
            price_e4=100 * E4,
            fee_schedule=_FEE,
            allocation_e4=15_000 * E4,
        )
        # Physical cash 15_000 yuan: notional=10_000, fee_ub=5 -> ok!
        snap = AccountCashSnapshot(
            account_type=AccountType.STOCK, cash_e4=15_000 * E4, obs_us=900, freshness="FRESH", complete=True
        )
        out = evaluate_reservation(j.conn, req, snap)
        assert out.ok and out.reserved_cash_e4 == 10_000 * E4 and out.reserved_fee_e4 == 5 * E4

        # Insert an uncovered held reservation of 10_005 yuan at ts=1000
        with j.transaction() as uow:
            uow.conn.execute(
                "INSERT INTO reservations(account_id, account_type, strategy_id, book_id, symbol, biz,"
                " reserved_cash_e4, reserved_fee_e4, obs_freshness, covered_by_broker_obs,"
                " state, created_us, updated_us)"
                " VALUES ('a1','STOCK','s1','main','600519.SH','BUY',?,?, 'FRESH', 0, 'HELD', 1000, 1000)",
                (out.reserved_cash_e4, out.reserved_fee_e4),
            )
        # Another 6_000 yuan order from s2 fails physical cash (15_000 - 10_005 = 4_995 < 6_005)
        req_s2 = ReserveRequest(
            account_id="a1",
            account_type=AccountType.STOCK,
            strategy_id="s2",
            book_id="main",
            symbol="000001.SZ",
            biz=OrderBiz.BUY,
            side=Side.BUY,
            qty=600,
            price_e4=10 * E4,
            fee_schedule=_FEE,
            allocation_e4=20_000 * E4,
        )
        assert not evaluate_reservation(j.conn, req_s2, snap).ok

        # Fresh broker AccountView at obs_us=1200 already reflects s1's order -> no double deduct!
        with j.transaction() as uow:
            assert mark_covered_by_broker_obs(uow, "a1", obs_us=1200) == 1
        snap_after = AccountCashSnapshot(
            account_type=AccountType.STOCK, cash_e4=7_000 * E4, obs_us=1200, freshness="FRESH", complete=True
        )
        assert evaluate_reservation(j.conn, req_s2, snap_after).ok
    finally:
        j.close()


def test_t1_vs_t0_sell_and_credit_none_and_unverified_debt_guards(tmp_path: Path) -> None:
    j = _open_journal(tmp_path)
    try:
        with j.transaction() as uow:
            uow.conn.execute(
                "INSERT INTO book_ledger_positions(account_id, strategy_id, book_id, symbol, total_qty,"
                " yesterday_sellable_qty, today_bought_qty, updated_us)"
                " VALUES ('a1','s1','main','600519.SH',300,100,200,1000)"
            )
        sell_200 = ReserveRequest(
            account_id="a1",
            account_type=AccountType.STOCK,
            strategy_id="s1",
            book_id="main",
            symbol="600519.SH",
            biz=OrderBiz.SELL,
            side=Side.SELL,
            qty=200,
            price_e4=10 * E4,
            fee_schedule=_FEE,
            allocation_e4=100_000 * E4,
            t0=False,
        )
        snap = AccountCashSnapshot(account_type=AccountType.STOCK, cash_e4=0)
        res_t1 = evaluate_reservation(j.conn, sell_200, snap)
        assert not res_t1.ok and res_t1.blocked is BlockedReason.T1_UNSELLABLE

        # T+0 allows selling 200 out of total_qty=300
        sell_t0 = ReserveRequest(
            account_id="a1",
            account_type=AccountType.STOCK,
            strategy_id="s1",
            book_id="main",
            symbol="600519.SH",
            biz=OrderBiz.SELL,
            side=Side.SELL,
            qty=200,
            price_e4=10 * E4,
            fee_schedule=_FEE,
            allocation_e4=100_000 * E4,
            t0=True,
        )
        assert evaluate_reservation(j.conn, sell_t0, snap).ok

        # CREDIT: None collateral_buy_available_e4 NEVER coerced to 0; unverified debts require baseline
        c_req = ReserveRequest(
            account_id="a1",
            account_type=AccountType.CREDIT,
            strategy_id="s1",
            book_id="main",
            symbol="600519.SH",
            biz=OrderBiz.COLLATERAL_BUY,
            side=Side.BUY,
            qty=100,
            price_e4=10 * E4,
            fee_schedule=_FEE,
            allocation_e4=100_000 * E4,
        )
        snap_none = AccountCashSnapshot(account_type=AccountType.CREDIT, collateral_buy_available_e4=None)
        assert not evaluate_reservation(j.conn, c_req, snap_none).ok

        snap_debt = AccountCashSnapshot(
            account_type=AccountType.CREDIT, collateral_buy_available_e4=50_000 * E4, has_unverified_debts=True
        )
        res_debt = evaluate_reservation(j.conn, c_req, snap_debt)
        assert not res_debt.ok and res_debt.blocked is BlockedReason.UNSUPPORTED

        with j.transaction() as uow:
            uow.conn.execute(
                "INSERT INTO ledger_opening_baselines(trading_day, account_id, bucket_type, approved_by, approved_us)"
                " VALUES ('20260401','a1','UNALLOCATED','op',1000)"
            )
        assert evaluate_reservation(j.conn, c_req, snap_debt).ok
    finally:
        j.close()


def test_sync_reservation_after_terminal_keeps_unsettled_fill_freeze(tmp_path: Path) -> None:
    j = _open_journal(tmp_path)
    try:
        with j.transaction() as uow:
            orders.create_parent(
                uow,
                orders.ParentOrderSpec(
                    "p1", "a1", "s1", "main", "20260401", "600519.SH", "BUY", "def", "m", "def", 9999, total_qty=100
                ),
            )
            sl = orders.prepare_slice(
                uow,
                orders.SliceIntent(
                    "p1",
                    1,
                    "a1",
                    "s1",
                    "main",
                    1,
                    1,
                    "20260401",
                    "600519.SH",
                    "BUY",
                    "E1",
                    "BUY",
                    100,
                    "1:s1",
                    "cg:1",
                    9999,
                    price_e4=10 * E4,
                    dispatch_state="DISPATCHING",
                    reservation=orders.ReservationSpec(reserved_cash_e4=1000 * E4, reserved_fee_e4=5 * E4),
                ),
            )
            # Terminal CANCELLED with filled=60, settled=0 -> release ONLY 40 unfilled, keep 60*10=600 cash!
            orders.apply_order_fact(
                uow,
                orders.OrderProjection(
                    sl.local_order_id, "u1", 1, "CANCELLED", "BROKER", True, filled_qty=60, filled_amount_e4=600 * E4
                ),
            )
            unfilled = sync_reservation_after_terminal(uow, sl.local_order_id)
        assert unfilled == 40
        row = j.conn.execute(
            "SELECT state, reserved_cash_e4, reserved_fee_e4 FROM reservations WHERE reservation_id=?",
            (sl.reservation_id,),
        ).fetchone()
        assert row == ("SETTLED_PENDING_BROKER", 600 * E4, 5 * E4)

        # Once all 60 fills settle, sync releases completely!
        with j.transaction() as uow:
            uow.conn.execute(
                "UPDATE outbound_orders SET settled_trade_qty = 60 WHERE local_order_id = ?", (sl.local_order_id,)
            )
            sync_reservation_after_terminal(uow, sl.local_order_id)
        row2 = j.conn.execute(
            "SELECT state, reserved_cash_e4, reserved_fee_e4 FROM reservations WHERE reservation_id=?",
            (sl.reservation_id,),
        ).fetchone()
        assert row2 == ("RELEASED", 0, 0)
    finally:
        j.close()
