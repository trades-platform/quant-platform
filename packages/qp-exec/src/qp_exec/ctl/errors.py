"""qp-ctl/1 server-side error type and journal exception mapping (doc/02 §9.1)."""

from __future__ import annotations

import sqlite3

from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.messages import CtlErrDetail
from qp_exec.journal.errors import (
    BusyError,
    ConflictError,
    CrossBootReplayError,
    InvalidTransitionError,
    JournalError,
    LifecycleRejectedError,
    NotFoundError,
)


class CtlError(Exception):
    """A request-level failure returned to the caller as `resp{status=ERR, code, field, detail}`.

    `reason` / `operation_id` become `CtlResp.detail` only on connections that negotiated `err_detail`.
    """

    def __init__(
        self,
        code: CtlCode,
        field: str | None = None,
        detail: str = "",
        *,
        reason: str | None = None,
        operation_id: str | None = None,
    ) -> None:
        super().__init__(f"{code.value}: {detail or reason or field or ''}")
        self.code: CtlCode = code
        self.field: str | None = field
        self.detail: str = detail
        self.reason: str | None = reason
        self.operation_id: str | None = operation_id

    def wire_detail(self) -> CtlErrDetail | None:
        if self.reason is None and self.operation_id is None:
            return None
        return CtlErrDetail(
            reason=None if self.reason is None else self.reason[:64],
            operation_id=None if self.operation_id is None else self.operation_id[:64],
        )


def map_exception(exc: BaseException) -> CtlError:  # noqa: PLR0911 - one branch per error-table row
    """Translate a journal / validation exception into the closest qp-ctl/1 error code (fail-closed)."""
    if isinstance(exc, CtlError):
        return exc
    if isinstance(exc, BusyError):
        return CtlError(CtlCode.E_BUSY, exc.operation_id, str(exc), operation_id=exc.operation_id)
    if isinstance(exc, CrossBootReplayError):
        return CtlError(CtlCode.E_STALE_CONTEXT, "request_key", str(exc), reason=exc.reason)
    if isinstance(exc, ConflictError):
        return CtlError(CtlCode.E_CONFLICT, None, str(exc), reason=exc.reason)
    if isinstance(exc, InvalidTransitionError):
        return CtlError(CtlCode.E_CONFLICT, None, str(exc), reason="INVALID_TRANSITION")
    if isinstance(exc, LifecycleRejectedError):
        reason = None if exc.state is None else f"LIFECYCLE_{exc.state}"
        return CtlError(CtlCode.E_STOPPING, None, str(exc), reason=reason)
    if isinstance(exc, NotFoundError):
        return CtlError(CtlCode.E_NOT_FOUND, None, str(exc))
    if isinstance(exc, JournalError | sqlite3.Error | OSError):
        return CtlError(CtlCode.E_INTERNAL, None, type(exc).__name__)
    if isinstance(exc, ValueError | TypeError | KeyError):
        return CtlError(CtlCode.E_INVALID_PARAMS, None, str(exc))
    return CtlError(CtlCode.E_INTERNAL, None, type(exc).__name__)


_TYPED_REJECTIONS = (
    CtlError,
    BusyError,
    ConflictError,
    InvalidTransitionError,
    LifecycleRejectedError,
    NotFoundError,
    # parameter validation inside a write body; post-commit work never raises (TxManager isolates it)
    ValueError,
    TypeError,
    KeyError,
)


def is_typed_rejection(exc: BaseException) -> bool:
    """True iff the write is known not to have committed (raised before COMMIT); anything else is unconfirmed."""
    return isinstance(exc, _TYPED_REJECTIONS)
