"""qp-exec runtime assembly end to end.

qp-ctl long ops drive a real strategy-host child over stdio against the sim broker.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable
from typing import Any

import msgspec
import pytest

from qp_contracts.ctl.actions import (
    ACTIONS,
    EmptyParams,
    InstanceCtx,
    OperationQueryParams,
    ShutdownAbortParams,
    ShutdownParams,
    ShutdownVerifyParams,
    StrategyOptParams,
    StratStartParams,
    StratStopParams,
    StratSwitchParams,
)
from qp_contracts.ctl.client import CtlClient, CtlClientEvent, CtlConnected, CtlRequestMeta, CtlResponseReceived
from qp_contracts.ctl.messages import CtlResp
from qp_contracts.model.account import TradePage
from qp_contracts.model.common import ExecDomain as WireDomain
from qp_contracts.model.facts import SessionFact
from qp_contracts.model.target import StrategyTarget, TargetLeg
from qp_exec.actor import AccountTargetBatch, AccountTargetLeg
from qp_exec.app import FactRouter, read_status
from qp_exec.app import status as status_mod
from qp_exec.app.drain import _pages
from qp_exec.app.pump import ActorHost
from qp_exec.journal import BootPreflightError, ExecDbLock, Journal, LockConflictError, pauses
from qp_exec.journal.errors import IdentityMismatchError
from qp_exec.journal.model import JournalIdentity
from qp_exec.link import LinkSessionInfo


class Ctl:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer
        self.cc = CtlClient(client_name="qp-cli", expected_env="sim", expected_execution_group="g1")
        self.events: list[CtlClientEvent] = []
        self.n = 0

    @classmethod
    async def open(cls, addr: tuple[str, int]) -> Ctl:
        c = cls(*(await asyncio.open_connection(*addr)))
        c.cc.start(now_us=1)
        await c._flush()
        await c._until(lambda e: isinstance(e, CtlConnected))
        return c

    async def _flush(self) -> None:
        self.writer.write(self.cc.data_to_send())
        await self.writer.drain()

    async def _until(self, pred: Callable[[CtlClientEvent], bool]) -> CtlClientEvent:
        while True:
            for i, ev in enumerate(self.events):
                if pred(ev):
                    return self.events.pop(i)
            chunk = await asyncio.wait_for(self.reader.read(65536), 10)
            assert chunk, "ctl connection closed"
            self.events.extend(self.cc.receive_data(chunk, now_us=2))

    async def call(self, action: str, params: msgspec.Struct, scope: str = "GLOBAL") -> CtlResp:
        meta = CtlRequestMeta(scope_key=scope)
        if ACTIONS[action].kind == "write":
            w = self.cc.welcome
            assert w is not None
            self.n += 1
            ctx = InstanceCtx(env=w.env, execution_group=w.execution_group, db_id=w.db_id, boot_seq=w.boot_seq)
            meta = CtlRequestMeta(scope_key=scope, ctx=ctx, request_key=f"rk-{self.n}")
        rid = self.cc.request(action, params, now_us=3, meta=meta)
        await self._flush()
        ev = await self._until(lambda e: isinstance(e, CtlResponseReceived) and e.resp.req_id == rid)
        assert isinstance(ev, CtlResponseReceived)
        return ev.resp

    async def ok(self, action: str, params: msgspec.Struct, scope: str = "GLOBAL") -> Any:
        resp = await self.call(action, params, scope)
        assert resp.status == "OK", (action, resp.code, resp.field)
        assert isinstance(resp.result, msgspec.Raw)
        return msgspec.msgpack.decode(resp.result, type=ACTIONS[action].result_type)

    async def wait_op(self, op_id: str, timeout: float = 20.0) -> Any:
        async def poll() -> Any:
            while True:
                op = await self.ok("operation", OperationQueryParams(operation_id=op_id))
                if op.state not in ("ACCEPTED", "RUNNING"):
                    return op
                await asyncio.sleep(0.02)

        return await asyncio.wait_for(poll(), timeout)

    async def close(self) -> None:
        self.writer.close()
        await self.writer.wait_closed()


async def _eventually(pred: Callable[[], bool], timeout: float = 20.0) -> None:
    async def loop() -> None:
        while not pred():
            await asyncio.sleep(0.02)

    await asyncio.wait_for(loop(), timeout)


def _run(stack_factory: Any, body: Callable[[Any], Awaitable[None]], **kw: Any) -> Any:
    stack = stack_factory(**kw)

    async def main() -> None:
        await stack.runtime.start()
        stack.start_driver()
        try:
            await body(stack)
        finally:
            await stack.stop_driver()
            if stack.runtime._journal is not None:
                await stack.runtime.close()

    asyncio.run(main())
    return stack


def test_start_trade_stop_then_clean_shutdown(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        rt = st.runtime
        st.deploy_and_activate()
        await rt.c.ref.ensure_instruments(["600519.SH"])
        await rt.c.ref.subscribe(["600519.SH"])
        cli = await Ctl.open(rt.c.ctl.address)
        cat = (await cli.ok("strategy_catalog", StrategyOptParams(strategy_id="s1"))).items[0]
        start = await cli.ok(
            "strat_start",
            StratStartParams(strategy_id="s1", generation=1, expected_desired_ver=cat.desired_ver),
            "STRATEGY:s1",
        )
        assert (await cli.wait_op(start.operation_id)).state == "SUCCEEDED"
        sessions = (await cli.ok("strategy_sessions", EmptyParams())).items
        assert sessions[0].process.proc_state == "LIVE" and sessions[0].lease_conn_gen is not None

        def order_rows() -> list[tuple[object, ...]]:
            return rt.journal.conn.execute(
                "SELECT dispatch_state, is_closed, qty FROM outbound_orders WHERE strategy_id = 's1'"
            ).fetchall()

        await _eventually(lambda: bool(order_rows()) and (st.tmp / "acks.txt").exists())
        assert order_rows()[0][2] == 200 and (st.tmp / "acks.txt").read_text().split() == ["ACCEPTED"]

        cat = (await cli.ok("strategy_catalog", StrategyOptParams(strategy_id="s1"))).items[0]
        stop = await cli.ok(
            "strat_stop",
            StratStopParams(
                strategy_id="s1", generation=1, expected_desired_ver=cat.desired_ver, run_id=sessions[0].process.run_id
            ),
            "STRATEGY:s1",
        )
        assert (await cli.wait_op(stop.operation_id)).state == "SUCCEEDED"
        cat = (await cli.ok("strategy_catalog", StrategyOptParams(strategy_id="s1"))).items[0]
        assert (cat.desired_state, cat.cleared) == ("STOPPED", True)
        assert [r[1] for r in order_rows()] == [1]

        info = await cli.ok("runtime_info", EmptyParams())
        assert info.lifecycle.state == "RUNNING" and info.actors[0].readiness == "READY"
        await cli.ok("shutdown", ShutdownParams(reason="eod"))
        await asyncio.wait_for(rt.wait_stopped(), 20)
        await cli.close()

    st = _run(stack_factory, body, mode="trade")
    status = read_status(st.config.status_path)
    assert status is not None and status.lifecycle_state == "STOPPED_CLEAN" and status.boot_seq == 1
    with Journal.open(st.config.db_path, JournalIdentity(st.config.domain)) as j:
        assert j.cold_start_report.branch == "CLEAN" and j.boot_seq == 2


def test_child_crash_stops_strategy_without_restart_and_alerts(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        rt = st.runtime
        st.deploy_and_activate()
        cli = await Ctl.open(rt.c.ctl.address)
        cat = (await cli.ok("strategy_catalog", StrategyOptParams(strategy_id="s1"))).items[0]
        start = await cli.ok(
            "strat_start",
            StratStartParams(strategy_id="s1", generation=1, expected_desired_ver=cat.desired_ver),
            "STRATEGY:s1",
        )
        await cli.wait_op(start.operation_id)

        async def stopped() -> Any:
            while True:
                item = (await cli.ok("strategy_catalog", StrategyOptParams(strategy_id="s1"))).items[0]
                if item.desired_state == "STOPPED":
                    return item
                await asyncio.sleep(0.02)

        item = await asyncio.wait_for(stopped(), 20)
        assert item.stop_reason == "CRASHED(3)"
        await _eventually(lambda: any(json.loads(b)["kind"] == "strategy_crashed" for b in st.alerts))
        await asyncio.sleep(0.2)
        assert rt.c.children.current("s1") is None
        sessions = (await cli.ok("strategy_sessions", EmptyParams())).items
        assert sessions[0].process.proc_state == "CRASHED" and sessions[0].lease_conn_gen is None
        await cli.close()

    _run(stack_factory, body, mode="crash", webhook=True)


def test_abnormal_exit_reboots_unclean_with_emergency_pause(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        assert st.runtime.status.flush()
        status = read_status(st.config.status_path)
        assert status is not None and status.lifecycle_state == "RUNNING" and status.ctl_addr
        assert status.status_ver == st.runtime.status.current.status_ver

    st = _run(stack_factory, body)
    second = stack_factory(webhook=True, boot_seq=2)

    async def reboot() -> None:
        await second.runtime.start()
        try:
            j = second.runtime.journal
            assert j.cold_start_report.branch == "UNCLEAN" and j.boot_seq == 2
            kinds = [p.kind for p in pauses.list_active(j.conn) if p.scope.scope_type == "GLOBAL"]
            assert kinds == ["EMERGENCY"]
            assert second.runtime.exec_state() == "PAUSED"
        finally:
            await second.runtime.close()

    asyncio.run(reboot())
    assert st.config.db_path == second.config.db_path


def test_second_exec_on_same_db_is_refused_by_the_lifecycle_lock(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        other = stack_factory()
        st.runtime.status.flush()
        live = read_status(st.config.status_path)
        assert live is not None and live.lifecycle_state == "RUNNING"
        with pytest.raises(LockConflictError):
            await other.runtime.start()
        # the refused instance never publishes STARTING over the live instance's status file
        assert other.runtime.status.current.status_ver == 0
        assert read_status(st.config.status_path) == live
        assert st.runtime.journal.boot_seq == 1

    _run(stack_factory, body)


@pytest.mark.parametrize("variant", ["cap-lowered", "account-removed"])
def test_capital_cap_below_activated_allocation_refuses_boot_without_side_effects(
    stack_factory: Any, variant: str
) -> None:
    async def body(st: Any) -> None:
        st.deploy_and_activate()
        cli = await Ctl.open(st.runtime.c.ctl.address)
        await cli.ok("shutdown", ShutdownParams(reason="eod"))
        await asyncio.wait_for(st.runtime.wait_stopped(), 20)
        await cli.close()

    st = _run(stack_factory, body)
    status_before = st.config.status_path.read_bytes()
    db_before = st.config.db_path.read_bytes()
    stopped = read_status(st.config.status_path)
    assert stopped is not None and stopped.lifecycle_state == "STOPPED_CLEAN"
    cap = st.config.accounts[0].capital_cap_e4  # the activated route allocates exactly this much

    refused = stack_factory(cap=cap - 1) if variant == "cap-lowered" else stack_factory(accounts=("a2",))
    with pytest.raises(BootPreflightError) as info:
        asyncio.run(refused.runtime.start())
    assert info.value.code == "E_CAPITAL_CAP_BELOW_ALLOCATION"
    (detail,) = info.value.details
    assert detail == {
        "account_id": "a1",
        "total_allocation_e4": cap,
        "capital_cap_e4": cap - 1 if variant == "cap-lowered" else None,
        "strategies": ["s1"],
    }
    assert refused.runtime.status.current.status_ver == 0  # STARTING was never published
    assert st.config.status_path.read_bytes() == status_before
    assert st.config.db_path.read_bytes() == db_before
    with ExecDbLock.acquire(st.config.db_path):
        pass

    fixed = stack_factory(boot_seq=2)

    async def reboot() -> None:
        await fixed.runtime.start()
        try:
            j = fixed.runtime.journal
            assert (j.cold_start_report.branch, j.boot_seq) == ("CLEAN", 2)
            kinds = [p.kind for p in pauses.list_active(j.conn) if p.scope.scope_type == "GLOBAL"]
            assert "EMERGENCY" not in kinds and j.cold_start_report.held_accounts == ()
        finally:
            await fixed.runtime.close()

    asyncio.run(reboot())


def _orders(rt: Any) -> list[tuple[Any, ...]]:
    return rt.journal.conn.execute(
        "SELECT generation, is_closed, dispatch_state FROM outbound_orders WHERE strategy_id = 's1' ORDER BY 1"
    ).fetchall()


async def _place_gen1_order(st: Any) -> None:
    """Fast-path one gen-1 order through intake while a lease is held, then drop the lease (no live child)."""
    rt = st.runtime
    await rt.c.ref.ensure_instruments(["600519.SH"])
    await rt.c.ref.subscribe(["600519.SH"])
    for host in rt.c.hosts.values():
        await host.refresh_cash(rt.broker)
    await asyncio.sleep(0.05)
    conn_gen = rt.c.hub._leases.acquire("s1")
    info = LinkSessionInfo(strategy_id="s1", book="main", generation=1, run_id="1:1", conn_gen=conn_gen, session_id="x")
    tgt = StrategyTarget(
        strategy_id="s1",
        book="main",
        generation=1,
        target_id=1,
        mode="FULL",
        legs=(TargetLeg(symbol="600519.SH", qty=200, limit_px_e4=100_000),),
        asof_us=st.clk.now_us(),
        ttl_ms=120_000,
    )
    assert (await rt.c.intake.submit(info, tgt)).ack.status == "ACCEPTED"
    rt.c.hub._leases.release("s1", conn_gen)
    await _eventually(lambda: _orders(rt) == [(1, 0, "ACKED")])


def test_drain_needs_live_session_and_two_quiet_broker_scans(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        rt = st.runtime
        cli = await Ctl.open(rt.c.ctl.address)
        st.proxy.ghost_open = True
        await cli.ok("shutdown", ShutdownParams(reason="eod"))
        await asyncio.sleep(0.4)
        assert rt.lifecycle_state() == "DRAINING"
        st.proxy.ghost_open = False
        st.proxy.offline = True
        await asyncio.sleep(0.4)
        assert rt.lifecycle_state() == "DRAINING"
        st.proxy.offline = False
        await asyncio.wait_for(rt.wait_stopped(), 20)
        await cli.close()

    st = _run(stack_factory, body)
    status = read_status(st.config.status_path)
    assert status is not None and status.lifecycle_state == "STOPPED_CLEAN"


def test_switch_from_stopped_strategy_still_cancels_old_generation_orders(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        rt = st.runtime
        cfg = st.deploy_and_activate()
        await _place_gen1_order(st)
        assert st.register_generation(cfg) == 2
        cli = await Ctl.open(rt.c.ctl.address)
        sw = StratSwitchParams(strategy_id="s1", target_generation=2, expected_active_generation=1, expected_book_ver=0)
        op = await cli.ok("strat_switch", sw, "STRATEGY:s1")
        assert (await cli.wait_op(op.operation_id)).state == "SUCCEEDED"
        assert [r[:2] for r in _orders(rt)] == [(1, 1)]
        cat = (await cli.ok("strategy_catalog", StrategyOptParams(strategy_id="s1"))).items[0]
        assert (cat.active_generation, cat.cleared) == (2, True)
        await cli.close()

    _run(stack_factory, body)


def test_switch_conflict_on_running_strategy_leaves_it_stopped(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        rt = st.runtime
        cfg = st.deploy_and_activate()
        assert st.register_generation(msgspec.structs.replace(cfg, book="other")) == 2
        cli = await Ctl.open(rt.c.ctl.address)
        cat = (await cli.ok("strategy_catalog", StrategyOptParams(strategy_id="s1"))).items[0]
        start = StratStartParams(strategy_id="s1", generation=1, expected_desired_ver=cat.desired_ver)
        assert (
            await cli.wait_op((await cli.ok("strat_start", start, "STRATEGY:s1")).operation_id)
        ).state == "SUCCEEDED"
        sw = StratSwitchParams(strategy_id="s1", target_generation=2, expected_active_generation=1, expected_book_ver=0)
        op = await cli.wait_op((await cli.ok("strat_switch", sw, "STRATEGY:s1")).operation_id)
        assert (op.state, op.reason) == ("FAILED", "E_CONFLICT")
        cat = (await cli.ok("strategy_catalog", StrategyOptParams(strategy_id="s1"))).items[0]
        assert (cat.desired_state, cat.stop_reason, cat.active_generation) == ("STOPPED", "SWITCH_CONFLICT", 1)
        assert rt.c.children.current("s1") is None
        await cli.close()

    _run(stack_factory, body, mode="idle")


def test_journal_fault_freezes_every_gate_fail_closed(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        rt = st.runtime
        st.deploy_and_activate()
        await rt.c.ref.ensure_instruments(["600519.SH"])
        await rt.c.ref.subscribe(["600519.SH"])
        await rt.c.hosts["a1"].refresh_cash(rt.broker)
        await asyncio.sleep(0.05)
        rt._on_fault(sqlite3.OperationalError("disk I/O error"))
        host = rt.c.hosts["a1"]
        assert host.frozen and not host.gate_open and not rt.accounts()[0].actor_ready
        conn_gen = rt.c.hub._leases.acquire("s1")
        info = LinkSessionInfo(
            strategy_id="s1", book="main", generation=1, run_id="1:1", conn_gen=conn_gen, session_id="x"
        )
        tgt = StrategyTarget(
            strategy_id="s1",
            book="main",
            generation=1,
            target_id=1,
            mode="FULL",
            legs=(TargetLeg(symbol="600519.SH", qty=200, limit_px_e4=100_000),),
            asof_us=st.clk.now_us(),
            ttl_ms=60_000,
        )
        assert (await rt.c.intake.submit(info, tgt)).ack.code == "E_NOT_READY"
        batch = AccountTargetBatch(
            "s1",
            "main",
            1,
            1,
            conn_gen,
            st.clk.now_us(),
            60_000,
            st.clk.now_us() + 60_000_000,
            500_000 * 10_000,
            rt.c.intake.book_config("s1", 1).exec_default,
            (AccountTargetLeg("600519.SH", 200, limit_px_e4=100_000),),
        )
        res = await host.submit(batch)
        assert res.status in ("BLOCKED", "ABORTED") and _orders(rt) == []
        await asyncio.sleep(0.1)
        assert _orders(rt) == []

    _run(stack_factory, body)


def test_mailbox_depth_counts_the_running_call_until_its_rpc_returns(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        shared = st.runtime.c.hosts["a1"]
        host = ActorHost(shared.spec, shared.actor, st.runtime.journal, clock=st.clk.now_us)  # no background pump
        gate = asyncio.Event()

        async def slow(_actor: Any) -> int:
            await gate.wait()
            return 1

        task = asyncio.ensure_future(host.call(slow))
        await asyncio.sleep(0.02)
        assert host.mailbox_depth == 1
        gate.set()
        assert await task == 1
        assert host.mailbox_depth == 0

    _run(stack_factory, body)


def test_c1_cleanup_is_retried_after_reconnect_until_broker_terminal(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        rt = st.runtime
        st.deploy_and_activate()
        await _place_gen1_order(st)
        host = rt.c.hosts["a1"]
        st.port.disconnect()
        await asyncio.sleep(0.05)
        # Freeze sim time so "within the retry gap" never depends on the driver's real-time pace / runner speed.
        await st.stop_driver()
        enqueued_us = st.clk.now_us()
        assert host.enqueue_cleanup(1, "s1") == 1
        await _eventually(lambda: host.actor.cancel_scheduler.pending_count == 0)
        assert host.enqueue_cleanup(1, "s1") == 0  # within the retry gap
        st.start_driver()
        await _eventually(lambda: st.clk.now_us() - enqueued_us > 2_000_000)  # past cleanup_retry_ms of sim time
        await st.port.reconnect()

        retried = 0

        async def retry_until_closed() -> None:
            nonlocal retried
            while _orders(rt)[0][1] == 0:
                retried += host.enqueue_cleanup(1, "s1")
                await asyncio.sleep(0.05)

        # well inside the 120s target TTL (12s real), so only the C1 retry can close the order
        await asyncio.wait_for(retry_until_closed(), 4)
        assert retried >= 1

    _run(stack_factory, body)


def test_gateway_identity_mismatch_refuses_boot(stack_factory: Any) -> None:
    st = stack_factory(gateway="gw_wrong")

    async def main() -> None:
        with pytest.raises(IdentityMismatchError):
            await st.runtime.start()

    asyncio.run(main())
    assert not st.runtime.started


def test_fact_router_drops_foreign_session_facts_and_freezes() -> None:
    seen: list[Any] = []
    reasons: list[str] = []

    class _Actor:
        async def on_fact(self, fact: Any) -> None:
            seen.append(fact)

    own = WireDomain(broker_id="sim", gateway_id="gw1", identity="qpx-g1")
    router = FactRouter({"a1": _Actor()}, own, reasons.append)  # type: ignore[dict-item]
    foreign = SessionFact(domain=msgspec.structs.replace(own, gateway_id="gw2"), session_gen="1:1", state="LIVE")
    asyncio.run(router.on_fact(foreign))
    assert seen == [] and len(reasons) == 1 and router.rejected == 1
    asyncio.run(router.on_fact(SessionFact(domain=own, session_gen="1:1", state="LIVE")))
    assert len(seen) == 1


def test_start_returns_only_once_the_status_file_advertises_ctl_addr(
    stack_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_write = status_mod.write_atomic

    def slow_write(path: Any, status: Any) -> None:
        time.sleep(0.05)  # a slow disk / fsync on the writer thread
        real_write(path, status)

    monkeypatch.setattr(status_mod, "write_atomic", slow_write)

    async def body(st: Any) -> None:
        on_disk = read_status(st.config.status_path)
        host, port = st.runtime.c.ctl.address
        assert on_disk is not None and on_disk.ctl_addr == f"{host}:{port}"

    _run(stack_factory, body)


def test_multi_page_broker_scans_still_verify_and_stop_clean(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        rt = st.runtime
        st.proxy.bulk_terminal = 1201  # 3 pages of 500 for both orders and trades
        st.proxy.offline = True  # no live session: the real-time drain cannot reach STOPPING before the abort lands
        cli = await Ctl.open(rt.c.ctl.address)
        await cli.ok("shutdown", ShutdownParams(reason="eod"))
        await cli.ok("shutdown_abort", ShutdownAbortParams(shutdown_attempt=1, reason="verify first"))
        st.proxy.offline = False
        risk = await cli.ok("risk_and_queues", EmptyParams())
        (sd,) = [p for p in risk.pauses if p.kind == "SHUTDOWN"]
        pages_before = st.proxy.scan_pages
        await cli.ok("shutdown_verify", ShutdownVerifyParams(pause_id=sd.pause_id, pause_ver=sd.pause_ver, reason="ok"))
        assert st.proxy.scan_pages - pages_before == 2 * 3  # two scans x three order pages
        await cli.ok("shutdown", ShutdownParams(reason="eod"))
        await asyncio.wait_for(rt.wait_stopped(), 20)
        await cli.close()

    st = _run(stack_factory, body)
    status = read_status(st.config.status_path)
    assert status is not None and status.lifecycle_state == "STOPPED_CLEAN"


def test_paging_blocks_on_dead_end_or_stalled_offsets() -> None:
    def page(next_offset: int | None, truncated: bool) -> TradePage:
        return TradePage(items=(), next_offset=next_offset, truncated=truncated)

    async def run(pages: dict[int, TradePage]) -> list[str]:
        async def fetch(offset: int) -> TradePage:
            return pages[offset]

        return (await _pages(fetch, "a1/d: trade"))[1]

    assert asyncio.run(run({0: page(500, True), 500: page(None, False)})) == []
    assert asyncio.run(run({0: page(None, True)})) == ["a1/d: trade scan truncated without continuation"]
    assert asyncio.run(run({0: page(500, True), 500: page(0, True)})) == [
        "a1/d: trade scan offset did not advance (500 -> 0)"
    ]
