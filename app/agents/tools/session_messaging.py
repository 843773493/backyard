"""send 工具仅收业务参数；受信 invocation 和 source thread 由后端提供。"""

from __future__ import annotations

from typing import Literal

from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import BaseModel, ConfigDict, Field

from app.abstractions.communication import SessionCommunicationProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.agents.tool_invocation_context import ToolInvocationContext
from app.core.execution_admission_context import require_current_execution_admission
from app.schemas.internal_v2.pending_request import QueueDispatchPolicy
from app.services.business.communication.admission import (
    CommunicationPayload,
    DirectedDelivery,
    TeamMessageDelivery,
)
from app.services.business.communication.errors import (
    CommunicationContractError,
    CommunicationRelayRefused,
)


class InspectThreadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_session_id: str | None = Field(default=None, description="目标会话 ID 或规范 Session URI，读取其主 Thread")
    target_workspace_id: str | None = None
    team_id: str | None = Field(default=None, description="团队 ID；查询团队成员时提供，省略则按 target_thread_id 解析所属团队")
    target_thread_id: str | None = Field(default=None, description="团队成员 thread_id；与 target_session_id=当前会话 等价，可省略 team_id")
    task_id: str | None = None
    communication_id: str | None = Field(default=None, description="仅查询当前 Thread 发出的原通信回执")
    withdrawal_id: str | None = None
    before_sequence: int | None = None


def create_inspect_thread_tool(
    *, session_id: str | None, communication_service: SessionCommunicationProtocol,
    invocation_context: ToolInvocationContext, include_team_tools: bool,
) -> BaseTool:
    @tool("inspect_thread_activity", args_schema=InspectThreadInput)
    async def inspect_thread_activity(
        target_session_id: str | None = None, target_workspace_id: str | None = None, communication_id: str | None = None,
        team_id: str | None = None, target_thread_id: str | None = None, task_id: str | None = None,
        withdrawal_id: str | None = None, before_sequence: int | None = None,
    ) -> dict[str, object]:
        """冷读目标 Thread 的执行、待处理队列、Goal 与持久任务；不唤醒目标。"""
        source = invocation_context.thread_binding
        if source is None or source.session_id != session_id:
            raise RuntimeError("活动查询缺少精确 source Thread binding")
        if team_id is not None:
            if not include_team_tools:
                raise ToolException("当前 Agent 未启用团队协作")
            if target_session_id is not None or target_workspace_id is not None:
                raise ToolException(
                    "团队查询不接受 target_session_id/target_workspace_id；"
                    "查询团队成员请用 team_id + target_thread_id（可省略 team_id 只给 target_thread_id）"
                )
            return await communication_service.inspect_team(
                session_id=source.session_id, thread_id=source.thread_id, team_id=team_id,
                target_thread_id=target_thread_id, task_id=task_id, communication_id=communication_id,
                withdrawal_id=withdrawal_id, before_sequence=before_sequence,
            )
        if target_thread_id is not None or task_id is not None:
            # 同一 Session 内的成员线程就是团队读取目标；省略 team_id 由 owner 解析唯一团队。
            if not include_team_tools:
                raise ToolException("按团队成员线程查询需要当前 Agent 启用团队协作")
            if target_workspace_id is not None:
                raise ToolException("团队查询不接受 target_workspace_id")
            if target_thread_id is None:
                raise ToolException(
                    "按团队任务查询请同时提供 team_id 和 task_id；"
                    "省略 team_id 时只能按 target_thread_id 解析所属团队"
                )
            if target_session_id is not None and target_session_id != source.session_id:
                raise ToolException(
                    "精确线程冷读只支持当前 Session 内的成员线程；"
                    "读取其它会话请只提供 target_session_id（该会话主 Thread）"
                )
            return await communication_service.inspect_team(
                session_id=source.session_id, thread_id=source.thread_id, team_id=None,
                target_thread_id=target_thread_id, task_id=task_id, communication_id=communication_id,
                withdrawal_id=withdrawal_id, before_sequence=before_sequence,
            )
        if not target_session_id:
            raise ToolException(
                "活动查询缺少目标：读取其它会话请提供 target_session_id；"
                "读取团队成员请提供 team_id+target_thread_id，或直接提供 target_thread_id"
            )
        return await communication_service.inspect_thread(
            session_id=source.session_id, thread_id=source.thread_id,
            target_session_id=target_session_id, target_workspace_id=target_workspace_id,
            communication_id=communication_id, withdrawal_id=withdrawal_id, before_sequence=before_sequence,
        )
    return inspect_thread_activity


class WithdrawCommunicationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_session_id: str | None = None
    target_workspace_id: str | None = None
    communication_id: str | None = Field(default=None, pattern=r"^comm_[0-9a-f]{32}$")
    team_id: str | None = None
    target_thread_id: str | None = None
    mode: Literal["one", "latest_pending", "all_pending"] = "one"
    operation_id: str | None = Field(default=None, description="按目标撤回未完成时，用原操作 ID 继续，不重新选择范围")


def create_withdraw_communication_tool(
    *, session_id: str | None, communication_service: SessionCommunicationProtocol,
    invocation_context: ToolInvocationContext, include_team_tools: bool,
) -> BaseTool:
    @tool("withdraw_thread_message", args_schema=WithdrawCommunicationInput)
    async def withdraw_thread_message(
        target_session_id: str | None = None, communication_id: str | None = None,
        target_workspace_id: str | None = None, team_id: str | None = None, target_thread_id: str | None = None,
        mode: Literal["one", "latest_pending", "all_pending"] = "one", operation_id: str | None = None,
    ) -> dict[str, object]:
        """撤回当前 Thread 发出的未领取通信或未封存 Steer；不会停止已开始的执行。

        all_pending 每次结算有界的一批。completed=false 时，用返回的 operation_id
        和原目标继续，直到 completed=true；不要另开操作扩大原撤回范围。
        """
        source = invocation_context.thread_binding
        if source is None or source.session_id != session_id:
            raise RuntimeError("撤回缺少精确 source Thread binding")
        if team_id is not None:
            if not include_team_tools:
                raise ToolException("当前 Agent 未启用团队协作")
            if target_session_id is not None or target_workspace_id is not None or target_thread_id is None:
                raise ToolException("团队撤回只能选择同 Session 内的团队成员：需要 team_id + target_thread_id")
            target_session_id = source.session_id
        elif target_session_id is None or target_thread_id is not None:
            raise ToolException("会话撤回必须提供 target_session_id；撤回团队成员请提供 team_id + target_thread_id")
        if mode != "one" and operation_id is None:
            operation_id = invocation_context.require_operation_id("withdraw")
        try:
            return await communication_service.withdraw(
                session_id=source.session_id, thread_id=source.thread_id, communication_id=communication_id,
                target_session_id=target_session_id, target_workspace_id=target_workspace_id,
                mode=mode, operation_id=operation_id, team_id=team_id, target_thread_id=target_thread_id,
            )
        except ClientStateConflictError as error:
            raise ToolException(str(error)) from error
    return withdraw_thread_message


class SendTeamMessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    team_id: str
    target_thread_id: str = Field(description="收件团队成员的 Thread ID")
    content: str
    delivery: TeamMessageDelivery = Field(
        default="queue",
        description="queue 普通排队，暂停时也可发送；steer 在当前 Turn 立即插话；interrupt_then_send 结束当前执行后作为新输入。后两项仅协调者可用。",
    )


def create_send_team_message_tool(
    *, session_id: str | None, communication_service: SessionCommunicationProtocol,
    invocation_context: ToolInvocationContext,
) -> BaseTool:
    @tool("send_message_to_team", args_schema=SendTeamMessageInput)
    async def send_message_to_team(team_id: str, target_thread_id: str, content: str,
                                   delivery: TeamMessageDelivery = "queue") -> dict[str, object]:
        """给团队成员 Thread 发消息。默认普通发送；需立即调整对方当前工作时显式选择 steer。"""
        source = invocation_context.thread_binding
        if source is None or source.session_id != session_id:
            raise RuntimeError("团队发送缺少精确 source Thread binding")
        try:
            receipt = await communication_service.send_team_member(
                session_id=source.session_id, thread_id=source.thread_id, team_id=team_id,
                target_thread_id=target_thread_id, operation_id=invocation_context.require_operation_id("team-send"),
                mode=delivery, source_execution_id=(None if delivery == "queue" else require_current_execution_admission().execution_id),
                payload=CommunicationPayload(content),
            )
        except (ClientStateConflictError, CommunicationContractError, PermissionError, ValueError) as error:
            raise ToolException(str(error)) from error
        return receipt.model_dump(mode="json", exclude_none=True)
    return send_message_to_team


class SendMessageInput(BaseModel):
    """通信只携带正文与投递语义，不接收团队、任务或 Goal 状态。"""

    model_config = ConfigDict(extra="forbid")

    target_session_id: str = Field(description="目标 Session ID 或规范 Session URI；目标固定为权威 main thread")
    content: str = Field(description="要发送的消息正文")
    target_workspace_id: str | None = None
    kind: Literal["question", "reply", "progress", "result"] = "result"
    reply_to_communication_id: str | None = None
    queue_dispatch_policy: QueueDispatchPolicy | None = None
    delivery: Literal["queue", "steer", "interrupt_then_send"] = "queue"
    execution_id: str | None = Field(default=None, description="Steer 必须提供观察到的精确 execution_id")


def create_send_message_to_session_tool(
    sender_session_id: str | None, *, communication_service: SessionCommunicationProtocol,
    invocation_context: ToolInvocationContext,
) -> BaseTool:
    @tool("send_message_to_session", args_schema=SendMessageInput)
    async def send_message_to_session(
        target_session_id: str,
        content: str,
        target_workspace_id: str | None = None,
        kind: Literal["question", "reply", "progress", "result"] = "result",
        reply_to_communication_id: str | None = None,
        queue_dispatch_policy: QueueDispatchPolicy | None = None,
        delivery: Literal["queue", "steer", "interrupt_then_send"] = "queue",
        execution_id: str | None = None,
    ) -> dict[str, object]:
        """向目标 main thread 发送通信；成功表示目标已持久接收，execution 由唯一 worker 准入。

        返回 communication_id 可用于 reply 与 wait；每次新的工具 invocation 是新的逻辑发送。
        """
        binding = invocation_context.thread_binding
        if binding is None or binding.session_id != sender_session_id:
            raise RuntimeError("send 缺少精确 source thread binding")
        if delivery == "queue":
            if execution_id is not None:
                raise ToolException("普通排队（delivery=queue）不接受 execution_id")
            directed = None
        else:
            if not execution_id or queue_dispatch_policy is not None:
                raise ToolException("定向投递必须提供 execution_id，且不能指定 queue_dispatch_policy")
            directed = DirectedDelivery(delivery, execution_id, require_current_execution_admission().execution_id)
        queue_dispatch_policy = queue_dispatch_policy or "after_execution"
        payload = CommunicationPayload(content, kind, reply_to_communication_id, queue_dispatch_policy)
        try:
            receipt = await communication_service.send(
                session_id=binding.session_id, thread_id=binding.thread_id,
                send_operation_id=invocation_context.require_operation_id("send"),
                target_session_id=target_session_id, target_workspace_id=target_workspace_id, payload=payload,
                **({"directed": directed} if directed is not None else {}),
            )
        except (CommunicationRelayRefused, ClientStateConflictError) as error:
            raise ToolException(str(error)) from error
        return {**receipt.model_dump(mode="json"), "kind": kind, "reply_required": kind == "question", "reply_to_communication_id": reply_to_communication_id, "queue_dispatch_policy": queue_dispatch_policy}
    return send_message_to_session
