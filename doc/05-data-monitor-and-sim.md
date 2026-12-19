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
    AGG["SourceRouter + 唯一七周期 Bar 聚合与封窗<br/>交易日屏障 + 历史层(源头直取复权)<br/>换源(SOURCE_CHANGED+GAP) / 重连(仅GAP)"]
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

`qp_data` 分为四个子包：`qp_data.client`（轻量订阅端，R6 禁重依赖，供策略宿主使用）、`qp_data.service`（`SourceRouter` + 唯一 Bar 聚合器 + 交易日屏障 + 历史层与统一读路径 + 回环 TCP 服务器，由 qp-exec 派生为子进程 `qp data run`）、`qp_data.sources.<name>`（外部 `SIGNAL` 适配器如 `tickflow`，每源一个 extra）与 `qp_data.store`（M1 内存 `LiveDayStore` / `HistoryStore`；M2 Parquet/DuckDB 列存）。

### 2.1 `SIGNAL` vs `REFERENCE` 双角色红线

| 角色 / 数据类别 | 唯一可信来源 | 规则与工程依据 |
|---|---|---|
| **qp-exec `REFERENCE`（交易日历、合约、qp-exec 定价/护栏报价）** | 仅 `qp-exec` 内 `RefCache`（交易网关侧） | 外部源在任何里程碑均禁作 `REFERENCE`；适配器自报 `REFERENCE` 启动即拒启 |
| **策略侧参考与历史兜底** | `qmt_qpd`（`qpd-<group>`） | 遵循 Gateway `heavy_concurrency=2` 限流：单次 ≤50 标的，`tick` ≤1 天、分钟线 ≤31 天、日线 ≤3660 天，盘中禁用离线重拉 |
| **`SIGNAL`（历史 K 线、高频实时行情、信号 Bar）** | M1 静态绑定 `tickflow`（或 `qmt_qpd`，`[data] source = "qmt"`，独立身份 `qpd-data-<group>`，见 §2.7） | 卸载 QMT heavy gate 与 L1 覆盖缓冲；故障仅发 `STALE`/`GAP`，**绝不冻结账户** |

### 2.2 `src_gen`/`src_seq`、唯一聚合与四步防混料协议

1. **丢帧检测边界**：
   - `tickflow` 若上游提供单调序号则直映 `Quote.(src_gen, src_seq)`，兼检上游丢包与下行丢帧；无原生序号则依赖心跳与时间戳间隔；
   - `qmt_qpd` 因 SDK `gen.quotes` 为 per-symbol 最新值合并缓冲，本地 `(src_gen, src_seq)` 仅检下行丢帧与旧 `src_gen` 迟到，上游断流靠 `Quote.stale`、重连 `src_gen += 1` 与 `exch_ts_ms` 间隔；
   - `Bar` 回调按 `TradingCalendar` 交易窗口连续性 + `src_gen` 单调性检缺口，丢弃旧 `src_gen` 并标 `GAP`。
2. **唯一七周期 Bar 聚合、封窗与防混料**：
   - `qp_data.service` 是全平台唯一 Bar 聚合点（策略严禁自行合 Bar）：`BarAggregator` **恒定聚合全部七个周期**（`1m`/`5m`/`15m`/`30m`/`60m`/`120m`/`1d`，不按订阅启停），各周期直接从报价累加、不从 `1m` 上卷，且只处理 `NONE` 原价；窗口严格按 `qp_contracts.rules.bar_windows`（A 股 09:30–11:30、13:00–15:00 时段起点锚定，每标的每天 319 个窗口，见 02 §5；普通窗 `[start, end)`、11:30/15:00 尾窗 `[start, end]`，过滤 `stale=True` 与非交易时段），同一窗口只允许来自单一 `(source, src_gen)`；原生 `on_bar` 按自身周期原样落位，未定稿（`final` 不是 `True`）或边界不属于 `bar_windows` 的一律拒收计数；
   - **封窗与缺失结论**：有上游真实完整性证明（尾窗须覆盖到 `T` 本身）按 `WATERMARK` 封窗，否则一律在固定截止 `T + allowed_lateness`（`allowed_lateness > 0`，确保 `released_us > T`）按 `DEADLINE` 封窗（11:30/15:00 无下笔行情照常按钟封窗）；同一时刻到期的周期（`rules.periods_due_at`）一起封、共占一个 `feed_seq`、切片由短到长；每个 `(周期, 标的)` 恰出一根真实 `Bar(final=True)` 或一条显式 `Missing`（`SUSPENDED` / `NO_TRADE` / `NO_DATA` / `GAP` / `PARTIAL_START`，绝不填 0 或昨收）；每个封窗批次编单调 `feed_seq` 并随批次与心跳发送 `delivered_upto` 供宿主冻结回调快照，拉取请求携带 `(feed_instance, visible_seq)`；
   - **不完整窗口的两条规则**（取并集；只作用于尚未封窗的窗口，已封的不改、不重发）：
     - **规则 A（一个窗口只有一个来源）**：源或 `src_gen` 在窗口内部（数值上 `start < ts < end`，`rules.windows_enclosing`）变化时，窗口截断在变化之前、`complete = False`，不再接收新来源的数据；午休里的变化落在日线内部，所以打断日线；
     - **规则 B（可能丢失成交的区间）**：每个标的维护闭区间 `[lo, hi]`，凡拥有其中某个时段内时刻的窗口都不完整（`rules.windows_touched`）。三种触发：盘中才开始观察 `[当日开盘, 首笔有效报价]`；换源或重连 `[旧来源最后一笔可信报价, 新来源首笔有效报价]`；序号跳号或报价间隔超过 `max_quote_gap_ms` `[上一笔报价, 当前报价]`。首笔报价到来前 `hi = +∞`，期间封窗的窗口都受影响；重建基线的那笔报价只建立基线，它带的累计量不计入任何 bar；只有开盘前就建立的轨迹才以确知的零为基线；
     - **结论**：盘中才开始观察造成的，推送 `Missing(PARTIAL_START)`、不出 bar，`Live(D)` 用同一个 `publish_seq` 记缺口；其余情况，窗口里有打断之前的旧段就产出 `complete = False` 的 bar（不与新来源合并），什么都没有就是 `Missing(GAP)`；
   - **观察按标的记，交易日内粘性**：判定用数据服务对该标的的实际观察起点，不是宿主的订阅时刻，宿主断开重连不重置观察。**接管点**是标的进入行情订阅的时刻（服务启动时已在订阅中的标的即服务启动时刻）；结束时刻不晚于接管点的窗口不归实时层，规则 B 不标它们，由当日前缀提供（§2.5）；
   - **换源 vs 同源重连统一口径**：① 截断旧窗口并重置累计 `volume`/`amount_e4` 差分基线；② 受影响的各周期窗口按规则 A、B 标 `complete = False`（不混入新来源数据）；③ **换供应商**（数据源名变更）先于受影响闭合回调发 `SOURCE_CHANGED` + `GAP` 且切换后首根 bar 标 `source_changed = True`；**同源重连**（数据源名不变、`src_gen += 1`）**只发 `GAP`，不发 `SOURCE_CHANGED`**；④ `BarBatch`/`TickBatch` 携带逐行 `sources`、`derivations`（`NATIVE | AGGREGATED | STORE`）、`segments` 与 `gaps`，`require_single_source = True` 跨源直接报错（只比较来源，同一数据源的原生、聚合与上卷 bar 同批不算混源）。

### 2.3 `qp-data` 子进程控制、无独立管理管道与 `feed_changed`

- **控制通道**：`qp-data` 不暴露独立管理端口，经与父进程 `qp-exec` 的 stdio 控制通道上报 `ready{feed_addr, run_id}` 及 1 Hz 健康帧（自带 `qp-data` 自身 `sampled_us`、各源 `sources[]` 水位证明能力/按封窗方式计数/迟到条数与分页订阅者指标，qp-exec 原样转存供 `runtime_info` 与 `data_subscribers` 展示）。
- **实例身份与帧归属**：qp-exec 每次派生 `qp-data` 都在命令行追加 `--run-id <boot_seq>:<n>`，`qp-data` 在 `ready` 与健康帧中原样上报，`runtime_info.data.run_id` 与 `qp-data` 自报的 `run_id` 因此一致（独立运行时缺省 `<pid>:1`）。健康帧只有在其 `feed_instance` 等于该进程 `ready` 宣告的实例时才归属于它（重启可能复用端口，绝不复用实例）。进程退出后，qp-exec 立即清空最近健康帧，然后才退避重启，旧实例的数据不会出现在新实例名下。健康帧另带可选的固定缓存计数 `cache`（历史行数/上限、摘要数/上限、`Live(D)` 序列数、暂存块数、加载器在途）与 `maint_ops`（本实例可执行的维护操作，缺省为空）；未设置时不上线，帧与旧版逐字节相同。
- **控制帧逐行容错**：qp-exec 的 stdio 解码器逐行处理，单行出错只丢这一行，同一读块里的其余行照常解码。以下情况一律丢弃该行并计入 `stdio_rejected_frames`：非法 UTF-8/JSON、带浮点、已知帧的字段错误、超长（256 KiB；没有换行的超长内容一直丢到下一个换行为止，不在内存里累积）。格式合法但类型未知的帧（来自更新的对端）只跳过，计入 `stdio_unknown_frames`。两个计数都进 `runtime_info.data`，并记警告日志。
- **双向控制通道**：stdout 上的全部帧（`ready`、1 Hz 健康帧、`maint_ack`、`maint_result`）都经唯一的 `StdioControlWriter` 串行写出，一帧一整行，从不交错。stdin 是 qp-exec 下发维护命令的通道（§2.8）：独立读线程手工按换行切行，单行超过 4 KiB 时一直丢到下一个换行（记警告），每行以非阻塞方式交给事件循环，读线程永不阻塞，因此双向管道不会互相卡死；stdin 关闭（EOF）仍然表示父进程要求退出。健康帧的 `maint_ops` 声明本实例可执行的维护操作（`VERIFY`、`PREFETCH`）。
- **换源与重启**：M1 `SIGNAL` 数据集静态绑定单一源；换源 = 改配置 + 经 `qp-ctl` 发 `data_restart(run_id)` 让 qp-exec 重启 `qp-data` 子进程（不连带 qp-exec）。重启后 qp-exec 通过 `qp-link` 有序控制帧 `feed_changed{addr, instance}` 通知全部策略宿主切换到新实例（以 **`instance` 变化**为准，即便端口复用亦丢弃旧实例迟到数据、重新订阅 `WindowFeed`、重置累计基线并向策略发 `GAP`，数据源变更另发 `SOURCE_CHANGED`）。
- **M1 vs M2**：M1 用本机回环 TCP（`127.0.0.1`）+ 内存实时层与历史层（§2.5）+ 静态单源；M2 增加 `qp_data.store` 历史落盘（Parquet + DuckDB，与内存历史层一样只保存数据源给出的价格，平台永不本地计算复权）、ZMQ PUB/SUB 实时总线与带 `failback_stable_ms` 的优先级自动主备切换。

### 2.4 读锚日与交易日屏障

- **读锚日 `D`**（`qp_data.client.protocol.read_anchor_day`，数据服务与客户端共用；不同于 `SessionCalendar.trading_day()`，后者对非交易日仍返回 `None`）：交易所本地日期（UTC+8）是交易日时 `D` 就是这一天（从 00:00 起）；不是交易日时 `D` 是日历里它之前最近的交易日（周末读到的 `D` 是周五，基准也是周五，周一的除权到周一才生效）；日历没有覆盖这一天（早于首日、晚于末日或日历为空）时**没有读锚日**：不切日，不再往旧交易日里聚合，七周期的读请求报 `E_CALENDAR`。
- **`ensure_day(now)`** 幂等，是每个入口的第一步：读请求、报价、原生 bar、订阅、封窗检查、心跳、新连接握手、换源与重连。交易日不等于 `D` 的报价和原生 bar 在路由写健康状态和 `src_gen` **之前**就丢弃并计数。发现 `D` 变了就同步执行 `roll_to(D)`，不等待任何 I/O、不依赖任何上游调用成功：
  1. `BarAggregator.reset_day(D)`：清空当日窗口状态、每个标的的轨迹（累计量基线、序号、时间戳）以及停牌与无成交标记，保留当前绑定的源和尚未消费的 `source_changed` 标记；
  2. 丢弃 `Live(P)` 和 `P` 的当日前缀（`P` 为上一个交易日）；
  3. **无条件清空 `HistoryStore` 中全部 `FRONT` / `FRONT_RATIO` 块及其淘汰摘要**，以及全部锚日核对状态（`NONE` 块与摘要保留），此后任何 `FRONT_RATIO` 读都拿不到以 `P` 为基准的旧缓存，也不会因除权后价格变化误报 `E_HISTORY_CONFLICT`；
  4. 暂存区里属于 `P` 的 `NONE` 块逐块重新校验，通过的转正进 `HistoryStore`，其余丢弃；
  5. 分配 `epoch_seq(D)`：换日和封窗共用唯一的序号分配点，一次分配里原子地记录该序号、推进全局连续水位、对每条现有连接 `mark_sent`，此后新连接握手的基线水位已包含它；随后回收此前的序号索引，计数器本身单调不清零；
  6. 从此刻起按当前行情订阅重新登记各标的的观察起点；盘后、盘前任务到点再启动（§2.5）。
- **代** `generation = (D, 换日次数)`。读请求入口记下代，`visible_seq < epoch_seq(D)` 直接报 `E_SNAPSHOT_EXPIRED`；每次 `await` 恢复之后、以及响应入队之前，**先 `ensure_day`，再比较代**，变了就报 `E_SNAPSHOT_EXPIRED`、不返回数据（等上游等到午夜之后的读就是这样）。换日之后、宿主收到新水位之前派发的回调冻结的是旧序号，同样过期；过期的回调不会被改成读新代。盘后暂存、盘前预热和读穿等异步任务带着代发起，完成时代不符一律丢弃。
- **快照的行情截止 `T(s)`** 只由序号决定：封窗序号取边界的结束时刻，没有窗口的序号（换日）沿用前一个序号的值，实例初始值为 `started_us − allowed_lateness`；从不取读请求到达时的墙钟时间。
- **先水位，后通知**：依赖某个序号的 `RECOVERED`，在这条连接已收到包含该序号的水位之后才发。
- **窗口订阅容量**：订阅入口检查 `len(symbols) × len(periods) ≤ max_window_cells`（超出报 `E_CAPACITY`）；发送时某条连接的帧仍超过 4 MiB，只隔离这一条连接（断开让它重建），该序号不对它记成已交付，其他订阅照常收到。

### 2.5 历史层与统一读路径（源头直取复权）

平台不在 `qp_data` 里计算复权：`NONE` 与 `FRONT_RATIO` 历史都由上游按请求的模式直接给出。`FRONT_RATIO` 在读锚日 `D` 当天的因子恒为 1.0，所以 `D` 当天的原价就是 `D` 基准的等比前复权价，历史段可以与当日原价无缝拼接。

| 空间 | 键 | 内容 | 读路径可见 | 换日时 |
|---|---|---|---|---|
| `Live(D)`（`LiveDayStore`） | `(symbol, period)` | 当日已封窗的 `NONE` bar 和缺口，都带 `publish_seq` | 是，按 `visible_seq` | 整体丢弃 |
| `HistoryStore` | `(source_id, symbol, period, adjust_mode, trading_day)`，前复权块另带 `anchor_day = D` | 交易日早于 `D` 的整日定稿块，写入后不可变 | 是 | `NONE` 保留；`FRONT` / `FRONT_RATIO` 清空 |
| 暂存区 | 同上，只有 `NONE` | 盘后拉到的当天 `NONE` 整日块 | **否** | 校验后转正，或丢弃 |
| 当日前缀 | `(source_id, symbol, period)` | `D` 当天开盘到 `cut` 的 `NONE` 定稿块，记下已取到的截止 | 是，按 `cut` 截取 | 丢弃 |

- **容量**：`history_max_rows`（默认 400 万行）超出时按序列最近访问时间整序列淘汰，先核算再淘汰，放不下就原样不动；被淘汰的块留下 8 字节规范内容摘要（覆盖行、缺口和上卷子块的摘要），以后重新加载的块与摘要不一致报 `E_HISTORY_CONFLICT`。摘要表（`max_digests`，默认 100 万）在一个实例里不淘汰，满了以后不再淘汰任何块，需要腾空间的加载报 `E_CAPACITY`。单次读超过 `max_read_rows`（默认 20 万行）也报 `E_CAPACITY`。
- **准入**：历史段与当日前缀只要周期可得即服务（`E_UNSUPPORTED` 除外）。判断顺序固定：读锚日（`E_CALENDAR`）→ 复权模式门控（`E_ADJUST_UNSUPPORTED`，02 §6.4）→ 周期来源（`E_UNSUPPORTED`）。
- **周期来源**：周期在 `native_bar_periods` 里就直接拉原生的；`rollup_pairs` 里有 `(周期, 子周期)` 且子周期是原生的，就拉同一 `adjust_mode` 的子周期再用 `rules.rollup_bar` 同日汇总（`120m` 与 `1d` 都不跨交易日，同一天内各子 bar 的复权基准相同，汇总精确成立），子 bar 没铺满或不完整的父窗口记缺口；否则 `E_UNSUPPORTED`。上卷只用于历史层。

**统一读路径**（`HistoryService.read`；七个周期的 `bars()` 与 `history()` 走同一个函数，结果由三段在时间上互不重叠的数据拼成）：

1. **历史段**：交易日早于 `D` 的整日块，从 `HistoryStore` 按块取，缺的块带 `adjust_mode` 经加载器读穿（淘汰过的要过摘要比对）。
2. **当日前缀**：`D` 当天结束时刻不晚于 `cut = min(T(s), 该标的接管点)` 的窗口（没进行情订阅的标的接管点按 +∞），从同一数据源的 `NONE` 定稿数据补；`NONE` 与 `FRONT_RATIO` 用同一份。上游给不出 `[开盘, cut]` 整段通过校验的定稿数据就报 `E_HISTORY_UNAVAILABLE`，不返回较短的前缀。收盘后冷启动时 `T(s)` 晚于 15:00，整个读锚日都读得到。
3. **实时段**：`Live(D)` 里 `publish_seq ≤ visible_seq`、且结束时刻晚于 `cut` 的行和缺口，`NONE` 与 `FRONT_RATIO` 都直接拼接。

`history([start, end))` 取 `start ≤ bar_start < end` 的行；`bars(count)` 先取当天，不够再按 `count ÷ 每日窗口数` 估算回看的交易日数逐批向前取历史块，数据源确实没有更早的历史（如新上市）时返回少于 `count` 的行。批次标记 `adjust_mode = 请求模式`，前复权批次带 `anchor_day = D`；`require_single_source` 只比较来源。七周期以外的周期和 `tick` 仍走直通路径，只支持 `NONE`，可见范围用 `T(s)` 栅栏。

**加载器**（`HistoryLoader`，盘后、盘前和读穿共用，是服务里唯一向上游发 `history` 的地方）：相同的 `(source_id, symbol, period, adjust_mode, 区间)` 只发一次、并发请求共享结果；并发上限默认 4，`qmt_qpd` 另受 `HeavyGateGuard` 限流；**只用绑定的 `SIGNAL` 源**，从不使用兜底源；原样透传 `adjust_mode`；分钟线按 ≤ 31 个自然日、日线按 ≤ 3660 天拆页。入库校验任一条不满足就整块拒收，不部分接受：

- 源、标的、周期、`adjust_mode` 与请求一致；列齐全且等长，行按起点严格递增；
- OHLC 全部为正（复权模式报 `E_ADJUST_RANGE`，原价报 `E_BAD_DATA`），成交量与金额非负；每一行都是 `bar_windows(day, period)` 的窗口；
- `final` 必须是布尔值，负责范围内的行必须已定稿（整日块报 `E_BAD_DATA`，当日前缀报 `E_HISTORY_UNAVAILABLE`）；
- 请求失败或答复不完整是“没拿到”（上游其他错误一律映射为 `E_HISTORY_UNAVAILABLE`），不记成空块；
- 负责范围内数据里没有的窗口显式记成缺口，范围外的不碰：整日块负责全天，当日前缀负责结束时刻不晚于 `cut` 的窗口。

**三个时点**（都只影响 `SIGNAL` 侧，不阻塞定点触发、不冻结账户、不触发换源）：

| 时点 | 做什么 | 失败时 |
|---|---|---|
| 当天盘后（15:00 后再等 `post_close_delay`，默认 30 分钟） | 对近 `history_warm_days`（默认 5 个交易日）内读过的 `NONE` 序列，拉当天的 `NONE` 整日块放进暂存区；暂存区对读路径不可见，换日前读当天仍只读 `Live(D)`。不预拉 `FRONT_RATIO` | 跳过，次日读穿 |
| 换日 | §2.4 的屏障 | 屏障本身不会失败 |
| 新交易日盘前（`pre_open_ready_hms`，默认 08:45 起，15:00 前） | 补拉昨夜没转正的 `P` 的 `NONE` 块；数据源支持 `FRONT_RATIO` 时，仅对活跃预热集（近期读过的 `FRONT_RATIO` 序列加配置的 `front_warm_series`）按 `D` 基准直取历史，经锚日守卫后才缓存，不做全市场重拉 | 跳过，盘中按需读穿；`FRONT_RATIO` 读失败报 `E_HISTORY_UNAVAILABLE`，绝不回退旧基准或 `NONE` |

**`FRONT_RATIO` 锚日守卫（只核对、不计算）**：防止上游尚未同步 `D` 的除权、或提前计入未来除权时把错锚数据写进缓存。

- 已收到标的当天首笔有效报价（同源、非 `stale`、`prev_close_e4 > 0`）：取 `FRONT_RATIO` 历史中 `P` 的收盘价（优先日线，否则该周期 `P` 日 15:00 收盘的那根；缓存里没有就向数据源拉 `P` 这一天）与 `Quote.prev_close_e4` 比较。相等则该标的记为已核实，块可以缓存；不等则清空该标的全部 `FRONT` / `FRONT_RATIO` 块与摘要并报 `E_HISTORY_UNAVAILABLE`；暂时取不到 `P` 的收盘价则本次照常返回但不写入缓存。
- 还没有首笔报价：调用只读 `dividend_factors(symbol, D, D)`。`D` 当天有除权，或查询失败，就照常返回但不缓存，等首笔报价再核；没有除权则暂准缓存。
- 首笔报价到达时复核该标的已缓存的前复权块：一致记为已核实；不一致或无法核对就清空该标的全部前复权块，下次读重新加载并核对。

### 2.6 线协议与数据源能力

- **线协议次版本 `DATA_PROTO_MINOR = 1`**：`bars_req` / `history_req` 带 `adjust_mode`（缺省按 `NONE`，五项以外拒绝），`BarBatch` 带 `adjust_mode` 与 `anchor_day`；周期按七周期词表校验。
- **客户端核对回显**：`adjust_mode` 与请求不符，或前复权批次的 `anchor_day` 不等于客户端用自己的日历算出的读锚日，按协议错误（`E_PROTOCOL`）处理，数据不交给策略；`tick` 答复了非 `NONE` 请求同样拒绝。这样即使对端是不认识 `adjust_mode` 的旧服务端，原价也不会被当成等比前复权价。
- **`SourceRouter.dividend_factors`** 是只读直通，不落本地缓存；直通的 `history` 同样按 02 §6.4 门控，回显模式不符报 `E_BAD_DATA`。
- **缓存检视（只读，`inspect_*`）**：DataFeed 另提供五个只读请求，供 qp-web 检视缓存（策略客户端 `qp_data.client` 不暴露它们）。每个请求都必须带 `feed_instance`，与当前实例不符报 `E_INSTANCE_MISMATCH`，缺失报 `E_BAD_REQUEST`；应答 DTO 定义在 `qp_contracts.model.data_inspect`，块摘要一律为 8 字节 `Hex8`；任何应答超过 512 KiB 报 `E_CAPACITY`，不截断。每个成功应答在 DTO 之外另带 `as_of_us`（服务端此刻的时钟读数，`summary.as_of_us` 与之相同）与 `generation{day, rolls}`（读路径的代；换日后 `rolls` 加 1，分页途中它变了即说明跨了交易日，应从头重翻）。
  - `inspect_summary_req` → `summary`：实例（`feed_instance`、`run_id`、读锚日、换日次数、`epoch_seq`、当前序号、`T(s)`）、各源健康与能力、`HistoryStore`（行/摘要/序列/仅剩摘要的序列/块及上限）、`Live(D)`、暂存、当日前缀、锚日守卫计数、加载器并发/在途/上游调用累计、盘后与盘前任务状态。
  - `inspect_series_req{tier: HISTORY|LIVE|STAGING|PREFIX, source_id?, symbol? | symbol_prefix?, period?, adjust_mode?, after?, limit ≤ 200}` → `page`：按键排序的游标分页与 `total_matched`。`HISTORY` 也列出整序列被淘汰、只剩摘要的序列（`cached_days = 0`、无 LRU 名次）；LRU 名次 0 表示最先被淘汰。`LIVE` 不按源分区，忽略 `source_id`/`adjust_mode`；`STAGING` 与 `PREFIX` 只有原价，`adjust_mode` 取 `NONE` 以外的值时没有匹配。
  - `inspect_blocks_req{source_id, symbol, period, adjust_mode, after?, limit ≤ 400}` → `page`：该历史序列按日升序的 `CACHED`（行/缺口/摘要）与 `EVICTED`（仅摘要）；未知序列报 `E_NOT_FOUND`。
  - `inspect_rows_req` → `rows`：直接读缓存层，从不读穿。`HISTORY`/`STAGING` 按日区间（分钟周期必须 `start_day = end_day`；`1d` 至多 366 个自然日），`days[]` 逐日给出 `CACHED`/`EVICTED`/`ABSENT`（暂存为 `STAGED`），`batch` 只合并有数据的日；`LIVE` 带与行等长同序的 `publish_seqs`；`PREFIX` 带 `cut_us`。
  - `maint_result_req{op_id}` → `result`：某次维护操作的逐日结果（运行中为 `RUNNING` 加已完成的部分），来自最近 32 条的结果环；不在环中（从未收到、已被挤出，或 qp-data 已重启）报 `E_NOT_FOUND`。摘要另带 `maint_ops`、正在执行的 `maint_active` 与最近 16 条 `maint_recent`。
  - **纯观测**：检视只做每个入口必做的 `ensure_day`，从不调用读路径或加载器，不触碰 `HistoryStore` 的 LRU 次序，不登记近期读取集，不查询也不推进锚日守卫。`HistoryStore` 随每次写入、淘汰与清除同步维护按 `(source, period, adjust_mode)` 分组的有序序列索引、逐序列行/缺口/天数统计、仅剩摘要的天，以及 LRU 名次（Fenwick 树）。因此一次检视的开销取决于页大小，而不是缓存规模。
  - DataFeed 不接受任何改写缓存的消息，未知类型一律 `E_UNKNOWN_MSG`。
- **TickFlow 适配器**（`qp_data.sources.tickflow`）：历史走 REST `GET /v1/klines`，`adjust` 总是显式传（服务端默认是前复权），取值按 `rules.TICKFLOW_SDK_ADJUST_TYPE`。默认能力：`native_bar_periods = {1m, 5m, 15m, 30m, 60m, 1d}`、`rollup_pairs = {("120m", "60m")}`、`supported_adjust_modes = {NONE, FRONT_RATIO}`。历史段与当日前缀默认可读（周期按上述能力）；`FRONT_RATIO` 是否开放只由 `supported_adjust_modes` 决定。该接口不返回定稿标志，适配器按“交易日早于今天，或窗口结束已过 `final_lag_us`（默认 60 秒）”置位；分钟线时间戳是窗口起点、日线是当日 00:00（UTC+8），对不上时段窗口的行整批拒收；答复行数达到 `kline_count` 上限视为可能不完整而拒收；原价必须恰好在 4 位小数以内，复权价按四舍五入转定点，非正价报 `E_ADJUST_RANGE`。
- **TickFlow 实时报价**：`subscribe_quotes` 即启动适配器内唯一的后台轮询任务（已在运行则复用），按 `poll_interval_ms`（默认 1000 ms，自上次轮询开始计）调用 `GET /v1/quotes?symbols=…`（订阅标的的并集），轮询从不重叠（手动 `poll_quotes_once` 也串行）；最后一个订阅关闭后任务自行结束，`close()` 取消并等待它。答复按文档格式解析：价格与成交额是元为单位的 JSON 小数，`volume` 为整数，`timestamp` 为毫秒，`region` / `session` / `ext` 忽略；报价原样携带 TickFlow 的交易所时间戳，适配器从不伪造时间戳或改写 `stale`。单次轮询失败不抛出：只记录错误码（从不记录异常原文或请求头），按 1 s → 2 s → 5 s → 10 s → 30 s（封顶，且不短于轮询间隔）退避，并通知 `add_poll_error_listener`；`qp data run` 借此把源标为 `STALE`（`last_error = "quotes: <错误码>"`），之后首个非 stale 的当日报价把它转回 `OK`（非交易日读锚为上一交易日，收到的是该日收盘快照，`lag_ms` 如实反映其陈旧程度）。
- **TickFlow 部署配置 `[data.tickflow]`**（`qp_cli` 透传给 `TickFlowConfig`，均为可选）：
  - `final_lag_ms`（默认 `60000`，须 `>= 0`）：映射为 `final_lag_us = final_lag_ms * 1000`，即当日 Bar 窗口结束后多久视为定稿。
  - `adjust_modes`（缺省沿用适配器默认 `{NONE, FRONT_RATIO}`）：非空，只能取 `NONE`、`FRONT_RATIO`，且必须含 `NONE`；映射为 `supported_adjust_modes`。`FRONT_RATIO` 是否开放只由 `adjust_modes` 决定（TickFlow 默认含 `FRONT_RATIO`，受锚日完整性守卫约束）；写 `adjust_modes = ["NONE"]` 后请求 `FRONT_RATIO` 一律报 `E_ADJUST_UNSUPPORTED`。
  - **影响域仅限 `SIGNAL`**：`final_lag_ms` 与 `adjust_modes` 只作用于 `qp-data` 历史层（当日定稿判定、复权模式门控，以及三个时点、读穿与 `120m`←`60m` 上卷），不影响 `qp-exec` `RefCache`（`REFERENCE` 通道）、账户交易门、风控或 `sim` 模式。

```toml
[data.tickflow]
base_url = "https://api.tickflow.org"
token = "secret://data/tickflow_token"
final_lag_ms = 60000
adjust_modes = ["NONE"]        # 不写则沿用默认 ["NONE", "FRONT_RATIO"]
```

- **`qmt_qpd` 接入要求**（适配器在 `qp_broker_qmt`）：`adjust_mode` 按 `rules.QMT_DIVIDEND_TYPE` 映射为 `dividend_type`；显式传 `fill_data=False`；`1d` 用 8 位 `YYYYMMDD`、分钟线用 14 位 `YYYYMMDDHHMMSS` 时间边界；QMT 没有原生 `120m`，用 `rollup_pairs = {("120m", "60m")}` 上卷；`float64` 单元严格转定点，缺失或非正 OHLC 拒收；不返回定稿标志时只对早于 `D` 的整日历史置位。原生周期由 `QPD_NATIVE_BAR_PERIODS` 声明、`120m` 由 `QPD_ROLLUP_PAIRS` 上卷，`NONE` 历史默认可读；复权模式只由 `[data.qmt].adjust_modes` 决定（默认 `["NONE"]`）。

### 2.7 QMT `SIGNAL` 源（`[data] source = "qmt"`）

```toml
[data]
enabled = true
source = "qmt"                               # "none" | "tickflow" | "qmt" | "sim"（仅仿真，§4.4）
symbols = ["600519.SH"]

[data.qmt]
url = "tcp://127.0.0.1:9000"                 # 必填（tcp/tls/ws/wss/unix/npipe）
secret = "secret://data/qmt_signal_secret"   # 必填，必须在 secrets.toml 的 [data] 段
accounts = ["a1"]                            # 必填，恰好 1 个账户
# identity = "qpd-data-g1"                   # 默认 qpd-data-<execution_group>，必须以 qpd-data- 开头
# gateway_id = "gw1"                         # 默认继承 [exec].gateway_id
# channel_mode = "multiplexed"; channel_binding = "required"; max_symbols_per_call = 50   # 1..500
# adjust_modes = ["NONE"]                  # 最多 ["NONE", "FRONT_RATIO"]，必须含 NONE
# [data.qmt.tls]  ca_file / cert_file / key_file（相对 <qp_home>）/ server_cert_sha256 / min_version
# [data.qmt.zmq]  server_public_key / quote_server_public_key / client_public_key / client_secret_key（secret://data/...）

[exec.reference]                             # 可选；live 下 qp-exec REFERENCE 会话
identity = "qpd-g1"                          # 默认 qpd-<execution_group>；必须 qpd- 开头且不得 qpd-data- 开头
url = "tcp://127.0.0.1:9000"                 # 仅内置工厂 qp_cli.factories.qmt:reference 读取
secret = "secret://exec/qmt_reference_secret"
```

- **身份与命名空间**：`qp-data` 用独立 `SIGNAL` 身份 `qpd-data-<execution_group>`；`qp-exec` 的 `REFERENCE` 身份由 `[exec.reference].identity` 显式声明（默认 `qpd-<execution_group>`），唯一取值函数是 `qp_cli.config.reference_identity_of(cfg)`。`qpd-data-` 前缀专供 `SIGNAL`：`load_config()` 在所有 env 下拒绝以 `data-` 开头的 `execution_group`、拒绝以 `qpd-data-` 开头的 reference 身份；`exec.identity`、`exec.monitor_identity`、`reference_identity_of(cfg)` 与 `data.qmt.identity` 任意两者相同即 `ConfigError`。最终唯一性由网关 `gateway.yaml` 的 `strategy_id` 唯一键兜底。
- **实盘 broker / monitor 工厂**：`[exec].broker_factory = "qp_cli.factories.qmt:broker"` 以 `(cfg, resolver, boot_seq)` 构造 `QmtBrokerPort`（身份 `exec.identity` 即 `qpx-<group>`，读 `[exec.broker]` 的 `url`、`secret`、`seq_store`（默认 `<exec.db 目录>/qpx.seq.json`）、`channel_*` 与 `[exec.broker.tls|zmq]`）。`[exec].monitor_factory = "qp_cli.factories.qmt:monitor"` 两阶段：`build_ports` 时以 `(cfg, resolver)` 立即解析秘钥并校验 `QmtMonitorConfig`（`qpm-` 前缀、身份与 `seq_store` 均独立于 `qpx`），出错即拒启；返回的 `make(boot_seq)` 在开库后按 `Journal.boot_seq` 构造 `QmtMonitorEventPort`。`[exec.monitor].url` 缺省继承 `[exec.broker].url`（同一网关，不同身份/口令/序号存储），`secret` 必须显式配置、绝不继承。所有秘钥只取 `secrets.toml` 的 `[exec]` 段。实盘三个工厂缺一不可（见 04 §1）。

```toml
[exec]
broker_factory = "qp_cli.factories.qmt:broker"
reference_factory = "qp_cli.factories.qmt:reference"
monitor_factory = "qp_cli.factories.qmt:monitor"
[exec.broker]
url = "tcp://127.0.0.1:9000"
secret = "secret://exec/qmt_exec_secret"
# seq_store = "data/qpx.seq.json"; channel_mode / channel_binding; [exec.broker.tls] / [exec.broker.zmq]
[exec.monitor]
secret = "secret://exec/qmt_monitor_secret"    # 必填，不继承 broker
# url 缺省 = [exec.broker].url；seq_store 缺省 data/qpm.seq.json（须与 broker、exec.db 不同）
```

- **reference 工厂契约**：`[exec].reference_factory` 以 `(cfg, resolver)` 调用；内置 `qp_cli.factories.qmt:reference` 只用 `reference_identity_of(cfg)` 作会话身份（角色仅 `REFERENCE`，账户取 `[[exec.accounts]]`）。第三方工厂**必须**同样使用 `reference_identity_of(cfg)`，否则加载期防撞检查失效。
- **独立秘钥与最小权限**：`qp-data` 只解密 `secrets.toml` 的 `[data]` 段，解不开 `[exec]` 交易区秘钥；`[data.qmt].secret` 必须是 `secret://data/...`，严禁复用 `secret://exec/...`。网关只读类方法不校验 `can_trade` 且会话至少要 1 个账户，所以该身份不能做到与账户完全无关：口令泄露时最坏只暴露 `accounts` 里那 1 个账户的只读信息。
- **装配**：`qp_cli` 组装 `QmtDataConfig(roles={"SIGNAL"})` + `QmtMarketDataSource`，以 `register_source(is_external=False, role="SIGNAL", make_active=True, exclusive_role=True)` 注册——声明了 `SIGNAL` 以外角色的源直接拒绝，`qp-data` 永不承担 `REFERENCE`。七周期、`120m`←`60m` 上卷与 `NONE`/`FRONT_RATIO` 门控同 §2.6（`adjust_modes` 与 `M1_ADJUST_MODES` 取交集）。`router.close()` 先关报价订阅，再逐个关闭全部已注册源（单个失败不跳过其余）。
- **启动不依赖网关在线**：`qp data run` 先起 `DataFeed` 并上报 `ready`，再由后台订阅循环订阅 `symbols`。失败按 1 s → 2 s → 5 s → 10 s → 30 s（封顶）退避重试，异常永不冒出 `run_data`；源连接恢复 `LIVE` 时立即重订阅（先建新订阅再关旧订阅，不发退订）。注册后即显式标 `STALE`，订阅失败、断连、会话被拒都重新标 `STALE`（写 `last_error`）；订阅成功**不**置 `OK`，由首个非 stale 报价自动转 `OK`。TickFlow 走同一循环（订阅即启动其后台报价轮询，见 §2.6 TickFlow 实时报价）。首订失败只删除本地订阅条目，不对未确认的标的发 `unsubscribe_quotes`，后台退订任务吞掉并记录异常，`close()` 取消并等待它们结束；客户端进入终态（`REPLACED`/`FAILED`）时下一次调用换新客户端并按退避重订阅。
- **故障域**：断连、心跳超时、网关 `E_AGENT_OFFLINE`/`E_TIMEOUT`、`history` 失败只在 `qp-data` 侧表现为 `STALE`/`GAP`/`E_HISTORY_UNAVAILABLE`（UI 琥珀色“仅影响信号，不冻账户”）；`qp-exec` 的 `RefCache`（REFERENCE 身份）、`BrokerPort`（`qpx-<group>`）与账户交易门零影响，两进程各自独立 `GatewayClient`、绝不共享连接；`qp-data` 源注册或首连失败不阻塞 `qp-exec` 启动或撤单；`sim` 模式不受影响。
- **网关条目运维清单**（平台无法校验）：
  1. 一个身份一个 `gateway.yaml` 条目、一份口令，不跨执行组复用；
  2. `qpd-data-<group>`：`can_trade=false`、`observe_all=false`、`allow_download=false`，`allowed_accounts` 只放 `[data.qmt].accounts` 那 1 个账户；
  3. `qpd-data-<group>` 配 `duplicate_session="replace"`，`data_restart` 时新进程直接接管旧会话；平台不依赖此项——会话被拒时同样退避重试，旧会话释放即成功；
  4. `reference_identity_of(cfg)` 条目的 `allowed_accounts` 覆盖全部 `[[exec.accounts]]`。

### 2.8 历史缓存的人工维护（`VERIFY` / `PREFETCH`）

维护命令由 qp-exec 把经审计的 `data_maint` 写动作（02 §9.3）转成一行 stdin 命令下发，DataFeed 端口从不接受任何改写缓存的消息。两种操作都只作用于读锚日 `D` 之前的整日定稿历史，且只针对当前绑定的 `SIGNAL` 源：

| 操作 | 做什么 | 改变什么 |
|---|---|---|
| `VERIFY` | 重新向上游拉取，按入库同一套校验组装整日块，逐日用其摘要比对缓存块的摘要或被淘汰块留下的摘要：`MATCH` / `CONFLICT` / `UNCACHED` / `UNAVAILABLE{code}` | 什么都不改：不写缓存、不触碰 LRU 次序、不登记近期读取集、不查询也不推进锚日守卫 |
| `PREFETCH` | 已缓存的日记 `ALREADY`（不触碰 LRU）；其余日按读穿的规则载入：校验、摘要冲突检查，`FRONT_RATIO` 另走锚日守卫。逐日结论：冲突记 `CONFLICT` 并跳过该日、继续其余日；守卫暂不能核验记 `NOT_CACHED_GUARD`（不写）；否则写入记 `LOADED` | 只补缺失的块，写入的块与策略读穿写入的块逐字节相同；`FRONT_RATIO` 的守卫可能推进为已核验，也可能清除错锚的前复权块，与策略读穿同一区间时完全一致；不登记近期读取集，因此不进入盘后暂存与盘前预热 |

- **命令帧**（stdin，严格 JSON：禁浮点、禁重复键、禁未知字段，单行 ≤ 4 KiB）：`maint{op_id, feed_instance, op, source_id, symbol, period, adjust_mode, start_day, end_day}`、`maint_cancel{op_id}`。`op_id` 为 `dm-` 加 24 位小写 hex。日期区间须为真实公历日，`start_day ≤ end_day`，自然日跨度分钟周期 ≤ 31、`1d` ≤ 366。
- **应答帧**（stdout）：开始执行时 `maint_ack{op_id, feed_instance, ts_us}`；结束时 `maint_result{op_id, feed_instance, state: SUCCEEDED|FAILED, code?, summary, counts{match, conflict, uncached, loaded, already, not_cached_guard, unavailable}, ts_us}`。冲突是结论，不算失败：有冲突仍报 `SUCCEEDED`。`summary` 形如 `VERIFY d=20 m=18 c=1 u=1 x=0`。
- **准入**（失败一律以 `FAILED` 应答，不执行）：命令的 `feed_instance` 不是本实例（例如发给重启前的实例）`E_INSTANCE_MISMATCH`，不读不写任何缓存；日历未覆盖今天 `E_CALENDAR`；没有绑定源 `E_NO_SOURCE`；`source_id` 不是绑定源 `E_NOT_BOUND_SOURCE`；复权模式或周期不可得 `E_ADJUST_UNSUPPORTED` / `E_UNSUPPORTED`；`end_day ≥ D` 或按加载器分页规则超过 12 段 `E_BAD_REQUEST`。`heavy_gate` 源（网关 `qpd` 身份）在交易日 09:15–15:30 一律 `E_MAINT_WINDOW`，按 qp-data 自己的时钟与交易日历判定。命令行本身不合法时，若能认出 `op_id` 就以 `E_BAD_REQUEST` 应答，否则只记警告。
- **执行**：一次只执行一个命令；排队上限 8，队满的命令立即以 `E_BUSY` 应答。各段依次向上游请求，只占加载器的一路并发，策略读穿至少保有其余三路。每段完成后（包括上游请求失败的段）核对读路径的代，中途换日即 `E_SNAPSHOT_EXPIRED`（已完成的逐日结果保留），不会把换日前发起、换日后才失败的请求记成 `UNAVAILABLE` 并继续。`maint_cancel` 只在两段之间生效（`E_CANCELLED`），在途的上游请求绝不取消，因为同键的策略读穿可能正在共享它。`PREFETCH` 遇历史缓存放不下立即 `FAILED(E_CAPACITY)`，遇锚日核对失败立即 `FAILED(E_HISTORY_UNAVAILABLE)`，此前已写入的日保留、明细可见。
- **结果环与幂等**：最近 32 条结果（含逐日明细）按 `op_id` 保存，供 `maint_result_req` 查询。同一 `op_id` 的命令再到达时绝不重复执行：已结束的重发原结果，执行中的重发 `maint_ack`，排队中的直接忽略。qp-data 重启后结果环清空。
- **采纳上游修订**：同一 `feed_instance` 内的历史块不可变。`CONFLICT` 只说明供应商回溯修订了数据，要采纳只能经 `data_restart` 换新实例（全部策略收到 `feed_changed` 与 `GAP`）。

## 3. `qp_monitor`：进程内独立对账器与机外死人开关

### 3.1 独立 `qpm` 会话、限额调度与三层异常检测

实盘由 `[exec].monitor_factory` 装配（必填，见 §2.7）。监控启动失败时 qp-exec 发 CRITICAL 告警并按 1/2/5/10/30 s（封顶）退避重试直到启动或停机；未运行期间 `health()` 为不健康（`monitor not started`，死人开关心跳随之失效），`runtime_info.recon.obs` 报 `STALE`（只有未配置监控时才是 `DISABLED`），绝不显示假绿。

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

**回测行情的七周期与复权**：
- `SimWindowFeed` 支持七个周期，只为有订阅或数据集里有 bar 的周期排定边界；订阅格数超过 `max_window_cells` 报 `E_CAPACITY`。完整性与实盘用同一套规则 A、B（§2.2），观察起点取模拟数据服务对该标的的观察起点，不是宿主的订阅时刻；盘中开始观察的窗口是 `PARTIAL_START` 缺口，不出 bar。
- 推送、撮合、账本与风控只用 `SimDataset.bars` 的 `NONE` 原价。`FRONT_RATIO` 只在拉取时提供，**防未来函数**：`SimDataset.front_ratio_bars[D]` 预置“在 `D` 当天向数据源请求所得”的序列，只能含交易日早于 `D` 的 bar（含 `D` 或之后的行在构造时即拒绝）；`SimDataFeed` 只在快照的读锚日等于 `SimClock` 当前读锚日时服务 `FRONT_RATIO`，返回以 `D` 为锚的序列再接上 `D` 当天的原价，批次带 `anchor_day = D`。
- 失败即拒绝：没有以 `D` 为锚的序列，或该序列没覆盖原价序列在 `D` 之前的全部窗口 → `E_HISTORY_UNAVAILABLE`；快照属于更早的读锚日 → `E_SNAPSHOT_EXPIRED`；日历没有覆盖当天 → `E_CALENDAR`。数据集未预置 `front_ratio_bars` 时，模拟数据源只声明 `NONE`。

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

### 4.4 仿真行情 `data.source = "sim"`、`[sim.market]` 与时钟偏移
- **一条确定性价格路径**：`qp_data.sources.synthetic.SyntheticMarket` 由 `[sim.market]`（`seed`（默认 0）、`max_dev_bp`（1..2000，默认 500，相对 `ref_px_e4` 的最大偏离）、`quote_interval_ms`（100..60000，默认 1000））、`sim.calendar` 与 `[[sim.instruments]]` 的价格网格（`ref_px_e4`/`tick_e4`/涨跌停）纯函数生成，同一份输入在 qp-data 与 qp-exec 两个进程里得到逐分钟相同的路径（`qp_cli.sim_market`）。它同时供给三处：qp-data 的 `SIGNAL` 报价与历史（`SyntheticSource`，`is_external=True`，只声明 `NONE` 复权）、qp-exec 的 `REFERENCE` 报价（`state_at(sym, now_sim)`：`bid = last`、`ask = last + tick`）、仿真交易所的 1m 执行 bar。
- **配置约束**（`load_config` 拒绝即 `ConfigError`）：`data.source = "sim"` 只在 `platform.env = "sim"` 下有效；`data.symbols` 每项都必须是带 `ref_px_e4` 的 `[[sim.instruments]]`；`data.calendar` 必须等于 `sim.calendar`（两进程走同一交易日序列）；`platform.trading_day` 必须在 `sim.calendar` 内。`data_config_sha256` 的 `[data]` 子树此时多出 `sim = {seed, max_dev_bp, quote_interval_ms, calendar, instruments:[data.symbols 用到的子集]}`，改任一输入都会让 qp-data 显示待重启；`[sim.market]` 本身属 exec 作用域（Tier 3，不可网页改），也计入 `exec_config_sha256`。
- **执行 bar 一次排定**：`build_sim` 启动时一次性把 `trading_day` 所有标的、`bar_end_us > t0` 的每根 1m bar（`complete=True`）交给 `SimExchange.schedule_bars`，`SimClock` 在各自 `bar_end_us` 触发撮合（§4.2 规则 2–4 不变）；驱动循环里不再逐分钟排定。挂在某分钟最高价的买单在该分钟 `bar_end_us` 成交。
- **没有仿真行情就没有成交**：合成报价与执行 bar **只**在 `data.source = "sim"` 时启用；`none`/`tickflow`/`qmt` 下 qp-exec 仍推送 `ref_px_e4` 平价参考报价、不排任何执行 bar，仿真单因此永不成交，绝不凭与真实信号脱钩的假 bar 造成交。
- **同一个仿真时钟**：qp-exec 的仿真时间是 `t0 = at_us(trading_day, sim.start)` 加上流逝的墙钟时间；`build_sim` 在进程生命周期内固定 `offset_us = t0 - wall0`，`build_ports` 先建仿真装配、再生成 qp-data 启动参数，并追加 `--clock-offset-us=<n>`（`=` 形式，负偏移不会被当成选项）。`qp data run` 解析它，路由、DataFeed 服务、维护与健康帧统一使用 `wall + offset` 时钟，因此 qp-data 封窗与 qp-exec 的健康过期判定落在同一时刻（`data_restart` 复用同一偏移）。偏移只对 `data.source ∈ {none, sim}` 生效；真实源收到非零偏移即 `BOOT_REFUSED`。
- **真实源与 `sim.start = "wall"`**：`sim.start = "wall"` 让 `t0` 取墙钟当下（偏移 0），要求 `trading_day` 等于今天（否则 `ConfigError`）。仿真环境下 `data.source ∈ {tickflow, qmt}` 时，`qp exec run` 只在 `sim.start = "wall"` 且 `trading_day` 为今天时启动，否则 `build_ports` 拒绝并写 `boot_refusal.json`（`E_PORTS`，`BOOT_REFUSED`）；该检查不在 `load_config`，单独的 `load_config`/`qp data run` 不受影响。
