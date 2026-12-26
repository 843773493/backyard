from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Annotated, NotRequired, TypedDict, cast

# TODO: LangChain 尚未从 middleware 顶层导出 HITL TypedDict；升级后改用公开导出。
from langchain.agents.middleware.human_in_the_loop import (
    HITLRequest,
    HITLResponse,
    HumanInTheLoopMiddleware,
    InterruptOnConfig,
)
from langchain.agents.middleware.types import AgentState, PrivateStateAttr
from langchain_core.messages import AIMessage, BaseMessage, ToolCall, ToolMessage
from langgraph.runtime import Runtime
from langgraph.types import interrupt
from pydantic import BaseModel

from app.abstractions.internal_message import PreparedInternalMessage
from app.agents.tool_identity import EXTENSION_TOOL_INVOKER_NAME
from app.agents.tools.settings import SettingsSession
from app.core.execution_admission_context import (
    current_execution_admission,
    require_current_execution_admission,
)
from app.core.model_delta_context import get_current_model_delta_sink
from app.prompting import PromptSection, internal_message_factory
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)


class ToolApprovals:
    """仅在当前图、当前模型批次内交付一次真实用户批准。"""

    def __init__(self) -> None:
        self._accepted: dict[tuple[str, str, str], dict] = {}

    def clear(self) -> None:
        self._accepted.clear()

    def approve(self, name: str, call_id: str, arguments: dict) -> None:
        admission = require_current_execution_admission()
        if admission.execution_origin != "turn":
            raise PermissionError("后台执行不能代替用户审批")
        self._accepted[admission.execution_id, name, call_id] = arguments

    def consume(self, name: str, call_id: str, arguments: dict, *, schema: type[BaseModel] | None = None) -> None:
        identity = require_current_execution_admission().execution_id, name, call_id
        approved = self._accepted.pop(identity, None)
        if approved is not None and schema is not None:
            approved = schema.model_validate(approved).model_dump(mode="json")
        if approved != arguments:
            raise PermissionError("当前调用没有匹配的用户批准，请重新预览")


def _requires_exact_approval(target: ToolCall) -> bool:
    request = target["args"].get("request")
    return target["name"] == "apply_settings" or (
        target["name"] == "connections.manage" and isinstance(request, dict)
        and request.get("operation") in ("register", "update", "unregister", "stop")
    )


class ToolApprovalNotice(TypedDict):
    execution_id: str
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


async def complete_tool_approval_results(state: Mapping[str, object], messages: Sequence[ToolMessage]) -> None:
    """无 SDK 调用的审批结果沿原 canonical writer 结算，不制造工具回调。"""
    sink = get_current_model_delta_sink()
    if sink is None:
        return
    assistant = next(message for message in reversed(cast(Sequence[BaseMessage], state["messages"])) if isinstance(message, AIMessage))
    model_call_id = LangChainMessageCodec().model_call_id(assistant)
    if model_call_id is None:
        raise RuntimeError("工具审批结果缺少原 emitting ModelCall identity")
    for message in messages:
        await sink.complete_tool_approval(message, model_call_id=model_call_id)


class ToolConfirmationMiddleware(HumanInTheLoopMiddleware):
    """直接工具与扩展目标共用官方审批协议，模型原始调用始终不可变。"""

    state_schema = ToolApprovalState

    def __init__(
        self, confirmation_tool_names: frozenset[str], *,
        interrupt_on: dict[str, bool | InterruptOnConfig] | None = None,
        settings_session: SettingsSession | None = None,
        tool_approvals: ToolApprovals | None = None,
    ) -> None:
        super().__init__(interrupt_on or {}, description_prefix="模型请求执行需要人工确认的工具。")
        self._confirmation_tool_names = confirmation_tool_names
        self._settings_session = settings_session
        self._tool_approvals = tool_approvals

    @staticmethod
    def _target(tool_call: ToolCall) -> ToolCall:
        if tool_call["name"] != EXTENSION_TOOL_INVOKER_NAME:
            return tool_call
        tool_name = tool_call["args"].get("tool_name")
        arguments = tool_call["args"].get("arguments", {})
        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            return tool_call
        return ToolCall(name=tool_name, args=arguments, id=tool_call["id"], type="tool_call")

    def after_model(self, state: AgentState, runtime: Runtime) -> dict[str, object]:
        assistant = next((message for message in reversed(state["messages"]) if isinstance(message, AIMessage)), None)
        # 每批模型输出都清空旧审批，Provider 复用 call ID 时不得借用前批决定。
        decisions: dict[str, dict[str, str]] = {}
        result: dict[str, object] = {"tool_approval_edits": {}, "tool_approval_notice": None}
        if self._tool_approvals is not None:
            self._tool_approvals.clear()
        if assistant is None:
            return result
        requested = []
        actions = []
        reviews = []
        for call in assistant.tool_calls:
            target = self._target(call)
            config = self.interrupt_on.get(call["name"])
            description = None
            if _requires_exact_approval(target):
                config = InterruptOnConfig(allowed_decisions=["approve", "reject"])
                if target["name"] == "apply_settings":
                    description = self._settings_session.review(target["args"]) if self._settings_session else None
                    if description is None:
                        # 缺预览时由执行入口只读查账或拒绝，不能凭模型参数创建审批。
                        continue
            elif config is not None:
                target = call
            elif target["name"] in self._confirmation_tool_names:
                config = InterruptOnConfig(allowed_decisions=["approve", "edit", "reject", "respond"])
            else:
                continue
            # TODO: 上游公开请求构造／决定处理端口后，移除这两个私有方法调用。
            action, review = self._create_action_and_config(target, config, state, runtime)
            if description is not None:
                action["description"] = description
            requested.append((call, target, config))
            actions.append(action)
            reviews.append(review)
        if not requested:
            return result
        response = cast(HITLResponse, interrupt(HITLRequest(action_requests=actions, review_configs=reviews)))
        if len(response["decisions"]) != len(requested):
            raise ValueError("工具审批决定数量与原调用数量不一致")
        edits: dict[str, ToolCall] = {}
        messages: list[ToolMessage] = []
        for (original, target, config), decision in zip(requested, response["decisions"], strict=True):
            revised, message = self._process_decision(decision, target, config)
            call_id = original["id"]
            if not isinstance(call_id, str) or not call_id:
                raise ValueError("工具审批缺少稳定 tool_call_id")
            if _requires_exact_approval(target):
                if decision["type"] not in ("approve", "reject"):
                    raise ValueError("此操作只允许确认或拒绝，修改后必须重新预览")
                if decision["type"] == "approve":
                    if self._tool_approvals is None:
                        raise PermissionError("缺少当前运行图的审批绑定")
                    self._tool_approvals.approve(target["name"], call_id, target["args"])
                elif target["name"] == "apply_settings" and self._settings_session is not None:
                    self._settings_session.pending = None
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
                messages.append(message.model_copy(update={"name": original["name"]}))
                decisions[call_id] = {"decision": decision["type"]}
        result["tool_approval_edits"] = edits
        if decisions and (admission := current_execution_admission()) is not None:
            result["tool_approval_notice"] = ToolApprovalNotice(execution_id=admission.execution_id, decisions=decisions)
        if messages:
            result["messages"] = messages
        return result

    async def aafter_model(self, state: AgentState, runtime: Runtime) -> dict[str, object]:
        result = self.after_model(state, runtime)
        if "messages" in result:
            await complete_tool_approval_results(state, cast(list[ToolMessage], result["messages"]))
        return result


def tool_approval_decision_notice(
    state: Mapping[str, object], messages: Sequence[BaseMessage],
) -> tuple[str, PreparedInternalMessage] | None:
    notice = cast(ToolApprovalNotice | None, state.get("tool_approval_notice"))
    if notice is None or (admission := current_execution_admission()) is None or notice["execution_id"] != admission.execution_id:
        return None
    decisions = notice["decisions"]
    assistant = next((message for message in reversed(messages) if isinstance(message, AIMessage)), None)
    model_call_id = LangChainMessageCodec().model_call_id(assistant) if assistant is not None else None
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
