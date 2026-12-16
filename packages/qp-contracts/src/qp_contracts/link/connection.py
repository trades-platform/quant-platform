"""Sans-IO qp-link/1 connection state machine (v2 handshake: init -> hello -> welcome; doc/02 §8)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Literal

import msgspec

from qp_contracts.link.errors import LinkCode, from_wire_code
from qp_contracts.link.messages import (
    MESSAGES,
    REQUEST_TYPES,
    TYPE_TO_TAG,
    Bye,
    Hello,
    Init,
    LinkDirection,
    Reject,
    Welcome,
    lo_key,
)
from qp_contracts.model.base import QpStruct
from qp_contracts.wire.errors import WireError
from qp_contracts.wire.frame import MAX_FRAME_BYTES, Envelope, FrameDecoder, decode_envelope, encode_frame

LinkState = Literal[
    "AWAIT_INIT",
    "INIT_RECEIVED",
    "AWAIT_HELLO",
    "HELLO_RECEIVED",
    "AWAIT_WELCOME",
    "OPEN",
    "CLOSED",
]


@dataclass(frozen=True, slots=True)
class InitReceived:
    init: Init


@dataclass(frozen=True, slots=True)
class HelloReceived:
    hello: Hello


@dataclass(frozen=True, slots=True)
class Established:
    welcome: Welcome


@dataclass(frozen=True, slots=True)
class Rejected:
    reject: Reject


@dataclass(frozen=True, slots=True)
class MessageReceived:
    t: str
    frame_id: int | None
    payload: QpStruct


@dataclass(frozen=True, slots=True)
class TargetUndecodable:
    frame_id: int | None
    field: str | None


@dataclass(frozen=True, slots=True)
class UnknownMessageIgnored:
    t: str


@dataclass(frozen=True, slots=True)
class HeartbeatDue:
    pass


@dataclass(frozen=True, slots=True)
class PeerBye:
    bye: Bye


@dataclass(frozen=True, slots=True)
class ConnectionClosed:
    code: LinkCode
    detail: str


LinkEvent = (
    InitReceived
    | HelloReceived
    | Established
    | Rejected
    | MessageReceived
    | TargetUndecodable
    | UnknownMessageIgnored
    | HeartbeatDue
    | PeerBye
    | ConnectionClosed
)

_DECODERS: dict[type[QpStruct], msgspec.msgpack.Decoder[QpStruct]] = {
    cls: msgspec.msgpack.Decoder(cls) for cls in set(MESSAGES.values())
}


@dataclass(frozen=True, slots=True)
class LinkConfig:
    max_frame_bytes: int = MAX_FRAME_BYTES
    hb_interval_ms: int = 1000
    hb_timeout_ms: int = 5000
    max_hi_pending: int = 1024


class LinkConnection:
    """Sans-IO qp-link/1 state machine supporting both qp-exec server and strategy host roles."""

    def __init__(
        self,
        role: Literal["host", "server"],
        *,
        now_us: int,
        config: LinkConfig | None = None,
    ) -> None:
        cfg = config or LinkConfig()
        self.role: Literal["host", "server"] = role
        self.state: LinkState = "AWAIT_INIT"
        self._tx_dir: LinkDirection = "H2S" if role == "host" else "S2H"
        self._rx_dir: LinkDirection = "S2H" if role == "host" else "H2S"
        self._max_frame_bytes = cfg.max_frame_bytes
        self._decoder = FrameDecoder(max_frame_bytes=cfg.max_frame_bytes)
        self._hb_interval_us = cfg.hb_interval_ms * 1000
        self._hb_timeout_us = cfg.hb_timeout_ms * 1000
        self._max_hi_pending = cfg.max_hi_pending
        self._last_rx_us = now_us
        self._last_tx_us = now_us
        self._last_rx_req_id = 0
        self._last_tx_req_id = 0
        self._hi_queue: deque[bytes] = deque()
        self._lo_queue: dict[str | tuple[str, int], bytes] = {}
        self._peer_bye_seen = False

    @property
    def hi_queue_depth(self) -> int:
        return len(self._hi_queue)

    @property
    def lo_coalesced_depth(self) -> int:
        return len(self._lo_queue)

    def _enqueue_hi(self, raw: bytes, *, now_us: int, is_bye: bool = False) -> bool:
        if not is_bye and len(self._hi_queue) >= self._max_hi_pending:
            return False
        self._hi_queue.append(raw)
        self._last_tx_us = now_us
        return True

    def start_init(self, init: Init, *, now_us: int) -> None:
        """Server (qp-exec) initiates handshake by sending Init."""
        if self.role != "server" or self.state != "AWAIT_INIT":
            raise ValueError(f"start_init invalid for role={self.role} state={self.state}")
        raw = encode_frame("init", init, ts_us=now_us, max_frame_bytes=self._max_frame_bytes)
        self._enqueue_hi(raw, now_us=now_us)
        self.state = "AWAIT_HELLO"
        self._last_rx_us = now_us

    def send_hello(self, hello: Hello, *, now_us: int) -> None:
        """Host replies with Hello after verifying Init."""
        if self.role != "host" or self.state != "INIT_RECEIVED":
            raise ValueError(f"send_hello invalid for role={self.role} state={self.state}")
        raw = encode_frame("hello", hello, ts_us=now_us, max_frame_bytes=self._max_frame_bytes)
        self._enqueue_hi(raw, now_us=now_us)
        self.state = "AWAIT_WELCOME"
        self._last_rx_us = now_us

    def accept(self, welcome: Welcome, *, now_us: int) -> None:
        """Server (qp-exec) accepts Hello and enters OPEN."""
        if self.role != "server" or self.state != "HELLO_RECEIVED":
            raise ValueError(f"accept invalid for role={self.role} state={self.state}")
        self._hb_interval_us = welcome.hb_interval_ms * 1000
        self._hb_timeout_us = welcome.hb_timeout_ms * 1000
        raw = encode_frame("welcome", welcome, ts_us=now_us, max_frame_bytes=self._max_frame_bytes)
        self._enqueue_hi(raw, now_us=now_us)
        self.state = "OPEN"
        self._last_rx_us = now_us

    def reject(
        self,
        code: LinkCode,
        *,
        now_us: int,
        field: str | None = None,
        feature: str | None = None,
        ref_id: int | None = None,
    ) -> None:
        """Server (qp-exec) sends Reject (closes session if still in handshake)."""
        if self.role != "server" or self.state == "CLOSED":
            raise ValueError(f"reject invalid for role={self.role} state={self.state}")
        msg = Reject(code=code, field=field, feature=feature, ref_id=ref_id)
        raw = encode_frame("reject", msg, ts_us=now_us, max_frame_bytes=self._max_frame_bytes)
        self._enqueue_hi(raw, now_us=now_us, is_bye=self.state != "OPEN")
        if self.state != "OPEN":
            self.state = "CLOSED"

    def send(self, msg: QpStruct, *, now_us: int, frame_id: int | None = None) -> list[LinkEvent]:
        """Queue an application frame while OPEN."""
        if self.state != "OPEN":
            raise ValueError(f"cannot send {type(msg).__name__} in state={self.state}")
        tag = TYPE_TO_TAG.get((self._tx_dir, type(msg)))
        if tag is None or tag in {"init", "hello", "welcome", "bye"}:
            raise ValueError(f"message {type(msg).__name__} not valid for direction={self._tx_dir}")
        if tag in REQUEST_TYPES:
            if frame_id is None or frame_id <= self._last_tx_req_id:
                raise ValueError(f"{tag} requires strictly increasing frame_id > {self._last_tx_req_id}")
            self._last_tx_req_id = frame_id
        elif frame_id is not None:
            raise ValueError(f"{tag} must not specify frame_id")

        raw = encode_frame(tag, msg, ts_us=now_us, frame_id=frame_id, max_frame_bytes=self._max_frame_bytes)
        key = lo_key(tag, msg)
        if key is not None:
            self._lo_queue[key] = raw
            self._last_tx_us = now_us
            return []
        if not self._enqueue_hi(raw, now_us=now_us):
            self.state = "CLOSED"
            return [ConnectionClosed(LinkCode.E_BACKPRESSURE, "HI outbound queue full")]
        return []

    def close(self, code: LinkCode, reason: str | None, *, now_us: int) -> None:
        if self.state == "CLOSED":
            return
        raw = encode_frame("bye", Bye(code=code, reason=reason), ts_us=now_us, max_frame_bytes=self._max_frame_bytes)
        self._enqueue_hi(raw, now_us=now_us, is_bye=True)
        self.state = "CLOSED"

    def _fail_close(self, code: LinkCode, detail: str, *, now_us: int) -> list[LinkEvent]:
        self.close(code, detail, now_us=now_us)
        return [ConnectionClosed(code, detail)]

    def _decode_payload(self, cls: type[QpStruct], raw: msgspec.Raw) -> QpStruct:
        return _DECODERS[cls].decode(raw)

    def _dispatch_handshake_payload(self, env_t: str, payload: QpStruct, *, now_us: int) -> list[LinkEvent]:
        if self.state == "AWAIT_INIT" and self.role == "host" and isinstance(payload, Init):
            self.state = "INIT_RECEIVED"
            return [InitReceived(payload)]
        if self.state == "AWAIT_HELLO" and self.role == "server" and isinstance(payload, Hello):
            self.state = "HELLO_RECEIVED"
            return [HelloReceived(payload)]
        if self.state == "AWAIT_WELCOME" and self.role == "host":
            if isinstance(payload, Welcome):
                self._hb_interval_us = payload.hb_interval_ms * 1000
                self._hb_timeout_us = payload.hb_timeout_ms * 1000
                self.state = "OPEN"
                return [Established(payload)]
            if isinstance(payload, Reject):
                self.state = "CLOSED"
                return [Rejected(payload), ConnectionClosed(payload.code, "rejected by server")]
        return self._fail_close(LinkCode.E_PROTOCOL, f"frame '{env_t}' invalid in state {self.state}", now_us=now_us)

    def _handle_handshake_frame(self, env: Envelope, *, now_us: int) -> list[LinkEvent]:
        if env.t == "bye":
            return self._handle_bye(env, now_us=now_us)
        if env.id is not None:
            return self._fail_close(LinkCode.E_PROTOCOL, "handshake frame must not carry id", now_us=now_us)
        cls = MESSAGES.get((self._rx_dir, env.t))
        if cls is None:
            return self._fail_close(LinkCode.E_PROTOCOL, f"unexpected frame '{env.t}' during handshake", now_us=now_us)
        try:
            payload = self._decode_payload(cls, env.p)
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            return self._fail_close(LinkCode.E_BAD_FRAME, f"invalid handshake payload: {exc}", now_us=now_us)
        return self._dispatch_handshake_payload(env.t, payload, now_us=now_us)

    def _handle_bye(self, env: Envelope, *, now_us: int) -> list[LinkEvent]:
        try:
            bye = _DECODERS[Bye].decode(env.p)
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            return self._fail_close(LinkCode.E_BAD_FRAME, f"invalid bye: {exc}", now_us=now_us)
        if not isinstance(bye, Bye):
            return self._fail_close(LinkCode.E_BAD_FRAME, "unexpected bye type", now_us=now_us)
        self._peer_bye_seen = True
        self.state = "CLOSED"
        return [PeerBye(bye), ConnectionClosed(bye.code, bye.reason or "peer bye")]

    def _validate_open_envelope(self, env: Envelope, *, now_us: int) -> type[QpStruct] | list[LinkEvent]:
        if env.t in {"init", "hello", "welcome"}:
            return self._fail_close(LinkCode.E_PROTOCOL, f"duplicate handshake frame '{env.t}'", now_us=now_us)
        cls = MESSAGES.get((self._rx_dir, env.t))
        if cls is None:
            if (self._tx_dir, env.t) in MESSAGES:
                return self._fail_close(LinkCode.E_PROTOCOL, f"wrong direction for '{env.t}'", now_us=now_us)
            return [UnknownMessageIgnored(env.t)]
        if env.t in REQUEST_TYPES:
            if env.id is None or env.id <= self._last_rx_req_id:
                return self._fail_close(LinkCode.E_PROTOCOL, "request id missing or non-monotonic", now_us=now_us)
            self._last_rx_req_id = env.id
        elif env.id is not None:
            return self._fail_close(LinkCode.E_PROTOCOL, f"non-request '{env.t}' must not have id", now_us=now_us)
        return cls

    def _handle_open_frame(self, env: Envelope, *, now_us: int) -> list[LinkEvent]:
        if env.t == "bye":
            return self._handle_bye(env, now_us=now_us)
        checked = self._validate_open_envelope(env, now_us=now_us)
        if isinstance(checked, list):
            return checked
        try:
            payload = self._decode_payload(checked, env.p)
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            if env.t == "target":
                return [TargetUndecodable(frame_id=env.id, field=str(exc))]
            return self._fail_close(LinkCode.E_BAD_FRAME, f"invalid payload for '{env.t}': {exc}", now_us=now_us)
        return [MessageReceived(t=env.t, frame_id=env.id, payload=payload)]

    def _is_closed(self) -> bool:
        return self.state == "CLOSED"

    def receive_data(self, data: bytes, *, now_us: int) -> list[LinkEvent]:
        if self._is_closed():
            return []
        try:
            bodies = self._decoder.feed(data)
        except WireError as exc:
            return self._fail_close(from_wire_code(exc.code), exc.detail, now_us=now_us)

        events: list[LinkEvent] = []
        for body in bodies:
            if self._is_closed():
                break
            self._last_rx_us = now_us
            try:
                env = decode_envelope(body)
            except WireError as exc:
                events.extend(self._fail_close(from_wire_code(exc.code), exc.detail, now_us=now_us))
                break
            if self.state == "OPEN":
                events.extend(self._handle_open_frame(env, now_us=now_us))
            else:
                events.extend(self._handle_handshake_frame(env, now_us=now_us))
        return events

    def receive_eof(self, *, now_us: int) -> list[LinkEvent]:
        if self.state == "CLOSED":
            return []
        was_open = self.state == "OPEN"
        self.state = "CLOSED"
        code = LinkCode.E_NORMAL if self._peer_bye_seen else (LinkCode.E_PROTOCOL if was_open else LinkCode.E_BAD_FRAME)
        return [ConnectionClosed(code, "peer EOF")]

    def tick(self, *, now_us: int) -> list[LinkEvent]:
        if self.state == "CLOSED":
            return []
        if now_us - self._last_rx_us >= self._hb_timeout_us:
            return self._fail_close(LinkCode.E_HB_TIMEOUT, "heartbeat/handshake timeout", now_us=now_us)
        if self.state == "OPEN" and now_us - self._last_tx_us >= self._hb_interval_us:
            return [HeartbeatDue()]
        return []

    def data_to_send(self, max_bytes: int | None = None) -> bytes:
        chunks: list[bytes] = []
        sent = 0
        while self._hi_queue:
            nxt = self._hi_queue[0]
            if max_bytes is not None and sent > 0 and sent + len(nxt) > max_bytes:
                break
            chunks.append(self._hi_queue.popleft())
            sent += len(nxt)
        while self._lo_queue:
            first_key = next(iter(self._lo_queue))
            nxt = self._lo_queue[first_key]
            if max_bytes is not None and sent > 0 and sent + len(nxt) > max_bytes:
                break
            chunks.append(self._lo_queue.pop(first_key))
            sent += len(nxt)
        return b"".join(chunks)
