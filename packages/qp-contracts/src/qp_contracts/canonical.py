"""Canonical JSON serialization and deterministic SHA-256 digests (doc/02 §4)."""

from __future__ import annotations

import hashlib
from typing import Any

import msgspec

from qp_contracts.model.base import QpStruct
from qp_contracts.model.target import AlgoParams, ExecProfile, GenerationSpec, StrategyTarget

_JSON_ENC = msgspec.json.Encoder(order="sorted")


def canonical_json(obj: QpStruct) -> bytes:
    """Encode a QpStruct to sorted compact UTF-8 JSON (respecting omit_defaults)."""
    return _JSON_ENC.encode(obj)


def full_to_builtins(obj: Any) -> Any:
    """Recursively expand QpStruct instances including default and None fields (complete form)."""
    if isinstance(obj, msgspec.Struct):
        out: dict[str, Any] = {}
        tag = obj.__struct_config__.tag
        tag_field = obj.__struct_config__.tag_field
        if tag is not None and tag_field is not None:
            out[tag_field] = tag
        for field_name in obj.__struct_fields__:
            out[field_name] = full_to_builtins(getattr(obj, field_name))
        return out
    if isinstance(obj, (tuple, list)):
        return [full_to_builtins(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): full_to_builtins(v) for k, v in obj.items()}
    return obj


def full_canonical_json(obj: Any) -> bytes:
    """Encode any QpStruct or primitive tree in complete sorted UTF-8 JSON (all defaults/nulls emitted)."""
    return _JSON_ENC.encode(full_to_builtins(obj))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def payload_sha256(target: StrategyTarget) -> str:
    """Deterministic SHA-256 of the raw StrategyTarget canonical JSON (doc/02 §4.1)."""
    return sha256_hex(canonical_json(target))


def params_canonical(params: AlgoParams) -> str:
    """Complete canonical JSON string of AlgoParams including tag ('algo') and all default values."""
    return full_canonical_json(params).decode("utf-8")


def profile_id(name: str, params: AlgoParams) -> str:
    """Format '<name>@<sha256(params_canonical)[:16]>'."""
    digest = sha256_hex(params_canonical(params).encode("utf-8"))[:16]
    return f"{name}@{digest}"


def resolve_profile(profile: ExecProfile) -> ExecProfile:
    """Return a copy of ExecProfile with frozen profile_id and params_canonical filled by qp-exec."""
    canon = params_canonical(profile.params)
    pid = f"{profile.name}@{sha256_hex(canon.encode('utf-8'))[:16]}"
    return msgspec.structs.replace(profile, profile_id=pid, params_canonical=canon)


def spec_hash(spec: GenerationSpec) -> str:
    """Deterministic SHA-256 of a GenerationSpec (complete canonical form)."""
    return sha256_hex(full_canonical_json(spec))
