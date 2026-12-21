"""受信 Thread 经原 Gateway 连接读取绑定和发送；不维护消息队列或重试。"""
from __future__ import annotations

from typing import TypeVar

import httpx
from backyard_plugin_sdk.request_context import require_current_request_id
from pydantic import BaseModel

from app.core.execution_identity import require_current_gateway_id
from app.core.gateway_credentials import get_gateway_local_token
from app.schemas.gateway.channels import (
    ChannelBindingTarget,
    ChannelMessageSendRequest,
    ChannelMessageSendResult,
    ChannelThreadContextDTO,
    ChannelThreadContextRequest,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection

T = TypeVar("T", bound=BaseModel)


class GatewayChannelClient:
    def __init__(self, *, workspace_id: str, connection: GatewayTransportConnection) -> None:
        self.workspace_id = workspace_id
        self.connection = connection

    def owner(self, session_id: str, thread_id: str) -> ChannelBindingTarget:
        return ChannelBindingTarget(gateway_id=require_current_gateway_id("通道发送"),
            workspace_id=self.workspace_id, session_id=session_id, thread_id=thread_id)

    async def _request(self, path: str, payload: BaseModel, model: type[T]) -> T:
        request_id = require_current_request_id("通道工具")
        async with httpx.AsyncClient(trust_env=False, timeout=self.connection.resolve_timeout_seconds()) as client:
            response = await client.post(self.connection.resolve_gateway_url() + "/api/gateway/internal/channels/" + path,
                json=payload.model_dump(mode="json", exclude_none=True),
                headers={"X-Local-Token": get_gateway_local_token(), "X-Request-ID": request_id})
        response.raise_for_status()
        result = APIResponse[model].model_validate_json(response.content)
        if response.headers.get("X-Request-ID") != request_id or result.request_id != request_id or result.data is None:
            raise ValueError("通道回执缺少原 request_id 或数据")
        return result.data

    async def context(self, payload: ChannelThreadContextRequest) -> ChannelThreadContextDTO:
        result = await self._request("context", payload, ChannelThreadContextDTO)
        if result.owner != payload.owner:
            raise ValueError("通道绑定投影不属于当前 Thread")
        return result

    async def send(self, payload: ChannelMessageSendRequest) -> ChannelMessageSendResult:
        result = await self._request("send", payload, ChannelMessageSendResult)
        if result.binding.target != payload.owner or result.delivery.operation_id != payload.operation_id:
            raise ValueError("通道发送回执不属于原 Thread 或 operation")
        return result

    async def release_source(self, payload: ChannelThreadContextRequest) -> None:
        await self._request("release-source", payload, ChannelThreadContextDTO)
