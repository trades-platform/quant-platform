"""`QmtMonitorEventPort`: read-only observe-all MonitorEventPort over its own `qpm-<execution_group>` session.

This port only subscribes to the account event stream and queries orders, trades and account views. It has no
trading surface: the client protocol below exposes read methods only, and a unit test asserts the module source
references no order-entry or order-withdrawal call. The session must be authorised for observe-all: when the
Gateway's authentication metadata says otherwise the port fails closed (`MonitorPrivilegeError`) and never
reports observe-all visibility it does not have.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable, Sequence
from typing import Any, Literal, Protocol

from qmt_gateway.domain import nb_wire as w
from qmt_gateway.sdk.client import GatewayClient
from qmt_gateway.sdk.types import ClientHandlers, ClientState, NbEvent, ResyncReason

from qp_broker_qmt._sdk_shim import AuthenticatedSession, SdkShim
from qp_broker_qmt.config import QmtMonitorConfig
from qp_broker_qmt.mapping import (
    build_account_view,
    map_account_status,
    map_nb_event,
    map_order_snapshot,
    map_trade_report,
    to_qp_resync_reason,
)
from qp_contracts.model.account import AccountView, OrderPage, PageReq, TradePage
from qp_contracts.model.caps import Visibility
from qp_contracts.model.common import ExecDomain, StreamCoord
from qp_contracts.model.facts import BrokerFact, ReplayDoneFact, ResyncFact, SessionFact
from qp_contracts.ports.monitor import MonitorSink

MONITOR_VISIBILITY = Visibility(observe_all=True, external_orders="PARTIAL", unlinked_fills="HIDDEN_IN_STREAM")
_GATEWAY_PAGE_MAX = 1000
_TERMINAL_STATES: frozenset[ClientState] = frozenset({ClientState.FAILED, ClientState.REPLACED})


class MonitorPrivilegeError(RuntimeError):
    """The monitor session is not authorised for observe-all (or that cannot be verified before replay)."""

    code = "E_MONITOR_PRIVILEGE"


class MonitorSessionError(RuntimeError):
    """The monitor session is not available (not subscribed, closed, or never authenticated)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class _MonitorClient(Protocol):
    """Read-only subset of `GatewayClient` used by the qpm adapter (tests inject fakes)."""

    @property
    def state(self) -> ClientState: ...

    @property
    def cursors(self) -> dict[str, int]: ...

    async def start(self) -> None: ...

    async def close(self) -> None: ...

    async def query_orders(
        self,
        *,
        account_id: str | None = None,
        strategy_id: str | None = None,
        trading_day: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> w.QueryOrdersResultDTO: ...

    async def query_trades(
        self,
        *,
        account_id: str | None = None,
        strategy_id: str | None = None,
        trading_day: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> w.QueryTradesResultDTO: ...

    async def get_asset(self, *, account_id: str, max_age_ms: int = 1000) -> w.GetAssetResultDTO: ...

    async def get_positions(self, *, account_id: str, max_age_ms: int = 1000) -> w.GetPositionsResultDTO: ...

    async def get_debts(self, *, account_id: str, max_age_ms: int = 1000) -> w.GetDebtsResultDTO: ...


MonitorClientFactory = Callable[[QmtMonitorConfig, tuple[str, ...], str, ClientHandlers], _MonitorClient]


def _default_client(
    cfg: QmtMonitorConfig, accounts: tuple[str, ...], initial_replay: str, handlers: ClientHandlers
) -> _MonitorClient:
    client: _MonitorClient = GatewayClient(
        cfg.url,
        cfg.identity,
        cfg.secret,
        accounts=accounts,
        handlers=handlers,
        initial_replay=initial_replay,
        **cfg.client_kwargs(),
    )
    return client


def _wall_us() -> int:
    return time.time_ns() // 1000


class QmtMonitorEventPort:
    """Observe-all reconciliation stream and full-account scans (orders/trades of every owner, incl. manual)."""

    def __init__(
        self,
        cfg: QmtMonitorConfig,
        *,
        client_factory: MonitorClientFactory | None = None,
        now_us: Callable[[], int] | None = None,
    ) -> None:
        self._cfg = cfg
        self.domain: ExecDomain = cfg.domain
        self._factory = client_factory or _default_client
        self._now_us = now_us or _wall_us
        self._client: _MonitorClient | None = None
        self._shim: SdkShim | None = None
        self._sink: MonitorSink | None = None
        self._accounts: tuple[str, ...] = ()
        self._pending: deque[BrokerFact] = deque()
        self._deliver_lock = asyncio.Lock()
        self._authenticated = asyncio.Event()
        self._failure: BaseException | None = None
        self._failed = asyncio.Event()
        self._blocked = False
        # Session generations the sink has seen AUTHENTICATED without a matching CLOSED yet.
        self._open_gens: set[str] = set()
        self._segments: dict[str, int] = {}
        self._replay_start: dict[str, int] = {}
        self._last_session: AuthenticatedSession | None = None
        self._bg: set[asyncio.Task[Any]] = set()

    def visibility(self) -> Visibility:
        return MONITOR_VISIBILITY

    @property
    def failure(self) -> BaseException | None:
        """The error that stopped the port (e.g. `MonitorPrivilegeError` after a reconnect without observe-all)."""
        return self._failure

    async def wait_failed(self) -> BaseException:
        """Return once the port has stopped for good; the sink has then received CLOSED for every open session."""
        await self._failed.wait()
        if self._failure is None:  # pragma: no cover - the event is only set after a failure is recorded
            raise MonitorSessionError("E_SESSION_CLOSED", "port stopped without a recorded failure")
        return self._failure

    # ------------------------------------------------------------------ stream

    async def subscribe(
        self,
        sink: MonitorSink,
        accounts: Sequence[str],
        start: Literal["STORED", "EARLIEST"],
    ) -> None:
        if self._client is not None:
            raise MonitorSessionError("E_ALREADY_SUBSCRIBED", "subscribe() may be called once per port")
        accs = tuple(dict.fromkeys(accounts))
        if not accs:
            raise MonitorSessionError("E_BAD_REQUEST", "subscribe() needs at least one account")
        handlers = ClientHandlers(
            on_event=self._on_event,
            on_resync=self._on_resync,
            on_account_status=self._on_account_status,
            on_connection_state=self._on_connection_state,
        )
        client = self._factory(self._cfg, accs, "live" if start == "STORED" else "earliest", handlers)
        shim = SdkShim(client, domain=self.domain, boot_seq=self._cfg.boot_seq, enqueue_front=self._pending.append)
        if not shim.verified:
            raise MonitorPrivilegeError(
                f"observe_all cannot be verified before replay (SDK seams missing: {', '.join(shim.seams.missing)})"
            )
        self._sink, self._accounts, self._client, self._shim = sink, accs, client, shim
        self._segments = dict.fromkeys(accs, 0)
        await client.start()
        timeout_s = (self._cfg.connect_timeout_ms + self._cfg.handshake_timeout_ms) / 1000
        try:
            await asyncio.wait_for(self._authenticated.wait(), timeout_s)
        except TimeoutError:
            await self.close()
            raise MonitorSessionError("E_SESSION_CLOSED", "monitor session not authenticated in time") from None
        if self._failure is not None:
            await self.close()
            raise self._failure
        await self._flush()

    def _on_connection_state(self, state: ClientState, detail: str | None) -> None:
        shim, client = self._shim, self._client
        if shim is None or client is None or self._blocked:
            return
        if state is ClientState.REPLAYING:
            shim.on_connection_state(state, detail)
            sess = shim.active_session
            if sess is None or not sess.observe_all:
                # Never forward anything from a session without observe-all; stop before the first replay event.
                refused = sess.session_gen if sess is not None else None
                kept = [f for f in self._pending if not (isinstance(f, SessionFact) and f.session_gen == refused)]
                self._pending.clear()
                self._pending.extend(kept)
                self._fail(MonitorPrivilegeError(f"gateway session for {self._cfg.identity} lacks observe_all"))
                return
            self._last_session = sess
            self._replay_start = {acc: client.cursors.get(acc, 0) for acc in self._accounts}
            self._authenticated.set()
        elif state is ClientState.LIVE:
            sess = shim.active_session
            if sess is not None:
                cursors = client.cursors
                for acc in self._accounts:
                    seq = cursors.get(acc, 0)
                    self._pending.append(
                        ReplayDoneFact(
                            coord=self._coord(sess, acc, seq),
                            account_id=acc,
                            start_cursor_seq=self._replay_start.get(acc, 0),
                            cursor_seq=seq,
                        )
                    )
            shim.on_connection_state(state, detail)
        else:
            shim.on_connection_state(state, detail)
            if state in _TERMINAL_STATES and not self._authenticated.is_set():
                self._failure = MonitorSessionError("E_SESSION_CLOSED", f"monitor session {state.value}: {detail}")
                self._authenticated.set()
        self._spawn(self._flush())

    def _fail(self, exc: BaseException) -> None:
        self._blocked = True
        self._failure = exc
        self._authenticated.set()
        # Tell the sink the stream ended: every session it saw (or will see) AUTHENTICATED gets a terminal CLOSED.
        open_gens = set(self._open_gens)
        for f in self._pending:
            if isinstance(f, SessionFact):
                if f.state == "AUTHENTICATED":
                    open_gens.add(f.session_gen)
                elif f.state == "CLOSED":
                    open_gens.discard(f.session_gen)
        for gen in sorted(open_gens):
            self._pending.append(SessionFact(domain=self.domain, session_gen=gen, state="CLOSED"))
        self._spawn(self._final_flush())
        client = self._client
        if client is not None:
            self._spawn(client.close())

    async def _final_flush(self) -> None:
        try:
            async with self._deliver_lock:
                await self._drain(force=True)
        finally:
            self._failed.set()

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    def _coord(self, sess: AuthenticatedSession, account_id: str, seq: int, pseq: int | None = None) -> StreamCoord:
        return StreamCoord(
            domain=self.domain,
            session_gen=sess.session_gen,
            account_id=account_id,
            epoch=sess.epoch,
            segment=self._segments.get(account_id, 0),
            seq=seq,
            pseq=pseq,
        )

    def _session(self) -> AuthenticatedSession:
        if self._blocked and self._failure is not None:
            raise self._failure
        sess = self._shim.active_session if self._shim is not None else None
        if sess is None:
            raise MonitorSessionError("E_SESSION_CLOSED", "no authenticated monitor session")
        return sess

    async def _flush(self) -> None:
        async with self._deliver_lock:
            await self._drain()

    async def _drain(self, *, force: bool = False) -> None:
        while self._pending and self._sink is not None and (force or not self._blocked):
            await self._send(self._pending.popleft())

    async def _send(self, fact: BrokerFact) -> None:
        sink = self._sink
        if sink is None:
            return
        await sink.on_fact(fact)
        if isinstance(fact, SessionFact):
            if fact.state == "AUTHENTICATED":
                self._open_gens.add(fact.session_gen)
            elif fact.state == "CLOSED":
                self._open_gens.discard(fact.session_gen)

    async def _deliver(self, fact: BrokerFact) -> None:
        async with self._deliver_lock:
            await self._drain()
            await self._send(fact)

    async def _on_event(self, ev: NbEvent) -> None:
        # Raising here stops the client without advancing its cursor: nothing is acknowledged past a refusal.
        sess = self._session()
        fact = map_nb_event(
            ev,
            domain=self.domain,
            session_gen=sess.session_gen,
            epoch=sess.epoch,
            segment=self._segments.get(ev.acc, 0),
        )
        await self._deliver(fact)

    async def _on_resync(self, account_id: str, next_seq: int, reason: ResyncReason) -> None:
        sess = self._session()
        self._segments[account_id] = self._segments.get(account_id, 0) + 1
        fact = ResyncFact(
            coord=self._coord(sess, account_id, max(next_seq - 1, 0)),
            next_seq=next_seq,
            reason=to_qp_resync_reason(reason),
        )
        await self._deliver(fact)

    async def _on_account_status(self, status: w.AccountStatusDTO) -> None:
        if self._blocked:
            raise self._failure or MonitorPrivilegeError("monitor session blocked")
        await self._deliver(map_account_status(status, domain=self.domain))

    # ------------------------------------------------------------------ scans (strategy_id=None: every owner)

    def _require_client(self) -> _MonitorClient:
        if self._blocked and self._failure is not None:
            raise self._failure
        if self._client is None:
            raise MonitorSessionError("E_SESSION_CLOSED", "monitor port is not subscribed")
        return self._client

    def _scan_session(self) -> AuthenticatedSession:
        sess = self._shim.active_session if self._shim is not None else None
        sess = sess or self._last_session
        if sess is None:
            raise MonitorSessionError("E_SESSION_CLOSED", "no authenticated monitor session")
        return sess

    async def scan_orders(self, *, account_id: str, trading_day: str, page: PageReq) -> OrderPage:
        client = self._require_client()
        limit = min(page.limit, _GATEWAY_PAGE_MAX)
        res = await client.query_orders(
            account_id=account_id, strategy_id=None, trading_day=trading_day, limit=limit, offset=page.offset
        )
        coord = self._coord(self._scan_session(), account_id, 0)
        items = tuple(map_order_snapshot(o, coord=coord) for o in res.orders)
        truncated = len(res.orders) >= limit
        return OrderPage(
            items=items,
            next_offset=page.offset + len(items) if truncated else None,
            truncated=truncated,
            obs_us=self._now_us(),
        )

    async def scan_trades(self, *, account_id: str, trading_day: str, page: PageReq) -> TradePage:
        client = self._require_client()
        limit = min(page.limit, _GATEWAY_PAGE_MAX)
        res = await client.query_trades(
            account_id=account_id, strategy_id=None, trading_day=trading_day, limit=limit, offset=page.offset
        )
        coord = self._coord(self._scan_session(), account_id, 0)
        items = tuple(map_trade_report(t, coord=coord) for t in res.trades)
        truncated = len(res.trades) >= limit
        return TradePage(
            items=items,
            next_offset=page.offset + len(items) if truncated else None,
            truncated=truncated,
            obs_us=self._now_us(),
        )

    async def account_view(self, *, account_id: str, max_age_ms: int) -> AccountView:
        client = self._require_client()
        asset = await client.get_asset(account_id=account_id, max_age_ms=max_age_ms)
        positions = await client.get_positions(account_id=account_id, max_age_ms=max_age_ms)
        debts = (
            await client.get_debts(account_id=account_id, max_age_ms=max_age_ms)
            if str(asset.account_type) == "CREDIT"
            else None
        )
        return build_account_view(
            account_id=account_id,
            asset_dto=asset,
            positions_dto=positions,
            debts_dto=debts,
            fetched_us=self._now_us(),
        )

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.close()
        current = asyncio.current_task()
        await asyncio.gather(*(t for t in list(self._bg) if t is not current), return_exceptions=True)


__all__ = [
    "MONITOR_VISIBILITY",
    "MonitorClientFactory",
    "MonitorPrivilegeError",
    "MonitorSessionError",
    "QmtMonitorEventPort",
]
