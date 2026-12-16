"""Internal shutdown drain predicate and cold-start gate pure functions (doc/04 §6)."""

from __future__ import annotations

from typing import Literal

from qp_contracts.enums import ExecLifecycleState, PauseKind
from qp_contracts.ids import NonNegI64, PosI64
from qp_contracts.model.base import QpStruct


class ShutdownDrainCheck(QpStruct, frozen=True, kw_only=True):
    """Inputs evaluated atomically at the Actor serial commit point before entering STOPPING."""

    callback_boot_seq: PosI64
    callback_attempt: PosI64
    current_boot_seq: PosI64
    current_attempt: NonNegI64
    lifecycle_state: ExecLifecycleState
    session_unchanged: bool
    mailbox_empty: bool
    open_orders_cnt: NonNegI64
    unknown_orders_cnt: NonNegI64
    unsettled_fills_cnt: NonNegI64
    pending_cancels_cnt: NonNegI64
    open_anomalies_cnt: NonNegI64


class ShutdownCommitDecision(QpStruct, frozen=True, kw_only=True):
    outcome: Literal["COMMIT_STOPPING", "IGNORE_STALE_ROUND", "KEEP_DRAINING"]
    reason: str


def decide_drain_commit(chk: ShutdownDrainCheck) -> ShutdownCommitDecision:
    """Decide whether a double-scan completion callback may commit STOPPING (doc/04 §6)."""
    if chk.callback_boot_seq != chk.current_boot_seq or chk.callback_attempt != chk.current_attempt:
        return ShutdownCommitDecision(outcome="IGNORE_STALE_ROUND", reason="stale_boot_or_attempt")
    if chk.lifecycle_state is not ExecLifecycleState.DRAINING:
        return ShutdownCommitDecision(outcome="IGNORE_STALE_ROUND", reason="not_draining")
    if not chk.session_unchanged or not chk.mailbox_empty:
        return ShutdownCommitDecision(outcome="KEEP_DRAINING", reason="session_or_mailbox_dirty")
    outstanding = (
        chk.open_orders_cnt
        + chk.unknown_orders_cnt
        + chk.unsettled_fills_cnt
        + chk.pending_cancels_cnt
        + chk.open_anomalies_cnt
    )
    if outstanding > 0:
        return ShutdownCommitDecision(outcome="KEEP_DRAINING", reason="accounts_not_converged")
    return ShutdownCommitDecision(outcome="COMMIT_STOPPING", reason="drained")


class ColdStartPlan(QpStruct, frozen=True, kw_only=True):
    case: Literal["CLEAN", "INTERRUPTED", "UNCLEAN"]
    insert_global_pause: PauseKind | None
    manual_hold_all_accounts: bool
    last_run_prev_exit: Literal["CLEAN", "UNCLEAN"]


def plan_cold_start(
    prev_state: str | None,
    prev_clean: str | None,
    active_global_kinds: frozenset[PauseKind],
) -> ColdStartPlan:
    """Compute cold-start startup transaction actions matching doc/04 §6.1 verbatim."""
    if prev_state == ExecLifecycleState.STOPPED_CLEAN.value and prev_clean == "1":
        return ColdStartPlan(
            case="CLEAN",
            insert_global_pause=None,
            manual_hold_all_accounts=False,
            last_run_prev_exit="CLEAN",
        )
    if prev_state == ExecLifecycleState.STOPPING.value and prev_clean == "0":
        need_pause = None if PauseKind.SHUTDOWN in active_global_kinds else PauseKind.SHUTDOWN
        return ColdStartPlan(
            case="INTERRUPTED",
            insert_global_pause=need_pause,
            manual_hold_all_accounts=True,
            last_run_prev_exit="UNCLEAN",
        )
    need_emergency = None if PauseKind.EMERGENCY in active_global_kinds else PauseKind.EMERGENCY
    return ColdStartPlan(
        case="UNCLEAN",
        insert_global_pause=need_emergency,
        manual_hold_all_accounts=True,
        last_run_prev_exit="UNCLEAN",
    )
