# 01 · Workspace、打包、门禁与秘钥隔离

> 本文是**包名、依赖、门禁与秘钥**的唯一口径。领域类型和端口定义见 02；执行、持久化、数据/监控/仿真见 03–05。

## 1. uv workspace 与 8 个包

### 1.1 目录

```text
quant-platform/
  pyproject.toml          # [tool.uv.workspace]、import-linter、ruff、mypy 的全局配置
  uv.lock                 # 单一锁文件；按包安装：uv sync --package qp-exec
  packages/
    qp-contracts/   src/qp_contracts/
    qp-exec/        src/qp_exec/
    qp-broker-qmt/  src/qp_broker_qmt/
    qp-broker-sim/  src/qp_broker_sim/
    qp-data/        src/qp_data/           # 外部数据源适配器在 qp_data/sources/<name>/（如 tickflow），每个数据源一个 extra
    qp-monitor/     src/qp_monitor/
    qp-strategies/  src/qp_strategies/     # 每个策略一个子包；entry point 组 quant_platform.strategies
    qp-cli/         src/qp_cli/            # console script: qp
  schemas/          # qp_link.schema.json（由 msgspec 生成，权威）
  golden/           # 契约黄金向量（money、BizGroup 解析、qp-link 帧）
  deploy/           # systemd / Windows 服务模板、配置样例（只含 secret:// 引用）
  tests/            # unit/ property/ contract/ sim/ integration/
  .vendor/          # 本地联调用的 SDK wheel（已 gitignore，禁止提交）
```

分发名 = 目录名（`qp-xxx`），导入名 = `qp_xxx`。下文“包”一律指分发名，“模块”指导入名。

### 1.2 包职责与依赖

| 包（导入名） | 职责 | 运行时依赖 | 禁止 |
|---|---|---|---|
| `qp-contracts`（`qp_contracts`） | 领域模型、定点数、规则表、全部 Port、ExecAlgo 插件接口（`qp_contracts.algo`）、qp-link 帧与 sans-IO 状态机 | `msgspec` + 标准库 | 任何其他第三方库；`qmt_gateway`；进程级副作用 |
| `qp-exec`（`qp_exec`） | L2：link 服务端、Router、Account Actor、预占、ExecAlgo、撤单队列、分账、Journal | `qp-contracts`（标准库 `sqlite3`） | numpy/pandas/polars/pyarrow/duckdb/torch、`zmq`、`qmt_gateway`、其他 `qp_*` |
| `qp-broker-qmt`（`qp_broker_qmt`） | 用 SDK 实现 `BrokerPort`（qpx）、`MarketDataSource`（qpd）、`MonitorEventPort`（qpm） | `qp-contracts`、`qmt-gateway-sdk==<锁定版本>`；extra `split`：`pyzmq>=26` | 其他 `qp_*` |
| `qp-broker-sim`（`qp_broker_sim`） | `BrokerPort` 的仿真实现：撮合、时延、故障注入 | `qp-contracts` | `qmt_gateway`、`zmq`、其他 `qp_*` |
| `qp-data`（`qp_data`） | `DataFeed` 实现：`client`（轻量，策略进程用）；`service`（SourceRouter 多数据源分流，日历/合约/参考报价/行情/bar 的整理与分发）；`sources.<name>`（外部数据源适配器，如 `sources.tickflow`，只实现 SIGNAL 角色的 `MarketDataSource`）；`store`（M2：Parquet/DuckDB） | `qp-contracts`；extra `service`：`pyzmq`；extra `store`：`pyarrow`、`duckdb`；**每个外部源一个 extra**，例如 `tickflow`：该数据源的官方 SDK 或 HTTP/WebSocket 客户端 | `qmt_gateway`（交易参考源 `qmt_qpd` 由 `qp_broker_qmt` 实现后注入）；`qp_data.client` 不得导入 pyarrow/duckdb，也不得导入 `qp_data.sources`（规则 6） |
| `qp-monitor`（`qp_monitor`） | 只读对账、告警、看门狗。消费 `MonitorEventPort`（qpm）与 L2 提供的 `LedgerReadPort`；发现外部差额、强平或可卖侵占时，调用只含冻结权限的 `ExecControlPort.freeze` 让 L2 立即关门 | `qp-contracts`（可选 `prometheus-client`） | `qmt_gateway`、`BrokerPort` 及任何可交易端口；解冻权限 |
| `qp-strategies`（`qp_strategies`） | 策略实现：只能使用 `qp_contracts.strategy_api` | `qp-contracts`（单个策略可按 extra 声明 numpy/polars） | 见 §3 的 ruff 禁用清单与 §2 规则 5 |
| `qp-cli`（`qp_cli`） | 唯一的组装根：`qp l2 run`、`qp data run`、`qp monitor run`、`qp strat host/deploy/switch`、`qp admin pause/resume/freeze/unfreeze`、`qp backtest`；`qp replay`（完整逐输入回放，M2） | 以上全部（按子命令惰性导入） | `qp_cli.host`（策略宿主）只能导入 `qp_contracts` 与 `qp_data.client` |

**SDK 只有一个入口**：全仓库**只有 `qp_broker_qmt` 允许 `import qmt_gateway`**。qp-data 和 qp-monitor 需要访问 Gateway 时，由 `qp_cli` 组装 `qp_broker_qmt` 提供的 `MarketDataSource`（即 `qmt_qpd`）/ `MonitorEventPort` 实现并注入，它们本身不依赖 SDK。

**外部数据源适配器归 qp-data 侧**（如 TickFlow）：
- 默认放在 `qp_data.sources.<name>`。只实现 `MarketDataSource` 的 SIGNAL 角色（02 §6.7），第三方依赖通过 `qp-data[<name>]` extra 引入，并且只在 qp-data 进程中加载。
- 依赖链路的约束：
  - **不得污染 `qp_contracts`**（仍然只依赖 msgspec + 标准库，由规则 3 和闭包白名单保证）。
  - **不得进入 `qp_exec`**（规则 1 隔离，规则 4 禁止重依赖和网络客户端库）。
  - **不得进入策略进程**（规则 5、规则 6）。
- 如果某个数据源的 SDK 体积很大，或者授权要求单独分发，可以拆成可选的独立包 `qp-data-src-<name>`（导入名 `qp_data_src_<name>`），通过 entry point 组 `quant_platform.data_sources` 注册，只由 `qp_data.service` 加载。拆出后必须把它加入 `root_packages`，放进规则 1 中间的独立层，并补充进规则 2、规则 5、规则 6 的约束范围，使它与 `qp_data.sources.*` 适用同样的约束。它不算 8 个核心包之一。

**枚举对齐**：`qp_contracts` 的枚举由平台自己定义，不要求与 QMT 永久完全相同。`qp_broker_qmt` 维护显式映射表，对“M1 支持子集”做双向映射测试；出现未映射的值时 fail-closed（拒绝下单或冻结账户）。

### 1.3 Python 支持矩阵

- `requires-python = ">=3.11,<3.13"`（各成员包一致）；生产 venv 固定为 **CPython 3.12**；CI 跑 3.11 与 3.12。
- 下界与 `qmt-gateway-sdk`（`>=3.11`）一致；上界兼顾科学计算/ML 轮子的发布窗口。放开 3.13 须单独评审，并先在 G4 跑通。

## 2. import-linter：7 条规则

全部写在根 `pyproject.toml`，CI 用 `uv run lint-imports` 校验（门禁 G1）。

```toml
[tool.importlinter]
root_packages = ["qp_contracts","qp_exec","qp_broker_qmt","qp_broker_sim","qp_data","qp_monitor","qp_strategies","qp_cli"]
include_external_packages = true

# 规则 1：六边形分层。只有 qp_cli 负责组装；中间 6 个包互相独立；都只能依赖 qp_contracts
[[tool.importlinter.contracts]]
name = "R1-hexagonal-layers"
type = "layers"
layers = [
  "qp_cli",
  "qp_exec | qp_broker_qmt | qp_broker_sim | qp_data | qp_monitor | qp_strategies",
  "qp_contracts",
]

# 规则 2：只有 qp_broker_qmt 可以**直接** import qmt_gateway（SDK wheel）
#   这里只检查直接 import：允许组装根经由 qp_cli → qp_broker_qmt → qmt_gateway 这条间接链路加载 SDK。
#   其他功能包无法经由 qp_broker_qmt 间接导入 SDK，因为规则 1 已经禁止它们导入 qp_broker_qmt。
[[tool.importlinter.contracts]]
name = "R2-only-broker-qmt-imports-sdk"
type = "forbidden"
source_modules = ["qp_contracts","qp_exec","qp_broker_sim","qp_data","qp_monitor","qp_strategies","qp_cli"]
forbidden_modules = ["qmt_gateway"]
allow_indirect_imports = "True"     # import-linter 的语义：True = 只检查直接导入；默认值 False 会连间接链路一起禁止，组装根就无法加载 SDK

# 规则 3：契约包纯净（只允许 msgspec + 标准库；规则 3 之外再由 G1 闭包脚本做白名单校验）
[[tool.importlinter.contracts]]
name = "R3-contracts-pure"
type = "forbidden"
source_modules = ["qp_contracts"]
forbidden_modules = ["numpy","pandas","polars","pyarrow","duckdb","torch","zmq","yaml","pydantic","fastapi","requests","httpx","aiohttp","websockets"]

# 规则 4：L2 精简且可确定（整数运算，不用科学计算与消息库）
[[tool.importlinter.contracts]]
name = "R4-exec-lean-deterministic"
type = "forbidden"
source_modules = ["qp_exec"]
forbidden_modules = ["numpy","pandas","polars","pyarrow","duckdb","torch","zmq","yaml","requests","httpx","aiohttp","websockets"]   # L2 只经 BrokerPort/DataFeed 与外部交互

# 规则 5：策略沙箱。不得自带网络/消息/存储客户端，数据只能通过 DataFeed 获取
[[tool.importlinter.contracts]]
name = "R5-strategies-sandbox"
type = "forbidden"
source_modules = ["qp_strategies"]
forbidden_modules = ["zmq","requests","httpx","aiohttp","websockets","grpc","pyarrow","duckdb","sqlalchemy"]

# 规则 6：策略宿主与数据客户端必须轻量，不得把 L2/券商/存储代码带进策略进程
[[tool.importlinter.contracts]]
name = "R6-light-strategy-host"
type = "forbidden"
source_modules = ["qp_cli.host","qp_data.client"]
forbidden_modules = ["qp_exec","qp_broker_qmt","qp_broker_sim","qp_monitor","qp_data.service","qp_data.store","qp_data.sources","pyarrow","duckdb"]

# 规则 7：qp_exec 内部分层（03 可以细化模块，但不得改变方向）
[[tool.importlinter.contracts]]
name = "R7-exec-internal-layers"
type = "layers"
layers = [
  "qp_exec.app",
  "qp_exec.link | qp_exec.admin",
  "qp_exec.router",
  "qp_exec.actor",
  "qp_exec.algo | qp_exec.reserve | qp_exec.ledger | qp_exec.risk",
  "qp_exec.journal",
]
```

import-linter 覆盖不到的约束，由以下补充门禁承担：
- **contracts 闭包白名单**：脚本对 `qp_contracts` 的 AST 求传递闭包，只允许标准库 + `msgspec`（做法同 qmt-gateway 的 `tools/package_sdk.py`）。
- **monitor 只读**：`qp_monitor` 的构造函数只接受 `MonitorEventPort`，不接受 `BrokerPort`（由类型系统约束，mypy strict）。
- **测试 venv 断言**：`importlib.util.find_spec("qmt_gateway.service") is None`，防止 Gateway 服务端被误装进来（§4）。

## 3. ruff：策略包禁用清单

`packages/qp-strategies/ruff.toml` 先 `extend` 根配置，再启用 `TID251`（banned-api）与 `S`（bandit）规则。违反即构建失败（门禁 G1）。

| 类别 | 禁用项 | 替代方案 |
|---|---|---|
| 墙钟/休眠 | `time.time`、`time.time_ns`、`time.monotonic`、`time.monotonic_ns`、`time.perf_counter`、`time.perf_counter_ns`、`time.sleep`、`time.localtime`、`time.gmtime`、`datetime.datetime.now`、`datetime.datetime.utcnow`、`datetime.datetime.today`、`datetime.date.today` | `ctx.clock`（回测中为虚拟时间） |
| 随机 | `random`（整个模块）、`numpy.random`（整个模块的全局状态 API） | `ctx.rng`（由宿主注入种子；`ctx.rng.numpy()` 返回带种子的 numpy Generator） |
| 环境/进程 | `os.environ`、`os.getenv`、`os.putenv`、`os.system`、`os.popen`、`os.fork`、`os.kill`、`subprocess`、`multiprocessing`、`threading`、`concurrent.futures`、`signal`、`ctypes` | 参数通过 `ctx.params` 传入；进程由宿主管理 |
| 网络/IPC | `socket`、`ssl`、`http`、`urllib`、`asyncio.open_connection`、`asyncio.open_unix_connection`、`asyncio.start_server`、`asyncio.create_subprocess_exec`、`asyncio.create_subprocess_shell`、`zmq`、`qmt_gateway` | 只能通过 `ctx.submit()`、`ctx.data` 与外界交互 |
| 持久化/反序列化 | `sqlite3`、`shelve`、`pickle`、`marshal`；`S301`（pickle）、`S102`（exec）、`S307`（eval） | 由 `ctx.state`（宿主提供的、有大小上限的键值快照）保存状态 |
| 动态导入 | `importlib.import_module`、`importlib.util`、`builtins.__import__` | 策略通过 entry point 静态注册 |

ruff 无法禁止内建 `open`。这一项由运行沙箱兜底：工作目录只读挂载，只允许读取 `ctx.files` 声明过的只读数据目录；同时在代码评审中检查。其余包启用全局规则集 `E,F,W,I,B,UP,S,TID,T20`（禁止 `print`），`qp_contracts` 与 `qp_exec` 另启用 `PLR` 复杂度上限。

## 4. 双 venv 与 `qmt-gateway-sdk` wheel 锁定规范

### 4.1 严禁共装

`qmt-gateway`（完整服务端）与 `qmt-gateway-sdk` 都会写入 `site-packages/qmt_gateway/`。**同一个 venv 只能安装其中一个**：混装后再卸载任一方，都会破坏另一方。由此有以下要求：

| venv | 内容 | 用途 |
|---|---|---|
| `venv-qp` | quant-platform workspace + **仅** `qmt-gateway-sdk` wheel（以及 extra 引入的 `pyzmq`） | 开发、单测、生产运行 L2/qp-data/qp-monitor/策略 |
| `venv-gw` | qmt-gateway 完整包（来自 Gateway 仓或发布的 `qmt_gateway-<ver>.whl`），不含任何 `qp_*` 包 | 只用于集成测试（G4）：以子进程方式启动真实 Gateway + 模拟 Agent |

- `venv-qp` 中禁止 editable 安装 qmt-gateway 源码；任何 `qp_*` 包都不得把 `qmt-gateway` 列为依赖。
- 集成测试的夹具通过 `QP_GW_PYTHON` 指向 `venv-gw` 的解释器，启动 Gateway 子进程；`venv-qp` 中断言 `find_spec("qmt_gateway.service") is None`。
- 生产环境中，Gateway 同样运行在自己的 venv（或主机）里，与平台进程隔离。

### 4.2 锁定方式

```toml
# 根 pyproject.toml（生产/CI 口径）
[tool.uv.sources]
qmt-gateway-sdk = { index = "qp-private" }          # 首选：私有包索引
# 或者：{ url = "https://<release-asset>/qmt_gateway_sdk-<ver>-py3-none-any.whl" }  # Release 资产 + uv.lock 中的哈希
```

- `qp-broker-qmt` 声明 `qmt-gateway-sdk==<X.Y.Z>`（精确版本）；`uv.lock` 记录 wheel 的 SHA-256，CI 一律使用 `uv sync --locked`。
- **本地联调**：在 qmt-gateway 仓库执行 `uv run python tools/package_sdk.py -o ../quant-platform/.vendor/` 生成可复现的 wheel，然后临时把源改为 `{ path = ".vendor/qmt_gateway_sdk-<ver>-py3-none-any.whl" }`。这一改动禁止提交：G1 会检查 `[tool.uv.sources]` 不指向 `.vendor/` 和本地源码目录。
- **发布清单**：每次部署记录四元组 `(gateway_ver, gateway_git_sha, sdk_ver, sdk_wheel_sha256)`。原因是 Gateway 的发布流程以同一个 tag 同时发 Gateway 和 SDK，并允许 `--clobber` 覆盖，所以必须按内容哈希锁定，并保留已上线的配对用于回滚。
- **升级顺序**：遵循 `qgw-nb/1`，先升 Gateway、后升 SDK；破坏性协议变更要显式停机迁移。

## 5. 四级 CI 门禁

| 级别 | 触发 | 内容 | 失败即阻断 |
|---|---|---|---|
| **G1 静态** | 每个 PR | `ruff check`（含策略禁用清单）；`mypy --strict`（qp-contracts、qp-exec、qp-broker-*、qp-data、qp-monitor、qp-cli；qp-strategies 可放宽为 `--check-untyped-defs`）；`lint-imports`（§2 的 7 条规则）；contracts 闭包白名单；`schemas/` 与 `golden/` 漂移检查（由代码重新生成后比较）；`uv.lock` 纯净度（不含 `qmt-gateway` 服务端分发、SDK 带哈希、`[tool.uv.sources]` 无本地路径）；秘钥与实盘账号正则扫描（含外部数据源令牌的格式） | ✔ |
| **G2 单元/属性/契约** | 每个 PR | 单元测试；hypothesis 属性测试：预占守恒、分账守恒（数量/金额/已知费用）、BizGroup→OrderBiz 解析、定点数与 Gateway 黄金向量逐位一致；qp-link 状态机（幂等 ACK、`E_CONFLICT`、栅栏、TTL）；BrokerPort 契约测试套件（同一套用例分别跑 qp-broker-sim 与 qp-broker-qmt 的映射层）；**MarketDataSource 契约测试套件**（同一套用例跑 `qmt_qpd` 映射层和每个外部源适配器，外部源使用录制的夹具或伪服务端，**CI 中没有真实令牌**）；多源标记测试（`SOURCE_CHANGED`/`GAP`、分段信息、`require_single_source`、外部源配置成 REFERENCE 时启动即被拒绝） | ✔ |
| **G3 仿真/故障注入/确定性** | 改动 qp-exec、qp-contracts、qp-broker-sim、qp-strategies 的 PR；每晚 | qp-broker-sim 场景：UNKNOWN（账户立即关门）、断线、resync、部分成交、先状态后成交、撤单失败回退、状态复活、账户撤单桶受压；M1 验收清单 B 类（崩溃点注入）；**M1 只比对同一仿真输入两次运行的规范化意图日志**：“目标 → 意图 → 委托请求”序列逐条相等（不以 SQLite 文件逐字节相等为标准）；`TwapFixed`/`LimitWithChase` 的仿真验证；每个策略的回测冒烟。实时纸面（broker-sim + 实时数据）与完整逐输入回放（实盘 Journal 驱动离线 exec）在 M2 加入本级 | ✔ |
| **G4 跨进程集成** | 改动 qp-broker-qmt、qp-exec、qp-contracts 的 PR；发布前必跑 | 双 venv：锁定版本的真实 Gateway + 模拟 Agent（合成 STOCK/CREDIT 账户和临时口令）；**M1 放行前置测试门 G-SDK-1（认证元数据先于 replay 回调，否则 resync 一律冻结）与 G-SDK-2（阻止跨重连发单）**（02 §6.1/§6.4）；M1 验收清单 C、D 类，包括：`ReplayDoneFact` 的条件推进；游标超前于已核验水位时停在屏障，等待人工处理（不使用 `read_events` 自动放行）；代次与计数规则；新单入队前 9 项复核与撤单独立栅栏；屏障在 `VERIFIED` 前的重验与人工关闭；monitor 经管理端点（peer uid + 令牌）调用 `freeze` 的联动；`get_debts`/空列表证据不足时保持冻结；版本矩阵：候选 Gateway × 已上线 SDK/平台、候选 SDK/平台 × 已上线 Gateway，以及回滚配对 | ✔（发布） |

补充：CODEOWNERS 保护 `packages/qp-contracts/`、`packages/qp-exec/`、`packages/qp-broker-qmt/`、`schemas/`；按路径过滤触发 CI 时，凡是 contracts 的改动都要触发全部包的 G2/G3。

## 6. 秘钥隔离（S1–S3）

### 6.1 分类与持有者

| 类别 | 内容 | 唯一持有进程 | M1 形态 | M3+ 形态 |
|---|---|---|---|---|
| **S1-exec** | Gateway `qpx-<execution_group>` 口令；北向 TLS 客户端证书/私钥或 CURVE 私钥 | L2（`qp l2 run`） | 文件秘钥 | 同左 |
| **S1-data** | Gateway `qpd-<execution_group>` 口令；**外部数据源的 API 令牌**（如 TickFlow）及其他数据供应商令牌 | qp-data（唯一持有者；L3 策略进程既没有网络，也没有秘钥，外部数据只能经 qp-data 的 `DataFeed` 获取） | 文件秘钥 | 同左 |
| **S1-mon** | Gateway `qpm-<execution_group>` 口令（只读） | qp-monitor | 文件秘钥 | 同左 |
| **S2** | qp-link 凭据 | 对应的策略进程（L2 端负责校验） | **`fd`（POSIX socketpair + `pass_fds`）和 `npipe`（Windows 一次性命名管道：nonce + SID DACL + 单实例 + PID 核对；备选为 `tcp-token`，即经标准输入传入的一次性令牌）模式下没有凭据**，身份在启动子进程时即已绑定；`unix`（仅 POSIX）模式依靠按策略分配的 UID + `SO_PEERCRED` | 每个策略一张 mTLS 证书；是否叠加 HMAC 按威胁模型决定 |
| **S3-admin** | 运维凭据：L2 管理端点的 admin 角色令牌（pause/resume/freeze/**unfreeze**、barrier close、strat deploy/switch）；Gateway 运维 pause 权限 | 运维人员 / `qp admin` | 与 S3-freeze **共用同一个管理端点**：POSIX 上 `admin.sock` 属组 `qp-ops`、权限 0660，按 `SO_PEERCRED` uid 白名单映射为 `admin` 角色，**同时**校验 admin 令牌；Windows 上**只用** Win32 `CreateNamedPipeW` 命名管道（SID DACL + 拒绝远程 + PID 映射）+ 令牌，**不提供 TCP 备选**（02 §6.6） | 同左 + 审计；跨机管理属于 M3，单独设计（mTLS + 令牌） |
| **S3-freeze** | 只能冻结的令牌（调用 `ExecControlPort.freeze` 和只读的 `LedgerReadPort`，**不能**解冻、不能暂停或恢复、不能下单） | qp-monitor（独立系统用户） | 管理端点：POSIX 上 `admin.sock` 属组 `qp-ops`、权限 0660，L2 按 `SO_PEERCRED` uid 白名单映射为 `monitor` 角色，**同时**校验本令牌；Windows 上**只用** Win32 `CreateNamedPipeW` 命名管道（SID DACL + 拒绝远程 + PID 映射）+ 令牌，**不提供 TCP 备选**（02 §6.6） | 跨机监控属于 M3，单独设计（mTLS + 令牌） |

Gateway 侧按最小权限配置：
- `qpx`：`allowed_accounts` = 本组物理账户；`can_trade: true`；`cancel_on_disconnect: true`；`duplicate_session: reject`；可用时启用 `allowed_ips` 或证书指纹钉扎。
- `qpd`：`can_trade: false`，`allow_download: true`；因为 `allowed_accounts` 不能为空，只给它一个账户。
- `qpm`：`can_trade: false`，`observe_all: true`。

### 6.2 存储与加载

- 任何仓库（本仓、qmt-gateway、部署配置仓）里**只能出现 `secret://<name>` 引用**。CI 只使用合成账户和临时口令。
- `SecretResolver`（由 qp_cli 实现）的后端：POSIX 上为 `/etc/qp/secrets/<name>`（权限 0400，属主为对应服务用户）或 systemd `LoadCredential=`；Windows 上为 DPAPI 保护的文件。**禁止使用环境变量传递秘钥**（同一 uid 可以读到 `/proc/<pid>/environ`）。
- 秘钥只在 Port 构造时进入内存（SDK 会立即派生密钥并丢弃原口令的引用）；`repr`、日志、Journal、指标、崩溃转储中都必须脱敏。
- **按子命令、按数据源解析**：每个子命令只能解析属于自己的秘钥前缀。`qp l2 run` 只能解析 `secret://qp/exec/…`；`qp data run` 只能解析 `secret://qp/data/qpd` 和**已启用数据源**对应的 `secret://qp/data/source/<name>`；`qp monitor run` 只能解析 `secret://qp/mon/…` 和 S3-freeze 令牌。这一限制同时靠文件属主和权限落实（各服务用户只能读自己的目录）。
- S1-data 中各数据源的令牌，**只**注入对应数据源适配器的构造函数（例如 TickFlow 令牌只交给 `qp_data.sources.tickflow`），不交给 SourceRouter 或其他适配器。配置导出、诊断输出、日志、`DataFeed`/IPC 消息中，一律不得回显或下发任何令牌。

### 6.3 进程隔离（本机）

- 运行身份：L2、qp-data、qp-monitor 各用独立的系统用户。策略进程用**按策略分配的 UID**；共用同一个 UID 无法实现策略之间的隔离，只能当作降级模式，并须在部署清单中声明。
- **POSIX（Linux 为推荐的生产平台）**：L2 用 socketpair + `subprocess.Popen(pass_fds=…)` 启动策略子进程（**`pass_fds` 只在 POSIX 上可用**）。启动时只传白名单内的环境变量，`close_fds=True`、`umask 077`，工作目录只读。推荐 systemd 加固：`NoNewPrivileges=yes`、`ProtectSystem=strict`、`PrivateNetwork=yes`。策略只能使用继承来的 socketpair，以及 qp-data 的**文件路径 UNIX socket**（`/run/qp/<execution_group>/data.sock`，M2 的 ZMQ 用 `ipc://` 路径），**根本触达不到 Gateway 的端点**。`PrivateNetwork` 会让策略进入独立的网络命名空间，无法连接宿主机的回环地址，也无法使用抽象命名空间 socket，因此数据面**不得**使用 `tcp://127.0.0.1`（02 §7.1）。`data.sock` 的父目录要给策略所属组开放 traversal 权限，`data.sock` 本身只允许读取数据，不接受任何控制命令。
- **Windows 的等效方案**：
  - 链路：使用一次性命名管道（`npipe`），参照 qmt-gateway `transport/npipe_win.py` 的底层建管方式：`CreateNamedPipeW` + SDDL 生成的 SID DACL（只含 L2 服务账户和该策略服务账户）、`FILE_FLAG_FIRST_PIPE_INSTANCE`、单实例、`PIPE_REJECT_REMOTE_CLIENTS`、重叠 I/O，用自己的 IOCP 接入事件循环；连接后用 `GetNamedPipeClientProcessId` 核对 PID。不使用 asyncio 的 `start_serving_pipe`（默认 ACL、预建多实例），也不使用 `os.pipe()`（不支持重叠 I/O）。qp-data 的 DataFeed 使用同样的建管方式。qp-link 和 DataFeed 可以用回环 TCP 作为备选：一次性令牌经子进程标准输入传入，读完即关闭，再加 PID 核对（02 §7.2）。**L2 管理端点不提供 TCP 备选**，只能用 `CreateNamedPipeW` + SID DACL + PID 核对。
  - 隔离：Job Object（`KILL_ON_JOB_CLOSE`，限制进程数和内存）；每个策略一个低权限本地账户，或者一个不带网络能力的 AppContainer；为策略宿主配置 Windows 防火墙出站阻断规则；只传白名单环境变量；工作目录 ACL 设为只读。
  - 这套隔离强度低于 Linux 的 `PrivateNetwork`，部署清单必须声明“Windows 降级隔离”，并经过评审。
- 使用 UDS 模式（仅 POSIX）时，套接字父目录必须给策略所属的组开放 traversal（`x`）权限；不能照搬“目录 0700 + 套接字 0660”的组合，否则不同 UID 的策略无法连接。
- **L2 管理端点**：`/run/qp/<execution_group>/admin.sock` 属主 `qp-exec`，属组 `qp-ops`，权限 0660；父目录 0750，属组同为 `qp-ops`。qp-monitor 的服务用户和运维人员加入 `qp-ops` 组。L2 对每个连接按 `SO_PEERCRED` uid 白名单映射角色（`monitor` / `admin`），并要求出示对应的 S3 令牌；uid 不在白名单或令牌不符就断开（02 §6.6）。 Windows 上只用 Win32 `CreateNamedPipeW`（SID DACL、拒绝远程、PID 映射）+ 角色令牌，不提供 TCP 备选。
- **qp-data 的出站网络**：qp-data 是唯一需要访问外部数据源（如 TickFlow）的进程。出站访问按白名单放行，只允许连接已配置的数据源端点和 Gateway；L2 与策略进程**不开放**外网访问。
- 即使策略代码被攻破，也只能在自己 book 的配额内提交目标，无法下单，也读不到其他策略的数据。
