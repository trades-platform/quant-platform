"""Plain stdlib value types shared by the journal repositories."""

from __future__ import annotations

import re
from dataclasses import dataclass

_EXEC_IDENTITY_RE = re.compile(r"^qpx-[A-Za-z0-9_.-]{1,48}$")
_DB_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# exec_lifecycle_state values (doc/04 §6)
RUNNING = "RUNNING"
DRAINING = "DRAINING"
STOPPING = "STOPPING"
STOPPED_CLEAN = "STOPPED_CLEAN"


@dataclass(frozen=True, slots=True)
class ExecDomain:
    """`ExecDomain` -> `(broker_id, gateway_id, exec_identity)` (doc/04 §2.1)."""

    broker_id: str
    gateway_id: str
    exec_identity: str

    def __post_init__(self) -> None:
        if not self.broker_id or not self.gateway_id:
            raise ValueError("broker_id and gateway_id must be non-empty")
        if not _EXEC_IDENTITY_RE.match(self.exec_identity):
            raise ValueError(f"exec_identity must look like 'qpx-<execution_group>', got {self.exec_identity!r}")

    def as_tuple(self) -> tuple[str, str, str]:
        return (self.broker_id, self.gateway_id, self.exec_identity)


@dataclass(frozen=True, slots=True)
class JournalIdentity:
    """Configured identity that `exec_meta` must match exactly (B5 otherwise)."""

    domain: ExecDomain
    db_id: str | None = None  # None: accept the persisted db_id (first boot of a freshly initialised DB)

    def __post_init__(self) -> None:
        if self.db_id is not None and not _DB_ID_RE.match(self.db_id):
            raise ValueError("db_id must be 128-bit lowercase hex")


def is_db_id(value: str) -> bool:
    return bool(_DB_ID_RE.match(value))
