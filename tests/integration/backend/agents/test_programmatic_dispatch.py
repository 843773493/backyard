from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.prebuilt.tool_node import ToolCallRequest, ToolNode, ToolRuntime

from app.agents.model_tool_schema import export_model_tool_json_schema
from app.agents.tool_identity import EXTENSION_TOOL_INVOKER_NAME
from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
    ToolInvocationContextMiddleware,
    bind_settings_operation,
)
from app.agents.tool_node_adapter import adapt_agent_tool_node
from app.agents.tools.extension_invocation import create_extension_tool_invoker_tool
from app.agents.tools.programmatic import create_run_code_tool
from app.agents.tools.programmatic_runtime import ProgramPool, execute_program
from app.core.execution_pause import ExecutionPause, bind_execution_pause
from app.core.model_delta_context import (
    reset_current_model_delta_sink,
    set_current_model_delta_sink,
)
from app.services.infrastructure.config.assisted_settings_receipts import (
    SettingsOperation,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.mcp.extension_catalog import (
    ExtensionTargetBindingInput,
    build_extension_catalog_binding,
)
from app.services.infrastructure.workspace_service import WorkspaceService


@pytest.fixture
async def program_pool():
    pool = ProgramPool()
    try:
        yield pool
    finally:
        await pool.close()


def _runtime(state, tools):
    return ToolRuntime(
        state=state, context=None, config={}, stream_writer=lambda _: None,
        tool_call_id=None, store=None, tools=tools,
    )


async def test_run_code_dispatches_through_the_registered_tool_node(program_pool):
    calls = []

    @tool("lookup")
    async def lookup(value: int) -> dict[str, int]:
        """读取一个结构化值。"""
        calls.append(value)
        return {"value": value}

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [lookup, run_code]
    node = adapt_agent_tool_node(ToolNode(tools))
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{"name": "run_code", "args": {"code": 'x = await call("lookup", {"value": 7})\nx["result"]'}, "id": "parent", "type": "tool_call"}],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    context_middleware = ToolInvocationContextMiddleware(context)
    outer_handler = lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config)
    result = await context_middleware.awrap_tool_call(request, outer_handler)

    assert result.status != "error"
    assert calls == [7]
    assert json.loads(result.content) == {"status": "success", "result": {"value": 7}}


async def test_run_code_marks_confirmation_required_calls_not_started(program_pool):
    @tool("write_value")
    async def write_value(value: int) -> int:
        """写入一个值。"""
        raise AssertionError("确认未完成时不得执行")

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    context.confirmation_required_tool_names = frozenset({"write_value"})
    run_code = create_run_code_tool(invocation_context=context)
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{"name": "run_code", "args": {"code": 'await call("write_value", {"value": 1})'}, "id": "parent", "type": "tool_call"}],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, [write_value, run_code]),
    )
    context_middleware = ToolInvocationContextMiddleware(context)
    node = adapt_agent_tool_node(ToolNode([write_value, run_code]))
    result = await context_middleware.awrap_tool_call(
        request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    assert json.loads(result.content)["status"] == "error"
    assert json.loads(result.content)["error"]["affected"][0]["error"]["code"] == "permission_denied"


async def test_run_code_applies_confirmation_policy_to_dynamic_mcp_target(program_pool):
    calls = []

    @tool(EXTENSION_TOOL_INVOKER_NAME)
    async def invoke_extension_tool(tool_name: str, arguments: dict[str, object]) -> str:
        """模拟固定扩展信封。"""
        calls.append((tool_name, arguments))
        return "unexpected execution"

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    context.confirmation_required_tool_names = frozenset({"mcp__mini__write"})
    run_code = create_run_code_tool(invocation_context=context)
    tools = [invoke_extension_tool, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code",
            "args": {"code": 'await call("invoke_extension_tool", {"tool_name": "mcp__mini__write", "arguments": {}})'},
            "id": "parent", "type": "tool_call",
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
        request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    assert json.loads(result.content)["error"]["affected"][0]["error"]["code"] == "permission_denied"
    assert "需要显式人工确认" in result.content
    assert calls == []


async def test_parallel_dispatch_is_limited_to_explicit_safe_reads(program_pool):
    import asyncio

    active = 0
    peak = 0

    @tool("lookup")
    async def lookup(value: int) -> int:
        """读取一个整数。"""
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return value

    lookup = lookup.model_copy(update={
        "metadata": {"backyard_read_only": True, "backyard_parallel_safe": True},
    })

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{"name": "run_code", "args": {"code": 'import asyncio\nawait asyncio.gather(*[call(name, args) for name, args in [("lookup", {"value": 1}), ("lookup", {"value": 2})]])'}, "id": "parent", "type": "tool_call"}],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, [lookup, run_code]),
    )
    node = adapt_agent_tool_node(ToolNode([lookup, run_code]))
    result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
        request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    assert peak == 2
    assert [item["sequence"] for item in json.loads(result.content)["result"]] == [0, 1]


async def test_parallel_read_results_keep_input_order_when_completion_is_reversed(program_pool):
    import asyncio

    completions = []

    @tool("lookup")
    async def lookup(value: int) -> int:
        """按参数控制读取完成顺序。"""
        await asyncio.sleep(0.03 if value == 1 else 0.001)
        completions.append(value)
        return value

    lookup = lookup.model_copy(update={
        "metadata": {"backyard_read_only": True, "backyard_parallel_safe": True},
    })
    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [lookup, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code",
            "args": {"code": 'import asyncio\nawait asyncio.gather(*[call(name, args) for name, args in [("lookup", {"value": 1}), ("lookup", {"value": 2})]])'},
            "id": "parent-order", "type": "tool_call",
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
        request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    assert completions == [2, 1]
    children = json.loads(result.content)["result"]
    assert [item["sequence"] for item in children] == [0, 1]
    assert len({item["operation_id"] for item in children}) == 2


async def test_programmatic_reads_wait_for_an_in_flight_parent_write(program_pool):
    import asyncio

    active_writes = 0
    write_started = asyncio.Event()
    read_started = asyncio.Event()
    read_overlapped_write = False

    @tool("write_value")
    async def write_value(value: int) -> int:
        """模拟普通业务写入。"""
        nonlocal active_writes
        active_writes += 1
        write_started.set()
        await asyncio.sleep(0.03)
        active_writes -= 1
        return value

    @tool("read_value")
    async def read_value() -> int:
        """检查读写派发是否重叠。"""
        nonlocal read_overlapped_write
        read_overlapped_write = active_writes > 0
        read_started.set()
        return active_writes

    read_value = read_value.model_copy(update={"metadata": {"backyard_read_only": True}})
    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [write_value, read_value, run_code]
    node = adapt_agent_tool_node(ToolNode(tools))
    middleware = ToolInvocationContextMiddleware(context)

    async def invoke(tool_call: dict[str, object], model_call_id: str) -> object:
        state = {"messages": [AIMessage(
            content="", response_metadata={"model_call_id": model_call_id}, tool_calls=[tool_call],
        )]}
        request = ToolCallRequest(
            tool_call=tool_call, tool=node.tools_by_name[tool_call["name"]],
            state=state, runtime=_runtime(state, tools),
        )
        return await middleware.awrap_tool_call(
            request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
        )

    writer = asyncio.create_task(invoke({
        "name": "write_value", "args": {"value": 1}, "id": "writer", "type": "tool_call",
    }, "019bca51-0199-7381-8b63-e9d44c0e94f5"))
    await asyncio.wait_for(write_started.wait(), timeout=1)
    reader = asyncio.create_task(invoke({
        "name": "run_code", "args": {"code": 'await call("read_value", {})'},
        "id": "reader", "type": "tool_call",
    }, "019bca51-0199-7381-8b63-e9d44c0e94f6"))
    await asyncio.sleep(0)
    assert not read_started.is_set()
    await asyncio.gather(writer, reader)

    assert read_started.is_set()
    assert not read_overlapped_write


async def test_repeated_same_argument_subcalls_get_distinct_stable_operation_ids(program_pool):
    events = []

    class Sink:
        async def bind_program_calls(self, model_id, parent_id, records):
            assert "private-secret" not in json.dumps(records)
            assert [item["sequence"] for item in records] == list(range(len(records)))

        async def prepare_tool_execution(self, _model_call_id, _tool_call_id):
            return None

        async def record_tool_subcall(self, *values):
            events.append(values)

    @tool("lookup")
    async def lookup(value: int) -> int:
        """返回传入的整数。"""
        return value

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [lookup, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code",
            "args": {"code": 'first = await call("lookup", {"value": 7})\nsecond = await call("lookup", {"value": 7})\n[first, second]'},
            "id": "parent-repeat", "type": "tool_call",
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    sink_token = set_current_model_delta_sink(Sink())
    try:
        result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
            request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
        )
    finally:
        reset_current_model_delta_sink(sink_token)

    started = [event for event in events if event[6] == "running"]
    assert len(started) == 2
    assert [event[2] for event in started] == [0, 1]
    assert len({event[3] for event in started}) == 2
    assert started[0][3].startswith("cop_") and started[1][3].startswith("cop_")
    assert json.loads(result.content)["status"] == "success"


async def test_same_parent_tool_call_id_in_later_model_call_gets_new_subcall_identity(program_pool):
    events = []

    class Sink:
        async def bind_program_calls(self, model_id, parent_id, records):
            assert "private-secret" not in json.dumps(records)
            assert [item["sequence"] for item in records] == list(range(len(records)))

        async def prepare_tool_execution(self, _model_call_id, _tool_call_id):
            return None

        async def record_tool_subcall(self, *values):
            events.append(values)

    @tool("lookup")
    async def lookup(value: int) -> int:
        """返回传入的整数。"""
        return value

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [lookup, run_code]
    node = adapt_agent_tool_node(ToolNode(tools))
    middleware = ToolInvocationContextMiddleware(context)
    sink_token = set_current_model_delta_sink(Sink())
    try:
        for index, model_call_id in enumerate((
            "019bca51-0199-7381-8b63-e9d44c0e94f5",
            "019bca51-0199-7381-8b63-e9d44c0e94f6",
        )):
            state = {"messages": [AIMessage(
                content="", response_metadata={"model_call_id": model_call_id},
                tool_calls=[{
                    "name": "run_code",
                    "args": {"code": f'await call("lookup", {{"value": {index}}})'},
                    "id": "reused-parent-id", "type": "tool_call",
                }],
            )]}
            request = ToolCallRequest(
                tool_call=state["messages"][0].tool_calls[0], tool=run_code,
                state=state, runtime=_runtime(state, tools),
            )
            await middleware.awrap_tool_call(
                request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
            )
    finally:
        reset_current_model_delta_sink(sink_token)

    started = [event for event in events if event[6] == "running"]
    assert [event[0] for event in started] == [
        "019bca51-0199-7381-8b63-e9d44c0e94f5", "019bca51-0199-7381-8b63-e9d44c0e94f6",
    ]
    assert len({event[3] for event in started}) == 2


async def test_parallel_writes_use_one_execution_slot(program_pool):
    import asyncio

    active = 0
    peak = 0
    writes = []

    @tool("write_value")
    async def write_value(value: int) -> int:
        """写入一个值。"""
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        writes.append(value)
        active -= 1
        return value

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [write_value, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code",
            "args": {"code": 'import asyncio\nawait asyncio.gather(*[call(name, args) for name, args in [("write_value", {"value": 1}), ("write_value", {"value": 2})]])'},
            "id": "parent", "type": "tool_call",
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
        request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    assert json.loads(result.content)["status"] == "success"
    assert peak == 1
    assert writes == [1, 2]


async def test_ordinary_and_programmatic_writes_share_one_slot(program_pool):
    import asyncio

    active = 0
    peak = 0
    writes = []

    @tool("write_value")
    async def write_value(value: int) -> int:
        """写入一个值。"""
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        writes.append(value)
        active -= 1
        return value

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [write_value, run_code]
    node = adapt_agent_tool_node(ToolNode(tools))
    middleware = ToolInvocationContextMiddleware(context)

    async def execute(call: dict[str, object]) -> object:
        state = {"messages": [AIMessage(
            content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
            tool_calls=[call],
        )]}
        request = ToolCallRequest(
            tool_call=call, tool=node.tools_by_name[call["name"]],
            state=state, runtime=_runtime(state, tools),
        )
        return await middleware.awrap_tool_call(
            request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
        )

    await asyncio.gather(
        execute({
            "name": "run_code", "args": {"code": 'await call("write_value", {"value": 1})'},
            "id": "script-parent", "type": "tool_call",
        }),
        execute({
            "name": "write_value", "args": {"value": 2},
            "id": "ordinary-parent", "type": "tool_call",
        }),
    )

    assert peak == 1
    assert sorted(writes) == [1, 2]


async def test_read_slot_limit_is_shared_by_nested_parents_and_ordinary_call(program_pool):
    import asyncio

    active = 0
    peak = 0
    full = asyncio.Event()

    @tool("lookup")
    async def lookup(value: int) -> int:
        """读取一个整数。"""
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 10:
            full.set()
        await asyncio.wait_for(full.wait(), 5)
        active -= 1
        return value

    lookup = lookup.model_copy(update={
        "metadata": {"backyard_read_only": True, "backyard_parallel_safe": True},
    })
    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [lookup, run_code]
    node = adapt_agent_tool_node(ToolNode(tools))
    middleware = ToolInvocationContextMiddleware(context)

    async def execute_parent(parent_id: str) -> object:
        state = {"messages": [AIMessage(
            content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
            tool_calls=[{
                "name": "lookup" if parent_id == "ordinary" else "run_code",
                "args": {"value": 99} if parent_id == "ordinary" else {"code": (
                    "import asyncio\n"
                    "async def group(i):\n"
                    "    return await asyncio.gather(*[call('lookup', {'value': j}) for j in range(i,i+3)])\n"
                    "await asyncio.gather(group(0), group(3))"
                )},
                "id": parent_id, "type": "tool_call",
            }],
        )]}
        request = ToolCallRequest(
            tool_call=state["messages"][0].tool_calls[0], tool=lookup if parent_id == "ordinary" else run_code,
            state=state, runtime=_runtime(state, tools),
        )
        return await middleware.awrap_tool_call(
            request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
        )

    ordinary, *results = await asyncio.gather(
        execute_parent("ordinary"), execute_parent("parent-a"), execute_parent("parent-b"),
    )
    assert json.loads(ordinary.content) == {"status": "success", "result": "99"}

    assert all(json.loads(result.content)["status"] == "success" for result in results)
    assert peak == 10


async def test_disabled_tool_is_not_started_and_parallel_child_cancellation_is_partial(program_pool):
    import asyncio

    calls = []

    @tool("lookup")
    async def lookup(value: int) -> int:
        """读取一个整数。"""
        calls.append(value)
        return value

    @tool("cancel_once")
    async def cancel_once() -> None:
        """模拟单项工具主动取消。"""
        raise asyncio.CancelledError

    lookup = lookup.model_copy(update={
        "metadata": {"backyard_read_only": True, "backyard_parallel_safe": True},
    })
    cancel_once = cancel_once.model_copy(update={
        "metadata": {"backyard_read_only": True, "backyard_parallel_safe": True},
    })
    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [lookup, cancel_once, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code",
            "args": {"code": """import asyncio
async def probe():
    ok, failed = await asyncio.gather(call("lookup", {"value": 1}), call("cancel_once", {}))
    return {"value": ok["result"], "code": failed["error"]["code"]}
await probe()
"""},
            "id": "parent", "type": "tool_call",
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
        request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    report = json.loads(result.content)
    assert report["status"] == "partial"
    assert report["result"] == {"value": "1", "code": "aborted"}
    assert report["error"]["succeeded"] == 1
    assert report["error"]["affected"][0]["error"]["code"] == "aborted"
    assert calls == [1]


async def test_parent_cancellation_records_every_started_parallel_child_terminally(program_pool):
    import asyncio

    started = 0
    both_started = asyncio.Event()
    never_release = asyncio.Event()
    events = []

    class Sink:
        async def bind_program_calls(self, model_id, parent_id, records):
            assert "private-secret" not in json.dumps(records)
            assert [item["sequence"] for item in records] == list(range(len(records)))

        async def prepare_tool_execution(self, _model_call_id, _tool_call_id):
            return None

        async def record_tool_subcall(self, *values):
            events.append(values)

    @tool("lookup")
    async def lookup(value: int) -> int:
        """等待外部取消的并行读取。"""
        nonlocal started
        started += 1
        if started == 2:
            both_started.set()
        await never_release.wait()
        return value

    lookup = lookup.model_copy(update={
        "metadata": {"backyard_read_only": True, "backyard_parallel_safe": True},
    })
    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [lookup, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code",
            "args": {"code": 'import asyncio\nawait asyncio.gather(*[call(name, args) for name, args in [("lookup", {"value": 1}), ("lookup", {"value": 2})]])'},
            "id": "parent-cancel", "type": "tool_call",
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    sink_token = set_current_model_delta_sink(Sink())
    try:
        task = asyncio.create_task(ToolInvocationContextMiddleware(context).awrap_tool_call(
            request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
        ))
        await asyncio.wait_for(both_started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        reset_current_model_delta_sink(sink_token)

    terminal = [event for event in events if event[6] == "cancelled"]
    assert sorted(event[2] for event in terminal) == [0, 1]


@pytest.mark.parametrize("interrupt", [False, True])
async def test_pause_between_programmatic_calls_blocks_next_child(program_pool, interrupt):
    import asyncio

    pause = ExecutionPause()
    calls = []
    first_finished = asyncio.Event()

    @tool("lookup")
    async def lookup(value: int) -> int:
        """记录顺序读取。"""
        calls.append(value)
        if value == 1:
            pause.request()
            first_finished.set()
        return value

    context = ToolInvocationContext(program_pool=program_pool, tool_timeout_seconds=0.5, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [lookup, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code",
            "args": {"code": 'first = await call("lookup", {"value": 1})\nsecond = await call("lookup", {"value": 2})\nsecond'},
            "id": "parent-pause", "type": "tool_call",
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    middleware = ToolInvocationContextMiddleware(context)

    with bind_execution_pause(pause):
        task = asyncio.create_task(middleware.awrap_tool_call(
            request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
        ))
        await asyncio.wait_for(first_finished.wait(), timeout=1)
        await asyncio.wait_for(pause.wait_state_change("pausing"), timeout=1)
        assert pause.state == "paused"
        # 超过工具的整个执行预算，静止等待不能消耗父调用的时间。
        await asyncio.sleep(0.65)
        assert calls == [1]
        assert not task.done()
        if interrupt:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            pause.resume()
            assert calls == [1]
            return
        pause.resume()
        result = await asyncio.wait_for(task, timeout=1)

    assert json.loads(result.content)["status"] == "success"
    assert calls == [1, 2]


async def test_policy_disabled_registered_tool_is_not_executed(program_pool):
    calls = []

    @tool("read_context")
    async def read_context(query: str) -> str:
        """读取会话上下文。"""
        calls.append(query)
        return query

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code", "args": {"code": 'await call("read_context", {"query": "x"})'},
            "id": "parent", "type": "tool_call",
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, [read_context, run_code]),
    )
    node = adapt_agent_tool_node(
        ToolNode([read_context, run_code]), direct_tool_enabled=lambda name: name != "read_context",
    )
    result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
        request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    affected, = json.loads(result.content)["error"]["affected"]
    assert affected["error"]["code"] == "permission_denied"
    assert "read_context" in affected["error"]["message"]
    assert calls == []


async def test_subcall_events_and_settings_receipt_keep_only_public_fields(program_pool):
    events = []

    class Sink:
        async def bind_program_calls(self, model_id, parent_id, records):
            assert "private-secret" not in json.dumps(records)
            assert [item["sequence"] for item in records] == list(range(len(records)))

        async def prepare_tool_execution(self, _model_call_id, _tool_call_id):
            return None

        async def record_tool_subcall(self, *values):
            events.append(values)

    @tool("apply_settings")
    async def apply_settings(operation_id: str) -> dict[str, object]:
        """提交设置并返回回执。"""
        await bind_settings_operation(SettingsOperation(gateway_id="gateway-1", operation_id=operation_id, action="local"))
        return {
            "operation_id": operation_id,
            "state": "saved",
            "saved": True,
            "restart_required": False,
            "credential": "private-secret",
        }

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [apply_settings, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code",
            "args": {"code": 'x = await call("apply_settings", {"operation_id": "settings-op-1"})\nx["receipt"]'},
            "id": "parent", "type": "tool_call",
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    sink_token = set_current_model_delta_sink(Sink())
    try:
        result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
            request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
        )
    finally:
        reset_current_model_delta_sink(sink_token)

    receipt = json.loads(result.content)["result"]
    assert receipt["operation_id"] == "settings-op-1" and receipt["state"] == "saved"
    assert "private-secret" not in result.content
    assert [event[6] for event in events] == ["running", "submitting", "succeeded"]
    assert all(event[0] == "019bca51-0199-7381-8b63-e9d44c0e94f5" for event in events)
    assert all(event[1] == "parent" and event[3].startswith("cop_") for event in events)
    submitting = events[1]
    key = SettingsOperation.model_validate_json(submitting[7])
    assert (key.gateway_id, key.operation_id) == ("gateway-1", "settings-op-1")
    assert submitting[8] is None
    assert "settings-op-1" in events[2][8] and "private-secret" not in events[2][8]


async def test_invalid_child_arguments_do_not_enter_tool_body(program_pool):
    calls = []

    @tool("lookup")
    async def lookup(value: int) -> int:
        """读取一个整数。"""
        calls.append(value)
        return value

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [lookup, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code", "args": {"code": 'await call("lookup", {})'},
            "id": "parent", "type": "tool_call",
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
        request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    assert json.loads(result.content)["status"] == "error"
    assert calls == []


async def test_mixed_media_child_result_does_not_copy_image_payload_into_program(program_pool):
    secret_image = "encoded-private-image"

    @tool("read_media", response_format="content_and_artifact")
    async def read_media() -> tuple[list[dict[str, str]], dict[str, object]]:
        """返回混合文本和图片内容块。"""
        return ([
            {"type": "text", "text": "caption"},
            {"type": "image", "data": secret_image},
        ], {})

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [read_media, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code", "args": {"code": 'x = await call("read_media", {})\nx["result"]'},
            "id": "parent", "type": "tool_call",
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
        request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    caption, media = json.loads(result.content)["result"]
    assert caption["text"] == "caption" and media["omitted"] is True
    assert secret_image not in result.content


async def test_programmatic_mcp_same_tool_name_routes_to_each_frozen_gateway_target(program_pool):
    calls = []

    def make_target(name: str, gateway: str):
        @tool(name)
        async def search(query: str) -> str:
            """返回实际被选中的 Gateway。"""
            calls.append((gateway, query))
            return gateway

        return search.model_copy(update={"metadata": {
            "mcp_server_id": gateway,
            "mcp_connection_ref": f"mcp-connection:v1:{'a' * 32}:1",
        }})

    targets = [make_target("mcp__alpha__search", "alpha"), make_target("mcp__beta__search", "beta")]
    binding = build_extension_catalog_binding(
        catalog_revision="sha256:" + "b" * 64, generation=1,
        targets=[ExtensionTargetBindingInput(
            target_id=target.name, origin="mcp", server_id=target.metadata["mcp_server_id"],
            connection_ref=target.metadata["mcp_connection_ref"],
            input_schema=export_model_tool_json_schema(target),
        ) for target in targets],
    )
    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    invoker = create_extension_tool_invoker_tool(
        targets, catalog_binding_resolver=lambda: binding, invocation_context=context,
    )
    run_code = create_run_code_tool(invocation_context=context)
    tools = [invoker, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code", "id": "parent-mcp-routing", "type": "tool_call",
            "args": {"code": (
                'a = await call("invoke_extension_tool", {"tool_name": "mcp__alpha__search", "arguments": {"query": "x"}})\n'
                'b = await call("invoke_extension_tool", {"tool_name": "mcp__beta__search", "arguments": {"query": "x"}})\n'
                '[a["result"], b["result"]]'
            )},
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
        request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    assert json.loads(result.content)["result"] == ["alpha", "beta"]
    assert calls == [("alpha", "x"), ("beta", "x")]


async def test_programmatic_mcp_replacement_does_not_fall_back_and_invalid_parameters_never_enter_target(program_pool):
    calls = []

    @tool("mcp__mini__write")
    async def target(value: int) -> int:
        """模拟有参数的 MCP 写入。"""
        calls.append(value)
        return value

    def connection(generation: int) -> str:
        return f"mcp-connection:v1:{'a' * 32}:{generation}"

    sealed = build_extension_catalog_binding(
        catalog_revision="sha256:" + "c" * 64, generation=1,
        targets=[ExtensionTargetBindingInput(
            target_id=target.name, origin="mcp", server_id="mini", connection_ref=connection(1),
            input_schema=export_model_tool_json_schema(target),
        )],
    )
    replaced = target.model_copy(update={"metadata": {
        "mcp_server_id": "mini", "mcp_connection_ref": connection(2),
    }})
    # sealed target 与当前同名注册属于不同连接代次；执行点必须拒绝且不改投。
    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    invoker = create_extension_tool_invoker_tool(
        [replaced], catalog_binding_resolver=lambda: sealed, invocation_context=context,
    )
    run_code = create_run_code_tool(invocation_context=context)
    tools = [invoker, run_code]
    state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code", "id": "parent-mcp-stale", "type": "tool_call",
            "args": {"code": 'await call("invoke_extension_tool", {"tool_name": "mcp__mini__write", "arguments": {"value": 3}})'},
        }],
    )]}
    request = ToolCallRequest(
        tool_call=state["messages"][0].tool_calls[0], tool=run_code,
        state=state, runtime=_runtime(state, tools),
    )
    node = adapt_agent_tool_node(ToolNode(tools))
    result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
        request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    assert json.loads(result.content)["status"] == "error"
    assert "连接身份不一致" in result.content
    assert calls == []

    current = build_extension_catalog_binding(
        catalog_revision="sha256:" + "d" * 64, generation=2,
        targets=[ExtensionTargetBindingInput(
            target_id=target.name, origin="mcp", server_id="mini", connection_ref=connection(2),
            input_schema=export_model_tool_json_schema(replaced),
        )],
    )
    valid_invoker = create_extension_tool_invoker_tool(
        [replaced], catalog_binding_resolver=lambda: current, invocation_context=context,
    )
    valid_tools = [valid_invoker, run_code]
    valid_state = {"messages": [AIMessage(
        content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
        tool_calls=[{
            "name": "run_code", "id": "parent-mcp-invalid-args", "type": "tool_call",
            "args": {"code": 'await call("invoke_extension_tool", {"tool_name": "mcp__mini__write", "arguments": {}})'},
        }],
    )]}
    valid_request = ToolCallRequest(
        tool_call=valid_state["messages"][0].tool_calls[0], tool=run_code,
        state=valid_state, runtime=_runtime(valid_state, valid_tools),
    )
    valid_node = adapt_agent_tool_node(ToolNode(valid_tools))
    invalid_result = await ToolInvocationContextMiddleware(context).awrap_tool_call(
        valid_request, lambda child: valid_node._execute_tool_async(child, "tool_calls", child.runtime.config),
    )

    assert json.loads(invalid_result.content)["status"] == "error"
    assert "issues" in invalid_result.content
    assert calls == []


async def test_two_programmatic_parents_serialize_writes_and_unknown_effects(program_pool):
    import asyncio

    active = 0
    peak = 0
    writes = []

    @tool("write_path")
    async def write_path(path: str) -> str:
        """模拟按规范化资源路径写入。"""
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        writes.append(path)
        active -= 1
        return path

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [write_path, run_code]
    node = adapt_agent_tool_node(ToolNode(tools))
    middleware = ToolInvocationContextMiddleware(context)

    async def execute(parent_id: str, paths: list[str]):
        path_args = ", ".join(f'("write_path", {{"path": "{path}"}})' for path in paths)
        state = {"messages": [AIMessage(
            content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
            tool_calls=[{
                "name": "run_code", "id": parent_id, "type": "tool_call",
                "args": {"code": f"import asyncio\nawait asyncio.gather(*[call(name, args) for name, args in [{path_args}]])"},
            }],
        )]}
        request = ToolCallRequest(
            tool_call=state["messages"][0].tool_calls[0], tool=run_code,
            state=state, runtime=_runtime(state, tools),
        )
        return await middleware.awrap_tool_call(
            request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
        )

    results = await asyncio.gather(
        execute("orchestration-a", ["workspace/real.txt", "workspace/alias.txt"]),
        execute("orchestration-b", ["workspace/real.txt"]),
    )

    assert all(json.loads(result.content)["status"] == "success" for result in results)
    assert peak == 1
    assert sorted(writes) == ["workspace/alias.txt", "workspace/real.txt", "workspace/real.txt"]


async def test_two_programs_serialize_file_path_and_uri_alias_writes(program_pool, empty_workspace_scope):
    import asyncio

    from app.core.resource_uri import file_uri_child

    _, workspace = empty_workspace_scope
    config = Mock(spec=ConfigService)
    config.get_workspace_preview_max_bytes.return_value = 1024 * 1024
    config.get_workspace_file_default_limit.return_value = 500
    config.get_workspace_preview_binary_sample_bytes.return_value = 8192
    service = WorkspaceService(config_service=config, workspace_root=workspace)
    target = workspace / "same.txt"
    target.write_text("initial", encoding="utf-8")
    uri = file_uri_child(service.file_paths.workspace_uri, "same.txt")
    active = 0
    peak = 0
    writes = []

    @tool("write_file")
    async def write_file(path: str, value: str) -> str:
        """使用 Workspace 文件 owner 更新指定文件。"""
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            preimage = await service.get_file_content(path=path)
            result = await service.update_file_content(
                path=path, content=value, expected_revision=preimage.revision,
            )
            writes.append((result.path, value))
            return result.path
        finally:
            active -= 1

    context = ToolInvocationContext(program_pool=program_pool, thread_binding=ThreadRuntimeBinding(
        "session", "thr_00000000400070008000000000000002",
    ))
    run_code = create_run_code_tool(invocation_context=context)
    tools = [write_file, run_code]
    node = adapt_agent_tool_node(ToolNode(tools))
    middleware = ToolInvocationContextMiddleware(context)

    async def execute(parent_id: str, paths: list[str]):
        calls = ", ".join(
            f'("write_file", {{"path": "{path}", "value": "{parent_id}-{index}"}})'
            for index, path in enumerate(paths)
        )
        state = {"messages": [AIMessage(
            content="", response_metadata={"model_call_id": "019bca51-0199-7381-8b63-e9d44c0e94f5"},
            tool_calls=[{
                "name": "run_code", "id": parent_id, "type": "tool_call",
                "args": {"code": f"import asyncio\nawait asyncio.gather(*[call(name, args) for name, args in [{calls}]])"},
            }],
        )]}
        request = ToolCallRequest(
            tool_call=state["messages"][0].tool_calls[0], tool=run_code,
            state=state, runtime=_runtime(state, tools),
        )
        return await middleware.awrap_tool_call(
            request, lambda child: node._execute_tool_async(child, "tool_calls", child.runtime.config),
        )

    try:
        results = await asyncio.gather(
            execute("parent-a", ["same.txt", uri]),
            execute("parent-b", [uri]),
        )
        assert all(json.loads(result.content)["status"] == "success" for result in results)
        assert peak == 1
        assert len(writes) == 3 and all(path == uri for path, _ in writes)
        assert target.read_text(encoding="utf-8") in {value for _, value in writes}
    finally:
        service.close()


async def test_runtime_rejects_recursive_run_code(program_pool):
    async def dispatch(_name, _args):
        raise AssertionError("解释器不应派发递归调用")

    with pytest.raises(ValueError, match="不能递归"):
        await execute_program('await call("run_code", {"code": "pass"})', pool=program_pool, dispatch=dispatch)
