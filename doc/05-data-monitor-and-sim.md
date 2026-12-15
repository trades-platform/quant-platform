# 05 数据中台、旁路监控与同构仿真设计（`qp_data` / `qp_monitor` / `qp_broker_sim`）

> 适用仓库：`quant-platform`  
> 依赖红线：**全仓库唯一允许 `import qmt_gateway` 的包是 `qp_broker_qmt`**。`qp_data`、`qp_monitor` 与 `qp_broker_sim` 均只依赖 `qp_contracts` 的端口协议（`MarketDataSource`/`DataFeed`、`MonitorEventPort`、`BrokerPort`），由 `qp_cli` 在进程启动时完成依赖注入。  
> 部署红线：`qmt-gateway` 与 `qmt-gateway-sdk` 共用 `qmt_gateway` 顶层包名，**严禁在同一 venv 共装**；使用 `split` ZMQ 行情或 `zmq+tcp` 时由 `qp_broker_qmt` 显式声明 `pyzmq>=26`（因 `package_sdk.py` 刻意禁用 `Provides-Extra`）。

---

## 1. 六边形端口装配总览（多数据源注入，对齐 `01` §1.2 与 `02` §§6.7–6.8）

```text
+-------------------+  MarketDataSource×N   +--------------------------------------------+
| qp_data           | --------------------> | qp_data.sources.tickflow (extra: tickflow) |
| (qp data run)     |  SIGNAL 角色 (S1-data)|   外部行情信号源：历史 K 线 / 高频实时行情   |
|  - SourceRouter   |                       +--------------------------------------------+
|  - BarAggregator  | --------------------> | qp_broker_qmt (全仓唯一直接 import SDK)    |
+---------+---------+  REFERENCE + SIGNAL   |  - QmtBrokerPort        (qpx-<group>)      |
          | DataFeed (M1 IPC / M2 ZMQ/Duck) |  - QmtMarketDataSource  (qmt_qpd, 权威源)  |
          v                                 |  - QmtMonitorEventPort  (qpm-<group>)      |
+-------------------+  MonitorEventPort     +---------------------+----------------------+
| qp_monitor        | --------------------------------------------+
| (qp monitor run)  |  + LedgerReadPort / ExecControlPort.freeze  v
+-------------------+  + DataFeed.on_status(仅告警，不触发freeze) +--------------------+
                                                                  | L0 qmt-gateway     |
+-------------------+  BrokerPort (同构替换)                       | (独立 venv / 进程)  |
| qp_broker_sim     | <---- qp_exec (回测 / 纸面模式)              +--------------------+
+-------------------+
```

| 进程 | 核心包 | 由 `qp_cli` 注入的适配器与凭据 | 交易权限 |
|---|---|---|---|
| `qp data run` | `qp-data`（`qp_data.{service,sources,store}`） | 多源 `MarketDataSource`：① 外部 `SIGNAL` 源（如 `qp_data.sources.tickflow`，对应 extra `qp-data[tickflow]`，凭据归 `S1-data`）；② `QmtMarketDataSource`（`source_id="qmt_qpd"` → `qpd-<execution_group>`，`can_trade=false, allow_download=true`，**唯一 `REFERENCE` 交易参考权威源 + `SIGNAL` 备源**） | ✘ |
| `qp monitor run` | `qp-monitor`（`qp_monitor`） | `QmtMonitorEventPort` → `qpm-<execution_group>`（`can_trade=false, observe_all=true`）+ L2 `LedgerReadPort` / `ExecControlPort`（`S3-freeze`）+ `DataFeed.on_status`（仅告警） | ✘ |
| `qp backtest` / 纸面进程 | `qp-exec` + `qp-broker-sim` | 无 Gateway 连接，注入 `SimBrokerPort` | ✘（纯仿真） |

- **解耦与凭据/沙箱红线（对齐 `01` §§1.2, 6）**：
  - 全仓库仍只有 `qp_broker_qmt` 允许直接 `import qmt_gateway`；
  - 外部数据源默认位于 `qp_data.sources.<name>`（超大 SDK 可拆 `qp-data-src-<name>` 经 entry point `quant_platform.data_sources` 注册，仅 `qp_data.service` 加载），严禁污染 `qp_contracts`、`qp_exec`、`qp_data.client` 与策略进程；
  - **`S1-data` 按子命令与源隔离解析**：`qp_cli` 仅在 `qp data run` 时按 `source_id` 懒解析所属凭据，仅把 `tickflow` 令牌注入 `qp_data.sources.tickflow`、仅把 `qpd` 口令注入 `QmtMarketDataSource`，**严禁写入配置回显、日志、异常栈或经任何 IPC 下发**；
  - **跨平台传输与策略沙箱（M1 首选 Windows，POSIX 保留对等实现）**：
    - **Windows（M1 首选，对齐 `01` §6.3 & `02` §§6.6, 7.2，禁标准 Proactor `start_serving_pipe` 默认建管）**：
      - **统一命名管道建管与双向认证连接绑定（对齐 `02` §6.6）**：`DataFeed`、L2 管理端点与 `qp-data` 管理端点统一采用类 `qmt-gateway/transport/npipe_win.py` 的 Win32 底层 `CreateNamedPipeW` 建管（`FILE_FLAG_OVERLAPPED` + 显式 SDDL SID DACL + `PIPE_REJECT_REMOTE_CLIENTS` + 首实例保护与严格实例上限，重名冲突直接拒启不接管他人管道）。**客户端权限严格禁止包含 `FILE_CREATE_PIPE_INSTANCE`**（如禁授隐含该位的 `FILE_GENERIC_WRITE`）；L2 与 `qp-data` 管理管道必须实行**双向身份核验与连接令牌绑定**：客户端发送任何应答前须先验证服务端进程的实际 OS 身份（预期 `NT SERVICE\qp-<svc>-<group>` SID）与 `server_mac`；服务端必须**先有界读取首帧（不信任、不执行其声明）**，再调用 **`ImpersonateNamedPipeClient` → `OpenThreadToken(TOKEN_QUERY)`** 绑定该连接的真实 OS 客户端令牌并立即 **`RevertToSelf()`**（失败即断开，`GetNamedPipeClientProcessId` 与进程创建时间仅作补强核对）；握手后隔离边界严格对齐 `02` §6.6——**客户端句柄不可继承**（`bInheritHandle=FALSE` + `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` 排除）+ **逐请求 `req_mac`**（绑定双方内存 `K_sess`、单调 `req_seq` 与服务端重算的 `params_sha256`，防句柄转交后伪造新写/读请求）+ **无效即立即断开整条连接**（**不承诺主动跨进程转交句柄后的已授权推送 `watch_events` 与在途响应机密性**，除非后续 M3 引入帧级加密），G4 分别对抗测试握手前与握手后句柄转交；
      - **L3 策略沙箱**：L3 策略子进程由 L2 唯一托管，经 **PSF 签名基础 `python.exe -I -S` + bootstrap**（显式禁用系统 `site`，对齐 `01` §6.3，避免 venv 重定向器造成 `GetNamedPipeClientProcessId` PID 核对错位）派生，优先采用**无网络能力 `AppContainer`**（不授予网络能力、无需为每策略维护额外本地账户口令）+ **Job Object**（`KILL_ON_JOB_CLOSE`，限制进程数与内存）+ 只读工作目录 ACL 与白名单环境变量/句柄；Session 0 服务到 AppContainer 的实际业务管道命名空间连通性须在目标 Windows Home 构建实机 G4 实证，失败则保持只读/离线仿真、绝不开放回环豁免；
      - **`DataFeed` 备选 `tcp-token`（管理端点严禁使用！）**：仅在受限环境无法使用命名管道时，允许 `DataFeed` 退回 `tcp://127.0.0.1:<随机端口>`——启动子进程时通过子进程 **`stdin`（标准输入）一次性交付令牌**（读完即关闭 `stdin`，不落盘、不经环境变量或命令行），连接首帧出示并作废令牌且**必须核对对端 PID/SID**，配合 Windows 防火墙出站白名单。**所有管理端点（L2 `LedgerReadPort` / `AdminReadPort` / `ExecControlPort` / `qp admin` 及 `qp-data` 管理端点）在 Windows 上严格禁止使用 `tcp-token` 备选**；
    - **POSIX（跨平台对等实现）**：在 Linux `PrivateNetwork=yes` + 独立策略 UID 命名空间下，策略子进程不能访问宿主网络命名空间的 loopback TCP；M1 本机 `DataFeed` IPC 统一使用经文件系统挂载暴露的受限权限 Unix Domain Socket（`/run/qp/<execution_group>/data.sock`，目录 `0750` 含组 traversal `x`，socket `0660`，不依赖网络命名空间），管理端点使用独立 UDS + `SO_PEERCRED` UID 白名单 + 角色令牌。
  - **顶层 OS 原生服务托管、日志与防级联重启（兼容 Windows 家庭版，对齐 `01` §6.3 与 `04` §6.3）**：
    - **Windows 原生 SCM（M1 首选）与 POSIX `systemd`（对等实现）**：Windows 侧统一采用 **Windows 原生 SCM + 平台内置 `ctypes` 服务宿主（`qp_cli.winsvc`，直连 `advapi32.dll`）+ PSF 签名基础 `python.exe -I -S` + bootstrap**（**明确禁止引入第三方服务包装器或外部守护二进制**，禁用系统 `site` 并规避 venv 重定向器 `1053/1063` 异常与 PID 核对错位）。仅托管平台侧顶层常驻服务：M1 为 `qp-l2`、`qp-data`、`qp-monitor` 三个，M2 可增独立 `qp-web`；L0 `qmt-gateway` 独立于平台由其自身管理；**L3 策略子进程仅由 L2 托管**，严禁交由 SCM/systemd 或 Web 并行拉起；
    - **家庭版虚拟服务账户与凭据封存**：各平台顶层服务以独立虚拟服务账户 `NT SERVICE\qp-<svc>-<group>` 在 Session 0 运行（不依赖 `gpedit`/`secpol`/`lusrmgr`），对应秘钥（`S1-exec`/`S1-data`/`S1-mon`/`S3-*` 与各端点独立 HMAC 校验密钥 `K`）采用**经典 DPAPI 用户作用域**于安装期经 `provision` 流程由服务自身身份加密落盘并加严 NTFS ACL，非本服务身份不可解密；
    - **进程内防锁轮转日志与受限 crash sink（权威条款见 `01` §6.3）**：服务 stdout 定向 NUL，**stderr 定向至 `01` §6.3 指定的受限独立持久化 crash sink 句柄（`crash.log`，bootstrap 最早期调用 `faulthandler.enable`，仅承载崩溃回溯、不承载业务日志）**；业务日志统一采用有界、脱敏、非 Actor 阻塞的进程内防锁轮转日志（如 `WinSafeRotatingFileHandler`：按日 + 50 MiB 轮转，遇文件共享锁冲突切分片不中断业务）+ Windows Event Log（`ReportEventW`）；
    - **防级联重启与 L2 停机硬门控**：顶层服务之间**不设强联动重启**（Windows 禁用 SCM `DependOnService`；POSIX 仅 `After=`/`Wants=` 禁 `Requires=`/`BindsTo=`），避免 `qp-data` 重启连带重启 `qp-l2` 引发全平台 `ABORTED{L2_RESTART}`。M1 首发 L2 采用 `DEMAND_START` 且默认关闭自动重启（可选重启序列以 `SC_ACTION_NONE` 终止并配合 `fFailureActionsOnNonCrashFailures=FALSE` + B5 专用退出码）；L2 停机准备走唯一指令 `shutdown_prepare`，完成 `04` §6.3 强停收敛进入 `DRAINED` 前**不设置 `SERVICE_ACCEPT_STOP`**，入队 `STOP` 携带不可变原票据快照经 Actor 串行二次复核并原子消费锁定 `STOPPING`。`deploy/windows/` 为调用 `qp up` / `qp down` / `qp status` / `qp logs` 的薄壳（`qp status`/`qp logs` 严格只读，仅 `qp down` 负责先经管理管道完成强停收敛再停 `qp-l2` 服务）。

---

## 2. `qp_data`：多数据源分流、最小实盘服务（M1）与历史库/实时总线（M2）

`qp_data` 按 `01-workspace-and-packaging.md` R6 拆为四个子域：`qp_data.client`（轻量订阅端，**严禁导入 `pyarrow`/`duckdb`/`qp_data.service`/`qp_data.sources`/`qp_data.store`**，供 `qp_cli.host` 策略进程与 `qp_exec` 使用）、`qp_data.service`（进程 `qp data run`，内含 `SourceRouter` 与唯一 Bar 聚合器；M1 走本机 Win32 命名管道 / POSIX UDS，M2 启用 extra `service`: `pyzmq`）、`qp_data.sources.<name>`（外部 `SIGNAL` 适配器，每源一个 extra）与 `qp_data.store`（M2 extra `store`: `pyarrow`、`duckdb`，负责历史 Parquet/DuckDB 列存）。

### 2.1 `SIGNAL` vs `REFERENCE` 不可逾越的双角色分流（TickFlow + `qmt_qpd`）

严格遵循以下统一红线：**外部数据源（如 `tickflow`）永远只承担 `SIGNAL` 角色（策略信号与历史库），永远禁止进入 L2 下单定价、风控或预占（包括 M2 亦不放开外部报价定价）！**

| 角色 / 数据类别 | 唯一可信来源（`SourceId`） | 权限绑定与防篡改红线 | 工程依据 |
|---|---|---|---|
| **`SIGNAL`：历史 K 线 / 分钟线 / Tick / 复权因子** | 优先 **`tickflow`**（`heavy_gate=False`），`qmt_qpd` 作兜底 | 仅服务策略信号与 `qp_data.store` 历史库 | 卸载 QMT `heavy_concurrency=2`、单次 ≤50 标的、分钟 ≤31 天 / `tick` ≤1 天瓶颈 |
| **`SIGNAL`：盘中实时行情 / 策略信号 Bar** | 优先 **`tickflow`**，`qmt_qpd` 作 M2 热备 | 外部源故障仅发 `GAP`/`STALE`，不阻塞 L2 执行、不触发账户冻结 | 绕开 QMT ~3s L1 快照与 SDK `gen.quotes` 最新值覆盖跳过中间 Tick 局限 |
| **`REFERENCE`：交易参考事实（`calendar`、`instrument`）与 L2 下单定价 `DataFeed.ref_quote()`** | **只能由启动配置显式白名单按 Broker/账户绑定 `reference_source[broker_id]`（M1 固定 `qmt_qpd`）** | **绝不由适配器自报 `DataCaps.roles` 升级！** 外部源申报 `REFERENCE` 或配置错配时启动即 fail-closed 拒启；参考源中断则阻塞 `REF_UNAVAILABLE`/`QUOTE_STALE` 绝不替补 | 价格笼子、申报单位、停牌拦截、T+1 与下单定价必须与真实报盘柜台 100% 一致 |

- **参考事实缺失映射与 `ref_quote` 传递（逐字对齐 `02` §§6.7–6.8）**：
  - `qmt-gateway` 的 `NbInstrumentDetail` 不含 `t0`/申报单位，且 `price_tick_e4`/`up_limit_e4`/`down_limit_e4`/`suspended` 均可缺失；`QmtMarketDataSource` 按严格字段表映射 `InstrumentMeta`：`tick_e4` 缺失直接标 `REF_UNAVAILABLE`（**不回退品种默认 tick**）；`up_limit_e4`/`down_limit_e4` 缺失或无效标 `REF_UNAVAILABLE`（M1 无“无价格笼子”例外）；`suspended` 缺失标 `REF_UNAVAILABLE`；`lot`/`min_qty` 按 `qp_contracts.rules` 归类（带 `rule_ver`，无法归类则 `REF_UNAVAILABLE`）；`t0` 查经柜台验证清单（默认 `False`）；
  - `QmtMarketDataSource.snapshot()` 将 Gateway `get_snapshot(fallback=False)` 外层 `{q?, age_ms?, stale}` 映射为 `Quote.stale = (outer.stale or q.stale)`、`Quote.age_ms = outer.age_ms`，保留原 `exch_ts_ms`/`recv_us`，并递增 **`ref_gen`**（缓存刷新或参考源重连时加一），供 L2 在提交 `DISPATCHING` 前再次复核参考源与 `ref_gen`/新鲜度。
- **复权口径**：历史库仅存不复权原始价格（`*_e4`）与独立除权因子表；每个数据集绑定唯一指定因子来源并记录 `source`，由 `qp_data` 统一动态复权。

### 2.2 源切换一致性、源代际（`src_gen`/`src_seq`）与「严禁同窗混拼 Bar」硬规则
1. **统一分期切换口径**：
   - **M1**：每个 `SIGNAL` 数据集静态绑定单一源，**不做自动切换**；数据源故障发出 `STALE` 并对断流区间发出 `GAP`；运维手动切换数据源时**必须同时发出 `SOURCE_CHANGED` 与覆盖切换间隙的 `GAP`**（并强制截断旧源当前未闭合窗口标 `complete=False`）；
   - **M2**：按优先级启用自动主备切换（故障切备源，恢复稳定满 `failback_stable_ms` 后仅在下一根 Bar 整点边界切回防乒乓），沿用完全相同的 `SOURCE_CHANGED` + `GAP` 组合。
2. **实时流源代际（`src_gen` / `src_seq`）与按数据源区分的丢帧检测边界（对齐 `02` §§6.7–6.8 & `sdk/client.py:1109-1118,1496-1507`）**：
   - **① 外部 `SIGNAL` 源（如 `tickflow`）**：若上游协议提供原始单调序号，适配器直接将其映射到 `Quote.(src_gen, src_seq)`，可**同时检测上游断包/乱序与下行 IPC 丢帧/迟到**；若上游无原生序号，则退回仅检下行 IPC 传输并依赖上游心跳与时间戳间隔检测上游断流；
   - **② QMT `qmt_qpd` L1 源**：由于 `qmt-gateway-sdk` 内部 `gen.quotes` 是 per-symbol **latest-value 合并缓冲**（在调用 `on_quote` 回调前即静默覆盖中间 Tick），`qp_data.service` 为其本地编制的 `(src_gen, src_seq)` **仅能检测 `qp_data.service → qp_data.client` 下行传输丢帧与旧 `src_gen` 迟到，不能证明上游未覆盖中间 Tick**；上游断流依赖 `Quote.stale`、心跳重连（`src_gen += 1`）与 `exch_ts_ms` 间隔超阈判定；
   - **③ 回调 `Bar` 层**：`Bar` 结构携带 `bar_start_us`、`bar_end_us`、`src_gen`、`source`、`derivation`、`complete`、`source_changed`，**不含 `src_seq`**；所有来源的回调 `Bar` 统一按 **`TradingCalendar` 校验相邻 `bar_start_us` 交易窗口连续性 + `src_gen` 单调性**检测缺口与迟到旧帧，发现缺失窗口或旧 `src_gen` 立即丢弃旧帧、标 `GAP` 并经 `DataFeed.bars()` 快照边界重同步；
   - 新 `src_gen` 首帧是重同步边界：切换时置 `source_changed=True`，重连/切源均重置累计 `volume`/`amount_e4` 差分基线。
3. **严禁同窗混料（四步原子协议）**：
   - 一个 Bar 窗口只能来自单一 `(source, src_gen)`，**绝对禁止在同一窗口内混拼 `tickflow` 与 `qmt_qpd`**！
   - 切源瞬间同步执行：① 按旧源截断未闭合窗口并重置累计量基线（严禁跨 `source_changed=True` 做累计量差分）；② 受打断 Bar 标 **`complete=False`**，新窗口首条 `Quote` 与首根 `Bar` 置 **`source_changed=True`**；③ 经 `DataFeed.on_status` 同发 `DataStatusEvent(SOURCE_CHANGED)` + `DataStatusEvent(GAP)`（仅通知策略与 `qp_monitor` 告警，**绝不触发 `ExecControlPort.freeze`**）；④ `DataFeed.bars(..., require_single_source=...)` 返回的 `BarBatch` 携带逐行 **`sources: list[SourceId]`、`derivations: list[Literal["NATIVE","AGGREGATED","STORE"]]`、`segments` 与 `gaps`**；`require_single_source=True` 遇跨源直接报错拒绝拼接；`history()` 在 `period="tick"` 时返回独立列式 **`TickBatch`**（含 `exch_ts_ms`/`last_e4`/`volume`/`amount_e4`/`bid1..`/`ask1..`、`sources`/`segments`/`gaps`）。
4. **`qp-data` 本机受限管理端点与 SCM 运行规范（M1 即提供，与数据流严格分离）**：
   - **虚拟服务身份、独立 `K` 命名空间与双向连接绑定（对齐 `02` §6.6）**：Windows（M1 首选，兼容家庭版）下 `qp-data` 作为原生 SCM 服务（`qp_cli.winsvc` + PSF 签名基础 `python.exe -I -S`）以独立虚拟服务账户 `NT SERVICE\qp-data-<group>` 运行于 Session 0，仅可解密经经典 DPAPI 用户作用域 `provision` 封存的 `S1-data` 凭据（`qpd` 口令与已启用外部源令牌）及 **`qp-data` 管理管道专属 HMAC 校验密钥 `secret://qp/data/admin_hmac_k`**（按主体 × 角色派生并绑定本端点，**强制 `K_data != K_exec`，严禁复制、共享或读取 L2 的 `K_exec` 或 `S3-admin` 令牌**，跨端点凭据拒绝纳入 G4 门禁），不配置指向 `qp-l2` 的 `DependOnService` 从而允许独立维护重启而不连带 L2。`qp data run` 暴露独立于 `DataFeed` 数据管道/`data.sock` 的本机受限控制面（端点 `data/<group>`）——**Windows 首选** Win32 `CreateNamedPipeW`（`\\.\pipe\qp-<execution_group>-data-admin`，首实例创建保护、显式 SDDL SID DACL 仅授权 `NT SERVICE\qp-data-<group>`、运维组 `qp-ops`、可选只读组 `qp-viewers` 及 M2 `NT SERVICE\qp-web-<group>`，**不含 `NT SERVICE\qp-monitor-<group>` 且客户端权限禁含 `FILE_CREATE_PIPE_INSTANCE`**、`PIPE_REJECT_REMOTE_CLIENTS`，**严禁 `tcp-token`**）；连接强制**双向认证与连接令牌绑定**：客户端发送应答前须核对服务端 OS 身份（`NT SERVICE\qp-data-<group>` SID）与 `server_mac`，服务端**先有界读取首帧（不信任、不执行其声明）**再调 `ImpersonateNamedPipeClient` → `OpenThreadToken(TOKEN_QUERY)` + 立即 `RevertToSelf()` 绑定真实连接 OS 令牌（PID/创建时间仅补强；隔离边界严格对齐 `02` §6.6：句柄不可继承 + `req_mac` 防转交后伪造新写/读请求 + 无效即断开，不承诺主动跨进程转交句柄后的推送/在途响应机密性，除非 M3 引入帧级加密，并纳入 G4 握手前后测试）；**POSIX（跨平台对等）**采用独立 UDS（`/run/qp/<execution_group>/data-admin.sock`，`0660`，`SO_PEERCRED` UID 白名单 + 独立 `K_data` 双向挑战）。数据面（`DataFeed` 管道 / `data.sock`）保持绝对只读、不接受任何控制命令；
   - **最小能力集与 `qp-monitor` 边界**：① **只读状态查询**（供本机 CLI、`qp-viewers` 与 M2 独立 `qp-web` 读取；**`qp-monitor` 不访问 `data/<group>` 管理管道，仅通过既有 `DataFeed.on_status` 及只读观测链获取数据源健康状态**）：返回各源连接/健康态、`DataCaps`、数据集角色绑定（`REFERENCE` vs `SIGNAL`）、当前 `src_gen` 与 `ref_gen`、参考报价 `age_ms`/`stale` 统计、最近 `DataStatusEvent`（`SOURCE_CHANGED`/`GAP`/`STALE`/`RECOVERED`）历史与 `complete=False` Bar 计数；② **受控手动切源**（仅本机 `admin` 角色 + 绑定 `K_data` 的 `qp-data` 专属管理令牌，不复用 L2 `S3-admin`）：仅允许对已配置的 `SIGNAL` 数据集切换数据源（**严禁变更或替换 `REFERENCE` 白名单源**），切换时原子执行上述四步协议，同发 `SOURCE_CHANGED` + 覆盖间隙的 `GAP` 并写审计；管理端点严禁回显或下发任何 `S1-data` 令牌或 `K_data`。

### 2.3 M1 与 M2 清晰分期（对齐 `00` §5.1 / `02` §§6.7–6.8）

| 能力 | M1（本机实盘最小集） | M2（完整历史库与实时总线） |
|---|---|---|
| 数据面传输 | **Windows（M1 首选）**：Win32 底层 `CreateNamedPipeW`（`FILE_FLAG_OVERLAPPED` + SDDL SID DACL + `PIPE_REJECT_REMOTE_CLIENTS` + `GetNamedPipeClientProcessId` 核对 SID/PID），或备选 `tcp-token`（`127.0.0.1` + `stdin` 一次性令牌 + PID/SID 核对）；**POSIX（对等实现）**：本机 UDS（`/run/qp/<group>/data.sock`，兼容 `PrivateNetwork=yes`） | ZMQ PUB/SUB（本机 `ipc://` / Win32 IPC，跨机 `tcp://` + CURVE 公钥白名单） |
| `qp-data` 控制面管理端点 | 本机受限管理端点（Windows `CreateNamedPipeW` / POSIX `data-admin.sock`，与数据面分离，禁 `tcp-token`）：支持只读查询 `src_gen`/`ref_gen`/源健康与本机 `S3-admin` 手动切源（同发 `SOURCE_CHANGED` + `GAP`） | 沿用同一管理协议向独立 `qp-web` 只读提供源健康与切源/缺口时间轴；自动主备切换事件同步可查 |
| 历史与参考数据 | `qmt_qpd` 担任 `REFERENCE` 提供日历/合约/`ref_quote()`；`SIGNAL` 数据集静态绑定单一源（`tickflow` 或 `qmt_qpd`）按需拉取并本地缓存 | 盘前/盘后离线批量同步入 `qp_data.store` 分区 Parquet + DuckDB（按 `source` 分区并记录 `derivations`，禁无标记混写） |
| 实时行情与 Bar | 静态单源实时流（带 `src_gen`/`src_seq`）+ `ref_quote()`（带 `age_ms`/`ref_gen`）；故障发 `STALE`+`GAP`，手动切源同发 `SOURCE_CHANGED`+`GAP` | 优先级自动主备热切换（`tickflow` 主 + `qmt_qpd` `split` ZMQ 备）+ 唯一分钟 Bar 聚合与 `complete=False` 标记 |

### 2.4 `qmt_qpd` 重查询约束与离线同步（盘前/盘后批跑，盘中禁重拉）
当 `qmt_qpd`（`DataCaps.heavy_gate=True`）被用于兜底历史拉取或离线下载时，必须严格遵守 `qmt-gateway/northbound/rpc.py:249-311,579-606` 与 `domain/nb_wire.py:562-575` 的全局 `heavy` SouthboundGate（默认 `heavy_concurrency=2`）：
- **超时特性**：Gate 等待超时由**各 Agent 方法超时**决定（`get_market_data` 默认 30s，SDK `slow` 默认 35s）；客户端超时放弃后**不会归还已被 Agent 占用的 permit**，盲目并发会引发 `E_BUSY{agent_busy}`。
- **严格按周期切块规则（`QmtMarketDataSource.history()` 内部强约束）**：单次最多 **50 标的**；`count=-1` 跨度上限 `tick` **≤ 1 天**、分钟线（`1m`–`60m`）**≤ 31 天**（建议 ≤ 20–30 天）、日线及以上 **≤ 3660 天**，并按响应字节预算控帧避开 `E_PAYLOAD_TOO_LARGE`。
- **历史下载能力归属与 M2 离线入库**：
  - `02` §6.7 的 `MarketDataSource` 已统一定义 `caps() -> DataCaps`、`history`/`subscribe_quotes`/`dividend_factors`、`download_history`/`download_status`（M2）以及 `REFERENCE` 专属 `calendar`/`instrument`/`snapshot`；
  - M1 仅使用 `calendar`/`instrument`/`snapshot`/`subscribe_quotes` 与按需 `history`；M2 启用离线入库：`tickflow` 主源按自身限频批量同步至 Parquet/DuckDB，`qmt_qpd` 兜底通道（`download_history`/`download_status`）仅在盘前（08:30）与盘后（15:30）以**串行队列（并发 = 1）**执行，**盘中交易时段强制禁用 `qmt_qpd` 离线重拉**；
  - 分区列存（`bars/{source}/{period}/year={YYYY}/*.parquet`、`ref/divid_factors.parquet`、`ref/trading_dates.parquet`、`ref/instruments/{trading_day}.parquet`）保存**原始不复权定点数 `*_e4` 价格 + 独立除权因子表**，由 DuckDB 只读视图按基准日动态复权，防前视偏差。

### 2.5 盘中实时 L1 订阅、Bar 合成与缺口标记（严格对齐 `02` §6.8 `Bar` 模型）
1. **独立行情通道**：外部 `SIGNAL` 源（`tickflow`）与 `qmt_qpd` `channel_mode="split"`（SDK 自动调 `get_quote_channel` 获取地址与 CURVE 公钥，心跳 `3 * hb_interval_ms` 自愈，按 `(exch_ts_ms, recv_us)` 过滤乱序，并用 `snapshot()` → `get_snapshot(fallback=False)` 仅读 Hub LVC 补首帧、不占 southbound gate，受 `max_quote_symbols` 默认 2000 / 单批 ≤500 限制）分别独立运行，互不阻塞交易通道。
2. **唯一聚合点与 `Bar` 字段口径**：
   - 在 Gateway T-71A/#10 原生 `BarAggregator` 上线前，`qp_data.service` 是全平台**唯一允许聚合分钟 Bar 的组件**（策略严禁自行合 Bar）；
   - 过滤 `stale=True` 与非交易时段脏包；集合竞价（09:25）归入开盘首根 Bar；对当日累计型 `volume`/`amount_e4` 按上一有效快照差分（首帧、重连首帧或 `Quote.source_changed=True` 首帧仅重置累计基线）；
   - **`Bar` 字段严格对齐 `02` §6.8**：`final: bool`、`complete: bool`（**凡窗口内发生断流、重连、跨边界 LVC 补帧或切源，一律标 `complete=False`**）、**`source: SourceId`**（如 `"tickflow"` / `"qmt_qpd"`）、**`derivation: Literal["NATIVE", "AGGREGATED", "STORE"]`**、`source_changed: bool`；
   - 若降级使用 `qmt_qpd`（`derivation="AGGREGATED"`），明确注明 SDK `gen.quotes` 为最新值覆盖缓冲，高低点与原生 Bar 存在轻微差异；待 Gateway T-71A 落地后，`qmt_qpd` 原生 Bar 切换为 `derivation="NATIVE"`，下游 `DataFeed` 零修改。
3. **`DataFeed` 同构视图**：实盘 `qp_data.client` 拼接「历史缓存/DuckDB（`derivation="STORE"`）+ 当日已完成 Bar + 当前未闭合 Bar（`final=False`）」，对外保留完整 `source`/`segments`/`gaps` 谱系；回测无缝替换为 `HistoricalFeed`。

---

## 3. `qp_monitor`：旁路独立对账、告警与冻结联动

### 3.1 `MonitorEventPort` 权威端口对齐（严格采用 `02` §6.6）
`qp_monitor` 只依赖 `qp_contracts.ports.monitor.MonitorEventPort`（由 `qp_cli` 注入 `qp_broker_qmt.QmtMonitorEventPort`，持只读凭据 `qpm-<execution_group>`，`can_trade=false, observe_all=true` 与独立 `seq_store_path`；类型层面无 `place`/`cancel`）：
```python
class MonitorEventPort(Protocol):
    domain: ExecDomain
    def visibility(self) -> Visibility: ...    # {observe_all, external_orders: PARTIAL, unlinked_fills: HIDDEN_IN_STREAM}
    async def subscribe(self, sink: MonitorSink, accounts: Sequence[AccountId],
                        start: Literal["STORED", "EARLIEST"]) -> None: ...   # 接收全部 owner 的 BrokerFact
    async def scan_orders(self, *, account_id: AccountId, trading_day: TradingDay, page: PageReq) -> OrderPage: ...
    async def scan_trades(self, *, account_id: AccountId, trading_day: TradingDay, page: PageReq) -> TradePage: ...
    async def account_view(self, *, account_id: AccountId, max_age_ms: int) -> AccountView: ...
    async def close(self) -> None: ...
```
- **绝不依赖 SDK 私有字段**：SDK 内部心跳数据不属于 `MonitorEventPort`（对齐 `02` §6.6）；`qp_monitor` 仅通过 `subscribe(sink, ...)` 接收 `BrokerFact`（`OrderFact`/`TradeFact`/`CancelResultFact`/`ReplayDoneFact`/`ResyncFact`/`SessionFact`/`ReadinessFact`）独立维护流段与事件审计。
- **独立虚拟服务身份与 L2 管理端点双向双因子 ACL（对齐 `02` §6.6；M1 首选 Windows 家庭版原生 SCM，POSIX 保留对等实现）**：
  - **Windows（M1 首选）**：`qp-monitor` 作为原生 SCM 服务（`qp_cli.winsvc` + PSF 签名基础 `python.exe -I -S`）以独立虚拟服务账户 `NT SERVICE\qp-monitor-<group>` 运行于 Session 0，仅可解密经经典 DPAPI 用户作用域 `provision` 封存的 `S1-mon` 与 `S3-freeze`（无 `S1-exec`/`S3-admin`/`S3-read` 及 `qp-data` 管理凭据访问权，亦无任何 SCM 服务启停权，异常只告警与冻结、绝不触发 L2 重启）。L2 管理端点采用类 `qmt-gateway/transport/npipe_win.py` 的 Win32 底层 `CreateNamedPipeW`（`FILE_FLAG_OVERLAPPED` + 首实例保护 + 显式 SDDL SID DACL 仅授权 `NT SERVICE\qp-l2-<group>`、`NT SERVICE\qp-monitor-<group>`、运维组 `qp-ops` 及 M2 独立 `NT SERVICE\qp-web-<group>` 且**客户端权限禁含 `FILE_CREATE_PIPE_INSTANCE`** + `PIPE_REJECT_REMOTE_CLIENTS` + 严格实例上限，禁止标准 Proactor `start_serving_pipe` 默认建管）。连接强制**双向核验与连接令牌绑定**：客户端发送应答前须核对服务端 OS 身份（`NT SERVICE\qp-l2-<group>` SID）与 `server_mac`；服务端**先有界读取首帧（不信任、不执行其声明）**再调 `ImpersonateNamedPipeClient` → `OpenThreadToken(TOKEN_QUERY)` + 立即 `RevertToSelf()` 绑定真实连接 OS 令牌（失败即断开，PID 与创建时间仅作补强；隔离边界严格对齐 `02` §6.6：句柄不可继承 + `req_mac` 防转交后伪造新写/读请求 + 无效即断开，不承诺主动跨进程转交句柄后的推送/在途响应机密性，除非 M3 引入帧级加密，并纳入 G4 握手前后测试），并按 SID 允许角色集核对对应角色令牌（**OS 身份 SID 与角色令牌两项均须匹配**）；**管理端点严禁使用 `tcp-token` 回环备选**；
  - **POSIX（跨平台对等实现）**：`unix:///run/qp/<execution_group>/admin.sock`，属主 `qp-exec`，属组 `qp-ops`，权限 **`0660`**；父目录 `0750` 属组 `qp-ops`（`qp-mon` 服务用户与运维人员加入 `qp-ops` 组）；L2 读取 `SO_PEERCRED` 取得对端 UID 按白名单校验允许角色集，并同步校验对应角色令牌，非白名单 UID 或令牌不符直接断开；
  - **权威只读端口 `AdminReadPort` 与按角色裁剪权限**：统一采用 `AdminReadPort`（涵盖 7 组只读接口：`runtime_info`、`strategy_sessions`、`barriers`、`baselines`、`ledger_detail`、`risk_and_queues`、`watch_events`）与 `LedgerReadPort`：
    - **`monitor`**（`S3-freeze`，唯一供 `qp-monitor` 使用，**严禁混用 `viewer` 角色**）：允许 `LedgerReadPort`、按角色裁剪的白名单只读指标子集（用于 Prometheus 导出）及 `ExecControlPort.freeze`，无权 `unfreeze`/交易/启停服务；
    - **`viewer`**（`S3-read`）：仅暴露 `AdminReadPort` / `LedgerReadPort` 脱敏只读快照与观测推送，无任何写或冻结权限；
    - **`operator`**（`S3-web`，M2 独立 `qp-web`）：`AdminReadPort` / `LedgerReadPort` + 关门类操作、切代至已部署代次与提交限时开门请求（`admin_requests`）；
    - **`admin`**（`S3-admin`，主机 CLI）：全量 `AdminReadPort`（含 `admin_ops` 审计）与全部写/批准操作。严禁向 `qp-web` 授予 `S3-freeze` 或 `S3-admin`；M3 跨机改为 mTLS + 令牌挑战应答。

### 3.2 外部手工单可见性真相与「发现异常 → 通知 L2 立即冻结」闭环契约
源码校准（`northbound/hub.py:764-781`、`service.py:305-367`、`core/oms.py:1782-1828,1919-1957`）：Gateway 外部手工委托存于 `broker_orders_external`，未关联外部成交不发普通北向 `trade` 事件，北向 `query_trades` 强制 `linked_only=True`；`visibility()` 显式标明 `external_orders="PARTIAL", unlinked_fills="HIDDEN_IN_STREAM"`，**`qpx` 绝不代撤外部单**。

1. **三层异常检测（精确扣除柜台已覆盖冻结，杜绝重复计数误报）**：
   - **越权北向身份即时捕获**：`subscribe` 收到 `owner != qpx-<execution_group>` 的事件立即触发 P0 越权异常；
   - **持仓 / 可卖侵占 / 资金 / 两融 / 疑似强平双源比对**：周期调用 `MonitorEventPort.account_view(account_id=...)` + `scan_orders`/`scan_trades` 与 `LedgerReadPort.book_ledger(account_id=...)` 逐项比对（遵循 `Observed.freshness` 新鲜度校验）：
     - **可卖侵占去重公式**：`phys.available_qty` 已经扣除柜台冻结（含本身份已报卖单），因此**只能与本身份尚未被柜台冻结覆盖的卖出预占比较**（`PREPARED`/`DISPATCHING`/`UNKNOWN` 等 `reservations.covered_by_broker_obs=0` 卖量 $r^{\text{uncovered}}$）；仅当 `phys.available_qty < sum(r^{\text{uncovered}})` 或 `phys.total_qty < sum(book.total_qty) + unalloc.total_qty` 时才判定 `SELLABLE_ENCROACHED`，绝不重复计数已报卖单与预占；
     - 同步检测 `EXTERNAL_DIFF`、`FORCED_LIQUIDATION` 与 `UNEXPLAINED_DEBT`；
   - **M1 独占准入红线**：未取得券商/运维账户独占证明或可信全量委托覆盖的账户强制只读（`00` §9）。
2. **强制冻结联动与粒度/解冻一致性（对齐 `04` `resync_barriers`）**：
   - `qp_monitor` 经 L2 管理端点（Windows 管理命名管道 / POSIX `admin.sock`）以 `monitor` 角色 + `S3-freeze` 令牌调用 `ExecControlPort.freeze(scope, reason, evidence)` → `qp l2 run` 在**同一事务**内写入匹配精确粒度（`scope_level='ACCOUNT', symbol=NULL` 或 `scope_level='SYMBOL', symbol=scope.symbol`）的 `resync_barriers(reason='monitor_freeze', state='MANUAL_HOLD')`（具体 `FreezeReason` 写入 `evidence_json`，与 `04` §5.1 统一）与 `external_anomaly_audit`，立刻阻断对应账户或标的的一切新单（**重启后依然生效**），随后返回 `FreezeAck`；
   - 同步推送 P0 告警（Webhook/IM/Alertmanager），连不通 L2 管理端点（或未收到持久化的 `FreezeAck`）则升级最高级告警指引值守在 Gateway 运维面执行 `pause`；
   - **人工可信柜台复核解冻步骤（精确 `--barrier-id`、按范围拆分为两条，绝不自动解冻，对齐 `04` §5.2）**：运维须先在券商可信终端（或对账单）逐项核实委托/成交、持仓与负债，登记 `UNALLOCATED`、更新 `ledger_opening_baselines` 与 `external_anomaly_audit.resolved=1`，随后按精确 `barrier_id`（同范围存在多屏障时严禁隐式任选）由主机 `S3-admin` 导入本机受控证据（`--evidence <file>`）执行：
     - **账户级屏障关闭（`scope_level='ACCOUNT'`，对应 `BARRIER_CLOSE`）**：执行 `qp admin barrier close --barrier-id <id> --evidence <file>`，在同事务经 5 项原子重验后写入 `manual_baselines(barrier_id=:id, scope_level='ACCOUNT', symbol=NULL, covered_seq=max(原 verified_seq, p_e))`、置屏障 `VERIFIED`（`state_ver += 1`），并**同事务固化 `stream_watermarks.(verified_seq=covered_seq, verified_by='BASELINE', baseline_id)`**；
     - **单标的屏障解冻（`scope_level='SYMBOL'`，对应 `UNFREEZE`）**：执行 `qp admin unfreeze --barrier-id <id> --evidence <file>`，在同事务经 5 项原子重验后仅写入 **`manual_baselines(barrier_id=:id, scope_level='SYMBOL', symbol=:sym, covered_seq=NULL)`** 并关闭该标的屏障（`state_ver += 1`）；**单标的解冻对账户级 `stream_watermarks.(verified_seq, verified_by, baseline_id)` 均无任何更新，绝不抬高账户水位，也不解除账户级屏障**。

### 3.3 实时观测指标
- 链路与性能：`qpx`/`qpd`/`qpm` 三通道 `SessionFact`/`ReadinessFact`、L2 `loop_lag_ms`、`event_inbox` 积压、管理面 `admin_read_lag_ms` 与 `admin_conn_count`；
- 执行与安全：`AccountActorState`（`FROZEN` 时长）、`UNKNOWN` 滞留告警（注：`UNKNOWN` 发生瞬间已立即冻结新单，30s P1 / 60s P0 仅是运维升级阈值）、未闭合 `resync_barriers` 时长、P0–P3 撤单令牌水位与 `E_RISK_CANCEL_RATE` 计数；
- 账本、数据与风险：按 `(strategy_id, book_id)` 与物理账户双维度实时敞口、PnL、`fee_est_e4` vs `commission_obs_e4`（含 `commission_obs_missing_cnt`）、CREDIT 维持担保比例安全垫，以及 `qp-data` 各源 `src_gen`/`ref_gen`、`SOURCE_CHANGED`/`GAP`/`STALE` 与 `complete=False` Bar 计数。

### 3.4 可视化与监控分期边界（M1 轻量可观测 vs M2 独立 `qp-web` 控制台）
- **M1（只读指标 + 本机 CLI，无浏览器写控制与通用进程管理）**：
  - 观测以 `qp-monitor`（以 `monitor` 角色 + `S3-freeze` 读取 `LedgerReadPort` 与白名单只读指标子集，不混用 `viewer`）/`qp-exec` 暴露本机只读指标（配合 Prometheus + Alertmanager + Grafana 只读看板，导出字段按白名单裁剪、严禁含秘钥或敏感原文）和本机 `qp admin`/`qp strat` CLI 为主；
  - `qp-monitor` 保持只读对账、告警与仅 `freeze` 关门职责，不内嵌可交互 Web 面板；**M1 不交付浏览器写控制，不提供经由 Web 操作 Windows SCM/systemd 启停服务的通用进程管理**。
- **M2（独立 `qp-web` 控制台，严格隔离）**：
  - 以独立可选包与独立进程 `qp web run` 运行于**独立 OS 服务账户**（`NT SERVICE\qp-web-<group>` / POSIX `qp-web`）与独立 `venv-web`（不安装 `qmt-gateway-sdk`），不与 L2、`qp-monitor` 或 `qp-data` 共进程，不持有 `S1-*` 交易/数据/监控口令、`S3-freeze` 或 `S3-admin`，严禁 `import qmt_gateway` 或引入可交易端口；与 L0 `qmt-gateway` Web Workbench 严格边界隔离（不共享令牌、不反向代理、仅提供外链）；
  - **只读快照路径与防反压**：**严禁直接打开 L2 SQLite WAL（`exec.db`）或 `seq_store`**，也不阻塞 Actor 热路径；统一经 L2 管理端点以 `viewer`（`S3-read`）/`operator`（`S3-web`）角色访问权威只读端口 `AdminReadPort`（7 组只读接口：`runtime_info`、`strategy_sessions`、`barriers`、`baselines`、`ledger_detail`、`risk_and_queues`、`watch_events`）与 `LedgerReadPort`（按角色裁剪），并经 `qp-data`/`qp-monitor` 只读状态端点汇聚展示；**慢消费者只断开观测流，严禁反压 L2 或影响 P0/P1 撤单与恢复**；
  - **受控关门/切代与两步开门彻底划分**：控制台可发起关门类操作（`pause`/`freeze`/`withdraw`）及针对 CLI 已登记代次的 `strat switch`（须携带预期 `(boot_seq, active_generation, book_ver)` 由 Actor 串行 CAS 比对、串行终态收敛门控、超时停 `SWITCHING` 绝不强切，先鉴权并以联合幂等键写入 `04` §2.5 `admin_ops`）；**所有开门类操作绝不由浏览器单步完成，必须写入限时单次 `admin_requests(PENDING_APPROVAL)` 并由主机运维持 `S3-admin` 经 CLI 两步批准且 Actor 同事务 CAS 核验 `boot_seq`、`pause_id/pause_ver` 或 `barrier_state_ver` 未变**——其中 `RESUME` 仅解除绑定精确 `(pause_id, pause_ver)` 的暂停、记录审批复核依据且不写基线/不抬水位；`BARRIER_CLOSE`（仅账户级）与 `UNFREEZE`（仅单标的）强制绑定精确 `(barrier_id, barrier_state_ver)` 与本机受控导入的可信柜台证据（`--evidence <file>`，不经浏览器上传或 URL 抓取），经 5 项原子重验后落盘归属同一屏障的 `manual_baselines`（单标的级不抬账户水位）。

---

## 4. `qp_broker_sim`：全链路同构仿真、故障注入与规范化比对

`qp_broker_sim` 实现 `qp_contracts.ports.broker.BrokerPort`（零 `qmt_gateway`/`zmq` 依赖），返回与实盘完全一致的 `PlaceOutcome`（`Placed`/`NotSent`/`Unknown`）、`CancelOutcome`（`CancelAck`/`NotSent`/`Unknown`）与 `BrokerFact` 事件流。

### 4.1 实盘 / 纸面 / 回测代码共享矩阵（与 `00` §5.1 / `01` §5 分期一致）

| 层级 | 离线回测（M1） | 实时纸面（M2；影子 `SHADOW` 亦归 M2） | 实盘（M1） | 共享同一份代码 |
|---|---|---|---|:-:|
| L3 策略 wheel（`qp_strategies`） | 相同 wheel + `params_hash` | 同 | 同 | **是** |
| `qp_contracts`（模型/`rules`/`FeeSchedule`/`qp-link/1` sans-IO） | 同 | 同 | 同 | **是** |
| L2 `qp_exec`（Router/Actor/目标→`OrderBiz`/双层预占/**`ExecAlgo` 切片**/P0–P3 撤单/WAL/Ledger） | 同 | 同 | 同 | **是** |
| `Clock` | `SimClock`（虚拟时间） | `SystemClock` | `SystemClock` | 替换 |
| `DataFeed` | `HistoricalFeed` | `LiveFeed`（M2 ZMQ） | `LiveFeed`（M1 Win32 npipe / POSIX UDS；M2 ZMQ） | 替换 |
| `BrokerPort` | `SimBrokerPort` | `SimBrokerPort`（实时撮合） | `QmtBrokerPort` | 替换 |

- **M1 vs M2 仿真验证边界对齐**：M1 同构验证仅要求**离线同仿真双跑的规范化意图日志逐条等价**（`StrategyTarget → TargetAck → OrderIntent/OrderRequest` 序列与期末账本快照）；**实时纸面运行、`SHADOW` 角色与完整逐输入实盘回放（`qp replay`）统一归属 M2**（避免 M1 阶段因实时流到达抖动产生虚假差异）。

### 4.2 确定性仿真时钟、撮合规则与 `ExecAlgo` 交互
所有配置写入归档元数据 `(strategy_id, code_ver, params_hash, data_snapshot_id, source, derivation, sim_cfg_hash, seed)`，回测与仿真报告**强制标注每批行情/K 线的 `Bar.source`（`SourceId`，如 `"tickflow"` / `"qmt_qpd"`）与 `Bar.derivation`（`NATIVE` / `AGGREGATED` / `STORE`）**，明确区分不同数据源在高低点、成交量统计及延迟上的误差。遵循四条硬确定性规则：
1. **同时间戳事件顺序**：同一 `ts_us` 内严格按 `(1) 行情/Bar 闭合 → (2) 已挂委托撮合与成交回报（TradeFact/OrderFact）→ (3) 定时器与 ExecAlgo 唤醒 → (4) L3 策略回调与新 StrategyTarget 提交 → (5) L2 新发单与撤单入队` 确定性执行；同层内按 `(account_id, strategy_id, book_id, symbol, cid)` 字典序打破平局。
2. **下单前 Bar 不可食（杜绝前视成交）**：在时刻 $t$ 提交的委托，**仅可与 `bar_start_us >= t + order_latency_us`（或 `quote.recv_us >= t + order_latency_us`）的新行情/新 Bar 撮合**，绝不可吃到触发该决策的当期或历史已完成 Bar。
3. **同 Bar 多策略共享成交量池**：同一物理账户或多策略竞争同一根 Bar 的流动性时，所有可成交委托按到达时刻优先（同时刻按价格优先，再按 `cid` 字典序）**共享该 Bar 的 `max_participation_bp * bar.volume` 成交量上限**，禁止各策略独立吃满全 Bar 成交量。
4. **缺口 Bar 与市场硬约束**：
   - 遇到 `Bar.complete == False`、停牌或缺失 Bar 时，撮合器在该窗口停止撮合（并在报告中显式统计受影响订单）；
   - 严格落实涨停买不进、跌停卖不出、T+1/T+0（`InstrumentMeta.t0`）、与 L2 预占一致的向上取整 `FeeSchedule`、回报延迟与 **1.9s 撤单传播延迟 / `CancelState.DEFERRED`**（精确复现 `LimitWithChase` 追价撤单在途被成交竞态）；
   - 明确声明仿真局限：L1 合成 Bar 与原生 Bar 存在高低点差异、不建模盘口排队位、两融券源与柜台清算为近似模型，**纸面撮合绝不能替代现场小额实盘柜台验证**。

### 4.3 确定性故障注入与必测仿真断言矩阵（G3 门禁）
`SimBrokerPort` 内建脚本化 `FaultPlan`，离线确定性覆盖全部恢复与执行边界：
1. **`Unknown` 双分支**：`place()`/`cancel()` 返回 `Unknown{source, phase, code}`（分别覆盖“服务端已落单但 ACK 丢”与“实际未落单”），验证立即 `FROZEN`、预占与方向锁不释放、不换新 `cid` 重下；
2. **`ResyncFact` 与断连风暴**：注入 `SERVER_RESYNC`（含跳 `head+1` 与留存裁剪）、`VISIBILITY_CHANGED` 与 `SessionFact` 离线，验证立即冻结、静默窗口重复分页与无法证明新鲜度时保持 `MANUAL_HOLD`；
3. **先状态终态后成交明细 & 状态回退/复活**：令 `OrderFact(FILLED)` 先于 `TradeFact` 到达，验证卖侧取负去重与 `pending_fill_signed_qty` 不提前释占；注入 `CANCEL_PENDING → PARTIALLY_FILLED` 回退与高版本复活，验证按 `version` 覆盖（非 `rank`）；
4. **双 book 同标的异算法 & `TwapFixed` 单位断言**：同一物理账户下 `alpha1/main`（`TwapFixed`）与 `beta/main`（`LimitWithChase`）并发交易同标的，断言按完整 `merge_key` 独立切片互不强合，验证 `TwapFixed` 保留旧片时槽位检查（≥1 笔）与股数扣减完全独立（100 股 + 1 空槽仍发 100 股而非 1 股），且 `UNKNOWN` 与在途撤单计入各自 `(strategy_id, book_id)` 限额；
5. **同标的反向竞态与跨账户互锁**：并发提交两 book 或两账户同标的反向目标，断言 `symbol_direction_locks` 阻塞新单直至原反向单及 `UNKNOWN` 确认终态核验；
6. **低速撤单防死锁与 P0/P1 有界服务**：设 `cancels_per_s = 0.5`（`burst = 1`），断言 P3 追单不永久死锁；同时注入大批量 P0 + P1 撤单，断言 3:1 WDRR 保证 P1（含 TTL/断线清理）享 ≥25% 有界服务不被 P0 饿死，且 `E_RISK_CANCEL_RATE` 沿用稳定 `cancel_key` 退避重发不重复扣 book 配额；
7. **下单前 Bar 不可食与崩溃重启恢复断言**：验证时刻 $t$ 提交的委托绝不成交于 `bar_start_us < t + order_latency_us` 的 Bar；在 `PREPARED`/`DISPATCHING`/事件提交未刷游标等点注入崩溃重启，断言旧目标转 `ABORTED{L2_RESTART}`、旧 `parent_orders` 置 `ABORTED`、旧挂单逐单清完并核验终态、新 `FULL` 重算不产生重复切片；
8. **多源切源防混拼与 `REFERENCE` 独占断言**：在分钟 Bar 窗口中途注入主源（`tickflow`）切至备源（`qmt_qpd`），断言同发 `DataStatusEvent(SOURCE_CHANGED)` 与 `GAP`（且**绝不触发 `ExecControlPort.freeze`**）、按旧源截断未闭合窗口与重置累计量基线、受影响 Bar 标为 `complete=False` 且首帧 `source_changed=True`、`src_gen` 递增过滤迟到旧帧、`DataFeed.bars(..., require_single_source=True)` 跨源拒绝拼接，且 `REFERENCE` 源中断时 L2 对应腿阻塞 `REF_UNAVAILABLE`/`QUOTE_STALE` 绝不改用外部源定价。

### 4.4 M1 规范化意图日志比对 vs M2 实时纸面与逐输入回放
- **M1（当前交付）**：聚焦**离线同仿真规范化意图/决策日志比对**——在确定性仿真（固定数据快照、策略 wheel、`params_hash`、配置与随机种子）中，断言两次运行的规范化决策序列（`StrategyTarget → TargetAck → OrderIntent/OrderRequest` 参数序列）以及期末 `book_ledger_cash` / `book_ledger_positions` / `book_ledger_credit_contracts` / `UNALLOCATED` 规范化快照严格相等（不以 SQLite 二进制文件逐字节相等为业务标准）。
- **M2（实时纸面与完整逐输入实盘回放 `qp replay`）**：上线实时纸面（`SimBrokerPort` + `LiveFeed`），并在 `04` Schema 补齐实盘市场快照流、`Clock` 唤醒序列、配置快照与 `ExecAlgo` 动作输入日志后，上线 `qp replay --journal <db> --day <YYYYMMDD>` 驱动回放模式 `qp_broker_sim` 逐条重放真实 `BrokerFact`，断言离线重算产出的 `OrderIntent` 与期末子账本同实盘逐条等价。
