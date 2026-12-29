"""在真实 Responses 累积器与 ToolNode 间核对读取次数、采用和失效。"""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import pytest
from deepagents.middleware.filesystem import FilesystemMiddleware, FilesystemPermission
from langchain_core.messages import AIMessage, ToolCall
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt.tool_node import ToolNode

from app.agents.file_read_ahead import FileReadAhead, WorkspaceReadTool
from app.agents.providers.litellm_stream_types import _StreamPartState
from app.agents.providers.openai_responses import BackyardOpenAIResponsesModel
from app.agents.tool_invocation_context import (
    ToolInvocationContext,
    ToolInvocationContextMiddleware,
)
from app.agents.tool_node_adapter import adapt_agent_tool_node
from app.agents.workspace_backend import build_workspace_backend
from app.core.execution_identity import require_current_gateway_id
from app.core.execution_pause import ExecutionPause, bind_execution_pause
from app.core.resource_uri import resource_display_uri
from app.core.turn_execution_scope import (
    TurnExecutionScope,
    reset_current_turn_execution_scope,
    set_current_turn_execution_scope,
)
from app.core.workspace_identity import load_or_create_workspace_id
from app.runtime.network_proxy import ProxyRoutes


@pytest.fixture
async def file_case(configure_filesystem_tools, empty_workspace_scope, monkeypatch):
    workspace = empty_workspace_scope[1]
    middleware = FilesystemMiddleware(backend=build_workspace_backend(workspace), tool_token_limit_before_evict=None)
    navigation = configure_filesystem_tools(middleware, workspace_root=workspace)
    tool = next(item for item in middleware.tools if isinstance(item, WorkspaceReadTool))
    model = BackyardOpenAIResponsesModel(
        model="gpt-test", api_key="test-key", custom_llm_provider="openai", proxy_routes=ProxyRoutes(()),
    )
    scope = TurnExecutionScope("files")
    token = set_current_turn_execution_scope(scope)
    case = SimpleNamespace(
        workspace=workspace, scope=scope, pause=ExecutionPause(), middleware=middleware, navigation=navigation,
        enabled=True, reads=[], entered=asyncio.Event(), state=_StreamPartState(), tool=tool,
    )
    origin = navigation._read_bytes
    loop = asyncio.get_running_loop()

    def observe(path, *args, **kwargs):
        case.reads.append(path.name)
        loop.call_soon_threadsafe(case.entered.set)
        return origin(path, *args, **kwargs)

    monkeypatch.setattr(navigation, "_read_bytes", observe)
    reads = FileReadAhead(tool, lambda: case.enabled, timeout=10)
    invocation = ToolInvocationContextMiddleware(ToolInvocationContext(), read_ahead=reads)
    builder = StateGraph(MessagesState)
    node = ToolNode([tool], awrap_tool_call=invocation.awrap_tool_call)
    builder.add_node("tools", adapt_agent_tool_node(node, direct_tool_enabled=lambda _: case.enabled))
    builder.add_edge(START, "tools")
    builder.add_edge("tools", END)
    graph = builder.compile()

    def send(kind, index=0, *, path="a.txt", **updates):
        item = {"type": "function_call", "id": f"item-{index}", "call_id": f"call-{index}",
                "name": "read_file", "arguments": json.dumps({"path": path})}
        item.update(updates)
        event = SimpleNamespace(
            type="response." + kind, output_index=index, item=item if kind.startswith("output_item") else None,
            item_id=item["id"], arguments=item["arguments"], delta=item["arguments"],
        )
        if kind == "completed":
            event.response = SimpleNamespace(output=[item])
        return model._convert_response_event(
            event, current_index=-1, current_output_index=-1, current_sub_index=-1, part_state=case.state,
            original_schema=None,
        )[-1]

    async def invoke(*calls):
        output = await graph.ainvoke({"messages": [
            AIMessage(content="", tool_calls=list(calls), response_metadata={"model_call_id": "model-a"}),
        ]})
        return output["messages"][1:]

    case.send, case.invoke, case.owner = send, invoke, reads
    case.attempt = lambda: reads.attempt(scope, "model-a", [{"name": "read_file"}])
    (workspace / "a.txt").write_text("old")
    (workspace / "b.txt").write_text("other")
    try:
        with bind_execution_pause(case.pause):
            yield case
    finally:
        await scope.close()
        reset_current_turn_execution_scope(token)
    assert not reads.pending


def _call(index=0, path="a.txt"):
    return ToolCall(id=f"call-{index}", name="read_file", args={"path": path}, type="tool_call")


async def test_qualified_local_uri_shares_read_ahead_but_remote_never_starts(file_case):
    case = file_case
    local = require_current_gateway_id("read_file")
    for gateway in ("gateway_other", local):
        path = resource_display_uri(
            scope="workspace", scope_id=load_or_create_workspace_id(case.workspace), kind="files",
            tail_segments=("root", "a.txt"), gateway_authority=gateway,
        )
        case.state = _StreamPartState()
        async with case.attempt() as attempt:
            case.send("output_item.added", path=path)
            case.send("output_item.done", path=path)
            prepared = await attempt.reads["call-0"].task
            if gateway != local:
                assert prepared is None and not case.reads
                continue
            assert prepared is not None and case.reads == ["a.txt"]
            attempt.accept([_call(path=path)])
        result, = await case.invoke(_call(path=path))
        assert "old" in result.content and case.reads == ["a.txt"]


async def test_read_ahead_does_not_pair_another_files_bytes_with_original_version(file_case, monkeypatch):
    case = file_case
    link = case.workspace / "link.txt"
    link.symlink_to("a.txt")
    navigate = case.navigation.navigate

    async def switch_for_read(*args, **kwargs):
        link.unlink()
        link.symlink_to("b.txt")
        try:
            return await navigate(*args, **kwargs)
        finally:
            link.unlink()
            link.symlink_to("a.txt")

    async with case.attempt() as attempt:
        with monkeypatch.context() as patch:
            patch.setattr(case.navigation, "navigate", switch_for_read)
            case.send("output_item.added", path=link.name)
            case.send("output_item.done", path=link.name)
            await attempt.reads["call-0"].task
        attempt.accept([_call(path=link.name)])
    result, = await case.invoke(_call(path=link.name))
    assert result.status == "success" and "old" in result.content and "other" not in result.content


@pytest.mark.parametrize("revoke_at", ["prepare", "adopt"])
async def test_rule_change_during_version_check_discards_read(file_case, monkeypatch, revoke_at):
    case = file_case
    version = case.navigation.workspace_read_version

    def revoke(*args, **kwargs):
        checked = version(*args, **kwargs)
        case.middleware._permissions = [FilesystemPermission(operations=["read"], paths=["/a.txt"], mode="deny")]
        return checked

    async with case.attempt() as attempt:
        if revoke_at == "prepare":
            monkeypatch.setattr(case.navigation, "workspace_read_version", revoke)
        case.send("output_item.added")
        case.send("output_item.done")
        await attempt.reads["call-0"].task
        assert case.reads == ([] if revoke_at == "prepare" else ["a.txt"])
        attempt.accept([_call()])
    if revoke_at == "adopt":
        monkeypatch.setattr(case.navigation, "workspace_read_version", revoke)
    result, = await case.invoke(_call())
    assert result.status == "error" and "old" not in result.content and "拒绝" in result.content


@pytest.mark.parametrize("inflight", [True, False])
async def test_responses_confirmation_hands_same_read_to_original_node(file_case, monkeypatch, inflight):
    case = file_case
    release = asyncio.Event()
    original = case.navigation.navigate

    async def blocked(*args, **kwargs):
        result = await original(*args, **kwargs)
        if inflight:
            await release.wait()
        return result

    monkeypatch.setattr(case.navigation, "navigate", blocked)
    calls = [_call(), _call(1, "b.txt")]
    async with case.attempt() as attempt:
        for index in (0, 1):
            case.send("output_item.added", index, arguments="{}")
        case.send("function_call_arguments.delta", 1, path="b.txt")
        case.send("function_call_arguments.done", 1, path="b.txt")
        assert not attempt.reads
        for _ in range(2):
            assert case.send("output_item.done", 1, path="b.txt") is None
        await asyncio.wait_for(case.entered.wait(), 2)
        assert not case.owner.pending and case.reads == ["b.txt"]
        case.send("output_item.done")
        if not inflight:
            await asyncio.gather(*(item.task for item in attempt.reads.values()))
        attempt.accept(calls)
    invocation = asyncio.create_task(case.invoke(*calls))
    if inflight:
        await asyncio.sleep(0)
        assert not invocation.done()
        release.set()
    a, b = await invocation
    assert a.tool_call_id == "call-0" and "old" in a.content
    assert b.tool_call_id == "call-1" and "other" in b.content
    assert case.reads == ["b.txt", "a.txt"] and not case.owner.pending


@pytest.mark.parametrize("reason", ["mixed", "changed", "rewrite", "revoked", "permission", "pause"])
async def test_stale_or_dependent_read_is_not_delivered(file_case, reason):
    case = file_case
    async with case.attempt() as attempt:
        case.send("output_item.added")
        case.send("output_item.done")
        await attempt.reads["call-0"].task
        calls = [_call()]
        if reason == "mixed":
            calls.append(ToolCall(id="write", name="write_file", args={}, type="tool_call"))
        attempt.accept(calls)
    if reason in {"changed", "mixed"}:
        target = case.workspace / "a.txt"
        updated = case.workspace / "replacement"
        updated.write_text("new")
        os.utime(updated, ns=(target.stat().st_atime_ns, target.stat().st_mtime_ns))
        updated.replace(target)
    elif reason == "rewrite":
        target = case.workspace / "a.txt"
        previous = target.stat()
        target.write_text("new")
        os.utime(target, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    elif reason == "permission":
        case.middleware._permissions = [FilesystemPermission(operations=["read"], paths=["/**"], mode="deny")]
    elif reason == "revoked":
        case.enabled = False
    else:
        case.pause.request()
    task = asyncio.create_task(case.invoke(_call()))
    if reason == "pause":
        await asyncio.sleep(0)
        assert not task.done()
        case.pause.resume()
    result, = await task
    if reason in {"changed", "mixed", "rewrite"}:
        assert result.status == "success" and "new" in result.content and len(case.reads) == 2
    elif reason == "pause":
        assert result.status == "success" and "old" in result.content and len(case.reads) == 1
    else:
        assert result.status == "error" and "old" not in result.content and len(case.reads) == 1
    assert not case.owner.pending


@pytest.mark.parametrize("reason", ["no_item", "no_name", "incomplete", "denied", "paused", "hidden", "pending_write"])
async def test_without_eligible_item_no_read_starts(file_case, reason):
    case = file_case
    if reason == "paused":
        case.pause.request()
    if reason == "denied":
        case.enabled = False
    tools = [] if reason == "hidden" else [{"name": "read_file"}]
    async with case.owner.attempt(case.scope, "model-a", tools) as attempt:
        if reason == "pending_write":
            case.send("output_item.added", 1, name="edit_file")
        case.send("output_item.added")
        case.send("function_call_arguments.done")
        if reason == "no_name":
            with pytest.raises(RuntimeError, match="工具名冲突"):
                case.send("output_item.done", name="")
        elif reason != "no_item":
            case.send("output_item.done", status="in_progress" if reason == "incomplete" else "completed")
        assert not attempt.reads and not case.reads


@pytest.mark.parametrize("reason", ["stream_error", "conflict", "cancelled"])
async def test_unadopted_read_cannot_survive_or_reopen(file_case, monkeypatch, reason):
    case = file_case
    stopped = asyncio.Event()
    entered = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(case.navigation, "navigate", blocked)
    with pytest.raises(RuntimeError, match="冲突|断流|取消"):
        async with case.attempt() as attempt:
            case.send("output_item.added")
            case.send("output_item.done")
            await asyncio.wait_for(entered.wait(), 2)
            if reason == "conflict":
                attempt.accept([_call(path="b.txt")])
            if reason == "cancelled":
                attempt.accept([_call()])
                await case.scope.cancel("取消")
                assert stopped.is_set()
                case.scope.raise_if_cancelled()
            raise RuntimeError("断流")
    assert not case.owner.pending and stopped.is_set()
    attempt.offer(0, case.state.responses_tool_calls)
    assert not attempt.reads


async def test_inflight_read_keeps_its_original_timeout_after_adoption(file_case, monkeypatch):
    case = file_case
    case.owner.timeout = 1
    original = case.navigation.navigate
    blocked = asyncio.Event()

    async def hold_result(*args, **kwargs):
        await original(*args, **kwargs)
        blocked.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(case.navigation, "navigate", hold_result)
    async with case.attempt() as attempt:
        case.send("output_item.added")
        case.send("output_item.done")
        await asyncio.wait_for(blocked.wait(), 2)
        attempt.accept([_call()])
    message, = await asyncio.wait_for(case.invoke(_call()), 3)
    assert message.status == "error" and "deadline" in message.content
    assert case.reads == ["a.txt"] and not case.owner.pending


@pytest.mark.parametrize("error", [TimeoutError, PermissionError])
async def test_failed_read_is_not_retried(file_case, monkeypatch, error):
    case = file_case
    def failed(*args, **kwargs):
        case.reads.append("failed")
        raise error("失败")
    monkeypatch.setattr(case.navigation, "_read_bytes", failed)
    async with case.attempt() as attempt:
        case.send("output_item.added")
        case.send("output_item.done")
        attempt.accept([_call()])
    message, = await case.invoke(_call())
    assert message.status == "error" and case.reads == ["failed"]
    assert ("deadline" if error is TimeoutError else "filesystem") in message.content


@pytest.mark.parametrize("kind", ["external", "media", "media_alias", "large", "directory", "denied", "denied_alias"])
async def test_preparation_never_reads_unqualified_targets(file_case, kind, tmp_path):
    case = file_case
    path = "a.txt"
    if kind == "external":
        target = tmp_path / "not-in-workspace.txt"
        target.write_text("external")
        path = str(target)
    elif kind in {"media", "media_alias"}:
        path = "media.png"
        (case.workspace / path).write_bytes(b"image")
        if kind == "media_alias":
            (case.workspace / "image.txt").symlink_to(path)
            path = "image.txt"
    elif kind == "large":
        (case.workspace / path).write_bytes(b"x" * (51 * 1024))
    elif kind == "directory":
        path = "."
    else:
        if kind == "denied_alias":
            (case.workspace / "alias.txt").symlink_to(case.workspace / "a.txt")
            path = case.navigation.input_uri(".") + "/alias.txt"
        case.middleware._permissions = [FilesystemPermission(operations=["read"], paths=["/a.txt"], mode="deny")]
    async with case.attempt() as attempt:
        case.send("output_item.added", path=path)
        case.send("output_item.done", path=path)
        task = attempt.reads["call-0"].task
        if kind in {"denied", "denied_alias"}:
            with pytest.raises(RuntimeError, match="拒绝"):
                await task
        else:
            assert await task is None
    assert not case.reads and not case.owner.pending


async def test_read_ahead_capacity_does_not_block_or_duplicate_calls(file_case):
    case = file_case
    async with case.attempt() as attempt:
        for i in range(5):
            case.send("output_item.added", i)
            case.send("output_item.done", i)
        calls = [_call(i) for i in range(5)]
        await asyncio.gather(*(entry.task for entry in attempt.reads.values()))
        assert 0 < len(case.reads) < len(calls)
        attempt.accept(calls)
    messages = await case.invoke(*calls)
    assert [message.tool_call_id for message in messages] == [call["id"] for call in calls]
    assert case.reads == ["a.txt"] * len(calls)
    assert not case.owner.pending


async def test_terminal_declaration_conflict_releases_read(file_case):
    case = file_case
    with pytest.raises(RuntimeError, match="最终声明冲突"):
        async with case.attempt() as attempt:
            case.send("output_item.added")
            case.send("output_item.done")
            await attempt.reads["call-0"].task
            case.send("completed", path="b.txt")
    assert case.reads == ["a.txt"] and not case.owner.pending and not attempt.reads


async def test_rebound_tool_cannot_reuse_a_prepared_read(file_case):
    case = file_case
    async with case.attempt() as attempt:
        case.send("output_item.added")
        case.send("output_item.done")
        await attempt.reads["call-0"].task
        attempt.accept([_call()])
    rebound = case.tool.model_copy(update={"coroutine": case.invoke})
    request = SimpleNamespace(tool_call=_call(), tool=rebound)
    with pytest.raises(RuntimeError, match="绑定或参数冲突"):
        async with case.owner.invocation(request, "model-a"):
            pytest.fail("换绑后不可调用同名工具")
    assert not case.owner.pending and case.reads == ["a.txt"]


async def test_retry_with_same_call_id_reads_again_without_old_result(file_case):
    case = file_case
    async with case.attempt() as original:
        case.send("output_item.added")
        case.send("output_item.done")
        await original.reads["call-0"].task
    case.state = _StreamPartState()
    async with case.attempt() as retry:
        original.offer(0, case.state.responses_tool_calls)
        case.send("output_item.added", path="b.txt")
        case.send("output_item.done", path="b.txt")
        retry.accept([_call(path="b.txt")])
    message, = await case.invoke(_call(path="b.txt"))
    assert case.reads == ["a.txt", "b.txt"] and not original.reads and not case.owner.pending
    assert "other" in message.content and "old" not in message.content
