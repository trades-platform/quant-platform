"""qp-ctl/1 server-side error type and journal exception mapping (doc/02 §9.1)."""

from __future__ import annotations

import sqlite3

from qp_contracts.ctl.errors import CtlCode
from qp_exec.journal.errors import (
    BusyError,
    ConflictError,
    InvalidTransitionError,
    JournalError,
    LifecycleRejectedError,
    NotFoundError,
)


class CtlError(Exception):
    """A request-level failure returned to the caller as `resp{status=ERR, code, field}`."""

    def __init__(self, code: CtlCode, field: str | None = None, detail: str = "") -> None:
        super().__init__(f"{code.value}: {detail or field or ''}")
        self.code: CtlCode = code
        self.field: str | None = field
        self.detail: str = detail


_MAPPING: tuple[tuple[tuple[type[BaseException], ...], CtlCode], ...] = (
    ((LifecycleRejectedError,), CtlCode.E_STOPPING),
    ((NotFoundError,), CtlCode.E_NOT_FOUND),
    ((ConflictError, InvalidTransitionError), CtlCode.E_CONFLICT),
    ((JournalError, sqlite3.Error, OSError), CtlCode.E_INTERNAL),
    ((ValueError, TypeError, KeyError), CtlCode.E_INVALID_PARAMS),
)


def map_exception(exc: BaseException) -> CtlError:
    """Translate a journal / validation exception into the closest qp-ctl/1 error code (fail-closed)."""
    if isinstance(exc, CtlError):
        return exc
    if isinstance(exc, BusyError):
        return CtlError(CtlCode.E_BUSY, exc.operation_id, str(exc))
    for types, code in _MAPPING:
        if isinstance(exc, types):
            detail = str(exc) if code is not CtlCode.E_INTERNAL else type(exc).__name__
            return CtlError(code, None, detail)
    return CtlError(CtlCode.E_INTERNAL, None, type(exc).__name__)
