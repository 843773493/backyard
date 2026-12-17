"""wait 工具把软件调用身份与有界 selector 交给持久观察 owner。"""

from __future__ import annotations

from typing import Annotated

from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import Field

from app.abstractions.communication import SessionCommunicationProtocol
from app.agents.tool_invocation_context import ToolInvocationContext
from app.domain.communication_observation import RemoteObservationError
from app.services.business.communication.errors import CommunicationContractError
from app.services.business.communication.wait import (
    DEFAULT_WAIT_TIMEOUT_SECONDS,
    WaitSelector,
    WaitUntil,
)


def create_wait_for_thread_tool(
    session_id: str | None, *, communication_service: SessionCommunicationProtocol,
    invocation_context: ToolInvocationContext,
) -> BaseTool:
    @tool("wait_for_thread")
    async def wait_for_thread(
        target_thread_id: str | None = None, target_thread_uri: str | None = None,
        communication_id: str | None = None,
        job_id: str | None = None, turn_id: str | None = None,
        until: WaitUntil = "terminal", timeout_seconds: Annotated[int, Field(ge=1, le=300)] = DEFAULT_WAIT_TIMEOUT_SECONDS,
    ) -> dict[str, object]:
        """有界等待精确 Thread；提供当前 Session 的 target_thread_id 或精确 target_thread_uri。

        按 communication_id 等待时可省略目标，沿当前 Thread 的原发送记录定位。
        selector 至多一个，默认60秒，允许1–300秒。无 selector 只观察首次快照的身份；恢复沿用原期限。
        """
        selectors = [WaitSelector(kind, value) for kind, value in (("communication", communication_id), ("job", job_id), ("turn", turn_id)) if value is not None]
        if len(selectors) > 1:
            raise ToolException("wait selector 至多传一个（communication_id|job_id|turn_id）")
        binding = invocation_context.thread_binding
        if binding is None or binding.session_id != session_id:
            raise RuntimeError("wait 缺少精确 source thread binding")
        try:
            return await communication_service.wait(
                session_id=binding.session_id, thread_id=binding.thread_id,
                source_call_id=invocation_context.require_operation_id("wait"),
                source_call_created_at=invocation_context.require_operation_created_at(),
                target_thread_id=target_thread_id, target_thread_uri=target_thread_uri,
                selector=selectors[0] if selectors else None, until=until, timeout_seconds=timeout_seconds,
            )
        except RemoteObservationError:
            raise
        except (ValueError, CommunicationContractError) as error:
            raise ToolException(str(error)) from error
    return wait_for_thread
