"""Common execution-domain, session, stream-coordinate, and observation-evidence DTOs (doc/02 §6.1)."""

from __future__ import annotations

from typing import Generic, Literal, TypeVar

from qp_contracts.ids import AccountId, BrokerId, Int64, NonNegI64, SessionGen, ShortStr
from qp_contracts.model.base import QpStruct

T = TypeVar("T")


class ExecDomain(QpStruct, frozen=True, kw_only=True):
    broker_id: BrokerId
    gateway_id: ShortStr
    identity: ShortStr


class SessionToken(QpStruct, frozen=True, kw_only=True):
    domain: ExecDomain
    session_gen: SessionGen
    conn_instance: ShortStr
    authenticated_only: bool = False


class StreamCoord(QpStruct, frozen=True, kw_only=True):
    domain: ExecDomain
    session_gen: SessionGen
    account_id: AccountId
    epoch: str | None
    segment: NonNegI64
    seq: NonNegI64
    pseq: NonNegI64 | None = None


class Observed(QpStruct, Generic[T], frozen=True, kw_only=True):
    value: T | None
    obs_us: Int64 | None
    fetched_us: Int64
    freshness: Literal["FRESH", "CACHED", "UNKNOWN"]
    complete: bool
