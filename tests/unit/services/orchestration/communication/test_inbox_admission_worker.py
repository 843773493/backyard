"""InboxAdmissionWorker 测试：恢复、幂等 claim、stale generation、失败重试。"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.identifier import create_uuid_hex
from app.core.session_control_store import (
    CommunicationInboxRecord,
    SessionControlStore,
)
from app.core.session_lifecycle_gate import (
    SessionLifecycleGate,
    SessionOperationLease,
)
from app.domain.itemized.execution_queue import ComposerQueueReceipt
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from app.services.orchestration.communication.inbox_admission_worker import (
    InboxAdmissionAttempt,
    InboxAdmissionError,
    InboxAdmissionWorker,
)
from app.services.orchestration.communication.service import SessionCommunicationService
from app.services.orchestration.thread_recovery import ThreadRecovery
from tests.support.graph_binding import TEST_THREAD_GRAPH_BINDING

DEFAULT_CREATED_AT = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)


@dataclass
class FakeSubmitter:
    """记录提交的原输入身份，可注入提交失败。"""

    fail_message: str | None = None
    seen_admission_ids: list[str] | None = None

    async def __call__(self, inbox: CommunicationInboxRecord) -> ComposerQueueReceipt:
        if self.seen_admission_ids is not None:
            self.seen_admission_ids.append(inbox.admission_id)
        if self.fail_message is not None:
            raise RuntimeError(self.fail_message)
        return ComposerQueueReceipt(
            inbox.admission_id, f"rmsg_{inbox.communication_id}", 1, inbox.payload_hash,
            "after_execution", "queued", None, None, None, None, 1,
        )


@dataclass
class StoreHarness:
    """worker 测试装具：store + 该库归属的合法 session_id。"""

    store: SessionControlStore
    session_id: str
    gate: SessionLifecycleGate

    @asynccontextmanager
    async def lease_settlement(
        self, session_id: str, store: SessionControlStore, lease: SessionOperationLease,
    ) -> AsyncIterator[bool]:
        assert session_id == self.session_id and store is self.store
        async with self.gate.exclusive(session_id):
            store.assert_lease_current(lease)
            yield True


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[StoreHarness]:
    session_id = f"ses_{create_uuid_hex()}"
    session_store = SessionControlStore(tmp_path / "session-control.sqlite")
    try:
        session_store.initialize_main_thread(
            f"thr_{create_uuid_hex()}", DEFAULT_CREATED_AT, TEST_THREAD_GRAPH_BINDING,
            agent_id="default", model_plan_id="default",
        )
        session_store.initialize_fence("active", 1)
        yield StoreHarness(
            store=session_store,
            session_id=session_id,
            gate=SessionLifecycleGate(tmp_path),
        )
    finally:
        session_store.close()


def seed_pending_inbox(
    harness: StoreHarness,
    *,
    communication_id: str | None = None,
    payload_hash: str = "0" * 64,
) -> CommunicationInboxRecord:
    record, _was_created = harness.store.create_or_get_communication_inbox(
        session_id=harness.session_id,
        communication_id=communication_id or f"comm_{uuid.uuid4().hex}",
        source_gateway_id="gw_a",
        source_workspace_id="ws_shared",
        source_session_id=f"ses_{create_uuid_hex()}",
        source_thread_id=f"thr_{create_uuid_hex()}",
        target_thread_id=str(harness.store.get_main_thread()["thread_id"]),
        kind="result",
        reply_to_communication_id=None,
        payload_hash=payload_hash,
        content="fixture content",
        queue_dispatch_policy="after_execution",
        request_id="req-communication-test",
        target_gateway_id="gw_b",
        target_workspace_id="ws_b",
    )
    lease = harness.store.create_or_get_lease(
        operation_kind="communication_target",
        operation_identity="communication-target|" + record.communication_id,
        preimage_hash=record.payload_hash,
    )
    harness.store.mark_lease_settling(
        lease_id=lease.lease_id,
        expected_fencing_token=lease.fencing_token,
    )
    return record


async def collect(
    worker: InboxAdmissionWorker, *, communication_id: str | None = None,
) -> list[InboxAdmissionAttempt]:
    return [attempt async for attempt in worker.admit_pending(communication_id=communication_id)]


def test_constructor_requires_submit_input(harness: StoreHarness) -> None:
    with pytest.raises(TypeError, match="submit_input"):
        InboxAdmissionWorker(session_id=harness.session_id, lease_settlement=harness.lease_settlement, store=harness.store, claim_owner="worker-a", submit_input=None)


async def test_startup_recovery_submits_pending_inbox(harness: StoreHarness) -> None:
    inbox = seed_pending_inbox(harness)
    worker = InboxAdmissionWorker(session_id=harness.session_id, lease_settlement=harness.lease_settlement,
        store=harness.store,
        claim_owner="worker-a",
        submit_input=FakeSubmitter(),
    )
    attempts = await collect(worker)
    assert [attempt.outcome for attempt in attempts] == ["accepted"]
    accepted = harness.store.get_communication_inbox(inbox.communication_id)
    assert accepted.state == "target_accepted" and accepted.job_id is None
    assert harness.store.find_lease_by_operation("communication-target|" + inbox.communication_id).state == "completed"
    assert accepted.admission_claim_owner == "worker-a"


async def test_recovery_after_restart_submits_remaining_inboxes(
    harness: StoreHarness,
) -> None:
    first = seed_pending_inbox(harness)
    second = seed_pending_inbox(harness)
    submit_input = FakeSubmitter()
    worker = InboxAdmissionWorker(session_id=harness.session_id, lease_settlement=harness.lease_settlement,
        store=harness.store, claim_owner="worker-a", submit_input=submit_input
    )
    await collect(worker)
    # 模拟 backend 重启后新 worker（同 owner 更高 generation 接管语义由
    # store claim 提供；这里只验证新一轮恢复仍只消费未结算行）。
    third = seed_pending_inbox(
        harness,
        communication_id=f"comm_{uuid.uuid4().hex}",
        payload_hash="1" * 64,
    )
    attempts = await collect(worker)
    assert [attempt.communication_id for attempt in attempts] == [
        third.communication_id
    ]
    for inbox in (first, second, third):
        assert harness.store.find_lease_by_operation("communication-target|" + inbox.communication_id).state == "completed"
    assert harness.store.list_target_accepted_communication_inboxes() == ()


async def test_duplicate_claim_by_same_owner_is_idempotent(
    harness: StoreHarness,
) -> None:
    inbox = seed_pending_inbox(harness)
    # submit_input 失败：claim 已持有但 state 保持 target_accepted（可恢复）。
    submit_input = FakeSubmitter(fail_message="job service 暂不可用")
    worker = InboxAdmissionWorker(session_id=harness.session_id, lease_settlement=harness.lease_settlement,
        store=harness.store, claim_owner="worker-a", submit_input=submit_input
    )
    with pytest.raises(RuntimeError, match="显式失败"):
        await collect(worker)
    # 同 owner 同 generation 重入 claim 幂等（崩溃恢复重入契约面）。
    reclaimed = harness.store.claim_communication_inbox_admission(
        inbox.communication_id, claim_owner="worker-a", claim_generation=1
    )
    assert reclaimed.admission_claim_owner == "worker-a"
    assert reclaimed.state == "target_accepted"


async def test_two_workers_claim_conflict_classified(harness: StoreHarness) -> None:
    seed_pending_inbox(harness)
    # worker-a 先 claim（submit_input 失败保持 target_accepted 可恢复）。
    failing = InboxAdmissionWorker(session_id=harness.session_id, lease_settlement=harness.lease_settlement,
        store=harness.store,
        claim_owner="worker-a",
        submit_input=FakeSubmitter(fail_message="job service 暂不可用"),
    )
    with pytest.raises(RuntimeError, match="显式失败"):
        await collect(failing)
    # worker-b 不同 owner：claim 冲突按并发契约分类，不覆盖不重基。
    succeeding = InboxAdmissionWorker(session_id=harness.session_id, lease_settlement=harness.lease_settlement,
        store=harness.store, claim_owner="worker-b", submit_input=FakeSubmitter()
    )
    attempts = await collect(succeeding)
    assert [attempt.outcome for attempt in attempts] == ["skipped_claim_held"]


async def test_stale_generation_is_rejected(harness: StoreHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    inbox = seed_pending_inbox(harness)
    newer = InboxAdmissionWorker(session_id=harness.session_id, lease_settlement=harness.lease_settlement,
        store=harness.store,
        claim_owner="worker-a",
        submit_input=FakeSubmitter(),
    )
    assert (await collect(newer))[0].outcome == "accepted"
    [repeated] = await collect(newer, communication_id=inbox.communication_id)
    assert repeated.outcome == "skipped_already_accepted"
    # 同 owner 更高 generation 持有 claim 后，低 generation 重入被拒绝
    # （generation 只增不减，fail closed）。
    fresh = seed_pending_inbox(harness)
    harness.store.claim_communication_inbox_admission(
        fresh.communication_id, claim_owner="worker-a", claim_generation=3
    )
    monkeypatch.setattr(harness.store, "list_target_accepted_communication_inboxes", lambda: (fresh,))
    stale = InboxAdmissionWorker(session_id=harness.session_id, lease_settlement=harness.lease_settlement,
        store=harness.store,
        claim_owner="worker-a",
        submit_input=FakeSubmitter(),
    )
    with pytest.raises(RuntimeError, match="generation"):
        await collect(stale)


async def test_submit_input_failure_keeps_recoverable_then_retries(
    harness: StoreHarness,
) -> None:
    inbox = seed_pending_inbox(harness)
    failing = InboxAdmissionWorker(session_id=harness.session_id, lease_settlement=harness.lease_settlement,
        store=harness.store,
        claim_owner="worker-a",
        submit_input=FakeSubmitter(fail_message="job service 暂不可用"),
    )
    with pytest.raises(RuntimeError, match="stage=thread_input_admission, error_type=RuntimeError"):
        await collect(failing)
    current = harness.store.get_communication_inbox(inbox.communication_id)
    assert current.state == "target_accepted"
    assert current.last_error is not None
    assert "stage=thread_input_admission, error_type=RuntimeError" in current.last_error
    other = seed_pending_inbox(harness)
    harness.store.claim_communication_inbox_admission(
        other.communication_id, claim_owner="worker-a", claim_generation=8,
    )
    # 定点重试从当前收件的代次接管。其它收件保留在原队列。
    recovered = InboxAdmissionWorker(session_id=harness.session_id, lease_settlement=harness.lease_settlement,
        store=harness.store,
        claim_owner="worker-a",
        submit_input=FakeSubmitter(),
    )
    attempts = await collect(recovered, communication_id=inbox.communication_id)
    assert [attempt.outcome for attempt in attempts] == ["accepted"]
    accepted = harness.store.get_communication_inbox(inbox.communication_id)
    assert (accepted.state, accepted.admission_claim_generation, accepted.last_error) == ("target_accepted", 2, None)
    pending = harness.store.get_communication_inbox(other.communication_id)
    assert (pending.state, pending.admission_claim_generation) == ("target_accepted", 8)


async def test_submit_input_receives_frozen_admission_id(harness: StoreHarness) -> None:
    inbox = seed_pending_inbox(harness)
    seen: list[str] = []
    submit_input = FakeSubmitter(seen_admission_ids=seen)
    worker = InboxAdmissionWorker(session_id=harness.session_id, lease_settlement=harness.lease_settlement,
        store=harness.store, claim_owner="worker-a", submit_input=submit_input
    )
    await collect(worker)
    assert seen == [inbox.admission_id]


async def test_one_failed_inbox_does_not_hide_other_delivery(
    harness: StoreHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    accepted = seed_pending_inbox(harness)
    failed = seed_pending_inbox(harness)
    reported: list[str] = []

    def settlement(session_id: str, store: SessionControlStore, lease: SessionOperationLease):
        return StoreHarness(store, harness.session_id, harness.gate).lease_settlement(session_id, store, lease)

    state = WorkspaceStateStore(workspace_root=tmp_path)
    service = SessionCommunicationService(
        maintenance=state.collaboration_maintenance, thread_recovery=ThreadRecovery(state),
        sessions=SimpleNamespace(
            path_resolver=SimpleNamespace(sessions_root=tmp_path, resolve_session_node=lambda _: tmp_path),
            session_lease_settlement=settlement,
        ),
        saver=None, jobs=None, persistent_tasks=None, query_service=None, transport=None, dispatcher=None,
    )

    async def submit(inbox: CommunicationInboxRecord) -> ComposerQueueReceipt:
        if inbox.communication_id == failed.communication_id:
            raise RuntimeError("仅该条收件失败")
        return await FakeSubmitter()(inbox)

    monkeypatch.setattr(service, "_submit_inbox", submit)
    monkeypatch.setattr(service, "_local_report_delivery_changed", lambda _, item: reported.append(item.communication_id))
    with pytest.raises(InboxAdmissionError, match=failed.communication_id):
        await service.admit_session(harness.session_id)
    assert reported == [accepted.communication_id]
    assert service.observations._change_revision == 1
    assert [i.communication_id for i in harness.store.list_target_accepted_communication_inboxes()] == [failed.communication_id]
    monkeypatch.setattr(service, "_submit_inbox", FakeSubmitter())
    await service.admit_session(harness.session_id)
    state.close()
    assert reported == [accepted.communication_id, failed.communication_id]
    assert harness.store.list_target_accepted_communication_inboxes() == ()


def test_pending_communication_queries_filter_by_thread(harness: StoreHarness) -> None:
    first = seed_pending_inbox(harness)
    other_thread = f"thr_{create_uuid_hex()}"
    assert tuple(item.communication_id for item in harness.store.list_target_accepted_communication_inboxes(
        target_thread_id=first.target_thread_id,
    )) == (first.communication_id,)
    assert tuple(item.communication_id for item in harness.store.list_target_accepted_communication_inboxes(
        target_thread_id=other_thread,
    )) == ()
