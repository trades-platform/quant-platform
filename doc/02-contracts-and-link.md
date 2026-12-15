# 02 · 领域契约（qp_contracts）与 L3↔L2 线协议 qp-link/1

> 本文是**数据类型、端口签名和线协议**的唯一口径。执行语义见 03，持久化与恢复见 04，数据/监控/仿真的实现见 05。
> 所有结构均为 `msgspec.Struct(frozen=True, kw_only=True, omit_defaults=True)`。入站解码采用严格模式：嵌套深度不超过 32，拒绝重复键，整数必须落在 int64 范围内。字段遇到 `None` 一律表示“缺失”，**绝不等同于 0**。

## 1. 模块布局

| 模块 | 内容 |
|---|---|
| `qp_contracts.ids` | 受约束的标识与标量类型 |
| `qp_contracts.money` | 定点数运算（与 qmt-gateway `domain/money.py` 逐位一致，用黄金向量对拍） |
| `qp_contracts.enums` | 平台自有枚举 |
| `qp_contracts.rules` | 纯函数规则表：BizGroup 解析、申报单位/tick、T+1、费用上界、权重换算 |
| `qp_contracts.model` | 目标、意图、委托、事实、视图、能力 |
| `qp_contracts.ports` | 全部 Port（`typing.Protocol`） |
| `qp_contracts.strategy_api` | `Strategy` / `StrategyContext` |
| `qp_contracts.algo` | 下单算法插件接口：`ExecAlgo`（Protocol）、`AlgoAction`、`AlgoContext`（实现与注册表在 `qp_exec.algo`，见 03） |
| `qp_contracts.link` | qp-link/1 的帧定义、编解码、sans-IO 状态机（客户端/服务端），以及仅基于 stdlib 的 asyncio 流适配器 |

## 2. 标识与定点数

### 2.1 标识

| 类型 | 约束 | 说明 |
|---|---|---|
| `StrategyId` | `^[A-Za-z][A-Za-z0-9_.-]{0,63}$` | 平台策略 ID；Gateway 看不到它，在 Gateway 中只有 `qpx-<execution_group>` |
| `BookId` | `^[a-z0-9_]{1,16}$` | 策略子组合；M1 每个策略只有一个配置 book（默认 `main`）。**不同策略可以使用同名 book**，所以 book 只能与 `strategy_id` 一起出现（见下方键规则） |
| `ProfileName` | `^[a-z0-9_]{1,32}$` | ExecProfile 名称 |
| `BrokerId` | `^[a-z0-9_]{1,16}$` | BrokerPort 实例，如 `qmt_htsc`、`sim` |
| `AccountId` | `^[a-z0-9_]{1,32}$` | 平台逻辑账户，与物理账户一一对应；默认与 Gateway 逻辑账户同名 |
| `ClientKey` | `^[A-Za-z0-9_.:-]{1,64}$` | cid / cancel key，与 Gateway 的 `ClientKey` 相同 |
| `Symbol` | `^\d{6}\.(SH\|SZ)$` | A 股规范代码；`.BJ` 暂不支持 |
| `Generation` | int64，≥ 1 | 策略代次 |
| `TargetId` | int64，≥ 1 | 在 `(strategy, book, generation)` 内严格递增 |
| `TradingDay` | `^\d{8}$` | 交易日（按交易日历，而不是时区日期） |
| `RepaySymbol` | `^[0-9A-Za-z._]{0,16}$` | 只用于 `DIRECT_REPAY` 的专用还款代码，与 Gateway 的 `DIRECT_REPAY_SYMBOL_RE` 一致；可以为空 |
| `SourceId` | `^[a-z0-9_]{1,32}$` | 数据源实例，例如 `qmt_qpd`（经 qmt-gateway 的 qpd 身份）、`tickflow`（外部行情 API）。出现在 Quote、Bar 和 DataStatusEvent 上 |

**键规则**（精确限定，不是“所有键都带 book”）：
- **book 归因键**一律使用 `(strategy_id, book)`：目标、分账/子账本、预占归属、book 配额。
- **活动单与策略级配额**的键必须包含 `strategy_id`：活动单索引（`(account_id, strategy_id, book, symbol)`）、按策略的撤单/发单配额、断线清理范围。
- **账户级资源**（现金、可卖量、互锁登记、账户撤单桶）以 `account_id`（及 `symbol`）为键，不带 book。

### 2.2 定点数

| 后缀 | 刻度 | 用于 |
|---|---|---|
| `_e4` | 1 元 = 10 000 | 价格、金额、费用、资产、负债 |
| `_e8` | 1.0 = 10⁸ | 无量纲高精度值：权重、复权因子 |
| `_bp` | 1 bp = 10⁻⁴（1% = 100） | 费率、滑点、维持担保比例（与 Gateway `maintenance_ratio_bp` 同义） |
| `qty` | 整数股/张 | 数量 |
| `_us` / `_ms` | 微秒 / 毫秒 | 时间；交易所时间用 `exch_ts_ms` |

规则：
- 契约中**禁止 float**。唯一的十进制入口是 `to_e4(str | Decimal)`，小数位超过 4 位即报错。`notional_e4 = price_e4 × qty`；`avg_price_e4 = (2·amount + q) // (2q)`；滑点：买方向上取整，卖方向下取整（与 Gateway 同式）。
- **统一字段名**：最小价位 `tick_e4`（qp_broker_qmt 从 Gateway 的 `price_tick_e4` 映射过来）；内部划转价 `cross_px_e4`（M2）；平台模型中的价格字段写作 `*_px_e4`，与 Gateway 对接的委托字段沿用 `price_e4`/`protect_price_e4`；时间字段一律带 `_us` 或 `_ms` 后缀，比较前先换算到同一单位。
- 权重换算：`target_shares = trunc(weight_e8 × capital_e4 / (10⁸ × ref_px_e4))`，向 0 截断为**整数股**。这里**不**按申报单位取整——申报单位取整放在路由和过零之后（§3.3 第 5 步）。`ref_px_e4` 取自交易参考源 `DataFeed.ref_quote()`（§6.8）。
- **费用**：`FeeSchedule` 来自券商合同配置，不硬编码。
  - **预占上界** `fee_upper_bound_e4(side, px_e4, qty, n_orders)`：按“每笔最低佣金 × 委托笔数（含切片）+ 各分项**向上取整**到分”计算，只用于预占。
  - **预估值** `fee_est_e4`：按券商规则 ROUND_HALF_UP，只用于展示和盈亏预估，不得用于预占。
  - 观测值分开记录：成交回报中的佣金 `commission_obs_e4`（Gateway 字段可能为 None，并且**不保证**包含全部税费；账本须用缺失标记区分“未观测到佣金”和“观测到 0”）、券商结算实收 `fee_settled_e4`、调整 `fee_adj_e4`（带归属与原因）。
  - 不允许用一个容忍度把无法解释的差额自动抹平。
  - **费用归属**：M1 没有共享子单，每张子单的费用（预估、观测、结算、调整）**全部**归它唯一的 `(strategy, book)`，不存在“费用超分”。结算差额记为该 book 的 `fee_adj_e4`，并写审计。无法对应到任何一张本身份子单的费用，记入该账户的 UNALLOCATED 费用桶并告警。
  - **M1 费用与预算止损**：分为两档，相互独立地触发（与 03 一致）：
    - **A 档：单片超预占上界（`FEE_OVERFLOW`）**。任何一片观测到的佣金或结算费用超过该子单的 `fee_upper_bound_e4`，说明 FeeSchedule 配置偏低、预占不足。立即冻结该**账户的全部新开仓**（`OPEN_*` 分组），减仓和撤单不受影响，同时告警。差额照常记入该 book 的 `fee_adj_e4`。恢复条件：修正 FeeSchedule 配置，并由运维（S3-admin）确认。
    - **B 档：book 超预算，或者 book 现金为负**——两个条件**任一**满足就触发，不要求同时满足，也不要求由 A 档引起。暂停该 `(strategy, book)` 的**新开仓**，平仓和减险照常允许。恢复条件：追加预算，或者人工核销。

    两档冻结都持久化，L2 重启后仍然有效。
  - **M2 共享子单的分摊**（03 须与此一致）：按各 book 在该笔成交中分得的**成交金额**比例分摊，用最大余数法使总和守恒；余数相同时，按 `(strategy_id, book)` 的字典序决定归属。

## 3. 枚举与业务分组

### 3.1 平台枚举

| 枚举 | 取值 | 说明 |
|---|---|---|
| `AccountType` | `STOCK`、`CREDIT` | 遇到未知值直接拒绝 |
| `OrderBiz` | `BUY`、`SELL`、`COLLATERAL_BUY`、`COLLATERAL_SELL`、`MARGIN_BUY`、`SHORT_SELL`、`SELL_TO_REPAY`、`BUY_TO_RETURN`、`RETURN_STOCK`、`DIRECT_REPAY` | 字符串值与 Gateway 相同；由 `qp_broker_qmt` 显式映射，并对 M1 子集做测试 |
| `PriceType` | `LIMIT`（M1 唯一）；`LATEST`、`SH_BEST5_IOC`、`SH_BEST5_TO_LIMIT`、`COUNTER_BEST`、`OWN_BEST`、`SZ_IOC`、`SZ_BEST5_IOC`、`SZ_FOK`（M2+，需显式启用并做柜台验证） | 市价类的保护价要求、交易所限制和配置开关见 §3.2（与 Gateway `domain/mapping.py:232–265` 一致）：有的类型可以省略保护价，有的不允许带，并不是“所有市价单都必须带保护价” |
| `OrderState` | `SUBMITTING`、`SUBMITTED`、`ACCEPTED`、`PARTIALLY_FILLED`、`CANCEL_PENDING`、`UNKNOWN`、`FILLED`、`CANCELLED`、`REJECTED`、`EXPIRED` | 终态：`FILLED`/`CANCELLED`/`REJECTED`/`EXPIRED`。`UNKNOWN` 非终态。**不得按 rank 取最大值合并**（见 §6.3） |
| `CancelState` | `NONE`、`DEFERRED`、`SENT`、`ACCEPTED`、`FAILED`、`DONE` | 与订单状态相互独立；撤单 `ACCEPTED` 不等于订单已撤 |
| `Readiness` | `OFFLINE`、`RECONCILING`、`READY`、`DEGRADED` | 券商侧的账户就绪度（来自 Gateway） |
| `TargetState` | 见 §4.5 | 目标状态，**不是**委托状态 |

### 3.2 BizGroup 与 M1 启用状态

| BizGroup | STOCK | CREDIT | Side | 持仓影响 | 资金/负债影响 | M1 |
|---|---|---|---|---|---|:-:|
| `OPEN_LONG_CASH` | `BUY` | `COLLATERAL_BUY` | BUY | +多头 | −现金 | ✔ |
| `CLOSE_LONG` | `SELL` | `COLLATERAL_SELL` | SELL | −多头 | +现金（未成交回款不可预支） | ✔ |
| `OPEN_LONG_MARGIN` | ✘ | `MARGIN_BUY` | BUY | +多头 | +融资负债 | ✘（M2 逐项启用） |
| `CLOSE_LONG_REPAY` | ✘ | `SELL_TO_REPAY` | SELL | −多头 | −融资负债（按券商顺序冲抵） | ✘ |
| `OPEN_SHORT` | ✘ | `SHORT_SELL` | SELL | +空头 | +融券负债 | ✘ |
| `CLOSE_SHORT` | ✘ | `BUY_TO_RETURN` | BUY | −空头 | −融券负债 | ✘ |
| `RETURN_STOCK` | ✘ | `RETURN_STOCK` | NONE | −多头 −空头 | — | ✘（仅资金运营） |
| `REPAY_CASH` | ✘ | `DIRECT_REPAY` | NONE | — | −现金 −融资负债 | ✘（仅资金运营） |

- CREDIT 账户**永远显式**发担保品业务，不依赖 Gateway 的 `credit_alias_plain_buy_sell` 别名。
- `RiskClass` 映射与 Gateway 相同：`CLOSE_SHORT` 属于 REDUCE，`RETURN_STOCK`/`REPAY_CASH` 属于 NON_TRADE。
- 每个账户都有 `enabled_biz` 白名单（配置项），它与 `BrokerCaps.biz` 取交集；不在交集内的业务**没有任何下单路径**。

**Gateway 风控边界**（平台只能比它更严格，不能指望 Gateway 替自己预占）：
- **REDUCE 并不是完全豁免**：仍要过黑名单、参考价、单笔数量/金额、价格笼子、挂单数、频控等通用规则，只豁免日内买入和毛敞口。`BUY_TO_RETURN` 可以通过配置 `count_buy_to_return_in_daily_buy` 计入日内买入。
- **NON_TRADE**（`RETURN_STOCK`/`DIRECT_REPAY`）只检查暂停和发单频控（规则 1–2），跳过规则 3–10。
- Gateway **不会**原子预占现金、担保品、可卖量、券源或偿债资源，这些都由 L2 负责（03）。
- **参考价不是可成交价格的边界**：Gateway 风控为市价单推导参考价——买方向依次取保护价、有效涨停价、卖一×(1+滑点)、最新价×(1+滑点)；卖方向依次取保护价、最新价、买一、有效跌停价。它只用于风控计算，**不能**当作成交价的上界或下界。

**价格字段编码**（与 Gateway `domain/mapping.py` 的价格类型矩阵一致）：
- **`LIMIT`**（M1 唯一）：`price_e4 > 0`，且必须是 tick 的整数倍；**不得**携带 `protect_price_e4`。
- **市价类**（M2+）：Gateway 会把 `price_e4` 规范化为 0，所以平台省略这个字段，不要求它为正。`protect_price_e4` 只适用于 `SH_BEST5_IOC`、`SH_BEST5_TO_LIMIT`、`COUNTER_BEST`、`OWN_BEST`，且必须为正、对齐 tick；其他市价类型携带保护价会被拒绝。要求保护价的品种（默认是科创板 `STAR`）的市价单**必须**带保护价，因此只能使用上述四种类型。可转债只允许 `LIMIT`。`SH_*` 只能用于沪市，`SZ_*` 只能用于深市。另外有两个 Gateway 配置开关：`allow_latest_price` 控制是否允许 `LATEST`；`sh_best_enabled` 控制**沪市**能否使用 `OWN_BEST`/`COUNTER_BEST`（`domain/mapping.py:232–263`），它**不影响** `SH_BEST5_*`。哪些品种的市价单必须带保护价，由 Gateway 的 `market_requires_protect_price` 配置决定，默认只有 `STAR`。

**DIRECT_REPAY（`REPAY_CASH`）报文规则**：
- 只填正数 `amount_e4`；不填 `qty`，不填价格（报文中省略，不写 0）；`price_type` 为 `LIMIT`；不带保护价。
- 金额精度取决于 `BrokerCaps.repay_amount_unit_e4`：`100` 表示精确到分（对应 Gateway 的 `amount_float_*` 编码），`10000` 表示整元（对应 `amount_int_1101`）。
- `symbol` 的类型是专用的 `RepaySymbol`（`^[0-9A-Za-z._]{0,16}$`，与 Gateway 的 `DIRECT_REPAY_SYMBOL_RE` 一致），**不是**普通的 `Symbol`。取值来自账户配置 `direct_repay_symbol`，可以为空，为空时报文中省略。
- 现货的申报单位、tick、涨跌停校验一律不适用。

**RETURN_STOCK 报文规则**（M2）：`symbol`（普通 `Symbol`）和 `qty` 必填；`price_type` 为 `LIMIT`；`price_e4` 省略（Gateway 只接受 0 或缺失）；不带保护价。

### 3.3 目标 → OrderBiz 的解析顺序（固定，不可调换）

1. **目标校验**：generation 栅栏、TTL 与信号新鲜度、book 与 ExecProfile 边界、标的池（§4.3）。
2. **路由**（03 Router）：把 book 目标拆成每个物理账户上该 `(strategy, book, symbol)` 的期望**带符号整数股**。这一步**不**按申报单位取整。记该 book 在各账户上的当前持仓为 `h_a`，合计为 `H`，目标为 `T`：
   - `H` 只统计**实际持仓**（已落账成交），**不含**在途委托；在途量在第 3 步才计入。所有判断都带符号（多头为正，空头为负）。
   - **减仓**：`sign(T) == sign(H)` 且 `|T| < |H|`。减少量 `|H| − |T|` 只从实际持有该子持仓的账户中扣除，按 `|h_a|` 比例分配（最大余数法取整到股，余数相同按路由声明顺序）。任何账户都**不会因此增仓**。例如 `H = −200`、`T = −100`，属于空头减仓，而不是增仓。
   - **过零**：`H ≠ 0` 且 `sign(T) ≠ sign(H)`（包括 `T = 0`）。先把所有持仓账户的目标设为 0；反向的部分等平仓成交确认后，在下一轮按增仓处理（第 4 步）。
   - **增仓**：`H = 0`，或者 `sign(T) == sign(H)` 且 `|T| > |H|`。增加量 `|T| − |H|` 按静态 SPLIT 份额分给当前可用的路由。
   - **混合持仓（M2，启用融券以后才会出现）**：同一个 `(strategy, book, symbol)` 在不同账户上同时有多头和空头时（例如 `(200, −100)`），多头和空头**分别**处理，不能按净额 `H = 100` 来算。`T = 0` 时，多头账户和空头账户各自从实际持仓**向零归零**，结果是 `(0, 0)`。`T ≠ 0` 时，与 `T` 反向的一侧全部归零，同向的一侧按上面的减仓/增仓规则处理。**禁止**用净额缩减的方式留下双向敞口，例如把 `(200, −100)` 缩成 `(100, −100)`。
   - **禁止迁仓**：同一次调仓中，一个账户增仓、另一个账户减仓的情况不得出现。静态份额只决定新增部分去哪里，不用来重新平衡已有持仓。例如两个账户份额相同、持仓为 (200, 0)，目标减到 100 时，结果是 (100, 0)，而不是 (50, 50)。
   - 离线账户的份额挂起，CAPABILITY 过滤掉某个账户后，**不把它的份额重新分给其他账户**。
3. **在 Actor 内按 `(账户, strategy, book, 标的)` 拆成多头腿和空头腿**：分别与已持有的头寸、带符号的未落账成交量（`pending_fill_qty`，卖方向为负）、在途已承诺量（与活动余量去重）对比，得到每条腿的差量。
4. **在 Actor 内先过零**：需要从多头翻成空头（或反之）时，**先只处理平原腿**，等成交和资源变化确认后，再在下一轮计算反向腿。M1 不允许开空头，负目标直接拒绝。
5. **再取整**：买入按申报单位向 0 取整；卖出零股只允许在全部清仓时出现。
6. **选择 BizGroup**：依据账户类型、`enabled_biz` 和**当前可用资源**选定 BizGroup（M1 只有 `OPEN_LONG_CASH`/`CLOSE_LONG`）。
7. **`rules.resolve_biz(account_type, group)` → OrderBiz**，并核对 `BrokerCaps`；不支持就拒绝该腿，**不降级**到其他业务。
8. **母单规划**：为每条腿建立母单，并交给它的 ExecAlgo。母单只记录计划量和算法状态，**不做预占，也不登记互锁**。
9. **切片的预占与互锁**：ExecAlgo 产生一张切片后，在**同一事务**中依次完成：
   1. 确定这一片的价格；
   2. 按这一片的价格做预占（现金含费用上界，或可卖量）。会改价的算法（如追价）按这一片生命周期内可能达到的**最不利价**预占，买方向取 `min(limit_px_e4 护栏, 有效涨停价)`；
   3. 在 L2 的跨账户互锁登记表中**原子登记**方向锁 `(交易主体, symbol, side)`。登记从 `PREPARED` 起，一直保持到该切片终态核验完成（`UNKNOWN` 也算在内），这样不同 Actor 不能同时放行同一交易主体在同一标的上的反向单；
   4. 分配 cid，写入 `PREPARED`。

   预占或互锁失败时，这一片不生成，该腿进入 `blocked`（`QUOTA`/`INTERLOCK`）。发单前复核见 §7.5。
10. **内部划转与共享子单**：**M1 禁用**（不只是默认关闭，而是没有任何代码路径）。M2 的处理顺序和账本对象以 03 为准。

### 3.4 申报单位与价格规则（`qp_contracts.rules`）

- 买入：主板、创业板、ETF 为 100 的整数倍；科创板 ≥ 200 股，步长 1；可转债为 10 的整数倍。卖出：数量 > 0，零股只能一次卖完。
- tick：股票 `100`（0.01 元），ETF/可转债 `10`（0.001 元），以 `InstrumentMeta.tick_e4` 为准。`InstrumentMeta` 只能来自**交易参考源**（§6.7），不能取自外部行情源。
- 涨跌停：只有满足 `0 < down < up < 10⁶ 元` 的值才有效。M1 中涨跌停缺失或无效，一律视为 `REF_UNAVAILABLE`，该标的阻塞（§6.7）。限价单必须落在有效区间内。
- T+1：默认适用；`InstrumentMeta.t0=True` 的品种（可转债、部分 ETF）例外。换交易日时，按交易日历、隔夜悬决单和实际昨仓重建可卖量，**不在午夜**一次性把今仓改为可卖。

## 4. 逻辑意图：StrategyTarget 与 ExecProfile

### 4.1 结构

```python
AlgoName = Literal["DirectLimit", "TwapFixed", "LimitWithChase"]   # M1 内置；M2 再增加 "VwapCurve" / "PovDynamic" / "Iceberg"
PriceAnchor = Literal["LIMIT", "OWN_BEST", "COUNTER_BEST"]
#   这个锚点只用于**计算限价**：LIMIT = 直接用 leg.limit_px_e4；OWN_BEST = 本方最优（买一/卖一）；COUNTER_BEST = 对手方最优。
#   它与 PriceType 中同名的市价类型无关。M1 的委托一律是 PriceType.LIMIT。

class DirectLimitParams(Struct, tag="DirectLimit"):        # M1 默认：同一 (账户, strategy, book, 标的) 同一时刻至多一张活动单
    price_anchor: PriceAnchor = "OWN_BEST"
    offset_ticks: int = 0                                   # 相对锚点的偏移 tick 数（正数 = 更激进）
    max_slice_qty: int | None = None                        # 超过时按此上限**顺序**切分（仍然只有一张活动单）

class TwapFixedParams(Struct, tag="TwapFixed"):            # M1 可用，但须先通过仿真验证（G3），再在 book 白名单中显式放行
    duration_ms: int; num_slices: int
    price_anchor: PriceAnchor = "OWN_BEST"; offset_ticks: int = 0
    catch_up_cap_bp: int = 15000                            # 补发量上限 = 单槽量 × 1.5
    cancel_unfilled_prev: bool = True                       # 先撤上一槽的残量，确认终态后再补发

class LimitWithChaseParams(Struct, tag="LimitWithChase"):  # M1 可用，前提同上
    init_offset_ticks: int = 0
    reprice_interval_ms: int                                # ≥ 3000（QMT 撤单传播约 1.9 s）
    trigger_ticks: int; chase_step_ticks: int; max_chase_times: int; max_slippage_bp: int

AlgoParams = DirectLimitParams | TwapFixedParams | LimitWithChaseParams   # msgspec 带标签联合，标签即算法名

class ExecProfile(Struct):
    name: ProfileName                                       # L3 填：所选 profile 名，必须在 book 的 allowed 白名单中
    params: AlgoParams                                      # L3 填：算法及其参数；algo_name 就是 params 的标签
    urgency: Literal["LOW", "NORMAL", "HIGH"] = "NORMAL"    # 影响 Actor 内跨 book 公平队列的权重，不改变风控与配额
    price_guard_mode: Literal["CLAMP", "WAIT"] = "CLAMP"    # 算出的价格越过护栏（limit_px_e4 / 涨跌停）时：CLAMP 钳到护栏价；WAIT 跳过本次，等待行情回到护栏内
    max_quote_age_ms: int = 3000                            # 定价所用 L1 行情的最大年龄；超过则该腿阻塞（QUOTE_STALE），不会盲目定价
    profile_id: str | None = None                           # 只能由 L2 解析时填写：f"{name}@{sha256(params_canonical)[:16]}"；L3 提交时必须省略
    params_canonical: str | None = None                     # 只能由 L2 解析时填写：params 补齐缺省值后、按键排序的 msgspec JSON；L3 提交时必须省略
```

```python
class TargetLeg(Struct):
    symbol: Symbol
    qty: int | None = None               # 带符号的目标持仓（股）
    weight_e8: int | None = None         # 带符号，占 book 资本的比例
    notional_e4: int | None = None       # 带符号的目标市值
    limit_px_e4: int | None = None       # 价格护栏：买入不高于 / 卖出不低于；price_anchor=LIMIT 时就是委托价（此时必填）
    # qty / weight_e8 / notional_e4 必须恰好给出一个；M1 中负值一律拒绝（未启用做空）

class StrategyTarget(Struct):
    strategy_id: StrategyId
    book: BookId
    generation: Generation
    target_id: TargetId
    mode: Literal["FULL", "DELTA"]        # M1 只接受 FULL；DELTA 会被拒绝，返回 E_UNSUPPORTED
    legs: list[TargetLeg]                 # ≤ 2000 条；同一目标内 symbol 不得重复
    allow_flatten: bool = False           # FULL 且 legs 为空（即清空 book）时必须为 True，防止误清仓
    asof_us: int                          # 信号所依据数据的交易所时间
    ttl_ms: int                           # 有效期，从 L2 **首次**收到该目标的时刻开始计时
    not_after_us: int | None = None       # 可选的绝对截止时间（L2 时钟），如 14:57:00
    exec: ExecProfile | None = None       # None 表示使用 book 的默认 profile（首次受理时解析并冻结）
    tags: dict[ShortStr, ShortStr] | None = None   # ≤ 8 项，仅用于审计
```

StrategyTarget **不包含**账户、券商、OrderBiz、PriceType、cid。资金来源（现金/融资）、是否允许做空、账户分配，都由 L2 的 book 配置决定。**下单方式**（算法与参数）**只能**通过 `exec` 字段，在 book 白名单范围内选择；L3 不能直接指定切片或子单。

### 4.2 不同策略使用不同的下单策略

- 每个 book 在 L2 配置中声明 `exec.default`（默认 profile 名）和 `exec.allowed`：`{name: 参数上下界}`。上下界规定允许的算法，以及各参数的取值范围（例如 `max_slippage_bp` 上限、`reprice_interval_ms` 下限、TWAP 时长范围、`max_quote_age_ms` 上限）。
- **ExecAlgo 是 L2 中的算法插件**：接口（`ExecAlgo` Protocol、`AlgoAction`、`AlgoContext`）定义在 `qp_contracts.algo`，实现与注册表在 `qp_exec.algo`（03）。插件是纯状态机，不做 I/O，不读墙钟，只返回动作建议。每张切片都必须经过 Actor 的预占、门控、cid 分配和写前落盘。策略**不能**把代码注入 L2，只能从已注册的算法中选择并提供参数。
- **M1 内置三种算法**：`DirectLimit` 是保守默认；`TwapFixed`、`LimitWithChase` 必须先通过**仿真验证**（G3：在 broker-sim 中用相同输入跑两次，规范化意图日志逐条相等，并覆盖故障注入场景），再在 book 的 `allowed` 中显式放行，才能用于实盘。实时纸面验证属于 M2。三者都只发 `PriceType.LIMIT`。
- **解析与校验（M1）**：
  - `exec = None` 时，取 book 的 `exec.default`。
  - 否则逐项校验：`name` 必须在 `allowed` 内；算法在当前里程碑已启用，并且账户的 `BrokerCaps` 支持；每个参数都在上下界内；L3 不得自行填写 `profile_id` 或 `params_canonical`。
  - **任何一项不满足，都拒绝整个目标**，不自动钳位，也不降级，即使是“算法或能力不支持”的情况。错误码按原因区分：
    - `E_UNSUPPORTED{feature}`：所请求的功能在当前里程碑未启用，例如 `DELTA`、多 book、M2 才有的算法。
    - `E_INVALID_TARGET{field}`：所请求的值不合法，例如 `name` 不在白名单内、参数越界、账户 `BrokerCaps` 不支持、L3 自行填写了 L2 才能填写的字段。
    - book 没有可用的默认 profile（配置缺失，或默认 profile 本身不合法）：`E_INVALID_TARGET{field: "exec"}`。
  - 按配置自动降级最早在 M2 引入，并且必须在 book 配置中显式开启。
- **冻结**：解析结果（补齐缺省值，并填好 `profile_id` 和 `params_canonical`）作为 `resolved_exec` 写入目标记录，在首次受理时冻结。之后 book 配置再怎么变，都不影响这个目标的执行方式和查重结果（§4.4）。
- **CLAMP / WAIT**：这是所有算法共用的护栏处理方式，由 `price_guard_mode` 决定，算法不得另外定义自己的护栏模式。
- **定价数据来源**：价格锚点（`OWN_BEST`/`COUNTER_BEST`）、`max_quote_age_ms` 的计时、涨跌停/tick 护栏，**永远只基于交易参考源**——`DataFeed.ref_quote()` 和 `DataFeed.instrument()`（§6.8）。这一点在**任何里程碑都不变**：外部行情源的报价只进入策略信号，永远不用于 L2 定价或参考。`ExecAlgo.on_quote` 只会收到 `source` 等于该账户 `reference_source` 的报价。
- **合并与划转**：M1 中不同目标、不同 book 的意图**一律不合并**，也不做内部划转。M2 若启用共享子单，合并键为完整元组 `(account_id, symbol, biz, profile_id, params_canonical, urgency, price_guard_mode, max_quote_age_ms)`，此外还须满足 03 列出的护栏/有效期交集、各 book 同意和配额条件。
- ExecProfile 只决定“怎么下单”，**不能**放宽任何配额、风控或账户交易门。
- 示例：调仓策略 `alpha1/main` 默认使用 `rebal_passive{DirectLimit, price_anchor=OWN_BEST}`；日内策略 `beta/main` 默认使用 `intraday_chase{LimitWithChase, reprice_interval_ms=5000, max_chase_times=3, max_slippage_bp=20}`。两个策略共用同一个账户时，Actor 按各自 `(strategy, book)` 的 profile 分别生成子单，但都服从同一套账户内与跨账户互锁规则（03）。

### 4.3 接收校验（按顺序执行，任一步失败即停止）

0. **帧与键**：帧能严格解码，`(strategy, book, generation, target_id)` 格式合法，`strategy_id` 与会话一致。否则回复与帧 `id` 关联的 `reject{E_INVALID_TARGET}`，**不落库**。
1. **租约**：该会话必须是该策略当前持有租约的连接（内存中的 `conn_gen` 一致，§7.3）。否则返回 `E_NOT_LEASE_HOLDER` 并关闭会话，**不落库**。
2. **先查本代原 ACK**：按完整键 `(strategy, book, generation, target_id)` 查询已持久化的记录（受理记录和拒绝记录都查；这个键已包含代次）。
   - 命中且**请求**载荷哈希相同 → 返回**原 ACK**。不延长 TTL，不重新路由，即使 book 配置已经变化，也不推进任何计数。
   - 命中但哈希不同 → `E_CONFLICT`，不落库，也不推进计数。
3. **代次**：`generation ≠ active_generation`（无论是旧代还是未来代）→ 作为 `REJECTED{E_FENCED}` 落库，用于审计，但**绝不推进** `book_versions.last_target_id`。
4. **单调**：`target_id` 必须大于当前激活代次的计数 `book_versions.last_target_id`，否则作为 `REJECTED{E_STALE_TARGET}` 落库（不推进计数）。
5. **结构**：`mode`、legs 数量与唯一性、三选一的数量表达、`allow_flatten`、M1 不允许负值、`exec` 的解析与边界（§4.2）。
6. **时效**：
   - `now_us − asof_us ≤ (book.max_signal_age_ms + skew_tol_ms) × 1000`（先把毫秒换算成微秒再比较）；
   - `ttl_ms` 在 `[1000, book.max_ttl_ms]` 内；
   - `not_after_us` 已经过去 → `E_TTL_EXPIRED`；
   - 算出的 `abs_deadline_us` 越过当前交易日收盘 → `E_TTL_INVALID`。
7. **运维暂停**：命中全局/策略/book 级暂停 → `E_PAUSED`；L2 尚未就绪 → `E_NOT_READY`。

第 5–7 步的拒绝和最终受理，都属于当前激活代次，并且 `target_id` 大于计数，所以落库的同时把 `last_target_id` **推进**到这个 `target_id`。

### 4.4 持久的目标原件、拒绝记录与代次切换

**受理**：L2 在**同一个事务**里完成以下写入，提交之后才发出 ACK：
- 新目标记录及其初始状态；
- 同一 `(strategy, book)` 上一个活动目标转为 `SUPERSEDED`；
- 该 book 的 `book_ver` 加一，`last_target_id` 更新。

活动索引保证每个 `(strategy, book)` **至多一个**非终态目标（`ACCEPTED`/`WORKING`）。

| 字段 | 已受理的目标 | `REJECTED` 记录 |
|---|---|---|
| `(strategy_id, book, generation, target_id)` | 唯一键 | 唯一键（与受理记录共用同一张表、同一个主键空间） |
| `payload` / `payload_sha256` | 对**原始请求**的规范载荷求 SHA-256（键排序后的 msgspec JSON；`exec` 保持请求时的原样，`None` 仍为 `None`），不受 book 默认 profile 后续变化的影响 | 相同，**原样保存**，即使载荷本身不合法（例如 TTL 非法） |
| `resolved_exec` | 首次受理时解析出的完整 ExecProfile（含 `profile_id`、`params_canonical`），之后不再改变；**必填** | **可以为空**：拒绝发生在解析之前，或解析本身失败时（例如没有可用的默认 profile） |
| `ttl_ms` / `abs_deadline_us` | `ttl_ms` 合法；`abs_deadline_us = min(recv_us + ttl_ms × 1000, not_after_us)`，必填 | `ttl_ms` 原样保存（可以是非法值）；`abs_deadline_us` 为空 |
| `recv_us` | L2 **首次**收到的时刻；重发**不会**刷新它 | 相同 |
| `orig_ack` | 原始 ACK（状态、错误码、`book_ver`），重复提交时原样返回 | 原始的拒绝 ACK（含错误码），重复提交时原样返回 |
| `state` / `state_ver` | 目标状态（§4.5）及其单调版本号；每次状态变化 `state_ver` 加一，并与 `book_ver` 在同一事务中更新 | 固定为 `REJECTED`，`state_ver = 1` |

**合法性约束后置**：表约束只写成 `state = 'REJECTED' OR (resolved_exec IS NOT NULL AND abs_deadline_us IS NOT NULL AND ttl_ms >= 1000)`。业务合法性（TTL 范围、profile 边界等）由 L2 在受理前检查，不依赖表约束去拒绝原件；否则非法的原件就无法写入审计。

**哪些拒绝要落库**：
- 只要请求能解码出完整、格式合法的键，并且来自当前租约持有者，§4.3 第 3–7 步的**所有**拒绝都作为 `REJECTED` 落库，并且幂等：同键同载荷重发，返回原拒绝 ACK。包括 `E_FENCED`、`E_STALE_TARGET`、`E_NOT_READY`、`E_PAUSED`、`E_TTL_*`、`E_INVALID_TARGET`、`E_UNSUPPORTED`、`E_UNKNOWN_BOOK`、`E_RATE`。之后要用新的 `target_id` 重新提交。是否推进计数，按下面的单调计数规则执行。
- 以下情况**不落库**：帧无法解码，或键本身不合法（缺失、格式不符）——这时回复与请求帧 `id` 关联的 `reject`，不具幂等性；会话不是租约持有者（`E_NOT_LEASE_HOLDER`）——这时关闭会话。

**单调计数的规则**：
- `book_versions.last_target_id` **只属于当前激活代次**。只有该代次的记录（受理，或在 §4.3 第 5–7 步被拒绝）才能把它推进到更大的 `target_id`。
- 旧代或未来代的 `E_FENCED` 记录、`E_STALE_TARGET` 记录、`E_CONFLICT`，都**不会**改变这个计数。

**代次切换时 `book_versions` 的规则**：`book_versions` 以 `(strategy_id, book)` 为键，并记录当前所属的 `generation`。在激活 `G+1` 的**同一事务**中：
- `generation` 写为 `G+1`；
- `last_target_id` **重置为 0**（target_id 只在同一代次内递增）；
- `active_target_id` 置空（旧代次的目标此前已经全部 `ABORTED{FENCED}`，§7.5）；
- `book_ver` **不重置**，而是加一——它跨代次单调递增，策略据此判断视图是否更新。

激活时计数**一律归零为 0**，在此之前该代次留下的 `E_FENCED` 审计记录（包括未来代被拒的 id）都**不会**带入计数。`welcome.book.last_target_id` 就是这个计数，所以激活后第一次连接时为 0。如果新实例的 `target_id` 撞上了激活前留下的审计记录：同载荷时，§4.3 第 2 步返回那条记录的原 `E_FENCED` ACK；载荷不同时返回 `E_CONFLICT`。两种情况都不推进计数。策略宿主收到这两种结果之一（并且是针对当前激活代次）时，把 `target_id` 跳到更大的值再提交。计数接近 int64 上界、无法继续递增时，不做回绕：运维必须切换到新代次（计数重新归零），或者改用新的策略名。`welcome.book.book_ver` 取自同一行。具体表结构见 04。

### 4.5 目标状态机（与委托状态相互独立）

```text
           ┌─ REJECTED（终态：校验失败）
RECEIVED ──┤
           └─ ACCEPTED ──► WORKING ──┬─► DONE        （各账户的期望持仓都已达到）
                                     ├─► EXPIRED     （到达 abs_deadline_us）
                                     ├─► SUPERSEDED  （同一 (strategy, book) 有更新的 target_id 被受理）
                                     ├─► WITHDRAWN   （L3 主动撤回）
                                     └─► ABORTED     （原因：DISCONNECTED / FENCED / PAUSED / L2_RESTART）
```

- `WORKING` 带一个 `blocked` 集合，说明当前为什么推进不了：`ACCOUNT_GATE_CLOSED`、`T1_UNSELLABLE`、`LIMIT_UP_DOWN`、`QUOTE_STALE`（参考行情超过 `max_quote_age_ms`，或 `ref_gen` 已变化）、`REF_UNAVAILABLE`（交易参考事实缺失或无效——包括涨跌停缺失或无效——或交易参考源中断）、`SUSPENDED`（交易参考源显示停牌）、`UNSUPPORTED`（被 universe、`enabled_biz` 或 `BrokerCaps` 过滤）、`QUOTA`、`INTERLOCK`。账户交易门关闭只会让目标进入 blocked，**不会**让目标结束。
- 目标进入终态以后，L2 停止为它派生新切片，并撤销它剩余的在途子单（03）。**目标终态 ≠ 委托终态**：在途子单的撤单确认和迟到成交，照常按原归属记入账本，并通过 `book_view` 报告。
- M1 规则：目标被 `SUPERSEDED` 后，先撤销旧目标剩余的在途子单并**确认它们进入终态**，再按新目标重新计算差量。ExecAlgo 的 `on_superseded` 钩子在 M1 只能提前发出撤单，不能接管在途子单。“在途子单由新目标接管”的优化留到 M2（03）。
- `RECEIVED` 只是内存中的瞬时状态，不落库；落库的状态集合是：`ACCEPTED`、`WORKING`、`REJECTED`、`DONE`、`EXPIRED`、`SUPERSEDED`、`WITHDRAWN`、`ABORTED`（04 的表约束必须与此一致）。`REJECTED` 记录与受理记录在同一张表中，但字段约束放宽（`resolved_exec`、`abs_deadline_us` 可以为空，`ttl_ms` 原样保存），见 §4.4。
- **所有算法都必须遵守的不变量**：
  - 旧切片在确认进入终态、其预占可以释放之前，**不得**发出替代它的切片（适用于追价、TWAP 补发）。
  - 同一母单的“在途 + 已成交 + 新切片”总量不得超过母单额度。
  - 结果为 `UNKNOWN` 的切片按全额计入在途。
  - **剩余额度一律按股数计算**：母单剩余 = 母单量 − 已成交 − 在途（包括保留的旧切片和 `UNKNOWN`）− 已报告但尚未落账的成交。“还有没有空余的切片槽位”与“剩余股数”要分别独立检查，**不得**把挂单数和股数取 min 混在一起（例如剩 100 股、空 1 个槽位，不能算成 1 股）；切片还要按申报单位取整（03）。
- **M1 不恢复算法进度**：L2 重启后，所有非终态目标都转为 `ABORTED{L2_RESTART}`，旧母单全部终止；旧母单的挂单在恢复期间被撤销，并核验到终态。之后由策略提交新的 FULL 目标重新计算（§7.6）。“持久化算法进度并在重启后续跑”留到 M2。

## 5. 账户级意图与委托

### 5.1 cid、撤单键与 Gateway 映射

- `cid = "<yyyymmdd>:<actor_no>:<seq>"`，例如 `20261215:3:000127`。
  - `actor_no` 是执行域内每个物理账户的固定小整数，写在配置中，**终身不变**；账户下线后编号也不回收。
  - `seq` 是该 Actor 持久化的单调计数器，**跨日不重置，永不复用**，与 `PREPARED` 记录在同一事务中递增。
  - 日期前缀只是为了可读，唯一性完全由 `(actor_no, seq)` 保证。
- 撤单键 `cancel_key = "c:<yyyymmdd>:<actor_no>:<seq>"`，与 cid 共用同一个计数器空间。同一次撤单在结果未明之前一直沿用同一个键；只有在**明确失败**之后，才按规程生成新的 attempt 和新键。
- **业务库丢失或需要重建时，禁止从头计数**：要么换一个新的执行域（新的执行身份），要么由运维把计数器下限设为“Gateway 中该身份可查到的最大 seq + 安全余量”，并经人工对账后才能启用（04）。

| 平台概念 | Gateway / SDK 对应物 | 说明 |
|---|---|---|
| `cid` | `client_order_id`（命名空间是会话的 `strategy_id`，即 `qpx-<execution_group>`） | 平台侧永不复用 |
| `cancel_key` | `client_cancel_id` | 撤单幂等键 |
| 执行域 `ExecDomain` | `(broker_id, gateway_id, strategy_id=qpx-…)` | `gateway_id` 由配置钉死（SDK 的 `expected_gateway_id`） |
| `order_key`（规范订单键） | **本身份的委托**：`(ExecDomain, account_id, cid)`，cid 在执行域内永不复用，跨流段、跨 epoch 都稳定。**外部委托**：`(ExecDomain, account_id, scope, order_uid)`。其中 `scope` 在 epoch 可以证明时等于 epoch，否则为 `seg:<segment>` | Gateway 的 `order_uid` 与 `version` 只在同一个 `scope` 内比较。epoch 为 None（M1 常态）时按流段划分，不跨段比较版本；跨段的同一笔本身份委托，靠 cid 合并。`OrderFact` 另带 `owner`（来自事件 `own`，或快照中的 `strategy_id`）。`order_uid` 和 `trade_uid` 一律按 TEXT 编码（十进制、无前导零）。04 中凡是以 `order_uid` 建立的唯一索引，都必须把 `scope` 作为一列包含进去（epoch 非空时为 epoch，否则为 `seg:<n>`），**不能**只在 `epoch IS NULL` 时才约束——否则不同 epoch 中相同的 uid 会被误判为重复 |
| `trade_key` | `(ExecDomain, account_id, trading_day, exchange, broker_trade_id, broker_order_id)`；Gateway 的 `trade_uid` 作为辅助字段，在 `TradeFact.trade_uid: str \| None` 中暴露（QMT 的整数 uid 转成十进制字符串；其他券商可以为 None） | 成交去重用自然键（`ExecDomain` 中已包含执行身份），不依赖 `trade_uid` |
| `cancel_key ↔ cancel_uid` | `client_cancel_id` ↔ Gateway 撤单请求的 `cancel_uid` | 绑定来自 `CancelAck`，在同一事务中持久化；Gateway 的撤单 ack 事件只带 `cancel_uid`（§6.5） |
| `epoch` | Gateway 的 `seq_epoch`（`db-<32 hex>`） | 公开 SDK 回调**不提供**这个值，见 §6.1 |
| `owner` | `OrderSnapshot.strategy_id` / 事件的 `own` | 本平台的单恒为 `qpx-…`；其他值说明是外部委托 |

**Gateway 幂等的适用范围**：Gateway 用它数据库里的 `(strategy_id, client_order_id)` 幂等索引去重——同键且规范参数相同，返回 `duplicate=true`；规范参数不同，返回 `E_IDEMPOTENCY_CONFLICT`。参数指纹不包含 tags。这一保证**只在 Gateway 同一个库（索引仍在）内成立**；Gateway 丢库或换库（换 epoch）之后，同一个键可能被当作新单受理。因此平台必须做到两点：永不复用 cid；换执行域或换 epoch 之后，禁止用原键重放。

### 5.2 OrderIntent（L2 内部的持久记录）

```python
class OrderIntent(Struct):
    cid: ClientKey
    exec_domain: ExecDomain                 # (broker_id, gateway_id, identity)
    account_id: AccountId; account_type: AccountType
    strategy_id: StrategyId; book: BookId; generation: Generation; target_id: TargetId
    #   M1：一张子单只服务一个 (strategy, book)，没有共享子单；M2 的共享子单用固定的分账列表（03）
    symbol: Symbol | RepaySymbol | None     # 交易类为 Symbol；REPAY_CASH 为 RepaySymbol，可以省略
    group: BizGroup; biz: OrderBiz
    qty: int | None                         # REPAY_CASH 时为 None（不是 0）
    amount_e4: int | None                   # 只有 REPAY_CASH 使用；按 repay_amount_unit_e4 精确到分或整元
    price_type: PriceType                   # M1 恒为 LIMIT
    price_e4: int | None; protect_price_e4: int | None
    profile_id: str; algo_name: AlgoName     # 取自目标的 resolved_exec
    conn_gen: str                           # 意图创建时策略会话的 conn_gen（§7.3），用于发单前复核
    parent_id: str                          # 所属母单（ParentOrder）；M1 中一个母单只服务一个 (strategy, book)
    abs_deadline_us: int
    reservation_id: int                     # 对应的预占记录（03/04）
    dispatch_state: Literal["PREPARED", "DISPATCHING", "UNKNOWN", "ACKED", "TERMINAL", "ABORTED_BEFORE_SEND"]
    #   与 04 的 DDL 一致：
    #   PREPARED：已落盘，尚未调用 SDK
    #   DISPATCHING：门控复核通过并已提交，正在调用 SDK
    #   Placed 结果 → ACKED；若订单已是终态，或后续收到终态事实 → TERMINAL
    #   NotSent 结果（按白名单）→ ABORTED_BEFORE_SEND，可以释放预占
    #   Unknown 结果 → UNKNOWN，保留全部预占，并立即关闭该账户的交易门（§6.3）
```

### 5.3 OrderRequest / CancelRequest（交给 BrokerPort）

```python
class OrderRequest(Struct):
    account_id: AccountId; cid: ClientKey; biz: OrderBiz
    symbol: Symbol | RepaySymbol | None = None   # 缺失时在报文中省略，绝不填空串；RepaySymbol 只用于 DIRECT_REPAY
    qty: int | None = None
    amount_e4: int | None = None
    price_type: PriceType = PriceType.LIMIT
    price_e4: int | None = None             # REPAY_CASH 时省略（不是 0）
    protect_price_e4: int | None = None
    tags: dict[ShortStr, ShortStr] | None = None   # 例如 {"qp": group, "tg": "<strategy>/<book>"}，≤ 8 项

class CancelRequest(Struct):
    account_id: AccountId; cid: ClientKey; cancel_key: ClientKey
```

各分组的字段约束：
- 交易类分组：必须有 `symbol`（`Symbol`）和 `qty`。价格字段按 §3.2 的“价格字段编码”处理：M1 只用 `LIMIT`，`price_e4 > 0` 且对齐 `tick_e4`，不带保护价。
- `RETURN_STOCK`（M2）：按 §3.2 的 RETURN_STOCK 报文规则。
- `REPAY_CASH`：按 §3.2 的 DIRECT_REPAY 报文规则——只填正数 `amount_e4`（按 `repay_amount_unit_e4` 精确到分或整元）；`qty` 和 `price_e4` 省略；`symbol` 取专用还款代码，可以为空。现货字段校验不适用。

## 6. 端口（`qp_contracts.ports`）

所有 Port 都是 `typing.Protocol`，由 `qp_cli` 组装注入。各组件可以依赖的端口：

| 组件 | 依赖的端口 |
|---|---|
| L2 | `BrokerPort`（同时**对外提供** `LedgerReadPort` 和 `ExecControlPort`，§6.6） |
| qp-monitor | `MonitorEventPort`、`LedgerReadPort`、`AdminReadPort` 的 `monitor` 白名单子集（§6.6），以及只含冻结权限的 `ExecControlPort` |
| qp-data | `MarketDataSource`（可以有多个实例：`qmt_qpd` 由 `qp_broker_qmt` 提供，外部源如 `tickflow` 由 `qp_data.sources.*` 提供） |
| 策略、L2 的 Router/定价 | `DataFeed`、`Clock`（L2 定价只使用 `DataFeed` 的交易参考部分，§6.8） |
| qp-web（M2 可选包） | 不依赖任何 Port 对象；只通过 `qp_contracts.admin` 客户端访问 L2 管理端点：以 `viewer` 角色读取 `LedgerReadPort` + `AdminReadPort`，以 `operator` 角色执行关门类操作（§6.6）。**禁止**接触 `BrokerPort`、`MarketDataSource`、`MonitorEventPort` 和 `qp_contracts.link`（01 §2 R8） |

`qp_contracts.ports` 按子模块组织（`ports.broker`、`ports.monitor`、`ports.control`、`ports.ledger`、`ports.data_source`、`ports.datafeed`），`ports/__init__.py` 不做聚合再导出（01 §1.2）。各 Port 所在的子模块见 §6.6“端口与模块路径”；引用时写全路径，例如 `qp_contracts.ports.broker.BrokerPort`。

### 6.1 公共类型：执行域、会话、流坐标、观测证据

```python
class ExecDomain(Struct):            # 订单版本比较、cid 唯一性、游标，都只在同一个执行域内才有意义
    broker_id: BrokerId; gateway_id: str; identity: str        # gateway_id 由配置钉死（SDK 的 expected_gateway_id）

class SessionToken(Struct):          # 由适配器签发
    domain: ExecDomain
    session_gen: str                 # "<boot_seq>:<n>"：boot_seq 是持久化的 L2 启动序号，每次 L2 启动加一；n 是本次启动内的会话计数
                                     # 加上启动前缀后，跨重启也不会复用同一个会话键
    conn_instance: str               # SDK 底层“当前活跃连接实例”的标识（§6.4）；连接一旦更换，旧 token 立即失效
    authenticated_only: bool = False # True：会话已认证但尚未 LIVE，只能用于 C1 紧急撤单与 C3 终态查回（§6.3）

class StreamCoord(Struct):           # 每条流事实都带有它
    domain: ExecDomain
    session_gen: str                 # 事实来自哪一次已认证会话（格式同 SessionToken）
    account_id: AccountId
    epoch: str | None                # Gateway seq_epoch；只有在适配器能证明时才填写，否则为 None（见下文）
    segment: int                     # 该账户的流段号：每次 resync 加一，与 resync 事实在同一事务中持久化
    seq: int                         # 段内的账户序号；在 owner 视图下允许跳号，不能当作掉包
    pseq: int | None = None          # 同一 owner 的前驱序号（Gateway 提供时）

class Observed(Struct, Generic[T]):  # 拉取型观测的证据
    value: T | None                  # None = 未取得
    obs_us: int | None               # 数据自身携带的观测时间；没有时为 None（例如 get_debts）
    fetched_us: int                  # 本地取得的时间（这不能证明数据被刷新过）
    freshness: Literal["FRESH", "CACHED", "UNKNOWN"]
    complete: bool                   # 是否覆盖了请求的全部范围（分页是否完整、是否被截断）
```

**L2 为每个账户持久化以下流状态**（04）：
- `(domain, epoch?, segment)`；
- 可见性（持久化的 `observe_all` 标志，以及 owner 视图）：持久化的 `observe_all` 只在两个时点写入——执行域初始化时，以及 `ResyncFact(reason = VISIBILITY_CHANGED)` 的入账事务提交时；
- **已核验水位** `verified_seq`，以及它的来源 `verified_by ∈ {EVENT, REPLAY_DONE, BARRIER_VERIFIED, BASELINE}`：L2 已经证明“到这个序号为止，本身份可见的事件都已入账”。

**三种序号必须分开记录**，不能互相替代：

| 序号 | 来源与存放位置 | 能否推进 `verified_seq` |
|---|---|---|
| `ResyncFact.next_seq` | 服务端 resync；记在屏障记录中 | **不能**。resync 可能直接跳到 `head+1` 或留存下界，`next_seq − 1` 只是一个事件坐标；被跳过的区间要靠恢复屏障来证明 |
| `ReplayDoneFact.cursor_seq` | SDK 在 `replay_done` 后推进到的游标（`sdk/cursor.py:253–277`）。存入**独立的回放标记表**，键为 `(ExecDomain, account_id, segment, session_gen)`，**不进入**业务收件箱，因此不会与同序号的业务事件冲突；同一会话重复写入是幂等的 | **有条件**，见下文 |
| 屏障核验水位 | 恢复屏障在静默窗口内复核通过（§6.3） | 可以，记为 `BARRIER_VERIFIED`；人工关闭屏障时记为 `BASELINE`（§6.3） |

**`ReplayDoneFact` 的可信起点谓词 `trusted_origin`**：只有以下 4 项**全部**成立，才能把 `verified_seq` 推进到 `cursor_seq`（`verified_by = REPLAY_DONE`）。任何一项不成立，只记录这条标记，`verified_seq` **保持不变**，后续交给恢复屏障处理（04 实现同一个谓词）：
1. **同执行域**：标记的 `ExecDomain` 与 `verified_seq` 所属执行域相同。
2. **同流段，并且没有未核销的 resync**：流段号与 `verified_seq` 所在流段相同；本流段内没有尚未关闭屏障的 `ResyncFact`。原因：SDK 处理 resync 时会把游标直接设为 `next_seq − 1`，之后即使跳过了某些本身份事件（例如跳过 seq = 90），也可能照常进入 LIVE，游标停在 100。
3. **可见性**：`current_observe_all == False`，**并且**与持久化的 `observe_all == False` 一致。`current_observe_all` 取自本会话经过认证的 `hello_ack.observe_all`（`sdk/client.py:807`、`sdk/cursor.py:158–194`，属于 G-SDK-1 要求绑定的会话元数据）；持久化值的写入时点只有执行域初始化，以及可见性变更事件（`ResyncFact(reason = VISIBILITY_CHANGED)`）的入账事务提交。两者任一为 True，或者两者不一致，本项都不成立。
4. **起点可信，且不在屏障中**：本次补发的起点 `start_cursor_seq`（适配器在会话认证时从公开属性 `cursors` 读取的快照）不大于当前的 `verified_seq`，并且该账户不在**任何**账户级或标的级屏障中（非流式屏障也算）。

回放标记表的键为 `(ExecDomain, account_id, segment, session_gen)`。`session_gen` 带有持久化的启动序号前缀，所以同一个键跨重启也不会被复用。

**启动时比较 SDK 游标与业务库水位**：
- 游标 ≤ `verified_seq`：正常。补发的事件由收件箱去重。
- 游标 > `verified_seq`（例如 SDK 已经持久化了 `replay_done` 游标，而 L2 还没来得及写入对应的标记就崩溃了）：账户**停在恢复屏障，状态为 `MANUAL_HOLD`，必须人工介入**。原因是 `read_events` 返回的数据既不带 epoch，也不带留存下界和覆盖范围的证明，而且 Gateway 会按留存下界**静默裁剪**（`core/event_bus.py:335–350,410–431`）——拿到一页空的 owner 结果，无法区分“确实没有事件”和“缺失的事件已经被裁剪掉了”。`read_stream` 的结果只能作为交给运维的辅助证据，**不能**作为自动开门的依据。静默窗口内的完整分页扫描同样**不能**替代覆盖证据：只要拿不到同执行域、同流段的覆盖证明，就一律停在 `MANUAL_HOLD`，只能由人工关闭（§6.3）。
- 没有游标（游标存储丢失）：以 `EARLIEST` 启动，并进入恢复屏障。

**M1 放行前置测试门**（在 G4 中执行，任一不通过都不得用于实盘）：
- **G-SDK-1：认证元数据先于 replay 回调**。适配器必须在一个会话的任何 replay 回调（`on_event`/`on_resync`）之前，拿到经过 `server_proof` 认证的会话元数据（`gateway_id`、`seq_epoch`、`observe_all`、会话身份），并能把它与后续事实一一绑定。锁定版本的公开 SDK 目前**不提供**这些数据：回调不带 epoch，公共属性里也没有。可行路径二选一：
  - (a) 在 qmt-gateway SDK 中增加公开、按会话排序的元数据通知（需要在 Gateway 仓单独立项）；
  - (b) 如果做不到，`StreamCoord.epoch` 恒为 None，所有 `SERVER_RESYNC` 都按“无法证明 epoch”处理，账户保持冻结，直到人工恢复。

  测试必须证明 (a) 成立，或者证明 (b) 确实能保持冻结、绝不会自动开门。适配器不得从异步写入的游标文件或 SDK 私有对象推断 epoch。
- **G-SDK-2：阻止跨重连发单**（§6.4）。

### 6.2 BrokerCaps

```python
class BrokerCaps(Struct):
    biz: frozenset[OrderBiz]                       # 券商侧支持的业务（还要与账户的 enabled_biz 取交集）
    price_types: frozenset[PriceType]
    markets: frozenset[str]; instrument_classes: frozenset[str]
    repay_amount_unit_e4: int | None               # 100（分）或 10000（整元）；None 表示不支持 DIRECT_REPAY
    lookup_by_cid: Literal["NATIVE", "SCAN", "NONE"]   # QMT 为 SCAN：Gateway 不支持按 cid 过滤
    stream_replay: bool                            # 能否按 seq 补拉（QMT：read_events，单页 ≤ 500 条，受留存期限制）
    snapshot_watermark: bool                       # 各快照之间是否有共同水位（QMT：False）
    debts_observed_at: bool                        # 负债列表是否带观测时间（QMT：False）
    empty_list_watermark: bool                     # 空持仓/空负债列表能否证明数据已刷新（QMT：False）
    session_bound_send: Literal["VERIFIED", "UNVERIFIED"]   # §6.4
    auth_metadata_before_replay: Literal["VERIFIED", "UNVERIFIED"]   # §6.1 G-SDK-1
    external_order_visibility: Literal["FULL", "PARTIAL", "NONE"]   # QMT：PARTIAL（§6.6）
    orders_per_s: float; cancels_per_s: float; cancel_propagation_ms: int
    cancel_all_idempotent: bool = False
```

### 6.3 BrokerPort（交易，只由 L2 使用）

```python
class Placed(Struct, tag="Placed"):
    order: OrderFact; duplicate: bool              # order.state 可能已经是 REJECTED（Gateway 风控规则 3–10 落库拒绝），该 cid 作废
class NotSent(Struct, tag="NotSent"):
    source: str; phase: str; code: str; retryable: bool   # 可证明未进入发送队列，或 Gateway 在落单前就拒绝
class Unknown(Struct, tag="Unknown"):
    source: str; phase: str; code: str             # 已进入发送队列但结果未知，或错误不在白名单内
class CancelAck(Struct, tag="CancelAck"):
    cancel_key: ClientKey                          # 本次请求使用的 client_cancel_id
    cancel_uid: int                                # Gateway 分配的撤单请求 ID；L2 在同一事务中持久化 cancel_key ↔ cancel_uid 的绑定
    cancel_state: CancelState                      # SENT / DEFERRED / ACCEPTED …；DEFERRED 表示已落库、等待 Gateway 条件满足后再发送，不是失败
    order: OrderFact                               # **当前快照**，不是原始 ACK

PlaceOutcome = Placed | NotSent | Unknown
CancelOutcome = CancelAck | NotSent | Unknown

class BrokerPort(Protocol):                       # 除 open/close 外，查询方法的参数一律仅限关键字
    domain: ExecDomain
    def caps(self, account_id: AccountId) -> BrokerCaps: ...
    async def open(self, sink: BrokerEventSink, accounts: Sequence[AccountId],
                   start: Literal["STORED", "EARLIEST"]) -> None: ...   # 首次没有游标时必须用 EARLIEST
    def current_session(self, *, require_live: bool = True) -> SessionToken | None: ...
    #   require_live=True（新单；撤单栅栏中只有 C2 用它）：只有已认证、LIVE，且所有账户都通过 replay 校验时才返回 token
    #   require_live=False（C1 紧急撤单、C3 终态查回）：会话已认证即可，返回的 token 可能带 authenticated_only=True
    async def place(self, req: OrderRequest, *, session: SessionToken) -> PlaceOutcome: ...
    async def cancel(self, req: CancelRequest, *, session: SessionToken) -> CancelOutcome: ...
    async def lookup_order(self, *, account_id: AccountId, cid: ClientKey,
                           trading_days: Sequence[TradingDay]) -> OrderLookup: ...
    async def scan_orders(self, *, account_id: AccountId, trading_day: TradingDay, page: PageReq) -> OrderPage: ...
    async def scan_trades(self, *, account_id: AccountId, trading_day: TradingDay, page: PageReq) -> TradePage: ...
    async def read_stream(self, *, account_id: AccountId, after_seq: int, limit: int) -> StreamPage: ...  # 仅当 caps.stream_replay；按本身份 owner 过滤
    async def account_view(self, *, account_id: AccountId, max_age_ms: int) -> AccountView: ...
    async def close(self) -> None: ...
```

**结果分类**：`qp_broker_qmt` 维护一张“**来源 × 阶段**”白名单，不在白名单里的一律算 `Unknown`。下表只是候选，每一项都要用契约测试对照锁定版本的 Gateway/SDK 源码，确认“确实发生在落单之前”。

| 操作 | 结果 | 候选白名单 |
|---|---|---|
| `place` | `NotSent`（可重试） | SDK 本地错误 `E_SESSION_CLOSED{outcome: not_sent}`；发送队列入队失败；会话不符（§6.4）；Gateway 在落单前拒绝：`E_RISK_PAUSED`、`E_RISK_RATE`、`E_BUSY`、`E_ACCOUNT_NOT_READY`、`E_AGENT_OFFLINE`、`E_AGENT_DEGRADED`、`E_SAFE_MODE` |
| `place` | `NotSent`（不可重试） | 参数无法编码；`E_INVALID_PARAM`、`E_FORBIDDEN`、`E_UNKNOWN_ACCOUNT` |
| `cancel` | `NotSent`（可重试，**必须沿用同一个 `cancel_key`**） | 与 `place` 的可重试项相同，另加 **`E_RISK_CANCEL_RATE`**。Gateway 先按 `client_cancel_id` 做幂等查找，再检查撤单频控，被限流的请求不会落库（`core/oms.py:904–958`），所以按退避节奏用同一个键重试是安全的 |
| `cancel` | `NotSent`（不可重试） | `E_ORDER_TERMINAL`（订单已经是终态，转而核对 `OrderFact`）、`E_ORDER_NOT_FOUND`、`E_IDEMPOTENCY_CONFLICT`、`E_INVALID_PARAM`、`E_FORBIDDEN` |
| 两者 | `Unknown` | `E_SESSION_CLOSED{outcome: unknown}`、`E_TIMEOUT`、成功回包解码失败（`E_BAD_FRAME{unknown}`）、入队后被取消、`E_INTERNAL`、`E_PAYLOAD_TOO_LARGE`，以及其他所有情况 |

**`Unknown` 的处理**：
- 保留全部预占，并**立即关闭该账户的交易门**（M1），直到该 cid 收敛为确定状态（04）。
- 告警阈值（例如 30 s）只用于升级告警，**不是**允许继续发单的宽限期。
- M1 中默认**不**用原键重放下单（04 规定了 M2 开关及其前提）。
- 撤单结果为 `Unknown` 时，用同一个 `cancel_key` 重试，按订单状态选择栅栏：订单**仍是活动单**，或终态**未经 BROKER 实证**（包括未确认落单的 `UNKNOWN`、仅 Gateway 推断的终态即 `state_source != BROKER`、终态后又复活）时，走 C1/C2——这是真实的撤单意图，如果 Gateway 之前没收到，这次就会真正创建撤单；只有订单满足 C3 的前置条件（已由 BROKER 实证为终态）时，才走 C3 只读查回——命中则返回最初的 `cancel_uid`，未命中则返回 `E_ORDER_TERMINAL`（频控令牌桶耗尽时会先返回 `E_RISK_CANCEL_RATE`，按下文规则用同一个键退避重试），不会新建撤单（`core/oms.py:897–958`）。补绑之前必须核对：执行域与流段/epoch 一致，返回结果中的 `account_id`、`owner`、`cid` 与本地撤单记录一致；任何一项不一致就不绑定，账户进入屏障。

**撤单的三个独立栅栏**（都与新单门相互独立；优先级 P0–P3 的定义见 03）：

| 栅栏 | 适用 | 放行条件 | 说明 |
|---|---|---|---|
| **C1 紧急撤单** | P0（强停 / KILL）、P1（减险，包括**目标 TTL 到期清理**和 **L3 断线挂单清理**） | 存在**已认证**的会话（`current_session(require_live=False)` 返回的 token，可能是 `authenticated_only`，即尚未 LIVE）；订单属于本账户、owner 是本执行身份、cid 已知 | **不要求**账户就绪度，也不要求交易门 OPEN（FROZEN 时也允许）。Gateway 在就绪度或券商委托号不满足时，会把撤单记为 `DEFERRED` 并在条件满足后自动发送，这表示已落库、待发送，不是失败 |
| **C2 常规撤单** | P2（**仅限**算法换槽 / 切片过期清理，例如 `TwapFixed` 换槽时撤残量；**不用于**目标 TTL 到期清理，后者属于 P1、走 C1，见 03）、P3（算法改价） | **P2**：C1 的全部条件 + 会话已 LIVE + 账户就绪度为 `READY`，**不受新单门限制**。**P3**：C1 的全部条件 + 会话已 LIVE + 账户就绪度为 `READY` + 账户的新单门为 OPEN | 条件不满足时，撤单**留在本地队列**，不调用 RPC；条件恢复后，用同一个 `cancel_key` 发出 |
| **C3 终态查回** | **仅允许**用于在同执行域、同 `scope` 内已由 Broker 权威事实**实证为终态**的订单：本地投影 `is_closed == 1` **且** `state_source == BROKER`（04 §4.2）。BROKER 终态在 Gateway 状态机中是吸收态，不会复活（`domain/state_machine.py:197/315`）。用途只是补上 `cancel_key ↔ cancel_uid` 的绑定 | 与 C1 相同：存在**已认证**的会话（`current_session(require_live=False)` 返回的 token，可以是 `authenticated_only`），**不要求** LIVE、`READY` 或新单门 OPEN；同一个 Gateway 库（执行域相同，`scope` 即 epoch 或流段相同）、同一账户、同一 owner、同一 cid | **只读查回**，允许在 FROZEN/DEGRADED 时执行。做法是用同一个 `cancel_key` 重发；Gateway 的处理顺序是幂等查找 → 撤单频控 → 终态检查（`core/oms.py:904–929`）。命中就返回原 `cancel_uid`；未命中且频控令牌桶已耗尽时，先返回 `E_RISK_CANCEL_RATE`——这**不是**“未命中”的结论，按下文规则用同一个键退避重试；未命中且桶未耗尽时返回 `E_ORDER_TERMINAL`，**不会新建撤单**——此时把这次撤单尝试记为“无绑定、已终态”，**绝不**再发起新的撤单。**严禁发 C3**：活动单；未确认落单的 `UNKNOWN`；仅 Gateway 推断的终态（`state_source != BROKER`）——这类终态可能复活为活动单，复活后同键未命中会真的写入一条 `DEFERRED` 撤单（`core/oms.py:904/926/929/969`）。**证明不足时一律禁发 C3**：改走 C1/C2（真实撤单意图），或保持屏障，等只读查单（`lookup_order`、事件流）或人工核验补足 BROKER 终态证据。现有北向 RPC 没有只读撤单参数，“未命中不写入”完全由上述前置条件保证，不靠发出后的补救 |

`KILL`/`DISCONNECT` 来源的撤单可以豁免 Gateway 的撤单频控；平台的普通撤单（来源为 CALLER）照常受限，退避规则见 03。C1/C2/C3 遇到 `E_RISK_CANCEL_RATE` 时，一律按 `NotSent`（可重试）处理：保持同一个稳定的 `cancel_key`，退避等待令牌桶恢复后再发；不得换键，也不得据此推断“未命中”或“已终态”。**外部委托**（owner ≠ `qpx-…`）**一律不撤**——Gateway 也会拒绝跨 owner 撤单，外部单只能在券商侧处理。

**会话绑定**：`place`/`cancel` 必须携带调用方在提交 `DISPATCHING`（或撤单入队）之前读取的 `SessionToken`。如果它已经不是当前会话，或者 `conn_instance` 已经不是底层活跃连接实例，适配器立即返回 `NotSent`（§6.4）。**禁止**在适配器或应用层把请求排队留给下一次连接。从“提交 `DISPATCHING`”到“SDK 实际入队”之间的零让出要求见 §6.4。

**查单**：`lookup_order` 返回 `OrderLookup{status: FOUND | NOT_FOUND_IN_SCOPE, order?, scope: {trading_days, owner, pages, truncated, obs_us}}`。
- `NOT_FOUND_IN_SCOPE` 只表示“这一次在可见范围内没有找到”，**不能**证明委托不存在。
- QMT 的实现方式是 `SCAN`：分页扫描 `query_orders(account, trading_day)` 后按 cid 匹配。OFFSET 分页在页与页之间可能漂移，所以必须在静默窗口内重复完整扫描，并在 `truncated` 中如实报告。
- 所有调用方都按关键字传参，例如 `lookup_order(account_id=…, cid=…, trading_days=[…])`。

**AccountView 与证据规则**：`AccountView` 由 `asset`、`positions`、`debts` 三部分组成，每部分都是 `Observed[...]`。中立化后的资产字段都可以为 None（例如 CREDIT 账户**没有** `frozen_cash_e4`）；禁止把 None 当 0，也禁止把不同的额度字段相加或互相替代（03）。用来开门的证据有以下限制：
- `get_debts` 的结果**没有观测时间**（`obs_us = None`，`freshness = UNKNOWN`）。
- 空的持仓或负债列表**没有水位**，无法证明数据已经刷新。
- Gateway 会把 `max_age_ms` 夹到配置下限（默认 1000 ms），缓存命中时不会刷新。因此“请求的返回时刻”或“多等 1 秒”都**不能**证明刷新。

所以，任何依赖 `AccountView` 开门的恢复步骤都必须做到：在**静默窗口**（期间没有新的未处理输入）内，重复做**完整分页**比较；比较范围包括往日的非终态委托、以及已终态但成交明细不全的委托；同时核验序号缺口、同版本冲突、残单和迟到成交。**证据不足就保持冻结**，交给人工屏障处理。`is_terminal`、单次 OFFSET 扫描、委托 ACK，都不能作为开门或“强停完成”的凭据。

**提交 `VERIFIED` 之前的 5 项重验**：最后一次分页和 `AccountView` 读取，与提交 `VERIFIED` 之间，账户状态可能已经变化。因此在 Actor 的同一轮处理中、写入 `VERIFIED` 的**同一事务**里，必须确认以下 5 项与最后一轮扫描**开始时**记录的值完全相同：
1. **就绪度**：账户就绪度为 `READY`，并且 `ReadinessFact.state_ver` 没有变化。
2. **会话与活跃连接**：`session_gen` 没有变化，`conn_instance` 仍是 SDK 底层**当前活跃**的连接实例（§6.4）。
3. **待处理输入**：该账户已入账的位置和流段号没有变化，没有尚未处理的事实（包括邮箱中排队的），也没有新的 resync。
4. **异常**：没有新的异常标记（外部差额、冻结请求、`FEE_OVERFLOW`、`UNKNOWN`）。
5. **未决撤单与在途**：没有未决的撤单，也没有处于 `DISPATCHING`/`UNKNOWN` 的意图。

任一项变化，屏障就退回到扫描起点，重新做完整的一轮。通过后，在同一个事务中写入 `verified_by = BARRIER_VERIFIED`，并且 `verified_seq = MAX(原 verified_seq, evidence_covered_seq)`，**永不回退**。

`evidence_covered_seq` 只能取**已被证明覆盖**的位置：最后一轮稳定扫描**开始时**记录的已入账位置。前提是这一轮扫描证明了业务状态（委托、成交、持仓、负债）与柜台视图一致，并且第 3 项保证整轮期间没有新输入。**绝不**使用未经证明的“收件箱最大序号”。这个水位的含义是“业务状态已经与柜台核对一致”，而不是“每一个序号都逐条收到过”。

**账户级与标的级要分开**：
- 只有**账户级**屏障（resync、会话或游标问题、账户冻结、`UNKNOWN`）的关闭，才会改变该账户的 `verified_seq`。
- **标的级**冻结（`{account_id, symbol}`）在关闭时，只核对该标的的子账本、持仓和在途单，**绝不**提升账户级的 `verified_seq`。
- 非流式屏障（monitor 冻结、`UNKNOWN`、人工）没有 `next_seq`，04 中对应的列为空。

**人工关闭屏障**：自动恢复无法取得足够证据时，屏障保持 `MANUAL_HOLD`。只有 S3-admin 可以执行 `qp admin barrier close --barrier-id <barrier_id> --evidence <file>`（必须给出精确的 `barrier_id`，范围以该屏障记录为准；只适用于账户级屏障，线协议为 §6.6 的 `barrier_close`）。标的级冻结用 `qp admin unfreeze --barrier-id <barrier_id> --evidence <file>`（线协议为 `unfreeze`），证据必须是券商终端或对账单导出的委托、成交、持仓、负债，并注明操作人和时间。L2 先导入证据，登记 UNALLOCATED/期初基线的调整，然后按**证据的覆盖范围**固化水位：
- 证据带有截取时刻 `T_e`。L2 记录导入开始时该账户已入账的位置 `p_e`，并要求 `T_e` 之后到达的输入全部已经入账，并与证据核对一致；否则拒绝关闭。
- 证据与水位的映射必须持久化（04 中对应的证据记录表）：`(barrier_id, baseline_id, scope = 账户 | 账户 + 标的, evidence_sha256, T_e, p_e, operator, imported_us)`。其中 `p_e` 就是人工证据的 `evidence_covered_seq`。
- 账户级关闭：新的 `verified_seq = MAX(原值, p_e)`，`verified_by = BASELINE`，并记录 `baseline_id`（指向证据）。它表示 `p_e` 之前的区间由人工证据覆盖，而不是逐事件证明；之后如果再收到序号 ≤ `p_e` 的事件，只与基线做一致性核对，**不再改账**，不一致就告警并重新进入屏障。
- 标的级关闭：只为该标的登记基线，**不改变**账户级水位。

关闭前执行与自动核验相同的 5 项重验，然后提交。委托 ACK、委托终态、“等了一段时间没有新事件”，都**不能**作为人工关闭的依据。

### 6.4 发送栅栏：会话绑定与零让出（G-SDK-2，M1 放行前置）

公开 SDK 的行为是：已认证但还不是 LIVE 的会话就能发 RPC；在非回调上下文中，RPC 会**等待**一个可用会话，而等待期间可能已经换成新会话。因此需要两层保证：

**L2 侧：零让出，或在入队前全量复核**
- 发单前的**全部 9 项**原子复核（§7.5）必须在**实际交给 SDK 入队之前**完成。这 9 项是：租约 `conn_gen`、精确代次、当前目标及其状态、`abs_deadline_us`、暂停与冻结（全局/策略/book/**账户级**暂停，包括 Actor 账户门和已知的 Gateway 账户暂停；账户级和标的级冻结；`FEE_OVERFLOW`（A 档）的账户新开仓冻结、B 档的 book 新开仓暂停）、`current_session()` 与 `conn_instance`、账户交易门、互锁登记，以及参考源可用、`ref_gen` 未变、参考报价新鲜。
- 推荐做法：Actor 在**同一个同步执行段**内完成全量复核、提交 `DISPATCHING`（SQLite 同步写入）、调用 `await broker.place(...)`，中间**没有任何让出点**——不 await 其他协程，也不把 SQLite 写入放到线程池。
- 如果实现上无法避免让出（例如数据库写入必须异步），那么在调用适配器之前，必须基于内存状态把**同样的 9 项全部**重新同步复核一遍，不能只挑其中几项。任一项失败，就另起一个事务把意图标为 `ABORTED_BEFORE_SEND` 并释放预占，绝不发送。
- **撤单不走这套新单栅栏**，而是使用 §6.3 的撤单独立栅栏（owner/cid、当前会话、账户就绪度）。

**适配器侧：绑定当前活跃连接实例**
- **为什么只检查 LIVE 和 token 不够**：SDK 的 `_end()` 可能已经结束了当前连接，而公开状态仍然显示 LIVE。此时普通 RPC 会等待，随后被下一个连接选中发出（`sdk/client.py:839–856,1753–1828`）。
- 因此 `qp_broker_qmt` 必须启用**连接实例绑定闸门**：
  - `SessionToken.conn_instance` 记录签发时 SDK 底层活跃连接实例的标识（连接代际 / gen id）。
  - `place`/`cancel` 在**第一个挂起点之前**做两次同步核对：底层活跃连接实例仍是 `conn_instance`，并且它还没有被 `_end()` 标记为结束。两项都通过后，以“**不等待下一个连接**”的方式把请求交给**这个实例**入队。
  - 任一核对失败，或者 SDK 进入了等待新会话的路径，立即返回 `NotSent`。**绝不**跨重连发送。
- 锁定版本的公开 SDK 目前没有暴露“连接实例标识”和“不等待发送”这两个能力。可选做法：
  - (a) 在 qmt-gateway SDK 中增加这两个公开能力（需要在 Gateway 仓单独立项）；
  - (b) 在 `qp_broker_qmt` 中写一个**绑定锁定版本**的适配垫片，并用契约测试覆盖“`_end()` 之后仍显示 LIVE”的窗口。
- 用 G-SDK-2 契约测试证明上述闸门成立后，`caps.session_bound_send = "VERIFIED"`；否则为 `"UNVERIFIED"`。

在其中任一保证得到测试证明之前，**不得用于实盘**。

### 6.5 BrokerEventSink 与事实类型

```python
class BrokerEventSink(Protocol):     # 由 L2 实现；必须在返回之前完成持久化（SDK 在回调返回后才推进游标）
    async def on_fact(self, fact: BrokerFact) -> None: ...
```

每条事实都带有 `StreamCoord`，凡是与委托或成交相关的事实还带有 `owner` 以及能定位到订单/成交的键。

| 事实（`BrokerFact` 的变体） | 来源 | 语义 |
|---|---|---|
| `OrderFact{coord, order_key, cid?, owner, version, state, state_source: GATEWAY \| BROKER, filled_qty, filled_amount_e4, cancel_state, reject_code?}` | 委托状态事件、PLACE 类 ack | 规范键见 §5.1（本身份委托按 cid，外部委托按 `scope` + `order_uid`）。只在**同一执行域、同一 `scope`（epoch 或流段）、同一订单**内按 `version` 覆盖，不按 rank 取最大值。允许“撤单失败 → 回到 `PARTIALLY_FILLED`/`ACCEPTED`”，也允许“更高版本复活一个终态”。`state_source = GATEWAY` 的推断终态不能直接释放全部资源（03） |
| `TradeFact{coord, trade_key, trade_uid: str \| None, order_key?, cid?, owner, exchange, symbol, side, qty, price_e4, amount_e4, commission_obs_e4?, trading_day}` | 成交事件 | 持仓的唯一事实来源。`trade_key = (ExecDomain, account_id, trading_day, exchange, broker_trade_id, broker_order_id)`，按它去重；`trade_uid` 只是辅助字段（QMT 的整数 uid 编码为 TEXT：十进制、无前导零，与 04 一致），04 只用它建立**非唯一**的辅助索引，不用它去重（不同的成交自然键，包括不同 epoch 下的成交，可能有相同的 `trade_uid`）。`owner` 取 Gateway 成交回报的 `strategy_id`，为 None 表示未关联的成交 |
| `CancelResultFact{coord, order_key, cid, owner, cancel_uid, cancel_key?, accepted, cancel_state, reason_code?}` | CANCEL 类 ack | **独立的撤单结果**，不是委托终态，不能与 `OrderFact` 合并推断。Gateway 的 ack 只带 `cancel_uid`，适配器通过已持久化的 `cancel_key ↔ cancel_uid` 绑定（来自 `CancelAck`）填写 `cancel_key`。如果 ack 先于绑定到达，`cancel_key` 为空，L2 按 `(ExecDomain, cancel_uid)` 暂存，等绑定建立后再关联。若绑定始终缺失（`CancelAck` 丢失），按 §6.3 补绑：订单仍活动，或终态未经 BROKER 实证（包括未确认落单的 `UNKNOWN`、仅 Gateway 推断的终态）时，用同一个 `cancel_key` 走 C1/C2 重试；只有订单已由 BROKER 实证为终态（`is_closed == 1` 且 `state_source == BROKER`）时，才走 C3 只读查回（`require_live=False`），未命中不新建撤单；证明不足时禁发 C3 |
| `ReplayDoneFact{coord, account_id, start_cursor_seq, cursor_seq}` | 适配器生成：会话认证时从公开属性 `cursors` 读取 `start_cursor_seq`；SDK 进入 LIVE 时，在 `on_connection_state(LIVE)` 中同步读取 `cursor_seq`；然后投递到对应 Actor 的邮箱 | 表示该账户在本次会话中已通过 `replay_done` 核验，SDK 游标已推进到 `cursor_seq`（`sdk/cursor.py:253–277`）。它写入**独立的回放标记表**，不进业务收件箱；只有 §6.1 的 4 项 `trusted_origin` 谓词全部成立时，才能推进 `verified_seq`（`verified_by = REPLAY_DONE`）。它**不是** resync，也不会打开处于屏障中的账户 |
| `ResyncFact{coord, next_seq, reason: SERVER_RESYNC \| VISIBILITY_CHANGED}` | SDK `on_resync` | 账户立即关门并进入恢复屏障；`segment` 加一。`next_seq − 1` 不是已核验水位（§6.1）。`VISIBILITY_CHANGED` 时，在同一个入账事务中写入新的持久化 `observe_all`（§6.1 谓词第 3 项） |
| `SessionFact{session_gen, state}` | SDK 连接状态变化 | 任何离开 LIVE 的变化都会关闭该执行域内所有账户的交易门 |
| `ReadinessFact{account, readiness, state_ver}` | 账户状态推送 | `state_ver` 只在 Gateway 同一个进程生命周期内单调 |

资金、负债的入账**不是**流事实，只能通过 `AccountView` 拉取，并与成交分开核对。SDK 内部的 gap/overflow 重连不会触发回调，而是表现为 `SessionFact`。

### 6.6 监控与控制：MonitorEventPort、LedgerReadPort、ExecControlPort

```python
class MonitorEventPort(Protocol):    # 用 qpm 身份（observe_all=true, can_trade=false）独立订阅，与 L2 的连接互不影响
    domain: ExecDomain
    def visibility(self) -> Visibility: ...    # {observe_all, external_orders: PARTIAL, unlinked_fills: HIDDEN_IN_STREAM}
    async def subscribe(self, sink: MonitorSink, accounts: Sequence[AccountId],
                        start: Literal["STORED", "EARLIEST"]) -> None: ...   # 所有 owner 的流事实（类型同 §6.5）
    async def scan_orders(self, *, account_id: AccountId, trading_day: TradingDay, page: PageReq) -> OrderPage: ...
    async def scan_trades(self, *, account_id: AccountId, trading_day: TradingDay, page: PageReq) -> TradePage: ...
    async def account_view(self, *, account_id: AccountId, max_age_ms: int) -> AccountView: ...
    async def close(self) -> None: ...
    # 类型层面就没有 place/cancel。SDK 内部的心跳数据（如 account_heads）不属于这个端口

class LedgerReadPort(Protocol):      # L2 经管理端点提供的只读账本视图（qp-link/1 没有 observer 角色）
    async def account_gates(self) -> list[AccountGateView]: ...                       # 账户交易门、屏障、标的冻结及其原因
    async def book_ledger(self, *, account_id: AccountId) -> BookLedgerView: ...      # 各 (strategy, book) 子持仓、UNALLOCATED、预占、在途
    async def open_intents(self, *, account_id: AccountId) -> list[OrderIntentView]: ...

class ExecControlPort(Protocol):     # 由 L2 实现；qp-monitor 只拿到 freeze 这一项权限（monitor 角色）
    async def freeze(self, scope: FreezeScope, reason: FreezeReason, evidence: Evidence) -> FreezeAck: ...
# FreezeScope  = {account_id} 或 {account_id, symbol}
# FreezeReason = EXTERNAL_DIFF | FORCED_LIQUIDATION | SELLABLE_ENCROACHED | UNEXPLAINED_DEBT | WATCHDOG

class AdminReadPort(Protocol):       # L2 经管理端点提供的只读快照，共 7 组；本节是权威规范，03 §8.1、05 §3 引用同名的 7 组
    async def runtime_info(self) -> RuntimeInfoView: ...
        # 执行域、boot_seq、l2_boot_id、l2_state、loop_lag_ms、收件箱积压、各执行域的 SessionFact/ReadinessFact、caps、停机状态
    async def strategy_sessions(self, *, strategy_id: StrategyId | None = None) -> list[StrategySessionView]: ...
        # 代次与 active_generation、子进程 {pid, os_identity, state, exit_code?}、conn_gen 内存租约、心跳、blocked[]、SWITCHING 进度
    async def barriers(self, *, account_id: AccountId | None = None, include_closed: bool = False, limit: int = 50) -> BarriersView: ...
        # resync_barriers（含 barrier_id、state_ver）、stream_watermarks、replay_done_marks 与 4 项 trusted_origin 谓词诊断
    async def baselines(self, *, account_id: AccountId | None = None, trading_day: TradingDay | None = None) -> BaselinesView: ...
        # manual_baselines、ledger_opening_baselines、未核销的 external_anomaly_audit、admin_ops 审计尾部、（M2）admin_requests
    async def ledger_detail(self, *, account_id: AccountId, strategy_id: StrategyId | None = None, book: BookId | None = None) -> LedgerDetailView: ...
        # 子账本的现金/持仓/两融合约、UNALLOCATED、预占、跨账户互锁
    async def risk_and_queues(self, *, account_id: AccountId | None = None, strategy_id: StrategyId | None = None) -> RiskQueuesView: ...
        # 四级暂停（含 pause_id、pause_ver、kind）、FEE_OVERFLOW 锁、book 执行策略、配额、P0–P3 撤单队列与令牌桶
    def watch_events(self, *, topics: Sequence[AdminTopic]) -> AsyncIterator[AdminEvent]: ...
# AdminTopic = gate_changed | barrier_updated | unknown_detected | strategy_lease_changed | switch_progress | anomaly_logged
# 只读快照来自 Actor 每次提交后发布的不可变内存快照，或 L2 侧只读 WAL 连接（mode=ro + PRAGMA query_only=ON，专用线程，有界超时）；
# 绝不在 Actor 的零让出发单段（§6.4）内执行查询。早期稿中的 ExecStatusPort 已并入本端口，不再使用该名称：
#   runtime_info → runtime_info；strategies → strategy_sessions；controls → barriers + risk_and_queues；admin_audit → baselines
```

**端口与模块路径**：
- `qp_contracts.ports.broker`：`BrokerPort`、`BrokerCaps`、`BrokerEventSink` 与事实类型；
- `qp_contracts.ports.monitor`：`MonitorEventPort`；
- `qp_contracts.ports.control`：`ExecControlPort`；
- `qp_contracts.ports.ledger`：`LedgerReadPort`、`AdminReadPort`；
- `qp_contracts.ports.data_source`：`MarketDataSource`；
- `qp_contracts.ports.datafeed`：`DataFeed`、`Clock`。

`qp-admin/1` 的帧、视图与 sans-IO 客户端位于 `qp_contracts.admin`。引用时一律写出子模块，例如 `qp_contracts.ports.broker.BrokerPort`；`ports/__init__.py` 不做聚合再导出（01 §1.2）。

**按角色裁剪的读权限**（✔ 为完整字段；“摘要”只含状态、计数、时长和版本号，去掉 `evidence_json`、证据路径、`operator_claim` 和规范化参数原文；任何角色都看不到令牌或证据原文）：

| 方法 / 主题 | `viewer` | `monitor` | `operator`（M2） | `admin` |
|---|:-:|:-:|:-:|:-:|
| `LedgerReadPort.*` | ✔ | ✔ | ✔ | ✔ |
| `runtime_info` | ✔ | 摘要（指标白名单：`l2_state`、`loop_lag_ms`、积压、会话/就绪、停机状态） | ✔ | ✔ |
| `strategy_sessions` | ✔ | ✘ | ✔ | ✔ |
| `barriers` | 摘要 | 摘要 | 摘要 | ✔ |
| `baselines`（不含 `admin_requests` 的部分） | 摘要 | 摘要（仅未核销异常） | 摘要 | ✔ |
| `baselines.admin_requests`（M2，审批请求只在这里暴露） | 摘要 | ✘ | 摘要（仅本主体提交的请求） | ✔ |
| `ledger_detail` | ✔ | ✘ | ✔ | ✔ |
| `risk_and_queues`（不含任何审批请求详情） | ✔ | 摘要 | ✔ | ✔ |
| `watch_events` | 全部主题 | `gate_changed`、`barrier_updated`、`unknown_detected`、`anomaly_logged` | 全部主题 | 全部主题 |

qp-monitor 以 `monitor` 角色读取上表中明确列出的白名单指标，**不**借用 `viewer` 角色。M2 的 `admin_requests` **只**通过 `AdminReadPort.baselines` 暴露；`risk_and_queues` 不得包含审批请求，避免借道绕过上表的裁剪。

**管理端点的访问控制**（解决“独立服务身份的 qp-monitor/qp-web 连不上 L2 私有端点”的问题）。本节对 **L2 管理端点**（端点标识 `exec/<group>`）和 **qp-data 管理端点**（端点标识 `data/<group>`，05）都适用，但两个端点的凭据完全独立，见下文“密钥派生”：
- **Windows（M1 首期）**：**只能**用 Win32 `CreateNamedPipeW` 创建命名管道（与 §7.2 的 `npipe` 方式相同），管理端点**不提供 TCP 备选**。
  - **建管**：`FILE_FLAG_OVERLAPPED` + `FILE_FLAG_FIRST_PIPE_INSTANCE`；名字已被占用就拒绝启动（B5）；拒绝远程客户端；限制实例数。
  - **DACL**：由 SDDL 生成。只有服务端自身的服务 SID（`NT SERVICE\qp-l2-<group>`，或 qp-data 管道的 `NT SERVICE\qp-data-<group>`）持有 `FILE_CREATE_PIPE_INSTANCE`。客户端主体只授予 `FILE_READ_DATA | FILE_WRITE_DATA | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE`，**不得**授予 `GENERIC_WRITE`/`FILE_GENERIC_WRITE`，因为二者包含 `FILE_APPEND_DATA`，对管道而言就是 `FILE_CREATE_PIPE_INSTANCE`，持有它就能抢建伪实例。
  - **客户端打开方式**：`CreateFileW` 带 `SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION`（服务端只能识别客户端身份，不能以客户端身份行事）；句柄不可继承。
  - **服务端核对客户端：以连接自身的 OS 令牌为准**。Win32 的 `ImpersonateNamedPipeClient` 绑定的是**最后一条从管道读到的消息**的安全上下文，所以顺序必须是：
    1. 先**有界读取首帧**（即 `hello`，大小上限按帧规则）。此时只做解码，**不信任、不执行**其中任何声明；
    2. 立即调用 `ImpersonateNamedPipeClient` → `OpenThreadToken(TOKEN_QUERY)`，取得并核验**这条连接**的实际客户端令牌（用户 SID、组 SID、完整性级别）；
    3. 立即 `RevertToSelf()`，回到服务自身的身份。

    之后才用令牌得到的 `principal` 去核对 `hello` 中的 `endpoint_id` 和 `role_req`。取不到令牌或模拟失败，就直接断开。`GetNamedPipeClientProcessId` 与进程创建时间只作为**辅助补强**（例如记录审计、发现明显不一致时断开），不能单独作为身份依据。
  - **客户端核对服务端（反向验证）**：`GetNamedPipeServerProcessId` → `OpenProcess` → `OpenProcessToken`，核对服务端令牌 SID 等于该端点预期的服务 SID，并核对 `ProcessIdToSessionId == 0`；同时校验握手中的 `server_mac`。任一项不符，客户端在发出任何令牌派生值之前就断开。
- **POSIX（跨平台兼容）**：`unix:///run/qp/<execution_group>/admin.sock`，属主 `qp-exec`，属组 `qp-ops`，权限 **0660**；父目录 0750，同样属组 `qp-ops`。qp-monitor 的服务用户和运维人员加入 `qp-ops` 组。服务端用 `SO_PEERCRED` 取得**这条连接**的对端凭据；客户端同样用 `SO_PEERCRED` 核对服务端 uid 等于 `qp-exec`（qp-data 端点为 `qp-data`）。
- **句柄转交与连接绑定**：已经通过认证的连接句柄或 fd 仍然可能被转交给另一个进程（Windows `DuplicateHandle`，POSIX `SCM_RIGHTS`），连接令牌在这种情况下仍然显示原主体。所以：
  - 握手之后，**每个请求**（写请求是强制要求，读请求也执行）都必须带**连接绑定的请求认证**：`req_mac = HMAC(K_sess, "qp-admin/1|req" ‖ req_seq ‖ op_id ‖ action ‖ scope_key ‖ params_sha256)`。
    - `K_sess` 由**双方各自在内存中**派生并持有（见下文“密钥派生”），从不落盘，也不出现在任何帧里。
    - **服务端从规范化载荷重新计算 `params_sha256`**，用自己算出的值去校验 `req_mac` 和查幂等，**不信任**客户端随帧传来的摘要。
  - `req_seq` 在每条连接上从 1 严格递增；重复、跳号或倒退都视为重放，直接断开。
  - **防护范围**：`req_mac` 防止拿到转交句柄的进程**伪造新的请求**（尤其是写请求）。只拿到句柄、但没有 `K_sess` 的进程无法构造有效请求，服务端一旦收到无效的 `req_mac`，就**立即断开整条连接**，连同订阅推送一起切断。
  - **精确的隔离边界**（05 的 qp-data 管理管道与 DataFeed 管道采用同一口径）。本协议**保证**以下三点：
    1. `req_mac` 防止拿到转交句柄的进程**伪造新的请求**（尤其是写请求）；
    2. **句柄不可继承**：客户端句柄 `bInheritHandle=FALSE`，持有管道期间派生子进程时用 `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` 排除该句柄。这只能防止**被动继承**，不能防止其他进程**主动**用 `DuplicateHandle` 取走句柄；
    3. **无效即断开**：收到无效的 `req_mac`、`req_seq` 异常或任何协议异常时，立即断开整条连接（连同订阅推送）。

    本协议**不承诺**：句柄已被其他进程**主动**转交（对客户端进程持有 `PROCESS_DUP_HANDLE` 并执行 `DuplicateHandle`）之后，服务端已经授权发出的推送（`watch_events`）和在途响应的**机密性**。说明：`PROCESS_DUP_HANDLE` 并不等同于读取进程内存所需的 `PROCESS_VM_READ`，所以这里不把“能转交句柄”当作“本来就能读内存”来豁免。这一残余风险由两点控制：客户端运行在只有本人和管理员能访问的进程中（不向其他主体授予 `PROCESS_DUP_HANDLE`）；推送内容按角色裁剪，不含令牌和证据原文。M1/M2 都不做帧级加密；如果将来需要对转交后的推送保密，须在 M3 引入帧级加密或等效机制。
  - 握手前就被转交的句柄，因为没有令牌无法完成 `client_mac`，同样被拒绝。
- **身份 → 允许的角色集**：每个连接只声明一个角色，`role_req` 必须属于该身份在**该端点**上的允许集合，并且要通过**该端点、该身份、该角色**的令牌校验。

| OS 身份（principal） | L2 端点 `exec/<group>` 允许的角色集 | qp-data 端点 `data/<group>` 允许的角色集 | 令牌（按端点 × 主体 × 角色分别签发，互不相同） |
|---|---|---|---|
| `NT SERVICE\qp-monitor-<group>` | {`monitor`} | ∅（qp-monitor **不访问** `data/<group>` 管理管道；数据源健康只经 `DataFeed.on_status` 与既有的只读观测链获取） | `S3-freeze@qp-monitor#exec` |
| `NT SERVICE\qp-web-<group>`（M2） | {`viewer`, `operator`} | {`viewer`} | `S3-read@qp-web#exec`、`S3-web@qp-web#exec`、`S3-read@qp-web#data` |
| `qp-ops` 组成员（运维个人标准用户） | {`viewer`, `admin`} | {`viewer`, `admin`} | 每人分别持有 `S3-read@<user>#exec`、`S3-admin@<user>#exec`、`S3-read@<user>#data`、`S3-admin@<user>#data` |
| 可选的 `qp-viewers` 组成员 | {`viewer`} | {`viewer`} | `S3-read@<user>#exec`、`S3-read@<user>#data` |
| 其他身份（含 `qmt-desk`、对方端点的服务 SID、任何 AppContainer） | ∅ | ∅ | 直接断开 |

  - 拒绝：跨端点、跨主体或跨角色的凭据，客户端自报身份，默认 admin，以及校验失败后回退到较低角色。**两个端点之间不得共享或复制 `K` 或 S3-admin 令牌**。
  - POSIX 的属组和 Windows 的 DACL 只是“能不能打开端点”的通行权，不能代替逐连接的角色校验。

**角色与操作**（原则：**Web 能自主关门，不能自主开门**；下表针对 L2 端点。qp-data 端点的 `admin` 只能执行本机手动切源一类的数据面操作，05）：

| 角色 | 典型持有者 | 允许 |
|---|---|---|
| `viewer` | `qp admin status`、只读运维账号；M2 的 qp-web 只读连接 | 按上表裁剪的 `LedgerReadPort` + `AdminReadPort`；没有任何写或冻结权限 |
| `monitor` | qp-monitor | 按上表裁剪的白名单读取 + `freeze` |
| `operator`（M2） | qp-web | viewer 的全部读权限，加上：<br>**关门类**：`freeze`；`pause`；`withdraw{strategy, book}`；`terminate`/`restart` 策略宿主（由 L2 执行）；<br>**切换代次**：`strat_switch` 只能切到**已由 admin `deploy` 登记**的代次，并且必须带预期版本（见下文）；<br>**开门请求**：`open_request`（见下文），**不改变任何门** |
| `admin` | 本机 `qp admin`/`qp strat`/`qp down` CLI（运维人员） | 全部操作：`deploy`、`strat_switch`、`resume`、`barrier_close`、`unfreeze`、`approve`，以及**只有 admin 能调用**的 `shutdown_prepare`。`barrier_close`/`unfreeze` 的证据只能由 CLI 在本机受控导入（`--evidence <file>`），不经浏览器上传，也不按 URL 抓取 |

- **CLI 语法与持久化范围键**（CLI 写法与 04 的规范化存储不同，由 CLI 按下面的规则转换；各标识符的字符集都不含 `:`，见 §2.1，所以转换没有歧义）：
  - 暂停：`qp admin pause --scope <GLOBAL|ACCOUNT|STRATEGY|BOOK> [--target <id>] [--cancel-open]`，对应线协议 `pause{scope_key, cancel_open}`。`scope_key` 的规则：
    - `GLOBAL`：不带 `--target`，`scope_key = GLOBAL`；
    - `ACCOUNT`：`--target <account_id>`，`scope_key = ACCOUNT:<account_id>`；
    - `STRATEGY`：`--target <strategy_id>`，`scope_key = STRATEGY:<strategy_id>`；
    - `BOOK`：`--target <strategy_id>:<book>`，`scope_key = BOOK:<strategy_id>:<book>`。

    标的级的 `SYMBOL:<account_id>:<symbol>` 只用于冻结，不用于暂停。`--target` 缺失、多余或格式不合法时，直接拒绝。
  - 每条暂停都持久化在 04 的 `pauses(pause_id, scope_type, scope_key, kind, pause_ver, state)` 中：`kind ∈ {MANUAL, SHUTDOWN, EMERGENCY}`，`state ∈ {ACTIVE, RELEASED}`，`pause_ver` 在每次更新或解除时单调递增。`pause` 命令写入的是 `MANUAL`。
  - **计划停机只用 `shutdown_prepare`**：它只有 admin 能调用，**不能**用普通的 `pause` 代替（见下文“停机控制”）。
  - 人工关闭屏障统一为 `qp admin barrier close --barrier-id <barrier_id> --evidence <file>`，标的级解冻为 `qp admin unfreeze --barrier-id <barrier_id> --evidence <file>`。**必须**给出精确的 `barrier_id`；同一范围下有多个屏障时，不得隐式任选一个。
- **开门类操作分三种，语义互不相同**（请求种类与 04 `admin_requests.kind` 一致）：
  - **`RESUME` — `resume{pause_id, pause_ver}`：只解除暂停**。
    - 只解除这一条**精确版本**的暂停；`pause_ver` 与当前值做比较并交换（CAS），不符就返回 `E_STALE`。
    - **不**改变任何屏障、冻结、`UNKNOWN`、`FEE_OVERFLOW` 锁和 `verified_seq`，也**不**写 `manual_baselines`。返回值列出解除后仍然阻断发单的门。
    - M2 的审批证据：批准人身份 + 解除理由（文本；附件只记摘要），**不需要也不得**写入柜台基线。
    - 解除 `kind=SHUTDOWN` 的暂停时，必须附上停机核验记录，即那次强停双扫结论对应的 `admin_ops` 引用。
  - **`BARRIER_CLOSE` — `barrier_close{barrier_id, barrier_state_ver}`：人工关闭账户级屏障**（包括账户级的 `monitor_freeze`）。
    - **只适用于账户级屏障**：精确的 `barrier_id`；`barrier_state_ver` 与当前值 CAS；附可信柜台证据（CLI 本机导入）。
    - 按 §6.3 的人工关闭规则执行：`T_e`/`p_e`、5 项重验、证据映射持久化。写入的 `manual_baselines` 必须引用**同一个** `barrier_id`。
    - 按规则固化该账户的 `verified_seq`。
  - **`UNFREEZE` — `unfreeze{barrier_id, barrier_state_ver}`：解除标的级冻结**。
    - **只适用于 `{account_id, symbol}` 级冻结**：精确的 `barrier_id`；`barrier_state_ver` CAS；附该标的的柜台证据。
    - 只登记该标的的基线，**不改变**账户的 `verified_seq`、`verified_by` 和 `baseline_id`，也不解除任何账户级屏障。
- **屏障版本 `state_ver`**：`resync_barriers.state_ver` 在创建时为 1；屏障的状态、原因、范围或附带证据**每发生一次变化**（包括重复冻结、退回扫描起点、进入 `MANUAL_HOLD`、导入证据），`state_ver` 就加一。所有开门审批和人工重验都按 `barrier_state_ver` 做 CAS，版本不等就拒绝。
- **两步审批（M2）**：
  1. `operator` 提交 `open_request{request_id, kind: RESUME | BARRIER_CLOSE | UNFREEZE, target, expected, reason, ttl_s}`：
     - `target`：`RESUME` 为 `{pause_id}`；`BARRIER_CLOSE`/`UNFREEZE` 为 `{barrier_id}`。
     - `expected`：`{boot_seq, pause_ver}` 或 `{boot_seq, barrier_state_ver}`。
     - 请求**限时**：由服务端计算 `expires_us = created_us + ttl_s * 1_000_000`（所有时间戳都以微秒为单位），`ttl_s` 默认 900（即 15 分钟），上限可配置；客户端传来的 `expires_us` 一律忽略。
  2. `admin` 在本机执行 `qp admin approve <request_id> [--evidence <file>]`，**只能批准一次**。
  3. Actor 在**同一事务**内校验：
     - 请求仍为 `PENDING_APPROVAL`，且决定时刻**严格早于**期限：`decided_us < expires_us`。一旦 `decided_us >= expires_us`，请求一律置为 `EXPIRED`，不再做后面的校验；
     - 当前 `boot_seq` 与 `expected` 相同；
     - 目标仍然存在，并且 `pause_ver`/`barrier_state_ver` CAS 通过；
     - `BARRIER_CLOSE`/`UNFREEZE` 生成的基线引用的正是请求中的 `barrier_id`，并且基线的**标的也一致**：`UNFREEZE` 要求 `manual_baselines.symbol` 等于该屏障的 `symbol`；`BARRIER_CLOSE` 要求基线的 `symbol` 为空（账户级）。04 已通过 `symbol_key`（`COALESCE(symbol, '')` 的生成列）把标的归一键纳入复合唯一键和复合外键，SQL 层面就能拒绝同一屏障下不同标的的基线；Actor 仍在同一事务中核验标的一致性，作为纵深防御。

     全部通过后，才执行上面对应的开门语义。
  4. **终态**（与 04 一致），等号边界只有一种归属：
     - `APPROVED`：只有 `decided_us < expires_us` 且全部校验通过时才能写入。
     - `EXPIRED`：凡是 `decided_us >= expires_us`（包括恰好等于期限），一律写成 `EXPIRED`，不再写 `REJECTED{EXPIRED}`。
     - `REJECTED`：**只用于未超期**的失败，`reason ∈ {BOOT_CHANGED, STALE_TARGET, EVIDENCE_INVALID, RECHECK_FAILED}`，例如 CAS 失配。

     **审计映射**：批准操作本身是一条 `admin_ops` 记录（`action=approve`，带客户端的 `op_id`）。它的 `audit_id` 在同一事务中写入 `admin_requests.approved_audit_id`；该列唯一，保证每个请求只被批准一次，也保证一条批准记录只能对应一个请求。任何终态都不可逆，要重新提交新请求；重复批准返回 `E_ALREADY_DECIDED`。批准本身不能替代证据和重验。
  5. **最小 SQL 约束**（由 04 落表）：
     - `RESUME` 要求 `pause_id`、`pause_ver` 非空；`BARRIER_CLOSE`/`UNFREEZE` 要求 `barrier_id`、`barrier_state_ver` 非空；
     - `APPROVED` 要求 `approved_by`、`approved_audit_id`（指向批准那条 `admin_ops.audit_id`）、`decided_us` 非空，且 `decided_us < expires_us`；`BARRIER_CLOSE`/`UNFREEZE` 被批准时还要求 `baseline_id` 非空，且该基线的 `barrier_id` 等于请求中的 `barrier_id`（跨表检查由 Actor 在同一事务中执行，并配负例测试）。
- **切换代次的预期版本前置条件**：`strat_switch{strategy_id, target_generation, expected_boot_seq, expected_active_generation, expected_book_ver}`，M2 的 `operator` 和 CLI 的 `admin` 都必须带这些字段（CLI 先读当前值再填入，并让运维确认）。Actor 在开始 §7.5 第 1 步的状态转移**之前**串行比较这三个值，任一不符就返回 `E_CONFLICT`，不改变任何状态。这样可以挡住“另一操作者刚刚切过代”或者“旧标签页”发出的陈旧切换。
- **停机控制：`shutdown_prepare` 与 SCM STOP 的原票据复核**（01 §6.3；持久化合同与 04 的 M1 DDL 逐字一致，是唯一的一套停机状态机）：
  - **持久状态**（04 §2.2，`user_version = 1`）：
    - `pauses(pause_id, scope_type, scope_key, kind, pause_ver, state)`：`kind ∈ {MANUAL, SHUTDOWN, EMERGENCY}`，`state ∈ {ACTIVE, RELEASED}`。`MANUAL` 由 `pause` 写入；`SHUTDOWN` 由 `shutdown_prepare` 和 `PRESHUTDOWN` 写入；`EMERGENCY` 由应急隔离流程写入（01 §6.3）。
    - `stop_intents(stop_intent_id, boot_seq, scope_key, drain_ver, ticket_sha256, state, expires_us, issued_us, consumed_us)`：`state ∈ {ISSUED, CONSUMED, REJECTED, EXPIRED}`；`ticket_sha256 = SHA-256(stop_intent_id ‖ boot_seq ‖ scope_key ‖ drain_ver ‖ expires_us)`。同一 `(boot_seq, scope_key)` 最多只有一条 `ISSUED`。
    - `exec_meta` 中的三个键：
      - `l2_lifecycle_state ∈ {RUNNING, DRAINED, STOPPING, STOPPED_CLEAN}`；
      - `clean_shutdown ∈ {'0','1'}`；
      - `drain_ver`：当前 `boot_seq` 内单调递增，启动时归零。
  - **准备阶段**：`qp down` 以 `admin` 身份调用 `shutdown_prepare{op_id}`，L2 依次执行：
    1. 持久化 `pauses(scope_type=GLOBAL, scope_key=GLOBAL, kind=SHUTDOWN, state=ACTIVE)`；
    2. 执行强停编排（逐单 P0 撤单 → 静默期双扫确认 BROKER 终态）；
    3. 收敛后，在**同一事务**中递增 `exec_meta.drain_ver`、插入一条 `stop_intents(state=ISSUED)`、置 `l2_lifecycle_state=DRAINED`；
    4. 把**不可变的停机票据** `(stop_intent_id, boot_seq, scope_key, drain_ver, ticket_sha256, expires_us)` 原子发布给 SCM 控制处理器；
    5. 向 SCM 开放 `SERVICE_ACCEPT_STOP`。
  - **`ISSUED` 的三种去向**（都是终态，不可逆）。**不变量：`l2_lifecycle_state=RUNNING` 时不存在任何 `ISSUED` 票据**。凡是回到 `RUNNING` 的转移，都必须在同一事务中把当前所有 `ISSUED` 置为 `REJECTED`（到期的情况为 `EXPIRED`），并撤回 `SERVICE_ACCEPT_STOP`：
    - **`REJECTED`（撤销）**：在 `DRAINED` 期间，只要收到任何新的 `BrokerFact`（含迟到成交）、会话或连接实例变化、并发 `resume`、新目标或新的写管理操作，L2 就在同一事务中递增 `drain_ver`，把当前 `ISSUED` 置为 `REJECTED`，并把 `l2_lifecycle_state` 置回 `RUNNING`。再次收敛需要重新执行 `shutdown_prepare`，生成**新的** `stop_intent_id`。
    - **`EXPIRED`（到期）**：**达到**期限（`now_us >= expires_us`）仍未被消费的 `ISSUED`，在同一事务中置为 `EXPIRED`、`l2_lifecycle_state` 置回 `RUNNING`。
    - **`CONSUMED`（消费）**：只能由下文通过复核的 STOP 置为 `CONSUMED`，并且只能从 `DRAINED` 状态消费。
  - **SCM STOP 的处理**：SCM 控制处理器投递 STOP 时，必须**连同当时已经发布的那张停机票据的快照**一起投递，即 `ScmStop{ticket}`。没有票据就投递 `ticket = None`，必然被拒绝。处理器自己不做任何判断。
  - **Actor 复核原票据**：Actor 消费 `ScmStop{ticket}` 时，逐项核对**这张原票据**与当前持久状态：
    - 当前 `exec_meta.l2_lifecycle_state == 'DRAINED'`（`RUNNING` 状态下绝不消费任何 `ISSUED`）；
    - `stop_intents(stop_intent_id).state == 'ISSUED'`；
    - `boot_seq`、`scope_key`、`ticket_sha256` 与持久记录一致，且 `drain_ver == exec_meta.drain_ver`；
    - **严格** `now_us < expires_us`（与 04 的 `consumed_us < expires_us` 一致；等号及以后只能走 `EXPIRED`）；
    - 没有非终态意图或委托，也没有新的异常。

    **严禁**改用投递之后才生成的新资格。复核失败时，按原票据当前所处的情况分别处理：
    - **原票据就是当前的 `ISSUED`**（例如仍有非终态委托，或者刚好到期）：把这张原票据置为 `REJECTED`（到期则为 `EXPIRED`），回到 `RUNNING`，撤回 `SERVICE_ACCEPT_STOP`，告警 `STOP_REJECTED{reason}`，退回收敛流程。
    - **原票据已不是当前的 `ISSUED`**（已经 `REJECTED`/`EXPIRED`，或者 `drain_ver` 失配；期间可能已经重新签发了新票据）：**只拒绝这一次 STOP 事件**，告警 `STOP_REJECTED{STALE_TICKET}`。**不得**改动新签发的 `ISSUED`，也不得改动当前的 `l2_lifecycle_state` 或 `SERVICE_ACCEPT_STOP`；新票据要由 `qp down` 再次发出 STOP 来消费。

    全部通过后，在**同一事务**中置 `stop_intents.state=CONSUMED`（记录 `consumed_us`，满足 `consumed_us < expires_us`）和 `l2_lifecycle_state=STOPPING`。`STOPPING` 是关闭态，拒绝 `resume`、`approve`、过期请求、新目标和任何写管理操作。完成这一步之后，才报告 `SERVICE_STOP_PENDING`。所有连接和任务都关闭后、释放锁之前，最后一个事务写入 `clean_shutdown='1'`、`l2_lifecycle_state=STOPPED_CLEAN`。
  - **冷启动恢复转移表**（与 04 §6.3 的“冷启动恢复与未清洁退出默认关门”是同一份规则，01 §6.3 也引用本表）：L2 每次启动，在拿到锁之后、开放任何新单之前，读取上一次的 `exec_meta.(clean_shutdown, l2_lifecycle_state)` 和 `pauses(state=ACTIVE)`，然后在**一个事务**中按下表处理：

    | 上一次的情况 | 判定条件 | `pauses` | 旧 `boot_seq` 残留的 `ISSUED` | 恢复屏障与审计 | 写入的 `exec_meta` |
    |---|---|---|---|---|---|
    | 正常停机 | `l2_lifecycle_state=STOPPED_CLEAN` 且 `clean_shutdown='1'` | 保留全部既有 `ACTIVE` 暂停（`SHUTDOWN` 继续有效），不补记 | 置为 `EXPIRED`（正常情况下不应存在） | 按原有恢复规则（04）决定是否进入屏障 | 原子写入新 `boot_seq`、`drain_ver='0'`、`clean_shutdown='0'`、`l2_lifecycle_state=RUNNING` |
    | 停机途中中断 | `l2_lifecycle_state=STOPPING` 且 `clean_shutdown='0'` | 保留全部既有 `ACTIVE` 暂停（含 `EMERGENCY`）；若**缺少** `ACTIVE` 的全局 `SHUTDOWN` 暂停，就补记一条全局 `SHUTDOWN` 暂停 | 置为 `EXPIRED`；已经 `CONSUMED` 的保持不变 | **所有账户**进入 `MANUAL_HOLD` 恢复屏障，并写审计事务 | 同上 |
    | 其余所有组合（未清洁退出及一切异常组合） | 上面两行以外的全部组合，包括 `RUNNING`/`DRAINED` 且 `clean_shutdown != '1'`、`STOPPING` 且 `clean_shutdown='1'`、`STOPPED_CLEAN` 且 `clean_shutdown='0'` 等 | 保留全部既有 `ACTIVE` 暂停；若**缺少** `ACTIVE` 的全局 `EMERGENCY` 暂停，就补记一条全局 `EMERGENCY` 暂停（`reason=unclean_exit`），即使已有 `SHUTDOWN` 暂停也照样补记 | 置为 `EXPIRED` | **所有账户**进入 `MANUAL_HOLD` 恢复屏障，并写审计事务 | 同上 |

    L2 **无法依赖已失效的进程补写关机态**，所以非正常停机默认冷启动关门。任何 `ACTIVE` 暂停（含 `MANUAL`）都会让对应范围保持关门。`SHUTDOWN`/`EMERGENCY` 暂停在 `RECOVERING` 完成或 `qp up` 之后**都不会**被顺带解除，只能由 `admin` 按精确的 `(pause_id, pause_ver)` 执行 `resume`；解除 `SHUTDOWN` 暂停时，还要附上强停核验的 `admin_ops` 引用。
  - **系统关机**：`PRESHUTDOWN` 时先持久化 `kind=SHUTDOWN` 暂停，再尽力撤单。在超时预算内没有收敛，或者整机不可用，就告警并转独立柜台路径；下次启动按上面的冷启动规则处理。
- **`qp-admin/1` 线协议**：
  - **帧格式**：与 qp-link 相同，4 字节大端长度 + msgpack 信封 `{v:1, t, id?, ts_us, p}`，严格解码，单帧不超过 4 MiB。`schemas/qp_admin.schema.json` 与 `golden/admin/*` 纳入 G1 漂移检查（01 §5）。
  - **握手（双向认证）**：
    1. 客户端：`hello{client, endpoint_id, role_req, client_ver, client_nonce}`；
    2. 服务端由连接令牌确定 `principal`，核对 `endpoint_id` 就是本端点，取出本端点 `(principal, role_req)` 的校验密钥 `K`，回复 `challenge{nonce, l2_boot_id, server_instance_id, server_mac}`；
    3. 客户端先完成上文的服务端 OS 身份核对并校验 `server_mac`，然后回复 `auth{client_mac}`；
    4. 服务端回复 `welcome{role, limits}`。之后的每个请求都带 `req_seq` 与 `req_mac`。

    任一步失败都回复 `reject{code}` 并关闭连接。
  - **密钥派生规则**（全部为 HMAC-SHA256；`‖` 表示每个字段编码为“2 字节大端长度 + UTF-8 或原始字节”后拼接；`principal` 是规范化的 SID 字符串或 POSIX uid；`endpoint_id` 为 `exec/<group>` 或 `data/<group>`；qp-data 端点的 `l2_boot_id` 字段填 qp-data 自己的启动标识）：
    - `K = HMAC(token, "qp-admin/1|key" ‖ endpoint_id ‖ principal ‖ role)`；
    - `server_mac = HMAC(K, "qp-admin/1|srv" ‖ endpoint_id ‖ client_nonce ‖ nonce ‖ l2_boot_id ‖ server_instance_id ‖ principal ‖ role)`；
    - `client_mac = HMAC(K, "qp-admin/1|cli" ‖ endpoint_id ‖ nonce ‖ client_nonce ‖ l2_boot_id ‖ server_instance_id ‖ principal ‖ role)`；
    - `K_sess = HMAC(K, "qp-admin/1|sess" ‖ endpoint_id ‖ nonce ‖ client_nonce ‖ server_instance_id)`，只存在于双方进程的内存中，从不落盘，也不出现在任何帧里；
    - `req_mac` 见上文“句柄转交与连接绑定”；
    - 令牌为 32 字节随机数。`golden/admin/hmac_v1.json` 给出两个端点各自的完整黄金向量（输入、`K`、`server_mac`、`client_mac`、`K_sess`、一个 `req_mac`），以及**跨端点拒绝**的负例：用 `exec` 端点的令牌或 `K` 访问 `data` 端点，反之亦然，都必须失败。
  - **服务端保存的是本端点的 `K`，不是令牌**。`K` 对本协议而言是**等效凭据**，按 S3 同等级保护：
    - L2 **只**读取 `secret://qp/exec/admin_hmac_k`（按 `<principal>/<role>` 分条目），只有 `NT SERVICE\qp-l2-<group>` 能解密；
    - qp-data **只**读取它自己的 `secret://qp/data/admin_hmac_k`，只有 `NT SERVICE\qp-data-<group>` 能解密；
    - 由于派生时绑定了 `endpoint_id`，`K_data ≠ K_exec`。两端分别签发令牌、分别投放（01 §6.2），**不得**共享或复制。
    - **不得**用裸 `SHA-256(token)` 代替：那样服务端无法计算 HMAC 应答，协议也无法互操作。
  - **幂等与审计（联合唯一键语义，与 04 一致）**：每个写操作都带客户端生成的 `op_id`。L2 在产生效果的**同一事务**中写入 `admin_ops`，字段包括：`principal`、`role`、`action`、`scope_key`、`op_id`、`params_sha256`、证据摘要、`operator_claim`、结果。唯一键是 `(principal, role, action, scope_key, op_id)`。处理顺序是**先完成握手鉴权和 `req_mac` 校验，再查幂等**：
    - 联合键相同、`params_sha256` 也相同：返回原结果（原 ACK）。
    - 联合键相同、`params_sha256` 不同：返回 `E_CONFLICT`，且**不透露**原记录内容。
    - 联合键不同（例如另一个主体、角色、动作或范围使用了同一个 `op_id` 字符串）：视为**独立的新操作**，正常执行，**绝不**命中或返回别人的原 ACK。所以跨身份重放拿不到任何东西。
    - `operator_claim` 是 Web 声明的终端用户，**只用于审计**，不参与授权。
  - **Schema 版本**：`admin_ops`、`pauses`、`stop_intents` 和 `exec_meta` 的停机标记，从 M1 第一个支持写操作的 Schema（`PRAGMA user_version = 1`）起**强制存在**；M2 通过唯一一次迁移升到 `user_version = 2`，加入 `admin_requests`。L2 遇到版本不符的库就拒绝启动（B5）。
  - **订阅推送**：`watch_events` 采用 LO 合并语义：每个主题只保留最新版本，并带版本号。每个连接的发送队列有上限，慢消费者直接断开，客户端重连后先拉一次完整快照。**绝不反压 Actor**，也不阻塞 P0/P1 撤单。
  - **限流**：按角色限制连接数和请求速率；写操作在 L2 内串行处理。
  - **M2 可选的 Web 专用管道**：可以为 qp-web 单独建一个管理管道或 socket，配独立 DACL，只接受 `viewer`/`operator`。这样即使 qp-web 被攻破，也触达不到 admin 端点。
- **qp-web 的红线**（01 §6.4）：
  - 不连接 Gateway 北向，不持有任何 S1 凭据、S3-admin、S3-freeze，不代理 L0 `qmt-gateway-web`；
  - 不直接读取 L2 的 SQLite/WAL 或游标文件；
  - 不托管 L3，也不控制 OS 服务（对 SCM 服务对象没有任何控制权，01 §6.3）。
- 跨机的监控和管理属于 M3，届时单独设计：mTLS（证书承载角色上限，取代 OS 身份核对）+ 本节的挑战派生规则。M1/M2 的管理端点只在本机提供。

**冻结的粒度与生命周期**：
- `{account_id}` 冻结等价于开启一个账户级屏障，该账户的所有新单都被拒。
- `{account_id, symbol}` 冻结只拒绝该账户在该标的上的新单（包括减仓新单）。
- 发单前复核（§7.5）同时检查账户级屏障和该笔委托所在标的的冻结。
- 两种冻结都持久化，L2 重启后仍然有效。只有 S3-admin 可以解冻，而且必须附带证据（见下文第 3 条）。
- 冻结**不是**流式屏障，没有 `next_seq`，不依赖任何流坐标，所以在任何时刻都能提交（04 中对应的列为空）。

**可见性限制**：Gateway 中，外部/手工委托存放在独立的外部委托表里；未关联的外部成交**不会**作为普通 `trade` 事件推送；北向 `query_trades` 也只返回已关联的成交。即使使用 `observe_all`，monitor 也**无法**实时看到手工挂单，只能事后从持仓或资金差额中发现；它更不能代为撤单。

**外部差额与冻结的联动**（M1 必须实现）：
1. qp-monitor 用 `MonitorEventPort.account_view` 和 `LedgerReadPort.book_ledger` 做比对，或者 L2 自己检测，发现以下任一情况：
   - 外部差额：`Σ 子账本 + UNALLOCATED ≠ 券商实际`；
   - 疑似强平：没有本身份的委托，却出现持仓或负债变化；
   - 可卖量被侵占：以柜台口径为准。`available_qty` 已经扣除了柜台冻结（包括本身份已报的卖单），所以只能拿它与“本身份**尚未**被柜台冻结的卖出需求”比较——即处于 `PREPARED`/`DISPATCHING`/`UNKNOWN`、柜台还没有体现的那部分卖量。已报卖单和预占不得重复计入。
   - 无法解释的负债变化。
2. monitor 调用 `ExecControlPort.freeze`。L2 的 AccountActor 在**同一事务**中关闭对应范围的交易门，并持久化原因和证据，然后才返回 `FreezeAck`。冻结会关闭新单门：禁止一切新单（包括减仓新单），P3 算法改价撤单也随之阻塞（它要求新单门 OPEN）。对本身份已知委托的撤单不受冻结本身影响，仍按 §6.3 的独立撤单栅栏执行：P0/P1 走 C1，只需已认证会话；P2 走 C2，在会话 LIVE 且账户就绪度仍为 `READY` 时照常放行；对已由 BROKER 实证为终态的订单，C3 只读查回仍可执行。
3. **解冻只能由运维**（S3-admin）执行：账户级冻结用 `qp admin barrier close --barrier-id <barrier_id> --evidence <file>`，标的级冻结用 `qp admin unfreeze --barrier-id <barrier_id> --evidence <file>`（§6.6）。前提是：先在**可信的柜台视图**（券商终端或对账单）上逐项核实委托、成交、持仓、负债，登记 UNALLOCATED 和期初基线，然后通过 L2 的对账屏障（§6.3 的人工关闭规则）。monitor **只能关门，不能开门**。
4. `qpx` 不能撤外部委托；外部委托由运维在券商侧处理。

### 6.7 MarketDataSource（数据采集，只由 qp-data 使用；可有多个数据源）

**两种角色，严格区分**：

| 角色 | 提供的内容 | 谁可以担任 | 消费者 |
|---|---|---|---|
| **SIGNAL：行情信号源** | 历史 K 线、实时/高频行情（Quote、Bar）、复权因子 | 交易网关侧（`qmt_qpd`）或外部行情源（如 `tickflow`） | L3 策略的信号计算；qp-data 的 bar 聚合与历史库 |
| **REFERENCE：交易参考源** | 交易参考事实：涨跌停、`tick_e4`、申报单位、停牌、T+0 标志、交易日历；以及下单前定价/风控使用的参考报价 | **只能是**该账户所属券商的交易网关侧。M1 中即 `qmt_qpd`；以后接入非 QMT 券商时，由对应券商侧提供（`reference_source[broker_id]`） | L2（Router、定价、预占、护栏）；策略只读，作为参考 |

外部行情源**永远只担任 SIGNAL**：它不能担任 REFERENCE，也不能在交易参考源中断时替补参考事实。交易参考源中断时，相关标的的目标进入 `blocked = {REF_UNAVAILABLE}`/`{QUOTE_STALE}`，不会改用外部数据。

**可信来源由配置绑定，不由适配器自报**：`reference_source` 在 L2 配置中按 `broker_id`（必要时细到账户）绑定。`qp_cli` 组装时只接受该券商适配器包提供的实现（QMT 账户只接受 `qp_broker_qmt` 提供的 `qmt_qpd`）。`DataCaps.roles` 只是能力声明，不能据此把一个数据源升级为 REFERENCE；任何非白名单的数据源声称自己具有 REFERENCE 角色，启动即失败。

**`qmt_qpd` 的参考事实映射**：Gateway 的 `NbInstrumentDetail` 只提供 `price_tick_e4`、`up_limit_e4`、`down_limit_e4`、`suspended`、`instrument_class` 等字段，而且这些字段**都可能缺失**；它**没有** T+0 标志，也没有申报单位。因此 `InstrumentMeta` 按字段区分来源：

| 字段 | 来源 | 缺失或不合法时 |
|---|---|---|
| `tick_e4` | `price_tick_e4` | `REF_UNAVAILABLE` 阻塞（**不**回退到按品种推断的默认 tick） |
| `up_limit_e4` / `down_limit_e4` | Gateway 同名字段，并按 §3.4 检查是否有效 | 缺失或无效都按 `REF_UNAVAILABLE` 阻塞。M1 不提供“无价格笼子”的例外；新股等例外品种在 M2 通过经柜台验证的白名单开启 |
| `suspended` | Gateway 同名字段 | `REF_UNAVAILABLE` 阻塞 |
| `lot` / `min_qty` / 卖出零股规则 | `qp_contracts.rules` 按代码前缀判断品种（与 Gateway §6.5 一致），规则版本记为 `rule_ver` | 无法分类就按 `REF_UNAVAILABLE` 阻塞 |
| `t0` | 配置中经柜台验证的 T+0 品种清单（例如可转债、指定 ETF），默认 T+1 | 不在清单中一律按 T+1 处理 |
| 交易日历 | `get_trading_dates` | 拿不到当日日历就不开放交易 |

**参考报价缓存**：`qmt_qpd` 的 `snapshot` 读取 Gateway 的 `get_snapshot(fallback=False)`。外层每个条目都有 `{q?, age_ms?, stale}`，映射规则如下：
- `Quote.stale = 外层 stale or q.stale`；
- `Quote.age_ms` 取外层的 `age_ms`；
- 保留原始的 `exch_ts_ms` 和 `recv_us`；
- 参考缓存每刷新一次，或参考源重连一次，`ref_gen` 就加一。

条目没有 `q` 时，该标的没有参考报价。L2 不仅在切片定价时检查参考报价的新鲜度（不超过 `max_quote_age_ms`），在写入 `DISPATCHING` 之前还要**再检查一次**（§7.5）：如果排队期间参考源已经断流，或者 `ref_gen` 已被重置，就不能沿用旧价。

```python
class DataCaps(Struct):
    source_id: SourceId
    roles: frozenset[Literal["SIGNAL", "REFERENCE"]]     # 外部源只能是 {"SIGNAL"}
    datasets: frozenset[str]                             # 例如 {"quotes.l1", "bars.1m", "bars.1d", "ticks", "factors"}
    periods: frozenset[str]
    max_symbols_per_call: int; tick_max_days: int | None
    realtime: bool; download: bool                       # download：是否支持批量下载（QMT 为 M2 的 download_history）
    split_quotes: bool = False                           # qmt_qpd 是否启用 Gateway 的 split 行情通道（M2）
    heavy_gate: bool                                     # 是否占用 qmt-gateway 的 heavy gate（qmt_qpd 为 True，外部源为 False）

class MarketDataSource(Protocol):
    def caps(self) -> DataCaps: ...
    # —— SIGNAL 角色 ——
    async def history(self, req: HistoryRequest) -> list[BarBatch] | list[TickBatch]: ...   # period="tick" 时返回 TickBatch；适配器按周期和响应字节预算切块（qmt_qpd：每批 ≤ 50 个标的，tick 单次 ≤ 1 天）
    def subscribe_quotes(self, symbols: Sequence[Symbol], on_quote: Callable[[Quote], None]) -> Subscription: ...
    async def dividend_factors(self, symbol: Symbol, start: str, end: str) -> list[DividendFactor]: ...
    async def download_history(self, req: DownloadRequest) -> DownloadJob: ...   # M2；qmt_qpd 需要 allow_download，占用 heavy gate
    async def download_status(self, job_id: str) -> DownloadJob: ...            # M2
    # —— REFERENCE 角色（caps.roles 不含 REFERENCE 时，调用即报错）——
    async def calendar(self, market: str, start: TradingDay, end: TradingDay) -> list[TradingDay]: ...
    async def instrument(self, symbol: Symbol) -> InstrumentMeta: ...
    async def snapshot(self, symbols: Sequence[Symbol]) -> list[Quote]: ...     # qmt_qpd：只读 Gateway LVC（fallback=False），不占 southbound gate
```

**qp-data 的分流原则**（由 `qp_data.service` 中的 SourceRouter 按数据集执行；配置见 05）：
- **卸载 QMT heavy gate**：历史 K 线、tick 和高频/大标的池行情，**优先走外部 SIGNAL 源**；`qmt_qpd` 作为后备，或用于外部源不覆盖的数据集。
- **交易参考事实**：交易日历、合约信息（涨跌停、`tick_e4`、停牌、T+0），以及 L2 定价/风控使用的参考报价，**固定取自 REFERENCE 源**，不参与分流。
- **复权**：历史库只保存不复权的原始价格和复权因子。每个数据集只有一个指定的因子来源；该来源被记录下来，复权由 qp-data 统一计算。

**切换与缺口**：
- M1 中每个数据集静态绑定一个数据源，不自动切换。数据源故障时，发出 `STALE`，并对断流区间发出 `GAP`。运维手动切换时，**同时**发出 `SOURCE_CHANGED` 和覆盖切换间隙的 `GAP`（从旧源最后一条有效数据，到新源第一条有效数据）。M2 自动切换沿用完全相同的事件组合。
- **源代际**：每次（重新）订阅或切换数据源，`src_gen` 加一。在同一个 `(source, src_gen, symbol)` 内，`src_seq` 单调递增。消费方据此检测丢失和迟到：`src_seq` 跳号就标记 `GAP`；`src_gen` 比当前旧的数据（迟到的数据）直接丢弃。新 `src_gen` 的第一条数据就是重新同步的边界，必须带 `source_changed`（切换时）或重新建立累计量基线（重连时）。
- **检测范围的边界**：
  - **`qmt_qpd` 的报价**：SDK 在回调之前按标的只保留最新值，中间的报价会被合并掉（`sdk/client.py:1109–1118,1496–1507`）。所以 `src_seq` 是适配器在回调之后才编号的，它只能发现 qp-data 内部和 IPC 链路上的丢失，**无法**证明上游（Gateway 或 QMT）没有丢帧。这类报价只当作“最新值快照”使用：不能拿相邻两条做逐笔推断。由它们聚合出的 bar 标为 `derivation = AGGREGATED`，是否完整只按时间连续性和 `STALE`/`GAP` 事件来判断。
  - **带上游序号的外部源**：如果数据源自己提供逐条序号，适配器把它原样映射为 `src_seq`。这时用 `(src_gen, src_seq)` 可以检测**上游**丢帧。没有上游序号的外部源与 `qmt_qpd` 同样对待：`src_seq` 由本地编号，**只能**检测下行链路上的丢帧。05 必须按数据源分别实现这两种规则，不能统一采用本地编号。
  - **回调 `Bar` 不带 `src_seq`**：bar 的缺口按交易日历检查同一 `src_gen` 内 `bar_start_us` 是否连续，再结合 `GAP` 事件来判断；新的 `src_gen` 就是重新同步的边界。
- **一个 bar 窗口只能来自一个数据源**：如果窗口中途发生切换，这个窗口就按旧源截断，并标为 `complete = False`；下一个窗口再由新源产生。一个 bar 绝不混合两个来源的数据。
- M2 引入按优先级的自动切换，同样必须发出 `SOURCE_CHANGED` 和 `GAP` 标记。
- 任何情况下都**禁止把不同来源的数据无标记地拼接在一起**（§6.8）。

### 6.8 DataFeed、Quote、Bar、DataStatusEvent 与 Clock

```python
class Quote(Struct):
    symbol: Symbol; exch_ts_ms: int; recv_us: int
    last_e4: int | None = None
    bid_px_e4: list[int]; bid_vol: list[int]; ask_px_e4: list[int]; ask_vol: list[int]
    volume: int | None = None; amount_e4: int | None = None     # 当日累计值
    stale: bool
    source: SourceId                       # 这条报价来自哪个数据源
    src_gen: int; src_seq: int             # 源代际与代际内序号，用于检测丢失与迟到（§6.7）
    source_changed: bool = False           # 这是该标的在数据源切换后的第一条报价（不能与切换前的报价做差分）
    age_ms: int | None = None              # 只用于参考报价：Gateway get_snapshot 外层的 age_ms
    ref_gen: int | None = None             # 只用于参考报价：参考缓存代际（刷新或重连时加一）

class Bar(Struct):
    symbol: Symbol; period: str; bar_start_us: int; bar_end_us: int
    open_e4: int; high_e4: int; low_e4: int; close_e4: int; volume: int; amount_e4: int
    final: bool                            # 时间窗是否已闭合
    complete: bool                         # False = 窗口内有断流或缺口，不得当作完整 bar 使用
    source: SourceId                       # 原始数据来自哪个数据源（例如 tickflow、qmt_qpd）
    derivation: Literal["NATIVE", "AGGREGATED", "STORE"]   # 数据源原生 / 由 qp-data 用报价聚合 / 来自历史库
    src_gen: int                           # 产出这根 bar 的源代际；一个窗口只来自一个 (source, src_gen)。Bar 不带 src_seq，缺口检测见 §6.7
    source_changed: bool = False           # 与前一根 bar 的 source 不同（切换边界）

class SourceSegment(Struct):
    source: SourceId; start_us: int; end_us: int

class BarBatch(Struct):                    # 列式批量数据（契约内不出现 pandas）
    symbol: Symbol; period: str
    columns: dict[str, list[int]]          # bar_start_us, open_e4, ..., amount_e4，以及 final/complete/source_changed 的 0/1 列
    sources: list[SourceId]                # 与行一一对应
    derivations: list[Literal["NATIVE", "AGGREGATED", "STORE"]]   # 与行一一对应（05 的批量归档需要）
    segments: list[SourceSegment]          # 按数据源划分的连续区段；只有一段时 = 单一来源
    gaps: list[tuple[int, int]]            # 已知的缺口区间 [start_us, end_us)

class TickBatch(Struct):                   # period == "tick" 时 history() 返回这个结构；字段布局与 BarBatch 对齐
    symbol: Symbol
    columns: dict[str, list[int]]          # exch_ts_ms, last_e4, volume, amount_e4（当日累计）, bid1_px_e4, bid1_vol, ask1_px_e4, ask1_vol …
    sources: list[SourceId]                # 与行一一对应
    derivations: list[Literal["NATIVE", "STORE"]]   # 与行一一对应（tick 不存在 AGGREGATED）
    segments: list[SourceSegment]; gaps: list[tuple[int, int]]

class InstrumentMeta(Struct):              # 只来自交易参考源；字段的来源与缺失处理见 §6.7
    symbol: Symbol; instrument_class: str | None
    tick_e4: int | None; up_limit_e4: int | None; down_limit_e4: int | None; suspended: bool | None
    lot: int | None; min_qty: int | None; rule_ver: str     # 来自 qp_contracts.rules
    t0: bool                                                # 来自经柜台验证的 T+0 清单，默认 False
    source: SourceId; obs_us: int
    # 只要 tick_e4 / up_limit_e4 / down_limit_e4 / suspended / lot 中有一个是 None（或无效），该标的就是 REF_UNAVAILABLE

class DataStatusEvent(Struct):
    kind: Literal["SOURCE_CHANGED", "GAP", "STALE", "RECOVERED"]
    dataset: str                           # 例如 "quotes.l1"、"bars.1m"、"reference"
    symbols: list[Symbol] | None           # None = 整个数据集
    source: SourceId                       # 事件发生后正在使用的数据源
    prev_source: SourceId | None = None    # SOURCE_CHANGED 时为切换前的数据源
    gap_start_us: int | None = None; gap_end_us: int | None = None
    reason: str
    ts_us: int

class DataFeed(Protocol):            # 实盘：qp_data.client；回测：qp_data 的历史回放实现（05）
    # —— 交易参考部分（只来自 REFERENCE 源；L2 的定价、预占、护栏、权重换算只能使用这一部分）——
    def calendar(self) -> TradingCalendar: ...
    def instrument(self, symbol: Symbol) -> InstrumentMeta: ...      # tick_e4、lot、min_qty、涨跌停、t0、停牌
    def ref_quote(self, symbol: Symbol) -> Quote | None: ...         # 参考报价（M1 为 Gateway LVC）；由调用方按 max_quote_age_ms 判断新鲜度
    # —— 行情信号部分（来源可能是外部 SIGNAL 源）——
    def latest(self, symbol: Symbol) -> Quote | None: ...            # 信号用的最新报价；检查 source/stale/source_changed
    async def bars(self, symbols: Sequence[Symbol], period: str, start_us: int, end_us: int,
                   adjust: Literal["none", "front", "back"] = "none",
                   require_single_source: bool = False) -> list[BarBatch]: ...
    def on_bar(self, symbols: Sequence[Symbol], period: str,
               handler: Callable[[Bar], Awaitable[None] | None]) -> Subscription: ...
    def on_status(self, handler: Callable[[DataStatusEvent], Awaitable[None] | None]) -> Subscription: ...

class Clock(Protocol):
    def now_us(self) -> int: ...      # 实盘为墙钟（要求 NTP）；回测为虚拟时间
    def mono_ns(self) -> int: ...
    def trading_day(self) -> TradingDay: ...   # 按交易参考源的交易日历计算
    async def sleep_until(self, t_us: int) -> None: ...
```

**禁止无标记混拼**：
- 一个序列里出现不同 `source` 的数据时，切换边界上的第一条数据必须带 `source_changed = True`，`BarBatch.segments` 必须列出每一段的来源，同时必须发出 `DataStatusEvent{SOURCE_CHANGED}`。
- 断流期间的 bar 必须标为 `complete = False`，缺口区间写入 `BarBatch.gaps`，并发出 `GAP` 事件。
- 用累计量做差分（成交量、成交额）时，**不得跨越 `source_changed` 边界**，必须在边界处重新建立基线。
- 调用方传入 `require_single_source=True` 时，只要请求区间跨越了数据源，就直接返回错误，不做拼接。

**与现有契约的关系**：
- **ExecProfile**：`max_quote_age_ms` 和价格锚点都只针对 `ref_quote()`（§4.2）。外部源的 `GAP`/`STALE` 只影响策略信号，**不会**阻塞 L2 执行。交易参考源中断时，相关腿进入 `QUOTE_STALE`/`REF_UNAVAILABLE` 阻塞状态。
- **账户交易门与 MonitorEventPort**：数据状态事件**不会**触发 `ExecControlPort.freeze`，也不会关闭账户交易门——冻结的原因只来自账本与券商事实（§6.6）。qp-monitor 通过 `DataFeed.on_status` 订阅数据健康状况，只用于告警。
- **策略**：`Strategy.on_data_status` 回调（§6.9）把数据状态事件交给策略，由策略自己决定是否暂停信号或提交新的 FULL 目标。

### 6.9 策略 API（`qp_contracts.strategy_api`）

```python
class StrategyContext(Protocol):
    strategy_id: StrategyId; book: BookId; generation: Generation
    clock: Clock; data: DataFeed; rng: Rng; log: Logger; files: ReadOnlyFiles
    params: Mapping[str, Any]                       # 与 params_hash 绑定，不可修改
    state: BoundedKV                                # 宿主持久化的小型键值状态（大小有上限）
    def book_view(self) -> BookView | None: ...     # L2 推送的最新视图（有版本号）
    def next_target_id(self) -> TargetId: ...       # 从 welcome.last_target_id 开始继续递增
    async def submit(self, target: StrategyTarget) -> TargetAck: ...

class Strategy(Protocol):
    async def on_start(self, ctx: StrategyContext) -> None: ...      # 必须提交 FULL 目标（或明确不持仓）
    async def on_bar(self, ctx: StrategyContext, bar: Bar) -> None: ...         # 可选
    async def on_schedule(self, ctx: StrategyContext, slot: str) -> None: ...   # 可选，如 "14:50:00"
    async def on_book(self, ctx: StrategyContext, view: BookView) -> None: ...  # 可选
    async def on_data_status(self, ctx: StrategyContext, ev: DataStatusEvent) -> None: ...  # 可选：数据源切换、缺口、过期、恢复（§6.8）
    async def on_stop(self, ctx: StrategyContext) -> None: ...
```

## 7. L3↔L2 线协议 qp-link/1

### 7.1 分层

- **控制面（qp-link/1）**：目标、确认、状态、心跳。使用有序、带长度前缀的字节流；实现位于 `qp_contracts.link`（sans-IO 状态机 + 仅依赖 stdlib 的 asyncio 适配器）。回测使用同一个状态机，只把传输换成内存回环。
- **数据面**：由 `DataFeed` 承担。M1 走本机 IPC，M2 改为 ZMQ PUB，详见 05。数据面消息原样携带 `source`/`src_gen`/`source_changed` 字段和 `DataStatusEvent`（§6.8），但不承载任何控制语义。
  - **Windows（M1 首期）**：数据面与控制面使用相同的建管方式，即 §7.2 的 `npipe`（Win32 `CreateNamedPipeW` + SID DACL + PID/SID 核对）；备选为 `tcp-token`。策略进程运行在无网络能力的 AppContainer 中，命名管道是它唯一的 IPC 通路。
  - **POSIX（跨平台兼容）**：策略进程运行在独立的网络命名空间里（Linux `PrivateNetwork=yes`），连不到宿主机的回环地址，因此数据面**只能**使用文件路径形式的 UNIX socket：M1 用 `unix:///run/qp/<execution_group>/data.sock`，M2 的 ZMQ 用 `ipc:///run/qp/<execution_group>/data-pub.sock`。**不得**使用 `tcp://127.0.0.1`，也不得使用抽象命名空间 socket（后者按网络命名空间隔离）。

### 7.2 M1 传输与身份（本机）

M1 首期运行平台为 **Windows**（00 §5.1，01 §1.3），`npipe` 是 qp-link/1 的首选主传输。POSIX 的 `fd`/`unix` 作为跨平台兼容保留，语义完全相同。

| 模式 | 平台 | 建立方式 | 身份 | 适用 |
|---|---|---|---|---|
| **`npipe`：一次性命名管道（Windows 默认，M1 首期）** | Windows | **建管**：按 qmt-gateway `transport/npipe_win.py` 的底层做法，用 `CreateNamedPipeW` 创建 `\\.\pipe\qp-<execution_group>-<strategy>-<nonce>`，设置 `FILE_FLAG_OVERLAPPED`（重叠 I/O，自己用 IOCP 接入事件循环）、`FILE_FLAG_FIRST_PIPE_INSTANCE`、`nMaxInstances = 1`、`PIPE_REJECT_REMOTE_CLIENTS`。安全描述符由 SDDL 生成：DACL 只含 L2 的服务 SID（`NT SERVICE\qp-l2-<group>`）和该策略的 AppContainer SID（或策略服务账户 SID），并带允许低完整性级别访问的强制标签，因为 AppContainer 运行在低完整性级别。客户端（AppContainer）只授予 `FILE_READ_DATA \| FILE_WRITE_DATA \| FILE_READ_ATTRIBUTES \| READ_CONTROL \| SYNCHRONIZE`，不含 `FILE_CREATE_PIPE_INSTANCE`（§6.6）。<br>**派生**：L2 用 `CreateProcess` + `STARTUPINFOEX` 在**创建时原子加入** Job，即通过 `PROC_THREAD_ATTRIBUTE_JOB_LIST` 指定该策略的 Job，或采用其他能证明整个窗口内都成立的等效方案；同一次调用中用 `PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES` 指定 AppContainer，用 `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` 限定继承句柄。约束：Job 句柄不可继承；Job 不设 `JOB_OBJECT_LIMIT_BREAKAWAY_OK`/`SILENT_BREAKAWAY_OK`；创建或入 Job 任一步失败，进程**绝不运行**。不再使用“先 `CREATE_SUSPENDED` 创建、再 `AssignProcessToJobObject`、最后恢复”的做法，因为 L2 若在创建与入 Job 之间崩溃，挂起的子进程不属于任何 Job，`KILL_ON_JOB_CLOSE` 回收不到它。目标 Windows 版本不支持原子入 Job 时，不得派生 L3，该环境只能只读运行或离线仿真。管道名经命令行参数告知子进程。子进程映像**必须是 PSF 签名的基础 `python.exe -I -S` + bootstrap**（`site.addsitedir` 指向 venv），**不得**使用 venv 的 `Scripts\python.exe`：它是 `venvlauncher` 重定向器，会再派生一个孙进程，导致下面的 PID 核对失效（01 §6.3）。<br>**核对**：连接建立后，L2 用 `GetNamedPipeClientProcessId` 核对对端就是刚启动的子进程的 PID。L2 一直持有子进程句柄，不存在 PID 复用窗口。<br>**不使用**：asyncio 的 `start_serving_pipe`，因为它使用默认 ACL，还会预先创建多个实例；`os.pipe()`，因为它的句柄不支持重叠 I/O | 启动时绑定身份（nonce + SID DACL + 单实例 + PID 核对），无秘钥 | Windows 上的 L2 托管策略（M1 标准形态） |
| `tcp-token`：回环 TCP + 一次性令牌（Windows 备选，**只**用于 qp-link 和 DataFeed，管理端点不可用） | Windows | L2 监听 `tcp://127.0.0.1:<随机端口>`。启动子进程时，把一次性令牌通过子进程的**标准输入**传入，子进程读完即关闭标准输入（不经环境变量，也不经命令行）；子进程连接后首帧出示令牌，L2 校验通过后立即作废令牌，并核对对端 PID。AppContainer 默认禁止回环连接，所以这种模式只适用于“低权限本地账户”的替代隔离 | 一次性令牌 + PID 核对 | 无法使用命名管道的环境 |
| **`fd`：socketpair（POSIX 默认，跨平台兼容）** | **仅 POSIX** | L2 用 `subprocess.Popen(pass_fds=…)` 启动 `qp strat host <strategy>`，把 socketpair 的一端交给子进程。若启用按策略 UID + `PrivateNetwork=yes`，经极小特权派生器 `qp-spawn` 派生（01 §6.3） | 启动时登记 `(strategy_id, book, generation, code_ver, params_hash)`；连接本身就是凭据，**不需要任何秘钥**，也没有监听端口 | POSIX 上的 L2 托管策略 |
| `unix`：UDS + peer credentials | 仅 POSIX | 策略由外部（如 systemd）启动，连接 `unix:///run/qp/<execution_group>/link.sock` | 用 `SO_PEERCRED` 取得 uid，按配置的 `uid → strategy_id` 映射认定身份；每个策略一个 UID | 需要单独管理策略生命周期时 |

- M1 **不叠加** HMAC。
- **L3 只能由 L2 托管**（`npipe`/`fd` 模式）：派生、回收、重启和代次切换都由 L2 执行（§7.5、§7.6）。OS 监督器（Windows 原生 SCM，不使用第三方服务包装器）和 Web 都不得直接启停 `qp strat host`；运维经管理端点请求（§6.6，01 §6.3）。在 Windows 上，L2 本身是会话 0 中以虚拟服务账户 `NT SERVICE\qp-l2-<group>` 运行的 SCM 服务，由它派生 AppContainer 中的 L3；家庭版实机验证见 01 §5 G4。
- `npipe`/`fd` 模式下，L2 重启会让子进程收到 EOF 并退出。在 Windows 上，L2 退出时 Job 句柄关闭，`KILL_ON_JOB_CLOSE` 会直接回收策略进程。L2 完成恢复后重新启动它们，策略用 FULL 目标重建状态（§7.6）。
- **Windows 策略隔离（M1 标准基线）**：
  - 首选 **Job Object + 无网络能力的 AppContainer**：Job Object 开启 `KILL_ON_JOB_CLOSE`，并限制进程数和内存，L3 在创建时原子加入 Job；AppContainer 不授予任何网络能力。这样不需要为每个策略开设本地用户口令。
  - **会话 0 → AppContainer 的业务管道连通性**必须在目标版本实测（01 §5 G4）。低完整性标签和 SID DACL 本身不足以保证跨容器可连。实测不通过时，该环境只能只读运行或离线仿真，**绝不**开放 AppContainer 回环豁免作为替代。
  - 也可以选用“每个策略一个低权限本地账户 + 防火墙出站阻断”。
  - 验收口径见 01 §6.3：策略进程无法建立网络连接、无法打开管理端点、读不到其他秘钥。
- **POSIX 隔离（跨平台兼容）**：按策略 UID + `PrivateNetwork=yes` + `NoNewPrivileges=yes`。持有 S1-exec 的 L2 不得常驻特权，派生走 `qp-spawn`（01 §6.3）。

帧格式：4 字节大端长度 + msgpack 信封 `{v: 1, t, id?, ts_us, p}`；单帧不超过 4 MiB；严格解码（见文首）。

### 7.3 M1 握手

```text
L3 → L2  hello   {strategy_id, book, instance_id, generation, code_ver, params_hash, codecs:["msgpack"], host_ver}
L2 → L3  welcome {session_id, conn_gen, active_generation, book:{book, last_target_id, book_ver},
                  hb_interval_ms, hb_timeout_ms, limits:{max_legs, max_targets_per_min, max_frame_bytes},
                  l2_state: RECOVERING | READY | PAUSED}
       | reject  {code}，随后关闭连接
```

L2 的校验内容：`hello` 必须与启动登记（fd/pipe 模式）或 uid 映射（unix 模式）一致；`(generation, code_ver, params_hash)` 必须已经登记，且 `generation == active_generation`；该策略此时没有其他 LIVE 会话（租约）。

**`conn_gen` 的定义**：`conn_gen = "<l2_boot_id>:<n>"`。`l2_boot_id` 是每次 L2 进程启动时随机生成的 128 位值；`n` 是该策略在本次进程生命周期内已受理的会话计数。要区分两种存在形式：
- **内存租约**：当前租约持有者的 `conn_gen` 只保存在 L2 进程内存中，**没有**独立的会话表。L2 一重启，所有旧的 `conn_gen` 自动失效。
- **审计快照**：意图创建时把当时的 `conn_gen` 写入意图记录（04 中 `outbound_orders.conn_gen` 列），只用于审计和发单前比对。**任何时候都不能**用持久化的快照证明某个租约仍然有效。

发单前复核（§7.5）比较的是“内存中当前租约的 `conn_gen`”与“意图上记录的快照”，因此旧连接留下的工作永远无法通过。

### 7.4 M1 消息

| 方向 | `t` | 级别 | 内容与语义 |
|---|---|---|---|
| L3→L2 | `target` | 请求 | `StrategyTarget`（§4），M1 只接受 FULL |
| L3→L2 | `withdraw` | 请求 | `{book, reason}`：当前目标转为 `WITHDRAWN`，停止新单，撤销该 book 的在途子单 |
| L3→L2 | `hb` | — | `{state: WARMING\|READY\|DEGRADED, loop_lag_ms, data_lag_ms}` |
| L2→L3 | `target_ack` | **HI** | `{target_id, status: ACCEPTED\|REJECTED, code?, payload_sha256, abs_deadline_us, book_ver}`；重复提交时返回的就是这条原始 ACK |
| L2→L3 | `target_status` | LO（按 target_id 合并，只保留最新） | `{target_id, state, state_ver, blocked[], legs:[{symbol, desired, held, in_flight}]}`；03 中所说的 `exec_progress` 就是这条消息 |
| L2→L3 | `book_view` | LO（按 book 合并，只保留最新） | `{book_ver, per_account:[{account_id, positions, open_orders, reserved}], totals}` |
| L2→L3 | `hb` | — | `{server_us, l2_state, active_generation}` |
| L2→L3 | `control` | **HI** | `{op: pause\|resume\|terminate, reason}` |
| 双向 | `bye` | — | `{code, reason}`，会话的最后一帧 |

M1 **不做回报重放，并且禁用 `link_outbox`**：不建表、不写入、不重放。HI 帧如果因为背压无法入队，就关闭会话；LO 帧只保留最新值。重连后的状态全部来自 `welcome` + 最新的 `book_view`。审计依靠目标记录、意图和账本（04）。权威数据永远是 L2 的账本，不是 L3 的本地记忆。

### 7.5 M1 代次与租约

- 每个策略任一时刻**至多一个 LIVE 会话**。`npipe`/`fd` 模式下由 L2 保证：先结束旧子进程，再启动新的。unix 模式下，旧会话仍然存活时，新连接收到 `E_LEASE_HELD`（M1 不支持“替换”）。
- **切换代次**的流程如下（M1 不提供 SHADOW）：
  1. `qp strat deploy <id> --wheel <sha256> --params <file>`：登记 `(code_ver, params_hash)`，分配 `G+1`，状态为 REGISTERED。
  2. `qp strat switch <id> --gen G+1`：Actor 先比较预期版本 `(expected_boot_seq, expected_active_generation, expected_book_ver)`，任一不符就返回 `E_CONFLICT`，不改变任何状态（§6.6）；通过后结束旧会话（`control{terminate}`）→ 旧代次的非终态目标全部转为 `ABORTED{FENCED}` → 停止该策略的新单 → 撤销它的全部挂单。
  3. 等待这些挂单都进入终态，迟到成交全部记账。这一步有超时上限；超时未收敛就保持 `SWITCHING` 并告警，**不得**强行激活新代次。
  4. 在同一个事务中持久化 `active_generation = G+1`。
  5. 启动新实例；新实例在 `on_start` 中提交 FULL 目标。
- 收到 `generation ≠ active_generation` 的目标，返回 `E_FENCED`。但 §4.3 第 2 步的查重**优先于**这条规则：完整键（含 generation）已有记录时，载荷相同就返回原 ACK（原 ACK 本身可能就是 `E_FENCED`），载荷不同就返回 `E_CONFLICT`（不落库，不推进计数）。新代激活后，`last_target_id` 与 `welcome.last_target_id` 都为 0（§4.4）。
- **发单前原子复核**：意图从 `PREPARED` 转为 `DISPATCHING` 时，必须在**写入 `DISPATCHING` 的同一事务**中逐项复核以下条件，任一不满足，意图就转为 `ABORTED_BEFORE_SEND` 并释放预占：
  1. 策略会话门：该策略的租约持有者仍是意图创建时记录的那个 `conn_gen`；
  2. `generation == active_generation`；
  3. 意图所属目标仍是该 `(strategy, book)` 的当前活动目标，且状态为 `WORKING`；
  4. `now ≤ abs_deadline_us`；
  5. 没有命中任何暂停或冻结：全局、策略、book、**账户级**暂停（包括 Actor 的账户门，以及已知的 Gateway 账户/全局暂停——收到 `E_RISK_PAUSED` 时置位，由运维确认后解除）、账户级和标的级冻结、`FEE_OVERFLOW`（A 档）的账户新开仓冻结、B 档的 book 新开仓暂停；
  6. `BrokerPort.current_session()` 不为 None，与即将使用的 `SessionToken` 相同，并且 `conn_instance` 仍是 SDK 底层活跃连接实例（§6.4）；
  7. 账户交易门 OPEN（没有恢复屏障，没有 `UNKNOWN`）；
  8. 互锁登记仍然有效；
  9. 该标的的交易参考事实可用；定价所用的参考报价，在**此刻**仍然满足 `max_quote_age_ms`，并且 `ref_gen` 没有因为断流或重连而变化（§6.7）。

  复核、提交、调用适配器之间必须零让出，否则要按 §6.4 做二次复核。

  这样可以挡住旧连接、旧代次、被取代的目标在队列中残留的切片。撤单不受上述新单门限制，条件见 §6.3。

### 7.6 M1 TTL、心跳与断线语义

| 事件 | L2 行为 |
|---|---|
| 目标到达 `abs_deadline_us` | 目标转为 `EXPIRED`：停止新单，撤销余量；迟到成交照常记账，并在 `book_view` 中报告 |
| 心跳 | 双向间隔 1000 ms，超时 5000 ms，任何入站帧都会刷新存活。L3 的 `loop_lag_ms` 连续超过阈值（默认 1000 ms）时，把策略标为 DEGRADED 并告警 |
| **L3 断线**（EOF、心跳超时、`bye`） | 关闭策略会话门 → 非终态目标转为 `ABORTED{DISCONNECTED}` → 停止该策略的新单 → 按策略撤销其挂单（M1 没有共享子单，不会误伤其他 book） |
| L3 重连 / 重启 | `hello` → `welcome`（携带 `last_target_id`）→ `book_view` → 策略**必须**提交新的 FULL 目标，`target_id > last_target_id`。没有收到 ACK 的旧目标，用同一个 `target_id` 重发即可（幂等），不会重开 TTL |
| L2 重启 | 子进程收到 EOF 后退出。旧的 `conn_gen` 全部失效；所有非终态目标转为 `ABORTED{L2_RESTART}`，旧母单终止，不恢复算法进度。L2 先完成恢复屏障（04），在恢复期间撤销旧母单的挂单并核验到终态；这段时间 `welcome.l2_state = RECOVERING`，目标返回 `E_NOT_READY`（作为 REJECTED 持久化，之后必须使用新的 target_id）。`hb.l2_state` 变为 READY 后，策略再提交 FULL。持久化的暂停，尤其是 `kind=SHUTDOWN` 的关机待核验暂停（§6.6），在恢复完成后**仍然有效**，`RECOVERING` 结束或 `qp up` 都不会顺带解除它。启动时按 `exec_meta.(clean_shutdown, l2_lifecycle_state)` 与 `ACTIVE` 暂停区分上次正常停机、停机途中退出和未清洁退出；只要不是正常停机，就默认冷启动关门（§6.6） |
| 券商侧断线 / 账户关门 | 不影响 L3 会话。目标保持 `WORKING` 并带上 `blocked = {ACCOUNT_GATE_CLOSED}`，直到账户重新开门或目标到期 |
| 运维暂停 | 发送 `control{pause}`；新目标返回 `E_PAUSED`；是否撤单由暂停命令的参数决定（03/04） |

### 7.7 流控与错误码

- 限额：每个 book 每分钟最多 60 个目标（可配置），每个目标最多 2000 条腿，单帧不超过 4 MiB。同一 book 的目标按到达顺序串行受理。
- 错误码：`E_NOT_LEASE_HOLDER`、`E_LEASE_HELD`、`E_FENCED`、`E_UNREGISTERED`、`E_NOT_READY`、`E_PAUSED`、`E_CONFLICT`、`E_STALE_TARGET`、`E_TTL_EXPIRED`、`E_TTL_INVALID`、`E_STALE_SIGNAL`、`E_INVALID_TARGET{field}`、`E_UNKNOWN_BOOK`、`E_UNSUPPORTED{feature}`、`E_RATE`。

### 7.8 演进边界

| 能力 | M1 | M2 | M3+ |
|---|:-:|:-:|:-:|
| `npipe`（Windows 一次性命名管道，M1 首期默认；备选 `tcp-token`）/ `fd`（POSIX socketpair，跨平台兼容）/ `unix`（POSIX UDS + peer credentials） | ✔ | ✔ | ✔ |
| FULL 目标、每策略单 book、重连或重启后以 FULL 重建 | ✔ | ✔ | ✔ |
| `DELTA` 目标、多 book、`query` 查询消息 | ✘ | ✔ | ✔ |
| `link_outbox`：持久的回报 outbox（每个策略单调的 `evt_seq`，与分账**同一事务**写入）+ `hello.resume_after_seq` 重放 + `replay_done` | **✘（禁用）** | ✔ | ✔ |
| 持久化算法进度，L2 重启后继续执行 | ✘ | ✔ | ✔ |
| 共享子单、内部划转 | **✘（禁用）** | ✔（须显式开启） | ✔ |
| SHADOW 角色、`shadow_diff`、晋升（promote） | ✘ | ✔ | ✔ |
| 断线策略矩阵：HOLD / FREEZE / CANCEL（按 book 配置） | ✘（固定为 CANCEL 语义，§7.6） | ✔ | ✔ |
| `tls://` + 强制 mTLS；跨机心跳默认值 2000/15000 ms | ✘ | ✘ | ✔ |
| 版本协商（`hello.protos`）；带明确快照边界（`book_ver` + `evt_seq`）的 resync | ✘ | ✘ | ✔ |
| HMAC 质询与通道绑定（按威胁模型决定是否叠加在 mTLS 之上） | ✘ | ✘ | 视需要 |

### 7.9 版本规则

- `proto = "qp-link/1"`。`schemas/qp_link.schema.json`（由 msgspec 生成）与 `golden/` 中的帧样本共同构成权威定义，并纳入 G1 漂移检查。
- 兼容变更：新增可选字段、新增消息类型 `t`（接收方忽略不认识的 `t`）。破坏性变更：删除字段、改名、改变语义，必须升级为 `/2`，并保留双协议并存的过渡窗口。
- 升级顺序：先升 L2，再升策略宿主和策略。
