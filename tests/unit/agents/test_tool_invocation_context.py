from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.prebuilt.tool_node import ToolCallRequest, ToolRuntime

from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
    ToolInvocationContextMiddleware,
)
from app.core.execution_pause import ExecutionPause, bind_execution_pause
from app.core.model_delta_context import (
    reset_current_model_delta_sink,
    set_current_model_delta_sink,
)
from app.core.turn_execution_scope import (
    ScopeCancelledError,
    TurnExecutionScope,
    reset_current_turn_execution_scope,
    set_current_turn_execution_scope,
)
from app.schemas.gateway.channels import ChannelMessageSendRequest
from app.schemas.internal_v2.mcp import McpInvocationReceipt
from app.schemas.internal_v2.text_mutation import (
    TextMutationReceiptDTO,
)
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)


@pytest.mark.parametrize("local_timeout", [False, True])
async def test_mcp_cancel_commits_same_unknown_receipt_before_timeout_or_interrupt(
    tool_invocation_failure_case, local_timeout,
):
    case = tool_invocation_failure_case
    middleware = ToolInvocationContextMiddleware(ToolInvocationContext(tool_timeout_seconds=0.03 if local_timeout else None))
    entered = asyncio.Event()
    receipt = McpInvocationReceipt(tool_name="mcp__server__write", error_type="CancelledError", cancellation_delivery="sent")

    async def handler(_request_value):
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            raise asyncio.CancelledError(receipt) from None

    token = set_current_model_delta_sink(case.model_delta_sink)
    try:
        task = asyncio.create_task(middleware.awrap_tool_call(_request("mcp-call", model_call_id="mcp-model"), handler))
        await asyncio.wait_for(entered.wait(), 1)
        if not local_timeout:
            task.cancel()
        await asyncio.wait_for(case.commit_started.wait(), 1)
        assert not task.done()
        case.release_commit.set()
        if local_timeout:
            result = await task
            assert isinstance(result, ToolMessage)
            assert result.status == "error" and result.tool_call_id == "mcp-call"
            assert result.name == "test_tool"
            assert json.loads(result.content)["result"] == receipt.model_dump() and result.artifact == receipt.as_artifact()
            assert json.loads(result.content)["error"]["code"] == "tool_outcome_unknown"
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
        case.model_delta_sink.fail_tool_invocation.assert_awaited_once_with(
            "mcp-model", "mcp-call", error=receipt.model_dump_json(), artifact=receipt.as_artifact(),
        )
    finally:
        case.release_commit.set()
        reset_current_model_delta_sink(token)


@pytest.mark.parametrize("local_timeout", [False, True])
async def test_channel_interruption_commits_unknown_without_retry_or_message_body(
    tool_invocation_failure_case, local_timeout,
):
    case = tool_invocation_failure_case
    middleware = ToolInvocationContextMiddleware(ToolInvocationContext(tool_timeout_seconds=0.03 if local_timeout else None))
    request = ChannelMessageSendRequest(owner={"gateway_id": "gateway_00000000000040008000000000000001",
        "workspace_id": "00000000-0000-4000-8000-000000000001",
        "session_id": "ses_019c0d94c86473198d801cbee5588f88",
        "thread_id": "thr_019c0d94c86473198d801cbee5588f88"}, source_operation_id="workbench",
        operation_id="channel-send-operation", text="不要在失败回执复制这段正文")
    entered = asyncio.Event()

    async def handler(_request_value):
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            raise asyncio.CancelledError(request) from None

    token = set_current_model_delta_sink(case.model_delta_sink)
    try:
        task = asyncio.create_task(middleware.awrap_tool_call(_request("channel-call", model_call_id="channel-model"), handler))
        await asyncio.wait_for(entered.wait(), 1)
        if not local_timeout:
            task.cancel()
        await asyncio.wait_for(case.commit_started.wait(), 1)
        assert not task.done()
        case.release_commit.set()
        if local_timeout:
            result = await task
            assert result.status == "error"
            assert json.loads(result.content)["error"]["code"] == "tool_outcome_unknown"
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
        recorded = json.loads(case.model_delta_sink.fail_tool_invocation.await_args.kwargs["error"])
        assert recorded["status"] == "unknown" and recorded["operation_id"] == request.operation_id
        assert recorded["failure"]["retryable"] is False
        assert request.text not in json.dumps(recorded, ensure_ascii=False)
    finally:
        case.release_commit.set()
        reset_current_model_delta_sink(token)


class _ToolBindingFakeModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        return self


def _request(
    tool_call_id: str,
    *,
    args: dict[str, object] | None = None,
    model_call_id: str | None = None,
) -> ToolCallRequest:
    tool_call = {
        "id": tool_call_id,
        "name": "test_tool",
        "args": args or {},
        "type": "tool_call",
    }
    request_messages = (
        []
        if model_call_id is None
        else [
            AIMessage(
                content="", id=f"lc_run--{model_call_id}", tool_calls=[tool_call]
            ),
        ]
    )
    return ToolCallRequest(
        tool_call=tool_call,
        tool=None,
        state={"messages": request_messages},
        runtime=None,
    )


@pytest.fixture
def parallel_read():
    @tool("test_tool")
    async def read() -> str:
        """测试并发读取。"""
        return "ok"

    read.metadata = {"backyard_read_only": True, "backyard_parallel_safe": True}
    return read


@pytest.fixture
def tool_invocation_context() -> ToolInvocationContext:
    return ToolInvocationContext()


@pytest.fixture
def tool_invocation_middleware(
    tool_invocation_context: ToolInvocationContext,
) -> ToolInvocationContextMiddleware:
    return ToolInvocationContextMiddleware(tool_invocation_context)


@pytest.fixture
def tool_invocation_failure_case():
    commit_started = asyncio.Event()
    release_commit = asyncio.Event()

    async def fail(*_args, **_kwargs):
        commit_started.set()
        await release_commit.wait()

    model_delta_sink = SimpleNamespace(
        prepare_tool_execution=AsyncMock(),
        fail_tool_invocation=AsyncMock(side_effect=fail),
    )
    return SimpleNamespace(
        model_delta_sink=model_delta_sink,
        commit_started=commit_started,
        release_commit=release_commit,
    )


@pytest.mark.asyncio
async def test_tool_error_waits_for_original_result_commit_before_scheduler_failure(
    tool_invocation_failure_case,
    tool_invocation_context: ToolInvocationContext,
    tool_invocation_middleware: ToolInvocationContextMiddleware,
):
    failure_case = tool_invocation_failure_case
    failure = RuntimeError("target-deleted")

    async def handler(_request_value):
        raise failure

    token = set_current_model_delta_sink(failure_case.model_delta_sink)
    try:
        task = asyncio.create_task(
            tool_invocation_middleware.awrap_tool_call(
                _request("original-call", model_call_id="original-model"),
                handler,
            )
        )
        await asyncio.wait_for(failure_case.commit_started.wait(), 1)
        assert not task.done()
        failure_case.release_commit.set()
        with pytest.raises(RuntimeError, match="target-deleted") as raised:
            await task
        assert raised.value is failure
        failure_case.model_delta_sink.fail_tool_invocation.assert_awaited_once_with(
            "original-model",
            "original-call",
            error="工具执行失败: tool=test_tool, call_id=original-call: stage=tool-execution, error=RuntimeError, reason=target-deleted",
        )
        with pytest.raises(RuntimeError, match="缺少 tool_call_id"):
            tool_invocation_context.require_tool_call_id()
    finally:
        failure_case.release_commit.set()
        reset_current_model_delta_sink(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("local_timeout", [False, True])
async def test_file_cancellation_commits_unknown_result_before_scheduler_continues(
    tool_invocation_failure_case,
    local_timeout,
):
    failure_case = tool_invocation_failure_case
    invocation_context = ToolInvocationContext(
        tool_timeout_seconds=0.03 if local_timeout else None
    )
    invocation_middleware = ToolInvocationContextMiddleware(invocation_context)
    entered = asyncio.Event()
    receipt = {
        "status": "error",
        "effect": "unknown",
        "code": "cancellation_requested",
        "retryable": False,
    }

    async def handler(_request_value):
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            raise asyncio.CancelledError(
                TextMutationReceiptDTO.model_validate(receipt)
            ) from None

    token = set_current_model_delta_sink(failure_case.model_delta_sink)
    try:
        task = asyncio.create_task(
            invocation_middleware.awrap_tool_call(
                _request("file-call", model_call_id="file-model"),
                handler,
            )
        )
        await asyncio.wait_for(entered.wait(), 1)
        if not local_timeout:
            task.cancel()
        await asyncio.wait_for(failure_case.commit_started.wait(), 1)
        assert not task.done()
        if not local_timeout:
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        failure_case.release_commit.set()
        if local_timeout:
            result = await task
            assert isinstance(result, ToolMessage) and result.status == "error"
            assert result.name == "test_tool"
            assert json.loads(result.content)["result"] == TextMutationReceiptDTO.model_validate(
                receipt
            ).model_dump(mode="json", exclude_none=True)
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
        failure_case.model_delta_sink.fail_tool_invocation.assert_awaited_once()
        failure_result_call = (
            failure_case.model_delta_sink.fail_tool_invocation.await_args
        )
        assert failure_result_call.args == ("file-model", "file-call")
        if local_timeout:
            assert json.loads(result.content)["result"] == json.loads(failure_result_call.kwargs["error"])
        assert json.loads(
            failure_result_call.kwargs["error"]
        ) == TextMutationReceiptDTO.model_validate(receipt).model_dump(
            mode="json", exclude_none=True
        )
    finally:
        failure_case.release_commit.set()
        reset_current_model_delta_sink(token)


@pytest.mark.asyncio
async def test_model_preparation_failure_never_claims_a_tool_result(
    tool_invocation_failure_case,
    tool_invocation_middleware: ToolInvocationContextMiddleware,
):
    failure_case = tool_invocation_failure_case
    failure_case.model_delta_sink.prepare_tool_execution.side_effect = RuntimeError(
        "原 ModelCall 登记失败"
    )
    handler = AsyncMock()
    token = set_current_model_delta_sink(failure_case.model_delta_sink)
    try:
        with pytest.raises(RuntimeError, match="原 ModelCall 登记失败"):
            await tool_invocation_middleware.awrap_tool_call(
                _request("original-call", model_call_id="original-model"),
                handler,
            )
        handler.assert_not_awaited()
        failure_case.model_delta_sink.fail_tool_invocation.assert_not_awaited()
    finally:
        reset_current_model_delta_sink(token)


@pytest.mark.asyncio
async def test_tool_invocation_context_is_isolated_for_parallel_calls(
    parallel_read,
    tool_invocation_context: ToolInvocationContext,
    tool_invocation_middleware: ToolInvocationContextMiddleware,
):

    async def invoke(tool_call_id: str, model_call_id: str) -> str:
        async def handler(_request_value):
            before = tool_invocation_context.require_tool_call_id()
            before_model = tool_invocation_context.require_model_call_id()
            await asyncio.sleep(0)
            after = tool_invocation_context.require_tool_call_id()
            assert before == after == tool_call_id
            assert (
                before_model
                == tool_invocation_context.require_model_call_id()
                == model_call_id
            )
            return ToolMessage(content="ok", tool_call_id=tool_call_id)

        result = await tool_invocation_middleware.awrap_tool_call(
            _request(tool_call_id, model_call_id=model_call_id).override(tool=parallel_read),
            handler,
        )
        assert isinstance(result, ToolMessage)
        return result.tool_call_id

    assert await asyncio.gather(
        invoke("call_a", "00000000-0000-4000-8000-000000000001"),
        invoke("call_b", "00000000-0000-4000-8000-000000000002"),
    ) == [
        "call_a",
        "call_b",
    ]
    with pytest.raises(RuntimeError, match="缺少 tool_call_id"):
        tool_invocation_context.require_tool_call_id()
    with pytest.raises(RuntimeError, match="model_call_id"):
        tool_invocation_context.require_model_call_id()


@pytest.mark.asyncio
async def test_tool_child_scope_abort_does_not_leave_running_handler(
    tool_invocation_middleware: ToolInvocationContextMiddleware,
):
    scope = TurnExecutionScope("stream_1")
    started = asyncio.Event()

    async def handler(_request_value):
        started.set()
        await asyncio.Future()

    async def invoke():
        with pytest.raises(ScopeCancelledError, match="user_requested"):
            await tool_invocation_middleware.awrap_tool_call(
                _request("call_1"), handler
            )

    token = set_current_turn_execution_scope(scope)
    try:
        task = asyncio.create_task(invoke())
        await asyncio.wait_for(started.wait(), timeout=1)
        assert await scope.cancel("user_requested") is True
        await asyncio.wait_for(task, timeout=1)
    finally:
        reset_current_turn_execution_scope(token)
        await scope.close()


@pytest.mark.asyncio
async def test_late_tool_cannot_start_after_turn_interrupt(tool_invocation_middleware):
    scope = TurnExecutionScope("late-tool")
    token = set_current_turn_execution_scope(scope)
    handler = AsyncMock()
    try:
        await scope.cancel("user_requested")
        with pytest.raises(ScopeCancelledError, match="user_requested"):
            await tool_invocation_middleware.awrap_tool_call(_request("late"), handler)
        handler.assert_not_awaited()
    finally:
        reset_current_turn_execution_scope(token)
        await scope.close()


@pytest.mark.asyncio
async def test_parallel_tool_waiting_for_preparation_is_stopped_before_sibling_drains(
    tool_invocation_middleware, tool_invocation_failure_case, parallel_read,
):
    scope = TurnExecutionScope("parallel-tools")
    token = set_current_turn_execution_scope(scope)
    first_started, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    preparing, prepared = asyncio.Event(), asyncio.Event()
    handler = AsyncMock()

    async def first_handler(_request):
        first_started.set()
        try:
            await asyncio.Future()
        finally:
            draining.set()
            await release.wait()

    async def prepare(_model):
        preparing.set()
        await run_cleanup_shielded(prepared.wait)

    invoke = tool_invocation_middleware.awrap_tool_call
    first = asyncio.create_task(invoke(_request("first").override(tool=parallel_read), first_handler))
    await asyncio.wait_for(first_started.wait(), 1)
    sink = tool_invocation_failure_case.model_delta_sink
    sink.prepare_tool_execution.side_effect = prepare
    sink_token = set_current_model_delta_sink(sink)
    second = asyncio.create_task(invoke(_request("second", model_call_id="model").override(tool=parallel_read), handler))
    cancel = None
    try:
        await asyncio.wait_for(preparing.wait(), 1)
        cancel = asyncio.create_task(scope.cancel("user_requested"))
        await asyncio.wait_for(draining.wait(), 1)
        prepared.set()
        with pytest.raises(ScopeCancelledError, match="user_requested"):
            await asyncio.wait_for(second, 1)
        handler.assert_not_awaited()
        assert not first.done()
    finally:
        release.set()
        prepared.set()
        if cancel is None:
            await scope.cancel("user_requested")
        else:
            await cancel
        await asyncio.gather(first, second, return_exceptions=True)
        reset_current_model_delta_sink(sink_token)
        reset_current_turn_execution_scope(token)
        await scope.close()


@pytest.mark.asyncio
async def test_waiting_write_precedes_later_read_during_async_preparation(tool_invocation_middleware, parallel_read):
    preparing = asyncio.Event()
    release = asyncio.Event()
    order = []

    async def prepare(_model):
        if not preparing.is_set():
            preparing.set()
            await release.wait()

    async def execute(request):
        order.append(request.tool_call["id"])
        return ToolMessage(content="ok", tool_call_id=order[-1])

    sink = SimpleNamespace(prepare_tool_execution=prepare)
    token = set_current_model_delta_sink(sink)
    try:
        write = _request("write", model_call_id="m")
        later = _request("read", model_call_id="m").override(tool=parallel_read)
        invoke = tool_invocation_middleware.awrap_tool_call
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(invoke(write, execute))
            await asyncio.wait_for(preparing.wait(), 1)
            tasks.create_task(invoke(later, execute))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            release.set()
    finally:
        reset_current_model_delta_sink(token)
    assert order == ["write", "read"]


@pytest.mark.asyncio
async def test_pause_while_waiting_for_dispatch_preserves_local_budget():
    context = ToolInvocationContext(tool_timeout_seconds=0.12)
    middleware = ToolInvocationContextMiddleware(context)
    pause = ExecutionPause()
    handler = AsyncMock(return_value=ToolMessage(content="ok", tool_call_id="queued"))
    with bind_execution_pause(pause):
        async with pause.boundary(), context.dispatch_boundary(None):
            pending = asyncio.create_task(middleware.awrap_tool_call(_request("queued", model_call_id="m"), handler))
            async with asyncio.timeout(1):
                while pause.latest_operation_deadline is None:
                    await asyncio.sleep(0)
            pause.request()
            await asyncio.sleep(0.2)
            assert pause.state == "pausing" and not pending.done()
        assert pause.state == "paused"
        handler.assert_not_awaited()
        pause.resume()
        assert json.loads((await asyncio.wait_for(pending, 1)).content) == {"status": "success", "result": "ok"}
        handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_timeout_before_dispatch_closes_original_call_without_starting_target():
    context = ToolInvocationContext(tool_timeout_seconds=0.05)
    middleware = ToolInvocationContextMiddleware(context)
    sink = AsyncMock()
    handler = AsyncMock()
    token = set_current_model_delta_sink(sink)
    try:
        async with context.dispatch_boundary(None):
            result = await middleware.awrap_tool_call(_request("queued", model_call_id="model-queued"), handler)
    finally:
        reset_current_model_delta_sink(token)
    handler.assert_not_awaited()
    assert json.loads(result.content)["error"]["code"] == "tool_timeout"
    sink.complete_tool_without_execution.assert_awaited_once_with(result, model_call_id="model-queued", reason="tool_timeout")


@pytest.mark.asyncio
async def test_tool_local_timeout_returns_error_without_cancelling_turn():
    context = ToolInvocationContext(tool_timeout_seconds=0.01)
    middleware = ToolInvocationContextMiddleware(context)
    scope = TurnExecutionScope("stream_1")
    pause = ExecutionPause()

    async def handler(_request_value):
        assert pause.latest_operation_deadline is not None
        await asyncio.sleep(1)
        return ToolMessage(content="late", tool_call_id="call_1")

    token = set_current_turn_execution_scope(scope)
    try:
        with bind_execution_pause(pause):
            result = await middleware.awrap_tool_call(_request("call_1"), handler)
    finally:
        reset_current_turn_execution_scope(token)
        await scope.close()

    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert result.name == "test_tool"
    assert "局部超时" in result.content
    assert scope.cancellation_signal.is_cancelled is False
    assert pause.latest_operation_deadline is None


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_seconds", [None, 10])
async def test_transport_timeout_returns_recoverable_tool_result_without_aborting_turn(
    tool_invocation_context: ToolInvocationContext, timeout_seconds: float | None,
):
    tool_invocation_context.tool_timeout_seconds = timeout_seconds
    tool_invocation_middleware = ToolInvocationContextMiddleware(tool_invocation_context)
    scope = TurnExecutionScope("stream_transport_timeout")

    async def handler(_request_value):
        raise TimeoutError("timed out")

    token = set_current_turn_execution_scope(scope)
    try:
        result = await tool_invocation_middleware.awrap_tool_call(
            _request("call_transport_timeout"),
            handler,
        )
    finally:
        reset_current_turn_execution_scope(token)
        await scope.close()

    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert result.name == "test_tool"
    assert result.tool_call_id == "call_transport_timeout"
    payload = json.loads(result.content)
    assert payload["error"]["code"] == "tool_outcome_unknown"
    assert payload["result"] == {
        "status": "error",
        "reason": "tool_execution_timeout",
        "code": "tool_outcome_unknown",
        "error": (
            "工具执行超时: tool=test_tool, call_id=call_transport_timeout；"
            "下游操作结果未确认。先查询实际状态。仅在确认原操作未生效或重试不会重复产生副作用时重试；"
            "无法确认且重复调用可能产生副作用时，报告结果未知并停止重试。"
            ": stage=tool-timeout, error=TimeoutError, errno=None, reason=timed out"
        ),
        "retryable": False,
        "recovery": "check_tool_state_before_retry",
    }
    assert scope.cancellation_signal.is_cancelled is False


@pytest.mark.asyncio
async def test_parallel_transport_timeouts_still_emit_one_result_per_tool_call(
    tool_invocation_middleware: ToolInvocationContextMiddleware,
):

    async def invoke(tool_call_id: str):
        async def handler(_request_value):
            raise TimeoutError("terminal manager timed out")

        return await tool_invocation_middleware.awrap_tool_call(
            _request(tool_call_id), handler
        )

    results = await asyncio.gather(
        invoke("call_timeout_a"),
        invoke("call_timeout_b"),
        invoke("call_timeout_c"),
    )

    assert [result.tool_call_id for result in results] == [
        "call_timeout_a",
        "call_timeout_b",
        "call_timeout_c",
    ]
    assert all(result.status == "error" for result in results)
    assert all(
        json.loads(result.content)["error"]["code"] == "tool_outcome_unknown"
        for result in results
    )


@pytest.mark.asyncio
async def test_tool_invocation_does_not_infer_resource_lease_from_public_arguments(
    tmp_path: Path,
    tool_invocation_middleware: ToolInvocationContextMiddleware,
) -> None:
    ledger = ExternalResourceLeaseLedger(state_path=tmp_path / "resources.sqlite")
    # ToolInvocationContext 不再持有资源账本：通用调用链没有可注入的
    # lease 入口，公开参数（如 terminal_id）无法在通用层制造占用。
    assert not hasattr(ToolInvocationContext(), "resource_manager")
    scope = TurnExecutionScope("stream_1")

    async def handler(_request_value):
        return ToolMessage(content="ok", tool_call_id="call_1")

    token = set_current_turn_execution_scope(scope)
    try:
        result = await tool_invocation_middleware.awrap_tool_call(
            _request("call_1", args={"terminal_id": "terminal_1"}),
            handler,
        )
    finally:
        reset_current_turn_execution_scope(token)
        await scope.close()

    assert isinstance(result, ToolMessage)
    assert ledger.get("terminal_1") is None
    assert ledger.leases_for_turn("stream_1") == []


def test_tool_invocation_context_rejects_missing_call_id(
    tool_invocation_middleware: ToolInvocationContextMiddleware,
):
    request = _request("")

    with pytest.raises(RuntimeError, match="工具调用缺少 tool_call_id"):
        tool_invocation_middleware.wrap_tool_call(
            request,
            lambda _request_value: ToolMessage(
                content="不应执行",
                tool_call_id="missing",
            ),
        )


def test_thread_runtime_binding_carries_exact_trusted_identity():
    with pytest.raises(ValueError, match="session_id"):
        ThreadRuntimeBinding(session_id="   ", thread_id="main")
    with pytest.raises(ValueError, match="thread_id"):
        ThreadRuntimeBinding(session_id="ses_binding", thread_id="")

    binding = ThreadRuntimeBinding(
        session_id="ses_binding",
        thread_id="thr_00000000400070008000000000000002",
    )
    context = ToolInvocationContext(thread_binding=binding)

    assert context.thread_binding == binding
    # 没有 Agent runtime 绑定时不伪造归属，由调用方显式补齐。
    assert ToolInvocationContext().thread_binding is None


def test_agent_injects_call_id_without_exposing_runtime_parameter(
    tool_invocation_context: ToolInvocationContext,
    tool_invocation_middleware: ToolInvocationContextMiddleware,
):
    observed_call_ids: list[str] = []

    @tool
    def context_aware_tool(value: str) -> str:
        """记录当前工具调用身份。"""
        observed_call_ids.append(tool_invocation_context.require_tool_call_id())
        return value

    model = _ToolBindingFakeModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_context",
                        "name": "context_aware_tool",
                        "args": {"value": "ok"},
                    }
                ],
            ),
            AIMessage(content="完成"),
        ]
    )
    agent = create_agent(
        model,
        tools=[context_aware_tool],
        middleware=[tool_invocation_middleware],
    )

    result = agent.invoke({"messages": [HumanMessage(content="执行工具")]})

    assert observed_call_ids == ["call_context"]
    assert result["messages"][-1].content == "完成"
    assert context_aware_tool.args == {"value": {"title": "Value", "type": "string"}}


@pytest.mark.parametrize("outcome", ["ok", "cancel_first", "failed", "cancel_parent"])
async def test_programmatic_first_flush_orders_all_callbacks(monkeypatch, outcome):
    context = ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    entered, release = asyncio.Event(), asyncio.Event()
    calls, flushes = [], []

    @tool("lookup")
    async def lookup() -> str:
        """检查派发屏障。"""
        return "ok"

    lookup.metadata = {"backyard_read_only": True, "backyard_parallel_safe": True}

    async def flush():
        flushes.append(True)
        entered.set()
        await release.wait()
        if outcome == "failed":
            raise ValueError("屏障写入失败")

    monkeypatch.setattr("app.agents.tool_invocation_context.flush_execution_writes", flush)
    parent = {"name": "run_code", "type": "tool_call", "id": "parent", "args": {}}
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"}, tool_calls=[parent],
    )]}
    runtime = ToolRuntime(state=state, context=None, config={}, stream_writer=lambda _: None,
                          tool_call_id=None, store=None, tools=[lookup])
    request = ToolCallRequest(tool_call=parent, tool=None, state=state, runtime=runtime)

    async def call():
        return await context.dispatch_programmatic_call("lookup", {})

    async def handler(child):
        if child.tool_call["name"] == "lookup":
            calls.append(child.tool_call["id"])
            return ToolMessage(content="ok", tool_call_id=child.tool_call["id"])
        first = asyncio.create_task(call())
        await entered.wait()
        second = asyncio.create_task(call())
        try:
            await asyncio.sleep(0)
            assert not calls
            if outcome == "cancel_first":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            if outcome == "cancel_parent":
                raise asyncio.CancelledError
            release.set()
            if outcome == "failed":
                for task in (first, second, call()):
                    with pytest.raises(ValueError, match="屏障写入失败"):
                        await task
            else:
                results = [await second] if first.cancelled() else [await first, await second]
                assert [item["sequence"] for item in results] == ([1] if first.cancelled() else [0, 1])
                assert len(set(calls)) == len(results)
                if outcome == "ok":
                    rest = await asyncio.gather(*(call() for _ in range(98)))
                    assert [item["sequence"] for item in rest] == list(range(2, 100))
                    for _ in range(2):
                        with pytest.raises(ValueError, match="最多派发 100"):
                            await call()
                    assert len(set(calls)) == len(calls) == 100
            return ToolMessage(content="done", tool_call_id="parent")
        finally:
            for future in (first, second):
                if not future.done():
                    future.cancel()
            await asyncio.gather(first, second, return_exceptions=True)

    task = ToolInvocationContextMiddleware(context).awrap_tool_call(request, handler)
    if outcome == "cancel_parent":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    assert len(flushes) == 1
    if outcome in ("failed", "cancel_parent"):
        assert not calls
