"""经当前 Gateway 与原有联邦 channel 传输通信，不直连远端后端。"""

from __future__ import annotations

import asyncio
import logging
import time
from copy import copy
from dataclasses import asdict

import httpx
from backyard_plugin_sdk.request_context import require_current_request_id

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.abstractions.state_conflict import (
    ARCHIVE_ADMISSION_CODES,
    SessionArchiveConflictError,
)
from app.core.gateway_credentials import get_gateway_local_token
from app.core.resource_uri import parse_resource_uri
from app.domain.communication_observation import (
    RemoteObservationError,
    observation_error_code,
)
from app.protocol.federation import (
    FEDERATION_AUTHORIZATION_REVOKED,
    FEDERATION_CAPABILITY_DENIED,
    FEDERATION_ERROR_CODES,
    FEDERATION_HARDENING_ACTIVE,
    FEDERATION_TARGET_OWNER_REJECTED,
    WAIT_RELAY_DEADLINE_HEADER,
    WAIT_RELAY_MARGIN_SECONDS,
)
from app.services.business.communication.addresses import (
    GlobalThreadAddress,
    ResolvedMainTargetBinding,
)
from app.services.business.communication.errors import (
    DIRECTED_TARGET_INELIGIBLE,
    CommunicationContractError,
    CommunicationRelayRefused,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection

logger = logging.getLogger(__name__)


class GatewayCommunicationClient:
    def __init__(self, *, gateway_url: str | None = None, timeout_seconds: float | None = None, config_service: ConfigService | None = None) -> None:
        self._connection = GatewayTransportConnection(gateway_url=gateway_url, timeout_seconds=timeout_seconds, config_service=config_service)

    async def wait_ready(self, *, gateway_id: str, workspace_id: str) -> None:
        """startup 恢复等待原 Gateway 与源 backend 可达；不阻塞 lifespan。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._connection.resolve_timeout_seconds()
        request_id = require_current_request_id("通信 startup Gateway ready")
        headers = {"X-Local-Token": get_gateway_local_token(), "X-Request-ID": request_id}
        workspace_health = f"/api/v1/workspaces/{workspace_id}/health"
        async with httpx.AsyncClient(base_url=self._connection.resolve_gateway_url(), trust_env=False, headers=headers) as client:
            for path in ("/api/gateway/health", workspace_health):
                workspace_probe = path == workspace_health
                target_headers = {"X-Backyard-Target-Gateway-Id": gateway_id} if workspace_probe else None
                context = f"gateway_id={gateway_id}, workspace_id={workspace_id}, path={path}, request_id={request_id}"
                last_detail = "stage=startup_readiness, status=not_received"
                last_failure: httpx.RequestError | None = None
                last_response: httpx.Response | None = None
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        detail = f"通信 startup 恢复等待超时: {context}, {last_detail}"
                        logger.error("%s；原始响应=%s", detail, last_response.text[:2000] if last_response is not None else None, exc_info=last_failure)
                        raise RuntimeError(detail) from last_failure
                    try:
                        response = await client.get(path, headers=target_headers, timeout=remaining)
                    except httpx.RequestError as error:
                        last_detail = f"stage=connection, error_type={type(error).__name__}"
                        if not isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
                            detail = f"通信 startup 请求失败: {context}, {last_detail}"
                            logger.error("%s；完整诊断见异常链", detail, exc_info=error)
                            projected = copy(error)
                            projected.args = (detail,)
                            raise projected from error
                        last_failure, last_response = error, None
                        await asyncio.sleep(min(0.1, max(deadline - loop.time(), 0)))
                        continue
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as error:
                        if (workspace_probe and response.status_code in {502, 503}
                                and response.headers.get("X-Request-ID") == request_id):
                            # 原代理可能尚未公布源路由，或后端还没监听；不读取全局诊断来推断。
                            last_detail = f"stage=backend_readiness, status={response.status_code}"
                            last_failure, last_response = error, response
                            await asyncio.sleep(min(0.1, max(deadline - loop.time(), 0)))
                            continue
                        detail = f"通信 startup HTTP 失败: {context}, stage=http_response, status={response.status_code}"
                        logger.error("%s；原始响应=%s", detail, response.text[:2000], exc_info=error)
                        raise httpx.HTTPStatusError(detail, request=error.request, response=response) from error
                    value = response.json()
                    if not isinstance(value, dict) or response.headers.get("X-Request-ID") != request_id:
                        raise RuntimeError("通信 startup 恢复响应的 request_id/正文漂移")
                    if not workspace_probe:
                        data = value.get("data")
                        if value.get("request_id") != request_id or not isinstance(data, dict):
                            raise RuntimeError("通信 startup Gateway 响应的 request_id/data 漂移")
                        if data.get("gateway_id") != gateway_id:
                            raise RuntimeError("通信 startup 恢复连接的 Gateway 身份漂移")
                    elif value.get("workspace_id") != workspace_id:
                        raise RuntimeError("通信 startup 恢复的源 Workspace 身份漂移")
                    elif (status := value.get("status")) != "ok":
                        detail = f"通信 startup 恢复的源 backend 状态非法: {context}, stage=backend_status_validation, status_type={type(status).__name__}"
                        logger.error("%s；原始响应=%s", detail, response.text[:2000])
                        raise RuntimeError(detail)
                    break

    async def _request(
        self, path: str, body: dict[str, object], *, wait_budget_seconds: float | None = None,
    ) -> dict[str, object]:
        request_id = require_current_request_id("GatewayCommunicationClient")
        headers = {"X-Local-Token": get_gateway_local_token(), "X-Request-ID": request_id}
        timeout = self._connection.resolve_timeout_seconds()
        if wait_budget_seconds is not None:
            relay_seconds = wait_budget_seconds + WAIT_RELAY_MARGIN_SECONDS
            headers[WAIT_RELAY_DEADLINE_HEADER] = str(time.time() + relay_seconds)
            # 来源 HTTP 还需等待入口 Gateway 交付已经结清的联邦回执。
            timeout = relay_seconds + 5
        async with httpx.AsyncClient(
            base_url=self._connection.resolve_gateway_url(), trust_env=False,
            timeout=timeout, headers=headers,
        ) as client:
            try:
                response = await client.post(path, json=body)
            except httpx.RequestError as error:
                detail = (
                    f"Gateway 通信请求失败: path={path}, request_id={request_id}, "
                    f"stage=connection, error_type={type(error).__name__}"
                )
                logger.error("%s；完整诊断见异常链", detail, exc_info=error)
                projected = copy(error)
                projected.args = (detail,)
                raise projected from error
        if not response.is_success:
            message = f"Gateway 通信失败: path={path}, request_id={request_id}, stage=http_response, status={response.status_code}"
            observation_code = None
            if response.headers.get("content-type", "").startswith("application/json"):
                try:
                    payload = response.json()
                except ValueError:
                    # 错误正文损坏仍按原 HTTP 拒绝处理，不改变重试分类。
                    payload = None
                if isinstance(payload, dict) and payload.get("request_id") == request_id and response.headers.get("X-Request-ID") == request_id:
                    observation_code = observation_error_code(payload)
                    detail = payload.get("detail")
                    code = detail.get("code") if isinstance(detail, dict) else None
                    if isinstance(code, str) and code in FEDERATION_ERROR_CODES:
                        message += f", code={code}"
                    proof = detail.get("detail") if isinstance(detail, dict) else None
                    unconfirmed = isinstance(proof, dict) and proof.get("delivery") == "unconfirmed"
                    if path.endswith("/relay") and isinstance(code, str) and (
                        unconfirmed or code in {FEDERATION_AUTHORIZATION_REVOKED, FEDERATION_CAPABILITY_DENIED, FEDERATION_HARDENING_ACTIVE}
                    ):
                        raise CommunicationRelayRefused(
                            code, message, unconfirmed=unconfirmed,
                        )
                    if (response.status_code == 409 and code == FEDERATION_TARGET_OWNER_REJECTED
                            and body.get("operation") in ("send", "reply", "thread_steer", "thread_interrupt_then_send")):
                        refusal = detail.get("detail")
                        target = body["target"]
                        if isinstance(refusal, dict) and isinstance(target, dict):
                            business_code, reason = refusal.get("code"), refusal.get("reason")
                            if isinstance(business_code, str) and business_code in ARCHIVE_ADMISSION_CODES and isinstance(reason, str):
                                raise SessionArchiveConflictError(business_code, target["session_id"], target["thread_id"], reason)
                            if business_code == DIRECTED_TARGET_INELIGIBLE and isinstance(reason, str):
                                raise CommunicationRelayRefused(business_code, reason, unconfirmed=False)
            logger.error("%s；原始响应=%s", message, response.text[:2000])
            if observation_code is not None:
                raise RemoteObservationError(observation_code)
            raise WorkspaceSessionContextAccessError(message)
        data = response.json()
        if not isinstance(data, dict) or data.get("request_id") != request_id or not isinstance(data.get("data"), dict):
            raise RuntimeError("Gateway 通信响应缺少匹配的 request_id/data")
        if response.headers.get("X-Request-ID") != request_id:
            raise RuntimeError("Gateway 通信响应头 request_id 漂移")
        return data["data"]

    async def resolve_main(
        self, *, source: GlobalThreadAddress, session_id: str,
        workspace_id: str | None = None,
    ) -> ResolvedMainTargetBinding:
        gateway_id = None
        if session_id.startswith("backyard://"):
            parsed = parse_resource_uri(session_id, local_gateway_id=source.gateway_id)
            if parsed.scope != "workspace" or parsed.kind != "session" or len(parsed.tail_segments) != 1 or parsed.tail_segments == ("inventory",):
                raise ValueError("通信 target URI 必须指向单个 workspace Session")
            if workspace_id is not None and workspace_id != parsed.scope_id:
                raise ValueError("通信 target URI 与 workspace_id 冲突")
            gateway_id = parsed.gateway_authority or source.gateway_id
            session_id, workspace_id = parsed.tail_segments[0], parsed.scope_id
        data = await self._request("/api/gateway/federation/discovery", {
            "source": asdict(source), "session_id": session_id, "workspace_id": workspace_id,
            "gateway_id": gateway_id,
        })
        try:
            target = GlobalThreadAddress(**data["target"])
            return ResolvedMainTargetBinding(target.session_id, data["main_thread_id"], target)
        except (KeyError, TypeError, ValueError, CommunicationContractError) as error:
            detail = (
                "Gateway 通信发现回执无效: path=/api/gateway/federation/discovery, "
                f"request_id={require_current_request_id('通信 discovery 回执')}, "
                f"stage=discovery_response_validation, error_type={type(error).__name__}"
            )
            logger.error("%s；完整诊断见异常链", detail, exc_info=error)
            if isinstance(error, CommunicationContractError):
                raise CommunicationContractError(error.code, detail) from error
            raise type(error)(detail) from error

    async def operation(
        self, *, operation: str, target: GlobalThreadAddress,
        body: dict[str, object], wait_budget_seconds: float | None = None,
    ) -> dict[str, object]:
        try:
            return await self._request("/api/gateway/federation/relay", {
                "operation": operation, "target": asdict(target), "body": body,
            }, wait_budget_seconds=wait_budget_seconds)
        except httpx.RequestError as error:
            if operation not in {"send", "reply", "thread_steer", "thread_interrupt_then_send", "thread_withdraw"}:
                raise
            raise CommunicationRelayRefused("gateway_transport_failure", str(error), unconfirmed=True) from error
