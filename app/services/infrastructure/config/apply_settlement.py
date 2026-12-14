"""Gateway 与 Workspace 共用的配置 apply claim 和提交结算。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from app.services.infrastructure.config.state import (
    ConfigActiveSnapshotRecord,
    ConfigApplyClaimRecord,
    ConfigApplyJournalRecord,
    ConfigConflictError,
    ConfigLifecycleState,
)


class _ConfigApplyStore(Protocol):
    def begin_config_apply(
        self,
        *,
        config_domain: str,
        candidate_id: str,
        attempt_id: str,
        apply_id: str,
        owner: str,
        base_active_revision: int | None,
        target_generation: str | None,
        pending_revision: int,
        source_baseline: dict[str, object],
        active_baseline: dict[str, object],
        expected_candidate_state: ConfigLifecycleState = "candidate_validated",
        registry_revision: int | None = None,
        lease_seconds: float = 30,
    ) -> ConfigApplyClaimRecord: ...

    def get_config_apply_claim(
        self, *, config_domain: str,
    ) -> ConfigApplyClaimRecord | None: ...

    def renew_config_apply_claim(
        self,
        *,
        config_domain: str,
        apply_id: str,
        fencing_token: str,
        lease_seconds: float = 30,
    ) -> ConfigApplyClaimRecord: ...

    def release_config_apply_claim(
        self, *, config_domain: str, apply_id: str, fencing_token: str,
    ) -> None: ...

    def append_config_apply_side_effect(
        self, *, apply_id: str, side_effect: dict[str, object],
    ) -> ConfigApplyJournalRecord: ...

    def get_config_apply_journal(
        self, *, apply_id: str,
    ) -> ConfigApplyJournalRecord | None: ...

    def get_active_config_snapshot(
        self, config_domain: str,
    ) -> ConfigActiveSnapshotRecord | None: ...


@dataclass(frozen=True, slots=True)
class ConfigApplyIdentity:
    config_domain: str
    candidate_id: str
    attempt_id: str
    apply_id: str
    owner: str


class ConfigApplyOutcomeUnknown(RuntimeError):
    """权威提交结果仍无法从 active receipt 与 journal 核实时返回。"""

    def __init__(self, identity: ConfigApplyIdentity) -> None:
        self.identity = identity
        super().__init__(
            "配置 apply 提交结果尚无法核实: "
            f"domain={identity.config_domain}, candidate_id={identity.candidate_id}, "
            f"attempt_id={identity.attempt_id}, apply_id={identity.apply_id}"
        )


class ConfigApplySettlement:
    """持有一次配置 apply 的 claim，并按原持久回执结算提交结果。"""

    _PENDING = "pending"
    _COMMITTED = "committed"
    _UNKNOWN = "unknown"

    def __init__(
        self,
        store: _ConfigApplyStore,
        claim: ConfigApplyClaimRecord,
        *,
        lease_seconds: float = 30,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("配置 apply lease 必须大于 0 秒")
        self._store = store
        self.claim = claim
        self.identity = ConfigApplyIdentity(
            config_domain=claim.config_domain,
            candidate_id=claim.candidate_id,
            attempt_id=claim.attempt_id,
            apply_id=claim.apply_id,
            owner=claim.owner,
        )
        self._lease_seconds = lease_seconds
        self._renewal_stop = asyncio.Event()
        self._renewal_task: asyncio.Task[None] | None = None
        self._outcome: Literal["pending", "committed", "unknown"] = self._PENDING
        self._settlement_errors: list[BaseException] = []
        self._released = False

    @classmethod
    def begin(
        cls,
        store: _ConfigApplyStore,
        *,
        config_domain: str,
        candidate_id: str,
        attempt_id: str,
        apply_id: str,
        owner: str,
        base_active_revision: int | None,
        target_generation: str | None,
        pending_revision: int,
        source_baseline: dict[str, object],
        active_baseline: dict[str, object],
        expected_candidate_state: ConfigLifecycleState = "candidate_validated",
        registry_revision: int | None = None,
        lease_seconds: float = 30,
    ) -> ConfigApplySettlement:
        claim = store.begin_config_apply(
            config_domain=config_domain,
            candidate_id=candidate_id,
            attempt_id=attempt_id,
            apply_id=apply_id,
            owner=owner,
            base_active_revision=base_active_revision,
            target_generation=target_generation,
            pending_revision=pending_revision,
            source_baseline=source_baseline,
            active_baseline=active_baseline,
            expected_candidate_state=expected_candidate_state,
            registry_revision=registry_revision,
            lease_seconds=lease_seconds,
        )
        return cls(store, claim, lease_seconds=lease_seconds)

    @classmethod
    def adopt(
        cls,
        store: _ConfigApplyStore,
        claim: ConfigApplyClaimRecord,
        *,
        lease_seconds: float = 30,
    ) -> ConfigApplySettlement:
        """接管原受控重启 owner 已创建的同一 claim，不补造新身份。"""

        return cls(store, claim, lease_seconds=lease_seconds)

    @property
    def committed(self) -> bool:
        return self._outcome == self._COMMITTED

    @property
    def outcome_unknown(self) -> bool:
        return self._outcome == self._UNKNOWN

    def start_renewal(self) -> None:
        if self._renewal_task is not None:
            raise RuntimeError("配置 apply claim 续租任务不能重复启动")
        self._renewal_task = asyncio.create_task(
            self._renew_claim(),
            name=(
                f"config-apply-renew:{self.identity.config_domain}:"
                f"{self.identity.apply_id}"
            ),
        )

    async def _renew_claim(self) -> None:
        interval = self._lease_seconds / 3
        while True:
            try:
                await asyncio.wait_for(self._renewal_stop.wait(), timeout=interval)
            except TimeoutError:
                await asyncio.to_thread(
                    self._store.renew_config_apply_claim,
                    config_domain=self.identity.config_domain,
                    apply_id=self.identity.apply_id,
                    fencing_token=self.claim.fencing_token,
                    lease_seconds=self._lease_seconds,
                )
            else:
                return

    def _require_original_claim(self) -> ConfigApplyClaimRecord:
        current = self._store.get_config_apply_claim(
            config_domain=self.identity.config_domain
        )
        if (
            current is None
            or current.config_domain != self.claim.config_domain
            or current.candidate_id != self.claim.candidate_id
            or current.attempt_id != self.claim.attempt_id
            or current.apply_id != self.claim.apply_id
            or current.owner != self.claim.owner
            or current.fencing_token != self.claim.fencing_token
        ):
            raise ConfigConflictError(
                "配置 apply claim 已失效或身份不匹配: "
                f"domain={self.identity.config_domain}, "
                f"candidate_id={self.identity.candidate_id}, "
                f"attempt_id={self.identity.attempt_id}, "
                f"apply_id={self.identity.apply_id}"
            )
        return current

    def assert_claim_identity(self) -> None:
        """只允许原 claim owner 结算自身失败，不授予提交或外部补偿权。"""

        self._require_original_claim()

    def assert_apply_authority(self) -> None:
        renewal = self._renewal_task
        if renewal is not None and renewal.done() and not renewal.cancelled():
            renewal_error = renewal.exception()
            if renewal_error is not None:
                raise RuntimeError(
                    "配置 apply claim 续租失败，禁止继续提交或发布"
                ) from renewal_error
        current = self._require_original_claim()
        if current.lease_expires_at <= datetime.now(UTC):
            raise ConfigConflictError(
                "配置 apply claim 已失效或身份不匹配: "
                f"domain={self.identity.config_domain}, "
                f"candidate_id={self.identity.candidate_id}, "
                f"attempt_id={self.identity.attempt_id}, "
                f"apply_id={self.identity.apply_id}"
            )

    def record_side_effect(self, side_effect: dict[str, object]) -> None:
        self.assert_apply_authority()
        self._store.append_config_apply_side_effect(
            apply_id=self.identity.apply_id,
            side_effect=side_effect,
        )

    def commit_promotion(
        self,
        operation: Callable[[], ConfigActiveSnapshotRecord],
    ) -> ConfigActiveSnapshotRecord:
        """执行权威 promotion；确认丢失时只沿原 receipt/journal 对账。"""

        if self._outcome != self._PENDING:
            raise RuntimeError(
                f"配置 apply 已结算，不能重复提交: outcome={self._outcome}"
            )
        # fencing 在调用权威提交前失败时，提交尚未发生；不能把后续读回故障
        # 误报成结果未知，也不能因此保留本 owner 已明确失效的 claim。
        self.assert_apply_authority()
        try:
            active = operation()
            self._assert_active_receipt(active)
        except BaseException as error:
            try:
                active = self._reconcile_committed_receipt()
            except BaseException as reconciliation_error:  # noqa: BLE001 - 对账失败必须与原提交异常一并保留。
                self._outcome = self._UNKNOWN
                unknown = ConfigApplyOutcomeUnknown(self.identity)
                raise unknown from BaseExceptionGroup(
                    "配置 apply 原提交异常且权威结果对账失败",
                    [error, reconciliation_error],
                )
            if active is None:
                raise
            self._outcome = self._COMMITTED
            self._settlement_errors.append(error)
            return active
        self._outcome = self._COMMITTED
        return active

    def _assert_active_receipt(self, active: ConfigActiveSnapshotRecord) -> None:
        if (
            active.config_domain != self.identity.config_domain
            or active.candidate_id != self.identity.candidate_id
            or active.promoted_apply_id != self.identity.apply_id
        ):
            raise ConfigConflictError(
                "配置 apply promotion 回执身份不匹配: "
                f"domain={self.identity.config_domain}, "
                f"candidate_id={self.identity.candidate_id}, "
                f"apply_id={self.identity.apply_id}"
            )

    def _reconcile_committed_receipt(
        self,
    ) -> ConfigActiveSnapshotRecord | None:
        journal = self._store.get_config_apply_journal(
            apply_id=self.identity.apply_id
        )
        if journal is None:
            raise ConfigConflictError(
                f"配置 apply 对账缺少 journal: apply_id={self.identity.apply_id}"
            )
        if (
            journal.config_domain != self.identity.config_domain
            or journal.candidate_id != self.identity.candidate_id
            or journal.attempt_id != self.identity.attempt_id
            or journal.apply_id != self.identity.apply_id
            or journal.owner != self.identity.owner
        ):
            raise ConfigConflictError(
                f"配置 apply journal 身份不匹配: apply_id={self.identity.apply_id}"
            )
        active = self._store.get_active_config_snapshot(
            self.identity.config_domain
        )
        active_matches = bool(
            active is not None
            and active.config_domain == self.identity.config_domain
            and active.candidate_id == self.identity.candidate_id
            and active.promoted_apply_id == self.identity.apply_id
        )
        if journal.state == "committed" and active_matches:
            return active
        if journal.state == "committed" or active_matches:
            raise ConfigConflictError(
                "配置 apply 的 active receipt 与 journal 提交事实不一致: "
                f"apply_id={self.identity.apply_id}"
            )
        return None

    def record_settlement_error(self, error: BaseException) -> None:
        """登记通知、退役或资源释放错误；不改写已确定的提交事实。"""

        self._settlement_errors.append(error)

    async def close(self, active_error: BaseException | None = None) -> None:
        errors = await self._stop_renewal()
        errors.extend(self._settlement_errors)
        if not self.outcome_unknown and not self._released:
            try:
                self._store.release_config_apply_claim(
                    config_domain=self.identity.config_domain,
                    apply_id=self.identity.apply_id,
                    fencing_token=self.claim.fencing_token,
                )
            except BaseException as release_error:  # noqa: BLE001 - 释放错误必须与主结果并列返回。
                errors.append(release_error)
            else:
                self._released = True
        self._raise_close_errors(active_error, errors)

    def close_sync(self, active_error: BaseException | None = None) -> None:
        if self._renewal_task is not None:
            raise RuntimeError("同步配置 apply 结算不能持有异步续租任务")
        errors = list(self._settlement_errors)
        if not self.outcome_unknown and not self._released:
            try:
                self._store.release_config_apply_claim(
                    config_domain=self.identity.config_domain,
                    apply_id=self.identity.apply_id,
                    fencing_token=self.claim.fencing_token,
                )
            except BaseException as release_error:  # noqa: BLE001
                errors.append(release_error)
            else:
                self._released = True
        self._raise_close_errors(active_error, errors)

    async def _stop_renewal(self) -> list[BaseException]:
        task = self._renewal_task
        if task is None:
            return []
        self._renewal_stop.set()
        outcome, = await asyncio.gather(task, return_exceptions=True)
        self._renewal_task = None
        if isinstance(outcome, BaseException):
            return [outcome]
        return []

    @staticmethod
    def _raise_close_errors(
        active_error: BaseException | None,
        errors: list[BaseException],
    ) -> None:
        if active_error is None and not errors:
            return
        if active_error is None and len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup(
                "配置 apply 主流程与结算存在失败",
                ([active_error] if active_error is not None else []) + errors,
            ) from None
