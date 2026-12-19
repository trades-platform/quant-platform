# 02 · 领域契约（`qp_contracts`）、`qp-link/1` 与 `qp-ctl/1`

> 本文是**数据类型、规则表、端口签名、统一策略接口与双线协议（`qp-link/1`、`qp-ctl/1`）**的唯一口径。执行与账本见 03，持久化与恢复见 04，数据/对账/仿真见 05，Web 与部署见 06。
> 所有契约结构均继承 `QpStruct(msgspec.Struct, frozen=True, kw_only=True, omit_defaults=True, forbid_unknown_fields=False)`（子类必须显式重复 `kw_only=True`；`qp-ctl/1` 写参数额外设 `forbid_unknown_fields=True`）。序列字段一律使用 `tuple[T, ...]`（不用 `list`）；线上消息禁用 `set`/`frozenset`；禁止 `float`；禁止多 `str` 子类型直接 Union；`None` 永远表示“缺失”，**绝不等同于 0**。

## 1. 模块布局与包内分层

```text
packages/qp-contracts/src/qp_contracts/
  __init__.py          # 仅 docstring + __version__
  ids.py               # 受约束标识、ClientKey 格式化/解析、ASCII 正则
  money.py             # 定点数运算（与 Gateway domain/money.py 逐位对拍）
  enums.py             # 平台自有 StrEnum 与 Literal 类型（含 BarPeriod、AdjustMode、M1_ADJUST_MODES、DataErrorCode）
  canonical.py         # 规范 JSON（order="sorted"）、payload_sha256、profile_id、spec_hash
  rules.py             # 纯函数规则表（RULE_VER="rules/1"）：品种、申报单位、价格矩阵、BizGroup、费用上界、参考事实、UTC+8 时段与七周期窗口边界、历史上卷、复权模式门控、触发计划规范化
  algo.py              # ExecAlgo 插件协议（AlgoAction / SliceEvent / AlgoContext / ExecAlgo）
  strategy_api.py      # 统一策略接口契约（STRATEGY_API_VERSION=1, Strategy / ScheduleAware / BarCloseAware / StrategyBase / StrategyContext / TriggerState / 能力核对）
  lifecycle.py         # 无票据停机排空谓词、轮次隔离与冷启动计划纯函数
  model/               # __init__.py 仅 docstring；全部领域 DTO 与视图在此定义（ports 只做再导出）
    base.py            # QpStruct, validate()
    common.py          # ExecDomain, SessionToken, StreamCoord, Observed
    target.py          # AlgoParams, ExecProfile, TargetLeg, StrategyTarget, TargetAck, BookView, BookConfig, GenerationSpec
    order.py           # OrderIntent, OrderRequest, CancelRequest, Placed/NotSent/Unknown/CancelAck
    facts.py           # OrderKey*, TradeKey, OrderFact...BrokerFact
    caps.py            # BrokerCaps, DataCaps, Visibility
    account.py         # AssetView, PositionView, DebtView, AccountView, PageReq, *Page, OrderLookup
    market.py          # Quote, Bar, SourceSegment, BarBatch, TickBatch, InstrumentMeta, DataStatusEvent, TradingCalendar...
    trigger.py         # TriggerPlan, ScheduleSpec, WindowSpec, ScheduleEvent, BarCloseEvent, PeriodSlice, Missing, WindowClose, FeedStatus, TriggerCounters
    ctl_views.py       # qp-ctl/1 单套全量视图 DTO、ObsStatus、LongOperationView 等
    data_inspect.py    # qp-data 缓存检视与维护结果 DTO（DataInspectSummary、DataSeriesPage、CachedRowsView、DataMaintResultView）
  ports/               # __init__.py 严格零字节（b""），禁止聚合再导出
    broker.py          # BrokerPort, BrokerEventSink
    monitor.py         # MonitorEventPort, MonitorSink
    control.py         # ExecControlPort（仅 freeze）
    ledger.py          # LedgerReadPort, CtlReadPort
    data_source.py     # MarketDataSource, Subscription
    datafeed.py        # Clock, SessionCalendar, DataFeed（只拉取）, WindowSubscription, WindowFeed
  wire/                # link 与 ctl 共享的严格线格式（中立模块，满足 R8）
    errors.py          # WireCode, WireError
    prescan.py         # msgpack 严格预扫描（嵌套≤32、拒重复键/float/bin/ext/控制字符/uint64 溢出）
    frame.py           # 4B 大端长度头 + Envelope + FrameDecoder（读头即拒超限，默认 4 MiB）
  link/                # qp-link/1（策略宿主 ↔ qp-exec，继承 stdio + 内存回环）
    errors.py, messages.py, connection.py, lease.py, stream.py, loopback.py
  ctl/                 # qp-ctl/1（本机回环 TCP 无鉴权控制与观测协议）
    errors.py, scope.py, canonical.py, actions.py, messages.py, client.py, server.py
```

**包内依赖方向（G2 AST 强测）**：
- `ids, money, enums` → `model.base` → `model.*` → `rules, canonical, algo, lifecycle` → `ports.*`, `strategy_api`；
- `wire` 不依赖任何业务模块；`link` 与 `ctl` 共用 `wire`；
- **`ctl`、`model.*`、`wire` 严禁导入 `ports.*` 与 `link`**（保证 R8 成立，`qp-web` 仅接触 `ctl`/`wire`/`model`/`ids`/`enums`/`money`）。

## 2. 标识、定点数与费用上界

### 2.1 标识（显式 ASCII 正则，禁 `\d`/`\w`/`\s`；控制字符由 `wire.prescan` 与 `ids.is_valid` 拒绝）

| 类型 | 约束 | 说明 |
|---|---|---|
| `StrategyId` | `^[A-Za-z][A-Za-z0-9_.-]{0,63}$` | 策略实例 ID（与 `entry_point` 分开，同一入口点可建多实例） |
| `BookId` | `^[a-z0-9_]{1,16}$` | 子组合（M1 每策略 1 个固定 book，默认 `main`） |
| `ProfileName` | `^[a-z0-9_]{1,32}$` | `ExecProfile` 名称 |
| `BrokerId` | `^[a-z0-9_]{1,16}$` | 券商实例 ID（如 `qmt_htsc`、`sim`） |
| `AccountId` | `^[a-z0-9_]{1,32}$` | 平台逻辑账户，与物理账户 1:1 |
| `ClientKey` | `^[A-Za-z0-9_.:-]{1,64}$` | `cid = "{day}:{actor_no}:{seq:06d}"`、`cancel_key = "c:" + cid`（`actor_no >= 1` 终身不回收、`seq >= 1` 跨日单调） |
| `Symbol` | `^[0-9]{6}\.(?:SH\|SZ)$` | A 股规范代码（暂不支持 `.BJ`） |
| `RepaySymbol` | `^[0-9A-Za-z._]{0,16}$` | `DIRECT_REPAY` 专用代码（可空；不与 `Symbol` 做 str Union，由 `rules.check_order_request` 二次校验） |
| `TradingDay` | `^[0-9]{8}$` | 交易日历日期 |
| `SourceId` | `^[a-z0-9_]{1,32}$` | 数据源标识（如 `qmt_qpd`、`tickflow`） |
| `Generation` / `TargetId` | `int64`、`≥ 1` | 策略代次 / 目标序号（无代次 0） |
| `Sha256Hex` | `^[0-9a-f]{64}$` | 规范化小写 hex 摘要 |
| `Hex16` / `Hex8` | `^[0-9a-f]{32}$` / `^[0-9a-f]{16}$` | 16 字节标识（`db_id`、`exec_boot_id`）/ 8 字节 `qp-data` 历史块摘要 |
| `RunId` / `SessionGen` | `"<boot_seq>:<n>"` | 进程实例 ID / 券商会话坐标（`boot_seq >= 1`, `n >= 1`） |

**键规则**：book 归因键（目标、子账本、预占、book 配额）统一用 `(strategy_id, book)`；活动单索引为 `(account_id, strategy_id, book, symbol)`；账户级资源（现金、可卖量、互锁、账户撤单桶）以 `account_id` 为键。

### 2.2 定点数与 `FeeSchedule`

| 后缀 | 刻度 | 用途 |
|---|---|---|
| `_e4` | 1 元 = `10_000` | 价格、金额、费用、资产、负债；`CENT_E4 = 100`；`MAX_VALID_LIMIT_PRICE_E4 = 1_000_000 * E4` |
| `_e8` | 1.0 = `100_000_000` | 无量纲高精度：权重、`SPLIT` 份额（合计 `10⁸`）、复权因子、细粒度费率（`FeeComponent.rate_e8`，如万 0.85 = `8_500`） |
| `_bp` | 1 bp = `10⁻⁴` | 滑点、补发上限、维持担保比例（`maintenance_ratio_bp`） |
| `qty` / `_us` / `_ms` | 整数股/张、微秒、毫秒 | 数量与时间；比较前显式统一单位 |

- **唯一十进制入口**：`money.to_e4(value: str | Decimal) -> int`（拒绝 `float`/`int`/`bool`，有效小数位 > 4 报 `PRECISION`，按 `ROUND_HALF_UP` 量化超 int64 报 `RANGE`，与 Gateway `domain/money.py` 逐位一致）。
- **核心算术**：`notional_e4 = px * qty`；`avg_price_e4` 远离 0 半舍入；买滑点 `(p*(10000+bp)+9999)//10000`、卖滑点 `(p*(10000-bp))//10000`；权重换算 `weight_to_shares = trunc(w * cap / (E8 * ref_px))`（向 0 截断到 1 股，不提前取整申报单位）。
- **费用预占上界（`FeeSchedule`）**：
  - `FeeComponent{name, side, rate_e8, min_e4}`；
  - `fee_upper_bound_e4(side, px_e4, qty, n_orders)`：各分项按 `max(min_c * n_orders, ceil_to_cent_e4(rate_e8 * px_e4 * qty, E8) + (n_orders - 1) * CENT_E4)` 汇总（含 `(n_orders - 1)` 分的拆单舍入余量，由 Hypothesis 属性测试证明对任意拆单方式恒为上界），**唯一用于预占**；
  - `fee_est_e4`（`ROUND_HALF_UP`）仅用于展示与盘中估算，严禁用于预占；
  - 账本分列 `fee_est_e4`、`commission_obs_e4`（`None` 记 `commission_obs_missing_cnt`，严格区分缺失与 0）、`fee_settled_e4`、`fee_adj_e4`；
  - **两档费用止损（M1 生效，持久化）**：**A 档**任一片实收超 `fee_upper_bound_e4` → 写 `FEE_OVERFLOW` 并冻结该物理账户全部新开仓（`OPEN_*`），须修正配置并确认解除；**B 档**扣费后 book 超 `budget_cap_e4` 或可用现金 < 0 → 如实全额记账并暂停该 `(strategy, book)` 新开仓（减仓与撤单照常允许），须追加预算或人工核销解除。

## 3. 枚举、业务分组与规则表（`rules.py`）

### 3.1 平台枚举（`StrEnum`，值 = 大写名称）

- `AccountType`: `STOCK`, `CREDIT`
- `Side`: `BUY`, `SELL`, `NONE`
- `OrderBiz`: `BUY`, `SELL`, `COLLATERAL_BUY`, `COLLATERAL_SELL`, `MARGIN_BUY`, `SHORT_SELL`, `SELL_TO_REPAY`, `BUY_TO_RETURN`, `RETURN_STOCK`, `DIRECT_REPAY`（与 Gateway 显式双向映射，未映射 fail-closed）
- `RiskClass`: `OPEN_LONG`, `OPEN_SHORT`, `REDUCE`, `NON_TRADE`
- `PriceType`: `LIMIT`（M1 唯一）；M2+ 扩展 `LATEST`, `SH_BEST5_IOC`, `SH_BEST5_TO_LIMIT`, `COUNTER_BEST`, `OWN_BEST`, `SZ_IOC`, `SZ_BEST5_IOC`, `SZ_FOK`
- `InstrumentClass`: `MAIN`, `STAR`, `GEM`, `ETF`, `CB`
- `OrderState`: `SUBMITTING`, `SUBMITTED`, `ACCEPTED`, `PARTIALLY_FILLED`, `CANCEL_PENDING`, `UNKNOWN`, `FILLED`, `CANCELLED`, `REJECTED`, `EXPIRED`（终态为后 4 个；**无 `rank`，禁按 rank 合并**）
- `StateSource`: `GATEWAY`, `BROKER`
- `CancelState`: `NONE`, `DEFERRED`, `SENT`, `ACCEPTED`, `FAILED`, `DONE`
- `Readiness`: `OFFLINE`, `RECONCILING`, `READY`, `DEGRADED`
- `TargetState`: `ACCEPTED`, `WORKING`, `REJECTED`, `DONE`, `EXPIRED`, `SUPERSEDED`, `WITHDRAWN`, `ABORTED`
- `DispatchState`: `PREPARED`, `DISPATCHING`, `UNKNOWN`, `ACKED`, `TERMINAL`, `ABORTED_BEFORE_SEND`
- `BlockedReason`: `ACCOUNT_GATE_CLOSED`, `T1_UNSELLABLE`, `LIMIT_UP_DOWN`, `QUOTE_STALE`, `REF_UNAVAILABLE`, `SUSPENDED`, `UNSUPPORTED`, `QUOTA`, `INTERLOCK`
- `BarrierState`: `OPEN`, `SCANNED_1`, `SCANNED_STABLE`, `VIEW_CHECKED`, `VERIFIED`, `MANUAL_HOLD`, `FAILED`（与 `resync_barriers.state` 的 CHECK 一致；视图字段仍是 `ShortStr`，只用于识别）
- `PauseKind`: `MANUAL`, `SHUTDOWN`, `EMERGENCY`；`ExecLifecycleState`: `RUNNING`, `DRAINING`, `STOPPING`, `STOPPED_CLEAN`；`ExecState`: `RECOVERING`, `READY`, `PAUSED`；`HostState`: `WARMING`, `READY`, `DEGRADED`
- 行情类型（`Literal`，不是 `StrEnum`）：`BarPeriod`: `1m`, `5m`, `15m`, `30m`, `60m`, `120m`, `1d`（窗口触发、实时聚合与历史读的全部周期词表；周线、月线和 `tick` 只走仅支持 `NONE` 的直通路径）；`AdjustMode`: `NONE`, `FRONT`, `BACK`, `FRONT_RATIO`, `BACK_RATIO`（与 QMT `DividendType`、TickFlow `AdjustType` 一一对应）；硬上限常量 `M1_ADJUST_MODES = frozenset({"NONE", "FRONT_RATIO"})`；行情读错误码 `DataErrorCode`。三者的规则见 §6.4

### 3.2 `BizGroup` 与 M1 启用矩阵

| `BizGroup` | STOCK | CREDIT（显式担保品，禁别名） | Side | `RiskClass` | M1 |
|---|---|---|---|---|:-:|
| `OPEN_LONG_CASH` | `BUY` | `COLLATERAL_BUY` | BUY | `OPEN_LONG` | ✔ |
| `CLOSE_LONG` | `SELL` | `COLLATERAL_SELL` | SELL | `REDUCE` | ✔ |
| `OPEN_LONG_MARGIN` / `CLOSE_LONG_REPAY` / `OPEN_SHORT` / `CLOSE_SHORT` / `RETURN_STOCK` / `REPAY_CASH` | ✘ | 对应两融/非交易业务 | 见 03 §4 | `OPEN_*`/`REDUCE`/`NON_TRADE` | ✘（M2） |

### 3.3 申报单位、价格与参考事实规则

- **申报单位**：`MAIN`/`GEM`/`ETF` 买 100 股步长 100；`STAR` 买 ≥200 股步长 1；`CB` 买 10 张步长 10。卖单数量 > 0，零股仅限一次性清空全部持仓。
- **限价与涨跌停**：`0 < down_e4 < up_e4 < MAX_VALID_LIMIT_PRICE_E4` 才有效；`tick_e4` 缺失或 ≤0、涨跌停缺失或无效、或 `suspended`/`lot` 缺失 → 阻塞 `REF_UNAVAILABLE`（**绝不回退默认 tick**）；`suspended == True` → `SUSPENDED`。限价单必须对齐 `tick_e4` 且落在 `[down_e4, up_e4]`，不得带 `protect_price_e4`。
- **目标 → `OrderBiz` 固定顺序**：① 目标校验 → ② Router 基于实际持仓 `H` 分流（不迁仓、不提前取整，详见 03 §2）→ ③ Actor 内合并未落账成交与去重活动余量算净差量 → ④ 先过零（M1 拒负目标）→ ⑤ 再按申报单位取整 → ⑥ 选 `BizGroup` → ⑦ `rules.resolve_biz` + `BrokerCaps`（不降级）→ ⑧ 母单与 `ExecAlgo` → ⑨ 逐片定价、预占、跨账户互锁、`cid` 分配。

## 4. 逻辑目标、`ExecProfile`、`BookConfig` 与代次规格

### 4.1 `AlgoParams`（`tag_field="algo"`）、`ExecProfile` 与 `StrategyTarget`

```python
AlgoName = Literal["DirectLimit", "TwapFixed", "LimitWithChase"]
PriceAnchor = Literal["LIMIT", "OWN_BEST", "COUNTER_BEST"]  # 仅用于算限价，M1 委托一律 PriceType.LIMIT

class DirectLimitParams(QpStruct, tag_field="algo", tag="DirectLimit", kw_only=True):
    price_anchor: PriceAnchor = "OWN_BEST"
    offset_ticks: int = 0
    max_slice_qty: PosI64 | None = None

class TwapFixedParams(QpStruct, tag_field="algo", tag="TwapFixed", kw_only=True):
    duration_ms: PosI64
    num_slices: PosI64
    price_anchor: PriceAnchor = "OWN_BEST"
    offset_ticks: int = 0
    catch_up_cap_bp: PosI64 = 15000
    cancel_unfilled_prev: bool = True

class LimitWithChaseParams(QpStruct, tag_field="algo", tag="LimitWithChase", kw_only=True):
    init_offset_ticks: int = 0
    reprice_interval_ms: Annotated[int, Meta(ge=3000)]
    trigger_ticks: PosI64
    chase_step_ticks: PosI64
    max_chase_times: PosI64
    max_slippage_bp: NonNegI64

AlgoParams = DirectLimitParams | TwapFixedParams | LimitWithChaseParams

class ExecProfile(QpStruct, kw_only=True):
    name: ProfileName
    params: AlgoParams
    urgency: Literal["LOW", "NORMAL", "HIGH"] = "NORMAL"
    price_guard_mode: Literal["CLAMP", "WAIT"] = "CLAMP"
    max_quote_age_ms: PosI64 = 3000
    profile_id: ShortStr | None = None        # 只读：由 qp-exec 首次受理补齐冻结，策略宿主不得填写
    params_canonical: str | None = None       # 只读：由 qp-exec 补齐缺省值后规范化
```

- `StrategyTarget`：`strategy_id`、`book`、`generation`、`target_id`、`mode: Literal["FULL","DELTA"]`（M1 仅 `FULL`）、`asof_us`、`ttl_ms`（≥ 1000）、`not_after_us: Int64 | None`、`legs: tuple[TargetLeg, ...]`（≤ `max_legs`）、`exec: ExecProfile | None`、`tags: dict[str, str] | None`（≤ 8 项、UTF-8 编码开销 ≤ 1024 B）。
- 受理截止：`abs_deadline_us = min(recv_us + ttl_ms * 1000, not_after_us)`；到期优先边界统一为 **`now_us >= abs_deadline_us`**。
- `payload_sha256` 对原始请求规范 JSON 计算；同一 `(strategy_id, book, generation, target_id)` 重发同哈希返回原 `TargetAck`（不延 TTL、不受默认配置变更影响），异哈希返回 `E_CONFLICT`。

### 4.2 `BookConfig` 与 `GenerationSpec`（配置即代次）

`BookConfig` 在 M1 作为策略代次内容随 `strat_deploy` 持久化（不再硬编码在静态 `qp.toml`）：
- **身份与资本**：`book: BookId`（M1 激活后固定不可改）、`capital_e4: PosI64`；
- **路由（M1 仅 `SPLIT`）**：`routes: tuple[RouteEntry{account_id, share_e8, allocation_e4}, ...]`（无重复账户，`∑ share_e8 == 10⁸`）；
- **标的池与业务**：`universe{markets, kinds, allow, deny}`、`enabled_biz: tuple[OrderBiz, ...]`；
- **下单策略**：`exec_default: ExecProfile`、`exec_allowed: dict[ProfileName, ProfileBounds]`；
- **配额与时效**：`max_gross_e4`、`max_name_e4`、`max_daily_buy_e4`、`max_orders_per_min`、`max_open_orders`、`max_cancels_per_min`、`max_signal_age_ms`、`max_ttl_ms`。

`GenerationSpec` = `{wheel_sha256: Sha256Hex, entry_point: ShortStr, env_id: Sha256Hex, params_hash: Sha256Hex, book_cfg_hash: Sha256Hex}`，其规范化哈希为 `spec_hash`。`entry_point` 只存在于代次记录中。

## 5. 统一策略接口契约与声明式触发（`strategy_api.py` / `model/trigger.py`）

> `packages/qp-strategies` 内部的模块划分、具体策略实现与信号因子结构**推迟设计**。本文仅冻结平台与策略之间的唯一边界；接口验证使用合成最小 wheel。`STRATEGY_API_VERSION = 1`。

1. **静态发布与入口点**：策略代码随本仓库发布打包为静态 wheel + `<wheel>.lock.txt`，在 `quant_platform.strategies` entry_point 组下声明入口点（`StrategyEntryPoint`：`Params` + `create()`）；目录扫描只读 wheel `METADATA` 与 `entry_points.txt`，不执行策略代码。
2. **参数 Schema 与纯函数触发计划**：
   - 入口点暴露 msgspec `Struct` 类型 `Params`，同时驱动 Web 表单 Schema（`describe.json`）与宿主启动校验（`ctx.params`）；
   - 入口点可选实现纯函数 `trigger_plan(params: P) -> TriggerPlan`（`PlannedEntryPoint`，不做 I/O、不读时钟、不取随机数），作为策略触发集合的唯一来源（Web、book 配置、`on_start` 均不另写日程）；`plan_hash = sha256(规范化 TriggerPlan)` 不进入 `spec_hash`；
   - `TriggerPlan{schedules: tuple[ScheduleSpec, ...], windows: tuple[WindowSpec, ...]}`：
     - **定点触发** `ScheduleSpec{id, at: HH:MM:SS, max_delay_ms = 5000}`：按固定 UTC+8 交易所本地时间（`rules.at_us`，与 OS 时区无关）每日至多一次；宿主按业务槽 `(strategy_id, book, trading_day, trigger_id, scheduled_us)` 与持久化单调已消费栅栏 `fence_us` 去重，晚启动跳过不补（`MISSED_START`），已就绪在 `max_delay_ms` 内派发、超阈记 `MISSED_LATE`，非首次启动栅栏不可用则停调记 `HALTED`；
     - **多周期 Bar 闭合触发** `WindowSpec{id, symbols, periods: tuple[TriggerPeriod, ...]}`（`TriggerPeriod = BarPeriod`，七个周期）：窗口按 A 股交易时段起点锚定（`rules.bar_windows`，见下表），普通窗 `[start, end)`、11:30/15:00 尾窗 `[start, end]`；同组同刻到期的周期合并成一次 `BarCloseEvent`（切片由短到长，不跨午休）；`rules.normalize_trigger_plan` 按 `TRIGGER_PERIOD_MINUTES` 排序周期（`"1d"` 记 240，只用于排序，不表示连续 240 分钟），校验唯一 `id`/时刻/关注集与容量上限：总标的数 `max_total_symbols = 2000`，单组格数 `len(symbols) × len(periods) ≤ max_window_cells = 8000`（使一帧 `WindowClose` 低于 4 MiB；七个周期的组至多 1142 个标的，四个周期及以下仍可到 2000）。

       | 周期 | 每日窗口数 | 边界 |
       |---|---:|---|
       | `1m` / `5m` / `15m` / `30m` / `60m` | 240 / 48 / 16 / 8 / 4 | 按各时段起点锚定；如 `60m` 结束于 10:30/11:30/14:00/15:00 |
       | `120m` | 2 | 09:30–11:30、13:00–15:00，两个都是尾窗 |
       | `1d` | 1 | `start = 09:30`、`end = 15:00`；成员是两个闭时段的并集，午休不属于它；只在 15:00 封一次 |

       事件先判是否落在某个闭时段 `[a, b]` 内，不在则不属于任何窗口；日内周期取 `k = min(⌊(t − a) / Δ⌋, n − 1)`，所以 10:30:00 归下一个普通窗，11:30:00、15:00:00 归尾窗。
3. **核心协议与可选能力（`resolve_trigger_plan` / `check_strategy_capabilities`）**：
   - **核心 `Strategy`**：`on_start`、`on_target_status`、`on_data_status`、`on_stop`（不保留 `on_timer` / `on_bar` / `on_quote`；`qp_contracts.algo.ExecAlgo.on_timer` 保持不变）；另提供空实现基类 `StrategyBase`；
   - **可选能力**：`ScheduleAware.on_schedule(ctx, ev: ScheduleEvent)`、`BarCloseAware.on_bar_close(ctx, ev: BarCloseEvent)`；声明了定点或窗口却未实现对应回调、或 `required_api_version > STRATEGY_API_VERSION` → 启动/校验直接报错（`E_TRIGGER_CAPABILITY` / `E_API_VERSION`），绝不静默降级。
4. **运行时上下文与安全边界**：
   - `StrategyContext`：`ctx.strategy_id`、`ctx.book`、`ctx.generation`（只读，本实例的账簿与代次）、`ctx.params`、`ctx.clock`（只读 `now_us()`，不加 `sleep_until`）、`ctx.calendar`（只读 `SessionCalendar`）、`ctx.triggers`（只读 `TriggerState`：`plan`, `slot(schedule_id)`, `last_released_end_us(window_id)`）、`ctx.rng`、`ctx.data`（受冻结快照约束的拉取式 `DataFeed`）、`ctx.state`（`BoundedKV`）、`ctx.files`（`ReadOnlyFiles`）、`ctx.book_view()`、`ctx.next_target_id()`（下一个未用的 `target_id`：账簿建链时报告的最大值与本实例已提交的最大值中较大者加 1）、`ctx.submit(target) -> TargetAck`、`ctx.withdraw(reason)`、`ctx.logger`；
   - **不完整窗口 FULL 拦截**：在 `ev.complete == False` 的 `on_bar_close` 回调里提交 `FULL` 目标时，必须为每个缺失或不完整标的显式写出 leg（`check_incomplete_window_target`，**不依赖本地 `book_view`**），否则 `ctx.submit` 立即抛 `IncompleteWindowError` 不发给 qp-exec；
   - **冻结回调快照**：每个回调派发前按连续交付水位冻结 `(feed_instance, visible_seq)`，回调内 `ctx.data.bars` 与 `ctx.data.history` 均只能读该快照，且 `target.asof_us <= visible_until_us`；定点触发按钟独立从不等 bar（14:50:00 回调看不到尚未封窗的 14:45–14:50 5m bar）；
   - **复权模式只在拉取时选择**：`ctx.data.bars(..., adjust_mode="NONE")` 与 `HistoryRequest.adjust_mode` 原样透传到 qp-data，§6.4 的读错误码原样交给策略；推送给 `on_bar_close` 的 bar 永远是 `NONE` 原价。

## 6. 核心端口协议（`qp_contracts.ports.*`）

`ports/__init__.py` 保持严格 0 字节；全部领域结构定义在 `model.*`，端口模块仅按职责显式导出。

### 6.1 公共流与观测类型、`BrokerCaps`（零 `float`）

- `ExecDomain{broker_id, gateway_id, identity}`；
- `SessionToken{domain, session_gen, conn_instance, authenticated_only: bool = False}`；
- `StreamCoord{domain, session_gen, account_id, epoch: str | None, segment: NonNegI64, seq: NonNegI64, pseq: NonNegI64 | None}`；
- `Observed[T]{value: T | None, obs_us: Int64 | None, fetched_us: Int64, freshness: Literal["FRESH","CACHED","UNKNOWN"], complete: bool}`；
- **`BrokerCaps`**：含 `biz`, `price_types`, `markets`, `instrument_classes`, `repay_amount_unit_e4`, `lookup_by_cid`, `stream_replay`, `snapshot_watermark`, `debts_observed_at`, `empty_list_watermark`, `session_bound_send: Literal["VERIFIED","UNVERIFIED"]`, `auth_metadata_before_replay: Literal["VERIFIED","UNVERIFIED"]`, `external_order_visibility`, **`orders_per_min: PosI64`**, **`cancels_per_min: PosI64`**（整数每分钟，取代浮点每秒，节流 85% 保持精确有理数）, `cancel_propagation_ms: NonNegI64`, `cancel_all_idempotent: bool = False`。

### 6.2 `BrokerPort`、G-SDK-1/2 与 C1/C2/C3 撤单栅栏

- **结果三分类**：`Placed{order, duplicate}` | `NotSent{source, phase, code, retryable}`（可证明未入队或 Gateway 落单前拒绝；撤单白名单含 `E_RISK_CANCEL_RATE`）| `Unknown{source, phase, code}`（其余一切；下单 `Unknown` 同事务立即关账户门、保留预占与互锁、默认不重发）。
- **前置门 G-SDK-1**：认证会话元数据（`gateway_id`, `seq_epoch`, `observe_all`）先于该会话任意 replay 回调交付；否则 `epoch=None` 且所有 `SERVER_RESYNC` 一律 `MANUAL_HOLD`。
- **前置门 G-SDK-2**：`place`/`cancel` 传入提交前读取的 `SessionToken`，适配器在首个挂起点前同步核对底层活跃连接实例 `conn_instance`，连接已结束或更换立即返回 `NotSent`，严禁跨重连排队。
- **三个独立撤单栅栏（均不代撤外部单）**：

| 栅栏 | 适用 | `current_session` | 额外条件 |
|---|---|---|---|
| **C1 紧急撤单** | P0（强停）、P1（减险、TTL 到期、策略宿主断线、旧目标被替换清理） | `require_live=False`（已认证即可，允许 `DEFERRED`） | 本账户、本身份、`cid` 已知、本地非终态；**不卡 `READY` 与新单门** |
| **C2 常规撤单** | P2（算法换槽/切片过期）、P3（算法追价） | `require_live=True`（必须 `LIVE`） | 账户 `READY`；P2 不卡新单门，P3 另需新单门 `OPEN`；受 `(strategy, book)` 撤单限额 |
| **C3 终态查回** | 仅 `CancelAck` 丢失补绑 `cancel_uid` | `require_live=False` | **仅限同域同 scope 下 `is_closed == 1` 且 `state_source == BROKER` 实证终态单**；未实证终态、活动单、`UNKNOWN` 严禁发 C3 |

### 6.3 `MonitorEventPort`、`ExecControlPort`、`MarketDataSource` 与 `DataFeed`

- `MonitorEventPort`（`ports.monitor`）：`visibility()`, `subscribe(sink, accounts, start)`, `scan_orders(...)`, `scan_trades(...)`, `account_view(...)`, `close()`——类型层面无 `place`/`cancel`。
- `ExecControlPort`（`ports.control`）：**唯一方法 `freeze(scope: FreezeScope, reason: FreezeReason, evidence: Evidence) -> FreezeAck`**（`FreezeReason`: `EXTERNAL_DIFF | FORCED_LIQUIDATION | SELLABLE_ENCROACHED | UNEXPLAINED_DEBT | WATCHDOG | OPERATOR`）。
- `MarketDataSource`（`ports.data_source`）：`caps() -> DataCaps`、`history(...)`、`subscribe_quotes(...)`、`dividend_factors(...)`，以及 `REFERENCE` 专属 `calendar(...)`、`instrument(...)`、`snapshot(...)`（携带外层 `age_ms`/`stale` 与 `ref_gen`）。`history(req)` 按 `req.adjust_mode` 向上游直取已复权的价格（平台从不本地复权），按 §6.4 门控拒绝的模式报 `E_ADJUST_UNSUPPORTED`，返回批次回显 `adjust_mode`；`dividend_factors(...)` 只作只读参考与锚日核对，qp-data 不缓存、不换算、不应用任何复权因子。
- `DataFeed`（`ports.datafeed`）：策略进程消费的**只拉取**行情端口（仅 `bars(..., require_single_source=..., adjust_mode="NONE")`、`history(...)`（模式在 `req.adjust_mode` 里），受每次回调冻结快照 `(feed_instance, visible_seq)` 约束，不含 `subscribe`/`on_status`）；同模块提供策略只读日历 `SessionCalendar` 及**宿主专用**窗口订阅端口 `WindowFeed`（`subscribe_windows(...) -> WindowSubscription{ack: WindowSubscribeAck, close()}`、`calendar()`、`sessions(day)`，传递 `WindowClose` 与 `FeedStatus`，绝不暴露给策略）。qp-exec 侧交易参考仍由 `qp_exec.ref.RefCache` 直接经 `qpx` 的 `MarketDataSource` 订阅（03 §5）。
- **时间戳不伪造**：`Quote.exch_ts_ms`、`Bar.bar_start_us/bar_end_us` 与成交 `trade_us` 只取产生它的那一刻本身（真实源的交易所时间，仿真源的仿真时钟时刻），永不改写为“现在”。仿真合成行情（`data.source = "sim"`，05 §4.4）的每笔报价都带其揭示时刻，开盘前没有成交就不发报价，收盘后重发的仍是最后一次揭示自己的时刻。

### 6.4 行情周期、复权模式与读错误码

**平台零本地复权**：复权价一律由上游数据源按请求的模式直接给出，平台不维护复权因子表、不做除权乘法或因子换算。`WindowClose`、`PeriodSlice`、`Bar` 不带复权模式，推送永远是 `NONE` 原价；撮合、账本和风控也只用原价。

**契约字段**（都有默认值，`omit_defaults` 下现有默认线格式不变；`HistoryRequest`、`BarBatch` 不在 `qp-link`/`qp-ctl` 的 schema 内，那两份 schema 只有触发计划摘要里的周期枚举随 `BarPeriod` 扩成七项）：

- `HistoryRequest.adjust_mode: AdjustMode = "NONE"`；
- `BarBatch.adjust_mode: AdjustMode = "NONE"`、`BarBatch.anchor_day: TradingDay | None = None`：`adjust_mode` 回显请求的模式；`FRONT` / `FRONT_RATIO` 批次必须带 `anchor_day`（读锚日 D，即价格所用的基准日，见 05 §2.4），其余模式必须为 `None`，构造时即校验；
- `DataCaps` 的三项历史能力（默认全关，由数据源按实测声明）：
  - `native_bar_periods: frozenset[BarPeriod] = frozenset()`：`history()` 原生给出、且边界符合 `bar_windows` 的周期；
  - `rollup_pairs: frozenset[tuple[BarPeriod, BarPeriod]] = frozenset()`：明确许可的同日历史上卷 `(目标周期, 子周期)`；子周期必须严格短于目标、同一目标至多一个许可（构造时即校验），不从“有原生子周期”推断；
  - `supported_adjust_modes: frozenset[AdjustMode] = frozenset({"NONE"})`：必须含 `NONE`。
  - 任何包装 `MarketDataSource` 的对象重建 `DataCaps` 时都要带上全部字段；`HeavyGateGuard.caps()` 逐字段透传，只覆盖 `heavy_gate` 与单次标的上限。

**`AdjustMode` 映射与 M1 门控**：

| `AdjustMode` | 含义 | QMT `dividend_type`（`rules.QMT_DIVIDEND_TYPE`） | TickFlow `adjust`（`rules.TICKFLOW_SDK_ADJUST_TYPE`） | M1 |
|---|---|---|---|---|
| `NONE` | 不复权（原价） | `none` | `none` | 开放 |
| `FRONT_RATIO` | 等比前复权（读锚日 D 当天的因子为 1.0） | `front_ratio` | `forward` | 开放（数据源须声明） |
| `FRONT` | 等差前复权 | `front` | `forward_additive` | 关闭 |
| `BACK` | 等差后复权 | `back` | `backward_additive` | 关闭 |
| `BACK_RATIO` | 等比后复权 | `back_ratio` | `backward` | 关闭 |

读请求只服务 `rules.effective_adjust_modes(caps) = caps.supported_adjust_modes & M1_ADJUST_MODES` 里的模式；`tick` 和七周期以外的周期只支持 `NONE`（`rules.check_adjust_mode`）。其余一律 `E_ADJUST_UNSUPPORTED`，数据源即使声明了 `BACK_RATIO` 也会被硬上限挡住。

**七周期与历史规则函数**（`rules.py`，实盘与回测共用，纯整数运算）：

- `BAR_PERIODS`、`TRIGGER_PERIOD_MINUTES`、`is_bar_period`；`trading_day_of_us(ts)`：UTC+8 的日期，不判断是否交易日；
- `bar_windows(day, period)`（含 `"1d"`）；`window_for_event_us` / `windows_for_event_us`：先判闭时段，再整数定位；`windows_enclosing(day, ts)`：数值上 `start < ts < end` 的窗口，午休里的时刻只命中 `1d`；`windows_touched(day, lo, hi)`：闭区间 `[lo, hi]` 内任一时段内时刻所属的窗口，`hi = None` 表示 +∞；`periods_due_at(day, end_us)`：在同一时刻到期的周期，由短到长；
- `rollup_bar(children, *, period, start_us, end_us)`：子 bar 必须同标的、同源、同一个更短的周期，全部定稿且完整，并恰好铺满父窗口在时段内的部分（日线按两个时段铺满，不要求午休有子 bar），否则抛错，由调用方把父窗口记成缺口；只用于历史层和回测数据集，实时层不上卷；
- `history_period_source(caps, period)`：`NATIVE` / `ROLLUP` / `None`（`None` 即 `E_UNSUPPORTED`）；`rollup_child`、`requires_anchor_day`、`DATA_ERROR_RETRYABLE`。

**行情读错误码**（`DataErrorCode`；qp-data、回测行情与策略宿主共用，原样交给策略）：

| 错误码 | 含义 | 能否重试 |
|---|---|---|
| `E_ADJUST_UNSUPPORTED` | 数据源未声明该模式、超出 `M1_ADJUST_MODES`，或 `tick`/词表外周期请求复权 | 否 |
| `E_ADJUST_RANGE` | 上游复权价非正或超出整数范围 | 否 |
| `E_BAD_DATA` | 上游负载损坏：缺列、非法类型、整日块未定稿、窗口边界不合法、回显的模式与请求不符 | 否 |
| `E_SNAPSHOT_EXPIRED` | 快照早于当前交易日的屏障，或读的过程中换了代 | 之后的回调可以 |
| `E_HISTORY_UNAVAILABLE` | 上游历史拉取失败、当日前缀拿不全，或 `FRONT_RATIO` 锚日核对失败 | 是 |
| `E_HISTORY_CONFLICT` | 被淘汰后重新加载的历史块与摘要不一致 | 否，需要换实例 |
| `E_UNSUPPORTED` | 需要上游定稿历史，而该周期既不是原生的也没有上卷许可 | 否 |
| `E_CAPACITY` | 单次读、历史层或摘要表超过上限；窗口订阅的格数超过 `max_window_cells` | 否 |
| `E_CALENDAR` | 日历没有覆盖到今天，没有读锚日 | 日历更新后可以 |

## 7. 共享 `qp_contracts.wire` 严格帧格式

`qp-link/1` 与 `qp-ctl/1` 共用同一套无业务依赖的帧编解码（`qp_contracts.wire`）：
- **帧格式**：`[4 字节无符号大端 body 长度][msgpack body]`；`max_frame_bytes` 指 body 长度，默认 **4 MiB（4,194,304 B）**；`FrameDecoder` 读到长度头后、分配 body 缓冲前即拒绝 `0` 或超限帧（`E_FRAME_TOO_LARGE`/`E_BAD_FRAME`）。
- **信封**：`Envelope{v: Literal[1], t: str, id: PosI64 | None, ts_us: Int64, p: msgspec.Raw}`。
- **严格 `prescan`**：嵌套深度 ≤ 32；拒绝重复 map 键、非字符串 map 键、msgpack `float`/`bin`/`ext`、超 int64 整数、非法 UTF-8、任何 ASCII 控制字符（`U+0000–U+001F`、`U+007F`）及尾随字节。

## 8. 策略宿主 ↔ qp-exec 线协议：`qp-link/1`

### 8.1 传输与派生握手（`qp-exec init → 宿主校验 → hello → welcome`）

```mermaid
sequenceDiagram
  participant EXEC as qp-exec (qp-link 服务端)
  participant Boot as 策略宿主 qp_boot.py (-I -S)
  participant Host as 策略宿主 qp_cli.host + Strategy

  EXEC->>Boot: 派生子进程 (继承 Job + 继承二进制 stdio 管道)
  Note over Boot: 挂载任何目录之前先复制私有协议流<br/>标准 stdin→空设备, stdout→日志, stderr→crash.log
  Boot->>Host: 仅挂载 env:env_id 并核对 manifest.json 后进入宿主
  EXEC->>Host: init (strategy_id, book, generation, run_id, entry_point, params_canonical, params_hash, spec_hash, feed)
  Note over Host: 核对 sha256(params_canonical)==params_hash<br/>验证 entry_point 存在并通过 Params 严格解码
  Host->>EXEC: hello (strategy_id, book, run_id, generation, spec_hash, host_ver, codecs)
  Note over EXEC: 逐项比对派生登记 + 按 strategy_id 获取内存租约 conn_gen
  EXEC->>Host: welcome (session_id, conn_gen, active_generation, book_ver, last_target_id, hb 参数, exec_state)
  loop OPEN 运行期 (HI 队列优先 FIFO, LO 按键合并)
    Host->>EXEC: target (id 严格递增, StrategyTarget) [HI]
    EXEC->>Host: target_ack (ACCEPTED/REJECTED, payload_sha256, book_ver) [HI]
    EXEC-->>Host: target_status / book_view [LO 合并]
    Host-->>EXEC: hb (HostHeartbeat) [LO]
    EXEC-->>Host: hb (ServerHeartbeat) [LO]
    opt qp-data 重启换端口
      EXEC->>Host: feed_changed (addr, instance) [HI 有序]
    end
  end
```

- **传输**：M1 实盘使用 qp-exec 派生子进程时**继承的二进制 stdio 管道**（无管道名可误连，Windows 与 POSIX 同构）；离线回测与单元测试使用内存回环 `loopback.shuttle`。宿主在挂载环境前必须先复制私有协议流并隔离普通 stdin/stdout（01 §4.2）。
- **握手顺序（qp-exec 主动发起）**：
  1. qp-exec 发送 `init{strategy_id, book, generation, run_id, entry_point, params_canonical, params_hash, spec_hash, feed{addr, instance}}`；
  2. 宿主校验 `sha256(params_canonical) == params_hash`、入口点存在于当前封存环境、通过 `Params` 解码并完成触发计划规范化与能力核对，随后回复 `hello{strategy_id, book, run_id, generation, spec_hash, host_ver, codecs, api_version?, plan_hash?, plan_summary?}`（后三项为可缺省观测字段）；
  3. qp-exec 逐项比对 `run_id`、`strategy_id`、`book`、`generation`、`spec_hash` 并获取按 `strategy_id` 索引的内存租约 `conn_gen = "<exec_boot_id>:<n>"`，随后发送 `welcome{session_id, conn_gen, active_generation, book{book, last_target_id, book_ver}, hb_interval_ms, hb_timeout_ms, limits, exec_state}`。
  4. `init` 后限时无 `hello`、重复 `init`/`hello`、`welcome` 前收到业务帧 → 立即关闭会话并回收子进程。

### 8.2 消息分级、心跳与 `feed_changed`

| `t` | 方向 | 级别 | 说明 |
|---|---|---|---|
| `init` / `hello` / `welcome` / `reject` | 双向握手 | HI | 建链与拒绝 |
| `target` / `withdraw` | H→S | HI | 必须带单调递增信封 `id`；`target` 载荷解码失败保持连接并回 `reject{E_INVALID_TARGET, ref_id}` |
| `target_ack` / `control` / `feed_changed` / `bye` | S→H（`bye` 双向） | HI | `feed_changed{addr, instance}` 通知策略宿主 `qp-data` 重启后的新地址（重置累计量并向策略发 `GAP`）；`bye` 必为最后一帧 |
| `hb`（双向各异载荷）/ `target_status` / `book_view` | 双向 | LO | 按键合并（`"hb"`、`("ts", target_id)`、`"book_view"`），只保留最新值；`HostHeartbeat` 可选携带 `triggers: TriggerCounters` 观测计数 |

- 出站队列先 HI（FIFO，满则 `E_BACKPRESSURE` 断连）后 LO；任何入站帧刷新 `last_rx_us`，超时 `hb_timeout_ms` 断连并触发 P1 清理该策略挂单；OPEN 态遇到未知 `t` 忽略（前向兼容）。M1 禁用 `link_outbox`。

## 9. 本机控制与观测协议：`qp-ctl/1`

### 9.1 传输、防错接与公共写语义

```mermaid
flowchart TB
  subgraph CLI_WEB["本机客户端 (qp-web / qp CLI)"]
    CR["Conn-R: 读与 watch 连接<br/>(2s ping 判活)"]
    CW["Conn-W: 专用写连接<br/>(透传 ctx + request_key)"]
  end

  H["握手防错接: hello(env, execution_group, db_id, proto_minor)<br/>不符即 reject; 双连接 welcome 须同 boot_seq"]

  subgraph READ["只读路径 (零阻塞 Actor)"]
    SNAP["提交后不可变内存快照<br/>(runtime_info / gates / catalog)"]
    RO["独立 WAL 只读连接线程<br/>(activity / audit_tail / generations)"]
    WATCH["watch 失效键集合合并<br/>(有界队列, 慢消费者直接断连)"]
  end

  subgraph WRITE["写请求串行管线"]
    W1{"1. 校验 ctx<br/>(env/group/db_id/boot_seq)"}
    W2{"2. 生命周期闸门<br/>STOPPING 拒全写<br/>DRAINING 仅许 abort/freeze"}
    W3{"3. 查 audit_log.request_key<br/>(比较服务端重算摘要 D)"}
    W4{"4. 精确版本 CAS<br/>(或状态幂等判定)"}
    W5["5. 单事务原子写入<br/>audit_log + 业务变更 (+ long_operations)<br/>COMMIT(FULL) 后返回结果或 ACCEPTED+op_id"]
    E_CTX["返回 E_STALE_CONTEXT"]
    E_STOP["返回 E_STOPPING"]
    E_REPLAY["同键同 D: 返回首次 result_json<br/>同键异 D: 返回 E_CONFLICT"]
    E_CAS["版本/前提不符: 返回 E_CONFLICT / E_BUSY"]
  end

  CR & CW --> H
  H -->|"读 / watch"| SNAP & RO & WATCH
  H -->|"写 req"| W1
  W1 -->|"不符"| E_CTX
  W1 -->|"通过"| W2
  W2 -->|"拦截"| E_STOP
  W2 -->|"放行"| W3
  W3 -->|"命中历史键"| E_REPLAY
  W3 -->|"新请求"| W4
  W4 -->|"失配"| E_CAS
  W4 -->|"通过"| W5
```

- **传输**：仅监听 **`127.0.0.1:<端口>`** 回环 TCP（stdlib asyncio），共用 `qp_contracts.wire` 严格帧。**内部无鉴权，统一提供单套全量视图**；未知 `t` 关闭连接，写动作 `params` 设置 `forbid_unknown_fields=True`。
- **握手防错接**：`hello{client, proto_minor, expected_env, expected_execution_group, expected_db_id?, capabilities?}` → `welcome{env, execution_group, db_id, boot_seq, exec_boot_id, proto_minor, lifecycle_state, limits, server_us, capabilities?}`；环境、执行组、`db_id` 或主次协议不兼容即 `reject`（防止仿真与实盘误连）。
- **次版本**：`CTL_PROTO_MINOR = 1`。线上缺 `proto_minor` 一律按固定常量 `CTL_PROTO_MINOR_ABSENT = 1` 解释（两处默认值引用它，而不是 `CTL_PROTO_MINOR`）；发送方总是写 `CTL_PROTO_MINOR`，只有值为 1 时被 `omit_defaults` 省略。服务端对 `hello.proto_minor` 不符回 `reject{E_MISMATCH}`；客户端对 `welcome.proto_minor` 不符同样以 `E_MISMATCH` 关闭。
- **能力协商**：`CTL_CAPABILITIES` 列出本版契约定义的全部令牌（`audit_receipt`, `bounded_intents`, `current_targets`, `data_maint`, `err_detail`, `long_scope`, `pause_cancel_open`, `resume_preview`, `scoped_writes`, `switch_cas`）。每端只声明自己真正实现的子集（`CtlServerIdentity.capabilities`、`CtlClient(capabilities=…)`，默认都为空）；`welcome.capabilities` 是二者交集（排序、忽略未知与重复令牌），按连接保存。客户端收到不属于自己所发集合的令牌即 `E_PROTOCOL` 关闭。**缺失一律按不支持处理**，不得用字段的业务默认值（`()`、`None`、`false`）推断对端能力。能力为空时握手字节与旧版逐字节相同。
- **错误详情**：`CtlResp.detail: CtlErrDetail{reason?, operation_id?} | None`，只在 `status = "ERR"` 时允许（`OK` 带 `detail` 解码即失败）；`E_BUSY` 用 `operation_id` 指向占用者，其余拒绝用固定短码 `reason`（如 `VERSION_MISMATCH`、`REQUEST_KEY_DIGEST_MISMATCH`）。客户端事件 `CtlResponseReceived` 附带应答帧的 `Envelope.ts_us`。
- **范围（`scope_key`）**：每个动作在注册表里带 `scope_kinds` 与 `scope_source ∈ {FIXED_GLOBAL, PARAMS, CHOSEN, DB}`（表见 §9.3）。服务端在信封校验阶段用 `check_scope` 检查：范围类型不在允许集合、或与参数唯一决定的范围（`expected_scope_key`）不等 → `E_SCOPE{field: "scope_key"}`，不进事务；`DB` 类由 qp-exec 在写事务内对真实行核对。读与 `watch` 只接受 `GLOBAL`。视图与 `audit_tail.scope` 中的范围串类型为 `ScopeKeyStr`（与 `ShortStr` 同形、上限 96 字符，`BOOK:<64>:<16>` 共 86 字符），语法另由 `parse_scope_key` 严验。
- **保留请求键**：以 `sys:` 开头的 `request_key` 留给 qp-exec 自己的确定性系统审计行；外部写请求与 `audit_receipt` 查询使用这种键一律 `E_INVALID_PARAMS{field: "request_key"}`。
- **公共写语义（全写动作统一）**：
  1. **实例上下文 `ctx{env, execution_group, db_id, boot_seq}`**：由发起方（浏览器或 CLI）传入当时所见值，qp-exec 逐项比对，不符返 `E_STALE_CONTEXT`；
  2. **持久请求键 `request_key`**：每次人为确认生成一次；服务端计算规范摘要 `D`（覆盖动作、规范化 `scope_key`、目标标识、期望版本、参数与证据摘要）。先按 `audit_log.request_key` 查重（同键同 `D` 返回首次业务结果，同键异 `D` 返回 `E_CONFLICT`），再做精确版本 CAS；不跨 `boot_seq` 重放；
  3. **生命周期闸门**：`DRAINING` 仅允许针对当前 `(boot_seq, shutdown_attempt)` 的 `shutdown_abort` 与 `freeze`；`STOPPING` 及之后拒绝**全部**写动作；
  4. **长动作**：`strat_start` / `strat_stop` / `strat_restart` / `strat_switch` / `shutdown` / `data_maint` 同步受理返回 `ACCEPTED + operation_id`，受理与终结各记一条 `audit_log`（以 `operation_id` 关联），终态 `SUCCEEDED | FAILED(reason) | TIMED_OUT | INTERRUPTED`；同策略同时至多一个活跃长动作，`data_maint` 全局至多一个（冲突返 `E_BUSY{operation_id}`）。

### 9.2 全量视图与 `watch` 订阅

单套全量视图（均从不可变提交后快照或独立只读 WAL 连接读取，绝不阻塞 Actor）：

| 视图 | 用途与上限 |
|---|---|
| `runtime_info` | 固定分段（`env`, `db_id`, `config`, `lifecycle`, `loop`, `journal`, `sessions[]`, `ref`, `recon`, `alert`, `ctl`, `gateway`, `data`）+ 有界数组（`actors[]≤64`, `children[]≤策略上限+2`, `data.sources[]≤16`）；`data` 另带可选 `config_sha256`、`feed_instance`、`cache`（`DataCacheBriefView` 固定计数器）与 `maint_ops`（该 qp-data 实例可执行的维护操作），旧版 qp-data 不报即缺省；这些字段只在健康帧的 `feed_instance` 等于受监管进程宣告就绪时的实例时才转交（端口可复用，实例不复用）；另有 qp-exec 本轮启动以来 stdio 控制通道的计数 `stdio_rejected_frames`（被拒的行）与 `stdio_unknown_frames`（跳过的未知类型帧），缺省 0；每分段带 `obs{state: DISABLED\|UNOBSERVED\|OK\|STALE, sampled_us}`；编码 ≤ 128 KiB |
| `account_gates` / `book_ledger` / `open_intents` | `LedgerReadPort` 交易门、子账本、活动单；`open_intents` 另带 `truncated?`、`total?`（`bounded_intents`：超过 512 条按 `(created_us, cid)` 升序截断；`truncated is None` 表示完整性未知） |
| `barriers` / `baselines` / `ledger_detail` / `risk_and_queues` | 屏障、水位与回放标记（`trusted_origin` 只给合取结果与原始输入，不做逐项诊断；`WatermarkRowView.observe_all?` 只是当前事实）、基线与未核销异常、全量现金/持仓/预占/互锁、四级暂停与 P0–P3 队列。三种屏障相关行各带 `domain?: ExecDomain`，屏障行另带 `segment?`，对照键为 `(domain, account_id, segment)`，任一缺失不得并排对照。`BarrierRowView.state` 线上保持 `ShortStr`，识别用枚举 `BarrierState`（未知值按未闭合处理） |
| `strategy_sessions` / `strategy_catalog` / `strategy_generations` | 进程/租约/`link` 背压与可选触发计划摘要/计数（`api_version`, `plan_hash`, `plan_summary`, `triggers`）、`current_targets[]{book, generation, target_id, state, state_ver, blocked}` 与 `loop_lag_ms?`/`data_lag_ms?`（`current_targets`：每个在册策略恰一行，`()` 表示确无活动目标）；三独立状态、`last_run` 与 `book_ver?`（`switch_cas`：`None` 表示还没有 book 行）；代次分页（`limit≤50`） |
| `config_blob` / `platform_config` / `target_detail` | 参数或 book 配置规范原文（≤64 KiB）、静态平台配置（无凭据）、目标逐腿路由与算法进度 |
| `activity` / `audit_tail` / `data_subscribers` / `operation(s)` / `env_refs` | 游标分页历史（`limit≤200`）、含 `BOOK` 范围的审计尾部、`qp-data` 订阅者分页、长动作查询、环境引用展示 |
| `resume_preview{pause_id, pause_ver}` | 解除一条 `MANUAL` 暂停的影响预览：同一观察点下的其他生效暂停、受影响账户（账户级与标的级未闭合屏障）、策略与当前目标、每条（策略, book, 账户）路径的剩余门（`blockers` / `new_target_blockers`，后者不含只与当前目标有关的三项）、按标的升序的逐腿屏障命中 `(barrier_id, barrier_state_ver)`、`may_trade` / `open_for_new` / `last_gate`；超出上限时 `complete = false` 加 `incomplete_reason`。`evidence_digest = resume_preview_digest(view)`：去掉 `as_of_us` 与它自己后对完整视图做排序键 JSON 的 SHA-256。不符合 `MANUAL`/`ACTIVE`/版本的暂停整个读报错 |
| `audit_receipt{request_key}` | 按请求键查一条写的首次已提交结果：`COMMITTED` 时带审计行、`digest`、`same_boot` 与**恰好一个**按动作投影的结果字段（`pause` / `freeze` / `deploy` / `accepted` / `barrier` / `ok`），长动作另附当前 `operation`；`NOT_FOUND` 只有 4 个键，含义是“截至此刻未见已提交记录”（从未到达、被拒绝、尚未提交三者无法区分），不等于“未执行” |

- **`watch` / `unwatch`**：主题包括 `gate_changed`, `barrier_updated`, `unknown_detected`, `anomaly_logged`, `strategy_changed`, `pause_changed`, `lifecycle_changed`, `module_changed`, `ledger_changed`, `operation_changed`, `audit_appended`；`watch` 应答带各主题当前 `topic_ver` 作为先订阅后取快照栅栏；队列内按主题合并受影响键集合（超限退化为整主题失效），慢消费者直接断连不反压 Actor。

### 9.3 写动作与幂等/CAS 矩阵

| 动作 | 幂等类别 | 钉住（除 `ctx` 与 `request_key` 外） | 入口限制 |
|---|---|---|---|
| `strat_validate` | 只读无副作用 | — | Web + CLI |
| `strat_deploy` | 登记（内容寻址） | `strategy_id`, `expected_latest_generation`（新建为 `null`） | Web + CLI |
| `strat_switch`（长） | 版本 CAS | `strategy_id`, `target_generation`, `expected_active_generation`, `expected_book_ver`（首次均 `null`） | Web + CLI |
| `strat_start`（长） | 版本 CAS | `strategy_id`, `generation`, `expected_desired_ver` | Web + CLI |
| `strat_stop` / `strat_restart`（长） | 版本 CAS | `strategy_id`, `generation`, `expected_desired_ver`, `run_id` | Web + CLI |
| `withdraw` / `data_restart` | 版本/实例绑定 | 完整目标键 / `qp-data` `run_id` | Web + CLI |
| `data_maint`（长） | 实例绑定 | `qp-data` `run_id` + `feed_instance` | Web（`POST /api/actions/data-maint`，限频 6 次/分）+ CLI |
| `pause` / `freeze` | 状态幂等 | —（`pause(cancel_open=true)` 遇无撤单旧暂停必增 `pause_ver` 并撤单；`freeze` 新证据必增 `state_ver`） | Web + CLI |
| `shutdown`（长） / `shutdown_abort` | 状态幂等 / 轮次绑定 | — / `shutdown_attempt`（仅 `DRAINING` 接受） | Web + CLI |
| `resume`（`MANUAL`） | 版本 CAS | `pause_id`, `pause_ver`, `require_kind="MANUAL"`（qp-exec 核对库内真实 `kind`） | Web（带预览）+ CLI |
| `resume`（`SHUTDOWN`/`EMERGENCY`）、`shutdown_verify`、`barrier_close`、`unfreeze` | 版本 CAS + 核验/柜台证据 | 精确 `pause_id/pause_ver` 或 `barrier_id/state_ver` + 本地导入证据文件 | **仅 CLI**（无 Web 路径） |

**动作 → 范围**（`ActionSpec.scope_kinds` / `scope_source`；黄金向量 `golden/ctl/write_scopes.json`）：

| 动作 | 允许的范围类型 | 来源 | 必须等于 |
|---|---|---|---|
| `pause` | GLOBAL, ACCOUNT, STRATEGY, BOOK | CHOSEN | 调用方显式选择；`SYMBOL` → `E_SCOPE` |
| `freeze` | ACCOUNT, SYMBOL | PARAMS | `ACCOUNT:<account_id>` 或 `SYMBOL:<account_id>:<symbol>` |
| `resume`, `shutdown_verify` | GLOBAL, ACCOUNT, STRATEGY, BOOK | DB | 库中该暂停行的 `scope_key` |
| `barrier_close` | ACCOUNT | DB | `ACCOUNT:<屏障的 account_id>`，且屏障为账户级 |
| `unfreeze` | SYMBOL | DB | `SYMBOL:<account_id>:<symbol>`，且屏障为标的级 |
| `strat_deploy/switch/start/stop/restart` | STRATEGY | PARAMS | `STRATEGY:<strategy_id>` |
| `withdraw` | BOOK | PARAMS | `BOOK:<strategy_id>:<book>` |
| `data_restart`, `data_maint`, `shutdown`, `shutdown_abort` | GLOBAL | FIXED_GLOBAL | `GLOBAL` |

`DB` 类在写事务内按固定次序核对：行不存在 → `E_NOT_FOUND`；范围不等 → `E_SCOPE`；种类/状态不符 → `E_CONFLICT{reason}`；版本不符 → `E_CONFLICT{VERSION_MISMATCH}`。摘要 `D` 覆盖 `(action, scope_key, 完整 params)`，因此同一请求键不得换范围重发；既有 15 个写 Params 的黄金摘要不变。

**`data_maint`（qp-data 历史缓存维护）**：`DataMaintParams{run_id, feed_instance, op, source_id, symbol, period, adjust_mode, start_day, end_day, reason}`，`op ∈ {VERIFY, PREFETCH}`（`VERIFY` 重拉上游逐日比对缓存或淘汰摘要、不写缓存；`PREFETCH` 按读穿同一规则载入历史整日块），`period` 为七周期之一，`adjust_mode ∈ {NONE, FRONT_RATIO}`。解码即校验日期区间：两端须为真实公历日、`start_day ≤ end_day`，含首尾的自然日跨度 `1d` ≤ 366、分钟周期（含 `120m`）≤ 31，否则 `E_INVALID_PARAMS`；`end_day` 早于读锚日由 qp-data 校验。受理返回 `AcceptedOpResult{operation_id = "dm-" + 24 位小写 hex}`，回执字段为 `accepted`。逐日结果与检视视图（`DataInspectSummary`、`DataSeriesPage`、`DataBlocksPage`、`CachedRowsView`、`DataMaintResultView` 等）定义在 `qp_contracts.model.data_inspect`，由 `qp-data` DataFeed 只读请求提供，不经 `qp-ctl`；其中块摘要字段一律为 `Hex8`。

qp-exec 受理次序：生命周期闸门（`DRAINING` / `STOPPING` 返 `E_STOPPING`）与 `request_key` 重放之后，在写事务内依次核对——qp-data 未处于 `LIVE` → `E_CONFLICT{field=run_id, reason=DATA_NOT_LIVE}`；`run_id` 不符 → `E_CONFLICT{field=run_id, reason=RUN_ID_MISMATCH}`；`feed_instance` 不等于受监管进程宣告就绪时的实例 → `E_CONFLICT{field=feed_instance, reason=INSTANCE_MISMATCH}`；`op` 不在该实例健康帧声明的 `maint_ops` 内 → `E_UNSUPPORTED{field=op}`；已有活跃 `data_maint` → `E_BUSY{operation_id}`。受理落库为 `ACCEPTED`/`QUEUED`，提交后才经 qp-data stdin 发出命令（只发给受理时钉住的实例，绝不重发）：
- `maint_ack` → `RUNNING`/`DATA_RUNNING`；`maint_result` → `SUCCEEDED(reason=摘要)` 或 `FAILED(reason=错误码)`；`NONE` 复权的结果含 `CONFLICT` 日时另发一条 `WARN data_history_conflict`（`FRONT_RATIO` 冲突可能只是上游复权尚未同步，只在界面展示）。
- 由 qp-exec 自行终结：命令写不进管道（实例已变、管道断开或 2 s 内未排空）→ `FAILED(DATA_CHANNEL)`；qp-data 进程退出 → `FAILED(DATA_RESTARTED)`；180 s 内无结果 → `TIMED_OUT`，并尽力发一次 `maint_cancel`；`shutdown` 进入 `DRAINING` 的同一事务内终结活跃维护为 `FAILED(SHUTDOWN)`（不阻塞 `commit_drain`），提交后尽力 `maint_cancel`。
- 每次终结各记一条 `data_maint_finish` 审计并至多生效一次；终态之后到达的 ack/结果一律丢弃。维护只动 qp-data 历史缓存，不向策略发 `feed_changed`，订阅者既不会收到 `GAP` / `SOURCE_CHANGED`，读到的 bar 也不变。
