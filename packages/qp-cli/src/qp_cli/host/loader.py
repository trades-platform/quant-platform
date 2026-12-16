"""Strategy entry-point discovery from installed distribution metadata (`quant_platform.strategies` group)."""

from __future__ import annotations

import importlib.metadata
from typing import Any

import msgspec

from qp_contracts.strategy_api import STRATEGY_ENTRY_POINT_GROUP


class EntryPointError(LookupError):
    pass


def find_entry_point(entry_point: str) -> importlib.metadata.EntryPoint:
    """Match by entry-point name first, then by `module:attr` value; exactly one registered match is required."""
    eps = list(importlib.metadata.entry_points(group=STRATEGY_ENTRY_POINT_GROUP))
    matches = [ep for ep in eps if ep.name == entry_point] or [ep for ep in eps if ep.value == entry_point]
    unique = {(ep.name, ep.value) for ep in matches}
    if not unique:
        raise EntryPointError(f"entry point {entry_point!r} is not registered in {STRATEGY_ENTRY_POINT_GROUP}")
    if len(unique) > 1:
        raise EntryPointError(f"entry point {entry_point!r} is ambiguous ({len(unique)} registrations)")
    return matches[0]


def check_entry_object(obj: Any, entry_point: str) -> Any:
    params = getattr(obj, "Params", None)
    if not (isinstance(params, type) and issubclass(params, msgspec.Struct)):
        raise EntryPointError(f"entry point {entry_point!r} must expose a msgspec.Struct `Params` type")
    if not callable(getattr(obj, "create", None)):
        raise EntryPointError(f"entry point {entry_point!r} must expose `create()`")
    return obj


def load_entry_point(entry_point: str) -> Any:
    return check_entry_object(find_entry_point(entry_point).load(), entry_point)
