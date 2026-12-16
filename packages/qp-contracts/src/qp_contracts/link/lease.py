"""In-memory per-strategy conn_gen lease table (doc/02 §8.1, doc/00 §7)."""

from __future__ import annotations

from qp_contracts.ids import is_valid
from qp_contracts.link.errors import LinkCode


class LeaseTable:
    """Pure in-memory lease table keyed by strategy_id (invalidated automatically on qp-exec restart)."""

    __slots__ = ("_counters", "_holders", "_exec_boot_id")

    def __init__(self, exec_boot_id: str) -> None:
        if not is_valid("hex16", exec_boot_id):
            raise ValueError(f"exec_boot_id must be 32 lowercase hex chars, got {exec_boot_id!r}")
        self._exec_boot_id = exec_boot_id
        self._counters: dict[str, int] = {}
        self._holders: dict[str, str] = {}

    @property
    def exec_boot_id(self) -> str:
        return self._exec_boot_id

    def acquire(self, strategy_id: str) -> str | LinkCode:
        if strategy_id in self._holders:
            return LinkCode.E_LEASE_HELD
        next_n = self._counters.get(strategy_id, 0) + 1
        self._counters[strategy_id] = next_n
        conn_gen = f"{self._exec_boot_id}:{next_n}"
        self._holders[strategy_id] = conn_gen
        return conn_gen

    def release(self, strategy_id: str, conn_gen: str) -> bool:
        if self._holders.get(strategy_id) != conn_gen:
            return False
        del self._holders[strategy_id]
        return True

    def holder(self, strategy_id: str) -> str | None:
        return self._holders.get(strategy_id)

    def is_holder(self, strategy_id: str, conn_gen: str) -> bool:
        return self._holders.get(strategy_id) == conn_gen
