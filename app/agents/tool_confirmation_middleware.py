from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, NotRequired, TypedDict, cast

# TODO: LangChain 尚未从 middleware 顶层导出 HITL TypedDict；升级后改用公开导出。
from langchain.agents.middleware.human_in_the_loop import (
    HITLRequest,
    HITLResponse,
    HumanInTheLoopMiddleware,
    InterruptOnConfig,
)
from langchain.agents.middleware.types import AgentState, PrivateStateAttr
from langchain_core.messages import AIMessage, BaseMessage, ToolCall, ToolMessage
from langchain_core.tools import ToolException
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from app.abstractions.internal_message import PreparedInternalMessage
from app.agents.tool_identity import EXTENSION_TOOL_INVOKER_NAME
from app.agents.tool_result_text import model_tool_message
from app.core.execution_admission_context import current_execution_admission
from app.core.model_delta_context import (
    ToolNonExecutionReason,
    get_current_model_delta_sink,
)
from app.prompting import PromptSection, internal_message_factory
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)

if TYPE_CHECKING:
    from app.agents.structured_tool_call_middleware import SourceOwnedTodoListMiddleware

ReviewDescription = Callable[[AIMessage, ToolCall], Awaitable[str]]


class ToolApprovalNotice(TypedDict):
    execution_id: str
    model_call_id: str
    decisions: dict[str, dict[str, str]]


class ToolApprovalState(AgentState):
    tool_approval_edits: Annotated[NotRequired[dict[str, ToolCall]], PrivateStateAttr]
    tool_approval_notice: Annotated[NotRequired[ToolApprovalNotice | None], PrivateStateAttr]


def approved_tool_call(state: object, original: ToolCall) -> ToolCall:
    """执行与输出归档共用本批审批编辑，身份绑定仍核对原模型调用。"""
    if not isinstance(state, Mapping):
        return original
    edits = cast(dict[str, ToolCall], state.get("tool_approval_edits", {}))
    if not edits:
        return original
    call_id = original["id"]
    if not isinstance(call_id, str) or not call_id:
        raise ValueError("工具审批编辑缺少原调用身份")
    revised = edits.get(call_id, original)
    if revised["id"] != original["id"]:
        raise ValueError("工具审批编辑不能改变原调用身份")
    return revised


async def complete_unexecuted_tool(
    state: Mapping[str, object], message: ToolMessage, *, reason: ToolNonExecutionReason,
) -> None:
    """无 SDK 调用的结果沿原 canonical writer 结算，不制造工具回调。"""
    sink = get_current_model_delta_sink()
    if sink is None:
        return
    assistant = next(message for message in reversed(cast(Sequence[BaseMessage], state["messages"])) if isinstance(message, AIMessage))
    model_call_id = LangChainMessageCodec().model_call_id(assistant)
    if model_call_id is None:
        raise RuntimeError("工具结果缺少原 emitting ModelCall identity")
    await sink.complete_tool_without_execution(message, model_call_id=model_call_id, reason=reason)


class ToolConfirmationMiddleware(HumanInTheLoopMiddleware):
    """直接工具与扩展目标共用官方审批协议，模型原始调用始终不可变。"""

    state_schema = ToolApprovalState

    def __init__(
        self, confirmation_tool_names: frozenset[str], *,
        interrupt_on: dict[str, bool | InterruptOnConfig] | None = None,
        review_descriptions: Mapping[str, ReviewDescription] | None = None,
        todo: SourceOwnedTodoListMiddleware | None = None,
    ) -> None:
        super().__init__(interrupt_on or {}, description_prefix="模型请求执行需要人工确认的工具。")
        self._confirmation_tool_names = confirmation_tool_names
        self._descriptions = review_descriptions or {}
        self._todo = todo

    @staticmethod
    def _target(tool_call: ToolCall) -> ToolCall:
        if tool_call["name"] != EXTENSION_TOOL_INVOKER_NAME:
            return tool_call
        tool_name = tool_call["args"].get("tool_name")
        arguments = tool_call["args"].get("arguments", {})
        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            return tool_call
        return ToolCall(name=tool_name, args=arguments, id=tool_call["id"], type="tool_call")

    def review_target(self, call: ToolCall) -> tuple[ToolCall, InterruptOnConfig] | None:
        if (config := self.interrupt_on.get(call["name"])) is not None:
            return call, config
        target = self._target(call)
        if target["name"] in self._confirmation_tool_names:
            return target, InterruptOnConfig(allowed_decisions=["approve", "edit", "reject", "respond"])
        return None

    def _select(
        self, state: AgentState,
    ) -> tuple[AIMessage | None, list[tuple[ToolCall, ToolCall, InterruptOnConfig]], dict[str, str | ToolMessage]]:
        assistant = None
        settled = set()
        for message in reversed(state["messages"]):
            if isinstance(message, AIMessage):
                assistant = message
                break
            if isinstance(message, ToolMessage):
                settled.add(message.tool_call_id)
        selected = []
        for call in assistant.tool_calls if assistant else ():
            if call["id"] in settled:
                continue
            if review := self.review_target(call):
                selected.append((call, *review))
        descriptions: dict[str, str | ToolMessage] = {}
        if selected and (admission := current_execution_admission()) is not None and admission.execution_origin == "internal":
            for call, _, _ in selected:
                call_id = call["id"]
                if not call_id:
                    raise ValueError("工具审批缺少稳定 tool_call_id")
                descriptions[call_id] = ToolMessage(
                    content="当前执行不支持人工确认，工具未执行。请在可交互的会话中发起。",
                    name=call["name"], tool_call_id=call_id, status="error",
                )
        return assistant, selected, descriptions

    def after_model(self, state: AgentState, runtime: Runtime) -> dict[str, object]:
        _, selected, descriptions = self._select(state)
        result = self._review(state, runtime, selected, descriptions)
        if self._todo is not None:
            self._todo.finish(state, runtime, result)
        return result

    def _review(
        self, state: AgentState, runtime: Runtime, selected: list[tuple[ToolCall, ToolCall, InterruptOnConfig]],
        descriptions: dict[str, str | ToolMessage],
    ) -> dict[str, object]:
        # 每批模型输出都清空旧审批，Provider 复用 call ID 时不得借用前批决定。
        decisions: dict[str, dict[str, str]] = {}
        result: dict[str, object] = {"tool_approval_edits": {}, "tool_approval_notice": None}
        requested = []
        actions = []
        reviews = []
        messages: list[ToolMessage] = []
        for call, target, config in selected:
            description = descriptions.get(call["id"] or "")
            if isinstance(description, ToolMessage):
                messages.append(model_tool_message(description.model_copy(update={"response_metadata": {"error_code": "permission_denied"}})))
                continue
            if description is None and self._target(call)["name"] in self._descriptions:
                raise RuntimeError("工具审批需要异步核对实际操作目标")
            if description is not None:
                # 已绑定实际操作的预览不能在批准时改成另一目标。仍受显式规则允许的决定限制。
                allowed = [choice for choice in config["allowed_decisions"] if choice in ("approve", "reject")]
                if not allowed:
                    raise ValueError("已冻结的工具操作没有可用的审批决定")
                config = InterruptOnConfig(allowed_decisions=allowed)
            # TODO: 上游公开请求构造／决定处理端口后，移除这两个私有方法调用。
            action, review = self._create_action_and_config(target, config, state, runtime)
            if description is not None:
                action["description"] = description
            requested.append((call, target, config))
            actions.append(action)
            reviews.append(review)
        if not requested:
            if messages:
                result["messages"] = messages
            return result
        response = cast(HITLResponse, interrupt(HITLRequest(action_requests=actions, review_configs=reviews)))
        if len(response["decisions"]) != len(requested):
            raise ValueError("工具审批决定数量与原调用数量不一致")
        edits: dict[str, ToolCall] = {}
        for (original, target, config), decision in zip(requested, response["decisions"], strict=True):
            revised, message = self._process_decision(decision, target, config)
            call_id = original["id"]
            if not isinstance(call_id, str) or not call_id:
                raise ValueError("工具审批缺少稳定 tool_call_id")
            if decision["type"] == "edit":
                if revised is None:
                    raise RuntimeError("编辑决定缺少工具调用")
                edits[call_id] = (
                    ToolCall(name=EXTENSION_TOOL_INVOKER_NAME,
                             args={"tool_name": revised["name"], "arguments": revised["args"]},
                             id=call_id, type="tool_call")
                    if original["name"] == EXTENSION_TOOL_INVOKER_NAME and target is not original
                    else revised
                )
                decisions[call_id] = {"decision": "edit", "tool_name": self._target(edits[call_id])["name"]}
            if message is not None:
                messages.append(model_tool_message(message.model_copy(update={"name": original["name"],
                    "response_metadata": {"error_code": "permission_denied"}})))
                decisions[call_id] = {"decision": decision["type"]}
        result["tool_approval_edits"] = edits
        if decisions and (admission := current_execution_admission()) is not None:
            assistant = next(m for m in reversed(state["messages"]) if isinstance(m, AIMessage))
            model_call_id = LangChainMessageCodec().model_call_id(assistant)
            if model_call_id is None:
                raise RuntimeError("工具审批决定缺少原 ModelCall 归属")
            result["tool_approval_notice"] = ToolApprovalNotice(
                execution_id=admission.execution_id, model_call_id=model_call_id, decisions=decisions,
            )
        if messages:
            result["messages"] = messages
        return result

    async def aafter_model(self, state: AgentState, runtime: Runtime) -> dict[str, object]:
        assistant, selected, descriptions = self._select(state)
        for call, _, _ in selected:
            if isinstance(descriptions.get(call["id"] or ""), ToolMessage):
                continue
            target = self._target(call)
            describe = self._descriptions.get(target["name"])
            if describe is None:
                continue
            call_id = call["id"]
            if not call_id or call_id in descriptions:
                raise ValueError("工具审批缺少唯一的工具调用身份")
            try:
                assert assistant is not None
                descriptions[call_id] = await describe(assistant, target)
            except ToolException as error:
                descriptions[call_id] = ToolMessage(
                    content=str(error), tool_call_id=call_id, name=call["name"], status="error",
                )
        result = self._review(state, runtime, selected, descriptions)
        for message in cast(list[ToolMessage], result.get("messages", [])):
            denied = isinstance(descriptions.get(message.tool_call_id), ToolMessage)
            await complete_unexecuted_tool(state, message, reason="policy_denied" if denied else "user_approval")
        if self._todo is not None:
            for error in self._todo.finish(state, runtime, result):
                await complete_unexecuted_tool(state, error, reason="invalid_tool_call")
        return result


def tool_approval_decision_notice(
    state: Mapping[str, object], messages: Sequence[BaseMessage],
) -> tuple[str, PreparedInternalMessage] | None:
    notice = cast(ToolApprovalNotice | None, state.get("tool_approval_notice"))
    if notice is None or (admission := current_execution_admission()) is None or notice["execution_id"] != admission.execution_id:
        return None
    decisions = notice["decisions"]
    codec = LangChainMessageCodec()
    group = codec.latest_graph_group(messages)
    assistant = next((message for message in reversed(group) if isinstance(message, AIMessage)), None)
    model_call_id = codec.model_call_id(assistant) if assistant is not None else None
    # 全组参数错误时直接跳回模型，上一批审批节点没有再次执行，不能借用它的决定。
    if model_call_id is not None and model_call_id != notice["model_call_id"]:
        return None
    if assistant is None or model_call_id is None or not decisions.keys() <= {call["id"] for call in assistant.tool_calls}:
        raise RuntimeError("工具审批通知缺少原 ModelCall 归属")
    return model_call_id, internal_message_factory.build(
        kind="tool_approval_decision",
        control="用户已对以下工具调用作出审批决定，按原 tool_call_id 与结果对应。"
                "edit 表示用户修改了调用，以注明的工具和实际回执为准，勿从原参数推断执行对象。"
                "reject 表示用户拒绝，工具未执行；respond 表示工具未执行，结果正文由用户提供。"
                "不要自动重新发起被修改、拒绝或代答的原调用。",
        sections=(PromptSection("control_context", {"decisions": decisions}),),
    )
