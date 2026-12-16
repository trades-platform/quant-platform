"""Sans-IO qp-ctl/1 server state machine (env/group/db_id guard, strict decode, topic coalescing; doc/02 §9)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Literal

import msgspec

from qp_contracts.ctl.actions import (
    ACTIONS,
    ActionSpec,
    AuditReceiptParams,
    CtlTopic,
    InstanceCtx,
    check_scope,
    is_external_request_key,
)
from qp_contracts.ctl.canonical import ctl_params_digest
from qp_contracts.ctl.errors import CtlCode, from_wire_code
from qp_contracts.ctl.messages import (
    CTL_CAPABILITIES,
    CTL_MESSAGES,
    CTL_PROTO_MINOR,
    CtlBye,
    CtlErrDetail,
    CtlEvent,
    CtlHello,
    CtlLimits,
    CtlReject,
    CtlReq,
    CtlResp,
    CtlWelcome,
    negotiate_capabilities,
)
from qp_contracts.ctl.scope import Scope, parse_scope_key
from qp_contracts.enums import ExecLifecycleState
from qp_contracts.model.base import QpStruct
from qp_contracts.wire.errors import WireError
from qp_contracts.wire.frame import FrameDecoder, decode_envelope, encode_frame

CtlServerState = Literal["AWAIT_HELLO", "OPEN", "CLOSED"]

_ENC = msgspec.msgpack.Encoder()
_MSG_DECS: dict[type[QpStruct], msgspec.msgpack.Decoder[QpStruct]] = {
    cls: msgspec.msgpack.Decoder(cls) for cls in set(CTL_MESSAGES.values())
}
_PARAM_DECS: dict[type[msgspec.Struct], msgspec.msgpack.Decoder[msgspec.Struct]] = {
    spec.params_type: msgspec.msgpack.Decoder(spec.params_type) for spec in ACTIONS.values()
}


@dataclass(frozen=True, slots=True)
class CtlServerIdentity:
    env: str
    execution_group: str
    db_id: str
    boot_seq: int
    exec_boot_id: str
    lifecycle_state: ExecLifecycleState
    limits: CtlLimits = CtlLimits()
    # Only the capability tokens the qp-exec really implements (passed in by the host process).
    capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        unknown = sorted(set(self.capabilities) - set(CTL_CAPABILITIES))
        if unknown:
            raise ValueError(f"unknown qp-ctl capabilities: {unknown}")


@dataclass(frozen=True, slots=True)
class ValidatedCtlRequest:
    req_id: int
    action: str
    spec: ActionSpec
    scope: Scope
    scope_key: str
    ctx: InstanceCtx | None
    request_key: str | None
    params: msgspec.Struct
    params_canonical: bytes
    digest: str


@dataclass(frozen=True, slots=True)
class CtlClientHello:
    hello: CtlHello


@dataclass(frozen=True, slots=True)
class CtlServerClosed:
    code: CtlCode
    detail: str


CtlServerEvent = CtlClientHello | ValidatedCtlRequest | CtlServerClosed


def _decode_params(spec: ActionSpec, scope: Scope, raw: msgspec.Raw) -> msgspec.Struct | tuple[CtlCode, str]:
    """Strictly decode params, then run the envelope checks that need them (reserved receipt keys, scope rule)."""
    try:
        params = _PARAM_DECS[spec.params_type].decode(raw)
    except (msgspec.DecodeError, msgspec.ValidationError):
        return CtlCode.E_INVALID_PARAMS, "params"
    if isinstance(params, AuditReceiptParams) and not is_external_request_key(params.request_key):
        return CtlCode.E_INVALID_PARAMS, "request_key"
    if not check_scope(spec, scope, params):
        return CtlCode.E_SCOPE, "scope_key"
    return params


class CtlServerConn:
    """Sans-IO server connection for loopback qp-ctl/1."""

    def __init__(
        self,
        identity: CtlServerIdentity,
        *,
        max_resp_pending: int = 256,
        max_keys_per_topic: int = 64,
    ) -> None:
        self.identity = identity
        self.state: CtlServerState = "AWAIT_HELLO"
        self.client_name: str | None = None
        # Negotiated per connection (intersection of hello and identity); empty until hello is accepted.
        self.capabilities: frozenset[str] = frozenset()
        self._max_frame_bytes = identity.limits.max_frame_bytes
        self._max_resp_pending = max_resp_pending
        self._max_keys_per_topic = max_keys_per_topic
        self._decoder = FrameDecoder(max_frame_bytes=self._max_frame_bytes)
        self._resp_queue: deque[bytes] = deque()
        self._topic_pending: dict[CtlTopic, CtlEvent] = {}

    def _send_err(
        self,
        req_id: int,
        code: CtlCode,
        *,
        now_us: int,
        field: str | None = None,
        detail: CtlErrDetail | None = None,
    ) -> None:
        resp = CtlResp(req_id=req_id, status="ERR", code=code, field=field, detail=detail)
        self._resp_queue.append(encode_frame("resp", resp, ts_us=now_us, max_frame_bytes=self._max_frame_bytes))

    def send_result(self, req_id: int, result: msgspec.Struct, *, now_us: int) -> list[CtlServerEvent]:
        if self.state != "OPEN":
            return []
        if len(self._resp_queue) >= self._max_resp_pending:
            self.close(CtlCode.E_BACKPRESSURE, "response queue full", now_us=now_us)
            return [CtlServerClosed(CtlCode.E_BACKPRESSURE, "response queue full")]
        resp = CtlResp(req_id=req_id, status="OK", result=msgspec.Raw(_ENC.encode(result)))
        self._resp_queue.append(encode_frame("resp", resp, ts_us=now_us, max_frame_bytes=self._max_frame_bytes))
        return []

    def send_error(
        self,
        req_id: int,
        code: CtlCode,
        *,
        now_us: int,
        field: str | None = None,
        detail: CtlErrDetail | None = None,
    ) -> list[CtlServerEvent]:
        if self.state != "OPEN":
            return []
        if len(self._resp_queue) >= self._max_resp_pending:
            self.close(CtlCode.E_BACKPRESSURE, "response queue full", now_us=now_us)
            return [CtlServerClosed(CtlCode.E_BACKPRESSURE, "response queue full")]
        self._send_err(req_id, code, now_us=now_us, field=field, detail=detail)
        return []

    def queue_event(self, event: CtlEvent) -> None:
        """Coalesce invalidation events per topic by merging affected key sets (doc/02 §9.2)."""
        if self.state != "OPEN":
            return
        prev = self._topic_pending.get(event.topic)
        if prev is None:
            self._topic_pending[event.topic] = event
            return
        if prev.full_topic or event.full_topic:
            merged_keys: tuple[str, ...] = ()
            full = True
        else:
            combined = tuple(dict.fromkeys((*prev.keys, *event.keys)))
            if len(combined) > self._max_keys_per_topic:
                merged_keys = ()
                full = True
            else:
                merged_keys = combined
                full = False
        self._topic_pending[event.topic] = CtlEvent(
            sub_id=event.sub_id,
            topic=event.topic,
            boot_seq=event.boot_seq,
            topic_ver=max(prev.topic_ver, event.topic_ver),
            ts_us=event.ts_us,
            keys=merged_keys,
            full_topic=full,
        )

    def close(self, code: CtlCode, detail: str, *, now_us: int) -> None:
        if self.state == "CLOSED":
            return
        self._topic_pending.clear()
        self._resp_queue.append(
            encode_frame("bye", CtlBye(code=code, reason=detail), ts_us=now_us, max_frame_bytes=self._max_frame_bytes)
        )
        self.state = "CLOSED"

    def _handle_hello(self, raw_p: msgspec.Raw, *, now_us: int) -> list[CtlServerEvent]:
        try:
            hello = _MSG_DECS[CtlHello].decode(raw_p)
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            self.close(CtlCode.E_BAD_FRAME, str(exc), now_us=now_us)
            return [CtlServerClosed(CtlCode.E_BAD_FRAME, str(exc))]
        if not isinstance(hello, CtlHello):
            self.close(CtlCode.E_BAD_FRAME, "unexpected hello type", now_us=now_us)
            return [CtlServerClosed(CtlCode.E_BAD_FRAME, "unexpected hello type")]
        ident = self.identity
        mismatch = (
            hello.expected_env != ident.env
            or hello.expected_execution_group != ident.execution_group
            or (hello.expected_db_id is not None and hello.expected_db_id != ident.db_id)
            or hello.proto_minor != CTL_PROTO_MINOR
        )
        if mismatch:
            rej = CtlReject(code=CtlCode.E_MISMATCH, reason="env/group/db_id/proto_minor mismatch")
            self._resp_queue.append(encode_frame("reject", rej, ts_us=now_us, max_frame_bytes=self._max_frame_bytes))
            self.state = "CLOSED"
            return [CtlServerClosed(CtlCode.E_MISMATCH, "client hello mismatch")]

        self.client_name = hello.client
        self.capabilities = frozenset(negotiate_capabilities(hello.capabilities, ident.capabilities))
        welcome = CtlWelcome(
            env=ident.env,
            execution_group=ident.execution_group,
            db_id=ident.db_id,
            boot_seq=ident.boot_seq,
            exec_boot_id=ident.exec_boot_id,
            proto_minor=CTL_PROTO_MINOR,
            lifecycle_state=ident.lifecycle_state,
            limits=ident.limits,
            server_us=now_us,
            capabilities=tuple(sorted(self.capabilities)),
        )
        self._resp_queue.append(encode_frame("welcome", welcome, ts_us=now_us, max_frame_bytes=self._max_frame_bytes))
        self.state = "OPEN"
        return [CtlClientHello(hello)]

    def _validate_write_ctx(self, req: CtlReq) -> tuple[CtlCode, str] | None:
        if req.ctx is None:
            return CtlCode.E_INVALID_PARAMS, "ctx"
        if not req.request_key or not is_external_request_key(req.request_key):
            return CtlCode.E_INVALID_PARAMS, "request_key"
        ident = self.identity
        if (
            req.ctx.env != ident.env
            or req.ctx.execution_group != ident.execution_group
            or req.ctx.db_id != ident.db_id
            or req.ctx.boot_seq != ident.boot_seq
        ):
            return CtlCode.E_STALE_CONTEXT, "ctx"
        return None

    def _check_req_envelope(self, req: CtlReq) -> tuple[ActionSpec, Scope] | tuple[CtlCode, str]:
        spec = ACTIONS.get(req.action)
        if spec is None:
            return CtlCode.E_UNSUPPORTED, "action"
        try:
            scope = parse_scope_key(req.scope_key)
        except ValueError:
            return CtlCode.E_SCOPE, "scope_key"
        if spec.kind == "write":
            ctx_err = self._validate_write_ctx(req)
            if ctx_err is not None:
                return ctx_err
        elif req.request_key is not None:
            return CtlCode.E_INVALID_PARAMS, "request_key"
        return spec, scope

    def _handle_req(self, raw_p: msgspec.Raw, *, now_us: int) -> list[CtlServerEvent]:
        try:
            req = _MSG_DECS[CtlReq].decode(raw_p)
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            self.close(CtlCode.E_BAD_FRAME, str(exc), now_us=now_us)
            return [CtlServerClosed(CtlCode.E_BAD_FRAME, str(exc))]
        if not isinstance(req, CtlReq):
            self.close(CtlCode.E_BAD_FRAME, "unexpected req type", now_us=now_us)
            return [CtlServerClosed(CtlCode.E_BAD_FRAME, "unexpected req type")]

        checked = self._check_req_envelope(req)
        first, second = checked
        if isinstance(first, CtlCode) and isinstance(second, str):
            self._send_err(req.req_id, first, now_us=now_us, field=second)
            return []
        if not isinstance(first, ActionSpec) or not isinstance(second, Scope):
            self._send_err(req.req_id, CtlCode.E_INTERNAL, now_us=now_us)
            return []
        spec, scope = first, second

        decoded = _decode_params(spec, scope, req.params)
        if isinstance(decoded, tuple):
            self._send_err(req.req_id, decoded[0], now_us=now_us, field=decoded[1])
            return []
        params = decoded

        canon, digest = ctl_params_digest(req.action, req.scope_key, params)
        return [
            ValidatedCtlRequest(
                req_id=req.req_id,
                action=req.action,
                spec=spec,
                scope=scope,
                scope_key=req.scope_key,
                ctx=req.ctx,
                request_key=req.request_key,
                params=params,
                params_canonical=canon,
                digest=digest,
            )
        ]

    def _is_closed(self) -> bool:
        return self.state == "CLOSED"

    def receive_data(self, data: bytes, *, now_us: int) -> list[CtlServerEvent]:
        if self._is_closed():
            return []
        try:
            bodies = self._decoder.feed(data)
        except WireError as exc:
            code = from_wire_code(exc.code)
            self.close(code, exc.detail, now_us=now_us)
            return [CtlServerClosed(code, exc.detail)]
        events: list[CtlServerEvent] = []
        for body in bodies:
            if self._is_closed():
                break
            try:
                env = decode_envelope(body)
            except WireError as exc:
                code = from_wire_code(exc.code)
                self.close(code, exc.detail, now_us=now_us)
                events.append(CtlServerClosed(code, exc.detail))
                break
            if env.t == "bye":
                self.state = "CLOSED"
                events.append(CtlServerClosed(CtlCode.E_NORMAL, "client bye"))
                break
            if self.state == "AWAIT_HELLO":
                if env.t != "hello":
                    self.close(CtlCode.E_PROTOCOL, f"expected hello, got '{env.t}'", now_us=now_us)
                    events.append(CtlServerClosed(CtlCode.E_PROTOCOL, f"expected hello, got '{env.t}'"))
                    break
                events.extend(self._handle_hello(env.p, now_us=now_us))
            elif env.t == "req":
                events.extend(self._handle_req(env.p, now_us=now_us))
            else:
                self.close(CtlCode.E_PROTOCOL, f"unexpected frame '{env.t}' in OPEN", now_us=now_us)
                events.append(CtlServerClosed(CtlCode.E_PROTOCOL, f"unexpected frame '{env.t}'"))
                break
        return events

    def data_to_send(self, *, now_us: int = 0) -> bytes:
        chunks = list(self._resp_queue)
        self._resp_queue.clear()
        for topic in list(self._topic_pending):
            ev = self._topic_pending.pop(topic)
            chunks.append(encode_frame("event", ev, ts_us=now_us or ev.ts_us, max_frame_bytes=self._max_frame_bytes))
        return b"".join(chunks)
