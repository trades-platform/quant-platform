"""Base frozen msgspec Struct and strict validation helper (doc/02 header)."""

from __future__ import annotations

from typing import TypeVar

import msgspec

S = TypeVar("S", bound="QpStruct")


class QpStruct(
    msgspec.Struct,
    frozen=True,
    kw_only=True,
    omit_defaults=True,
    forbid_unknown_fields=False,
):
    """Base for all contract DTOs. Subclasses MUST repeat `kw_only=True` (not inherited by msgspec)."""


def validate(obj: S) -> S:
    """Run an in-memory QpStruct through strict msgspec Meta validation and return the normalized copy."""
    return msgspec.convert(msgspec.to_builtins(obj), type(obj), strict=True)
