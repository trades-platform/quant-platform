"""Unified strategy interface contract and Params schema helpers (doc/02 §5).

Strategy package internals (`packages/qp-strategies`) are deferred; this module freezes
the sole platform <-> strategy boundary validated via synthetic wheels.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Generic, Protocol, TypeVar

import msgspec

from qp_contracts.canonical import full_canonical_json, sha256_hex
from qp_contracts.ids import StrategyId
from qp_contracts.model.market import Bar, DataStatusEvent, Quote
from qp_contracts.model.target import BookView, StrategyTarget, TargetAck, TargetStatus
from qp_contracts.ports.datafeed import Clock, DataFeed

P = TypeVar("P", bound=msgspec.Struct)
P_co = TypeVar("P_co", bound=msgspec.Struct, covariant=True)
P_contra = TypeVar("P_contra", bound=msgspec.Struct, contravariant=True)

STRATEGY_ENTRY_POINT_GROUP: str = "quant_platform.strategies"
MAX_PARAMS_BYTES: int = 64 * 1024


class Rng(Protocol):
    """Host-seeded deterministic RNG injected into strategies (replaces random / numpy.random)."""

    def random(self) -> int: ...

    def randint(self, low: int, high: int) -> int: ...

    def numpy(self) -> Any: ...


class BoundedKV(Protocol):
    """Host-managed bounded key-value state snapshot (replaces sqlite3/pickle/shelve)."""

    def get(self, key: str) -> bytes | None: ...

    def put(self, key: str, value: bytes) -> None: ...

    def delete(self, key: str) -> None: ...

    def keys(self) -> tuple[str, ...]: ...


class ReadOnlyFiles(Protocol):
    """Declared read-only data directory access for strategies."""

    def resolve(self, rel_path: str) -> Path: ...


class StrategyLogger(Protocol):
    def info(self, msg: str, **fields: Any) -> None: ...

    def warning(self, msg: str, **fields: Any) -> None: ...

    def error(self, msg: str, **fields: Any) -> None: ...


class StrategyContext(Protocol[P_co]):
    """Sole runtime handle through which a Strategy interacts with the platform."""

    @property
    def strategy_id(self) -> StrategyId: ...

    @property
    def params(self) -> P_co: ...

    @property
    def clock(self) -> Clock: ...

    @property
    def rng(self) -> Rng: ...

    @property
    def data(self) -> DataFeed: ...

    @property
    def state(self) -> BoundedKV: ...

    @property
    def files(self) -> ReadOnlyFiles: ...

    @property
    def logger(self) -> StrategyLogger: ...

    def book_view(self) -> BookView: ...

    async def submit(self, target: StrategyTarget) -> TargetAck: ...

    async def withdraw(self, reason: str) -> None: ...


class Strategy(Protocol[P_contra]):
    """Lifecycle callbacks implemented by every strategy entry point."""

    async def on_start(self, ctx: StrategyContext[P_contra]) -> None: ...

    async def on_bar(self, ctx: StrategyContext[P_contra], bar: Bar) -> None: ...

    async def on_quote(self, ctx: StrategyContext[P_contra], quote: Quote) -> None: ...

    async def on_timer(self, ctx: StrategyContext[P_contra], now_us: int) -> None: ...

    async def on_target_status(self, ctx: StrategyContext[P_contra], status: TargetStatus) -> None: ...

    async def on_data_status(self, ctx: StrategyContext[P_contra], ev: DataStatusEvent) -> None: ...

    async def on_stop(self, ctx: StrategyContext[P_contra]) -> None: ...


class StrategyEntryPoint(Protocol, Generic[P]):
    """Object published under the `quant_platform.strategies` entry_point group."""

    Params: type[P]

    def create(self) -> Strategy[P]: ...


def _ensure_params_struct(params_type: object) -> None:
    if not (isinstance(params_type, type) and issubclass(params_type, msgspec.Struct)):
        raise TypeError("Params must be a msgspec.Struct subclass")


def params_json_schema(params_type: type[msgspec.Struct]) -> dict[str, Any]:
    """Generate deterministic JSON Schema for a strategy's msgspec Params Struct."""
    _ensure_params_struct(params_type)
    return msgspec.json.schema(params_type)


def validate_strategy_params(
    params_type: type[P],
    raw: bytes | str | Mapping[str, Any],
) -> tuple[P, str, str]:
    """Strictly decode raw params into `params_type` and return `(instance, canonical_json, sha256)`."""
    _ensure_params_struct(params_type)
    if isinstance(raw, (bytes, str)):
        raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
        if len(raw_bytes) > MAX_PARAMS_BYTES:
            raise ValueError(f"params payload exceeds {MAX_PARAMS_BYTES} bytes")
        obj = msgspec.json.decode(raw_bytes, type=params_type, strict=True)
    else:
        obj = msgspec.convert(dict(raw), type=params_type, strict=True)
    canon_bytes = full_canonical_json(obj)
    if len(canon_bytes) > MAX_PARAMS_BYTES:
        raise ValueError(f"canonical params exceeds {MAX_PARAMS_BYTES} bytes")
    return obj, canon_bytes.decode("utf-8"), sha256_hex(canon_bytes)
