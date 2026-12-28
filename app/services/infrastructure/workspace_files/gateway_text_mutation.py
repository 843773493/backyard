"""通过既有联邦 relay 传输文本修改请求；不选路重试、不代执行文件。"""
from __future__ import annotations

import asyncio
import time

from app.core.execution_identity import require_current_gateway_id
from app.core.resource_uri import parse_resource_uri
from app.protocol.federation import (
    FEDERATION_ERROR_CODES,
    FEDERATION_MALFORMED_FRAME,
    FederationError,
)
from app.schemas.gateway.federation_targets import TextMutationGrantTarget
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.communication import (
    CommunicationGatewayRequest,
    TextMutationRelayRequest,
)
from app.schemas.internal_v2.text_mutation import (
    MAX_MUTATION_REQUEST_BYTES,
    TextMutationRequest,
    TextMutationTransferDTO,
)
from app.services.infrastructure.gateway_client_common import (
    GatewayCall,
    GatewayRequests,
)
from app.services.infrastructure.workspace_files.text_transfer import (
    qualify_text_transfer,
)


class GatewayTextMutation:
    def __init__(self, *, workspace_id: str, requests: GatewayRequests) -> None:
        self._workspace_id, self._requests = workspace_id, requests

    def execute(self, request: TextMutationRequest) -> TextMutationTransferDTO:
        deadline = time.monotonic() + request.timeout_ms / 1000
        return self._requests.from_worker(lambda: self._send(request, deadline), deadline=deadline)

    async def _send(self, request: TextMutationRequest, deadline: float) -> TextMutationTransferDTO:
        command = request.command
        resource = parse_resource_uri(command.target)
        if resource.gateway_authority is None:
            raise ValueError("文本传输必须固定目标 Gateway authority")
        target = TextMutationGrantTarget(gateway_id=resource.gateway_authority, uri=command.target)
        relay = TextMutationRelayRequest(source_gateway_id=require_current_gateway_id("文本修改来源"),
            source_workspace_id=self._workspace_id, mutation_target=target, mutation=request)
        payload = CommunicationGatewayRequest(operation="file_write", mutation_target=target, body=relay.model_dump(mode="json", exclude_none=True))
        loop = asyncio.get_running_loop()
        end = loop.time() + (deadline - time.monotonic())
        response, request_id = await self._requests.request(
            GatewayCall.WRITE, "/api/gateway/federation/relay",
            json_body=payload.model_dump(mode="json", exclude_none=True), deadline=end,
            max_request_bytes=MAX_MUTATION_REQUEST_BYTES, max_response_bytes=request.max_response_bytes,
        )
        data = response.json()
        if not isinstance(data, dict):
            raise FederationError(FEDERATION_MALFORMED_FRAME, "文本修改回执不是对象")
        if response.headers.get("X-Request-ID") != request_id or data.get("request_id") != request_id:
            raise FederationError(FEDERATION_MALFORMED_FRAME, "文本修改回执 request_id 漂移")
        if response.is_error:
            detail = data.get("detail")
            if isinstance(detail, dict) and detail.get("code") in FEDERATION_ERROR_CODES:
                raise FederationError(detail["code"], "目标文件调用失败，效果须在原目标核实")
        response.raise_for_status()
        envelope = APIResponse[TextMutationTransferDTO].model_validate(data)
        if envelope.code != 0 or envelope.data is None:
            raise FederationError(FEDERATION_MALFORMED_FRAME, "文本修改响应缺少目标回执")
        result = qualify_text_transfer(envelope.data, command, target.gateway_id)
        if loop.time() >= end:
            raise TimeoutError("文本修改回执超过总期限，需在原目标核实")
        return result
