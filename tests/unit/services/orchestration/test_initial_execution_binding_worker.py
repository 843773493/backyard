"""InitialExecutionBindingWorker 单测（OpenSpec 8.5-B，R23）。

覆盖任务书 §3 worker 面：binder 成功、binder 异常、成功后提交前崩溃重试、
两个 worker 并发、无 binder 明确失败、identity 漂移拒绝。全部用例使用
tmp_path 独立 store，不触碰项目根目录。
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.identifier import create_uuid_hex
from app.core.session_control_store import CollaborationMemberInput, SessionControlStore
from app.services.orchestration.initial_execution_binding_worker import (
    InitialExecutionBindingError,
    InitialExecutionBindingTarget,
    InitialExecutionBindingWorker,
    InitialExecutionBindOutcome,
)
from tests.support.canonical_id_at import thread_id_at
from tests.support.graph_binding import (
    TEST_THREAD_GRAPH_BINDING,
    TEST_THREAD_GRAPH_BINDING_JSON,
)

DEFAULT_CREATED_AT = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def make_thread_id() -> str:
    return f"thr_{create_uuid_hex()}"


def make_session_id() -> str:
    return f"ses_{create_uuid_hex()}"


@pytest.fixture
def store(tmp_path: Path) -> SessionControlStore:
    created = SessionControlStore(tmp_path / "session-control.sqlite")
    yield created
    created.close()


def prepare_published_intent(store: SessionControlStore, *, delegated: bool = False):
    """published record + pending intent（identity 由 admission key 派生）。"""
    store.initialize_main_thread(
        make_thread_id(), DEFAULT_CREATED_AT, TEST_THREAD_GRAPH_BINDING,
        agent_id="default", model_plan_id="default",
    )
    store.initialize_fence("active", 1)
    owner_session_id = make_session_id()
    parent_thread_id = str(store.get_main_thread()["thread_id"])
    graph_binding = TEST_THREAD_GRAPH_BINDING_JSON
    capability_profile = json.dumps(
        {"tools": ["read_file"]}, sort_keys=True, separators=(",", ":")
    )
    store.create_or_get_thread_creation_record(
        idempotency_key="key-1",
        initial_state="running",
        preimage_hash="a" * 64,
        graph_binding=graph_binding,
        capability_profile=capability_profile,
        created_at=DEFAULT_CREATED_AT,
        thread_id=thread_id_at(DEFAULT_CREATED_AT),
        task_seed=json.dumps(
            {"task": "做一件事"},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ),
        task_reference=(json.dumps({"parent_session_id": owner_session_id,
            "parent_thread_id": parent_thread_id, "delegation_id": "del-1"}) if delegated else None),
        delegation_id="del-1" if delegated else None, owner_session_id=owner_session_id,
        collaboration_member=(CollaborationMemberInput(
            coordinator_session_id=owner_session_id, coordinator_thread_id=parent_thread_id,
            role="reviewer", subagent_type="general-purpose", title="冻结任务",
        ) if delegated else None),
    )
    store.freeze_thread_creation_artifact_manifest(
        "key-1", artifact_manifest="{}", artifact_manifest_hash="c" * 64
    )
    store.publish_thread_creation_record("key-1", session_id=owner_session_id)
    return store.get_initial_execution_intent("key-1")


def identity_binder(
    target: InitialExecutionBindingTarget,
) -> InitialExecutionBindOutcome:
    """标准成功 binder：原样返回冻结 identity。"""
    return InitialExecutionBindOutcome(
        execution_binding_id=target.execution_binding_id,
        job_id=target.job_id,
    )


def make_worker(
    store: SessionControlStore,
    *,
    claim_owner: str = "worker-a",
    binder=identity_binder,
) -> InitialExecutionBindingWorker:
    """构造已注入 binder 的 worker（binder=None 用于 unavailable 用例）。"""
    return InitialExecutionBindingWorker(
        store=store,
        claim_owner=claim_owner,
        claim_generation=1,
        binder=binder,
    )


@pytest.fixture
def two_pending_intents(store: SessionControlStore):
    first = prepare_published_intent(store)
    created_at = DEFAULT_CREATED_AT + timedelta(seconds=1)
    store.create_or_get_thread_creation_record(
        idempotency_key="key-2", initial_state="running", preimage_hash="b" * 64,
        graph_binding=TEST_THREAD_GRAPH_BINDING_JSON, capability_profile='{"tools":["read_file"]}',
        created_at=created_at, thread_id=thread_id_at(created_at),
        task_seed='{"task":"第二件事"}', task_reference=None,
    )
    store.freeze_thread_creation_artifact_manifest("key-2", artifact_manifest="{}", artifact_manifest_hash="d" * 64)
    store.publish_thread_creation_record("key-2", session_id=first.session_id)
    return first, store.get_initial_execution_intent("key-2")


def test_partial_round_failure_keeps_other_binding_and_cold_next_round_recovers(
    store: SessionControlStore, two_pending_intents,
) -> None:
    first, second = two_pending_intents
    seen = []

    def partial(target: InitialExecutionBindingTarget) -> InitialExecutionBindOutcome:
        seen.append(target.intent.admission_idempotency_key)
        if target.intent.admission_idempotency_key == first.admission_idempotency_key:
            raise RuntimeError("首项暂时无法绑定")
        return identity_binder(target)

    worker = make_worker(store, binder=partial)
    worker.start()
    with pytest.raises(InitialExecutionBindingError, match="error=RuntimeError"):
        worker.bind_pending_once()
    assert seen == ["key-1", "key-2"]
    assert store.get_initial_execution_intent("key-1").state == "pending"
    assert store.get_initial_execution_intent("key-2").state == "bound"
    worker.stop()
    with closing(SessionControlStore(store.database_path)) as cold:
        recovered_calls = []

        def recover(target: InitialExecutionBindingTarget) -> InitialExecutionBindOutcome:
            recovered_calls.append(target)
            return identity_binder(target)

        recovered = InitialExecutionBindingWorker(store=cold, claim_owner="worker-a", claim_generation=2, binder=recover)
        recovered.start()
        assert [attempt.admission_idempotency_key for attempt in recovered.bind_pending_once()] == ["key-1"]
        assert recovered.bind_pending_once() == ()
        assert [(target.execution_binding_id, target.job_id) for target in recovered_calls] == [
            (first.execution_binding_id, first.job_id)]
        assert cold.get_initial_execution_intent("key-2").job_id == second.job_id
        assert cold.get_initial_execution_intent("key-1").claim_generation == 2
        recovered.stop()


def test_cold_higher_claim_generation_rejects_old_mark_before_single_binding(
    store: SessionControlStore,
) -> None:
    first = prepare_published_intent(store)
    store.claim_initial_execution_intent("key-1", claim_owner="worker-a", claim_generation=1)
    with closing(SessionControlStore(store.database_path)) as cold:
        seen = []

        def bind(target: InitialExecutionBindingTarget) -> InitialExecutionBindOutcome:
            with pytest.raises(RuntimeError, match="claim"):
                store.mark_initial_execution_bound("key-1", execution_binding_id=first.execution_binding_id,
                    job_id=first.job_id, claim_owner="worker-a", claim_generation=1)
            seen.append((target.execution_binding_id, target.job_id))
            return identity_binder(target)

        recovered = InitialExecutionBindingWorker(store=cold, claim_owner="worker-a", claim_generation=2, binder=bind)
        recovered.start()
        assert [attempt.outcome for attempt in recovered.bind_pending_once()] == ["bound"]
        assert recovered.bind_pending_once() == ()
        assert seen == [(first.execution_binding_id, first.job_id)]
        assert cold.get_initial_execution_intent("key-1").claim_generation == 2
        recovered.stop()


def test_bind_success_marks_bound(store: SessionControlStore) -> None:
    """binder 成功且 identity 一致 → mark bound；pending 索引清空。"""
    intent = prepare_published_intent(store)
    seen_targets: list[InitialExecutionBindingTarget] = []

    def capturing_binder(
        target: InitialExecutionBindingTarget,
    ) -> InitialExecutionBindOutcome:
        seen_targets.append(target)
        return identity_binder(target)

    worker = make_worker(store, binder=capturing_binder)
    worker.start()
    attempts = worker.bind_pending_once()
    assert [attempt.outcome for attempt in attempts] == ["bound"]
    bound = store.get_initial_execution_intent("key-1")
    assert bound.state == "bound"
    assert bound.execution_binding_id == intent.execution_binding_id
    assert bound.job_id == intent.job_id
    assert store.list_pending_initial_execution_intents() == ()
    # binder 输入携带冻结 intent 与稳定 identity。
    assert len(seen_targets) == 1
    assert seen_targets[0].intent.admission_idempotency_key == "key-1"
    assert seen_targets[0].execution_binding_id == intent.execution_binding_id
    assert seen_targets[0].job_id == intent.job_id


def test_binder_exception_recorded_and_raised(
    store: SessionControlStore, caplog: pytest.LogCaptureFixture,
) -> None:
    """binder 异常 → last_error 记录、intent 保持 pending、显式抛出。"""
    prepare_published_intent(store)

    def failing_binder(
        target: InitialExecutionBindingTarget,
    ) -> InitialExecutionBindOutcome:
        raise RuntimeError("binder boom: graph unavailable")

    worker = make_worker(store, binder=failing_binder)
    worker.start()
    with pytest.raises(InitialExecutionBindingError, match="error=RuntimeError"):
        worker.bind_pending_once()
    intent = store.get_initial_execution_intent("key-1")
    assert intent.state == "pending"
    assert "binder boom" not in str(intent.last_error)
    assert "error=RuntimeError" in str(intent.last_error)
    assert "binder boom: graph unavailable" in caplog.text
    assert any(record.exc_info and isinstance(record.exc_info[1], RuntimeError) for record in caplog.records)
    assert intent.claim_owner == "worker-a"
    # 同 claim 幂等重入恢复：binder 成功后完成绑定。
    recovered = make_worker(store)
    recovered.start()
    attempts = recovered.bind_pending_once()
    assert [attempt.outcome for attempt in attempts] == ["bound"]
    assert store.get_initial_execution_intent("key-1").state == "bound"


@pytest.mark.parametrize("delegated", [False, True])
def test_crash_between_binder_and_mark_recovers(
    store: SessionControlStore, monkeypatch: pytest.MonkeyPatch, delegated: bool,
) -> None:
    """binder 返回后、bound 提交前中断，冷重开重用原成员与绑定身份。"""
    class BindingInterrupted(BaseException):
        pass

    intent = prepare_published_intent(store, delegated=delegated)
    seen: list[tuple[str, str]] = []

    def bind(target: InitialExecutionBindingTarget) -> InitialExecutionBindOutcome:
        seen.append((target.execution_binding_id, target.job_id))
        return identity_binder(target)

    def interrupt(_key: str, phase: str, **_details: object) -> None:
        if phase == "thread.initial.admitted_before_bound":
            raise BindingInterrupted

    worker = make_worker(store, binder=bind)
    worker.start()
    with monkeypatch.context() as crash:
        crash.setattr("app.services.orchestration.initial_execution_binding_worker.observe_phase_sync", interrupt)
        with pytest.raises(BindingInterrupted):
            worker.bind_pending_once()
    worker.stop()
    assert seen == [(intent.execution_binding_id, intent.job_id)]
    assert store.get_initial_execution_intent("key-1").state == "pending"
    database_path = store.database_path
    store.close()
    with closing(SessionControlStore(database_path)) as cold:
        recovered = make_worker(cold, binder=bind)
        recovered.start()
        assert [attempt.outcome for attempt in recovered.bind_pending_once()] == ["bound"]
        assert recovered.bind_pending_once() == ()
        recovered.stop()
        bound = cold.get_initial_execution_intent("key-1")
        assert bound.state == "bound"
        assert seen == [(intent.execution_binding_id, intent.job_id)] * 2
        assert (bound.execution_binding_id, bound.job_id) == seen[0]
        assert cold.list_pending_initial_execution_intents() == ()
        assert len(cold.list_child_thread_rows()) == 1
        if delegated:
            member = cold.get_collaboration_member("del-1")
            assert member.state == "published"
            assert member.child_thread_id == bound.thread_id
            # bound 同事务冻结一次 ready，恢复不能重复 published 或 ready。
            assert cold.get_collaboration_ledger_revision() == 3
            fanouts = cold.list_collaboration_fanouts()
            assert [json.loads(item.payload_json)["event"]["type"] for item in fanouts] == [
                "member.registered", "member.published", "member.ready",
            ]


def test_two_workers_produce_single_binding(
    store: SessionControlStore,
) -> None:
    """两个 worker 并发消费同一 intent → 只产生一次有效绑定。"""
    prepare_published_intent(store)
    # 两个 worker = 同一库文件上的两个独立连接（真实并发形态；
    # BEGIN IMMEDIATE + busy_timeout 串行化 claim）。
    store_b = SessionControlStore(store.database_path)
    try:
        worker_a = make_worker(store, claim_owner="worker-a")
        worker_b = make_worker(store_b, claim_owner="worker-b")
        worker_a.start()
        worker_b.start()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    lambda worker: worker.bind_pending_once(),
                    [worker_a, worker_b],
                )
            )
        outcomes = [attempt.outcome for attempts in results for attempt in attempts]
        # 恰好一次 bound；输家按并发契约显式分类，不产生第二次绑定。
        assert outcomes.count("bound") == 1
        assert set(outcomes) <= {
            "bound",
            "skipped_claim_held",
            "skipped_already_bound",
        }
        bound = store.get_initial_execution_intent("key-1")
        assert bound.state == "bound"
        assert store.list_pending_initial_execution_intents() == ()
    finally:
        store_b.close()


def test_claim_conflict_is_skipped_without_binding(
    store: SessionControlStore,
) -> None:
    """intent 被其他 claim 持有 → 输家跳过，不产生绑定、不显式报错。"""
    prepare_published_intent(store)
    store.claim_initial_execution_intent(
        "key-1", claim_owner="worker-b", claim_generation=1
    )
    worker = make_worker(store, claim_owner="worker-a")
    worker.start()
    attempts = worker.bind_pending_once()
    assert [attempt.outcome for attempt in attempts] == ["skipped_claim_held"]
    intent = store.get_initial_execution_intent("key-1")
    assert intent.state == "pending"
    assert intent.claim_owner == "worker-b"


def test_binder_identity_drift_rejected(store: SessionControlStore) -> None:
    """binder 返回漂移 identity → 记录 last_error 并显式抛出，不 bound。"""
    prepare_published_intent(store)

    def drifting_binder(
        target: InitialExecutionBindingTarget,
    ) -> InitialExecutionBindOutcome:
        return InitialExecutionBindOutcome(
            execution_binding_id="tbind_" + "0" * 32,
            job_id=target.job_id,
        )

    worker = make_worker(store, binder=drifting_binder)
    worker.start()
    with pytest.raises(InitialExecutionBindingError, match="漂移"):
        worker.bind_pending_once()
    intent = store.get_initial_execution_intent("key-1")
    assert intent.state == "pending"
    assert "漂移" in str(intent.last_error)


def test_no_binder_start_reports_unavailable(
    store: SessionControlStore,
) -> None:
    """缺 binder：start 明确 unavailable，不把任何 intent 标成 bound。"""
    intent = prepare_published_intent(store)
    worker = InitialExecutionBindingWorker(
        store=store,
        claim_owner="worker-a",
        claim_generation=1,
        binder=None,
    )
    assert worker.binder_available is False
    with pytest.raises(RuntimeError, match="unavailable"):
        worker.start()
    # 未启动 → 消费入口拒绝。
    with pytest.raises(RuntimeError, match="未启动"):
        worker.bind_pending_once()
    # 状态零变更：intent 保持 pending、claim 为空。
    current = store.get_initial_execution_intent("key-1")
    assert current.state == "pending"
    assert current.claim_owner is None
    assert current.execution_binding_id == intent.execution_binding_id


def test_lifecycle_requires_start_and_stop_is_idempotent(
    store: SessionControlStore,
) -> None:
    """生命周期：start 前拒绝消费；重复 start 拒绝；stop 幂等。"""
    prepare_published_intent(store)
    worker = make_worker(store)
    with pytest.raises(RuntimeError, match="未启动"):
        worker.bind_pending_once()
    worker.start()
    with pytest.raises(RuntimeError, match="已启动"):
        worker.start()
    worker.stop()
    worker.stop()
    with pytest.raises(RuntimeError, match="未启动"):
        worker.bind_pending_once()


@pytest.mark.parametrize(("table", "field", "value"), [
    ("collaboration_members", "role", "other"),
    ("collaboration_members", "subagent_type", "other"),
    ("collaboration_members", "title", "任务漂移"),
    ("collaboration_members", "task_seed", '{}'),
    ("collaboration_members", "coordinator_session_id", "ses_" + "1" * 32),
    ("collaboration_members", "coordinator_thread_id", "thr_" + "1" * 32),
    ("collaboration_members", "child_thread_id", "thr_" + "1" * 32),
    ("collaboration_members", "creation_idempotency_key", "other-creation"),
    ("collaboration_members", "membership_preimage_hash", "f" * 64),
    ("collaboration_members", "registered_revision", 99),
    ("thread_creation_records", "task_seed", '{}'),
    ("thread_creation_records", "task_reference", '{}'),
    ("thread_creation_records", "preimage_hash", "f" * 64),
])
def test_readiness_and_claim_reject_membership_drift_before_binder(
    store: SessionControlStore, table: str, field: str, value: object,
) -> None:
    intent = prepare_published_intent(store, delegated=True)
    before_fanouts = store.list_collaboration_fanouts()
    store.connection.execute(f"UPDATE {table} SET {field}=?", (value,))
    calls = []
    def binder(target: InitialExecutionBindingTarget) -> InitialExecutionBindOutcome:
        calls.append(target)
        return identity_binder(target)
    worker = make_worker(store, binder=binder)
    worker.start()
    with pytest.raises(RuntimeError, match="collaboration"):
        worker.bind_pending_once()
    with pytest.raises(RuntimeError, match="collaboration"):
        store.claim_initial_execution_intent("key-1", claim_owner="worker-a", claim_generation=1)
    assert calls == []
    assert store.get_initial_execution_intent("key-1") == intent
    assert store.list_collaboration_fanouts() == before_fanouts


def test_binder_to_bound_rechecks_membership_without_ready_event(store: SessionControlStore) -> None:
    intent = prepare_published_intent(store, delegated=True)
    before_fanouts = store.list_collaboration_fanouts()
    def binder(target: InitialExecutionBindingTarget) -> InitialExecutionBindOutcome:
        store.connection.execute("UPDATE collaboration_members SET title='binder后漂移'")
        return identity_binder(target)
    worker = make_worker(store, binder=binder)
    worker.start()
    with pytest.raises(RuntimeError, match="membership preimage"):
        worker.bind_pending_once()
    current = store.get_initial_execution_intent("key-1")
    assert current.state == "pending"
    assert (current.execution_binding_id, current.job_id) == (intent.execution_binding_id, intent.job_id)
    assert current.claim_owner == "worker-a"
    assert store.list_collaboration_fanouts() == before_fanouts


def test_readiness_rejects_stale_intent_snapshot_before_binder(store: SessionControlStore) -> None:
    intent = prepare_published_intent(store)
    store.connection.execute("UPDATE thread_execution_intents SET binding_preimage_hash=?", ("f" * 64,))
    with pytest.raises(RuntimeError, match="冻结快照已漂移"):
        store.validate_initial_execution_readiness(intent)
    assert store.get_initial_execution_intent("key-1").claim_owner is None
