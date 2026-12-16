"""Simulated SDK session: authentication, ordered replay, live delivery, and session-bound sends.

Ordering guarantee on every (re)authentication: `SessionFact(AUTHENTICATED)` and the authenticated session
metadata (`gateway_id`, `seq_epoch`, `observe_all`) are available before any replay fact is delivered. Each
account then replays from its cursor, ends with `ReplayDoneFact` and `ReadinessFact(READY)`, and only after
that does `SessionFact(LIVE)` flip `current_session(require_live=True)` from `None` to a token.

A changed or missing server epoch on reconnect yields `ResyncFact(SERVER_RESYNC)` instead of a replay: the
facts emitted while disconnected are not replayed and must be recovered by scanning.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Literal, NamedTuple, Protocol

from qp_broker_sim.exchange import SRC_SDK, EpochMode, FactLog, LogEntry, LogName, SimExchange
from qp_contracts.enums import Readiness
from qp_contracts.ids import format_session_gen
from qp_contracts.model.account import StreamPage
from qp_contracts.model.common import ExecDomain, SessionToken, StreamCoord
from qp_contracts.model.facts import BrokerFact, ReadinessFact, ReplayDoneFact, ResyncFact, SessionFact
from qp_contracts.model.order import NotSent

SessionState = Literal["CLOSED", "AUTHENTICATED", "LIVE"]


class FactSink(Protocol):
    async def on_fact(self, fact: BrokerFact) -> None: ...


class SessionMetadata(NamedTuple):
    gateway_id: str
    seq_epoch: str | None
    observe_all: bool


class SimSessionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass
class _Out:
    account_id: str | None = None
    entry: LogEntry | None = None
    fact: BrokerFact | None = None
    lazy: Callable[[], BrokerFact] | None = None
    before: Callable[[], None] | None = None


class SessionPort:
    def __init__(self, exchange: SimExchange, *, domain: ExecDomain, log: LogName, observe_all: bool) -> None:
        self.domain = domain
        self._ex = exchange
        self._log_name: LogName = log
        self._observe_all = observe_all
        self._n = 0
        self._state: SessionState = "CLOSED"
        self._session_gen: str | None = None
        self._conn: str | None = None
        self._metadata: SessionMetadata | None = None
        self._sink: FactSink | None = None
        self._accounts: tuple[str, ...] = ()
        self._cursor: dict[str, int] = {}
        self._queue: deque[_Out] = deque()
        self._draining = False
        self._connected_before = False
        self._last_epoch: str | None = None
        for fact_log in exchange.logs[log].values():
            fact_log.listeners.append(self._on_entry)

    # ------------------------------------------------------------------ session state

    @property
    def state(self) -> SessionState:
        return self._state

    def session_metadata(self) -> SessionMetadata | None:
        """Authenticated session metadata; set before any replay fact of that session is delivered."""
        return self._metadata if self._state != "CLOSED" else None

    def current_session(self, *, require_live: bool = True) -> SessionToken | None:
        if self._session_gen is None or self._conn is None:
            return None
        if self._state == "LIVE":
            return SessionToken(domain=self.domain, session_gen=self._session_gen, conn_instance=self._conn)
        if self._state == "AUTHENTICATED" and not require_live:
            return SessionToken(
                domain=self.domain,
                session_gen=self._session_gen,
                conn_instance=self._conn,
                authenticated_only=True,
            )
        return None

    def check_token(self, session: SessionToken, *, require_live: bool) -> NotSent | None:
        """Synchronous session-bound send check; must run before the first suspension point of a send."""
        if (
            self._state == "CLOSED"
            or self._conn is None
            or session.domain != self.domain
            or session.conn_instance != self._conn
            or session.session_gen != self._session_gen
        ):
            return NotSent(source=SRC_SDK, phase="session", code="E_SESSION_STALE", retryable=True)
        if require_live and (session.authenticated_only or self._state != "LIVE"):
            return NotSent(source=SRC_SDK, phase="session", code="E_SESSION_NOT_LIVE", retryable=True)
        return None

    def _logs(self) -> dict[str, FactLog]:
        return self._ex.logs[self._log_name]

    def coord(self, account_id: str, seq: int, epoch: str | None, segment: int) -> StreamCoord:
        if self._session_gen is None:
            raise SimSessionError("E_SESSION_CLOSED", "session was never authenticated")
        return StreamCoord(
            domain=self.domain,
            session_gen=self._session_gen,
            account_id=account_id,
            epoch=epoch,
            segment=segment,
            seq=seq,
        )

    def entry_coord(self, account_id: str, entry: LogEntry | None) -> StreamCoord:
        if entry is None:
            return self.coord(account_id, 0, self._ex.epoch, self._ex.segment)
        return self.coord(account_id, entry.seq, entry.epoch, entry.segment)

    # ------------------------------------------------------------------ connect / replay

    async def _open(self, sink: FactSink, accounts: Sequence[str], start: Literal["STORED", "EARLIEST"]) -> None:
        if self._sink is not None:
            raise SimSessionError("E_ALREADY_OPEN", "session already opened")
        unknown = [a for a in accounts if a not in self._logs()]
        if unknown:
            raise SimSessionError("E_UNKNOWN_ACCOUNT", f"unknown accounts {unknown}")
        self._sink = sink
        self._accounts = tuple(accounts)
        for acct in self._accounts:
            self._cursor.setdefault(acct, 0)
        self._connect(start)
        await self.drain()

    def _connect(self, start: Literal["STORED", "EARLIEST"]) -> None:
        self._n += 1
        self._session_gen = format_session_gen(self._ex.cfg.boot_seq, self._n)
        self._conn = f"{self._log_name}-conn-{self._n}"
        self._state = "AUTHENTICATED"
        epoch = self._ex.epoch
        self._metadata = SessionMetadata(self.domain.gateway_id, epoch, self._observe_all)
        resync = self._connected_before and (epoch is None or epoch != self._last_epoch)
        self._connected_before = True
        self._last_epoch = epoch
        q: deque[_Out] = deque()
        q.append(_Out(fact=SessionFact(domain=self.domain, session_gen=self._session_gen, state="AUTHENTICATED")))
        for acct in self._accounts:
            log = self._logs()[acct]
            if resync:
                # Facts emitted while disconnected are not replayed; the resync itself takes a fresh seq.
                start_cursor = log.last_seq
                self._cursor[acct] = start_cursor
                q.append(_Out(account_id=acct, entry=self._append_resync(acct, "SERVER_RESYNC")))
            else:
                start_cursor = 0 if start == "EARLIEST" else self._cursor[acct]
                self._cursor[acct] = start_cursor
                q.extend(_Out(account_id=acct, entry=e) for e in log.after(start_cursor))
            q.append(_Out(account_id=acct, lazy=partial(self._replay_done, acct, start_cursor)))
            q.append(_Out(account_id=acct, lazy=partial(self._readiness, acct, Readiness.READY)))
        q.append(
            _Out(
                fact=SessionFact(domain=self.domain, session_gen=self._session_gen, state="LIVE"),
                before=self._set_live,
            )
        )
        self._queue = q

    def _set_live(self) -> None:
        if self._state == "AUTHENTICATED":
            self._state = "LIVE"

    def _append_resync(self, account_id: str, reason: Literal["SERVER_RESYNC", "VISIBILITY_CHANGED"]) -> LogEntry:
        """Append a resync marker as a stream entry so it owns a fresh, never-reused `(segment, seq)`."""

        def build(coord: StreamCoord) -> BrokerFact:
            return ResyncFact(coord=coord, next_seq=coord.seq + 1, reason=reason)

        return self._logs()[account_id].append(self._ex.epoch, self._ex.segment, build)

    def _replay_done(self, account_id: str, start_cursor: int) -> BrokerFact:
        cursor = self._cursor[account_id]
        return ReplayDoneFact(
            coord=self.coord(account_id, cursor, self._ex.epoch, self._ex.segment),
            account_id=account_id,
            start_cursor_seq=start_cursor,
            cursor_seq=cursor,
        )

    def _readiness(self, account_id: str, readiness: Readiness) -> BrokerFact:
        return ReadinessFact(
            domain=self.domain, account_id=account_id, readiness=readiness, state_ver=self._ex.next_state_ver()
        )

    def _on_entry(self, account_id: str, entry: LogEntry) -> None:
        if self._state != "CLOSED" and account_id in self._accounts:
            self._queue.append(_Out(account_id=account_id, entry=entry))

    async def drain(self) -> None:
        """Deliver queued facts in order; facts produced by sink callbacks are delivered in the same drain."""
        if self._draining or self._sink is None:
            return
        self._draining = True
        try:
            while self._queue:
                out = self._queue.popleft()
                if out.before is not None:
                    out.before()
                fact = self._materialize(out)
                if fact is not None and self._sink is not None:
                    await self._sink.on_fact(fact)
        finally:
            self._draining = False

    def _materialize(self, out: _Out) -> BrokerFact | None:
        if out.fact is not None:
            return out.fact
        if out.lazy is not None:
            return out.lazy()
        if out.entry is None or out.account_id is None:
            return None
        if out.entry.seq <= self._cursor.get(out.account_id, 0):
            return None
        self._cursor[out.account_id] = out.entry.seq
        return out.entry.build(self.coord(out.account_id, out.entry.seq, out.entry.epoch, out.entry.segment))

    # ------------------------------------------------------------------ faults: disconnect / resync

    def disconnect(self) -> None:
        """Drop the underlying connection: tokens become stale at once, pending deliveries are discarded."""
        if self._state == "CLOSED" or self._session_gen is None:
            return
        self._state = "CLOSED"
        self._conn = None
        q: deque[_Out] = deque()
        q.append(_Out(fact=SessionFact(domain=self.domain, session_gen=self._session_gen, state="CLOSED")))
        for acct in self._accounts:
            q.append(
                _Out(
                    fact=ReadinessFact(
                        domain=self.domain,
                        account_id=acct,
                        readiness=Readiness.OFFLINE,
                        state_ver=self._ex.next_state_ver(),
                    )
                )
            )
        self._queue = q

    async def reconnect(self, *, epoch: EpochMode = "same") -> None:
        """Re-authenticate (new `session_gen` and `conn_instance`); `epoch` drives the server sequence epoch."""
        if self._sink is None:
            raise SimSessionError("E_NOT_OPEN", "reconnect before open")
        if self._state != "CLOSED":
            self.disconnect()
        await self.drain()
        self._ex.set_epoch(epoch)
        self._connect("STORED")
        await self.drain()

    def inject_visibility_changed(self, account_id: str) -> None:
        if self._state != "CLOSED":
            self._append_resync(account_id, "VISIBILITY_CHANGED")  # delivered via the log listener

    # ------------------------------------------------------------------ stream paging

    async def read_stream(self, *, account_id: str, after_seq: int, limit: int) -> StreamPage:
        if self._state == "CLOSED":
            raise SimSessionError("E_SESSION_CLOSED", "read_stream requires an authenticated session")
        if limit < 1 or after_seq < 0:
            raise ValueError("limit must be >= 1 and after_seq >= 0")
        log = self._logs().get(account_id)
        if log is None:
            raise SimSessionError("E_UNKNOWN_ACCOUNT", account_id)
        lim = min(limit, self._ex.cfg.stream_page_limit)
        rest = log.after(after_seq)
        page = rest[:lim]
        truncated = len(rest) > lim
        facts = tuple(e.build(self.coord(account_id, e.seq, e.epoch, e.segment)) for e in page)
        return StreamPage(facts=facts, next_seq=page[-1].seq + 1 if truncated else None, truncated=truncated)

    async def close(self) -> None:
        self._state = "CLOSED"
        self._conn = None
        self._sink = None
        self._queue.clear()
