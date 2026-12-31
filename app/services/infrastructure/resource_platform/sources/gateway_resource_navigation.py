"""文件工具经已配置 Gateway 导航；联邦选路及执行仍归原 owner。"""

from __future__ import annotations

import asyncio
import time

import httpx
from pydantic import ValidationError

from app.core.failures import (
    failure_detail,
    mark_public_failure,
    public_failure_message,
)
from app.core.resource_uri import parse_resource_uri
from app.protocol.federation import (
    FEDERATION_ERROR_CODES,
    FEDERATION_MALFORMED_FRAME,
    FederationError,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationRequest,
    ResourceNavigationResultDTO,
)
from app.services.infrastructure.gateway_client_common import (
    GatewayCall,
    GatewayRequests,
    GatewayResponseTooLarge,
)
from app.services.infrastructure.resource_platform.navigation_contract import (
    NAVIGATION_DEADLINE_HEADER,
    ResourceFileOperationError,
    check_navigation_deadline,
    navigation_deadline,
    navigation_deadline_at,
    qualify_navigation_result,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)


def navigation_http_error(error: httpx.HTTPStatusError, *, uri: str, request_id: str) -> httpx.HTTPStatusError:
    """工具与 HTTP 入口共用同一次失败投影，原响应及完整诊断只留原因链。"""
    if public_failure_message(error) is not None:
        return error
    error.add_note(f"Gateway 文件导航原始响应: {error.response.text}")
    detail = failure_detail(error, stage="gateway_navigation_http", label=(
        f"Gateway 文件导航失败: uri={uri}, request_id={request_id}, status={error.response.status_code}"
    ))
    failure = httpx.HTTPStatusError(detail, request=error.request, response=error.response)
    failure.__cause__ = error
    return mark_public_failure(failure, detail)


async def send_navigation_request(
    requests: GatewayRequests, path: str, request: ResourceNavigationRequest, *, deadline: float,
) -> tuple[httpx.Response, str]:
    """文件和 Skill 导航共用原期限及响应上限，错误仍归导航合同。"""
    check_navigation_deadline(deadline)
    try:
        return await requests.request(
            GatewayCall.POST, path, json_body=request.model_dump(),
            target_headers={NAVIGATION_DEADLINE_HEADER: str(navigation_deadline_at(deadline))},
            deadline=asyncio.get_running_loop().time() + (deadline - time.monotonic()),
            max_response_bytes=request.max_response_bytes,
        )
    except (TimeoutError, httpx.TimeoutException) as error:
        raise ResourceFileOperationError("output_limit_exceeded", "文件导航超过本次总期限", reason="deadline") from error
    except GatewayResponseTooLarge as error:
        raise ResourceFileOperationError("output_limit_exceeded", "Gateway 文件导航回执超过响应预算", reason="response_byte_limit") from error


class GatewayResourceNavigation:
    """只传输固定 URI，不接受宿主路径、endpoint 或激活工作区。"""

    def __init__(self, *, workspace_id: str, requests: GatewayRequests) -> None:
        self._workspace_id = workspace_id
        self._requests = requests
        self.from_worker = requests.from_worker

    def navigate_sync(self, request: ResourceNavigationRequest, *, deadline: float | None = None) -> ResourceNavigationResultDTO:
        deadline = navigation_deadline(request, deadline=deadline)
        try:
            return self.from_worker(lambda: self.navigate(request, deadline=deadline), deadline=deadline)
        except TimeoutError as error:
            raise ResourceFileOperationError("output_limit_exceeded", "文件导航超过本次总期限", reason="deadline") from error

    async def navigate(self, request: ResourceNavigationRequest, *, deadline: float | None = None) -> ResourceNavigationResultDTO:
        deadline = navigation_deadline(request, deadline=deadline)
        parsed = parse_resource_uri(request.uri)
        if parsed.gateway_authority is None or parsed.scope not in {"workspace", "gateway"}:
            raise ResourceUriResolveError("scope_mismatch", "Gateway 文件传输必须固定目标 authority 和资源根")
        response, request_id = await send_navigation_request(
            self._requests, f"/api/gateway/resource-navigation/workspaces/{self._workspace_id}", request, deadline=deadline,
        )
        result = self._response(response, request, request_id, parsed.gateway_authority)
        check_navigation_deadline(deadline)
        return result

    @staticmethod
    def _response(response: httpx.Response, request: ResourceNavigationRequest,
                  request_id: str, gateway_id: str) -> ResourceNavigationResultDTO:
        payload = response.json()
        if response.headers.get("X-Request-ID") != request_id or payload.get("request_id") != request_id:
            raise FederationError(FEDERATION_MALFORMED_FRAME, "Gateway 文件导航响应 request_id 漂移")
        if response.is_error:
            detail = payload.get("detail")
            if isinstance(detail, dict):
                owner_detail = detail.get("detail", detail)
                if isinstance(owner_detail, dict) and owner_detail.get("owner") == "resource_file_operations":
                    raise ResourceFileOperationError(owner_detail["code"], owner_detail["message"], reason=owner_detail["reason"])
                if detail.get("owner") == "resource_uri_resolver":
                    raise ResourceUriResolveError(detail["code"], detail["message"])
                if detail.get("code") in FEDERATION_ERROR_CODES:
                    raise FederationError(detail["code"], detail["message"], detail=detail.get("detail"))
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise navigation_http_error(error, uri=request.uri, request_id=request_id) from error
        try:
            envelope = APIResponse[ResourceNavigationResultDTO].model_validate(payload)
        except ValidationError as error:
            raise FederationError(FEDERATION_MALFORMED_FRAME, "Gateway 文件导航响应不符合目标 owner 合同") from error
        if envelope.code != 0 or envelope.data is None:
            raise FederationError(FEDERATION_MALFORMED_FRAME, "Gateway 文件导航响应缺少成功结果")
        return qualify_navigation_result(envelope.data, uri=request.uri, gateway_id=gateway_id)
