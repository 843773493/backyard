from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.infrastructure.config.apply_settlement import (
    ConfigApplyOutcomeUnknown,
    ConfigApplySettlement,
)
from app.services.infrastructure.config.pending_restart import (
    PendingRestartCoordinator,
)
from app.services.infrastructure.config.state import (
    ConfigActiveSnapshotRecord,
    ConfigApplyClaimRecord,
    ConfigApplyJournalRecord,
    ConfigConflictError,
    ConfigLifecycleState,
)


class _Store:
    def __init__(self) -> None:
        self.claim: ConfigApplyClaimRecord | None = None
        self.active: ConfigActiveSnapshotRecord | None = None
        self.journal: ConfigApplyJournalRecord | None = None
        self.renewed = threading.Event()
        self.fail_readback: BaseException | None = None
        self.fail_release: BaseException | None = None
        self.journal_reads = 0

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
    ) -> ConfigApplyClaimRecord:
        del expected_candidate_state, registry_revision
        now = datetime.now(UTC)
        self.claim = ConfigApplyClaimRecord(
            config_domain=config_domain,
            candidate_id=candidate_id,
            attempt_id=attempt_id,
            apply_id=apply_id,
            owner=owner,
            base_active_revision=base_active_revision,
            target_generation=target_generation,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
            fencing_token="fence-original",
            updated_at=now,
        )
        self.journal = ConfigApplyJournalRecord(
            config_domain=config_domain,
            apply_id=apply_id,
            candidate_id=candidate_id,
            attempt_id=attempt_id,
            owner=owner,
            base_active_revision=base_active_revision,
            pending_revision=pending_revision,
            source_baseline=source_baseline,
            active_baseline=active_baseline,
            registry_revision=None,
            side_effects=(),
            state="applying",
            last_error=None,
            created_at=now,
            updated_at=now,
        )
        return self.claim

    def get_config_apply_claim(
        self, *, config_domain: str,
    ) -> ConfigApplyClaimRecord | None:
        assert config_domain == "workspace"
        return self.claim

    def renew_config_apply_claim(
        self,
        *,
        config_domain: str,
        apply_id: str,
        fencing_token: str,
        lease_seconds: float = 30,
    ) -> ConfigApplyClaimRecord:
        claim = self.claim
        if (
            claim is None
            or claim.config_domain != config_domain
            or claim.apply_id != apply_id
            or claim.fencing_token != fencing_token
        ):
            raise ConfigConflictError("测试 claim 已换代")
        now = datetime.now(UTC)
        self.claim = replace(
            claim,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
            updated_at=now,
        )
        self.renewed.set()
        return self.claim

    def release_config_apply_claim(
        self, *, config_domain: str, apply_id: str, fencing_token: str,
    ) -> None:
        if self.fail_release is not None:
            raise self.fail_release
        claim = self.claim
        if (
            claim is None
            or claim.config_domain != config_domain
            or claim.apply_id != apply_id
            or claim.fencing_token != fencing_token
        ):
            raise ConfigConflictError("测试 claim 释放 fencing 失败")
        self.claim = None

    def append_config_apply_side_effect(
        self, *, apply_id: str, side_effect: dict[str, object],
    ) -> ConfigApplyJournalRecord:
        journal = self.journal
        assert journal is not None and journal.apply_id == apply_id
        self.journal = replace(
            journal,
            side_effects=(*journal.side_effects, side_effect),
        )
        return self.journal

    def get_config_apply_journal(
        self, *, apply_id: str,
    ) -> ConfigApplyJournalRecord | None:
        self.journal_reads += 1
        if self.fail_readback is not None:
            raise self.fail_readback
        assert self.journal is None or self.journal.apply_id == apply_id
        return self.journal

    def get_active_config_snapshot(
        self, config_domain: str,
    ) -> ConfigActiveSnapshotRecord | None:
        assert config_domain == "workspace"
        return self.active

    def commit(self) -> ConfigActiveSnapshotRecord:
        claim = self.claim
        journal = self.journal
        assert claim is not None and journal is not None
        now = datetime.now(UTC)
        self.active = ConfigActiveSnapshotRecord(
            config_domain=claim.config_domain,
            active_revision=2,
            candidate_id=claim.candidate_id,
            payload={"config_version": 1},
            source_baseline={},
            source_generation=1,
            layer_revisions={},
            layer_digests={},
            effective_digest="digest-2",
            secret_bindings={},
            schema_version=1,
            promoted_generation=claim.target_generation,
            promoted_apply_id=claim.apply_id,
            promoted_at=now,
        )
        self.journal = replace(journal, state="committed", updated_at=now)
        return self.active


def _settlement(store: _Store, *, lease_seconds: float = 30) -> ConfigApplySettlement:
    return ConfigApplySettlement.begin(
        store,
        config_domain="workspace",
        candidate_id="candidate-1",
        attempt_id="attempt-1",
        apply_id="apply-1",
        owner="workspace-config-service",
        base_active_revision=1,
        target_generation="generation-2",
        pending_revision=2,
        source_baseline={},
        active_baseline={},
        lease_seconds=lease_seconds,
    )


@pytest.mark.asyncio
async def test_claim_owner_renews_checks_identity_records_and_releases() -> None:
    store = _Store()
    settlement = _settlement(store, lease_seconds=0.06)
    settlement.start_renewal()

    assert await asyncio.to_thread(store.renewed.wait, 1)
    settlement.record_side_effect({"resource": "candidate", "action": "prepare"})
    assert store.journal is not None
    assert store.journal.side_effects == (
        {"resource": "candidate", "action": "prepare"},
    )

    await settlement.close()
    assert store.claim is None


def test_commit_confirmation_loss_uses_original_receipt_and_preserves_error() -> None:
    store = _Store()
    settlement = _settlement(store)
    confirmation_error = ConnectionError("提交成功后连接中断")

    def commit_then_disconnect() -> ConfigActiveSnapshotRecord:
        store.commit()
        raise confirmation_error

    receipt = settlement.commit_promotion(commit_then_disconnect)
    assert receipt is store.active
    assert settlement.committed
    with pytest.raises(ConnectionError) as caught:
        settlement.close_sync()
    assert caught.value is confirmation_error
    assert store.claim is None
    assert store.journal is not None and store.journal.state == "committed"


def test_unknown_commit_result_keeps_claim_for_recovery_owner() -> None:
    store = _Store()
    settlement = _settlement(store)
    submit_error = ConnectionError("提交连接中断")
    store.fail_readback = OSError("权威存储暂不可读")

    with pytest.raises(ConfigApplyOutcomeUnknown) as caught:
        settlement.commit_promotion(lambda: (_ for _ in ()).throw(submit_error))
    assert caught.value.identity.apply_id == "apply-1"
    assert isinstance(caught.value.__cause__, BaseExceptionGroup)
    assert settlement.outcome_unknown

    settlement.close_sync()
    assert store.claim is not None


def test_replaced_owner_is_not_released_and_both_errors_are_preserved() -> None:
    store = _Store()
    settlement = _settlement(store)
    original = ConfigConflictError("旧 owner 在提交前失去 claim")
    assert store.claim is not None
    store.claim = replace(
        store.claim,
        attempt_id="attempt-2",
        apply_id="apply-2",
        fencing_token="fence-new",
    )

    with pytest.raises(BaseExceptionGroup) as caught:
        try:
            settlement.commit_promotion(lambda: store.commit())
        except ConfigConflictError as error:
            original = error
            settlement.close_sync(error)
    assert original in caught.value.exceptions
    assert any(
        isinstance(error, ConfigConflictError)
        and "释放 fencing" in str(error)
        for error in caught.value.exceptions
    )
    assert store.claim is not None and store.claim.apply_id == "apply-2"


def test_fence_failure_before_operation_does_not_enter_commit_reconciliation() -> None:
    store = _Store()
    settlement = _settlement(store)
    assert store.claim is not None
    store.claim = replace(
        store.claim,
        attempt_id="attempt-2",
        apply_id="apply-2",
        fencing_token="fence-new",
    )
    store.fail_readback = OSError("提交前不应读取 journal")
    operation_called = False

    def operation() -> ConfigActiveSnapshotRecord:
        nonlocal operation_called
        operation_called = True
        return store.commit()

    with pytest.raises(ConfigConflictError, match="claim 已失效"):
        settlement.commit_promotion(operation)

    assert not operation_called
    assert store.journal_reads == 0
    assert not settlement.outcome_unknown


def test_expired_original_identity_can_settle_but_cannot_commit() -> None:
    store = _Store()
    settlement = _settlement(store)
    assert store.claim is not None
    store.claim = replace(
        store.claim,
        lease_expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )

    settlement.assert_claim_identity()
    with pytest.raises(ConfigConflictError, match="claim 已失效"):
        settlement.assert_apply_authority()

    settlement.close_sync()
    assert store.claim is None


def test_committed_cleanup_and_release_errors_preserve_authoritative_receipt() -> None:
    store = _Store()
    settlement = _settlement(store)
    active = settlement.commit_promotion(store.commit)
    notification_error = RuntimeError("通知失败")
    retirement_error = OSError("旧资源退役失败")
    release_error = ConfigConflictError("claim 释放失败")
    settlement.record_settlement_error(notification_error)
    settlement.record_settlement_error(retirement_error)
    store.fail_release = release_error

    with pytest.raises(BaseExceptionGroup) as caught:
        settlement.close_sync()

    assert caught.value.exceptions == (
        notification_error,
        retirement_error,
        release_error,
    )
    assert store.active is active
    assert store.journal is not None and store.journal.state == "committed"
    assert store.claim is not None


def test_pending_restart_failure_does_not_release_new_attempt_claim() -> None:
    pending = SimpleNamespace(
        candidate_id="candidate-1",
        state="pending_restart",
        last_attempt_id="attempt-old",
        last_apply_id="apply-old",
        fencing_token="fence-old",
        idempotency_key="idempotency-1",
        pending_revision=2,
    )
    active = SimpleNamespace(active_revision=1)
    new_claim = ConfigApplyClaimRecord(
        config_domain="workspace",
        candidate_id="candidate-1",
        attempt_id="attempt-new",
        apply_id="apply-new",
        owner="workspace-recovery-resolve",
        base_active_revision=1,
        target_generation="generation-2",
        lease_expires_at=datetime.now(UTC) + timedelta(seconds=30),
        fencing_token="fence-new",
        updated_at=datetime.now(UTC),
    )

    class _PendingRestartStore:
        def __init__(self) -> None:
            self.claim: ConfigApplyClaimRecord | None = None
            self.released: list[str] = []

        def load_pending_config_candidate(self, *, candidate_ref: str):
            assert candidate_ref == "candidate-ref-1"
            return pending

        def get_active_config_snapshot(self, config_domain: str):
            assert config_domain == "workspace"
            return active

        def update_pending_config_candidate_state(self, **_kwargs: object) -> None:
            # 模拟 restart failure 写入后，新 recovery owner 立即取得同一候选。
            self.claim = new_claim

        def get_config_apply_journal(self, *, apply_id: str) -> None:
            assert apply_id == "apply-old"

        def get_config_apply_claim(self, *, config_domain: str):
            assert config_domain == "workspace"
            return self.claim

        def release_config_apply_claim(
            self, *, config_domain: str, apply_id: str, fencing_token: str,
        ) -> None:
            del config_domain, fencing_token
            self.released.append(apply_id)
            self.claim = None

    store = _PendingRestartStore()
    status = object()
    coordinator = PendingRestartCoordinator(
        store=store,  # type: ignore[arg-type]
        config_domain="workspace",
        reload_status_provider=lambda: status,  # type: ignore[arg-type]
    )

    result = coordinator.record_pending_restart_failure(
        candidate_ref="candidate-ref-1",
        error="旧 generation 启动失败",
        old_runtime_recovered=False,
    )

    assert result is status
    assert store.claim is new_claim
    assert store.released == []
