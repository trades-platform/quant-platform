# 06 · 本机 Web 控制台、策略静态发布与环境部署（`qp-web` / `qp_cli.deploy`）

> 本文是 **`qp-web` 对等进程模型、8 路由信息架构、实时缓存/SSE、HTTP 防护、静态策略 wheelhouse 发布、6 阶段不可变环境构建、React 前端工程与双主题 Token** 的唯一口径。控制协议定义见 02 §9，包与 `qp_boot.py` 边界见 01。

## 1. 对等进程模型、启动入口与离线语义

### 1.1 对等生死关系（入口与拉起者，非父子托管）

```mermaid
sequenceDiagram
  participant User as 用户 / 开机启动项
  participant Web as qp-web (127.0.0.1 常驻入口)
  participant EXEC as qp-exec (交易树根)
  participant Tree as qp-data + 策略宿主 × N (继承 qp-exec Job)

  User->>Web: 开机项 qp up --web-only (仅启 Web, 绝不拉 qp-exec)
  User->>Web: 点击“启动平台” / qp up (POST /api/platform/start: launch_key, observed_boot_seq)
  Note over Web: 核对 observed_boot_seq · 合并并发启动 · 落 run/launch.json
  Web-->>EXEC: 脱离方式拉起 qp exec run (无父子生死依赖)
  Note over EXEC: 1) IsProcessInJob 拒外层 Job<br/>2) 取 exec.db.lock (唯一裁定)<br/>3) 建自持 KILL_ON_JOB_CLOSE Job<br/>4) 启动事务重置策略 STOPPED 并填 last_run
  EXEC->>Tree: 派生 qp-data (策略均不自启)

  par 故障互不连带
    Note over Web,EXEC: 若 qp-web 崩溃：qp-exec 继续交易，60s 后发 Webhook，重开 --web-only 即恢复
  and
    Note over Web,EXEC: 若 qp-exec 崩溃：Job 回收全部子进程，qp-web 保持存活显示 exec.status.json + STALE
  end

  User->>Web: 人工解除适用暂停后, 确认“上次运行清单” (代次 + desired_ver)
  loop 逐个串行恢复 (首个失败即停)
    Web->>EXEC: strat_start (长动作, 等 SUCCEEDED 才发下一个)
    EXEC->>Tree: 派生对应策略宿主子进程
  end
```

- **两类入口职责分离**：
  - `qp up --web-only`（开机启动项 `HKCU\...\Run` 或“启动”文件夹）：**只确保 `qp-web` 运行，绝不请求启动 qp-exec**；
  - `qp up`（人工命令行）或页面“启动平台”按钮：确保 `qp-web` 运行后，显式请求拉起 qp-exec。存在尚未接受的执行配置变更（账户托管/回滚、网页改的 2-X 配置，§4.1/§4.2）时，`qp up` 先列出这些变更并要求 `qp up --accept-config`（`web_accept` 下也可在网页接受）；页面“启动平台”从不附带 `--accept-config`，被拒时原因落 `run/boot_refusal.json` 并在页面横幅回显。
- **启动防误触发**：`POST /api/platform/start` 携带 `{launch_key, observed_boot_seq}`（从未见过为 `null`）；与 `qp-web` 当前已知 `boot_seq` 不符则拒收要求刷新；进行中的启动尝试合并，不排队补发；尝试记录落 `<qp_home>/run/launch.json`（`{"attempts": [...]}`，只由 `qp up` 写）。`[web].config_management = "web_accept"` 时 `qp up` 给 qp-web 传 `--exec-command '["<python>","-I","-m","qp_cli","up","--no-web","--wait","0","--config","<qp.toml>"]'`：网页“启动平台”复用 CLI 的同一条启动链（`run/launch.lock`、`launch.json`、`logs/qp-exec.log`），qp-web 只读 `launch.json`、自身派生命令的输出写 `logs/qp-web-launch.log`，并以环境变量 `QP_LAUNCH_KEY` 把本次 `launch_key` 传给 `qp up`，再由它传给 qp-exec。`qp exec run` 的任何 `BOOT_REFUSED`（接受门、秘钥、外层 Job、资金上限预检、身份/schema、配置无法加载）都原子写 `run/boot_refusal.json`（`{code, reason, details[], exec_config_sha256, launch_key, pid, ts_us}`），qp-exec 成功启动后改名为 `boot_refusal.last.json`；`GET /api/config/boot-refusal` 只读回显。最终唯一裁定者永远是 qp-exec 开库前获取的 `<exec_db>.lock`，绝无强杀或删锁路径。
- **对等故障语义**：`qp-web` 崩溃对交易零影响（qp-exec 在 60s 后发 Webhook）；`qp-exec` 崩溃或停机时 `qp-web` 保持存活并展示离线语义；交易时段可从新版本目录 `<qp_home>/app/<new_ver>/` 热重启升级 `qp-web`。`qp down` 仅停 qp-exec，`qp down --web` 才连 Web 一并停，`qp down --web-only` 只停 `qp-web`（绝不请求 qp-exec 停机，用于以新参数重启 Web）。

### 1.2 qp-exec 不在时的离线显示语义（`<qp_home>/run/exec.status.json`）

qp-exec 内单一写入队列按单调 `status_ver` 原子替换 `exec.status.json`（含 `env`, `execution_group`, `db_id`, `boot_seq`, `pid`, 进程创建时间, `ctl_addr`, `lifecycle_state`, `status_ver`, `sampled_us`；写入时机：取得 `exec.db.lock` 之后、开库前 `STARTING`（未取得锁的第二实例不写，避免覆盖在跑实例的状态文件）、取 `boot_seq` 后、每次状态转换、清洁收尾最后一步）。状态文件与日志**不参与冷启动判定**，只作为带时间戳的“最近已知”展示（整块按 `STALE` 样式）：

| 观察到的情况 | 顶栏状态 | 说明 |
|---|---|---|
| `qp-ctl` 已连接且 `welcome` 的环境/组/`db_id` 相符 | **实时**（`RECOVERING/READY/DRAINING/STOPPING`） | 以实时视图为准 |
| `qp-ctl` 连不上；状态文件 `(pid, 创建时间)` 对应进程仍在 | **失联** | 禁用启动按钮，提示用 CLI 检查 |
| `qp-ctl` 连不上；进程不存在；状态为 `STOPPED_CLEAN` 且 `boot_seq` 等于上次连上值（或从未连上） | **已停机（清洁）** | 仅同轮完成记录才标清洁 |
| `qp-ctl` 连不上；进程不存在；其余任何状态 | **未运行** | 注明“未见清洁停机记录”，不猜测原因 |
| `launch.json` 存在比状态文件更新的启动尝试且未连上 `qp-ctl` | 另起一行显示启动尝试与退出码 | 覆盖“上轮清洁停机、本轮一启动就崩”的假清洁陷阱 |

`GET /api/meta` 以 `exec.state ∈ {connecting, live, unresponsive, lost, stopped_clean, not_running}` 给出上表结论：`connecting` 为进程启动后首次连接尚无结果；`unresponsive` 为 TCP 仍连着但 `web 当前时间 − exec_fresh_us > 5 s`（`exec_fresh_us` = 读连接上最近一次收到任何 S2C 帧的 qp-web 时刻）。是否允许从页面启动平台由 `exec.start{allowed, reason}` 唯一给出；`observed_boot_seq` 取同一 `db_id` 下已知的最新非空 `boot_seq`。页面到 qp-web 不通是第五种“控制台已断开”覆盖态，不得显示成 qp-exec 停机。

#### 只读运维命令：`qp status` 与 `qp logs`

- **`qp status [--config qp.toml] [--brief]`**：
  - 严格只读：不取锁、不写任何文件、不读密钥、不启停任何进程；qp-ctl 上只发一次读请求 `runtime_info`。
  - 与 `qp config` 同属修复路径，`qp.managed.toml` 损坏时仍按 `qp.toml` 层运行，并在 `config.managed_error` 中报告。
  - 输出一个 JSON 文档 `schema = "qp-status/1"`：
    - `exec.state` 按上表判定（`LIVE`/`UNREACHABLE`/`STOPPED_CLEAN`/`NOT_RUNNING`/`NEVER_STARTED`）；
    - `exec.last_known` 来自状态文件（`stale: true`）；`exec.live` 为 `runtime_info` 摘要（生命周期、`boot_seq`、`db_id`、qp-data 进程与观测、对账器观测、交易门开放账户数、运行中策略数）；
    - `launch` 为最近一次启动尝试，以及该尝试是否仍在进行；
    - `boot_refusal` 仅在没有状态文件、或拒绝记录的 `ts_us` 晚于状态文件 `sampled_us` 时给出；
    - `web` 表示 qp-web 是否在运行；`config` 为接受门是否待接受、待接受条数与覆盖文件错误。
  - 局部失败只写在对应字段、不中断输出：
    - 接受门读取出现 `OSError` → `config.error`；
    - qp-ctl 超时、调用错误或断开 → `exec.ctl_error`，`exec.state` 按离线语义判定。
  - `--brief` 另在 stderr 打一行摘要。退出码：`LIVE` 为 0；其余状态为 4（与 `qp admin status` 一致）；`qp.toml` 无法加载为 2。
- **`qp logs [NAME] [-n N] [--follow] [--list] [--config qp.toml]`**：只读 `<qp_home>/logs/` 中的文件，同样走修复路径。
  - **NAME**：`exec`/`web`/`web-launch`/`data` 分别对应 `qp-exec.log`/`qp-web.log`/`qp-web-launch.log`/`qp-data.crash.log`；`strategy:<sid>` 取该策略最新一轮 `<sid>-<boot_seq>_<n>.log`；`strategy:<sid>:crash` 取 `<sid>.crash.log`。其余 NAME 按 `logs/` 下的文件名处理；省略时为 `exec`。不提供部署任务日志（位于 `logs/` 之外）。
  - **失败即拒绝**，退出码 2：
    - `sid` 未通过 `strategy_id` 校验；
    - 含路径分隔符、`..`、盘符或 `:`；
    - 在任何 `resolve()` **之前**发现是符号链接或目录联接（junction）；
    - 解析后不是直接位于 `logs/` 下的普通文件。
    - 文件不存在为 1。
  - **有界输出**：默认 `-n 200`，上限 10000，最多读末尾 8 MiB（窗口截断处的残行舍去）。字节原样写到 stdout，不解码、不脱敏。
  - **`--follow`**：每 0.5 s 轮询，文件变短（被截断）时从头重读，`Ctrl+C` 退出码 0；只读共享打开，从不加锁或轮转。
  - **`--list`**：输出 `[{name, size, mtime_us}]`（按名称排序、不递归），跳过符号链接、联接与子目录。

## 2. 9 路由页面与全模块可观测

通用展示铁律：定点数右对齐等宽（`--font-mono` + `tabular-nums`）；`null` 一律显示 `—` 绝不填 `0`；过期视图整块变灰标 `STALE`（只熄灭安心色，`UNKNOWN` / `MANUAL_HOLD` 等危险标识保留并注“最近已知”，不靠降低透明度）；模块状态严格区分 `DISABLED` / `UNOBSERVED` / `OK` / `STALE`。未协商能力、`UNOBSERVED`、`null`、`0 / false / []`、未加载、截断、`STALE` 七种情况各有不同的文字，不得互相替代；契约里没有的字段显示「未接入（M1）」，不与 `UNOBSERVED` 混用。

- **常驻顶栏**（48px 单行 + 顶部常驻 4px 识别条与 QP 方印；异常时追加 32px `ConnectionRibbon`）：QP 方印与身份段（环境徽章、执行组、`db_id` 尾 6 位、`boot_seq`，任意宽度不隐藏）、平台状态、`UNKNOWN` 数量与最长滞留计时、`MANUAL_HOLD` 屏障数与生效暂停数、数据新鲜度（`exec_fresh_us`）、进行中长动作数、暖纸/暖炭主题切换（及标准/紧凑密度切换）、外链 `打开 Gateway 工作台 ↗`。

| 路由 | 核心展示内容 | 允许的页面操作 |
|---|---|---|
| `/` 总览 | 四列泳道（策略 → qp-exec → 会话 → 账户）+ 异常优先表（未闭屏障、`UNKNOWN`、阻塞目标、`STALE` 数据源、崩溃子进程、未核销异常、失败/中断长动作） | 启动平台、停机、跳转详情 |
| `/strategies` 列表 | 顶部“上次运行清单”（仅 `last_run.boot_seq == 当前 boot_seq - 1`）；每策略分列展示 `desired_state`、`proc_state`、`cleared`、代次、心跳、blocked 与进行中长动作 | 新建策略、启/停/重启、按清单逐个确认恢复 |
| `/strategies/:id`（别名 `/strategies/@<id>`）详情 | ① 代次分页与任意两代参数/book 配置差异；② PID、`run_id`、租约、`link` 背压、只读触发计划与当日定点状态/触发计数、清理进度；③ 当前目标逐腿路由结果与母单算法进度；④ 子账本与活动单；⑤ 策略及 `BOOK` 范围审计（`new` 为合法 `StrategyId`，`@<id>` 为无歧义别名） | 启动（确认框提示“此刻之前定点触发不补”）、停止、重启、切代、撤回、暂停、解除 `MANUAL` 暂停、登记新代次 |
| `/strategies/new`、`/strategies/:id/deploy`（别名 `/strategies/@<id>/deploy`） | 8 步创建与新代次向导（§5.1） | 备环境、校验、登记、激活、启动（独立确认） |
| `/accounts`、`/accounts/<id>` | 交易门、屏障（回放标记的 `trusted_origin` 合取结果与原始输入，另栏标明“当前”水位与屏障；仅在 `(domain, account_id, segment)` 三者都已知且相等时并排对照，缺任一项单列）、子账本与 `UNALLOCATED`（柜台物理资产「未接入（M1）」，绝不反推）、预占、互锁、标的冻结、策略分配额（激活代次 `routes[].allocation_e4`）与上限 | 冻结账户/标的；关屏障与解冻生成带参数的 CLI 命令 |
| `/orders` | 活动单（含完整归属）、P0–P3 队列与令牌桶、最近成交与目标（游标分页） | 无（撤单走停止/撤回/暂停） |
| `/modules` 内部状态 | qp-exec 事件循环、每账户 Actor、Journal（`synchronous`、WAL 大小、提交分位）、`qpx`/`qpm` 会话、`RefCache`、对账器、告警与机外心跳、`qp-ctl`、`qp-data`（自带 `sampled_us`，TickFlow 与 `qpd` 独立成行，外源故障标注“仅影响信号不冻账户”）及分页订阅者、各策略宿主进程、Gateway 已知事实（未知标 `UNOBSERVED`）、`qp-web` 自身、部署任务；「缓存 Bar 查询与缓存检视」入口卡片（查询本身在 `/modules/data`，§2.1）。子页 `/modules/data`（qp-data 内部：实例与子进程（含 `run_id`、`feed_instance`、`config_sha256` 前 12 位，完整值在悬停提示里）、读锚与序号、行情源与其能力和封窗统计、订阅者（qp-web 检视连接标「Web 检视」）、读穿查询、缓存总览、定时任务（§2.3）；维护记录（全部 `data_maint` 长动作与逐日明细，§2.2））与 `/modules/data/sources/:sourceId`（单个行情源健康、源能力与封窗统计及「手动维护」页签，`sourceId` 须匹配 `^[a-z0-9_]{1,32}$`，否则 404；未上报的合法源显示“未报告”提示；「历史缓存」「当日实时」「暂存与前缀」页签为缓存直读清单与缓存行（§2.4），选择保存在 URL 中可直接链接）；从 `qp-data` 卡片与行情源表的 `source_id` 下钻 | 重启 `qp-data`（子页同；确认框预览将断开的订阅者）；仅在当前绑定 SIGNAL 源的详情页对整日历史块「校验重拉 / 预热」（`data_maint`，Tier B，§2.2） |
| `/control` 运维 | 四级暂停、停机轮次与剩余挂单、长动作、审计尾部、wheelhouse/环境引用（`env_refs`）与构建日志 | 暂停、解除 `MANUAL` 暂停、停机、中止停机（仅 `DRAINING`）；`SHUTDOWN`/`EMERGENCY` 解除生成 CLI 命令 |
| `/settings` 平台配置 | ① qp-web 自有设置（Tier 1，§4.2）；② Tier 2-D 数据配置（`qp.managed.toml`）：暂存 → 应用 → 单独一步「重启 qp-data 使其生效」，恢复基线、丢弃、回滚与覆盖文件错误修复，qp-data `BOOT_REFUSED` 标红并一键回滚；③ `qp.toml` 全部分节与键的总览：基线值、覆盖值、生效值、运行值、Tier 徽标、作用域、未生效标注；Tier 3 键带锁标与“在哪里改”CLI 命令卡；`exec.max_strategies` 与 `exec.accounts.*.enabled_biz` 标注「qp-exec 未强制」；秘钥只显示引用名 | 保存 qp-web 设置（CAS）；`qp config stage/apply/discard/revert/rollback`；重启 qp-data（`data_restart`，独立确认与回执）；其余配置项只读，复制修改命令 |

### 2.1 `/modules/data` 缓存 Bar 只读查询（`GET /api/data/bars`）

`/modules/data` 的「读穿查询（K 线探查）」分区里是只读子区「qp-data 缓存 Bar 查询」（`/modules` 只保留一张跳转到这里的入口卡片；行情源详情页不挂，只放跳转链接），按单个标的查看 `qp-data` 已封窗或已定稿的 Bar。它**只在操作员点击「查询」时**发一次请求，不随 `runtime_info` 轮询，也不进 SSE 订阅。

- **数据通道（短连接，绕开 qp-exec）**：`qp_web/datafeed.py` 用纯 stdlib + `qp_contracts`（不导入 `qp_data`，也不导入 `qp_contracts.rules`）直连 `runtime_info.data.feed_addr`（必须是 `127.0.0.1:<port>`，且 `data.proc_state = LIVE`）。每次查询恰好一条连接，整体限时 2 s：`hello{client_id="qp-web-inspector", expected_instance=null}` → 首帧必须是 `welcome`（`reject` 记为不可达）并取其 `feed_instance` → 发**一个** `bars_req`/`history_req`（`req_id=1`、`visible_seq=null`，从不发 `sub_windows_req`）→ 跳过 `heartbeat` 直到收到 `req_id=1` 的 `*_resp` → **客户端立即关闭连接**（qp-data 答完后只等对端 EOF，从不主动断开）。超时或异常时同样关闭（`wait_closed` 至多等 0.2 s）。没有连接池或常驻连接，`Semaphore(1)` 保证同一时刻至多一条 inspector 连接，它会短暂出现在订阅者表中（如实可见，不隐藏）。帧格式由契约测试锁定为与 `qp_data.client.protocol` 逐字节一致。
- **请求防护**：仅 `GET`/`HEAD`，`cache-control: no-store`；除 Host/Origin 守卫外**必须带 `X-QP-Web: 1`**（缺失 `403 E_MISSING_HEADER`），跨站页面无法在不触发 CORS 预检的情况下带上它。查询参数白名单：`symbol`（`SYMBOL_PATTERN`）、`period`（七周期，不含 `tick`）、`adjust_mode`（`NONE`/`FRONT_RATIO`，默认 `NONE`；`FRONT`/`BACK`/`BACK_RATIO` 在 web 侧即回 `422 E_ADJUST_UNSUPPORTED`，不发往 qp-data）、`mode=bars`（`count` 1–500，默认 100）或 `mode=history`（`start_us < end_us`，跨度 ≤ 31 天）；其它参数、重复参数或格式错误回 `400 E_INVALID_PARAMS{field}`。
- **频控**：独立 `data_query` 令牌桶（2 次/秒，突发 4）+ 上述 `Semaphore(1)`，超限或已有查询在途回 `503 E_VIEW_PENDING` + `Retry-After: 1`，不占用 P0/P1/P2 视图读预算。
- **响应自检**：`adjust_mode` 回显必须等于请求值；`anchor_day` 只能为 `null` 或 `YYYYMMDD`，`FRONT_RATIO` 时必须非空；批次须通过 `BarBatch` 契约校验且 `symbol`/`period` 与请求一致。web 侧没有交易日历，不复算读锚日，`anchor_day` 在 UI 元信息条中醒目展示供人工核对。任一项不符回 `502 E_DATA_PROTOCOL`，一行数据也不下发。
- **错误映射**（`origin` 标明责任方；`data` 来源的 `detail` 原样透传；未列出的码一律 `502 E_DATA_PROTOCOL`）：

  | 来源 / 码 | HTTP | 说明 |
  |---|---|---|
  | web：参数非法 `E_INVALID_PARAMS` | 400 | 白名单未过 |
  | web：缺 `X-QP-Web` → `E_MISSING_HEADER` | 403 | 跨站防护 |
  | web 非 M1 复权 / data `E_ADJUST_UNSUPPORTED` | 422 | 源或 M1 不支持该复权 |
  | data `E_UNSUPPORTED` / `E_ADJUST_RANGE` | 422 | 周期不可得 / 复权因子越界 |
  | data `E_BAD_REQUEST` | 400 | qp-data 拒绝的请求语义 |
  | data `E_HISTORY_CONFLICT` | 409 | 供应商回溯修订，需 `data_restart` |
  | data `E_CALENDAR` | 503 | 日历未覆盖今日 |
  | data `E_HISTORY_UNAVAILABLE` / `E_CAPACITY` / `E_HEAVY_LIMIT` / `E_NO_SOURCE` / `E_UPSTREAM_IO` / `E_UPSTREAM_HTTP` | 503（`Retry-After: 5`） | 暂时不可得 |
  | data `E_INSTANCE_MISMATCH` / `E_SNAPSHOT_EXPIRED` / `E_SNAPSHOT_AHEAD` | 503（`Retry-After: 1`） | qp-data 已重启或换日，重查即可 |
  | web：qp-exec 断连、无 `runtime_info`、`proc_state != LIVE`、`feed_addr` 为空或非回环、连接失败或 2 s 超时 → `E_DATA_UNAVAILABLE` | 503 | 数据面不可达 |
  | web：帧解码失败、回显不符、未知码 → `E_DATA_PROTOCOL` | 502 | 协议错误 |

- **应答**：`{origin:"data", feed_instance, run_id, request, batch:{symbol, period, adjust_mode, anchor_day, rows[], segments[], gaps[]}}`。按 §3 铁律，`rows[]` 中 `bar_start_us`、`bar_end_us`、`open_e4`、`high_e4`、`low_e4`、`close_e4`、`volume`、`amount_e4` 以及 `segments` 下标、`gaps` 起止全部是十进制字符串；`final`、`complete`、`source_changed` 为布尔。
- **前端视图**：表单含标的（本会话查询过的标的作快捷选项）、周期、复权、范围（最近 N 根 / UTC+8 起止时间）与「查询」按钮；元信息条展示 `adjust_mode`、`anchor_day`、行数、缺口数、分段来源、`feed_instance` 与 `run_id`；表格复用 `DataTable`，价格与金额用 `Num kind="e4"` 等宽右对齐，`final`/`complete` 用 `StatusPill`。空、加载、错误、正常各有明确状态：零行显示“空结果（该区间无已封窗或定稿 Bar）”；错误统一走通用错误框，显示错误码与说明。

### 2.2 `qp-data` 手动维护：校验重拉 / 预热（`data_maint`）

只作用于 `qp-data` 读锚日 `D` 之前、当前绑定 SIGNAL 源的整日历史块，**不编辑任何 Bar、不改 `Live(D)`、不清淘汰摘要**。只有两种操作：`VERIFY`（重拉上游逐日与缓存块或淘汰摘要比对，零写入、不碰锚日守卫）与 `PREFETCH`（与策略读穿完全同规则地补载缺块，含校验、摘要冲突检查与 `FRONT_RATIO` 锚日守卫；冲突日不写）。发现冲突（供应商回溯修订）时缓存不变，**唯一采纳方式仍是重启 `qp-data`**（`data_restart`）。

- **入口**：`/modules/data/sources/:sourceId?tab=ops`「手动维护」页签。进入时读一次检视摘要（见下）确认 `bound_signal_source`；**不是绑定源、摘要不可用或尚未读到时整个维护区禁用**并说明原因。表单在确认框外编辑：操作、标的（`SYMBOL_PATTERN`）、周期（七周期）、复权（`NONE`/`FRONT_RATIO`，须为该源能力所支持）、起止日（真实公历日，`start ≤ end`，分钟周期含 `120m` 跨度 ≤ 31 个自然日、`1d` ≤ 366 个自然日，截止日须早于摘要的读锚日 `D`）。另需 `runtime_info.data` 有 `run_id` 与 `feed_instance`（且与摘要同一实例）、`maint_ops` 含所选操作、没有进行中的 `data_maint`（单槽），以及 §4 的 Tier B 门控（`runtime_info` 与 `operations` 订阅已接受且非 `STALE`、`lifecycle = RUNNING`、无未决 `UNKNOWN` 回执、qp-exec 声明 `scoped_writes` + `data_maint`）。不满足时「审阅维护…」按钮禁用并在旁写明原因。
- **确认框（Tier B）**：打开时钉住 `run_id`、`feed_instance` 与全部参数并冻结 `request_key`；任一变化（qp-data 重启或换实例）即禁用确认，须取消重审。框内列出操作、序列、范围、自然日数（交易日以 `qp-data` 日历为准）、估算行数上限与影响声明：「不改变任何策略已收到或将收到的数据内容；不发 `GAP`/`SOURCE_CHANGED`/`feed_changed`；不加入次日自动预热」；`PREFETCH + FRONT_RATIO` 另提示“首次核验可能多 1 次前一交易日收盘查询，且可能按锚日守卫清除该标的错锚前复权缓存（与策略读穿同）”，`VERIFY + FRONT_RATIO` 提示冲突也可能来自上游锚日未同步，`heavy_gate` 源提示交易日 `09:15–15:30` 会被拒绝（`E_MAINT_WINDOW`）；必填 ASCII `ShortStr` 原因。
- **写路径**：`POST /api/actions/data-maint`，体 `{ctx, request_key, scope_key:"GLOBAL", params:{run_id, feed_instance, op, source_id, symbol, period, adjust_mode, start_day, end_day, reason}}`，原样转发 qp-ctl `data_maint`（CAS 长动作，`operation_id = dm-<24 hex>`）。qp-web 另设**写限频令牌桶 6 次/分、突发 2**：超限本地回 `429 {origin:"web", forwarded:false, code:"E_RATE"}` + `Retry-After`，不触达 qp-exec，前端按 `REJECTED` 处理（非 `UNKNOWN`）；参数非法（`400`）与能力缺失（`503 E_CAPABILITY`）不消耗令牌。qp-exec 侧拒绝码（`E_CONFLICT{RUN_ID_MISMATCH|INSTANCE_MISMATCH|DATA_NOT_LIVE}`、`E_BUSY`、`E_UNSUPPORTED`、`E_INVALID_PARAMS`、`E_STOPPING`、`E_STALE_CONTEXT`）同其它写动作。
- **只读检视（与 §2.1 同一 inspector 通道）**：`GET /api/data/inspect/summary`（`inspect_summary_req`）与 `GET /api/data/inspect/maint/{op_id}`（`maint_result_req`，`op_id` 须匹配 `^dm-[0-9a-f]{24}$`，否则 `400`）。防护同 §2.1（仅 `GET`/`HEAD`、`no-store`、必须 `X-QP-Web: 1`、不接受任何查询参数）；独立 `data_inspect` 令牌桶 4 次/秒、突发 8，忙或超限 `503 E_VIEW_PENDING` + `Retry-After: 1`（手动或事件触发的读取保留上次摘要并按 `Retry-After` 至多重读 3 次；自动刷新遇此码静默跳过）。应答经契约 DTO 严格校验，摘要的 `feed_instance` 须等于 `welcome`、明细的 `op_id` 须回显请求，否则 `502 E_DATA_PROTOCOL`；错误映射沿用 §2.1，另加 data `E_NOT_FOUND → 404`、旧 qp-data 的 `E_UNKNOWN_MSG → 501 E_DATA_INSPECT_UNSUPPORTED`。包络 `{origin:"data", feed_instance, run_id, as_of_us, generation:{day, rolls}, request, body}`，整数一律十进制字符串。检视纯观测：不读穿、不触 LRU、不登记近期集、不碰锚日守卫。
- **维护记录**：以 qp-exec `operations` 视图中 `action = data_maint` 的长动作为准（状态、阶段、终结原因：`SUCCEEDED` 的摘要、`FAILED` 的 `SHUTDOWN`/`DATA_RESTARTED`/`DATA_CHANNEL`/`E_*`、`TIMED_OUT`、`INTERRUPTED`），并按 `op_id` 关联摘要 `maint_recent[]` 展开操作、序列与范围。`operations` 中 `data_maint` 的出现或状态变化会额外触发重读一次摘要（另有 §2.3 的页面可见 10 s 刷新）。`/modules/data` 列出全部维护操作；源详情页只列 qp-data 能归属到该源的操作（qp-data 已不再保留摘要的另计条数）。「逐日明细」按需读 `maint/{op_id}`：计数与逐日 `day / outcome / code / 行数 / 缓存摘要 / 上游摘要`（16 位 hex），qp-data 重启或被挤出最近 32 条时显示“未保留该操作的明细”；有 `CONFLICT` 时标红并就地提供「重启 qp-data」（既有 `data_restart` 写入口）。

### 2.3 `/modules/data` 检视摘要（`GET /api/data/inspect/summary`）

`/modules/data` 与 `/modules/data/sources/:sourceId` 各在页面级读一份 qp-data 检视摘要（`DataInspectSummary`，§2.2 同一 inspector 通道、同一防护与 `data_inspect` 令牌桶），标注「时点快照 · as_of」：**页面可见时每 10 s 自动刷新一次**、重新可见时立即刷新一次，另有页头「刷新检视摘要」按钮；不进 SSE 订阅。自动刷新遇 `503 E_VIEW_PENDING` 静默跳过（保留上次快照，不提示错误）；其它失败时各面板保留上次快照并整体标 `STALE · <码>`，从未读到时给出原因（`E_DATA_UNAVAILABLE` qp-data 未运行或不可达、`E_DATA_INSPECT_UNSUPPORTED` 旧版 qp-data 等）与「重试」；读取中显示骨架。页内同一时刻至多一个 inspector 请求：检视读取与 §2.1 的缓存 Bar 查询共用一个单飞队列（qp-web 只有一条 inspector 连接，并发的第二个请求会得到 `503 E_VIEW_PENDING`），已取消的排队请求不发送。

- **交易日与序号**（界面用中文标签，括号内为字段）：当前交易日（读锚日 `D`，日历未覆盖今日时注明）、换日次数、当日起始序号（`epoch_seq`）、当前序号（`current_seq`）、可见截止时刻（`T(s)`）、允许迟到、快照时刻（`as_of_us`）、订阅/观测标的数、跨日丢弃与隔离连接数、可用维护操作与进行中维护（与 qp-exec 上报的实例行、子进程行并列）。
- **行情源能力与封窗统计**（`/modules/data` 表格；源详情页「概览」下半部逐项）：绑定 SIGNAL / 兜底 / 未绑定、外部（仅作信号）/ 可信、盘中限拉（`heavy_gate`，注明“交易日 09:15–15:30 禁止离线重拉与手动维护”）、原生周期、合成周期（上卷对）、复权模式、水位能力、原生序号 / tick 历史 / 下载、单次标的上限、按水位 / 按截止封窗数与迟到数。摘要至多 16 个源，满 16 个时标「部分（已截断）」；摘要未包含某源时如实说明。
- **缓存总览**：历史缓存（HistoryStore）行与上限、淘汰摘要与上限、序列（其中仅剩摘要者）、日块、单读上限；当日实时（`Live(D)`）序列 / 行 / 缺口 / 每序列上限；暂存块、当日已定稿（前缀）序列、复权基准核验 已核验 / 暂定（`VERIFIED` / `PROVISIONAL`）与失败次数、暂存转入 / 拒绝；历史加载器并发 / 在途 / 上游调用。
- **定时任务**：盘后暂存与盘前预热完成日（本实例尚未执行时注明）、预热天数、收盘后延迟、盘前就绪时刻、前复权预热序列数。
- **订阅者表**：qp-web 自己的检视短连接（`client_id` 以 `qp-web-` 开头）如实列出并打「Web 检视」标签，不隐藏。
- **重启影响预览**：所有「重启 qp-data」确认框（`/modules`、`/modules/data`、`/control`、维护冲突处与 `/settings` 的配置生效步骤）都按实时 `data_subscribers` 列出订阅者数（视图仅首页时标 `+`、过期时注明最近已知）、将断开的策略（至多列 8 个）与不受影响的 Web 检视连接数，以及清空内存缓存、断开连接并下发 GAP、中断进行中查询的冲击。

### 2.4 行情源缓存清单与缓存行（`GET /api/data/inspect/{series,blocks,rows}`）

行情源详情页的三个缓存页签只读 qp-data 缓存（**缓存直读，从不读穿上游、不触 LRU、不登记近期集、不碰锚日守卫**），每张表都是标注「时点快照 · as_of」的按需读取：只在打开页签、查询、翻页、打开序列/行或点「刷新」时读一次，从不轮询、不进 SSE。

- **端点**（防护与 §2.2 相同：仅 `GET`/`HEAD`、`no-store`、必须 `X-QP-Web: 1`、`data_inspect` 令牌桶 4 次/秒突发 8、同一 inspector 短连接）。查询参数按端点（及 `tier`）白名单，重复、多余、缺失或格式错误一律 `400 E_INVALID_PARAMS{field}`，不连接 qp-data：
  - `series?tier=HISTORY|LIVE|STAGING|PREFIX`：可选 `symbol`（精确）或 `symbol_prefix`（`^[0-9]{1,6}(\.(SH|SZ))?$`，二者互斥）、`period`（七周期）、`after`（上一页的 `next_cursor`）、`limit`（1–200）；`HISTORY`/`STAGING` 另可 `source_id`、`adjust_mode`，`PREFIX` 可 `source_id`，`LIVE` 两者都不接受（Live(D) 不按源与复权分区）。
  - `blocks?source_id&symbol&period[&adjust_mode][&after=<日>][&limit=1–400]`：一个历史序列的逐日块（`CACHED` 与仅剩摘要的 `EVICTED` 按日升序）。
  - `rows?tier=…`：`HISTORY`/`STAGING` 须 `source_id, symbol, period, start_day, end_day`（可选 `adjust_mode`；真实公历日、`start ≤ end`，分钟周期须同一日，`1d` 跨度 ≤ 366 个自然日）；`LIVE` 须 `symbol, period`；`PREFIX` 须 `source_id, symbol, period`。
- **应答自检**：严格转换为契约 DTO（`DataSeriesPage` 标签联合、`DataBlocksPage`、`CachedRowsView`，后者校验 LIVE `publish_seqs` 与行等长、PREFIX 带 `cut_us` 等）；`series` 回显 `tier`，`rows` 回显 `tier/source_id/symbol/period/adjust_mode/start_day/end_day`，否则 `502 E_DATA_PROTOCOL`；`rows` 的 `batch` 按 §2.1 同一规则转成逐行十进制串。错误映射同 §2.2（data `E_BAD_REQUEST` 400、`E_NOT_FOUND` 404、`E_INSTANCE_MISMATCH` 503 + `Retry-After: 1`、`E_CAPACITY`（应答超过 512 KiB）503 + `Retry-After: 5`、`E_CALENDAR` 503、旧 qp-data `E_UNKNOWN_MSG → 501 E_DATA_INSPECT_UNSUPPORTED`）。包络同 §2.2，整数一律十进制字符串。
- **「历史缓存」**：筛选（标的精确/前缀、周期、复权，点「查询」才生效）+ 游标分页（每页 100，`next_cursor` 存在时标「部分（已截断）」）。列：标的、周期、复权、缓存天数、已淘汰天数、行数、缺口、首日、末日、复权基准日（`anchor_day`）、淘汰顺位（LRU，只剩摘要的序列显示「—（仅剩摘要）」）、复权基准核验状态（已核验 / 暂定）。翻页期间 `generation{day, rolls}` 变化时标出“已换日，请回到第一页重查”。打开序列 → 逐日缓存（每页 ≤ 400 天：日期、已缓存 / 已淘汰（仅摘要）、行、缺口、16 位 hex 摘要、复权基准日）；「查看行」= 缓存直读该日（分钟周期一次一日）；`1d` 另有起止日表单（≤ 366 天）。行面板列出逐日 已缓存 / 已淘汰 / 无数据（`CACHED`/`EVICTED`/`ABSENT`）状态与缓存日合并后的行（`EVICTED`/`ABSENT` 日没有行）。
- **「当日实时」**：仅当前绑定的 SIGNAL 源页显示（其它源页说明原因并链接到绑定源）；序列（行、缺口、首末窗、发布序号（`publish_seq`）区间、不完整、换源、来源、接管时刻）与行（每行发布序号与逐行来源）。只读，无任何操作按钮。
- **「暂存区」**：盘后暂存块（日期、序列、行、缺口、摘要）与当日已定稿前缀（序列、日期、截止时刻、行、缺口）两张分页表，均可查看行。只读。
- **深链**：`?tab=history&symbol=&period=&adjust=[&start=&end=]`、`?tab=live&symbol=&period=`、`?tab=staging&kind=STAGING|PREFIX&symbol=&period=[&adjust=&day=]` 直接打开对应序列 / 行；切换页签清除上一页签的选择，参数不合法时忽略。

## 3. 实时更新模型（缓存 + SSE + 大整数）

```mermaid
sequenceDiagram
  participant ExecActor as qp-exec Actor (单写者)
  participant Ctl as qp-ctl 服务端
  participant Web as qp-web 缓存 (本地 conn_gen_local)
  participant UI as 浏览器 (React SPA · RealtimeEngine)

  Note over Web,Ctl: 建链先 watch 拿 topic_ver 栅栏，再拉首份快照 (双连接须同 boot_seq)
  ExecActor->>Ctl: 事务提交后发布不可变快照 (不等待任何订阅者)
  Ctl-->>Web: watch 事件：主题 + 失效键集合 + topic_ver (LO 合并，慢则断)
  Note over Web: 标记键 dirty，无订阅者只记不读，有订阅者按限速发起读
  Web->>Ctl: 读视图 (携带 conn_gen_local，≤20 req/s，并发≤2)
  Ctl-->>Web: 快照数据 (ver, as_of_us)
  alt 属于旧 conn_gen_local (重连前迟到应答)
    Note over Web: 直接丢弃 (即便 boot_seq 相同)
  else 读失败 / 5s ping 无应答
    Note over Web: 保持 dirty + STALE，退避 0.5→1→2→5s 重试 (他键成功不刷新)
  else 读成功且连接代号匹配
    Note over Web: 先写入缓存 (Cache-Before-upd)
    Web-->>UI: SSE upd(key, ver) + fresh/ping/capacity (带 exec_fresh_us，大整数=十进制串)
    UI->>Web: GET /api/views/name (If-None-Match ETag 含 stale 位，每页在途≤2)
    Web-->>UI: 返回 >= ver 的快照 (或 304)
    Note over UI: 按 (web_instance, cache_epoch, fence, ver) 过滤，丢弃旧应答
  end
```

1. **双 `qp-ctl` 连接**：一条负责 `watch` + 读，一条专责写；两条 `welcome` 必须返回相同 `env`/`execution_group`/`db_id`/`boot_seq`，否则全部断开重连。
2. **每键缓存状态机**（`{cached_ver, dirty, in_flight}` + 本地递增**连接代号**）：
   - 先 `watch` 取得 `topic_ver` 栅栏再拉首份快照；收到失效事件必标 `dirty` 并最终触发重读（读取期间再失效记“完成后再读一次”）；
   - **仅新快照成功写入缓存后才发 SSE `upd{key, ver}`**，确保浏览器随后的 GET 必得该版本或更新版本；
   - 重连后丢弃一切旧连接代号的迟到读应答（即便 `boot_seq` 相同）；
   - 无浏览器订阅的键只记失效不读（首个订阅接入先刷新）；读失败保持 `dirty + STALE` 按 `0.5s → 1s → 2s → 5s` 退避重试，**其他键或 `ping` 成功绝不刷新失败键**；
   - 读连接每 2s 发 `ping`，连续 5s 无应答则整份缓存标 `STALE`；`boot_seq` 变更、重连或 `topic_ver` 跳号时清空全量重取。`runtime_info` 有浏览器 2s 轮询、闲时 10s（首连立即刷新）。
3. **浏览器侧一致性（`RealtimeEngine`）**：
   - React 仅通过 `useSyncExternalStore` 订阅 `ViewStore`（按 key 分桶）/ `LinkStore`（低频链路与能力状态）/ `ClockStore`（1s 滴答，仅叶节点消费）。
   - SSE `GET /api/events` 发送 `hello{web_instance, web_ver, build_id, client_id, cache_epoch, boot_seq}` / `upd` / `stale` / `job` / `link` / `fresh`（`exec_fresh_us` 每次前进即推送，限速 1 次/秒）及每 15s 一次的命名事件 `ping`（不用注释行，JS 看不到注释）；每客户端有界 256 条队列同键合并，满则断连不反压 qp-exec；并发流上限 4，满员时仍以 200 流应答一条 `capacity` 事件后关闭（浏览器收到 `capacity` 关闭流、全部写禁用、30s 后重试）。看门狗 20s 无任何事件判 `dead` 并 1→2→5s 退避重连；`webNow − exec_fresh_us > 5s` 整份缓存标 `STALE`（`webNow` 按最近事件 `web_now_us` + `performance.now()` 差推进，不依赖浏览器墙钟）。
   - **订阅与 `subs-clipped`**：已挂载可订阅键并集经 50ms 去抖后以 `POST /api/subscriptions {client_id, rev, keys}` 声明式全量替换本页订阅（与写接口同一套防护，不触达 qp-ctl 写连接，SSE 断开即清空）；遇 `E_SUB_REV` 自增重发、`E_NO_CLIENT` 等待下一 `hello`、`E_SUB_LIMIT` 按 P1/可见优先裁剪。被裁剪的键进入 **`subs-clipped`** 态（保留最近读穿 GET 数据并显式标注“未订阅（超出上限）”，名额释放后自动补订阅，绝不静默丢弃）；键在订阅被接受前不得显示“实时”；游标分页键不参与订阅（标“时点快照”），`GET /api/views/<key>` 对未订阅键可读穿。
   - **页面本地 `fence`、取数并发与可见性**：每个视图槽维护页面本地递增 `fence`（不触发服务端 `cache_epoch`；遇 `stale`、`hello`、SSE 重建、页面恢复可见、`resume_preview` 点击确认时 `fence+1`，变更后首个 GET 不带 `If-None-Match`）。应答仅在 `(web_instance, cache_epoch)` 匹配当前 `hello`、发出时 `fence` 不落后且 `ver` 单调不退（`BigInt` 比较）时接受，否则丢弃（`fence` 落后则重取）；ETag 含 `stale` 位防止 304 掩盖过期。每页在途 GET 上限 **2**（按 P0 `runtime_info` > P1 门控/屏障/队列/长动作/策略会话/预览 > 可见 P2 > 其余调度）；发起写动作前调用 **`abortInFlightViews()`** 中止在途读请求；页面隐藏超过 **30s** 关闭 SSE 流，切回可见页后重连并对当前屏幕键 `fence+1` 全量重取。
   - **就绪与稳定标记**：当 `(收到首个 hello || 收到 capacity || 首次 EventSource 连续失败 3 次)` 且 `GET /api/meta` 已返回时，在 `<html>` 置 `data-qp-ready="1"` 与 `data-qp-transport="stream|capacity|dead"`；当在途 GET = 0、无在途订阅请求且 500ms 内无 `upd` 时置 `data-qp-settled="1"`，供 E2E 与截图等待（禁止依赖 `networkidle`）。
4. **全方向十进制字符串整数与无损 JSON**：HTTP 视图、SSE、`/api/meta`、动作参数与 CAS 字段中的**全部整数**（不只是超过 JS `2⁵³` 的定点数、时间戳、版本号与序号）都以十进制字符串传输（布尔保持布尔，数字形标识符与 JSON 原文不转）；前端以 TypeScript 品牌类型（`DecStr` / `E4Str` / `E8Str` / `UsStr` / `VerStr`，规范 `/^-?(0|[1-9]\d*)$/` 拒 `"-0"`）隔离量纲，数值输入 `FixedInput` 禁用 `type="number"`，表格排序使用 `BigInt` 比较；ESLint 数值/JSON 围栏将 `Number`、`parseInt`、`parseFloat`、`BigInt`、一元 `+`、`Math.round/floor/trunc/ceil` 严格限定于 `lib/num`、`lib/time`、`lib/json` 与 `lib/realtime/watchdog.ts`，`JSON.parse`/`JSON.stringify` 仅允许 `lib/api` 与 `lib/json`。参数与 `BookConfig` 编辑框采用无损 JSON 解析（`lib/json/lossless.ts`，保留数字原文与键序，拒绝重复键/注释/尾逗号/前导零/`NaN`/孤立代理）；`check-params` 直传 `params_text` 原文，需嵌入写请求体时经 `wireJson()` 输出（遇 JS `number` 直接抛错），`qp-web` 按目标 Struct Schema 仅对声明为整数的字段转回 `int`，杜绝 JS 精度舍入。

## 4. Web 写操作边界与 HTTP 浏览器防护

- **开门动作划分（按前提能否由 qp-exec 自证）**：
  - **允许 Web**：`strat_deploy`、`strat_switch`、`strat_start`、`strat_stop`、`strat_restart`、`withdraw`、`data_restart`、`data_maint`（§2.2）、`pause`、`freeze`、`shutdown`、`shutdown_abort`，以及 **`resume` 仅限 `kind = MANUAL`**（显式路由 `POST /api/actions/resume-manual`，`qp-web` 固定注入 `require_kind = "MANUAL"`，qp-exec 核对库中真实 `kind`；确认前展示影响预览——覆盖范围、受影响账户、剩余门控及可能立即恢复下单的目标，视图过期即禁用确认按钮）；
  - **仅限 CLI（无任何 Web 路由，POST 返回 404）**：`barrier_close`、`unfreeze`、`shutdown_verify`、以及 `SHUTDOWN`/`EMERGENCY` 暂停的 `resume`。
- **写透传纪律**：每条写动作使用显式独立路由（无通配写路径）；请求体**必须严格为 `{ctx, request_key, scope_key, params}`**（键集合精确相等，`scope_key` **必填、无默认值**，线上缺省的 `GLOBAL` 无法证明“人选了全局”；`ctx = {env, execution_group, db_id, boot_seq}` 仅取自 `meta.exec.connected`），原样转发 `qp-ctl`。前端在用户打开确认审阅时生成并冻结 `request_key = "web." + crypto.randomUUID()`，表单变更即作废未发送信封重新审阅，同一信封最多发送一次；发送前调用 `abortInFlightViews()` 并将待定收据写入 `sessionStorage["qp.web.receipts"]`（含 `body_sha256`）。`qp-web` 绝不代填 `ctx`、不生成新 `request_key`、不自动重试、断连不排队；以 `sys:` 开头的请求键本地拒绝。
- **三级写互锁（`Tier A / B / C`）与唯一生命周期来源**：
  - **L0 全局前置**（任一不满足则全部写禁用，含 `pause`/`freeze`）：`!writesLocked`（`build_id`/`web_instance` 未变）∧ `transport === "stream"`（非 `dead`/`capacity`）∧ `meta.exec.state === "live"` ∧ `ctx` 可得且 `boot_seq` 与当前 `hello.boot_seq` 一致。**“订阅已接受”不在 L0 全局前置中**，确保 `SUBS_PENDING`、`subs-clipped` 或视图 `STALE` 时窄范围止损仍可用。
  - **生命周期唯一来源**：仅读 `runtime_info` 视图的 **`runtime_info.lifecycle.state`**（`RUNNING` / `DRAINING` / `STOPPING` / `STOPPED_CLEAN`），**绝不读 `welcome` 快照**（包括 `meta.exec.connected.lifecycle_state`）。`runtime_info` 缺失或报错时，Tier A/B 禁用、Tier C 满足 L0 仍可提交并由服务端裁决；`runtime_info` `STALE` 时以最近已知值作 UX 预判并在确认框注明。
  - **Tier C（窄范围关门）**：`ACCOUNT`/`STRATEGY`/`BOOK` 级 `pause` 与 `ACCOUNT`/`SYMBOL` 级 `freeze`（`reason=OPERATOR`、无 `evidence`）。不要求订阅已接受、**允许 `STALE`**（须对当前页明确对象显式回显 `scope_key`，未决 `UNKNOWN` 收据不阻断）；生命周期上 **`DRAINING` 允许 `freeze`、禁止 `pause`**，`STOPPING`/`STOPPED_CLEAN` 两者皆禁。
  - **Tier B（全局/生命周期）**：`GLOBAL` `pause`、`shutdown`、`shutdown-abort`、`data-restart`、`data-maint`、`withdraw`、`strat-stop`、`strat-restart`、`strat-deploy`。要求相关订阅已接受且非 `STALE`（`data-maint` 须 `runtime_info` 与 `operations` 同时实时）；**`shutdown-abort` 仅 `DRAINING` 允许**，其余仅 `RUNNING` 允许（`DRAINING` 禁止）；`GLOBAL` `pause`/`shutdown`/`shutdown-abort` 须 `runtime_info`、`risk_and_queues`、`operations` 同时实时；确认框要求填写 ASCII `ShortStr` 原因。
  - **Tier A（开门）**：`resume-manual`、`strat-switch`、`strat-start`、上次运行清单串行恢复。要求订阅已接受、对应视图全部实时且仅 `RUNNING` 允许；确认框强制 **3px `--danger` 左条 + “开门”文字标签**、初始焦点在「取消」、Enter 不提交、必须勾选风险知情。`resume-manual` 执行双锁：先订阅 `resume_preview` 钉住 `evidence_digest`，点击确认时 `fence+1` 并调 `POST /api/actions/resume-preview {pause_id, pause_ver, expect_digest}`，仅当 `digest_ok && match && !meta.stale && view.complete && pause 四字段一致 && 实例三元组未变 && webNow < 最早 may_trade 截止` 时才发 `resume-manual`（`params` 不得含 `require_kind`/`verify_audit_id`）。
  - 汇总：**`DRAINING` 仅允许 `freeze` 与 `shutdown-abort`，禁止 `pause` 及其余全部写**；`STOPPING`/`STOPPED_CLEAN` 全部禁用。前端生命周期预禁用仅为 UX，服务端拒绝（`E_STOPPING` 等）为最终裁决；CLI-only 动作零按钮零路由，仅渲染 `CliCommandCard`。
- **能力门控（在路由里强制，不只是禁用控件）**：全部写路由要求 qp-exec 声明 `scoped_writes`；`strat-switch` 另需 `switch_cas`，`resume-manual` 另需 `resume_preview`，`data-maint` 另需 `data_maint`，`pause` 且 `cancel_open = true` 另需 `pause_cancel_open`。未协商到时路由直接回 `503 {origin: "web", forwarded: false, code: "E_CAPABILITY", capability, advice: "CLI"}`，不产生 qp-ctl 请求，页面给出等价 CLI 命令。**写限频**：`data-maint` 另受 qp-web 本地令牌桶（6 次/分、突发 2）约束，超限 `429 {origin:"web", forwarded:false, code:"E_RATE"}` + `Retry-After`，不转发（§2.2）；其余写路由不在 qp-web 限频。
- **结果未知（`UNKNOWN`）只读回执恢复**：发出前将待定收据落入 `sessionStorage`；无应答、`502`（`E_DELIVERY_UNKNOWN`）、`E_INTERNAL` 或不可解析 `5xx` 一律按“可能已送达/可能已生效”归为 `UNKNOWN` 并常驻 `ReceiptDock`（阻断同 `(action, scope_key)` 再次提交，Tier C 例外），仅经只读 **`POST /api/actions/audit-receipt`**（自动 1s/3s/10s 三次后转手动）与 `operation` 查询恢复（收敛为 `COMMITTED` / `NOT_FOUND` / `KEY_REUSED` / `PRIOR_BOOT`；`web_instance`/`build_id`/`boot_seq` 变化置 `VOID`），**任何情况下都绝不复用旧 `request_key` 重新提交**。
- **浏览器防跨站利用（非鉴权）**：① 仅监听 `127.0.0.1`；② 校验 `Host` 为 `127.0.0.1:<端口>` 或 `localhost:<端口>`（防 DNS 重绑定）；③ 全部写接口仅接受 `POST` + `Content-Type: application/json` + 自定义头 `X-QP-Web: 1`，若带 `Origin` 必须同源，不应答 CORS 预检（只读的 `GET /api/data/bars` 与 `GET /api/data/inspect/*` 同样要求 `X-QP-Web: 1`，见 §2.1/§2.2）；④ 不设 Cookie、不发 CORS 允许头；⑤ 每个应答（含错误、304 与单页回退）都带完整策略 `Content-Security-Policy: default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; object-src 'none'` 与 `X-Content-Type-Options: nosniff`；静态文件用 qp-web 自带的扩展名 → MIME 固定表（不查系统 `mimetypes`），**零外链、零内联脚本、零内联样式（含 HTML `style=`、`<style>` 元素及 JS 运行时注入 `<style>`）、零 `data:` URI**；首帧主题初始化走外部同步脚本 `/static/theme-init.js`（位于 module 脚本之前），`data-theme` 只写在 `<html>` 上（且仅限 `public/theme-init.js` 与 `src/lib/theme.ts` 两处写入）；**组件准入与锁文件黑名单**：模态/抽屉仅用原生 `<dialog>.showModal()`（静态 CSS `:root:has(dialog[open]:modal)` 锁滚），下拉用原生 `<select>`，弹出层/菜单用原生 `popover` + `@floating-ui/react-dom`，其余交互原语仅限 11 个无样式注入的独立 `@radix-ui/react-*` 包（`tooltip` 及 `tabs`/`checkbox`/`switch`/`toggle-group`/`collapsible`/`slot`/`label`/`separator`/`progress`/`radio-group` 10 包，禁用 `radix-ui` 聚合包），**零 `react-remove-scroll`**（不做别名垫片）、零自动消失 Toast 库；`check-dist.mjs` 与 pytest 双向强制 `package-lock.json` 黑名单（禁 `react-remove-scroll*`、`react-style-singleton`、`use-sidecar`、`sonner`、`vaul`、`input-otp`、`cmdk`、`radix-ui`、`@radix-ui/react-{dialog,alert-dialog,popover,select,dropdown-menu,menu,context-menu,menubar,navigation-menu,scroll-area}`、`lightweight-charts*`、`tw-animate-css`、`vite-plugin-singlefile`、`framer-motion`、`motion`、`gsap`、`lenis`）；⑥ 平台文本一律纯文本节点渲染（禁 `dangerouslySetInnerHTML`/`innerHTML`）；⑦ `qp-web` 不解析 `secrets.toml`，日志尾部展示前经平台脱敏规则过滤。

### 4.1 账户托管接入（`qp account` / `[web].account_onboarding`，Phase 1）

- **启用**：`[web].account_onboarding = true`（默认 `false`）时 `qp up` 在 `--qp-home` 之后给 `qp-web` 追加 `--account-command '["<python>","-I","-m","qp_cli","account","--config","<qp.toml>"]'`（与 `--deploy-command` 同构；也可由运维显式配置）。未配置时 `/api/meta` 的 `web.account_onboarding = false`，`/accounts` 只提示启用方法，两个接口回 `501 E_ACCOUNT_ONBOARD_UNCONFIGURED`。qp-exec 零改动，不经 `qp-ctl`。
- **`qp account` 子命令（除 `onboard-state --discover` 外均不解密 `secrets.toml`；全部不触发热加载，审计追加写 `<qp_home>/run/onboard_audit.jsonl`）**：
  - `onboard-state`：磁盘 `qp.toml` sha 与 `[[exec.accounts]]`、费率方案、需在网关授权的三个身份 `[exec.identity, exec.monitor_identity, reference_identity_of(cfg)]`、`gateway_discovery`、`accept_pending` 与最近审计。默认（不带参数）`gateway_discovery.state = UNOBSERVED`，不解密、不连网关；
  - `onboard-state --discover`（仅运维在终端显式使用，**qp-web 永不传该参数**，页面因此恒为 `UNOBSERVED`）：解密 `secrets.toml` 的 `[exec]` 段（整段一次性解密，仅用 `[exec.monitor]` 会话秘钥），以 `exec.monitor_identity` 建一个短连接（`seq_store_path` 为空，不推进任何事件游标）只读调用 `get_account_mappings` + `get_discovered_accounts(status="pending")` 后关闭；网关须为该身份开启 `allow_account_catalog: true`（qmt-gateway ≥ 0.2.0）。结果：`OK` 时 `items` 为网关已生效但磁盘未登记的账户（`account_id`/`reported_account_type`/`mapped_at_us`，`approved_by` 恒 `null`），`needs_gateway_grant` 为网关判定对查询会话不在授权范围内的已生效账户，`missing_identities` 只列 `exec.monitor_identity`（`in_scope` 仅对查询会话求值，不对 `qpx`/`qpd` 下结论），另附 `discovered_pending`（待审批的发现声明：`discovery_id`/`agent_id`/`provider`/`broker_account_mask`/`declared_account_types`/`present`/`stale`/`last_reported_us`/`effective_status`）与 `server_us`；`[exec.monitor]` 未配置 url/secret 时为 `UNOBSERVED`；解密失败、配置非法或网关错误（含超时、连接失败、客户端失败）为 `ERROR`，`detail` 只含错误码与网关消息或异常类型名，绝不含秘钥。**仅离线可用**：网关对同一身份只保留一个会话（新会话会顶替 qp-exec 的 `qpm-` 监控会话使对账失明，或被拒为重复会话），因此 `exec.status.json` 显示 qp-exec 进程存活、该文件不可读或启动尝试进行中时直接 `ERROR` 拒绝且不连网关；在线发现需另设专用只读目录身份，留作后续选项；
  - `onboard`：stdin 读 `{request_key, expected_config_sha256, params}`。`params` 必须显式给出 `account_id`（`^[a-z0-9_]{1,32}$`）、`account_type ∈ {STOCK, CREDIT}`、`entity_id`（`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`）、`capital_cap_e4`（正整数十进制串，≤ 2^63−1）、`enabled_biz`（非空、不重复；STOCK ⊆ `{BUY, SELL}`，CREDIT ⊆ `{COLLATERAL_BUY, COLLATERAL_SELL}`）、`expected_fee_schedule_id`（须等于 `[exec.fees].schedule_id`）、`fee_schedule_confirmed: true`、`gateway_authorized_confirmed: true`，CREDIT 另需 `credit_failclosed_acknowledged: true`；`request_key` 须为 `web.<uuid>`。任一不合规 `400 E_INVALID_PARAMS{field}`，值含 TOML 结构字符（控制字符、`"`、`\`、`[`、`]`、`=`、`#`）时另写 `REJECT_INJECTION` 审计（`json.dumps` 转义、截断 256）。随后在 `run/config.lock` 下：同 `request_key` 同摘要返回首次结果、异摘要 `409 E_CONFLICT`；磁盘 sha ≠ `expected_config_sha256` → `409 E_CONFLICT`；账户已存在 → `409 E_ACCOUNT_EXISTS`；账户不是 `[[exec.accounts]]` 表数组 → `422 E_CONFIG_LAYOUT`。写入只用固定模板向文件末尾追加一个 `[[exec.accounts]]`（注释行只含 `request_key`/时间戳/净化后的 `os_user`，不合规的 `os_user` 写 `unknown` 并在审计记 `os_user_sanitized`），再以 `tomllib` 证明“新配置去掉最后一个账户深相等于旧配置、最后一个账户恰为期望字典”，否则 `422 E_CONFIG_INJECTION`；临时文件过 `load_config` 后备份 `qp.toml.bak.<prev_sha[:12]>.<ts>`、写 `ONBOARD_ACCOUNT` 审计、`fsync` + `os.replace`；
  - `rollback --to <prev_sha256>`（仅 CLI）：只撤销产生当前磁盘配置的那次托管——审计中须有 `prev == <prev_sha256>` 且 `new ==` 当前磁盘 sha 的 `ONBOARD_ACCOUNT`，且有字节 sha 等于 `<prev_sha256>` 的备份；否则 `E_ROLLBACK_CAS`/`E_BACKUP_MISSING` 并列出当前 sha 与候选备份。成功写 `ROLLBACK_ONBOARD`，恢复后的配置同样需要接受；
  - `accept --sha <sha>`：`qp config accept --manual` 的别名（`<sha>` 须等于磁盘 `qp.toml` sha），经统一接受门（§4.2）接受全部待接受的执行配置变更；`qp up --accept-config` 做同一件事。托管与回滚记录从共享的 `run/config.seq` 取 `seq`。
- **HTTP**：`GET /api/accounts/onboard-state` 在 CLI 输出上补 `exec_state`、`live_config_sha256`/`live_accounts`（qp-exec 在线时读 `platform_config`）与 `pending_restart`（在线且运行中 `platform_config.config_sha256` ≠ 磁盘 `disk_exec_config_sha256`；qp-exec 上报的是 exec 作用域指纹 `exec_config_sha256`，见 §4.2）。`POST /api/accounts/onboard` 受 §4 全部浏览器防护；请求体键集合恰为 `{ctx, request_key, expected_config_sha256, params}`（否则 `400 E_INVALID_BODY`），`ctx` 为 `InstanceCtx` 或 `null`：qp-exec `live` 时须等于当前实例三元组，`not_running`/`stopped_clean` 时须为 `null`，不符 `409 E_STALE_CTX`；`live` 且 `runtime_info.lifecycle.state ∈ {DRAINING, STOPPING}` 或状态不确定（`unresponsive`/`connecting`/`lost`/启动中/身份不确定）→ `409 E_LIFECYCLE_LOCKED`。qp-web 只把 `{request_key, expected_config_sha256, params}` 原样经 stdin 交给 `qp account onboard`，CLI 的拒绝按其 `status`/`code`/`field` 回给页面（`origin: "tool"`）。
- **页面（`/accounts`「托管接入与审批」）**：网关发现区（Phase 1 显示 `UNOBSERVED`——qp-web 不传 `--discover`，提供「手动发起托管…」；Phase 2 的 `reported_account_type` 只读展示、绝不预填）；Tier-A `<dialog>`（3px 警示条、初始焦点「取消」、确认需输入账户 ID 或 `ONBOARD`）中账户类型初始未选、`entity_id`/资本上限为空、业务不预勾，须勾选费率核对与三个网关身份授权确认；CREDIT 显示固定 fail-closed 文案并强制知情勾选；打开时冻结 `request_key` 与 `expected_config_sha256`。`pending_restart` 或 `accept_pending` 时常驻横幅：“须在终端人工执行 `qp down && qp up --accept-config`”与回滚指引（预填审计中的 `prev_config_sha256`），附 `/control` 跳转与 `CliCommandCard`。

### 4.2 平台配置页（`/settings`）：Tier 1 设置、Tier 2-D 数据配置与配置总览

- **Tier 1 qp-web 设置**（只被 qp-web 自己消费，即时生效）：存于 `<qp_home>/web/settings.json`，每次保存追加一行 `<qp_home>/web/settings_audit.jsonl`（`WEB_SETTINGS_SET`，含前后 etag 与逐键变化）；进程内锁串行化，`write_json_atomic` 原子替换，只用标准库 `json`。键与校验：
  - `gateway_url`：`null` 或 `http`/`https` 链接（`urlsplit` 校验：主机非空、不得内嵌用户名/口令、无空白与控制字符、≤ 512 字符）；非 `null` 时覆盖 `--gateway-url` 启动参数（`/api/meta` 的 `web.gateway_url` 即生效值），页面只以 `<a target="_blank" rel="noopener noreferrer">` 纯文本链接渲染；
  - `bars_default_count`（十进制串 `1..500` 或 `null`）、`bars_default_period`（7 周期之一或 `null`）、`bars_default_adjust`（`M1_ADJUST_MODES` 之一或 `null`）、`explorer_symbols[]`（`SYMBOL_PATTERN`，去重后 ≤ 50 个）：`/modules/data` 缓存 Bar 查询（§2.1）的初始周期、复权、条数与标的候选。

  主题、密度与列偏好仍只存浏览器 `localStorage`（§6.2）。`GET /api/web/settings` 返回 `{etag, settings, updated_us, load_error, fallback.gateway_url}`；`POST /api/web/settings` 请求体键集合恰为 `{expected_etag, settings}`（`settings` 须恰含上述 5 键，否则 `400`），受 §4 全部浏览器防护（`PUT` 等方法 `405`），`expected_etag` 与当前不符 → `409 E_CONFLICT`（回带当前 `etag`），字段不合规 → `400 E_INVALID_PARAMS{field}`；qp-web 未指定 `--qp-home` 时两者均 `501 E_SETTINGS_UNCONFIGURED`。
- **配置总览**（`[web].config_management = "off" | "terminal_accept" | "web_accept"`，默认 `off`，只能在终端修改 `qp.toml`）：不为 `off` 时 `qp up` 给 `qp-web` 追加 `--config-command '["<python>","-I","-m","qp_cli","config","--config","<qp.toml>"]'`。qp-web 不导入 `qp_cli` / `tomllib`，一切经该子进程 JSON 往返：
  - `qp config schema --json`：`schema_ver`、`managed_keys`（Tier 2-D 白名单及范围）与 18 个分节（`[platform]`、`[exec]`、`[exec.fees]`、`[exec.alerts]`、`[exec.reference]`、`[exec.broker]`、`[exec.monitor]`、`[[exec.accounts]]`、`[sim]`、`[sim.market]`、`[[sim.instruments]]`、`[data]`、`[data.tickflow]`、`[data.qmt]`、`[data.qmt.tls]`、`[data.qmt.zmq]`、`[web]`、`[deploy]`）的每个键：`tier ∈ {2-D, 2-X, 3}`、`scope`、类型与约束、Tier 3 锁定原因、终端修改命令（`cli_command`），`exec.max_strategies` 与 `exec.accounts.*.enabled_biz` 另带 `not_enforced_by_exec: true`；
  - `qp config state --json`：`config_management`、`env`、`data_source`、五个指纹（`base_sha256`（= `raw_sha256`，`qp.toml` 原始字节）、`managed_sha256`（`qp.managed.toml` 原始字节，不存在为 64 个 `0`）、`exec_config_sha256`（生效配置去掉 `[data]` 中除 `enabled` 外的键、`[web]`、`[deploy]` 后的规范 JSON）、`managed_exec_sha256`、`data_config_sha256`（生效 `[data]` 子树，`data.source = "sim"` 时含 `data.sim` 合成行情输入；qp-data 在 ready/health 帧上报））与逐键 `base_value`、`managed_value`、`effective_value`、`tier`、`scope`、`inactive`（`env != "sim"` 时的 `[sim]`、`source != "qmt"` 时的 `[data.qmt*]`、`source != "tickflow"` 时的 `[data.tickflow]`），以及 `web_writable`（Tier 2-D、条件满足且覆盖文件有效）、`managed_status`；另有 `merged`、`managed_errors[]`（`{key, code, message, revertable}`）、`managed_entries[]`、`pending`（暂存）、`rollback`（可回滚的上次写入）与最近 20 条配置审计；
  - `schema`/`state` 不写任何文件；所有 `qp config` 子命令都**从不打开、解析或 stat `secrets.toml`**：秘钥键只显示 `secret://<section>/<name>` 引用，告警 URL（可能内嵌凭据）只显示协议与主机。
- **HTTP**：`GET /api/config/schema` 首次请求时才调用 `schema --json`（绝不在 lifespan 中阻塞），按 `schema_ver` 缓存；`GET /api/config/state` 调用 `state --json`，`schema_ver` 变化时让缓存失效，并从 qp-exec `platform_config` 补 `running_value`（`exec.enabled_algos`、`exec.max_strategies`、各账户字段）、从 `runtime_info.data.config_sha256` 补运行中 qp-data 指纹，另给 `running.pending_restart`（qp-exec 在线且其 `config_sha256` ≠ 磁盘 `exec_config_sha256`；qp-exec 的 `platform_config.config_sha256` 上报的就是 `exec_config_sha256`，因此 2-D 改动永不误报）与 `running.data_pending_restart`（运行中 qp-data 指纹 ≠ 磁盘 `data_config_sha256`）；覆盖文件无效时两者都不判定。`config_management = "off"`（未配置 `--config-command`）时两者都回 `200`、`configured: false`、`code: "E_CONFIG_UNCONFIGURED"`：`schema` 为 `null`，`state` 降级为 `/api/meta` 与 qp-exec `platform_config` 可得的信息，页面同时给出开启总览的命令卡。`/api/meta` 的 `web.config_overview` 表示是否已配置。
- **`qp.managed.toml` 覆盖层（Tier 2-D）**：`<qp_home>/qp.managed.toml` 只由 `qp config` 整文件生成（`schema_ver = 1`，临时文件 + `fsync` + `os.replace`，删除覆盖层即 `unlink`），`qp.toml` 永不被 `qp config` 改写。`load_config` 先校验 `qp.toml`，再按白名单把覆盖值**整体替换**到基线上并对合并结果跑全部既有校验：
  - 白名单（本版）：`data.symbols`（`SYMBOL_PATTERN`、不重复、≤ 500）、`data.allowed_lateness_ms`（`0..10000`）、`data.qmt.max_symbols_per_call`（`1..500`，仅 `source == "qmt"`）、`data.tickflow.final_lag_ms`（`0..3600000`，仅 `source == "tickflow"`）。条件不满足的覆盖（以及任何 `data.qmt.*`、`env != "sim"` 时的 `sim.*`）保留但不合并，计入 `managed_inactive`，不报错；
  - 其他任何键（Tier 3、`[[exec.accounts]]`/`[[sim.instruments]]` 等表数组、非法取值、`schema_ver` 不符、TOML 语法错误）都使 `load_config` 报 `ConfigError` 并提示 `qp config revert <key>` / `qp config rollback --scope data`：qp-exec 拒绝启动，`qp data run` 以 `BOOT_REFUSED`（72）退出，qp-exec 的 `runtime_info.children[kind=data].last_exit_reason` 显示 `rc=72`；
  - **分层降级加载**：`load_config_layers` 返回 `base_cfg`（只含 `qp.toml`）、`managed_raw`、`managed_errors[]` 与 `merged_cfg | None`。`qp config *` 与 `qp up/down --web-only` 在全局 `load_config` 之前分发、走分层加载（`[web]` 不可被覆盖），覆盖文件损坏时控制台仍可拉起并在网页上修复；
  - 2-D 只改 `data_config_sha256`，不改 `exec_config_sha256`、`base_sha256`，因此既不触发 qp-exec `pending_restart`，也不会“洗白” §4.1 未接受的账户托管（接受门仍按 `qp.toml` 字节判定）。
- **写子命令（`qp config stage|apply|discard|revert|rollback`）**：全部持有与 `qp account` 共用的 `run/config.lock`，每条记录在锁内从 `run/config.seq` 取单调递增的 `seq`，向 `run/config_audit.jsonl` **只追加**一行（`STAGE`/`APPLY`/`DISCARD`/`REVERT`/`ROLLBACK`/`REJECT_FORBIDDEN`，含 `request_key`、摘要、前后指纹与逐键差异，既有行永不改写）。请求为一个 JSON（`--request -` 从 stdin 读入，网页路径），终端也可直接用参数（`stage --set data.symbols=600519.SH,000001.SZ`、`apply --scope data`、`discard`、`revert <key>`、`rollback --scope data`，按当前磁盘指纹构造请求）；同 `request_key` 同摘要返回首次结果，异摘要 `409 E_CONFLICT`：
  - `stage {request_key, expected:{base_sha256, managed_sha256}, changes:[{key, value}]}`（整数为十进制串，`data.symbols` 为数组并按序去重）：非白名单键 `400 E_CONFIG_KEY_FORBIDDEN` 并写 `REJECT_FORBIDDEN`；条件不满足 `409 E_CONFIG_KEY_INACTIVE`；取值不合规 `400 E_INVALID_PARAMS`；磁盘指纹不符 `409 E_CONFLICT`；覆盖文件无效 `409 E_MANAGED_INVALID`；已有暂存 `409 E_STAGE_PENDING`；与生效值相同 `409 E_NO_CHANGE`；合成后的覆盖文件须通过全量 `load_config`（`422 E_CONFIG_INVALID`），且合并后有效配置的差异须**恰好**等于 `changes`、`exec_config_sha256` 不变（`422 E_CONFIG_INJECTION`）。通过后写 `run/config.pending.json`——`load_config` 从不读取它，qp-data 崩溃重拉不会应用暂存；
  - `apply {…, scope:"data"}`：暂存须存在（`409 E_NO_PENDING`），请求与暂存记录的两个指纹都须等于磁盘（否则 `409 E_CONFLICT` / `E_PENDING_STALE`）；重新校验后备份当前覆盖层到 `run/config_backups/`、先写 `APPLY` 审计再原子替换，返回新的 `data_config_sha256` 与 `restart_hint ∈ {data_restart, exec_offline, data_disabled}`。**apply 从不发送 `data_restart`**；
  - `discard {request_key, expected:{stage_audit_id}}`：丢弃暂存；
  - `revert {…, key}`：从覆盖层删除一个键（含非白名单键，覆盖文件无效时也可用；TOML 语法错误时 `409 E_MANAGED_UNPARSEABLE`，请改用 rollback），恢复 `qp.toml` 基线值；
  - `rollback {…, scope:"data"}`：恢复最近一次尚未回滚、且写入前覆盖层有效的 `APPLY`/`REVERT` 之前的备份（写入前不存在则删除覆盖层；重复回滚逐级向前）；覆盖层有效但已被审计外改动 → `409 E_ROLLBACK_CAS`，备份缺失 → `409 E_BACKUP_MISSING`。覆盖文件连 TOML 都不合法时也能回滚到上次应用前的备份。
- **HTTP 写入**：`POST /api/config/{stage,apply,discard,revert,rollback}`，请求体键集合分别为上述 JSON 再加 `ctx`（否则 `400 E_INVALID_BODY`），`request_key` 须为 `web.<uuid>`；受 §4 全部浏览器防护（`PUT` 等 `405`）；`ctx` 规则同 §4.1（`409 E_STALE_CTX`；状态不确定 `409 E_LIFECYCLE_LOCKED`；data 作用域不受 `DRAINING`/`STOPPING` 限制）；未配置 `--config-command` 时 `501 E_CONFIG_UNCONFIGURED`。qp-web 去掉 `ctx` 后经 stdin 交给 `qp config <op> --request -`，在进程内唯一的 `config_lock`（与账户托管共用）下串行执行，CLI 拒绝按 `status`/`code`/`field` 回给页面（`origin: "tool"`）。
- **页面「数据配置（Tier 2-D）」**：四个键各显示基线 / 覆盖 / 生效 / 运行中（运行中 qp-data 指纹 = 磁盘 `data_config_sha256` 时即生效值，否则标“旧配置（待重启）”），可编辑后「暂存变更」，暂存差异区提供「应用」「丢弃」；有覆盖的键提供「恢复基线」，有可回滚写入时提供「回滚上次写入」；`managed_errors[]` 逐条列出并提供「撤销该覆盖」、回滚与终端命令卡；未生效覆盖可「清除」。应用后**第 2 步**单独出现「重启 qp-data 使其生效」：走既有 `POST /api/actions/data-restart`（自己的 `request_key`、钉住 `run_id`、进入回执坞），确认框列出实时 `data_subscribers` 数与冲击（清空当日 Live(D) 与全部 HistoryStore、断开全部策略数据连接并下发 GAP、中断进行中的 `/api/data/bars` 查询、冷启动读穿），有订阅者（或数量未知）时升级为 Tier A；遇 `409 RUN_ID_MISMATCH` 时按 `runtime_info.data.config_sha256` 是否等于目标指纹判定“已生效”或“请再次重启”。`/settings` 与 `/modules` 在 `children[kind=data].last_exit_reason == "rc=72"` 时显示红色 `BOOT_REFUSED` 横幅，一键 `rollback --scope data` 后接同一重启步骤（未启用网页写入时给出终端命令卡）。
- **Tier 2-X 执行配置**（同一覆盖层，作用域 `exec`）：`exec.enabled_algos`（1–16 个名称）、`exec.account_overrides."<account_id>".capital_cap_e4`（`1..2^63−1`，上调与下调）、`data.enabled`，以及仅 `env = "sim"` 生效的 `platform.trading_day`、`sim.calendar`/`start`（覆盖值只能是 `HH:MM:SS`；`"wall"` 只能写在 `qp.toml`，见 05 §4.4）/`max_participation_bp`/`cancel_propagation_ms` 与 `sim.instrument_overrides."<symbol>".{inst_class,tick_e4,up_limit_e4,down_limit_e4,lot,suspended,t0,ref_px_e4}`。按 `account_id`/`symbol` 匹配 `qp.toml` 中的元素（与数组顺序无关），目标不在 `qp.toml`（如账户已回滚）的覆盖计为未生效的孤儿覆盖、可「清除」；覆盖表只允许上述字段。`stage` 一次只能是同一作用域（`400 E_SCOPE_MIXED`），`apply/rollback --scope exec` 返回 `restart_hint = "exec_accept_restart"`；qp-exec `DRAINING`/`STOPPING` 时网页的 exec 作用域写入 `409 E_LIFECYCLE_LOCKED`。资金上限下调低于已激活分配时，qp-exec 启动预检以 `E_CAPITAL_CAP_BELOW_ALLOCATION` 拒绝（明细见 `boot_refusal.json`）。
- **统一接受门**（03 §1）：`qp config state` 的 `accept` 给出 `required`、`code`、水位 `upto_seq`/`accepted_upto_seq`、待接受变更列表、`managed_exec_sha256` 与快照。`qp config accept [--manual]`（终端）与 `POST /api/config/accept`（仅 `config_management = "web_accept"`，否则 `404`）请求体 `{ctx:null, request_key, expected:{upto_seq, exec_config_sha256, managed_exec_sha256}, manual, confirm_text, gateway_authorized_confirmed}`：CAS 不符 `409 E_CONFLICT`；没有待接受项 `409 E_NOTHING_TO_ACCEPT`；只有覆盖文件手改时须 `manual`（`409 E_MANUAL_REQUIRED`）。网页接受另需 qp-exec 离线（qp-web 先持启动锁并确认无在途启动，CLI 再按 `run/launch.lock` → `run/config.lock` 顺序取锁，按 pid + 创建时间判活并试取 `<exec_db>.lock`，否则 `409 E_EXEC_RUNNING`）、`confirm_text == "ACCEPT <exec_config_sha256 前 8 位>"`（`400 E_CONFIRM_TEXT`），含账户托管时还需 `[web].account_onboarding = true`（否则 `403 E_ACCEPT_TERMINAL_ONLY`）与网关授权勾选。接受写带 `seq` 的 `ACCEPT_CONFIG{origin, kind ∈ {CHANGES, MANUAL_EDIT}, accepted_upto_seq, …}` 并原子替换 `run/config_accept.json`。`/settings` 的「执行配置（Tier 2-X）」区提供按键编辑、恢复基线、回滚与接受面板（Tier A 对话框，逐字输入 `ACCEPT <sha8>`；未启用网页接受时给终端命令卡），qp-exec 离线时顶栏与 `/settings` 回显 `boot_refusal.json` 的 `code` 与明细。

## 5. 静态策略发布、6 阶段不可变环境构建与两阶段校验

### 5.1 静态 wheelhouse 与创建向导

- **代码静态、配置动态**：`packages/qp-strategies` 在发布阶段打成静态 wheel 及完整带哈希依赖清单 `<wheel>.lock.txt`，一并放进 `<qp_home>/wheelhouse/`。生产机不保留策略源码；Web 不编辑代码、不打 wheel、不生成锁文件。示例策略：`qp_strategies.sma_cross`（入口点 `sma_cross`）；本平台仅依赖统一接口契约（02 §5）。
- **发布工具 `tools/release_wheelhouse.py`**（开发机执行，`uv run python tools/release_wheelhouse.py --out <qp_home>/wheelhouse [--strategy-package qp-strategies] [--platform win_amd64 --platform manylinux_2_17_x86_64] [--python-version 3.12] [--no-deps-download]`）产出 wheelhouse 布局 `wheelhouse/{*.whl, *.whl.lock.txt, host/, deps/}`：
  - `host/`：宿主运行时 wheel（`qp-contracts`、`qp-data`、`qp-cli`），以 `SOURCE_DATE_EPOCH` = HEAD 提交时间可复现构建；先构建到 `.host-<pid>` 暂存目录，再整体替换 `host/`（旧目录先改名、暂存改名就位、再删旧目录），保证每个宿主包恰好一个 wheel（`qp deploy build-env` 默认取 `host/*.whl` 全部）；
  - 顶层：策略 wheel 及其锁文件。锁 = `uv export --frozen --no-dev --no-emit-workspace` 对策略包与 `qp-data` 的并集（按规范化名去重），**不含工作区包**（它们以本地宿主 wheel 提供、优先于锁，哈希计入 `env_id`）；写出后用 `qp_cli.deploy.wheelhouse.load_lock` 自检（逐行锁版本 + 哈希、无选项行），当前即 `msgspec==… --hash=…`；
  - `deps/`：离线三方 wheel，按每个 `--platform` 执行 `pip download --only-binary :all: --no-deps --platform P --python-version V --implementation cp -r <lock>`，每个文件的 SHA-256 必须命中锁内哈希，否则失败退出。放在子目录使其不出现在 `qp deploy list` 与网页向导；带环境标记（marker）的未来依赖可能需要按平台分别解析（当前仅 `msgspec`）；
  - 结束时在 stdout 输出 JSON 汇总（各 wheel 与 SHA-256、锁 SHA-256、`deps/` 文件）。
- **8 步向导**：① 选 wheel 与 `entry_point`（只读 zipfile 元数据不执行策略代码）并填 `strategy_id` → ② 备环境（已封存复用，否则调用 `qp deploy build-env`）→ ③ 按 `(env_id, wheel_sha256, entry_point)` 三元组读取 `describe.json`（含 `api_version`、是否提供 `trigger_plan`、已实现能力及默认参数下的只读计划）生成参数表单，由该封存环境执行 `check-params` 做参数校验、触发计划规范化与能力核对（返回规范化计划、`plan_hash`、错误与警告；页面旁侧**只读展示触发计划**，无编辑触发入口与新增写动作）→ ④ 按 `BookConfig` Schema 填路由/资本/算法/配额 → ⑤ `strat_validate`（无副作用）→ ⑥ 登记 `strat_deploy` → ⑦ 激活 `strat_switch` → ⑧ 启动 `strat_start`（⑥⑦⑧ 为三次独立确认；启动确认框提示今日已过定点触发不补）。
- **向导草稿、指纹作废与 ⑥⑦⑧ 独立状态机**：
  - 草稿按 `sessionStorage` 键 `qp.web.wizard.v1:${mode}:${strategy_id|'new'}:${db_id}:${boot_seq}` 严格隔离；进入步骤 ② 时先查 `GET /api/deploy/jobs` 重挂在途构建任务；**恢复草稿后永不自动提交**。
  - 上游编辑自动作废下游指纹（修改 wheel / `entry_point` / `env_id` 作废参数与校验；修改参数或 `BookConfig` 作废校验）；步骤 ⑥ 仅当 `validated_fingerprint === sha256(env_id, wheel_sha256, entry_point, params_text, book_text)` 时才解锁。
  - 步骤 ⑥⑦⑧ 各自维护独立状态机 `IDLE → CONFIRMING → IN_FLIGHT → EXECUTED | REJECTED | UNKNOWN`：`EXECUTED` 永久只读不可二次提交，`UNKNOWN` 锁定原 `request_key` 仅走只读回执核销；步骤 ⑥ 成功后，步骤 ⑦ 须待 `strategy_catalog` 实时出现新代次才解锁。

### 5.2 不可变环境 `envs/<env_id>/` 6 阶段构建顺序（Rev3 定稿）

- **工具统一**：Web 与 CLI 均通过子进程调用 `qp_cli.deploy`（`qp deploy build-env`），qp-exec 永不参与构建。
- **强制锁文件**：缺 `<wheel>.lock.txt` 或任一项缺哈希一律拒绝；支持联网（`--require-hashes`）或显式离线（`--offline --no-index --find-links <wheelhouse> [--find-links <wheelhouse>/deps] --only-binary :all: --require-hashes`，`deps/` 存在时才追加）。
- **完整内容寻址**：`env_id = sha256(规范化{构建规则版本, Python 实现/版本/ABI, 平台标签, 策略 wheel SHA-256, 宿主运行时全部 wheel SHA-256, 锁文件 SHA-256})`——任一输入变化均生成新 `env_id`；全部输入相同时可原样重建。
- **跨进程互斥与 6 阶段顺序**：全程持有系统级文件锁 `envs/.lock-<env_id>`（拿锁后才清理残余临时目录 `envs/.tmp-<env_id>-<pid>/`）：

```mermaid
flowchart LR
  LOCK["取系统文件锁<br/>envs/.lock-env_id<br/>(盘中交易门 OPEN/有挂单则拒建)"] --> ST1["1. RESOLVE<br/>算 6 项完整输入 env_id<br/>已存在且复验通过→直接复用"]
  ST1 -->|"未建"| ST2["2. CREATE<br/>清理残余 .tmp 后<br/>建 envs/.tmp-id-pid/"]
  ST2 --> ST3["3. INSTALL<br/>按 .lock.txt + --require-hashes<br/>安装宿主运行时 + 策略 wheel<br/>(支持显式离线 wheelhouse)"]
  ST3 --> ST4["4. SEAL_RUNTIME<br/>临时根写 manifest.json<br/>冻结运行时 (此时未发布)"]
  ST4 --> ST5["5. DESCRIBE<br/>qp_boot.py --root env:临时根<br/>单一加载根 + 清单来源核对<br/>(绝不预挂 app 目录)"]
  ST5 --> ST6["6. PUBLISH<br/>写 describe.json → 原子改名<br/>为 envs/env_id/ → 最终目录复验"]
  ST3 & ST4 & ST5 & ST6 -. "任一步失败 / 取消" .-> FAIL["任务记 FAILED / CANCELLED<br/>零可引用最终目录 (无脏发布)"]
```

  1. **`RESOLVE`**：算 `env_id`；最终目录 `envs/<env_id>/` 已存在且复验通过则直接复用；
  2. **`CREATE`**：建临时根 `envs/.tmp-<env_id>-<pid>/`；
  3. **`INSTALL`**：按锁清单安装宿主运行时（`qp-contracts` + 无 extra `qp-data` + `--no-deps` `qp-cli`）与策略 wheel 及其锁定依赖（禁 editable）；
  4. **`SEAL_RUNTIME`**：在临时根写入 `manifest.json`（全部输入摘要、已安装分发与 `RECORD` 哈希），此后临时根运行时内容冻结不可修改（此时尚未发布，外部不可引用）；
  5. **`DESCRIBE`**：通过 `qp_boot.py --root env:<临时根>` 以**该已封存临时根为唯一加载根**执行 `describe`（严格走完整清单来源核对，绝不预挂 app 版本目录），输出暂存工具内存；
  6. **`PUBLISH`**：将 `describe.json`（带 `env_id` 与所依据 `manifest.json` 摘要）写入临时根 → 原子改名为 `envs/<env_id>/` → 从最终目录重读 `manifest.json` 与 `describe.json` 交叉复验。
- **磁盘任务状态**：工具写入 `<qp_home>/jobs/<job_id>/state.json` 与 `log.txt`（≤2 Hz）；Web 退出不影响构建完成；支持写取消标记（`CANCELLED`）；读状态发现进程已亡且未终态则显示 `ABANDONED`。
- **构建调度与 M1 只读 GC**：在 W0-07 给出磁盘预算前，生产环境只要 qp-exec 运行且有交易门 OPEN 或未决委托，**工具强制拒绝新建环境**（仅允许复用已封存环境）；构建进程设为后台 I/O 优先级。**M1 禁用破坏性环境删除**，仅提供只读 `qp deploy gc --list`（对照 `env_refs` 列出未引用候选，零文件系统改动）。

### 5.3 两阶段 `BookConfig` 校验与上次运行清单恢复

- **登记校验**（`strat_validate` / `strat_deploy`）：校验账户启用、路由无重、`∑ share_e8 == 10⁸`、业务与算法白名单、单账户上限、环境清单与参数哈希；跨策略额度叠加仅报警告。
- **激活校验**（`strat_switch` qp-exec 串行事务内，失败返 `E_CONFLICT`）：按“其他策略当前激活配置（含 `STOPPED` 但仍有持仓策略）+ 本次目标配置”重算每账户分配总额，超账户上限即拒绝；核验 `book` 名未改、仍有持仓/负债的账户路由不可删；当日买入额度、频次与费用归属按 `(strategy_id, book)` 跨代次连续累计。
- **重启手动恢复（永不自启）**：qp-exec 启动事务重置全部 `RUNNING` 策略并填 `last_run`；页面仅列出紧邻 `boot_seq - 1` 且仍有效激活的策略；人解除适用的暂停后一次确认各策略代次与 `desired_ver`，`qp-web` 按顺序逐个发 `strat_start`（等上一个长动作成功后才发下一个，首个失败即停并报告部分结果）。

## 6. React 前端工程、离线预构建与双主题 Token

### 6.1 离线预构建前后端选型

| 层 | 选型 | 关键约束 |
|---|---|---|
| 后端 | **Starlette + uvicorn**（纯 h11 + asyncio，不含 `standard` extra） | 单 worker、不开 reload、纯 Python 零编译、放 `qp-web[server]` extra |
| 序列化 | `msgspec`（复用 `qp-contracts`） | 全量视图/动作参数直接复用 |
| 前端工程 | **React 19 + TypeScript + React Router + Vite 8（Rolldown）+ Tailwind CSS v4 + TanStack Table v8（+ Virtual）+ Lucide Icons + `@floating-ui/react-dom` + 11 个允许的独立 `@radix-ui/react-*` 原语包** | 源码位于 `packages/qp-web/frontend/`，构建期预编译至 `packages/qp-web/src/qp_web/static/` 并入库，**运行期零 Node**；单入口、零动态 `import()`、零路由懒加载（防热升级后旧标签页切路由 404）；dev 与 build 统一唯一基准路径 `base: '/static/'`；交互原语遵循 §4 防护 ⑤ 准入（原生 `<dialog>`/`<select>`/`popover` + `@floating-ui/react-dom` + `tooltip` 及 10 个独立 Radix 包，零 `react-remove-scroll`）；M1 不安装 `lightweight-charts`（无真实时序端点，严禁伪造曲线）；`build_id` 或 `web_instance` 与页面加载时不同即锁写并提示刷新 |
| 依赖、产物与字体 | **`npm` + `package-lock.json`（v3，精确版本，`--ignore-scripts`）** + `THIRD-PARTY-LICENSES.md` + `build-manifest.json` + **纯系统字体栈** | 以 `npm` + `package-lock.json` 锁定全量前端依赖（无手工 vendor 清单）；`.npmrc` 启用 `ignore-scripts=true` / `save-exact=true`、`node_modules/` 不入库；`vite build && check-dist` 输出精确受控文件集（`index.html`、`theme-init.js`、`favicon.svg`、`THIRD-PARTY-LICENSES.md`、`build-manifest.json`、唯一 `assets/index-<hash>.js` ≤900 KiB、唯一 `assets/index-<hash>.css` ≤200 KiB，零 `.map`、零 `data:` URI）；`build-manifest.json` 无时间戳，记录 `lockfile_sha256`、`source_sha256` 与逐文件 SHA-256 供无 Node 的 pytest 核验；**零外部字体、零 `.woff2`**（纯系统无衬线/等宽栈，衬线仅用于品牌字标与页面 `h1`）；UI 端到端测试用 Python 版 Playwright（根 `[dependency-groups] e2e`，不进 npm） |

### 6.2 双主题 Token 与 L0 `#0D1117` 隔离守卫

`qmt-gateway-web`（L0 Gateway）采用冷碳黑终端风（`#0D1117`）。`qp-web` 提供 **`warm-paper`（暖纸朱墨，默认）** 与 **`warm-charcoal`（暖炭终端）** 两套内置主题，通过 `<html data-theme="<id>">` 零刷新切换，偏好存 `localStorage`（`qp.web.theme` 及密度 `qp.web.density ∈ {standard(32px), compact(28px)}`，禁 Cookie；未识别的旧主题 ID 一律回落为 `warm-paper`），不提供自定义主题导入/导出。

| 主题 ID | 名称 | 画布 / 表面 / 次表面 / 凹陷底 | 刊线 / 4px 识别条 / QP 方印 |
|---|---|---|---|
| **`warm-paper`**（默认） | 暖纸朱墨 | `#FAF9F5` / `#FFFEF9` / `#F3EEE4` / `#ECE6DA` | `#D7CFC4` / `#A53B1D` / `#A53B1D`（字 `#FFF8EC`） |
| **`warm-charcoal`** | 暖炭终端 | `#25211C` / `#2D2924` / `#36312B` / `#1F1C18` | `#4A433B` / `#D9673F` / `#E0714A`（字 `#1B1814`） |

**唯一权威 Token 文件（`packages/qp-web/frontend/src/styles/tokens.css`）**（其他样式与组件严禁出现硬编码色值，仅经 `var(--...)` 与 Tailwind `@theme inline` 引用；两主题定义完全相同的变量集合）：
- **外观与品牌层**：`--bg`, `--surface`, `--surface-2`, `--sunken`, `--line`, `--ctl-border`, `--fg`, `--fg-2`, `--fg-3`, `--fg-disabled`, `--brand`, `--brand-hover`, `--on-brand`, `--strip`, `--seal`, `--seal-fg`, `--focus`, `--primary`, `--primary-hover`, `--on-primary`, `--scrim`, `--shadow`（主按钮采用墨底 `--primary`，朱色 `--brand` 仅用于品牌/导航激活/焦点/链接 hover，绝不用于数据或状态）；
- **锁定交易与风控语义层**：
  - `--up`（`#C21F26` / `#FF8A82`，A 股红涨/买，必配 `▲`/`+`）、`--down`（`#04704F` / `#4FD69C`，绿跌/卖，必配 `▼`/`−`）；
  - `--ok`/`--ok-bg`（`#17683B`/`#E6F2E9` 与 `#8FE0AE`/`#183A28`）；
  - `--warn`/`--warn-bg`（`#8A4B0B`/`#FBF0D2` 与 `#F2C879`/`#3D2F17`，`SIGNAL` 故障用虚线胶囊，仅影响信号不冻账户）；
  - `--danger`/`--danger-bg`/`--on-danger`（`#8F1D23`/`#FBE7E5`/`#FFF8EC` 与 `#FFA8A2`/`#45211F`/`#25211C`，`REFERENCE` 故障用实心胶囊、Tier A 确认框 3px 左条）；
  - `--unknown`/`--unknown-bg`（`#6D3BA5`/`#EEE7FA` 与 `#D1B6FF`/`#31263F`，紫色仅限 `UNKNOWN` + 滞留秒表）；
  - `--stale-fg`/`--stale-bg`/`--stale-border`（`#5F5A54`/`#ECE7DF`/`#7A7268` 与 `#C2B7A9`/`#36312B`/`#8A7F72`，1px 虚线，保留原数据不降透明度）；
  - `--hold-fg`/`--hold-border`/`--hold-a`/`--hold-b`（`#8F1D23`/`#B4232B`/`#FFF8F5`/`#F3D6D2` 与 `#FFB4AE`/`#FF8A82`/`#45211F`/`#36201D`，135° 斜纹底 `MANUAL_HOLD` 横幅）。
- **对比度门禁**：无 Node 的 `tests/unit/web/test_web_tokens.py` 解析 `tokens.css`，对两主题全部 **186 组真实组件配对**（正文 ≥ 4.5:1、禁用文字 ≥ 3.0:1、非文本描边/焦点环/识别条/方印/状态边 ≥ 3.0:1）及纸面渐变三停点逐对机检；新增组件配色须先加入配对表与单测。
- **L0 `#0D1117` 隔离守卫**：
  - `warm-charcoal` 全部深色表面（`--bg`/`--surface`/`--surface-2`/`--sunken`）强制暖色相（`R − B ≥ 6`、`bg`/`surface`/`surface-2` HSL 色相 `20°–50°`），与 `#0D1117` 的 RGB 欧氏距离满足 `bg ≥ 25`、`surface ≥ 35`、`surface-2 ≥ 45`、`sunken ≥ 20`，任何 Token 均不得等于 `#0D1117`；
  - 两主题均**常驻 4px `--strip` 品牌识别条 + “QP” 方印 + 环境徽章**，并在视觉验收中保留与 L0 `#0D1117` 的同窗并排对照；
  - **永不跟随 OS `prefers-color-scheme`**（静态扫描禁止 `prefers-color-scheme` 与 `matchMedia`；`index.html` 静态写死默认 `data-theme="warm-paper"`，首帧前由同步 `/static/theme-init.js` 读 `localStorage` 恢复主题，零闪烁）。

## 7. 对 qp-exec 的负担封顶与 Web/部署验收摘要

- **qp-exec 负担封顶**：缓存 Bar 查询（§2.1）与检视读（§2.2）直连 `qp-data` 短连接，不经 `qp-ctl`、不占 qp-exec 事件循环；`data_maint` 写由 qp-web 限频 6 次/分且 qp-exec 单槽串行；`qp-ctl` 每连接限 50 req/s（单视图版本编码一次缓存，目标 ≤1 ms）；`runtime_info` 1 Hz 采样且 ≤128 KiB（数组有硬上限）；历史分页走独立只读连接线程（每页 50–200 条、有界超时）；`watch` 按键集合合并、慢即断开；子进程派生放线程执行器；交易期间禁止同盘新建环境直到 W0-07 给出预算。
- **核心验收**：
  - **G1**：R1–R9 含正反例 + CI `web-build` / `web-build-windows` 作业（`npm ci --ignore-scripts`、`typecheck`、`lint`、`vitest`、`vite build` + `check-dist`、Linux/Windows 与入库 `static/` 字节一致、`ci_gates --check secrets`）+ 无 Node pytest 校验 `static/build-manifest.json`（锁文件/源码/逐文件 SHA-256、锁文件黑名单、源码 CSP 与数值围栏、零外链/零 `data:`）+ `test_web_tokens.py`（186 组真实组件对比度 + L0 `#0D1117` 隔离守卫）；
  - **G2**：真实 v1 SQLite 关库重开 + `FakeCtlServer` 缓存/重连代号/SSE/HTTP 防护/禁止路由 404/`>2⁵³` 整数 + 空缓存离线 6 阶段构建 + `qp_boot.py` 同名异版来源核对 + CI `web-e2e` 阻断性 Playwright E2E（**8 场景**：8 路由与浮层巡游、双主题与忽略 OS 深色、大整数与表格 20 次更新稳态、STALE/`subs-clipped` 三级互锁与 `resume-manual` 篡改阻断及 502 回执恢复、向导断点恢复与步骤 ⑥ 防重、热升级 `build_id` 锁写与无 404、`capacity`/断流/离线连接态、`DRAINING` 生命周期门控仅认 `runtime_info.lifecycle.state`；**5 探针**：`securitypolicyviolation`、`pageerror`、`console.error`、非本机外链请求、`/static/**` 404 或 `text/html` 回退；+ **axe-core** 0 serious/critical）；
  - **G3**：双策略同账户同名 book 全流程；
  - **G4**：对等杀进程、外层 Job 嵌套矩阵、真实继承 stdio、分块 DPAPI、W0-07 预算性能对照。
