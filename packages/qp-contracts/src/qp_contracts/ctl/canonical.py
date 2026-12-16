"""Complete canonical parameter encoding, digest D, and the resume_preview evidence digest for qp-ctl/1 (doc/02 §9)."""

from __future__ import annotations

from typing import Any

import msgspec

from qp_contracts.canonical import sha256_hex
from qp_contracts.model.ctl_views import EvidenceBlob, ResumePreviewView

_SORTED_JSON = msgspec.json.Encoder(order="sorted")


def _expand_for_digest(obj: Any) -> Any:
    """Expand msgspec Struct in complete form while projecting EvidenceBlob to its content_sha256."""
    if isinstance(obj, EvidenceBlob):
        return {
            "captured_us": obj.captured_us,
            "content_sha256": sha256_hex(obj.content.encode("utf-8")),
            "media_type": obj.media_type,
            "source_ref": obj.source_ref,
        }
    if isinstance(obj, msgspec.Struct):
        out: dict[str, Any] = {}
        tag = obj.__struct_config__.tag
        tag_field = obj.__struct_config__.tag_field
        if tag is not None and tag_field is not None:
            out[tag_field] = tag
        for field_name in obj.__struct_fields__:
            out[field_name] = _expand_for_digest(getattr(obj, field_name))
        return out
    if isinstance(obj, (tuple, list)):
        return [_expand_for_digest(item) for item in obj]
    if isinstance(obj, dict):
        return {str(k): _expand_for_digest(v) for k, v in obj.items()}
    return obj


def ctl_params_canonical(action: str, scope_key: str, params: msgspec.Struct) -> bytes:
    """Encode (action, scope_key, params) into complete sorted UTF-8 JSON (no raw evidence content)."""
    envelope = {
        "action": action,
        "params": _expand_for_digest(params),
        "scope_key": scope_key,
    }
    return _SORTED_JSON.encode(envelope)


def ctl_params_digest(action: str, scope_key: str, params: msgspec.Struct) -> tuple[bytes, str]:
    """Return `(canonical_json_bytes, sha256_hex_digest)` for audit_log.request_key deduplication."""
    canon = ctl_params_canonical(action, scope_key, params)
    return canon, sha256_hex(canon)


_PREVIEW_DIGEST_EXCLUDED = ("as_of_us", "evidence_digest")


def resume_preview_digest(view: ResumePreviewView) -> str:
    """SHA-256 of the complete sorted-key JSON of the view without `as_of_us` and `evidence_digest`.

    Covers every ordered leg with its matched (barrier_id, barrier_state_ver), every account/symbol barrier
    (barrier_id, state_ver, state), the other pauses, target keys with state_ver, and both blocker lists.
    """
    expanded = _expand_for_digest(view)
    for key in _PREVIEW_DIGEST_EXCLUDED:
        del expanded[key]
    return sha256_hex(_SORTED_JSON.encode(expanded))


def with_resume_preview_digest(view: ResumePreviewView) -> ResumePreviewView:
    """Return `view` with `evidence_digest` set to `resume_preview_digest(view)` (the field itself is not hashed)."""
    return msgspec.structs.replace(view, evidence_digest=resume_preview_digest(view))
