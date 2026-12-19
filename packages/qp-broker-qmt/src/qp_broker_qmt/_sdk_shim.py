"""Sole isolation boundary for qmt-gateway-sdk==0.2.0 GatewayClient private seams (G-SDK-1 & G-SDK-2).

qmt-gateway-sdk 0.2.0 exposes the underlying session generation (`_gen`), cursor/auth metadata (`_book`), and
generation-pinned RPC channel (`_call_on`) as private attributes on `GatewayClient`. All access to those private
members is confined strictly to this module and guarded by a fail-closed structural self-check.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import msgspec
from qmt_gateway.sdk.types import ClientState

from qp_contracts.ids import format_session_gen, is_valid
from qp_contracts.model.common import ExecDomain, SessionToken
from qp_contracts.model.facts import SessionFact
from qp_contracts.model.order import NotSent

VerifyStatus = Literal["VERIFIED", "UNVERIFIED"]

_BOOK_ATTRS: tuple[str, ...] = ("gateway_id", "session_epoch", "observe_all")
_END_STATES: frozenset[ClientState] = frozenset(
    {
        ClientState.BACKOFF,
        ClientState.REPLACED,
        ClientState.FAILED,
        ClientState.CLOSED,
    }
)


@dataclass(frozen=True, kw_only=True, slots=True)
class SeamCheckResult:
    """Result of the startup structural self-check on a GatewayClient instance."""

    auth_metadata_before_replay: VerifyStatus
    session_bound_send: VerifyStatus
    missing: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return (
            self.auth_metadata_before_replay == "VERIFIED"
            and self.session_bound_send == "VERIFIED"
            and not self.missing
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class AuthenticatedSession:
    """Authenticated session metadata captured synchronously on ClientState.REPLAYING (before any replay event)."""

    domain: ExecDomain
    gateway_id: str
    session_gen: str
    conn_instance: str
    epoch: str | None
    observe_all: bool
    gen_n: int


def check_client_seams(client: Any) -> SeamCheckResult:
    """Fail-closed structural self-check of required GatewayClient private seams."""
    missing: list[str] = []
    if not hasattr(client, "state"):
        missing.append("state")
    if not hasattr(client, "_gen"):
        missing.append("_gen")

    book = getattr(client, "_book", None)
    if book is None:
        missing.append("_book")
    else:
        for attr in _BOOK_ATTRS:
            if not hasattr(book, attr):
                missing.append(f"_book.{attr}")

    call_on = getattr(client, "_call_on", None)
    if not callable(call_on):
        missing.append("_call_on")

    if missing:
        return SeamCheckResult(
            auth_metadata_before_replay="UNVERIFIED",
            session_bound_send="UNVERIFIED",
            missing=tuple(missing),
        )
    return SeamCheckResult(
        auth_metadata_before_replay="VERIFIED",
        session_bound_send="VERIFIED",
        missing=(),
    )


def _format_conn_instance(gateway_id: str, gen_n: int) -> str:
    candidate = f"{gateway_id}:{gen_n}"
    if is_valid("short_str", candidate):
        return candidate
    suffix = f":{gen_n}"
    trimmed = "".join(ch for ch in gateway_id if 0x21 <= ord(ch) <= 0x7E)[: 64 - len(suffix)]
    return f"{trimmed or 'gw'}{suffix}"


class SdkShim:
    """G-SDK-1 & G-SDK-2 shim pinned to a single GatewayClient instance."""

    def __init__(
        self,
        client: Any,
        *,
        domain: ExecDomain,
        boot_seq: int = 1,
        enqueue_front: Callable[[SessionFact], None] | None = None,
    ) -> None:
        if type(boot_seq) is not int or boot_seq < 1:
            raise ValueError(f"boot_seq must be a positive int, got {boot_seq!r}")
        self._client: Any = client
        self._domain: ExecDomain = domain
        self._boot_seq: int = boot_seq
        self._enqueue_front = enqueue_front
        self._seams: SeamCheckResult = check_client_seams(client)
        self._active_gen: Any | None = None
        self._active_session: AuthenticatedSession | None = None
        self._pending_facts: deque[SessionFact] = deque()

    @property
    def seams(self) -> SeamCheckResult:
        return self._seams

    @property
    def auth_metadata_before_replay(self) -> VerifyStatus:
        return self._seams.auth_metadata_before_replay

    @property
    def session_bound_send(self) -> VerifyStatus:
        return self._seams.session_bound_send

    @property
    def verified(self) -> bool:
        return self._seams.ok

    @property
    def active_session(self) -> AuthenticatedSession | None:
        return self._active_session

    def drain_pending_facts(self) -> tuple[SessionFact, ...]:
        """Drain synchronously queued SessionFacts in FIFO order ahead of replay events."""
        if not self._pending_facts:
            return ()
        out = tuple(self._pending_facts)
        self._pending_facts.clear()
        return out

    def _emit_fact(self, fact: SessionFact) -> SessionFact:
        if self._enqueue_front is not None:
            self._enqueue_front(fact)
        else:
            self._pending_facts.append(fact)
        return fact

    def on_connection_state(self, state: ClientState, _detail: str | None = None) -> SessionFact | None:
        """Synchronous `ClientHandlers.on_connection_state` hook implementing G-SDK-1.

        GatewayClient._establish calls `_book.on_hello_ack(...)` and then synchronously transitions to
        `ClientState.REPLAYING` before scheduling `_consumer(gen)`, so metadata and `SessionFact("AUTHENTICATED")`
        are recorded strictly before any replay event is dispatched.
        """
        if not self.verified:
            self._active_gen = None
            self._active_session = None
            return None

        if state is ClientState.REPLAYING:
            gen = getattr(self._client, "_gen", None)
            book = getattr(self._client, "_book", None)
            gen_n = getattr(gen, "n", None)
            if gen is None or book is None or type(gen_n) is not int or gen_n < 1:
                self._active_gen = None
                self._active_session = None
                return None

            raw_gw = getattr(book, "gateway_id", None)
            gateway_id = raw_gw if isinstance(raw_gw, str) and raw_gw else self._domain.gateway_id
            raw_epoch = getattr(book, "session_epoch", "")
            # Empty session_epoch must surface as epoch=None so upper layers fail-closed into MANUAL_HOLD.
            epoch: str | None = raw_epoch if isinstance(raw_epoch, str) and raw_epoch != "" else None
            observe_all = bool(getattr(book, "observe_all", False))

            session_gen = format_session_gen(self._boot_seq, gen_n)
            conn_instance = _format_conn_instance(gateway_id, gen_n)
            self._active_gen = gen
            self._active_session = AuthenticatedSession(
                domain=self._domain,
                gateway_id=gateway_id,
                session_gen=session_gen,
                conn_instance=conn_instance,
                epoch=epoch,
                observe_all=observe_all,
                gen_n=gen_n,
            )
            return self._emit_fact(
                SessionFact(domain=self._domain, session_gen=session_gen, state="AUTHENTICATED")
            )

        if state is ClientState.LIVE:
            gen = getattr(self._client, "_gen", None)
            sess = self._active_session
            if sess is not None and gen is self._active_gen and bool(getattr(gen, "usable", False)):
                return self._emit_fact(
                    SessionFact(domain=self._domain, session_gen=sess.session_gen, state="LIVE")
                )
            return None

        if state in _END_STATES:
            prev = self._active_session
            self._active_gen = None
            self._active_session = None
            if prev is not None:
                return self._emit_fact(
                    SessionFact(domain=self._domain, session_gen=prev.session_gen, state="CLOSED")
                )
            return None

        if state is ClientState.CONNECTING:
            self._active_gen = None
            self._active_session = None
        return None

    def usable_gen(self) -> Any | None:
        """Return the currently bound usable `_Gen`, or None if unverified/disconnected/rotated."""
        if not self.verified or self._active_gen is None or self._active_session is None:
            return None
        gen = getattr(self._client, "_gen", None)
        if gen is None or gen is not self._active_gen:
            return None
        if not bool(getattr(gen, "usable", False)):
            return None
        return gen

    def current_session(self, *, require_live: bool = True) -> SessionToken | None:
        """Return a session-bound token for the active usable generation (G-SDK-2)."""
        gen = self.usable_gen()
        sess = self._active_session
        if gen is None or sess is None:
            return None
        state = getattr(self._client, "state", None)
        if state is ClientState.LIVE:
            return SessionToken(
                domain=sess.domain,
                session_gen=sess.session_gen,
                conn_instance=sess.conn_instance,
                authenticated_only=False,
            )
        if not require_live and state is ClientState.REPLAYING:
            return SessionToken(
                domain=sess.domain,
                session_gen=sess.session_gen,
                conn_instance=sess.conn_instance,
                authenticated_only=True,
            )
        return None

    def verify_send_session(
        self,
        session: SessionToken,
        *,
        require_live: bool,
    ) -> tuple[Any, None] | tuple[None, NotSent]:
        """Synchronous G-SDK-2 pre-send check; MUST run before any `await`."""
        mismatch = NotSent(source="adapter", phase="PRE_SEND", code="E_SESSION_MISMATCH", retryable=False)
        gen = self.usable_gen()
        sess = self._active_session
        if gen is None or sess is None:
            return None, mismatch
        if (
            session.domain != sess.domain
            or session.conn_instance != sess.conn_instance
            or session.session_gen != sess.session_gen
        ):
            return None, mismatch
        state = getattr(self._client, "state", None)
        if require_live:
            if session.authenticated_only or state is not ClientState.LIVE:
                return None, mismatch
        elif state not in (ClientState.REPLAYING, ClientState.LIVE):
            return None, mismatch
        return gen, None

    async def call_on(
        self,
        *,
        session: SessionToken,
        require_live: bool,
        method: str,
        params: msgspec.Struct,
        timeout: float | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> Any:
        """Invoke GatewayClient._call_on pinned strictly to `session`'s active `_Gen` (G-SDK-2).

        Performs the session/generation check synchronously before the first `await`, returning `NotSent`
        immediately on mismatch without waiting for any reconnect.
        """
        gen, err = self.verify_send_session(session, require_live=require_live)
        if err is not None:
            return err
        return await self._client._call_on(gen, method, params, timeout, dict(extra or {}))


__all__ = [
    "AuthenticatedSession",
    "SdkShim",
    "SeamCheckResult",
    "VerifyStatus",
    "check_client_seams",
]
