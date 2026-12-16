"""ExecControlPort protocol — freeze-only port handed to qp_monitor (doc/02 §6.3)."""

from __future__ import annotations

from typing import Protocol

from qp_contracts.enums import FreezeReason
from qp_contracts.model.ctl_views import Evidence, FreezeAck, FreezeScope


class ExecControlPort(Protocol):
    """Close-only control seam: qp_monitor may only freeze, never unfreeze or resume."""

    async def freeze(
        self,
        scope: FreezeScope,
        reason: FreezeReason,
        evidence: Evidence,
    ) -> FreezeAck: ...
