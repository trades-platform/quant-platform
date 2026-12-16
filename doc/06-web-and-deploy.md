# 06 · 本机 Web 控制台、策略静态发布与环境部署（`qp-web` / `qp_cli.deploy`）

> 本文是 **`qp-web` 对等进程模型、8 路由信息架构、实时缓存/SSE、HTTP 防护、静态策略 wheelhouse 发布、6 阶段不可变环境构建与 CSS Token 可换肤引擎**的唯一口径。控制协议定义见 02 §9，包与 `qp_boot.py` 边界见 01。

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
  - `qp up`（人工命令行）或页面“启动平台”按钮：确保 `qp-web` 运行后，显式请求拉起 qp-exec。
- **启动防误触发**：`POST /api/platform/start` 携带 `{launch_key, observed_boot_seq}`（从未见过为 `null`）；与 `qp-web` 当前已知 `boot_seq` 不符则拒收要求刷新；进行中的启动尝试合并，不排队补发；尝试记录落 `<qp_home>/run/launch.json`。最终唯一裁定者永远是 qp-exec 开库前获取的 `<exec_db>.lock`，绝无强杀或删锁路径。
- **对等故障语义**：`qp-web` 崩溃对交易零影响（qp-exec 在 60s 后发 Webhook）；`qp-exec` 崩溃或停机时 `qp-web` 保持存活并展示离线语义；交易时段可从新版本目录 `<qp_home>/app/<new_ver>/` 热重启升级 `qp-web`。`qp down` 仅停 qp-exec，`qp down --web` 才连 Web 一并停。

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

## 2. 8 路由页面与全模块可观测

通用展示铁律：定点数右对齐等宽（`--font-mono` + `tabular-nums`）；`null` 一律显示 `—` 绝不填 `0`；过期视图整块变灰标 `STALE`（只熄灭安心色，`UNKNOWN` / `MANUAL_HOLD` 等危险标识保留并注“最近已知”，不靠降低透明度）；模块状态严格区分 `DISABLED` / `UNOBSERVED` / `OK` / `STALE`。未协商能力、`UNOBSERVED`、`null`、`0 / false / []`、未加载、截断、`STALE` 七种情况各有不同的文字，不得互相替代；契约里没有的字段显示「未接入（M1）」，不与 `UNOBSERVED` 混用。

- **常驻顶栏**：环境徽章、执行组、`db_id` 尾 6 位、平台状态、`UNKNOWN` 数量与最长滞留计时、`MANUAL_HOLD` 屏障数与生效暂停数、数据新鲜度（`exec_fresh_us`）、进行中长动作数、皮肤切换器、外链 `打开 Gateway 工作台 ↗`。

| 路由 | 核心展示内容 | 允许的页面操作 |
|---|---|---|
| `/` 总览 | 四列泳道（策略 → qp-exec → 会话 → 账户）+ 异常优先表（未闭屏障、`UNKNOWN`、阻塞目标、`STALE` 数据源、崩溃子进程、未核销异常、失败/中断长动作） | 启动平台、停机、跳转详情 |
| `/strategies` 列表 | 顶部“上次运行清单”（仅 `last_run.boot_seq == 当前 boot_seq - 1`）；每策略分列展示 `desired_state`、`proc_state`、`cleared`、代次、心跳、blocked 与进行中长动作 | 新建策略、启/停/重启、按清单逐个确认恢复 |
| `/strategies/<id>` 详情 | ① 代次分页与任意两代参数/book 配置差异；② PID、`run_id`、租约、`link` 背压、只读触发计划与当日定点状态/触发计数、清理进度；③ 当前目标逐腿路由结果与母单算法进度；④ 子账本与活动单；⑤ 策略及 `BOOK` 范围审计 | 启动（确认框提示“此刻之前定点触发不补”）、停止、重启、切代、撤回、暂停、解除 `MANUAL` 暂停、登记新代次 |
| `/strategies/new`、`/strategies/<id>/deploy` | 8 步创建与新代次向导（§5.1） | 备环境、校验、登记、激活、启动（独立确认） |
| `/accounts`、`/accounts/<id>` | 交易门、屏障（回放标记的 `trusted_origin` 合取结果与原始输入，另栏标明“当前”水位与屏障；仅在 `(domain, account_id, segment)` 三者都已知且相等时并排对照，缺任一项单列）、子账本与 `UNALLOCATED`（柜台物理资产「未接入（M1）」，绝不反推）、预占、互锁、标的冻结、策略分配额（激活代次 `routes[].allocation_e4`）与上限 | 冻结账户/标的；关屏障与解冻生成带参数的 CLI 命令 |
| `/orders` | 活动单（含完整归属）、P0–P3 队列与令牌桶、最近成交与目标（游标分页） | 无（撤单走停止/撤回/暂停） |
| `/modules` 内部状态 | qp-exec 事件循环、每账户 Actor、Journal（`synchronous`、WAL 大小、提交分位）、`qpx`/`qpm` 会话、`RefCache`、对账器、告警与机外心跳、`qp-ctl`、`qp-data`（自带 `sampled_us`，TickFlow 与 `qpd` 独立成行，外源故障标注“仅影响信号不冻账户”）及分页订阅者、各策略宿主进程、Gateway 已知事实（未知标 `UNOBSERVED`）、`qp-web` 自身、部署任务 | 重启 `qp-data` |
| `/control` 运维 | 四级暂停、停机轮次与剩余挂单、长动作、审计尾部、wheelhouse/环境引用（`env_refs`）与构建日志 | 暂停、解除 `MANUAL` 暂停、停机、中止停机（仅 `DRAINING`）；`SHUTDOWN`/`EMERGENCY` 解除生成 CLI 命令 |

## 3. 实时更新模型（缓存 + SSE + 大整数）

```mermaid
sequenceDiagram
  participant ExecActor as qp-exec Actor (单写者)
  participant Ctl as qp-ctl 服务端
  participant Web as qp-web 缓存 (本地 conn_gen_local)
  participant UI as 浏览器 (Preact/htm)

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
    Web-->>UI: SSE upd(key, ver) + 15s 保活 (带 exec_fresh_us，大整数=十进制串)
    UI->>Web: GET /api/views/name (If-None-Match ETag 含 stale 位)
    Web-->>UI: 返回 >= ver 的快照 (或 304)
    Note over UI: 按 (boot_seq, ver) 单调过滤，丢弃先发后到的旧应答
  end
```

1. **双 `qp-ctl` 连接**：一条负责 `watch` + 读，一条专责写；两条 `welcome` 必须返回相同 `env`/`execution_group`/`db_id`/`boot_seq`，否则全部断开重连。
2. **每键缓存状态机**（`{cached_ver, dirty, in_flight}` + 本地递增**连接代号**）：
   - 先 `watch` 取得 `topic_ver` 栅栏再拉首份快照；收到失效事件必标 `dirty` 并最终触发重读（读取期间再失效记“完成后再读一次”）；
   - **仅新快照成功写入缓存后才发 SSE `upd{key, ver}`**，确保浏览器随后的 GET 必得该版本或更新版本；
   - 重连后丢弃一切旧连接代号的迟到读应答（即便 `boot_seq` 相同）；
   - 无浏览器订阅的键只记失效不读（首个订阅接入先刷新）；读失败保持 `dirty + STALE` 按 `0.5s → 1s → 2s → 5s` 退避重试，**其他键或 `ping` 成功绝不刷新失败键**；
   - 读连接每 2s 发 `ping`，连续 5s 无应答则整份缓存标 `STALE`；`boot_seq` 变更、重连或 `topic_ver` 跳号时清空全量重取。`runtime_info` 有浏览器 2s 轮询、闲时 10s（首连立即刷新）。
3. **浏览器侧一致性**：
   - SSE `GET /api/events` 发送 `hello{web_instance, web_ver, build_id, client_id, cache_epoch, boot_seq}` / `upd` / `stale` / `job` / `link` / `fresh`（`exec_fresh_us` 每次前进即推送，限速 1 次/秒）及每 15s 一次的命名事件 `ping`（不用注释行，JS 看不到注释）；每客户端有界 256 条队列同键合并，满则断连不反压 qp-exec；并发流上限 4，满员时仍以 200 流应答一条 `capacity` 事件后关闭；
   - **订阅**：浏览器收到 `hello` 后以 `POST /api/subscriptions {client_id, rev, keys}` 声明式全量替换本页订阅（与写接口同一套防护，不触达 qp-ctl 写连接，SSE 断开即清空）；`GET /api/views/<key>` 对未订阅键也可读穿；
   - 浏览器按 `(boot_seq, ver)` 单调丢弃迟到的旧 GET 应答；ETag 含 `stale` 位防止 304 掩盖过期；休眠或切回可见页先全量重取屏幕视图。
4. **全方向十进制字符串整数**：HTTP 视图、SSE、`/api/meta`、动作参数与 CAS 字段中的**全部整数**（不只是超过 JS `2⁵³` 的定点数、时间戳、版本号与序号）都以十进制字符串传输（布尔保持布尔，数字形标识符与 JSON 原文不转）；`qp-web` 按目标 Struct Schema 仅对声明为整数的字段转回 `int`，JSON 编辑框原文以文本直交 Python 解析，杜绝 JS 精度舍入。

## 4. Web 写操作边界与 HTTP 浏览器防护

- **开门动作划分（按前提能否由 qp-exec 自证）**：
  - **允许 Web**：`strat_deploy`、`strat_switch`、`strat_start`、`strat_stop`、`strat_restart`、`withdraw`、`data_restart`、`pause`、`freeze`、`shutdown`、`shutdown_abort`，以及 **`resume` 仅限 `kind = MANUAL`**（显式路由 `POST /api/actions/resume-manual`，`qp-web` 固定注入 `require_kind = "MANUAL"`，qp-exec 核对库中真实 `kind`；确认前展示影响预览——覆盖范围、受影响账户、剩余门控及可能立即恢复下单的目标，视图过期即禁用确认按钮）；
  - **仅限 CLI（无任何 Web 路由，POST 返回 404）**：`barrier_close`、`unfreeze`、`shutdown_verify`、以及 `SHUTDOWN`/`EMERGENCY` 暂停的 `resume`。
- **写透传纪律**：每条写动作使用显式独立路由（无通配写路径）；请求体 `{ctx, request_key, scope_key, params}`，`scope_key` **必填、无默认值**（线上缺省的 `GLOBAL` 无法证明“人选了全局”），原样转发 `qp-ctl`，`qp-web` 绝不代填 `ctx`、不生成新 `request_key`、不自动重试、断连不排队；以 `sys:` 开头的请求键本地拒绝。视图过期时仅允许对当前明确范围执行 `pause` 与 `freeze`（`DRAINING` 只放当前轮的 `shutdown_abort` 与 `freeze`，`STOPPING` 起全部禁用）。
- **能力门控（在路由里强制，不只是禁用控件）**：全部写路由要求 qp-exec 声明 `scoped_writes`；`strat-switch` 另需 `switch_cas`，`resume-manual` 另需 `resume_preview`，`pause` 且 `cancel_open = true` 另需 `pause_cancel_open`。未协商到时路由直接回 `503 {origin: "web", forwarded: false, code: "E_CAPABILITY", capability, advice: "CLI"}`，不产生 qp-ctl 请求，页面给出等价 CLI 命令。
- **结果未知**：发出前把待定收据写入 `sessionStorage`；没收到应答、`502`、`E_INTERNAL` 都按“可能已生效”处理，只经 `audit_receipt` / `operation` 只读查询恢复，**任何情况下都不用旧键重新提交**。
- **浏览器防跨站利用（非鉴权）**：① 仅监听 `127.0.0.1`；② 校验 `Host` 为 `127.0.0.1:<端口>` 或 `localhost:<端口>`（防 DNS 重绑定）；③ 全部写接口仅接受 `POST` + `Content-Type: application/json` + 自定义头 `X-QP-Web: 1`，若带 `Origin` 必须同源，不应答 CORS 预检；④ 不设 Cookie、不发 CORS 允许头；⑤ 每个应答（含错误、304 与单页回退）都带 `Content-Security-Policy: default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; object-src 'none'` 与 `X-Content-Type-Options: nosniff`；静态文件用 qp-web 自带的扩展名 → MIME 固定表（不查系统 `mimetypes`），零外链、零内联脚本、零 `data:` URI；`data-theme` 只写在 `<html>` 上；⑥ 平台文本一律纯文本节点渲染；⑦ `qp-web` 不解析 `secrets.toml`，日志尾部展示前经平台脱敏规则过滤。

## 5. 静态策略发布、6 阶段不可变环境构建与两阶段校验

### 5.1 静态 wheelhouse 与创建向导

- **代码静态、配置动态**：`packages/qp-strategies` 在发布阶段打成静态 wheel 及完整带哈希依赖清单 `<wheel>.lock.txt`，一并放进 `<qp_home>/wheelhouse/`。生产机不保留策略源码；Web 不编辑代码、不打 wheel、不生成锁文件。策略包内部结构推迟设计，本平台仅依赖统一接口契约（02 §5）。
- **8 步向导**：① 选 wheel 与 `entry_point`（只读 zipfile 元数据不执行策略代码）并填 `strategy_id` → ② 备环境（已封存复用，否则调用 `qp deploy build-env`）→ ③ 按 `(env_id, wheel_sha256, entry_point)` 三元组读取 `describe.json`（含 `api_version`、是否提供 `trigger_plan`、已实现能力及默认参数下的只读计划）生成参数表单，由该封存环境执行 `check-params` 做参数校验、触发计划规范化与能力核对（返回规范化计划、`plan_hash`、错误与警告；页面旁侧**只读展示触发计划**，无编辑触发入口与新增写动作）→ ④ 按 `BookConfig` Schema 填路由/资本/算法/配额 → ⑤ `strat_validate`（无副作用）→ ⑥ 登记 `strat_deploy` → ⑦ 激活 `strat_switch` → ⑧ 启动 `strat_start`（⑥⑦⑧ 为三次独立确认；启动确认框提示今日已过定点触发不补）。

### 5.2 不可变环境 `envs/<env_id>/` 6 阶段构建顺序（Rev3 定稿）

- **工具统一**：Web 与 CLI 均通过子进程调用 `qp_cli.deploy`（`qp deploy build-env`），qp-exec 永不参与构建。
- **强制锁文件**：缺 `<wheel>.lock.txt` 或任一项缺哈希一律拒绝；支持联网（`--require-hashes`）或显式离线（`--offline --no-index --find-links <wheelhouse> --only-binary :all: --require-hashes`）。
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

## 6. 技术栈与 CSS Token 可换肤引擎

### 6.1 零构建前后端选型

| 层 | 选型 | 关键约束 |
|---|---|---|
| 后端 | **Starlette + uvicorn**（纯 h11 + asyncio，不含 `standard` extra） | 单 worker、不开 reload、纯 Python 零编译、放 `qp-web[server]` extra |
| 序列化 | `msgspec`（复用 `qp-contracts`） | 全量视图/动作参数直接复用 |
| 前端 | **原生 ES 模块 + Preact + htm** | 无 Node/打包构建步骤；**一个 vendor 模块** `htm@3.1.1/preact/standalone.module.js`（内含 Preact + hooks + htm，零 `import`，SHA-256 `72284e8e9079c87817145df1110f74e8a2aa040b2fc384922e18dfcb46fc1fd7`，许可证 htm Apache-2.0 + Preact MIT 两份原文），不用 importmap；应用代码只经一个再导出垫片引入它，M1 不用动态 `import()`；随包分发至 `static/vendor/` 并由 `MANIFEST.json` 锁 URL、版本、许可证与 SHA-256，断网可用；`build_id` 或 `web_instance` 与页面加载时不同即锁写并提示刷新；UI 端到端测试用 Python 版 Playwright（仅开发与 CI） |
| 样式 | **Pico CSS** `@picocss/pico@2.1.1` `pico.min.css`（MIT，SHA-256 `fbc9a63fc9fc9f72d12fd7fc9806e11fa9f77ae4f9cad146b27003a1119ba3db`）+ 纯 CSS Custom Properties | vendor 字节不改；10 个 `--pico-icon-*` 的 `data:` 图标在 `html:root[data-theme]`（特异性高于 Pico）下全部改指同源 SVG；组件零硬编码色值，100% 消费语义 Token |

### 6.2 CSS Token 可换肤引擎（4 套内置浅色预设 + 双安全守卫）

`qmt-gateway-web`（Gateway）采用碳黑终端风（`#0D1117`）。`qp-web` 全部内置预设固定为**浅色高可读主线**，确保操作者 0.1 秒区分 Gateway 与平台；通过 `<html data-theme="<id>">` 零刷新切换，偏好存 `localStorage`（`qp.web.theme`，禁 Cookie）。M1 交付 4 套预设与顶栏切换器，自定义 JSON/CSS 导入导出推迟到 M2。

| 预设 ID | 皮肤名称 | 画布 / 卡片 / 边线 | 顶栏风格 |
|---|---|---|---|
| **`warm-minimal`**（默认） | 暖米极简工作台 | `#F5F4EF` / `#FFFFFF` / `#D6D3C9`（头 `#EEECE4`） | `#FFFFFF` 浅色顶栏 + 顶部 3px `#EAB308` 细线 + 黑黄徽标（`#111827`/`#FACC15`） |
| **`warm-charcoal`** | 暖米哑光炭墨顶栏 | `#F5F4EF` / `#FFFFFF` / `#D6D3C9` | 哑光炭墨顶栏 `#1F2937` / `#F9FAFB` + 3px `#EAB308` 细线 |
| **`porcelain-slate`** | 冷瓷靛蓝工作台 | `#EEF2F6` / `#FFFFFF` / `#CBD5E1` | 深海军靛蓝顶栏 `#14294B` / `#F8FAFC` |
| **`warm-oat-gold`** | 暖燕麦金工作台 | `#F6F2E9` / `#FFFFFF` / `#D9D0BE` | 柔和燕麦金棕顶栏 `#ECE3CE` / `#1F2937` + 3px `#B45309` 细线 |

**锁定基准与语义 Token（`static/styles/tokens.css`）**：
- **外观层（随预设切换，4 套预设定义完全相同的 16 个变量）**：`--bg`, `--panel`, `--panel-hd`, `--line`, `--line-strong`, `--fg`, `--fg2`, `--strip-bg`, `--topbar-bg`, `--topbar-fg`, `--nav-active-bg`, `--nav-active-fg`, `--brand-bg`, `--brand-fg`，以及第 15 项 `--topbar-line`（顶栏底边线）、第 16 项 `--nav-active-bar`（导航激活左色条）；
- **锁定交易与风控语义层（严禁被预设混淆，正文对比度 `>= 4.5:1`）**：
  - `--up: #dc2626`（A 股红涨/买，**作文字色只允许用在 `--panel` `#FFFFFF` 上**，画布与卡头上仅 4.08–4.39:1）、`--down: #047857`（绿跌/卖，原 `#059669` 白底仅 3.77:1；不得用于燕麦顶栏、`--danger-bg` 与燕麦卡头）；其他背景上的方向用 `--fg` 加 ▲/▼ 或“买/卖”字形表达；
  - `--ok: #15803d` / `--ok-bg: #dcfce7`；`--warn: #92400e` / `--warn-bg: #fef08a`（原 `#b45309` 在 `--warn-bg` 上仅 4.32:1）；`--danger: #b91c1c` / `--danger-bg: #fee2e2`；
  - `--unknown: #7c3aed` / `--unknown-bg: #ede9fe`（洋紫警徽 + 滞留秒表）；
  - `--hold-fg: #991b1b` / `--hold-bd: #b91c1c` / `--hold-bg` 红白斜纹底（`MANUAL_HOLD` 锁门标识）。
- **对比度门禁**：对 4 套预设的实际背景（含 hover、选中行、斜纹底较暗的一色）逐对计算 WCAG 对比度，未舍入值 ≥ 4.5 才通过；预设新增背景必须先加入验算表。
- **防混淆守卫**：不跟随 `prefers-color-scheme: dark`，禁止任何暗黑预设；`index.html` 静态写死默认 `data-theme`，JS 加载前的首帧也不会落入 Pico 的暗色分支；`SIGNAL` 故障用琥珀虚线胶囊（仅影响信号不冻账户），`REFERENCE` 故障用绯红实心胶囊（阻塞 qp-exec 定价）。

## 7. 对 qp-exec 的负担封顶与 Web/部署验收摘要

- **qp-exec 负担封顶**：`qp-ctl` 每连接限 50 req/s（单视图版本编码一次缓存，目标 ≤1 ms）；`runtime_info` 1 Hz 采样且 ≤128 KiB（数组有硬上限）；历史分页走独立只读连接线程（每页 50–200 条、有界超时）；`watch` 按键集合合并、慢即断开；子进程派生放线程执行器；交易期间禁止同盘新建环境直到 W0-07 给出预算。
- **核心验收**：G1（R1–R9 含正反例 + `static/vendor/MANIFEST.json` 哈希 + 零外链）、G2（真实 v1 SQLite 关库重开 + `FakeCtlServer` 缓存/重连代号/SSE/HTTP 防护/禁止路由 404/`>2⁵³` 整数 + 空缓存离线 6 阶段构建 + `qp_boot.py` 同名异版来源核对 + 1 条阻断性 Playwright E2E）、G3（双策略同账户同名 book 全流程）、G4（对等杀进程、外层 Job 嵌套矩阵、真实继承 stdio、分块 DPAPI、W0-07 预算性能对照）。
