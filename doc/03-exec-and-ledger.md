# 03 执行中台、下单策略与账本设计（`qp_exec`）

> 适用仓库：`quant-platform`（分发名 `qp-exec`，模块名 `qp_exec`）  
> 依赖边界：仅依赖 `qp_contracts` 与 Python 标准库（`asyncio`、`sqlite3`），严格遵守 `01-workspace-and-packaging.md` R1–R7 分层（`qp_exec.app` → `link|admin` → `router` → `actor` → `algo|reserve|ledger|risk` → `journal`）；严禁 `import qmt_gateway`、`zmq`、`pandas`、`polars`、`duckdb`、`numpy`、`torch`、`yaml` 或任何 `qp_strategies` 模块。  
> 对齐基线：`qmt-gateway` `main@28ec12d`（`qgw-nb/1`），术语与全局不变量严格对齐 `00-overview.md` §6–§7（`qp_contracts`/`qp_exec`/`qp_broker_qmt`/`qp_broker_sim`/`qp_data`/`qp_monitor`/`BrokerPort`/`StrategyTarget`/`ExecProfile`/`qpx-<execution_group>`）。

---

## 1. 职责定位与分期实盘边界

`qp_exec` 是平台唯一的交易执行写入中台（进程 `qp l2 run`），在情况 B（多策略共享物理资金账户）下以统一执行身份 `qpx-<execution_group>`（简称 `qpx-<group>`）对接 `BrokerPort`，承担：
1. 接收并校验 L3 策略提交的 `StrategyTarget`（含 `ExecProfile`）；
2. 通过 `qp_exec.router.AccountRouter` 将 `(strategy_id, book)` 逻辑目标映射为各物理账户上的期望子持仓；
3. 在每个物理账户的 `qp_exec.actor.AccountActor`（单写者）内串行完成**目标 → `OrderBiz` 解析、双层预占（`qp_exec.reserve`）、插件化 `ExecAlgo` 拆单（`qp_exec.algo`）、P0–P3 撤单调度与守恒分账（`qp_exec.ledger`）**；
4. 仅通过 `qp_contracts.ports.broker.BrokerPort` 与底层券商适配器交互，保持对未来非 QMT 券商透明。

### 分期放行边界（M1 / M2 收敛决议）

| 阶段 | 允许业务与范围 | 明确关闭项 |
|---|---|---|
| **M1（首期实盘）** | 单机、单执行组 `qpx-<execution_group>`、多物理账户；**STOCK `BUY`/`SELL` 与经柜台验证的 CREDIT `COLLATERAL_BUY`/`COLLATERAL_SELL` 现货限价单（仅 `PriceType.LIMIT`）**；固定 `SPLIT` 路由、单 `(strategy_id, book)` 独立委托（**协议/路径层面禁止共享子单与跨 book 内部划转**）、静态 `(strategy_id, book)` 资金配额；内置三款 `ExecAlgo` 插件（`DirectLimit` 为首期保守默认，单 `(account_id, strategy_id, book, symbol)` 至多一张活动单；`TwapFixed`/`LimitWithChase` 仅限通过纸面验证且在 book `ExecProfile` 白名单显式放行后启用） | 融资（`MARGIN_BUY`）、融券（`SHORT_SELL`）、还款还券（`SELL_TO_REPAY`/`BUY_TO_RETURN`/`RETURN_STOCK`/`DIRECT_REPAY`）；跨 book 共享子单与内部划转；越界自动降级；`PRIMARY_FAILOVER` 自动切换 |
| **M2（本机扩展）** | 按账户/业务逐项解禁两融开平仓与合约级还款还券（需柜台字段实测与异步释放证据）；按完整 `ExecProfile` 开关启用兼容内部划转、共享子单与显式配置的越界降级；扩展高级 `ExecAlgo` 插件（如 `VwapCurve`/`PovDynamic`/`Iceberg`） | 跨主机多 L2 切换与自动故障接管（归 M3+） |

---

## 2. `AccountRouter`：多账户路由与 8 级配额检查

`AccountRouter.route(target, ledger_view, market_view, cfg)` 为**纯函数**，在实盘、离线回测与纸面规范化意图比对（M2 逐输入回放 `qp replay`）中执行完全相同的代码路径，保证给定相同输入快照时产出逐条一致的账户级期望持仓。

### 2.1 三种路由模式（`CAPABILITY` 始终前置生效）

**全局路由不变量（适用于全部模式，含 M1 `SPLIT`；统一基于物理实际持仓 $H$ 判减，彻底消除迁仓与空头符号分歧）**：
- **严禁 `SPLIT` 提前做申报单位取整**：`AccountRouter.route()`（含 `weight_e8 → target_shares` 向 0 截断为整数股）只产出逻辑带符号目标与每物理账户期望持仓 `desired_qty`（1 股精度），**不在路由或过零之前做申报单位取整**；申报单位取整统一推迟到 Actor Phase A「先过零、再取整」（§4）。
- **基于物理实际持仓 $H$ 的路由分流规则（Actor 内再合并在途算切片净额；绝不留双向敞口）**：设某 `(strategy_id, book_id, symbol)` 当前各物理账户的**已结算物理实际持仓**为 $h_i$，总实际持仓 $H = \sum_i h_i$，逻辑目标总仓位为 $T$（带符号整数股）：
  1. **清仓归零（`T == 0`）或纯过零反转（无任何与 $T$ 同向持仓，即 $H_{\text{rem}} = 0$ 且存在非零持仓）**：**将所有持仓账户上的多头与空头分别向零归零**（每个非零持仓账户目标一律置 `0`；例：M2 混合持仓 `(200, -100)`、目标 `T = 0` 时输出 `(0, 0)`，**绝不留下 `(100, -100)` 双向敞口**）。过零反转的反向开仓腿等现有持仓全部确认平清且资源落账后，在下一轮按新开仓处理；
  2. **存在非零目标 $T \ne 0$ 时的两步计算（先清反向仓，再按剩余同向持仓 $H_{\text{rem}}$ 算差量）**：
     - **Step A（先清反向仓）**：将所有与 $T$ 异号（$h_i \cdot T < 0$）的账户目标置 `0`，并记剩余同向实际持仓之和 $H_{\text{rem}} = \sum_{h_i \cdot T > 0} h_i$；
     - **Step B（按 $H_{\text{rem}}$ 算净差量 $\Delta_{\text{rem}} = T - H_{\text{rem}}$）**：
       - **同向减仓**（$|T| < |H_{\text{rem}}|$，含多头 `(200, 0) → T=100`、空头 `(-200, 0) → T=-100` 以及 **M2 混合持仓 `(200, -100) → T=150`**：先将 `-100` 归零得 $H_{\text{rem}}=200$，再算 $\Delta_{\text{rem}} = 150 - 200 = -50$，产出 **`(150, 0)`**，绝不按原净仓 `100` 误算成 `(250, 0)`！）：仅在剩余同向持仓账户按 $|h_i| / |H_{\text{rem}}|$ 最大余数法分配总减仓量 $|H_{\text{rem}}| - |T|$，任何账户绝不因此增仓；A 账户卖不出（T+1/跌停/停牌）绝不由 B 账户补卖，缺口通过 `target_status.blocked` 上报 L3；
       - **同向加仓 / 新开仓**（$|T| > |H_{\text{rem}}|$，含空仓 $H=0$）：仅对净增量 $\Delta_{\text{rem}} = T - H_{\text{rem}}$ 按静态 `SPLIT` `share` 以 1 股精度最大余数法切分（同余数按路由声明顺序）；离线、恢复屏障、被 `CAPABILITY` 过滤或本轮正在平清反向仓的账户，其增量份额直接挂起/阻塞，**绝不重分给其他路由账户**；
  3. **路由与 Actor 分工**：Router 只看实际持仓分配每账户 $q_{\text{desired},i}$，**不把在途量混入减仓/增仓方向判定**；进入各 `AccountActor` 后（§4 Phase A），再合并该账户的未落账成交 $u_o$ 与去重活动余量 $w_o$ 计算本轮实际发单净差量 $\Delta q_i$。

| 模式 | 路由语义 | 适用阶段与补充约束 |
|---|---|---|
| `CAPABILITY` | 按每条腿的品种、市场、方向（做空需 `short: true`）、资金模式（融资需 `funding: MARGIN_ALLOWED`）及 `enabled_biz ∩ BrokerCaps.biz` 过滤候选路由 | 全阶段前置生效；无满足能力的路由则腿级标 `blocked=UNSUPPORTED`，绝不降级、绝不重分 |
| `SPLIT` | 仅对新开/加仓净增量按 `share` 切分；减仓与过零严格服从上述「持仓跟随账户」不迁仓规则 | M1 唯一启用路由模式 |
| `PRIMARY_FAILOVER` | 仅对**新开仓**按优先级选择首个 `READY` 且配额充足的路由；平仓同样服从「持仓跟随账户」 | M2 |

- **跨账户全局预算与操作配额一致性**：不同策略均可使用 `book_id="main"`，所有活动单与配额归因键**必须包含 `(strategy_id, book_id)`**（活动单索引为 `(account_id, strategy_id, book_id, symbol)`）。跨物理账户的总敞口、总买入、**在途挂单数（`max_open_orders`）、发单频次（`max_orders_per_min`）与 P2/P3 撤单频次（`max_cancels_per_min`）**总上限，M1 强制按静态分片切分给各物理账户 Actor（或单事务原子配额表，禁止并发读旧余额突破上限），且 **`UNKNOWN` 委托与在途未决撤单均计入限额**。

### 2.2 8 级配额与风控检查顺序

检查按由轻到重、先逻辑策略后物理账户、最后 Gateway 硬风控兜底的严格顺序执行（时间单位统一为 `_us`，所有 `_ms` 阈值比较前显式乘 `1000`）：

| 级别 | 检查项 | 失败处理 / 语义 |
|---|---|---|
| **① 运维暂停开关** | `GLOBAL` / `ACCOUNT` / `STRATEGY` / `(strategy_id, book_id)` 四级暂停 | `E_PAUSED`（不落单、不占预占） |
| **② 写栅栏与时效** | L3 内存租约 `conn_gen` + 精确 `generation == active_generation` + `now_us <= abs_deadline_us` + `now_us - asof_us <= (max_signal_age_ms + skew_tol_ms) * 1000` | `E_NOT_LEASE_HOLDER` / `E_FENCED` / `E_TTL_EXPIRED` / `E_STALE_SIGNAL` |
| **③ 标的池与能力过滤** | `book.universe`（市场/品种白名单、黑名单）与 `enabled_biz ∩ BrokerCaps.biz`（品种、`PriceType`、业务枚举） | 腿级 `blocked=UNSUPPORTED`，**绝不重分份额、绝不降级** |
| **④ `per-(strategy_id, book_id)` 软风控与操作配额** | 总毛敞口 `max_gross_e4`、单标的敞口 `max_name_e4`、当日买入 `max_daily_buy_e4`、发单频控 `max_orders_per_min`、**在途挂单数上限 `max_open_orders`（含 `UNKNOWN`）、P2/P3 撤单上限 `max_cancels_per_min`（含在途撤单与单标的撤单保护）** | `E_QUOTA{which}` / 排队限流（`blocked=QUOTA`）；防止单一 `(strategy_id, book_id)` 挤占账户挂单数（Gateway Rule 10）与撤单桶（Gateway Rule 11） |
| **⑤ 账户内 book 资本分配** | `account.allocations[(strategy_id, book_id)]` 静态资金上限（含实占、在途与 `UNKNOWN`） | `E_QUOTA{account_allocation}` |
| **⑥ 物理账户串行双层预占** | `AccountActor` 按逐片最终切片价（追价按可达最不利价）串行校验物理可用资金（含向上取整费用上界）、T+1/T+0 可卖量、CREDIT 共享购买力/保证金/授信/券源/专款/合约联锁（见 §6） | `blocked=QUOTA` / `T1_UNSELLABLE` / `REF_UNAVAILABLE`，原子预占失败不留脏状态 |
| **⑦ 参考事实、委托规范与同主体自成交护栏** | 来自 `REFERENCE` 交易参考源的 `InstrumentMeta`（`tick_e4`、有效涨跌停、`suspended`、`t0`/申报单位；**缺失或无效一律阻塞 `REF_UNAVAILABLE`，停牌阻塞 `SUSPENDED`**）与 `DataFeed.ref_quote()` 新鲜度 `now_us - ref_quote.recv_us <= max_quote_age_ms * 1000`（含外层 `stale`/`age_ms` 与 `ref_gen` 校验）、价格护栏 `limit_px_e4`（`CLAMP`/`WAIT`）、同账户及同实控主体跨账户反向互锁 | 拦截 / 阻塞（`QUOTE_STALE`/`REF_UNAVAILABLE`/`SUSPENDED`/`LIMIT_UP_DOWN`/`INTERLOCK`） |
| **⑧ Gateway §8 账户硬风控（最后防线）** | `qmt-gateway/core/risk.py` Rules 1–11（`REDUCE` 仍受通用交易约束，`BUY_TO_RETURN` 可配置计入日买；`NON_TRADE` 仅验 Rules 1–2；M2 市价保护价矩阵严格对齐 `domain/mapping.py:232-265`：市价单省略 `price_e4`；`protect_price_e4` 仅允许用于 `SH_BEST5_IOC`/`SH_BEST5_TO_LIMIT`/`COUNTER_BEST`/`OWN_BEST`，`SZ_IOC`/`SZ_BEST5_IOC`/`SZ_FOK` 禁止携带；普通沪股 `SH_BEST5_*` 可省略保护价，仅 `market_requires_protect_price` 配置品种默认 `STAR` 科创板必填；`sh_best_enabled` 控制沪市 `OWN_BEST`/`COUNTER_BEST`；可转债仅 `LIMIT`；风控参考价不是可成交边界） | Rules 1–2 不落单 → `NotSent`；Rules 3–10 落库 `REJECTED` → `Placed(state=REJECTED)`，该 `cid` 在当前执行域内永久作废并释放预占 |

---

## 3. Per-Account Actor 单写者状态机

每个物理账户在 `qp_exec` 内拥有唯一一个单协程 `AccountActor`，通过有界串行邮箱（`asyncio.Queue`）处理所有入站指令（路由目标、撤单请求、定时器唤醒、对账触发）与券商事件投影。

### 3.1 四类正交门控解耦

不得用单一状态枚举混同不同故障域；新单门与撤单门显式解耦：
1. **L2 全局连接门**：`BrokerPort.current_session()` 返回非 `None` 的有效 `SessionToken`（仅当会话已认证、处于 `ClientState.LIVE` 且所有账户均通过 replay 校验，见 `02` §6.3 与 `04` §3）；
2. **账户交易门（`AccountActorState`，对应 `00-overview.md` §7 `OPEN`/`CLOSED`）**：`BOOTING` → `REPLAYING` → `RECONCILING` → `READY`（新单门=`OPEN`） / `FROZEN`（新单门=`CLOSED`） / `DRAINING` / `STOPPED`；
   - **M1 硬收敛原则**：凡出现断连、游标缺口、`ResyncFact`、账户 `readiness != READY`、产生任意 `Unknown` 委托、外部单差额、SQLite 写异常、状态陈旧等任何不确定性，一律立即进入 **`FROZEN`**（新单门=`CLOSED`），**禁止一切新单**（含减仓新单）；撤单走独立 C1/C2/C3 栅栏（§3.2/§7.1：账户不满足 `LIVE+READY` 时仅许 P0/P1 走 C1，满足 `LIVE+READY` 时 P2 可放行、P3 仍因新单门关闭被禁止）及运维操作；
   - 仅当账户已完成对账、账本 100% 确定且仅触发软预算告警时，才允许显式进入可选的 `REDUCE_ONLY` 子模式；
3. **策略会话与精确代次门**：当前会话仍为该策略的活跃内存租约（精确匹配 `conn_gen`）且 `target.generation == active_generation`；M1 中 L3 断线立即关闭策略会话门、将非终态目标转 `ABORTED{DISCONNECTED}`、停止新单并经 P1 撤单清理该 `(strategy_id, book_id)` 全部挂单；
4. **目标与委托状态分离门**：`StrategyTarget` 进入 `EXPIRED` / `SUPERSEDED` / `WITHDRAWN` / `ABORTED` 只停止派生新切片，**严禁将目标终态等同于已有委托已达终态**；在途委托撤单确认与晚到成交照常按原归属入账并经 `book_view` 上报。

### 3.2 Actor 状态流转、全量写前复核与撤单独立放行条件

```text
BOOTING ──(锁DB+载状态+启Port)──► REPLAYING ──(LIVE + account READY)──► RECONCILING
   ▲                                  │                                       │
   │(重启)                             │(断连/gap/resync)          (恒等核验通过)│(不收敛/外部差额/写错)
   │                                  ▼                                       ▼
STOPPED ◄──(逐单验终态+关库)── DRAINING / FROZEN ◄──────(resync/UNKNOWN/强停)──┤
                                      ▲                                       ▼
                                      └──────────(屏障 VERIFIED)─────────── READY
```

- **写入 `DISPATCHING` 前全量原子复核 + 零让出 + `conn_instance` 活跃连接实例绑定闸门（对齐 `02` §§6.4, 7.5）**：在将 `outbound_orders` 从 `PREPARED` 置为 `DISPATCHING` 提交事务前，Actor 必须原子复核全部 9 项：① 策略内存租约仍为意图创建时快照的 `conn_gen`（`"<l2_boot_id>:<n>"`）；② `target.generation == active_generation`；③ 该 `(strategy_id, book_id)` 当前活动目标仍为本 `target_id` 且状态为 **`WORKING`**；④ `now_us <= abs_deadline_us`；⑤ 未命中任何 **`GLOBAL` / `ACCOUNT`（账户级，含已知 Gateway `E_RISK_PAUSED`） / `STRATEGY` / `(strategy_id, book_id)` 四级暂停**、账户/标的冻结屏障及 `FEE_OVERFLOW` 新开仓（`OPEN_*`）冻结；⑥ `BrokerPort.current_session()` 非 `None` 且等于即将使用的 `SessionToken`（含底层 `conn_instance` 一致）；⑦ 账户交易门 `OPEN`（无未闭账户/标的屏障、无 `UNKNOWN`）；⑧ 同主体跨账户 `symbol_direction_locks` 互锁登记有效；⑨ **`REFERENCE` 参考源当前健康且本切片引用的 `ref_quote` 的 `ref_gen` 未重置、新鲜度仍满足 `now_us - ref_quote.recv_us <= max_quote_age_ms * 1000` 且 `not ref_quote.stale`**。任一项失效立即转为 **`ABORTED_BEFORE_SEND`** 释放预占与互锁；**COMMIT `DISPATCHING` 到调用 `BrokerPort.place(req, session=token)` 同步入队之间严禁任何 `await` 让出点**（若实现无法避免让出，入队前必须对全部 9 项内存门控重新完整复核）。适配器侧必须硬绑定当前活跃底层连接实例 `conn_instance`（`G-SDK-2`），杜绝 `sdk/client.py:839-856,1753-1828` `_end()` 窗口期普通 RPC 选中下一代连接。
- **`cancel` 三个独立栅栏（C1/C2/C3，与新单门解耦，逐字对齐 `02` §§6.3, 6.5 & `core/oms.py:897-958`）**：
  1. **C1 紧急撤单（P0 强停 / P1 减险含 TTL 与断线清理）**：① `owner == qpx-<execution_group>`、`cid` 已知、本地订单非终态（**严禁代撤外部单**）；② 存在已认证会话（`current_session(require_live=False)` 返回的 `SessionToken` 与 `conn_instance`，允许 `authenticated_only=True`）；③ **不要求账户就绪度 `READY`，也不要求交易门 `OPEN`（`FROZEN` 时允许）**；Gateway 在就绪度或 `broker_order_id` 未满足时依 `oms.py:941-947` 合法记为 `CancelState.DEFERRED` 待条件满足自动补发（非失败、不换 `cancel_key`）；
  2. **C2 常规撤单（P2 `ALGO_SLOT_CANCEL` / P3 `ALGO_REPRICE`）**：① 满足 C1 的归属与非终态条件；② 会话已 `LIVE`（`current_session(require_live=True)`）且账户 `readiness == READY`；③ **P2 不卡账户新单门 `OPEN`（`FROZEN` 但 `LIVE+READY` 时仍可放行），P3 额外要求账户新单门 `OPEN`**；④ 通过 `per-(strategy_id, book_id)` P2/P3 撤单限额；条件不满足时留在本地队列，恢复后沿用原 `cancel_key` 发送；
  3. **C3 严格终态查回（`CancelAck` 丢失补绑，仅限同库 Broker 实证终态单！）**：① 订单满足 `04` §4.2 **已关闭实证条件（`is_closed == 1`）**——即在同一执行域/同 `scope`（epoch 或流段）、同一 `account_id`、`owner == qpx-<execution_group>`、同一 `cid` 内，已收到**经 Broker 权威事实（`state_source == 'BROKER'`，具吸收性，见 `state_machine.py:197,315`）实证的终态**且未复活；② 存在已认证会话（`current_session(require_live=False)`）；③ **不卡账户 `readiness == READY`、不卡交易门 `OPEN`**；同 `cancel_key` 重发时命中即返原 `cancel_uid`，未命中且桶未耗尽则网关返 `E_ORDER_TERMINAL`（无写入），遇 `E_RISK_CANCEL_RATE` 按原稳定键退避重查。**活动单、未确认落单的 `UNKNOWN`、仅 `GATEWAY` 推断终态（`state_source == 'GATEWAY'`）及一切未实证终态严禁发 C3**——仅凭发出前前置门把关，证明不足一律禁发 C3，改走 C1/C2 或保持屏障，从而确保 `oms.py` 在 C3 路径上绝不写入 `DEFERRED` 撤单记录！
- **反死锁铁律**：Actor 调用 `BrokerPort.place()`/`cancel()` 时禁止持锁等待同时让 `BrokerEventSink.on_fact` 回调等待同一把 Actor 锁或满载邮箱；回调内以短 SQLite 事务完成收件箱与投影落盘（见 `04` §3），随后非阻塞通知 Actor 刷新内存视图。

---

## 4. 目标 → `OrderBiz` 严格解析顺序（母单规划与逐片执行两阶段分离）

严格区分 **Phase A（母单规划：无切片价格依赖）** 与 **Phase B（`ExecAlgo` 逐片定价、预占与原子互锁）**，彻底消除「先取整与先过零冲突」「算法产片前无法拿到最终切片价」两类逻辑矛盾：

### Phase A：母单规划（Parent Planning，纯仓位与业务解析）

1. **计算去重后的带符号净差量**：针对每个 `(account_id, strategy_id, book_id, symbol)`，对每张关联委托 $o$ 定义：
   - 已报但未落账成交量：$u_o = \max(0, o.\text{filled\_qty} - o.\text{settled\_trade\_qty}) \ge 0$；
   - 未成交活动余量（与 $u_o$ 严格去重）：$w_o = 0$（已终态），否则 $w_o = \max(0, o.\text{qty} - \max(o.\text{filled\_qty}, o.\text{settled\_trade\_qty})) \ge 0$；
   - 卖侧取负的未落账量：$\text{pending\_fill\_signed\_qty} = \sum_{o \in \text{BUY}} u_o - \sum_{o \in \text{SELL}} u_o$；
   - 净差量：$$\Delta q = q_{\text{desired}} - \Big(q_{\text{settled}} + \sum_{o \in \text{BUY}} (u_o + w_o) - \sum_{o \in \text{SELL}} (u_o + w_o)\Big)$$
2. **先过零、再按申报单位取整**：
   - 若目标跨越零点（`+100 → -100` 或 `-100 → +100`），**强制只派生平仓腿**（M1 拒绝负目标），等平仓成交与资源变化确认后再于下轮派生反向腿；
   - 买入按 `qp_contracts.rules` 品种申报单位（主板/创业板/ETF 100 股、科创板 ≥200 股步长 1、可转债 10 张，`rule_ver` 可追溯）向 0 取整；卖出零股仅限一次性清空该账户该 book 全部持仓；无效残余记入 `target_status`。
3. **选定 `BizGroup` → 显式 `OrderBiz`（锁定业务副作用）**：
   依据账户类型、`enabled_biz ∩ BrokerCaps.biz` 与当前可用资源选定 `BizGroup` 并经 `rules.resolve_biz(account_type, group)` 映射显式 `OrderBiz`（不支持直接拒绝该腿，**绝不降级**）：

| `BizGroup` | `STOCK` | `CREDIT`（永不依赖别名） | `RiskClass` | 允许参与 M2 内部反向轧差 |
|---|---|---|---|:-:|
| `OPEN_LONG_CASH` | `BUY` | `COLLATERAL_BUY` | `OPEN_LONG` | **是**（仅与同账户 `CLOSE_LONG`） |
| `CLOSE_LONG` | `SELL` | `COLLATERAL_SELL` | `REDUCE` | **是**（仅与同账户 `OPEN_LONG_CASH`） |
| `OPEN_LONG_MARGIN` | 禁用 | `MARGIN_BUY`（M2） | `OPEN_LONG` | **否**（产生融资负债） |
| `CLOSE_LONG_REPAY` | 禁用 | `SELL_TO_REPAY`（M2） | `REDUCE` | **否**（偿还融资合约） |
| `OPEN_SHORT` | 禁用 | `SHORT_SELL`（M2） | `OPEN_SHORT` | **否**（产生融券负债/占券源） |
| `CLOSE_SHORT` | 禁用 | `BUY_TO_RETURN`（M2） | `REDUCE` | **否**（了结融券合约） |
| `RETURN_STOCK` / `REPAY_CASH` | 禁用 | `RETURN_STOCK` / `DIRECT_REPAY`（M2 运维） | `NON_TRADE` | **否**（柜台非交易指令） |

4. **M1 禁划转/禁合单 vs M2 先现金现货反向划转、再按完整合并键建 `ParentOrder`**：
   - **M1 硬规则**：**严禁跨 book 内部划转与共享子单（无可达代码路径）**；每条 `(account_id, strategy_id, book_id, symbol, biz)` 意图直接生成独立 `ParentOrder` 与专属 `ExecAlgo` 实例；
   - **M2 顺序**：仅在确认业务不含负债副作用（均为现金现货 `OPEN_LONG_CASH ↔ CLOSE_LONG`）且单事务核验卖方 `yesterday_sellable_qty`、买方自由资金与 `REFERENCE` 盘口 `tick_e4` 交集成立时，按 `cross_px_e4` 写入 `internal_cross_fills`（买方受让份额单列记入 `internal_locked_today_qty` 保守当日不可卖）；残差随后按**包含账户与标的的完整合并键**分组（对齐 `02` §4.2）：
     ```text
     merge_key = (
       account_id, symbol, biz,
       profile_id, params_canonical, urgency, price_guard_mode, max_quote_age_ms
     )
     ```
     **不同 `merge_key` 绝不强行合并**；M2 合单还须同时验价格护栏/有效期交集、各 `(strategy_id, book_id)` 显式 `allow_order_merge=True` 与全部配额。

### Phase B：逐片执行（Per-Slice Pricing, Reservation, Interlock & Dispatch）

5. **`ExecAlgo` 生成切片与最终定价（永远只消费 `REFERENCE` 参考源）**：
   - `ExecAlgo.on_quote(ctx, quote)` **永远只接收 `quote.source == reference_source[broker_id]` 的参考报价**（`DataFeed.ref_quote(symbol)`，携带 `age_ms` 与 `ref_gen`；外部 `SIGNAL` 源报价**在任何里程碑均禁止进入 L2 定价**）与 `DataFeed.instrument(symbol)`；
   - 若 `InstrumentMeta` 的 `tick_e4` / `up_limit_e4` / `down_limit_e4` / `suspended` / `lot` 任一缺失或无效（**不回退到品种默认 tick**），立即阻塞 `REF_UNAVAILABLE`；若 `ref_quote` 缺失、`stale=True` 或超 `max_quote_age_ms * 1000`，立即阻塞 `QUOTE_STALE`；
   - 按 `price_anchor`/`offset_ticks`/`price_guard_mode`（`CLAMP`/`WAIT`）算出**最终切片委托价 `slice_px_e4`** 与切片数量 `slice_qty`；追价算法按可达最不利买价 `min(effective_limit_px_e4, valid_up_limit_e4)` 计算预占价 `reserve_px_e4`。
6. **单事务原子预占 + 跨账户反向互锁 + 写前 `PREPARED`**：
   - 在同一 SQLite 事务中原子完成：① 扣减双层预占并写入 `reservations`（含 `obs_us`/`fetched_us`/`obs_freshness` 与 CREDIT 联锁证据）；② 写入同实控主体跨账户反向互锁 **`symbol_direction_locks(entity_id, symbol, side, account_id, local_order_id)`**（撞反向锁立拒 `INTERLOCK`，覆盖 `PREPARED` 至终态核验完毕含 `UNKNOWN`）；③ 递增跨日单调 `cid_counters` 并落盘 `outbound_orders(PREPARED)`（记录定价所用 `ref_gen`）。
7. **9 项写前复核 + 零让出提交 `DISPATCHING`**：
   - 按 §3.2 复核全部 9 项门控（含再次核验 `REFERENCE` 源健康、`ref_gen` 未重置且 `ref_quote` 新鲜度仍达标）后提交 `DISPATCHING`，**零 `await` 让出**直接入队 `BrokerPort.place(req, session=token)`。

---

## 5. 插件化下单策略（`ExecAlgo`）与 M1 内置算法

### 5.1 策略侧配置与 M1 越界拒收规则（对齐 `02` §4.2）
- `StrategyTarget` 携带 **`exec: ExecProfile | None`**：
  - `exec is None` 时取 `(strategy_id, book_id)` 配置的 `exec.default`（若缺省配置缺失或不合法返 `E_INVALID_TARGET{field: "exec"}`）；
  - 传入非 `None` 时逐字段校验：`name` 在 `exec.allowed` 白名单内、对应 `AlgoParams` 标签在当前里程碑已启用且账户 `BrokerCaps` 支持、全部参数落在上下界内、**且 L3 不得自行填写 `profile_id` 或 `params_canonical`**；
  - **M1 硬规则：任何不满足一律拒绝整个目标，严禁自动钳位或静默降级**；错误码精确区分：`E_UNSUPPORTED{feature}`（当前里程碑未启用功能，如 `DELTA`/多 book/M2 算法）与 `E_INVALID_TARGET{field}`（白名单外、参数越界、`BrokerCaps` 不支持、L3 填只读字段）；按配置显式自动降级仅留 M2；
  - 首次受理时由 L2 补齐缺省值并生成 `profile_id`、`params_canonical`，作为 `resolved_exec` 写入目标原件并永久冻结（见 `04` §2.3）。

### 5.2 `ExecAlgo` 插件接口（纯状态机，无 I/O、无墙钟）

接口定义于 `qp_contracts.algo`（Protocol），实现与注册表位于 `qp_exec.algo`；由于完全纯函数/事件驱动，**实盘与 `qp_broker_sim` 回测执行完全同一份切片状态机代码**：

```python
class AlgoAction(msgspec.Struct, frozen=True, kw_only=True):
    kind: Literal["EMIT_SLICE", "CANCEL_SLICE", "SCHEDULE_WAKEUP", "FINISH"]
    qty: int | None = None
    price_type: PriceType | None = None          # M1 仅限 PriceType.LIMIT
    price_e4: int | None = None
    protect_price_e4: int | None = None
    slice_cid: ClientKey | None = None
    cancel_priority: int = 3                     # 缺省 P3 (ALGO_REPRICE)
    wakeup_at_us: int | None = None
    reason: str | None = None

class ExecAlgo(Protocol):
    name: str
    def on_start(self, ctx: AlgoContext) -> list[AlgoAction]: ...
    def on_quote(self, ctx: AlgoContext, quote: Quote) -> list[AlgoAction]: ... # 严格只接收 REFERENCE 源报价（带 source/age_ms/ref_gen）
    def on_timer(self, ctx: AlgoContext, now_us: int) -> list[AlgoAction]: ...
    def on_slice_update(self, ctx: AlgoContext, ev: SliceEvent) -> list[AlgoAction]: ...
    def on_superseded(self, ctx: AlgoContext, new_target_qty: int) -> list[AlgoAction]: ...
```

- **权限约束**：`ExecAlgo` 只能返回 `AlgoAction` 建议，绝不能直接持有 `BrokerPort`；每个 `EMIT_SLICE` 必须经 `AccountActor` 过 Phase B 预占、互锁、9 项写前门控、分配单调 `cid` 并写入 SQLite WAL 后才发出；每个 `CANCEL_SLICE` 必须进入 P0–P3 撤单调度器。

### 5.3 M1 三种内置下单算法与恢复纪律

| 算法名 | 适用策略风格 | 核心参数（对齐 `02` §4.1 `AlgoParams`） | 切片、护栏与防重挂行为 |
|---|---|---|---|
| **`DirectLimit`**（M1 保守默认） | 日频调仓、明确限价挂单、套利吃单 | `price_anchor: LIMIT \| OWN_BEST \| COUNTER_BEST`、`offset_ticks`、`max_slice_qty` | 先验 `ref_quote()` 新鲜度 `now_us - ref_quote.recv_us <= max_quote_age_ms * 1000`；按锚点 ± `offset_ticks * tick_e4` 算价，按 `price_guard_mode`（`CLAMP`/`WAIT`）处理护栏与涨跌停；单 `(account_id, strategy_id, book_id, symbol)` 至多 1 张活动单，超 `max_slice_qty` 时等上一片终态核实后再顺序发下一片 |
| **`TwapFixed`**（G3 仿真验通+白名单放行） | 中低频因子组合、大单平滑冲击 | `duration_ms`、`num_slices`、`price_anchor`、`offset_ticks`、`catch_up_cap_bp`（默认 15000=1.5x）、`cancel_unfilled_prev: bool` | 在 `[start_us, min(start_us + duration_ms * 1000, abs_deadline_us)]` 划分 `num_slices` 槽并按申报单位最大余数法预分各槽量。若 `cancel_unfilled_prev=True`，发 P2 撤单**等旧片终态、成交落账且预占释放确认后**再按 `catch_up_cap_bp` 补发下槽；若 `cancel_unfilled_prev=False`（保留旧片），**先独立检查挂单槽位（笔数）`book_open_order_quota_left >= 1`**（无空槽则阻塞 `QUOTA`），再纯按**股数**扣减全部旧片余量、未落账成交与 `UNKNOWN` 占用：`uncommitted_qty = total_qty - (settled_qty + unsettled_filled_qty + open_working_qty + unknown_qty)`，`emit_qty = round_lot(min(uncommitted_qty, slot_qty * catch_up_cap_bp // 10000))`，严禁将笔数槽位与股数混取 `min` |
| **`LimitWithChase`**（G3 仿真验通+白名单放行） | 日内趋势、对成交率敏感策略 | `init_offset_ticks`、`reprice_interval_ms`（≥ 3000ms）、`trigger_ticks`、`chase_step_ticks`、`max_chase_times`、`max_slippage_bp` | 初始挂被动限价；偏离 ≥ `trigger_ticks` 时发 **P3 (`ALGO_REPRICE`)** 撤单；**严禁在旧片进入 `OrderState.is_terminal`、全部已报成交明细落账且剩余可释放预占经账本确认释放之前重挂新片！** 受 `max_chase_times`、`max_slippage_bp` 与 `limit_px_e4` 三重封顶 |

- **目标被取代（`SUPERSEDED`）与重启/恢复时的母单处置（闭合重复切片风险，对齐 `02` §4.5 & §7.6）**：
  - M1 不持久化算法进度，采用**确定性清旧重算规程**：
    1. L2 崩溃重启时，所有非终态 `StrategyTarget` 一律转为 **`ABORTED{L2_RESTART}`**，所有历史未完结 `parent_orders` 标记为 `ABORTED`；恢复期间通过 P1 队列逐单撤销全部已知在途挂单并核验终态与晚到成交；待账户通过恢复屏障进入 `READY` 后，由策略提交新 `FULL` 目标基于最新真实子持仓重新计算差量并生成新母单；
    2. M1 运行期收到新 `StrategyTarget` 使旧目标转 `SUPERSEDED` 时，`on_superseded` 一律触发 **P1（C1）** 撤销旧目标在途子单（`P2（C2）` 仅限算法换槽 / 切片过期清理 `ALGO_SLOT_CANCEL`，旧目标被替换后的余量清理、目标 TTL 到期清理与 L3 断线清理均归 P1），**必须确认旧子单全部终态且成交落账后**，再按新目标重新计算差量与切片（对齐 `02` §4.5；在途子单无缝接管留 M2）。
- **扩展方式**：M2 通过 `qp_exec.algo.REGISTRY`（或 entry point `quant_platform.exec_algos`）注册 `VwapCurve`/`Iceberg`/`PovDynamic` 等插件，须通过纯确定性状态机测试且不得引入重依赖。

---

## 6. STOCK / CREDIT 双层预占账本

Gateway `core/risk.py` 仅校验毛敞口、单笔、日买与频控，**不原子预占可用现金、T+1 可卖库存及两融额度/券源**。L2 在每个 `AccountActor` 内串行维护 `(strategy_id, book_id)` 预算层 + 物理账户资源层。

### 6.1 通用账本铁律（M1 立即生效，对齐 `02` §2.2）
1. **三概念严格分离**：「券商可观察现金」「物理账户实际可动用现金」「`(strategy_id, book_id)` 静态分配预算」分列核算，不可混加。
2. **费用向上取整预占、缺失标记与 M1 实收超预算止损（M1 生效）**：
   - **预占上界** `FeeSchedule.fee_upper_bound_e4(side, px_e4, qty, n_orders)`：按「每笔最低佣金 × 委托笔数（含切片）+ 各分项（佣金/印花税/过户费/规费）**向上取整到分（100 个 e4 单位）**」计算，**唯一用于预占**；
   - **展示预估值** `fee_est_e4` 仅用于展示与盘中盈亏估算，**严禁用于预占**；
   - 账本分列保存四字段：`fee_est_e4`、`commission_obs_e4`（来自 `TradeFact.commission_obs_e4`）、`fee_settled_e4`、`fee_adj_e4`，并维护 **`commission_obs_missing_cnt` 缺失计数**，**严格区分“成交回报未提供佣金（`NULL`）”与“实测零佣金（`0`）”**；盘后结算单与人工调整逐笔写入 `fee_settlement_entries` 归属至 `(account_id, strategy_id, book_id)`，严禁用笼统容差自动抹平未解释现金差额；
   - **M1 费用双档止损与恢复规则（逐字对齐 `02` §2.2，所有阶段生效）**：
     - **A 档 — 任何一片实收超预占上界**（`commission_obs_e4 > fee_upper_bound_e4` 或 `fee_settled_e4 > fee_upper_bound_e4`，即便 book 尚未超总预算）：说明 `FeeSchedule` 配置偏低、预占模型不足 → **立即写入 `external_anomaly_audit(kind='FEE_OVERFLOW')` 并冻结该物理账户的全部新开仓（`OPEN_*` 分组，减仓与撤单不受影响）同时告警**，差额照常记入对应 `(strategy_id, book_id)` 的 `fee_adj_e4`；**恢复条件**：运维修正 `FeeSchedule` 配置并由 `S3-admin` 核对确认解除；
     - **B 档 — 费用扣除后致某 `(strategy_id, book_id)` 超出 `budget_cap_e4` 或（OR）可用现金为负**（任一条件单独触发，或伴随 A 档同步触发）：**如实全额计入该 book 真实费用与负现金差额（绝不截断或摊派给其他 book），写入 `external_anomaly_audit(kind='FEE_OVERFLOW')` 并立即暂停该 `(strategy_id, book_id)` 的新开仓（允许减险平仓与撤单）**；**恢复条件**：运维追加该 book 预算或经 `fee_settlement_entries` 人工核销后解除该 book 暂停（A、B 同时触发时均生效，须分别满足各自恢复条件）。
3. **先终态/状态后成交明细缓冲**：
   - 持仓与现金结算的唯一事实源是逐笔 `TradeFact`（`trade_key` 自然键去重）；
   - 每笔委托维护 `unsettled_qty = max(0, filled_qty - settled_trade_qty)` 与 `unsettled_amount_e4`（卖侧在差量计算中取负，见 §4 第 1 步）；**委托进入终态仅释放经核实的未成交余量 `qty - max(filled_qty, settled_trade_qty)`**，绝不在成交明细未到前把已成交对应的冻结提前释放，且追价算法在可释放预占确认前禁止重挂！
4. **保守占用原则**：`PREPARED`/`DISPATCHING`/`ACKED`(非终态)/`UNKNOWN` 一律保持预占；**严禁用未成交卖单的预期回款放行新买单**；状态复活或 `StateSource.GATEWAY` 非 broker 实证终态保留保守占用并触发对账复核。

### 6.2 `STOCK` 账户预占
- **买入预占 (`BUY`)**：
  - 按最终切片价（或追价算法可达最不利买价 `min(effective_limit_px_e4, valid_up_limit_e4)`，见 §4 第 4 步）计算 `need_cash_e4 = notional_e4(reserve_px_e4, qty) + FeeSchedule.fee_upper_bound_e4("BUY", reserve_px_e4, qty, n_orders)`；
  - 每笔 `reservations` 记录持久保存其依赖的 `AccountView` 观测证据（`obs_us`、`obs_freshness`、`covered_by_broker_obs`），避免对券商已扣冻结部分重复双扣，也防止基于同一旧快照并发放行超买。
- **卖出预占 (`SELL`)**：
  - 子持仓分列 `yesterday_sellable_qty`、`today_bought_qty`、`internal_locked_today_qty`、`reserved_sell_qty`、`pending_fill_signed_qty`；
  - 对 T+1 标的：`qty <= sub.yesterday_sellable_qty - sub.reserved_sell_qty` 且不超过物理未冻结可卖余量；对 `InstrumentMeta.t0 == True` 标的（可转债/T+0 ETF）放宽至 `total_qty - internal_locked_today_qty - reserved_sell_qty`；
  - 日切必须按交易日历 + 隔夜悬决单 + 券商实盘昨仓重建 T+1，**严禁午夜直接把所有今仓转可卖**。

### 6.3 `CREDIT` 账户预占（两融字段边界与 M1/M2 隔离）
基于 `qmt-gateway/domain/models.py:155-209` 源码事实，CREDIT 账本遵守四项硬约束：
1. **`CreditAsset` 无 `frozen_cash_e4` 字段，且所有额度/资金/维持担保比例/费用利息字段均可为 `None`**：**严禁将 `None` 补零或静默回落到其他字段**；所需字段为 `None` 时直接禁用对应业务。
2. **共享购买力严禁混用相加**：`collateral_buy_available_e4`、`available_margin_e4`、`fin_quota_available_e4` 底层共用同一担保品/现金折算池，绝非三笔独立现金；`surplus_slo_sell_balance_e4`（融券卖出余款）有专用用途限制，严禁视为通用买入现金。
   - **M1 策略**：默认仅开放经柜台实测验证的 `COLLATERAL_BUY` / `COLLATERAL_SELL`（显式担保品业务）；若 CREDIT 期初存在无法核实的历史融资/融券负债，必须先人工核账录入含期初负债的 `ledger_opening_baselines`（否则该账户强制只读）。缺乏柜台实测证据前，**严禁同账户混用 `MARGIN_BUY` 与 `COLLATERAL_BUY`**。
3. **M2 两融开仓共享包络约束**：
   - 启用 `MARGIN_BUY` / `SHORT_SELL` 前须落实：券源白名单/更新时点与过期禁用规则、标的融资/融券保证金比例来源、柜台维持担保比例实测；
   - 物理账户级建共享资源包络并在 `reservations` 持久化 `credit_envelope_json` 与观测证据：每笔开仓同时登记现金/保证金/授信/券源占用及快照 `obs_us`，维持担保比例安全垫按「最新确认快照 − 全部在途开仓最坏叠加」计算，禁止多笔开仓共用同一旧维持担保比例。
4. **M2 还款/还券按合约联锁、专款计量与通配/精确锁冲突规则**：
   - `SELL_TO_REPAY` / `DIRECT_REPAY` / `BUY_TO_RETURN` / `RETURN_STOCK` 并非“一笔成交等额核销”（卖券净得可能先冲息费或按柜台顺序偿还其他合约）；
   - **专款可计量占用**：`surplus_slo_sell_balance_e4`（融券卖出余款）在 `reservations` 中单列 **`reserved_slo_cash_e4`** 及观测覆盖标记，专款仅限 `BUY_TO_RETURN` 消费、绝不与通用现金混池，在新鲜柜台观测体现扣除前严禁二次消耗；
   - **通配锁与精确锁互斥规则**：在 `reservations(account_id, credit_compact_id)` 中，若任一在途偿债持账户级通配锁 `credit_compact_id='*'`（柜台不支持指定合约），则**与同账户同 `debt_kind` 下的一切其他通配锁和精确合约锁互斥**（必须等待当前偿债完成柜台入账释放后方可执行下一笔），杜绝柜台按默认顺序重复冲抵同一合约；
   - **特殊非交易报文口径**：`RETURN_STOCK`（M2）为无价格编码（`symbol` 必填、`qty > 0`、`price_e4=None`、`protect_price_e4=None`、`amount_e4=None`），是否支持今仓现券受 `return_stock_allows_today_buy` 控制（默认 `False`）；`DIRECT_REPAY` 仅填正数 `amount_e4`（按 `BrokerCaps.repay_amount_unit_e4` 对齐分或整元），`symbol` 取专用还款代码 `direct_repay_symbol` 或 `None`（不套普通股票 `Symbol` 正则与现货校验），`qty`/`price_e4` 省略；
   - **双阶段释放**：委托终态仅解除未成交余量，**已成交部分的偿债、专款、保证金与授信占用必须等待新鲜柜台合约/资产观测或柜台清算入账确认后方可释放**。

---

## 7. P0–P3 撤单配额队列与守恒分账

### 7.1 防低速死锁、防 P0 饿死 P1 的撤单调度器
Gateway 会话层 `priority` 通道（`northbound/limits.py`）保护不了 `core/risk.py:280` 的**物理账户共享撤单令牌桶**（`cancels_per_sec`，`burst = max(1, int(rate * 2))`；北向所有撤单均为 `CALLER` 源，仅 Gateway 侧运维 `KILL`/`DISCONNECT` 豁免账户桶）。

每个 `AccountActor` 维护单一按配置速率（`0.85 * caps.cancels_per_s`）补充的本地令牌桶（`burst = max(1, int(local_rate * 2))`）：

- **防死锁 + P1 有界服务出队算法**：
  1. **P0 / P1 加权有界轮询（WDRR 3:1，杜绝严格 P0 饿死 P1）**：当 P0 与 P1 队列同时非空时，每连续出队至多 3 笔 P0 后**强制保底服务 1 笔 P1**（确保 P1 在极端强停批次下仍享有 ≥25% 的有界服务速率）；仅当 P0 与 P1 均为空时才出队 P2/P3；
  2. **常速账户（`burst >= 2`）**：设 `reserve_floor = min(burst - 1, max(1, ceil(0.25 * burst)))`（恒满足 `burst - reserve_floor >= 1`）；P0/P1 在 `tokens >= 1` 时消费整令牌，P2/P3 在 P0/P1 空且 `tokens >= reserve_floor + 1` 时消费整令牌；
  3. **超低速账户（`burst == 1`）**：设 `reserve_floor = 0`；在 P0/P1 空且 `tokens >= 1` 时允许 P2/P3 安全消耗该 1 枚整令牌，每次 P3 消耗后强制插入 `p3_yield_interval_ms = ceil(1000 / local_rate)` 礼让窗口供 P0/P1 抢占下一枚整令牌，既不死锁也不饿死减险撤单。

| 优先级 | 栅栏 | 类别 | `FROZEN`（新单门=`CLOSED`）放行条件 | 受 `per-(strategy_id,book_id)` P2/P3 限额 | 公平与退避规则 |
|---|---|---|---|:---:|---|
| **P0** | C1 | `EMERGENCY_KILL`（强停 / 账户级应急清挂单） | **允许**（仅需已认证会话 `require_live=False`，不卡 `LIVE`/`READY`） | 豁免 | 与 P1 按 3:1 WDRR 抢占；遇 `E_RISK_CANCEL_RATE` 稳定键抖动退避重发 |
| **P1** | C1 | `RISK_REDUCE`（保证金/止损减险、策略停机/切换代次、**目标 TTL 到期清理、L3 断线及旧目标被替换后的余量清理**） | **允许**（仅需已认证会话 `require_live=False`，不卡 `LIVE`/`READY`） | 豁免 | 享 ≥25% 有界保底服务，确保 `FROZEN` 期间清理不被 P0 无限饿死 |
| **P2** | C2 | `ALGO_SLOT_CANCEL`（**仅限**算法换槽 / 切片过期清理，如 `TwapFixed` 换槽清残量） | **仅在 `LIVE + 账户 READY` 时允许**（不卡新单门 `OPEN`；非 `LIVE`/`READY` 仅许 P0/P1 走 C1） | **是** | 受 `(strategy_id, book_id)` 撤单上限约束，FIFO |
| **P3** | C2 | `ALGO_REPRICE`（`LimitWithChase` 追价优化撤单） | **禁止**（必须 `LIVE + 账户 READY + 新单门 OPEN`） | **是** | 仅 P0–P2 空时按 `(strategy_id, book_id)` DRR 公平轮询 |

- **`per-(strategy_id, book_id)` P2/P3 限额与 `oms.py:904-958` 稳定键重发纪律**：
  - `max_cancels_per_min`（按静态分片或原子表跨账户生效）仅限制 P2/P3；在途未决撤单计入并发上限；
  - 依据 `core/oms.py:904-958`：`E_RISK_CANCEL_RATE`（`:926`）在写入 `cancel_requests` 前抛出，属于可重试 `NotSent`（已同步列入 `04` §4.1 白名单）；遇该错或断连前未入队时，**沿用同一稳定 `cancel_key` 退避重发（不重复扣除 book P2/P3 新撤单配额，但消耗账户物理出队令牌防风暴）**；同键若已落单则 `:904` 幂等查找先于限流与终态检查直接返回当前状态；
  - 仅在收到明确 `CancelState.FAILED` 后按规程递增 `attempt_no` 生成新 `cancel_key` 并扣减一次 book P2/P3 配额；`CancelState.DEFERRED`/`ACCEPTED` 均属合法在途态，必须等待委托终态与成交明细齐全；**自动恢复路径禁用 `cancel_all`**。

### 7.2 守恒分账与费用超分账规则（对齐 `02` §2.2）
- **M1 硬规则**：单 `(strategy_id, book_id)` 独立委托（无共享子单），1 笔外部 `TradeFact` 100% 归属该 `(strategy_id, book_id, generation, target_id)`，零分账歧义。
- **M2 共享子单模式（仅限完整 `merge_key` 一致且显式允许合并）**：
  - 切片落库时在 `slice_allocations` 写死不可变 `max_qty_i`（满足 `∑ max_qty_i == slice.qty`）；
  - 每笔新 `TradeFact(qty, amount_e4, commission_obs_e4)` 到达时，按各腿**剩余可分额度** $r_i = \text{max\_qty}_i - \text{allocated\_qty}_i$ 计算数量份额：
    $$q_i = \left\lfloor \frac{\text{fill.qty} \cdot r_i}{\sum_j r_j} \right\rfloor$$
    余股 $\text{fill.qty} - \sum q_i$ 按余数降序（同余数按 `(strategy_id, book_id)` 字典序）逐股分配，保证 $\forall i, q_i \le r_i$；
  - **金额与费用唯一守恒分账口径（对齐 `02` §2.2，杜绝双口径）**：成交金额、`commission_obs_e4`（非空时）以及盘后 `fee_settled_e4` 均**唯一按各成交腿（$q_i > 0$）的成交金额占比（无成交额拆分前按 $q_i / \text{fill.qty}$ 算得腿成交额后，费用严格按腿成交额占比）向下取整，整数 `e4` 尾差统一用最大余数法分配（同余数按 `(strategy_id, book_id)` 字典序打破平局）**，严格守恒：
    $$\sum_i q_i = \text{fill.qty},\quad \sum_i \text{amt}_i = \text{fill.amount\_e4},\quad \sum_i \text{fee}_i = \text{fill.fee},\quad (q_i = 0 \Rightarrow \text{amt}_i = \text{fee}_i = 0)$$
  - **数量超分账与费用超预算处理**：
    - 数量超额（累计成交超出切片委托量）：拒绝溢出写入，超额部分记 `external_anomaly_audit(kind='OVER_ALLOC')` 并立即冻结账户（`FROZEN`）；
    - 费用超预算：统一执行 §6.1 的 `FEE_OVERFLOW` 止损规则（如实入账、冻结该 book 新开仓、待人工核销或追加预算）；
  - **共享子单撤单规则**：任一 book 断线、到期或撤回目标时，**不得改写飞行中分账**；唯一路径为「整单撤单 → 等终态并按真实成交守恒分账 → 对仍有效 book 重算差量发新单」。

---

## 8. `qp_exec.admin` 管理面隔离、L3 托管与受控操作边界

依据 `01` §2 R7（`qp_exec.app → link | admin → router → actor`），L2 管理面仅作为本机受限控制与只读观测入口，严禁破坏 Actor 单写者与热路径零让出约束。

### 8.1 只读快照与热路径零阻塞（M1/M2 共用）
- **统一权威只读接口 `AdminReadPort`（7 组只读快照与按角色裁剪，对齐 `02` §6.6）**：在既有 `LedgerReadPort`（`account_gates`、`book_ledger`、`open_intents`）基础上，L2 管理端点统一通过 `AdminReadPort` 提供 7 组只读接口：① `runtime_info`（执行域、`boot_seq`/`l2_boot_id`、`l2_state`、`loop_lag_ms`、收件箱积压、`BrokerPort` 会话、`caps` 与停机状态）；② `strategy_sessions`（子进程 PID/OS 身份、代次、`conn_gen` 实时内存租约、心跳、`blocked[]` 与 `SWITCHING` 进度）；③ `barriers`（`resync_barriers` 含 `barrier_id`/`state_ver`、`stream_watermarks` 与 `replay_done_marks` 4 项 `trusted_origin` 谓词诊断）；④ `baselines`（`manual_baselines`、`ledger_opening_baselines`、未核销 `external_anomaly_audit`、`admin_ops` 审计尾部及 M2 `admin_requests`）；⑤ `ledger_detail`（子账本、预占、`UNALLOCATED`、跨账户方向锁）；⑥ `risk_and_queues`（四级暂停含 `pause_id`/`pause_ver`/`kind`、`FEE_OVERFLOW` 锁、book 执行策略、配额、P0–P3 撤单桶与未决撤单，**不含 `admin_requests`**）；⑦ `watch_events`（有界 LO 合并推送流）。所有响应严格按 `02` §6.6 裁剪表按角色裁剪：`monitor`（`S3-freeze`）仅读 `LedgerReadPort` 与白名单只读指标子集（不混用 `viewer`）；`viewer`（`S3-read`）只读脱敏视图；`operator`（`S3-web`，M2）与 `admin`（`S3-admin`）按权限读取并受白名单字段脱敏约束。
- **热路径隔离与防反压铁律**：
  - Actor 每次事务提交后发布不可变内存快照供管理面读取；重历史明细查询在独立 SQLite WAL 只读连接（`mode=ro` + `PRAGMA query_only=ON`，有界超时）中执行，**严禁在 Actor 热下单循环内执行全表查询**；
  - `watch_events` 按主题采用有界队列与 LO 最新值合并；**慢消费者直接断开观测连接，严禁反压 Actor 或拖慢 P0/P1 撤单与恢复路径**；
  - **严禁任何外部进程（含 `qp-monitor` 与 M2 `qp-web`）直接打开 `exec.db`/WAL 或 `seq_store`**。

### 8.2 L3 策略子进程唯一托管、原生 SCM 停机门控与热切代
- **L2 为 L3 唯一合法父进程**：M1 默认形态下，L3 策略子进程由 L2 托管——**Windows（M1 首期，兼容家庭版）**由 L2 直接以 **PSF 签名基础 `python.exe -I -S` + bootstrap**（显式禁用系统 `site`，对齐 `01` §6.3）派生至 **Job Object（`KILL_ON_JOB_CLOSE`）+ 无网络能力 `AppContainer`**（经一次性 Win32 `CreateNamedPipeW` 通信，规避 venv 重定向器导致的 `1053/1063` 及 `GetNamedPipeClientProcessId` PID 核对错位）；**POSIX 对等**为 socketpair + `pass_fds` + 独立策略 UID/`PrivateNetwork=yes`。顶层常驻服务由 **Windows 原生 SCM + 平台内置 `ctypes` 服务宿主（`qp_cli.winsvc`，直连 `advapi32.dll`）+ PSF 签名基础 `python.exe -I -S` + bootstrap**（POSIX 对等为 `systemd`）托管，**严禁引入第三方服务包装器或外部守护二进制，也严禁外部监督器或 Web UI 并行派生、杀死或重启 L3 子进程**。
- **SCM 停机硬门控（`shutdown_prepare` + 原票据 Actor 二次复核）**：停机准备统一由 `admin` 调用唯一指令 `shutdown_prepare` 落盘 `pauses(kind='SHUTDOWN')` 与一次性 `stop_intents` 票据；L2 在完成 `04` §6.3 强停 4 步收敛并进入 `DRAINED` 状态前**不向 SCM 声明 `SERVICE_ACCEPT_STOP`**。SCM 回调入队 `STOP` 时必须附带不可变原票据快照，Actor 串行路径核对原票据与当前持久态 `(boot_seq, scope_key, drain_ver, stop_intent_id)` 完全一致且严格未超期（`now_us < expires_us`，**严禁借用后来的新资格**；期间有新成交/换会话/并发 `resume` 即撤销旧票据并拒绝 `STOP` 退回收敛），复核通过后同事务消费票据并持久化锁定 `STOPPING` 关闭态（禁止并发 `resume` 与过期请求），再进入 `STOP_PENDING`（详述见 `04` §6.3）。
- **热切代（`deploy → switch`）串行收敛与 CAS 版本校验**：同一策略的代次切换由 L2 串行编排（`02` §7.5）：M2 经 `qp-admin/1`（含 `qp-web`）发起 `strat_switch` 时必须携带预期前置版本 **`(boot_seq, active_generation, book_ver)`**，由 Actor 在串行路径执行状态转移前做原子 CAS 比对，任一项不匹配即拒返 `E_STALE`（防双客户端并发切代或旧标签页陈旧写入，纳入 G4 对抗测试）。比对通过后依次执行：结束旧会话并关闭旧 `conn_gen` → 旧目标全转 `ABORTED{FENCED}` → 按策略发 P1 撤回全部挂单 → **等待全部挂单进入 `BROKER` 实证终态且迟到成交全部入账、无 `UNKNOWN`** → 同事务提交 `active_generation = G+1`、`book_versions.(last_target_id = 0, active_target_id = NULL, book_ver += 1)` → 派生新代次子进程提交 `FULL` 目标。收敛超时或出现 `UNKNOWN` 时保持 `SWITCHING` / 关门态并告警，**严禁跳过终态核验强行激活新代次**。

### 8.3 受控关门与开门操作分级
- **写操作强制先鉴权与 M1 审计落库**：M1 首个支持写操作的 Schema（`user_version = 1`）即强制存在 `04` §2.5 `admin_ops` 表；所有写操作重放必须**先通过双因子鉴权**，再以联合幂等键 `(principal, role, action, scope_key, op_id)` + `params_sha256` 查重（联合键之外的同 `op_id` 视为独立操作，绝不命中原 ACK 或跨身份重放）。
- **关门类操作**（`pause`、`freeze`、`withdraw`、`shutdown_prepare`）：写前落盘并在同一事务写入 `admin_ops` 审计；暂停命令严格按 `02` §6.6 写作 `qp admin pause --scope <GLOBAL|ACCOUNT|STRATEGY|BOOK> [--target <id>] [--cancel-open]`（`GLOBAL` 不带 `--target`，`BOOK` 用 `--target <strategy_id>:<book>`，缺失/多余/非法组合直接拒收；CLI 解析为持久层冒号规范键 `scope_key`: `GLOBAL` / `ACCOUNT:<acc>` / `STRATEGY:<id>` / `BOOK:<id>:<book>`），若携带 `--cancel-open` 须走 P0/P1 逐单稳定 `cancel_key` 撤本身份挂单（**禁用 `cancel_all`**）。
- **开门类操作彻底划分**：
  - **`RESUME`（`resume`：仅解除精确版本暂停）**：只解除绑定精确 `(pause_id, pause_ver)` 的 `pauses` 记录，**绝不抬高账户水位、不写 `manual_baselines`，也不绕过未闭 `resync_barriers`、`UNKNOWN` 或 `FEE_OVERFLOW` 冻结**；解除 `kind='SHUTDOWN'` 暂停须附强停核验 `admin_ops` 引用；
  - **`BARRIER_CLOSE`（仅账户级） / `UNFREEZE`（仅单标的）**：强制通过 `--barrier-id <id>` 绑定精确 `barrier_id` 与 `barrier_state_ver`（同范围多屏障严禁隐式任选），并附主机 CLI 本机受控导入的可信柜台证据（`--evidence <file>`，不经浏览器上传或 URL 抓取），通过 `04` §5.2 的 5 项原子重验并同事务写入 `manual_baselines`（仅账户级 `BARRIER_CLOSE` 更新账户水位，单标的 `UNFREEZE` 写 `covered_seq=NULL` 绝不抬账户水位）；M2 `qp-web`（`operator`）仅可提交限时单次 `open_request` 至 `admin_requests(PENDING_APPROVAL)`，须由主机 `S3-admin` CLI 两步批准且 Actor 同事务 CAS 核验 `boot_seq`、`pause_id/pause_ver` 或 `barrier_state_ver` 未变，绝不由浏览器单步开门。
