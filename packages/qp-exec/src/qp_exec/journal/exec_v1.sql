PRAGMA foreign_keys = ON;

-- 0) 元数据与身份绑定（全新库初始化写入 boot_seq='0', exec_lifecycle_state='STOPPED_CLEAN', clean_shutdown='1', shutdown_attempt='0'）
CREATE TABLE exec_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
) WITHOUT ROWID;
-- 必备键:
--   db_id (128-bit hex), broker_id, gateway_id, exec_identity (qpx-<execution_group>),
--   boot_seq (持久单调整数字符串), current_trading_day, schema_version ('1'),
--   clean_shutdown ('0'|'1', 启动置 '0', 仅正常 STOPPING 收尾写 '1'),
--   exec_lifecycle_state ('RUNNING'|'DRAINING'|'STOPPING'|'STOPPED_CLEAN'),
--   shutdown_attempt (当前 boot_seq 内单调排空轮次，启动归 '0')

-- 1) 不可变配置正文（参数与 BookConfig 按 (kind, sha256) 内容寻址）
CREATE TABLE config_blobs (
  kind       TEXT    NOT NULL CHECK (kind IN ('PARAMS','BOOK_CONFIG')),
  sha256     TEXT    NOT NULL CHECK (length(sha256) = 64),
  body       TEXT    NOT NULL,
  created_us INTEGER NOT NULL,
  PRIMARY KEY (kind, sha256)
) WITHOUT ROWID;

-- 2) 策略目录、不可变代次与激活代次（配置即代次；无代次 0）
CREATE TABLE strategies (
  strategy_id         TEXT    PRIMARY KEY,
  desired_state       TEXT    NOT NULL CHECK (desired_state IN ('STOPPED','RUNNING')),
  desired_ver         INTEGER NOT NULL DEFAULT 1 CHECK (desired_ver >= 1),
  stop_reason         TEXT,
  cleared             INTEGER NOT NULL DEFAULT 1 CHECK (cleared IN (0,1)),
  last_run_boot_seq   INTEGER CHECK (last_run_boot_seq IS NULL OR last_run_boot_seq >= 1),
  last_run_generation INTEGER CHECK (last_run_generation IS NULL OR last_run_generation >= 1),
  last_run_prev_exit  TEXT    CHECK (last_run_prev_exit IS NULL OR last_run_prev_exit IN ('CLEAN','UNCLEAN')),
  note                TEXT    NOT NULL DEFAULT '',
  created_us          INTEGER NOT NULL,
  updated_us          INTEGER NOT NULL
) WITHOUT ROWID;

CREATE TABLE strategy_generations (
  strategy_id   TEXT    NOT NULL REFERENCES strategies(strategy_id),
  generation    INTEGER NOT NULL CHECK (generation >= 1),
  entry_point   TEXT    NOT NULL,
  wheel_sha256  TEXT    NOT NULL CHECK (length(wheel_sha256) = 64),
  env_id        TEXT    NOT NULL CHECK (length(env_id) = 64),
  params_hash   TEXT    NOT NULL CHECK (length(params_hash) = 64),
  book_cfg_hash TEXT    NOT NULL CHECK (length(book_cfg_hash) = 64),
  spec_hash     TEXT    NOT NULL CHECK (length(spec_hash) = 64),
  params_kind   TEXT    GENERATED ALWAYS AS ('PARAMS') STORED,
  book_cfg_kind TEXT    GENERATED ALWAYS AS ('BOOK_CONFIG') STORED,
  state         TEXT    NOT NULL CHECK (state IN ('REGISTERED','ACTIVE','RETIRED')),
  registered_us INTEGER NOT NULL,
  promoted_us   INTEGER,
  PRIMARY KEY (strategy_id, generation),
  FOREIGN KEY (params_kind, params_hash) REFERENCES config_blobs(kind, sha256),
  FOREIGN KEY (book_cfg_kind, book_cfg_hash) REFERENCES config_blobs(kind, sha256)
) WITHOUT ROWID;

CREATE TABLE strategy_active_gen (
  strategy_id       TEXT    PRIMARY KEY REFERENCES strategies(strategy_id),
  active_generation INTEGER NOT NULL,
  updated_us        INTEGER NOT NULL,
  FOREIGN KEY (strategy_id, active_generation) REFERENCES strategy_generations(strategy_id, generation)
) WITHOUT ROWID;

-- 3) Book 版本表（切代次同事务置 generation=G+1, last_target_id=0, active_target_id=NULL, book_ver+=1）
CREATE TABLE book_versions (
  strategy_id      TEXT    NOT NULL REFERENCES strategies(strategy_id),
  book_id          TEXT    NOT NULL,
  book_ver         INTEGER NOT NULL DEFAULT 0 CHECK (book_ver >= 0),
  generation       INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1),
  last_target_id   INTEGER NOT NULL DEFAULT 0 CHECK (last_target_id >= 0),
  active_target_id INTEGER,
  updated_us       INTEGER NOT NULL,
  PRIMARY KEY (strategy_id, book_id)
) WITHOUT ROWID;

-- 4) L3 逻辑目标原件表
CREATE TABLE strategy_targets (
  strategy_id          TEXT    NOT NULL,
  book_id              TEXT    NOT NULL,
  generation           INTEGER NOT NULL,
  target_id            INTEGER NOT NULL CHECK (target_id >= 1),
  mode                 TEXT    NOT NULL,
  payload              TEXT    NOT NULL,
  payload_sha256       TEXT    NOT NULL,
  resolved_exec        TEXT,
  asof_us              INTEGER NOT NULL,
  recv_us              INTEGER NOT NULL,
  ttl_ms               INTEGER NOT NULL,
  not_after_us         INTEGER,
  abs_deadline_us      INTEGER,
  state                TEXT    NOT NULL CHECK (state IN (
                           'ACCEPTED','WORKING','REJECTED','DONE','EXPIRED','SUPERSEDED','WITHDRAWN','ABORTED'
                       )),
  state_ver            INTEGER NOT NULL DEFAULT 1 CHECK (state_ver >= 1),
  abort_or_reject_code TEXT,
  orig_ack             TEXT    NOT NULL,
  created_us           INTEGER NOT NULL,
  updated_us           INTEGER NOT NULL,
  PRIMARY KEY (strategy_id, book_id, generation, target_id),
  CHECK (
    state = 'REJECTED'
    OR (
      mode IN ('FULL','DELTA')
      AND resolved_exec IS NOT NULL
      AND typeof(ttl_ms) = 'integer' AND ttl_ms >= 1000
      AND typeof(abs_deadline_us) = 'integer' AND abs_deadline_us IS NOT NULL
    )
  )
) WITHOUT ROWID;
CREATE UNIQUE INDEX ux_targets_book_active ON strategy_targets(strategy_id, book_id)
       WHERE state IN ('ACCEPTED','WORKING');

-- 5) 固定 actor_no（>=1 终身不回收）与跨日不重置单调 cid/cancel_key 分配器
CREATE TABLE actor_registry (
  account_id TEXT    PRIMARY KEY,
  actor_no   INTEGER NOT NULL UNIQUE CHECK (actor_no >= 1)
) WITHOUT ROWID;

CREATE TABLE cid_counters (
  broker_id     TEXT    NOT NULL,
  gateway_id    TEXT    NOT NULL,
  exec_identity TEXT    NOT NULL,
  account_id    TEXT    NOT NULL REFERENCES actor_registry(account_id),
  last_seq      INTEGER NOT NULL DEFAULT 0 CHECK (last_seq >= 0),
  PRIMARY KEY (broker_id, gateway_id, exec_identity, account_id)
) WITHOUT ROWID;

-- 6) 双层预占记录表
CREATE TABLE reservations (
  reservation_id        INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id            TEXT    NOT NULL,
  account_type          TEXT    NOT NULL CHECK (account_type IN ('STOCK','CREDIT')),
  strategy_id           TEXT    NOT NULL,
  book_id               TEXT    NOT NULL,
  symbol                TEXT,
  biz                   TEXT    NOT NULL,
  reserved_cash_e4      INTEGER NOT NULL DEFAULT 0 CHECK (reserved_cash_e4 >= 0),
  reserved_fee_e4       INTEGER NOT NULL DEFAULT 0 CHECK (reserved_fee_e4 >= 0),
  reserved_sell_qty     INTEGER NOT NULL DEFAULT 0 CHECK (reserved_sell_qty >= 0),
  reserved_margin_e4    INTEGER NOT NULL DEFAULT 0 CHECK (reserved_margin_e4 >= 0),
  reserved_quota_e4     INTEGER NOT NULL DEFAULT 0 CHECK (reserved_quota_e4 >= 0),
  reserved_slo_qty      INTEGER NOT NULL DEFAULT 0 CHECK (reserved_slo_qty >= 0),
  reserved_slo_cash_e4  INTEGER NOT NULL DEFAULT 0 CHECK (reserved_slo_cash_e4 >= 0),
  credit_debt_kind      TEXT    CHECK (credit_debt_kind IS NULL OR credit_debt_kind IN ('FIN','SLO')),
  credit_compact_id     TEXT,
  credit_envelope_json  TEXT,
  obs_us                INTEGER,
  fetched_us            INTEGER,
  obs_freshness         TEXT    NOT NULL CHECK (obs_freshness IN ('FRESH','CACHED','UNKNOWN')),
  covered_by_broker_obs INTEGER NOT NULL DEFAULT 0 CHECK (covered_by_broker_obs IN (0,1)),
  state                 TEXT    NOT NULL CHECK (state IN ('HELD','SETTLED_PENDING_BROKER','RELEASED')),
  created_us            INTEGER NOT NULL,
  updated_us            INTEGER NOT NULL
);
CREATE INDEX ix_reservations_held ON reservations(account_id, strategy_id, book_id, state)
       WHERE state != 'RELEASED';
CREATE INDEX ix_reservations_credit_lock ON reservations(account_id, credit_debt_kind, credit_compact_id)
       WHERE state != 'RELEASED' AND credit_compact_id IS NOT NULL;

-- 7) 母单与发单防重表
CREATE TABLE parent_orders (
  parent_id         TEXT    PRIMARY KEY,
  account_id        TEXT    NOT NULL,
  strategy_id       TEXT    NOT NULL,
  book_id           TEXT    NOT NULL,
  trading_day       TEXT    NOT NULL,
  symbol            TEXT,
  biz               TEXT    NOT NULL,
  profile_id        TEXT    NOT NULL,
  params_canonical  TEXT    NOT NULL,
  merge_key         TEXT    NOT NULL,
  resolved_exec     TEXT    NOT NULL,
  total_qty         INTEGER CHECK (total_qty IS NULL OR total_qty > 0),
  total_amount_e4   INTEGER CHECK (total_amount_e4 IS NULL OR total_amount_e4 > 0),
  abs_deadline_us   INTEGER NOT NULL,
  state             TEXT    NOT NULL CHECK (state IN ('ACTIVE','DONE','EXPIRED','CANCELLED','ABORTED')),
  created_us        INTEGER NOT NULL,
  updated_us        INTEGER NOT NULL
) WITHOUT ROWID;

CREATE TABLE outbound_orders (
  local_order_id          INTEGER PRIMARY KEY AUTOINCREMENT,
  parent_id               TEXT    NOT NULL REFERENCES parent_orders(parent_id),
  slice_idx               INTEGER NOT NULL CHECK (slice_idx >= 1),
  exec_identity           TEXT    NOT NULL,
  cid                     TEXT    NOT NULL,
  broker_id               TEXT    NOT NULL,
  gateway_id              TEXT    NOT NULL,
  segment                 INTEGER NOT NULL DEFAULT 0 CHECK (segment >= 0),
  epoch                   TEXT,
  broker_session_gen      TEXT    NOT NULL,
  conn_gen                TEXT    NOT NULL,
  account_id              TEXT    NOT NULL,
  account_type            TEXT    NOT NULL CHECK (account_type IN ('STOCK','CREDIT')),
  strategy_id             TEXT    NOT NULL,
  book_id                 TEXT    NOT NULL,
  generation              INTEGER NOT NULL,
  target_id               INTEGER NOT NULL,
  profile_id              TEXT    NOT NULL,
  algo_name               TEXT    NOT NULL,
  trading_day             TEXT    NOT NULL,
  symbol                  TEXT,
  biz_group               TEXT    NOT NULL,
  biz                     TEXT    NOT NULL,
  price_type              TEXT    NOT NULL,
  price_e4                INTEGER,
  protect_price_e4        INTEGER,
  qty                     INTEGER CHECK (qty IS NULL OR qty > 0),
  amount_e4               INTEGER CHECK (amount_e4 IS NULL OR amount_e4 > 0),
  ref_price_e4            INTEGER,
  ref_gen                 INTEGER,
  canonical_params_json   TEXT    NOT NULL,
  req_fingerprint         TEXT    NOT NULL,
  tags_json               TEXT,
  abs_deadline_us         INTEGER NOT NULL,
  reservation_id          INTEGER NOT NULL REFERENCES reservations(reservation_id),
  dispatch_state          TEXT    NOT NULL CHECK (dispatch_state IN (
                              'PREPARED','DISPATCHING','UNKNOWN','ACKED','TERMINAL','ABORTED_BEFORE_SEND'
                          )),
  is_closed               INTEGER NOT NULL DEFAULT 0 CHECK (is_closed IN (0,1)),
  gateway_order_uid       TEXT,
  gateway_version         INTEGER NOT NULL DEFAULT -1,
  gateway_state           TEXT,
  gateway_state_source    TEXT    CHECK (gateway_state_source IS NULL OR gateway_state_source IN ('GATEWAY','BROKER')),
  cancel_state            TEXT    NOT NULL DEFAULT 'NONE',
  filled_qty              INTEGER NOT NULL DEFAULT 0,
  filled_amount_e4        INTEGER NOT NULL DEFAULT 0,
  settled_trade_qty       INTEGER NOT NULL DEFAULT 0,
  settled_trade_amount_e4 INTEGER NOT NULL DEFAULT 0,
  unknown_since_us        INTEGER,
  created_us              INTEGER NOT NULL,
  updated_us              INTEGER NOT NULL
);
CREATE UNIQUE INDEX ux_outbound_idem         ON outbound_orders(broker_id, gateway_id, exec_identity, cid);
CREATE UNIQUE INDEX ux_outbound_slice        ON outbound_orders(parent_id, slice_idx);
CREATE UNIQUE INDEX ux_outbound_gw_uid_epoch ON outbound_orders(broker_id, gateway_id, exec_identity, epoch, account_id, gateway_order_uid)
       WHERE gateway_order_uid IS NOT NULL AND epoch IS NOT NULL;
CREATE UNIQUE INDEX ux_outbound_gw_uid_seg   ON outbound_orders(broker_id, gateway_id, exec_identity, segment, account_id, gateway_order_uid)
       WHERE gateway_order_uid IS NOT NULL AND epoch IS NULL;
CREATE INDEX ix_outbound_open ON outbound_orders(account_id, strategy_id, book_id, symbol, is_closed)
       WHERE is_closed = 0;

-- 8) 同主体跨账户反向在途原子互锁表
CREATE TABLE symbol_direction_locks (
  entity_id      TEXT    NOT NULL,
  symbol         TEXT    NOT NULL,
  side           TEXT    NOT NULL CHECK (side IN ('BUY','SELL')),
  account_id     TEXT    NOT NULL,
  local_order_id INTEGER NOT NULL UNIQUE REFERENCES outbound_orders(local_order_id),
  created_us     INTEGER NOT NULL,
  PRIMARY KEY (entity_id, symbol, local_order_id)
) WITHOUT ROWID;
CREATE INDEX ix_dir_lock_lookup ON symbol_direction_locks(entity_id, symbol, side);

-- 9) 切片不可变分账归属表
CREATE TABLE slice_allocations (
  local_order_id        INTEGER NOT NULL REFERENCES outbound_orders(local_order_id),
  strategy_id           TEXT    NOT NULL,
  book_id               TEXT    NOT NULL,
  generation            INTEGER NOT NULL,
  target_id             INTEGER NOT NULL,
  priority_rank         INTEGER NOT NULL,
  max_qty               INTEGER NOT NULL CHECK (max_qty > 0),
  allocated_qty         INTEGER NOT NULL DEFAULT 0 CHECK (allocated_qty <= max_qty),
  allocated_amount_e4   INTEGER NOT NULL DEFAULT 0,
  allocated_comm_obs_e4 INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (local_order_id, strategy_id, book_id, generation, target_id),
  FOREIGN KEY (strategy_id, book_id, generation, target_id)
      REFERENCES strategy_targets(strategy_id, book_id, generation, target_id)
) WITHOUT ROWID;

-- 10) 撤单防重与掉 ACK 暂存表
CREATE TABLE outbound_cancels (
  local_cancel_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  local_order_id      INTEGER NOT NULL REFERENCES outbound_orders(local_order_id),
  broker_id           TEXT    NOT NULL,
  gateway_id          TEXT    NOT NULL,
  exec_identity       TEXT    NOT NULL,
  account_id          TEXT    NOT NULL,
  segment             INTEGER NOT NULL DEFAULT 0 CHECK (segment >= 0),
  epoch               TEXT,
  cancel_key          TEXT    NOT NULL,
  attempt_no          INTEGER NOT NULL CHECK (attempt_no >= 1),
  priority_tier       INTEGER NOT NULL CHECK (priority_tier IN (0,1,2,3)),
  state               TEXT    NOT NULL CHECK (state IN (
                          'QUEUED','SENT','NOT_SENT_RETRY','UNKNOWN','DONE','FAILED','NOT_SENT_FINAL'
                      )),
  gateway_cancel_uid  INTEGER,
  latest_cancel_state TEXT,
  created_us          INTEGER NOT NULL,
  updated_us          INTEGER NOT NULL
);
CREATE UNIQUE INDEX ux_cancel_key        ON outbound_cancels(broker_id, gateway_id, exec_identity, cancel_key);
CREATE UNIQUE INDEX ux_cancel_attempt    ON outbound_cancels(local_order_id, attempt_no);
CREATE UNIQUE INDEX ux_cancel_gw_uid     ON outbound_cancels(broker_id, gateway_id, exec_identity, account_id, segment, gateway_cancel_uid)
       WHERE gateway_cancel_uid IS NOT NULL;
CREATE UNIQUE INDEX ux_cancel_one_active ON outbound_cancels(local_order_id)
       WHERE state IN ('QUEUED','SENT','NOT_SENT_RETRY','UNKNOWN');

CREATE TABLE pending_cancel_results (
  broker_id          TEXT    NOT NULL,
  gateway_id         TEXT    NOT NULL,
  exec_identity      TEXT    NOT NULL,
  account_id         TEXT    NOT NULL,
  segment            INTEGER NOT NULL,
  cancel_uid         INTEGER NOT NULL,
  cid                TEXT,
  owner              TEXT,
  accepted           INTEGER NOT NULL CHECK (accepted IN (0,1)),
  cancel_state       TEXT    NOT NULL,
  reason_code        TEXT,
  recv_us            INTEGER NOT NULL,
  PRIMARY KEY (broker_id, gateway_id, exec_identity, account_id, segment, cancel_uid)
) WITHOUT ROWID;

-- 11) 流坐标水位、独立 ReplayDoneFact 标记、事件收件箱与成交自然键去重
CREATE TABLE stream_watermarks (
  broker_id          TEXT    NOT NULL,
  gateway_id         TEXT    NOT NULL,
  exec_identity      TEXT    NOT NULL,
  account_id         TEXT    NOT NULL,
  segment            INTEGER NOT NULL CHECK (segment >= 0),
  epoch              TEXT,
  observe_all        INTEGER NOT NULL CHECK (observe_all IN (0,1)),
  last_applied_seq   INTEGER NOT NULL DEFAULT 0 CHECK (last_applied_seq >= 0),
  replay_head_seq    INTEGER NOT NULL DEFAULT 0 CHECK (replay_head_seq >= 0),
  resync_next_seq    INTEGER,
  verified_seq       INTEGER NOT NULL DEFAULT 0 CHECK (verified_seq >= 0),
  verified_by        TEXT    NOT NULL CHECK (verified_by IN ('EVENT','REPLAY_DONE','BARRIER_VERIFIED','BASELINE')),
  baseline_id        TEXT,
  updated_us         INTEGER NOT NULL,
  PRIMARY KEY (broker_id, gateway_id, exec_identity, account_id, segment)
) WITHOUT ROWID;

CREATE TABLE replay_done_marks (
  broker_id          TEXT    NOT NULL,
  gateway_id         TEXT    NOT NULL,
  exec_identity      TEXT    NOT NULL,
  account_id         TEXT    NOT NULL,
  segment            INTEGER NOT NULL CHECK (segment >= 0),
  broker_session_gen TEXT    NOT NULL,
  epoch              TEXT,
  start_cursor_seq   INTEGER NOT NULL CHECK (start_cursor_seq >= 0),
  cursor_seq         INTEGER NOT NULL CHECK (cursor_seq >= 0),
  trusted_origin     INTEGER NOT NULL CHECK (trusted_origin IN (0,1)),
  recorded_us        INTEGER NOT NULL,
  PRIMARY KEY (broker_id, gateway_id, exec_identity, account_id, segment, broker_session_gen)
) WITHOUT ROWID;

CREATE TABLE event_inbox (
  broker_id          TEXT    NOT NULL,
  gateway_id         TEXT    NOT NULL,
  exec_identity      TEXT    NOT NULL,
  account_id         TEXT    NOT NULL,
  segment            INTEGER NOT NULL,
  seq                INTEGER NOT NULL,
  pseq               INTEGER,
  broker_session_gen TEXT    NOT NULL,
  epoch              TEXT,
  fact_type          TEXT    NOT NULL CHECK (fact_type IN ('OrderFact','TradeFact','CancelResultFact','ResyncFact')),
  owner              TEXT,
  order_uid          TEXT,
  cancel_uid         INTEGER,
  trade_uid          TEXT,
  ts_us              INTEGER NOT NULL,
  payload_json       TEXT    NOT NULL,
  processed_us       INTEGER NOT NULL,
  PRIMARY KEY (broker_id, gateway_id, exec_identity, account_id, segment, seq)
) WITHOUT ROWID;
CREATE INDEX ix_inbox_acc_seg ON event_inbox(account_id, segment, seq);

CREATE TABLE applied_trades (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  broker_id         TEXT    NOT NULL,
  gateway_id        TEXT    NOT NULL,
  exec_identity     TEXT    NOT NULL,
  segment           INTEGER NOT NULL,
  epoch             TEXT,
  account_id        TEXT    NOT NULL,
  trading_day       TEXT    NOT NULL,
  exchange          TEXT    NOT NULL,
  trade_uid         TEXT,
  broker_trade_id   TEXT    NOT NULL,
  broker_order_id   TEXT    NOT NULL,
  gateway_order_uid TEXT,
  cid               TEXT,
  symbol            TEXT    NOT NULL,
  biz               TEXT,
  side              TEXT,
  price_e4          INTEGER NOT NULL,
  qty               INTEGER NOT NULL,
  amount_e4         INTEGER NOT NULL,
  commission_obs_e4 INTEGER,
  fee_est_e4        INTEGER NOT NULL DEFAULT 0,
  bucket            TEXT    NOT NULL CHECK (bucket IN ('BOOK_LEDGER','UNALLOCATED')),
  alloc_json        TEXT    NOT NULL,
  applied_us        INTEGER NOT NULL
);
CREATE INDEX idx_applied_trade_uid ON applied_trades(broker_id, gateway_id, exec_identity, segment, account_id, trade_uid)
       WHERE trade_uid IS NOT NULL;
CREATE UNIQUE INDEX ux_applied_trade_nat ON applied_trades(broker_id, gateway_id, exec_identity, account_id, trading_day, exchange, broker_trade_id, broker_order_id);

-- 12) 恢复/冻结屏障与人工基线映射表（复合 FK 严格绑定屏障与标的）
CREATE TABLE resync_barriers (
  barrier_id         INTEGER PRIMARY KEY AUTOINCREMENT,
  broker_id          TEXT    NOT NULL,
  gateway_id         TEXT    NOT NULL,
  exec_identity      TEXT    NOT NULL,
  segment            INTEGER NOT NULL DEFAULT 0,
  epoch              TEXT,
  broker_session_gen TEXT    NOT NULL DEFAULT '',
  account_id         TEXT    NOT NULL,
  scope_level        TEXT    NOT NULL DEFAULT 'ACCOUNT' CHECK (scope_level IN ('ACCOUNT','SYMBOL')),
  symbol             TEXT,
  symbol_key         TEXT    GENERATED ALWAYS AS (COALESCE(symbol, '')) STORED,
  reason             TEXT    NOT NULL CHECK (reason IN (
                         'startup','SERVER_RESYNC','VISIBILITY_CHANGED','reconnect_gap','unknown_order','external_diff','monitor_freeze','manual'
                     )),
  next_seq           INTEGER,
  state              TEXT    NOT NULL CHECK (state IN (
                         'OPEN','SCANNED_1','SCANNED_STABLE','VIEW_CHECKED','VERIFIED','MANUAL_HOLD','FAILED'
                     )),
  state_ver          INTEGER NOT NULL DEFAULT 1 CHECK (state_ver >= 1),
  baseline_id        TEXT,
  evidence_json      TEXT,
  verified_by_actor  TEXT,
  created_us         INTEGER NOT NULL,
  updated_us         INTEGER NOT NULL,
  closed_us          INTEGER,
  CHECK ((scope_level = 'ACCOUNT' AND symbol IS NULL) OR (scope_level = 'SYMBOL' AND symbol IS NOT NULL)),
  CHECK (
    (reason IN ('SERVER_RESYNC','VISIBILITY_CHANGED') AND next_seq IS NOT NULL)
    OR reason NOT IN ('SERVER_RESYNC','VISIBILITY_CHANGED')
  )
);
CREATE UNIQUE INDEX ux_barriers_bind ON resync_barriers(barrier_id, account_id, scope_level, symbol_key);
CREATE INDEX ix_barriers_open ON resync_barriers(account_id, scope_level, symbol, state) WHERE state != 'VERIFIED';

CREATE TABLE manual_baselines (
  baseline_id     TEXT    PRIMARY KEY,
  barrier_id      INTEGER NOT NULL,
  broker_id       TEXT    NOT NULL,
  gateway_id      TEXT    NOT NULL,
  exec_identity   TEXT    NOT NULL,
  account_id      TEXT    NOT NULL,
  scope_level     TEXT    NOT NULL CHECK (scope_level IN ('ACCOUNT','SYMBOL')),
  symbol          TEXT,
  symbol_key      TEXT    GENERATED ALWAYS AS (COALESCE(symbol, '')) STORED,
  segment         INTEGER NOT NULL CHECK (segment >= 0),
  epoch           TEXT,
  t_e             INTEGER NOT NULL,
  p_e             INTEGER NOT NULL CHECK (p_e >= 0),
  covered_seq     INTEGER,
  evidence_sha256 TEXT    NOT NULL,
  evidence_ref    TEXT    NOT NULL,
  operator        TEXT    NOT NULL,
  approved_us     INTEGER NOT NULL,
  FOREIGN KEY (barrier_id, account_id, scope_level, symbol_key)
      REFERENCES resync_barriers(barrier_id, account_id, scope_level, symbol_key),
  CHECK (
    (scope_level = 'ACCOUNT' AND symbol IS NULL AND covered_seq IS NOT NULL AND covered_seq >= p_e)
    OR (scope_level = 'SYMBOL' AND symbol IS NOT NULL AND covered_seq IS NULL)
  )
) WITHOUT ROWID;
CREATE UNIQUE INDEX ux_manual_baselines_bind ON manual_baselines(baseline_id, account_id, barrier_id, scope_level, symbol_key);

-- 13) 虚拟子账本、结算费、UNALLOCATED、异常审计与期初基线
CREATE TABLE book_ledger_cash (
  account_id                 TEXT    NOT NULL,
  strategy_id                TEXT    NOT NULL,
  book_id                    TEXT    NOT NULL,
  budget_cap_e4              INTEGER NOT NULL,
  settled_cash_e4            INTEGER NOT NULL DEFAULT 0,
  reserved_cash_e4           INTEGER NOT NULL DEFAULT 0,
  pending_fill_cash_e4       INTEGER NOT NULL DEFAULT 0,
  fee_est_e4                 INTEGER NOT NULL DEFAULT 0,
  commission_obs_e4          INTEGER NOT NULL DEFAULT 0,
  commission_obs_missing_cnt INTEGER NOT NULL DEFAULT 0,
  fee_settled_e4             INTEGER NOT NULL DEFAULT 0,
  fee_adj_e4                 INTEGER NOT NULL DEFAULT 0,
  realized_pnl_e4            INTEGER NOT NULL DEFAULT 0,
  updated_us                 INTEGER NOT NULL,
  PRIMARY KEY (account_id, strategy_id, book_id)
) WITHOUT ROWID;

CREATE TABLE fee_settlement_entries (
  entry_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  trading_day   TEXT    NOT NULL,
  account_id    TEXT    NOT NULL,
  strategy_id   TEXT    NOT NULL,
  book_id       TEXT    NOT NULL,
  trade_ref_id  INTEGER REFERENCES applied_trades(id),
  kind          TEXT    NOT NULL CHECK (kind IN ('BROKER_SETTLED','MANUAL_ADJ')),
  amount_e4     INTEGER NOT NULL,
  note          TEXT,
  recorded_by   TEXT    NOT NULL,
  recorded_us   INTEGER NOT NULL
);

CREATE TABLE book_ledger_positions (
  account_id                TEXT    NOT NULL,
  strategy_id               TEXT    NOT NULL,
  book_id                   TEXT    NOT NULL,
  symbol                    TEXT    NOT NULL,
  total_qty                 INTEGER NOT NULL DEFAULT 0,
  yesterday_sellable_qty    INTEGER NOT NULL DEFAULT 0,
  today_bought_qty          INTEGER NOT NULL DEFAULT 0,
  internal_locked_today_qty INTEGER NOT NULL DEFAULT 0,
  reserved_sell_qty         INTEGER NOT NULL DEFAULT 0,
  pending_fill_signed_qty   INTEGER NOT NULL DEFAULT 0,
  avg_cost_e4               INTEGER NOT NULL DEFAULT 0,
  updated_us                INTEGER NOT NULL,
  PRIMARY KEY (account_id, strategy_id, book_id, symbol)
) WITHOUT ROWID;

CREATE TABLE book_ledger_credit_contracts (
  account_id         TEXT    NOT NULL,
  strategy_id        TEXT    NOT NULL,
  book_id            TEXT    NOT NULL,
  compact_id         TEXT    NOT NULL,
  debt_kind          TEXT    NOT NULL CHECK (debt_kind IN ('FIN','SLO')),
  symbol             TEXT    NOT NULL,
  open_qty           INTEGER NOT NULL DEFAULT 0,
  open_principal_e4  INTEGER NOT NULL DEFAULT 0,
  reserved_repay_qty INTEGER NOT NULL DEFAULT 0,
  reserved_repay_e4  INTEGER NOT NULL DEFAULT 0,
  updated_us         INTEGER NOT NULL,
  PRIMARY KEY (account_id, strategy_id, book_id, compact_id, debt_kind, symbol)
) WITHOUT ROWID;

CREATE TABLE unallocated_positions (
  account_id       TEXT    NOT NULL,
  symbol           TEXT    NOT NULL,
  total_qty        INTEGER NOT NULL DEFAULT 0,
  available_qty    INTEGER NOT NULL DEFAULT 0,
  last_diff_reason TEXT,
  updated_us       INTEGER NOT NULL,
  PRIMARY KEY (account_id, symbol)
) WITHOUT ROWID;

CREATE TABLE unallocated_cash (
  account_id        TEXT    PRIMARY KEY,
  cash_delta_e4     INTEGER NOT NULL DEFAULT 0,
  fin_debt_delta_e4 INTEGER NOT NULL DEFAULT 0,
  last_diff_reason  TEXT,
  updated_us        INTEGER NOT NULL
) WITHOUT ROWID;

CREATE TABLE unallocated_credit_debts (
  account_id        TEXT    NOT NULL,
  compact_id        TEXT    NOT NULL,
  debt_kind         TEXT    NOT NULL CHECK (debt_kind IN ('FIN','SLO')),
  symbol            TEXT    NOT NULL,
  remaining_qty     INTEGER NOT NULL DEFAULT 0,
  remaining_amt_e4  INTEGER NOT NULL DEFAULT 0,
  last_diff_reason  TEXT,
  updated_us        INTEGER NOT NULL,
  PRIMARY KEY (account_id, compact_id, debt_kind, symbol)
) WITHOUT ROWID;

CREATE TABLE external_anomaly_audit (
  anomaly_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id      TEXT    NOT NULL,
  trading_day     TEXT    NOT NULL,
  kind            TEXT    NOT NULL CHECK (kind IN ('EXT_ORDER','POS_DIFF','CASH_DIFF','DEBT_DIFF','FORCED_LIQ','OVER_ALLOC','FEE_OVERFLOW','MONITOR_FREEZE')),
  symbol          TEXT,
  detail_json     TEXT    NOT NULL,
  resolved        INTEGER NOT NULL DEFAULT 0,
  resolved_by     TEXT,
  detected_us     INTEGER NOT NULL,
  resolved_us     INTEGER
);

CREATE TABLE ledger_opening_baselines (
  trading_day     TEXT    NOT NULL,
  account_id      TEXT    NOT NULL,
  bucket_type     TEXT    NOT NULL CHECK (bucket_type IN ('BOOK','UNALLOCATED')),
  strategy_id     TEXT    NOT NULL DEFAULT '',
  book_id         TEXT    NOT NULL DEFAULT '',
  symbol          TEXT    NOT NULL DEFAULT '*',
  compact_id      TEXT    NOT NULL DEFAULT '',
  debt_kind       TEXT    NOT NULL DEFAULT 'NONE' CHECK (debt_kind IN ('NONE','FIN','SLO')),
  yesterday_qty   INTEGER NOT NULL DEFAULT 0,
  cash_e4         INTEGER NOT NULL DEFAULT 0,
  debt_qty        INTEGER NOT NULL DEFAULT 0,
  debt_amt_e4     INTEGER NOT NULL DEFAULT 0,
  approved_by     TEXT    NOT NULL,
  approved_us     INTEGER NOT NULL,
  PRIMARY KEY (trading_day, account_id, bucket_type, strategy_id, book_id, symbol, compact_id, debt_kind)
) WITHOUT ROWID;

-- 14) 只追加审计与请求幂等表（request_key 唯一；与业务变更同事务写入；禁止 UPDATE/DELETE）
CREATE TABLE audit_log (
  audit_id          INTEGER PRIMARY KEY AUTOINCREMENT,
  request_key       TEXT    NOT NULL UNIQUE,   -- 客户端请求键或确定性系统键 sys:<boot_seq>:...
  action            TEXT    NOT NULL,
  scope_key         TEXT    NOT NULL,
  target_ref        TEXT    NOT NULL DEFAULT '',
  params_canonical  TEXT    NOT NULL,
  digest            TEXT    NOT NULL CHECK (length(digest) = 64), -- 服务端重算规范参数摘要 D
  operation_id      TEXT,                      -- 长动作受理与终结关联键
  os_user           TEXT    NOT NULL,          -- 仅审计（或 'system:exec'）
  peer_pid          INTEGER NOT NULL DEFAULT 0,
  evidence_sha256   TEXT,
  before_state_json TEXT,
  after_state_json  TEXT,
  result_code       TEXT    NOT NULL,
  result_json       TEXT    NOT NULL,          -- 首次业务响应，同 request_key + digest 重试原样返回
  ts_us             INTEGER NOT NULL
);
CREATE INDEX ix_audit_log_ts    ON audit_log(ts_us);
CREATE INDEX ix_audit_log_scope ON audit_log(scope_key, ts_us);
CREATE INDEX ix_audit_log_op    ON audit_log(operation_id) WHERE operation_id IS NOT NULL;

CREATE TRIGGER trg_audit_no_update BEFORE UPDATE ON audit_log
BEGIN
  SELECT RAISE(ABORT, 'audit_log is append-only');
END;
CREATE TRIGGER trg_audit_no_delete BEFORE DELETE ON audit_log
BEGIN
  SELECT RAISE(ABORT, 'audit_log is append-only');
END;

-- 15) 持久化四级暂停表（严格 GLOB 范围校验 + 不可逆版本递增）
CREATE TABLE pauses (
  pause_id         TEXT    PRIMARY KEY,
  scope_type       TEXT    NOT NULL CHECK (scope_type IN ('GLOBAL','ACCOUNT','STRATEGY','BOOK')),
  scope_key        TEXT    NOT NULL,
  kind             TEXT    NOT NULL CHECK (kind IN ('MANUAL','SHUTDOWN','EMERGENCY')),
  pause_ver        INTEGER NOT NULL DEFAULT 1 CHECK (pause_ver >= 1),
  state            TEXT    NOT NULL CHECK (state IN ('ACTIVE','RELEASED')),
  reason           TEXT    NOT NULL CHECK (length(trim(reason)) > 0),
  created_audit_id INTEGER NOT NULL REFERENCES audit_log(audit_id),
  verify_audit_id  INTEGER REFERENCES audit_log(audit_id),
  created_us       INTEGER NOT NULL,
  released_us      INTEGER,
  CHECK (
    (state = 'ACTIVE' AND released_us IS NULL)
    OR (state = 'RELEASED' AND released_us IS NOT NULL AND released_us >= created_us)
  )
) WITHOUT ROWID;
CREATE UNIQUE INDEX ux_pauses_active_scope_kind ON pauses(scope_type, scope_key, kind) WHERE state = 'ACTIVE';
CREATE INDEX ix_pauses_active ON pauses(state, scope_key) WHERE state = 'ACTIVE';

CREATE TRIGGER trg_pauses_scope_ins BEFORE INSERT ON pauses
BEGIN
  SELECT CASE
    WHEN NEW.scope_type = 'GLOBAL' AND NEW.scope_key != 'GLOBAL'
      THEN RAISE(ABORT, 'invalid GLOBAL scope_key')
    WHEN NEW.scope_type = 'ACCOUNT' AND (NEW.scope_key NOT GLOB 'ACCOUNT:?*' OR NEW.scope_key GLOB 'ACCOUNT:*:*')
      THEN RAISE(ABORT, 'invalid ACCOUNT scope_key')
    WHEN NEW.scope_type = 'STRATEGY' AND (NEW.scope_key NOT GLOB 'STRATEGY:?*' OR NEW.scope_key GLOB 'STRATEGY:*:*')
      THEN RAISE(ABORT, 'invalid STRATEGY scope_key')
    WHEN NEW.scope_type = 'BOOK' AND (NEW.scope_key NOT GLOB 'BOOK:?*:?*' OR NEW.scope_key GLOB 'BOOK:*:*:*')
      THEN RAISE(ABORT, 'invalid BOOK scope_key')
  END;
END;

CREATE TRIGGER trg_pauses_immutable BEFORE UPDATE ON pauses
BEGIN
  SELECT CASE
    WHEN OLD.state = 'RELEASED'
      THEN RAISE(ABORT, 'released pause is terminal')
    WHEN NEW.scope_type != OLD.scope_type OR NEW.scope_key != OLD.scope_key OR NEW.kind != OLD.kind
      OR NEW.created_audit_id != OLD.created_audit_id OR NEW.created_us != OLD.created_us
      THEN RAISE(ABORT, 'immutable pause columns cannot change')
    WHEN NEW.pause_ver <= OLD.pause_ver
      THEN RAISE(ABORT, 'pause_ver must strictly increase')
  END;
END;

-- 16) 长动作状态表（启动事务将上次遗留未完成行置 INTERRUPTED，不自动续做）
CREATE TABLE long_operations (
  operation_id    TEXT    PRIMARY KEY,
  request_key     TEXT    NOT NULL UNIQUE REFERENCES audit_log(request_key),
  action          TEXT    NOT NULL,
  strategy_id     TEXT    REFERENCES strategies(strategy_id),
  scope_key       TEXT    NOT NULL,
  boot_seq        INTEGER NOT NULL CHECK (boot_seq >= 1),
  phase           TEXT    NOT NULL,
  state           TEXT    NOT NULL CHECK (state IN (
                      'ACCEPTED','RUNNING','SUCCEEDED','FAILED','TIMED_OUT','INTERRUPTED'
                  )),
  reason          TEXT,
  accept_audit_id INTEGER NOT NULL REFERENCES audit_log(audit_id),
  finish_audit_id INTEGER REFERENCES audit_log(audit_id),
  created_us      INTEGER NOT NULL,
  updated_us      INTEGER NOT NULL,
  finished_us     INTEGER,
  CHECK (
    (state IN ('ACCEPTED','RUNNING') AND finished_us IS NULL)
    OR (state IN ('SUCCEEDED','FAILED','TIMED_OUT','INTERRUPTED') AND finished_us IS NOT NULL AND finished_us >= created_us)
  )
) WITHOUT ROWID;
CREATE UNIQUE INDEX ux_long_ops_one_active_strat ON long_operations(strategy_id)
       WHERE strategy_id IS NOT NULL AND state IN ('ACCEPTED','RUNNING');
CREATE UNIQUE INDEX ux_long_ops_one_active_shutdown ON long_operations(action)
       WHERE action = 'shutdown' AND state IN ('ACCEPTED','RUNNING');

PRAGMA user_version = 1;
