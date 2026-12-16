# 05 · 数据中台、旁路对账、告警与同构仿真（`qp_data` / `qp_monitor` / `qp_broker_sim`）

> 依赖红线：全仓唯一允许直接 `import qmt_gateway` 的包是 `qp_broker_qmt`。`qp_data`、`qp_monitor`、`qp_broker_sim` 均只依赖 `qp_contracts`，由 `qp_cli` 按进程角色完成依赖注入。

## 1. 六边形装配总览

```mermaid
flowchart TB
  subgraph EXEC_PROC["qp-exec (根进程 · 唯一写者 · 仅解 secrets[exec])"]
    ACTOR["Account Actor × 账户<br/>(Router / 预占 / ExecAlgo / Journal)"]
    REFC["RefCache (qp_exec.ref)<br/>唯一 REFERENCE 交易参考权威源"]
    RECON["Reconciler (qp_monitor 包 · 受 R1 约束)<br/>越权捕获 + 双源比对 + 可卖侵占去重"]
    ALERT["有界告警线程 (纯 stdlib HTTP)<br/>满队丢低级别, 绝不阻塞 Actor"]

    REFC -->|"本地不可变快照 (0 RPC)"| ACTOR
    ACTOR -->|"LedgerReadPort (进程内一致读)"| RECON
    RECON -->|"ExecControlPort.freeze (仅关门, 禁解冻)"| ACTOR
    ACTOR --> ALERT
    RECON -->|"qpm 存活与核验健康状态"| ALERT
  end

  subgraph DATA_PROC["子进程 qp-data (继承 qp-exec Job · 仅解 secrets[data] · 无独立管理口)"]
    TF_AD["qp_data.sources.tickflow<br/>(SIGNAL 主源, extra: tickflow)"]
    QPD_AD["QmtMarketDataSource<br/>(qmt_qpd, 策略参考/历史兜底)"]
    AGG["SourceRouter + 唯一多周期 Bar 聚合与封窗<br/>换源(SOURCE_CHANGED+GAP) / 重连(仅GAP)"]
    FEED["回环 TCP DataFeed + WindowFeed (127.0.0.1)"]
    TF_AD & QPD_AD --> AGG --> FEED
  end

  HOST["策略宿主子进程 × N (qp_data.client 轻量订阅端)"]
  GW["qmt-gateway (qpx / qpm / qpd 三身份)"]
  TF_EXT["TickFlow 外部行情 API (永只作 SIGNAL)"]
  EXT_ALERT["Webhook 告警 + 机外死人开关心跳 (30s)<br/>(检测 qp-exec 卡死 / qpm 失活 / 断电断网)"]

  GW -->|"qpx (交易 + qp-exec 参考)"| ACTOR & REFC
  GW -->|"qpm (独立只读 observe_all)"| RECON
  GW -->|"qpd (只读 allow_download)"| QPD_AD
  TF_EXT --> TF_AD
  FEED -->|"仅数据与 DataStatusEvent"| HOST
  DATA_PROC -. "stdio 1Hz 健康帧 (自带 sampled_us)" .-> EXEC_PROC
  EXEC_PROC -. "重启换端口时发 feed_changed 控制帧" .-> HOST
  ALERT --> EXT_ALERT

  subgraph SIM_BOX["离线回测 / G3 (单进程内存回环, 零常驻服务)"]
    SIM_FLOW["qp_exec + SimBrokerPort (qp_broker_sim) + HistoricalFeed + SimClock + loopback.shuttle"]
  end
```

- **交易面与信号面彻底解耦**：qp-exec 的交易参考报价、合约与日历直接由进程内 `RefCache` 经交易网关获取（03 §5），`qp-data` 与 TickFlow 崩溃绝不阻塞 qp-exec 定价或挂单执行。
- **包与进程解耦**：`qp-monitor` 保持独立包，受 R1 机械约束只能访问 `qp_contracts` 端口；M1 装配进 `qp-exec` 同进程运行；若实测发生 GIL/事件循环争用，仅改 `qp_cli` 装配即可拆回子进程，契约零修改。

## 2. `qp_data`：多源信号分流与回环 TCP `DataFeed`

`qp_data` 分为四个子包：`qp_data.client`（轻量订阅端，R6 禁重依赖，供策略宿主使用）、`qp_data.service`（`SourceRouter` + 唯一 Bar 聚合器 + 回环 TCP 服务器，由 qp-exec 派生为子进程 `qp data run`）、`qp_data.sources.<name>`（外部 `SIGNAL` 适配器如 `tickflow`，每源一个 extra）与 `qp_data.store`（M2 Parquet/DuckDB 列存）。

### 2.1 `SIGNAL` vs `REFERENCE` 双角色红线

| 角色 / 数据类别 | 唯一可信来源 | 规则与工程依据 |
|---|---|---|
| **qp-exec `REFERENCE`（交易日历、合约、qp-exec 定价/护栏报价）** | 仅 `qp-exec` 内 `RefCache`（交易网关侧） | 外部源在任何里程碑均禁作 `REFERENCE`；适配器自报 `REFERENCE` 启动即拒启 |
| **策略侧参考与历史兜底** | `qmt_qpd`（`qpd-<group>`） | 遵循 Gateway `heavy_concurrency=2` 限流：单次 ≤50 标的，`tick` ≤1 天、分钟线 ≤31 天、日线 ≤3660 天，盘中禁用离线重拉 |
| **`SIGNAL`（历史 K 线、高频实时行情、信号 Bar）** | M1 静态绑定 `tickflow`（或 `qmt_qpd`） | 卸载 QMT heavy gate 与 L1 覆盖缓冲；故障仅发 `STALE`/`GAP`，**绝不冻结账户** |

### 2.2 `src_gen`/`src_seq`、唯一聚合与四步防混料协议

1. **丢帧检测边界**：
   - `tickflow` 若上游提供单调序号则直映 `Quote.(src_gen, src_seq)`，兼检上游丢包与下行丢帧；无原生序号则依赖心跳与时间戳间隔；
   - `qmt_qpd` 因 SDK `gen.quotes` 为 per-symbol 最新值合并缓冲，本地 `(src_gen, src_seq)` 仅检下行丢帧与旧 `src_gen` 迟到，上游断流靠 `Quote.stale`、重连 `src_gen += 1` 与 `exch_ts_ms` 间隔；
   - `Bar` 回调按 `TradingCalendar` 交易窗口连续性 + `src_gen` 单调性检缺口，丢弃旧 `src_gen` 并标 `GAP`。
2. **唯一多周期 Bar 聚合、封窗与防混料**：
   - `qp_data.service` 是全平台唯一分钟与跨周期 Bar 聚合点（策略严禁自行合 Bar）；窗口严格按 `qp_contracts.rules.bar_windows`（A 股 09:30–11:30、13:00–15:00 时段起点锚定；M1 开放 `5m` 48 窗与 `60m` 4 窗；普通窗 `[start, end)`、11:30/15:00 尾窗 `[start, end]`，过滤 `stale=True` 与非交易时段），同一窗口只允许来自单一 `(source, src_gen)`；
   - **封窗与缺失结论**：有上游真实完整性证明（尾窗须覆盖到 `T` 本身）按 `WATERMARK` 封窗，否则一律在固定截止 `T + allowed_lateness`（`allowed_lateness > 0`，确保 `released_us > T`）按 `DEADLINE` 封窗（11:30/15:00 无下笔行情照常按钟封窗）；每个 `(周期, 标的)` 恰出一根真实 `Bar(final=True)` 或一条显式 `Missing`（`SUSPENDED` / `NO_TRADE` / `NO_DATA` / `GAP` / `PARTIAL_START`，绝不填 0 或昨收）；每个封窗批次编单调 `feed_seq` 并随批次与心跳发送 `delivered_upto` 供宿主冻结回调快照，拉取请求携带 `(feed_instance, visible_seq)`；
   - **换源 vs 同源重连统一口径**：① 截断旧窗口并重置累计 `volume`/`amount_e4` 差分基线；② 被打断的各周期窗口（含包含该区间的 `60m`）均标 `complete = False`（不混入新来源数据）；③ **换供应商**（数据源名变更）先于受影响闭合回调发 `SOURCE_CHANGED` + `GAP` 且切换后首根 bar 标 `source_changed = True`；**同源重连**（数据源名不变、`src_gen += 1`）**只发 `GAP`，不发 `SOURCE_CHANGED`**；④ `BarBatch`/`TickBatch` 携带逐行 `sources`、`derivations`（`NATIVE | AGGREGATED | STORE`）、`segments` 与 `gaps`，`require_single_source = True` 跨源直接报错。

### 2.3 `qp-data` 子进程控制、无独立管理管道与 `feed_changed`

- **控制通道**：`qp-data` 不暴露独立管理端口，经与父进程 `qp-exec` 的 stdio 控制通道上报 `ready{feed_addr, run_id}` 及 1 Hz 健康帧（自带 `qp-data` 自身 `sampled_us`、各源 `sources[]` 水位证明能力/按封窗方式计数/迟到条数与分页订阅者指标，qp-exec 原样转存供 `runtime_info` 与 `data_subscribers` 展示）。
- **换源与重启**：M1 `SIGNAL` 数据集静态绑定单一源；换源 = 改配置 + 经 `qp-ctl` 发 `data_restart(run_id)` 让 qp-exec 重启 `qp-data` 子进程（不连带 qp-exec）。重启后 qp-exec 通过 `qp-link` 有序控制帧 `feed_changed{addr, instance}` 通知全部策略宿主切换到新实例（以 **`instance` 变化**为准，即便端口复用亦丢弃旧实例迟到数据、重新订阅 `WindowFeed`、重置累计基线并向策略发 `GAP`，数据源变更另发 `SOURCE_CHANGED`）。
- **M1 vs M2**：M1 用本机回环 TCP（`127.0.0.1`）+ 按需缓存 + 静态单源；M2 增加 `qp_data.store`（原始不复权 Parquet + 独立除权因子表 + DuckDB 动态复权）、ZMQ PUB/SUB 实时总线与带 `failback_stable_ms` 的优先级自动主备切换。

## 3. `qp_monitor`：进程内独立对账器与机外死人开关

### 3.1 独立 `qpm` 会话、限额调度与三层异常检测

`qp_monitor` 仅接收 `MonitorEventPort`（绑定独立 `qpm-<execution_group>` 会话与独立 `seq_store`）、`LedgerReadPort` 与 `ExecControlPort`（仅 `freeze`），绝不触碰 Actor 内部状态，且每事件循环拍按上限消费 `qpm` 回调并让出，异常被捕获隔离绝不取消写者。

校准至 Gateway 事实：外部手工单存 `broker_orders_external`，未关联外部成交不进入北向 `trade` 流（`visibility()` 标明 `external_orders=PARTIAL, unlinked_fills=HIDDEN_IN_STREAM`），`qpx` 绝不代撤外部单。

1. **越权北向身份即时捕获**：`qpm` 收到 `owner != qpx-<execution_group>` 的委托或成交事件，立即触发 P0 越权异常并冻结账户。
2. **双源周期比对（同进程 ≠ 同时点）**：即便同进程，柜台观测仍存在滞后，比对前必须核对水位、在途与 `Observed.freshness`：
   - **可卖侵占去重公式**：`phys.available_qty` 已扣柜台冻结（含本身份已报卖单），因此**只能与 `reservations.covered_by_broker_obs == 0` 的未覆盖卖出预占 $r^{\text{uncovered}}$ 比较**；仅当 `phys.available_qty < sum(r_uncovered)` 或 `phys.total_qty < sum(book.total_qty) + unalloc.total_qty` 时判 `SELLABLE_ENCROACHED`，杜绝重复计数误冻；
   - 同步检测 `EXTERNAL_DIFF`、`FORCED_LIQUIDATION`、`UNEXPLAINED_DEBT`。
3. **冻结联动**：发现异常立即在进程内经 `ExecControlPort.freeze(scope, reason, evidence)` 投递 Actor 邮箱，先挡新单并在 Actor 事务持久化 `resync_barriers(reason='monitor_freeze', state='MANUAL_HOLD')` 与 `external_anomaly_audit` 后才算冻结完成；解冻只能由运维在柜台核实后经 CLI 附证据执行（04 §5）。

### 3.2 有界告警线程、Webhook 与机外死人开关心跳

M1 不部署独立指标服务器与告警套件，改由 `qp-exec` 内的**独立有界告警线程**（纯 stdlib HTTP，失败只记日志、满队丢低级别并计数，绝不阻塞 Actor）承担两项任务：
1. **事件 Webhook**：向配置的外部机器人/接收端发送脱敏告警（`UNKNOWN` 立即与 30s/60s 升级、屏障与外部差额、A/B 档 `FEE_OVERFLOW`、子进程崩溃、`qp-web` 断连超 60s、`RebootPending` 等）。
2. **机外死人开关心跳（防假绿）**：周期（默认 30s）向能检测“心跳缺失”的机外监控服务发送心跳。**心跳负载与发送条件必须同时检验**：① 主事件循环心跳新鲜（`loop_lag` 未卡死）；② 各 Account Actor 邮箱有进展；③ `qpm` 对账器会话存活、覆盖正常且最近一次成功核验未超阈。若 `qpm` 对账失活，立即停止发送正常心跳（或发降级态）、关闭相关账户新单门并告警。任何断电、断网、Windows 更新重启或 qp-exec 卡死都会触发机外超时报警，覆盖面严格大于本机独立 monitor 进程。

## 4. `qp_broker_sim`：全链路同构仿真与 G3 故障矩阵

### 4.1 实盘 / 回测共享矩阵

| 层级 | 离线回测 / G3（M1） | 实时纸面（M2） | 实盘（M1） | 共享同一份代码 |
|---|---|---|---|:-:|
| 策略 wheel + `qp_contracts` + qp-exec `qp_exec`（Router/Actor/预占/`ExecAlgo`/撤单/WAL/Ledger） | 相同 | 相同 | 相同 | **是** |
| `Clock` / `DataFeed` / `BrokerPort` / `qp-link` 传输 | `SimClock` / `HistoricalFeed` / `SimBrokerPort` / `loopback.shuttle` | `SystemClock` / `LiveFeed` / `SimBrokerPort` / 继承 stdio | `SystemClock` / `LiveFeed` / `QmtBrokerPort` / 继承 stdio | 替换 |

### 4.2 `SimClock` 四条确定性规则
所有归档报告记录 `(strategy_id, code_ver, params_hash, plan_hash, session_template_ver, calendar_ver, delay_model, data_snapshot_id, source, derivation, sim_cfg_hash, seed)`：
1. **同时间戳 5 步事件序**：`(1) 发布此刻可见行情与已封窗口 → (2) 已挂委托撮合与成交回报 → (3) 定时器与 ExecAlgo 唤醒（只产生计划事件，不直接执行策略）→ (4) 策略宿主串行回调与新目标提交（同刻固定序：on_data_status → on_target_status → on_schedule(按 id) → on_bar_close(按组内最短周期分钟数、再按组 id)，且回调内拉取严格受冻结快照 visible_seq 约束，按到达记录或合成延迟 bar_end_us + allowed_lateness 排定）→ (5) qp-exec 新发单与撤单入队`；同层按 `(account_id, strategy_id, book_id, symbol, cid)` 字典序打破平局。
2. **下单前 Bar 不可食与多周期不重算流动性**：时刻 $t$ 提交的委托只能与 `bar_start_us >= t + order_latency_us` 的新 Bar 撮合（不能食刚触发它的 5m 或包含同一区间的 60m）；5m 与 60m 是同一批成交的两种视图，撮合只使用基础执行行情与共享成交量池，多订 60m 不多吃流动性。
3. **同 Bar 多策略共享成交量池**：竞争同一根 Bar 时按到达优先 → 价格优先 → `cid` 字典序共享 `max_participation_bp * bar.volume` 上限。
4. **市场硬约束与缺口停撮**：遇 `Bar.complete == False`/停牌/缺口停撮；落实涨跌停、T+1/T+0、与预占一致的向上取整 `FeeSchedule` 及 **1.9s 撤单传播延迟 / `DEFERRED`**。纸面撮合不替代 E1 小额柜台核验。

### 4.3 G3 必测故障注入与断言矩阵（8 组 + 双跑等价）
1. **`Unknown` 双分支**（服务端已落单丢 ACK vs 实际未落单）：立即 `FROZEN`、不释占不解锁、不换 `cid` 重下；
2. **`ResyncFact` 与断连风暴**：立即冻结、静默双扫、证据不足保持 `MANUAL_HOLD`；
3. **先终态后成交明细 & 状态回退/复活**：卖侧取负去重不早释，按 `version` 覆盖；
4. **双策略同账户同名 book（经 `qp-ctl` 全生命周期）**：新建→登记→激活→启动→提交目标→切代→停止（含晚到成交、停止 A 不撤 B、未知单停 `VERIFY`、父子回调乱序交错、旧页陈旧 `run_id`/旧代 `target_id` 被拒）；
5. **跨账户反向互锁**：并发反向目标经 `symbol_direction_locks` 拦截直至原单及 `UNKNOWN` 终态核验；
6. **低速撤单桶（`cancels_per_min=30`, `burst=1`）与 3:1 WDRR**：P3 不死锁，P1 ≥25% 有界服务，`E_RISK_CANCEL_RATE` 稳定 `cancel_key` 重试不重复扣 book 配额；
7. **下单前 Bar 不可食 & B1–B5 崩溃重启**（含立即单片单次提交 B2 窗口）：重启旧目标 `ABORTED{EXEC_RESTART}`、旧单清完、`last_run` 不自启；
8. **多源切源防混拼 & `RefCache` 独占**：切源同发 `SOURCE_CHANGED + GAP` 不冻账户，`complete=False` 与 `require_single_source=True` 校验，`RefCache` 失效阻塞发单不回退外源。
- **M1 同构验收**：固定输入双跑离线仿真，规范化意图序列（`StrategyTarget → TargetAck → OrderIntent/OrderRequest`）与期末各账本表快照逐条相等；实时纸面与 `qp replay` 逐输入回放归 M2。
