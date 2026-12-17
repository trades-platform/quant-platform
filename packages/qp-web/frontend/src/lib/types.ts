import type { DecStr, UsStr, VerStr } from './num';

export interface HelloEvent {
  readonly client_id: string;
  readonly web_instance: string;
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

export interface MetaDoc {
  readonly web: {
    readonly web_ver: string;
    readonly web_instance: string;
    readonly build_id: string;
    readonly started_us: UsStr;
    readonly server_us: UsStr;
    readonly sse_clients: DecStr;
    readonly sse_clients_max: DecStr;
    readonly cache_entries: DecStr;
    readonly exec_reconnects: DecStr;
    readonly gateway_url?: string | null;
  };
  readonly expected: {
    readonly env: string;
    readonly execution_group: string;
    readonly db_id: string | null;
  };
  readonly exec: {
    readonly state: 'connecting' | 'live' | 'unresponsive' | 'lost' | 'stopped_clean' | 'not_running';
    readonly observed_boot_seq: VerStr | null;
    readonly start: { readonly allowed: boolean; readonly reason: string | null };
    readonly connected: {
      readonly env: string;
      readonly execution_group: string;
      readonly db_id: string;
      readonly boot_seq: VerStr;
      readonly lifecycle_state: string;
      readonly capabilities: readonly string[];
    } | null;
    readonly last_known: {
      readonly boot_seq: VerStr | null;
      readonly lifecycle_state: string | null;
      readonly sampled_us: UsStr | null;
    } | null;
  };
  readonly launch: {
    readonly launch_key_tail: string;
    readonly in_flight: boolean;
    readonly exit_code_known: boolean;
    readonly exit_code: DecStr | null;
    readonly newer_than_status: boolean;
  } | null;
}

export interface ViewMeta {
  readonly key: string;
  readonly web_instance: string;
  readonly cache_epoch: VerStr;
  readonly boot_seq: VerStr | null;
  readonly ver: VerStr;
  readonly as_of_us: UsStr | null;
  readonly as_of_src: string;
  readonly age_ms: DecStr | null;
  readonly stale: boolean;
  readonly stale_reason: string | null;
}

export interface ObsStatus {
  readonly state: 'OK' | 'STALE' | 'DISABLED' | 'UNOBSERVED';
  readonly sampled_us: UsStr | null;
}

export interface RuntimeInfoData {
  readonly env: string;
  readonly execution_group: string;
  readonly db_id: string;
  readonly boot_seq: VerStr;
  readonly exec_state: string;
  readonly truncated: boolean;
  readonly lifecycle: {
    readonly state: 'RUNNING' | 'DRAINING' | 'STOPPING' | 'STOPPED_CLEAN';
    readonly shutdown_attempt: DecStr | null;
    readonly phase: string | null;
    readonly open_orders_left: DecStr | null;
  };
  readonly loop: { readonly obs: ObsStatus; readonly lag_ms: DecStr | null; readonly lag_p99_ms: DecStr | null };
  readonly journal: {
    readonly obs: ObsStatus;
    readonly synchronous: string;
    readonly wal_bytes: DecStr;
    readonly commits_60s: DecStr;
    readonly write_errors: DecStr;
  };
  readonly sessions: readonly {
    readonly domain: { readonly broker_id: string; readonly gateway_id: string; readonly identity: string };
    readonly session_gen: VerStr;
    readonly state: string;
  }[];
  readonly actors: readonly {
    readonly account_id: string;
    readonly gate_open: boolean;
    readonly mailbox_depth: DecStr;
    readonly active_intents: DecStr;
    readonly unknown_cnt: DecStr;
    readonly unknown_oldest_us: UsStr | null;
  }[];
  readonly data: {
    readonly obs: ObsStatus;
    readonly proc_state: string;
    readonly run_id: string | null;
    readonly sources: readonly {
      readonly source_id: string;
      readonly role: 'SIGNAL' | 'REFERENCE';
      readonly status: string;
      readonly lag_ms: DecStr | null;
      readonly last_recv_us: UsStr | null;
    }[];
  };
  readonly children: readonly {
    readonly kind: string;
    readonly name: string;
    readonly pid: DecStr | null;
    readonly proc_state: string;
    readonly started_us: UsStr | null;
    readonly last_exit_reason: string | null;
  }[];
}

export interface StrategySessionsData {
  readonly items: readonly {
    readonly strategy_id: string;
    readonly host_state: string | null;
    readonly last_hb_us: UsStr | null;
    readonly process: { readonly proc_state: string; readonly pid: DecStr | null; readonly run_id: string | null };
    readonly current_targets?: readonly {
      readonly book: string;
      readonly generation: VerStr;
      readonly target_id: DecStr;
      readonly state: string;
      readonly blocked: readonly string[];
    }[];
  }[];
}

export interface AccountGatesData {
  readonly items: readonly {
    readonly account_id: string;
    readonly account_type: string;
    readonly gate_open: boolean;
    readonly readiness: string;
    readonly open_barriers: DecStr;
    readonly unknown_cnt: DecStr;
    readonly reasons: readonly string[];
  }[];
}

export interface BarriersData {
  readonly barriers: readonly {
    readonly barrier_id: DecStr;
    readonly account_id: string;
    readonly scope_level: string;
    readonly symbol: string | null;
    readonly state: string;
    readonly state_ver: VerStr;
    readonly reason: string;
    readonly created_us: UsStr;
  }[];
}

export interface RiskAndQueuesData {
  readonly pauses: readonly {
    readonly pause_id: string;
    readonly scope_key: string;
    readonly kind: 'MANUAL' | 'SHUTDOWN' | 'EMERGENCY';
    readonly pause_ver: VerStr;
    readonly state: string;
    readonly reason: string;
    readonly created_us: UsStr;
  }[];
}

export interface OperationsData {
  readonly items: readonly {
    readonly operation_id: string;
    readonly action: string;
    readonly scope_key: string;
    readonly strategy_id: string | null;
    readonly state: string;
    readonly phase: string;
    readonly reason: string | null;
    readonly created_us: UsStr;
    readonly updated_us: UsStr;
  }[];
}

export interface AuditTailData {
  readonly items: readonly {
    readonly audit_id: DecStr;
    readonly ts_us: UsStr;
    readonly action: string;
    readonly scope_key: string;
    readonly result_code: string;
    readonly os_user: string;
    readonly peer_pid: DecStr | null;
    readonly request_key: string;
  }[];
}

export interface BaselinesData {
  readonly open_anomalies: readonly {
    readonly anomaly_id: DecStr;
    readonly account_id: string;
    readonly kind: string;
    readonly resolved: boolean;
    readonly detected_us: UsStr;
  }[];
}

export interface ResumePreviewData {
  readonly pause: {
    readonly pause_id: string;
    readonly kind: 'MANUAL' | 'SHUTDOWN' | 'EMERGENCY';
    readonly scope_key: string;
    readonly pause_ver: VerStr;
  };
  readonly lifecycle_state: string;
  readonly exec_state: string;
  readonly as_of_us: UsStr;
  readonly complete: boolean;
  readonly incomplete_reason: string | null;
  readonly last_gate: boolean;
  readonly evidence_digest: string;
  readonly other_pauses: readonly { readonly pause_id: string; readonly scope_key: string; readonly kind: string }[];
  readonly paths: readonly {
    readonly strategy_id: string;
    readonly book: string;
    readonly account_id: string;
    readonly may_trade: boolean;
    readonly open_for_new: boolean;
    readonly blockers: readonly string[];
    readonly new_target_blockers: readonly string[];
    readonly partial: readonly string[];
    readonly legs: readonly {
      readonly symbol: string;
      readonly barrier_id: DecStr | null;
      readonly barrier_state_ver: VerStr | null;
    }[];
  }[];
}
