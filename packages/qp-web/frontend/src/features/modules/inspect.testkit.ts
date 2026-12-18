// Test-only: inspection summary envelopes as qp-web answers GET /api/data/inspect/summary (decimal-string integers).

const capsOf = (over: Record<string, unknown> = {}) => ({
  roles: ['SIGNAL'],
  heavy_gate: false,
  max_symbols_per_call: '500',
  has_native_seq: false,
  supports_tick_history: false,
  supports_download: false,
  native_bar_periods: ['1m', '5m'],
  rollup_pairs: [['1m', '5m']],
  supported_adjust_modes: ['FRONT_RATIO', 'NONE'],
  ...over,
});

export function sourceDetail(sourceId: string, over: Record<string, unknown> = {}, caps: Record<string, unknown> = {}) {
  return {
    source_id: sourceId,
    role: 'SIGNAL',
    is_external: true,
    bound_signal: false,
    fallback: false,
    supports_watermark: true,
    health: { source_id: sourceId, role: 'SIGNAL', status: 'OK', src_gen: '1', last_recv_us: '1', lag_ms: '5', reconnects: '0', subscribed_symbols: '3', last_error: null },
    sealed_watermark: '120',
    sealed_deadline: '4',
    late_count: '2',
    caps: capsOf(caps),
    ...over,
  };
}

export function summaryBody(over: Record<string, unknown> = {}) {
  return {
    feed_instance: 'qpd-1',
    run_id: '7:3',
    as_of_us: '1765951234567000',
    day: '20261218',
    day_rolls: '1',
    epoch_seq: '9007199254740993',
    current_seq: '9007199254741000',
    t_cut_us: '1765951230000000',
    allowed_lateness_us: '3000000',
    bound_signal_source: 'tickflow_cn',
    sources: [
      sourceDetail('tickflow_cn', { bound_signal: true }),
      sourceDetail('qmt_qpd', { is_external: false, fallback: true, supports_watermark: false }, { heavy_gate: true, supported_adjust_modes: ['NONE'] }),
    ],
    history: {
      rows: '123456', max_rows: '4000000', digests: '7', max_digests: '1000000', series: '42', evicted_only_series: '3',
      blocks: '900', max_read_rows: '200000', staging_blocks: '5', prefix_series: '6', guard_verified: '11',
      guard_provisional: '2', guard_failures: '1', promoted: '8', stage_rejected: '0',
    },
    live: { series: '30', rows: '4800', gaps: '1', max_bars_per_series: '10000' },
    loader: { concurrency: '4', inflight: '1', upstream_calls: '77' },
    schedule: {
      history_warm_days: '20', post_close_delay_us: '1800000000', pre_open_ready_hms: '09:00:00', front_warm_series: '12',
      post_close_done_day: '20261217', pre_open_done_day: null,
    },
    subscribed_symbols: '25',
    observed_symbols: '24',
    dropped_off_day: '0',
    isolated_conns: '0',
    maint_ops: ['PREFETCH', 'VERIFY'],
    maint_active: null,
    maint_recent: [],
    ...over,
  };
}

export function summaryEnvelope(over: Record<string, unknown> = {}) {
  return {
    origin: 'data',
    feed_instance: 'qpd-1',
    run_id: '7:3',
    as_of_us: '1765951234567000',
    generation: { day: '20261218', rolls: '1' },
    request: {},
    body: summaryBody(over),
  };
}

/** Any inspection answer as qp-web wraps it. */
export function inspectEnvelope(body: unknown, over: { request?: Record<string, string>; day?: string; rolls?: string; as_of_us?: string } = {}) {
  return {
    origin: 'data',
    feed_instance: 'qpd-1',
    run_id: '7:3',
    as_of_us: over.as_of_us ?? '1765951234567000',
    generation: { day: over.day ?? '20261218', rolls: over.rolls ?? '1' },
    request: over.request ?? {},
    body,
  };
}

export function historyRow(symbol: string, over: Record<string, unknown> = {}) {
  return {
    tier: 'HISTORY',
    source_id: 'tickflow_cn',
    symbol,
    period: '5m',
    adjust_mode: 'NONE',
    cached_days: '3',
    evicted_days: '1',
    rows: '144',
    gaps: '0',
    first_day: '20261212',
    last_day: '20261217',
    anchor_day: null,
    lru_rank: '0',
    guard: null,
    ...over,
  };
}

export function seriesPage(tier: string, items: unknown[], over: Record<string, unknown> = {}) {
  return { tier, items, next_cursor: null, total_matched: String(items.length), ...over };
}

export function barRow(start: string, over: Record<string, unknown> = {}) {
  return {
    bar_start_us: start,
    bar_end_us: start,
    open_e4: '100000',
    high_e4: '101000',
    low_e4: '99000',
    close_e4: '100500',
    volume: '200',
    amount_e4: '20000000',
    final: true,
    complete: true,
    source_changed: false,
    source: 'tickflow_cn',
    derivation: 'NATIVE',
    ...over,
  };
}

export function rowsView(tier: string, rows: unknown[], over: Record<string, unknown> = {}) {
  return {
    tier,
    source_id: tier === 'LIVE' ? null : 'tickflow_cn',
    symbol: '600519.SH',
    period: '5m',
    adjust_mode: 'NONE',
    start_day: null,
    end_day: null,
    days: [],
    cut_us: null,
    publish_seqs: null,
    ...over,
    batch: {
      symbol: '600519.SH',
      period: '5m',
      adjust_mode: 'NONE',
      anchor_day: null,
      rows,
      segments: [],
      gaps: [],
      ...((over['batch'] as Record<string, unknown> | undefined) ?? {}),
    },
  };
}
