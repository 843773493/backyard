"""受信 Thread 经原 Gateway 连接读取绑定和发送；不维护消息队列或重试。"""
from __future__ import annotations

from typing import TypeVar

from pydantic import BaseModel

from app.core.execution_identity import require_current_gateway_id
from app.schemas.gateway.channels import (
    ChannelBindingTarget,
    ChannelMessageSendRequest,
    ChannelMessageSendResult,
    ChannelThreadContextDTO,
    ChannelThreadContextRequest,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.gateway_client_common import (
    GatewayCall,
    GatewayRequests,
)

T = TypeVar("T", bound=BaseModel)


class ChannelSendRejected(ValueError):
    """原 Gateway 明确拒绝，并附上本次 Thread 的绑定投影。"""

    def __init__(self, context: ChannelThreadContextDTO) -> None:
        super().__init__("当前通道绑定不足以发送")
        self.context = context


class GatewayChannelClient:
    def __init__(self, *, workspace_id: str, requests: GatewayRequests) -> None:
        self.workspace_id = workspace_id
        self._requests = requests

    def send_timeout_ms(self, tool_seconds: float | None) -> int:
        return max(1, int(min(tool_seconds or 30, self._requests.connection.resolve_timeout_seconds()) * 1000))

    def owner(self, session_id: str, thread_id: str) -> ChannelBindingTarget:
        return ChannelBindingTarget(gateway_id=require_current_gateway_id("通道发送"),
            workspace_id=self.workspace_id, session_id=session_id, thread_id=thread_id)

    async def _request(self, call: GatewayCall, path: str, payload: BaseModel, model: type[T]) -> T:
        deadline = None
        if isinstance(payload, ChannelMessageSendRequest) and payload.timeout_ms is not None:
            deadline = self._requests.deadline(seconds=payload.timeout_ms / 1000)
        response, request_id = await self._requests.request(
            call, "/api/gateway/internal/channels/" + path, json_body=payload.model_dump(mode="json", exclude_none=True),
            deadline=deadline,
        )
        if response.status_code == 409 and isinstance(payload, ChannelMessageSendRequest):
            body = response.json()
            detail = body.get("detail") if isinstance(body, dict) else None
            if (isinstance(detail, dict) and "context" in detail and body.get("request_id") == request_id
                    and response.headers.get("X-Request-ID") == request_id):
                context = ChannelThreadContextDTO.model_validate(detail["context"])
                if context.owner != payload.owner:
                    raise ValueError("通道拒绝回执的 owner 不匹配")
                raise ChannelSendRejected(context)
        response.raise_for_status()
        result = APIResponse[model].model_validate_json(response.content)
        if response.headers.get("X-Request-ID") != request_id or result.request_id != request_id or result.data is None:
            raise ValueError("通道回执缺少原 request_id 或数据")
        return result.data

    async def context(self, payload: ChannelThreadContextRequest) -> ChannelThreadContextDTO:
        result = await self._request(GatewayCall.QUERY, "context", payload, ChannelThreadContextDTO)
        if result.owner != payload.owner:
            raise ValueError("通道绑定投影不属于当前 Thread")
        return result

    async def send(self, payload: ChannelMessageSendRequest) -> ChannelMessageSendResult:
        result = await self._request(GatewayCall.WRITE, "send", payload, ChannelMessageSendResult)
        if result.binding.target != payload.owner or result.delivery.operation_id != payload.operation_id:
            raise ValueError("通道发送回执不属于原 Thread 或 operation")
        return result

    async def release_source(self, payload: ChannelThreadContextRequest) -> None:
        await self._request(GatewayCall.WRITE, "release-source", payload, ChannelThreadContextDTO)
