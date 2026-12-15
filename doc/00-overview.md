# 00 · quant-platform 系统总览

> 文档状态：架构定稿 v1.1（已按 T-82C 验收意见修订；合稿自 T-81A 总体架构、T-81B 执行设计、T-81C 挑战评审，并纳入“不同策略使用不同下单策略”需求）。
> 适用基线：qmt-gateway `main@28ec12d`（北向协议 `qgw-nb/1`，独立 SDK wheel `qmt-gateway-sdk`）。
> 本系列 6 份文档口径统一；如有冲突，以本文 §6「全局不变量」与 §7「术语」为准，并按 §3 的索引回到对应文档修订。

## 1. 定位

quant-platform 是 qmt-gateway 的**上游策略与执行平台**，以独立私有仓库 `trades-platform/quant-platform` 交付，采用 uv workspace 多包结构。它要解决的问题是：

- **多策略共用账户（情况 B）**：多个策略共享同一批券商物理账户，平台负责策略级归因、配额和停机。
- **多账户、多账户类型**：当前为 STOCK 普通账户与 CREDIT 信用账户的多个物理账户。
- **可演进**：当前本机子进程部署；未来跨机部署、多个 L2 节点、接入非 QMT 券商时，不需要重写核心。

平台**不**替代 qmt-gateway，也不重写 Gateway 已有的能力（连接、补发、幂等、行情订阅聚合、账户级硬风控）。

## 2. 与 qmt-gateway 的职责边界

| 能力 | qmt-gateway（L0） | quant-platform | 说明 |
|---|:-:|:-:|---|
| QMT/柜台接入、Agent 管理、`passorder` 映射 | ✔ | ✘ | 平台只通过北向 SDK 访问 |
| 订单状态机、`(strategy_id, client_order_id)` 幂等（INV-6） | ✔ | 复用 | Gateway 依靠自己数据库中的幂等索引去重，只在**同一个库**内成立，丢库或换 epoch 后不再保证。平台因此永不复用 cid，换执行域/epoch 后禁止原键重放（02 §5.1） |
| seq 事件日志、补发、纪元/resync | ✔ | 复用（经 SDK） | 平台负责把事件写前落盘后再推进游标 |
| 账户级硬风控（§8：单笔、价格笼子、日内买入、敞口、两融比例、挂单数、频控、Kill Switch） | ✔ | ✘（只做更严格的软限） | Gateway 是**最后一道防线** |
| L1 行情 LVC、订阅聚合、历史数据下载 | ✔ | 消费 | 平台只在 qp-data 一处消费、整理和分发（经 `qpd`） |
| **交易参考事实**（涨跌停、`tick_e4`、停牌、T+0、交易日历）及下单前定价/风控用的参考报价 | ✔（**以交易网关侧为准**） | 消费（只读） | 平台不得用外部数据源替代或兜底；交易参考源中断时，相关标的阻塞，不会改用外部数据 |
| 外部行情数据源（如 TickFlow）：历史 K 线、tick、高频/大标的池行情 | ✘ | ✔（qp-data 对接） | 用于卸载 QMT heavy gate，只服务**策略信号**与历史库；外部 API 令牌只由 qp-data 持有 |
| 策略信号、目标仓位、组合 | ✘ | ✔ | Gateway 中不得出现策略逻辑 |
| 策略级配额、资金/可卖量/两融资源**预占**、跨策略归因 | ✘ | ✔ | Gateway 不原子预占现金、可卖量或券源 |
| 下单算法（ExecProfile / ExecAlgo）、撤改单、账户内互锁 | ✘ | ✔ | 不同策略可以选用不同的下单策略 |
| 运维强停：Gateway 账户/全局 pause | ✔（运维接口，北向不暴露，INV-17） | 告警 + 本地冻结/暂停 | 平台的本地强停走 L2 管理面；外部/手工委托只能在券商侧处理，`qpx` 不能代撤 |

依赖方向是单向的：**平台 → `qmt-gateway-sdk` wheel → `qgw-nb/1`**。Gateway 运行时不依赖平台，也不知道平台策略的存在；在 Gateway 中，平台的全部委托都归属于同一个执行身份 `qpx-<execution_group>`。

## 3. 文档索引（全系列 6 份）

| 编号 | 文件 | 内容 | 负责口径 |
|---|---|---|---|
| 00 | `00-overview.md`（本文） | 总览、边界、分层、分期范围、M1 验收最低清单、全局不变量与术语 | 范围与术语 |
| 01 | `01-workspace-and-packaging.md` | uv workspace 8 包边界、7 条 import-linter 规则、ruff 策略禁用清单、双 venv 与 SDK wheel 锁定、4 级 CI 门禁、S1–S3 秘钥隔离 | 包名、依赖、门禁、秘钥 |
| 02 | `02-contracts-and-link.md` | `qp_contracts` 领域模型（定点数、StrategyTarget/ExecProfile、OrderIntent/OrderRequest、BizGroup→OrderBiz）、全部 Port 定义、L3↔L2 线协议 `qp-link/1` | 数据类型、端口签名、线协议 |
| 03 | `03-exec-and-ledger.md` | L2 执行中台：Router、Account Actor、预占、ExecAlgo 执行语义、撤单队列、子账本与分账、互锁 | 执行与账本语义 |
| 04 | `04-persistence-and-recovery.md` | SQLite WAL 表结构、写前落盘、UNKNOWN 收敛、resync 屏障、启动/重启/强停恢复 | 持久化与恢复 |
| 05 | `05-data-monitor-and-sim.md` | qp-data（多数据源接入与分流、日历、合约、行情、bar、历史库）、qp-monitor（对账、告警、看门狗）、qp-broker-sim（撮合、故障注入、回测/纸面） | 数据、监控、仿真 |

阅读顺序：00 → 02 → 03 → 04 → 01 → 05。实现顺序按 §5 的分期。

## 4. 总体分层与进程

```mermaid
flowchart TB
  subgraph L3["L3 策略层（每个策略一个子进程，无任何券商凭据）"]
    S1["strategy alpha1<br/>Strategy + host"]
    S2["strategy beta"]
  end
  subgraph L2["L2 执行中台：qp l2 run（单写者进程，持有 S1-exec）"]
    LINK["qp-link/1 服务端<br/>目标落盘 · 代次/租约 · TTL"]
    ROUTER["Account Router<br/>book 目标 → 各物理账户的期望持仓"]
    ACT["Account Actor ×N（每个物理账户一个单写者）<br/>BizGroup 解析 · 预占 · ExecAlgo · 撤单队列 · 互锁 · 分账"]
    J["Journal（SQLite WAL）<br/>写前落盘 · 收件箱 · 恢复屏障"]
    LINK --> ROUTER --> ACT --> J
  end
  BQ["qp_broker_qmt：BrokerPort<br/>GatewayClient(qpx-group)"]
  ACT --> BQ
  subgraph SIDE["旁路进程"]
    DATA["qp data run（S1-data）<br/>SourceRouter：交易参考源 qmt_qpd + 外部信号源<br/>→ 日历/合约/参考报价/行情/bar"]
    MON["qp monitor run（S1-mon）<br/>MonitorEventPort(qpm, observe_all) → 对账/告警"]
  end
  S1 & S2 -- "qp-link/1（M1：POSIX socketpair / Windows 命名管道 / UDS）" --> LINK
  MON -- "管理端点（0660 同组 + peer uid 白名单 + 令牌）：LedgerReadPort（只读）+ ExecControlPort.freeze（只能关门）" --> ACT
  DATA -- "DataFeed（M1 本机 IPC；M2 ZMQ PUB）" --> S1 & S2 & ACT
  BQ -- "qgw-nb/1" --> GW["qmt-gateway（L0，独立进程、独立 venv）"]
  DATA -- "qgw-nb/1（只读 + allow_download）：交易参考事实 + 后备行情" --> GW
  EXT["外部行情数据源（如 TickFlow）<br/>历史 K 线 / 高频行情"] -- "外部 API（令牌只在 qp-data，S1-data）" --> DATA
  MON -- "qgw-nb/1（只读 observe_all）" --> GW
  SIM["qp_broker_sim：BrokerPort 仿真实现<br/>回测 / 纸面 / 故障注入"] -. "替换 BrokerPort" .-> ACT
```

| 层 | 组件 | 唯一职责 |
|---|---|---|
| L0 | qmt-gateway | 事实、执行、账户级硬风控（见 §2） |
| L1 | `qmt-gateway-sdk`（仅由 `qp_broker_qmt` 加载） | 连接、握手、游标、至少一次投递、RPC |
| L2 | `qp_exec`（L2 守护进程） | 目标→账户意图→委托；预占、互锁、分账、恢复；全平台**唯一可交易**的进程 |
| L3 | `qp_strategies`（由 `qp_cli.host` 承载） | 信号 → `StrategyTarget`（含 `ExecProfile`），不涉及账户和委托 |
| 旁路 | `qp_data`、`qp_monitor` | 数据整理与分发；只读对账、告警、看门狗 |

Gateway 执行身份（三者口令两两不同，满足 Gateway INV-15）：

| 身份 | 持有进程 | `can_trade` | `observe_all` | `allow_download` | 用途 |
|---|---|:-:|:-:|:-:|---|
| `qpx-<execution_group>` | L2 | ✔ | ✘ | ✘ | 唯一交易身份；`allowed_accounts` = 本执行组的物理账户（≤64） |
| `qpd-<execution_group>` | qp-data | ✘ | ✘ | ✔ | 交易参考源 `qmt_qpd`（日历、合约、参考报价），以及后备行情和历史数据 |
| `qpm-<execution_group>` | qp-monitor | ✘ | ✔ | ✘ | 只读审计、对账与告警 |

`<execution_group>`（执行组名）不随主机、进程或策略代次变化。L2 的业务库和 SDK 游标文件都与该身份绑定，一起迁移、一起备份。

### 4.1 数据源分流原则

qp-data 可以同时接入交易网关侧（`qmt_qpd`）和外部行情数据源（如 TickFlow），并按**角色**分流（02 §6.7）：

| 数据 | 来源 | 理由 |
|---|---|---|
| 历史 K 线、tick、高频/大标的池行情（策略信号用） | **优先外部 SIGNAL 源**；`qmt_qpd` 作后备 | 卸载 QMT 的 heavy gate 和 Agent 单线程泵，避免影响交易链路 |
| 交易日历、合约参考事实（涨跌停、`tick_e4`、申报单位、停牌、T+0） | **只用交易参考源**（M1 为 `qmt_qpd`；以后按账户所属券商确定） | 这些事实决定委托是否合法，必须与下单所在的柜台一致 |
| L2 定价锚点、`max_quote_age_ms` 计时、权重换算参考价、下单前护栏 | **只用交易参考源**的参考报价（Gateway LVC） | 风控参考的兜底以交易网关侧为准 |

数据源切换时，必须发出 `SOURCE_CHANGED`（以及 `GAP`）标记：数据上带 `source`/`source_changed`，批量数据带分段信息。**禁止把不同来源的数据无标记地拼接在一起**。外部源出问题只影响策略信号，不会冻结账户，也不会阻塞 L2 执行。

## 5. 分期范围

### 5.1 M1 · 本机单写者、STOCK + CREDIT 担保品现货、限价

| 维度 | M1 范围 | 明确不含（推迟） |
|---|---|---|
| 部署 | 单机；一个 L2 进程；一个执行身份 `qpx-<execution_group>` 管理多个物理账户；策略为 L2 托管的子进程 | 跨机、多 L2、自动故障切换 |
| 账户与业务 | STOCK：`BUY`/`SELL`；CREDIT：经柜台验证的 `COLLATERAL_BUY`/`COLLATERAL_SELL`（显式担保品业务，不依赖 Gateway 的别名） | `MARGIN_BUY`、`SHORT_SELL`、`SELL_TO_REPAY`、`BUY_TO_RETURN`、`RETURN_STOCK`、`DIRECT_REPAY`（默认禁用） |
| 委托 | 只用 `PriceType.LIMIT`。内置算法：`DirectLimit`（默认；每个 `(账户, strategy, book, 标的)` 同一时刻至多一张活动单，可按 `max_slice_qty` 顺序切分）；`TwapFixed`、`LimitWithChase` 须先通过**仿真验证**（G3），再在 book 白名单中显式放行。每张委托只服务一个 `(strategy, book)`；ExecProfile 越界或能力不支持时，拒绝整个目标 | 市价/保护价、`VwapCurve`/`PovDynamic`/`Iceberg`、越界自动降级、算法进度跨重启恢复 |
| 目标 | 只接受 `FULL` 目标；每个策略一个配置 book。book 归因键使用 `(strategy_id, book)`；活动单与策略级配额的键包含 `strategy_id`（两个策略都可以叫 `main`） | `DELTA`、多 book、SHADOW |
| 路由与归因 | 路由基于实际持仓 `H`（不含在途），带符号判断：`sign(T) = sign(H)` 且 `|T| < |H|` 为减仓，从实际持仓账户中扣；过零时先归零；增仓才按静态 `SPLIT` 份额分配，**不按份额迁仓**；M2 出现多空混合持仓时，多头和空头分别向零归零，禁止用净额缩减留下双向敞口；路由阶段不按申报单位取整（取整在 Actor 内过零之后）；离线账户的份额挂起；被能力过滤掉的份额不重新分配；预占和互锁在每张切片生成时登记。**内部划转与共享子单在 M1 中禁用**（没有任何代码路径，而不只是默认关闭） | 自动 failover、内部划转、共享子单 |
| 链路 | `qp-link/1` M1 基线：POSIX 用 socketpair + `pass_fds`，Windows 用一次性命名管道（参照 Gateway `npipe_win.py` 的底层建管：SID DACL、单实例、拒绝远程、PID 核对；备选为回环 TCP + 一次性令牌；等效隔离见 01 §6.3），也可选 POSIX UDS + peer credentials；断线或重启后以 FULL 目标重建。**禁用 `link_outbox`**，不做回报重放 | 持久回报 outbox 与重放、TLS/mTLS |
| 断线 | L3 断线：停止该策略的新单，撤销其挂单；TTL 到期：停止新单，撤销余量；L2 重启：旧目标 `ABORTED{L2_RESTART}`，不恢复算法进度 | HOLD/FREEZE 策略矩阵 |
| 热更新 | 关闭旧实例 → 核验旧单 → 激活新代次 | SHADOW、在线替换 |
| 数据 | qp-data 最小集：交易参考源 `qmt_qpd` 提供交易日历、合约信息和参考报价；行情信号可以按数据集**静态**绑定一个外部源（如 TickFlow，用于历史 K 线和行情），或者绑定 `qmt_qpd`；按需拉取的 bar 本地缓存；本机 IPC。切换数据源由运维手动执行，并发出 `SOURCE_CHANGED` | Parquet/DuckDB 历史库、split ZMQ 总线、历史批量下载、多数据源自动切换 |
| 同构验证 | 只做**同一仿真输入的两次运行**之间的**规范化意图日志**比对（目标 → 意图 → 委托请求序列逐条相等），外加故障注入场景 | 实时纸面（broker-sim + 实时数据）、完整逐输入回放（实盘 Journal 驱动离线 exec），均推迟到 M2 |
| 运维 | 只读基线、告警、人工对账、紧急停机手册与 M1 同批上线；monitor 发现外部差额、强平或可卖侵占时，经 `ExecControlPort.freeze` 让 L2 立即关门；小额、品种白名单、静态 book 配额 | 监控界面、复杂 PnL |

### 5.2 M2 · 本机能力扩展

- **两融逐项启用**：按“账户 × OrderBiz”逐个解禁。每项都必须先拿到柜台证据（券源、授信、保证金、专款、合约、还款/还券确认），并验证异步释放和人工介入路径，然后小额放量。
- **SHADOW 与晋升**：影子代次做 dry-run 对比，再原子晋升；启用 `link_outbox`（持久的策略回报 outbox，按序号重放）；`DELTA` 目标、多 book、HOLD/FREEZE 断线策略；持久化算法进度，L2 重启后继续执行。
- **执行算法扩展**：增加 `VwapCurve`、`PovDynamic`、`Iceberg` 等插件。共享子单仅在显式声明 `allow_order_merge`，且合并键 `(account_id, symbol, biz, profile_id, params_canonical, urgency, price_guard_mode, max_quote_age_ms)` 完全一致时允许，并绑定不可变的分账。同账户内部划转仅限现金现货对现金现货。越界自动降级须在 book 配置中显式开启。
- **完整逐输入回放**：用实盘 Journal（目标、市场快照、Clock、配置、算法动作、券商事实）驱动离线 exec，逐条比对意图。
- **数据**：Parquet/DuckDB 历史库（只保存原始价格与指定的复权因子来源）、split ZMQ 实时总线、历史批量下载、多数据源按优先级自动切换（带 `SOURCE_CHANGED`/`GAP` 标记）、bar 聚合缺口标记、监控界面与 PnL；实时纸面验证（broker-sim + 实时数据）。外部报价在任何里程碑都只用于策略信号，不用于 L2 定价。

### 5.3 M3+ · 出现跨机/多节点/多券商需求后

- 跨机：`tls://` + 强制 mTLS、版本协商、带明确快照边界的完整回报 replay/resync；数据面使用 CURVE；HMAC 与通道绑定按威胁模型决定。
- 多 L2：账户按节点分区（一个账户只属于一个节点）；须先有可验证的单写者栅栏和状态迁移流程。连接替换或复制游标文件都**不能**充当栅栏。
- 非 QMT 券商：新增 `qp_broker_<x>` 实现 BrokerPort，同时为该券商的账户提供交易参考源（`reference_source[broker_id]`）。如果对方以独立网关实现 `qgw-nb/1`，则复用 `qp_broker_qmt`。外部行情源仍然只承担 SIGNAL 角色。

## 6. 全局不变量（全系列共同遵守）

1. **账户单写者**：每个物理账户只能由一个 Account Actor 写入；L3 永远不能绕过 L2 直接下单。
2. **写前落盘**：目标、意图、cid、预占、撤单键都先提交事务，再调用 SDK。收到券商事件后，先把收件箱和投影写进同一事务，再让 SDK 推进游标。
3. **Fail-closed**：断线、游标缺口、resync、可见性变化、账户未就绪、对账未收敛、SQLite 写错误、外部差额、`UNKNOWN`——只要出现任一不确定，账户交易门就关闭，**禁止一切新单**（包括减仓新单），依赖新单门 OPEN 的 P3 改价撤单也随之阻塞。对本身份已知委托的撤单和终态查回不受交易门关闭本身影响，统一按 02 §6.3 的独立撤单栅栏执行：P0/P1 走 C1（只需已认证会话）；P2 走 C2（会话 LIVE 且账户 `READY` 时放行）；已由 BROKER 实证为终态的订单走 C3 只读查回。运维操作照常可用。恢复所需的证据不足时（例如负债列表没有观测时间、空列表没有水位），保持冻结，交由人工屏障处理。
4. **UNKNOWN 不释放**：结果未知的委托继续占用全部预占，**并立即关闭该账户的交易门**，直到它收敛为确定状态；告警阈值只用于升级，不是继续发单的宽限期。“一次没查到”不能证明未下单；**默认不**用原键重发。
5. **不跨物理账户轧差**：只在同一账户内互锁。对同一交易主体名下各账户的同标的反向单，在 L2 的跨账户互锁登记表中**原子登记**拦截，登记从 `PREPARED` 一直保持到终态核验完成（`UNKNOWN` 也包括在内）。
6. **定点数**：金额和价格用 `_e4`（1 元 = 10 000；最小价位 `tick_e4`，划转价 `cross_px_e4`），无量纲权重/因子用 `_e8`，费率/比例用 `_bp`（1 bp = 10⁻⁴），时间用 `_us`/`_ms`；契约内不出现 float。
7. **秘钥隔离**：交易凭据只在 L2 进程中；任何仓库、CI 和环境变量中都不得出现秘钥值。
8. **同构**：回测/纸面与实盘使用同一份 L3 和 L2 代码，只替换 Clock、DataFeed、BrokerPort 和链路传输。M1 只验证同一仿真输入两次运行的规范化意图日志；实时纸面和完整逐输入回放在 M2。
9. **外部差额联动**：qp-monitor（或 L2 自身）发现外部差额、疑似强平、可卖量被侵占或无法解释的负债变化时，L2 的 AccountActor **立即**关闭相关账户/标的的交易门（02 §6.6）。只有运维在可信柜台视图上核实并通过对账屏障之后才能解冻；monitor 只能关门，不能开门。
10. **数据源分流与标记**：交易参考事实（交易日历、涨跌停、`tick_e4`、停牌、T+0）以及 L2 的定价/风控参考报价，只取自交易网关侧的**交易参考源**；外部数据源（如 TickFlow）在**任何里程碑**都只承担**行情信号源**角色，交易参考源由配置按券商绑定，不能由适配器自行声明。参考事实缺失时，该标的阻塞（`REF_UNAVAILABLE`）。数据源切换必须发出 `SOURCE_CHANGED`/`GAP` 标记，禁止把不同来源的数据无标记地拼接在一起（02 §6.7–§6.8）。

## 7. 术语

| 术语 | 定义 |
|---|---|
| book | 策略内的子组合（`BookId`），是配额、路由、归因的最小单位。**book 归因键**（目标、分账、预占归属、book 配额）使用 `(strategy_id, book)`；**活动单与策略级配额**的键包含 `strategy_id`；账户级资源以 `account_id` 为键（02 §2.1） |
| generation | 策略代次，即 L2 登记的 `(code_ver, params_hash)` 版本号。L2 只执行 `generation == active_generation` 的目标 |
| conn_gen | 策略会话代次 `"<l2_boot_id>:<n>"`。**内存租约**只保存在 L2 进程内，重启即全部失效；意图上保存的是**审计快照**，不能证明租约有效。发单前复核比对两者，挡住旧连接留下的工作（02 §7.3） |
| 已核验水位 | `verified_seq`：L2 已证明“到这个序号为止，本身份可见事件都已入账”（屏障核验和人工基线的含义是“业务状态已与柜台核对一致”）。来源可以是逐事件、有条件的 `ReplayDoneFact`、屏障核验或人工基线；resync 的 `next_seq − 1` **不是**已核验水位，标的级关闭也不会提升它（02 §6.1、§6.3） |
| StrategyTarget | L3 发出的逻辑目标（book 级的期望暴露 + `exec: ExecProfile \| None`），不含账户、业务类型或委托 |
| ExecProfile / ExecAlgo | **ExecProfile**：目标携带的下单策略选择，包括 `name`、`params`（算法名就是它的标签）、`urgency`、`price_guard_mode`（`CLAMP`/`WAIT`）、`max_quote_age_ms`，以及由 L2 解析后填写的 `profile_id`、`params_canonical`。为 None 时取 book 默认值；越界或能力不支持时拒绝整个目标。**ExecAlgo**：L2 中的算法插件（接口在 `qp_contracts.algo`，实现在 `qp_exec.algo`），是纯状态机，只输出动作建议 |
| OrderIntent / OrderRequest | L2 内部持久化的账户级意图 / 交给 BrokerPort 的、与券商无关的委托。`cid` 对应 Gateway 的 `client_order_id`，`cancel_key` 对应 `client_cancel_id`（02 §5.1） |
| BizGroup | 与券商无关的业务分组（如 `OPEN_LONG_CASH`、`CLOSE_LONG`），在 Actor 内解析为具体的 `OrderBiz` |
| 账户交易门 | Actor 级开关：OPEN（可以产生新单）/ CLOSED（禁止一切新单）。与“策略会话门”“目标状态”“撤单状态”相互独立 |
| 执行域 | `(broker_id, gateway_id, 执行身份)`。cid 唯一性、订单版本比较、游标都只在同一个执行域（及同一个 epoch）内才有意义 |
| 行情信号源 / 交易参考源 | **SIGNAL**：提供策略信号用的行情、K 线和历史数据，可以是外部源（如 TickFlow）或 `qmt_qpd`。**REFERENCE**：提供交易参考事实和参考报价，只能是账户所属券商的交易网关侧（M1 为 `qmt_qpd`） |
| DataStatusEvent | 数据状态事件：`SOURCE_CHANGED` / `GAP` / `STALE` / `RECOVERED`；它们只影响策略信号和告警，不会冻结账户（02 §6.8） |
| S1 / S2 / S3 | 秘钥分类：券商北向凭据 / qp-link 凭据 / 运维凭据（S3-admin 可开可关，S3-freeze 只能冻结；见 01） |

## 8. M1 验收最低清单

实盘放行前必须全部通过，否则不得开放真实资金。

**G. 前置测试门**（锁定版本的 SDK，G4 执行；任一不通过即不得实盘）
- [ ] G1（G-SDK-1）**认证元数据先于 replay 回调**：已认证的会话元数据（`gateway_id`、`seq_epoch`、会话身份）必须在该会话的任何 replay 回调之前交给适配器。做不到时，证明所有 `SERVER_RESYNC` 都会保持冻结、交人工恢复，绝不自动开门（02 §6.1）。
- [ ] G2（G-SDK-2）**阻止跨重连发单**：`place`/`cancel` 只在当前会话立即发送，否则返回 `NotSent`；不存在被排队到下一次连接的请求（02 §6.4）。

**A. 目标与链路**
- [ ] A1 同一 `(strategy, book, generation, target_id)`、不同载荷 → `E_CONFLICT`；同键重发 → 返回原 ACK，且**不延长** TTL；即使 book 默认 profile 已经变更，结果也相同。被拒绝的目标（包括 `E_NOT_READY`、非法 TTL、没有可用默认 profile）作为 `REJECTED` 落库，同键重发返回原拒绝 ACK。代次切换后，`last_target_id` 归零，`book_ver` 继续递增。
- [ ] A2 以下情况都能挡住已排队但未发出的工作（发单前原子复核，02 §7.5）：L3 断线（`conn_gen` 失效）、运维暂停、旧代次（`E_FENCED`）、目标被取代或过期、券商会话变更。
- [ ] A3 L2 重启后，策略子进程随之重启，旧目标转为 `ABORTED{L2_RESTART}`，然后以 FULL 目标重建；不会出现重复路由或跨 book 归因。

**B. 写前落盘与故障注入**（分别注入，均不得重复下单或提前释放预占）
- [ ] B1 崩溃于 `PREPARED`（未调用 SDK）；B2 崩溃于 `DISPATCHING`；B3 Gateway 已落单但 ACK 丢失；B4 业务事件事务已提交但 SDK 游标未刷盘；B5 DB 损坏或与游标/身份错配 → 拒绝启动。

**C. 真实 Gateway 联调**（独立 venv、锁定版本的 Gateway + 模拟 Agent）
- [ ] C1 部分成交；先收到状态、后收到成交；撤单失败后状态回退；更高版本的状态复活。
- [ ] C2 断线前后撤单；账户撤单桶受压时，减险撤单不被饿死。
- [ ] C3 留存裁剪、换 epoch、可见性变化、缓存未刷新、跨日残单：要么走完有界的恢复路径，要么明确保持冻结。以下情况都**不能**直接开门：单次读不到、OFFSET 分页漂移、委托已 ACK、心跳恢复、`next_seq − 1`、`get_debts` 或空列表的结果（它们没有观测时间或水位，必须在静默窗口内重复做完整分页复核，证据不足就保持冻结）。
- [ ] C4 下单结果为 `Unknown` 时，该账户的交易门**立即**关闭，直到该 cid 收敛为确定状态。撤单遇到 `E_RISK_CANCEL_RATE` 时，用同一个 `cancel_key` 退避重试；撤单 ACK 丢失后能通过重发补上 `cancel_key ↔ cancel_uid` 绑定。
- [ ] C5 在 SDK 写入 `replay_done` 游标、但 L2 还没提交 `ReplayDoneFact` 时崩溃：重启后账户**必须停在屏障（`MANUAL_HOLD`）**，不能依靠 `read_events` 或静默扫描自动放行（`read_events` 没有 epoch 和留存覆盖证明，并且会静默裁剪）。`ReplayDoneFact` 存在独立的标记表中，键带启动序号前缀；只有 4 项 `trusted_origin` 谓词全部成立，才能推进 `verified_seq`。
- [ ] C6 屏障在最后一轮扫描之后、提交 `VERIFIED` 之前，分别注入以下变化：就绪度或 `state_ver`、会话、待处理输入、异常、未决撤单。每种情况下屏障都必须退回重扫，不得开门（会话一项包括 `conn_instance` 仍是当前活跃连接实例）。自动关闭时 `verified_seq = MAX(原值, evidence_covered_seq)`，不用收件箱最大序号。人工关闭必须提供柜台证据，证据与 `p_e`/`baseline_id` 的映射要持久化，并且只有 S3-admin 能执行。标的级关闭不改变账户级水位。
- [ ] C7 代次切换：旧代和未来代的目标被记为 `E_FENCED` 审计记录，但不推进当前代次的 `last_target_id`。同一完整键已有记录时，查重**优先于** `E_FENCED`：同载荷返回原 ACK，异载荷返回 `E_CONFLICT`。新代激活后计数归零，`welcome` 给出的提示也是 0；接近 int64 上界时，由运维切换代次或改用新策略名。
- [ ] C8 实际入队前做全部 9 项复核，包括 deadline、账户级暂停（Actor 门以及已知的 Gateway 暂停）、互锁、参考源、`ref_gen` 和新鲜度。注入“`_end()` 之后仍显示 LIVE”的窗口时，连接实例绑定闸门返回 `NotSent`，请求不会被下一个连接发出。
- [ ] C9 撤单的三个栅栏（02 §6.3 的栅栏编号 C1/C2/C3，与本清单的编号无关）：C1（P0/P1）只需已认证会话即可交给 Gateway（允许 `DEFERRED`）；C2 中 P2 需要 LIVE + `READY`，不受新单门限制，P3 需要 LIVE + `READY` + 新单门 OPEN；C3 只用于**已终态**订单的只读查回 `cancel_uid`，在 FROZEN/DEGRADED 时也能执行，未命中时**不新建**撤单。路由在 `H = −200, T = −100` 时判为空头减仓。

**D. 多账户与业务**
- [ ] D1 双账户 SPLIT 不迁移旧仓；旧的资金观测不会被重复放行。
- [ ] D2 被禁用的业务（全部两融指令）没有任何下单路径。
- [ ] D3 同一交易主体的同标的反向在途单互锁（不跨账户轧差）；两个 Actor 并发时也不能同时放行反向单（原子登记）。
- [ ] D4 外部通道未排除时该账户只读。注入外部差额、疑似强平、可卖量被侵占的场景时，monitor（独立用户，经 0660 管理端点 + peer uid 白名单 + 令牌连接）的 `freeze` 必须让 L2 立即关闭对应账户或标的的交易门；冻结在重启后仍然有效；解冻只能由运维在柜台核实之后执行。uid 不在白名单或令牌不符的连接必须被拒绝。
- [ ] D5 内部划转、共享子单、`link_outbox`，以及全部两融业务，在 M1 构建中都没有可达的代码路径。

**F. 数据源**
- [ ] F1 L2 下单所用的涨跌停、`tick_e4`、停牌、交易日历和参考报价，全部来自交易参考源。把外部源配置成 REFERENCE（或者适配器自称 REFERENCE）时，必须在启动阶段就被拒绝。参考事实缺失或无效时，该标的阻塞（`REF_UNAVAILABLE`）；排队期间参考报价过期或 `ref_gen` 变化时，发单前复核失败。
- [ ] F2 外部源中断时发出 `STALE` + `GAP`；运维切换数据源时同时发出 `SOURCE_CHANGED` + `GAP`；`src_seq` 跳号会被识别为缺口，旧 `src_gen` 的迟到数据会被丢弃；同一个 bar 窗口不会混合两个来源；`bars()` 跨越来源边界时带分段和 `source_changed` 标记；`require_single_source=True` 时返回错误。
- [ ] F3 外部源中断不会冻结任何账户，也不会阻塞 L2 执行；交易参考源中断时，相关标的阻塞（`REF_UNAVAILABLE`/`QUOTE_STALE`），不会改用外部数据。
- [ ] F4 外部数据源的令牌只存在于 qp-data 进程（S1-data）中；策略进程和 CI 中都没有令牌，策略进程也没有网络访问能力。

**E. 现场小额核验**（纸面撮合不能代替）
- [ ] E1 CREDIT 字段的单位与缺失值、资金冻结与解冻、实际费用及归属，均在真实柜台小额核对。
- [ ] E2 紧急停机手册演练：先关新单 → 逐单撤单 → 核验终态与迟到成交。

## 9. 待拍板事项

1. **首期是否必须开放融资、融券、还款/还券中的任一项**。默认否。若必须开放，对应的资源、合约与柜台验证一并成为 M1 放行条件。
2. **能否取得券商侧的账户独占证明或全量委托通道**。不能证明账户独占且对账覆盖不全时，该账户只读。
