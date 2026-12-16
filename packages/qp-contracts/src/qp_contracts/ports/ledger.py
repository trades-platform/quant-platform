"""LedgerReadPort and CtlReadPort protocols (doc/02 §9.2)."""

from __future__ import annotations

from typing import Literal, Protocol

from qp_contracts.ids import AccountId, BookId, Generation, StrategyId, TargetId
from qp_contracts.model.ctl_views import (
    AccountGateView,
    ActivityPage,
    AuditTailPage,
    BarriersView,
    BaselinesView,
    BookLedgerView,
    ConfigBlobView,
    DataSubscribersPage,
    EnvRefsView,
    LedgerDetailView,
    LongOperationsView,
    LongOperationView,
    OpenIntentView,
    PlatformConfigView,
    RiskQueuesView,
    RuntimeInfoView,
    StrategyCatalogView,
    StrategyGenerationsPage,
    StrategySessionsView,
    TargetDetailView,
)


class LedgerReadPort(Protocol):
    async def account_gates(
        self,
        *,
        account_id: AccountId | None = None,
    ) -> tuple[AccountGateView, ...]: ...

    async def book_ledger(self, *, account_id: AccountId) -> BookLedgerView: ...

    async def open_intents(self, *, account_id: AccountId) -> tuple[OpenIntentView, ...]: ...


class CtlReadPort(LedgerReadPort, Protocol):
    """Full single-view read port backing qp-ctl/1 (immutable snapshots + RO WAL queries)."""

    async def runtime_info(self) -> RuntimeInfoView: ...

    async def strategy_sessions(self) -> StrategySessionsView: ...

    async def barriers(self) -> BarriersView: ...

    async def baselines(self) -> BaselinesView: ...

    async def ledger_detail(self, *, strategy_id: StrategyId | None = None) -> LedgerDetailView: ...

    async def risk_and_queues(self) -> RiskQueuesView: ...

    async def strategy_catalog(self, *, strategy_id: StrategyId | None = None) -> StrategyCatalogView: ...

    async def strategy_generations(
        self,
        *,
        strategy_id: StrategyId,
        before: Generation | None = None,
        limit: int = 50,
    ) -> StrategyGenerationsPage: ...

    async def config_blob(
        self,
        *,
        kind: Literal["PARAMS", "BOOK_CONFIG"],
        sha256: str,
    ) -> ConfigBlobView: ...

    async def platform_config(self) -> PlatformConfigView: ...

    async def target_detail(
        self,
        *,
        strategy_id: StrategyId,
        book: BookId,
        generation: Generation,
        target_id: TargetId,
    ) -> TargetDetailView: ...

    async def activity(
        self,
        *,
        kind: Literal["targets", "orders", "trades"],
        account_id: AccountId | None = None,
        strategy_id: StrategyId | None = None,
        before: int | None = None,
        limit: int = 200,
    ) -> ActivityPage: ...

    async def audit_tail(
        self,
        *,
        scope: str | None = None,
        before: int | None = None,
        limit: int = 200,
    ) -> AuditTailPage: ...

    async def data_subscribers(
        self,
        *,
        after: str | None = None,
        limit: int = 100,
    ) -> DataSubscribersPage: ...

    async def operation(
        self,
        *,
        operation_id: str | None = None,
        request_key: str | None = None,
    ) -> LongOperationView: ...

    async def operations(self, *, active_only: bool = False) -> LongOperationsView: ...

    async def env_refs(self, *, env_id: str | None = None) -> EnvRefsView: ...
