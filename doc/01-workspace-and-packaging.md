# 01 · Workspace、打包、门禁与秘钥隔离

> 本文是**包名、依赖、门禁与秘钥**的唯一口径。领域类型和端口定义见 02；执行、持久化、数据/监控/仿真见 03–05。

## 1. uv workspace 与 8 个核心包（另有 M2 可选包 `qp-web`）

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
    qp-web/         src/qp_web/            # M2 可选包：可视化与运维控制台（qp web run），不属于 8 个核心包（§1.2）
  schemas/          # qp_link.schema.json、qp_admin.schema.json（由 msgspec 生成，权威）
  golden/           # 契约黄金向量（money、BizGroup 解析、qp-link 帧、qp-admin 帧）
  deploy/           # windows/（M1 首期：调用 qp up / qp down / qp status / qp logs / qp svc 的薄壳与安装说明；status/logs 只读；服务由 SCM 原生托管，宿主为 qp_cli.winsvc，无第三方服务包装器）、systemd/（POSIX 跨平台）、grafana/（只读看板）、配置样例（只含 secret:// 引用）
  tests/            # unit/ property/ contract/ sim/ integration/
  .vendor/          # 本地联调用的 SDK wheel（已 gitignore，禁止提交）
```

分发名 = 目录名（`qp-xxx`），导入名 = `qp_xxx`。下文“包”一律指分发名，“模块”指导入名。

### 1.2 包职责与依赖

| 包（导入名） | 职责 | 运行时依赖 | 禁止 |
|---|---|---|---|
| `qp-contracts`（`qp_contracts`） | 领域模型、定点数、规则表、全部 Port（`qp_contracts.ports` 按子模块组织：`ports.broker`、`ports.monitor`、`ports.control`、`ports.ledger`、`ports.data_source`、`ports.datafeed`；`ports/__init__.py` **不做**聚合再导出，以便 R8 按端口精确禁止）、ExecAlgo 插件接口（`qp_contracts.algo`）、qp-link 帧与 sans-IO 状态机（`qp_contracts.link`）、L2 管理端点协议 `qp-admin/1` 的帧、视图与 sans-IO 客户端（`qp_contracts.admin`，供 `qp_monitor`、`qp_cli`、`qp_web` 共用，02 §6.6） | `msgspec` + 标准库 | 任何其他第三方库；`qmt_gateway`；进程级副作用 |
| `qp-exec`（`qp_exec`） | L2：link 服务端、Router、Account Actor、预占、ExecAlgo、撤单队列、分账、Journal | `qp-contracts`（标准库 `sqlite3`） | numpy/pandas/polars/pyarrow/duckdb/torch、`zmq`、`qmt_gateway`、其他 `qp_*` |
| `qp-broker-qmt`（`qp_broker_qmt`） | 用 SDK 实现 `BrokerPort`（qpx）、`MarketDataSource`（qpd）、`MonitorEventPort`（qpm） | `qp-contracts`、`qmt-gateway-sdk==<锁定版本>`；extra `split`：`pyzmq>=26` | 其他 `qp_*` |
| `qp-broker-sim`（`qp_broker_sim`） | `BrokerPort` 的仿真实现：撮合、时延、故障注入 | `qp-contracts` | `qmt_gateway`、`zmq`、其他 `qp_*` |
| `qp-data`（`qp_data`） | `DataFeed` 实现：`client`（轻量，策略进程用）；`service`（SourceRouter 多数据源分流，日历/合约/参考报价/行情/bar 的整理与分发）；`sources.<name>`（外部数据源适配器，如 `sources.tickflow`，只实现 SIGNAL 角色的 `MarketDataSource`）；`store`（M2：Parquet/DuckDB） | `qp-contracts`；extra `service`：`pyzmq`；extra `store`：`pyarrow`、`duckdb`；**每个外部源一个 extra**，例如 `tickflow`：该数据源的官方 SDK 或 HTTP/WebSocket 客户端 | `qmt_gateway`（交易参考源 `qmt_qpd` 由 `qp_broker_qmt` 实现后注入）；`qp_data.client` 不得导入 pyarrow/duckdb，也不得导入 `qp_data.sources`（规则 6） |
| `qp-monitor`（`qp_monitor`） | 只读对账、告警、看门狗。消费 `MonitorEventPort`（qpm）与 L2 提供的 `LedgerReadPort`；发现外部差额、强平或可卖侵占时，调用只含冻结权限的 `ExecControlPort.freeze` 让 L2 立即关门。M1 的只读指标导出（Prometheus）也由它承担 | `qp-contracts`（可选 `prometheus-client`） | `qmt_gateway`、`BrokerPort` 及任何可交易端口；解冻权限；托管 Web 页面或任何写控制入口 |
| `qp-strategies`（`qp_strategies`） | 策略实现：只能使用 `qp_contracts.strategy_api`。生产中，每个策略 wheel 及其依赖**只**装入该策略自己的 venv `venv-strat-<strategy_id>`（§4.1），只由隔离后的 L3 加载 | `qp-contracts`（单个策略可按 extra 声明 numpy/polars） | 见 §3 的 ruff 禁用清单与 §2 规则 5；出现在任何服务 venv（`venv-qp`、`venv-web`）或服务 bootstrap 的加载路径中 |
| `qp-cli`（`qp_cli`） | 唯一的组装根：`qp l2 run`、`qp data run`、`qp monitor run`、`qp strat host/deploy/switch`、`qp admin status/pause/resume/freeze/unfreeze/barrier/approve`、`qp up`/`qp down`（一键启动 / 安全停机编排，§6.3）、`qp status`/`qp logs`（只读，不启停任何服务）、`qp svc install/provision`（SCM 服务注册与秘钥投放，§6.2–§6.3）、`qp_cli.winsvc`（Windows SCM 原生服务宿主，ctypes 直连 `advapi32.dll`）、`qp backtest`；`qp replay`（完整逐输入回放，M2）。**不含** `qp web run`：Web 入口由 `qp-web` 自带（见下一行） | 以上全部（按子命令惰性导入） | `qp_cli.host`（策略宿主）只能导入 `qp_contracts` 与 `qp_data.client`。生产 L3 的宿主运行时由部署方锁定的 `venv-host` 提供（`qp-contracts`、无 extra 的 `qp-data`、以 `--no-deps` 安装的 `qp-cli`；§4.1），不携带 SDK 或任何服务包 |
| `qp-web`（`qp_web`，**M2 可选包**，不计入 8 个核心包） | 可视化与运维控制台的后端，通过 `qp_contracts.admin` 客户端访问 L2 管理端点（02 §6.6），角色为 `viewer`/`operator`；另外只读接入 qp-monitor 与 qp-data 的状态口。**自带最小入口**：进程 `qp web run` 由 `qp_web.main` 提供；Windows 服务宿主 `qp_web.winsvc` 与 `qp_cli.winsvc` 出自**同一份**标准库源码（构建时生成，G1 逐字节比对一致）；**不依赖 `qp-cli`** | `qp-contracts`；extra `server`：Web 框架（如 starlette/uvicorn） | `qmt_gateway`、`BrokerPort`/`MarketDataSource`/`MonitorEventPort` 所在端口子模块、`qp_contracts.link`、`sqlite3`、其他 `qp_*`；任何 S1 凭据、S3-admin、S3-freeze（§2 R8、§6.4） |

**SDK 只有一个入口**：全仓库**只有 `qp_broker_qmt` 允许 `import qmt_gateway`**。qp-data 和 qp-monitor 需要访问 Gateway 时，由 `qp_cli` 组装 `qp_broker_qmt` 提供的 `MarketDataSource`（即 `qmt_qpd`）/ `MonitorEventPort` 实现并注入，它们本身不依赖 SDK。

**外部数据源适配器归 qp-data 侧**（如 TickFlow）：
- 默认放在 `qp_data.sources.<name>`。只实现 `MarketDataSource` 的 SIGNAL 角色（02 §6.7），第三方依赖通过 `qp-data[<name>]` extra 引入，并且只在 qp-data 进程中加载。
- 依赖链路的约束：
  - **不得污染 `qp_contracts`**（仍然只依赖 msgspec + 标准库，由规则 3 和闭包白名单保证）。
  - **不得进入 `qp_exec`**（规则 1 隔离，规则 4 禁止重依赖和网络客户端库）。
  - **不得进入策略进程**（规则 5、规则 6）。
- 如果某个数据源的 SDK 体积很大，或者授权要求单独分发，可以拆成可选的独立包 `qp-data-src-<name>`（导入名 `qp_data_src_<name>`），通过 entry point 组 `quant_platform.data_sources` 注册，只由 `qp_data.service` 加载。拆出后必须把它加入 `root_packages`，放进规则 1 中间的独立层，并补充进规则 2、规则 5、规则 6 的约束范围，使它与 `qp_data.sources.*` 适用同样的约束。它不算 8 个核心包之一。

**可视化服务归独立可选包 `qp-web`（M2）**：
- **形态**：独立进程 `qp web run`（由 `qp-web` 分发自带的 `qp_web.main` 入口提供，**不经** `qp_cli`）、独立 OS 身份（Windows 虚拟服务账户 `NT SERVICE\qp-web-<group>`；POSIX 用户 `qp-web`）、独立 venv `venv-web`（§4.1，只装 `qp-contracts` + `qp-web`，**不安装** `qmt-gateway-sdk` 和 `qp-cli`）。**验收**：必须能在洁净的 `venv-web` 中实际启动（G4）。
- **禁止的三种落点**：
  - 内嵌进 L2：会破坏 R4，暴露面挨着 S1-exec，HTTP 处理还会与 Actor 的零让出热路径争抢事件循环；
  - 合并进 `qp-monitor`：monitor 持有 S1-mon 与 S3-freeze，而且“只能关门”；
  - 写进 `qp_cli`：组装根经 R2 的间接导入可以加载 SDK，import-linter 保护不到；而且 `qp-cli` 分发依赖全部核心包，装进 `venv-web` 就会破坏“无 SDK”的硬边界。
- **它只是 L2 管理端点的客户端**：管理协议的帧、视图和 sans-IO 客户端位于 `qp_contracts.admin`，与 `qp_contracts.link` 同构，仍受 R3 和闭包白名单约束。
- **依赖约束**：
  - 进入 `root_packages`，位于 R1 的中间层；
  - 列入 R2 的 `source_modules` 与 R6 的 `forbidden_modules`；
  - 另受 R8/R9 约束（§2）：R8 禁止交易与秘钥相关的导入，R9 禁止导入组装根 `qp_cli`，并配有分发元数据检查。

**枚举对齐**：`qp_contracts` 的枚举由平台自己定义，不要求与 QMT 永久完全相同。`qp_broker_qmt` 维护显式映射表，对“M1 支持子集”做双向映射测试；出现未映射的值时 fail-closed（拒绝下单或冻结账户）。

### 1.3 运行平台与 Python 支持矩阵

- **运行平台**：
  - **M1 首期生产平台为 Windows x64**，与大 QMT + qmt-gateway 处于同一 OS 生态；**必须兼容 Windows 家庭版**（家庭版没有 `secpol.msc`/`lusrmgr.msc`/组策略，会自动更新重启，新装机可能开启 Smart App Control）。传输、隔离与进程托管按 Windows 设计：命名管道、Job Object + AppContainer、SCM 原生服务 + 内置宿主 `qp_cli.winsvc`（§6.3）。
  - POSIX/Linux 作为后续或跨平台兼容支持保留（socketpair、UDS、systemd），使用同一份业务代码，只替换传输与隔离适配器。
  - CI 在 Windows 与 Linux 上都跑 G1/G2；**G4 的放行平台是 Windows，并且必须包含家庭版实机**（§5）。
- `requires-python = ">=3.11,<3.13"`（各成员包一致）；生产 venv 固定为 **CPython 3.12**（Windows 首期使用 python.org 官方 x64 安装包，按所有用户安装，解释器带 PSF 签名）。**运行期一律用基础解释器 `python.exe -I -S` + bootstrap，不使用 venv 的 `python.exe` 重定向器**（§6.3）。CI 跑 3.11 与 3.12。
- 下界与 `qmt-gateway-sdk`（`>=3.11`）一致；上界兼顾科学计算/ML 轮子的发布窗口。放开 3.13 须单独评审，并先在 G4 跑通。

## 2. import-linter：7 条规则（M2 引入 `qp-web` 时增至 9 条）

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

**M2 引入 `qp-web` 时的修订**（与 `qp-web` 包同一个 PR 生效）：
- `root_packages` 追加 `"qp_web"`；
- R1 中间层追加 `qp_web`（与其余 6 个包互相独立）；
- R2 的 `source_modules` 追加 `qp_web`；
- R6 的 `forbidden_modules` 追加 `qp_web`；
- 新增以下两条规则：

```toml
# 规则 8：可视化服务不得接触交易、行情采集、监控订阅、策略链路和 L2 数据库
#   未设置 allow_indirect_imports，取默认值 False：间接链路同样禁止
[[tool.importlinter.contracts]]
name = "R8-web-no-trading-no-secrets"
type = "forbidden"
source_modules = ["qp_web"]
forbidden_modules = [
  "qmt_gateway", "zmq", "sqlite3",
  "qp_contracts.ports.broker", "qp_contracts.ports.data_source", "qp_contracts.ports.monitor",
  "qp_contracts.link",          # Web 不讲 qp-link，不能冒充策略
]

# 规则 9：Web 入口自成一体，不得（直接或间接）加载组装根、交易代码或 SDK
#   与 R1 的层次规则有重叠，但这里显式禁止间接链路，且把 qp_cli 本身也列入禁止，确保 qp web run 不依赖组装根
[[tool.importlinter.contracts]]
name = "R9-web-entry-isolated"
type = "forbidden"
source_modules = ["qp_web"]
forbidden_modules = ["qp_cli","qmt_gateway","qp_broker_qmt","qp_broker_sim","qp_exec","qp_data","qp_monitor","qp_strategies"]
```

import-linter 覆盖不到的约束，由以下补充门禁承担：
- **contracts 闭包白名单**：脚本对 `qp_contracts` 的 AST 求传递闭包，只允许标准库 + `msgspec`（做法同 qmt-gateway 的 `tools/package_sdk.py`）。
- **monitor 只读**：`qp_monitor` 的构造函数只接受 `MonitorEventPort`，不接受 `BrokerPort`（由类型系统约束，mypy strict）。
- **测试 venv 断言**：`importlib.util.find_spec("qmt_gateway.service") is None`，防止 Gateway 服务端被误装进来（§4）。
- **qp-web 隔离（M2）**：
  - `venv-web` 中断言 `find_spec("qmt_gateway") is None` 且 `find_spec("qp_broker_qmt") is None`（§4.1）；
  - `qp web run` 在开始监听之前自检 `sys.modules`：只要出现 `qmt_gateway`、`qp_broker_*`、`qp_exec` 中的任何一个，就以非零码退出；
  - `qp_web` 的应用工厂只接受 `qp_contracts.admin` 的客户端，不接受任何 Port 对象（mypy strict）。
  - **分发元数据检查**（R9 在打包层面的等价约束，import-linter 管不到这一层）：`qp-web` 的 `pyproject.toml` 运行时依赖只能是 `qp-contracts` 和 Web 框架 extra；`uv sync --package qp-web` 生成的 `venv-web` 中断言 `find_spec("qp_cli") is None`；`qp_web.winsvc` 与 `qp_cli.winsvc` 的源码逐字节一致。
- **服务与策略分装**：
  - `venv-qp` 和 `venv-web` 中断言不存在 `qp_strategies` 以及任何声明在 `quant_platform.strategies` entry point 组下的分发；
  - 服务 bootstrap 只加载部署方锁定的路径，`.pth` 清单必须与安装时登记的哈希一致（§6.3）。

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
| `venv-qp` | quant-platform workspace + **仅** `qmt-gateway-sdk` wheel（以及 extra 引入的 `pyzmq`）。**生产形态不安装 `qp-strategies` 和任何策略 wheel**（开发和单测可以安装） | 开发、单测；生产中运行 L2/qp-data/qp-monitor 这三个服务 |
| `venv-host`（生产） | 部署方锁定的 L3 宿主运行时：`qp-contracts`、`qp-data`（无 extra，只用 `qp_data.client`）、以 `--no-deps` 安装的 `qp-cli`（只会导入 `qp_cli.host`，R6 保证）；**不含** SDK 和任何服务包 | 只供隔离后的 L3 使用 |
| `venv-strat-<strategy_id>`（生产） | 该策略的 wheel 及其声明的依赖，每个策略一个 | **只**由隔离后的 L3 加载；绝不出现在任何服务的 `site.addsitedir`、`.pth` 或本地扩展加载路径中 |
| `venv-gw` | qmt-gateway 完整包（来自 Gateway 仓或发布的 `qmt_gateway-<ver>.whl`），不含任何 `qp_*` 包 | 只用于集成测试（G4）：以子进程方式启动真实 Gateway + 模拟 Agent |
| `venv-web`（M2） | 只有 `qp-contracts` + `qp-web`（及其 Web 框架 extra）；**不安装** `qmt-gateway-sdk` 和任何其他 `qp_*` 包（`uv sync --package qp-web`） | 运行 `qp web run`；SDK 不在磁盘上，就从物理上无法被导入 |

- `venv-qp` 中禁止 editable 安装 qmt-gateway 源码；任何 `qp_*` 包都不得把 `qmt-gateway` 列为依赖。
- 集成测试的夹具通过 `QP_GW_PYTHON` 指向 `venv-gw` 的解释器，启动 Gateway 子进程；`venv-qp` 中断言 `find_spec("qmt_gateway.service") is None`。
- 生产环境中，Gateway 同样运行在自己的 venv（或主机）里，与平台进程隔离。
- **Windows 上 venv 只提供依赖**：venv 中的 `Scripts\python.exe` 和 console script（`Scripts\qp.exe`）都是重定向器或 trampoline，**不得**用作 SCM 服务映像，也不得用来派生 L3。运行期统一使用基础解释器 `python.exe -I -S` + bootstrap（`site.addsitedir` 指向本 venv 的 `site-packages`），见 §6.3。
- **服务与策略物理分装**：策略代码及其依赖可能在导入时或经 `.pth` 执行任意代码，所以它们只能被已经进入 AppContainer + Job 的 L3 加载。L3 的加载顺序是：先 `venv-host`，再 `venv-strat-<strategy_id>`。顶层服务（M1 的 `qp-l2`、`qp-data`、`qp-monitor`，以及 M2 的 `qp-web`）的 bootstrap 只加载部署方锁定的 venv（`venv-qp` 或 `venv-web`），不得加载任何策略 venv。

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
| **G1 静态** | 每个 PR | `ruff check`（含策略禁用清单）；`mypy --strict`（qp-contracts、qp-exec、qp-broker-*、qp-data、qp-monitor、qp-cli；qp-strategies 可放宽为 `--check-untyped-defs`）；`lint-imports`（§2 的 7 条规则；M2 引入 `qp-web` 后为 9 条）；contracts 闭包白名单；`schemas/` 与 `golden/` 漂移检查（由代码重新生成后比较，含 `qp_admin.schema.json`）；`uv.lock` 纯净度（不含 `qmt-gateway` 服务端分发、SDK 带哈希、`[tool.uv.sources]` 无本地路径）；秘钥与实盘账号正则扫描（含外部数据源令牌的格式） | ✔ |
| **G2 单元/属性/契约** | 每个 PR | 单元测试；hypothesis 属性测试：预占守恒、分账守恒（数量/金额/已知费用）、BizGroup→OrderBiz 解析、定点数与 Gateway 黄金向量逐位一致；qp-link 状态机（幂等 ACK、`E_CONFLICT`、栅栏、TTL）；BrokerPort 契约测试套件（同一套用例分别跑 qp-broker-sim 与 qp-broker-qmt 的映射层）；**MarketDataSource 契约测试套件**（同一套用例跑 `qmt_qpd` 映射层和每个外部源适配器，外部源使用录制的夹具或伪服务端，**CI 中没有真实令牌**）；多源标记测试（`SOURCE_CHANGED`/`GAP`、分段信息、`require_single_source`、外部源配置成 REFERENCE 时启动即被拒绝）；**`qp-admin/1` 契约**：HMAC 派生的黄金向量（`golden/admin/hmac_v1.json`，L2 与 qp-data 两个端点各一套，外加跨端点拒绝的负例）、连接绑定的 `req_mac`/`req_seq`、身份 → 允许角色集的校验、`admin_ops` 联合唯一键语义（同键同载荷返回原 ACK、同键异载荷返回 `E_CONFLICT`、键外同 `op_id` 视为独立操作而绝不命中原 ACK；02 §6.6）、`admin_requests` 的 CAS、`expires_us = created_us + ttl_s * 1_000_000` 与等号边界（`decided_us < expires_us` 才可 `APPROVED`，`>=` 一律 `EXPIRED`）、`approved_audit_id` 映射与基线标的一致性；停机状态机：`pauses.kind ∈ {MANUAL, SHUTDOWN, EMERGENCY}`、`stop_intents`（`ISSUED` → `CONSUMED`/`REJECTED`/`EXPIRED`，含 `ticket_sha256`）、`exec_meta.(l2_lifecycle_state, clean_shutdown, drain_ver)`，并用 02 构造的票据对实际 v1 DDL 跑一遍：签发 → 作废 → 重新签发 → 旧 STOP 被拒 → 正常消费 → 关库重开、两步审批的过期/单次/目标漂移拒绝、Schema 版本（`user_version=1` 含 `admin_ops`；M2 唯一一次迁移到 `user_version=2` 并加入 `admin_requests`；版本不符时拒绝启动） | ✔ |
| **G3 仿真/故障注入/确定性** | 改动 qp-exec、qp-contracts、qp-broker-sim、qp-strategies 的 PR；每晚 | qp-broker-sim 场景：UNKNOWN（账户立即关门）、断线、resync、部分成交、先状态后成交、撤单失败回退、状态复活、账户撤单桶受压；M1 验收清单 B 类（崩溃点注入）；**M1 只比对同一仿真输入两次运行的规范化意图日志**：“目标 → 意图 → 委托请求”序列逐条相等（不以 SQLite 文件逐字节相等为标准）；`TwapFixed`/`LimitWithChase` 的仿真验证；每个策略的回测冒烟。实时纸面（broker-sim + 实时数据）与完整逐输入回放（实盘 Journal 驱动离线 exec）在 M2 加入本级 | ✔ |
| **G4 跨进程集成** | 改动 qp-broker-qmt、qp-exec、qp-contracts 的 PR；发布前必跑 | **放行平台为 Windows（M1 首期生产平台）**；POSIX 路径作为跨平台兼容矩阵每晚运行，不阻断 M1 放行。<br>**环境**：双 venv；锁定版本的真实 Gateway + 模拟 Agent（合成 STOCK/CREDIT 账户和临时口令）。<br>**M1 放行前置测试门**：G-SDK-1（认证元数据先于 replay 回调，否则 resync 一律冻结）与 G-SDK-2（阻止跨重连发单）（02 §6.1/§6.4）。<br>**Windows 传输与隔离**：qp-link/`DataFeed`/管理端点的命名管道建管断言（SDDL DACL、首实例保护、拒绝远程、`GetNamedPipeClientProcessId` → PID 与服务账户/AppContainer SID 核对、管理端点无 TCP 备选）；L3 的 Job Object（`KILL_ON_JOB_CLOSE`：L2 被强杀后策略进程随即退出）与 AppContainer 断言（策略进程无法建立任何网络连接、无法打开管理管道、无法读取其他服务的秘钥目录）。<br>**M1 验收清单 C、D 类**：`ReplayDoneFact` 的条件推进；游标超前于已核验水位时停在屏障，等待人工处理（不使用 `read_events` 自动放行）；代次与计数规则；新单入队前 9 项复核与撤单独立栅栏；屏障在 `VERIFIED` 前的重验与人工关闭；monitor 经管理端点（OS 身份 + 令牌）调用 `freeze` 的联动；`get_debts`/空列表证据不足时保持冻结。<br>**两级进程托管**：`qp down` 在强停未收敛时拒绝停止 L2，收敛前裸 `sc stop` 被 SCM 拒绝（1052）；`qp-data` 重启不连带 L2；L2 为 `DEMAND_START`，崩溃后的重启（若启用）先进入 `RECOVERING`；B5 报告 `SERVICE_STOPPED` 并带服务专用退出码，不重启。<br>**Windows 家庭版实机必测**（Pro/Server CI 不能替代；任一项不通过，该环境只能只读运行或离线仿真）：<br>① **原生服务入口**：SCM 映像为基础 `python.exe -I -S` + bootstrap，30 秒内连上 dispatcher；对照组 venv `python.exe` 复现 1053/1063，说明绕过 venv 重定向器是必要的；L3 的 `GetNamedPipeClientProcessId` 与 `CreateProcess` 得到的 PID 一致。<br>② **服务与策略分装、基础 site 禁用**：在基础安装的 `site-packages` 中植入合成的 `.pth` 和 `sitecustomize`（带可观察的副作用），断言它们在服务 bootstrap 核验之前、乃至整个服务生命周期内**都不执行**（依赖 `-I -S`）；此外，在 `venv-strat-<id>` 中安装合成包，带有 `.pth` 副作用和导入期副作用。断言副作用只发生在已经进入 AppContainer + Job 的 L3 中；所有顶层服务（M1 的 3 个，以及 M2 的 `qp-web`）的进程中都看不到；服务 bootstrap 遇到未登记的 `.pth` 时拒绝启动（B5）。<br>③ **虚拟服务账户在非交互环境下的 DPAPI**：`NT SERVICE\qp-*` 在 provision 模式下加密，在服务模式下解密成功；其他服务账户和交互用户都无法解密。<br>④ **会话 0 → AppContainer**：`NT SERVICE\qp-l2-<group>` 能创建 AppContainer profile 并派生 L3；L3 没有网络能力；实测**实际的**业务管道命名空间可以连通（SDDL 中含 AppContainer SID 和低完整性标签）；L3 打不开管理管道。不通过时，只读运行或离线仿真，**不得**开放回环豁免。<br>⑤ **原子入 Job，无孤儿**：分别在 Create、入 Job、Resume 前后注入强杀 L2，以及 L3 再派生孙进程的场景，都没有残留进程；Job 句柄不可继承，breakaway 被拒绝；入 Job 失败时进程从未运行。<br>⑥ **STOP 原票据复核与停机持久化**：投递的 STOP 必须携带原票据 `(boot_seq, scope_key, drain_ver, stop_intent_id, expires_us)`；对抗用例：原票据已 `REJECTED`、随后又签发了新的 `ISSUED` 票据，旧 STOP 仍必须被拒绝，不得借用新资格。分别在 `STOPPING` 写入前后、`STOPPED_CLEAN` 写入前强杀或断电，然后重新打开数据库，按 `exec_meta.(clean_shutdown, l2_lifecycle_state)` 与 `ACTIVE` 暂停正确区分正常停机、停机途中退出和未清洁退出，非正常停机时冷启动关门。此外，STOP 已经投递进 Actor 之后，分别注入新成交（含迟到成交）、换会话或连接实例、并发 `resume`、上一个 `boot_seq` 遗留的停机意图，STOP 都必须被拒绝并退回收敛；复核通过后，并发的 `resume`/`approve` 被关闭态拒绝；重启后 `kind=SHUTDOWN` 暂停仍然有效，`RECOVERING` 结束或 `qp up` 都不能解除它。<br>⑦ **SCM 失败动作、服务对象 ACL 与修复隔离**：`qp up` 遇到 `SERVICE_DISABLED` 时拒绝启动，且从不修改 SCM 配置；`qp svc repair` 只在前置条件满足后（提权、审计、排队的重启已失效、L2 未运行、交易保持暂停）才恢复配置，且不启动服务。此外，可选重启序列以 `SC_ACTION_NONE` 结尾，实测 reset 周期、冷启动后的配置和次数上限；应急隔离时，已经排队的延迟重启不能让进程复活；B5 有效拒启与真实崩溃分开测试；`viewer`、`qp-web`、`qp-monitor` 的身份对 SCM 服务对象既无启停权，也无用户自定义控制权。<br>⑧ **管理管道双向认证与连接绑定**：分别测试跨会话连接；**握手前**句柄转交（接收方没有令牌，无法完成 `client_mac`）与**握手后**句柄转交（接收方没有 `K_sess`，请求因 `req_mac` 无效被断开；重复或倒退的 `req_seq` 被断开）；跨端点凭据（用 `exec` 的令牌或 `K` 访问 `data` 端点，反之亦然）被拒绝；伪服务端抢先建管（客户端没有 `FILE_CREATE_PIPE_INSTANCE`；真服务端在名字被占时拒绝启动；客户端核对服务端身份失败后断开）、令牌无效或角色不在允许集合中，全部被拒绝。L2 管理管道和 qp-data 管理管道都要测。<br>⑨ **`PRESHUTDOWN`**：系统重启时能收到通知，先持久化 `kind=SHUTDOWN` 暂停；测出时间预算，以及它与交互会话注销的先后顺序；超时后告警并转独立柜台路径。<br>⑩ **日志与 I/O 故障**：`WinSafeRotatingFileHandler` 在文件被查看器或扫描锁住、磁盘写满时不阻塞 Actor，日志有界且已脱敏；SQLite WAL 或游标写入失败时，账户关门（fail-closed）。<br>⑪ **Defender 开启时 fail-closed**：`.pyd` 能正常加载，一旦被拦截，表现为 fail-closed（服务拒绝启动或账户保持关门），而不是降级运行。Smart App Control 在目标系统支持并启用时一并验证。<br>⑫ **（M2）`venv-web` 洁净启动**：`qp web run` 能从只装了 `qp-contracts` + `qp-web` 的 `venv-web` 中启动，并通过 R9 的分发元数据检查。<br>⑬ **（M2）切换代次的陈旧写入**：两个客户端带着同一组预期版本 `(expected_boot_seq, expected_active_generation, expected_book_ver)` 先后提交 `strat_switch`，后到的一个返回 `E_CONFLICT`；旧标签页在别人切代之后提交，同样返回 `E_CONFLICT`，状态不变。<br>**版本矩阵**：候选 Gateway × 已上线 SDK/平台、候选 SDK/平台 × 已上线 Gateway，以及回滚配对 | ✔（发布） |

补充：CODEOWNERS 保护 `packages/qp-contracts/`、`packages/qp-exec/`、`packages/qp-broker-qmt/`、`schemas/`；按路径过滤触发 CI 时，凡是 contracts 的改动都要触发全部包的 G2/G3。

## 6. 秘钥隔离（S1–S3）

### 6.1 分类与持有者

| 类别 | 内容 | 唯一持有进程 | M1 形态 | M3+ 形态 |
|---|---|---|---|---|
| **S1-exec** | Gateway `qpx-<execution_group>` 口令；北向 TLS 客户端证书/私钥或 CURVE 私钥 | L2（`qp l2 run`） | 文件秘钥 | 同左 |
| **S1-data** | Gateway `qpd-<execution_group>` 口令；**外部数据源的 API 令牌**（如 TickFlow）及其他数据供应商令牌 | qp-data（唯一持有者；L3 策略进程既没有网络，也没有秘钥，外部数据只能经 qp-data 的 `DataFeed` 获取） | 文件秘钥 | 同左 |
| **S1-mon** | Gateway `qpm-<execution_group>` 口令（只读） | qp-monitor | 文件秘钥 | 同左 |
| **S2** | qp-link 凭据 | 对应的策略进程（L2 端负责校验） | **`npipe`（Windows，M1 首期：一次性命名管道 + nonce + SID DACL + 单实例 + PID 核对；备选为 `tcp-token`，即经标准输入传入的一次性令牌）和 `fd`（POSIX socketpair + `pass_fds`）模式下没有凭据**，身份在启动子进程时即已绑定；`unix`（仅 POSIX）模式依靠按策略分配的 UID + `SO_PEERCRED` | 每个策略一张 mTLS 证书；是否叠加 HMAC 按威胁模型决定 |
| **S3-admin** | 运维凭据：L2 管理端点的 admin 角色令牌（pause/resume/freeze/**unfreeze**、barrier close、strat deploy/switch、批准 Web 发起的开门请求）；Gateway 运维 pause 权限（独立主体，不与 L2 admin 共用口令或接口） | `qp-ops` 组成员（允许的角色集为 {`viewer`, `admin`}），按人、按端点分别签发 `S3-admin@<user>#exec` 与 `S3-admin@<user>#data`（互不相同，不得复用），存放在该运维人员个人标准用户的 DPAPI 中；本机 `qp admin`/`qp down` CLI 使用（**绝不**交给 `qp-web`） | 与其他 S3 **共用同一个管理端点**。Windows（M1 首期）上**只用** Win32 `CreateNamedPipeW` 命名管道（SID DACL + 拒绝远程 + `GetNamedPipeClientProcessId` → 进程令牌 SID 映射）+ 令牌，**不提供 TCP 备选**。POSIX 上 `admin.sock` 属组 `qp-ops`、权限 0660，按 `SO_PEERCRED` uid 白名单映射为 `admin` 角色，**同时**校验 admin 令牌（02 §6.6） | 同左 + 审计；跨机管理属于 M3，单独设计（mTLS + 令牌） |
| **S3-freeze** | `monitor` 角色令牌（`S3-freeze@qp-monitor#exec`（只对 L2 端点有效））：调用 `ExecControlPort.freeze`，读取 `LedgerReadPort` 和 `AdminReadPort` 的 `monitor` 白名单指标（02 §6.6）；**不能**解冻、不能暂停或恢复、不能下单，也**不**借用 `viewer` 角色 | qp-monitor（`NT SERVICE\qp-monitor-<group>`，允许的角色集只有 {`monitor`}） | 同一个管理端点，`role_req=monitor`，**同时**校验本主体在该角色下的令牌；Windows 与 POSIX 的建管方式同上，管理端点**不提供 TCP 备选**（02 §6.6） | 跨机监控属于 M3，单独设计（mTLS + 令牌） |
| **S3-read** | `viewer` 角色令牌：读取按角色裁剪的 `LedgerReadPort` + `AdminReadPort`，没有任何写或冻结权限。按主体分别签发：`S3-read@<user>#exec`、`S3-read@<user>#data`、（M2）`S3-read@qp-web#exec`、`S3-read@qp-web#data`，按端点 × 主体分别签发，互不相同 | `qp-ops`/`qp-viewers` 组成员（`qp admin status`、`qp status`）；M2 的 `qp-web` 只读连接 | 同一个管理端点，`role_req=viewer`，主体必须在允许集合中 | M3：mTLS + 令牌 |
| **S3-web**（M2） | `operator` 角色令牌：viewer 的全部权限，加上**关门类**操作（`freeze`/`pause`/`withdraw`/`terminate`）、切换到**已部署**的代次、提交开门**请求**；**不能**执行 `unfreeze`/`barrier close`/`resume`/`deploy` | `qp-web`（`NT SERVICE\qp-web-<group>`，允许的角色集为 {`viewer`, `operator`}；唯一持有者） | 同一个管理端点（或 M2 可选的 Web 专用管道，02 §6.6），`role_req=operator` | M3：mTLS（证书承载角色上限）+ 令牌挑战应答 |

Gateway 侧按最小权限配置：
- `qpx`：`allowed_accounts` = 本组物理账户；`can_trade: true`；`cancel_on_disconnect: true`；`duplicate_session: reject`；可用时启用 `allowed_ips` 或证书指纹钉扎。
- `qpd`：`can_trade: false`，`allow_download: true`；因为 `allowed_accounts` 不能为空，只给它一个账户。
- `qpm`：`can_trade: false`，`observe_all: true`。

### 6.2 存储与加载

- 任何仓库（本仓、qmt-gateway、部署配置仓）里**只能出现 `secret://<name>` 引用**。CI 只使用合成账户和临时口令。
- `SecretResolver`（由 qp_cli 实现）的后端：
  - **Windows（M1 首期，兼容家庭版）**：使用**经典 DPAPI 用户作用域**（`CryptProtectData`/`CryptUnprotectData`，附加熵值 `qp/<group>/<svc>/<name>`）。密文文件放在 `C:\ProgramData\qp\<group>\secrets\<svc>\<name>.dpapi`，禁用继承，ACL 只允许 SYSTEM 和对应服务 SID 读取。
    - **不使用 DPAPI-NG**：它的 `SID=`/`SDDL=` 保护描述符需要 AD 域，单机家庭版不可用。
    - **不使用机器作用域 DPAPI**：本机任何进程都能解密，只能作为降级方案，并须在部署清单中声明。
  - **POSIX**：`/etc/qp/secrets/<name>`（权限 0400，属主为对应服务用户），或 systemd `LoadCredential=`。
  - **禁止使用环境变量传递秘钥**，也**禁止**使用命令行参数（包括 SCM 的 ImagePath 和启动参数）或 SCM 的服务 `Environment` 值传递秘钥：在 POSIX 上，同一 uid 可以读到 `/proc/<pid>/environ`；在 Windows 上，同一账户可以读到进程环境块，管理员可以读服务注册表。
- **Windows 秘钥投放（provision）**：用户作用域的 DPAPI 只能由**服务自己的 `NT SERVICE\*` 身份**加密，管理员无法替它加密。因此投放流程为：
  1. 运维执行 `qp svc provision <svc> <name>`（需要 UAC 提权），从交互式隐藏输入读取明文，写入一次性投放文件 `secrets\<svc>\incoming\<name>.once`。该文件的 ACL 只允许 SYSTEM、Administrators 和对应服务 SID。
  2. 以 `StartServiceW(svc, ["provision"])` 启动服务。服务在 provision 模式下**不进入业务**：以自身身份 `CryptProtectData`，写出 `.dpapi` 文件，覆写并删除投放文件，报告 `SERVICE_STOPPED`（退出码 0）后退出。

  重装系统、删除服务 profile 或修改服务名之后，都必须重新投放；秘钥原件由运维保存在离线保险库。运维人员的 S3-admin 存放在其个人标准用户的 DPAPI 用户作用域中，`qp admin`/`qp down` 在该账户下运行时解密。
- 秘钥只在 Port 构造时进入内存（SDK 会立即派生密钥并丢弃原口令的引用）；`repr`、日志、Journal、指标、崩溃转储中都必须脱敏。
- **按子命令、按数据源解析**：每个子命令只能解析属于自己的秘钥前缀。`qp l2 run` 只能解析 `secret://qp/exec/…`（其中管理端点的 HMAC 密钥只读 `secret://qp/exec/admin_hmac_k`）；`qp data run` 只能解析 `secret://qp/data/qpd`、**已启用数据源**对应的 `secret://qp/data/source/<name>`，以及 qp-data 管理端点**自己的** HMAC 密钥 `secret://qp/data/admin_hmac_k`；`qp monitor run` 只能解析 `secret://qp/mon/…` 和 S3-freeze 令牌；`qp web run`（M2）只能解析 `secret://qp/web/…`（S3-read/S3-web 令牌、Web 会话签名密钥、可选的 TLS 证书与私钥），**绝不**解析 `qp/exec`、`qp/data`、`qp/mon` 以及 S3-admin、S3-freeze。这一限制同时靠文件属主和权限（Windows 上为文件 ACL）落实：各服务账户只能读自己的目录。
- **每个管理端点各自保存本端的 HMAC 校验密钥，不保存令牌原文**：按端点 × 主体 × 角色保存 `K = HMAC-SHA256(token, "qp-admin/1|key" ‖ endpoint_id ‖ principal ‖ role)`；挑战派生规则、跨端点拒绝负例与黄金向量见 02 §6.6。
  - L2 端点（`exec/<group>`）**只**读 `secret://qp/exec/admin_hmac_k`（按 `<principal>/<role>` 分条目），只有 `NT SERVICE\qp-l2-<group>` 能解密；
  - qp-data 端点（`data/<group>`）**只**读 `secret://qp/data/admin_hmac_k`，只有 `NT SERVICE\qp-data-<group>` 能解密；
  - 两个端点的令牌**分别签发、分别投放**（`qp svc provision qp-l2-<group> …` 与 `qp svc provision qp-data-<group> …`），派生时绑定了 `endpoint_id`，所以 `K_data ≠ K_exec`。**禁止**两端共享或复制 `K`，也禁止复用同一枚 S3-admin 令牌。
  - `K` 对 `qp-admin/1` 而言是**等效凭据**，按 S3 同等级保护：DPAPI 用户作用域，**每个端点只由它自己的服务 SID 解密**。L2 的 `secret://qp/exec/admin_hmac_k` 只有 `NT SERVICE\qp-l2-<group>` 能读取和解密；qp-data 的 `secret://qp/data/admin_hmac_k` 只有 `NT SERVICE\qp-data-<group>` 能读取和解密。两个目录的 ACL 互不交叉。
  - qp-monitor 在 qp-data 管理端点上的角色集为空，**不访问** `data/<group>` 管理管道，也不持有任何 `#data` 令牌；数据源健康只经 `DataFeed.on_status` 与既有的只读观测链获取（02 §6.6）。
  - **不得**用裸 `SHA-256(token)` 作为校验材料：服务端必须能计算 HMAC 应答，裸摘要做不到，协议也就无法互操作。不得为了兼容而降低校验强度。
  - 各 S3 令牌之间、以及它们与 L0 的 `QGW_WEB_TOKEN`、Agent 令牌、Gateway 口令之间，都必须两两不同。这项检查由投放工具在内存中完成，不落盘明文。
- S1-data 中各数据源的令牌，**只**注入对应数据源适配器的构造函数（例如 TickFlow 令牌只交给 `qp_data.sources.tickflow`），不交给 SourceRouter 或其他适配器。配置导出、诊断输出、日志、`DataFeed`/IPC 消息中，一律不得回显或下发任何令牌。

### 6.3 进程隔离与两级进程托管（本机）

**平台口径**：M1 首期生产平台为 **Windows**（§1.3），下面的 Windows 方案就是 M1 的**标准隔离基线**，不是次等方案。POSIX/Linux 方案保留为跨平台兼容能力。两套方案的验收口径相同，都以 G4 + 现场验收为准：
- 策略进程无法建立任何网络连接；
- 策略进程无法打开管理端点；
- 策略进程读不到其他策略或其他服务的秘钥与数据。

**运行身份**：L2、qp-data、qp-monitor（以及 M2 的 qp-web）各自使用独立的服务身份。
- **Windows**：每个服务一个**虚拟服务账户** `NT SERVICE\qp-<svc>-<group>`（例如 `NT SERVICE\qp-l2-<group>`），随 SCM 注册服务时自动生成。
  - 它没有口令，不会多出一类秘钥；SCM 隐式授予“作为服务登录”权限，家庭版不需要 `secpol.msc`/`lusrmgr.msc`。
  - 它的服务 SID 等于 `S-1-5-80-SHA1(大写服务名)`，可以确定性地计算出来，直接写入管道 SDDL 和文件 ACL。服务名带上 `<group>`，同机多个执行组的身份天然隔离。
  - 运维人员使用本地标准用户，加入本地组 `qp-ops`，用 `net localgroup qp-ops <user> /add` 管理，家庭版可用。只读人员可以加入可选的本地组 `qp-viewers`（只有 `viewer` 角色，没有任何 SCM 服务控制权）。
  - 大 QMT 与 L0 Agent 运行在交互桌面的标准账户下（例如 `qmt-desk`），这个账户**不**加入 `qp-ops`。
- **POSIX**：独立的系统用户。
- **策略进程**按策略隔离：Windows 上每个策略一个 AppContainer，POSIX 上每个策略一个 UID。多个策略共用同一个 AppContainer/账户/UID，就无法实现策略之间的隔离，只能当作降级模式，并须在部署清单中声明。

**Windows（M1 首期）**：
- **传输**：qp-link/1、`DataFeed`、L2 管理端点统一采用 Win32 `CreateNamedPipeW` 作为首选主传输，参照 qmt-gateway `transport/npipe_win.py` 的底层建管方式：
  - 建管参数：`FILE_FLAG_OVERLAPPED`（重叠 I/O，用自己的 IOCP 接入事件循环）+ SDDL 生成的 SID DACL + `FILE_FLAG_FIRST_PIPE_INSTANCE` + 严格的实例上限 + `PIPE_REJECT_REMOTE_CLIENTS`。
  - 连接后核对：用 `GetNamedPipeClientProcessId` 取得对端 PID，再核对对端的服务账户 SID/令牌（AppContainer 进程核对其 AppContainer SID）。qp-link 场景下，这个 PID 必须等于 L2 自己 `CreateProcess` 得到的子进程 PID；L2 在核对期间一直持有子进程句柄，不存在 PID 复用窗口。管理端点场景下，经 `OpenProcess` → `OpenProcessToken` 取令牌 SID，并核对进程创建时间，防止 PID 复用。
  - **客户端权限**：DACL 中给客户端主体的 ACE 只含 `FILE_READ_DATA | FILE_WRITE_DATA | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE`，**不含** `FILE_CREATE_PIPE_INSTANCE`（对管道而言等于 `FILE_APPEND_DATA`，包含在 `GENERIC_WRITE` 中），只有服务端自身的 SID 能建实例。这一规则适用于 qp-link、`DataFeed`、L2 管理管道和 qp-data 管理管道。
  - **管理管道双向认证**（L2 与 qp-data）：客户端在发出任何令牌派生值之前，先用 `GetNamedPipeServerProcessId` → 令牌 SID 核对服务端是预期的服务 SID 且位于会话 0，再校验握手中的 `server_mac`（02 §6.6）；真服务端在名字已被占用时拒绝启动。
  - **以连接自身的 OS 令牌认定客户端**：严格按 02 §6.6 的 Win32 时序执行：先**有界读取首帧**（只解码，不信任、不执行其中的声明）→ 立即 `ImpersonateNamedPipeClient` → `OpenThreadToken` 取得并核验**这条连接**的客户端令牌 → 立即 `RevertToSelf()`；之后才用令牌得到的主体去核对 `hello` 中的 `endpoint_id` 和 `role_req`。`ImpersonateNamedPipeClient` 绑定的是最后一条读到的消息，所以不能在读首帧之前调用。客户端以 `SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION` 打开管道，句柄不可继承。PID 和进程创建时间只作辅助补强。握手之后的每个请求都带连接绑定的 `req_mac` 与严格递增的 `req_seq`，用来对抗句柄转交与重放（02 §6.6）。
  - 不使用 asyncio 的 `start_serving_pipe`（默认 ACL、预建多实例），也不使用 `os.pipe()`（不支持重叠 I/O）。
  - 回环 TCP 备选（`tcp-token`：一次性令牌经子进程标准输入传入，读完即关闭；再加 PID 核对）**只**允许用于 qp-link 和 `DataFeed`（02 §7.2）。**L2 管理端点不提供 TCP 备选**。
- **L3 策略隔离（首选）**：**Job Object + 无网络能力的 AppContainer**。
  - Job Object：开启 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，并限制活动进程数、进程内存、作业内存（可选 CPU 速率）。L2 在**创建子进程时原子加入 Job**：`CreateProcess` + `STARTUPINFOEX`，以 `PROC_THREAD_ATTRIBUTE_JOB_LIST` 指定该策略的 Job，或采用其他能证明整个窗口内都成立的等效方案（02 §7.2）。约束：Job 句柄不可继承；Job 不设 breakaway（`JOB_OBJECT_LIMIT_BREAKAWAY_OK`/`SILENT_BREAKAWAY_OK`）；创建或入 Job 任一步失败，进程**绝不运行**。**不再使用**“先 `CREATE_SUSPENDED`、再 `AssignProcessToJobObject`、最后恢复”的做法：L2 若在创建与入 Job 之间崩溃，挂起的子进程不属于任何 Job，无法被回收。目标版本不支持原子入 Job 时不得派生 L3。L2 无论正常退出还是崩溃，Job 句柄都会关闭，策略进程及其孙进程随之被回收。
  - AppContainer：不授予 `internetClient`、`internetClientServer`、`privateNetworkClientServer` 能力，策略进程因此没有网络访问能力。也不需要为每个策略开设本地用户并保管其口令。
  - 命名管道的 SDDL 必须为该策略的 AppContainer SID 授予访问权，并带上允许低完整性级别访问的强制标签（如 `S:(ML;;NW;;;LW)`），否则 AppContainer 进程无法连接。但这两项**不足以单独保证**会话 0 的服务管道对 AppContainer 可达：必须在目标版本实测**实际的**业务管道命名空间（G4）。实测不通过时，该环境只能只读运行或离线仿真，**绝不**开放 AppContainer 回环豁免作为替代。
  - 其他约束：
    - 句柄继承只走白名单（`PROC_THREAD_ATTRIBUTE_HANDLE_LIST`）；
    - 只传白名单内的环境变量；
    - 工作目录 ACL 设为只读，只允许读取 `ctx.files` 声明过的只读数据目录。
  - 可选的纵深防御：为策略宿主配置 Windows 防火墙出站阻断规则。
  - **可选替代**：每个策略一个低权限本地账户 + 防火墙出站阻断。这需要 L2 以 `CreateProcessAsUser` 派生，要求持有该账户的令牌或口令，会多出一类需要保管的秘钥，所以不作为首选。
- **OS 监督器：Windows 原生 SCM + 平台内置的 ctypes 服务宿主 `qp_cli.winsvc`**。
  - **宿主本身**：直接调用系统 `advapi32.dll` 的 `StartServiceCtrlDispatcherW`、`RegisterServiceCtrlHandlerExW`、`SetServiceStatus`，只依赖标准库。**零第三方二进制，不使用 `pywin32`**；禁止使用任何第三方服务包装器或外部守护程序。
  - **控制处理**：控制处理器运行在 SCM 线程上，只用 `loop.call_soon_threadsafe` 把控制事件投递到 asyncio 事件循环，**自己不做任何决定**。L2 的 STOP 必须在 Actor 串行路径中复核后才生效，见下文“计划停止 L2”。用户自定义控制码（128–255）一律忽略。
  - **状态报告**：
    - 启动期间报告 `START_PENDING`，并带上递增的 checkpoint 与 wait hint；
    - 拿到 `<exec_db>.lock`、通过身份核验、管道开始监听之后，才报告 `RUNNING`。`RUNNING` 只表示进程就绪，**不等于** `l2_state=READY`。
  - **安装与秘钥投放**：服务注册和秘钥投放由 `qp svc install` / `qp svc provision` 完成，通过 ctypes 调用 `CreateServiceW`/`ChangeServiceConfig2W`，需要一次 UAC 提权。
  - **日志出口**：服务没有控制台。服务 bootstrap 在最早期完成两项重定向：**stdout → `NUL`**；**stderr → 一个受限、独立、持久化的崩溃日志文件句柄**（crash sink，stderr 不得使用 `NUL`）。这与 04 §6.3 和 05 §1 完全一致。只有 stderr 和 `faulthandler` 写入 crash sink；依赖库或原生扩展向 stdout 写的内容一律丢弃。crash sink 为 `C:\ProgramData\qp\<group>\logs\<svc>\crash.log`，按大小轮换并保留最近若干份，只有该服务 SID 可写，`qp-ops` 只读。bootstrap 以这个句柄调用 `faulthandler.enable`，使解释器级的早期崩溃和未捕获异常的回溯也能留下记录；crash sink 专供 `faulthandler` 与早期崩溃回溯写入，与下面的结构化轮转日志**分离**，不承载业务日志。G4 ⑩ 分别验收三点：普通 stderr 输出落入 crash sink；崩溃回溯落入 crash sink；依赖或原生扩展的 stdout 输出被路由到 `NUL`、不进入 crash sink（不能用 `T20` lint 代替这项路由行为的验证）。业务日志统一用进程内的 `WinSafeRotatingFileHandler`：按日 + 50 MiB 轮转；文件被查看器或扫描锁住时切换到新分片，不中断业务；写入走有界队列和独立线程，**绝不阻塞 Actor**，队列满时丢弃低级别日志并计数；内容在构造时就已脱敏。磁盘写满或锁冲突只影响日志，不影响交易判断；SQLite WAL 或游标写入失败则按 04 §1 fail-closed。G4 第⑩项覆盖这些场景。
  - **SCM 服务对象 ACL**（服务的安全描述符，由 `qp svc install` 写入）：
    - SYSTEM 和 Administrators：完全控制。
    - `qp-ops`（运维）：`SERVICE_QUERY_CONFIG | SERVICE_QUERY_STATUS | SERVICE_INTERROGATE | SERVICE_ENUMERATE_DEPENDENTS | READ_CONTROL | SERVICE_START | SERVICE_STOP`。
    - 可选的 `qp-viewers`：只有 `SERVICE_QUERY_STATUS`。
    - `viewer` 角色的使用者、`NT SERVICE\qp-web-<group>`、`NT SERVICE\qp-monitor-<group>`：**没有任何服务控制权**；去掉默认安全描述符中授予交互用户和服务登录用户的 `SERVICE_USER_DEFINED_CONTROL` 等权限。
    - 不得为了让脚本跑通而把整个组加入 Administrators。L2 的 STOP 即使由有权主体发出，也仍然受下文 `DRAINED` 门控和 Actor 复核的约束。
  - **薄壳**：`deploy/windows/` 只放调用 `qp up` / `qp down` / `qp status` / `qp logs` 的薄壳和安装说明。`qp status`、`qp logs` 只读，**不启停**任何服务，也不触发强停。
- **基础解释器规则（必须遵守）**：
  - Windows venv 中的 `Scripts\python.exe` 是 `venvlauncher` **重定向器**，它会把基础解释器作为子进程再启动一次。用它作为 SCM 服务映像时，真正调用 dispatcher 的是子进程，于是报 1063/1053；用它派生 L3 时，`GetNamedPipeClientProcessId` 看到的是孙进程，PID 核对失效。console script 的 trampoline exe 也有同样的问题，而且是未签名的二进制。
  - 因此，**SCM 服务映像和 L3 子进程一律使用 PSF 签名的基础解释器 `python.exe -I -S` + bootstrap 脚本**。基础解释器按所有用户安装在 `C:\Program Files\Python312\`。
  - **`-S` 是必须的**：`-I` 只隔离用户 site 和 `PYTHON*` 环境变量，**不会**阻止基础安装自身的 `site` 初始化，于是基础 `site-packages` 中的 `.pth`、`sitecustomize`、`usercustomize` 会在 bootstrap 核验之前执行。`-S` 关闭这一步；之后显式 `import site` 也不会触发 `site.main()`。
  - **bootstrap 的顺序**：
    1. 只用标准库，核对 `sys.path` 中的每一项都是部署方锁定的绝对路径（基础安装的标准库、`DLLs`），且目录 ACL 只有管理员可写；
    2. 按安装时登记的清单，核对目标 venv 中全部 `.pth` 文件和本地扩展的 SHA-256；
    3. 全部通过后，才显式调用 `site.addsitedir` 挂载目标 venv 的 `site-packages`。

    任何一步失败都按 B5 拒绝启动。
  - **bootstrap 只加载部署方锁定的路径**：服务只能加载 `venv-qp`（或 M2 的 `venv-web`）。`qp svc install` 登记该 venv 中全部 `.pth` 文件和本地扩展的 SHA-256 清单；bootstrap 按上面的顺序先核对，再调用 `site.addsitedir`，出现未登记或被修改的 `.pth` 就拒绝启动（B5）。服务 bootstrap **绝不**把任何 `venv-strat-*` 加入 `sys.path`。
  - **L3 的加载路径**：L3 已经在 AppContainer + Job 之内，它的 bootstrap 依次加载 `venv-host` 和本策略的 `venv-strat-<strategy_id>`（§4.1）。策略包的 `.pth` 和导入期副作用只会在这个隔离进程中发生。
  - venv 只负责提供依赖，由 `uv sync --locked` 生成。
  - 代码和解释器放在 `C:\Program Files\` 之下：普通用户只读；AppContainer 默认可以读取和执行。
  - 数据放在 `C:\ProgramData\qp\<group>\`：禁用继承，只有对应的服务 SID 可以访问。

**POSIX/Linux（跨平台兼容）**：
- **链路**：L2 用 socketpair + `subprocess.Popen(pass_fds=…)` 启动策略子进程（**`pass_fds` 只在 POSIX 上可用**）。启动时只传白名单内的环境变量，`close_fds=True`、`umask 077`，工作目录只读。
- **数据面**：策略只能使用继承来的 socketpair，以及 qp-data 的**文件路径 UNIX socket**（`/run/qp/<execution_group>/data.sock`；M2 的 ZMQ 用 `ipc://` 路径），**根本触达不到 Gateway 的端点**。
  - `data.sock` 的父目录要给策略所属组开放 traversal 权限；`data.sock` 本身只允许读取数据，不接受任何控制命令。
  - 推荐用 systemd 加固策略进程：`NoNewPrivileges=yes`、`ProtectSystem=strict`、`PrivateNetwork=yes`。`PrivateNetwork` 会让策略进入独立的网络命名空间，无法连接宿主机的回环地址，也无法使用抽象命名空间 socket，因此数据面**不得**使用 `tcp://127.0.0.1`（02 §7.1）。
- **特权派生器**：
  - 由 L2 `Popen` 派生的子进程会继承 L2 的 UID 和网络命名空间。L2 自己必须能连到 Gateway，不能整体开启 `PrivateNetwork`；而切换 UID 需要 `CAP_SETUID`/`CAP_SETGID`，新建网络命名空间需要 `CAP_SYS_ADMIN`。
  - 因此，在 Linux 上启用“按策略 UID + `PrivateNetwork=yes`”时，L2 必须经由一个**极小的特权派生器**（如 `qp-spawn`）派生 L3。`qp-spawn` 属主 root，单独接受安全评审。它只接受固定 argv（`qp strat host <strategy_id>`），只认 root 所有的 `strategy_id → uid/gid` 白名单，依次执行：`unshare(CLONE_NEWNET)` → `setgroups`/`setresgid`/`setresuid` → `PR_SET_NO_NEW_PRIVS` → `PR_SET_PDEATHSIG(SIGKILL)` → 继承 L2 传入的 socketpair fd → `exec`。
  - 持有 S1-exec 的 L2 **不得**常驻任何特权能力。
- **UDS 模式**（`unix`，仅 POSIX）：套接字父目录必须给策略所属的组开放 traversal（`x`）权限；不能照搬“目录 0700 + 套接字 0660”的组合，否则不同 UID 的策略无法连接。
- **OS 监督器**：systemd，模板放在 `deploy/systemd/`。

**L2 管理端点**（02 §6.6）：
- **Windows（M1 首期）**：只用 Win32 `CreateNamedPipeW`，**不提供 TCP 备选**。
  - DACL：只有 `NT SERVICE\qp-l2-<group>` 持有建实例权；客户端主体为 `NT SERVICE\qp-monitor-<group>`、（M2）`NT SERVICE\qp-web-<group>`、本地组 `qp-ops`（以及可选的 `qp-viewers`），它们没有 `FILE_CREATE_PIPE_INSTANCE`；拒绝远程。
  - 鉴权：服务端用**连接自身的客户端令牌**确定主体（PID → 进程令牌只作补强），再按该端点上“身份 → 允许的角色集”校验 `role_req`，并逐角色校验本端点的令牌；握手后每个请求都校验 `req_mac`/`req_seq`（02 §6.6）。
  - 客户端反向核对服务端的 OS 身份和 `server_mac`。
- **POSIX**：`/run/qp/<execution_group>/admin.sock` 属主 `qp-exec`，属组 `qp-ops`，权限 0660；父目录 0750，属组同为 `qp-ops`。L2 对每个连接按 `SO_PEERCRED` 取得 uid，按“身份 → 允许的角色集”校验 `role_req`，并逐角色校验令牌；客户端用 `SO_PEERCRED` 反向核对服务端 uid 是 `qp-exec`，并校验 `server_mac`（02 §6.6）。
- 两个平台都一样：OS 身份不在白名单，或者令牌不符，就断开连接。POSIX 的属组和 Windows 的 DACL 只是“能不能打开端点”这一层的通行权，**不能**代替逐连接的角色校验。

**两级进程托管**：
- **第一级：OS 监督器托管平台的顶层服务**：M1 为 3 个，M2 可以再增加 1 个；L0 的生命周期是外部的、独立的。
  - `qmt-gateway`（L0）：独立仓库、独立 venv、独立运维。**平台不启停 L0**，`qp up`/`qp down` 只读检查它的健康状态。L0 自身部署方式的演进（包括迁出第三方服务包装器）属于 L0 仓库的后续事项，**不是本平台 M1 的强制前提**。
  - `qp l2 run`（L2）、`qp data run`、`qp monitor run`；M2 可选增设 `qp web run`。
- **服务间只使用弱启动顺序依赖**：
  - Windows：由 `qp up` 按 qp-data → L2 → qp-monitor 的顺序启动，并等待各自就绪。**不使用** SCM `DependOnService` 把 qp-data 与 L2 绑定，因为它会让停止或重启依赖方时牵连被依赖方。
  - POSIX：只用 `After=` + `Wants=`，**禁止** `Requires=`/`BindsTo=`/`PartOf=`。
  - **禁止因为 qp-data 重启而连带重启 L2**。L2 在设计上能容忍 qp-data 或 Gateway 暂时缺席：参考源不可用时，相关标的 `REF_UNAVAILABLE`；会话离开 LIVE 时，账户关门。
- **SCM 启动类型与失败动作**：
  - **L2：M1 首发采用保守策略**。
    - 启动类型为 `SERVICE_DEMAND_START`，由 `qp up` 显式拉起，**不随开机静默自动恢复交易**。
    - 失败动作**显式受限**：默认不配置自动重启，崩溃后发出告警，由运维用 `qp up` 显式拉起。部署清单显式启用时，最多 1 次带退避的重启（`reset=86400`）。
    - **任何重启都先进入恢复屏障**（`RECOVERING`，02 §7.6、00 §8 A3），绝不自动续跑旧目标。
  - qp-data、qp-monitor（以及 qp-web）为自动启动，带退避和次数上限的重启（例如 5s/30s/120s）。
  - **失败动作数组必须以 `SC_ACTION_NONE` 结尾**：SCM 在超出数组长度后会一直重复最后一个动作，最后一项若是 `SC_ACTION_RESTART`，重启就没有上限。L2 启用可选重启时，数组为 `[RESTART(退避), NONE]`。
  - **应急隔离**：把失败动作改成“无”并不能取消一个已经排队的延迟重启。所以应急强杀 L2 之前，`qp` 要依次执行：把启动类型改为 `SERVICE_DISABLED`、把失败动作改为全 `NONE`、强杀进程、确认没有复活、写审计。如果 L2 在强杀前仍可达，先经 `shutdown_prepare` 持久化 `kind=SHUTDOWN` 暂停，或由应急流程持久化 `kind=EMERGENCY` 暂停；如果已经失联，则依赖 `clean_shutdown=0` 时的冷启动关门（02 §6.6）。
    - **`qp up` 只做 `START`，绝不修改 SCM 配置**（它只使用 `qp-ops` 具备的 `SERVICE_START` 权限）。发现服务处于 `SERVICE_DISABLED` 时**直接拒绝启动**，并提示走修复流程。
    - **解除隔离、恢复 SCM 配置**是单独的命令 `qp svc repair`：
      - 需要 UAC 提权（Administrators），并写入审计；
      - 只有同时满足以下条件才执行：已确认所有排队的重启动作都已失效（自强杀起已等待超过失败动作的最大延迟，并在 SCM 事件日志中确认没有待执行的启动尝试，或者尝试已因 DISABLED 失败）；L2 进程不在运行；交易仍保持暂停（持久化的暂停，或冷启动关门）；
      - 它只恢复启动类型（`DEMAND_START`）和失败动作，**不启动服务**。启动仍由 `qp up` 完成，L2 起来后先进入恢复屏障，暂停照旧有效。
    - 不得为了让 `qp up` 能改配置而给 `qp-ops` 提权。G4 第⑦项实测 reset 周期、冷启动后的配置、已排队重启的隔离、`qp up` 遇到 DISABLED 时拒启，以及 `qp svc repair` 的前置条件。
  - 所有服务都设置 `fFailureActionsOnNonCrashFailures=FALSE`，并遵守下面的退出码约定：
    - **普通崩溃**：未预期异常、事件循环崩溃时，直接 `os._exit(非零)`，**不报告** `SERVICE_STOPPED`，由 SCM 视为崩溃，按上面受限的失败动作处理；
    - **B5 致命错**（锁冲突、DB 损坏、与游标或身份错配、配置非法、秘钥缺失；00 §8 B5）：报告 `SERVICE_STOPPED`，`dwWin32ExitCode=ERROR_SERVICE_SPECIFIC_ERROR`，并带服务专用退出码，因此**绝不重启**，SCM 系统事件会记录原因；
    - POSIX 上用 systemd 的 `RestartPreventExitStatus=` 实现同样的效果。
  - 同机单写者由 04 §1 的生命周期锁 `<exec_db>.lock` 保证。监督器和编排程序**不得**删除或替换这把锁，也不得以“陈旧锁”为由绕过它。
  - 不允许“先拉起新实例再停旧实例”，也不允许多个重启源（例如额外的 watchdog）并存。
- **计划停止 L2 必须先走强停编排，不得裸杀或裸停**。
  - **Windows 在 SCM 层强制执行这一点**：L2 收敛到 `DRAINED` 之前，`dwControlsAccepted` **不包含 `SERVICE_ACCEPT_STOP`**，裸 `sc stop` 会被 SCM 拒绝（`ERROR_INVALID_SERVICE_CONTROL`，1052）。
  - 安全停机 `qp down`（经管理端点，使用 S3-admin）的步骤：
    1. 以 `admin` 身份调用 `shutdown_prepare`（只有 admin 能调用，**不能**用普通的 `pause` 代替），它持久化一条 `kind=SHUTDOWN` 的 `GLOBAL` 暂停，并撤销本身份已知的挂单；
    2. 对本身份已知的非终态委托，逐单发 P0 撤单（使用稳定的 `cancel_key`）；
    3. 在静默期内两次完整扫描委托和成交，确认 BROKER 实证终态，且没有 `UNKNOWN`、未齐成交或迟到成交（04 §6.3、00 §8 E2）；
    4. L2 在同一事务中递增 `exec_meta.drain_ver`、写入一条 `ISSUED` 状态的 `stop_intents`（含 `ticket_sha256`），并置 `exec_meta.l2_lifecycle_state=DRAINED`；然后把不可变的停机票据 `(stop_intent_id, boot_seq, scope_key, drain_ver, ticket_sha256, expires_us)` 原子发布给控制处理器，开放 `SERVICE_ACCEPT_STOP`。之后任何新的 `BrokerFact`（含迟到成交）、会话或连接实例变化、`resume`、新目标或写管理操作，都会让 `drain_ver` 加一，原意图转为 `REJECTED`，`l2_lifecycle_state` 回到 `RUNNING`，并撤回 STOP 资格；**达到** `expires_us`（`now_us >= expires_us`）仍未消费的意图转为 `EXPIRED`，并回到 `RUNNING`（02 §6.6）。回到 `RUNNING` 时，同一事务中撤销所有 `ISSUED`，`RUNNING` 与 `ISSUED` 永不共存；
    5. `qp down` 发出 STOP。**STOP 入队后，L2 不得凭旧的 `DRAINED` 状态直接停机**：SCM 回调把 STOP **连同当时已发布的原停机票据**一起投递进 Actor 串行路径。Actor 核对这张原票据与当前持久状态完全一致：当前 `exec_meta.l2_lifecycle_state == 'DRAINED'`，`stop_intents` 中对应行仍为 `ISSUED`，严格 `now_us < expires_us`，`boot_seq`、`scope_key`、`ticket_sha256` 一致且 `drain_ver == exec_meta.drain_ver`，并且没有非终态委托。**严禁**借用投递之后才生成的新资格。复核失败时分两种情况处理（与 02 §6.6 的两个分支一致）：
       - **原票据仍是当前的 `ISSUED`**，只是复核失败（例如仍有非终态委托，或者刚好到期）：在同一事务中把这张票据置为 `REJECTED`（到期则为 `EXPIRED`），回到 `RUNNING`，撤回 `SERVICE_ACCEPT_STOP`，告警，退回收敛。**只有这种情况**才回退生命周期。
       - **原票据已失效**（旧事件，票据已经 `REJECTED`/`EXPIRED` 或 `drain_ver` 失配）：**只拒绝这一次旧 STOP** 并告警；必须保留新签发的 `ISSUED`、`DRAINED` 状态和 `SERVICE_ACCEPT_STOP` 不变。

       复核通过后，先在同一事务中把该意图置为 `CONSUMED`，并把 `exec_meta.l2_lifecycle_state` 置为关闭态 `STOPPING`，拒绝并发的 `resume`、`approve` 和过期请求；然后才报告 `STOP_PENDING`（02 §6.6）；
    6. L2 关闭全部连接和任务后，在释放锁之前，最后一个事务写入 `clean_shutdown='1'`、`l2_lifecycle_state=STOPPED_CLEAN`；`qp down` 核验进程树已退出（Job 关闭时，L3 随之被回收），`<exec_db>.lock` 已释放。

    L2 每次启动，都按 **02 §6.6 的“冷启动恢复转移表”**（与 04 §6.3 的冷启动规则是同一份）处理：
    - **正常停机**（`STOPPED_CLEAN` 且 `clean_shutdown='1'`）：保留全部既有 `ACTIVE` 暂停，按原有恢复规则决定是否进入屏障；
    - **停机途中中断**（`STOPPING` 且 `clean_shutdown='0'`）：保留全部既有 `ACTIVE` 暂停（含 `EMERGENCY`），缺少 `ACTIVE` 的全局 `SHUTDOWN` 暂停时补记一条；所有账户进入 `MANUAL_HOLD` 恢复屏障，并写审计事务；
    - **其余所有组合**（未清洁退出及一切异常组合）：保留全部既有 `ACTIVE` 暂停，缺少 `ACTIVE` 的全局 `EMERGENCY` 暂停时补记一条；所有账户进入 `MANUAL_HOLD` 恢复屏障，并写审计事务。

    三种情况都把旧 `boot_seq` 残留的 `ISSUED` 置为 `EXPIRED`，并原子重置 `exec_meta`（新 `boot_seq`、`drain_ver='0'`、`clean_shutdown='0'`、`l2_lifecycle_state=RUNNING`）。无法依赖已失效的 L2 补写关机态，所以非正常停机默认冷启动关门。

    `kind=SHUTDOWN` 暂停（计划停机或关机后的待核验态）是**持久化的**，L2 重启后在接受任何请求之前恢复。`RECOVERING` 完成和 `qp up` 都**不会**顺带解除它，只能由 `admin` 附上停机核验记录，执行 `resume{pause_id, pause_ver}`。

    POSIX 上没有等价的 SCM 门控，由 `qp down` 编排、运维纪律和审计来保证。
  - **系统关机**：L2 注册 `SERVICE_ACCEPT_PRESHUTDOWN`（通过 `SERVICE_CONFIG_PRESHUTDOWN_INFO` 设置有界超时），收到后**尽力关门**：先持久化 `kind=SHUTDOWN` 暂停，再对已知非终态委托发 P0 撤单，记录“关机时未收敛”的审计与告警。超时预算内没有收敛，或整机不可用，就转**独立柜台路径**（值守人员在券商终端核对并撤单）。系统重启时，交互会话中的 QMT 可能先被结束，所以 PRESHUTDOWN 不能保证收敛。真正的防线是交易时段不重启：设置 Windows Update 活动时间，并对“待重启”标志告警。
  - 未收敛时，`qp down` 中止并告警，不提供跳过收敛的开关。确实需要强制结束进程时，按上文的“应急隔离”执行，并经 Gateway 运维 pause 或柜台值守兜底，记录审计。进程退出只表示“系统进程已停止”，交易状态仍待核验。
- **L0 与大 QMT 的协同**：
  - **会话划分**：大 QMT GUI 和 `qmt_agent` 必须运行在 `qmt-desk` 的**交互会话**中，由“登录时”计划任务启动；计划任务只用于拉起交互式 GUI，不承担任何守护职责。平台服务运行在会话 0。
  - **平台对 L0/QMT 只读**：L2 在 Gateway 或 Agent 缺席时保持关门，不会因此失败退出。
  - **停机顺序**固定为：L2 收敛（`qp down`）→ L0 → QMT。
- **第二级：L2 托管 L3**。M1 的 `npipe`/`fd` 模式下，`qp strat host` **只能由 L2 派生、回收和重启**（02 §7.2、§7.5、§7.6），OS 监督器和 Web 都不得直接启停 L3。运维通过 `qp strat`/`qp admin` 经管理端点发出请求，由 L2 执行。只有 POSIX 的可选 `unix` 模式由外部（如 systemd）启动策略，此时仍受 L2 租约约束，Web 依然不得启停。

**qp-data 的出站网络**：qp-data 是唯一需要访问外部数据源（如 TickFlow）的进程。出站访问按白名单放行，只允许连接已配置的数据源端点和 Gateway；L2、策略进程和 qp-web **不开放**外网访问。

即使策略代码被攻破，也只能在自己 book 的配额内提交目标，无法下单，也读不到其他策略的数据。

### 6.4 可视化与运维面的边界（M1 / M2）

| 阶段 | 提供 | 不提供 |
|---|---|---|
| **M1** | 本机 `qp admin`（`status`/`pause`/`resume`/`freeze`/`unfreeze`/`barrier`）与 `qp strat`（`deploy`/`switch --watch`）CLI，经管理端点执行。只读指标导出：qp-monitor 导出 Prometheus 指标（L2 状态由 qp-monitor 以它自己的 `monitor` 角色读取明确白名单中的指标，02 §6.6），配 Grafana 只读看板与 Alertmanager 告警（模板在 `deploy/grafana/`）。`qp up` / 安全 `qp down`，以及只读的 `qp status` / `qp logs`（Windows 由 SCM 原生服务 + `qp_cli.winsvc` 承载） | 浏览器写控制；网页端通用进程管理；`qp-web` |
| **M2** | 可选包 `qp-web`（§1.2）：独立进程、独立服务身份（虚拟服务账户 `NT SERVICE\qp-web-<group>`）、独立 `venv-web`（不安装 SDK，也不安装 `qp-cli`；用 `qp-web` 自带的入口启动），只持有 `secret://qp/web/*` 下的 S3-read/S3-web。以 `viewer`/`operator` 角色访问管理端点。**能自主关门**（`freeze`/`pause`/`withdraw`/`terminate`），能切换到**已部署**的代次；**不能自主开门**：`barrier close`（仅账户级）和 `unfreeze`（仅标的级）由本机 CLI 持 S3-admin 并附柜台证据批准；`resume` 只解除精确 `(pause_id, pause_ver)` 的暂停，附解除理由或停机核验记录，不写柜台基线（02 §6.6） | 内嵌进 L2；并入 qp-monitor 或 `qp_cli`；持有 S1-*、S3-admin、S3-freeze；托管 L3；控制 OS 服务（不授予 SCM 服务控制权限、sudo、polkit）；直接读取 L2 的 SQLite/WAL 或游标文件 |
| **M3** | 跨机访问：mTLS（证书承载角色上限）+ 令牌挑战应答（02 §6.6） | qp-web 承担单写者栅栏或账户路由 |

- **读路径不得干扰实盘**：qp-web 和指标导出器只读 L2 发布的不可变快照，或者 L2 侧的只读 WAL 连接（02 §6.6）。每个连接有上限，慢消费者直接断开，绝不反压 Actor，也不阻塞 P0/P1 撤单。
- **M2 浏览器写操作的防线**（缺任何一项，Web 写控制就不得启用，qp-web 只能以只读模式运行）。所有能改变交易状态的 HTTP/WebSocket 请求（关门类操作、切换代次、开门请求）都必须同时满足：
  1. **独立的会话授权**：每个运维人员单独账号；会话有效期短；每次写操作都要重新验证身份。浏览器登录凭据与 S3 令牌、主机账户互不相同。
  2. **严格的 Origin 校验**：HTTP 请求和 WebSocket 握手都校验 `Origin`；服务端签发 CSRF 令牌；不接受 GET 写入；默认禁止跨源访问。
  3. **操作绑定**：确认页显示并绑定精确的执行组、账户或标的、暂停或屏障、旧/新代次，以及**预期版本**（`boot_seq`、`pause_ver`、`barrier_state_ver`、`generation`）；确认令牌一次性、限时。服务端按预期版本做条件提交，**陈旧的写入直接拒绝**。
  4. **幂等**：每个写请求都带 `op_id`，按 02 §6.6 的规则绑定主体、角色、动作、范围和参数摘要。

  这些防线只降低误操作和会话劫持的风险，不改变授权上限：qp-web 进程仍然不持有 S3-admin，也无法开门。分配不同的主机名只能解决部分 cookie 隔离问题，不能替代上述各项。
- **诊断不是第二条凭据通道**：导出的内容按字段白名单构造。不导出原始日志或 trace、配置全量、环境变量、进程命令行、原始协议帧和崩溃转储。展示端把策略名、异常原因等非可信文本当作纯文本转义。
- **与 L0 `qmt-gateway-web` 的切分**：
  - 两者**不共享口令、不反向代理、不共享 cookie**，qp-web 只提供外链。同一主机上不同端口的 cookie 是共享的，所以会话令牌应放在 `Authorization` 头里，或者给两者分配不同的主机名。
  - **上线门：生产环境不得存在可访问、有效的 L0 `order_loop` 写路径**（00 §4.2）。L0 Web 的 `order_loop` 以 Workbench 身份对请求中的任意账户真实下单；在基线 `qmt-gateway@28ec12d` 中，构建 Web 时会无条件挂载这条路由。因此，生产环境**不运行**包含这条路由的 L0 Web。
    - 前端不显示、北向 `allowed_accounts`、事后由 monitor 发现，都**不算**满足这道门。
    - 只有将来某个 L0 版本在**服务端**明确拒绝平台账户，并经过独立验收，才能另案讨论放开。
    - 这项验收由独立的 L0 运维交付；平台不启停 L0，只在 `qp up` 中只读检查并记录验收结论。
