from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from app.abstractions.internal_message import (
    PreparedInternalMessage,
    RuntimeContextMode,
    RuntimeContextReceipt,
)
from app.domain.itemized.execution_admission import TaskTrigger, TurnExecutionIdentity
from app.schemas.internal_v2.message import MessageDTO, MessageRunAccepted
from app.schemas.internal_v2.pending_request import QueueDispatchPolicy

if TYPE_CHECKING:
    from app.core.session_control_store.contracts import ThreadSelection


@runtime_checkable
class SessionMessageOrchestratorProtocol(Protocol):
    """工具和自动化所需的消息准备、派发与内部 runtime source 投递端口。"""

    async def resolve_main_thread(self, session_id: str) -> str: ...

    async def publish_runtime_context(
        self, session_id: str, message: PreparedInternalMessage, *,
        thread_id: str, source_id: str, idempotency_key: str,
        context_mode: RuntimeContextMode = "event",
    ) -> RuntimeContextReceipt: ...

    async def submit_runtime_event(
        self, session_id: str, message: PreparedInternalMessage, *,
        thread_id: str, source_id: str, idempotency_key: str,
        queue_dispatch_policy: QueueDispatchPolicy = "after_execution",
        context_mode: RuntimeContextMode = "event",
        background: bool = False,
        task_trigger: TaskTrigger,
        state_dispatch_metadata: Mapping[str, object] | None = None,
    ) -> MessageRunAccepted: ...

    def reserve_user_execution_identity(self) -> TurnExecutionIdentity: ...

    async def prepare_user_message(
        self, session_id: str, content: str, *, thread_id: str,
        metadata: dict[str, object] | None = None,
    ) -> MessageDTO: ...

    async def dispatch_existing_message(
        self,
        session_id: str,
        message: MessageDTO,
        *,
        execution_binding: TurnExecutionIdentity,
        selection: ThreadSelection | None = None,
        background: bool = False,
        persistent_task_source_id: str | None = None,
    ) -> MessageRunAccepted: ...
