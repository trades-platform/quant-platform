"""qp-ctl/1 wire messages (loopback TCP, zero auth/HMAC/RBAC; doc/02 §9)."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Literal

import msgspec
from msgspec import Meta

from qp_contracts.ctl.actions import CtlTopic, InstanceCtx
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.enums import ExecLifecycleState
from qp_contracts.ids import Hex16, Int64, NonNegI64, PosI64, RequestKey, ShortStr
from qp_contracts.model.base import QpStruct

CTL_PROTO_MINOR: int = 1
# Fixed interpretation of a missing proto_minor on the wire. Never follows CTL_PROTO_MINOR: if CTL_PROTO_MINOR is ever
# raised, senders still write it explicitly and omit_defaults only drops the value 1.
CTL_PROTO_MINOR_ABSENT: int = 1
CtlDirection = Literal["C2S", "S2C"]

# Every capability token this contract version defines (sorted). Each side declares only the subset it really
# implements; the welcome carries the intersection. A missing token always means "not supported".
CTL_CAPABILITIES: tuple[str, ...] = (
    "audit_receipt",
    "bounded_intents",
    "current_targets",
    "data_maint",
    "err_detail",
    "long_scope",
    "pause_cancel_open",
    "resume_preview",
    "scoped_writes",
    "switch_cas",
)
CapList = Annotated[tuple[ShortStr, ...], Meta(max_length=64)]


def negotiate_capabilities(offered: tuple[str, ...], supported: tuple[str, ...]) -> tuple[str, ...]:
    """Set intersection in sorted order; unknown and duplicate tokens are ignored."""
    return tuple(sorted(set(offered) & set(supported) & set(CTL_CAPABILITIES)))


class CtlHello(QpStruct, frozen=True, kw_only=True):
    client: ShortStr
    proto_minor: NonNegI64 = CTL_PROTO_MINOR_ABSENT
    expected_env: ShortStr
    expected_execution_group: ShortStr
    expected_db_id: Hex16 | None = None
    capabilities: CapList = ()


class CtlLimits(QpStruct, frozen=True, kw_only=True):
    max_frame_bytes: PosI64 = 4 * 1024 * 1024
    max_inflight: PosI64 = 16
    req_per_s: PosI64 = 50


class CtlWelcome(QpStruct, frozen=True, kw_only=True):
    env: ShortStr
    execution_group: ShortStr
    db_id: Hex16
    boot_seq: PosI64
    exec_boot_id: Hex16
    proto_minor: NonNegI64 = CTL_PROTO_MINOR_ABSENT
    lifecycle_state: ExecLifecycleState
    limits: CtlLimits
    server_us: Int64
    capabilities: CapList = ()


class CtlReject(QpStruct, frozen=True, kw_only=True):
    code: CtlCode
    reason: ShortStr | None = None


class CtlReq(QpStruct, frozen=True, kw_only=True):
    req_id: PosI64
    action: ShortStr
    scope_key: str = "GLOBAL"
    ctx: InstanceCtx | None = None
    request_key: RequestKey | None = None
    params: msgspec.Raw


class CtlErrDetail(QpStruct, frozen=True, kw_only=True):
    """Typed rejection detail (only with the err_detail capability): fixed short reason code and/or busy operation."""

    reason: ShortStr | None = None
    operation_id: ShortStr | None = None


class CtlResp(QpStruct, frozen=True, kw_only=True):
    req_id: PosI64
    status: Literal["OK", "ERR"]
    code: CtlCode | None = None
    field: str | None = None
    result: msgspec.Raw | msgspec.UnsetType = msgspec.UNSET
    detail: CtlErrDetail | None = None

    def __post_init__(self) -> None:
        if self.status == "OK" and self.detail is not None:
            raise ValueError("CtlResp.detail is only allowed on ERR responses")


class CtlEvent(QpStruct, frozen=True, kw_only=True):
    sub_id: PosI64
    topic: CtlTopic
    boot_seq: PosI64
    topic_ver: PosI64
    ts_us: Int64
    keys: tuple[str, ...] = ()
    full_topic: bool = False


class CtlBye(QpStruct, frozen=True, kw_only=True):
    code: CtlCode
    reason: str | None = None


CTL_MESSAGES: Mapping[tuple[CtlDirection, str], type[QpStruct]] = MappingProxyType(
    {
        ("C2S", "hello"): CtlHello,
        ("C2S", "req"): CtlReq,
        ("C2S", "bye"): CtlBye,
        ("S2C", "welcome"): CtlWelcome,
        ("S2C", "reject"): CtlReject,
        ("S2C", "resp"): CtlResp,
        ("S2C", "event"): CtlEvent,
        ("S2C", "bye"): CtlBye,
    }
)
