"""`/api/meta` and `/api/health` payloads (doc WEB-UI-ARCH-FINAL §5.1).

Every integer in the HTTP payloads is a decimal string; booleans stay
booleans. The full `/api/meta` document is assembled by
`qp_web.runtime.WebRuntime.meta` from the qp-ctl link and the offline status files.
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

EXEC_LINK_STATES: Final[tuple[str, ...]] = (
    "connecting", "live", "unresponsive", "lost", "stopped_clean", "not_running"
)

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
