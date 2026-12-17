"""send 工具仅收业务参数；受信 invocation 和 source thread 由后端提供。"""

from __future__ import annotations

from typing import Literal

from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import BaseModel, ConfigDict, Field

from app.abstractions.communication import SessionCommunicationProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.agents.tool_invocation_context import ToolInvocationContext
from app.core.execution_admission_context import (
    current_execution_admission,
    require_current_execution_admission,
)
from app.schemas.internal_v2.communication import ThreadMessageToolReceipt
from app.schemas.internal_v2.pending_request import QueueDispatchPolicy
from app.services.business.communication.admission import (
    CommunicationPayload,
    DirectedDelivery,
)
from app.services.business.communication.errors import (
    CommunicationContractError,
    CommunicationRelayRefused,
)


class InspectThreadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_thread_id: str | None = Field(default=None, description="当前 Session 内的精确 Thread ID")
    target_thread_uri: str | None = Field(default=None, description="精确 Thread URI，与 target_thread_id 二选一")
    team_id: str | None = Field(default=None, description="查看正式团队工作项时指定团队 ID")
    task_id: str | None = None
    communication_id: str | None = Field(default=None, description="查询当前 Thread 发出的原通信回执，可省略目标")
    withdrawal_id: str | None = None
    before_sequence: int | None = None


def create_inspect_thread_tool(
    *, session_id: str | None, communication_service: SessionCommunicationProtocol,
    invocation_context: ToolInvocationContext,
) -> BaseTool:
    @tool("inspect_thread_activity", args_schema=InspectThreadInput)
    async def inspect_thread_activity(
        target_thread_uri: str | None = None, communication_id: str | None = None,
        team_id: str | None = None, target_thread_id: str | None = None, task_id: str | None = None,
        withdrawal_id: str | None = None, before_sequence: int | None = None,
    ) -> dict[str, object]:
        """冷读目标 Thread 的执行、待处理队列、Goal 与持久任务；不唤醒目标。"""
        source = invocation_context.thread_binding
        if source is None or source.session_id != session_id:
            raise RuntimeError("活动查询缺少精确 source Thread binding")
        try:
            if team_id is not None:
                return await communication_service.inspect_team(
                    session_id=source.session_id, thread_id=source.thread_id, team_id=team_id,
                    target_thread_id=target_thread_id, task_id=task_id, communication_id=communication_id,
                    target_thread_uri=target_thread_uri, withdrawal_id=withdrawal_id, before_sequence=before_sequence,
                )
            if task_id is not None:
                raise ValueError("按团队任务查询须指定 team_id")
            return await communication_service.inspect_thread(
                session_id=source.session_id, thread_id=source.thread_id,
                target_thread_id=target_thread_id, target_thread_uri=target_thread_uri,
                communication_id=communication_id, withdrawal_id=withdrawal_id, before_sequence=before_sequence,
            )
        except (ValueError, CommunicationContractError, CommunicationRelayRefused) as error:
            raise ToolException(str(error)) from error
    return inspect_thread_activity


class WithdrawCommunicationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    communication_id: str | None = Field(default=None, pattern=r"^comm_[0-9a-f]{32}$")
    team_id: str | None = None
    target_thread_id: str | None = None
    target_thread_uri: str | None = None
    mode: Literal["one", "latest_pending", "all_pending"] = "one"
    operation_id: str | None = Field(default=None, description="按目标撤回未完成时，用原操作 ID 继续，不重新选择范围")


def create_withdraw_communication_tool(
    *, session_id: str | None, communication_service: SessionCommunicationProtocol,
    invocation_context: ToolInvocationContext,
) -> BaseTool:
    @tool("withdraw_thread_message", args_schema=WithdrawCommunicationInput)
    async def withdraw_thread_message(
        communication_id: str | None = None, team_id: str | None = None,
        target_thread_id: str | None = None, target_thread_uri: str | None = None,
        mode: Literal["one", "latest_pending", "all_pending"] = "one", operation_id: str | None = None,
    ) -> dict[str, object]:
        """撤回当前 Thread 发出的未领取通信或未封存 Steer；不会停止已开始的执行。

        按 communication_id 撤回时可省略目标，按原发送记录寻址。
        all_pending 每次结算有界的一批。completed=false 时，用返回的 operation_id
        和原目标继续，直到 completed=true；不要另开操作扩大原撤回范围。
        """
        source = invocation_context.thread_binding
        if source is None or source.session_id != session_id:
            raise RuntimeError("撤回缺少精确 source Thread binding")
        if mode != "one" and operation_id is None:
            operation_id = invocation_context.require_operation_id("withdraw")
        try:
            return await communication_service.withdraw(
                session_id=source.session_id, thread_id=source.thread_id, communication_id=communication_id,
                target_thread_id=target_thread_id, target_thread_uri=target_thread_uri,
                mode=mode, operation_id=operation_id, team_id=team_id,
            )
        except (ClientStateConflictError, ValueError, CommunicationContractError, CommunicationRelayRefused) as error:
            raise ToolException(str(error)) from error
    return withdraw_thread_message


class SendMessageInput(BaseModel):
    """通信只携带正文、投递语义和可选的资格范围。"""

    model_config = ConfigDict(extra="forbid")

    content: str = Field(description="要发送的消息正文")
    target_thread_id: str | None = Field(default=None, description="当前 Session 内的精确 Thread ID")
    target_thread_uri: str | None = Field(default=None, description="精确 Thread URI，与 target_thread_id 二选一")
    team_id: str | None = Field(default=None, description="仅正式团队通信时指定，由工作区核对成员资格")
    kind: Literal["question", "reply", "progress", "result"] = "result"
    reply_to_communication_id: str | None = None
    queue_dispatch_policy: QueueDispatchPolicy | None = None
    delivery: Literal["queue", "steer", "mailbox"] = "steer"
    execution_id: str | None = Field(default=None, min_length=1, description="仅 Steer 可指定，绑定此执行且不改投")


def create_send_message_to_thread_tool(
    sender_session_id: str | None, *, communication_service: SessionCommunicationProtocol,
    invocation_context: ToolInvocationContext,
) -> BaseTool:
    @tool("send_message_to_thread", args_schema=SendMessageInput)
    async def send_message_to_thread(
        content: str,
        target_thread_id: str | None = None,
        target_thread_uri: str | None = None,
        team_id: str | None = None,
        kind: Literal["question", "reply", "progress", "result"] = "result",
        reply_to_communication_id: str | None = None,
        queue_dispatch_policy: QueueDispatchPolicy | None = None,
        delivery: Literal["queue", "steer", "mailbox"] = "steer",
        execution_id: str | None = None,
    ) -> dict[str, object]:
        """向指定的 Thread 发送消息。成功回执表示目标已持久接收。

        默认 Steer：目标在受理时选择当前执行，无可采用的执行时进入普通队列。
        提供 execution_id 则只允许该执行采用。queue 作为独立消息排队，可指定调度策略。
        mailbox 只收件，目标可用 collect_background_messages 读取，不唤醒 Thread。
        正式团队通信指定 team_id；只有协调者可请求团队 Steer，成员可显式排队或只发信箱。
        返回 communication_id 可用于回复与等待。
        """
        binding = invocation_context.thread_binding
        if binding is None or binding.session_id != sender_session_id:
            raise RuntimeError("send 缺少精确 source thread binding")
        if (target_thread_id is None) == (target_thread_uri is None):
            raise ToolException("必须二选一提供 target_thread_id 或 target_thread_uri")
        if delivery != "queue" and queue_dispatch_policy is not None:
            raise ToolException("只有显式 queue 可以指定 queue_dispatch_policy")
        if delivery != "steer" and execution_id is not None:
            raise ToolException("只有 steer 可以指定 execution_id")
        directed = (DirectedDelivery("steer", execution_id, require_current_execution_admission().execution_id)
                    if delivery == "steer" else None)
        queue_dispatch_policy = queue_dispatch_policy or "after_execution"
        try:
            payload = CommunicationPayload(content, kind, reply_to_communication_id, queue_dispatch_policy)
            receipt = await communication_service.send(
                session_id=binding.session_id, thread_id=binding.thread_id,
                send_operation_id=invocation_context.require_operation_id("send"),
                target_thread_id=target_thread_id, target_thread_uri=target_thread_uri, payload=payload,
                source_execution=current_execution_admission(),
                **({"team_id": team_id} if team_id is not None else {}),
                **({"directed": directed} if directed is not None else {}),
                **({"mailbox": True} if delivery == "mailbox" else {}),
            )
        except (ValueError, CommunicationContractError, CommunicationRelayRefused, ClientStateConflictError, PermissionError) as error:
            raise ToolException(str(error)) from error
        result = ThreadMessageToolReceipt(
            **receipt.model_dump(), kind=kind, reply_required=kind == "question",
            reply_to_communication_id=reply_to_communication_id,
            **({"queue_dispatch_policy": queue_dispatch_policy} if receipt.delivery == "queue" else {}),
        )
        return result.model_dump(mode="json", exclude_unset=True)
    return send_message_to_thread
