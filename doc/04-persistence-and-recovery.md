# 04 持久化存储、会话写栅栏与故障恢复设计

> 适用仓库：`quant-platform`（`qp_exec.journal` 与 `qp_broker_qmt` 恢复桥接层）  
> 依赖边界：SQLite WAL 持久层仅用 Python 标准库 `sqlite3` 与系统文件锁；恢复语义严格校准至 `qmt-gateway` `main@28ec12d`（`sdk/{client,cursor,seqstore,types}.py`、`core/{oms,reconciler}.py`、`domain/state_machine.py`、`northbound/{events,rpc,policy}.py`、`storage/repos.py`）。

---

## 1. SQLite WAL 工程规范与生命周期锁

沿用 `qmt-gateway/storage/db.py` 已验证的单写入者架构：
1. **进程互斥文件锁**：`qp l2 run` 打开数据库前必须获取 `<exec_db>.lock`（POSIX `fcntl.flock(LOCK_EX|LOCK_NB)` / Windows `msvcrt.locking(LK_NBLCK)`）及进程内锁登记表，阻断同机双活写入。仅支持本地文件系统（禁止 NFS/网络盘）。
2. **连接 PRAGMA**：
   ```sql
   PRAGMA journal_mode = WAL;
   PRAGMA synchronous  = FULL;
   PRAGMA foreign_keys = ON;
   PRAGMA busy_timeout = 5000;
   PRAGMA temp_store   = MEMORY;
   ```
3. **两阶段 `UnitOfWork`**：所有写操作在单个短 SQLite 事务内完成（事务内严禁任何 `await` 或网络 I/O）；仅当 `COMMIT` 成功后依次触发 `after_commit_state`（更新内存投影）与 `after_commit_io`（发起网络发送）。任何 `sqlite3.Error` 或 `OSError` 立即将所有账户门控置 `FROZEN`（fail-closed）并告警。
4. **身份强绑定**：`exec_meta` 持久化 `gateway_id`、`exec_identity`（即 `qpx-<execution_group>`）、`schema_version` 与 `current_trading_day`；启动握手验签后若 `hello_ack.gateway_id != exec_meta.gateway_id` 直接终止启动。

---

## 2. SQLite WAL 完整 Schema（`PRAGMA user_version = 1`）

### 2.1 与 `02-contracts-and-link.md` 的 1:1 概念/字段映射表

| `qp_contracts`（02 权威契约） | `qp_exec` DDL 列 / 表 | 语义与 Gateway 对应 |
|---|---|---|
| `ExecDomain(broker_id, gateway_id, identity)` | `(broker_id, gateway_id, exec_identity)` | `cid` 唯一性、订单版本比较、流游标仅在同一执行域（及同一 epoch）内有效 |
| `StrategyTarget.book` / `OrderIntent.book` | 统一持久列名 `book_id` | 所有 book 归因键均含 `(strategy_id, book_id)` |
| `StrategyTarget` 原件（`payload`, `payload_sha256`, `resolved_exec`, `orig_ack`, `recv_us`, `abs_deadline_us`, `state`, `state_ver`） | `strategy_targets` + `book_versions(generation, last_target_id)` + 唯一活动索引 `ux_targets_book_active` | 支持 `REJECTED`（含 `E_NOT_READY`/非法 TTL/无法解析 `exec`）无阻塞落盘；非 `REJECTED` 强约束 `resolved_exec`、`ttl_ms >= 1000`、`abs_deadline_us` |
| `OrderIntent.cid` / `CancelRequest.cancel_key` | `outbound_orders.cid` / `outbound_cancels.cancel_key` | 分别对应 Gateway `client_order_id` / `client_cancel_id`；由 `cid_counters` 跨日单调永不重置分配 |
| `OrderIntent.(group, biz, profile_id, algo_name, conn_gen, reservation_id, abs_deadline_us, dispatch_state)` | `outbound_orders` 同名列 + `reservations(reservation_id)` | `dispatch_state` 六态逐字一致：`PREPARED`/`DISPATCHING`/`UNKNOWN`/`ACKED`/`TERMINAL`/`ABORTED_BEFORE_SEND` |
| `conn_gen = "<l2_boot_id>:<n>"` | **实时租约仅存内存**（不落独立会话表，重启换 `l2_boot_id` 自动作废）；`outbound_orders.conn_gen` 仅作意图创建时的**审计与复核快照列** | 区分内存态实时租约与意图持久快照，零矛盾 |
| `StreamCoord(domain, session_gen, account_id, epoch?, segment, seq, pseq)` | `event_inbox` + `stream_watermarks` + `replay_done_marks` | `ReplayDoneFact` 独立落 `replay_done_marks` 不撞收件箱主键；水位分列 `last_applied_seq`/`replay_head_seq`/`resync_next_seq`/`verified_seq` |
| `order_key` / `trade_key` | `ux_outbound_gw_uid_{epoch,seg}` / `ux_applied_trade_nat` | `epoch=NULL`（M1）下以 `segment` 约束订单键，以 `(broker_id, gateway_id, exec_identity, account_id, trading_day, exchange, broker_trade_id, broker_order_id)` 约束成交自然键 |
| `target_status`（原 `exec_progress`） | `strategy_targets.(state, state_ver)` + `book_versions.book_ver` | 目标状态切换与 `book_ver` 同事务原子提交 |

- **M1 禁用 `link_outbox`**：对齐 `00` §5.1 与 `02` §7.4/§7.8，M1 `qp-link/1` 不做回报重放，M1 Schema **不创建、不写入、不启用 `link_outbox`**（排入 M2）。

### 2.2 可执行 SQLite WAL DDL

```sql
-- qp_exec SQLite WAL Schema (M1)   PRAGMA user_version = 1;

-- 0) 元数据与身份绑定（boot_seq 为持久化单调启动序号，每次 L2 启动在初始化事务原子加一）
CREATE TABLE exec_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
) WITHOUT ROWID;
-- 必备键: broker_id, gateway_id, exec_identity (qpx-<execution_group>), boot_seq (单调整数字符串), current_trading_day, schema_version

-- 1) 策略注册与精确激活代次（实时 conn_gen 租约仅存内存不落独立会话表，重启自动作废）
CREATE TABLE strategy_generations (
  strategy_id   TEXT    NOT NULL,
  generation    INTEGER NOT NULL CHECK (generation >= 1),
  code_ver      TEXT    NOT NULL,
  params_hash   TEXT    NOT NULL,
  state         TEXT    NOT NULL CHECK (state IN ('REGISTERED','ACTIVE','RETIRED')),
  registered_us INTEGER NOT NULL,
  promoted_us   INTEGER,
  PRIMARY KEY (strategy_id, generation)
) WITHOUT ROWID;

CREATE TABLE strategy_active_gen (
  strategy_id       TEXT    PRIMARY KEY,
  active_generation INTEGER NOT NULL,
  updated_us        INTEGER NOT NULL,
  FOREIGN KEY (strategy_id, active_generation) REFERENCES strategy_generations(strategy_id, generation)
) WITHOUT ROWID;

-- 2) Book 版本表（直接含 generation 与 last_target_id，严格对齐 02 §4.4；切代次同事务置 generation=G+1, last_target_id=0, active_target_id=NULL, book_ver+=1）
CREATE TABLE book_versions (
  strategy_id      TEXT    NOT NULL,
  book_id          TEXT    NOT NULL,
  book_ver         INTEGER NOT NULL DEFAULT 0 CHECK (book_ver >= 0), -- 跨代次单调递增不重置
  generation       INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1),
  last_target_id   INTEGER NOT NULL DEFAULT 0 CHECK (last_target_id >= 0), -- 当前代次内受理+拒绝最大 target_id；切代次重置为 0
  active_target_id INTEGER,
  updated_us       INTEGER NOT NULL,
  PRIMARY KEY (strategy_id, book_id)
) WITHOUT ROWID;

-- 3) L3 逻辑目标原件表（支持 REJECTED / E_NOT_READY / 非法 TTL / 不可解析 profile 原件落盘；非 REJECTED 强校验）
CREATE TABLE strategy_targets (
  strategy_id          TEXT    NOT NULL,
  book_id              TEXT    NOT NULL,
  generation           INTEGER NOT NULL,
  target_id            INTEGER NOT NULL CHECK (target_id >= 1),
  mode                 TEXT    NOT NULL, -- REJECTED 时允许记录非法原值；非 REJECTED 限 FULL/DELTA
  payload              TEXT    NOT NULL, -- 原始请求的规范 msgspec JSON（exec 保留原样）
  payload_sha256       TEXT    NOT NULL, -- 对原始请求规范载荷求 SHA-256；配置变更后重发仍命中幂等返原 ACK
  resolved_exec        TEXT,             -- 首次受理冻结的完整 ExecProfile JSON；仅 REJECTED 允许 NULL
  asof_us              INTEGER NOT NULL,
  recv_us              INTEGER NOT NULL, -- L2 首次接收时刻，同键重放不刷新
  ttl_ms               INTEGER NOT NULL, -- REJECTED 允许记录非法原值（如 <=0 或 <1000）
  not_after_us         INTEGER,
  abs_deadline_us      INTEGER,          -- REJECTED 允许 NULL；非 REJECTED 必填
  state                TEXT    NOT NULL CHECK (state IN (
                           'ACCEPTED','WORKING','REJECTED','DONE','EXPIRED','SUPERSEDED','WITHDRAWN','ABORTED'
                       )),
  state_ver            INTEGER NOT NULL DEFAULT 1 CHECK (state_ver >= 1),
  abort_or_reject_code TEXT,
  orig_ack             TEXT    NOT NULL, -- 首次确认/拒绝的完整 TargetAck JSON（含 book_ver），同键重放原样返回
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

-- 注：link_outbox（按 strategy_id 单调 evt_seq 的持久 HI 回报出箱）在 M1 明确禁用，排入 M2（02 §7.8）。

-- 4) 固定 actor_no 登记与跨日不重置单调 cid/cancel_key 分配器（对齐 02 §5.1）
CREATE TABLE actor_registry (
  account_id TEXT    PRIMARY KEY,
  actor_no   INTEGER NOT NULL UNIQUE CHECK (actor_no >= 1) -- 终身不变，下线不回收
) WITHOUT ROWID;

CREATE TABLE cid_counters (
  broker_id     TEXT    NOT NULL,
  gateway_id    TEXT    NOT NULL,
  exec_identity TEXT    NOT NULL,
  account_id    TEXT    NOT NULL REFERENCES actor_registry(account_id),
  last_seq      INTEGER NOT NULL DEFAULT 0 CHECK (last_seq >= 0), -- 跨日不重置，永不复用
  PRIMARY KEY (broker_id, gateway_id, exec_identity, account_id)
) WITHOUT ROWID;

-- 5) 预占记录表（OrderIntent.reservation_id 实体，持久化观测证据、CREDIT 专款与合约通配/精确联锁）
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
  reserved_slo_cash_e4  INTEGER NOT NULL DEFAULT 0 CHECK (reserved_slo_cash_e4 >= 0), -- M2 融券卖出余款专款独立可计量占用
  credit_debt_kind      TEXT    CHECK (credit_debt_kind IS NULL OR credit_debt_kind IN ('FIN','SLO')),
  credit_compact_id     TEXT,   -- M2 精确合约号或 '*' 通配锁（'*' 与同账户同 debt_kind 一切锁互斥）
  credit_envelope_json  TEXT,   -- M2 共享购买力/维持担保比例最坏叠加证据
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

-- 6) 母单与发单防重表（全量使用 book_id；活动索引含 symbol；兼容 LIMIT/市价/RETURN_STOCK/DIRECT_REPAY）
CREATE TABLE parent_orders (
  parent_id         TEXT    PRIMARY KEY,
  account_id        TEXT    NOT NULL,
  strategy_id       TEXT    NOT NULL, -- M1 唯一归属；M2 合单可记 'MERGED' 并查 slice_allocations
  book_id           TEXT    NOT NULL,
  trading_day       TEXT    NOT NULL,
  symbol            TEXT,   -- DIRECT_REPAY 可为专用还款代码或 NULL
  biz               TEXT    NOT NULL,
  profile_id        TEXT    NOT NULL,
  params_canonical  TEXT    NOT NULL,
  merge_key         TEXT    NOT NULL, -- (account_id,symbol,biz,profile_id,params_canonical,urgency,price_guard_mode,max_quote_age_ms)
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
  exec_identity           TEXT    NOT NULL, -- qpx-<execution_group>
  cid                     TEXT    NOT NULL, -- Gateway client_order_id，执行域内永不复用
  broker_id               TEXT    NOT NULL,
  gateway_id              TEXT    NOT NULL,
  segment                 INTEGER NOT NULL DEFAULT 0 CHECK (segment >= 0), -- 支撑 M1 epoch=NULL 时的规范订单键
  epoch                   TEXT,             -- Gateway seq_epoch；仅可证明时非 NULL
  broker_session_gen      TEXT    NOT NULL, -- 发起时绑定的 SessionToken.session_gen，格式 "<boot_seq>:<n>"（持久化单调 boot_seq）
  conn_gen                TEXT    NOT NULL, -- 意图创建时的内存租约快照（仅审计与发单前复核）
  account_id              TEXT    NOT NULL,
  account_type            TEXT    NOT NULL CHECK (account_type IN ('STOCK','CREDIT')),
  strategy_id             TEXT    NOT NULL,
  book_id                 TEXT    NOT NULL,
  generation              INTEGER NOT NULL,
  target_id               INTEGER NOT NULL,
  profile_id              TEXT    NOT NULL,
  algo_name               TEXT    NOT NULL,
  trading_day             TEXT    NOT NULL,
  symbol                  TEXT,             -- 交易/RETURN_STOCK 为标准 Symbol；DIRECT_REPAY 可为专用代码或 NULL
  biz_group               TEXT    NOT NULL, -- 对应 OrderIntent.group
  biz                     TEXT    NOT NULL,
  price_type              TEXT    NOT NULL,
  price_e4                INTEGER,          -- LIMIT 必填正整数；市价按 mapping 矩阵可 NULL；RETURN_STOCK/DIRECT_REPAY 为 NULL
  protect_price_e4        INTEGER,          -- 仅支持保护价的市价类型按 mapping 矩阵填写，其余 NULL
  qty                     INTEGER CHECK (qty IS NULL OR qty > 0),          -- DIRECT_REPAY 为 NULL
  amount_e4               INTEGER CHECK (amount_e4 IS NULL OR amount_e4 > 0), -- 仅 DIRECT_REPAY 非 NULL
  ref_price_e4            INTEGER,
  ref_gen                 INTEGER,          -- 定价所用 REFERENCE ref_quote.ref_gen（DISPATCHING 前复核未重置）
  canonical_params_json   TEXT    NOT NULL, -- 不可变发单原参数快照
  req_fingerprint         TEXT    NOT NULL,
  tags_json               TEXT,
  abs_deadline_us         INTEGER NOT NULL,
  reservation_id          INTEGER NOT NULL REFERENCES reservations(reservation_id),
  dispatch_state          TEXT    NOT NULL CHECK (dispatch_state IN (
                              'PREPARED','DISPATCHING','UNKNOWN','ACKED','TERMINAL','ABORTED_BEFORE_SEND'
                          )),
  is_closed               INTEGER NOT NULL DEFAULT 0 CHECK (is_closed IN (0,1)),
  gateway_order_uid       TEXT,             -- 统一 TEXT 编码（QMT 整数 uid 转为十进制字符串，兼容非 QMT 券商）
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
       WHERE gateway_order_uid IS NOT NULL AND epoch IS NOT NULL; -- 已知非空 epoch 独立唯一键
CREATE UNIQUE INDEX ux_outbound_gw_uid_seg   ON outbound_orders(broker_id, gateway_id, exec_identity, segment, account_id, gateway_order_uid)
       WHERE gateway_order_uid IS NOT NULL AND epoch IS NULL;     -- 仅限 epoch IS NULL（M1）路径，绝不与不同非空 epoch 同段碰撞
CREATE INDEX ix_outbound_open ON outbound_orders(account_id, strategy_id, book_id, symbol, is_closed)
       WHERE is_closed = 0;

-- 7) 同主体跨账户反向在途原子互锁表（PREPARED 同事务登记，终态核验后删除；含 UNKNOWN）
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

-- 8) 切片不可变分账归属表（键含 strategy_id + book_id + generation + target_id）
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

-- 9) 撤单防重表（强制 gateway_cancel_uid 反向唯一；单委托含 NOT_SENT_RETRY 至多 1 条未决 attempt；含掉 ACK 暂存表）
CREATE TABLE outbound_cancels (
  local_cancel_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  local_order_id      INTEGER NOT NULL REFERENCES outbound_orders(local_order_id),
  broker_id           TEXT    NOT NULL,
  gateway_id          TEXT    NOT NULL,
  exec_identity       TEXT    NOT NULL,
  account_id          TEXT    NOT NULL,
  segment             INTEGER NOT NULL DEFAULT 0 CHECK (segment >= 0),
  epoch               TEXT,
  cancel_key          TEXT    NOT NULL, -- Gateway client_cancel_id
  attempt_no          INTEGER NOT NULL CHECK (attempt_no >= 1),
  priority_tier       INTEGER NOT NULL CHECK (priority_tier IN (0,1,2,3)),
  state               TEXT    NOT NULL CHECK (state IN (
                          'QUEUED','SENT','NOT_SENT_RETRY','UNKNOWN','DONE','FAILED','NOT_SENT_FINAL'
                      )),
  gateway_cancel_uid  INTEGER,          -- Gateway AckPayload.cancel.cancel_uid 反向唯一绑定列
  latest_cancel_state TEXT,
  created_us          INTEGER NOT NULL,
  updated_us          INTEGER NOT NULL
);
CREATE UNIQUE INDEX ux_cancel_key        ON outbound_cancels(broker_id, gateway_id, exec_identity, cancel_key);
CREATE UNIQUE INDEX ux_cancel_attempt    ON outbound_cancels(local_order_id, attempt_no);
CREATE UNIQUE INDEX ux_cancel_gw_uid     ON outbound_cancels(broker_id, gateway_id, exec_identity, account_id, segment, gateway_cancel_uid)
       WHERE gateway_cancel_uid IS NOT NULL;
CREATE UNIQUE INDEX ux_cancel_one_active ON outbound_cancels(local_order_id)
       WHERE state IN ('QUEUED','SENT','NOT_SENT_RETRY','UNKNOWN'); -- 限流退避 NOT_SENT_RETRY 亦受唯一未决保护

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

-- 10) 流坐标与分列水位 + 独立 ReplayDoneFact 标记表（带启动前缀的 session_key 跨重启不复用）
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
  baseline_id        TEXT,   -- 人工关闭账户屏障时指向 manual_baselines(baseline_id)
  updated_us         INTEGER NOT NULL,
  PRIMARY KEY (broker_id, gateway_id, exec_identity, account_id, segment)
) WITHOUT ROWID;

CREATE TABLE replay_done_marks (
  broker_id          TEXT    NOT NULL,
  gateway_id         TEXT    NOT NULL,
  exec_identity      TEXT    NOT NULL,
  account_id         TEXT    NOT NULL,
  segment            INTEGER NOT NULL CHECK (segment >= 0),
  broker_session_gen TEXT    NOT NULL, -- 格式 "<boot_seq>:<n>"（持久化单调 boot_seq），跨 L2 重启永不复用
  epoch              TEXT,
  start_cursor_seq   INTEGER NOT NULL CHECK (start_cursor_seq >= 0),
  cursor_seq         INTEGER NOT NULL CHECK (cursor_seq >= 0),
  trusted_origin     INTEGER NOT NULL CHECK (trusted_origin IN (0,1)), -- 仅 1 才允许推进 verified_seq
  recorded_us        INTEGER NOT NULL,
  PRIMARY KEY (broker_id, gateway_id, exec_identity, account_id, segment, broker_session_gen)
) WITHOUT ROWID;

-- 11) 幂等事件收件箱（order_uid/trade_uid/broker_session_gen 统一 TEXT；仅存严格有序线协议事件）
CREATE TABLE event_inbox (
  broker_id          TEXT    NOT NULL,
  gateway_id         TEXT    NOT NULL,
  exec_identity      TEXT    NOT NULL,
  account_id         TEXT    NOT NULL,
  segment            INTEGER NOT NULL,
  seq                INTEGER NOT NULL,
  pseq               INTEGER,
  broker_session_gen TEXT    NOT NULL, -- 格式 "<boot_seq>:<n>"
  epoch              TEXT,
  fact_type          TEXT    NOT NULL CHECK (fact_type IN ('OrderFact','TradeFact','CancelResultFact','ResyncFact')),
  owner              TEXT,
  order_uid          TEXT,   -- 统一 TEXT 编码
  cancel_uid         INTEGER,
  trade_uid          TEXT,   -- 统一 TEXT 编码
  ts_us              INTEGER NOT NULL,
  payload_json       TEXT    NOT NULL,
  processed_us       INTEGER NOT NULL,
  PRIMARY KEY (broker_id, gateway_id, exec_identity, account_id, segment, seq)
) WITHOUT ROWID;
CREATE INDEX ix_inbox_acc_seg ON event_inbox(account_id, segment, seq);

-- 12) 成交幂等表（严格以自然键唯一约束去重；trade_uid 仅建非唯一普通辅助索引 idx_applied_trade_uid，允许不同 epoch/自然键同 trade_uid）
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
  trade_uid         TEXT,   -- 辅助字段，绝不用于唯一去重
  broker_trade_id   TEXT    NOT NULL,
  broker_order_id   TEXT    NOT NULL,
  gateway_order_uid TEXT,   -- 统一 TEXT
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
       WHERE trade_uid IS NOT NULL; -- 非唯一普通辅助索引，允许不同 epoch / 不同自然键共享相同 trade_uid
CREATE UNIQUE INDEX ux_applied_trade_nat ON applied_trades(broker_id, gateway_id, exec_identity, account_id, trading_day, exchange, broker_trade_id, broker_order_id);

-- 13) 恢复与冻结屏障表 + 人工证据基线映射表 manual_baselines（持久关联 p_e / t_e / baseline_id / covered_seq）
CREATE TABLE resync_barriers (
  barrier_id         INTEGER PRIMARY KEY AUTOINCREMENT,
  broker_id          TEXT    NOT NULL,
  gateway_id         TEXT    NOT NULL,
  exec_identity      TEXT    NOT NULL,
  segment            INTEGER NOT NULL DEFAULT 0,
  epoch              TEXT,
  broker_session_gen TEXT    NOT NULL DEFAULT '', -- 格式 "<boot_seq>:<n>"，启动无会话屏障为空串
  account_id         TEXT    NOT NULL,
  scope_level        TEXT    NOT NULL DEFAULT 'ACCOUNT' CHECK (scope_level IN ('ACCOUNT','SYMBOL')),
  symbol             TEXT,
  reason             TEXT    NOT NULL CHECK (reason IN (
                         'startup','SERVER_RESYNC','VISIBILITY_CHANGED','reconnect_gap','unknown_order','external_diff','monitor_freeze','manual'
                     )),
  next_seq           INTEGER,
  state              TEXT    NOT NULL CHECK (state IN (
                         'OPEN','SCANNED_1','SCANNED_STABLE','VIEW_CHECKED','VERIFIED','MANUAL_HOLD','FAILED'
                     )),
  baseline_id        TEXT,   -- 人工关闭时绑定 manual_baselines(baseline_id)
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
CREATE INDEX ix_barriers_open ON resync_barriers(account_id, scope_level, symbol, state) WHERE state != 'VERIFIED';

CREATE TABLE manual_baselines (
  baseline_id     TEXT    PRIMARY KEY,
  barrier_id      INTEGER NOT NULL REFERENCES resync_barriers(barrier_id),
  broker_id       TEXT    NOT NULL,
  gateway_id      TEXT    NOT NULL,
  exec_identity   TEXT    NOT NULL,
  account_id      TEXT    NOT NULL,
  scope_level     TEXT    NOT NULL CHECK (scope_level IN ('ACCOUNT','SYMBOL')),
  symbol          TEXT,
  segment         INTEGER NOT NULL CHECK (segment >= 0),
  epoch           TEXT,
  t_e             INTEGER NOT NULL, -- 券商导出证据的截取时刻 T_e（微秒时间戳）
  p_e             INTEGER NOT NULL CHECK (p_e >= 0), -- 导入开始时该账户已入账位置 p_e
  covered_seq     INTEGER,          -- ACCOUNT 级必填 max(原 verified_seq, p_e)；SYMBOL 级必须 NULL（禁抬账户水位）
  evidence_sha256 TEXT    NOT NULL,
  evidence_ref    TEXT    NOT NULL,
  operator        TEXT    NOT NULL,
  approved_us     INTEGER NOT NULL,
  CHECK (
    (scope_level = 'ACCOUNT' AND symbol IS NULL AND covered_seq IS NOT NULL AND covered_seq >= p_e)
    OR (scope_level = 'SYMBOL' AND symbol IS NOT NULL AND covered_seq IS NULL)
  )
) WITHOUT ROWID;
CREATE INDEX ix_manual_baselines_acc ON manual_baselines(account_id, scope_level, approved_us);

-- 14) 虚拟子账本与逐笔结算费归属表（全量使用 (account_id, strategy_id, book_id) 键）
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

CREATE TABLE internal_cross_fills (
  cross_id         INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id       TEXT    NOT NULL,
  trading_day      TEXT    NOT NULL,
  symbol           TEXT    NOT NULL,
  buy_strategy_id  TEXT    NOT NULL,
  buy_book_id      TEXT    NOT NULL,
  buy_generation   INTEGER NOT NULL,
  buy_target_id    INTEGER NOT NULL,
  sell_strategy_id TEXT    NOT NULL,
  sell_book_id     TEXT    NOT NULL,
  sell_generation  INTEGER NOT NULL,
  sell_target_id   INTEGER NOT NULL,
  biz_group        TEXT    NOT NULL CHECK (biz_group IN ('STOCK_SPOT','CREDIT_COLLATERAL')),
  qty              INTEGER NOT NULL CHECK (qty > 0),
  cross_px_e4      INTEGER NOT NULL CHECK (cross_px_e4 > 0),
  amount_e4        INTEGER NOT NULL,
  created_us       INTEGER NOT NULL
);

-- 15) UNALLOCATED 外部/期初未归因桶（含两融分标的/合约 SLO 桶）与人工期初基线（含负债）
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

PRAGMA user_version = 1;
```

### 2.3 `StrategyTarget` 幂等落盘、拒绝原件与代次切换规则（限定 `E_FENCED` 绝不推高 `last_target_id`）
入站 `StrategyTarget` 严格按以下顺序处理（帧无法解码/键不合法或 `E_NOT_LEASE_HOLDER` 不落库）：
1. **先查重返回原 ACK**：以 `(strategy_id, book_id, generation, target_id)` 查 `strategy_targets`——命中且 `payload_sha256` 相同直接原样返回 `orig_ack`（不刷新 `recv_us`/`abs_deadline_us`，不受默认 profile 变更影响）；哈希不同返 `E_CONFLICT`；
2. **校验精确代次（`E_FENCED` 绝不推进当前代 `book_versions.last_target_id`！）**：若 `generation != active_generation`（旧代或未来代），仅写入 `strategy_targets(state='REJECTED', abort_or_reject_code='E_FENCED', resolved_exec=NULL, abs_deadline_us=NULL, orig_ack=...)`，**严禁修改当前活跃代的 `book_versions.last_target_id`**；
3. **当前激活代次内校验失败**（`E_NOT_READY`、`E_INVALID_TARGET`、`E_UNSUPPORTED`、非法 `ttl_ms`、不可解析 `exec`、`E_PAUSED` 等）：在同一事务写入 `strategy_targets(state='REJECTED', resolved_exec=NULL, abs_deadline_us=NULL, abort_or_reject_code=code, orig_ack=...)` 并仅针对当前激活代次推进 `book_versions.last_target_id = max(last_target_id, target_id)`（不触动旧活动目标，不违反 `ux_targets_book_active`）；
4. **当前激活代次校验通过**：单事务原子完成：① 补齐固化 `resolved_exec`（含 `profile_id`/`params_canonical`）；② 旧活动目标转 `SUPERSEDED` 且 `state_ver += 1`；③ 写入新 `strategy_targets(state='ACCEPTED', ...)`；④ 递增 `book_versions.book_ver`、更新 `active_target_id` 与 `last_target_id`；
5. **切换代次（`qp strat switch --gen G+1`，与 `00` C7 / `02` §4.4 唯一口径完全一致）**：核验旧代次挂单全终态后的单事务中更新 `strategy_active_gen.active_generation = G+1`、`book_versions.(generation = G+1, last_target_id = 0, active_target_id = NULL, book_ver = book_ver + 1)`——**激活新代次时 `book_versions.last_target_id = 0` 且 `welcome.book.last_target_id = 0`**，此前该代次留下的 `E_FENCED` 审计记录既不影响计数也不改变 `welcome`（若策略碰巧重撞历史审计键，第 1 步先查重仍按同载荷返原 ACK、异载荷返 `E_CONFLICT` 且不推进计数；若某代次编号已达 `INT64_MAX = 2^63 - 1`，由运维切代或更换策略名，绝不回绕）。

### 2.4 `actor_no` 与跨日单调计数器不复用约束（对齐 `02` §5.1）
- `actor_registry.actor_no` 在执行域内与物理 `account_id` 终身绑定，下线不回收；
- `cid` 与 `cancel_key` 共用 `cid_counters(broker_id, gateway_id, exec_identity, account_id).last_seq`，**跨日不重置、永不复用**，与 `PREPARED` 同事务递增；
- **业务库丢失或重建时禁止从头计数**：要么换新执行域（新 `exec_identity`），要么由运维将 `last_seq` 设为 Gateway 中该身份可查最大 seq + 安全余量并经人工对账后启用（Gateway 幂等仅在同一数据库索引存在期间成立，`core/oms.py:487-527`）。

---

## 3. 会话活跃写栅栏（解决 SDK 早于 `LIVE` 可发 RPC 隐患）

### 3.1 源码事实（`qmt-gateway/sdk/client.py:799-825,1753-1848`、`sdk/types.py:47-84`）
1. `GatewayClient` 验签 `hello_ack` 后即置 `gen.usable = True`（早于 `replay_done -> LIVE`），且非回调上下文普通 RPC 在断线时会 `await _wait_session()` 等待下次重连后发出；
2. 公开 `NbEvent` 回调**不携带** `gateway_id`/`seq_epoch` 或握手认证元数据；严禁从异步写的游标文件或 SDK 私有对象猜测。

### 3.2 四层闭环写栅栏（对齐 `02` §§6.1–6.5 与 G-SDK-1 / G-SDK-2）
1. **G-SDK-1 认证会话元数据先于 replay 交付 & `SessionToken` 签发**：
   - `gateway_id` 由配置钉死（传入 SDK `expected_gateway_id`，不符在握手即中止）；
   - `qp_broker_qmt` 在认证会话建立时先交付 `SessionFact(session_gen, state)` 确立会话坐标，**仅当全部账户通过 replay 校验进入 `ClientState.LIVE` 后**，`current_session()` 才返回有效 `SessionToken(domain, session_gen)`；
   - 任何离开 `LIVE` 的 `SessionFact` 立即使 `current_session()` 返回 `None`，并同步关闭该执行域内所有账户的新单门（`FROZEN`）；
   - 按 `02` §6.1 G-SDK-1：若锁定 SDK 未提供公开的按会话排序 `seq_epoch` 认证通知，则 `StreamCoord.epoch` 恒为 `None`（`BrokerCaps.auth_metadata_before_replay = "UNVERIFIED"`），所有 `SERVER_RESYNC` 一律置 `MANUAL_HOLD` 转人工恢复，绝不从游标文件或 SDK 私有对象猜测。
2. **G-SDK-2 活跃连接实例绑定闸门与禁止跨会话发送（应对 `sdk/client.py:839-856,1753-1828`）**：
   - 源码事实：`GatewayClient._end()` 可先标记底层连接结束而公开状态暂未切离 `LIVE`，此时普通 `_call()` 可能选中下一代重连会话发出请求；**单查 `state == LIVE` + `SessionToken` 不足**；
   - **`require_live` 区分新单/C2 与 C1/C3 撤单（对齐 `02` §6.3）**：
     - `BrokerPort.place(req, session=token)` 与 C2 撤单要求 `token == current_session(require_live=True)`（必须 `LIVE`，`authenticated_only=False`）；
     - **C1 紧急撤单与 C3 严格终态查回**均传入 `current_session(require_live=False)`（允许 `authenticated_only=True` 已认证会话，**绝不被默认 `LIVE` 校验拦住**）；
     - 两者均须在第一个挂起点前同步校验 `token` 与底层活跃连接实例 **`conn_instance`** 一致（若底层连接实例已结束或更换，立返 `NotSent`，绝不跨代排队或选中下一代连接）；M1 放行前须由 G4 契约测试实证。
3. **写入 `DISPATCHING` 前 9 项全量原子复核 + 零让出提交（对齐 `02` §§6.4, 7.5）**：
   - Actor 在单 SQLite 事务内一次性复核：① 策略内存租约 `conn_gen`；② `strategy_active_gen.active_generation == target.generation`；③ 当前活动目标为本 `target_id` 且 `state == 'WORKING'`；④ `now_us <= abs_deadline_us`；⑤ 未命中任何 **`GLOBAL` / `ACCOUNT`（账户级，含已知 Gateway `E_RISK_PAUSED`） / `STRATEGY` / `(strategy_id, book_id)` 四级暂停**、账户/标的冻结屏障及 `FEE_OVERFLOW` 新开仓冻结；⑥ `BrokerPort.current_session(require_live=True) == token` 与 `conn_instance`；⑦ 账户门 `OPEN` 且无未闭屏障、无 `UNKNOWN`；⑧ 同主体跨账户 `symbol_direction_locks` 有效无冲突；⑨ **`REFERENCE` 源健康、`ref_gen` 未重置且 `ref_quote` 满足 `max_quote_age_ms * 1000` 与 `not stale`**。任一项不满足立即转为 `ABORTED_BEFORE_SEND` 并释放预占与互锁；全通过才提交 `DISPATCHING`；
   - **零让出 / 让出后全量复核**：`COMMIT DISPATCHING` 到实际入队之间严禁任何 `await` 让出；若实现无法避免让出，入队前必须对上述**全部 9 项**内存状态重新同步复核（漏检任一项不得发单）；撤单走独立栅栏（见 `03` §3.2）；
   - **L2 启动单调递增 `boot_seq` 与自动作废旧目标**：每次进程启动在初始化事务原子递增 `exec_meta.boot_seq`（供 `SessionToken.session_gen = "<boot_seq>:<n>"` 跨重启永不复用），同时生成全新 128 位内存 `l2_boot_id` 自动作废一切旧 `conn_gen` 租约，并将所有历史非终态 `strategy_targets` 置为 `ABORTED`（`abort_or_reject_code='L2_RESTART'`）并终止旧 `parent_orders`。
4. **事件回调原子提交、独立 `ReplayDoneFact` 标记与 4 项 `trusted_origin` 谓词（逐字对齐 `02` §6.1）**：
   - `ReplayDoneFact(coord, account_id, start_cursor_seq, cursor_seq)` **写入独立表 `replay_done_marks`**，主键使用持久化单调启动前缀 **`broker_session_gen = "<boot_seq>:<n>"`（`TEXT`）**，跨 L2 重启永不复用且绝不与 `event_inbox` 业务 `seq` 或重连同水位撞键；始终记录 `stream_watermarks.replay_head_seq = max(replay_head_seq, cursor_seq)`；
   - **仅当同事务同时满足全部 4 项 `trusted_origin` 谓词（与 `02` §6.1 逐项一致；任一失败则 `trusted_origin=0`、`verified_seq` 严格不变）**，才允许推进 `verified_seq = max(verified_seq, cursor_seq)`（`verified_by='REPLAY_DONE'`）：
     1. **同执行域**：标记的 `ExecDomain` 与 `verified_seq` 所属执行域相同；
     2. **同流段且本段无未核销 `ResyncFact`**：`segment` 与 `verified_seq` 所在流段相同，且本流段内没有尚未关闭屏障的 `ResyncFact`；
     3. **可见性严格双假（对齐 `02` §6.1）**：**`current_observe_all == False` 且 `persisted_observe_all == False`**（即当前会话为 `observe_all = False` 且 `stream_watermarks.observe_all = 0`；其中 `persisted_observe_all` 仅在**执行域首次初始化**及 **`VISIBILITY_CHANGED` 屏障事件入账提交事务**两个时点写入，详见 §5.1；若屏障仍处于 `OPEN`，由第 4 谓词独立拦截）；
     4. **起点可信且不在任何屏障中**：`start_cursor_seq <= verified_seq`（会话认证时从公开 `client.cursors` 读取，首次 `EARLIEST` 为 `0`），且该账户不在**任何**未闭屏障中（账户级、标的级、非流式全部计入）。
   - `BrokerEventSink.on_fact(fact)` 回调内以单 SQLite 事务原子写入 `event_inbox`/`replay_done_marks`、`stream_watermarks` 与账本/订单投影后返回 `None`；DB 写入失败立即关闭所有账户交易门并抛错令 SDK `FAILED("handler_error")`。

---

## 4. `UNKNOWN` 立即冻结、收敛规则与订单/撤单投影

### 4.1 `PlaceOutcome` / `CancelOutcome` 白名单分类（对齐 `02` §6.3 与 `core/oms.py:904-958`）
| 结果类型 | 明确条件 | 预占与账户门处置 |
|---|---|---|
| **`Placed{order, duplicate}`** | Gateway 已受理并落单（含风控 Rules 3–10 落库 `order.state=REJECTED`） | `dispatch_state='ACKED'`（终态则 `'TERMINAL'`）；若 `REJECTED` 则释放预占、解方向锁并作废 `cid` |
| **`NotSent{source, phase, code, retryable}`** | **可证明未入队**：`SessionToken` 失效、本地拒入队、编码错、Gateway 落单前拒绝（下单：`E_RISK_PAUSED`/`E_RISK_RATE`/`E_ACCOUNT_NOT_READY`/`E_AGENT_OFFLINE`/`E_AGENT_DEGRADED`/`E_SAFE_MODE`/`E_BUSY`/`E_INVALID_PARAM`/`E_FORBIDDEN`/`E_UNKNOWN_ACCOUNT`；**撤单另含 `E_RISK_CANCEL_RATE`**，因 `oms.py:926` 发生在 `insert_cancel_request` 之前） | 下单置 `ABORTED_BEFORE_SEND`、`is_closed=1` 释放预占与方向锁；撤单遇 `E_RISK_CANCEL_RATE` 保留稳定 `cancel_key` 退避重发 |
| **`Unknown{source, phase, code}`** | 已入队超时、断线、调用取消、回包解码错、服务端 `E_INTERNAL`/`E_PAYLOAD_TOO_LARGE` 及一切不在白名单内的错误 | 下单置 `UNKNOWN`，**保留全部预占与方向锁、严禁换新 `cid` 重下，并立即关闭该账户交易门（`FROZEN`）！** |

- **严禁以 30s 告警阈值作为继续发单的宽限**：`UNKNOWN` 落盘的**同一事务瞬间**即冻结该物理账户一切新单（`resync_barriers(scope_level='ACCOUNT', reason='unknown_order')`）；监控 30s/60s 仅是运维升级阈值。

### 4.2 订单与撤单投影规则（禁用 `rank` 取 max；`cancel_uid → cancel_key` 绑定）
- **订单投影**：严格在同一执行域、同 `epoch`/段与同 `gateway_order_uid` 内按 **`gateway_version` 单调覆盖**（发现同版本内容冲突立即 `FROZEN` 告警；禁用 `OrderState.rank` 取 max；禁止跨 epoch 比较 `order_uid`/`version`）。**仅当**在同执行域/同 `scope` 内收到经 Broker 权威事实（`gateway_state_source == 'BROKER'`，具吸收性，见 `state_machine.py:197,315`）实证的终态 `OrderFact` 且无复活、无同版本冲突时，才置 **`is_closed=1`**；仅 `gateway_state_source == 'GATEWAY'` 的推断终态（可复活为 `ACCEPTED`）或状态复活一律保持 `is_closed=0` 与保守预占并触发对账。
- **`CancelResultFact` 掉 ACK / 终态后 `cancel_uid ↔ cancel_key` 补绑规则（对齐 `02` §6.5 & `core/oms.py:897-958`）**：
  - Gateway `AckPayload.cancel` 只携带 `cancel_uid`（无 `client_cancel_id`）；收到 `CancelAck` 时同事务持久化 `outbound_cancels.gateway_cancel_uid = cancel_uid`（由 `ux_cancel_gw_uid` 强制反向唯一）；
  - 若 `CancelResultFact` 先于绑定到达（`cancel_key is None`），先写入 `pending_cancel_results` 按 `(domain, account_id, segment, cancel_uid)` 暂存；
  - **C3 严格 Broker 实证终态只读查回边界（对齐 `02` §§6.3, 6.5 & `core/oms.py:904,926,929,969`）**：若 `CancelAck` 丢失导致绑定缺失，**仅允许对满足上文 `is_closed == 1` 实证条件的订单**——即同 `ExecDomain`、同 `scope`、同 `account_id`、同 `owner=qpx-<execution_group>`、同 `cid` 内已获 **Broker 权威事实（`state_source == 'BROKER'`）实证终态**且未复活的订单——走 C3（使用 `current_session(require_live=False)`）：同键命中即返原 `cancel_uid` 完成绑定并销账 `pending_cancel_results`；未命中且桶未耗尽时网关返 `E_ORDER_TERMINAL`（无写入），记为“无绑定、已终态”终止重试；遇 `E_RISK_CANCEL_RATE` 按原稳定 `cancel_key` 退避重查且绝不换键。**活动订单、未确认落单的 `UNKNOWN`、仅 `GATEWAY` 推断终态（`state_source == 'GATEWAY'`）及一切未实证终态严禁发 C3**——仅凭发出前前置门把关，证明不足一律禁发 C3，改走 C1/C2 真实撤单或保持屏障，从而确保 `oms.py` 在 C3 路径上绝不写入 `DEFERRED` 撤单记录；
  - 撤单遇 `E_RISK_CANCEL_RATE` 时，行状态置为 **`NOT_SENT_RETRY`**（仍处于 `ux_cancel_one_active` 保护下，禁止同单并发发起第二条撤单 attempt）。

### 4.3 `UNKNOWN` 查证与默认禁重发
- 查单统一按关键字调用 **`BrokerPort.lookup_order(account_id=..., cid=..., trading_days=[...])`**，返回 `OrderLookup(FOUND | NOT_FOUND_IN_SCOPE, scope)`（QMT 为 `SCAN` 分页扫描 Gateway 本地库，非柜台实时查证）；**`NOT_FOUND_IN_SCOPE` 绝不证明未下单**；
- **M1 默认关闭原键 `place` 自动重发**：保持账户冻结与预占，等待事件流补发及静默窗口重复分页核验；无法证明收敛则保持冻结转人工查柜台；
- **可选原键 `place` 幂等重试（M2 显式开关）**：须同时满足 6 项硬前提（同 `ExecDomain` 与已证明同 `epoch`、取自 `canonical_params_json` 不可变、当前 `SessionToken`/`conn_gen`/`active_generation`/账户门全有效、目标未过期、原预占仍在且无人工停机）；换 epoch/owner/清库/过期/停机严禁重放。

---

## 5. `on_resync` 冻结、静默窗口对账收敛与人工关屏障

### 5.1 触发、回调屏障与冻结粒度统一
- 收到 `ResyncFact(coord, next_seq, reason in {SERVER_RESYNC, VISIBILITY_CHANGED})` 时，在 `on_fact` 回调内同事务：① 递增账户 `segment += 1`；② 将 `next_seq` 记入 `stream_watermarks.resync_next_seq`（**独立列，绝不写入 `verified_seq`，绝不视 `next_seq - 1` 为已入账！**）；③ 若 `reason == VISIBILITY_CHANGED`，同事务更新持久化 **`stream_watermarks.observe_all = current_observe_all`**（`persisted_observe_all` 仅在此入账提交事务及执行域首次初始化两个时点写入）；④ 写入 `resync_barriers(scope_level='ACCOUNT', symbol=NULL, state='OPEN', next_seq=next_seq, reason=reason)` 并关闭账户门；⑤ 返回 `None`（禁在回调内 `await wait_ready()`）。
- 收到 `qp_monitor` 经 `ExecControlPort.freeze(scope, reason, evidence)` 触发冻结（或 `UNKNOWN` / `startup` / `manual` 等非流屏障）时，同事务写入 `resync_barriers(scope_level='ACCOUNT'|'SYMBOL', symbol=scope.symbol, reason='monitor_freeze', next_seq=NULL, state='MANUAL_HOLD')`，**重启后持久有效**；新单门精确检查 `scope_level='ACCOUNT' OR symbol=:sym`。
- 凡无法证明同 `epoch` 连续覆盖的 `SERVER_RESYNC` 一律置 `MANUAL_HOLD` 转人工核账，绝不凭比较两个 `seq` 放行。

### 5.2 静默窗口、最终栅栏重验与人工关屏障固化水位
源码校准（`nb_wire.py:458-486`, `northbound/rpc.py:796-826`, `storage/repos.py:742-787`）：`query_orders`/`query_trades` 按 `uid DESC + OFFSET` 分页易漂移；`get_asset`/`get_positions` 受 `min_account_refresh_ms`（默认 1000ms）缓存钳制；**`get_debts` 无观测时间戳、空 `positions`/`debts` 无水位**，等待 1s 或只看本地 `fetched_us` 均不能证明刷新。

恢复协程在 `FROZEN` 期间执行：
1. **双门等待**：等待 `BrokerPort.current_session()` 非 `None`（`LIVE`）且目标账户 `ReadinessFact.readiness == READY`（记录 `state_ver`）。
2. **终止旧目标/旧母单与清理本地残单**：重启恢复按 `02` §4.5 & §7.6 将历史非终态 `strategy_targets` 置 `ABORTED`（`L2_RESTART`）、旧 `parent_orders` 标 `ABORTED`；对 `PREPARED` 标 `ABORTED_BEFORE_SEND` 释占解锁；对 `DISPATCHING`/`UNKNOWN` 进入查证列表；对已知在途单经 P1 撤单核验。
3. **静默期重复完整分页比对**：覆盖当日 + 本地所有未终态单或**“已终态但成交明细未齐（`filled_qty > settled_trade_qty`）”**所在历史交易日，连续两次完整调用 `scan_orders` + `scan_trades`（按 `uid` 去重且 `truncated == False`）直至两次结果一致；推进至 `SCANNED_STABLE`。
4. **单调幂等合并与缺口核验**：订单按 `(domain, epoch/segment, uid, version)` 覆盖（检同版本冲突），成交按含 `exec_identity + exchange` 的双键补入 `applied_trades`，复核无未齐成交明细、无悬决 `UNKNOWN`、无未解释流缺口。
5. **`AccountView` 独立观测证据核验**：拉取 `account_view(account_id=..., max_age_ms=...)`，分别核验 `asset`/`positions`/`debts` 的 `Observed(obs_us, fetched_us, freshness, complete)`（对齐 `BrokerCaps.debts_observed_at`/`empty_list_watermark`）：
   - 仅当 `complete == True` 且 `freshness == 'FRESH'`（不凭 `fetched_us` 冒充刷新）时核对分项持仓、扣除柜台已覆盖冻结的可卖余量、分项现金与 CREDIT 分项债务（绝不使用 CREDIT 不存在的 `frozen_cash`）；
   - 若 `freshness != 'FRESH'`，或 `get_debts`/空列表无法提供覆盖证明，直接置屏障 `MANUAL_HOLD` 保持冻结转人工屏障！
6. **提交 `VERIFIED` 前 5 项原子重验（自动与人工关闭共用，逐字对齐 `02` §6.3）**：在将 `resync_barriers` 置 `VERIFIED` 并重开交易门的**同一 SQLite 事务内**，必须逐项确认与最后一轮稳定扫描**开始时**一致：① 该账户 `event_inbox` 最大 `seq` 与 `segment` 未变化且 Actor 邮箱/队列无待处理输入（无新事件、无新 resync）；② `BrokerPort.current_session(require_live=True)` 的 **`session_gen` 与活跃底层 `conn_instance` 均未更换**；③ `ReadinessFact.readiness == READY` 且 `state_ver` 未变化或降级；④ 该账户无 `DISPATCHING`/`UNKNOWN` 意图且无未决撤单（含 `NOT_SENT_RETRY`）；⑤ 无新未核销异常标记（外部差额、冻结请求、`FEE_OVERFLOW`、`UNKNOWN`）且无待处理冻结请求。任一项变化立即退回扫描起点重做一轮；自动关闭通过后（仅限 `scope_level='ACCOUNT'`），在同事务写入 `verified_by='BARRIER_VERIFIED'` 且 **`verified_seq = MAX(原 verified_seq, evidence_covered_seq)`**（`evidence_covered_seq` 只能取最后一轮稳定扫描**开始时**记录的已入账位置，绝不直接取未经证明的“收件箱最大序号”！）。
7. **人工关闭屏障与 `manual_baselines` 持久映射（对齐 `02` §6.3，严禁单标的关屏障抬账户水位）**：
   - 导入券商终端/对账单证据（携带截取时刻 `T_e`），记录导入开始时已入账位置 `p_e` 并校验 `T_e` 之后到达的所有输入均已入账且与证据核对一致；
   - **单标的屏障（`scope_level='SYMBOL'`）**：`S3-admin` 执行 `qp admin unfreeze --account <acc> --symbol <sym> --evidence <file>`，经第 6 步 5 项重验后写入 `manual_baselines(scope_level='SYMBOL', symbol=:sym, t_e=:T_e, p_e=:p_e, covered_seq=NULL, ...)` 并关闭该标的屏障，**绝不改变账户级 `stream_watermarks.verified_seq`**；
   - **账户级屏障（`scope_level='ACCOUNT'`）**：`S3-admin` 执行 `qp admin barrier close <acc> --evidence <file>`，经第 6 步 5 项重验后写入 `manual_baselines(scope_level='ACCOUNT', symbol=NULL, t_e=:T_e, p_e=:p_e, covered_seq=max(原 verified_seq, p_e), ...)`，同事务置屏障 `VERIFIED`（绑定 `baseline_id`）并将 `stream_watermarks.(verified_seq = covered_seq, verified_by = 'BASELINE', baseline_id = :baseline_id)` 固化；此后若再收到 `seq <= p_e` 的事件，**仅与基线做一致性核对、不再改账**，不一致立即告警并重进屏障。
8. **严禁误开门与强停误验收红线**：绝不凭 `OrderState.is_terminal`、单次 OFFSET 扫描、下单/撤单 `ACK`、`next_seq - 1`、静默等待 1s、心跳恢复、`ClientState.REPLACED` 或进程退出开门或宣告强停完成。

---

## 6. 强停规范与 `qpx-<execution_group>` 身份约束

### 6.1 唯一执行身份与 DB/游标一致性门控
- **固定执行身份**：每个本机 L2 执行组固定使用 `qpx-<execution_group>`，独占账户集、`exec.db` 与 SDK `seq_store_path` 绑定成长；启动校验严防多个逻辑 `account_id` 映射同一券商资金账户。
- **启动时 DB vs `seq_store` 水位核验（DB 为唯一业务事实源，兼容正常 `replay_done` 推进）**：
  - 同执行域、同 `observe_all` 下，若 `seq_store[acc].seq <= stream_watermarks.verified_seq`（含经 `REPLAY_DONE` / `BARRIER_VERIFIED` / `MANUAL_VERIFIED` 合法固化的水位）：允许正常启动与同域重放（`event_inbox` 去重）；
  - 游标文件丢失：以 `BrokerPort.open(..., start="EARLIEST")` + 强制 `resync_barriers(reason='startup')` 走完整静默窗口对账；
  - **`seq_store[acc].seq > stream_watermarks.verified_seq`（含 SDK 写完 `replay_done` 游标而 L2 尚未提交 `ReplayDoneFact` 即崩溃）**：鉴于 Gateway `read_events` 静默裁剪留存期外事件且不返回 `epoch` 或 `retention_low` 覆盖证明（`core/event_bus.py:335-350,410-431`），空 owner 返回页无法区分“真空”与“缺失事件已被裁剪”。**因此该场景一律直接落入 `resync_barriers(scope_level='ACCOUNT', reason='startup', next_seq=NULL, state='MANUAL_HOLD')`，严禁通过 `read_stream` 或静默扫描自动关闭！** `read_stream` 与静默分页结果仅作为提交给运维的辅助证据，必须由 `S3-admin` 凭券商柜台证据执行 `qp admin barrier close` 写入 `manual_baselines` 后方可开门；
  - **业务 DB 丢失或损坏**：**禁止仅靠 `EARLIEST` 重建后自动恢复交易**，必须凭柜台视图、留存期事件与人工 `ledger_opening_baselines` 重建并按 §2.4 切换/提升 `cid` 序号空间。

### 6.2 跨机切换约束（M3+ 预留）
- 不同 `qpx-*` 属于不同 owner（旧单不可见、无撤单权、幂等键不同），**搬游标文件完全无效**；
- 同一 `qpx-<execution_group>` 迁移前须具备外部可验证旧写者撤权/fencing（Gateway `duplicate_session=reject` 不是跨机租约！）、一致 DB/WAL 快照及同水位或更旧游标，任一不一致必须先冻结。

### 6.3 规范强停闭环
Gateway `cancel_on_disconnect`（`northbound/policy.py:121-174`）仅覆盖最后 ACTIVE 会话关闭及宽限期到期，提前重连会取消计时且 `REPLACED`/`superseded`/`server_stop` 不走同一分支，故只能作补充。规范强停固定 4 步：
1. **关新单**：执行 `qp admin pause --scope ...`（紧急情况同步在 Gateway 运维面执行账户/全局 `pause`）；
2. **逐单撤回**：通过 P0 队列对 `qpx-<execution_group>` 全部已知非终态委托逐单发送带稳定 `cancel_key` 的撤单（不用 `cancel_all`）；
3. **静默期双扫核验**：重复完整分页扫描 `scan_orders` + `scan_trades`，核实全部委托进入 `BROKER` 确认终态且无未齐成交明细/晚到成交；
4. **验收红线**：未完成第 3 步前，绝不把进程退出、`REPLACED`、撤单 `ACK` 或 `is_terminal` 视作强停完成。
