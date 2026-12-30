from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, NotRequired

from langchain.agents.middleware import AgentMiddleware, TodoListMiddleware, hook_config
from langchain.agents.middleware.types import AgentState, PrivateStateAttr
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langgraph.runtime import Runtime

from app.abstractions.internal_message import PreparedInternalMessage
from app.agents.tool_confirmation_middleware import complete_unexecuted_tool
from app.agents.tool_result_text import model_tool_message
from app.core.model_delta_context import get_current_model_delta_sink
from app.prompting import PromptSection, internal_message_factory
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)

MAX_INVALID_TOOL_CALL_RETRIES = 5


class StructuredToolCallState(AgentState):
    _invalid_tool_call_retry_count: Annotated[NotRequired[int], PrivateStateAttr]
    _invalid_tool_call_feedback: Annotated[NotRequired[dict[str, dict[str, str]]], PrivateStateAttr]


@dataclass(frozen=True, slots=True)
class InvalidStructuredToolCall:
    name: str
    call_id: str
    error: str


def _as_mapping(value: object) -> Mapping[str, object] | None:
    if isinstance(value, Mapping):
        return value
    model_dump = getattr(value, "model_dump", None)
    if not callable(model_dump):
        return None
    dumped = model_dump()
    return dumped if isinstance(dumped, Mapping) else None


def _reject_nonstandard_json_constant(value: str) -> None:
    raise ValueError(f"JSON 不允许常量 {value}")


def _invalid_structured_tool_calls(
    message: AIMessage,
) -> list[InvalidStructuredToolCall]:
    invalid_by_id: dict[str, InvalidStructuredToolCall] = {}
    seen_raw_call_ids: set[str] = set()
    raw_tool_calls = message.additional_kwargs.get("tool_calls")
    if raw_tool_calls is not None:
        if isinstance(raw_tool_calls, (str, bytes)) or not isinstance(
            raw_tool_calls, Sequence
        ):
            raise RuntimeError(
                "结构化工具调用列表格式无效：tool_calls 必须为数组，"
                f"实际类型为 {type(raw_tool_calls).__name__}"
            )
        for index, raw_call in enumerate(raw_tool_calls):
            call = _as_mapping(raw_call)
            if call is None:
                raise RuntimeError(
                    "结构化工具调用格式无效："
                    f"tool_calls[{index}] 必须为 object，"
                    f"实际类型为 {type(raw_call).__name__}"
                )
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id:
                raise RuntimeError(
                    "结构化工具调用缺少 tool_call_id："
                    f"tool_calls[{index}]"
                )
            if call_id in seen_raw_call_ids:
                raise RuntimeError(
                    "结构化工具调用包含重复 tool_call_id："
                    f"tool_call_id={call_id}"
                )
            seen_raw_call_ids.add(call_id)
            function = _as_mapping(call.get("function"))
            if function is None:
                raise RuntimeError(
                    "结构化工具调用缺少 function object："
                    f"tool_call_id={call_id}"
                )
            name = function.get("name")
            if not isinstance(name, str) or not name:
                raise RuntimeError(
                    "结构化工具调用缺少工具名称："
                    f"tool_call_id={call_id}"
                )
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                raise RuntimeError(  # noqa: TRY004 - 上游协议错误与其它无效响应共用运行时异常合同
                    "结构化工具调用参数格式无效："
                    "arguments 应为 JSON object 字符串，"
                    f"实际类型为 {type(arguments).__name__}，"
                    f"tool_call_id={call_id}"
                )
            try:
                parsed_arguments = json.loads(
                    arguments,
                    parse_constant=_reject_nonstandard_json_constant,
                )
            except json.JSONDecodeError as exc:
                error = f"arguments 不是合法 JSON：{exc.msg}（位置 {exc.pos}）"
            except (RecursionError, ValueError) as exc:
                error = f"arguments 不是合法 JSON：{exc}"
            else:
                if isinstance(parsed_arguments, dict):
                    continue
                error = (
                    "arguments 解析结果应为 JSON object，"
                    f"实际类型为 {type(parsed_arguments).__name__}"
                )
            invalid_by_id[call_id] = InvalidStructuredToolCall(name, call_id, error)

    for invalid_call in message.invalid_tool_calls:
        call_id = invalid_call.get("id")
        name = invalid_call.get("name")
        if not isinstance(call_id, str) or not call_id:
            raise RuntimeError("无效结构化工具调用缺少 tool_call_id")
        if call_id in invalid_by_id:
            continue
        if not isinstance(name, str) or not name:
            raise RuntimeError(
                f"无效结构化工具调用缺少工具名称: tool_call_id={call_id}"
            )
        raw_error = invalid_call.get("error")
        error = raw_error if isinstance(raw_error, str) and raw_error else "arguments 不是合法 JSON object"
        invalid_by_id[call_id] = InvalidStructuredToolCall(name, call_id, error)

    return list(invalid_by_id.values())


def tool_validation_notice(
    state: Mapping[str, object], messages: Sequence[BaseMessage],
) -> tuple[str, PreparedInternalMessage] | None:
    feedback = state.get("_invalid_tool_call_feedback")
    if not feedback:
        return None
    codec = LangChainMessageCodec()
    assistant = next((m for m in reversed(codec.latest_graph_group(messages)) if isinstance(m, AIMessage)), None)
    model_call_id = codec.model_call_id(assistant) if assistant is not None else None
    if not model_call_id or not isinstance(feedback, dict) or not feedback.keys() <= {
        call["id"] for call in assistant.invalid_tool_calls
    }:
        raise RuntimeError("工具参数错误反馈缺少原模型的无效声明")
    return model_call_id, internal_message_factory.build(
        kind="tool_call_validation",
        control="下列工具参数不是合法的 JSON 对象，调用未执行。请根据错误修正参数后再调用，勿重复已执行的其它调用。",
        sections=(PromptSection("history_evidence", {"errors": feedback}),),
    )


class SourceOwnedTodoListMiddleware(TodoListMiddleware):
    """保留官方工具、状态和并行校验。指令由 R04 提供，校验随最后一个模型后置节点提交。"""

    wrap_model_call = AgentMiddleware.wrap_model_call
    awrap_model_call = AgentMiddleware.awrap_model_call
    after_model = AgentMiddleware.after_model
    aafter_model = AgentMiddleware.aafter_model

    def finish(self, state: AgentState, runtime: Runtime, update: dict[str, Any]) -> list[ToolMessage]:
        errors = super().after_model(state, runtime)
        if not errors:
            return []
        # 只在并行冲突时核对本批已有回执。模型可在下一批复用调用 ID。
        messages = update.get("messages", [])
        settled = {message.tool_call_id for message in messages}
        for message in reversed(state["messages"]):
            if isinstance(message, AIMessage):
                break
            if isinstance(message, ToolMessage):
                settled.add(message.tool_call_id)
        # 上游只写调用 ID。图消息与原调用的未执行结果必须带同一工具名。
        pending = [
            model_tool_message(error.model_copy(update={"name": "write_todos", "status": "error",
                                                       "response_metadata": {"error_code": "invalid_arguments"}}))
            for error in errors["messages"] if error.tool_call_id not in settled
        ]
        if pending:
            update["messages"] = messages + pending
        return pending


class StructuredToolCallMiddleware(AgentMiddleware):
    """将损坏的结构化工具参数作为错误结果返回模型重新生成。"""

    state_schema = StructuredToolCallState

    def __init__(self, *, todo: SourceOwnedTodoListMiddleware | None = None) -> None:
        self._todo = todo

    def before_agent(
        self,
        state: StructuredToolCallState,
        runtime: Runtime,
    ) -> dict[str, Any]:
        return {"_invalid_tool_call_retry_count": 0, "_invalid_tool_call_feedback": {}}

    @hook_config(can_jump_to=["model"])
    def after_model(
        self,
        state: StructuredToolCallState,
        runtime: Runtime,
    ) -> dict[str, Any] | None:
        update = self._validate_arguments(state)
        if state.get("_invalid_tool_call_feedback"):
            update = update or {}
            update.setdefault("_invalid_tool_call_feedback", {})
        if self._todo is None or (update and "jump_to" in update):
            return update
        update = update or {}
        self._todo.finish(state, runtime, update)
        return update or None

    @hook_config(can_jump_to=["model"])
    async def aafter_model(
        self, state: StructuredToolCallState, runtime: Runtime,
    ) -> dict[str, Any] | None:
        update = self.after_model(state, runtime)
        if not update:
            return update
        for message in update.get("messages", ()):
            await complete_unexecuted_tool(state, message, reason="invalid_tool_call")
        feedback = update.get("_invalid_tool_call_feedback")
        if feedback and (sink := get_current_model_delta_sink()) is not None:
            model_call_id = LangChainMessageCodec().model_call_id(state["messages"][-1])
            if not model_call_id:
                raise RuntimeError("工具参数错误缺少原模型调用身份")
            for call_id, detail in feedback.items():
                await sink.reject_invalid_tool_call(model_call_id, call_id, detail["error"])
        return update

    @staticmethod
    def _validate_arguments(state: StructuredToolCallState) -> dict[str, Any] | None:
        messages = state.get("messages", [])
        if not messages or not isinstance(messages[-1], AIMessage):
            return None

        message = messages[-1]
        invalid_calls = _invalid_structured_tool_calls(message)
        retry_count = state.get("_invalid_tool_call_retry_count", 0)
        if not invalid_calls:
            if retry_count:
                return {"_invalid_tool_call_retry_count": 0}
            return None
        if retry_count >= MAX_INVALID_TOOL_CALL_RETRIES:
            names = ", ".join(call.name for call in invalid_calls)
            raise RuntimeError(
                "模型连续生成无效结构化工具参数，已达到重试上限："
                f"tools={names}, retries={MAX_INVALID_TOOL_CALL_RETRIES}"
            )

        invalid_ids = {call.call_id for call in invalid_calls}
        declared = {call["id"] for call in message.tool_calls}
        # LangChain 可将截断的 JSON 修复成可执行声明。只有这种声明才允许配对工具回执。
        # 完全无法解析的片段保留在原消息上，纠错提示随下一次请求的执行来源交付。
        error_messages = [
            model_tool_message(ToolMessage(
                response_metadata={"error_code": "invalid_arguments"},
                content=(
                    f'ERROR: Your input to the tool "{call.name}" was invalid '
                    f"({call.error}).\nPlease check your input and try again."
                ),
                name=call.name,
                tool_call_id=call.call_id,
                status="error",
            ))
            for call in invalid_calls if call.call_id in declared
        ]
        feedback = {
            call.call_id: {"name": call.name, "error": call.error}
            for call in invalid_calls if call.call_id not in declared
        }
        update: dict[str, Any] = {"_invalid_tool_call_retry_count": retry_count + 1}
        if error_messages:
            update["messages"] = error_messages
        if feedback:
            update["_invalid_tool_call_feedback"] = feedback
        if not declared.difference(invalid_ids):
            update["jump_to"] = "model"
        return update
