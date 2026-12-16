"""`/api/meta` and `/api/health` payloads (doc WEB-UI-ARCH-FINAL §5.1).

Every integer in the HTTP payloads is a decimal string; booleans stay
booleans. This phase has no qp-ctl client yet, so the L2 section always reports
``state = "connecting"`` with every observation slot ``null`` and the start
gate closed (``CONNECTING``): the page can never conclude that L2 is stopped or
that starting it is allowed from data that was never observed.
"""

from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Final, TypeAlias

from qp_contracts.ids import HEX16_PATTERN

WEB_VER: Final[str] = "0.1.0"
SSE_CLIENTS_MAX: Final[int] = 4

L2_STATES: Final[tuple[str, ...]] = ("connecting", "live", "unresponsive", "lost", "stopped_clean", "not_running")

_HEX16 = re.compile(HEX16_PATTERN)

JSONValue: TypeAlias = "str | bool | None | dict[str, JSONValue] | list[JSONValue]"
JSON: TypeAlias = dict[str, JSONValue]


def dec(value: int) -> str:
    """Encode a Python int as the canonical decimal string used on every qp-web wire."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected int, got {type(value).__name__}")
    return str(value)


def now_us() -> int:
    return time.time_ns() // 1000


@dataclass(frozen=True, slots=True)
class Expected:
    env: str
    execution_group: str
    db_id: str | None = None

    def __post_init__(self) -> None:
        if not self.env or not self.execution_group:
            raise ValueError("env and execution_group must be non-empty")
        if self.db_id is not None and not _HEX16.fullmatch(self.db_id):
            raise ValueError("db_id must be 32 lowercase hex characters")


@dataclass(frozen=True, slots=True)
class WebIdentity:
    build_id: str
    web_instance: str = field(default_factory=lambda: secrets.token_hex(16))
    started_us: int = field(default_factory=now_us)
    web_ver: str = WEB_VER


def health_payload(ident: WebIdentity) -> JSON:
    return {"ok": True, "web_ver": ident.web_ver, "web_instance": ident.web_instance, "build_id": ident.build_id}


def meta_payload(ident: WebIdentity, expected: Expected, *, server_us: int | None = None) -> JSON:
    return {
        "web": {
            "web_ver": ident.web_ver,
            "build_id": ident.build_id,
            "web_instance": ident.web_instance,
            "started_us": dec(ident.started_us),
            "server_us": dec(now_us() if server_us is None else server_us),
            "sse_clients": dec(0),
            "sse_clients_max": dec(SSE_CLIENTS_MAX),
            "cache_entries": dec(0),
            "l2_reconnects": dec(0),
        },
        "expected": {"env": expected.env, "execution_group": expected.execution_group, "db_id": expected.db_id},
        "l2": {
            "state": "connecting",
            "cache_epoch": dec(0),
            "l2_fresh_us": None,
            "observed_boot_seq": None,
            "start": {"allowed": False, "reason": "CONNECTING"},
            "connected": None,
            "last_known": None,
        },
        "launch": None,
    }
