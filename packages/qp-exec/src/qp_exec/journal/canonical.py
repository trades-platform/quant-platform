"""Canonical JSON, SHA-256 helpers and the request digest `D` (doc/02 §9.1)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping


def canonical_json(value: object) -> str:
    """Deterministic JSON: sorted keys, no whitespace, UTF-8 preserved, floats rejected."""
    _reject_floats(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _reject_floats(value: object) -> None:
    if isinstance(value, float):
        raise TypeError("float values are forbidden in canonical journal JSON (use integer _e4/_e8 units)")
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError("canonical JSON object keys must be strings")
            _reject_floats(v)
    elif isinstance(value, list | tuple):
        for item in value:
            _reject_floats(item)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def request_digest(
    action: str,
    scope_key: str,
    target_ref: str,
    params: Mapping[str, object],
    evidence_sha256: str | None,
) -> str:
    """Server-side recomputed canonical digest `D` covering action, scope, target, params and evidence."""
    body = {
        "action": action,
        "scope_key": scope_key,
        "target_ref": target_ref,
        "params": dict(params),
        "evidence_sha256": evidence_sha256,
    }
    return sha256_hex(canonical_json(body))


def derived_id(prefix: str, request_key: str) -> str:
    """Deterministic identifier derived from a (unique) request key."""
    return f"{prefix}-{sha256_hex(request_key)[:24]}"
