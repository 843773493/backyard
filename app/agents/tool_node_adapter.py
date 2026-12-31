"""适配 LangGraph ToolNode 的审批执行、原调用身份和完整结果内容。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext
from dataclasses import replace
from typing import Any, Literal

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolCall, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool, Tool
from langgraph.prebuilt.tool_node import ToolCallRequest, ToolNode, ToolRuntime
from langgraph.types import Command

from app.agents.model_tool_schema import CallBoundStructuredTool
from app.agents.tool_confirmation_middleware import (
    approved_tool_call,
    complete_unexecuted_tool,
)
from app.agents.tool_identity import EXTENSION_TOOL_INVOKER_NAME
from app.agents.tool_invocation_context import (
    programmatic_parent_call_id,
    tool_execution_boundary,
    tool_requires_commit,
)
from app.agents.tool_result_text import ToolPolicyDenied, model_tool_message
from app.core.execution_pause import current_execution_pause
from app.core.shielded_cleanup import run_sync_shielded
from app.core.turn_execution_scope import (
    ScopeCancelledError,
    get_current_turn_execution_scope,
)
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import (
    provider_tool_call_id,
    scoped_tool_call_id,
)
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    current_execution_writes,
)


class DerivedToolPolicyMiddleware(AgentMiddleware):
    """派生只收窄实际调用权限，模型可见 schema 仍取冻结的来源。"""

    def __init__(self, allowed_tool_ids: tuple[str, ...], permit: Callable[[str], bool] | None = None) -> None:
        self._allowed = frozenset(allowed_tool_ids)
        self._permit = permit

    def _denial(self, request: ToolCallRequest) -> ToolMessage | None:
        call = approved_tool_call(request.state, request.tool_call)
        target = call["name"]
        if target == EXTENSION_TOOL_INVOKER_NAME:
            arguments = call.get("args")
            target = arguments.get("tool_name") if isinstance(arguments, Mapping) else None
        outside = not isinstance(target, str) or target not in self._allowed
        if not outside and (self._permit is None or self._permit(target)):
            return None
        # 未授权的扩展名称可能是任意输入，不据此确认隐藏定义。
        public = target if not outside or call["name"] != EXTENSION_TOOL_INVOKER_NAME else None
        return ToolPolicyDenied(public, outside_scope=outside).message(request.tool_call["name"], request.tool_call["id"])

    @staticmethod
    def _result(result: ToolMessage | Command) -> ToolMessage:
        if not isinstance(result, ToolMessage):
            raise TypeError("derived-tool-command-unsupported: 派生工具不得修改 Graph 状态；已发生的操作仍由原 owner 保存")
        return result

    def wrap_tool_call(
        self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage:
        denied = self._denial(request)
        return denied if denied is not None else self._result(handler(request))

    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage:
        denied = await run_sync_shielded(self._denial, request)
        return denied if denied is not None else self._result(await handler(request))


class AgentToolNode(ToolNode):
    """沿用框架调度，应用审批覆盖、保留原调用配对和完整内容块。"""

    def __init__(self, tools, *, direct_tool_enabled: Callable[[str], bool] | None = None, **options) -> None:
        super().__init__(tools, **options)
        self._direct_tool_enabled = direct_tool_enabled

    def _denied_result(self, request: ToolCallRequest, emitting: ToolCall) -> ToolMessage | None:
        target = request.tool_call["name"]
        # 扩展由信封解析冻结绑定后检查真实目标。
        if (self._direct_tool_enabled is None or target == EXTENSION_TOOL_INVOKER_NAME
                or self._direct_tool_enabled(target)):
            return None
        return ToolPolicyDenied(target).message(emitting["name"], emitting["id"])

    async def run_confirmed(self, call: ToolCall, state: dict, runtime, config: RunnableConfig):
        """与 ToolNode._afunc 使用同一套运行时注入和中间件，单项不另起一张图。"""
        tool_runtime = ToolRuntime(
            state=state, tool_call_id=call["id"], config=config, context=runtime.context, store=runtime.store,
            stream_writer=runtime.stream_writer, tools=list(self.tools_by_name.values()),
            execution_info=runtime.execution_info, server_info=runtime.server_info,
        )
        scope = get_current_turn_execution_scope()
        try:
            return await self._invoke_one(call, "dict", tool_runtime)
        except ScopeCancelledError as error:
            # Turn 打断会先广播给等待资源的工具。让生命周期按取消收尾，保留独立工具故障。
            if scope is None or not scope.cancellation_signal.is_cancelled:
                raise
            raise asyncio.CancelledError(error.reason) from error

    async def _arun_one(
        self, call: ToolCall, input_type: Literal["list", "dict", "tool_calls"],
        tool_runtime: ToolRuntime,
    ) -> ToolMessage | Command | list[Command | ToolMessage]:
        scope = get_current_turn_execution_scope()
        if scope is not None and scope.loop_step.tool_tasks:
            messages = tool_runtime.state["messages"]
            source = next(message for message in reversed(messages) if isinstance(message, AIMessage))
            model = source.response_metadata.get("model_call_id")
            if model:
                raw = provider_tool_call_id(ItemProjectionIdentity(model_call_id=model), call["id"])
                if task := scope.loop_step.tool_tasks.get(scoped_tool_call_id(model, raw)):
                    return await task
        return await self._invoke_one(call, input_type, tool_runtime)

    async def _invoke_one(self, call: ToolCall, input_type, tool_runtime: ToolRuntime):
        # 暂停等待发生在所有工具中间件之前，尚未准入时不创建局部超时 scope。
        if pause := current_execution_pause():
            await pause.wait_until_resumed()
        return await super()._arun_one(call, input_type, tool_runtime)

    def _apply_tool_approval(self, request: ToolCallRequest) -> ToolCallRequest:
        approved_call = approved_tool_call(request.state, request.tool_call)
        if approved_call is request.tool_call:
            return request
        return replace(request, tool_call=approved_call, tool=self.tools_by_name.get(approved_call["name"]))

    # TODO: 上游支持在执行端解析审批覆盖后，移除这两个私有入口适配。
    # 在现有身份／结果中间件之后覆盖，保证 emitting call 始终取自原 AI carrier。
    def _execute_tool_sync(self, request: ToolCallRequest, input_type, config: RunnableConfig):
        execution_request = self._apply_tool_approval(request)
        if queue := current_execution_writes():
            if tool_requires_commit(execution_request.tool):
                queue.flush_sync()
            else:
                queue.check()
        if scope := get_current_turn_execution_scope():
            scope.raise_if_cancelled()
        if denied := self._denied_result(execution_request, request.tool_call):
            return denied
        result = super()._execute_tool_sync(execution_request, input_type, config)
        if isinstance(result, ToolMessage) and execution_request.tool is None:
            result.response_metadata["error_code"] = "tool_not_found"
        return self._restore_emitting_tool_name(result, request.tool_call, input_type) if execution_request is not request else result

    async def _execute_tool_async(self, request: ToolCallRequest, input_type, config: RunnableConfig):
        execution_request = self._apply_tool_approval(request)
        # 扩展信封需要先解析原封存目标，不能按模型传入的目标名称判定只读。
        tool = execution_request.tool
        envelope = isinstance(tool, CallBoundStructuredTool) and tool.name == EXTENSION_TOOL_INVOKER_NAME
        child = programmatic_parent_call_id() is not None
        if child:
            # 沿 ToolNode 注入参数与执行策略，子调用没有 Provider 声明，不派发第二组 Graph 回调。
            config = {**config, "callbacks": []}
        orchestration = tool is not None and tool.name == "run_code"
        if (envelope or orchestration) and (pause := current_execution_pause()):
            # 解析和中间件可能跨过暂停；父编排不占用其子调用所需的在途名额。
            await pause.wait_until_resumed()
        async with nullcontext() if envelope or orchestration else tool_execution_boundary(tool):
            if denied := self._denied_result(execution_request, request.tool_call):
                if not child:
                    await complete_unexecuted_tool(request.state, model_tool_message(denied), reason="policy_denied")
                return denied
            result = await super()._execute_tool_async(execution_request, input_type, config)
            if isinstance(result, ToolMessage) and result.status == "error" and tool is None:
                result.response_metadata["error_code"] = "tool_not_found"
        if execution_request is not request:
            result = self._restore_emitting_tool_name(result, request.tool_call, input_type)
        if tool is None and not child:
            assert isinstance(result, ToolMessage)
            await complete_unexecuted_tool(request.state, model_tool_message(result), reason="policy_denied")
        return result

    def _restore_emitting_tool_name(
        self, result: ToolMessage | Command | list[Command | ToolMessage], emitting_call: ToolCall,
        input_type: Literal["list", "dict", "tool_calls"],
    ) -> ToolMessage | Command | list[Command | ToolMessage]:
        # 结果属于原模型调用；实际执行目标仍由审批决定、工具事件和输出引用记录。
        if isinstance(result, ToolMessage):
            return result.model_copy(update={"name": emitting_call["name"]})
        if isinstance(result, Command):
            return self._validate_tool_command(result, emitting_call, input_type)
        normalized = [item.model_copy(update={"name": emitting_call["name"]}) if isinstance(item, ToolMessage) else item
                      for item in result]
        return self._validate_tool_command_list(normalized, emitting_call, input_type)

    # TODO: 上游 ToolNode 的内容白名单支持标准音视频块后，移除此私有协议适配。
    def _normalize_tool_response(
        self, response: Any, tool_call: ToolCall,
        input_type: Literal["list", "dict", "tool_calls"],
    ) -> ToolMessage | Command | list[Command | ToolMessage]:
        if isinstance(response, ToolMessage):
            return response
        return super()._normalize_tool_response(response, tool_call, input_type)

    def _validate_tool_command_list(
        self, response: list[Command | ToolMessage], tool_call: ToolCall,
        input_type: Literal["list", "dict", "tool_calls"],
    ) -> list[Command | ToolMessage]:
        messages = [item for item in response if isinstance(item, ToolMessage)]
        for item in response:
            if isinstance(item, Command) and isinstance(item.update, dict):
                messages.extend(message for message in item.update.get(self._messages_key, [])
                                if isinstance(message, ToolMessage))
        if sum(message.tool_call_id == tool_call["id"] for message in messages) != 1:
            raise ValueError(f"工具 {tool_call['name']} 必须恰好返回一个与 {tool_call['id']!r} 配对的终态结果")
        return [self._validate_tool_command(item, tool_call, input_type, require_terminator=False)
                if isinstance(item, Command) else item for item in response]


def _invalid_arguments(error) -> str:
    # 仅交付字段路径与约束，不把可能含凭据的输入对象复制进失败正文。
    issues = [{"field": ".".join(map(str, item["loc"])), "rule": item["type"]} for item in error.errors()]
    return json.dumps({"code": "invalid_arguments", "message": "工具参数无效，请核对字段和类型。", "issues": issues}, ensure_ascii=False)


def adapt_agent_tool_node(
    node: ToolNode, *, direct_tool_enabled: Callable[[str], bool] | None = None,
) -> AgentToolNode:
    """在 SDK 发出工具终态事件之前统一处理工具主动声明的业务失败。"""
    # BaseTool 只转换 ToolException，并沿原 on_tool_end 发布配对结果。
    # 在 ToolNode 捕获会晚于 on_tool_error，实时事件将看不到该工具结果。
    tools = []
    for tool in node.tools_by_name.values():
        # 这两类工具缺少 coroutine 时，LangChain 会把整个 invoke 连同开始回调移到工作线程。
        if isinstance(tool, (StructuredTool, Tool)) and tool.coroutine is None:
            raise TypeError(f"直接工具 {tool.name!r} 缺少异步入口，请提供 coroutine 以在执行事件循环中登记工具回调")
        tools.append(tool.model_copy(update={"handle_tool_error": tool.handle_tool_error or True,
                                            "handle_validation_error": tool.handle_validation_error or _invalid_arguments}))
    return AgentToolNode(
        tools, name=node.name, direct_tool_enabled=direct_tool_enabled,
        tags=list(node.tags) if node.tags is not None else None,
        handle_tool_errors=node._handle_tool_errors, messages_key=node._messages_key,
        wrap_tool_call=node._wrap_tool_call, awrap_tool_call=node._awrap_tool_call,
    )


def extract_agent_tools_by_name(agent: Any) -> dict[str, Any]:
    """提取图中 ToolNode 的已注册工具，集中隔离框架节点结构访问。"""
    graph_view = agent.get_graph()
    nodes = getattr(graph_view, "nodes", {}) or {}
    tool_map: dict[str, Any] = {}
    for node in nodes.values():
        candidate = getattr(node, "data", node)
        tools_by_name = getattr(candidate, "tools_by_name", None)
        if isinstance(tools_by_name, dict):
            tool_map.update(tools_by_name)
    return tool_map
