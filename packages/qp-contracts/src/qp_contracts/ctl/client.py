"""Sans-IO qp-ctl/1 client state machine (doc/02 §9.1)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Literal

import msgspec

from qp_contracts.ctl.actions import ACTIONS, InstanceCtx, is_external_request_key
from qp_contracts.ctl.errors import CtlCode, from_wire_code
from qp_contracts.ctl.messages import (
    CTL_CAPABILITIES,
    CTL_MESSAGES,
    CTL_PROTO_MINOR,
    CtlBye,
    CtlEvent,
    CtlHello,
    CtlReject,
    CtlReq,
    CtlResp,
    CtlWelcome,
)
from qp_contracts.ctl.scope import parse_scope_key
from qp_contracts.model.base import QpStruct
from qp_contracts.wire.errors import WireError
from qp_contracts.wire.frame import MAX_FRAME_BYTES, FrameDecoder, decode_envelope, encode_frame

CtlClientState = Literal["INIT", "AWAIT_WELCOME", "OPEN", "CLOSED"]

_ENC = msgspec.msgpack.Encoder()
_DECS: dict[type[QpStruct], msgspec.msgpack.Decoder[QpStruct]] = {
    cls: msgspec.msgpack.Decoder(cls) for cls in set(CTL_MESSAGES.values())
}


@dataclass(frozen=True, slots=True)
class CtlConnected:
    welcome: CtlWelcome


@dataclass(frozen=True, slots=True)
class CtlRejected:
    reject: CtlReject


@dataclass(frozen=True, slots=True)
class CtlResponseReceived:
    resp: CtlResp
    ts_us: int | None = None  # Envelope.ts_us of the response frame (qp-exec clock)


@dataclass(frozen=True, slots=True)
class CtlEventReceived:
    event: CtlEvent


@dataclass(frozen=True, slots=True)
class CtlClosed:
    code: CtlCode
    detail: str


CtlClientEvent = CtlConnected | CtlRejected | CtlResponseReceived | CtlEventReceived | CtlClosed


@dataclass(frozen=True, slots=True)
class CtlRequestMeta:
    scope_key: str = "GLOBAL"
    ctx: InstanceCtx | None = None
    request_key: str | None = None


class CtlClient:
    """Sans-IO client for loopback qp-ctl/1 (no auth; verifies env/group/db_id mismatch)."""

    def __init__(  # noqa: PLR0913 - keyword-only identity/limit/capability settings of one connection
        self,
        *,
        client_name: str,
        expected_env: str,
        expected_execution_group: str,
        expected_db_id: str | None = None,
        max_frame_bytes: int = MAX_FRAME_BYTES,
        capabilities: tuple[str, ...] = (),
    ) -> None:
        unknown = sorted(set(capabilities) - set(CTL_CAPABILITIES))
        if unknown:
            raise ValueError(f"unknown qp-ctl capabilities: {unknown}")
        self.client_name = client_name
        self.expected_env = expected_env
        self.expected_execution_group = expected_execution_group
        self.expected_db_id = expected_db_id
        self.state: CtlClientState = "INIT"
        self.welcome: CtlWelcome | None = None
        self.offered_capabilities: tuple[str, ...] = tuple(sorted(set(capabilities)))
        # Negotiated per connection; empty until welcome (missing token == not supported).
        self.capabilities: frozenset[str] = frozenset()
        self._max_frame_bytes = max_frame_bytes
        self._decoder = FrameDecoder(max_frame_bytes=max_frame_bytes)
        self._next_req_id = 1
        self._out: deque[bytes] = deque()

    def start(self, *, now_us: int) -> None:
        if self.state != "INIT":
            raise ValueError(f"cannot start in state={self.state}")
        hello = CtlHello(
            client=self.client_name,
            proto_minor=CTL_PROTO_MINOR,
            expected_env=self.expected_env,
            expected_execution_group=self.expected_execution_group,
            expected_db_id=self.expected_db_id,
            capabilities=self.offered_capabilities,
        )
        self._out.append(encode_frame("hello", hello, ts_us=now_us, max_frame_bytes=self._max_frame_bytes))
        self.state = "AWAIT_WELCOME"

    def request(
        self,
        action: str,
        params: msgspec.Struct,
        *,
        now_us: int,
        meta: CtlRequestMeta | None = None,
    ) -> int:
        if self.state != "OPEN":
            raise ValueError(f"cannot send request in state={self.state}")
        spec = ACTIONS.get(action)
        if spec is None:
            raise ValueError(f"unknown action: {action!r}")
        m = meta or CtlRequestMeta()
        parse_scope_key(m.scope_key)
        if spec.kind == "write":
            if m.ctx is None or not m.request_key:
                raise ValueError(f"write action '{action}' requires ctx and request_key")
            if not is_external_request_key(m.request_key):
                raise ValueError("request_key must not use the reserved system prefix")
        elif m.request_key is not None:
            raise ValueError(f"non-write action '{action}' must not supply request_key")

        req_id = self._next_req_id
        self._next_req_id += 1
        req = CtlReq(
            req_id=req_id,
            action=action,
            scope_key=m.scope_key,
            ctx=m.ctx,
            request_key=m.request_key,
            params=msgspec.Raw(_ENC.encode(params)),
        )
        self._out.append(encode_frame("req", req, ts_us=now_us, max_frame_bytes=self._max_frame_bytes))
        return req_id

    def close(self, code: CtlCode = CtlCode.E_NORMAL, reason: str | None = None, *, now_us: int) -> None:
        if self.state == "CLOSED":
            return
        self._out.append(
            encode_frame("bye", CtlBye(code=code, reason=reason), ts_us=now_us, max_frame_bytes=self._max_frame_bytes)
        )
        self.state = "CLOSED"

    def _handle_handshake_payload(self, t: str, payload: QpStruct, *, now_us: int) -> list[CtlClientEvent]:
        if isinstance(payload, CtlWelcome):
            mismatch = (
                payload.env != self.expected_env
                or payload.execution_group != self.expected_execution_group
                or (self.expected_db_id is not None and payload.db_id != self.expected_db_id)
            )
            if mismatch:
                self.close(CtlCode.E_MISMATCH, "welcome identity mismatch", now_us=now_us)
                return [CtlClosed(CtlCode.E_MISMATCH, "welcome identity mismatch")]
            if payload.proto_minor != CTL_PROTO_MINOR:
                self.close(CtlCode.E_MISMATCH, "welcome proto_minor mismatch", now_us=now_us)
                return [CtlClosed(CtlCode.E_MISMATCH, "welcome proto_minor mismatch")]
            if not set(payload.capabilities) <= set(self.offered_capabilities):
                self.close(CtlCode.E_PROTOCOL, "welcome capabilities exceed hello", now_us=now_us)
                return [CtlClosed(CtlCode.E_PROTOCOL, "welcome capabilities exceed hello")]
            self.capabilities = frozenset(payload.capabilities)
            self.welcome = payload
            self.state = "OPEN"
            return [CtlConnected(payload)]
        if isinstance(payload, CtlReject):
            self.state = "CLOSED"
            return [CtlRejected(payload), CtlClosed(payload.code, payload.reason or "rejected")]
        self.close(CtlCode.E_PROTOCOL, f"unexpected '{t}' during handshake", now_us=now_us)
        return [CtlClosed(CtlCode.E_PROTOCOL, f"unexpected '{t}' during handshake")]

    def _handle_open_payload(
        self, t: str, payload: QpStruct, *, now_us: int, ts_us: int | None = None
    ) -> list[CtlClientEvent]:
        if isinstance(payload, CtlResp):
            return [CtlResponseReceived(payload, ts_us)]
        if isinstance(payload, CtlEvent):
            return [CtlEventReceived(payload)]
        self.close(CtlCode.E_PROTOCOL, f"unexpected '{t}' in OPEN", now_us=now_us)
        return [CtlClosed(CtlCode.E_PROTOCOL, f"unexpected '{t}' in OPEN")]

    def _handle_frame(
        self, t: str, raw_p: msgspec.Raw, *, now_us: int, ts_us: int | None = None
    ) -> list[CtlClientEvent]:
        cls = CTL_MESSAGES.get(("S2C", t))
        if cls is None:
            self.close(CtlCode.E_PROTOCOL, f"unexpected frame '{t}'", now_us=now_us)
            return [CtlClosed(CtlCode.E_PROTOCOL, f"unexpected frame '{t}'")]
        try:
            payload = _DECS[cls].decode(raw_p)
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            self.close(CtlCode.E_BAD_FRAME, str(exc), now_us=now_us)
            return [CtlClosed(CtlCode.E_BAD_FRAME, str(exc))]
        if isinstance(payload, CtlBye):
            self.state = "CLOSED"
            return [CtlClosed(payload.code, payload.reason or "server bye")]
        if self.state == "AWAIT_WELCOME":
            return self._handle_handshake_payload(t, payload, now_us=now_us)
        return self._handle_open_payload(t, payload, now_us=now_us, ts_us=ts_us)

    def _is_closed(self) -> bool:
        return self.state == "CLOSED"

    def receive_data(self, data: bytes, *, now_us: int) -> list[CtlClientEvent]:
        if self._is_closed():
            return []
        try:
            bodies = self._decoder.feed(data)
        except WireError as exc:
            code = from_wire_code(exc.code)
            self.close(code, exc.detail, now_us=now_us)
            return [CtlClosed(code, exc.detail)]
        events: list[CtlClientEvent] = []
        for body in bodies:
            if self._is_closed():
                break
            try:
                env = decode_envelope(body)
            except WireError as exc:
                code = from_wire_code(exc.code)
                self.close(code, exc.detail, now_us=now_us)
                events.append(CtlClosed(code, exc.detail))
                break
            events.extend(self._handle_frame(env.t, env.p, now_us=now_us, ts_us=env.ts_us))
        return events

    def data_to_send(self) -> bytes:
        chunks = list(self._out)
        self._out.clear()
        return b"".join(chunks)
