"""联邦 workspace HTTP port：复用权威 main endpoint，透明传输 send/read/wait。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from copy import copy
from typing import TYPE_CHECKING

import httpx
from boxteam_plugin_sdk.failures import PUBLIC_ERROR_BYTES, bounded_failure_text
from boxteam_plugin_sdk.request_context import require_current_request_id
from pydantic import ValidationError

from app.abstractions.session_context import SessionContextCursorError
from app.core.execution_identity import require_current_gateway_id
from app.gateway.auth import LOCAL_TOKEN
from app.gateway.federation.rpc import FederationSpoke
from app.gateway.proxy_upstream import load_proxy_gateway_id
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.search.scope import SearchScopeError
from app.gateway.search.service import GatewaySearchService
from app.protocol.federation import (
    FEDERATION_DEADLINE_EXCEEDED,
    FEDERATION_MALFORMED_FRAME,
    FEDERATION_SESSION_MAIN_UNAVAILABLE,
    FEDERATION_TARGET_NOT_RESOLVABLE,
    FEDERATION_TARGET_OWNER_REJECTED,
    WORKSPACE_ERROR_DISCLOSURE_HEADER,
    FederationError,
)
from app.schemas.gateway.workspaces import GatewayWorkspaceListDTO
from app.schemas.internal_v2.session_context import (
    SessionContextReadRequest,
    SessionContextReadResultDTO,
    SessionContextSearchRequest,
    SessionContextSearchResultDTO,
)
from app.schemas.internal_v2.session_navigation.models import SessionCatalogDiscoveryDTO
from app.schemas.search_federation import (
    MAX_SEARCH_OUTPUT_BYTES,
    GatewayContextSearchRequest,
    GatewayContextSearchResultDTO,
)
from app.services.business.session_context_query.gateway import (
    GatewayContextQueryService,
    require_gateway_inventory,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    parse_session_context_ref,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.gateway.registry import GatewayWorkspaceRegistry
    from app.gateway.registry.routes import WorkspaceQueryRoute

#: 复用工作区后端已提供的权威 main pointer 合同路径。
SESSION_MAIN_THREAD_ENDPOINT = "/api/v1/sessions/{session_id}/main-thread"


class FederationSpokeDirectory:
    """由组合根注入的 active spoke 目录；只暴露稳定身份，不泄露 credential。"""

    def __init__(self, *, provider: Callable[[], tuple[FederationSpoke, ...]]) -> None:
        self._provider = provider

    def active_spokes(self) -> tuple[FederationSpoke, ...]:
        return self._provider()


class WorkspaceSessionMainPort:
    """只调用注册工作区的权威 HTTP 端点，不读业务盘或创建 Job。"""

    def __init__(
        self, *, http_client: httpx.AsyncClient, request_timeout: float = 5.0,
        inventory_provider: Callable[[], Awaitable[GatewayWorkspaceListDTO]] | None = None,
        skill_source_owner: GatewaySkillSourceOwner | None = None,
        search_service: GatewaySearchService | None = None,
        registry: GatewayWorkspaceRegistry | None = None,
    ) -> None:
        self._request_timeout = request_timeout
        self._http_client = http_client
        self._inventory_provider = inventory_provider
        self._skill_source_owner = skill_source_owner
        self._search_service = search_service
        self._registry = registry
        self._context_query = GatewayContextQueryService(transport=self)
        self._backend_urls: dict[str, str] = {}

    async def search_gateway_context(self, request: GatewayContextSearchRequest) -> GatewayContextSearchResultDTO:
        from contextlib import aclosing

        target = request.resource_target
        require_gateway_inventory(resource_identity=target.resource_identity, uri=target.uri, scope=target.scope)
        if self._search_service is None:
            raise RuntimeError("当前 Gateway 未装配统一资源搜索服务")
        # JSON relay 与 SSE 只改变输出编码；范围、配额、期限及终态使用同一实现。
        execution = self._search_service.prepare(
            request.resource_search, request_id=require_current_request_id("Gateway 上下文搜索"),
            encode=lambda event: event.model_dump_json().encode() + b",",
            max_bytes=MAX_SEARCH_OUTPUT_BYTES - len(b'{"events":[]}'),
        )
        async with aclosing(execution.events) as events:
            return GatewayContextSearchResultDTO(events=[event async for event in events])

    def project_workspaces(self, workspaces: tuple[tuple[str, str], ...]) -> None:
        self._backend_urls = {workspace_id: url.rstrip("/") for workspace_id, url in workspaces}

    def require_local_source(self, gateway_id: str, source: dict[str, object]) -> None:
        if source.get("gateway_id") != gateway_id or source.get("workspace_id") not in self._backend_urls:
            raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "origin 不属于当前 Gateway 注册的本地 workspace")

    async def _request(self, *, workspace_id: str, method: str, path: str, origin: str, body: dict[str, object] | None = None, timeout: float | None = None,
                       navigation_deadline_at: float | None = None, route: WorkspaceQueryRoute | None = None) -> dict[str, object]:
        request_id = require_current_request_id("联邦 workspace HTTP port")
        url = route.base_url if route is not None else self._backend_urls.get(workspace_id)
        if url is None:
            raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, f"本地 workspace 不可达: {workspace_id}")
        headers = dict(route.headers) if route is not None else {
            "X-Local-Token": LOCAL_TOKEN, "X-BoxTeam-Workspace-Id": workspace_id,
            "X-BoxTeam-Gateway-Id": load_proxy_gateway_id(), "X-Request-ID": request_id,
        }
        headers["X-BoxTeam-Communication-Origin"] = origin
        if navigation_deadline_at is not None:
            from app.services.infrastructure.resource_platform.navigation_contract import (
                NAVIGATION_DEADLINE_HEADER,
            )
            headers[NAVIGATION_DEADLINE_HEADER] = str(navigation_deadline_at)
        try:
            response = await self._http_client.request(method, url + path, json=body, headers=headers,
                timeout=timeout if timeout is not None else self._request_timeout)
        except httpx.RequestError as error:
            detail = f"工作区通信请求失败: workspace_id={workspace_id}, method={method}, path={path}, request_id={request_id}, stage=connection, error_type={type(error).__name__}"
            logger.error("%s；完整诊断见异常链", detail, exc_info=error)
            projected = copy(error)
            projected.args = (detail,)
            raise projected from error
        if response.status_code >= 400:
            status = response.status_code
            diagnostic = (f"工作区 HTTP 拒绝: workspace_id={workspace_id}, method={method}, path={path}, "
                          f"request_id={request_id}, stage=http_response, status={status}")
            logger.error("%s；原始响应=%s", diagnostic,
                         bounded_failure_text(response.text[:2000], secrets=(LOCAL_TOKEN,), max_bytes=2000))
            payload = None
            if (len(response.content) <= PUBLIC_ERROR_BYTES
                    and response.headers.get("content-type", "").startswith("application/json")):
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
            if (response.headers.get("X-Request-ID") != request_id
                    or not isinstance(payload, dict) or payload.get("request_id") != request_id):
                raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, f"{diagnostic}；错误信封或请求身份无效")
            disclosure = response.headers.get(WORKSPACE_ERROR_DISCLOSURE_HEADER)
            if disclosure == "hidden" and status in {403, 404}:
                raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "资源未共享或不存在")
            if disclosure == "public" and status < 500:
                detail = payload.get("detail")
                if isinstance(detail, str):
                    detail = {"message": detail}
                if isinstance(detail, dict):
                    message = detail.get("message") or detail.get("reason")
                    raise FederationError(
                        FEDERATION_TARGET_OWNER_REJECTED,
                        message if isinstance(message, str) and message else "目标工作区拒绝操作",
                        detail={**detail, "workspace_status": status},
                    )
            raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, diagnostic)
        try:
            data = response.json()
        except json.JSONDecodeError as error:
            detail = f"工作区通信响应不是 JSON: workspace_id={workspace_id}, method={method}, path={path}, request_id={request_id}, stage=response_json, error_type={type(error).__name__}"
            logger.error("%s；原始响应=%s", detail, response.text[:2000], exc_info=error)
            raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, detail) from error
        if not isinstance(data, dict) or data.get("request_id") != request_id or response.headers.get("X-Request-ID") != request_id or not isinstance(data.get("data"), dict):
            raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "工作区通信响应身份或 data 非法")
        return data["data"]

    async def list_gateway_workspaces(self) -> GatewayWorkspaceListDTO:
        if self._inventory_provider is None:
            raise RuntimeError("Gateway inventory provider 尚未装配")
        inventory = await self._inventory_provider()
        # 联邦目标只执行自己拥有的资源；不经 registry 的远端投影继续第四跳。
        return inventory.model_copy(update={
            "items": [item for item in inventory.items if item.connection_kind == "local"],
        })

    def _context_workspace_id(
        self, request: SessionContextReadRequest | SessionContextSearchRequest,
    ) -> str:
        resource = parse_session_context_ref(
            resource_identity=request.resource_identity, uri=request.uri, scope=request.scope,
            local_gateway_id=require_current_gateway_id("context target"),
        )
        if resource.gateway_authority is not None or resource.scope != "workspace" or resource.scope_id not in self._backend_urls:
            raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "上下文资源不属于当前 Gateway 的本地 workspace")
        return resource.scope_id

    async def read_resource_context(
        self, request: SessionContextReadRequest,
    ) -> SessionContextReadResultDTO:
        data = await self._request(
            workspace_id=self._context_workspace_id(request), method="POST",
            path="/api/v1/context/read", origin=require_current_gateway_id("read context target"),
            body=request.model_dump(mode="json"),
        )
        return SessionContextReadResultDTO.model_validate(data)

    async def search_resource_context(
        self, request: SessionContextSearchRequest,
    ) -> SessionContextSearchResultDTO:
        data = await self._request(
            workspace_id=self._context_workspace_id(request), method="POST",
            path="/api/v1/context/search", origin=require_current_gateway_id("search context target"),
            body=request.model_dump(mode="json"),
        )
        return SessionContextSearchResultDTO.model_validate(data)

    async def discover_local_sessions(
        self, *, gateway_id: str, session_id: str, workspace_id: str | None,
    ) -> dict[str, str]:
        from app.core.identifier import validate_session_id

        validate_session_id(session_id)
        candidates = (
            sorted(self._backend_urls) if workspace_id is None
            else [workspace_id] if workspace_id in self._backend_urls else []
        )
        matches: dict[str, str] = {}
        for candidate in candidates:
            try:
                data = await self._request(
                    workspace_id=candidate, method="GET", origin=gateway_id,
                    path=f"/api/internal/workspaces/{candidate}/session-catalog/discovery/{session_id}",
                )
                result = SessionCatalogDiscoveryDTO.model_validate(data)
            except (httpx.RequestError, ValidationError) as error:
                raise FederationError(
                    FEDERATION_SESSION_MAIN_UNAVAILABLE, "工作区目录发现未返回有效结果",
                    detail={"workspace_id": candidate},
                ) from error
            if result.workspace_id != candidate or result.session_id != session_id:
                raise FederationError(
                    FEDERATION_SESSION_MAIN_UNAVAILABLE, "工作区目录发现响应身份不一致",
                    detail={"workspace_id": candidate},
                )
            if result.main_thread_id is not None:
                matches[candidate] = result.main_thread_id
        return matches

    async def resolve_main_thread(self, *, gateway_id: str, workspace_id: str, session_id: str) -> str:
        from app.core.identifier import validate_session_id, validate_thread_id
        validate_session_id(session_id)
        data = await self._request(workspace_id=workspace_id, method="GET", path=SESSION_MAIN_THREAD_ENDPOINT.format(session_id=session_id), origin=gateway_id)
        if data.get("session_id") != session_id:
            raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "main-thread 响应 Session 身份漂移")
        thread_id = data.get("thread_id")
        if not isinstance(thread_id, str):
            raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "main-thread 响应缺少 thread_id")
        validate_thread_id(thread_id)
        return thread_id

    async def execute(self, *, operation: str, target: dict[str, object], body: dict[str, object], origin: str, timeout: float) -> dict[str, object]:
        execution_deadline = time.monotonic() + timeout
        if "mutation_kind" in target:
            from app.core.resource_uri import parse_resource_uri
            from app.schemas.internal_v2.communication import TextMutationRelayRequest
            from app.schemas.internal_v2.text_mutation import (
                MAX_MUTATION_REQUEST_BYTES,
                TextMutationTransferDTO,
            )

            query = TextMutationRelayRequest.model_validate(body)
            if (operation != "file_write" or query.mutation_target.to_payload() != target
                    or query.source_gateway_id != origin):
                raise FederationError(FEDERATION_MALFORMED_FRAME, "文本修改 envelope 与独立 grant target/origin 不一致")
            resource = parse_resource_uri(query.mutation.command.target, local_gateway_id=require_current_gateway_id("文本修改 target"))
            if resource.gateway_authority is not None or resource.scope_id not in self._backend_urls:
                raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "文本修改 workspace 不属于当前 Gateway")
            mutation = query.mutation
            if len(mutation.model_dump_json().encode("utf-8")) > MAX_MUTATION_REQUEST_BYTES:
                raise FederationError(FEDERATION_TARGET_OWNER_REJECTED, "文本修改请求超过传输预算")
            # 剩余联邦预算沿同一次调用传到目标，不能重新获得请求的完整期限。
            mutation = mutation.model_copy(update={"timeout_ms": max(1, min(mutation.timeout_ms, int(timeout * 1000)))})
            data = await self._request(
                workspace_id=resource.scope_id, method="POST", path="/api/v1/resources/text-mutations",
                origin=origin, body=mutation.model_dump(mode="json", exclude_none=True), timeout=timeout,
            )
            try:
                result = TextMutationTransferDTO.model_validate(data)
            except ValidationError as error:
                logger.exception("目标 owner 文本修改响应不符合合同")
                raise FederationError(FEDERATION_MALFORMED_FRAME, "目标 owner 文本修改响应不符合合同") from error
            return result.model_dump(mode="json", exclude_none=True)
        if set(target) == {"gateway_id", "uri"}:
            from app.core.resource_uri import parse_resource_uri
            from app.schemas.internal_v2.communication import (
                ResourceNavigationRelayRequest,
            )
            from app.schemas.internal_v2.resource_navigation import (
                ResourceNavigationResultDTO,
            )
            from app.services.infrastructure.resource_platform.navigation_contract import (
                ResourceFileOperationError,
                navigation_deadline_at,
            )
            from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
                ResourceUriResolveError,
            )

            query = ResourceNavigationRelayRequest.model_validate(body)
            if operation != "read" or query.navigation_target.to_payload() != target or query.source_gateway_id != origin:
                raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "导航 envelope 与 read grant target/origin 不一致")
            gateway_id = require_current_gateway_id("导航 target")
            resource = parse_resource_uri(query.navigation.uri, local_gateway_id=gateway_id)
            if resource.gateway_authority is not None or target["gateway_id"] != gateway_id:
                raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "导航 URI 不属于当前 Gateway")
            navigation = query.navigation.model_copy(update={"uri": resource.display_uri})
            try:
                async with asyncio.timeout(max(0, execution_deadline - time.monotonic())):
                    if resource.scope == "workspace":
                        if resource.scope_id not in self._backend_urls:
                            raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "导航 workspace 未共享或不存在")
                        data = await self._request(
                            workspace_id=resource.scope_id, method="POST", path="/api/v1/resources/navigation",
                            origin=origin, body=navigation.model_dump(mode="json"), timeout=timeout,
                            navigation_deadline_at=navigation_deadline_at(execution_deadline),
                        )
                        result = ResourceNavigationResultDTO.model_validate(data)
                    elif resource.scope == "gateway" and resource.scope_id == gateway_id:
                        if resource.kind == "files":
                            if self._registry is None:
                                raise RuntimeError("联邦原生目录导航尚未装配工作区路由")
                            request_id = require_current_request_id("联邦原生目录导航")
                            try:
                                with self._registry.native_directory_query_route(query.workspace_id, request_id=request_id) as route:
                                    data = await route.read(lambda: self._request(
                                        workspace_id=route.lease.workspace_id, method="POST", path="/api/v1/resources/navigation",
                                        origin=origin, body=navigation.model_dump(mode="json"), timeout=timeout,
                                        navigation_deadline_at=navigation_deadline_at(execution_deadline), route=route,
                                    ))
                            except LookupError as error:
                                raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "原生目录没有可用的同机文件服务") from error
                            result = ResourceNavigationResultDTO.model_validate(data)
                        else:
                            if self._skill_source_owner is None:
                                raise RuntimeError("Gateway Skill navigation owner 尚未装配")
                            if query.workspace_id is not None and query.workspace_id not in self._backend_urls:
                                raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "Skill 读取 workspace 未共享或不存在")
                            result = await self._skill_source_owner.navigate(navigation, deadline=execution_deadline,
                                                                           workspace_id=query.workspace_id)
                    else:
                        raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "导航 scope 未共享或不存在")
            except ResourceUriResolveError as error:
                raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "导航资源未共享或不存在") from error
            except ResourceFileOperationError as error:
                raise FederationError(FEDERATION_TARGET_OWNER_REJECTED, "目标文件操作失败", detail=error.detail()) from error
            except (TimeoutError, httpx.TimeoutException) as error:
                raise FederationError(FEDERATION_DEADLINE_EXCEEDED, "资源导航超过联邦总 deadline") from error
            except httpx.RequestError as error:
                logger.exception("目标 Workspace 资源导航传输失败")
                raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "目标 Workspace 资源导航传输失败", detail={"type": type(error).__name__}) from error
            except ValidationError as error:
                logger.exception("目标 owner 资源导航响应不符合合同")
                raise FederationError(FEDERATION_MALFORMED_FRAME, "目标 owner 资源导航响应不符合合同") from error
            except (OSError, UnicodeError) as error:
                raise FederationError(FEDERATION_TARGET_OWNER_REJECTED, "目标资源读取失败", detail={"owner": "resource_navigation", "type": type(error).__name__, "errno": getattr(error, "errno", None)}) from error
            return result.model_dump(mode="json")
        if "fork_role" in target:
            from app.core.resource_uri import parse_resource_uri
            from app.schemas.internal_v2.session_fork_transfer import (
                SessionForkTransferRequest,
                SessionForkTransferResultDTO,
            )

            transfer = SessionForkTransferRequest.model_validate(body)
            if operation != "fork_" + transfer.fork_target.fork_role or transfer.fork_target.to_payload() != target or transfer.source_gateway_id != origin:
                raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "fork envelope 与独立 capability target/origin 不一致")
            resource = parse_resource_uri(transfer.fork_target.uri, local_gateway_id=require_current_gateway_id("fork target"))
            if resource.gateway_authority is not None or resource.scope_id not in self._backend_urls:
                raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "fork Workspace 未共享或不属于当前 Gateway")
            data = await self._request(
                workspace_id=resource.scope_id, method="POST", path="/api/v1/sessions/fork-transfer",
                origin=origin, body=transfer.model_dump(mode="json"), timeout=timeout,
            )
            try:
                SessionForkTransferResultDTO.model_validate(data).validate_for_request(transfer)
            except ValueError as error:
                logger.exception("目标 Workspace fork 响应不符合合同")
                raise FederationError(FEDERATION_MALFORMED_FRAME, "目标 Workspace fork 响应不符合合同") from error
            return data
        if "resource_identity" in target:
            from app.schemas.internal_v2.communication import CONTEXT_QUERY_ADAPTER
            query = CONTEXT_QUERY_ADAPTER.validate_python(body)
            if operation != "read" or query.resource_target.to_payload() != target or query.source_gateway_id != origin:
                raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "上下文查询与 read grant target/origin 不一致")
            resource = parse_session_context_ref(
                resource_identity=query.resource_target.resource_identity,
                uri=query.resource_target.uri, scope=query.resource_target.scope,
                local_gateway_id=require_current_gateway_id("context target"),
            )
            if resource.gateway_authority is not None:
                raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "上下文 URI 不属于当前 Gateway")
            if resource.scope == "workspace" and resource.scope_id not in self._backend_urls:
                raise FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "上下文 workspace 未共享或不存在")
            try:
                async with asyncio.timeout(timeout):
                    if isinstance(query, GatewayContextSearchRequest):
                        result = await self.search_gateway_context(query)
                    elif query.read is not None:
                        result = await self._context_query.read_gateway_context(query.read) if resource.scope == "gateway" else await self.read_resource_context(query.read)
                    elif query.search is not None:
                        result = await self.search_resource_context(query.search)
                    else:
                        raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "上下文查询缺少 read/search")
            except SessionContextCursorError as error:
                raise FederationError(FEDERATION_TARGET_OWNER_REJECTED, "目标 Gateway 拒绝上下文续点", detail={**error.detail()}) from error
            except SearchScopeError as error:
                raise FederationError(FEDERATION_TARGET_OWNER_REJECTED, "目标 Gateway 拒绝上下文搜索范围",
                                      detail={"owner": "search_scope", "code": error.code, "message": str(error)}) from error
            except TimeoutError as error:
                raise FederationError(FEDERATION_DEADLINE_EXCEEDED, "上下文查询超过联邦总 deadline") from error
            except ValidationError as error:
                logger.exception("目标 owner 上下文响应不符合合同")
                raise FederationError(FEDERATION_MALFORMED_FRAME, "目标 owner 上下文响应不符合合同") from error
            return result.model_dump(mode="json")
        if operation in {"send", "reply", "thread_steer", "thread_interrupt_then_send"}:
            from app.schemas.internal_v2.communication import (
                CommunicationAcceptanceRequest,
            )
            accepted = CommunicationAcceptanceRequest.model_validate(body)
            address = accepted.target
            expected = ("thread_" + accepted.directed.mode if accepted.directed is not None else
                        "reply" if accepted.payload.kind == "reply" else "send")
            if expected != operation:
                raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "relay operation 与 payload 投递方式不一致")
        elif operation == "thread_withdraw":
            from app.schemas.internal_v2.communication import (
                TargetCommunicationWithdrawRequest,
            )

            address = TargetCommunicationWithdrawRequest.model_validate(body).target
        elif operation == "thread_activity":
            from app.schemas.internal_v2.communication import (
                TargetThreadActivityRequest,
            )

            address = TargetThreadActivityRequest.model_validate(body).target
        else:
            from app.schemas.internal_v2.communication import (
                CommunicationObservationRequest,
            )
            observed = CommunicationObservationRequest.model_validate(body)
            address = observed.target
            if observed.operation != operation:
                raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "relay operation 与 observation 不一致")
        source = body.get("source")
        if not isinstance(source, dict) or source.get("gateway_id") != origin:
            raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "通信 source 与认证 channel origin 不一致")
        if body.get("target") != target:
            raise FederationError(FEDERATION_SESSION_MAIN_UNAVAILABLE, "通信 body target 与冻结 target main 不一致")
        session_id = address.session_id
        endpoint = {"send": "inter-agent-messages", "reply": "inter-agent-messages", "thread_steer": "inter-agent-messages", "thread_interrupt_then_send": "inter-agent-messages",
                    "thread_activity": "thread-activity", "thread_withdraw": "communication-withdrawals"}.get(operation, "communication-observations")
        path = f"/api/v1/sessions/{session_id}/{endpoint}"
        try:
            return await self._request(workspace_id=address.workspace_id, method="POST", path=path, origin=origin, body=body, timeout=timeout)
        except httpx.RequestError as error:
            if operation not in {"send", "reply", "thread_steer", "thread_interrupt_then_send", "thread_withdraw"}:
                raise
            raise FederationError(
                FEDERATION_SESSION_MAIN_UNAVAILABLE, "目标 Backend 传输中断，未取得原操作回执",
                detail={"delivery": "unconfirmed", "cause_type": type(error).__name__},
            ) from error


__all__ = ["LOCAL_TOKEN", "SESSION_MAIN_THREAD_ENDPOINT", "FederationSpokeDirectory", "WorkspaceSessionMainPort"]
