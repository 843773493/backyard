"""工具调用方依赖的唯一跨 Session 通信端口。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Protocol

from app.schemas.internal_v2.communication import (
    CommunicationReceipt,
    TeamMessageReceipt,
    WithdrawMode,
)
from app.schemas.internal_v2.session_context import (
    SessionContextReadRequest,
    SessionContextReadResultDTO,
)
from app.services.business.communication.admission import (
    CommunicationPayload,
    DirectedDelivery,
    TeamMessageDelivery,
)
from app.services.business.communication.wait import WaitSelector, WaitUntil


class SessionCommunicationProtocol(Protocol):
    async def inspect_thread(
        self, *, session_id: str, thread_id: str, target_session_id: str,
        target_workspace_id: str | None = None, communication_id: str | None = None,
        withdrawal_id: str | None = None, before_sequence: int | None = None,
    ) -> dict[str, object]: ...

    async def inspect_team(
        self, *, session_id: str, thread_id: str, team_id: str | None, target_thread_id: str | None,
        task_id: str | None, communication_id: str | None,
        withdrawal_id: str | None = None, before_sequence: int | None = None,
    ) -> dict[str, object]: ...

    async def send_team_member(
        self, *, session_id: str, thread_id: str, team_id: str,
        target_thread_id: str, operation_id: str, payload: CommunicationPayload,
        mode: TeamMessageDelivery = "queue", source_execution_id: str | None = None,
        sender: Literal["agent", "user"] = "agent",
    ) -> TeamMessageReceipt: ...

    async def withdraw(
        self, *, session_id: str, thread_id: str, target_session_id: str, target_workspace_id: str | None,
        communication_id: str | None, mode: WithdrawMode = "one", operation_id: str | None = None,
        team_id: str | None = None, target_thread_id: str | None = None,
    ) -> dict[str, object]: ...

    async def send(
        self, *, session_id: str, thread_id: str, send_operation_id: str,
        target_session_id: str, target_workspace_id: str | None,
        payload: CommunicationPayload, directed: DirectedDelivery | None = None,
    ) -> CommunicationReceipt: ...

    async def read(
        self, *, session_id: str, thread_id: str, source_call_id: str, source_call_created_at: datetime,
        request: SessionContextReadRequest,
    ) -> SessionContextReadResultDTO: ...

    async def wait(
        self, *, session_id: str, thread_id: str, source_call_id: str, source_call_created_at: datetime,
        target_session_id: str, selector: WaitSelector | None,
        until: WaitUntil, timeout_seconds: int,
    ) -> dict[str, object]: ...
