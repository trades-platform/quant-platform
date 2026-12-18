"""`data_maint` write action: params, instance binding (CAS), request_key replay, single slot, lifecycle."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

import msgspec

from qp_contracts.ctl.actions import DataMaintParams, OperationQueryParams, ShutdownParams
from qp_contracts.ctl.errors import CtlCode
from qp_exec.app.data_maint import DataMaintRelay
from qp_exec.app.seams import MaintOutcome
from qp_exec.ctl import TopicBus
from qp_exec.journal import long_ops


def _params(**kw: Any) -> DataMaintParams:
    base: dict[str, Any] = {
        "run_id": "1:1",
        "feed_instance": "fi-a",
        "op": "VERIFY",
        "source_id": "tickflow",
        "symbol": "600000.SH",
        "period": "1d",
        "adjust_mode": "NONE",
        "start_day": "20261201",
        "end_day": "20261210",
        "reason": "check",
    }
    return DataMaintParams(**{**base, **kw})


class _Unchecked(msgspec.Struct, kw_only=True):
    """Same wire shape as `DataMaintParams`, without its day-range check (to send a bad request)."""

    run_id: str
    feed_instance: str
    op: str
    source_id: str
    symbol: str
    period: str
    adjust_mode: str
    start_day: str
    end_day: str
    reason: str


def _run(ctl_env: Callable[[], Any], body: Callable[[Any], Awaitable[None]]) -> None:
    async def main() -> None:
        env = ctl_env()
        env.hooks.data_run, env.hooks.data_instance = "1:1", "fi-a"
        await env.server.start()
        try:
            cli = await env.connect()
            await body(env, cli)
            await cli.close()
        finally:
            await env.server.close()

    asyncio.run(main())


def test_data_maint_rejects_invalid_days_and_unbound_instances(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any, cli: Any) -> None:
        raw = msgspec.structs.asdict(_params())
        for bad in ({"start_day": "20260230", "end_day": "20260302"}, {"start_day": "20261210", "end_day": "20261201"}):
            resp = await cli.call("data_maint", _Unchecked(**{**raw, **bad}))
            assert resp.code is CtlCode.E_INVALID_PARAMS
        env.hooks.data_instance = None
        resp = await cli.call("data_maint", _params())
        assert (resp.code, resp.field) == (CtlCode.E_CONFLICT, "run_id")
        env.hooks.data_instance = "fi-a"
        resp = await cli.call("data_maint", _params(run_id="1:2"))
        assert (resp.code, resp.field) == (CtlCode.E_CONFLICT, "run_id")
        resp = await cli.call("data_maint", _params(feed_instance="fi-b"))
        assert (resp.code, resp.field) == (CtlCode.E_CONFLICT, "feed_instance")
        env.hooks.maint_ops = ("VERIFY",)
        resp = await cli.call("data_maint", _params(op="PREFETCH"))
        assert (resp.code, resp.field) == (CtlCode.E_UNSUPPORTED, "op")
        stale_ctx = msgspec.structs.replace(cli.ctx, boot_seq=cli.ctx.boot_seq + 1)
        assert (await cli.call("data_maint", _params(), ctx=stale_ctx)).code is CtlCode.E_STALE_CONTEXT
        assert env.hooks.committed == []
        with env.journal.transaction() as uow:
            assert long_ops.active_data_maint(uow.conn) is None

    _run(ctl_env, body)


def test_data_maint_is_idempotent_per_request_key_and_single_slot(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any, cli: Any) -> None:
        first = env.result(await cli.call("data_maint", _params(), key="m1"), "data_maint")
        assert re.fullmatch(r"dm-[0-9a-f]{24}", first.operation_id)
        got = env.result(
            await cli.call("operation", OperationQueryParams(operation_id=first.operation_id)), "operation"
        )
        assert (got.action, got.state, got.phase) == ("data_maint", "ACCEPTED", "QUEUED")

        again = env.result(await cli.call("data_maint", _params(), key="m1"), "data_maint")
        assert again.operation_id == first.operation_id
        assert [c.action for c in env.hooks.committed] == ["data_maint"]
        other = await cli.call("data_maint", _params(end_day="20261211"), key="m1")
        assert other.code is CtlCode.E_CONFLICT

        busy = await cli.call("data_maint", _params(symbol="000001.SZ"), key="m2")
        assert busy.code is CtlCode.E_BUSY

        await cli.call("shutdown", ShutdownParams(reason="eod"))
        got = env.result(
            await cli.call("operation", OperationQueryParams(operation_id=first.operation_id)), "operation"
        )
        assert (got.state, got.reason) == ("FAILED", "SHUTDOWN")
        stopping = await cli.call("data_maint", _params(symbol="000001.SZ"), key="m3")
        assert stopping.code is CtlCode.E_STOPPING
        assert [c.action for c in env.hooks.committed] == ["data_maint", "shutdown"]

    _run(ctl_env, body)


# ---------------------------------------------------------------------- relay: journal <-> qp-data


class _Port:
    def __init__(self, *, accept: bool = True) -> None:
        self.accept = accept
        self.submitted: list[tuple[str, str]] = []
        self.cancelled: list[str] = []
        self.invalidated = 0

    def set_handlers(self, on_ack: Any, on_result: Any, on_failure: Any) -> None:
        self.ack, self.result, self.failure = on_ack, on_result, on_failure

    def submit(self, op_id: str, feed_instance: str, params: DataMaintParams) -> bool:
        self.submitted.append((op_id, feed_instance))
        return self.accept

    def cancel(self, op_id: str) -> None:
        self.cancelled.append(op_id)

    def invalidate(self) -> None:
        self.invalidated += 1


class _Alerts:
    def __init__(self) -> None:
        self.raised: list[tuple[str, str, dict[str, object]]] = []

    def alert(self, severity: str, kind: str, summary: str, **fields: object) -> bool:
        self.raised.append((severity, kind, fields))
        return True


def _relay_run(
    ctl_env: Callable[[], Any],
    body: Callable[..., Awaitable[None]],
    *,
    accept: bool = True,
    timeout_s: float = 60.0,
) -> None:
    async def inner(env: Any, cli: Any) -> None:
        port, alerts = _Port(accept=accept), _Alerts()
        relay = DataMaintRelay(
            env.journal, TopicBus(env.journal.boot_seq, env.clock), alerts, port, timeout_s=timeout_s
        )
        try:
            await body(env, cli, relay, port, alerts)
        finally:
            relay.close()

    _run(ctl_env, inner)


async def _accept(env: Any, cli: Any, relay: DataMaintRelay, **kw: Any) -> str:
    resp = env.result(await cli.call("data_maint", _params(**kw)), "data_maint")
    committed = env.hooks.committed[-1]
    relay.start(resp.operation_id, committed.params)
    return str(resp.operation_id)


def _op(env: Any, op_id: str) -> long_ops.LongOp:
    with env.journal.transaction() as uow:
        op = long_ops.get(uow.conn, op_id)
    assert op is not None
    return op


def test_relay_drives_ack_and_result_once_and_drops_late_or_foreign_answers(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any, cli: Any, relay: DataMaintRelay, port: _Port, alerts: _Alerts) -> None:
        op_id = await _accept(env, cli, relay)
        assert port.submitted == [(op_id, "fi-a")]
        port.ack(op_id, "fi-other")
        assert _op(env, op_id).state == "ACCEPTED"
        port.ack(op_id, "fi-a")
        assert (_op(env, op_id).state, _op(env, op_id).phase) == ("RUNNING", "DATA_RUNNING")
        port.result(MaintOutcome(op_id, "fi-other", "FAILED", "x", 0, "E_BOOM"))
        assert _op(env, op_id).state == "RUNNING"
        port.result(MaintOutcome(op_id, "fi-a", "SUCCEEDED", "VERIFY d=3 m=1 c=2 u=0 x=0", 2))
        done = _op(env, op_id)
        assert (done.state, done.reason) == ("SUCCEEDED", "VERIFY d=3 m=1 c=2 u=0 x=0")
        assert done.finish_audit_id is not None and relay.active_op_id is None
        assert [(s, k, f["conflicts"]) for s, k, f in alerts.raised] == [("WARN", "data_history_conflict", 2)]
        port.result(MaintOutcome(op_id, "fi-a", "FAILED", "late", 0, "E_LATE"))
        port.ack(op_id, "fi-a")
        assert _op(env, op_id) == done and port.cancelled == []

        # FRONT_RATIO conflicts may be an unsynced vendor adjustment: no alert; a FAILED result keeps its code.
        op2 = await _accept(env, cli, relay, adjust_mode="FRONT_RATIO", symbol="000001.SZ")
        port.result(MaintOutcome(op2, "fi-a", "FAILED", "PREFETCH d=1", 4, "E_CALENDAR"))
        assert (_op(env, op2).state, _op(env, op2).reason) == ("FAILED", "E_CALENDAR")
        assert len(alerts.raised) == 1 and len(port.submitted) == 2

    _relay_run(ctl_env, body)


def test_relay_times_out_with_best_effort_cancel_and_never_resends(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any, cli: Any, relay: DataMaintRelay, port: _Port, alerts: _Alerts) -> None:
        op_id = await _accept(env, cli, relay)
        await asyncio.sleep(0.1)
        assert _op(env, op_id).state == "TIMED_OUT" and port.cancelled == [op_id]
        port.result(MaintOutcome(op_id, "fi-a", "SUCCEEDED", "VERIFY d=1", 0))
        assert _op(env, op_id).state == "TIMED_OUT" and port.submitted == [(op_id, "fi-a")]

    _relay_run(ctl_env, body, timeout_s=0.02)


def test_relay_fails_the_op_when_the_channel_cannot_carry_it(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any, cli: Any, relay: DataMaintRelay, port: _Port, alerts: _Alerts) -> None:
        op_id = await _accept(env, cli, relay)
        assert (_op(env, op_id).state, _op(env, op_id).reason) == ("FAILED", "DATA_CHANNEL")
        port.accept = True
        op2 = await _accept(env, cli, relay, symbol="000001.SZ")
        port.failure(op2, "TimeoutError")
        assert (_op(env, op2).state, _op(env, op2).reason) == ("FAILED", "DATA_CHANNEL")

    _relay_run(ctl_env, body, accept=False)


def test_relay_ends_the_op_on_data_exit_and_stops_its_timer(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any, cli: Any, relay: DataMaintRelay, port: _Port, alerts: _Alerts) -> None:
        op_id = await _accept(env, cli, relay)
        port.ack(op_id, "fi-a")
        relay.on_data_exit()
        assert port.invalidated == 1
        assert (_op(env, op_id).state, _op(env, op_id).reason) == ("FAILED", "DATA_RESTARTED")
        await asyncio.sleep(0.1)
        assert _op(env, op_id).reason == "DATA_RESTARTED" and port.cancelled == []
        relay.on_data_exit()
        assert port.invalidated == 2

    _relay_run(ctl_env, body, timeout_s=0.05)


def test_shutdown_ends_the_op_in_its_own_transaction_and_relay_only_cancels(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any, cli: Any, relay: DataMaintRelay, port: _Port, alerts: _Alerts) -> None:
        op_id = await _accept(env, cli, relay)
        port.ack(op_id, "fi-a")
        await cli.call("shutdown", ShutdownParams(reason="eod"))
        ended = _op(env, op_id)
        assert (ended.state, ended.reason) == ("FAILED", "SHUTDOWN")
        with env.journal.transaction() as uow:
            # nothing but the shutdown itself is left to block `commit_drain`
            assert [o.action for o in long_ops.list_unfinished(uow.conn)] == [long_ops.SHUTDOWN_ACTION]
        relay.on_shutdown()
        assert port.cancelled == [op_id] and relay.active_op_id is None
        assert _op(env, op_id) == ended
        await asyncio.sleep(0.1)
        assert _op(env, op_id) == ended

    _relay_run(ctl_env, body, timeout_s=0.05)
