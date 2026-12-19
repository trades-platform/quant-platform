"""Live observation views built from in-memory runtime state (doc/02 §9.2 `runtime_info`, doc/06 §2 `/modules`)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from qp_contracts.enums import AccountType, ExecLifecycleState, ObsState, TargetState
from qp_contracts.model.common import ExecDomain as WireDomain
from qp_contracts.model.ctl_views import (
    AccountCapsView,
    AccountStaticView,
    ActorRuntimeView,
    ChildProcRuntimeView,
    CurrentTargetRef,
    LinkBackpressureView,
    ObsStatus,
    PlatformConfigView,
    RuntimeAlertView,
    RuntimeConfigView,
    RuntimeCtlView,
    RuntimeDataView,
    RuntimeGatewayView,
    RuntimeInfoView,
    RuntimeJournalView,
    RuntimeLifecycleView,
    RuntimeLoopView,
    RuntimeReconView,
    RuntimeRefView,
    StrategyProcessView,
    StrategySessionsView,
    StrategySessionView,
)
from qp_exec.app.config import ExecRuntimeConfig
from qp_exec.journal import long_ops, orders
from qp_exec.journal.rows import as_int, as_opt_int, as_str, fetch_all, scalar_int

if TYPE_CHECKING:
    from qp_exec.app.runtime import ExecRuntime

MAX_ACTORS = 64


def _obs(state: ObsState, sampled_us: int | None) -> ObsStatus:
    return ObsStatus(state=state, sampled_us=sampled_us)


def _size(path: Path) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _actor_views(rt: ExecRuntime) -> tuple[ActorRuntimeView, ...]:
    conn = rt.journal.conn
    out: list[ActorRuntimeView] = []
    for acct, host in sorted(rt.c.hosts.items())[:MAX_ACTORS]:
        gate = orders.account_gate(conn, acct)
        unknown = fetch_all(
            conn,
            "SELECT COUNT(*), MIN(unknown_since_us) FROM outbound_orders WHERE account_id = ?"
            " AND dispatch_state = 'UNKNOWN'",
            (acct,),
        )[0]
        active = scalar_int(
            conn,
            "SELECT COUNT(*) FROM outbound_orders WHERE account_id = ? AND is_closed = 0"
            " AND dispatch_state != 'ABORTED_BEFORE_SEND'",
            (acct,),
        )
        out.append(
            ActorRuntimeView(
                account_id=acct,
                gate_open=gate.open and host.gate_open,
                readiness=host.actor.readiness,
                mailbox_depth=host.mailbox_depth,
                active_intents=active,
                unknown_cnt=as_int(unknown[0]),
                unknown_oldest_us=as_opt_int(unknown[1]),
                cancel_p0_p3=(0, 0, 0, 0),
                last_commit_us=host.last_progress_us,
            )
        )
    return tuple(out)


def _children_views(rt: ExecRuntime) -> tuple[ChildProcRuntimeView, ...]:
    out: list[ChildProcRuntimeView] = []
    data = rt.c.data
    if data is not None:
        st = data.status
        out.append(
            ChildProcRuntimeView(
                kind="data",
                name="qp-data",
                pid=st.pid,
                proc_state=st.state,
                run_id=st.run_id,
                started_us=st.started_us,
                last_exit_reason=st.last_exit,
            )
        )
    for snap in rt.c.children.snapshots()[: rt.config.max_strategies + 1]:
        out.append(
            ChildProcRuntimeView(
                kind="strategy",
                name=snap.strategy_id,
                pid=snap.pid,
                proc_state=snap.state,
                run_id=snap.run_id,
                started_us=snap.started_us,
                last_exit_reason=snap.exit_reason,
            )
        )
    return tuple(out)


def runtime_info(rt: ExecRuntime) -> RuntimeInfoView:
    cfg, j, c = rt.config, rt.journal, rt.c
    now = rt.clock()
    lc = rt.lifecycle_state()
    ops = [op for op in long_ops.list_unfinished(j.conn) if op.action == long_ops.SHUTDOWN_ACTION]
    open_left = scalar_int(
        j.conn, "SELECT COUNT(*) FROM outbound_orders WHERE is_closed = 0 AND dispatch_state != 'ABORTED_BEFORE_SEND'"
    )
    loop_state: ObsState = "UNOBSERVED" if rt.loop_sampled_us is None else "OK"
    if rt.loop_sampled_us is not None and now - rt.loop_sampled_us > cfg.alerts.loop_stale_ms * 1000:
        loop_state = "STALE"
    alert_on = cfg.alerts.webhook_url is not None or cfg.alerts.heartbeat_url is not None
    ref = c.ref
    return RuntimeInfoView(
        env=cfg.env,
        execution_group=cfg.execution_group,
        db_id=j.db_id,
        boot_seq=j.boot_seq,
        exec_boot_id=rt.exec_boot_id,
        exec_state=rt.exec_state(),
        exec_domains=(
            WireDomain(broker_id=j.domain.broker_id, gateway_id=j.domain.gateway_id, identity=j.domain.exec_identity),
        ),
        config=RuntimeConfigView(sha256=cfg.config_sha256, loaded_us=rt.started_us),
        lifecycle=RuntimeLifecycleView(
            state=ExecLifecycleState(lc),
            shutdown_attempt=rt.shutdown_attempt(),
            phase=ops[0].phase if ops else None,
            open_orders_left=open_left,
        ),
        loop=RuntimeLoopView(
            obs=_obs(loop_state, rt.loop_sampled_us), lag_ms=rt.loop_lag_ms, lag_max_ms=rt.loop_lag_max_ms
        ),
        journal=RuntimeJournalView(
            obs=_obs("STALE" if j.faulted else "OK", now),
            synchronous="FULL",
            db_bytes=_size(cfg.db_path),
            wal_bytes=_size(cfg.db_path.with_name(cfg.db_path.name + "-wal")),
            write_errors=rt.journal_faults,
        ),
        sessions=(),
        readiness=(),
        caps=tuple(_caps_view(rt, a.account_id) for a in cfg.accounts[:MAX_ACTORS]),
        ref=RuntimeRefView(
            obs=_obs("OK" if ref.healthy else "STALE", now),
            subscribed_cnt=len(ref.subscribed_symbols),
            ref_gen=ref.ref_gen,
        ),
        recon=_recon_view(rt, now),
        alert=RuntimeAlertView(
            obs=_obs("OK" if alert_on else "DISABLED", now),
            queue_depth=c.alerts.queue_depth,
            last_webhook_us=c.alerts.stats.last_webhook_us,
            last_heartbeat_us=c.alerts.stats.last_heartbeat_us,
            degraded_reason=c.alerts.stats.degraded_reason,
        ),
        ctl=RuntimeCtlView(
            obs=_obs("OK", now), conn_count=c.ctl.stats.conn_count, slow_disconnects=c.ctl.stats.slow_disconnects
        ),
        gateway=RuntimeGatewayView(obs=_obs("UNOBSERVED", None)),
        data=_data_view(rt, now),
        actors=_actor_views(rt),
        children=_children_views(rt),
        truncated=len(cfg.accounts) > MAX_ACTORS,
    )


def _recon_view(rt: ExecRuntime, now: int) -> RuntimeReconView:
    if rt.monitor is not None:
        try:
            return rt.monitor.recon_view()
        except Exception:
            return RuntimeReconView(obs=_obs("STALE", now))
    if rt.ports.monitor_factory is not None:
        # Configured but not running (start failed, retrying): stale, never "DISABLED" or "OK".
        return RuntimeReconView(obs=_obs("STALE", now))
    return RuntimeReconView(obs=_obs("DISABLED" if rt.ports.recon_health is None else "OK", now))


def _data_view(rt: ExecRuntime, now: int) -> RuntimeDataView:
    """Child process state from the supervisor; sources and freshness from the latest stdio health frame.

    A frame is attributed to the supervised process only when it carries the feed instance that process announced
    as ready: a restarted qp-data may reuse the port, never the instance.
    """
    data = rt.c.data
    if data is None:
        return RuntimeDataView(obs=_obs("DISABLED", now), proc_state="ABSENT")
    st = data.status
    feed_addr = None if st.feed is None else st.feed.addr
    health = rt.ports.data_health
    rejected, unknown = (0, 0) if health is None else health.decode_counters()
    frame = None if health is None else health.runtime_data()
    instance = None if st.feed is None else st.feed.instance
    if frame is not None and st.state == "LIVE" and instance is not None and frame.feed_instance == instance:
        stale = frame.obs.sampled_us is None or now - frame.obs.sampled_us > rt.config.alerts.loop_stale_ms * 1000
        return RuntimeDataView(
            obs=_obs("STALE" if stale else frame.obs.state, frame.obs.sampled_us),
            proc_state=st.state,
            run_id=st.run_id,
            feed_addr=feed_addr,
            sources=frame.sources,
            config_sha256=frame.config_sha256,
            feed_instance=frame.feed_instance,
            cache=frame.cache,
            maint_ops=frame.maint_ops,
            stdio_rejected_frames=rejected,
            stdio_unknown_frames=unknown,
        )
    state: ObsState = "UNOBSERVED" if st.state == "LIVE" else "STALE"
    return RuntimeDataView(
        obs=_obs(state, now),
        proc_state=st.state,
        run_id=st.run_id,
        feed_addr=feed_addr,
        stdio_rejected_frames=rejected,
        stdio_unknown_frames=unknown,
    )


def _current_targets(rt: ExecRuntime) -> dict[str, list[CurrentTargetRef]]:
    out: dict[str, list[CurrentTargetRef]] = {}
    for r in fetch_all(
        rt.journal.conn,
        "SELECT b.strategy_id, b.book_id, t.generation, t.target_id, t.state, t.state_ver FROM book_versions b"
        " JOIN strategy_targets t ON t.strategy_id = b.strategy_id AND t.book_id = b.book_id"
        " AND t.generation = b.generation AND t.target_id = b.active_target_id ORDER BY b.strategy_id, b.book_id",
    ):
        out.setdefault(as_str(r[0]), []).append(
            CurrentTargetRef(
                book=as_str(r[1]),
                generation=as_int(r[2]),
                target_id=as_int(r[3]),
                state=TargetState(as_str(r[4])),
                state_ver=as_int(r[5]),
            )
        )
    return out


def _caps_view(rt: ExecRuntime, account_id: str) -> AccountCapsView:
    caps = rt.broker.caps(account_id)
    return AccountCapsView(
        account_id=account_id,
        biz=tuple(sorted(caps.biz)),
        price_types=tuple(sorted(caps.price_types)),
        markets=tuple(sorted(caps.markets)),
        instrument_classes=tuple(sorted(caps.instrument_classes)),
        orders_per_min=caps.orders_per_min,
        cancels_per_min=caps.cancels_per_min,
    )


def strategy_sessions(rt: ExecRuntime) -> StrategySessionsView:
    conn = rt.journal.conn
    rows = fetch_all(
        conn,
        "SELECT s.strategy_id, a.active_generation FROM strategies s"
        " LEFT JOIN strategy_active_gen a ON a.strategy_id = s.strategy_id ORDER BY s.strategy_id",
    )
    links = {s.strategy_id: s for s in rt.c.hub.snapshots()}
    targets = _current_targets(rt)
    items: list[StrategySessionView] = []
    for r in rows:
        sid = as_str(r[0])
        child = rt.c.children.snapshot(sid)
        link = links.get(sid)
        stats = None if link is None else link.stats
        items.append(
            StrategySessionView(
                strategy_id=sid,
                active_generation=as_opt_int(r[1]),
                process=StrategyProcessView(
                    pid=None if child is None else child.pid,
                    run_id=None if child is None else child.run_id,
                    proc_state="ABSENT" if child is None else child.state,
                    exit_code=None if child is None else child.returncode,
                ),
                lease_conn_gen=rt.c.hub.lease_lookup(sid),
                last_hb_us=None if stats is None else stats.last_hb_us,
                host_state=None if stats is None else stats.host_state,
                link=None
                if link is None
                else LinkBackpressureView(hi_queue=link.hi_queue, lo_coalesced=link.lo_coalesced),
                api_version=None if stats is None else stats.api_version,
                plan_hash=None if stats is None else stats.plan_hash,
                plan_summary=None if stats is None else stats.plan_summary,
                triggers=None if stats is None else stats.triggers,
                current_targets=tuple(targets.get(sid, ())),
                loop_lag_ms=None if stats is None else stats.loop_lag_ms,
                data_lag_ms=None if stats is None else stats.data_lag_ms,
            )
        )
    return StrategySessionsView(items=tuple(items))


def platform_config(cfg: ExecRuntimeConfig) -> PlatformConfigView:
    return PlatformConfigView(
        config_sha256=cfg.config_sha256,
        accounts=tuple(
            AccountStaticView(
                account_id=a.account_id,
                account_type=AccountType(a.account_type),
                entity_id=a.entity_id,
                enabled_biz=a.enabled_biz,
                capital_cap_e4=a.capital_cap_e4,
            )
            for a in cfg.accounts
        ),
        enabled_algos=cfg.enabled_algos,
        max_legs=cfg.link.limits.max_legs,
        max_strategies=cfg.max_strategies,
    )
