"""qp_exec.actor — single-writer per-account execution actor (doc/03 §3-§4)."""

from qp_exec.actor.account_actor import (
    AccountActor,
    AccountActorState,
    AccountTargetBatch,
    AccountTargetLeg,
    ActorConfig,
    ActorDeps,
    DeltaKey,
    DispatchResult,
    LeaseLookup,
    PhaseAPlan,
    compute_dedup_net_delta,
    plan_phase_a_leg,
)

__all__ = [
    "AccountActor",
    "AccountActorState",
    "AccountTargetBatch",
    "AccountTargetLeg",
    "ActorConfig",
    "ActorDeps",
    "DeltaKey",
    "DispatchResult",
    "LeaseLookup",
    "PhaseAPlan",
    "compute_dedup_net_delta",
    "plan_phase_a_leg",
]
