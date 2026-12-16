"""Unit tests for the 9-item synchronous pre-dispatch gate and post-commit recheck (doc/03 §3.2)."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from qp_contracts.enums import InstrumentClass, Side
from qp_contracts.model.common import ExecDomain as ContractDomain
from qp_contracts.model.common import SessionToken
from qp_contracts.model.market import InstrumentMeta, Quote
from qp_exec.journal import (
    ExecDomain,
    Journal,
    JournalIdentity,
    PauseScope,
    WriteRequest,
    barriers,
    initialize_database,
    orders,
    strategies,
)
from qp_exec.risk import PostCommitRecheck, PreDispatchInput, check_nine_items, check_post_commit

_T0 = 10_000_000


def _setup(tmp_path: Path) -> tuple[Journal, PreDispatchInput]:
    db = tmp_path / "exec.db"
    ident = JournalIdentity(ExecDomain("qmt", "gw1", "qpx-g1"))
    initialize_database(db, ident, "20260401")
    j = Journal.open(db, ident, clock=lambda: _T0)
    with j.transaction() as uow:
        orders.register_actor(uow, "a1")
        strategies.ensure_strategy(uow, "s1")
        ph = strategies.put_blob(uow, "PARAMS", "{}")
        bh = strategies.put_blob(
            uow, "BOOK_CONFIG", '{"book":"main","routes":[{"account_id":"a1","allocation_e4":1000000}]}'
        )
        strategies.register_generation(uow, "s1", strategies.GenerationSpec("ep", "a" * 64, "e" * 64, ph, bh), None)
        strategies.activate_generation(uow, strategies.ActivationRequest("s1", 1, None, None, {"a1": 1_000_000}))
        orders.accept_target(
            uow, orders.TargetSpec("s1", "main", 1, 1, "FULL", "def", _T0, 30_000, _T0 + 30_000_000, "OK")
        )

    sess = SessionToken(
        domain=ContractDomain(broker_id="qmt", gateway_id="gw1", identity="qpx-g1"),
        session_gen="1:s1",
        conn_instance="ci-1",
    )
    meta = InstrumentMeta(
        symbol="600519.SH",
        exchange="SH",
        inst_class=InstrumentClass.MAIN,
        tick_e4=100,
        up_limit_e4=110_000,
        down_limit_e4=90_000,
        suspended=False,
        lot=100,
        source="qmt",
    )
    quote = Quote(symbol="600519.SH", exch_ts_ms=_T0 // 1000, recv_us=_T0, last_e4=100_000, source="qmt", src_gen=1)
    inp = PreDispatchInput(
        strategy_id="s1",
        book_id="main",
        account_id="a1",
        symbol="600519.SH",
        side=Side.BUY,
        entity_id="E1",
        conn_gen="cg:1",
        expected_conn_gen="cg:1",
        generation=1,
        target_id=1,
        abs_deadline_us=_T0 + 30_000_000,
        now_us=_T0 + 1000,
        session=sess,
        expected_conn_instance="ci-1",
        ref_healthy=True,
        ref_gen=2,
        expected_ref_gen=2,
        quote=quote,
        max_quote_age_ms=3000,
        meta=meta,
        price_e4=100_000,
        limit_px_e4=101_000,
    )
    return j, inp


def test_all_nine_pre_dispatch_items_and_post_commit_recheck(tmp_path: Path) -> None:
    j, base = _setup(tmp_path)
    try:
        assert check_nine_items(j.conn, base).ok

        # Item 1: lease mismatch
        assert check_nine_items(j.conn, dataclasses.replace(base, expected_conn_gen="cg:2")).failed_item == 1
        # Item 2: generation mismatch
        assert check_nine_items(j.conn, dataclasses.replace(base, generation=2)).failed_item == 2
        # Item 3: wrong target_id
        assert check_nine_items(j.conn, dataclasses.replace(base, target_id=99)).failed_item == 3
        # Item 4: TTL expired (now_us >= abs_deadline_us)
        assert check_nine_items(j.conn, dataclasses.replace(base, now_us=base.abs_deadline_us)).failed_item == 4
        # Item 5: gateway pause / FEE_OVERFLOW / persistent pause
        assert check_nine_items(j.conn, dataclasses.replace(base, gateway_paused=True)).failed_item == 5
        assert check_nine_items(j.conn, dataclasses.replace(base, fee_overflow_account_frozen=True)).failed_item == 5
        # Closing order NOT blocked by FEE_OVERFLOW opening freeze
        assert check_nine_items(
            j.conn, dataclasses.replace(base, fee_overflow_account_frozen=True, is_opening=False)
        ).ok
        # Item 6: session authenticated_only or conn_instance moved
        assert check_nine_items(j.conn, dataclasses.replace(base, expected_conn_instance="ci-2")).failed_item == 6
        assert check_nine_items(j.conn, dataclasses.replace(base, session=None)).failed_item == 6
        # Item 8: cross-account opposite-direction interlock
        with j.transaction() as uow:
            orders.create_parent(
                uow,
                orders.ParentOrderSpec(
                    "p1", "a1", "s1", "main", "20260401", "600519.SH", "SELL", "def", "m", "def", _T0 + 99999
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
                    "SELL",
                    "E1",
                    "SELL",
                    100,
                    "1:s1",
                    "cg:1",
                    _T0 + 99999,
                    price_e4=100_000,
                ),
            )
        assert check_nine_items(j.conn, base).failed_item == 8
        with j.transaction() as uow:
            orders.abort_before_send(uow, sl.local_order_id)

        # Item 9: RefCache ref_gen moved, quote stale, suspended, price > limit_px_e4
        assert check_nine_items(j.conn, dataclasses.replace(base, expected_ref_gen=1)).failed_item == 9
        assert check_nine_items(j.conn, dataclasses.replace(base, now_us=_T0 + 5_000_000)).failed_item == 9
        assert check_nine_items(j.conn, dataclasses.replace(base, price_e4=102_000)).failed_item == 9

        # Item 5/7: open symbol barrier and persistent pause
        with j.transaction() as uow:
            barriers.open_barrier(
                uow, barriers.BarrierSpec("a1", "monitor_freeze", "MANUAL_HOLD", "SYMBOL", "600519.SH")
            )
        assert check_nine_items(j.conn, base).failed_item == 5
        j.pause(WriteRequest("rk-p1", "pause", "GLOBAL", {}), PauseScope.global_(), "test")
        assert check_nine_items(j.conn, base).failed_item == 5

        # Post-commit zero-await recheck
        assert (
            check_post_commit(
                PostCommitRecheck(_T0 + 1000, base.abs_deadline_us, base.quote, 3000, base.session, "ci-1")
            )
            is None
        )
        assert (
            check_post_commit(
                PostCommitRecheck(base.abs_deadline_us, base.abs_deadline_us, base.quote, 3000, base.session, "ci-1")
            )
            is not None
        )
        assert (
            check_post_commit(
                PostCommitRecheck(_T0 + 1000, base.abs_deadline_us, base.quote, 3000, base.session, "ci-2")
            )
            is not None
        )
    finally:
        j.close()
