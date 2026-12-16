"""Concrete `StrategyContext` pieces handed to strategies (doc/02 §5.4)."""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import random
from pathlib import Path, PurePosixPath
from typing import Any, cast


class SeededRng:
    """Deterministic integer RNG seeded by the host (no floats on the platform boundary)."""

    def __init__(self, seed: int) -> None:
        self._seed = seed
        self._rng = random.Random(seed)  # noqa: S311 -- deterministic strategy RNG, not cryptography

    @classmethod
    def for_instance(cls, strategy_id: str, spec_hash: str, generation: int) -> SeededRng:
        digest = hashlib.sha256(f"{strategy_id}\x00{spec_hash}\x00{generation}".encode()).digest()
        return cls(int.from_bytes(digest[:8], "big"))

    @property
    def seed(self) -> int:
        return self._seed

    def random(self) -> int:
        return self._rng.getrandbits(63)

    def randint(self, low: int, high: int) -> int:
        return self._rng.randint(low, high)

    def numpy(self) -> Any:
        np = importlib.import_module("numpy")
        return np.random.default_rng(self._seed)


class MemoryKV:
    """Bounded key/value state (`ctx.state`) kept in host memory for the life of the instance."""

    def __init__(self, *, max_keys: int = 1024, max_value_bytes: int = 64 * 1024, max_total_bytes: int = 4 << 20):
        self._data: dict[str, bytes] = {}
        self._max_keys = max_keys
        self._max_value = max_value_bytes
        self._max_total = max_total_bytes
        self._total = 0

    def get(self, key: str) -> bytes | None:
        return self._data.get(key)

    def put(self, key: str, value: bytes) -> None:
        if not isinstance(cast(object, key), str) or not key or len(key) > 128:
            raise ValueError("state key must be a non-empty str of at most 128 chars")
        if not isinstance(cast(object, value), bytes):
            raise TypeError("state value must be bytes")
        if len(value) > self._max_value:
            raise ValueError(f"state value exceeds {self._max_value} bytes")
        old = self._data.get(key)
        if old is None and len(self._data) >= self._max_keys:
            raise ValueError(f"state exceeds {self._max_keys} keys")
        total = self._total - (len(old) if old is not None else 0) + len(value)
        if total > self._max_total:
            raise ValueError(f"state exceeds {self._max_total} bytes")
        self._data[key] = value
        self._total = total

    def delete(self, key: str) -> None:
        old = self._data.pop(key, None)
        if old is not None:
            self._total -= len(old)

    def keys(self) -> tuple[str, ...]:
        return tuple(sorted(self._data))


class RootedFiles:
    """Read-only resolution inside one declared data directory (no absolute paths, no escaping)."""

    def __init__(self, root: Path | None) -> None:
        self._root = root.resolve() if root is not None else None

    def resolve(self, rel_path: str) -> Path:
        if self._root is None:
            raise PermissionError("no read-only data directory is configured for this strategy")
        rel = PurePosixPath(rel_path.replace("\\", "/"))
        if rel.is_absolute() or not rel.parts or any(p == ".." for p in rel.parts) or ":" in rel_path:
            raise PermissionError(f"path {rel_path!r} must be relative to the data directory")
        path = (self._root / Path(*rel.parts)).resolve()
        if not path.is_relative_to(self._root):
            raise PermissionError(f"path {rel_path!r} escapes the data directory")
        return path


class HostLogger:
    """`StrategyLogger` over stdlib logging (output goes to the host log, never the protocol channel)."""

    def __init__(self, logger: logging.Logger) -> None:
        self._log = logger

    @staticmethod
    def _fmt(msg: str, fields: dict[str, Any]) -> str:
        if not fields:
            return msg
        return f"{msg} {json.dumps(fields, default=str, sort_keys=True, ensure_ascii=False)}"

    def info(self, msg: str, **fields: Any) -> None:
        self._log.info(self._fmt(msg, fields))

    def warning(self, msg: str, **fields: Any) -> None:
        self._log.warning(self._fmt(msg, fields))

    def error(self, msg: str, **fields: Any) -> None:
        self._log.error(self._fmt(msg, fields))
