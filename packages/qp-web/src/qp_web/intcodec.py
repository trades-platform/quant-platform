"""Integer codec at the HTTP boundary: every integer leaves qp-web as a decimal string and comes back the same way.

Inbound conversion is driven by the target msgspec schema: only positions declared as integers turn canonical
decimal strings into ints; string fields (even all-digit identifiers) stay strings, booleans are never converted and
JSON numbers in integer positions are rejected so the browser can never lose precision silently.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any

import msgspec
from msgspec import inspect as mi

_CANON_INT = re.compile(r"^-?(0|[1-9][0-9]*)$")


class IntCodecError(ValueError):
    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}")
        self.path = path


def ints_to_str(value: Any) -> Any:
    """Recursively turn ints (not bools) into decimal strings in a msgspec.to_builtins() tree."""
    if isinstance(value, bool) or value is None or isinstance(value, str | float):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, dict):
        return {k: ints_to_str(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [ints_to_str(v) for v in value]
    return value


def _full(obj: Any) -> Any:
    """Like msgspec.to_builtins but keeps every field: defaults such as 0, False and () are facts, not absences."""
    if isinstance(obj, msgspec.Struct):
        out: dict[str, Any] = {}
        cfg = obj.__struct_config__
        if cfg.tag is not None and cfg.tag_field is not None:
            out[cfg.tag_field] = cfg.tag
        for name in obj.__struct_fields__:
            out[name] = _full(getattr(obj, name))
        return out
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, list | tuple | set | frozenset):
        return [_full(v) for v in obj]
    if isinstance(obj, dict):
        return {str(_full(k)): _full(v) for k, v in obj.items()}
    if isinstance(obj, msgspec.Raw):
        raise TypeError("raw payloads cannot be sent to the browser")
    return obj


def to_wire(obj: Any) -> Any:
    """msgspec Struct/builtins -> JSON-ready builtins, every field present, integers as decimal strings."""
    return ints_to_str(_full(obj))


_TYPE_CACHE: dict[Any, mi.Type] = {}


def _type_info(tp: Any) -> mi.Type:
    info = _TYPE_CACHE.get(tp)
    if info is None:
        info = mi.type_info(tp)
        _TYPE_CACHE[tp] = info
    return info


def _has_int(t: mi.Type) -> bool:
    if isinstance(t, mi.IntType):
        return True
    if isinstance(t, mi.UnionType):
        return any(isinstance(x, mi.IntType) for x in t.types)
    return False


def _has_str(t: mi.Type) -> bool:
    if isinstance(t, mi.StrType | mi.LiteralType | mi.EnumType):
        return True
    if isinstance(t, mi.UnionType):
        return any(_has_str(x) for x in t.types)
    return False


def _struct_of(t: mi.Type, value: dict[str, Any]) -> mi.StructType | None:
    """The struct schema for a JSON object; tagged unions are resolved by the object's own tag value."""
    if isinstance(t, mi.StructType):
        return t
    if isinstance(t, mi.UnionType):
        structs = [x for x in t.types if isinstance(x, mi.StructType)]
        if len(structs) == 1:
            return structs[0]
        for st in structs:
            if st.tag_field is not None and value.get(st.tag_field) == st.tag:
                return st
    return None


def _items_of(t: mi.Type) -> mi.Type | None:
    if isinstance(t, mi.ListType | mi.VarTupleType | mi.SetType | mi.FrozenSetType):
        return t.item_type
    if isinstance(t, mi.UnionType):
        for x in t.types:
            inner = _items_of(x)
            if inner is not None:
                return inner
    return None


def _convert(value: Any, t: mi.Type, path: str) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int | float):
        if _has_int(t) or isinstance(t, mi.FloatType):
            raise IntCodecError(path, "integers must be sent as decimal strings")
        return value
    if isinstance(value, str):
        if _has_int(t) and not _has_str(t):
            if not _CANON_INT.fullmatch(value) or value == "-0":
                raise IntCodecError(path, "not a canonical decimal integer string")
            return int(value)
        return value
    if isinstance(value, list):
        item = _items_of(t)
        if isinstance(t, mi.TupleType):
            if len(value) != len(t.item_types):
                return value
            return [_convert(v, it, f"{path}[{i}]") for i, (v, it) in enumerate(zip(value, t.item_types, strict=True))]
        if item is None:
            return value
        return [_convert(v, item, f"{path}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, dict):
        st = _struct_of(t, value)
        if st is not None:
            fields = {f.encode_name: f.type for f in st.fields}
            return {k: _convert(v, fields[k], f"{path}.{k}") if k in fields else v for k, v in value.items()}
        if isinstance(t, mi.DictType):
            return {k: _convert(v, t.value_type, f"{path}.{k}") for k, v in value.items()}
        return value
    return value


def from_wire(obj: Any, tp: type[Any]) -> Any:
    """Decimal-string JSON builtins -> strictly validated instance of `tp`."""
    converted = _convert(obj, _type_info(tp), "$")
    return msgspec.convert(converted, tp, strict=True)
