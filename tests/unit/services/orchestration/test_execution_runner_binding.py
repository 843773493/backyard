from __future__ import annotations

import asyncio
import errno
import logging
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessageChunk

from app.abstractions.turn_terminal_status import ToolResultCompletion
from app.core.failures import public_error
from app.core.job_event_bus import EventType
from app.core.session_interrupt_state import JobInterrupt
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    InternalExecutionIntent,
    TurnExecutionIdentity,
)
from app.services.orchestration.execution.failures import (
    handle_execution_cancelled,
    handle_execution_failure,
)
from app.services.orchestration.execution.runner import (
    ExecutionRunner,
    apply_queued_reasoning_effort,
)
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from tests.support.diagnostic_failures import DiagnosticFailure


def test_composer_reasoning_effort_overrides_only_when_selected():
    plan = {"model_plan_id": "plan", "reasoning_effort": "low"}
    assert apply_queued_reasoning_effort(plan, None) is plan
    assert apply_queued_reasoning_effort(plan, "xhigh") == {
        "model_plan_id": "plan", "reasoning_effort": "xhigh",
    }


@pytest.fixture
def user_admission() -> ExecutionAdmission:
    return ExecutionAdmission(
        session_id="session", thread_id="thread", job_id="job", turn_id="turn",
        execution_id="execution", admission_idempotency_key="admission",
        execution_origin="turn",
    )


@pytest.fixture
def internal_admission() -> ExecutionAdmission:
    return ExecutionAdmission(
        session_id="session", thread_id="thread", job_id="job_internal", turn_id=None,
        execution_id="execution_internal", admission_idempotency_key="admission_internal",
        execution_origin="internal",
    )


@pytest.fixture
def diagnostic_sink(tmp_path, monkeypatch: pytest.MonkeyPatch) -> DiagnosticFailure:
    """在真实安全日志出口触发文件写入故障，不依赖已移除的原始 exc_info。"""
    blocker = tmp_path / "diagnostic-log-secret"
    blocker.write_text("普通文件不能作为日志目录")
    failure = DiagnosticFailure(blocker / "service.log")
    call_handlers = logging.Logger.callHandlers

    def emit(logger, record):
        call_handlers(logger, record)
        if failure.primary is not None and type(failure.primary).__name__ in record.getMessage():
            assert record.exc_info is None
            failure.records.append(record)
            try:
                failure.destination.write_text(record.getMessage())
            except OSError as error:
                failure.errors.append(error)
                raise

    monkeypatch.setattr(logging.Logger, "callHandlers", emit)
    return failure


async def test_failure_before_execution_is_logged_and_publishes_only_system_reason(
    tmp_path, caplog: pytest.LogCaptureFixture,
) -> None:
    missing = tmp_path / "private-execution-input"
    with pytest.raises(FileNotFoundError) as raised:
        missing.read_bytes()
    error = raised.value
    publish = AsyncMock()
    await handle_execution_failure(
        error=error, interrupt_state=SimpleNamespace(), message_stream_runtime=None,
        message_stream_writer=None, checkpointer=MagicMock(), session_id="session",
        thread_id="thread", job_id="job", admission=None,
        checkpoint_ns="", publish=publish, logger=logging.getLogger(__name__),
    )
    publish.assert_awaited_once_with(EventType.ERROR, {
        "error": f"执行系统 I/O 失败: error=FileNotFoundError, errno={error.errno}, reason={error.strerror}, filename={str(missing)!r}",
        "phase": "agent_execution",
    })
    assert str(missing) in caplog.text
    assert any("FileNotFoundError" in record.getMessage() and record.exc_info is None for record in caplog.records)


@pytest.mark.parametrize("boundary", ["before-execution", "execution", "interrupted"])
async def test_diagnostic_failure_does_not_interrupt_original_execution_settlement(
    diagnostic_sink: DiagnosticFailure, boundary: str, user_admission: ExecutionAdmission,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = OSError(errno.EIO, "执行读取失败", "/private/execution-secret")
    diagnostic_sink.primary = original
    runtime = AsyncMock()
    writer = AsyncMock()
    checkpointer = MagicMock()
    publish = AsyncMock()
    execution_id = None if boundary == "before-execution" else "execution"
    if boundary == "interrupted":
        monkeypatch.setattr(
            "app.services.orchestration.execution.failures.submit_execution_interruption_reminder",
            MagicMock(side_effect=original),
        )
        await handle_execution_cancelled(
            cancellation_error=asyncio.CancelledError(), interrupt=JobInterrupt("interrupt"),
            state=SimpleNamespace(tool_name=None), message_stream_runtime=runtime, message_stream_writer=writer,
            checkpointer=checkpointer, session_id="session", thread_id="thread", job_id="job",
            admission=user_admission, checkpoint_ns="", logger=logging.getLogger(__name__),
        )
    else:
        await handle_execution_failure(
            error=original, interrupt_state=SimpleNamespace(tool_name=None), message_stream_runtime=runtime,
            message_stream_writer=writer, checkpointer=checkpointer, session_id="session", thread_id="thread", job_id="job",
            admission=user_admission if execution_id is not None else None, checkpoint_ns="", publish=publish,
            logger=logging.getLogger(__name__),
        )
    assert len(diagnostic_sink.errors) == 1 and diagnostic_sink.errors[0].errno == errno.ENOTDIR
    assert any(str(diagnostic_sink.errors[0]) in note for note in original.__notes__)
    message = "执行系统 I/O 失败: error=OSError, errno=5, reason=执行读取失败, filename='/private/execution-secret', diagnostic_sink_error=NotADirectoryError"
    if boundary == "interrupted":
        runtime.finalize_interruption_facts.assert_awaited_once_with()
        writer.close_from_execution.assert_not_awaited()
        publish.assert_not_awaited()
        checkpointer.converge_execution.assert_not_called()
    else:
        publish.assert_awaited_once_with(EventType.ERROR, {"error": message, "phase": "agent_execution"})
        if execution_id is None:
            writer.close_from_execution.assert_not_awaited()
            runtime.fail_model.assert_not_awaited()
            checkpointer.converge_execution.assert_not_called()
        else:
            runtime.fail_model.assert_awaited_once_with(code="execution_error", message=message)
            writer.close_from_execution.assert_awaited_once_with(checkpointer, user_admission)
            checkpointer.converge_execution.assert_called_once_with(
                "session", thread_id="thread", turn_id="turn", execution_id="execution",
                outcome="failed", turn_status="failed", checkpoint_ns="",
                failure=public_error(original, code="execution_error", stage="agent_execution"),
            )
    checkpointer.mark_execution_lost.assert_not_called()
    checkpointer.execution_admission.assert_not_called()


async def test_cancelled_execution_does_not_race_the_original_interrupt_reminder(
    user_admission: ExecutionAdmission, monkeypatch: pytest.MonkeyPatch,
):
    submit = MagicMock()
    monkeypatch.setattr("app.services.orchestration.execution.failures.submit_execution_interruption_reminder", submit)
    runtime = AsyncMock()
    settled = asyncio.Event()
    persist = AsyncMock(side_effect=settled.wait)
    interrupt = JobInterrupt("intr_original", persist_reminder=persist)
    cleanup = asyncio.create_task(handle_execution_cancelled(
        cancellation_error=asyncio.CancelledError(), interrupt=interrupt,
        state=SimpleNamespace(tool_name=None), message_stream_runtime=runtime, message_stream_writer=AsyncMock(),
        checkpointer=MagicMock(), session_id="session", thread_id="thread", job_id="job",
        admission=user_admission, checkpoint_ns="", logger=logging.getLogger(__name__),
    ))
    try:
        await asyncio.sleep(0)
        assert not cleanup.done()
        submit.assert_not_called()
    finally:
        settled.set()
        await cleanup
    persist.assert_awaited_once_with()
    runtime.finalize_interruption_facts.assert_awaited_once_with()
    submit.assert_not_called()


@pytest.mark.parametrize("confirm_envelope", [False, True])
async def test_checkpoint_approval_projects_inner_or_fixed_envelope_with_original_call_ids(confirm_envelope):
    from langchain_core.messages import AIMessage, ToolCall
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph

    from app.agents.tool_confirmation_middleware import (
        ToolApprovalState,
        ToolConfirmationMiddleware,
    )
    from app.services.orchestration.execution.approval import checkpoint_approvals

    middleware = ToolConfirmationMiddleware(
        frozenset() if confirm_envelope else frozenset({"mcp__mini__echo"}),
        interrupt_on={"invoke_extension_tool": True} if confirm_envelope else {},
    )
    builder = StateGraph(ToolApprovalState)
    builder.add_node("confirm", middleware.aafter_model)
    builder.add_edge(START, "confirm")
    builder.add_edge("confirm", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config: RunnableConfig = {"configurable": {"thread_id": "approval-projection"}}
    calls = [ToolCall(name="invoke_extension_tool", args={"tool_name": "mcp__mini__echo", "arguments": {"value": "相同参数"}},
                      id=identity, type="tool_call") for identity in ("first-call", "second-call")]
    await graph.ainvoke({"messages": [AIMessage(content="", tool_calls=calls)]}, config)
    snapshot = await graph.aget_state(config)
    approval, = checkpoint_approvals(snapshot, job_id="job", session_id="session", thread_id="thread")
    assert approval.approval_id == snapshot.interrupts[0].id
    assert approval.checkpoint_id == snapshot.config.get("configurable", {})["checkpoint_id"]
    assert [action.tool_call_id for action in approval.actions] == ["first-call", "second-call"]
    assert [action.name for action in approval.actions] == ["invoke_extension_tool" if confirm_envelope else "mcp__mini__echo"] * 2
    assert [action.args for action in approval.actions] == [calls[0]["args"] if confirm_envelope else {"value": "相同参数"}] * 2


class _SnapshotConfigService:
    def get_snapshot(self) -> object:
        return "snapshot"

    def use_snapshot(self, snapshot: object):
        return nullcontext(snapshot)


@pytest.fixture
def execution_runner() -> tuple[ExecutionRunner, AsyncMock]:
    runner = ExecutionRunner(
        ports=SimpleNamespace(config_service=_SnapshotConfigService()),
        execution_scope_registry=SimpleNamespace(),
    )
    delegated_run = AsyncMock(return_value="finished")
    runner._run_execution_with_snapshot = delegated_run
    return runner, delegated_run


@pytest.fixture
def writerless_runtime(tool_result_sink: AsyncMock) -> tuple[
    MessageStreamRuntime,
    AsyncMock,
    AsyncMock,
    AsyncMock,
    AsyncMock,
]:
    canonical_sink = AsyncMock()
    registrar = AsyncMock(return_value="execution_internal")
    outcome_sink = AsyncMock()
    runtime = MessageStreamRuntime(
        None,
        canonical_item_sink=canonical_sink,
        tool_result_sink=tool_result_sink,
        canonical_turn_id=None,
        model_call_registrar=registrar,
        model_call_outcome_sink=outcome_sink,
    )
    return runtime, canonical_sink, tool_result_sink, registrar, outcome_sink


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("binding", "job_id", "message_id"),
    [
        (
            TurnExecutionIdentity(
                job_id="job_user",
                turn_id="turn_user",
                admission_idempotency_key="admission_user",
            ),
            "job_user",
            "message_user",
        ),
        (
            InternalExecutionIntent(
                message_id="message_internal",
                execution_id="execution_internal",
                admission_idempotency_key="admission_internal",
            ),
            "job_internal",
            "message_internal",
        ),
    ],
)
async def test_execution_runner_forwards_execution_binding_without_collapsing_identity(
    execution_runner: tuple[ExecutionRunner, AsyncMock],
    binding: TurnExecutionIdentity | InternalExecutionIntent,
    job_id: str,
    message_id: str,
) -> None:
    runner, delegated_run = execution_runner
    result = await runner.run_execution(
        "session",
        "request",
        thread_id="thread",
        job_id=job_id,
        message_id=message_id,
        message_created_at="2026-10-04T00:00:00+00:00",
        execution_binding=binding,
    )

    assert result == "finished"
    delegated_run.assert_awaited_once()
    call = delegated_run.await_args
    assert call.args == ("session", "request")
    assert call.kwargs["job_id"] == job_id
    assert call.kwargs["message_id"] == message_id
    assert call.kwargs["execution_binding"] is binding
    if isinstance(binding, TurnExecutionIdentity):
        assert binding.job_id != binding.turn_id


@pytest.mark.asyncio
async def test_writerless_internal_failure_converges_canonical_model_and_execution(
    writerless_runtime: tuple[
        MessageStreamRuntime,
        AsyncMock,
        AsyncMock,
        AsyncMock,
        AsyncMock,
    ],
    internal_admission: ExecutionAdmission,
) -> None:
    runtime, canonical_sink, _tool_result_sink, _registrar, outcome_sink = writerless_runtime
    await runtime.start_model("model_internal_failure", "provider")
    await runtime.accept_message_chunk(
        AIMessageChunk(content="partial internal output")
    )

    checkpointer = MagicMock()
    publish = AsyncMock()
    await handle_execution_failure(
        error=RuntimeError("internal execution failed"),
        interrupt_state=SimpleNamespace(
            interrupt_request_id=None,
            cancellation_reason=None,
            tool_name=None,
        ),
        message_stream_runtime=runtime,
        message_stream_writer=None,
        checkpointer=checkpointer,
        session_id="session",
        thread_id="thread",
        job_id="job_internal",
        admission=internal_admission,
        checkpoint_ns="",
        publish=publish,
        logger=MagicMock(spec=logging.Logger),
    )

    persisted_items = [
        item
        for sink_call in canonical_sink.await_args_list
        for item in sink_call.args[0]
    ]
    (assistant_item,) = [
        item for item in persisted_items if item.semantic_kind == "assistant_output"
    ]
    assert assistant_item.status == "failed"
    assert assistant_item.turn_id is None
    assert assistant_item.item_id.startswith("item-execution_internal-model-model_internal_failure-block-")
    outcome_sink.assert_awaited_once_with("model_internal_failure", "failed")
    checkpointer.converge_execution.assert_called_once_with(
        "session",
        thread_id="thread",
        turn_id=None,
        execution_id="execution_internal",
        failure={"code": "execution_error", "message": "internal execution failed", "details": {"error_type": "RuntimeError", "stage": "agent_execution"}},
        outcome="failed",
        turn_status=None,
        checkpoint_ns="",
    )
    checkpointer.mark_execution_lost.assert_not_called()
    publish.assert_awaited_once_with(
        EventType.ERROR,
        {"error": "internal execution failed", "phase": "agent_execution"},
    )


@pytest.mark.asyncio
async def test_writerless_internal_user_cancel_settles_tool_before_job_terminal(
    writerless_runtime: tuple[
        MessageStreamRuntime,
        AsyncMock,
        AsyncMock,
        AsyncMock,
        AsyncMock,
    ],
    internal_admission: ExecutionAdmission,
) -> None:
    runtime, canonical_sink, tool_result_sink, _registrar, outcome_sink = writerless_runtime
    await runtime.start_model("model_internal_cancel", "provider")
    await runtime.accept_message_chunk(
        AIMessageChunk(
            content="",
            tool_call_chunks=[
                {
                    "index": 0,
                    "id": "provider_call",
                    "name": "read_file",
                    "args": "{}",
                }
            ],
        )
    )
    tool_call_id = runtime.claim_tool_call_id("model_internal_cancel", "provider_call")
    assert tool_call_id is not None
    await runtime.start_tool(
        tool_execution_id="tool_run_internal",
        tool_call_id=tool_call_id,
        tool_name="read_file",
    )

    checkpointer = MagicMock()
    await handle_execution_cancelled(
        cancellation_error=asyncio.CancelledError(),
        interrupt=JobInterrupt("interrupt_internal", reminder_persisted=True),
        state=SimpleNamespace(tool_name="read_file"),
        message_stream_runtime=runtime,
        message_stream_writer=None,
        checkpointer=checkpointer,
        session_id="session",
        thread_id="thread",
        job_id="job_internal",
        admission=internal_admission,
        checkpoint_ns="",
        logger=MagicMock(spec=logging.Logger),
    )

    persisted_items = [
        item
        for sink_call in canonical_sink.await_args_list
        for item in sink_call.args[0]
    ]
    tool_call_items = [
        item for item in persisted_items if item.semantic_kind == "tool_call"
    ]
    assert len(tool_call_items) == 1
    assert tool_call_items[0].turn_id is None
    assert runtime._canonical_turn_id is None
    tool_result_sink.assert_awaited_once()
    completion: ToolResultCompletion = tool_result_sink.await_args.args[0]
    assert completion.model_call_id == "model_internal_cancel"
    assert completion.tool_call_id == tool_call_id
    assert completion.tool_invocation_id == "tool-invocation:model_internal_cancel:provider_call"
    assert completion.tool_attempt_id == "tool_run_internal"
    assert completion.tool_name == "read_file"
    assert completion.tool_outcome == "unknown"
    outcome_sink.assert_awaited_with("model_internal_cancel", "cancelled")
    checkpointer.converge_execution.assert_not_called()


@pytest.mark.parametrize("field", ["session_id", "thread_id", "job_id"])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_settlement_rejects_admission_owner_conflict_before_writing(
    user_admission: ExecutionAdmission, field: str, cancelled: bool,
) -> None:
    checkpointer, writer = MagicMock(), AsyncMock()
    owner = {"session_id": "session", "thread_id": "thread", "job_id": "job"}
    owner[field] = "other"
    with pytest.raises(ValueError, match="admission 归属冲突"):
        if cancelled:
            await handle_execution_cancelled(
                cancellation_error=asyncio.CancelledError(), interrupt=None, state=SimpleNamespace(),
                message_stream_runtime=None, message_stream_writer=writer,
                checkpointer=checkpointer, admission=user_admission,
                checkpoint_ns="", logger=MagicMock(spec=logging.Logger), **owner,
            )
        else:
            await handle_execution_failure(
                error=RuntimeError("执行失败"), interrupt_state=SimpleNamespace(),
                message_stream_runtime=None, message_stream_writer=writer,
                checkpointer=checkpointer, admission=user_admission,
                checkpoint_ns="", publish=AsyncMock(),
                logger=MagicMock(spec=logging.Logger), **owner,
            )
    assert not checkpointer.mock_calls
    writer.close_from_execution.assert_not_awaited()
