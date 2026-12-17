"""Platform domain enumerations (doc/02 §3.1; StrEnum values equal uppercase names)."""

from __future__ import annotations

from enum import StrEnum
from typing import Final, Literal


class AccountType(StrEnum):
    STOCK = "STOCK"
    CREDIT = "CREDIT"


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"
    NONE = "NONE"


class OrderBiz(StrEnum):
    BUY = "BUY"
    SELL = "SELL"
    COLLATERAL_BUY = "COLLATERAL_BUY"
    COLLATERAL_SELL = "COLLATERAL_SELL"
    MARGIN_BUY = "MARGIN_BUY"
    SHORT_SELL = "SHORT_SELL"
    SELL_TO_REPAY = "SELL_TO_REPAY"
    BUY_TO_RETURN = "BUY_TO_RETURN"
    RETURN_STOCK = "RETURN_STOCK"
    DIRECT_REPAY = "DIRECT_REPAY"


class RiskClass(StrEnum):
    OPEN_LONG = "OPEN_LONG"
    OPEN_SHORT = "OPEN_SHORT"
    REDUCE = "REDUCE"
    NON_TRADE = "NON_TRADE"


class PriceType(StrEnum):
    LIMIT = "LIMIT"
    LATEST = "LATEST"
    SH_BEST5_IOC = "SH_BEST5_IOC"
    SH_BEST5_TO_LIMIT = "SH_BEST5_TO_LIMIT"
    COUNTER_BEST = "COUNTER_BEST"
    OWN_BEST = "OWN_BEST"
    SZ_IOC = "SZ_IOC"
    SZ_BEST5_IOC = "SZ_BEST5_IOC"
    SZ_FOK = "SZ_FOK"


class InstrumentClass(StrEnum):
    MAIN = "MAIN"
    STAR = "STAR"
    GEM = "GEM"
    ETF = "ETF"
    CB = "CB"


class OrderState(StrEnum):
    SUBMITTING = "SUBMITTING"
    SUBMITTED = "SUBMITTED"
    ACCEPTED = "ACCEPTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    CANCEL_PENDING = "CANCEL_PENDING"
    UNKNOWN = "UNKNOWN"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL_ORDER_STATES


_TERMINAL_ORDER_STATES: frozenset[OrderState] = frozenset(
    {
        OrderState.FILLED,
        OrderState.CANCELLED,
        OrderState.REJECTED,
        OrderState.EXPIRED,
    }
)


class StateSource(StrEnum):
    GATEWAY = "GATEWAY"
    BROKER = "BROKER"


class CancelState(StrEnum):
    NONE = "NONE"
    DEFERRED = "DEFERRED"
    SENT = "SENT"
    ACCEPTED = "ACCEPTED"
    FAILED = "FAILED"
    DONE = "DONE"


class Readiness(StrEnum):
    OFFLINE = "OFFLINE"
    RECONCILING = "RECONCILING"
    READY = "READY"
    DEGRADED = "DEGRADED"


class BizGroup(StrEnum):
    OPEN_LONG_CASH = "OPEN_LONG_CASH"
    CLOSE_LONG = "CLOSE_LONG"
    OPEN_LONG_MARGIN = "OPEN_LONG_MARGIN"
    CLOSE_LONG_REPAY = "CLOSE_LONG_REPAY"
    OPEN_SHORT = "OPEN_SHORT"
    CLOSE_SHORT = "CLOSE_SHORT"
    RETURN_STOCK = "RETURN_STOCK"
    REPAY_CASH = "REPAY_CASH"


class TargetState(StrEnum):
    ACCEPTED = "ACCEPTED"
    WORKING = "WORKING"
    REJECTED = "REJECTED"
    DONE = "DONE"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"
    WITHDRAWN = "WITHDRAWN"
    ABORTED = "ABORTED"


class AbortReason(StrEnum):
    DISCONNECTED = "DISCONNECTED"
    FENCED = "FENCED"
    PAUSED = "PAUSED"
    EXEC_RESTART = "EXEC_RESTART"


class BlockedReason(StrEnum):
    ACCOUNT_GATE_CLOSED = "ACCOUNT_GATE_CLOSED"
    T1_UNSELLABLE = "T1_UNSELLABLE"
    LIMIT_UP_DOWN = "LIMIT_UP_DOWN"
    QUOTE_STALE = "QUOTE_STALE"
    REF_UNAVAILABLE = "REF_UNAVAILABLE"
    SUSPENDED = "SUSPENDED"
    UNSUPPORTED = "UNSUPPORTED"
    QUOTA = "QUOTA"
    INTERLOCK = "INTERLOCK"


class DispatchState(StrEnum):
    PREPARED = "PREPARED"
    DISPATCHING = "DISPATCHING"
    UNKNOWN = "UNKNOWN"
    ACKED = "ACKED"
    TERMINAL = "TERMINAL"
    ABORTED_BEFORE_SEND = "ABORTED_BEFORE_SEND"


class PauseKind(StrEnum):
    MANUAL = "MANUAL"
    SHUTDOWN = "SHUTDOWN"
    EMERGENCY = "EMERGENCY"


class BarrierState(StrEnum):
    """Recognised resync_barriers.state values. Views keep the wire field as ShortStr; unknown strings count as open."""

    OPEN = "OPEN"
    SCANNED_1 = "SCANNED_1"
    SCANNED_STABLE = "SCANNED_STABLE"
    VIEW_CHECKED = "VIEW_CHECKED"
    VERIFIED = "VERIFIED"
    MANUAL_HOLD = "MANUAL_HOLD"
    FAILED = "FAILED"


class ExecLifecycleState(StrEnum):
    RUNNING = "RUNNING"
    DRAINING = "DRAINING"
    STOPPING = "STOPPING"
    STOPPED_CLEAN = "STOPPED_CLEAN"


class ExecState(StrEnum):
    RECOVERING = "RECOVERING"
    READY = "READY"
    PAUSED = "PAUSED"


class HostState(StrEnum):
    WARMING = "WARMING"
    READY = "READY"
    DEGRADED = "DEGRADED"


class ControlOp(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"
    TERMINATE = "terminate"


class FreezeReason(StrEnum):
    EXTERNAL_DIFF = "EXTERNAL_DIFF"
    FORCED_LIQUIDATION = "FORCED_LIQUIDATION"
    SELLABLE_ENCROACHED = "SELLABLE_ENCROACHED"
    UNEXPLAINED_DEBT = "UNEXPLAINED_DEBT"
    WATCHDOG = "WATCHDOG"
    OPERATOR = "OPERATOR"


AlgoName = Literal["DirectLimit", "TwapFixed", "LimitWithChase"]
PriceAnchor = Literal["LIMIT", "OWN_BEST", "COUNTER_BEST"]
Urgency = Literal["LOW", "NORMAL", "HIGH"]
PriceGuardMode = Literal["CLAMP", "WAIT"]
DataKind = Literal["QUOTE", "BAR", "TICK"]
Derivation = Literal["NATIVE", "AGGREGATED", "STORE"]
ObsState = Literal["DISABLED", "UNOBSERVED", "OK", "STALE"]
DesiredState = Literal["STOPPED", "RUNNING"]
ProcState = Literal["ABSENT", "STARTING", "LIVE", "STOPPING", "EXITED", "CRASHED", "SWITCHING"]
LongOpState = Literal["ACCEPTED", "RUNNING", "SUCCEEDED", "FAILED", "TIMED_OUT", "INTERRUPTED"]
GenerationState = Literal["REGISTERED", "ACTIVE", "RETIRED"]

# Market data periods and price adjustment (ARCH-DATA §2). The seven bar periods are the whole vocabulary for
# window triggers, live aggregation and history; weekly/monthly bars and ticks stay on the NONE-only passthrough.
BarPeriod = Literal["1m", "5m", "15m", "30m", "60m", "120m", "1d"]
# One-to-one with QMT `DividendType` (none/front/back/front_ratio/back_ratio) and the TickFlow SDK `AdjustType`.
AdjustMode = Literal["NONE", "FRONT", "BACK", "FRONT_RATIO", "BACK_RATIO"]
# Hard ceiling for M1: a read is served only for `adjust_mode in (caps.supported_adjust_modes & M1_ADJUST_MODES)`.
M1_ADJUST_MODES: Final[frozenset[AdjustMode]] = frozenset({"NONE", "FRONT_RATIO"})
# Structured market-data read errors shared by qp-data, the simulated feed and strategy hosts.
DataErrorCode = Literal[
    "E_ADJUST_UNSUPPORTED",
    "E_ADJUST_RANGE",
    "E_BAD_DATA",
    "E_SNAPSHOT_EXPIRED",
    "E_HISTORY_UNAVAILABLE",
    "E_HISTORY_CONFLICT",
    "E_HISTORY_UNPROVABLE",
    "E_UNSUPPORTED",
    "E_CAPACITY",
    "E_CALENDAR",
]
