"""ExecAlgo factory and strict ExecProfile bounds validation (no auto-downgrade; doc/03 §4.2)."""

from __future__ import annotations

from qp_contracts.algo import ExecAlgo
from qp_contracts.model.target import (
    AlgoParams,
    DirectLimitParams,
    ExecProfile,
    LimitWithChaseParams,
    ProfileBounds,
    TwapFixedParams,
)
from qp_contracts.rules import RuleError
from qp_exec.algo.direct_limit import DirectLimitAlgo
from qp_exec.algo.limit_with_chase import LimitWithChaseAlgo
from qp_exec.algo.twap_fixed import TwapFixedAlgo


def create_algo(params: AlgoParams) -> ExecAlgo:
    """Instantiate a fresh stateful ExecAlgo plugin for a parent order."""
    if isinstance(params, DirectLimitParams):
        return DirectLimitAlgo()
    if isinstance(params, TwapFixedParams):
        return TwapFixedAlgo()
    return LimitWithChaseAlgo()


def _check_twap_bounds(params: TwapFixedParams, bounds: ProfileBounds) -> RuleError | None:
    if not (bounds.min_offset_ticks <= params.offset_ticks <= bounds.max_offset_ticks):
        return RuleError(code="E_INVALID_TARGET", field="exec.params.offset_ticks", detail="offset_ticks out of bounds")
    if bounds.min_duration_ms is not None and params.duration_ms < bounds.min_duration_ms:
        return RuleError(code="E_INVALID_TARGET", field="exec.params.duration_ms", detail="duration_ms below min")
    if bounds.max_duration_ms is not None and params.duration_ms > bounds.max_duration_ms:
        return RuleError(code="E_INVALID_TARGET", field="exec.params.duration_ms", detail="duration_ms above max")
    if bounds.max_num_slices is not None and params.num_slices > bounds.max_num_slices:
        return RuleError(code="E_INVALID_TARGET", field="exec.params.num_slices", detail="num_slices exceeds cap")
    if bounds.max_catch_up_cap_bp is not None and params.catch_up_cap_bp > bounds.max_catch_up_cap_bp:
        return RuleError(code="E_INVALID_TARGET", field="exec.params.catch_up_cap_bp", detail="catch_up_cap exceeds")
    return None


def _check_chase_bounds(params: LimitWithChaseParams, bounds: ProfileBounds) -> RuleError | None:
    if not (bounds.min_offset_ticks <= params.init_offset_ticks <= bounds.max_offset_ticks):
        return RuleError(code="E_INVALID_TARGET", field="exec.params.init_offset_ticks", detail="offset out of bounds")
    if bounds.min_reprice_interval_ms is not None and params.reprice_interval_ms < bounds.min_reprice_interval_ms:
        return RuleError(code="E_INVALID_TARGET", field="exec.params.reprice_interval_ms", detail="interval below min")
    if bounds.max_chase_times_cap is not None and params.max_chase_times > bounds.max_chase_times_cap:
        return RuleError(code="E_INVALID_TARGET", field="exec.params.max_chase_times", detail="max_chase_times cap")
    if bounds.max_slippage_bp_cap is not None and params.max_slippage_bp > bounds.max_slippage_bp_cap:
        return RuleError(code="E_INVALID_TARGET", field="exec.params.max_slippage_bp", detail="max_slippage_bp cap")
    return None


def _check_direct_bounds(params: DirectLimitParams, bounds: ProfileBounds) -> RuleError | None:
    if bounds.algo != "DirectLimit":
        return RuleError(code="E_UNSUPPORTED", field="exec.params", detail="algo mismatch")
    if not (bounds.min_offset_ticks <= params.offset_ticks <= bounds.max_offset_ticks):
        return RuleError(code="E_INVALID_TARGET", field="exec.params.offset_ticks", detail="offset out of bounds")
    if (
        bounds.max_slice_qty_cap is not None
        and params.max_slice_qty is not None
        and params.max_slice_qty > bounds.max_slice_qty_cap
    ):
        return RuleError(code="E_INVALID_TARGET", field="exec.params.max_slice_qty", detail="slice cap exceeded")
    return None


def validate_profile_bounds(profile: ExecProfile, allowed: dict[str, ProfileBounds]) -> RuleError | None:
    """Strictly verify ExecProfile against BookConfig.exec_allowed (rejects out-of-bounds, never downgrades)."""
    bounds = allowed.get(profile.name)
    if bounds is None:
        return RuleError(code="E_UNSUPPORTED", field="exec.name", detail=f"profile {profile.name!r} not in allowlist")
    if profile.max_quote_age_ms > bounds.max_quote_age_ms_cap:
        return RuleError(code="E_INVALID_TARGET", field="exec.max_quote_age_ms", detail="exceeds max_quote_age_ms_cap")
    params = profile.params
    if isinstance(params, DirectLimitParams):
        return _check_direct_bounds(params, bounds)
    if isinstance(params, TwapFixedParams):
        return (
            _check_twap_bounds(params, bounds)
            if bounds.algo == "TwapFixed"
            else RuleError(code="E_UNSUPPORTED", field="exec.params", detail="algo mismatch")
        )
    return (
        _check_chase_bounds(params, bounds)
        if bounds.algo == "LimitWithChase"
        else RuleError(code="E_UNSUPPORTED", field="exec.params", detail="algo mismatch")
    )
