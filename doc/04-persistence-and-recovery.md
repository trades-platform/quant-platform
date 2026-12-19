# 04 · 持久化存储、会话写栅栏、故障恢复与停机状态机

> 适用模块：`qp_exec.journal` 与 `qp_broker_qmt` 恢复桥接层。
> 依赖边界：SQLite WAL 持久层仅用 Python 标准库 `sqlite3` 与系统文件锁；恢复语义校准至 `qmt-gateway` `main@28ec12d`。

## 1. SQLite WAL 工程规范与生命周期锁

1. **进程互斥文件锁（`<exec_db>.lock`）**：`qp exec run` 开库前必须获取固定本地路径上的独占文件锁——Windows 采用 `CreateFileW(dwShareMode=0)` 或 `msvcrt.locking(LK_NBLCK)` + 进程内锁登记表，POSIX 对等采用 `fcntl.flock(LOCK_EX|LOCK_NB)`。持锁覆盖完整业务生命周期直至全部连接、发单/撤单任务与数据库关闭；仅支持本地文件系统。**严禁按 PID 或 `mtime` 判定“陈旧锁”后自动删锁/替换锁**；拿不到锁一律按 B5 专用退出码拒启。
2. **连接 PRAGMA**：
   ```sql
   PRAGMA journal_mode = WAL;
   PRAGMA synchronous  = FULL;
   PRAGMA foreign_keys = ON;
   PRAGMA busy_timeout = 5000;
   PRAGMA temp_store   = MEMORY;
   ```
3. **两阶段 `UnitOfWork`**：所有写操作在单个短事务（`BEGIN IMMEDIATE`）内完成，事务内严禁 `await` 或网络 I/O；仅 `COMMIT` 成功后依次触发内存投影更新与网络发送。任何 `sqlite3.Error` 或 `OSError` 立即关闭全部账户交易门（`FROZEN`）并告警。
4. **身份强绑定**：`exec_meta` 持久化 `broker_id`、`gateway_id`、`exec_identity`（`qpx-<execution_group>`）、`db_id`、`boot_seq`、`current_trading_day`；握手验签后若 `hello_ack.gateway_id != exec_meta.gateway_id` 立即按 B5 拒启。
5. **只读隔离**：外部进程（含 `qp-web` 与 CLI）**严禁直接打开 `exec.db`/WAL 或 `seq_store`**；一切只读查询经 `qp-ctl/1` 由 qp-exec 从不可变内存快照或内部独立只读连接（`mode=ro` + `PRAGMA query_only=ON`，有界超时）提供。
6. **实盘启动前置条件（fail-closed）**：`env = "live"` 时 `load_config` 要求 `[exec]` 同时配置 `broker_factory`、`reference_factory` 与 `monitor_factory`（不提供关闭监控的选项），`exec.monitor_identity` 以 `qpm-` 开头，`[exec.broker].seq_store`、`[exec.monitor].seq_store` 与 `exec.db` 三者解析后的路径互不相同，内置 QMT 工厂所需的 `url`/`secret` 齐全且秘钥均为 `secret://exec/...` 引用。`qp exec run` 在开库前装配端口：任一工厂导入或校验失败、秘钥不可解（含 `secrets.toml` 缺失）都以 `BOOT_REFUSED`（`run/boot_refusal.json` 的 `E_PORTS` / `E_SECRETS`）拒启，`exec.db` 不被触碰。监控工厂分两阶段：装配时立即校验 `qpm` 会话配置，端口在开库后按 `Journal.boot_seq` 构建。

## 2. 可执行 SQLite WAL Schema（`PRAGMA user_version = 1`）

### 2.1 核心映射约定
- `ExecDomain` → `(broker_id, gateway_id, exec_identity)`；book 归因列统一为 `(strategy_id, book_id)`；
- 实时策略租约 `conn_gen = "<exec_boot_id>:<n>"` 仅存 qp-exec 内存（重启自动作废）；`outbound_orders.conn_gen` 仅作意图创建时的审计与复核快照；
- M1 禁用 `link_outbox`（不建表）；控制面写请求幂等与审计统一落在只追加的 `audit_log`（`request_key UNIQUE`），长动作状态落在 `long_operations`。

### 2.2 完整权威 DDL（`exec_v1.sql`）

```sql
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

-- 4) 策略逻辑目标原件表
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
```

## 3. 四层会话写栅栏与 `ReplayDoneFact`

1. **G-SDK-1 认证元数据先于 replay**：`gateway_id` 由配置钉死；认证建立时先交付 `SessionFact`，仅当全部账户通过 replay 进入 `ClientState.LIVE` 后 `current_session(require_live=True)` 才返回 `SessionToken`；离开 `LIVE` 立即返回 `None` 并关账户门。若 SDK 未提供公开 `seq_epoch` 认证通知，则 `epoch=None`，所有 `SERVER_RESYNC` 一律 `MANUAL_HOLD`。
2. **G-SDK-2 活跃连接实例绑定**：新单与 C2 传 `require_live=True`，C1 紧急撤单与 C3 终态查回传 `require_live=False`；均在首个挂起点前同步校验 `token` 与底层 `conn_instance`，连接已结束或更换立即返回 `NotSent`。
3. **9 项写前复核 + 零让出提交**：见 03 §3.2（含立即单片单次 `FULL` 提交快路径及 B2 崩溃收敛语义）。
4. **独立 `ReplayDoneFact` 标记与 4 项 `trusted_origin` 谓词**：
   - 写入 `replay_done_marks`（主键带持久化 `boot_seq` 前缀的 `broker_session_gen`），绝不与 `event_inbox` 撞键；
   - 仅当同事务同时满足全部 4 项，才推进 `verified_seq = max(verified_seq, cursor_seq)`（`verified_by = 'REPLAY_DONE'`）：① 同 `ExecDomain`；② 同 `segment` 且本段无未闭 `ResyncFact` 屏障；③ 当前认证 `observe_all == False` **且** 持久化 `stream_watermarks.observe_all == 0`（持久化值仅在域初始化与 `VISIBILITY_CHANGED` 入账时写）；④ `start_cursor_seq <= verified_seq` 且账户不在**任何**未闭屏障中。
   - `on_fact` 回调内单事务提交收件箱、水位与投影后才返回 `None` 供 SDK 推进游标；DB 写错立即全账户 `FROZEN` 并抛错中止 SDK。

## 4. `UNKNOWN` 立即冻结、投影与查证

下图总览写前落盘、崩溃注入点（B1–B5）、`UNKNOWN` 立即关门与 `ReplayDoneFact` / `ResyncFact` 恢复屏障闭环：

```mermaid
flowchart TB
  BOOT["qp-exec 启动: 取 exec.db.lock + 验 gateway_id/DB/DPAPI"] --> B5{"B5: 锁冲突 / DB 损 /<br/>身份错配 / 解密失败?"}
  B5 -->|"是"| EXIT_B5["拒绝启动 (B5 专用退出码, 绝不删锁)"]
  B5 -->|"否"| CUR{"比对 seq_store vs<br/>stream_watermarks.verified_seq"}
  CUR -->|"seq_store > verified_seq"| HOLD["resync_barriers(state=MANUAL_HOLD)<br/>立即关账户新单门"]
  CUR -->|"正常 <= verified_seq (含 B4: 回放 + 收件箱去重)"| LIVE["G-SDK-1/2 校验 → 会话 LIVE"]

  subgraph TX_CRASH["发单写前落盘与崩溃点 (B1-B3)"]
    P["B1: 崩于 PREPARED (排队片)<br/>未发 SDK → 重启转 ABORTED_BEFORE_SEND"]
    D["B2: 崩于 DISPATCHING (含快路径)<br/>已落盘未确认入队 → 按 UNKNOWN 收敛"]
    A["B3: Gateway 已落单丢 ACK<br/>同域事件流补发 / 静默双扫核验"]
  end

  LIVE --> TX_CRASH
  TX_CRASH -->|"下单返回 Unknown / B2"| UNK["同事务写 UNKNOWN 屏障 (MANUAL_HOLD)<br/>立即关账户门 · 保预占与方向锁 · 禁换键重下"]

  LIVE -->|"ReplayDoneFact"| RD{"4 项 trusted_origin 谓词全过?<br/>同域/同段无resync/observe_all双假/起点<=verified且无屏障"}
  RD -->|"全过"| ADV["推进 verified_seq (REPLAY_DONE)"]
  RD -->|"任一不成立"| HOLD

  LIVE -->|"ResyncFact (SERVER_RESYNC / VISIBILITY)"| RESYNC["segment += 1 · 记 resync_next_seq (不写 verified_seq)<br/>写 OPEN 屏障并立即关门"]
  RESYNC --> SCAN["等 LIVE+READY → P1 清挂单 → 静默双扫 (订单+成交)<br/>+ AccountView FRESH/complete 核验"]
  SCAN -->|"缺 epoch / 新鲜度不足"| HOLD
  SCAN -->|"稳定通过"| CHK5{"提交 VERIFIED 前 5 项原子重验<br/>(收件箱/会话/READY/无在途与UNKNOWN/无新异常)"}
  CHK5 -->|"任一项变化"| SCAN
  CHK5 -->|"全过"| VER["关闭账户屏障 (VERIFIED)<br/>verified_seq = MAX(原值, evidence_covered_seq)"]

  HOLD -->|"仅 CLI + 本地 --evidence 文件 + 5 项重验"| CLI_CLOSE["barrier-close (账户级固化 BASELINE 水位)<br/>unfreeze (标的级不抬账户水位)"]
```

- **订单投影**：同执行域、同 `epoch`/段、同 `gateway_order_uid` 内按 `gateway_version` 单调覆盖（禁按 `rank` 取 max；同版本内容冲突立即 `FROZEN`）。**仅当**收到 `gateway_state_source == 'BROKER'` 实证终态且无复活时才置 `is_closed = 1`；仅 `GATEWAY` 推断终态保持 `is_closed = 0` 与保守预占。
- **`UNKNOWN` 处置**：落盘同事务即写入 `resync_barriers(scope_level='ACCOUNT', reason='unknown_order', state='MANUAL_HOLD')` 冻结新单，保留全部预占与方向锁；M1 默认不自动原键重发；`lookup_order` 返回 `NOT_FOUND_IN_SCOPE` 绝不证明未下单。
- **`cancel_uid ↔ cancel_key` 补绑**：`CancelResultFact` 先于 `CancelAck` 到达时暂存 `pending_cancel_results`；掉 ACK 后仅对满足 `is_closed == 1` 且 `state_source == 'BROKER'` 的订单走 C3 只读查回（02 §6.2），未实证终态严禁发 C3。

## 5. 恢复屏障、5 项原子重验与人工关屏障

1. **触发**：收到 `ResyncFact` 在 `on_fact` 同事务递增 `segment += 1`、记 `resync_next_seq`（**绝不写入 `verified_seq`**）、写 `resync_barriers(state='OPEN')` 并关门；无法证明同 `epoch` 连续覆盖的 `SERVER_RESYNC` 一律 `MANUAL_HOLD`。各类非流式屏障精确填写 `reason`（`monitor_freeze` / `unknown_order` / `startup` / `external_diff` / `manual`）。
2. **恢复流程**：等 `LIVE + READY` → 终止旧目标与旧母单、P1 清已知挂单 → 静默期连续两次完整分页扫描（`scan_orders` + `scan_trades`，覆盖当日与有未终态或未齐成交的历史日，按 `uid` 去重且 `truncated=False`）一致 → 核验 `AccountView` 中 `asset`/`positions`/`debts` 的 `Observed.freshness == 'FRESH'` 与 `complete == True`（`get_debts` 或空列表无覆盖证明直接 `MANUAL_HOLD`）。
3. **提交 `VERIFIED` 前 5 项原子重验（同事务，自动与人工共用）**：与最后稳定扫描起点相比，① `event_inbox` 最大 `seq` 与 `segment` 未变且 Actor 无待处理输入；② `session_gen` 与活跃 `conn_instance` 未换；③ `readiness == READY` 且 `state_ver` 未变；④ 无 `DISPATCHING`/`UNKNOWN` 且无未决撤单；⑤ 无新异常与待处理冻结请求。任一项变则退回重扫。
4. **人工关屏障（仅 CLI + 本地 `--evidence <file>`）**：
   - `qp ctl unfreeze --barrier-id <id> --state-ver <v> --evidence <file>`（单标的 `SYMBOL`）：写 `manual_baselines(covered_seq=NULL)` 并闭屏障、`state_ver += 1`，**绝不改变账户级 `stream_watermarks.verified_seq`**；
   - `qp ctl barrier-close --barrier-id <id> --state-ver <v> --evidence <file>`（账户级 `ACCOUNT`）：写 `manual_baselines(covered_seq=max(verified_seq, p_e))`、闭屏障、`state_ver += 1` 并固化 `stream_watermarks.(verified_seq=covered_seq, verified_by='BASELINE', baseline_id)`。
5. **启动 DB vs `seq_store` 水位核验**：`seq_store <= verified_seq` 正常；游标丢失以 `EARLIEST` + `startup` 屏障；**`seq_store > verified_seq` 一律直接 `MANUAL_HOLD`**（`read_events` 静默裁剪留存期外事件，不得自动开门）；业务库丢失/损坏禁止空库自动投产。

## 6. 停机状态机与冷启动对照表

H1 与 H2 均**不接受外部异步停机信号**（H2 单 SCM 亦不开放外部停止控制），停机完全由 `qp-exec` 内部按 `boot_seq + shutdown_attempt` 轮次隔离与 Actor 串行提交点驱动：

```mermaid
stateDiagram-v2
  [*] --> ColdStart: qp-exec 启动事务 (boot_seq+1, 所有策略重置 STOPPED 并记 last_run)

  state ColdStart {
    [*] --> CheckPrev: 读取上次 exec_lifecycle_state 与 clean_shutdown
    CheckPrev --> CleanPath: STOPPED_CLEAN 且 clean=1 (保留既有暂停, 按水位核验)
    CheckPrev --> InterruptedPath: STOPPING 且 clean=0 (补全局 SHUTDOWN + 全账户 MANUAL_HOLD)
    CheckPrev --> UncleanPath: 其余异常组合 (补全局 EMERGENCY + 全账户 MANUAL_HOLD)
  }

  ColdStart --> RUNNING: clean=0, shutdown_attempt=0, 未完长动作置 INTERRUPTED

  RUNNING --> DRAINING: shutdown (shutdown_attempt+1, 写全局 SHUTDOWN 暂停, P0 逐单撤单 + 静默双扫)
  DRAINING --> RUNNING: shutdown_abort (匹配当前轮次; 保留 SHUTDOWN 暂停)
  DRAINING --> DRAINING: 过期轮次双扫回调被丢弃 / 允许 freeze 与内部事实

  DRAINING --> STOPPING: 串行提交点复核排空谓词全过 (同事务写核验审计 + STOPPING)
  STOPPING --> STOPPING: 永久拒绝全部写动作 (含 shutdown_abort)
  STOPPING --> STOPPED_CLEAN: 回收子进程 → 关会话 → 写 clean=1 与 exec.status.json → 释锁自停
  STOPPED_CLEAN --> [*]

  RUNNING --> Crashed: 强杀 / 断电 / 崩溃 (clean=0)
  DRAINING --> Crashed: 强杀 / 断电 / 崩溃 (clean=0)
  STOPPING --> Crashed: 停机途中中断 (clean=0)
  Crashed --> [*]
```

1. **发起 `shutdown`（`RUNNING → DRAINING`）**：
   - 同事务写入 `audit_log`、`long_operations(action='shutdown', phase='CANCELLING')`、递增 `exec_meta.shutdown_attempt`、置 `exec_lifecycle_state = 'DRAINING'`，并新建或复用 `ACTIVE` 全局 `pauses(kind='SHUTDOWN')`（复用时 `pause_ver += 1` 且 `verify_audit_id = NULL`）；
   - `DRAINING` 期间外部写只允许针对当前 `shutdown_attempt` 的 `shutdown_abort`（回 `RUNNING`，**保留 `SHUTDOWN` 暂停**）与 `freeze`；内部券商事实照常处理。
2. **排空编排（不持写事务）**：逐单 P0 撤所有已知非终态委托（不用 `cancel_all`）→ 静默窗内两次完整分页扫描（订单+成交），要求全达 `BROKER` 实证终态、无 `UNKNOWN`、无未齐成交、无新异常。
3. **串行提交点（`DRAINING → STOPPING`）**：
   - 回调携带 `(boot_seq, shutdown_attempt)`；与当前轮次不符的过期双扫回调一律丢弃，绝不替新一轮完成停机；
   - 在 Actor 串行事务内一次性复核全部排空谓词（仍在 `DRAINING` 且轮次匹配、会话与 `conn_instance` 未变、Actor 邮箱无待处理输入、全账户零非终态/零 `UNKNOWN`/零未齐成交/零未决撤单/零新异常）；
   - 通过则**同事务原子写入**：系统核验审计 `audit_log(action='shutdown_drain_verified')` → 更新 `pauses.verify_audit_id`（`pause_ver += 1`）→ `exec_meta.exec_lifecycle_state = 'STOPPING'` → `long_operations` 推进阶段。
   - **进入 `STOPPING` 后永久拒绝一切写动作（含 `shutdown_abort`）**。
4. **清洁收尾（`STOPPING → STOPPED_CLEAN`）**：回收 `qp-data` 与策略宿主子进程 → 关闭网关会话 → 最后一个事务写 `exec_meta.(exec_lifecycle_state='STOPPED_CLEAN', clean_shutdown='1')` 与 `long_operations(state='SUCCEEDED')` → 原子更新 `exec.status.json` → 关库释锁 → 进程自停退出。

### 6.1 冷启动转移对照表（开库后、开放任何请求前单个启动事务完成）

三行均原子写入 `boot_seq += 1`、`shutdown_attempt = '0'`、`clean_shutdown = '0'`、`exec_lifecycle_state = 'RUNNING'`，把上次遗留的未完成 `long_operations` 标为 `INTERRUPTED(EXEC_RESTART)`，并把全部 `desired_state = 'RUNNING'` 的策略重置为 `STOPPED(PLATFORM_RESTART)` 并记录 `last_run`（**绝不自动派生任何策略**）：

| 上次退出场景 | `pauses` 转移 | 恢复屏障与 `last_run.prev_exit` |
|---|---|---|
| **正常停机**：`STOPPED_CLEAN` 且 `clean_shutdown='1'` | 保留全部既有 `ACTIVE` 暂停（含 `SHUTDOWN`/`MANUAL`/`EMERGENCY`），不自动解除 | 按 §5 水位核验决定是否进屏障；`prev_exit = 'CLEAN'` |
| **停机途中中断**：`STOPPING` 且 `clean_shutdown='0'` | 保留既有暂停；若缺 `ACTIVE` 全局 `SHUTDOWN` 则同事务补记 `SHUTDOWN` | 全账户置入 `resync_barriers(reason='startup', state='MANUAL_HOLD')` + `cold_start` 审计；`prev_exit = 'UNCLEAN'` |
| **其余所有异常组合**（`RUNNING`/`DRAINED`/缺失/未知字符串等） | 保留既有暂停；若缺 `ACTIVE` 全局 `EMERGENCY` 则同事务补记 `EMERGENCY`（即使已有 `SHUTDOWN` 也补） | 全账户置入 `resync_barriers(reason='startup', state='MANUAL_HOLD')` + `cold_start` 审计；`prev_exit = 'UNCLEAN'` |

- **全新库初始化**：建库事务写入 `boot_seq='0'`、`exec_lifecycle_state='STOPPED_CLEAN'`、`clean_shutdown='1'`、`shutdown_attempt='0'`，使首次启动走正常停机行。
- **解除 `SHUTDOWN`/`EMERGENCY` 暂停（仅 CLI）**：缺有效 `verify_audit_id` 的 `SHUTDOWN` 暂停（如强关机/中断）须先执行 CLI `shutdown_verify` 完成双扫写入核验审计，再以精确 `(pause_id, pause_ver)` 解除；`qp up` 与恢复完成均绝不解除任何暂停。
