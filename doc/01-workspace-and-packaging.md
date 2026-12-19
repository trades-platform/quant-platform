# 01 · Workspace、打包、门禁、秘钥与进程托管

> 本文是**包边界、依赖规则、CI 门禁、环境分装、秘钥存储与进程托管**的唯一口径。领域类型与协议见 02；执行与账本见 03；持久化见 04；数据/对账/仿真见 05；Web 与策略部署流程见 06。

## 1. uv workspace 与 9 个包（8 核心 + `qp-web`）

### 1.1 目录结构

```text
quant-platform/
  pyproject.toml              # 虚拟 workspace 根（无 [project]）；全局 uv / import-linter / ruff / mypy / pytest 配置
  uv.lock                     # 单一锁文件；开发：uv sync --locked --all-packages
  packages/
    qp-contracts/   src/qp_contracts/   # 纯契约：模型、定点数、规则、端口、wire、link、ctl、lifecycle
    qp-exec/        src/qp_exec/        # 执行核心：app、link、ctl、router、actor、algo、reserve、ledger、risk、ref、journal
    qp-broker-qmt/  src/qp_broker_qmt/  # 全仓唯一直接 import qmt_gateway 的包
    qp-broker-sim/  src/qp_broker_sim/  # 同构仿真 BrokerPort
    qp-data/        src/qp_data/        # client、service、sources.<name>、store(M2)
    qp-monitor/     src/qp_monitor/     # 对账器库（M1 装配进 qp-exec 进程内运行；R1 保证只依赖端口）
    qp-strategies/  src/qp_strategies/  # 策略包（发布期打成静态 wheel + 锁文件；内部模块结构待后续设计）
    qp-cli/         src/qp_cli/         # 唯一服务组装根 + CLI（qp）+ host + deploy + winsvc(H2)
    qp-web/         src/qp_web/         # M1 本地可视化与操作台（对等进程，独立入口，不依赖 qp-cli；含入库 static/ 产物）
                    frontend/           # React + TS + Vite 前端源码与 package-lock.json（node_modules/ 已 gitignore，严禁提交）
  schemas/                    # qp_link.schema.json、qp_ctl.schema.json、book_config.schema.json（msgspec 生成）
  golden/                     # 契约黄金向量（money、rules、wire、link、ctl、lifecycle）
  tools/                      # ci_gates.py、qp_boot.py、build_venvs.py、gen_*_golden.py、release_wheelhouse.py
  deploy/windows/             # H1 登录启动项脚本与运维薄壳（qp up / qp down / qp status / qp logs）
  tests/                      # unit/ property/ contract/ sim/ integration/ web/
  .vendor/                    # 本地联调用的 SDK wheel（已 gitignore，禁止提交）
```

分发名 = 目录名（`qp-xxx`），导入名 = `qp_xxx`。**包边界与进程边界解耦**：`qp-monitor` 是独立包，但在 M1 由 `qp_cli` 装配进 `qp-exec` 进程内运行。`packages/qp-web/frontend/` 是独立的离线前端工程目录（非 uv workspace 成员，构建产物输出至 `packages/qp-web/src/qp_web/static/` 并入库，wheel 仅打包 `src/qp_web`，运行期零 Node 依赖；`node_modules/`、`.vite/`、`coverage/`、`test-results/` 均已加入 `.gitignore`，严禁入库）。

### 1.2 包职责与依赖矩阵

| 包（导入名） | 职责 | 运行时依赖 | 禁止 |
|---|---|---|---|
| `qp-contracts`（`qp_contracts`） | 领域模型、定点数、规则表、全部 Port（`ports/__init__.py` 严格零字节不做聚合导出）、`ExecAlgo` 接口、统一策略接口、`wire` 共享严格帧、`link`、`ctl`、`lifecycle` | `msgspec>=0.18.6` + 标准库 | 任何其他第三方库；`qmt_gateway`；进程级副作用 |
| `qp-exec`（`qp_exec`） | 执行核心：`app`、`link`、`ctl`、`router`、`actor`、`algo`、`reserve`、`ledger`、`risk`、`ref`（`RefCache`）、`journal`（标准库 `sqlite3`） | `qp-contracts` | 科学计算栈、`zmq`、`qmt_gateway`、Web 框架、其他 `qp_*` |
| `qp-broker-qmt`（`qp_broker_qmt`） | 唯一 SDK 适配器：实现 `BrokerPort`（`qpx`，同时提供 qp-exec 参考行情）、`MarketDataSource`（`qpd`）、`MonitorEventPort`（`qpm`） | `qp-contracts`、`qmt-gateway-sdk==<锁版本>`；extra `split`：`pyzmq>=26` | 其他 `qp_*` |
| `qp-broker-sim`（`qp_broker_sim`） | `BrokerPort` 仿真实现：确定性撮合、`SimClock`、故障注入 | `qp-contracts` | `qmt_gateway`、`zmq`、其他 `qp_*` |
| `qp-data`（`qp_data`） | 信号数据中台：`client`（轻量，策略宿主用）、`service`（`SourceRouter` + 唯一 Bar 聚合 + 回环 TCP `DataFeed`）、`sources.<name>`（外部 `SIGNAL` 适配器如 `tickflow`）、`store`（M2 Parquet/DuckDB） | `qp-contracts`；extra `tickflow` 等每外部源一个；M2 extra `service`: `pyzmq`、`store`: `pyarrow`/`duckdb` | `qmt_gateway`；`qp_data.client` 不得导入 `service`/`store`/`sources`/`pyarrow`/`duckdb` |
| `qp-monitor`（`qp_monitor`） | 旁路对账器：消费独立 `qpm` 会话与 `LedgerReadPort`，发现越权/外部差额/强平/可卖侵占时仅调用 `ExecControlPort.freeze` | `qp-contracts` | `qmt_gateway`、`BrokerPort`、解冻逻辑、任何写交易代码 |
| `qp-strategies`（`qp_strategies`） | 策略实现包，遵循统一策略接口（02 §5）；发布期打成静态 wheel + `<wheel>.lock.txt` 放进 `<qp_home>/wheelhouse/` | `qp-contracts`（策略可按需声明 `numpy`/`polars` 等依赖） | 见 §3 ruff 禁用清单与 R5；进入 `venv-qp` 或服务进程搜索路径 |
| `qp-cli`（`qp_cli`） | 服务组装根与命令行入口（`qp`）：`up`/`down`/`status`/`logs`（后两者只读，见 06 §1.2）、`exec run`、`data run`、`strat host`、`deploy`、`ctl ...`、`backtest`（规划中，尚未提供）；含轻量宿主 `qp_cli.host` | `qp-contracts`、`qp-exec`、`qp-broker-qmt`、`qp-broker-sim`、`qp-data`、`qp-monitor`（**不含 `qp-strategies` 与 `qp-web`**） | `qp_cli.host` 仅允许导入 `qp_contracts` 与 `qp_data.client`；`qp-cli` 禁止依赖 `qp-strategies`（防策略进入服务环境）与 `qp-web`（防 Web 框架进入写者环境） |
| `qp-web`（`qp_web`） | M1 本机可视化与操作台（对等独立进程）：通过 `qp-ctl/1` 读写状态、经子进程调用 `qp_cli.deploy`、提供 HTTP/SSE 与预构建静态前端（`packages/qp-web/frontend/` → `packages/qp-web/src/qp_web/static/`，产物入库） | `qp-contracts`；extra `server`：`starlette`、`uvicorn`（纯 h11/asyncio，不含 `standard`） | `qp_cli`、`qmt_gateway`、`zmq`、`sqlite3`、`qp_contracts.link`、`qp_contracts.ports.*`、其他功能包 |

**唯一 SDK 入口**：全仓只有 `qp_broker_qmt` 允许直接 `import qmt_gateway`。`qp-data` 与 `qp-monitor` 所需网关端口由 `qp_cli` 装配注入；`tools/` 与 `tests/` 由 `ci_gates` 静态扫描禁止直接导入 `qmt_gateway`（仅 `qp-broker-qmt` 测试边界与显式离线对拍脚本除外）。

### 1.3 运行平台与 Python 矩阵

- **M1 生产平台**：Windows x64（**兼容 Windows 家庭版**，不依赖 `secpol.msc`/`lusrmgr.msc`/组策略）。
- **Python 约束**：所有包统一 `requires-python = ">=3.11,<3.13"`；生产统一 **CPython 3.12 x64**（python.org 官方安装，基础解释器 `python.exe -I -S` + `qp_boot.py`）；CI 在 `ubuntu-latest` 与 `windows-latest` 上跑 3.11 与 3.12 四格矩阵。

## 2. import-linter：R1–R9 架构边界规则

全部写在根 `pyproject.toml`，G1 门禁执行 `uv run lint-imports`（`exclude_type_checking_imports = false`，`include_external_packages = true`）。R8/R9 的动机在 P0 下是**模块解耦与故障域隔离**，而非安全隔离。

```mermaid
flowchart TB
  subgraph L_TOP["R1 顶层 · 唯一服务组装根"]
    CLI["qp-cli (CLI / host / deploy / H2 winsvc)"]
  end

  subgraph L_MID["R1 中间层 · 7 个功能包互相独立 (不可横向导入)"]
    EXEC["qp-exec (R4 禁科学栈/Web)<br/>R7: app → link|ctl → router → actor<br/>→ algo|reserve|ledger|risk|ref → journal"]
    BQ["qp-broker-qmt<br/>R2 唯一 SDK 入口"]
    BS["qp-broker-sim<br/>同构仿真"]
    DATA["qp-data<br/>client(R6轻) / service / sources / store"]
    MON["qp-monitor<br/>对账库 (M1 装配进 qp-exec)"]
    STRAT["qp-strategies<br/>R5 禁网络/存储 + 46项 ruff"]
    WEB["qp-web (extra: server)<br/>Starlette + uvicorn"]
  end

  subgraph L_BOT["R1 底层 · R3 纯净契约 (仅 msgspec + stdlib)"]
    C_SAFE["qp-contracts 公开中立子模块<br/>ctl · wire · model · ids · enums · money"]
    C_PORT["qp-contracts.ports (0B __init__)<br/>broker · monitor · control · ledger · data*"]
    C_LINK["qp-contracts.link (qp-link/1)"]
  end

  SDK["qmt_gateway (SDK wheel)"]

  CLI --> EXEC & BQ & BS & DATA & MON
  CLI --x|"R9b 禁止导入"| WEB
  CLI --x|"元数据禁依赖 (防策略进服务)"| STRAT
  BQ -->|"R2 唯一合法直接导入"| SDK
  EXEC & BQ & BS & DATA & MON & STRAT --> C_SAFE & C_PORT
  EXEC & CLI --> C_LINK
  WEB -->|"R8 直接导入白名单"| C_SAFE
  WEB --x|"R8 禁直接/间接到达"| C_PORT
  WEB --x|"R8 禁直接/间接到达"| C_LINK
  WEB --x|"R9 禁导入核心包"| CLI
```

```toml
[tool.importlinter]
root_packages = [
  "qp_contracts", "qp_exec", "qp_broker_qmt", "qp_broker_sim",
  "qp_data", "qp_monitor", "qp_strategies", "qp_cli", "qp_web",
]
include_external_packages = true
exclude_type_checking_imports = false

# R1：六边形分层。qp_cli 为组装根；7 个功能包互相独立；统一只依赖 qp_contracts
[[tool.importlinter.contracts]]
name = "R1-hexagonal-layers"
type = "layers"
layers = [
  "qp_cli",
  "qp_exec | qp_broker_qmt | qp_broker_sim | qp_data | qp_monitor | qp_strategies | qp_web",
  "qp_contracts",
]

# R2：全仓仅 qp_broker_qmt 可直接 import qmt_gateway
[[tool.importlinter.contracts]]
name = "R2-only-broker-qmt-imports-sdk"
type = "forbidden"
source_modules = [
  "qp_contracts", "qp_exec", "qp_broker_sim", "qp_data",
  "qp_monitor", "qp_strategies", "qp_cli", "qp_web",
]
forbidden_modules = ["qmt_gateway"]
allow_indirect_imports = "True"

# R3：契约包纯净（仅 msgspec + stdlib；另由 ci_gates closure 做正向白名单）
[[tool.importlinter.contracts]]
name = "R3-contracts-pure"
type = "forbidden"
source_modules = ["qp_contracts"]
forbidden_modules = [
  "numpy", "pandas", "polars", "pyarrow", "duckdb", "torch",
  "zmq", "yaml", "pydantic", "fastapi", "starlette", "uvicorn",
  "requests", "httpx", "aiohttp", "websockets",
]

# R4：qp-exec 精简确定（纯整数运算与标准库 sqlite3）
[[tool.importlinter.contracts]]
name = "R4-exec-lean-deterministic"
type = "forbidden"
source_modules = ["qp_exec"]
forbidden_modules = [
  "numpy", "pandas", "polars", "pyarrow", "duckdb", "torch",
  "zmq", "yaml", "starlette", "uvicorn", "requests", "httpx", "aiohttp", "websockets",
]

# R5：策略确定性与单一数据入口（不得自带网络/消息/存储客户端）
[[tool.importlinter.contracts]]
name = "R5-strategies-sandbox"
type = "forbidden"
source_modules = ["qp_strategies"]
forbidden_modules = [
  "zmq", "requests", "httpx", "aiohttp", "websockets",
  "grpc", "pyarrow", "duckdb", "sqlalchemy",
]

# R6：策略宿主与数据客户端轻量，不得把执行/券商/存储/Web 带入策略进程
[[tool.importlinter.contracts]]
name = "R6-light-strategy-host"
type = "forbidden"
source_modules = ["qp_cli.host", "qp_data.client"]
forbidden_modules = [
  "qp_exec", "qp_broker_qmt", "qp_broker_sim", "qp_monitor", "qp_web",
  "qp_data.service", "qp_data.store", "qp_data.sources", "pyarrow", "duckdb",
]

# R7：qp_exec 内部分层（含 ctl 与 ref）
[[tool.importlinter.contracts]]
name = "R7-exec-internal-layers"
type = "layers"
layers = [
  "qp_exec.app",
  "qp_exec.link | qp_exec.ctl",
  "qp_exec.router",
  "qp_exec.actor",
  "qp_exec.algo | qp_exec.reserve | qp_exec.ledger | qp_exec.risk | qp_exec.ref",
  "qp_exec.journal",
]

# R8：qp_web 间接禁区（另由 ci_gates 强制直接导入 qp_contracts 白名单仅限 ctl/wire/model/ids/enums/money）
[[tool.importlinter.contracts]]
name = "R8-web-contracts-boundary"
type = "forbidden"
source_modules = ["qp_web"]
forbidden_modules = [
  "qmt_gateway", "zmq", "sqlite3",
  "qp_contracts.ports",
  "qp_contracts.link",
]

# R9：qp_web 与核心包、Web 框架双向解耦
[[tool.importlinter.contracts]]
name = "R9-web-entry-isolated"
type = "forbidden"
source_modules = ["qp_web"]
forbidden_modules = [
  "qp_cli", "qmt_gateway", "qp_broker_qmt", "qp_broker_sim",
  "qp_exec", "qp_data", "qp_monitor", "qp_strategies",
]

[[tool.importlinter.contracts]]
name = "R9b-no-web-framework-in-core"
type = "forbidden"
source_modules = [
  "qp_contracts", "qp_exec", "qp_broker_qmt", "qp_broker_sim",
  "qp_data", "qp_monitor", "qp_strategies", "qp_cli",
]
forbidden_modules = ["qp_web", "starlette", "uvicorn", "h11", "anyio"]
```

补充静态约束（由 `tools/ci_gates.py` 强制）：
- **`qp_contracts` 正向 AST 闭包白名单**：全子树 `.py`/`.pyi`（含 `TYPE_CHECKING` 与相对导入）只允许 `sys.stdlib_module_names | {"__future__", "msgspec", "qp_contracts"}`，禁用动态导入（`importlib.import_module`/`util`/`machinery`、`__import__`）。
- **`qp_web` 直接导入正向白名单（R8 第一条）**：`qp_web` 直接从 `qp_contracts` 导入的子模块只能落在 `{ctl, wire, model, ids, enums, money}`；且 `qp_contracts.ctl` 不得导入 `link` 或 `ports`。
- **`ports/__init__.py` 严格零字节**（`read_bytes() == b""`）。
- **`qp_monitor` 只读类型边界**：`mypy --strict` 保证对账器构造函数只收 `MonitorEventPort`/`LedgerReadPort`/`ExecControlPort`（仅 `freeze`），不接收 `BrokerPort`。

## 3. ruff：全局规则与策略包 46 项禁用清单

保留策略包禁用清单作为 G1 **error**（并额外执行 `ruff check --ignore-noqa packages/qp-strategies`），动机是**保证回测与实盘确定性同构、以及唯一数据入口**，而非防恶意代码。

- 全局启用 `E, F, W, I, B, UP, S, TID, T20`（禁 `print`）；`qp-contracts` 与 `qp-exec` 额外启用 `PLR` 复杂度上限（仅豁免 `PLR2004`）。
- `packages/qp-strategies/ruff.toml` 继承根配置，启用 `TID251` + `S`（覆盖 `S301` pickle、`S102` exec、`S307` eval），完整禁用 46 项 API，另由 `ci_gates --check strategies-ast` 补检裸 `__import__`、`__builtins__` 与 `compile(..., "exec")`：

| 类别 | 禁用项（精确 46 项） | 替代方案 |
|---|---|---|
| 墙钟/休眠（13） | `time.time`、`time.time_ns`、`time.monotonic`、`time.monotonic_ns`、`time.perf_counter`、`time.perf_counter_ns`、`time.sleep`、`time.localtime`、`time.gmtime`、`datetime.datetime.now`、`datetime.datetime.utcnow`、`datetime.datetime.today`、`datetime.date.today` | `ctx.clock` |
| 随机（2） | `random`、`numpy.random` | `ctx.rng`（`ctx.rng.numpy()`） |
| 环境/进程（13） | `os.environ`、`os.getenv`、`os.putenv`、`os.system`、`os.popen`、`os.fork`、`os.kill`、`subprocess`、`multiprocessing`、`threading`、`concurrent.futures`、`signal`、`ctypes` | `ctx.params`；进程由 qp-exec 托管 |
| 网络/IPC（11） | `socket`、`ssl`、`http`、`urllib`、`asyncio.open_connection`、`asyncio.open_unix_connection`、`asyncio.start_server`、`asyncio.create_subprocess_exec`、`asyncio.create_subprocess_shell`、`zmq`、`qmt_gateway` | `ctx.submit()`、`ctx.data` |
| 持久化/反序列化（4） | `sqlite3`、`shelve`、`pickle`、`marshal` | `ctx.state`（有界键值快照） |
| 动态导入（3） | `importlib.import_module`、`importlib.util`、`builtins.__import__` | `quant_platform.strategies` entry point 静态注册 |

## 4. 环境分装、`qp_boot.py` 与 SDK wheel 锁定

### 4.1 三类运行环境（生产禁 editable）

`qmt-gateway`（服务端）与 `qmt-gateway-sdk` 共享 `qmt_gateway` 顶层包名，**严禁在同一环境共装**。

| 环境 | 路径形态 | 内容 | 用途与约束 |
|---|---|---|---|
| **不可变版本化 `venv-qp`** | `<qp_home>/app/<ver>/` | `qp-contracts`、`qp-exec`、`qp-broker-qmt`（含锁定 `qmt-gateway-sdk`）、`qp-data`（TickFlow 适配器为纯 stdlib，无 extra）、`qp-monitor`、`qp-cli`、`qp-web[server]`（以及按需的 `qp-broker-sim`，仅 `--include-sim` 构建） | 运行 `qp-web`、`qp-exec`、`qp-data` 与部署工具本体；**不含 `qp-strategies` 及任何 `quant_platform.strategies` 入口**。运行期间永不原地 sync/升级；升级 Web 或平台 = 用 `tools/build_venvs.py` 新装 `<qp_home>/app/<new_ver>/` 并原子切换 `app/CURRENT`，通过 `qp-ctl` `hello` 协议次版本核对兼容性 |
| **不可变封存策略环境 `envs/<env_id>/`** | `<qp_home>/envs/<env_id>/` | 宿主运行时（`qp-contracts` + 无 extra `qp-data` + `--no-deps` 安装的 `qp-cli`）+ 静态策略 wheel 及其 `<wheel>.lock.txt` 完整锁定依赖 | 仅供 `describe`、`check-params` 与策略宿主使用；**不含 `qmt-gateway-sdk`、`qp-exec`、`qp-broker-*`、`qp-monitor`、`qp-web`、外部数据源 SDK**。按完整输入摘要寻址，运行中永不修改（构建流程见 06 §5） |
| **`venv-gw`**（仅 G4） | 独立测试路径 | 完整 `qmt-gateway` + 模拟 Agent，不含任何 `qp_*` 或 SDK | 仅由集成测试经 `QP_GW_PYTHON` 启动 Gateway 子进程 |

策略环境的全部输入（宿主运行时 wheel、策略 wheel、`<wheel>.lock.txt`、离线三方 wheel）由发布工具 `tools/release_wheelhouse.py` 一次产出到 `<qp_home>/wheelhouse/{*.whl, *.whl.lock.txt, host/, deps/}`（详见 06 §5.1）。

### 4.2 统一启动入口 `qp_boot.py`（`-I -S`、单一加载根）

Windows venv 的 `Scripts\python.exe` 与 console script 是重定向器，会多派生一层子进程破坏 Job/stdio 控制；且 `-I` 不关闭基础安装的 `site` 初始化。因此所有生产子进程统一以 PSF 签名的基础解释器启动：

```text
<基础 python.exe> -I -S <绝对路径>/qp_boot.py --root <app:<版本目录> | env:<环境目录>> <入口名> [args...]
```

```mermaid
flowchart LR
  BASE["PSF 签名基础 python.exe -I -S<br/>qp_boot.py (纯 stdlib 引导)<br/>1. 验 isolated/no_site<br/>2. stderr → crash.log<br/>3. 策略宿主隔离 stdio<br/>4. 先核对 manifest.json<br/>5. 仅挂载单个 root 并核对模块路径"]

  subgraph APP["加载根 A: 不可变版本目录 app/ver (venv-qp)"]
    A_PKGS["qp-contracts · qp-exec · qp-broker-qmt(SDK)<br/>qp-data · qp-monitor · qp-cli · qp-web[server]<br/>(绝不含 qp-strategies)"]
  end

  subgraph ENV["加载根 B: 不可变封存目录 envs/env_id"]
    E_PKGS["宿主运行时 (contracts + 无extra data + cli --no-deps)<br/>+ 静态策略 wheel + 锁清单依赖<br/>(绝不含 SDK / exec / web)"]
  end

  subgraph SEC["单一 secrets.toml (当前用户分块 DPAPI)"]
    S_EXEC["[exec] qpx / qpm"]
    S_DATA["[data] qpd / TickFlow"]
  end

  P_WEB["qp-web (不解秘钥)"]
  P_EXEC["qp-exec (唯一写者)"]
  P_DATA["qp-data (信号中台)"]
  P_HOST["策略宿主 / describe / check-params (不解秘钥)"]

  BASE -->|"--root app:ver (互不叠加)"| APP
  BASE -->|"--root env:env_id (互不叠加)"| ENV
  APP --> P_WEB & P_EXEC & P_DATA
  ENV --> P_HOST
  S_EXEC -->|"仅 qp-exec 按需解密"| P_EXEC
  S_DATA -->|"仅 qp-data 按需解密"| P_DATA
```

硬规则：
1. **单一加载根，绝不叠加**：
   - `qp-web`、`qp-exec`、`qp-data`、部署工具本体 → **只挂载** `app:<ver>`，绝不挂载任何策略环境；
   - `describe`、`check-params`、策略宿主 → **只挂载**对应的 `env:<env_id>`（或构建中已执行 `SEAL_RUNTIME` 的临时根），绝不预先或追加挂载 `app:<ver>`，保证 `describe` 生成 Schema 与策略宿主实际运行使用同一份宿主与依赖。
2. **前缀参数**：`--root` 与可选 `--crash-log <文件>` 只在入口名**之前**解析；入口名之后的全部参数原样交给入口（例如 `describe --root` 不会被 `qp_boot` 吞掉）。入口名为白名单：`app:` 根仅 `qp_cli`、`qp_web`、`qp_cli.winsvc`；`env:` 根仅 `qp_cli.host`、`qp_cli.deploy.describe`。未知选项、缺 `--root`、白名单外入口以退出码 2 拒绝。
3. **执行顺序**：① 检查 `sys.flags.isolated` 与 `sys.flags.no_site` 为真；② 若给出 `--crash-log`，先打开并将 fd 2 指向它、调用 `faulthandler.enable`（保证后续 stdio 隔离失败也有落盘痕迹）；③ 若为策略宿主（`qp_cli.host`），**隔离继承 stdio**（复制原始 stdin/stdout 为私有二进制协议流，将标准 stdin 指向空设备、stdout 指向 `--log-file` 日志或 crash.log），并经 `qp_cli.host.stdio.adopt` 交给宿主，宿主不再二次复制；④ **挂载前核对 `manifest.json`**：清单 schema 必须匹配根类型（`qp-app-manifest/1` / `qp-env-manifest/1`），其 `distributions` 必须与该根 `site-packages` 中实际安装的分发名与版本完全一致——在 `site.addsitedir` 之前完成，未通过验证的根中的 `.pth` 永远不会执行；⑤ 调用 `site.addsitedir` 挂载**唯一**选定根的 `site-packages`；⑥ **核对模块来源**：入口模块、`qp_contracts`、`qp_cli` 的实际文件路径必须在该 `site-packages` 内；⑦ 仅当根为 `app:` 且入口为 `qp_cli` / `qp_cli.winsvc` 时登记启动上下文（`qp_cli.bootctx`），其后由它派生的 qp-exec、qp-data、qp-web、策略宿主、`describe`、`check-params` 子进程全部以同一基础解释器 + `qp_boot.py` 形式启动（各自只挂载自己的单一根）；⑧ 调用目标入口。②–⑥ 任一失败均以专用退出码 B5（`73`）退出，stderr 仅一行 `qp_boot: refused (<code>): <reason>`。开发模式（未经 `qp_boot` 启动）下 `bootctx` 为空，各启动点保持原 `<venv python> -I -m ...` 形式不变。
4. M1 不做 `.pth` 逐文件哈希门禁或外置发布公钥验签，仅依靠不可变目录、禁止 editable、锁定哈希安装与 `manifest.json` 来源核对。

5. **`app/<ver>` 构建**（`tools/build_venvs.py --home <qp_home> [--version] [--base-python] [--include-sim] [--with-split] [--offline --wheelhouse <dir>] [--fetch-deps] [--activate]`）：版本默认 `<qp-cli 版本>+g<HEAD sha12>`；已存在的 `app/<ver>` 只做核验（通过即复用，不一致退出码 73），绝不改写。构建在 `app/.stage-<pid>`（venv 根）与 `app/.work-<pid>`（wheel 与锁文件暂存）中进行：本仓 wheel 由 `uv build` 产出，锁文件为 `qp-cli` 与 `qp-web[server]`（`--with-split` 时加 `qp-broker-qmt[split]`）的 `uv export` 哈希锁合并，`--fetch-deps` 复用发布工具把锁内三方 wheel 下载到 `<wheelhouse>/deps/`，`--offline` 把锁中直链 URL（SDK）改写为经哈希核对的 `file://<wheelhouse>/deps/...`（缺失或哈希不符退出码 1）。安装后核验不含 `qp-strategies`、`qmt-gateway`、`quant_platform.strategies` 入口（未加 `--include-sim` 时亦不含 `qp-broker-sim`），复制 `qp_boot.py` 与 `requirements.lock.txt`，写 `manifest.json`（`qp-app-manifest/1`：版本、`qp_boot_sha256`、分发清单、基础解释器）并自检后才 `os.replace` 为 `app/<ver>`；任一步失败都删除暂存目录。`--activate` 以临时文件 + `os.replace` 原子改写 `app/CURRENT`。

### 4.3 `qmt-gateway-sdk` wheel 锁定规范

- **阶段 A（M0-01 骨架期）**：`[tool.qp-gates.sdk].required = false`，`qp-broker-qmt` 暂不声明 SDK，严禁提交伪 URL 或 `.vendor` 路径。
- **阶段 B（X1/AD-01 起）**：`qp-broker-qmt` 无条件精确锁定 `qmt-gateway-sdk==X.Y.Z`；根 `[tool.uv.sources]` 只允许已批准的固定 HTTPS Release wheel URL 或显式命名索引 `[[tool.uv.index]] (explicit = true)`；`[tool.qp-gates.sdk]` 登记 `required = true`、`version`、`sha256`（与发布四元组 `(gateway_ver, gateway_git_sha, sdk_ver, sdk_wheel_sha256)` 一致）；CI 执行 `uv sync --locked --all-packages` 与 `ci_gates --check lock`（可选 `--online` 核对 `SHA256SUMS`）。
- **本地联调叠加模式（零改动入库文件）**：用 `qmt-gateway` 的 `tools/package_sdk.py` 输出 wheel 到 `.vendor/` → `uv sync --locked --all-packages --no-install-package qmt-gateway-sdk` → `uv pip install --no-deps --reinstall .vendor/qmt_gateway_sdk-<ver>-py3-none-any.whl` → `UV_NO_SYNC=1 uv run ...`。`.vendor/` 与 `*.whl` 严禁进入 git 或 `uv.lock`。

## 5. 四级 CI 门禁与 W0 真机探针

| 级别 | 触发 | 核心检查项 | 阻断 |
|---|---|---|:-:|
| **G1 静态** | 每个 PR（`ubuntu-latest` / `windows-latest` × py 3.11 / 3.12） | `ruff check .`；`ruff check --ignore-noqa packages/qp-strategies`；`mypy`（核心包 strict、`qp_strategies` `check-untyped-defs`）；`lint-imports`（R1–R9）；`tools/ci_gates.py --all`（`meta`, `policy`, `closure` 含 `qp_contracts` 白名单 + `ports/__init__.py` 零字节 + `qp_web` R8 直接导入白名单 + 根外 `qmt_gateway` 扫描, `strategies-ast`, `lock`, `secrets` 零秘钥回显, `drift` `schemas/` & `golden/` 零漂移）；CI `web-build` / `web-build-windows` 作业（`npm ci --ignore-scripts` → `typecheck`、`lint`、`vitest`、`vite build` + `check-dist`、Linux/Windows 产物与入库 `static/` 字节一致及 `ci_gates --check secrets`）；无 Node pytest 校验 `static/build-manifest.json`（锁文件/源码/逐文件 SHA-256、锁文件黑名单、源码 CSP 围栏与双主题 Token 186 组对比度及 L0 隔离守卫） | ✔ |
| **G2 单元/属性/契约** | 每个 PR（四格矩阵） | 定点数与规则表黄金向量及 Hypothesis 属性测试（含 `fee_upper_bound_e4` 任意拆单上界）；`wire`/`qp-link/1`（含 `init → hello → welcome`）与 `qp-ctl/1` 状态机及模糊测试；**真实 v1 SQLite 临时库（含关库重开）**的 `request_key` 去重、CAS、共享配额竞争、长动作、无票据停机与冷启动测试；`qp-web` 后端对 `FakeCtlServer` 的缓存/SSE/重连/HTTP 防护/禁止路由 404/`>2⁵³` 整数测试；部署工具空缓存离线 6 阶段构建 + `qp_boot.py` 单加载根来源核对；CI `web-e2e` 阻断性 Playwright 无头浏览器 E2E（8 场景 + 5 探针 + axe-core，见 06 §7）；测试会话断言 `qmt-gateway` 服务端未混装 | ✔ |
| **G3 仿真与故障注入** | 改动执行/契约/仿真/策略/Web 的 PR；每晚 | `qp-broker-sim` 全 8 组故障注入矩阵（05 §4.3）+ B1–B5 崩溃点 + 双策略同账户同名 book 全生命周期（经 `qp-ctl`）+ 同输入双跑规范化意图日志与期末账本等价 | ✔ |
| **G4 跨进程与 Windows Home 实机** | 改动适配器/执行/契约/部署的 PR；发布前必跑 | 锁定版真实 Gateway + 模拟 Agent：G-SDK-1/2/3、C1–C9 恢复与屏障；对等进程生死隔离（杀 Web/关终端 qp-exec 存活、杀 qp-exec Web 离线显示）；外层 Job 拒启与 qp-exec Job 子树回收；真实继承 stdio 握手；分块当前用户 DPAPI 按需解密；安装后 wheel 与 `qp_boot.py` 启动；防锁轮转日志、独立 `crash.log` 与 WAL 写错 fail-closed；带 W0-07 预算的性能对照（无 Web vs Web+5 标签+构建+行情峰值） | ✔（发布） |

**Step 0 · W0 Windows Home 真机前置探针（仅剩 2 项，优先执行）**：
- **W0-07（最高优先级）**：在目标 Windows Home 实机 NTFS + Defender 开启下，实测 SQLite WAL `synchronous=FULL` 各类提交的 P50/P99、并发构建磁盘影响、防锁轮转日志与 `crash.log` 延迟及 WAL 写错 fail-closed，产出容许延迟预算。
- **W0-03**：实测 `IsProcessInJob` 对无 Job / 直接 Job / 嵌套外层带标志内层不带 / 查询失败的判定、qp-exec 自建 `KILL_ON_JOB_CLOSE` Job 继承与父崩零孤儿回收、关闭终端与杀 `qp-web` 后 `qp-exec` 存活。（若选择备选宿主 H2，另补单 SCM 服务的精简 `winsvc` 与关机宽限探针。）

## 6. 秘钥存储与进程/Job 托管

### 6.1 单一 `secrets.toml` 与分块当前用户 DPAPI

P0 下取消所有内部运维/管理令牌，仅保留 Gateway 券商北向口令与外部数据源令牌，统一存放于仓库外的 `<qp_home>/secrets.toml`（NTFS ACL 仅运行用户与 Administrators 可读）：

```toml
# 配置文件（qp.toml）中只写 secret://<section>/<name> 引用，严禁写明文。
[exec]     # 仅 qp-exec 启动时解密
qpx_password_dpapi = "<base64(CryptProtectData(utf8, entropy='qp/exec/qpx'))>"
qpm_password_dpapi = "<base64(CryptProtectData(utf8, entropy='qp/exec/qpm'))>"

[data]     # 仅 qp-data 启动时解密
qpd_password_dpapi = "<base64(CryptProtectData(utf8, entropy='qp/data/qpd'))>"
tickflow_token_dpapi = "<base64(CryptProtectData(utf8, entropy='qp/data/tickflow'))>"
```

- **按段按需解密**：H1 下所有进程运行在同一登录用户身份下，调用经典当前用户 DPAPI（`CryptProtectData` / `CryptUnprotectData`）加密写入即可，零部署仪式且防备份/云盘误同步明文泄漏。`qp-exec` 只解 `[exec]`，`qp-data` 只解 `[data]`，`qp-web` 与策略宿主 **绝不解析 `secrets.toml`**。
- **硬卫生红线**：秘钥绝不进入 git、CI、命令行参数、环境变量、日志、异常栈、审计表或 IPC 消息；解密失败按 B5 拒启，绝不自动回退明文。`SecretResolver` 抽象保留，若采用 H2 单服务账户则由该账户身份封存，未来跨机/多用户时可无痛替换后端。

### 6.2 进程托管、Job 防孤儿与日志

- **进程树与 Job（00 §4.3）**：
  - `qp-web` 与 `qp-exec` 对等运行；`qp-web` 脱离拉起 `qp-exec`；
  - `qp-exec` 启动先过 `IsProcessInJob` 外层检查，再创建并加入自持 `KILL_ON_JOB_CLOSE` Job（禁 breakaway，句柄不可继承，仅根持有最后句柄）；派生的 `qp-data` 与各策略宿主自动继承成员身份，qp-exec 崩溃或退出时整棵交易子树被 OS 原子回收，零孤儿；子进程内存/进程数限额可通过嵌套 Job 补设。
- **日志与崩溃出口**：
  - 业务日志采用进程内防锁轮转处理器 `WinSafeRotatingFileHandler`（按日 + 50 MiB 轮转，遇文件共享锁冲突自动切分片不中断业务，写入走有界队列 + 独立后台线程绝不阻塞 Actor，队列满丢弃低级别并计数，构造时脱敏）；
  - 早期崩溃与解释器级未捕获异常写入受限独立持久化 `crash.log`（`faulthandler.enable`），不与业务日志混写；策略宿主的协议通道与 stdout 严格隔离（§4.2）。
