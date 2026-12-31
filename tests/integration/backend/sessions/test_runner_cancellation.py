"""真实 Saver 与 Job.control 的取消、终态和重启 owner 验收。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.graph.message import add_messages

from app.abstractions.turn_terminal_status import ToolResultCompletion
from app.agents.execution_checkpoint import (
    checkpoint_accepted_execution_input,
)
from app.agents.graph_binding import compute_capability_profile_hash
from app.agents.tools.extension_invocation import (
    create_extension_catalog_resolver_from_tools,
    create_extension_tool_invoker_tool,
)
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_prefixed_id
from app.core.path_utils import get_session_path_resolver, workspace_context
from app.core.session_catalog_store import SessionCatalogStore
from app.core.session_control_store import SessionControlStore
from app.core.session_thread_context import session_thread_owner_scope
from app.core.thread_creation import ThreadCreationService
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    InternalExecutionIntent,
)
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.event import JobStartedEvent, JobStartedPayload
from app.schemas.internal_v2.common import JobStatus
from app.schemas.internal_v2.job import JobControlRequest
from app.services.infrastructure.message_stream_store import (
    RECOVERED_TOOL_RESULT_UNKNOWN,
    MessageStreamNotFoundError,
    MessageStreamStore,
    MessageStreamWriter,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.orchestration.execution.stream_bindings import CanonicalItemSink
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from app.services.orchestration.workspace_runtime_lifecycle import (
    WorkspaceRuntimeLifecycleService,
)
from tests.support.api_helpers import running_job_dispatch_snapshot
from tests.support.rollout.execution import (
    RunnerCase,
    _admit,
    _facts,
    _session,
    _start_job,
)
from tests.support.rollout.execution import (
    runner_case as runner_case,  # noqa: PLC0414 - pytest fixture
)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "internal"])
@pytest.mark.parametrize("window", ["input_consumption", "admission_read"])
async def test_job_cancel_waits_for_execution_input_and_admission_reads(
    runner_case: RunnerCase,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
    window: str,
) -> None:
    session_id, thread_id = await _session(runner_case)
    entered, release = threading.Event(), threading.Event()
    if window == "input_consumption":
        from app.services.orchestration.execution import runner

        original = runner.checkpoint_accepted_execution_input

        def blocked_write(*args, **kwargs):
            if threading.current_thread() is not threading.main_thread() and not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("测试 Saver writer 屏障未释放")
            return original(*args, **kwargs)

        monkeypatch.setattr(runner, "checkpoint_accepted_execution_input", blocked_write)
    else:
        from app.services.orchestration.execution import runner

        input_consumption = threading.local()
        original_write = runner.checkpoint_accepted_execution_input

        def mark_input_consumption(*args, **kwargs):
            input_consumption.active = True
            try:
                return original_write(*args, **kwargs)
            finally:
                input_consumption.active = False

        monkeypatch.setattr(
            runner, "checkpoint_accepted_execution_input", mark_input_consumption
        )
        reader_name = "accepted_user_message" if origin == "user" else "accepted_internal_message"
        original = getattr(runner_case.saver, reader_name)

        def blocked_read(*args, **kwargs):
            if (
                getattr(input_consumption, "active", False)
                and threading.current_thread() is not threading.main_thread()
                and not entered.is_set()
            ):
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("测试 admission 读取屏障未释放")
            return original(*args, **kwargs)

        monkeypatch.setattr(
            runner_case.saver, reader_name, blocked_read
        )
    job = await _start_job(runner_case, origin, session_id, thread_id)
    try:
        assert await asyncio.to_thread(entered.wait, 3), (job.status, job.error_message)
        await runner_case.container.job_service.control(
            job.job_id, JobControlRequest(action="cancel")
        )
        await asyncio.sleep(0.08)
        await runner_case.container.job_service.control(
            job.job_id, JobControlRequest(action="cancel")
        )
        await asyncio.sleep(0.04)
        assert job.status == JobStatus.cancelling
        assert job.task is not None and not job.task.done()
        assert (
            runner_case.container.job_service._thread_current_job[(job.session_id, job.thread_id)]
            == job.job_id
        )
    finally:
        release.set()
        if job.task is not None:
            await asyncio.wait_for(asyncio.shield(job.task), 3)
    assert job.status == JobStatus.cancelled
    admission = runner_case.saver.execution_admission_for_job(
        job.session_id, thread_id=job.thread_id, job_id=job.job_id
    )
    executions, turns, commits = _facts(runner_case, job.session_id, job.thread_id)
    assert executions == [
        (
            admission.execution_id,
            admission.execution_origin,
            admission.turn_id,
            "cancelled",
        )
    ]
    assert turns == ([(admission.turn_id, "cancelled")] if origin == "user" else [])
    assert (job.session_id, job.thread_id) not in runner_case.container.job_service._thread_current_job
    await asyncio.sleep(0.04)
    assert _facts(runner_case, job.session_id, job.thread_id)[2] == commits


@pytest.mark.asyncio
async def test_cancel_waits_for_durable_stream_open_and_closes_returned_writer(
    runner_case: RunnerCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id, thread_id = await _session(runner_case)
    entered, release = asyncio.Event(), asyncio.Event()
    opened: list[MessageStreamWriter] = []
    original = MessageStreamWriter.commit

    async def blocked_commit(writer, event_type, payload=None):
        result = await original(writer, event_type, payload)
        if event_type == "stream.opened":
            opened.append(writer)
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(MessageStreamWriter, "commit", blocked_commit)
    job = await _start_job(runner_case, "user", session_id, thread_id)
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await runner_case.container.job_service.control(
            job.job_id, JobControlRequest(action="cancel")
        )
        await asyncio.sleep(0.08)
        await runner_case.container.job_service.control(
            job.job_id, JobControlRequest(action="cancel")
        )
        assert job.status == JobStatus.cancelling
        assert job.task is not None and not job.task.done()
    finally:
        release.set()
        if job.task is not None:
            await asyncio.wait_for(asyncio.shield(job.task), 3)
    state = await runner_case.container.message_stream_store.get_state(
        opened[0].turn_stream_id
    )
    assert state["stream_status"] == "failed"
    assert job.status == JobStatus.cancelled
    assert _facts(runner_case, job.session_id, job.thread_id)[0][0][3] == "cancelled"
    assert (
        runner_case.container.agent_execution_service.execution_scope_registry.get(
            opened[0].turn_stream_id
        )
        is None
    )


async def _settle_local_recovery_claim(case: RunnerCase, admission: ExecutionAdmission) -> None:
    """局部恢复 fixture 领取并启动原准入；无活 writer 时释放 holder，进程退出另有专项。"""
    store = case.container.execution_queue_service
    record = await store.record(admission.session_id, admission.thread_id, admission.job_id)
    claim = await store.claim(record)
    assert claim is not None
    try:
        await claim.start()
        with session_thread_owner_scope(
            MutationIntentOwner(admission.session_id, admission.thread_id),
            langgraph_thread_id=admission.thread_id,
        ):
            checkpoint_accepted_execution_input(
                checkpointer=case.saver, session_id=admission.session_id,
                thread_id=admission.thread_id, job_id=admission.job_id,
                message_id=record.input.message_id, execution_binding=record.input.execution_binding,
            )
    finally:
        await claim.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "internal"])
@pytest.mark.parametrize(
    "status,outcome", [("cancelled", "cancelled"), ("timed_out", "interrupted")]
)
async def test_control_corrects_execution_lost_and_failed_preserves_recovery(frozen_provider_activation,
    frozen_provider_wire, runner_case: RunnerCase,
    origin: str,
    status: str,
    outcome: str,
) -> None:
    session_id, thread_id = await _session(runner_case)
    admission = _admit(runner_case, session_id, thread_id, origin)
    await _settle_local_recovery_claim(runner_case, admission)
    model_call_id = str(uuid4())
    manager = ContextSourceManager(
        owner=ContextSourceOwnerKey(session_id, thread_id),
        control_state_port=runner_case.saver,
    )
    selected = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
    with (
        session_thread_owner_scope(
            MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id,
        ),
        execution_admission_scope(admission, langgraph_thread_id=thread_id),
    ):
        prepared = runner_case.saver.prepare_context_for_provider(
            session_id, thread_id,
            turn_id=admission.turn_id, execution_id=admission.execution_id,
            plan_creation_idempotency_key=f"cancellation-create:{model_call_id}",
            seal_idempotency_key=f"cancellation-seal:{model_call_id}",
            context_source_manager=manager, tool_set_supplier=lambda: selected,
            **frozen_provider_wire("runner-cancellation", "chat_completions"),
            **frozen_provider_activation(runner_case.saver, plan_creation_idempotency_key=f'cancellation-create:{model_call_id}', model_call_id=model_call_id),
        )
    assembly_id = str(prepared["assembly_id"])
    runner_case.saver.register_model_call(
        session_id,
        thread_id=thread_id,
        execution_id=admission.execution_id,
        model_call_id=model_call_id,
        assembly_id=assembly_id,
        attempt=1,
        provider="runner-cancellation",
        dispatch_state="dispatched",
    )
    runner_case.saver.mark_execution_lost(
        session_id,
        thread_id=thread_id,
        turn_id=admission.turn_id,
        execution_id=admission.execution_id,
        reason="runner_test",
    )
    assert runner_case.saver.mark_job_terminal_status(
        session_id=session_id,
        thread_id=thread_id,
        job_id=admission.job_id,
        status="failed",
    )
    assert _facts(runner_case, session_id, thread_id)[0][0][3] == "execution_lost"
    assert runner_case.saver.mark_job_terminal_status(
        session_id=session_id,
        thread_id=thread_id,
        job_id=admission.job_id,
        status=status,
    )
    executions, turns, _commits = _facts(runner_case, session_id, thread_id)
    assert executions[0][3] == outcome
    assert turns == ([(admission.turn_id, outcome)] if origin == "user" else [])
    with sqlite3.connect(
        runner_case.saver._storage.storage.root(session_id, thread_id=thread_id)
        / "index.sqlite"
    ) as connection:
        assert connection.execute(
            "SELECT status, outcome FROM context_assemblies WHERE assembly_id = ?",
            (assembly_id,),
        ).fetchone() == ("terminal", outcome)
        assert connection.execute(
            "SELECT outcome FROM model_calls WHERE model_call_id = ?", (model_call_id,)
        ).fetchone() == (outcome,)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "internal"])
@pytest.mark.parametrize("outcome", ["completed", "completed_empty"])
async def test_completed_execution_absorbs_late_job_control(
    runner_case: RunnerCase,
    frozen_provider_activation,
    frozen_provider_wire,
    origin: str,
    outcome: str,
) -> None:
    session_id, thread_id = await _session(runner_case)
    admission = _admit(runner_case, session_id, thread_id, origin)
    await _settle_local_recovery_claim(runner_case, admission)
    model_call_id = str(uuid4())
    plan_creation_idempotency_key = f"cancellation-terminal:{model_call_id}"
    manager = ContextSourceManager(
        owner=ContextSourceOwnerKey(session_id, thread_id),
        control_state_port=runner_case.saver,
    )
    selected = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
    with (
        session_thread_owner_scope(
            MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id,
        ),
        execution_admission_scope(admission, langgraph_thread_id=thread_id),
    ):
        prepared = runner_case.saver.prepare_context_for_provider(
            session_id,
            thread_id,
            turn_id=admission.turn_id,
            execution_id=admission.execution_id,
            plan_creation_idempotency_key=plan_creation_idempotency_key,
            seal_idempotency_key=f"cancellation-terminal-seal:{model_call_id}",
            context_source_manager=manager,
            tool_set_supplier=lambda: selected,
            **frozen_provider_wire("runner-cancellation", "chat_completions"),
            **frozen_provider_activation(
                runner_case.saver,
                plan_creation_idempotency_key=plan_creation_idempotency_key,
                model_call_id=model_call_id,
            ),
        )
    assembly_id = str(prepared["assembly_id"])
    runner_case.saver.register_model_call(
        session_id,
        thread_id=thread_id,
        execution_id=admission.execution_id,
        model_call_id=model_call_id,
        assembly_id=assembly_id,
        attempt=1,
        provider="runner-cancellation",
        dispatch_state="dispatched",
    )
    final_message_id = create_prefixed_id("msg")
    items = (
        LangChainMessageCodec().items_for_message(
            AIMessage(
                id=final_message_id,
                content="真实最终回复",
                response_metadata={"phase": "final_answer"},
            ),
            item_sequence=1,
            message_id=final_message_id,
            turn_id=admission.turn_id,
            execution_id=admission.execution_id,
            timestamp=datetime.now(UTC).isoformat(),
        )
        if outcome == "completed"
        else ()
    )
    runner_case.saver.converge_execution(
        session_id,
        thread_id=thread_id,
        turn_id=admission.turn_id,
        execution_id=admission.execution_id,
        outcome=outcome,
        turn_status=outcome if origin == "user" else None,
        items=items,
        final_item_id=items[0].item_id if items and origin == "user" else None,
        assembly_id=assembly_id,
    )
    before = _facts(runner_case, session_id, thread_id)
    for status in ("cancelled", "timed_out", "failed", "execution_lost"):
        assert runner_case.saver.mark_job_terminal_status(
            session_id=session_id,
            thread_id=thread_id,
            job_id=admission.job_id,
            status=status,
        )
    assert _facts(runner_case, session_id, thread_id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "internal"])
async def test_cancelled_runtime_input_failure_preserves_only_accepted_facts(
    runner_case: RunnerCase,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    session_id, thread_id = await _session(runner_case)
    entered, release = threading.Event(), threading.Event()

    def rejected_write(*_args, **_kwargs):
        entered.set()
        if not release.wait(10):
            raise TimeoutError("测试拒绝准入屏障未释放")
        raise RuntimeError("真实准入事务未提交")

    from app.services.orchestration.execution import runner

    monkeypatch.setattr(runner, "checkpoint_accepted_execution_input", rejected_write)
    job = await _start_job(runner_case, origin, session_id, thread_id)
    try:
        assert await asyncio.to_thread(entered.wait, 3), job.error_message
        await runner_case.container.job_service.control(
            job.job_id, JobControlRequest(action="cancel")
        )
        await asyncio.sleep(0.08)
        assert job.status == JobStatus.cancelling
    finally:
        release.set()
        if job.task is not None:
            await asyncio.wait_for(asyncio.shield(job.task), 3)
    assert job.status == JobStatus.cancelled
    executions, turns, _ = _facts(runner_case, session_id, thread_id)
    assert executions[0][3] == "cancelled"
    if origin == "user":
        assert turns == [(job.execution_binding.turn_id, "cancelled")]
        assert runner_case.saver.accepted_user_message(
            session_id, thread_id=thread_id, job_id=job.job_id, message_id=job.message_id,
        )[1].content == "真实准入输入"
    else:
        assert turns == []
        assert runner_case.saver.accepted_internal_message(
            session_id, thread_id=thread_id, job_id=job.job_id, message_id=job.message_id, intent=job.execution_binding,
        )[1].content == job.message


@pytest.mark.asyncio
async def test_trace_diagnostics_reject_same_job_started_owner_drift(
    runner_case: RunnerCase,
) -> None:
    session_id, thread_id = await _session(runner_case)
    for owner_thread in (thread_id, create_prefixed_id("thr")):
        await runner_case.container.trace_event_store.append(
            session_id,
            JobStartedEvent(
                event_id=create_prefixed_id("evt"),
                job_id="job-owner-conflict",
                timestamp=datetime.now(UTC),
                payload=JobStartedPayload(
                    session_id=session_id,
                    thread_id=owner_thread,
                    dispatch=running_job_dispatch_snapshot(
                        session_id, owner_thread, "job-owner-conflict",
                        queued_job_count=0, queue_snapshot_version=0,
                    ),
                ),
            ),
        )
    trace = runner_case.container.trace_event_store
    with pytest.raises(RuntimeError, match="Thread 归属漂移"):
        trace.event_threads(session_id, trace.read_events(session_id))


@pytest.mark.asyncio
async def test_trace_diagnostics_reject_started_event_missing_owner(
    runner_case: RunnerCase,
) -> None:
    session_id, _thread_id = await _session(runner_case)
    trace_file = (
        runner_case.container.session_service.path_resolver.resolve_session_node(
            session_id
        )
        / "logs"
        / "traces"
        / "trace.sqlite"
    )
    trace_file.parent.mkdir(parents=True, exist_ok=True)
    from tests.support.trace_storage import inject_trace_record
    inject_trace_record(trace_file,
        json.dumps(
            {
                "event_id": create_prefixed_id("evt"),
                "job_id": "job-missing-owner",
                "timestamp": datetime.now(UTC).isoformat(),
                "type": "job_started",
                "payload": {"session_id": session_id},
            }
        )
        + "\n",
    )
    with pytest.raises(RuntimeError, match="Trace 事件协议无效"):
        runner_case.container.trace_event_store.read_events(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "internal"])
async def test_failed_before_admission_does_not_create_execution_or_turn(
    runner_case: RunnerCase,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    session_id, thread_id = await _session(runner_case)

    def reject(*_args, **_kwargs):
        raise RuntimeError("明确拒绝准入")

    monkeypatch.setattr(
        runner_case.saver,
        "accept_turn" if origin == "user" else "admit_internal_execution",
        reject,
    )
    with pytest.raises(RuntimeError, match="明确拒绝准入"):
        await _start_job(runner_case, origin, session_id, thread_id)
    assert runner_case.container.job_service._jobs == {}
    assert _facts(runner_case, session_id, thread_id)[:2] == ([], [])


@pytest.mark.asyncio
async def test_restart_restores_original_child_before_provider_dispatch(
    runner_case: RunnerCase,
) -> None:
    session_id, main_thread_id = await _session(runner_case)
    sessions_root = runner_case.workspace / ".bkyd" / "sessions"
    control = SessionControlStore(
        get_session_path_resolver(sessions_root).resolve_session_node(session_id)
        / "session-control.sqlite"
    )
    profile = {"thread_role": "child", "goal_enabled": False}
    graph = {
        "graph_id": "deep-agent",
        "graph_revision": 1,
        "graph_schema_hash": "sha256:" + "a" * 64,
        "capability_profile_hash": compute_capability_profile_hash(
            capability_profile=profile
        ),
    }
    try:
        child = await ThreadCreationService(
            store=SessionCatalogStore(
                runner_case.workspace
                / ".bkyd"
                / "navigation"
                / "session-catalog.sqlite",
                sessions_root,
            ),
            control_store=control,
            sessions_root=sessions_root,
            workspace_id=runner_case.container.workspace_service.workspace_id,
            compute_capability_profile_hash=compute_capability_profile_hash,
        ).create(
            idempotency_key="runner-child-restart",
            session_id=session_id,
            thread_id=None,
            delegation_id=None,
            initial_state="idle",
            session_metadata={
                "graph_binding": graph,
                "capability_profile": profile,
                "task_seed": None,
                "task_reference": None,
            },
            artifact_manifest={},
        )
    finally:
        control.close()
    assert child.child_thread_id != main_thread_id
    admission = _admit(runner_case, session_id, child.child_thread_id, "internal")
    await runner_case.container.trace_event_store.append(
        session_id,
        JobStartedEvent(
            event_id=create_prefixed_id("evt"),
            job_id=admission.job_id,
            timestamp=datetime.now(UTC),
            payload=JobStartedPayload(
                session_id=session_id,
                thread_id=child.child_thread_id,
                dispatch=running_job_dispatch_snapshot(
                    session_id, child.child_thread_id, admission.job_id,
                    queued_job_count=0, queue_snapshot_version=0,
                ),
            ),
        ),
    )
    restarted = RolloutCheckpointSaver(sessions_root)
    runtime = WorkspaceRuntimeLifecycleService(
        workspace_id=runner_case.container.workspace_service.workspace_id,
        job_service=runner_case.container.job_service,
        background_task_registry=runner_case.container.background_task_registry,
        trace_event_store=runner_case.container.trace_event_store,
        message_stream_store=runner_case.container.message_stream_store,
        terminal_status_writer=restarted,
        pending_tool_checkpoint_id=runner_case.container.agent_execution_service.pending_tool_checkpoint_id,
        execution_queue_service=runner_case.container.execution_queue_service,
    )
    await _settle_local_recovery_claim(runner_case, admission)
    try:
        assert await runtime.reconcile_stale_executions(session_id, child.child_thread_id) == 0
        restored = runner_case.container.job_service._jobs[admission.job_id]
        assert (restored.session_id, restored.thread_id) == (session_id, child.child_thread_id)
        assert restored.execution_binding.execution_id == admission.execution_id
        assert restored.queue_claim is not None and restored.task is None
        assert _facts(runner_case, session_id, child.child_thread_id)[0] == [
            (admission.execution_id, "internal", None, "unknown")
        ]
        assert _facts(runner_case, session_id, child.child_thread_id)[1] == []
    finally:
        with workspace_context(
            runner_case.container.workspace_id, runner_case.workspace,
            session_catalog=runner_case.container.session_catalog,
        ):
            await runner_case.container.job_service.force_interrupt_active(reason="test_recovery_teardown")
            await runner_case.container.job_service.drain_finalizations()


@pytest.fixture
async def started_tool_attempt(
    request: pytest.FixtureRequest, runner_case: RunnerCase, frozen_provider_activation, frozen_provider_wire,
    registered_tool_set_producer_factory,
):
    """真实准入、prepare、双 carrier checkpoint 与持久 tool.started。"""
    session_id, thread_id = await _session(runner_case)
    admission = _admit(runner_case, session_id, thread_id, "user")
    await _settle_local_recovery_claim(runner_case, admission)
    assert admission.turn_id is not None
    owner = MutationIntentOwner(session_id, thread_id)
    saver = runner_case.saver
    provider_id, tool_name = "recovery-original-call", "invoke_extension_tool"
    arguments = {"tool_name": "task", "arguments": {}}
    provider_parameters = frozen_provider_wire("history-fixture", "chat_completions")
    with (
        session_thread_owner_scope(owner, langgraph_thread_id=thread_id),
        execution_admission_scope(admission, langgraph_thread_id=thread_id),
    ):
        manager = ContextSourceManager(
            owner=ContextSourceOwnerKey(session_id, thread_id), control_state_port=saver,
        )
        envelope = create_extension_tool_invoker_tool(
            [], catalog_binding_resolver=create_extension_catalog_resolver_from_tools([]),
        )
        producer = registered_tool_set_producer_factory([envelope])
        producer.freeze_structured_output_tools({})
        selected = producer.snapshot()
        assert selected.tool_names == (tool_name,)
        prepared = saver.prepare_context_for_provider(
            session_id, thread_id, turn_id=admission.turn_id, execution_id=admission.execution_id,
            plan_creation_idempotency_key="tool-recovery-original", seal_idempotency_key="tool-recovery-original-seal",
            context_source_manager=manager, tool_set_supplier=lambda: selected,
            **provider_parameters,
            **frozen_provider_activation(saver, plan_creation_idempotency_key="tool-recovery-original"),
        )
        assert prepared["tools"] == list(selected.tools)
        snapshot = prepared["snapshot"]

        async def register(model_call_id: str, attempt: int, _model: str) -> str:
            saver.register_model_call(
                session_id, thread_id=thread_id, execution_id=admission.execution_id,
                model_call_id=model_call_id, assembly_id=snapshot.assembly_id,
                attempt=attempt, provider="history-fixture", dispatch_state="dispatched",
            )
            return admission.execution_id

        writer = await runner_case.container.message_stream_store.open(
            session_id=session_id, thread_id=thread_id, turn_id=admission.turn_id,
            job_id=admission.job_id, execution_id=admission.execution_id,
        )
        sink = CanonicalItemSink(
            saver, session_id=session_id, thread_id=thread_id, checkpoint_ns="",
        )
        stream = MessageStreamRuntime(
            writer, canonical_item_sink=sink.append,
            tool_result_sink=sink.complete_tool_result,
            canonical_turn_id=admission.turn_id, model_call_registrar=register,
        )
        await stream.start_model(snapshot.model_call_id, "history-fixture")
        await stream.accept_message_chunk(AIMessageChunk(
            content="", tool_call_chunks=[{
                "id": provider_id, "name": tool_name,
                "args": json.dumps(arguments), "index": 0,
            }],
        ), model_call_id=snapshot.model_call_id)
        await stream.prepare_tool_execution(snapshot.model_call_id)
        root, = (
            item for item in saver._storage.storage.read_items(session_id, thread_id)
            if item.semantic_kind == "user_input"
        )
        codec = LangChainMessageCodec()
        user = codec.from_dict(codec.project_message((root,)))
        assert root.turn_id == admission.turn_id
        assert isinstance(user, HumanMessage)
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = {"messages": [
            user,
            AIMessage(
                content="", id="recovery-checkpoint-call",
                tool_calls=[{"id": provider_id, "name": tool_name, "args": arguments}],
                response_metadata={"model_call_id": snapshot.model_call_id},
            ),
        ]}
        checkpoint["channel_versions"] = {"messages": "2"}
        checkpoint["updated_channels"] = ["messages"]
        fixed = saver.put(build_checkpoint_config(thread_id), checkpoint, {"source": "unit"}, {"messages": "2"})
        frozen = saver.get_tuple(fixed).checkpoint
        call_id = stream.claim_tool_call_id(snapshot.model_call_id, provider_id)
        assert call_id == f"{snapshot.model_call_id}:tool-call:{provider_id}"
        attempt_id = str(uuid4())
        if getattr(getattr(request.node, "callspec", None), "params", {}).get("committed_outcome") != "not_started":
            await stream.start_tool(
                tool_execution_id=attempt_id, tool_call_id=call_id, tool_name="task",
                started_at=datetime.now(UTC).isoformat(),
            )
    await runner_case.container.trace_event_store.append(session_id, JobStartedEvent(
        event_id=create_prefixed_id("evt"), job_id=admission.job_id, timestamp=datetime.now(UTC),
        payload=JobStartedPayload(
            session_id=session_id,
            thread_id=thread_id,
            dispatch=running_job_dispatch_snapshot(
                session_id, thread_id, admission.job_id,
                queued_job_count=0, queue_snapshot_version=0,
            ),
        ),
    ))
    completion = ToolResultCompletion(
        model_call_id=snapshot.model_call_id, tool_call_id=call_id,
        tool_invocation_id=f"tool-invocation:{snapshot.model_call_id}:{provider_id}",
        tool_attempt_id=attempt_id, tool_name="task",
        content=RECOVERED_TOOL_RESULT_UNKNOWN, tool_outcome="unknown",
    )
    return admission, completion, writer.turn_stream_id, fixed, frozen, selected, provider_parameters, stream


@pytest.mark.asyncio
@pytest.mark.parametrize("committed_outcome", [
    "not_started", None, "success", "failure", "cancelled", "unknown",
    "request_success", "request_failure", "request_cancelled", "request_unknown", "request_structured",
])
async def test_restart_closes_original_tool_attempt_before_internal_prepare(
    runner_case: RunnerCase, started_tool_attempt,
    frozen_provider_activation,
    committed_outcome: str | None,
) -> None:
    """冷恢复不重放工具、不覆盖真终态，后继 internal 的真实 prepare 配对闭合。"""
    admission, completion, stream_id, fixed, frozen, selected, provider_parameters, _stream = started_tool_attempt
    session_id, thread_id = admission.session_id, admission.thread_id
    started_events = await runner_case.container.message_stream_store.list_events(
        session_id=session_id, turn_stream_id=stream_id,
    )
    not_started = committed_outcome == "not_started"
    starts = [event for event in started_events if event["type"] == "tool.started"]
    if not_started:
        assert not starts
    else:
        started_event, = starts
        assert started_event["tool_attempt_id"] == completion.tool_attempt_id
    sessions_root = runner_case.workspace / ".bkyd" / "sessions"
    request_first = committed_outcome is not None and committed_outcome.startswith("request_")
    outcome = committed_outcome.removeprefix("request_") if request_first else committed_outcome or "unknown"
    structured = outcome == "structured"
    outcome = "success" if structured else outcome
    content = RECOVERED_TOOL_RESULT_UNKNOWN if committed_outcome is None else f"原工具终态：{outcome}"
    projected_content = content
    if structured:
        content = "原始第一块原始第二块"
        projected_content = [{"type": "text", "text": "原始第一块"}, {"type": "text", "text": "原始第二块"}]
    carrier = None
    if request_first:
        # 真实 checkpoint writer 可先于外层 on_tool_end/下一次请求边界落盘。
        # A 已来自原 tool.started；P 是独立的 LangGraph message ID。
        message = ToolMessage(
            id="recovery-request-result", tool_call_id="recovery-original-call", name="task",
            content=projected_content, status="success" if outcome == "success" else "error",
            response_metadata={"tool_outcome": outcome, "execution_confirmed": outcome != "unknown"},
        )
        assert message.id != completion.tool_attempt_id
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = {"messages": [*frozen["channel_values"]["messages"], message]}
        checkpoint["channel_versions"] = {"messages": "3"}
        checkpoint["updated_channels"] = ["messages"]
        with (
            session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id),
            execution_admission_scope(admission, langgraph_thread_id=thread_id),
        ):
            runner_case.saver.put(fixed, checkpoint, {"source": "loop"}, {"messages": "3"})
        carrier, = [item for item in runner_case.saver._storage.storage.read_items(session_id, thread_id)
                    if item.semantic_kind == "tool_result"]
        assert carrier.item_id == f"item-{message.id}"
        assert carrier.projection_identity.projection_message_id == message.id
        assert "tool_attempt_id" not in carrier.payload
        original_events = await runner_case.container.message_stream_store.list_events(
            session_id=session_id, turn_stream_id=stream_id,
        )
        assert [event["tool_attempt_id"] for event in original_events if event["type"] == "tool.started"] == [completion.tool_attempt_id]
        assert not [event for event in original_events if event["type"] == "tool.completed"]
        committed = None
    elif committed_outcome is not None and not not_started:
        # 模拟 canonical 已提交、tool.completed 镜像尚未写入时崩溃。
        committed = runner_case.saver.commit_tool_result(
            session_id=session_id, thread_id=thread_id, job_id=admission.job_id,
            completion=replace(completion, content=content, tool_outcome=outcome),
        )
    else:
        committed = None
    jsonl_path = runner_case.saver._storage.storage.jsonl_path(session_id, thread_id=thread_id)
    original_bytes = jsonl_path.read_bytes()
    restarted = RolloutCheckpointSaver(sessions_root)
    cold_streams = MessageStreamStore(
        path_resolver=get_session_path_resolver(sessions_root),
        workspace_id=runner_case.container.workspace_service.workspace_id,
    )
    with pytest.raises(MessageStreamNotFoundError, match="消息流不存在"):
        await cold_streams.list_events(session_id=session_id, turn_stream_id=create_prefixed_id("strm"))
    runtime = WorkspaceRuntimeLifecycleService(
        workspace_id=runner_case.container.workspace_service.workspace_id,
        job_service=runner_case.container.job_service,
        background_task_registry=runner_case.container.background_task_registry,
        trace_event_store=runner_case.container.trace_event_store,
        message_stream_store=cold_streams, terminal_status_writer=restarted,
        pending_tool_checkpoint_id=runner_case.container.agent_execution_service.pending_tool_checkpoint_id,
        execution_queue_service=runner_case.container.execution_queue_service,
    )
    assert await runtime.reconcile_stale_executions(session_id, thread_id) == 2
    terminals = [item for item in restarted._storage.storage.read_items(session_id, thread_id)
                 if item.semantic_kind == "tool_result"]
    assert jsonl_path.read_bytes().startswith(original_bytes)
    appended = [json.loads(line) for line in jsonl_path.read_bytes()[len(original_bytes):].splitlines()]
    assert [row["semantic_kind"] for row in appended] == (
        ["runtime_notice"] if not_started or committed is not None else ["tool_result", "runtime_notice"]
    )
    assert appended[-1]["item_id"] == f"item-checkpoint:execution_lost:{admission.execution_id}"
    if not_started:
        assert terminals == []
        with restarted._storage.storage.read_connection(session_id, thread_id) as connection:
            assert connection.execute(
                "SELECT outcome FROM model_calls WHERE model_call_id=?", (completion.model_call_id,),
            ).fetchone() == ("unknown",)
    else:
        assert len(terminals) == (2 if carrier is not None else 1)
        terminal, = [item for item in terminals if item.item_id == completion.item_id]
        if carrier is not None:
            restored_carrier, = [item for item in terminals if item.item_id != completion.item_id]
            assert restored_carrier.to_dict() == carrier.to_dict()
        assert terminal.item_id == completion.item_id
        assert terminal.turn_id == admission.turn_id
        assert terminal.projection_identity.model_call_id == completion.model_call_id
        assert terminal.producer_ref == {
            "producer_kind": "tool", "producer_id": completion.tool_attempt_id,
            "invocation_id": completion.model_call_id,
        }
        expected_payload = {
            "tool_call_id": completion.tool_call_id,
            "tool_invocation_id": completion.tool_invocation_id,
            "tool_attempt_id": completion.tool_attempt_id,
            "result_id": completion.tool_attempt_id, "name": "invoke_extension_tool",
            "content": projected_content, "tool_outcome": outcome,
            "execution_confirmed": outcome != "unknown",
        }
        if committed is None:
            expected_payload["tool_execution"] = {
                "session_id": session_id, "thread_id": thread_id, "turn_stream_id": stream_id,
                "tool_invocation_id": completion.tool_invocation_id,
                "tool_attempt_id": completion.tool_attempt_id, "tool_execution_id": completion.tool_attempt_id,
                "started_seq": started_event["event_seq"], "started_at": started_event["payload"]["started_at"],
                "execution_completed_at": None, "status": "completed", "outcome": "outcome_unknown",
            }
        assert terminal.payload == expected_payload
        if committed is not None:
            assert terminal.to_dict() == committed.to_dict()
        with restarted._storage.storage.read_connection(session_id, thread_id) as connection:
            assert connection.execute(
                "SELECT execution_id,turn_id FROM item_catalog WHERE item_id=?", (terminal.item_id,),
            ).fetchone() == (admission.execution_id, admission.turn_id)
            assert connection.execute(
                "SELECT outcome FROM model_calls WHERE model_call_id=?", (completion.model_call_id,),
            ).fetchone() == ("unknown",)
    assert _facts(runner_case, session_id, thread_id)[0][0][3] == "execution_lost"
    events = await cold_streams.list_events(session_id=session_id, turn_stream_id=stream_id)
    completed = [event for event in events if event["type"] == "tool.completed"]
    if not_started:
        assert completed == []
    else:
        assert len(completed) == 1
        event, = completed
        assert event["event_id"] == f"tool-terminal:{terminal.item_id}"
        assert event["tool_attempt_id"] == completion.tool_attempt_id
        assert event["payload"]["result"] == projected_content
        assert event["payload"]["outcome"] == (
            "outcome_unknown" if outcome == "unknown" else "success" if outcome == "success" else "provider_error"
        )
        assert event["payload"]["completion_reason"] == (
            "execution_lost" if outcome == "unknown" else "user_interrupt" if outcome == "cancelled" else "tool_completed"
        )
        assert event["event_seq"] < events[-1]["event_seq"]
    assert events[-1]["type"] == "stream.failed"
    recovered_bytes = jsonl_path.read_bytes()
    assert await runtime.reconcile_stale_executions(session_id, thread_id) == 0
    assert jsonl_path.read_bytes() == recovered_bytes
    reopened = await cold_streams.open_existing(
        session_id=session_id, thread_id=thread_id,
        turn_id=admission.turn_id, turn_stream_id=stream_id,
    )
    assert reopened.turn_stream_id == stream_id
    # 再次启动只恢复持久化的控制终态。工具完成展示属于原展示代，正文由下方冷读核验。
    restored_terminal, = await cold_streams.list_events(session_id=session_id, turn_stream_id=stream_id)
    assert restored_terminal == {**events[-1], "event_seq": 1}

    following = _admit(runner_case, session_id, thread_id, "internal")
    assert following.turn_id is None and following.execution_id != admission.execution_id
    await _settle_local_recovery_claim(runner_case, following)
    cold = RolloutCheckpointSaver(sessions_root)
    with (
        session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id),
        execution_admission_scope(following, langgraph_thread_id=thread_id),
    ):
        restored = cold.get_tuple(build_checkpoint_config(thread_id))
        assert restored is not None
        restored_messages = restored.checkpoint["channel_values"]["messages"]
        results = [message for message in restored_messages if isinstance(message, ToolMessage)]
        if not_started:
            assert results == []
            assert not [message for message in restored_messages if isinstance(message, AIMessage) and message.tool_calls]
        else:
            assert len(results) == 1
            assert results[0].content == projected_content
            assert results[0].tool_call_id == "recovery-original-call"
            assert results[0].status == ("success" if outcome == "success" else "error")
            assert results[0].response_metadata["execution_confirmed"] is (outcome != "unknown")
        with cold._storage.storage.read_connection(session_id, thread_id) as connection:
            (notice_id,), = connection.execute(
                "SELECT item_id FROM item_catalog WHERE execution_id=? AND semantic_kind='runtime_notice'",
                (following.execution_id,),
            ).fetchall()
            notice, = cold._storage.storage.read_items(
                session_id, thread_id, item_ids=(notice_id,), connection=connection,
            )
        message_id = notice.producer_ref["producer_id"]
        internal_input = cold.accepted_internal_message(
            session_id, thread_id=thread_id, job_id=following.job_id, message_id=message_id,
            intent=InternalExecutionIntent(
                message_id=message_id, execution_id=following.execution_id,
                admission_idempotency_key=following.admission_idempotency_key,
            ),
        )[1]
        # 与 graph 的消息 reducer 一致：先恢复 checkpoint，再合入本次已接受输入。
        request_messages = tuple(add_messages(restored_messages, [internal_input]))
        frozen_request_messages = [message.model_dump(mode="json") for message in request_messages]
        expected = ["human", "human"] if not_started else ["human", "ai", "tool", "human"]
        assert [message.type for message in request_messages] == expected
        assert request_messages[-1].id == message_id
        manager = ContextSourceManager(
            owner=ContextSourceOwnerKey(session_id, thread_id), control_state_port=cold,
        )
        prepare_key = "tool-recovery-following-internal"
        activation = frozen_provider_activation(cold, plan_creation_idempotency_key=prepare_key)
        for _ in range(2):
            prepared = cold.prepare_context_for_provider(
                session_id, thread_id, turn_id=None, execution_id=following.execution_id,
                plan_creation_idempotency_key=prepare_key, seal_idempotency_key=f"seal:{prepare_key}",
                request_messages=request_messages, exact_replay=True,
                context_source_manager=manager, tool_set_supplier=lambda: selected,
                **provider_parameters, **activation,
            )
            snapshot = prepared["snapshot"]
            assert (snapshot.session_id, snapshot.thread_id, snapshot.execution_id, snapshot.turn_id) == (
                session_id, thread_id, following.execution_id, None,
            )
            assert snapshot.model_call_id != completion.model_call_id
            assert snapshot.provider_version == provider_parameters["provider_version"]
            assert snapshot.target_format == provider_parameters["target_format"]
            assert prepared["tools"] == list(selected.tools)
            prepared_results = [message for message in prepared["messages"] if isinstance(message, ToolMessage)]
            assert len(prepared_results) == 1
            assert str(prepared["messages"]).count("上一次执行异常中止") == 1
            if not_started:
                assert prepared_results[0].tool_call_id == "recovery-original-call"
                assert json.loads(prepared_results[0].content)["error"]["code"] == "tool_not_started"
                assert prepared_results[0].status == "error"
            else:
                assert prepared_results[0].content == projected_content
                assert prepared_results[0].response_metadata["tool_outcome"] == outcome
            assert [message.model_dump(mode="json") for message in request_messages] == frozen_request_messages
        recovered_terminals = [item for item in cold._storage.storage.read_items(session_id, thread_id)
                               if item.semantic_kind == "tool_result"]
        assert [item.to_dict() for item in recovered_terminals] == [item.to_dict() for item in terminals]
    with session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id):
        assert cold.get_tuple(fixed).checkpoint == frozen
    assert jsonl_path.read_bytes().startswith(recovered_bytes)


@pytest.mark.asyncio
async def test_request_tool_message_commits_only_the_real_started_attempt(
    runner_case: RunnerCase, started_tool_attempt,
) -> None:
    """请求先到仍先提交原 A，P 随 checkpoint 独立保留，迟到 end 不造第二 attempt。"""
    admission, completion, stream_id, fixed, frozen, _selected, _parameters, stream = started_tool_attempt
    session_id, thread_id = admission.session_id, admission.thread_id
    message = ToolMessage(
        id="request-before-tool-end", tool_call_id="recovery-original-call",
        name="task", content="请求边界的真实结果", status="success",
    )
    with (
        session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id),
        execution_admission_scope(admission, langgraph_thread_id=thread_id),
    ):
        await stream.complete_tool_from_message(message, model_call_id=completion.model_call_id)
        actual, = [item for item in runner_case.saver._storage.storage.read_items(session_id, thread_id)
                   if item.semantic_kind == "tool_result"]
        assert actual.item_id == completion.item_id
        assert actual.payload["tool_attempt_id"] == completion.tool_attempt_id
        assert actual.payload["content"] == message.content
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = {"messages": [*frozen["channel_values"]["messages"], message]}
        checkpoint["channel_versions"] = {"messages": "3"}
        checkpoint["updated_channels"] = ["messages"]
        runner_case.saver.put(fixed, checkpoint, {"source": "loop"}, {"messages": "3"})
        await stream.complete_tool(
            tool_execution_id=completion.tool_attempt_id, tool_call_id=completion.tool_call_id,
            tool_name="task", status="succeeded", result=message.content,
        )
    results = [item for item in runner_case.saver._storage.storage.read_items(session_id, thread_id)
               if item.semantic_kind == "tool_result"]
    assert [item.item_id for item in results] == [completion.item_id, f"item-{message.id}"]
    assert results[0].to_dict() == actual.to_dict()
    assert results[1].projection_identity.projection_message_id == message.id
    events = await runner_case.container.message_stream_store.list_events(
        session_id=session_id, turn_stream_id=stream_id,
    )
    completed = [event for event in events if event["type"] == "tool.completed"]
    assert len(completed) == 1
    assert completed[0]["tool_attempt_id"] == completion.tool_attempt_id
    assert completed[0]["payload"]["result"] == message.content
