# 00 · quant-platform 系统总览

> 文档版本：架构 v2.0（可信单机桌面平台基线）。
> 适用基线：qmt-gateway `main@28ec12d`（北向协议 `qgw-nb/1`，独立 SDK wheel `qmt-gateway-sdk`）。
> 本系列共 7 份文档（00–06），口径统一；如有冲突，以本文 §6「全局不变量」与 §7「术语」为准，并按 §3 索引同步修订对应文档。

## 1. 定位与运行前提

quant-platform 是 qmt-gateway（下称 Gateway）的上游策略与执行平台，以独立仓库 `trades-platform/quant-platform` 交付，采用 uv workspace 多包结构。核心目标：

- **多策略共用账户**：多个自有策略共享同一批券商物理账户（STOCK 普通账户与 CREDIT 信用账户），由平台负责策略级归因、预占、配额、互锁与安全停机。
- **可信单机桌面运行前提（P0）**：
  - 平台运行在受控单机 Windows x64（含 Windows 家庭版）已登录桌面会话中，本机无不可信进程；
  - 全部策略为自有代码，内部模块与角色之间**不设鉴权、令牌与权限裁剪**；
  - 进程边界**仅**出于四类工程理由设立：**故障域隔离**（第三方库/策略崩溃与泄漏不拖垮写者）、**性能隔离**（Python GIL 与事件循环争用）、**生命周期解耦**（换代/重启不连带写者）、**Gateway 会话约束**。
- **交易正确性红线零退让**：去鉴权不削弱任何交易安全与账本不变量（单写者、`synchronous=FULL`、`cid` 永不复用、双层预占、跨账户互锁、G-SDK-1/2、`UNKNOWN` 立即关门、冷启动默认关门、未排空不停机、契约零 `float`）。

平台不替代 qmt-gateway，也不重写 Gateway 已有的能力（券商连接、补发、幂等、LVC 行情聚合、账户级硬风控）。

## 2. 与 qmt-gateway 的职责边界

| 能力 | qmt-gateway（下称 Gateway） | quant-platform | 说明 |
|---|:-:|:-:|---|
| QMT/柜台接入、Agent 管理、`passorder` 映射 | ✔ | ✘ | 平台只通过北向 SDK 访问 |
| 订单状态机、`(strategy_id, client_order_id)` 幂等（INV-6） | ✔ | 复用 | Gateway 幂等仅在同一个库内成立，丢库或换 epoch 后不保证；平台因此永不复用 `cid`，换执行域/epoch 禁止原键重放（02 §2.1） |
| seq 事件日志、补发、纪元/resync | ✔ | 复用（经 SDK） | 平台把收件箱与投影写前落盘后才推进游标 |
| 账户级硬风控（单笔、价格笼子、日内买入、敞口、两融比例、挂单数、频控、Kill Switch） | ✔ | ✘（仅做更严软限） | Gateway 是最后一道防线 |
| **交易参考事实**（涨跌停、`tick_e4`、停牌、T+0、交易日历）及 qp-exec 下单定价/护栏参考报价 | ✔（**权威源**） | 消费（只读） | **交易参考由 qp-exec 直接从交易网关订阅（`RefCache`）**，永不用外部行情源替代或兜底；参考缺失时相关标的阻塞 |
| 策略侧外部行情信号（如 TickFlow）：历史 K 线、tick、高频/大标的池行情 | ✘ | ✔（`qp-data` 对接） | 卸载 QMT heavy gate；**信号只在 `qp-data` 一处消费与扇出**，外部 API 令牌只由 `qp-data` 解密 |
| 策略信号、目标仓位、组合 | ✘ | ✔ | Gateway 中不得出现策略逻辑 |
| 策略级配额、资金/可卖量/两融资源**预占**、跨账户互锁与归因 | ✘ | ✔ | Gateway 不原子预占现金、可卖量或券源 |
| 下单算法（`ExecProfile` / `ExecAlgo`）、P0–P3 撤单调度 | ✘ | ✔ | 不同策略可配置不同下单算法 |
| 运维强停：Gateway 账户/全局 pause | ✔（Gateway 运维面） | 告警 + 本地暂停/冻结/排空 | 外部/手工委托只能在券商侧处理，`qpx` 绝不代撤 |

依赖方向单向：**平台 → `qmt-gateway-sdk` wheel → `qgw-nb/1`**。Gateway 不知道平台策略的存在；平台全部委托在 Gateway 中统一归属执行身份 `qpx-<execution_group>`。

## 3. 文档索引（全系列 7 份）

| 编号 | 文件 | 负责口径 |
|---|---|---|
| 00 | `00-overview.md`（本文） | 定位与 P0 前提、Gateway 边界、对等进程拓扑、H1/H2 宿主、分期范围、全局不变量、术语、M1 验收最低清单 |
| 01 | `01-workspace-and-packaging.md` | uv workspace 9 包（8 核心 + `qp-web`）、import-linter R1–R9、ruff 策略禁用清单、不可变版本化 `venv-qp` 与策略环境 `envs/<env_id>/`、统一 `qp_boot.py`、SDK wheel 锁定、G1–G4 与 W0 门禁、分块 DPAPI `secrets.toml`、Job 托管 |
| 02 | `02-contracts-and-link.md` | `qp_contracts` 领域模型、定点数、规则表、端口协议、统一策略接口契约、共享 `wire` 严格帧、`qp-link/1`（继承 stdio + `init → hello → welcome`）、`qp-ctl/1`（回环 TCP 视图/动作/事件） |
| 03 | `03-exec-and-ledger.md` | `qp_exec` 执行中台：Router、Account Actor、双层预占、跨账户互锁、立即单片单次 `FULL` 提交、`ExecAlgo`、`RefCache`、P0–P3 撤单调度、守恒分账、子进程生命周期托管 |
| 04 | `04-persistence-and-recovery.md` | SQLite WAL 单写者与 `<exec_db>.lock`、可执行 `user_version = 1` DDL 与加固触发器、四层会话写栅栏（G-SDK-1/2）、`UNKNOWN` 收敛、恢复屏障、内部驱动停机状态机与冷启动对照表 |
| 05 | `05-data-monitor-and-sim.md` | `qp_data`（TickFlow SIGNAL + `qmt_qpd` 兜底、防混料、回环 TCP `DataFeed`）、`qp_monitor`（qp-exec 进程内独立 `qpm` 对账器、可卖侵占去重、Webhook + 机外死人开关心跳）、`qp_broker_sim`（同构仿真、G3 故障注入与双跑比对） |
| 06 | `06-web-and-deploy.md` | `qp-web` 对等进程入口与离线语义、8 路由信息架构与全模块可观测、缓存/SSE 实时模型、Web 写操作边界与 HTTP 防护、静态策略发布/向导/6 阶段不可变环境构建、React 前端工程与双主题 Token |

阅读顺序：00 → 02 → 03 → 04 → 01 → 05 → 06。

## 4. 总体分层与进程拓扑

平台逻辑上切分为三个独立故障域：**交互入口（`qp-web`）**、**交易面（`qp-exec` + Gateway + Agent）**、**信号面（`qp-data` + 策略宿主 × N）**。常驻进程共 **3 + N 个**，没有常驻监督器。

```mermaid
flowchart TB
  USER["用户 / 浏览器 (仅 127.0.0.1)"] --> WEB["qp-web (独立对等进程 · 入口与拉起者)<br/>Starlette + uvicorn · React SPA（构建期 Vite，运行期零 Node）<br/>不托管 qp-exec · 无生死依赖 · 不读库不解秘钥"]
  WEB -.->|"脱离方式拉起 (不进外层 Job)"| EXEC
  WEB -->|"qp-ctl/1 (127.0.0.1 双连接: read/watch + write)"| CTL

  subgraph TREE["交易进程树（qp-exec 自持 KILL_ON_JOB_CLOSE Job，唯一写者）"]
    subgraph EXEC["qp-exec（根进程 · 交易面自给自足）"]
      CTL["qp-ctl/1 服务端 (回环 TCP)"]
      LINK["qp-link/1 服务端 (继承 stdio)"]
      ROUTER["Account Router"]
      ACT["Account Actor × 物理账户<br/>预占 · ExecAlgo · P0-P3 撤单 · 互锁 · 分账"]
      J["Journal (SQLite WAL FULL + exec.db.lock)"]
      REF["RefCache (qp_exec.ref)<br/>qpx 会话直订参考报价/合约/日历"]
      RECON["Reconciler (qp_monitor 包)<br/>独立 qpm 会话 · 仅持 freeze 端口"]
      ALERT["有界告警线程<br/>Webhook + 机外死人开关心跳"]
      CTL --> ROUTER --> ACT --> J
      LINK --> ROUTER
      REF --> ACT
      RECON -- "进程内 freeze 端口" --> ACT
      ACT --> ALERT
    end

    DATA["子进程 qp-data<br/>TickFlow (SIGNAL) + qpd (兜底/策略参考)<br/>回环 TCP DataFeed · stdio 健康上报"]
    HOSTA["策略宿主子进程: strategy A<br/>qp_cli.host + 封存环境 env_id"]
    HOSTB["策略宿主子进程: strategy B"]
    EXEC -- "派生 + Job 继承 + stdio 控制通道" --> DATA
    EXEC -- "派生 + Job 继承 + 继承 stdio qp-link/1" --> HOSTA & HOSTB
    DATA -- "DataFeed (127.0.0.1 TCP)" --> HOSTA & HOSTB
  end

  EXEC -- "qpx-group (交易+参考) / qpm-group (只读 observe_all)" --> GW["qmt-gateway (独立进程/venv)"]
  DATA -- "qpd-group (只读 allow_download)" --> GW
  EXT["外部行情源 (TickFlow)<br/>令牌仅 qp-data 解密"] --> DATA
  SIM["qp_broker_sim (仿真 BrokerPort)"] -. "离线回测/G3 内存回环替换" .-> ACT
```

**端到端下单热路径（3 跳）与延迟分解**（`qp-web` 与 `qp-data` 完全不在热路径上，增加 0 跳 / 0 次 `FULL` 提交）：

```mermaid
flowchart LR
  subgraph HOT["下单关键路径 (共 3 个本机单向 IPC 边界)"]
    HOST["策略宿主进程<br/>submit(StrategyTarget)"]
    EXEC["qp-exec Account Actor (串行零让出)<br/>本地读 RefCache (0 RPC)<br/>预占 + 互锁 + cid + 9 项复核<br/>立即单片 1×FULL (约 3-10ms/次)<br/>重验时间/conn_instance"]
    GW["qmt-gateway<br/>qpx SDK 入队<br/>G-SDK-2 活跃连接绑定"]
    AG["qmt_agent / 大 QMT<br/>Agent 泵拍 (预算 10-20ms)<br/>passorder"]
    BRK["券商柜台<br/>(外部 50-300ms)"]
    HOST -->|"跳 1 (平台唯一可控)<br/>继承 stdio qp-link/1<br/>预算 0.5/1.5ms"| EXEC
    EXEC -->|"跳 2 (Gateway 边界)<br/>qgw-nb/1 SDK<br/>t0→tE 预算约 4/15ms"| GW
    GW -->|"跳 3 (Gateway 边界)<br/>回环 TCP<br/>t0→tPass 预算约 18/43ms"| AG
    AG --> BRK
  end

  subgraph OFF["热路径之外 (+0 跳 / +0 FULL)"]
    WEB["qp-web (127.0.0.1)<br/>只读不可变快照 + RO WAL 线程"]
    DATA["qp-data (TickFlow + qpd)<br/>仅向策略宿主扇出信号行情"]
  end

  WEB -. "qp-ctl/1 快照与 SSE (不阻塞 Actor)" .-> EXEC
  DATA -. "DataFeed 信号流 (故障不冻账户)" .-> HOST
```

### 4.1 逐进程职责与设立理由

| 进程 | 归属 | 设立理由（非安全） | 崩溃/重启影响 |
|---|---|---|---|
| **`qp-web`** | 独立对等进程（入口与拉起者） | 故障隔离（Web 框架/HTTP/浏览器扇出不拖垮写者）+ 生命周期（qp-exec 挂掉时仍能看“最近已知”并重新拉起；交易时段可热升级 Web） | 崩溃对交易零影响，qp-exec 60s 后发 Webhook；重开即恢复 |
| **`qp-exec`** | 交易进程树的根（唯一写者） | 唯一 SQLite 写者；只装第一方代码 + SDK + stdlib；自建 `KILL_ON_JOB_CLOSE` Job 回收全部子进程 | 重启必过冷启动与恢复屏障；**不自动拉起策略** |
| **`qp-data`** | `qp-exec` 的子进程 | 故障隔离（TickFlow 第三方外网 SDK 崩溃/卡死/OOM 不碰写者）+ GIL（行情解码/聚合/N 路扇出不占 qp-exec 循环）+ 生命周期（重启/换源不连带 qp-exec） | 崩溃由 qp-exec 退避重启，策略收 `STALE + GAP`，qp-exec 定价与挂单不受影响 |
| **策略宿主 × N** | `qp-exec` 的子进程（每策略 1 个） | GIL 隔离（numpy/因子计算不卡死 qp-exec 与其他策略）+ 崩溃隔离 + 生命周期（**换代 = 换进程**，彻底释放内存与 C 扩展） | 崩溃转 `STOPPED(CRASHED)`，qp-exec 仅 P1 清理该策略挂单，**不自动重启** |

**为什么 `qp-monitor` 与交易参考报价留在 `qp-exec` 内**：
- **对账器（`qp_monitor` 包）**：第一方纯 Python 代码、无额外原生依赖；数据路径独立靠单独的 `qpm` 会话，代码独立靠 R1 包边界（只拿到 `MonitorEventPort`、`LedgerReadPort`、`ExecControlPort.freeze`，拿不到解冻）。若 qp-exec 卡死或整机断电，独立本机进程也无法冻结任何东西，该看门狗职责改由**机外死人开关心跳**承担（覆盖面严格更大）。若实测出现争用，仅改 `qp_cli` 装配即可拆回子进程，契约不变。
- **交易参考报价（`RefCache`）**：qp-exec 直接通过 `qpx` 会话订阅 WORKING 目标与在途持仓标的的参考报价、合约与日历，把 TickFlow 的故障域从交易可用性中彻底切除；若 X1 实测 `qpx` 叠加报价影响委托 RPC，退路为第二条只读网关连接，不回退 TickFlow。

### 4.2 Gateway 三执行身份（Gateway 约束，口令两两不同）

| 身份 | 持有进程 | `can_trade` | `observe_all` | `allow_download` | 用途 |
|---|---|:-:|:-:|:-:|---|
| `qpx-<execution_group>` | `qp-exec` | ✔ | ✘ | ✘ | 唯一交易身份 + qp-exec 交易参考订阅；`allowed_accounts` = 本组物理账户（≤64）；`cancel_on_disconnect: true`、`duplicate_session: reject` |
| `qpm-<execution_group>` | `qp-exec`（对账器） | ✘ | ✔ | ✘ | 独立旁路对账与越权身份捕获（独立游标） |
| `qpd-<execution_group>` | `qp-data` | ✘ | ✘ | ✔ | 策略侧日历/合约、历史兜底与备选行情 |

`<execution_group>` 不随主机、进程或策略代次变化；qp-exec 业务库与 SDK 游标文件与该身份绑定迁移和备份。

### 4.3 宿主模式（H1 首选 / H2 备选）与两类启动入口

- **H1（M1 首选，已登录桌面进程）**：大 QMT 与 Gateway Agent 本身运行在已登录桌面会话中。
  - 开机启动项（`HKCU\...\Run` 或“启动”文件夹）只执行 **`qp up --web-only`**，仅确保 `qp-web` 运行，**绝不自动启动 qp-exec**；
  - 人工执行 `qp up` 或在 Web 页面点击“启动平台”，以脱离控制台、不继承句柄的方式拉起 `qp-exec`；
  - `qp-exec` 启动早期（建自己的 Job 之前）调用 `IsProcessInJob(GetCurrentProcess(), NULL, ...)`：生产配置下若已处于任意外层 Job（或查询失败）一律拒启，防止关闭终端或杀掉 Web 时连杀 qp-exec；通过后建立并加入自持的 `KILL_ON_JOB_CLOSE` Job，独自持有最后一个句柄，子进程继承成员关系；
  - `<exec_db>.lock` 是“能否启动 qp-exec”的唯一裁定者，任何一方均无“强杀旧进程/删锁”路径；
  - 计划停机由 `qp down` 或 Web 发出 `shutdown`，qp-exec 内部排空后写 `STOPPED_CLEAN/1` 自停；强杀、注销或断电一律按未清洁退出在冷启动关门。
- **H2（备选，单 SCM 服务）**：仅在明确需要独立于桌面会话托管 qp-exec 时采用，不同时维护两套部署。将 `qp-exec` 包装为**唯一一个** Windows 原生 SCM 服务（纯 stdlib `ctypes` 宿主 `qp_cli.winsvc`，`DEMAND_START`，默认无自动重启），**永不向 SCM 开放外部停止控制**，停机同样只走 `qp-ctl` 的 `shutdown` 内部排空自停，系统关机通知只触发同一内部排空流程；qp-exec 核心代码与 H1 完全一致。

- **运维落地（`deploy/windows/`、`qp_cli.winsvc`）**：
  - H1 用 `deploy/windows/install-login-item.ps1` 只写当前用户 `HKCU\...\Run\QuantPlatformWeb`，内容是 `qp.cmd up --web-only`，不需要管理员权限，`-Uninstall` 移除；
  - `qp.cmd` 以 `-I -S` 基础解释器加 `qp_boot.py --root app:<CURRENT>` 调用 `qp`，不含强杀、删锁或接受配置的路径。
  - H2 `python -m qp_cli.winsvc install|uninstall|query|run` 目前是**非生产脚手架**，安装须显式 `--i-understand-scaffold`：
    - 单一 `DEMAND_START` 服务，无故障恢复动作，只接受 `PRESHUTDOWN`（`sc stop` 被拒）；
    - 已登记 H1 启动项、qp-exec 在跑或同名服务已存在时拒绝安装（rc 5）；
    - 启动期间持续上报 `START_PENDING` 检查点，`run_exec` 就绪后才报 `RUNNING`；启动被拒以服务专用退出码报 `STOPPED`，绝不自动重启；
    - `PRESHUTDOWN` 处理只置 `STOP_PENDING` 并唤醒独立线程，发出与 `qp down` 相同的审计 `shutdown`（原因 `os_preshutdown`）；
    - `--preshutdown-ms` 默认 180000，范围 [30000, 600000]。
  - 投入生产前须完成 Windows 现场核验：SCM PID 即调度器 PID、服务进程不在外层 Job、服务身份下的 DPAPI 秘钥投放、`PRESHUTDOWN` 时序与预算。

**与 `qmt-gateway-web` 的切分（X2 上线门）**：
- `qp-web` 仅提供到 Gateway Web 的外链，不反向代理、不共享凭据。
- **生产环境禁止存在可访问、有效的 Gateway `order_loop` 写路径**（基线 `qmt-gateway@28ec12d` 不运行包含该路由的生产 Gateway Web），否则会以非 `qpx` 身份写入平台账户破坏单写者。由独立 Gateway 运维交付拒绝证据，平台只读核对。

## 5. 分期范围

### 5.1 M1 · 单机单写者实盘 + 本地 Web 控制台（含 WM-A / WM-B / WM-C）

| 维度 | M1 交付范围 | 明确推迟（M2 / M3+） |
|---|---|---|
| 部署与宿主 | 单机 Windows x64（含家庭版）H1 登录桌面进程（备选 H2 单 SCM）；`qp-web` 与 `qp-exec` 对等运行；单执行组 `qpx-<group>` 管理多物理账户；单一 `secrets.toml`（当前用户分块 DPAPI） | 跨机、多 qp-exec 节点、自动故障切换、POSIX 生产部署 |
| 账户与业务 | STOCK `BUY`/`SELL`；CREDIT 经柜台实测验证的 `COLLATERAL_BUY`/`COLLATERAL_SELL`（显式担保品，不依赖别名） | 两融开平仓与还款还券（`MARGIN_BUY`/`SHORT_SELL`/`SELL_TO_REPAY`/`BUY_TO_RETURN`/`RETURN_STOCK`/`DIRECT_REPAY`，无可达代码路径） |
| 委托与算法 | 仅 `PriceType.LIMIT`；默认 `DirectLimit`（单 `(账户, strategy, book, 标的)` 至多 1 张活动单，支持 `max_slice_qty` 顺序切分）；`TwapFixed`、`LimitWithChase` 须通过 G3 仿真并在 book 白名单显式放行；越界拒收整个目标 | 市价/保护价、`VwapCurve`/`PovDynamic`/`Iceberg`、越界自动降级、算法进度跨重启恢复 |
| 目标与路由 | 仅 `FULL` 目标；每策略 1 个固定 `book`（配置随代次版本化）；仅静态 `SPLIT` 路由（不迁仓、不提前取整）；禁止共享子单与内部划转（无可达代码路径） | `DELTA` 目标、多 book、`SHADOW` 影子代次、`PRIMARY_FAILOVER`、共享子单、内部划转 |
| 链路与控制 | `qp-link/1` 走继承 stdio 管道 + `init → hello → welcome`；`DataFeed` 走回环 TCP + `feed_changed`；`qp-ctl/1` 走 `127.0.0.1` 回环 TCP（无鉴权、`ctx` 校验、`audit_log.request_key` 去重 + 精确版本 CAS）；禁用 `link_outbox` | 持久回报 `link_outbox` 重放、TLS/mTLS、远程访问鉴权 |
| 数据源 | `qp-exec` 内 `RefCache` 直连网关获取 `REFERENCE`；`qp-data` 子进程对接 `TickFlow`（`SIGNAL` 静态绑定）与 `qmt_qpd`（兜底），按需拉取缓存、七周期（`1m`–`1d`）聚合、源头直取等比前复权（`NONE` / `FRONT_RATIO`，平台不本地复权）、防混料、`SOURCE_CHANGED`+`GAP` | Parquet/DuckDB 历史库、ZMQ PUB/SUB 总线、离线批量下载、多源自动热切换 |
| Web 与策略部署 | `qp-web`（WM-A 只读与离线语义 + WM-B 关门/`MANUAL` 解除/停机/策略启停切代 + WM-C 静态 wheelhouse 创建向导、不可变 `envs/<env_id>/` 6 阶段构建、上次运行清单）；`warm-paper`（默认）/`warm-charcoal` 双主题（不跟随系统深色）；M1 禁破坏性环境删除（仅 `gc --list`） | 带互斥锁的环境删除（静态发布模型始终不在运行期构建源码） |
| 告警与验证 | qp-exec 有界告警线程 → Webhook + 机外死人开关心跳；离线同仿真双跑规范化意图日志与期末账本等价验证（G3）；Windows Home 实机验证（G4） | 实时纸面、`qp replay` 逐输入实盘回放 |

### 5.2 M2 · 本机能力扩展

- 按“账户 × `OrderBiz`”逐项解禁两融（须先完成柜台字段、券源、维持担保比例与异步释放实测）；
- `SHADOW` 影子代次与晋升、`link_outbox` 回报重放、`DELTA` 目标、多 book、持久化算法进度；
- `VwapCurve`/`PovDynamic`/`Iceberg` 算法插件、显式开关下的现金现货内部划转与完整 `merge_key` 共享子单；
- `qp_data.store`（Parquet/DuckDB 历史落盘，只保存数据源给出的价格，不做本地复权）、ZMQ PUB/SUB 总线、多源优先级自动热切换；
- 实时纸面与 `qp replay` 逐输入回放；满足跨进程互斥条件的环境 GC 删除。

### 5.3 M3+ · 跨机、多节点与多券商

- 跨机访问须引入 mTLS、通道鉴权与带快照边界的完整重放，重新评估 P0 安全边界；
- 多 qp-exec 按物理账户分区，须具备外部可验证的单写者 fencing 与一致状态迁移流程；
- 非 QMT 券商新增 `qp_broker_<x>` 实现 `BrokerPort` 并按 `reference_source[broker_id]` 提供交易参考源。

## 6. 全局不变量（全系列共同遵守）

1. **账户单写者**：每个物理账户只能由 `qp-exec` 内的唯一 `AccountActor` 写入；`<exec_db>.lock` 早于开库、晚于全部连接与任务关闭释放，绝不删锁；策略宿主永不绕过 qp-exec 下单；生产 Gateway 禁用 `order_loop`（X2）。
2. **写前落盘与 `synchronous=FULL`**：目标、意图、`cid`、预占、方向锁、撤单键必须先提交 SQLite WAL `FULL` 事务，再调用 SDK；业务事件收件箱与投影提交后才推进 SDK 游标。允许对立即发出的单片合并提交减少屏障数，但绝不降低 `FULL` 耐久级别或先发后补账。
3. **Fail-closed**：断线、游标缺口、resync、可见性变化、账户未就绪、对账未收敛、SQLite/I/O 写错、外部差额、`UNKNOWN`——只要出现任一不确定性，账户新单门立即关闭（`FROZEN`），禁止一切新单（含减仓新单）与 P3 改价撤单；本身份已知委托撤单走独立 C1/C2/C3 栅栏。证据不足时保持 `MANUAL_HOLD`。
4. **`UNKNOWN` 立即关门不释放**：结果未知的委托同事务保留全部预占与方向锁并立即关闭该账户交易门，直到收敛为确定状态；默认不换键也不原键重发；告警阈值（30s/60s）仅用于升级，不是继续发单宽限期。
5. **不跨账户轧差，同主体反向互锁**：只在同账户内核算资源；同一交易主体跨物理账户的同标的反向在途单在 `symbol_direction_locks` 原子登记拦截，覆盖 `PREPARED` 至终态核验完毕（含 `UNKNOWN`）。
6. **契约零 `float` 与定点数**：价格/金额用 `_e4`（1 元 = 10 000），权重/因子/费率细分用 `_e8`（1.0 = 10⁸），滑点/比例用 `_bp`（1 bp = 10⁻⁴），时间用 `_us`/`_ms`，频率用每分钟整数（`orders_per_min`/`cancels_per_min`）。HTTP/SSE 双向整数一律编码为十进制字符串防 JS `2⁵³` 精度丢失。
7. **数据源角色隔离与标记**：交易参考事实与 qp-exec 定价报价**仅**来自交易网关侧 `REFERENCE` 源（qp-exec `RefCache`），外部数据源（TickFlow）在任何里程碑只作 `SIGNAL`；参考缺失阻塞 `REF_UNAVAILABLE`；切源或断流必发 `SOURCE_CHANGED`/`GAP` 且严禁同窗混拼 Bar；外部源故障只影响信号，绝不冻结账户。
8. **唯一 SDK 入口与秘钥卫生**：全仓只有 `qp_broker_qmt` 允许直接 `import qmt_gateway`；`qmt-gateway` 服务端与 `qmt-gateway-sdk` 严禁在同一环境共装。仓库/CI/命令行/环境变量/日志严禁出现明文秘钥与实盘账号；单一 `secrets.toml` 按段用当前用户 DPAPI 加密，qp-exec、`qp-data` 按需解密，`qp-web` 不解任何段。
9. **停机排空与冷启动关门**：未完成逐单 P0 撤单与静默双扫并在串行提交点核验排空谓词之前，绝不写入 `STOPPING` 或宣告停机完成；`SHUTDOWN` 与 `EMERGENCY` 暂停跨重启有效；非清洁退出冷启动全账户进入 `MANUAL_HOLD`；平台重启后**绝不自动启动任何策略**，须人工按“上次运行清单”逐个确认恢复。
10. **进程边界与 Web 不越权**：`qp-web` 与 `qp-exec` 对等运行无生死依赖；`qp-web` 不直开交易库/WAL/游标，不另开 Gateway 会话，仅通过 `qp-ctl/1` 交互；需要人提供外部柜台证据或停机核验记录的开门动作（`barrier_close`、`unfreeze`、`shutdown_verify`、非 `MANUAL` 暂停的 `resume`）绝不暴露 Web 路径。

## 7. 术语

| 术语 | 定义 |
|---|---|
| `qp-exec` | 执行写者进程（交易进程树的根）；旧的“第 2 层”缩写昵称已废止，因其在行情领域指 Level-2 行情，易混淆，不得再用 |
| `book` | 策略内子组合（`BookId`）；M1 每策略 1 个固定 book。book 归因键为 `(strategy_id, book)`；活动单索引为 `(account_id, strategy_id, book, symbol)`；账户级资源以 `account_id` 为键 |
| `generation` | 策略代次（≥1，无代次 0），不可变绑定 `spec = {wheel_sha256, entry_point, env_id, params_hash, book_cfg_hash}`；**配置即代次**，改参数或 book 配置均通过新代次 + `strat_switch` 生效 |
| `run_id` | 子进程实例标识 `"<boot_seq>:<n>"`，每个策略在一次 qp-exec 启动内单调递增，用于过滤迟到的派生/EOF/崩溃回调及钉住停止/重启目标 |
| `conn_gen` | 策略会话内存租约 `"<exec_boot_id>:<n>"`（索引必须带 `strategy_id`），仅存于 qp-exec 内存，重启换 128 位 `exec_boot_id` 自动失效；意图列仅存审计与复核快照 |
| `verified_seq` | 已核验水位：qp-exec 已证明“到此序号为止本身份可见事件已入账”，来源为 `EVENT \| REPLAY_DONE \| BARRIER_VERIFIED \| BASELINE`；`resync.next_seq - 1` 与标的级解冻均不抬高它 |
| `StrategyTarget` | 策略宿主提交的逻辑目标（book 级期望暴露 + `exec: ExecProfile \| None`），不含账户、业务类型或委托 |
| `ExecProfile` / `ExecAlgo` | 目标携带的下单策略选择（`name`, `params: AlgoParams`, `urgency`, `price_guard_mode`, `max_quote_age_ms`）与 qp-exec 内纯状态机算法插件 |
| `OrderIntent` / `OrderRequest` | qp-exec 持久化账户级意图 / 交给 `BrokerPort` 的中立委托；`cid` 对应 `client_order_id`，`cancel_key` 对应 `client_cancel_id` |
| `BizGroup` | 券商无关业务分组（M1 仅启用 `OPEN_LONG_CASH`、`CLOSE_LONG`），在 Actor 内经 `rules.resolve_biz` 映射为显式 `OrderBiz` |
| `RefCache` / `ref_gen` | qp-exec 进程内交易参考缓存；`ref_gen` 在会话重建、刷新、退订重订或数据失效时递增（不等于 `conn_instance`），发单前必须核验未变且新鲜 |
| `qp-ctl/1` | qp-exec 本机回环 TCP（`127.0.0.1`）无鉴权控制与观测协议，与 `qp-link/1` 共用 `qp_contracts.wire` 严格帧，通过 `ctx` + `audit_log.request_key` + 精确版本 CAS 防止误连与陈旧写 |
| `env_id` | 策略封存环境内容哈希（覆盖构建规则版本、Python/ABI、平台、策略 wheel、全部宿主运行时 wheel、完整锁文件），对应不可变目录 `envs/<env_id>/` |
| `last_run` | qp-exec 启动事务对紧邻上一次启动（`boot_seq - 1`）中处于 `RUNNING` 策略留下的恢复候选清单，供人工逐个确认启动 |

## 8. M1 验收最低清单

实盘放行前全部通过，否则仅限仿真或只读运行。

**G. SDK 前置测试门（锁定版 SDK，G4 实测）**
- [ ] **G-SDK-1** 认证元数据先于 replay 回调；否则证明 `epoch=None` 下所有 `SERVER_RESYNC` 一律 `MANUAL_HOLD` 转人工。
- [ ] **G-SDK-2** 阻止跨重连发单：`place`/`cancel` 严格绑定活跃底层 `conn_instance`，连接结束或更换立即返回 `NotSent`。
- [ ] **G-SDK-3** 同进程运行双 `GatewayClient`（`qpx` + `qpm`）且 `qpx` 直订参考报价/合约/日历可用；在报价峰值叠加 `qpm` 补发时实测委托与 P0/P1 尾延迟，不达标则启用文档退路（拆回子进程或独立只读连接）。

**A. 目标、链路与代次**
- [ ] **A1** `(strategy, book, generation, target_id)` 异载荷返回 `E_CONFLICT`；同键重发返回原 ACK 且不延长 TTL；拒绝目标（含 `E_NOT_READY`/非法 TTL/无法解析 profile）落库 `REJECTED` 幂等返回；换代后 `last_target_id` 归零、`book_ver` 递增。
- [ ] **A2** 继承 stdio 上跑通 `init → hello → welcome`；宿主挂载环境前先隔离 stdio，启动钩子向 stdout 打印不污染协议流；9 项发单前复核挡住断线、旧代、过期、暂停、换会话、参考失效。
- [ ] **A3** qp-exec 重启后旧目标转 `ABORTED{EXEC_RESTART}`，全部策略重置为 `STOPPED` 并记 `last_run`，**无自动派生**；人工确认恢复后以 `FULL` 重建。

**B. 写前落盘与崩溃注入**
- [ ] **B1–B4** 分别在 `PREPARED`（排队片）、`DISPATCHING` 提交后入队前（含单次提交快路径）、Gateway 已落单丢 ACK、事件提交后游标未刷盘注入崩溃，均不重复下单、不提前释占；B2 按不确定发送收敛为 `UNKNOWN` 核验。
- [ ] **B5** DB 损坏、锁冲突、身份/游标错配或 DPAPI 解密失败 → 拒绝启动（专用退出码，不删锁、不降级）。

**C. 真实 Gateway 联调（双 venv + 模拟 Agent）**
- [ ] **C1–C2** 部分成交、先终态后成交明细、撤单失败回退、高版本状态复活；低速撤单桶（`burst=1`）不死锁，P0/P1 3:1 WDRR 保证 P1 ≥25% 有界服务。
- [ ] **C3–C6** `SERVER_RESYNC`/裁剪/换 epoch/可见性变化/未刷新缓存/`get_debts` 或空列表无水位 → 均保持 `MANUAL_HOLD`；`UNKNOWN` 同事务关门不释放；`seq_store > verified_seq` 强制 `MANUAL_HOLD`；`ReplayDoneFact` 独立表 + 4 项 `trusted_origin`；屏障提交 `VERIFIED` 前 5 项原子重验；标的级解冻不抬账户水位。
- [ ] **C7–C9** 旧代/未来代 `E_FENCED` 不推高当前 `last_target_id`；`E_RISK_CANCEL_RATE` 沿用稳定 `cancel_key` 重试；C1/C2/C3 三撤单栅栏（C3 仅限 `BROKER` 实证终态单）；路由空头减仓与混合持仓归零正确。

**D. 多账户、账本与对账**
- [ ] **D1–D3** 双账户 SPLIT 不迁仓；禁用的两融业务无可达路径；同主体跨账户同标的反向单经 `symbol_direction_locks` 原子互锁。
- [ ] **D4** qp-exec 内嵌 `qp_monitor` 对账器通过独立 `qpm` 会话捕获越权 owner、外部差额、强平与可卖侵占（扣除 `covered_by_broker_obs`），经进程内 `freeze` 端口同事务写屏障关门；机外死人开关心跳在断网/断电/qp-exec 卡死/`qpm` 失活时触发外部告警。
- [ ] **D5** M1 构建中内部划转、共享子单、`link_outbox` 与两融业务均无可达代码路径；A/B 档 `FEE_OVERFLOW` 止损持久化生效。

**F. 数据源与分流**
- [ ] **F1–F3** `RefCache` 独占 `REFERENCE`，外源配置成 `REFERENCE` 启动拒启；参考缺失/过期/`ref_gen` 变更阻塞发单；TickFlow 故障发 `STALE+GAP` 不冻账户；切源或 `qp-data` 重启经 `feed_changed` 发 `GAP`/`SOURCE_CHANGED`，严禁同窗混拼 Bar，`require_single_source=True` 跨源报错。
- [ ] **F4** TickFlow 令牌仅在 `qp-data` 解密，策略进程、qp-exec、Web 与 CI 均不接触外部源令牌。

**W. Web 控制台、部署与 Job 托管**
- [ ] **W1** 对等生死：`qp-web` 被杀或终端关闭时 `qp-exec` 继续运行；`qp-exec` 被杀时 `qp-web` 正常存活并按离线规则显示“最近已知 + `STALE`”（含“上轮清洁、本轮启动即崩”）；并发启动由 `<exec_db>.lock` 唯一裁定。
- [ ] **W2** 外层 Job 自检与子树回收（W0-03）：无外层 Job 时正常启动，杀掉 `qp-exec` 后 `qp-data` 与全部策略宿主全部退出；处于任意外层 Job（含嵌套）或查询失败时生产配置拒启。
- [ ] **W3** `qp-ctl` 写语义：`ctx` 失配返 `E_STALE_CONTEXT`；`audit_log.request_key` 同键同摘要幂等、异参 `E_CONFLICT`；双策略激活共享配额串行拒超；`MANUAL` 暂停解除带影响预览，非 `MANUAL` 暂停与 `barrier_close`/`unfreeze` 无 Web 路径（HTTP 404）；整数 `> 2⁵³` 前后端往返无损；HTTP 防护拦截非法 `Host`/`Origin`/缺头/GET 写。
- [ ] **W4** 不可变环境与 `qp_boot.py`：用合成 wheel 在空缓存断网完成 `RESOLVE → CREATE → INSTALL → SEAL_RUNTIME → DESCRIBE → PUBLISH`；单加载根来源核对区分 `app:<ver>` 与 `env:<env_id>`；`gc --list` 只读无删除路径。

**E. 现场与上线门**
- [ ] **E1** CREDIT 小额柜台字段、冻结解冻与实际费用核对。
- [ ] **E2** 安全停机演练：`shutdown`（`boot_seq + shutdown_attempt`）→ P0 逐单撤单 → 静默双扫 → 串行提交点核验 → `STOPPING` → `STOPPED_CLEAN/1` 自停；`STOPPING` 后拒全部写；过期双扫回调不误完成新一轮；强杀/断电冷启动全账户 `MANUAL_HOLD` 并补 `SHUTDOWN`/`EMERGENCY`；`qp up` 不解除任何暂停。
- [ ] **E3** **X2 上线门**：生产 Gateway 不运行含 `order_loop` 写路径的 Web 端点（独立 Gateway 运维交付证据）。
- [ ] **E4** **W0-07 磁盘与日志**：Windows Home 实盘 NTFS + Defender 开启下测得 `synchronous=FULL` 分位、防锁轮转日志不阻塞 Actor、WAL/游标写错 fail-closed、独立 `crash.log` 捕获早期崩溃。
