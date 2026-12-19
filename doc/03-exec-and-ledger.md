# 03 · 执行中台、下单策略与账本设计（`qp_exec`）

> 适用包：`qp-exec`（导入名 `qp_exec`），仅依赖 `qp_contracts` 与 Python 标准库（`asyncio`、`sqlite3`）。
> 内部分层严格遵守 01 §2 R7：`qp_exec.app` → `qp_exec.link | qp_exec.ctl` → `qp_exec.router` → `qp_exec.actor` → `qp_exec.algo | qp_exec.reserve | qp_exec.ledger | qp_exec.risk | qp_exec.ref` → `qp_exec.journal`。
> 术语与红线对齐 00 §6–§7 与 02。

## 1. 职责定位与分期执行边界

`qp_exec` 是平台唯一的交易写入中台与交易进程树根（`qp exec run`），以统一执行身份 `qpx-<execution_group>` 对接 `BrokerPort`，承担：
1. 接收并校验策略宿主提交的 `StrategyTarget`（含 `ExecProfile`）；
2. 经纯函数 `qp_exec.router.AccountRouter` 将 `(strategy_id, book)` 逻辑目标映射为各物理账户期望子持仓；
3. 在每个物理账户的唯一 `qp_exec.actor.AccountActor` 内串行完成目标 → `OrderBiz` 解析、双层预占（`reserve`）、插件化 `ExecAlgo` 拆单（`algo`）、跨账户反向互锁、P0–P3 撤单调度与守恒分账（`ledger`）；
4. 通过进程内 `qp_exec.ref.RefCache` 直接从交易网关订阅参考报价、合约与日历；
5. 通过 `qp_exec.ctl` 暴露本机 `qp-ctl/1` 控制与只读观测，并作为唯一父进程托管 `qp-data` 与各策略宿主子进程。

| 阶段 | 允许范围 | 明确关闭项（无可达代码路径） |
|---|---|---|
| **M1** | 单机单执行组、多物理账户；STOCK `BUY`/`SELL` 与经柜台实测验证的 CREDIT `COLLATERAL_BUY`/`COLLATERAL_SELL` 限价单（仅 `PriceType.LIMIT`）；固定 `SPLIT` 路由；每策略 1 个固定 `book`（配置随代次管理）；默认 `DirectLimit`（`TwapFixed`/`LimitWithChase` 须过 G3 且在 book 白名单放行） | 全部两融业务（`MARGIN_BUY`/`SHORT_SELL`/`SELL_TO_REPAY`/`BUY_TO_RETURN`/`RETURN_STOCK`/`DIRECT_REPAY`）；共享子单与跨 book 内部划转；越界自动降级；`PRIMARY_FAILOVER` |
| **M2** | 按账户/业务逐项解禁两融（须柜台实测证据）；显式开关下启用现金现货内部划转、完整 `merge_key` 共享子单与越界降级；扩展 `VwapCurve`/`PovDynamic`/`Iceberg` | 跨机多 qp-exec 自动接管（归 M3+） |

**托管账户来源与统一启动接受门**：托管账户只来自 `qp.toml` 的 `[[exec.accounts]]`，qp-exec 运行中不热加载；网页可改的执行配置（`exec.enabled_algos`、按 `account_id` 覆盖的 `capital_cap_e4`、`data.enabled`、仅 sim 的 `[sim]` 项与合约覆盖）存于 `<qp_home>/qp.managed.toml`（06 §4.2）。凡会改变 qp-exec 启动配置的审计变更——`qp account onboard`/`rollback`（`run/onboard_audit.jsonl`）与 exec 作用域的 `qp config apply/revert/rollback`（`run/config_audit.jsonl`）——都从共享的 `run/config.seq` 取单调 `seq`。`qp exec run`（`qp_cli` 启动预检，只读、不取锁、零写入）在以下情况以 `BOOT_REFUSED` 拒绝启动并写 `run/boot_refusal.json`：① 存在 `seq` 高于接受快照 `run/config_accept.json` 水位的变更，或快照尚不存在时有按旧字节规则未接受的无 `seq` 托管/回滚记录（`E_CONFIG_UNACCEPTED`）；② `qp.managed.toml` 的 exec 作用域条目在审计之外被改过（`managed_exec_sha256` ≠ 已接受值，`E_CONFIG_MANAGED_EDITED`）。人工 `qp up --accept-config`（或 `qp config accept [--manual]`；`qp account accept --sha <sha>` 为别名）向 `config_audit.jsonl` 追加带 `seq` 的 `ACCEPT_CONFIG` 并原子更新快照后放行；`[web].config_management = "web_accept"` 时也可在网页接受（06 §4.2）。人工直接编辑 `qp.toml` 不经审计，不受此门影响；两个审计文件只追加，历史记录从不改写。

## 2. `AccountRouter`：多账户路由与 8 级配额检查

`AccountRouter.route(target, ledger_view, ref_view, book_cfg)` 为**纯函数**，实盘与仿真执行完全相同的代码路径。

### 2.1 基于实际持仓 $H$ 的路由不变量（禁迁仓、禁提前取整）

- **1 股精度输出**：Router（含 `weight_to_shares` 向 0 截断）只产出逻辑带符号目标与每账户期望持仓 `desired_qty`（整数股），**不在路由或过零前做申报单位取整**；取整推迟到 Actor Phase A。
- 设某 `(strategy_id, book, symbol)` 各账户已落账实际持仓为 $h_i$（不含在途），目标总仓位为 $T$：
  1. **清仓归零（$T = 0$）或无同向持仓的纯过零**：所有非零持仓账户目标一律置 `0`（M2 混合持仓 `(200, -100) → T=0` 输出 `(0, 0)`，绝不留双向敞口）；反向腿等平仓成交确认后在下轮按新开仓处理；
  2. **非零目标 $T \ne 0$ 两步分流**：
     - **Step A**：将所有与 $T$ 异号（$h_i \cdot T < 0$）的账户目标置 `0`，记剩余同向持仓之和 $H_{\text{rem}} = \sum_{h_i \cdot T > 0} h_i$；
     - **Step B**：算净差量 $\Delta_{\text{rem}} = T - H_{\text{rem}}$：
       - **同向减仓**（$|T| < |H_{\text{rem}}|$，含空头 `(-200, 0) → -100` 及 M2 混合 `(200, -100) → 150` 产出 `(150, 0)`）：仅从剩余同向持仓账户按 $|h_i| / |H_{\text{rem}}|$ 最大余数法扣除，绝不迁仓、绝不让另一账户替卖；
       - **同向增仓/新开**（$|T| > |H_{\text{rem}}|$）：仅对 $\Delta_{\text{rem}}$ 按静态 `SPLIT` `share_e8` 最大余数法分配（同余数按路由声明顺序）；离线、屏障或 `CAPABILITY` 过滤掉的账户份额直接挂起，**绝不重分**。
- **跨账户全局操作配额**：`max_open_orders`、`max_orders_per_min`、`max_cancels_per_min` 按静态分片或单事务原子配额表跨账户强制，**`UNKNOWN` 委托与在途撤单均计入限额**。

### 2.2 8 级配额与风控检查顺序（时间统一 `_us`）

| 级 | 检查项 | 失败语义 |
|---|---|---|
| ① | 四级运维暂停（`GLOBAL` / `ACCOUNT` / `STRATEGY` / `BOOK`） | `E_PAUSED` |
| ② | 写栅栏与时效：内存租约 `conn_gen`、`generation == active_generation`、`now_us < abs_deadline_us`、信号年龄 ≤ `(max_signal_age_ms + skew_tol_ms) * 1000` | `E_NOT_LEASE_HOLDER` / `E_FENCED` / `E_TTL_EXPIRED` / `E_STALE_SIGNAL` |
| ③ | `book.universe` 与 `enabled_biz ∩ BrokerCaps.biz` 能力过滤 | 腿级 `blocked = UNSUPPORTED`（不重分、不降级） |
| ④ | `per-(strategy_id, book)` 软风控：`max_gross_e4`、`max_name_e4`、`max_daily_buy_e4`、`max_orders_per_min`、`max_open_orders`、`max_cancels_per_min` | `E_QUOTA` / `blocked = QUOTA` |
| ⑤ | 账户内 book 静态资金分配 `allocation_e4`（含实占、在途与 `UNKNOWN`） | `E_QUOTA{account_allocation}` |
| ⑥ | 物理账户串行双层预占（现金含 `fee_upper_bound_e4`、T+1/T+0 可卖量、CREDIT 约束） | `blocked = QUOTA` / `T1_UNSELLABLE` |
| ⑦ | `RefCache` 参考事实（`tick_e4`/涨跌停/`suspended`/`lot`）、参考报价新鲜度与 `ref_gen`、价格护栏 `limit_px_e4`、同主体跨账户反向互锁 | `REF_UNAVAILABLE` / `SUSPENDED` / `QUOTE_STALE` / `LIMIT_UP_DOWN` / `INTERLOCK` |
| ⑧ | Gateway 账户硬风控（Rules 1–11 最后防线） | Rules 1–2 → `NotSent`；Rules 3–10 落库 `REJECTED` → 释占、作废 `cid` |

## 3. Per-Account Actor 状态机与单次 `FULL` 提交快路径

### 3.1 四类正交门控

1. **qp-exec 全局连接门**：`BrokerPort.current_session(require_live=True)` 非 `None`（已认证且 `LIVE` 且通过 replay 校验）；
2. **账户交易门（`AccountActorState`）**：`BOOTING → REPLAYING → RECONCILING → READY(新单门 OPEN) / FROZEN(CLOSED) / DRAINING / STOPPED`。凡出现断连、游标缺口、`ResyncFact`、`readiness != READY`、任意 `UNKNOWN`、外部差额或 SQLite 写错，一律立即进 `FROZEN`，禁止一切新单与 P3 改价撤单；
3. **策略会话与代次门**：精确匹配按 `strategy_id` 索引的 `conn_gen` 且 `target.generation == active_generation`；策略宿主断线立即转 `ABORTED{DISCONNECTED}` 并 P1 清理该策略挂单；
4. **目标与委托分离门**：目标终态仅停止派生新切片，不代表在途委托已终态；晚到成交照常按原归属入账。

### 3.2 9 项写前复核、零让出与立即单片单次 `FULL` 提交

写入 `DISPATCHING` 前必须在事务内同步复核全部 **9 项**：
① 策略内存租约 `conn_gen`；② `generation == active_generation`；③ 当前活动目标为本 `target_id` 且状态为 `WORKING`（或快路径同事务受理）；④ `now_us < abs_deadline_us`；⑤ 未命中任何四级暂停、已知 Gateway 暂停、账户/标的冻结屏障及 `FEE_OVERFLOW` 新开仓冻结；⑥ `current_session(require_live=True)` 与底层 `conn_instance` 一致；⑦ 账户交易门 `OPEN`（无未闭屏障、无 `UNKNOWN`）；⑧ 同主体跨账户 `symbol_direction_locks` 有效无反向冲突；⑨ `RefCache` 参考源健康、`ref_gen` 未变、`not ref_quote.stale` 且报价年龄达标。

**立即单片单次 `FULL` 提交快路径（热路径延迟优化）**：
- **适用边界（严格限定）**：同一短事务内可完整受理的新目标、无旧活动单待清理、产生**单张立即可发切片**且 9 项全过：

```mermaid
flowchart TB
  IN["Actor 串行入口 (零让出)<br/>解码 → 查重 → Router → Phase A/B<br/>本地读 RefCache → 预占 + 互锁 + cid"] --> CHK9{"9 项写前复核<br/>(租约/代次/目标/TTL/暂停/会话/<br/>交易门/互锁/RefCache 新鲜与 ref_gen)"}
  CHK9 -->|"任一项失败"| ABORT["标记 ABORTED_BEFORE_SEND<br/>或阻塞 blocked (释占解锁)"]
  CHK9 -->|"全部通过"| FAST{"单张立即可发切片<br/>且无旧活动单待清?"}

  FAST -->|"是: 立即单片快路径 (3→1 FULL)"| TX1["BEGIN IMMEDIATE<br/>写 target+orig_ack · parent · outbound(DISPATCHING)<br/>· reservations · symbol_direction_locks · cid_counters<br/>COMMIT (synchronous=FULL)"]
  TX1 --> RECHK{"重取时钟 + 同步重验<br/>(abs_deadline / 报价年龄 / 活跃 conn_instance)"}
  RECHK -->|"通过 (零 await)"| ENQ["BrokerPort.place(req, session=token)<br/>立即返回 target_ack (不等 Gateway 回包)"]
  RECHK -->|"可证未入队"| ABORT2["提交 ABORTED_BEFORE_SEND 释占"]
  RECHK -->|"存疑 / 提交后崩溃 (B2)"| UNK["转 UNKNOWN: 立即关账户门<br/>保留全部预占与方向锁"]

  FAST -->|"否: 排队片两阶段路径"| TXP["COMMIT (FULL): 落盘 PREPARED<br/>(含预占 · 方向锁 · cid)"]
  TXP --> WAIT["队列/限速/槽位唤醒<br/>再次执行 9 项全量复核"]
  WAIT -->|"通过"| TXD["COMMIT (FULL): PREPARED → DISPATCHING"]
  TXD --> RECHK
```
- **安全边界与退路**：
  - 提交前崩溃：无落盘，策略宿主未获 ACK，重启后以 `FULL` 重建；
  - 提交后、入队前崩溃：库中为 `DISPATCHING`，按 **B2** 不确定发送收敛（不重发、不释占、走屏障核验）；提交后时间复核失败且可证未入队 → 写 `ABORTED_BEFORE_SEND` 释占；存疑 → `UNKNOWN` 立即关账户门；
  - **排队片**（限速/门关/多槽后续片）仍严格走两阶段 `PREPARED → DISPATCHING`；
  - **禁止跨账户同拍合并提交**：防止两 Actor 读同一份提交前方向表各自规划反向单，或在首片让出后连接已换；
  - **落地前提**：须在 W0-07 实盘刷盘测量及 B1–B4 故障注入中全部验证通过；否则退回两阶段切片提交（仍保留目标与切片分离，绝不降 `synchronous=FULL`）。

## 4. Phase A / Phase B 解析与 `ExecAlgo` 插件

### 4.1 Phase A（母单规划，无切片价格依赖）

1. **去重带符号净差量**：对每张关联委托 $o$，未落账成交 $u_o = \max(0, \text{filled} - \text{settled})$，去重活动余量 $w_o = 0$（已终态）否则 $\max(0, \text{qty} - \max(\text{filled}, \text{settled}))$；
   $$\Delta q = q_{\text{desired}} - \Big(q_{\text{settled}} + \sum_{o \in \text{BUY}} (u_o + w_o) - \sum_{o \in \text{SELL}} (u_o + w_o)\Big)$$
2. **先过零、再按申报单位取整**：M1 拒负目标；买单向 0 取整，卖零股仅限全仓清空；
3. **选 `BizGroup` → 显式 `OrderBiz`**（CREDIT 永不依赖别名，不支持即拒，不降级）；
4. **M1 独立母单**：无内部划转、无共享子单（无可达代码路径），每条 `(account_id, strategy_id, book, symbol, biz)` 直接建独立 `ParentOrder` 与 `ExecAlgo` 实例。（M2 仅现金现货支持内部划转，残差按完整 8 元 `merge_key` 合并。）

### 4.2 Phase B（逐片执行）与 M1 三款内置算法

`ExecAlgo`（`qp_contracts.algo`）是纯状态机（无 I/O、无墙钟、只接收 `RefCache` 的 `REFERENCE` 报价），仅输出 `AlgoAction`（`EMIT_SLICE` / `CANCEL_SLICE` / `SCHEDULE_WAKEUP` / `FINISH`），由 Actor 过预占、互锁与 9 项门控后落盘发送。目标传入 `exec` 越界或未放行一律整单拒收（`E_UNSUPPORTED` / `E_INVALID_TARGET`），不自动降级。

| 算法 | 定位 | 关键纪律 |
|---|---|---|
| **`DirectLimit`**（M1 默认） | 单 `(账户, strategy, book, 标的)` 至多 1 张活动单 | 验 `RefCache` 新鲜度，按锚点 ± `offset_ticks * tick_e4` 算价，依 `price_guard_mode`（`CLAMP`/`WAIT`）处理护栏与涨跌停；超 `max_slice_qty` 等上一片终态核实后顺序发下一片 |
| **`TwapFixed`**（G3 + 白名单） | 定时槽位切片 | 换槽撤旧走 P2 等终态与释占后再补发（`catch_up_cap_bp`）；`cancel_unfilled_prev=False` 时先独立验挂单槽位笔数 `≥ 1`，再按股数扣减未承诺量，绝不混取 `min` |
| **`LimitWithChase`**（G3 + 白名单） | 追价挂单（`reprice_interval_ms ≥ 3000`） | 预占按可达最不利买价 `min(limit_px_e4, up_limit_e4)`；偏离触发 P3 撤单，**旧片未达终态、成交未齐、可释放预占未确认前严禁重挂** |

**目标被取代与重启清理**：M1 运行期 `SUPERSEDED` 一律触发 P1（C1）撤旧单，等全部终态与成交落账后才重算新母单；qp-exec 重启将历史非终态目标置 `ABORTED{EXEC_RESTART}`、旧母单置 `ABORTED`，P1 清旧单，不恢复算法进度。具体规则：
- **受理分流**：本 `(账户, strategy, book)` 有“活动工作”（`is_closed = 0` 且未 `ABORTED_BEFORE_SEND` 的委托，或 `settled_trade_qty/settled_trade_amount_e4` 与 `filled_qty/filled_amount_e4` 不精确相等的未落账成交）时，新目标在同一事务内受理（旧活动目标 `SUPERSEDED`）、本 book 从未发出的 `PREPARED` 切片直接 `ABORTED_BEFORE_SEND`（释占解锁，不发撤单）、其他目标的母单置 `CANCELLED` 并退出内存（晚到回报仍按委托的不可变归属入账），其余未关委托逐单 P1 撤单，返回 `SUPERSEDING`；book 干净时走原快路径/排队路径，并顺带替换尚在等待的旧目标（零差量也受理新目标）。intake 以 Actor 的 `book_busy`（有待重规划目标或有活动工作）决定本账户是否参与。
- **待重规划目标**：不改表——持久表示即 `strategy_targets.state = 'ACCEPTED'` 且 `book_versions.(generation, active_target_id)` 指向它；Actor 内存只缓存其 `AccountTargetBatch`，每次先按 `(generation, target_id)`（换代后 `target_id` 可复用）复核 DB，不符即丢弃。
- **重规划**（Actor 定时器入口，`replan_retry_ms` 节流）：本 book 中不属于该目标的委托全部 BROKER 终态且成交全部落账后，先刷新 Actor 状态（经 qp-ctl 解除/新开屏障与暂停无需等 broker 事件），`READY` 且网关未暂停才在单事务内逐腿按绝对期望量重算（自然吸收撤单期间的部分成交；FULL 另为本目标省略的已落账持仓补期望量 0 的腿），切片以 `PREPARED` 落库、由两阶段派发发出（不走快路径），≥1 腿规划即置 `WORKING`；被挡腿（9 项、预占、报价/元数据缺失、规则拒绝）按节流重试，不重复已建母单的腿。
- **目标级 TTL**：待重规划目标到 `abs_deadline_us`（受理时刻 + `ttl_ms`，只用注入时钟）即置 `EXPIRED`（`abort_or_reject_code = 'TTL'`，清 `active_target_id`），此后绝不重规划。
- **P1 去重与稳定键**：同一委托在 P1 队列（含限速退避）中至多一项；补发间隔 `cleanup_retry_ms` 随积压放大；补发沿用该委托最新的 `(cancel_key, attempt_no)`（`CancelState.FAILED` 后为 attempt 2 新键，绝不回退旧键）。
- 重启语义不变：内存待重规划状态随进程丢失，由上述 `ABORTED{EXEC_RESTART}` + P1 清旧单兜底，无新增持久字段或日志事件。

## 5. `RefCache`（`qp_exec.ref`）：qp-exec 直订交易参考事实

- qp-exec 经 `qp_broker_qmt` 在 `qpx` 会话上直接获取**唯一 `REFERENCE` 交易参考源**（日历、合约 `InstrumentMeta`、参考报价 `Quote`），彻底脱离 `qp-data` 与 TickFlow 故障域。
- **订阅集**：覆盖当前持仓、在途委托与活跃策略配置的标的池；容量不足时相关腿阻塞 `REF_UNAVAILABLE`。
- **`ref_gen` 独立于 `conn_instance`**：会话重连、同连接快照刷新、退订再订阅或外层 `stale=True` 时，均递增 `ref_gen` 作废旧价，发单前 9 项复核强制校验 `ref_gen` 未变且新鲜。
- **X1 退路**：若锁定 Gateway 实测 `qpx` 叠加行情订阅拖慢委托 RPC，仅改 `qp_cli` 装配把 `RefCache` 切到第二条只读网关会话（不复登 `qp-data` 的 `qpd` 身份，永不回退 TickFlow）。

## 6. STOCK / CREDIT 双层预占与守恒分账

### 6.1 通用账本铁律
1. **三概念分离**：「券商可观察现金」「物理账户可动用现金」「`(strategy_id, book)` 静态预算」分列核算。
2. **费用上界与两档止损**：仅用 `fee_upper_bound_e4` 预占；分列四字段 + `commission_obs_missing_cnt`；触发 A 档（单片超预占上界 → 冻该账户全部 `OPEN_*`）或 B 档（book 超预算或现金 < 0 → 暂停该 book 新开仓）均持久化生效（02 §2.2）。
3. **先终态后成交明细缓冲**：持仓与现金唯一事实源是 `TradeFact`（自然键去重）；委托终态只释放未成交余量 `qty - max(filled_qty, settled_trade_qty)`，未齐成交对应的冻结绝不提前释放。
4. **保守占用**：`PREPARED`/`DISPATCHING`/`ACKED`/`UNKNOWN` 均保持占用；禁止预支未成交卖单回款；仅 `GATEWAY` 推断终态或状态复活保持保守占用。

### 6.2 STOCK 与 CREDIT 边界
- **STOCK**：买入按最终/最不利切片价 + `fee_upper_bound_e4` 预占并记录 `AccountView` 观测证据（`covered_by_broker_obs` 防双扣与旧快照并发超买）；卖出对 T+1 校验 `yesterday_sellable_qty - reserved_sell_qty` 且不超物理未冻结可卖，日切按交易日历 + 隔夜悬决单 + 券商昨仓重建。
- **CREDIT**：`CreditAsset` 无 `frozen_cash_e4` 且字段均可 `None`（严禁补 0）；各购买力/融资额度共享底层池绝不相加；M1 仅开放经柜台实测的 `COLLATERAL_BUY`/`COLLATERAL_SELL`（期初存在未核实负债须先录 `ledger_opening_baselines` 否则买入 fail-closed 为 `UNSUPPORTED`、卖出不受限；平台目前没有基线录入工具，托管 CREDIT 账户时审批人须勾选此知情确认，见 06 §4.1）；M2 两融开仓与还款联锁（`credit_compact_id='*'` 通配互斥、专款 `reserved_slo_cash_e4` 与双阶段释放）按 04 DDL 预留。

### 6.3 守恒分账
- M1 无共享子单，1 笔 `TradeFact` 100% 归属唯一 `(strategy_id, book, generation, target_id)`；累计超委托量拒写并记 `OVER_ALLOC` 立即冻结账户。
- M2 共享子单按剩余可分额度分配数量、按腿成交金额占比 + 最大余数法（同余按 `(strategy_id, book)` 字典序）严格守恒分摊金额与费用；任一 book 撤回均整单撤清后再重算。

## 7. P0–P3 撤单配额队列（防低速死锁、防 P0 饿死 P1）

每个 `AccountActor` 维护按精确有理数 `0.85 * caps.cancels_per_min / 60` 补充的本地令牌桶（`burst = max(1, int(local_rate * 2))`）：
- **P0 / P1 加权有界轮询（3:1 WDRR）**：两者同时非空时，每连发至多 3 笔 P0 强制服务 1 笔 P1（保证 P1 享 ≥25% 有界服务）；
- **常速账户（`burst >= 2`）**：`reserve_floor = min(burst - 1, max(1, ceil(0.25 * burst)))`；P0/P1 在 `tokens >= 1` 出队，P2/P3 在 P0/P1 空且 `tokens >= reserve_floor + 1` 出队；
- **超低速账户（`burst == 1`）**：`reserve_floor = 0`，每次 P3 消耗后强制礼让 `ceil(1000 / local_rate)` ms 供 P0/P1 抢占，既不死锁也不饿死减险撤单；
- **稳定键纪律**：遇 `E_RISK_CANCEL_RATE` 记 `NOT_SENT_RETRY`，沿用同一 `cancel_key` 退避重发（不重复扣 book 配额、消耗账户出队令牌）；仅收到 `CancelState.FAILED` 后递增 `attempt_no` 换键；自动恢复禁用 `cancel_all`。

| 优先级 | 栅栏 | 场景 | 受 book P2/P3 限额 |
|---|---|---|:-:|
| **P0** | C1 | 强停 / 账户应急清挂单 | 豁免 |
| **P1** | C1 | 减险、策略停机/切代/崩溃清理、目标 TTL 到期、策略宿主断线、旧目标被取代清理 | 豁免 |
| **P2** | C2 | 算法换槽 / 切片过期清理（不卡新单门） | ✔ |
| **P3** | C2 | 算法追价优化撤单（须 `LIVE + READY + 新单门 OPEN`，按 book DRR 轮询） | ✔ |

## 8. `qp_exec.ctl` 控制面与子进程生命周期托管

### 8.1 只读快照与热路径零阻塞
- Actor 每次提交后发布不可变内存快照供 `qp-ctl` 视图读取（单视图版本编码一次缓存字节）；`runtime_info` 由 1 Hz 采样任务汇总并封顶 ≤ 128 KiB；
- 历史分页查询（`activity`, `audit_tail`, `config_blob`, `strategy_generations`）在独立 WAL 只读连接线程（`mode=ro` + `PRAGMA query_only=ON`，有界超时）执行；
- `watch` 慢消费者直接断开，绝不反压 Actor；任何外部进程禁止直开 `exec.db`/WAL。

### 8.2 策略三状态分离、子进程托管与不自动恢复

```mermaid
sequenceDiagram
  participant Client as qp-web / CLI
  participant EXEC as qp-exec (ctl + Actor)
  participant HOST as 旧策略宿主子进程
  participant GW as Gateway (qpx)

  Client->>EXEC: strat_switch / strat_stop / strat_restart (带 ctx + request_key + 精确版本/run_id)
  EXEC-->>Client: ACCEPTED + operation_id (写 audit_log + long_operations)

  rect rgb(254, 249, 195)
    Note over EXEC,HOST: 阶段 1: FENCE (封旧租约 + 旧目标 ABORTED)
    EXEC->>HOST: 封租约 / 终止进程 (非预期退出另走崩溃分支)
  end

  rect rgb(254, 226, 226)
    Note over EXEC,GW: 阶段 2: CANCEL / VERIFY (按归属逐单 P1 撤旧单，不误撤同账户其他策略)
    EXEC->>GW: P1 逐单撤单 (C1 栅栏, 稳定 cancel_key)
    GW-->>EXEC: OrderFact (BROKER 实证终态) + 全部 TradeFact 入账 + 预占核验
  end

  alt strat_stop
    Note over EXEC: cleared=true, desired_state=STOPPED, long_op=SUCCEEDED
  else strat_restart
    alt VERIFY 收敛
      Note over EXEC: SPAWN 新实例 → init/hello/welcome → SUCCEEDED
    else VERIFY 超时或遇 UNKNOWN
      Note over EXEC: FAILED(NOT_CLEARED), 停在 STOPPED, 绝不派生新实例
    end
  else strat_switch (切代 / 首次激活)
    Note over EXEC: 阶段 3: 提交激活的同一个 qp-exec 串行事务内复验<br/>1) 目标代次 REGISTERED + manifest + 期望版本<br/>2) 共享账户分配总额 (含 STOPPED 持仓策略, 不重计本策略旧代)<br/>3) 固定 book 名 + 未清持仓/负债路由不可删
    alt 任一校验不符
      Note over EXEC: E_CONFLICT, 事务回滚不激活, long_op=FAILED
    else 全部通过
      Note over EXEC: 同事务原子激活 (首次建 strategy_active_gen + book_ver=0，无代次 0)<br/>仅原运行态 SPAWN 新代次策略宿主，原停止态不派生
    end
  end
```

- **三状态分离**：`desired_state`（持久 `STOPPED | RUNNING` + `desired_ver`）、`proc_state`（内存 `ABSENT | STARTING | LIVE | STOPPING | EXITED | CRASHED | SWITCHING`）、`cleared`（持久，进程退出 ≠ 旧单已清）。
- **回调实例隔离**：所有子进程派生完成、`hello`、EOF、退出码回调均携带 `(boot_seq, strategy_id, generation, run_id)`，不匹配当前实例一律丢弃；被撤销派生后才起来的迟到进程立即回收。
- **策略操作流程**：
  - `strat_stop`：`FENCE`（置 `STOPPED`、封租约、目标 `ABORTED{DISCONNECTED}`、停进程）→ `CANCEL`（按不可变归属逐单 P1 撤该策略挂单，绝不误撤同账户其他策略）→ `VERIFY`（全达 `BROKER` 终态、成交齐全、预占核验）→ `cleared = true`；
  - `strat_restart`：单一长动作 `FENCE → CANCEL → VERIFY → SPAWN`，`VERIFY` 未收敛以 `FAILED(NOT_CLEARED)` 结束停在 `STOPPED`，绝不派生新实例；
  - `strat_switch`：`FENCE`（封旧会话、旧目标置 `ABORTED{FENCED}`）→ `CANCEL / VERIFY`（逐单 P1 清旧单至 `BROKER` 实证终态、成交入账齐全且预占核验完毕）→ 在**提交激活的同一个 qp-exec 串行事务**内复验目标代次为 `REGISTERED`、环境清单与期望版本（`expected_active_generation`、`expected_book_ver`）、共享账户分配总额（计入其他已激活策略及 `STOPPED` 但仍有持仓/资源的策略，不重复计入本策略旧代次）、固定 `book` 名与未清持仓/负债账户路由不可删（平台配置版本变化时重跑登记校验），任一不符则以 `E_CONFLICT` 结束不激活，通过后同事务原子激活（首次激活原子创建 `strategy_active_gen` 激活行与 `book_ver = 0` 的 book 行，无代次 0）；策略原本在运行则派生新实例，原本停止则不派生；
  - **崩溃不自启**：非预期退出置 `STOPPED(CRASHED(code))`、写审计、发 Webhook 并走 `CANCEL → VERIFY`；
  - **重启不自启**：qp-exec 启动事务把所有 `RUNNING` 策略改为 `STOPPED(PLATFORM_RESTART)` 并记录 `last_run`（仅紧邻 `boot_seq - 1`），由人核验后按清单逐个确认启动；
  - **`qp-data` 子进程**：qp-exec 派生并经 stdio 接收 `ready{feed_addr}` 与 1 Hz 健康帧；崩溃退避重启，换端口后向全部策略宿主发有序 `feed_changed{addr, instance}` 控制帧。
