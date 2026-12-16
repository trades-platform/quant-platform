"""Client-side exception hierarchy for qp_data.client (stdlib + qp_contracts only)."""

from __future__ import annotations


class DataClientError(RuntimeError):
    """Base error raised by qp_data.client on protocol, routing, or snapshot failures."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class MixedSourceError(DataClientError):
    """Raised when require_single_source=True is violated across a returned batch."""

    def __init__(self, message: str) -> None:
        super().__init__("E_MIXED_SOURCE", message)


class InstanceMismatchError(DataClientError):
    """Raised when a pull request references a stale or mismatched feed_instance."""

    def __init__(self, message: str) -> None:
        super().__init__("E_INSTANCE_MISMATCH", message)


class SnapshotAheadError(DataClientError):
    """Raised when a pull request asks for visible_seq beyond delivered_upto."""

    def __init__(self, message: str) -> None:
        super().__init__("E_SNAPSHOT_AHEAD", message)
