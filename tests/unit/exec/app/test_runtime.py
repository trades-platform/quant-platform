"""L2 runtime assembly end to end: qp-ctl long ops drive a real L3 child over stdio against the sim broker."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import msgspec
import pytest

from qp_contracts.ctl.actions import (
    ACTIONS,
    EmptyParams,
    InstanceCtx,
    OperationQueryParams,
    ShutdownParams,
    StrategyOptParams,
    StratStartParams,
    StratStopParams,
)
from qp_contracts.ctl.client import CtlClient, CtlClientEvent, CtlConnected, CtlRequestMeta, CtlResponseReceived
from qp_contracts.ctl.messages import CtlResp
from qp_exec.app import read_status
from qp_exec.journal import Journal, LockConflictError, pauses
from qp_exec.journal.model import JournalIdentity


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
            assert second.runtime.l2_state() == "PAUSED"
        finally:
            await second.runtime.close()

    asyncio.run(reboot())
    assert st.config.db_path == second.config.db_path


def test_second_l2_on_same_db_is_refused_by_the_lifecycle_lock(stack_factory: Any) -> None:
    async def body(st: Any) -> None:
        other = stack_factory()
        with pytest.raises(LockConflictError):
            await other.runtime.start()
        assert other.runtime.status.current.lifecycle_state == "STARTING"
        assert st.runtime.journal.boot_seq == 1

    _run(stack_factory, body)
