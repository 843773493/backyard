"""当前 rollout 的单事务封存、失败回滚与重启恢复。"""

import multiprocessing
import os
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from app.core.identifier import create_uuid_hex
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import ComposerQueueInput, ExecutionQueueInput
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.refs import ToolSetRef
from app.domain.itemized.plans.request import ContextRequestPlan
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.composer import (
    ContextPlanComposer,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from tests.integration.backend.sessions.rollout_context.test_rollout_checkpoint_saver import (
    _execution_scope,
)
from tests.support.model_stream.frozen_provider import frozen_provider_wire
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)
from tests.support.session_catalog_owner import fixture_catalog_scope

__all__ = ["registry_db"]


@pytest.fixture
def plan(registry_db):
    saver, session, _connection, _accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    return ContextRequestPlan(
        session_id=session,
        thread_id=thread,
        plan_id="transaction-plan",
        refs=(),
        plan_creation_idempotency_key="transaction-create",
        tool_set_refs=(
            ToolSetRef.from_tool_snapshot(
                session_id=session,
                thread_id=thread,
                snapshot_id="tool-read",
                plan_id="transaction-plan",
                source_revision="tool-revision",
                tools=({"name": "read_file", "parameters": {"type": "object"}},),
            ),
        ),
    )


@pytest.fixture
def snapshot_factory(registry_db, plan):
    _saver, session, _connection, accepted = registry_db

    def build(**overrides):
        fields = {
            "plan": plan,
            "assembly_id": "transaction-assembly",
            "session_id": session,
            "thread_id": plan.thread_id,
            "turn_id": str(accepted["turn_id"]),
            "execution_id": str(accepted["initial_execution_id"]),
            "provider_version": "transaction-provider",
            "target_format": "responses",
        }
        fields.update(overrides)
        return ContextPlanComposer().assembly(**fields)

    return build


def test_real_seal_commits_plan_tools_selection_once_and_reopens(
    registry_db, plan, snapshot_factory
):
    saver, session, connection, _accepted = registry_db
    original = saver._storage.storage.jsonl_path(session).read_bytes()
    saver.create_context_plan(session, plan)
    snapshot = snapshot_factory()
    receipt = saver._storage.assemblies.seal_context_assembly(
        session, plan.thread_id, snapshot,
        seal_idempotency_key="transaction-seal",
        seal_input_hash=sha256_jcs("storage-seal-test-input"),
    )
    assert connection.execute(
        "SELECT plan_state, assembly_id FROM context_plans"
    ).fetchall() == [("sealed", snapshot.assembly_id)]
    assert connection.execute(
        "SELECT assembly_id, plan_ordinal, included FROM context_assembly_selections"
    ).fetchall() == [(snapshot.assembly_id, 0, 1)]
    assert connection.execute(
        "SELECT commit_kind, commit_mode, jsonl_start_offset, jsonl_end_offset "
        "FROM storage_commits WHERE commit_id=?",
        (receipt.commit_id,),
    ).fetchone() == ("assembly_sealed", "metadata_only", len(original), len(original))
    restarted = RolloutCheckpointSaver(saver._storage.storage.sessions_dir)
    restored = restarted._storage.assemblies.get_context_assembly(
        session, plan.thread_id, assembly_id=snapshot.assembly_id
    )
    assert receipt.snapshot.to_dict() == restored.to_dict()
    assert restored.to_dict() == snapshot.to_dict()
    assert (
        restarted._storage.assemblies.seal_context_assembly(
            session, plan.thread_id, restored,
            seal_idempotency_key="transaction-seal",
            seal_input_hash=sha256_jcs("storage-seal-test-input"),
        )
        == receipt
    )
    assert connection.execute(
        "SELECT count(*) FROM storage_commits WHERE commit_kind='assembly_sealed'"
    ).fetchone() == (1,)
    assert saver._storage.storage.jsonl_path(session).read_bytes() == original


def test_unregistered_snapshot_cannot_create_dispatchable_rows(
    registry_db, plan, snapshot_factory
):
    saver, session, connection, _accepted = registry_db
    with pytest.raises(KeyError, match="context plan 不存在"):
        saver._storage.assemblies.seal_context_assembly(
            session, plan.thread_id, snapshot_factory(),
            seal_idempotency_key="unregistered",
            seal_input_hash=sha256_jcs("storage-seal-test-input"),
        )
    for table in ("context_plans", "context_assemblies", "context_assembly_selections"):
        assert connection.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


@pytest.mark.parametrize("failure", ["selection", "binding", "commit"])
def test_failure_rolls_back_assembly_selection_binding_and_commit(
    registry_db, plan, snapshot_factory, monkeypatch, failure
):
    saver, session, connection, _accepted = registry_db
    saver.create_context_plan(session, plan)
    original = saver._storage.storage.jsonl_path(session).read_bytes()
    before_commits = connection.execute("SELECT * FROM storage_commits").fetchall()
    if failure == "commit":

        def refuse_commit(candidate):
            assert candidate.execute(
                "SELECT plan_state FROM context_plans"
            ).fetchone() == ("sealed",)
            raise RuntimeError("injected commit failure")

        monkeypatch.setattr(saver._storage.storage, "_commit_connection", refuse_commit)
    else:
        event, table = (
            ("INSERT", "context_assembly_selection_uses")
            if failure == "selection"
            else ("UPDATE", "context_plans")
        )
        connection.execute(
            f"CREATE TRIGGER refuse_seal BEFORE {event} ON {table} "
            "BEGIN SELECT RAISE(ABORT, 'injected seal failure'); END"
        )
        connection.commit()
    with pytest.raises(Exception, match="injected"):
        saver._storage.assemblies.seal_context_assembly(
            session, plan.thread_id, snapshot_factory(),
            seal_idempotency_key="transaction-seal",
            seal_input_hash=sha256_jcs("storage-seal-test-input"),
        )
    assert (
        connection.execute("SELECT * FROM storage_commits").fetchall() == before_commits
    )
    assert connection.execute(
        "SELECT plan_state, assembly_id FROM context_plans"
    ).fetchone() == ("unsealed", None)
    for table in (
        "context_assemblies",
        "context_assembly_selections",
    ):
        assert connection.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
    assert saver._storage.storage.jsonl_path(session).read_bytes() == original


def test_seal_retry_input_hash_is_bound_to_the_committed_snapshot(
    registry_db, plan, snapshot_factory
):
    saver, session, connection, _accepted = registry_db
    saver.create_context_plan(session, plan)
    snapshot = snapshot_factory()
    saver._storage.assemblies.seal_context_assembly(
        session, plan.thread_id, snapshot, seal_idempotency_key="transaction-seal",
        seal_input_hash=sha256_jcs("original-request-input"),
    )
    with pytest.raises(ValueError, match="assembly-idempotency-conflict"):
        saver._storage.assemblies.seal_context_assembly(
            session, plan.thread_id, snapshot, seal_idempotency_key="transaction-seal",
            seal_input_hash=sha256_jcs("changed-request-input"),
        )
    with connection:
        connection.execute(
            "UPDATE context_plans SET seal_input_hash=?",
            (sha256_jcs("changed-request-input"),),
        )
    with pytest.raises(ValueError, match="source-mismatch"):
        saver.get_context_plan_registration(session, thread_id=plan.thread_id, plan_id=plan.plan_id)
    with pytest.raises(ValueError, match="source-mismatch"):
        saver._storage.assemblies.get_context_assembly(session, plan.thread_id, assembly_id=snapshot.assembly_id)


@pytest.mark.parametrize("input_hash", ["", "not-a-hash", "sha256:jcs:v1:" + "A" * 64])
def test_invalid_seal_input_hash_rejected_before_any_binding(
    registry_db, plan, snapshot_factory, input_hash
):
    saver, session, connection, _accepted = registry_db
    saver.create_context_plan(session, plan)
    with pytest.raises(ValueError, match="seal_input_hash"):
        saver._storage.assemblies.seal_context_assembly(
            session, plan.thread_id, snapshot_factory(), seal_idempotency_key="transaction-seal",
            seal_input_hash=input_hash,
        )
    assert connection.execute("SELECT plan_state FROM context_plans").fetchone() == ("unsealed",)
    assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (0,)


@pytest.mark.parametrize("change", ["key", "assembly", "provider"])
def test_sealed_plan_cannot_be_reused_with_changed_input(
    registry_db, plan, snapshot_factory, change
):
    saver, session, connection, _accepted = registry_db
    saver.create_context_plan(session, plan)
    snapshot = snapshot_factory()
    saver._storage.assemblies.seal_context_assembly(
        session, plan.thread_id, snapshot,
        seal_idempotency_key="transaction-seal",
        seal_input_hash=sha256_jcs("storage-seal-test-input"),
    )
    candidate = (
        snapshot_factory(assembly_id="second-assembly")
        if change == "assembly"
        else snapshot_factory(provider_version="second-provider")
        if change == "provider"
        else snapshot
    )
    with pytest.raises(ValueError, match="assembly-idempotency-conflict"):
        saver._storage.assemblies.seal_context_assembly(
            session, plan.thread_id, candidate,
            seal_idempotency_key="second-key"
            if change == "key"
            else "transaction-seal",
            seal_input_hash=sha256_jcs("storage-seal-test-input"),
        )
    assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (
        1,
    )
    with pytest.raises(ValueError, match="不可修订"):
        saver.revise_context_plan(
            session, replace(plan, history_view_revision=8), expected_revision=0
        )


@pytest.mark.parametrize("crash_point", ["before_commit", "after_commit"])
def test_process_exit_preserves_single_atomic_plan_binding(
    registry_db, plan, snapshot_factory, crash_point, request
):
    saver, session, connection, accepted = registry_db
    saver.create_context_plan(session, plan)
    original = saver._storage.storage.jsonl_path(session).read_bytes()
    # 真实子进程退出，不通过 Python 异常路径触发连接 context manager 回滚。
    database_path = connection.execute("PRAGMA database_list").fetchone()[2]
    connection.close()
    program = """
import os
import sys
from app.services.infrastructure.rollout_context.checkpoint.saver import RolloutCheckpointSaver
from app.services.infrastructure.rollout_context.runtime.composer import ContextPlanComposer
from app.domain.itemized.hashing import sha256_jcs
from tests.support.session_catalog_owner import fixture_catalog_scope
with fixture_catalog_scope():
    saver = RolloutCheckpointSaver(sys.argv[1])
    session = sys.argv[2]
    thread = saver._storage.storage.main_thread_id(session)
    plan = saver.get_context_plan_registration(session, thread_id=thread, plan_id='transaction-plan').draft
    snapshot = ContextPlanComposer().assembly(
        plan=plan, assembly_id='transaction-assembly', session_id=session, thread_id=thread,
        turn_id=sys.argv[3], execution_id=sys.argv[4],
        provider_version='transaction-provider', target_format='responses',
    )
    commit = saver._storage.storage._commit_connection
    def crash(connection):
        assert connection.execute('SELECT plan_state FROM context_plans').fetchone() == ('sealed',)
        assert connection.execute('SELECT count(*) FROM context_assembly_selections').fetchone() == (1,)
        if sys.argv[5] == 'after_commit':
            commit(connection)
        os._exit(66)
    saver._storage.storage._commit_connection = crash
    saver._storage.assemblies.seal_context_assembly(session, thread, snapshot, seal_idempotency_key='transaction-seal', seal_input_hash=sha256_jcs('storage-seal-test-input'))

"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            program,
            str(saver._storage.storage.sessions_dir),
            session,
            str(accepted["turn_id"]),
            str(accepted["initial_execution_id"]),
            crash_point,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 66, result.stdout + result.stderr
    restarted = RolloutCheckpointSaver(saver._storage.storage.sessions_dir)
    connection = sqlite3.connect(database_path)
    request.addfinalizer(connection.close)
    registration = restarted.get_context_plan_registration(
        session, thread_id=plan.thread_id, plan_id=plan.plan_id
    )
    if crash_point == "before_commit":
        assert registration.plan_state == "unsealed"
        assert registration.assembly_id is None
        assert connection.execute(
            "SELECT count(*) FROM context_assemblies"
        ).fetchone() == (0,)
    else:
        assert registration.plan_state == "sealed"
        assert registration.assembly_id == "transaction-assembly"
    # 不论是否跨过 COMMIT，显式重试都只留下同一个 seal commit。
    restarted._storage.assemblies.seal_context_assembly(
        session, plan.thread_id, snapshot_factory(),
        seal_idempotency_key="transaction-seal",
        seal_input_hash=sha256_jcs("storage-seal-test-input"),
    )
    assert connection.execute(
        "SELECT count(*) FROM storage_commits WHERE commit_kind='assembly_sealed'"
    ).fetchone() == (1,)
    assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (
        1,
    )
    assert restarted._storage.storage.jsonl_path(session).read_bytes() == original


def _prepare_guidance(saver, session, thread, wire, activation):
    admission = saver.execution_admission_for_job(session, thread_id=thread, job_id="steer-job")
    with _execution_scope(admission):
        manager = ContextSourceManager(owner=ContextSourceOwnerKey(session, thread), control_state_port=saver)
        return saver.prepare_context_for_provider(
            session, thread, turn_id=admission.turn_id, execution_id=admission.execution_id,
            plan_creation_idempotency_key="steer-create", seal_idempotency_key="steer-seal",
            request_messages=(), context_source_manager=manager,
            tool_set_supplier=lambda: ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()),
            **wire, **activation,
        )


def _crash_guidance_worker(sessions, session, thread, committed, model_call_id, snapshot_id):
    with fixture_catalog_scope(), RolloutCheckpointSaver(sessions) as saver:
        storage = saver._storage.storage
        commit = storage._commit_connection

        def crash(connection):
            if not connection.execute("SELECT 1 FROM execution_queue WHERE composer_result='applied'").fetchone():
                commit(connection)
                return
            rows = connection.execute(
                "SELECT commit_kind,jsonl_start_offset,jsonl_end_offset FROM storage_commits ORDER BY commit_id DESC LIMIT 2"
            ).fetchall()
            (_, begin, end), (_, previous, boundary) = rows
            assert [row[0] for row in rows] == ["item_convergence", "assembly_sealed"]
            assert previous == boundary == begin < end
            assert storage.jsonl_path(session, thread_id=thread).stat().st_size == end
            if committed:
                commit(connection)
            os._exit(66)

        storage._commit_connection = crash
        snapshot = saver.read_resource_activation_snapshot(session, thread_id=thread, activation_snapshot_id=snapshot_id)
        activation = {"model_call_id": model_call_id, "activation_snapshot": snapshot}
        wire = frozen_provider_wire("steer-model", "chat_completions")
        _prepare_guidance(saver, session, thread, wire, activation)
        raise AssertionError("未到达引导采用提交边界")


@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])
def test_guidance_seal_process_exit_and_retry(
    tmp_path, session_bundle_factory, frozen_provider_activation, committed,
):
    sessions = tmp_path / "sessions"
    session = f"ses_{create_uuid_hex()}"
    session_bundle_factory(sessions, session)
    now = datetime.now(UTC).isoformat()
    identity = TurnExecutionIdentity("steer-job", "steer-turn", "steer-admission")
    submission = {
        "operation_id": "guide-operation", "message_id": "guide-message", "submission_hash": sha256_jcs("补充信息"),
        "delivery": "start_or_steer_turn",
        "frozen": ComposerQueueInput("default", "default", None, None, now, "补充信息", "text", {}),
    }
    with RolloutCheckpointSaver(sessions) as saver:
        storage = saver._storage.storage
        thread = storage.main_thread_id(session)
        saver.accept_turn(
            session, thread_id=thread, accepted_ingress_id="root", acceptance_idempotency_key="root-accept",
            job_id=identity.job_id, turn_id=identity.turn_id, admission_idempotency_key=identity.admission_idempotency_key,
            payload="原始输入", root_item_id="item-root", queue_input=ExecutionQueueInput(
                identity, "root", "default", "default", "after_execution", None, None, now,
            ),
        )
        claim = saver.claim_execution_queue(session, thread, job_id=identity.job_id, claim_owner="test", previous_generation=0)
        saver.start_execution_queue(session, thread, job_id=identity.job_id, claim_owner="test", claim_generation=claim.claim_generation)
        pending = saver.enqueue_composer_input(session, thread, **submission)
        assert pending.disposition == "pending_steering"
        admission = saver.execution_admission_for_job(session, thread_id=thread, job_id=identity.job_id)
        with _execution_scope(admission):
            activation = frozen_provider_activation(saver, plan_creation_idempotency_key="steer-create")
        wire = frozen_provider_wire("steer-model", "chat_completions")
        path = storage.jsonl_path(session, thread_id=thread)
        prefix = path.read_bytes()
    snapshot = activation["activation_snapshot"]
    worker = multiprocessing.get_context("spawn").Process(
        target=_crash_guidance_worker, args=(sessions, session, thread, committed, activation["model_call_id"], snapshot.activation_snapshot_id),
    )
    worker.start()
    worker.join(60)
    if worker.is_alive():
        worker.kill()
        worker.join()
    assert worker.exitcode == 66
    appended = path.read_bytes()
    assert appended.startswith(prefix) and len(appended) > len(prefix)
    with RolloutCheckpointSaver(sessions) as cold:
        storage = cold._storage.storage
        storage.initialize(session, thread_id=thread)
        assert path.read_bytes() == (appended if committed else prefix)
        receipt = cold.enqueue_composer_input(session, thread, **submission)
        assert receipt.disposition == ("applied" if committed else "pending_steering")
        assert receipt.received_commit_id == pending.received_commit_id
        with storage.read_connection(session, thread) as connection:
            assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (int(committed),)
            assert connection.execute("SELECT count(*) FROM item_catalog WHERE item_id='item-guide-message'").fetchone() == (int(committed),)
        if not committed:
            _prepare_guidance(cold, session, thread, wire, activation)
        settled = cold.enqueue_composer_input(session, thread, **submission)
        assert settled.disposition == "applied" and settled.received_commit_id == pending.received_commit_id
        with storage.read_connection(session, thread) as connection:
            assert connection.execute("SELECT count(*) FROM turn_records").fetchone() == (1,)
            assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (1,)
            assert connection.execute("SELECT count(*) FROM model_calls").fetchone() == (0,)
        assert [item.item_id for item in cold.read_canonical_items(session, thread)] == ["item-root", "item-guide-message"]
