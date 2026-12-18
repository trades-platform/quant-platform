"""Fixtures for qp-ctl/1 server tests: real temp journal, fake runtime hooks, asyncio CtlClient wrapper."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import msgspec
import pytest

from qp_contracts.ctl.actions import ACTIONS, InstanceCtx
from qp_contracts.ctl.client import (
    CtlClient,
    CtlClientEvent,
    CtlClosed,
    CtlConnected,
    CtlEventReceived,
    CtlRejected,
    CtlRequestMeta,
    CtlResponseReceived,
)
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.messages import CtlEvent, CtlResp
from qp_contracts.ctl.server import CtlServerIdentity
from qp_contracts.enums import AccountType, ExecLifecycleState, ExecState, Readiness
from qp_contracts.model.ctl_views import (
    DataSubscriberView,
    PlatformConfigView,
    QueueDepthView,
    RuntimeInfoView,
    StrategySessionsView,
)
from qp_exec.ctl import (
    CTL_SERVER_CAPABILITIES,
    AccountInfo,
    CommittedWrite,
    CtlServer,
    CtlService,
    LiveFacts,
    StrategyLive,
    TopicBus,
)
from qp_exec.journal import Journal, barriers, initialize_database, lifecycle, orders, streams
from qp_exec.journal.model import ExecDomain, JournalIdentity

ENV = "sim"
GROUP = "g1"
DOMAIN = ExecDomain("sim", "gw1", "qpx-g1")
EXEC_BOOT_ID = "b" * 32


class Clock:
    def __init__(self) -> None:
        self.now = 1_700_000_000_000_000

    def __call__(self) -> int:
        self.now += 1000
        return self.now


@dataclass
class FakeHooks:
    accounts_list: list[AccountInfo] = field(
        default_factory=lambda: [AccountInfo("a1", AccountType.STOCK, Readiness.READY, True)]
    )
    committed: list[CommittedWrite] = field(default_factory=list)
    run_ids: dict[str, str] = field(default_factory=dict)
    data_run: str | None = None
    data_instance: str | None = None
    maint_ops: tuple[str, ...] = ("VERIFY", "PREFETCH")
    quiet_blockers: list[str] = field(default_factory=list)
    scans: int = 0
    session_live: bool = True
    leases: dict[str, StrategyLive] = field(default_factory=dict)
    subscribers: tuple[DataSubscriberView, ...] = ()

    def runtime_info(self) -> RuntimeInfoView:
        raise NotImplementedError

    def accounts(self) -> list[AccountInfo]:
        return self.accounts_list

    def queues(self) -> tuple[QueueDepthView, ...]:
        return ()

    def fee_overflow_accounts(self) -> tuple[str, ...]:
        return ()

    def strategy_sessions(self) -> StrategySessionsView:
        return StrategySessionsView(items=())

    def platform_config(self) -> PlatformConfigView:
        raise NotImplementedError

    def live_view(self, account_id: str) -> barriers.LiveView:
        return barriers.LiveView("1:1", "ci-1", "READY", 0)

    def strategy_run_id(self, strategy_id: str) -> str | None:
        return self.run_ids.get(strategy_id)

    def data_run_id(self) -> str | None:
        return self.data_run

    def data_feed_instance(self) -> str | None:
        return self.data_instance

    def data_maint_ops(self) -> tuple[str, ...]:
        return self.maint_ops

    def after_write(self, committed: CommittedWrite) -> None:
        self.committed.append(committed)

    async def broker_quiet_blockers(self) -> list[str]:
        self.scans += 1
        return list(self.quiet_blockers)

    def live_facts(self) -> LiveFacts:
        return LiveFacts(
            exec_state=ExecState.PAUSED,
            session_live=self.session_live,
            readiness={a.account_id: a.readiness for a in self.accounts_list},
            strategies=dict(self.leases),
        )

    def data_subscribers(self) -> tuple[DataSubscriberView, ...]:
        return self.subscribers


class Client:
    """Minimal asyncio driver around the sans-IO `CtlClient`."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, cc: CtlClient) -> None:
        self.reader = reader
        self.writer = writer
        self.cc = cc
        self.events: list[CtlClientEvent] = []
        self.keys = 0

    @classmethod
    async def connect(
        cls, addr: tuple[str, int], *, name: str = "qp-cli", env: str = ENV, caps: tuple[str, ...] = ()
    ) -> Client:
        reader, writer = await asyncio.open_connection(*addr)
        cc = CtlClient(client_name=name, expected_env=env, expected_execution_group=GROUP, capabilities=caps)
        cli = cls(reader, writer, cc)
        cc.start(now_us=1)
        await cli._flush()
        await cli.until(lambda e: isinstance(e, CtlConnected | CtlRejected | CtlClosed))
        return cli

    @property
    def ctx(self) -> InstanceCtx:
        w = self.cc.welcome
        assert w is not None
        return InstanceCtx(env=w.env, execution_group=w.execution_group, db_id=w.db_id, boot_seq=w.boot_seq)

    async def _flush(self) -> None:
        out = self.cc.data_to_send()
        if out:
            self.writer.write(out)
            await self.writer.drain()

    async def until(self, pred: Callable[[CtlClientEvent], bool], timeout: float = 5.0) -> CtlClientEvent:
        async def loop() -> CtlClientEvent:
            while True:
                for i, ev in enumerate(self.events):
                    if pred(ev):
                        return self.events.pop(i)
                chunk = await self.reader.read(65536)
                if not chunk:
                    return CtlClosed(CtlCode.E_NORMAL, "eof")
                self.events.extend(self.cc.receive_data(chunk, now_us=2))

        return await asyncio.wait_for(loop(), timeout)

    async def call(
        self,
        action: str,
        params: msgspec.Struct,
        *,
        scope: str = "GLOBAL",
        key: str | None = None,
        ctx: InstanceCtx | None = None,
    ) -> CtlResp:
        meta = CtlRequestMeta(scope_key=scope)
        if ACTIONS[action].kind == "write":
            if key is None:
                self.keys += 1
                key = f"rk-{action}-{self.keys}"
            meta = CtlRequestMeta(scope_key=scope, ctx=ctx or self.ctx, request_key=key)
        req_id = self.cc.request(action, params, now_us=3, meta=meta)
        await self._flush()
        ev = await self.until(lambda e: isinstance(e, CtlResponseReceived) and e.resp.req_id == req_id)
        assert isinstance(ev, CtlResponseReceived)
        return ev.resp

    async def event(self, timeout: float = 5.0) -> CtlEvent:
        ev = await self.until(lambda e: isinstance(e, CtlEventReceived), timeout)
        assert isinstance(ev, CtlEventReceived)
        return ev.event

    async def close(self) -> None:
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except (ConnectionError, OSError):
            pass


def result(resp: CtlResp, action: str) -> Any:
    assert resp.status == "OK", (resp.code, resp.field)
    assert isinstance(resp.result, msgspec.Raw)
    return msgspec.msgpack.decode(resp.result, type=ACTIONS[action].result_type)


@dataclass
class CtlEnv:
    journal: Journal
    hooks: FakeHooks
    service: CtlService
    clock: Clock
    server: CtlServer | None = None

    @property
    def addr(self) -> tuple[str, int]:
        assert self.server is not None
        return self.server.address

    async def connect(self, name: str = "qp-cli", env: str = ENV, caps: tuple[str, ...] = ()) -> Client:
        return await Client.connect(self.addr, name=name, env=env, caps=caps)

    @staticmethod
    def result(resp: CtlResp, action: str) -> Any:
        return result(resp, action)

    def identity(self) -> CtlServerIdentity:
        return CtlServerIdentity(
            env=ENV,
            execution_group=GROUP,
            db_id=self.journal.db_id,
            boot_seq=self.journal.boot_seq,
            exec_boot_id=EXEC_BOOT_ID,
            lifecycle_state=ExecLifecycleState(lifecycle.lifecycle_state(self.journal.conn)),
            capabilities=CTL_SERVER_CAPABILITIES,
        )


EnvFactory = Callable[[], CtlEnv]


@pytest.fixture
def ctl_env(tmp_path: Path) -> Iterator[EnvFactory]:
    db = tmp_path / "exec.db"
    ident = JournalIdentity(DOMAIN)
    initialize_database(db, ident, "20261216")
    clock = Clock()
    journal = Journal.open(db, ident, clock=clock)
    with journal.transaction() as uow:
        orders.register_actor(uow, "a1")
        streams.init_domain(uow, "a1", observe_all=False, epoch="e1")

    def make() -> CtlEnv:
        hooks = FakeHooks()
        service = CtlService(journal, hooks, TopicBus(journal.boot_seq, clock), clock=clock)
        env = CtlEnv(journal, hooks, service, clock)
        env.server = CtlServer(service, env.identity, clock=clock)
        return env

    yield make
    journal.close()
