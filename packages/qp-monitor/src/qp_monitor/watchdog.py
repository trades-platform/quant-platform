"""Anti-false-green off-host dead-man's switch heartbeat & qpm-inactivity freeze gate (doc/05 §3.2)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from qp_contracts.canonical import full_canonical_json, sha256_hex
from qp_contracts.enums import FreezeReason
from qp_contracts.ids import AccountId
from qp_contracts.model.ctl_views import Evidence, FreezeScope
from qp_contracts.ports.control import ExecControlPort
from qp_contracts.ports.datafeed import Clock
from qp_monitor.alert import AlertEvent, AlertSeverity, BoundedAlertWorker
from qp_monitor.reconciler import ReconHealthSample


@dataclass(frozen=True, slots=True)
class LoopHealthSample:
    sampled_us: int | None
    lag_ms: int | None


@dataclass(frozen=True, slots=True)
class ActorHealthSample:
    account_id: AccountId
    mailbox_depth: int
    last_progress_us: int | None


@dataclass(frozen=True, slots=True)
class WatchdogConfig:
    accounts: tuple[AccountId, ...]
    interval_s: float = 30.0
    max_loop_stale_us: int = 10_000_000
    max_loop_lag_ms: int = 2_000
    max_actor_stall_us: int = 30_000_000
    max_verify_stale_us: int = 60_000_000
    send_degraded_ping: bool = False

    def __post_init__(self) -> None:
        if self.interval_s <= 0:
            raise ValueError("interval_s must be > 0")
        if self.max_loop_stale_us <= 0 or self.max_actor_stall_us <= 0 or self.max_verify_stale_us <= 0:
            raise ValueError("staleness thresholds must be > 0")


@dataclass(frozen=True, slots=True)
class WatchdogDecision:
    healthy: bool
    heartbeat_sent: bool
    qpm_inactive: bool
    reasons: tuple[str, ...]
    frozen_accounts: tuple[AccountId, ...] = ()


class DeadManWatchdog:
    """Evaluates all 3 anti-false-green conditions before emitting an off-host dead-man heartbeat.

    Conditions (doc/05 §3.2):
    1. Main event loop heartbeat fresh and lag within bound.
    2. All Account Actor mailboxes progressing (no stalled non-empty mailbox).
    3. qpm reconciler session LIVE, observe_all intact, and last successful verification fresh.

    When qpm is inactive/stale: stops healthy heartbeats (optional degraded ping), closes every
    affected account's new-order gate via ExecControlPort.freeze(WATCHDOG), and emits a P0 alert.
    """

    def __init__(
        self,
        *,
        config: WatchdogConfig,
        clock: Clock,
        loop_sample_fn: Callable[[], LoopHealthSample],
        actors_sample_fn: Callable[[], tuple[ActorHealthSample, ...]],
        recon_sample_fn: Callable[[], ReconHealthSample],
        control: ExecControlPort,
        alert_worker: BoundedAlertWorker,
    ) -> None:
        self._cfg = config
        self._clock = clock
        self._loop_fn = loop_sample_fn
        self._actors_fn = actors_sample_fn
        self._recon_fn = recon_sample_fn
        self._control = control
        self._alert = alert_worker
        self._qpm_frozen_outage: bool = False
        self._last_degraded_reason: str | None = None

    @property
    def degraded_reason(self) -> str | None:
        return self._last_degraded_reason

    def evaluate(self, *, now_us: int | None = None) -> tuple[bool, bool, tuple[str, ...]]:
        """Return `(healthy, qpm_inactive, reasons)` without side effects."""
        now = self._clock.now_us() if now_us is None else now_us
        reasons: list[str] = []

        # 1) Main event loop freshness & lag
        loop = self._loop_fn()
        if loop.sampled_us is None or (now - loop.sampled_us) > self._cfg.max_loop_stale_us:
            reasons.append("loop_heartbeat_stale")
        if loop.lag_ms is None or loop.lag_ms > self._cfg.max_loop_lag_ms:
            reasons.append("loop_lag_exceeded")

        # 2) All Account Actor mailboxes progressing
        actors = self._actors_fn()
        by_acc = {a.account_id: a for a in actors}
        for acc in self._cfg.accounts:
            sample = by_acc.get(acc)
            if sample is None:
                reasons.append(f"actor_missing:{acc}")
                continue
            if sample.mailbox_depth > 0 and (
                sample.last_progress_us is None or (now - sample.last_progress_us) > self._cfg.max_actor_stall_us
            ):
                reasons.append(f"actor_stalled:{acc}")

        # 3) qpm reconciler liveness, observe_all coverage, and verification freshness
        recon = self._recon_fn()
        qpm_reasons: list[str] = []
        if not recon.session_live:
            qpm_reasons.append("qpm_session_not_live")
        if not recon.observe_all:
            qpm_reasons.append("qpm_coverage_lost")
        if recon.last_verify_us is None or (now - recon.last_verify_us) > self._cfg.max_verify_stale_us:
            qpm_reasons.append("qpm_verify_stale")
        reasons.extend(qpm_reasons)

        return (len(reasons) == 0), (len(qpm_reasons) > 0), tuple(reasons)

    async def tick(self, *, now_us: int | None = None) -> WatchdogDecision:
        """Evaluate health and send heartbeat OR suppress heartbeat + freeze on qpm loss + alert."""
        now = self._clock.now_us() if now_us is None else now_us
        healthy, qpm_inactive, reasons = self.evaluate(now_us=now)
        if healthy:
            self._qpm_frozen_outage = False
            self._last_degraded_reason = None
            sent = self._alert.send_heartbeat(
                {
                    "state": "OK",
                    "ts_us": now,
                    "accounts": list(self._cfg.accounts),
                    "qpm_live": True,
                },
                ts_us=now,
            )
            return WatchdogDecision(
                healthy=True,
                heartbeat_sent=sent,
                qpm_inactive=False,
                reasons=(),
            )

        summary_reason = ",".join(reasons)[:64]
        self._last_degraded_reason = summary_reason
        frozen: list[AccountId] = []

        if qpm_inactive and not self._qpm_frozen_outage:
            self._qpm_frozen_outage = True
            for acc in self._cfg.accounts:
                digest = sha256_hex(
                    full_canonical_json({"account_id": acc, "reasons": list(reasons), "ts_us": now})
                )
                ev = Evidence(
                    kind="QPM_INACTIVE",
                    digest_sha256=digest,
                    summary=f"qpm inactive: {summary_reason}"[:64].strip(),
                )
                await self._control.freeze(FreezeScope(account_id=acc), FreezeReason.WATCHDOG, ev)
                frozen.append(acc)

        self._alert.emit(
            AlertEvent(
                severity=AlertSeverity.P0,
                kind="WATCHDOG_DEGRADED" if not qpm_inactive else "QPM_INACTIVE",
                title="Dead-man watchdog degraded",
                summary=summary_reason,
                ts_us=now,
                fields={"reasons": list(reasons), "frozen_accounts": list(frozen)},
            )
        )

        heartbeat_sent = False
        if self._cfg.send_degraded_ping:
            heartbeat_sent = self._alert.send_heartbeat(
                {
                    "state": "DEGRADED",
                    "ts_us": now,
                    "reasons": list(reasons),
                    "qpm_live": not qpm_inactive,
                },
                ts_us=now,
            )

        return WatchdogDecision(
            healthy=False,
            heartbeat_sent=heartbeat_sent,
            qpm_inactive=qpm_inactive,
            reasons=reasons,
            frozen_accounts=tuple(frozen),
        )
