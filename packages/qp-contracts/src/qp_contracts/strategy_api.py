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
from qp_contracts.ids import BookId, Sha256Hex, ShortStr, StrategyId, Symbol
from qp_contracts.model.base import QpStruct
from qp_contracts.model.market import DataStatusEvent
from qp_contracts.model.target import BookView, StrategyTarget, TargetAck, TargetStatus
from qp_contracts.model.trigger import (
    BarCloseEvent,
    ScheduleEvent,
    SlotStatus,
    TriggerPlan,
    TriggerPlanLimits,
    TriggerPlanSummary,
)
from qp_contracts.ports.datafeed import Clock, DataFeed, SessionCalendar
from qp_contracts.rules import (
    CN_A_SESSION_TEMPLATE_VER,
    RuleError,
    normalize_trigger_plan,
    trigger_plan_summary,
    trigger_plan_warnings,
)

P = TypeVar("P", bound=msgspec.Struct)
P_co = TypeVar("P_co", bound=msgspec.Struct, covariant=True)
P_contra = TypeVar("P_contra", bound=msgspec.Struct, contravariant=True)

STRATEGY_API_VERSION: int = 1
STRATEGY_ENTRY_POINT_GROUP: str = "quant_platform.strategies"
MAX_PARAMS_BYTES: int = 64 * 1024


class IncompleteWindowError(Exception):
    """Raised by ctx.submit when a FULL target omits missing/incomplete symbols during on_bar_close."""

    def __init__(self, missing_symbols: tuple[str, ...]) -> None:
        super().__init__(f"FULL target missing explicit legs for incomplete-window symbols: {missing_symbols}")
        self.missing_symbols: tuple[str, ...] = missing_symbols


class TriggerCapabilityError(ValueError):
    """Raised when a strategy's trigger plan, capabilities, or API version fail validation."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        missing: str | None = None,
        errors: tuple[RuleError, ...] = (),
    ) -> None:
        super().__init__(message)
        self.code: str = code
        self.missing: str | None = missing
        self.errors: tuple[RuleError, ...] = errors


class TriggerState(Protocol):
    """Read-only trigger plan and slot status handle exposed on StrategyContext."""

    @property
    def plan(self) -> TriggerPlan: ...

    def slot(self, schedule_id: str) -> SlotStatus: ...

    def last_released_end_us(self, window_id: str) -> int | None: ...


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
    def book(self) -> BookId: ...

    @property
    def generation(self) -> int: ...

    @property
    def params(self) -> P_co: ...

    @property
    def clock(self) -> Clock: ...

    @property
    def calendar(self) -> SessionCalendar: ...

    @property
    def triggers(self) -> TriggerState: ...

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

    def next_target_id(self) -> int:
        """Next unused target_id: one above the highest the book reported at link-up or this instance submitted."""
        ...

    async def submit(self, target: StrategyTarget) -> TargetAck: ...

    async def withdraw(self, reason: str) -> None: ...


class Strategy(Protocol[P_contra]):
    """Core lifecycle and status callbacks implemented by every strategy."""

    async def on_start(self, ctx: StrategyContext[P_contra]) -> None: ...

    async def on_target_status(self, ctx: StrategyContext[P_contra], status: TargetStatus) -> None: ...

    async def on_data_status(self, ctx: StrategyContext[P_contra], ev: DataStatusEvent) -> None: ...

    async def on_stop(self, ctx: StrategyContext[P_contra]) -> None: ...


class ScheduleAware(Protocol[P_contra]):
    """Optional capability required when trigger_plan declares one or more ScheduleSpec entries."""

    async def on_schedule(self, ctx: StrategyContext[P_contra], ev: ScheduleEvent) -> None: ...


class BarCloseAware(Protocol[P_contra]):
    """Optional capability required when trigger_plan declares one or more WindowSpec entries."""

    async def on_bar_close(self, ctx: StrategyContext[P_contra], ev: BarCloseEvent) -> None: ...


class StrategyBase(Generic[P]):
    """Optional convenience base providing no-op core lifecycle and status callbacks."""

    async def on_start(self, ctx: StrategyContext[P]) -> None:
        return None

    async def on_target_status(self, ctx: StrategyContext[P], status: TargetStatus) -> None:
        return None

    async def on_data_status(self, ctx: StrategyContext[P], ev: DataStatusEvent) -> None:
        return None

    async def on_stop(self, ctx: StrategyContext[P]) -> None:
        return None


class StrategyEntryPoint(Protocol, Generic[P]):
    """Object published under the `quant_platform.strategies` entry_point group."""

    Params: type[P]

    def create(self) -> Strategy[P]: ...


class PlannedEntryPoint(Protocol, Generic[P]):
    """Optional entry-point capability declaring triggers as a pure function of Params."""

    Params: type[P]

    def create(self) -> Strategy[P]: ...

    def trigger_plan(self, params: P) -> TriggerPlan: ...


class ResolvedTriggerPlan(QpStruct, frozen=True, kw_only=True):
    """Normalized trigger plan, canonical hash, summary, capabilities, and warnings."""

    plan: TriggerPlan
    plan_hash: Sha256Hex
    summary: TriggerPlanSummary
    session_template_ver: ShortStr = CN_A_SESSION_TEMPLATE_VER
    capabilities: tuple[ShortStr, ...] = ()
    warnings: tuple[str, ...] = ()


def check_strategy_capabilities(
    entry_point: object,
    strategy: object,
    plan: TriggerPlan,
    *,
    host_api_version: int = STRATEGY_API_VERSION,
) -> list[RuleError]:
    """Verify API version and optional callback capabilities required by `plan` (doc/02 §5)."""
    errors: list[RuleError] = []
    req_ver = getattr(entry_point, "required_api_version", None)
    if req_ver is not None:
        if isinstance(req_ver, bool) or not isinstance(req_ver, int) or req_ver < 1:
            errors.append(
                RuleError(code="E_API_VERSION", field="required_api_version", detail=f"invalid version {req_ver!r}")
            )
        elif req_ver > host_api_version:
            errors.append(
                RuleError(
                    code="E_API_VERSION",
                    field="required_api_version",
                    detail=f"strategy requires api_version={req_ver} > host {host_api_version}",
                )
            )
    if plan.schedules and not callable(getattr(strategy, "on_schedule", None)):
        errors.append(
            RuleError(
                code="E_TRIGGER_CAPABILITY",
                field="on_schedule",
                detail="trigger plan declares schedules but strategy lacks on_schedule",
            )
        )
    if plan.windows and not callable(getattr(strategy, "on_bar_close", None)):
        errors.append(
            RuleError(
                code="E_TRIGGER_CAPABILITY",
                field="on_bar_close",
                detail="trigger plan declares windows but strategy lacks on_bar_close",
            )
        )
    return errors


def resolve_trigger_plan(
    entry_point: StrategyEntryPoint[P],
    params: P,
    *,
    limits: TriggerPlanLimits | None = None,
    host_api_version: int = STRATEGY_API_VERSION,
) -> ResolvedTriggerPlan:
    """Invoke optional `trigger_plan(params)`, normalize, and verify strategy capabilities."""
    plan_fn = getattr(entry_point, "trigger_plan", None)
    if plan_fn is None:
        raw_plan = TriggerPlan()
    elif callable(plan_fn):
        try:
            raw_plan = plan_fn(params)
        except Exception as exc:
            raise TriggerCapabilityError(
                "E_INVALID_TRIGGER_PLAN",
                f"trigger_plan raised {type(exc).__name__}: {exc}",
            ) from exc
        if not isinstance(raw_plan, TriggerPlan):
            raise TriggerCapabilityError(
                "E_INVALID_TRIGGER_PLAN",
                f"trigger_plan must return TriggerPlan, got {type(raw_plan).__name__}",
            )
    else:
        raise TriggerCapabilityError("E_INVALID_TRIGGER_PLAN", "entry_point.trigger_plan is not callable")

    norm_plan, plan_errors = normalize_trigger_plan(raw_plan, limits)
    if plan_errors:
        raise TriggerCapabilityError(
            "E_INVALID_TRIGGER_PLAN",
            "; ".join(f"{e.field}: {e.detail}" for e in plan_errors),
            errors=tuple(plan_errors),
        )

    strategy = entry_point.create()
    cap_errors = check_strategy_capabilities(entry_point, strategy, norm_plan, host_api_version=host_api_version)
    if cap_errors:
        first = cap_errors[0]
        missing = first.field if first.code == "E_TRIGGER_CAPABILITY" else None
        raise TriggerCapabilityError(first.code, first.detail or first.code, missing=missing, errors=tuple(cap_errors))

    caps: list[str] = []
    if callable(getattr(strategy, "on_schedule", None)):
        caps.append("on_schedule")
    if callable(getattr(strategy, "on_bar_close", None)):
        caps.append("on_bar_close")

    plan_hash = sha256_hex(full_canonical_json(norm_plan))
    return ResolvedTriggerPlan(
        plan=norm_plan,
        plan_hash=plan_hash,
        summary=trigger_plan_summary(norm_plan),
        session_template_ver=CN_A_SESSION_TEMPLATE_VER,
        capabilities=tuple(caps),
        warnings=tuple(trigger_plan_warnings(norm_plan)),
    )


def check_incomplete_window_target(ev: BarCloseEvent, target: StrategyTarget) -> tuple[Symbol, ...]:
    """Return missing/incomplete symbols omitted from a FULL target submitted inside `on_bar_close`.

    Independent of local `book_view` to prevent implicit liquidation under position-view lag.
    """
    if ev.complete or target.mode != "FULL":
        return ()
    incomplete_syms = {m.symbol for s in ev.slices for m in s.missing} | {
        b.symbol for s in ev.slices for b in s.bars if not b.complete
    }
    covered = {leg.symbol for leg in target.legs}
    return tuple(sorted(incomplete_syms - covered))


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
