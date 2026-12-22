"""canonical 准入、SQLite 队列投影和显式 v5 迁移共用同一 owner。"""
from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import threading
from collections.abc import AsyncIterator
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import portalocker
import pytest
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.base import empty_checkpoint

from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
    compute_capability_profile_hash,
)
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_prefixed_id
from app.core.session_lifecycle_gate import SessionLifecycleGate
from app.core.session_thread_context import session_thread_owner_scope
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import InternalExecutionIntent
from app.domain.itemized.execution_queue import (
    ComposerQueueInput,
    ExecutionQueueInput,
    QueueOrderConflictError,
)
from app.domain.itemized.execution_steering import SteerConflictError, SteerPendingError
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.prompting import internal_message_factory
from app.schemas.internal_v2.history_evidence import HistoryEvidenceRequest
from app.schemas.internal_v2.message import MessageDTO
from app.schemas.internal_v2.turn import TurnHistoryLoadRequest
from app.services.business.job.service import JobService
from app.services.business.message_service import MessageService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.checkpoint.seal.preparation import (
    ProviderSealInputChanged,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    EXECUTION_PAUSE_SCHEMA_SQL,
    EXECUTION_QUEUE_SCHEMA_SQL,
    EXECUTION_SCHEDULING_MIGRATION_SQL,
    ROLLOUT_SCHEMA_VERSION,
    SKILL_SELECTION_MIGRATION_SQL,
    TEAM_OBSERVATIONS_MIGRATION_SQL,
    VIEW_CREATION_MIGRATION_SQL,
)
from app.services.orchestration.execution_queue import ExecutionQueueService
from app.services.orchestration.owner_thread_creation_factory import (
    OwnerThreadCreationFactory,
)
from configs.maintenance.session_history import UnsupportedHistorySchemaError
from configs.maintenance.startup import prepare_startup_migrations
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.rollout_context._channel_version_fixtures import (
    restore_schema24,
)
from tests.support.rollout.itemized_projection import (
    copy_rollout_snapshot,
)
from tests.unit.core.catalog_workspace_helper import (
    CatalogWorkspaceContext,
    build_catalog_workspace,
)


@dataclass
class QueueCase:
    workspace: CatalogWorkspaceContext
    saver: RolloutCheckpointSaver
    messages: MessageService
    store: ExecutionQueueService
    session: str
    thread: str

    def accept(self, text: str = "不可变正文", *, internal: bool = False, model_plan_id: str = "default"):
        now = datetime.now(UTC)
        identity = JobService.reserve_user_execution_identity()
        message_id = create_prefixed_id("msg")
        binding = (InternalExecutionIntent(message_id, create_prefixed_id("exec"), identity.admission_idempotency_key)
                   if internal else identity)
        frozen = ExecutionQueueInput(binding, message_id, "default", model_plan_id, "after_execution",
                                     "frozen-gateway", "frozen-request", now.isoformat())
        if internal:
            prepared = internal_message_factory.build(kind="checkpoint_reminder", control=text)
            self.saver.admit_internal_execution(self.session, thread_id=self.thread, job_id=identity.job_id,
                intent=binding, queue_input=frozen, message=HumanMessage(id=message_id, content=prepared.content,
                    response_metadata={"message_id": message_id, "created_at": now.isoformat(), "message_metadata": prepared.metadata}))
        else:
            self.messages.accept_user_message(MessageDTO(message_id=message_id, session_id=self.session,
                thread_id=self.thread, role="user", content=text, created_at=now, updated_at=now),
                execution_identity=identity, queue_input=frozen)
        return self.saver.execution_queue_record(self.session, self.thread, identity.job_id)

    def legacy(self, records) -> Path:
        """只为显式旧格式迁移准备输入；关键 acceptance 仍由产品入口生成。"""
        assert all(record.input.model_plan_id == "default" for record in records), "旧 fixture 只生成默认配置"
        controls = [{
            "job_id": record.cursor.admission.job_id, "execution_binding": asdict(record.input.execution_binding),
            "message_id": record.input.message_id, "session_id": self.session, "thread_id": self.thread,
            "turn_id": record.cursor.admission.turn_id, "agent_id": record.input.agent_id,
            "gateway_id": record.input.gateway_id, "request_id": record.input.request_id,
            "delivery_policy": "after_turn", "last_boundary": None,
            "enqueue_sequence": record.cursor.commit_id, "position": index, "status": "queued",
            "snapshot_version": 7, "created_at": record.input.created_at, "updated_at": record.updated_at,
            "provider_id": None,
        } for index, record in enumerate(records)]
        path = self.workspace.session_dir(self.session) / "pending_requests.json"
        path.write_text(json.dumps({"version": 5, "request_count": len(controls), "snapshot_version": 7})
                        + "\n" + json.dumps(controls) + "\n")
        with self.saver._storage.storage._connect(self.thread, session_id=self.session) as connection:
            connection.execute("DELETE FROM execution_queue")
            connection.commit()
        return path


@pytest.fixture
async def queue_case(request: pytest.FixtureRequest) -> AsyncIterator[QueueCase]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    if context.workspace_root.exists():
        shutil.rmtree(context.workspace_root)
    workspace = build_catalog_workspace(context.output_root, workspace_id=load_or_create_workspace_id(context.workspace_root))
    session = await workspace.create_session("执行队列存储验收")
    saver = RolloutCheckpointSaver(sessions_dir=workspace.sessions_root)
    messages = MessageService(main_thread_resolver=workspace.resolver.main_thread_id, checkpointer=saver,
                              workspace_root=workspace.workspace_root)
    store = ExecutionQueueService(sessions_dir=workspace.sessions_root, owner=saver,
        input_reader=lambda reference: messages.accepted_job_message(reference))
    try:
        yield QueueCase(workspace, saver, messages, store, session, workspace.resolver.main_thread_id(session))
    finally:
        workspace.close()


async def test_legacy_queue_blocks_startup_preview_and_workspace_recovery(queue_case: QueueCase) -> None:
    case = queue_case
    case.accept("旧合同下已经公布 Turn 的待发输入")
    index = case.saver._storage.storage.index_path(case.session, thread_id=case.thread)
    # 原队列受理仍用于内部和通信来源，并保留旧 Job／Turn 行形态。降级标签只用于版本拒绝，
    # 验证它不改写现有绑定、不运行未注册的转换。
    with closing(sqlite3.connect(index)) as source, source:
        source.execute("UPDATE database_meta SET schema_version=39")
    files = (index, index.with_name("rollout.jsonl"))
    original = [file.read_bytes() for file in files]
    home = case.workspace.workspace_root.with_name("backyard-home")
    startup = {
        "backyard_home": home, "project_root": Path.cwd(), "gateway_root": home / "state/gateway",
        "workspaces": (case.workspace.workspace_root,), "allow_incompatible_workspaces": True,
    }
    with pytest.raises(UnsupportedHistorySchemaError, match="rollout v39"):
        prepare_startup_migrations(**startup, preview=True)
    assert prepare_startup_migrations(**startup) == {}
    with pytest.raises(RuntimeError, match=f"session_id={case.session}, thread_id={case.thread}") as error:
        await case.store.records()
    assert "current=39" in str(error.value.__cause__)
    assert [file.read_bytes() for file in files] == original


async def test_composer_receipt_has_no_execution_until_whole_queue_head_claim(queue_case: QueueCase):
    case = queue_case
    owner = case.saver._storage.executions
    scope = (case.session, case.thread)
    operation = create_prefixed_id("adm")
    message = create_prefixed_id("msg")
    frozen = ComposerQueueInput(
        "default", "default", None, "composer-request", datetime.now(UTC).isoformat(),
        "普通新轮的原正文", "text", {}, reasoning_effort="high",
    )
    submission = {"operation_id": operation, "message_id": message, "submission_hash": "initial-input-hash",
                  "delivery": "after_execution", "frozen": frozen}
    receipt = owner.enqueue_composer_input(*scope, **submission)
    assert receipt.disposition == "queued"
    assert receipt.job_id is receipt.execution_id is receipt.turn_id is None
    cold = RolloutCheckpointSaver(sessions_dir=case.workspace.sessions_root)
    assert cold.composer_queue_receipt(*scope, operation) == receipt
    cold.update_composer_delivery(*scope, message_id=message, delivery="after_execution_interrupt",
                                  expected_revision=receipt.revision)
    edited = owner.enqueue_composer_input(*scope, **submission)
    assert edited.delivery == "after_execution_interrupt"
    assert edited.received_commit_id == receipt.received_commit_id
    later = case.accept("不能先于用户队首", internal=True)
    pending = await case.store.load_summaries(case.session, thread_id=case.thread, limit=1)
    assert pending.request_count == 1 and not pending.truncated
    assert [item.job_id for item in pending.requests] == [later.cursor.admission.job_id]
    assert [item.message_id for item in (await case.store.snapshot(*scope)).requests] == [
        message, later.input.message_id,
    ]
    with pytest.raises(QueueOrderConflictError):
        owner.claim_execution_queue(*scope, job_id=later.cursor.admission.job_id, claim_owner="test-holder",
                                    previous_generation=0)

    claimed = owner.claim_composer_root(*scope, operation_id=operation, claim_owner="test-holder",
                                       completed_execution_id=None)
    opened = owner.enqueue_composer_input(*scope, **submission)
    assert opened.message_id == message
    assert opened.received_commit_id == receipt.received_commit_id
    assert opened.disposition == "opened"
    assert opened.delivery == "after_execution_interrupt"
    assert cold.composer_queue_receipt(*scope, operation) == opened
    assert opened.job_id == claimed.cursor.admission.job_id
    assert opened.turn_id == claimed.cursor.admission.turn_id
    assert claimed.phase == "claimed"
    assert claimed.input.reasoning_effort == "high"
    pending = await case.store.read_input(claimed, position=0, snapshot_version=opened.revision)
    assert pending.content == frozen.payload
    with case.saver._storage.storage.read_connection(*scope) as connection:
        assert connection.execute("SELECT count(*) FROM execution_queue").fetchone() == (2,)
        assert connection.execute("SELECT count(*) FROM composer_input_payloads").fetchone() == (0,)
    waiting_operation = create_prefixed_id("adm")
    waiting_message = create_prefixed_id("msg")
    owner.enqueue_composer_input(
        *scope, **{**submission, "operation_id": waiting_operation, "message_id": waiting_message},
    )
    selected = (message, waiting_message)
    expected = {message: "claimed", waiting_message: "withdrawn"}
    assert await case.store.withdraw_composer_inputs(*scope, selected) == expected
    assert await case.store.withdraw_composer_inputs(*scope, selected) == expected
    assert cold.composer_queue_receipt(*scope, waiting_operation).disposition == "withdrawn"
    assert cold.composer_queue_receipt(*scope, operation).disposition == "opened"
    assert owner.execution_queue_record(*scope, later.cursor.admission.job_id).phase == "queued"


async def test_composer_seal_checks_frozen_prefix_not_queue_revision(
    queue_case: QueueCase, frozen_provider_activation, frozen_provider_wire,
    monkeypatch: pytest.MonkeyPatch,
):
    case = queue_case
    scope = (case.session, case.thread)
    execution = case.accept("主输入")
    admission = execution.cursor.admission
    store = case.saver._storage.executions
    bodies_read: list[int] = []
    read_input = store._composer_input

    def observe_payload(connection, received):
        bodies_read.append(received)
        return read_input(connection, received)

    monkeypatch.setattr(store, "_composer_input", observe_payload)

    def enqueue(text, delivery="supplement"):
        return store.enqueue_composer_input(
            *scope, operation_id=create_prefixed_id("adm"), message_id=create_prefixed_id("msg"),
            submission_hash=sha256_jcs(text), delivery=delivery,
            frozen=ComposerQueueInput("default", "default", None, None, datetime.now(UTC).isoformat(), text, "text", {}),
        )

    claim = await case.store.claim(execution)
    assert claim is not None
    try:
        await claim.start()
        first_text = "第一次补充需要使用 Canonical Item 作为封存的长正文来源。" * 12
        first = enqueue(first_text)
        removed = enqueue("会在封存前撤回的补充")
        barrier = enqueue("普通输入挡住后面的补充", "after_execution")
        blocked = enqueue("未到队首的补充")
        _, root = case.saver.accepted_user_message(case.session, thread_id=case.thread,
            job_id=admission.job_id, message_id=execution.input.message_id)
        tools = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
        manager = ContextSourceManager(owner=ContextSourceOwnerKey(*scope), control_state_port=case.saver)
        with (session_thread_owner_scope(MutationIntentOwner(*scope), langgraph_thread_id=case.thread),
              execution_admission_scope(admission, langgraph_thread_id=case.thread)):
            def freeze(key):
                return case.saver.freeze_context_for_provider(
                    *scope, turn_id=admission.turn_id, execution_id=admission.execution_id,
                    plan_creation_idempotency_key=f"create-{key}", seal_idempotency_key=f"seal-{key}",
                    request_messages=[root], context_source_manager=manager, tool_set_supplier=lambda: tools,
                    **frozen_provider_wire("composer-provider", "chat_completions"),
                    **frozen_provider_activation(case.saver, plan_creation_idempotency_key=f"create-{key}"),
                )

            invalid = freeze("contested")
            assert bodies_read == [first.received_commit_id, removed.received_commit_id]
            assert store.withdraw_composer_inputs(*scope, (removed.message_id,)) == {removed.message_id: "withdrawn"}
            with pytest.raises(ProviderSealInputChanged, match="前缀") as changed:
                case.saver.seal_context_for_provider(invalid)
            assert store.composer_queue_receipt(*scope, first.operation_id).disposition == "queued"
            bodies_read.clear()
            # 同一请求只能修订未封存草稿，不能借一个新请求身份绕开冲突。
            assert changed.value.creation_key == invalid.creation_key
            valid = freeze("contested")
            assert bodies_read == [first.received_commit_id]
            tail = enqueue("冻结之后新来的队尾")
            sealed = case.saver.seal_context_for_provider(valid, expected_draft_revision=changed.value.expected_draft_revision)["snapshot"]
            cold = RolloutCheckpointSaver(sessions_dir=case.workspace.sessions_root)
            applied = cold.composer_queue_receipt(*scope, first.operation_id)
            assert store.withdraw_composer_inputs(*scope, (first.message_id, removed.message_id, "absent")) == {
                first.message_id: "claimed", removed.message_id: "withdrawn",
            }
            assert (applied.disposition, applied.assembly_id, applied.turn_id, applied.job_id) == (
                "applied", sealed.assembly_id, admission.turn_id, None,
            )
            assert bodies_read == [first.received_commit_id]
            assert all(cold.composer_queue_receipt(*scope, value.operation_id).disposition == "queued"
                       for value in (barrier, blocked, tail))
            turn = cold.load_history(*scope, TurnHistoryLoadRequest(turn_ids=[admission.turn_id], include=["user"])).items[0]
            assert [(entry.message_id, entry.content) for entry in turn.user_messages] == [
                (execution.input.message_id, "主输入"), (first.message_id, first_text),
            ]
    finally:
        await claim.close()


@pytest.mark.parametrize("internal", [False, True])
async def test_cold_projection_reads_canonical_body_and_frozen_identity(queue_case: QueueCase, internal: bool):
    case = queue_case
    plan_id = "frozen-plan"
    record = case.accept(internal=internal, model_plan_id=plan_id)
    batch = await case.store.load(case.session)
    loaded = await case.store.read_input(batch.records[0], position=0, snapshot_version=batch.snapshot_version)
    assert batch.records == (record,)
    assert loaded.snapshot_version == batch.snapshot_version > 0
    assert (loaded.job_id, loaded.execution_binding, loaded.message_id) == (
        record.cursor.admission.job_id, record.input.execution_binding, record.input.message_id)
    assert (loaded.gateway_id, loaded.request_id, loaded.message_metadata["backyard_model_plan_id"]) == (
        "frozen-gateway", "frozen-request", plan_id)
    assert loaded.turn_id == record.cursor.admission.turn_id
    assert loaded.content == case.messages.accepted_job_message(loaded).content
    public = (await case.store.snapshot(case.session, case.thread)).requests[0]
    if internal:
        assert public.content == "" and "不可变正文" not in public.model_dump_json()
        assert "backyard_model_plan_id" not in public.message_metadata
    else:
        assert public.content == loaded.content
    with case.saver._storage.storage.read_connection(case.session, case.thread) as connection:
        serialized, = connection.execute("SELECT input_json FROM execution_queue").fetchone()
    assert "不可变正文" not in serialized and "content" not in json.loads(serialized)


async def test_queue_version_tracks_original_main_and_child_revisions(queue_case: QueueCase):
    case = queue_case
    initial = await case.store.snapshot_version(case.session)
    assert case.saver.execution_queue_revision(case.session, case.thread) == 0
    first = case.accept()
    main_revision = case.saver.execution_queue_snapshot(case.session, case.thread).revision
    assert main_revision > 0
    assert await case.store.snapshot_version(case.session) == initial + main_revision

    profile = {**DEEP_AGENT_CAPABILITY_PROFILE, "thread_role": "child"}
    factory = OwnerThreadCreationFactory(sessions_root=case.workspace.sessions_root,
        workspace_id=case.workspace.workspace_id, path_resolver=case.workspace.resolver)
    with factory.for_owner_session(case.session) as owner:
        created = await owner.create(
            idempotency_key="queue-revision-child", session_id=case.session, thread_id=None,
            delegation_id=None, initial_state="idle",
            session_metadata={
                "graph_binding": {**asdict(DEEP_AGENT_GRAPH_BINDING),
                    "capability_profile_hash": compute_capability_profile_hash(capability_profile=profile)},
                "capability_profile": profile, "task_seed": None, "task_reference": None,
            }, artifact_manifest={},
        )
    child = replace(case, thread=created.child_thread_id)
    child.accept("独立 child 输入", internal=True)
    child_revision = case.saver.execution_queue_snapshot(case.session, child.thread).revision
    assert child_revision > 0
    base = initial + 1  # 发布一个子 Thread 推进原目录版本。
    assert await case.store.snapshot_version(case.session) == base + main_revision + child_revision
    summary = await case.store.load_summaries(case.session, thread_id=case.thread, limit=2)
    assert summary.snapshot_version == main_revision
    summary = await case.store.load_summaries(case.session, thread_id=child.thread, limit=2)
    assert summary.snapshot_version == child_revision

    # child 已改变聚合水位，main 的原 Thread revision 仍然有效。
    await case.store.update_policy(case.session, case.thread, first.cursor.admission.job_id,
        "after_execution_interrupt", expected_thread_revision=main_revision)
    assert (await case.store.record(case.session, case.thread, first.cursor.admission.job_id)).queue_dispatch_policy == "after_execution_interrupt"
    main_revision = case.saver.execution_queue_revision(case.session, case.thread)

    claim = await case.store.claim(first)
    assert claim is not None
    try:
        claimed = case.saver.execution_queue_snapshot(case.session, case.thread).revision
        assert claimed > main_revision
        assert await case.store.snapshot_version(case.session) == base + claimed + child_revision
        await claim.start()
        started = case.saver.execution_queue_snapshot(case.session, case.thread).revision
        assert started > claimed
        assert await case.store.snapshot_version(case.session) == base + started + child_revision
        case.saver.mark_job_terminal_status(session_id=case.session, thread_id=case.thread,
            job_id=first.cursor.admission.job_id, status="cancelled")
        terminal = case.saver.execution_queue_snapshot(case.session, case.thread).revision
        assert terminal > started
        assert await case.store.snapshot_version(case.session) == base + terminal + child_revision
    finally:
        await claim.close()


async def test_queue_version_missing_revision_fails_with_exact_owner(queue_case: QueueCase):
    case = queue_case
    case.accept()
    with case.saver._storage.storage._connect(case.thread, session_id=case.session) as connection:
        connection.execute("DELETE FROM execution_queue_revision")
        connection.commit()
    with pytest.raises(RuntimeError, match="stage=read_revision") as rejected:
        await case.store.snapshot_version(case.session)
    assert case.session in str(rejected.value) and case.thread in str(rejected.value)
    assert str(rejected.value.__cause__) == "执行队列 revision 缺失"
    assert str(case.workspace.session_dir(case.session)) not in str(rejected.value)


async def test_global_queue_scan_holds_read_guard_until_snapshot_finishes(
    queue_case: QueueCase, monkeypatch: pytest.MonkeyPatch,
):
    case = queue_case
    record = case.accept()
    session_dir = case.workspace.session_dir(case.session)
    entered = threading.Event()
    release = threading.Event()
    drained = asyncio.Event()
    snapshot = case.saver.execution_queue_snapshot

    def blocked_snapshot(session_id: str, thread_id: str, *, validate_inputs: bool = False,
                         include_composer_payloads: bool = False):
        entered.set()
        assert release.wait(5), "测试未释放原队列读取"
        return snapshot(session_id, thread_id, validate_inputs=validate_inputs,
                        include_composer_payloads=include_composer_payloads)

    async def drain(session_id: str) -> None:
        assert session_id == case.session
        drained.set()

    monkeypatch.setattr(case.saver, "execution_queue_snapshot", blocked_snapshot)
    case.workspace.delete_service.set_session_drain_callback(drain)
    reading = asyncio.create_task(case.store.records())
    deletion = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        guard = SessionLifecycleGate(case.workspace.sessions_root).shared(case.session)
        # 使用删除 owner 的同一把 OS 锁，不能用内存标记证明读取已获保护。
        with guard.path.open("a+b") as lock, pytest.raises(portalocker.AlreadyLocked):
            portalocker.lock(lock, portalocker.LOCK_EX | portalocker.LOCK_NB)
        deletion = asyncio.create_task(case.workspace.resolver.delete_subtree(
            idempotency_key="queue-read-before-delete", root_node_id=case.session,
        ))
        async with asyncio.timeout(3):
            while case.workspace.node(case.session).state != "deleting":
                await asyncio.sleep(0.01)
        assert not drained.is_set() and session_dir.is_dir()
        release.set()
        assert await asyncio.wait_for(reading, 3) == (record,)
        result = await asyncio.wait_for(deletion, 3)
        assert result.record_state == "completed" and drained.is_set()
        assert not session_dir.exists()
    finally:
        release.set()
        await asyncio.wait_for(reading, 3)
        if deletion is not None:
            await asyncio.wait_for(deletion, 3)


async def test_global_queue_scan_skips_deleting_owner_but_explicit_drain_can_read(queue_case: QueueCase):
    case = queue_case
    record = case.accept()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def drain(session_id: str) -> None:
        assert session_id == case.session
        entered.set()
        await release.wait()

    case.workspace.delete_service.set_session_drain_callback(drain)
    deletion = asyncio.create_task(case.workspace.resolver.delete_subtree(
        idempotency_key="queue-delete-before-scan", root_node_id=case.session,
    ))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert case.workspace.node(case.session).state == "deleting"
        assert await asyncio.wait_for(case.store.records(), 3) == ()
        # 精确 Session 读取由删除排空持锁调用，不能在这里重新抢同一把锁。
        assert await asyncio.wait_for(case.store.records(case.session), 3) == (record,)
    finally:
        release.set()
        await asyncio.wait_for(deletion, 3)


async def test_summaries_never_read_body_and_policy_is_durable_cas(queue_case: QueueCase):
    case = queue_case
    records = [case.accept(f"输入 {index}") for index in range(10)]
    def reject(_reference):
        raise AssertionError("摘要不应读取 canonical 正文")
    cold = ExecutionQueueService(sessions_dir=case.workspace.sessions_root, owner=case.saver, input_reader=reject)
    summary = await cold.load_summaries(case.session, thread_id=case.thread, limit=2)
    assert summary.request_count == 10 and summary.truncated
    assert [item.enqueue_sequence for item in summary.requests] == [record.cursor.commit_id for record in records[:2]]
    job_id = records[0].cursor.admission.job_id
    revision = case.saver.execution_queue_revision(case.session, case.thread)
    await cold.update_policy(case.session, case.thread, job_id, "after_execution_interrupt", expected_thread_revision=revision)
    with pytest.raises(RuntimeError, match="过期"):
        await cold.update_policy(case.session, case.thread, job_id, "after_execution", expected_thread_revision=revision)
    assert (await cold.record(case.session, case.thread, job_id)).queue_dispatch_policy == "after_execution_interrupt"


async def test_holder_generation_and_terminal_commit_protect_same_fifo(queue_case: QueueCase):
    case = queue_case
    first, second = case.accept(), case.accept("后继")
    claim = await case.store.claim(first)
    assert claim is not None
    try:
        assert await case.store.claim(second) is None
        await claim.start()
    finally:
        await claim.close()
    current = await case.store.record(case.session, case.thread, first.cursor.admission.job_id)
    recovered = await case.store.claim(current)
    assert recovered is not None and recovered.record.claim_generation == claim.record.claim_generation + 1
    try:
        with pytest.raises(RuntimeError, match="失效"):
            case.saver.start_execution_queue(case.session, case.thread, job_id=first.cursor.admission.job_id,
                claim_owner=claim.record.claim_owner, claim_generation=claim.record.claim_generation)
        case.saver.mark_job_terminal_status(session_id=case.session, thread_id=case.thread,
            job_id=first.cursor.admission.job_id, status="cancelled")
        assert [row.cursor.admission.job_id for row in await case.store.records()] == [second.cursor.admission.job_id]
    finally:
        await recovered.close()
    successor = await case.store.claim(second)
    assert successor is not None
    try:
        with pytest.raises(RuntimeError, match="通知已过期"):
            await successor.start(completed_execution_id=create_prefixed_id("exec"))
        assert (await case.store.record(case.session, case.thread, second.cursor.admission.job_id)).phase == "claimed"
        await successor.start(completed_execution_id=first.cursor.admission.execution_id)
        assert (await case.store.record(case.session, case.thread, second.cursor.admission.job_id)).phase == "started"
    finally:
        await successor.close()


@pytest.mark.parametrize("control", ["pause", "cancel"])
async def test_steer_preserves_root_and_receipt_until_original_control_settles_it(queue_case: QueueCase, control: str):
    case = queue_case
    record = case.accept()
    admission = record.cursor.admission
    claim = await case.store.claim(record)
    assert claim is not None
    try:
        await claim.start()
        arguments = {"execution_id": admission.execution_id, "operation_id": "steer-operation",
                     "message_id": "msg-steer-input", "submission_hash": "frozen-steer-preimage",
                     "payload": "补充本轮要求", "payload_kind": "text"}
        receipt = case.saver.accept_execution_steer(case.session, case.thread, **arguments)
        assert receipt.status == "pending" and receipt.turn_id == admission.turn_id
        page = case.saver.load_history(case.session, case.thread,
            TurnHistoryLoadRequest(turn_ids=[admission.turn_id], include=["user"]))
        inputs = page.items[0].user_messages
        assert [(item.message_id, item.content, item.steer.status if item.steer else None) for item in inputs] == [
            (record.input.message_id, "不可变正文", None), (receipt.message_id, "补充本轮要求", "pending"),
        ]
        assert case.saver.accept_execution_steer(case.session, case.thread, **arguments) == receipt
        with pytest.raises(SteerConflictError, match="不同目标或输入"):
            case.saver.accept_execution_steer(case.session, case.thread,
                **{**arguments, "submission_hash": "another-input"})
        assert case.saver.execution_steer_snapshot(case.session, case.thread).pending == (receipt,)
        with case.saver._storage.storage.read_connection(case.session, case.thread) as connection:
            root_id, = connection.execute("SELECT root_input_item_id FROM turn_records WHERE turn_id=?",
                                         (admission.turn_id,)).fetchone()
            assert root_id == f"item-{record.input.message_id}"
            item = case.saver._storage.storage.read_items(case.session, case.thread,
                item_ids=(receipt.item_id,), connection=connection)[0]
            assert (item.turn_scope, item.payload, item.turn_id) == ("turn_member", "补充本轮要求", admission.turn_id)
            assert connection.execute("SELECT visible,context_selected FROM context_view_items WHERE item_id=?",
                                      (receipt.item_id,)).fetchall() == [(1, 0)]
        if control == "pause":
            await case.store.pause(case.session, case.thread, execution_id=admission.execution_id)
        else:
            case.saver.mark_job_terminal_status(session_id=case.session, thread_id=case.thread,
                                               job_id=admission.job_id, status="cancelled")
        restarted = RolloutCheckpointSaver(sessions_dir=case.workspace.sessions_root)
        settled = restarted.get_execution_steer_receipt(case.session, case.thread, receipt.operation_id)
        assert settled.status == "not_applied" and settled.reason == ("paused" if control == "pause" else "cancelled")
        assert settled.revision > receipt.revision
        assert restarted.accept_execution_steer(case.session, case.thread, **arguments) == settled
        assert restarted.execution_steer_snapshot(case.session, case.thread).pending == ()
        history = restarted.load_history(case.session, case.thread,
            TurnHistoryLoadRequest(turn_ids=[admission.turn_id], include=["user"]))
        historical = history.items[0].user_messages[1].steer
        assert (historical.operation_id, historical.status, historical.revision) == (settled.operation_id, settled.status, settled.revision)
    finally:
        await claim.close()


async def test_steer_prepare_seals_one_input_and_preserves_checkpoint_selection(
    queue_case: QueueCase, frozen_provider_activation, frozen_provider_wire, fork_deadlines,
):
    case = queue_case
    record = case.accept()
    admission = record.cursor.admission
    claim = await case.store.claim(record)
    assert claim is not None
    try:
        await claim.start()
        receipts = [case.saver.accept_execution_steer(case.session, case.thread,
            execution_id=admission.execution_id, operation_id=f"steer-{index}", message_id=f"msg-steer-{index}",
            submission_hash=f"input-{index}", payload=f"补充要求{index}", payload_kind="text") for index in (1, 2)]
        assert case.saver.execution_steer_snapshot(case.session, case.thread).pending == tuple(receipts)
        evidence_request = HistoryEvidenceRequest(
            mode="time_range", start="2000-01-01T00:00:00Z", end="2100-01-01T00:00:00Z",
        )
        frozen_evidence = case.saver.read_history_evidence(case.session, case.thread, evidence_request)
        assert frozen_evidence.boundary
        assert tuple(item.text for item in frozen_evidence.items) == ("不可变正文",)
        tools = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
        manager = ContextSourceManager(owner=ContextSourceOwnerKey(case.session, case.thread), control_state_port=case.saver)
        with (session_thread_owner_scope(MutationIntentOwner(case.session, case.thread), langgraph_thread_id=case.thread),
              execution_admission_scope(admission, langgraph_thread_id=case.thread)):
            # 通过真实 checkpoint writer 冻结未应用状态；后续 seal 不能回写它。
            _, root = case.saver.accepted_user_message(case.session, thread_id=case.thread,
                job_id=admission.job_id, message_id=record.input.message_id)
            checkpoint = empty_checkpoint()
            checkpoint["channel_values"] = {"messages": [root]}
            checkpoint["channel_versions"] = {"messages": "1"}
            checkpoint["updated_channels"] = ["messages"]
            config = case.saver.put(build_checkpoint_config(case.thread), checkpoint, {"source": "loop", "step": 0}, {})
            storage = case.saver._storage.storage
            with storage.open_read_snapshot(case.session, case.thread) as snapshot:
                pinned_view = case.saver._storage.checkpoints.active_view_id(snapshot)
            unsteered = case.saver.compose_committed_context_plan(case.session, case.thread,
                plan_id="without-steer", tool_set=tools)
            registered = case.saver.create_context_plan(case.session,
                replace(unsteered, plan_creation_idempotency_key="create-without-steer"))
            with pytest.raises(SteerPendingError, match="尚未包含"):
                case.saver.seal_context_plan(case.session, case.thread, registered.draft,
                    turn_id=admission.turn_id, execution_id=admission.execution_id, provider_version="test-provider",
                    wire_profile=None, wire_params=None, seal_idempotency_key="without-steer")
            both_items = case.saver.read_canonical_items(case.session, case.thread,
                item_ids=tuple(receipt.item_id for receipt in receipts))
            both_refs = tuple(ContextRef.canonical_item(item, session_id=case.session, thread_id=case.thread)
                              for item in both_items)
            unsteered = case.saver.compose_committed_context_plan(case.session, case.thread,
                plan_id="two-steers", tool_set=tools)
            registered = case.saver.create_context_plan(case.session, replace(
                unsteered, plan_creation_idempotency_key="create-two-steers",
                refs=(*unsteered.refs, *both_refs),
            ))
            with pytest.raises(SteerConflictError, match="其它 pending"):
                case.saver.seal_context_plan(case.session, case.thread, registered.draft,
                    turn_id=admission.turn_id, execution_id=admission.execution_id, provider_version="test-provider",
                    wire_profile=None, wire_params=None, seal_idempotency_key="two-steers")
            assert case.saver.execution_steer_snapshot(case.session, case.thread).pending == tuple(receipts)
            with storage.read_connection(case.session, case.thread) as connection:
                assert connection.execute("SELECT COUNT(*) FROM context_assemblies").fetchone() == (0,)
                assert connection.execute("SELECT COUNT(*) FROM context_assembly_selections").fetchone() == (0,)

            snapshots = []
            request_messages = [root]
            for index in (1, 2):
                waiting, additions, operation, discard = case.saver.steer_request_messages(admission,
                    known_message_ids=frozenset(message.id for message in request_messages))
                assert not discard
                assert [entry.operation_id for entry in waiting] == [r.operation_id for r in receipts[index - 1:]]
                assert operation == receipts[index - 1].operation_id
                assert [message.id for message in additions] == [receipts[index - 1].message_id]
                request_messages.extend(additions)
                advanced = empty_checkpoint()
                advanced["channel_values"] = {"messages": request_messages}
                advanced["channel_versions"] = {"messages": str(index + 1)}
                advanced["updated_channels"] = ["messages"]
                case.saver.put(config, advanced, {"source": "loop", "step": index}, {})
                assert case.saver.get_execution_steer_receipt(case.session, case.thread, operation).status == "pending"
                prepared = case.saver.prepare_context_for_provider(case.session, case.thread,
                    turn_id=admission.turn_id, execution_id=admission.execution_id,
                    plan_creation_idempotency_key=f"create-steer-{index}", seal_idempotency_key=f"seal-steer-{index}",
                    request_messages=request_messages, context_source_manager=manager, tool_set_supplier=lambda: tools,
                    **frozen_provider_wire("steer-provider", "chat_completions"),
                    **frozen_provider_activation(case.saver, plan_creation_idempotency_key=f"create-steer-{index}"))
                sealed = prepared["snapshot"]
                snapshots.append(sealed)
                included = {entry.ref.ref_id for entry in sealed.selection if entry.included}
                assert {r.item_id for r in receipts[:index]} <= included
                assert not ({r.item_id for r in receipts[index:]} & included)
                receipt = case.saver.get_execution_steer_receipt(case.session, case.thread, receipts[index - 1].operation_id)
                assert (receipt.status, receipt.assembly_id, receipt.model_call_id) == ("applied", sealed.assembly_id, sealed.model_call_id)
                replay = case.saver.read_history_evidence(
                    case.session, case.thread, evidence_request.model_copy(update={"cursor": frozen_evidence.boundary}),
                )
                assert replay.items == frozen_evidence.items
                current = case.saver.read_history_evidence(case.session, case.thread, evidence_request)
                assert tuple(item.text for item in current.items) == ("不可变正文", *(f"补充要求{n}" for n in range(1, index + 1)))
                if index == 1:
                    for mode in ("full_rollout_copy", "view_prefix_fork"):
                        target = await case.workspace.create_session("补充输入捕获历史")
                        await copy_rollout_snapshot(case.saver, case.session, target,
                            fork_deadlines=fork_deadlines, mode=mode,
                            anchor_item_id=receipts[0].item_id if mode == "view_prefix_fork" else None)
                        cold = RolloutCheckpointSaver(case.workspace.sessions_root)
                        thread = cold._storage.storage.main_thread_id(target)
                        assert cold.execution_steer_snapshot(target, thread).pending == ()
                        assert cold.get_execution_steer_receipt(target, thread, receipts[1].operation_id) is None
                        assert await case.store.records(target) == ()
                        copied = cold.load_history(target, thread,
                            TurnHistoryLoadRequest(turn_ids=[admission.turn_id], include=["user"]))
                        expected = [(receipts[0].operation_id, "applied")]
                        if mode == "full_rollout_copy":
                            expected.append((receipts[1].operation_id, "pending"))
                        assert [(message.steer.operation_id, message.steer.status) for message in copied.items[0].user_messages
                                if message.steer is not None] == expected
            assert snapshots[0].model_call_id != snapshots[1].model_call_id
            restored = case.saver.get_tuple(config)
            assert [message.id for message in restored.checkpoint["channel_values"]["messages"]] == [root.id]
            with storage.read_connection(case.session, case.thread) as connection:
                assert connection.execute("SELECT item_id FROM context_view_items WHERE view_id=? AND context_selected=1",
                    (pinned_view,)).fetchall() == [(f"item-{record.input.message_id}",)]
            cold = RolloutCheckpointSaver(sessions_dir=case.workspace.sessions_root)
            for original, sealed in zip(receipts, snapshots, strict=True):
                assert cold.get_execution_steer_receipt(case.session, case.thread, original.operation_id).assembly_id == sealed.assembly_id
                assert cold.get_context_assembly(case.session, case.thread, assembly_id=sealed.assembly_id) == sealed
    finally:
        await claim.close()


@pytest.mark.parametrize("internal", [False, True])
async def test_v5_input_is_frozen_and_unregistered_current_import_preserves_original(queue_case: QueueCase, internal: bool):
    from app.services.infrastructure.pending_queue_migration import (
        PendingQueueV5Migration,
    )

    case = queue_case
    original = case.accept(internal=internal)
    path = case.legacy([original])
    with pytest.raises(RuntimeError, match="pending-migration-required"):
        await case.store.records()
    original_bytes = path.read_bytes()
    _, (source,) = PendingQueueV5Migration._read_control_snapshot(case.session, path)
    assert source.delivery_policy == "after_turn" and source.execution_binding == original.input.execution_binding
    with pytest.raises(RuntimeError, match="pending-migration-required"):
        await case.store.check_legacy_inputs()
    with pytest.raises(RuntimeError, match=rf"pending-migration-unsupported: source=5/json, target={ROLLOUT_SCHEMA_VERSION}/sqlite"):
        await case.store.migrate_all()
    assert path.read_bytes() == original_bytes
    assert case.saver.execution_queue_snapshot(case.session, case.thread).records == ()


async def test_v5_provider_only_selection_preserves_original_and_publishes_nothing(queue_case: QueueCase):
    case = queue_case
    path = case.legacy([case.accept(), case.accept("后继保留旧 Provider 选择")])
    header, detail = path.read_text().split("\n", 1)
    controls = json.loads(detail)
    controls[-1]["provider_id"] = "frozen-provider"
    path.write_text(header + "\n" + json.dumps(controls) + "\n")
    original = path.read_bytes()
    with pytest.raises(RuntimeError, match="pending-migration-unsupported"):
        await case.store.migrate_schema(case.session)
    assert path.read_bytes() == original
    assert case.saver.execution_queue_snapshot(case.session, case.thread).records == ()


@pytest.mark.parametrize("failure", ["version", "binding", "order", "current_fields"])
async def test_v5_invalid_input_preserves_original_and_publishes_nothing(queue_case: QueueCase, failure: str):
    from app.services.infrastructure.pending_queue_migration import (
        PendingQueueV5Migration,
    )

    case = queue_case
    records = [case.accept(), case.accept("后继")]
    path = case.legacy(records)
    header, detail = path.read_text().split("\n", 1)
    metadata, values = json.loads(header), json.loads(detail)
    if failure == "version":
        metadata["version"] = 4
    elif failure == "binding":
        values[0].pop("execution_binding")
    elif failure == "order":
        values.reverse()
    else:
        values[0]["queue_dispatch_policy"] = values[0].pop("delivery_policy")
    path.write_text(json.dumps(metadata) + "\n" + json.dumps(values) + "\n")
    original = path.read_bytes()
    with pytest.raises((RuntimeError, ValueError, KeyError)):
        PendingQueueV5Migration._read_control_snapshot(case.session, path)
    assert path.read_bytes() == original
    assert case.saver.execution_queue_snapshot(case.session, case.thread).records == ()


async def test_schema_23_to_29_preserves_original_bytes_and_requires_remaining_upgrade(queue_case: QueueCase):
    case = queue_case
    record = case.accept()
    path = case.legacy([record])
    pending_original = path.read_bytes()
    storage = case.saver._storage.storage
    original = storage.jsonl_path(case.session, thread_id=case.thread).read_bytes()
    # 隔离检验已登记的23→29步骤，不将其冒充已验收发布版或完整当前版升级链。
    import hashlib
    with storage._connect(case.thread, session_id=case.session) as connection:
        restore_schema24(connection)
        connection.execute("DROP TABLE execution_queue_pause")
        connection.executescript("DROP TRIGGER execution_queue_terminal; DROP TRIGGER execution_queue_insert_revision; "
            "DROP TRIGGER execution_queue_update_revision; DROP TABLE execution_queue; DROP TABLE execution_queue_revision;")
        connection.execute("UPDATE database_meta SET schema_version=23")
        connection.execute("UPDATE schema_migrations SET to_version=23,migration_name='rollout_sqlite_v23',migration_checksum=?",
                           (hashlib.sha256(b"rollout_sqlite_v23").hexdigest(),))
        connection.commit()
    storage.migrate_schema(case.thread, session_id=case.session, to_version=24,
                           migration_name="execution_queue_023_024", migration_sql=EXECUTION_QUEUE_SCHEMA_SQL)
    storage.migrate_schema(case.thread, session_id=case.session, to_version=25,
                           migration_name="skill_selection_024_025", migration_sql=SKILL_SELECTION_MIGRATION_SQL)

    storage.migrate_schema(
        case.thread, session_id=case.session, to_version=26,
        migration_name="view_creation_025_026", migration_sql=VIEW_CREATION_MIGRATION_SQL,
    )
    storage.migrate_schema(
        case.thread, session_id=case.session, to_version=27,
        migration_name="execution_queue_026_027", migration_sql=EXECUTION_SCHEDULING_MIGRATION_SQL,
    )
    storage.migrate_schema(
        case.thread, session_id=case.session, to_version=28,
        migration_name="team_observations_027_028", migration_sql=TEAM_OBSERVATIONS_MIGRATION_SQL,
    )
    storage.migrate_schema(
        case.thread, session_id=case.session, to_version=29,
        migration_name="execution_pause_028_029", migration_sql=EXECUTION_PAUSE_SCHEMA_SQL,
    )
    with storage._connect(case.thread, session_id=case.session) as connection:
        assert connection.execute("SELECT schema_version FROM database_meta").fetchone() == (29,)
        assert connection.execute("SELECT COUNT(*) FROM execution_queue").fetchone() == (0,)
    # 旧有序迁移保留历史结构；未登记的 v5→当前转换在写库前拒绝。
    with pytest.raises(RuntimeError, match="pending-migration-unsupported"):
        await case.store.migrate_schema(case.session)
    assert path.read_bytes() == pending_original
    assert storage.jsonl_path(case.session, thread_id=case.thread).read_bytes() == original


async def test_missing_frozen_queue_rejects_startup_instead_of_losing_old_active(queue_case: QueueCase):
    case = queue_case
    record = case.accept()
    storage = case.saver._storage.storage
    original = storage.jsonl_path(case.session, thread_id=case.thread).read_bytes()
    with storage._connect(case.thread, session_id=case.session) as connection:
        connection.execute("DELETE FROM execution_queue")
        connection.commit()
    assert case.saver.execution_queue_snapshot(case.session, case.thread).records == ()
    with pytest.raises(RuntimeError, match="缺少冻结队列输入"):
        case.saver.execution_queue_snapshot(case.session, case.thread, validate_inputs=True)
    with pytest.raises(RuntimeError, match="artifact=execution_queue") as rejected:
        await case.store.records()
    assert "缺少冻结队列输入" in str(rejected.value.__cause__)
    assert str(storage.root(case.session, thread_id=case.thread)) not in str(rejected.value)
    assert storage.jsonl_path(case.session, thread_id=case.thread).read_bytes() == original
    # 版本通知不表示输入已验收；真正消费仍须经过上面的完整拒绝边界。
    assert await case.store.snapshot_version(case.session, thread_id=case.thread) == case.saver.execution_queue_snapshot(
        case.session, case.thread,
    ).revision
    # 原程序明确结算后才可继续，不能由恢复检查擅自取消或重建原执行。
    admission = record.cursor.admission
    assert case.saver.execution_admission_for_job(case.session, thread_id=case.thread,
        job_id=admission.job_id) == admission
    case.saver.mark_job_terminal_status(session_id=case.session, thread_id=case.thread,
        job_id=admission.job_id, status="cancelled")
    assert await case.store.records() == ()


async def test_control_error_exposes_logical_owner_without_native_path(queue_case: QueueCase, monkeypatch):
    case = queue_case
    case.accept()
    native = str(case.workspace.session_dir(case.session) / "private-index.sqlite")

    def reject(session_id: str, thread_id: str, *, validate_inputs: bool = False, include_composer_payloads: bool = False):
        raise OSError(5, "队列读取失败", native)

    monkeypatch.setattr(case.saver, "execution_queue_snapshot", reject)
    with pytest.raises(OSError) as failure:
        await case.store.records()
    assert case.session in str(failure.value) and case.thread in str(failure.value)
    assert "artifact=execution_queue" in str(failure.value) and "errno=5" in str(failure.value)
    assert native not in str(failure.value) and "private-index.sqlite" not in str(failure.value)
    assert failure.value.__cause__.filename == native
