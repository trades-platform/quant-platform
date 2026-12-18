// Hand-mirrored wire types for qp-web HTTP/SSE payloads (mirrors qp_web/views.py,
// qp_contracts/model/ctl_views.py, qp_contracts/ctl/actions.py, qp_web/meta.py).
// Contract: ZERO `number` fields — every integer on the wire is a branded decimal string.

import type { DecStr, E4Str, E8Str, UsStr, VerStr } from '@/lib/num';

// ---------------------------------------------------------------- enums & unions

export type ExecLinkState =
  | 'connecting'
  | 'live'
  | 'unresponsive'
  | 'lost'
  | 'stopped_clean'
  | 'not_running';

export type ExecLifecycleState = 'RUNNING' | 'DRAINING' | 'STOPPING' | 'STOPPED_CLEAN';
export type ExecState = 'BOOTING' | 'RECOVERING' | 'READY' | 'DEGRADED' | 'STOPPING';
export type AccountType = 'STOCK' | 'CREDIT';
export type Readiness = 'OFFLINE' | 'RECONCILING' | 'READY' | 'DEGRADED';
export type PauseKind = 'MANUAL' | 'SHUTDOWN' | 'EMERGENCY';
export type FreezeReason = 'OPERATOR' | 'RECON_ANOMALY' | 'UNEXPECTED_EXT_ORDER' | 'RISK_BREACH';
export type ObsState = 'OK' | 'STALE' | 'DISABLED' | 'UNOBSERVED';
export type ProcState = 'LIVE' | 'ABSENT' | 'EXITED' | 'STARTING';
export type HostState = 'BOOTING' | 'READY' | 'DRAINING' | 'STOPPING';
export type DesiredState = 'RUNNING' | 'STOPPED';
export type GenerationState = 'REGISTERED' | 'ACTIVE' | 'RETIRED';
export type LongOpState = 'PENDING' | 'RUNNING' | 'SUCCEEDED' | 'FAILED' | 'CANCELLED';
export type Side = 'BUY' | 'SELL' | 'NONE';
export type OrderBiz =
  | 'BUY'
  | 'SELL'
  | 'COLLATERAL_BUY'
  | 'COLLATERAL_SELL'
  | 'MARGIN_BUY'
  | 'SHORT_SELL'
  | 'SELL_TO_REPAY'
  | 'BUY_TO_RETURN'
  | 'RETURN_STOCK'
  | 'DIRECT_REPAY';
export type TargetState =
  | 'ACCEPTED'
  | 'WORKING'
  | 'REJECTED'
  | 'DONE'
  | 'EXPIRED'
  | 'SUPERSEDED'
  | 'WITHDRAWN'
  | 'ABORTED';
export type BlockedReason =
  | 'ACCOUNT_GATE_CLOSED'
  | 'T1_UNSELLABLE'
  | 'LIMIT_UP_DOWN'
  | 'QUOTE_STALE'
  | 'REF_UNAVAILABLE'
  | 'SUSPENDED'
  | 'UNSUPPORTED'
  | 'QUOTA'
  | 'INTERLOCK';
export type DispatchState =
  | 'PREPARED'
  | 'DISPATCHING'
  | 'UNKNOWN'
  | 'ACKED'
  | 'TERMINAL'
  | 'ABORTED_BEFORE_SEND';
export type OrderState =
  | 'SUBMITTING'
  | 'SUBMITTED'
  | 'ACCEPTED'
  | 'PARTIALLY_FILLED'
  | 'CANCEL_PENDING'
  | 'UNKNOWN'
  | 'FILLED'
  | 'CANCELLED'
  | 'REJECTED'
  | 'EXPIRED';
export type CancelState = 'NONE' | 'DEFERRED' | 'SENT' | 'ACCEPTED' | 'FAILED' | 'DONE';
export type ScopeType = 'GLOBAL' | 'ACCOUNT' | 'STRATEGY' | 'BOOK';

// ---------------------------------------------------------------- SSE events

export interface HelloEvent {
  readonly client_id: string;
  readonly web_instance: string;
  readonly web_ver?: string;
  readonly build_id: string;
  readonly cache_epoch: VerStr;
  readonly boot_seq: VerStr | null;
  readonly exec_fresh_us?: UsStr | null;
  readonly web_now_us?: UsStr | null;
}

export interface UpdEvent {
  readonly key: string;
  readonly ver: VerStr;
  readonly cache_epoch: VerStr;
}

export interface StaleEvent {
  readonly all?: boolean;
  readonly keys?: readonly string[];
}

export interface FreshEvent {
  readonly web_now_us: UsStr;
  readonly exec_fresh_us: UsStr | null;
}

export interface PingEvent {
  readonly web_now_us: UsStr;
  readonly exec_fresh_us: UsStr | null;
}

export interface LinkEvent {
  readonly state: ExecLinkState;
  readonly cache_epoch: VerStr;
  readonly boot_seq: VerStr | null;
  readonly exec_fresh_us: UsStr | null;
  readonly web_now_us?: UsStr | null;
}

export interface JobEvent {
  readonly job_id: string;
  readonly state: string;
  readonly phase?: string | null;
  readonly updated_us?: UsStr | null;
}

export interface CapacityEvent {
  readonly max_clients: DecStr;
  readonly retry_after_s?: DecStr;
}

export interface SseEventMap {
  readonly hello: HelloEvent;
  readonly upd: UpdEvent;
  readonly stale: StaleEvent;
  readonly fresh: FreshEvent;
  readonly ping: PingEvent;
  readonly link: LinkEvent;
  readonly job: JobEvent;
  readonly capacity: CapacityEvent;
}

export type SseEventName = keyof SseEventMap;

// ---------------------------------------------------------------- /api/meta & envelopes

export interface MetaConnected {
  readonly env: string;
  readonly execution_group: string;
  readonly db_id: string;
  readonly boot_seq: VerStr;
  readonly exec_boot_id?: string;
  readonly lifecycle_state?: string;
  readonly capabilities: readonly string[];
}

export interface MetaLastKnown {
  readonly boot_seq: VerStr | null;
  readonly lifecycle_state?: string | null;
  readonly sampled_us: UsStr | null;
  readonly process_alive?: boolean | null;
}

export interface MetaLaunch {
  readonly launch_key_tail: string;
  readonly in_flight: boolean;
  readonly exit_code_known: boolean;
  readonly exit_code: DecStr | null;
  readonly newer_than_status: boolean;
  readonly started_us?: UsStr | null;
}

export interface MetaDoc {
  readonly web: {
    readonly web_ver?: string;
    readonly web_instance: string;
    readonly build_id: string;
    readonly started_us: UsStr;
    readonly server_us: UsStr;
    readonly sse_clients: DecStr;
    readonly sse_clients_max: DecStr;
    readonly cache_entries: DecStr;
    readonly exec_reconnects: DecStr;
    readonly gateway_url?: string | null;
    /** qp-web was started with `--account-command` (the /accounts onboarding section is usable). */
    readonly account_onboarding?: boolean;
    /** qp-web was started with `--config-command` ([web].config_management != "off"): full config overview. */
    readonly config_overview?: boolean;
  };
  readonly expected: {
    readonly env: string;
    readonly execution_group: string;
    readonly db_id: string | null;
  };
  readonly exec: {
    readonly state: ExecLinkState;
    readonly cache_epoch: VerStr;
    readonly exec_fresh_us: UsStr | null;
    readonly observed_boot_seq: VerStr | null;
    readonly start: { readonly allowed: boolean; readonly reason: string | null };
    readonly connected: MetaConnected | null;
    readonly last_known: MetaLastKnown | null;
  };
  readonly launch: MetaLaunch | null;
}

export interface ViewMeta {
  readonly key: string;
  readonly web_instance: string;
  readonly cache_epoch: VerStr;
  readonly boot_seq: VerStr | null;
  readonly ver: VerStr;
  readonly as_of_us: UsStr | null;
  readonly as_of_src?: string;
  readonly age_ms: DecStr | null;
  readonly stale: boolean;
  readonly stale_reason: string | null;
}

export interface ViewEnvelope<T = unknown> {
  readonly meta: ViewMeta;
  readonly data: T;
}

export interface WriteContext {
  readonly env: string;
  readonly execution_group: string;
  readonly db_id: string;
  readonly boot_seq: VerStr;
}

export interface WriteBody<P = Readonly<Record<string, unknown>>> {
  readonly ctx: WriteContext;
  readonly request_key: string;
  readonly scope_key: string;
  readonly params: P;
}

export type ApiEnvelope =
  | { readonly origin: 'exec'; readonly status: 'OK'; readonly result: unknown }
  | {
      readonly origin: 'exec';
      readonly status: 'ERR';
      readonly code: string;
      readonly field?: string | null;
      readonly detail?: unknown;
    }
  | {
      readonly origin: 'web' | 'tool';
      readonly forwarded?: boolean;
      readonly code: string;
      readonly field?: string | null;
      readonly reason?: string | null;
      readonly capability?: string | null;
      readonly advice?: string | null;
      readonly detail?: unknown;
      readonly [k: string]: unknown;
    };

// ---------------------------------------------------------------- shared view sub-DTOs

export interface ObsStatus {
  readonly state: ObsState;
  readonly sampled_us: UsStr | null;
}

export interface ExecDomain {
  readonly broker_id: string;
  readonly gateway_id: string;
  readonly identity: string;
}

export interface SessionFact {
  readonly domain: ExecDomain;
  readonly session_gen: VerStr;
  readonly state: string;
}

export interface ReadinessFact {
  readonly domain: ExecDomain;
  readonly account_id: string;
  readonly readiness: Readiness;
  readonly state_ver: VerStr;
}

export interface AccountCapsView {
  readonly account_id: string;
  readonly biz: readonly OrderBiz[];
  readonly price_types: readonly string[];
  readonly markets: readonly ('SH' | 'SZ')[];
  readonly instrument_classes: readonly string[];
  readonly orders_per_min: DecStr;
  readonly cancels_per_min: DecStr;
}

// ---------------------------------------------------------------- 21 view DTOs

export interface RuntimeInfoData {
  readonly env: string;
  readonly execution_group: string;
  readonly db_id: string;
  readonly boot_seq: VerStr;
  readonly exec_boot_id?: string;
  readonly exec_state: ExecState | string;
  readonly exec_domains?: readonly ExecDomain[];
  readonly config?: { readonly sha256: string; readonly loaded_us: UsStr };
  readonly truncated: boolean;
  readonly lifecycle: {
    readonly state: ExecLifecycleState;
    readonly shutdown_attempt: DecStr | null;
    readonly phase: string | null;
    readonly open_orders_left: DecStr | null;
  };
  readonly loop: {
    readonly obs: ObsStatus;
    readonly lag_ms: DecStr | null;
    readonly lag_p99_ms: DecStr | null;
    readonly lag_max_ms?: DecStr | null;
  };
  readonly journal: {
    readonly obs: ObsStatus;
    readonly synchronous: string | null;
    readonly db_bytes?: DecStr | null;
    readonly wal_bytes: DecStr | null;
    readonly last_checkpoint_us?: UsStr | null;
    readonly commits_60s: DecStr;
    readonly commit_p50_us?: DecStr | null;
    readonly commit_p99_us?: DecStr | null;
    readonly commit_max_us?: DecStr | null;
    readonly write_errors: DecStr;
    readonly inbox_backlog?: DecStr;
  };
  readonly sessions: readonly SessionFact[];
  readonly readiness?: readonly ReadinessFact[];
  readonly caps?: readonly AccountCapsView[];
  readonly ref?: {
    readonly obs: ObsStatus;
    readonly subscribed_cnt: DecStr;
    readonly subscribe_cap: DecStr;
    readonly ref_gen: VerStr;
    readonly stale_cnt: DecStr;
    readonly oldest_age_ms?: DecStr | null;
  };
  readonly recon?: {
    readonly obs: ObsStatus;
    readonly last_verify_us: UsStr | null;
    readonly open_anomalies: DecStr;
  };
  readonly alert?: {
    readonly obs: ObsStatus;
    readonly queue_depth: DecStr;
    readonly last_webhook_us?: UsStr | null;
    readonly last_heartbeat_us: UsStr | null;
    readonly degraded_reason?: string | null;
  };
  readonly ctl?: {
    readonly obs: ObsStatus;
    readonly conn_count: DecStr;
    readonly reads_60s: DecStr;
    readonly read_p99_us: DecStr | null;
    readonly slow_disconnects?: DecStr;
  };
  readonly gateway?: {
    readonly obs: ObsStatus;
    readonly known_paused: boolean | null;
  };
  readonly data: {
    readonly obs: ObsStatus;
    readonly proc_state: ProcState | string;
    readonly run_id: string | null;
    readonly feed_addr?: string | null;
    readonly sources: readonly {
      readonly source_id: string;
      readonly role: 'SIGNAL' | 'REFERENCE';
      readonly status: 'OK' | 'STALE' | 'GAP' | 'DOWN' | string;
      readonly src_gen?: VerStr;
      readonly lag_ms: DecStr | null;
      readonly last_recv_us: UsStr | null;
      readonly reconnects?: DecStr;
      readonly subscribed_symbols?: DecStr;
      readonly last_error?: string | null;
    }[];
    /** data_config_sha256 the running qp-data reported (null: not reported / older qp-data). */
    readonly config_sha256?: string | null;
    /** DataFeed instance of the supervised qp-data (absent: not live / older qp-data). */
    readonly feed_instance?: string | null;
    /** Fixed cache counters from the latest health frame (absent: older qp-data). */
    readonly cache?: {
      readonly history_rows: DecStr;
      readonly history_max_rows: DecStr;
      readonly digests: DecStr;
      readonly max_digests: DecStr;
      readonly live_series: DecStr;
      readonly staging_blocks: DecStr;
      readonly loader_inflight: DecStr;
    } | null;
    /** Maintenance operations this qp-data instance serves (absent / empty: none). */
    readonly maint_ops?: readonly string[];
    /** qp-exec's counts of refused stdio lines and skipped unknown-kind frames this boot (absent: 0). */
    readonly stdio_rejected_frames?: DecStr;
    readonly stdio_unknown_frames?: DecStr;
  };
  readonly actors: readonly {
    readonly account_id: string;
    readonly gate_open: boolean;
    readonly readiness?: Readiness;
    readonly mailbox_depth: DecStr;
    readonly active_intents: DecStr;
    readonly unknown_cnt: DecStr;
    readonly unknown_oldest_us: UsStr | null;
    readonly cancel_p0_p3?: readonly [DecStr, DecStr, DecStr, DecStr];
    readonly last_commit_us?: UsStr | null;
  }[];
  readonly children: readonly {
    readonly kind: 'data' | 'strategy' | string;
    readonly name: string;
    readonly pid: DecStr | null;
    readonly proc_state: ProcState | string;
    readonly run_id?: string | null;
    readonly started_us: UsStr | null;
    readonly last_exit_reason?: string | null;
  }[];
}

export interface AccountGateRow {
  readonly account_id: string;
  readonly account_type: AccountType | string;
  readonly gate_open: boolean;
  readonly readiness: Readiness | string;
  readonly open_barriers: DecStr;
  readonly unknown_cnt: DecStr;
  readonly reasons: readonly string[];
}

export interface AccountGatesData {
  readonly items: readonly AccountGateRow[];
}

export interface BookCashRow {
  readonly account_id: string;
  readonly strategy_id: string;
  readonly book: string;
  readonly budget_cap_e4: E4Str;
  readonly settled_cash_e4: E4Str;
  readonly reserved_cash_e4: E4Str;
  readonly pending_fill_cash_e4: E4Str;
  readonly fee_est_e4: E4Str;
  readonly commission_obs_e4: E4Str;
  readonly commission_obs_missing_cnt: DecStr;
  readonly fee_settled_e4: E4Str;
  readonly fee_adj_e4: E4Str;
  readonly realized_pnl_e4: E4Str;
}

export interface BookPositionRow {
  readonly account_id: string;
  readonly strategy_id: string;
  readonly book: string;
  readonly symbol: string;
  readonly total_qty: DecStr;
  readonly yesterday_sellable_qty: DecStr;
  readonly today_bought_qty: DecStr;
  readonly reserved_sell_qty: DecStr;
  readonly pending_fill_signed_qty: DecStr;
  readonly avg_cost_e4: E4Str;
}

export interface BookLedgerData {
  readonly account_id: string;
  readonly cash_rows: readonly BookCashRow[];
  readonly position_rows: readonly BookPositionRow[];
}

export interface OpenIntentRow {
  readonly cid: string;
  readonly account_id: string;
  readonly strategy_id: string;
  readonly book: string;
  readonly generation: VerStr;
  readonly target_id: DecStr;
  readonly symbol: string | null;
  readonly biz: OrderBiz | string;
  readonly side: Side | string;
  readonly qty: DecStr | null;
  readonly filled_qty: DecStr;
  readonly price_e4: E4Str | null;
  readonly dispatch_state: DispatchState | string;
  readonly gateway_state: OrderState | string | null;
  readonly cancel_state: CancelState | string;
  readonly created_us: UsStr;
}

export interface OpenIntentsData {
  readonly items: readonly OpenIntentRow[];
  /** Producers with bounded intents always set it; null/absent means completeness is unknown. */
  readonly truncated?: boolean | null;
  readonly total?: DecStr | null;
}

export interface BarrierRow {
  readonly barrier_id: DecStr;
  readonly account_id: string;
  readonly scope_level: 'ACCOUNT' | 'SYMBOL';
  readonly symbol: string | null;
  readonly reason: string;
  readonly state: string;
  readonly state_ver: VerStr;
  readonly baseline_id?: string | null;
  readonly created_us: UsStr;
  readonly updated_us?: UsStr;
  readonly domain?: ExecDomain | null;
  readonly segment?: DecStr | null;
}

export interface WatermarkRow {
  readonly account_id: string;
  readonly segment: DecStr;
  readonly last_applied_seq: DecStr;
  readonly replay_head_seq: DecStr;
  readonly resync_next_seq: DecStr | null;
  readonly verified_seq: DecStr;
  readonly verified_by: string;
  readonly baseline_id: string | null;
  readonly observe_all: boolean | null;
  readonly domain?: ExecDomain | null;
}

export interface ReplayMarkRow {
  readonly account_id: string;
  readonly segment: DecStr;
  readonly broker_session_gen: string;
  readonly start_cursor_seq: DecStr;
  readonly cursor_seq: DecStr;
  readonly trusted_origin: boolean;
  readonly recorded_us: UsStr;
  readonly domain?: ExecDomain | null;
}

export interface BarriersData {
  readonly barriers: readonly BarrierRow[];
  readonly watermarks?: readonly WatermarkRow[];
  readonly replay_marks?: readonly ReplayMarkRow[];
}

export interface ManualBaselineRow {
  readonly baseline_id: string;
  readonly barrier_id: DecStr;
  readonly account_id: string;
  readonly scope_level: 'ACCOUNT' | 'SYMBOL';
  readonly symbol: string | null;
  readonly covered_seq: DecStr | null;
  readonly evidence_sha256: string;
  readonly evidence_ref: string;
  readonly operator: string;
  readonly approved_us: UsStr;
}

export interface AnomalyRow {
  readonly anomaly_id: DecStr;
  readonly account_id: string;
  readonly kind: string;
  readonly symbol?: string | null;
  readonly resolved: boolean;
  readonly detected_us: UsStr;
}

export interface BaselinesData {
  readonly manual_baselines?: readonly ManualBaselineRow[];
  readonly open_anomalies: readonly AnomalyRow[];
}

export interface LedgerDetailData {
  readonly cash_rows: readonly BookCashRow[];
  readonly position_rows: readonly BookPositionRow[];
  readonly direction_locks: readonly {
    readonly entity_id: string;
    readonly symbol: string;
    readonly side: 'BUY' | 'SELL';
    readonly account_id: string;
    readonly local_order_id: DecStr;
  }[];
  readonly unallocated: readonly {
    readonly account_id: string;
    readonly cash_delta_e4: E4Str;
    readonly positions: readonly (readonly [string, DecStr])[];
  }[];
}

export interface PauseRow {
  readonly pause_id: string;
  readonly scope_type?: ScopeType;
  readonly scope_key: string;
  readonly kind: PauseKind;
  readonly pause_ver: VerStr;
  readonly state: 'ACTIVE' | 'RELEASED' | string;
  readonly reason: string;
  readonly verify_audit_id?: DecStr | null;
  readonly created_us: UsStr;
  readonly released_us?: UsStr | null;
}

export interface QueueDepthRow {
  readonly account_id: string;
  readonly p0: DecStr;
  readonly p1: DecStr;
  readonly p2: DecStr;
  readonly p3: DecStr;
  readonly tokens_e4: E4Str;
}

export interface RiskAndQueuesData {
  readonly pauses: readonly PauseRow[];
  readonly fee_overflow_accounts?: readonly string[];
  readonly queues?: readonly QueueDepthRow[];
}

export interface CurrentTargetRef {
  readonly book: string;
  readonly generation: VerStr;
  readonly target_id: DecStr;
  readonly state: TargetState | string;
  readonly state_ver?: VerStr;
  readonly blocked: readonly string[];
}

export interface StrategySessionRow {
  readonly strategy_id: string;
  readonly active_generation?: VerStr | null;
  readonly host_state: HostState | string | null;
  readonly last_hb_us: UsStr | null;
  readonly lease_conn_gen?: string | null;
  readonly blocked?: readonly string[];
  readonly process: {
    readonly proc_state: ProcState | string;
    readonly pid: DecStr | null;
    readonly run_id: string | null;
    readonly exit_code?: DecStr | null;
  };
  readonly link?: { readonly hi_queue: DecStr; readonly lo_coalesced: DecStr } | null;
  readonly api_version?: DecStr | null;
  readonly plan_hash?: string | null;
  readonly current_targets?: readonly CurrentTargetRef[];
  readonly loop_lag_ms?: DecStr | null;
  readonly data_lag_ms?: DecStr | null;
}

export interface StrategySessionsData {
  readonly items: readonly StrategySessionRow[];
}

export interface LastRunRef {
  readonly boot_seq: VerStr;
  readonly generation: VerStr;
  readonly prev_exit?: 'CLEAN' | 'UNCLEAN';
}

export interface GenerationSummaryRow {
  readonly generation: VerStr;
  readonly state: GenerationState | string;
  readonly entry_point: string;
  readonly wheel_sha256: string;
  readonly env_id: string;
  readonly params_hash: string;
  readonly book_cfg_hash: string;
  readonly spec_hash: string;
  readonly registered_us: UsStr;
  readonly promoted_us: UsStr | null;
}

export interface StrategyCatalogItem {
  readonly strategy_id: string;
  readonly desired_state?: DesiredState | string;
  readonly desired_ver?: VerStr;
  readonly stop_reason?: string | null;
  readonly cleared?: boolean;
  readonly active_generation: VerStr | null;
  readonly latest_generation?: VerStr | null;
  readonly last_run: LastRunRef | null;
  readonly note?: string;
  readonly recent_generations?: readonly GenerationSummaryRow[];
  readonly book_ver?: VerStr | null;
}

export interface StrategyCatalogData {
  readonly items: readonly StrategyCatalogItem[];
}

export interface StrategyGenerationsData {
  readonly strategy_id: string;
  readonly items: readonly GenerationSummaryRow[];
  readonly next_before: VerStr | null;
}

export interface ConfigBlobData {
  readonly kind: 'PARAMS' | 'BOOK_CONFIG';
  readonly sha256: string;
  readonly body: string;
  readonly created_us: UsStr;
}

export interface PlatformConfigData {
  readonly config_sha256: string;
  readonly accounts: readonly {
    readonly account_id: string;
    readonly account_type: AccountType;
    readonly entity_id: string;
    readonly enabled_biz: readonly OrderBiz[];
    readonly capital_cap_e4: E4Str;
  }[];
  readonly enabled_algos: readonly string[];
  readonly max_legs: DecStr;
  readonly max_strategies: DecStr;
}

export interface TargetDetailData {
  readonly strategy_id: string;
  readonly book: string;
  readonly generation: VerStr;
  readonly target_id: DecStr;
  readonly state: TargetState | string;
  readonly state_ver: VerStr;
  readonly abs_deadline_us: UsStr | null;
  readonly blocked: readonly string[];
  readonly routes: readonly {
    readonly account_id: string;
    readonly symbol: string;
    readonly desired: DecStr;
    readonly held: DecStr;
    readonly in_flight: DecStr;
    readonly blocked: readonly string[];
  }[];
  readonly parents: readonly {
    readonly parent_id: string;
    readonly account_id: string;
    readonly symbol: string;
    readonly algo_name: string;
    readonly total_qty: DecStr;
    readonly emitted_slices: DecStr;
    readonly filled_qty: DecStr;
    readonly active_cid: string | null;
    readonly state: string;
  }[];
}

export interface ActivityRow {
  readonly kind: 'targets' | 'orders' | 'trades';
  readonly record_id: string;
  readonly ts_us: UsStr;
  readonly account_id: string | null;
  readonly strategy_id: string;
  readonly book: string;
  readonly generation: VerStr;
  readonly target_id: DecStr;
  readonly symbol: string | null;
  readonly summary: string;
}

export interface ActivityData {
  readonly items: readonly ActivityRow[];
  readonly next_before: UsStr | null;
}

export interface AuditEntryRow {
  readonly audit_id: DecStr;
  readonly ts_us: UsStr;
  readonly action: string;
  readonly scope_key: string;
  readonly target_ref?: string;
  readonly operation_id?: string | null;
  readonly result_code: string;
  readonly os_user: string;
  readonly peer_pid: DecStr | null;
  readonly request_key: string;
}

export interface AuditTailData {
  readonly items: readonly AuditEntryRow[];
  readonly next_before?: DecStr | null;
}

export interface DataSubscribersData {
  readonly items: readonly {
    readonly strategy_id: string;
    readonly queue_depth: DecStr;
    readonly dropped_cnt: DecStr;
    readonly last_delivered_us: UsStr | null;
  }[];
  readonly next_cursor: string | null;
}

export interface LongOperationRow {
  readonly operation_id: string;
  readonly request_key?: string;
  readonly action: string;
  readonly scope_key: string;
  readonly strategy_id: string | null;
  readonly boot_seq?: VerStr;
  readonly state: LongOpState | string;
  readonly phase: string;
  readonly reason: string | null;
  readonly created_us: UsStr;
  readonly updated_us: UsStr;
  readonly finished_us?: UsStr | null;
}

export type OperationData = LongOperationRow;

export interface OperationsData {
  readonly items: readonly LongOperationRow[];
}

export interface EnvRefsData {
  readonly catalog_ver: VerStr;
  readonly items: readonly {
    readonly env_id: string;
    readonly refs: readonly string[];
  }[];
}

export interface PreviewPause {
  readonly pause_id: string;
  readonly kind: PauseKind;
  readonly scope_key: string;
  readonly pause_ver: VerStr;
}

export interface PreviewTarget {
  readonly book: string;
  readonly generation?: VerStr;
  readonly target_id?: DecStr;
  readonly state?: TargetState | string;
  readonly state_ver?: VerStr;
  readonly abs_deadline_us: UsStr | null;
}

export interface PreviewStrategy {
  readonly strategy_id: string;
  readonly active_generation?: VerStr;
  readonly desired_state?: DesiredState | string;
  readonly proc_state?: ProcState | string;
  readonly lease_live?: boolean;
  readonly target: PreviewTarget | null;
}

export interface PreviewPath {
  readonly strategy_id: string;
  readonly book: string;
  readonly account_id?: string;
  readonly may_trade: boolean;
  readonly open_for_new: boolean;
  readonly blockers: readonly string[];
  readonly new_target_blockers: readonly string[];
  readonly partial: readonly string[];
  readonly other_pause_ids?: readonly string[];
  readonly legs: readonly {
    readonly symbol: string;
    readonly barrier_id: DecStr | null;
    readonly barrier_state_ver: VerStr | null;
  }[];
  readonly legs_total?: DecStr;
}

export interface ResumePreviewData {
  readonly pause: PreviewPause;
  readonly lifecycle_state: ExecLifecycleState | string;
  readonly exec_state: ExecState | string;
  readonly as_of_us: UsStr;
  readonly complete: boolean;
  readonly incomplete_reason: string | null;
  readonly last_gate: boolean;
  readonly evidence_digest: string;
  readonly other_pauses: readonly PreviewPause[];
  readonly accounts?: readonly {
    readonly account_id: string;
    readonly readiness: Readiness | string;
    readonly unknown_cnt: DecStr;
    readonly account_barriers?: readonly {
      readonly barrier_id: DecStr;
      readonly state_ver: VerStr;
      readonly state: string;
      readonly symbol: string | null;
    }[];
    readonly symbol_barriers?: readonly {
      readonly barrier_id: DecStr;
      readonly state_ver: VerStr;
      readonly state: string;
      readonly symbol: string | null;
    }[];
  }[];
  readonly strategies?: readonly PreviewStrategy[];
  readonly paths: readonly PreviewPath[];
}

// ---------------------------------------------------------------- read-action & deploy job responses

export interface ResumePreviewCheckResponse {
  readonly origin?: 'exec';
  readonly meta: ViewMeta;
  readonly digest_ok: boolean;
  readonly match?: boolean;
  readonly view: ResumePreviewData;
}

export type AuditReceiptOutcome = 'COMMITTED' | 'NOT_FOUND' | 'KEY_REUSED' | 'PRIOR_BOOT';

export interface AuditReceiptResponse {
  readonly origin?: string;
  readonly outcome?: AuditReceiptOutcome;
  readonly expected_digest?: string;
  readonly code?: string;
  readonly capability?: string;
  readonly receipt?: {
    readonly request_key: string;
    readonly state: string;
    readonly boot_seq: VerStr;
    readonly as_of_us: UsStr;
    readonly digest?: string | null;
    readonly same_boot?: boolean | null;
  };
}

export interface DeployJobView {
  readonly job_id: string;
  readonly kind?: string;
  readonly state: string;
  readonly phase?: string | null;
  /** Current tool stage (`qp deploy build-env` state.json); `phase` is the legacy alias. */
  readonly stage?: string | null;
  readonly stages_done?: readonly string[];
  readonly progress?: string | null;
  readonly result?: { readonly env_id?: string; readonly reused?: boolean; readonly path?: string } | null;
  readonly error?: string | null;
  readonly request?: { readonly wheel?: string; readonly mode?: string } | null;
  readonly created_us?: UsStr | null;
  readonly updated_us?: UsStr | null;
  readonly exit_code?: DecStr | null;
  readonly env_id?: string | null;
  readonly cancel_requested?: boolean;
  readonly log_tail?: string | null;
  readonly share_e8?: E8Str | null;
}

export interface DeployJobsResponse {
  readonly jobs: readonly DeployJobView[];
}

export interface DeployJobResponse {
  readonly job: DeployJobView;
}
