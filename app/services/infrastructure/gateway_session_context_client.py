from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from enum import Enum
from functools import partial
from typing import TypeVar

import httpx
from backyard_plugin_sdk.request_context import require_current_request_id
from pydantic import BaseModel, ValidationError

from app.abstractions.session_context import (
    ForkTargetAgentUnavailableError,
    HistorySourceInvalidatedError,
    SessionContextCursorError,
    SessionContextRevisionChangedError,
    SessionContextSearchBudgetError,
    SessionContextSearchPatternError,
    WorkspaceCopyTransportError,
    WorkspaceSessionContextAccessError,
)
from app.core.execution_identity import (
    get_current_gateway_id,
    require_current_gateway_id,
)
from app.core.resource_uri import parse_session_thread_uri
from app.protocol.federation import (
    FEDERATION_ERROR_CODES,
    FEDERATION_TARGET_OWNER_REJECTED,
)
from app.protocol.gateway_http import (
    DISPATCH_STAGE_HEADER,
    ENTRY_GATEWAY_ID_HEADER,
    GATEWAY_REGISTRATION_ID_HEADER,
    MEMORY_WORKSPACE_HEADER,
    TARGET_GATEWAY_ID_HEADER,
    WORKSPACE_COPY_ROUTES_HEADER,
    WORKSPACE_COPY_SOURCE_PATH,
)
from app.protocol.realtime import (
    REALTIME_ERROR_EVENT,
    REALTIME_STALL_SECONDS,
    RealtimeLines,
    realtime_frame,
)
from app.schemas.gateway.federation_targets import ContextGrantTarget
from app.schemas.gateway.workspaces import (
    GatewayWorkspaceListDTO,
    RunWorkspaceCopy,
    WorkspaceCopyRoutes,
    WorkspaceCopySourceBinding,
)
from app.schemas.internal_v2.agent_memory import (
    MEMORY_CONTRIBUTION_ID_PATTERN,
    MEMORY_OPERATION_ID_PATTERN,
    DefaultMemoryRoute,
    HistoryMemoryPublication,
    HistoryMemoryWithdrawal,
    MemoryMutation,
    MemoryRead,
    MemoryResult,
    MemoryRoute,
    MemoryTarget,
    MemoryWriteReceipt,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.communication import ContextQueryRequest
from app.schemas.internal_v2.history_evidence import (
    HistoryEvidenceBoundaryCheck,
    HistoryEvidenceBoundaryStatus,
    HistoryEvidencePage,
    HistoryEvidenceRequest,
    HistorySourceDirectoryPage,
    HistorySourceDirectoryRequest,
)
from app.schemas.internal_v2.session_context import (
    SessionContextReadRequest,
    SessionContextReadResultDTO,
    SessionContextSearchRequest,
    SessionContextSearchResultDTO,
)
from app.schemas.internal_v2.session_fork_transfer import (
    FORK_OWNER_RESPONSE_TIMEOUT_SECONDS,
    ForkSourceCaptureDTO,
    SessionForkTransferRequest,
    SessionForkTransferResultDTO,
)
from app.schemas.internal_v2.session_navigation.copy_scope import WorkspaceCopyCapture
from app.schemas.search_federation import (
    GatewayContextSearchRequest,
    GatewayContextSearchResultDTO,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.gateway_client_common import (
    MODEL_RECOVERABLE_HTTP_STATUSES,
    GatewayCall,
    GatewayDeadlineExpired,
    GatewayRequests,
    GatewayTransportConnection,
)
from app.services.infrastructure.gateway_search.client import (
    GatewayResourceSearchClient,
    GatewaySearchEventValidator,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    RESOURCE_URI_RESOLVE_REASON_CODES,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    parse_session_context_ref,
)
from app.services.infrastructure.rollout_context.fork.source_capture import (
    IncompleteForkSourceCaptureError,
)
from app.services.infrastructure.rollout_context.fork.transfer import (
    verify_capture_identity,
)

ResponseDTO = TypeVar("ResponseDTO", bound=BaseModel)
T = TypeVar("T")
logger = logging.getLogger(__name__)


class MemoryOperation(Enum):
    """只读 POST 与写入分别登记，回执查询永远不能触发重新投递。"""

    READ = (GatewayCall.POST, "read", MemoryRead, MemoryResult)
    WRITE = (GatewayCall.POST, "writes/{operation_id}", MemoryMutation, MemoryWriteReceipt)
    WRITE_RECEIPT = (GatewayCall.GET, "writes/{operation_id}", None, MemoryWriteReceipt)
    PUBLISH = (GatewayCall.POST, "publications/{operation_id}", HistoryMemoryPublication, MemoryResult)
    PUBLICATION_RECEIPT = (GatewayCall.GET, "publications/{operation_id}", None, MemoryResult)
    WITHDRAW = (GatewayCall.POST, "publications/{operation_id}/withdraw", HistoryMemoryWithdrawal, MemoryResult)
    WITHDRAWAL_RECEIPT = (GatewayCall.GET, "publications/{operation_id}/withdraw/{contribution_id}", None, MemoryResult)


class GatewayMemoryError(WorkspaceSessionContextAccessError):
    """仅由记忆 owner 的明确拒绝认定操作未执行。"""

    def __init__(self, reason: str, stage: str, request_id: str | None, *, owner_rejected: bool = False,
                 status_code: int | None = None) -> None:
        self.reason, self.stage, self.request_id = reason, stage, request_id
        super().__init__(f"记忆请求失败: reason={reason}, stage={stage}, request_id={request_id}, status={status_code}",
                         owner_rejected=owner_rejected, status_code=status_code)


class GatewaySessionContextClient:
    """只负责 Gateway Context HTTP 传输，不承载跨工作区合并规则。"""

    def __init__(
        self,
        *,
        workspace_id: str | None = None,
        backend_generation: str | None = None,
        gateway_url: str | None = None,
        timeout_seconds: float | None = None,
        config_service: ConfigService | None = None,
        local_token_supplier: Callable[[], str],
    ) -> None:
        self._workspace_id = workspace_id
        self._backend_generation = backend_generation
        self._connection = GatewayTransportConnection(
            gateway_url=gateway_url,
            timeout_seconds=timeout_seconds,
            config_service=config_service,
        )
        ssl_context = httpx.create_ssl_context(trust_env=True)
        # Uvicorn 发完响应就开始计时，早于客户端归还连接。避开服务端 5 秒空闲断开边界。
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=3)
        self.requests = GatewayRequests(
            self._connection, httpx.AsyncClient(trust_env=False, verify=ssl_context, limits=limits), local_token_supplier,
        )
        self._history_observation_http_client = httpx.AsyncClient(trust_env=False, verify=ssl_context)
        self.resource_search = GatewayResourceSearchClient(self.requests)

    async def aclose(self) -> None:
        try:
            await self._history_observation_http_client.aclose()
        finally:
            await self.requests.client.aclose()

    async def list_gateway_workspaces(self) -> GatewayWorkspaceListDTO:
        return await self._request(
            GatewayCall.GET,
            "/api/gateway/workspaces",
            response_type=GatewayWorkspaceListDTO,
        )

    async def read_resource_context(
        self, request: SessionContextReadRequest,
    ) -> SessionContextReadResultDTO:
        return await self._resource_query(request, SessionContextReadResultDTO)

    def memory_deadline(self) -> float:
        return self.requests.deadline()

    async def default_memory_route(self, *, deadline: float | None = None) -> MemoryRoute | None:
        result = await self._memory_request(
            GatewayCall.GET, "/api/gateway/agent-memory/default", response_type=DefaultMemoryRoute, deadline=deadline,
        )
        if result.route is not None and result.route.entry_gateway_id != require_current_gateway_id("默认记忆来源"):
            raise GatewayMemoryError("invalid_route", "response_validation", require_current_request_id("默认记忆来源"))
        return result.route

    async def resolve_memory_route(self, target: MemoryTarget, *, deadline: float | None = None) -> MemoryRoute:
        route = await self._memory_request(
            GatewayCall.POST, "/api/gateway/internal/agent-memory/route", response_type=MemoryRoute,
            json_body=target.model_dump(mode="json"), deadline=deadline,
        )
        if (route.entry_gateway_id != require_current_gateway_id("记忆选路")
                or target.gateway_id != route.target.gateway_id or target.workspace_id != route.target.workspace_id
                or target.connection_id is not None and target.connection_id != route.target.connection_id):
            raise GatewayMemoryError("invalid_route", "response_validation", require_current_request_id("记忆选路"))
        return route

    async def memory_request(
        self, route: MemoryRoute, operation: MemoryOperation, payload: BaseModel | None = None,
        *, operation_id: str | None = None, contribution_id: str | None = None,
        deadline: float | None = None,
    ) -> dict[str, object]:
        if self._workspace_id is None:
            raise RuntimeError("记忆操作缺少发起工作区")
        if not isinstance(operation, MemoryOperation) or not isinstance(route, MemoryRoute):
            raise TypeError("记忆操作缺少已登记合同或冻结路由")
        call, template, payload_type, response_type = operation.value
        if type(payload) is not (payload_type or type(None)):
            raise ValueError("记忆操作与输入类型不符")
        for key, value, pattern in (
            ("operation_id", operation_id, MEMORY_OPERATION_ID_PATTERN),
            ("contribution_id", contribution_id, MEMORY_CONTRIBUTION_ID_PATTERN),
        ):
            if (("{" + key + "}") in template) != (value is not None) or (
                value is not None and not re.fullmatch(pattern, value)
            ):
                raise ValueError(f"记忆操作 {operation.name} 的 {key} 不合法")
        action = template.format(operation_id=operation_id, contribution_id=contribution_id)
        target = route.target
        # 重启后的后台撤回使用原交接记录，不能跟随当前窗口重新选路。
        origin = get_current_gateway_id()
        if origin is not None and route.entry_gateway_id != origin:
            raise GatewayMemoryError("invalid_route", "before_send", require_current_request_id("记忆投递"))
        if isinstance(payload, MemoryMutation):
            payload.validate_target(target)
        if isinstance(payload, HistoryMemoryPublication) and payload.audience != target.audience:
            raise ValueError("记忆发布受众与目标库不一致")
        headers = self._history_target_headers(target.gateway_id, target.workspace_id, target.connection_id)
        headers[ENTRY_GATEWAY_ID_HEADER] = route.entry_gateway_id
        if route.registration_id is not None:
            headers[GATEWAY_REGISTRATION_ID_HEADER] = route.registration_id
        headers[MEMORY_WORKSPACE_HEADER] = self._workspace_id
        if self._backend_generation is not None:
            headers["X-Backyard-Backend-Generation"] = self._backend_generation
        prefix = "/api/gateway" if target.workspace_id is None else "/api/v1"
        result = await self._memory_request(
            call, f"{prefix}/agent-memory/{action}", response_type=response_type,
            json_body=payload.model_dump(mode="json") if payload is not None else None,
            target_headers=headers, deadline=deadline,
        )
        return result.root if isinstance(result, MemoryResult) else result.model_dump(mode="json", exclude_unset=True)

    async def read_history_evidence(
        self, thread_uri: str, request: HistoryEvidenceRequest, connection_id: str | None,
    ) -> HistoryEvidencePage:
        return await self._history_evidence_request(
            thread_uri, connection_id, request, HistoryEvidencePage, suffix="",
        )

    async def validate_history_evidence_boundary(
        self, thread_uri: str, boundary: str, connection_id: str | None,
    ) -> None:
        await self._history_evidence_request(
            thread_uri, connection_id, HistoryEvidenceBoundaryCheck(boundary=boundary),
            HistoryEvidenceBoundaryStatus, suffix="/validate",
        )

    async def history_evidence_changes(self, gateway_id: str, workspace_id: str, connection_id: str | None) -> AsyncIterator[str | None]:
        path = "/api/v1/sessions/history/evidence/events"
        headers = self._history_target_headers(gateway_id, workspace_id, connection_id)
        headers["X-Local-Token"] = self.requests.local_token()
        timeout = httpx.Timeout(self._connection.resolve_timeout_seconds(), read=REALTIME_STALL_SECONDS + 5)
        try:
            async with self._history_observation_http_client.stream(
                "GET", self._connection.resolve_gateway_url() + path,
                headers=headers, timeout=timeout,
            ) as response:
                if not response.is_success:
                    await response.aread()
                    self._raise_http_error(response, method="GET", path=path, request_id=response.headers.get("X-Request-ID"))
                if response.headers.get("content-type", "").partition(";")[0] != "application/x-ndjson":
                    raise RuntimeError("历史变更观察未返回 NDJSON")
                lines = RealtimeLines()
                async for chunk in response.aiter_bytes():
                    for line in lines.feed(chunk):
                        event = realtime_frame(line)
                        if event.get("event") == "history_changed":
                            session_id = event["data"]["session_id"]
                            if session_id is not None and not isinstance(session_id, str):
                                raise ValueError("历史变更通知的 Session 身份无效")
                            yield session_id
                        elif event.get("event") == REALTIME_ERROR_EVENT:
                            error = event["data"]
                            raise WorkspaceSessionContextAccessError(error["message"], status_code=error["status"])
                lines.finish()
        except httpx.RequestError as error:
            raise WorkspaceSessionContextAccessError(f"原历史观察连接中断: {path}") from error

    async def list_history_sources(
        self, gateway_id: str, workspace_id: str, request: HistorySourceDirectoryRequest, connection_id: str | None,
    ) -> HistorySourceDirectoryPage:
        return await self._request(
            GatewayCall.POST, "/api/v1/sessions/history/evidence/sources",
            response_type=HistorySourceDirectoryPage, json_body=request.model_dump(mode="json"),
            target_headers=self._history_target_headers(gateway_id, workspace_id, connection_id),
        )

    async def _history_evidence_request(
        self, thread_uri: str, connection_id: str | None, payload: BaseModel,
        response_type: type[ResponseDTO], *, suffix: str,
    ) -> ResponseDTO:
        resource, session_id, thread_id = parse_session_thread_uri(thread_uri)
        if resource.gateway_authority is None or thread_id is None:
            raise ValueError("指定取材来源时需要带 Gateway 的精确 Thread URI")
        return await self._request(
            GatewayCall.POST, f"/api/v1/sessions/{session_id}/threads/{thread_id}/history/evidence{suffix}",
            response_type=response_type, json_body=payload.model_dump(mode="json"),
            target_headers=self._history_target_headers(resource.gateway_authority, resource.scope_id, connection_id),
        )

    @staticmethod
    def _history_target_headers(gateway_id: str, workspace_id: str | None, connection_id: str | None) -> dict[str, str]:
        headers = {TARGET_GATEWAY_ID_HEADER: gateway_id}
        if workspace_id is not None:
            headers["X-Backyard-Workspace-Id"] = workspace_id
        if connection_id is not None:
            headers["X-Backyard-Gateway-Connection-Id"] = connection_id
        return headers

    async def search_resource_context(
        self, request: SessionContextSearchRequest,
    ) -> SessionContextSearchResultDTO:
        return await self._resource_query(request, SessionContextSearchResultDTO)

    async def search_gateway_context(
        self, request: GatewayContextSearchRequest,
    ) -> GatewayContextSearchResultDTO:
        if request.source_gateway_id != require_current_gateway_id("Gateway 上下文搜索 relay"):
            raise ValueError("Gateway 上下文搜索 origin 与当前 Gateway 不一致")
        result = await self._request(
            GatewayCall.POST, "/api/gateway/federation/relay", response_type=GatewayContextSearchResultDTO,
            json_body={"operation": "read", "resource_target": request.resource_target.to_payload(),
                       "body": request.model_dump(mode="json")},
        )
        lifecycle = GatewaySearchEventValidator(request.resource_search, request_id=require_current_request_id("Gateway 上下文搜索 relay"))
        for event in result.events:
            lifecycle.accept(event)
        lifecycle.finish()
        if lifecycle.scope is None or lifecycle.scope.gateway_id != request.resource_target.gateway_id:
            raise RuntimeError("Gateway 上下文搜索回执归属错误")
        return result

    async def _resource_query(
        self, request: SessionContextReadRequest | SessionContextSearchRequest,
        response_type: type[ResponseDTO],
    ) -> ResponseDTO:
        source_gateway_id = require_current_gateway_id("上下文资源 relay")
        resource = parse_session_context_ref(
            resource_identity=request.resource_identity, uri=request.uri, scope=request.scope,
            local_gateway_id=source_gateway_id,
        )
        target = ContextGrantTarget(
            gateway_id=resource.gateway_authority or source_gateway_id,
            resource_identity=str(resource.resource_identity), uri=resource.uri, scope=resource.scope,
        )
        request = request.model_copy(update={"uri":resource.uri})
        query = ContextQueryRequest(
            source_gateway_id=source_gateway_id, resource_target=target,
            read=request if isinstance(request, SessionContextReadRequest) else None,
            search=request if isinstance(request, SessionContextSearchRequest) else None,
        )
        return await self._request(
            GatewayCall.POST, "/api/gateway/federation/relay", response_type=response_type,
            json_body={"operation":"read", "resource_target":target.to_payload(), "body":query.model_dump(mode="json")},
        )

    async def fork_transfer(
        self, request: SessionForkTransferRequest, *, copy_routes: WorkspaceCopyRoutes | None = None,
    ) -> SessionForkTransferResultDTO:
        """只传一个有界 artifact 分块；正文冻结及目标发布归两端 owner。"""
        if request.source_gateway_id != require_current_gateway_id("fork relay"):
            raise ValueError("fork transport origin 与当前 Gateway 不一致")
        path = "/api/gateway/federation/relay"
        response, request_id = await self._send_request(
            GatewayCall.POST, path,
            json_body={"operation": "fork_" + request.fork_target.fork_role,
                       "fork_target": request.fork_target.to_payload(), "body": request.model_dump(mode="json")},
            read_timeout=FORK_OWNER_RESPONSE_TIMEOUT_SECONDS if request.waits_for_owner else None,
            copy_routes=copy_routes,
        )
        if not response.is_success:
            self._raise_incomplete_capture(response, request=request, request_id=request_id)
            self._raise_http_error(
                response, method="POST", path=path, request_id=request_id,
                response_type=SessionForkTransferResultDTO if request.action == "create" else None,
            )
        try:
            reply = self._decode_response(response, path=path, request_id=request_id, response_type=SessionForkTransferResultDTO)
            return reply.validate_for_request(request)
        except (KeyError, TypeError, ValueError) as error:
            detail = (
                f"fork_response_protocol_invalid: Gateway fork 回执协议无效: "
                f"request_id={request_id}, uri={request.fork_target.uri}, action={request.action}, "
                f"stage=response_validation, error_type={type(error).__name__}"
            )
            logger.error("%s；完整诊断见异常链", detail, exc_info=error)
            raise RuntimeError(detail) from error

    async def bind_workspace_copy(self, payload: RunWorkspaceCopy) -> WorkspaceCopySourceBinding:
        return await self._workspace_copy_request("bind", payload, WorkspaceCopySourceBinding)

    async def check_workspace_copy(self, routes: WorkspaceCopyRoutes) -> None:
        await self._workspace_copy_request("check", routes, bool)

    async def capture_workspace_copy(
        self, routes: WorkspaceCopyRoutes, session_id: str, revision: int,
    ) -> WorkspaceCopyCapture:
        return await self._workspace_copy_request(
            f"capture/{session_id}?expected_node_revision={revision}", routes, WorkspaceCopyCapture,
        )

    def workspace_copy_artifacts(self, routes: WorkspaceCopyRoutes) -> _WorkspaceCopyArtifacts:
        return _WorkspaceCopyArtifacts(partial(self.fork_transfer, copy_routes=routes))

    async def _workspace_copy_request(
        self, action: str, payload: BaseModel, result_type: type[T],
    ) -> T:
        try:
            response, request_id = await self._send_request(
                GatewayCall.POST, f"{WORKSPACE_COPY_SOURCE_PATH}/{action}", json_body=payload.model_dump(mode="json"),
            )
        except WorkspaceSessionContextAccessError as error:
            raise WorkspaceCopyTransportError(502, str(error)) from error
        if request_id != response.headers.get("X-Request-ID"):
            raise WorkspaceCopyTransportError(502, "会话复制路由回执 request_id 不一致")
        if not response.is_success:
            try:
                error_body = response.json()
            except ValueError:
                error_body = None
            detail = error_body.get("detail") if isinstance(error_body, dict) else None
            raise WorkspaceCopyTransportError(response.status_code, detail or "会话复制路由请求失败")
        try:
            result = APIResponse[result_type].model_validate_json(response.content)
        except ValidationError as error:
            raise WorkspaceCopyTransportError(502, "会话复制路由响应不符合协议") from error
        if result.request_id != request_id or result.data is None:
            raise WorkspaceCopyTransportError(502, "会话复制路由回执缺少本次请求的数据")
        return result.data

    async def _memory_request(
        self, call: GatewayCall, path: str, *, response_type: type[ResponseDTO],
        json_body: dict[str, object] | None = None, target_headers: dict[str, str] | None = None,
        deadline: float | None = None,
    ) -> ResponseDTO:
        request_id = require_current_request_id("记忆请求")
        end = self.requests.deadline(deadline)
        try:
            response, _ = await self.requests.request(
                call, path, json_body=json_body, target_headers=target_headers, deadline=end,
            )
        except GatewayDeadlineExpired as error:
            raise GatewayMemoryError("deadline_exceeded", "before_send", request_id) from error
        except (TimeoutError, httpx.RequestError) as error:
            reason = "deadline_exceeded" if isinstance(error, (TimeoutError, httpx.TimeoutException)) else "transport_error"
            stage = "before_send" if isinstance(error, (httpx.PoolTimeout, httpx.ConnectError, httpx.ConnectTimeout)) else "connection"
            raise GatewayMemoryError(reason, stage, request_id) from error
        if not response.is_success:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            self._raise_memory_error(response, payload, request_id, path, call)
        try:
            result = self._decode_response(response, path=path, request_id=request_id, response_type=response_type)
        except (KeyError, TypeError, ValueError, RuntimeError) as error:
            raise GatewayMemoryError("invalid_receipt", "response_validation", request_id) from error
        if asyncio.get_running_loop().time() >= end:
            raise GatewayMemoryError("deadline_exceeded", "response_validation", request_id)
        return result

    @staticmethod
    def _raise_memory_error(response: httpx.Response, payload: object, request_id: str, path: str, call: GatewayCall) -> None:
        identity_valid = (isinstance(payload, dict) and payload.get("request_id") == request_id
                          and response.headers.get("X-Request-ID") == request_id)
        detail = payload.get("detail") if identity_valid else None
        if (response.status_code in (404, 503) and isinstance(detail, dict) and detail.get("owner") == "gateway_registry"
                and detail.get("code") == "route_not_acquired"
                and response.headers.get(DISPATCH_STAGE_HEADER) == "before_send"):
            raise GatewayMemoryError("route_unavailable", "before_send", request_id, status_code=response.status_code)
        rejected = (isinstance(detail, dict) and detail.get("owner") == "agent_memory"
                    and (response.status_code, detail.get("reason")) in ((409, "conflict"), (400, "invalid"), (404, "missing")))
        reason = detail["reason"] if rejected else ("http_error" if identity_valid else "invalid_receipt")
        from app.protocol.http_operations import lookup_operation

        contract = lookup_operation(call.method, path)
        raise GatewayMemoryError(reason, "http_response", request_id,
                                 owner_rejected=rejected and contract is not None and contract[1] == "write",
                                 status_code=response.status_code)

    async def _request(
        self, call: GatewayCall, path: str, *, response_type: type[ResponseDTO],
        json_body: dict[str, object] | None = None, target_headers: dict[str, str] | None = None,
    ) -> ResponseDTO:
        response, request_id = await self._send_request(
            call, path, json_body=json_body, target_headers=target_headers,
        )
        self._raise_http_error(response, method=call.method, path=path, request_id=request_id,
                               response_type=response_type)
        try:
            return self._decode_response(response, path=path, request_id=request_id, response_type=response_type)
        except (KeyError, TypeError, ValueError) as error:
            detail = (
                "Gateway 上下文查询回执协议无效: "
                f"method={call.method}, path={path}, request_id={request_id}, "
                f"stage=response_validation, error_type={type(error).__name__}"
            )
            logger.error("%s；完整诊断见异常链", detail, exc_info=error)
            raise RuntimeError(detail) from error

    @staticmethod
    def _raise_incomplete_capture(
        response: httpx.Response, *, request: SessionForkTransferRequest, request_id: str | None,
    ) -> None:
        if response.status_code != 409:
            return
        try:
            payload = response.json()
        except ValueError:
            return
        federation = payload.get("detail") if isinstance(payload, dict) else None
        detail = federation.get("detail") if isinstance(federation, dict) else None
        if not isinstance(federation, dict) or not isinstance(detail, dict) or detail.get("code") != IncompleteForkSourceCaptureError.code:
            return
        try:
            if federation["code"] != FEDERATION_TARGET_OWNER_REJECTED or detail["owner"] != IncompleteForkSourceCaptureError.owner:
                raise ValueError("fork incomplete 回执缺少原 source owner 错误身份")
            if request_id is None or payload.get("request_id") != request_id or response.headers.get("X-Request-ID") != request_id:
                raise ValueError("fork incomplete 回执 request_id 漂移")
            if request.action != "capture" or detail["action"] != request.action or request.capture is None:
                raise ValueError("fork incomplete 回执不属于本 capture 请求")
            received = ForkSourceCaptureDTO.model_validate(detail["capture"])
            capture = verify_capture_identity(request.capture.to_record(), received)
            if request.capture.state != "preparing" or capture.state != "preparing" or capture.snapshot_sha256 is not None or capture.marker_sha256 is not None or capture.abort_reason is not None:
                raise ValueError("fork incomplete 回执不是未发布 marker 的 preparing capture")
        except (KeyError, TypeError, ValueError, RuntimeError) as error:
            detail = (
                f"fork_response_protocol_invalid: Gateway fork 错误回执协议无效: "
                f"request_id={request_id}, uri={request.fork_target.uri}, action={request.action}, "
                f"stage=incomplete_capture_validation, error_type={type(error).__name__}"
            )
            logger.error("%s；完整诊断见异常链", detail, exc_info=error)
            raise RuntimeError(detail) from error
        raise IncompleteForkSourceCaptureError(capture)

    async def _send_request(
        self, call: GatewayCall, path: str, *,
        json_body: dict[str, object] | None = None,
        read_timeout: float | None = None,
        copy_routes: WorkspaceCopyRoutes | None = None,
        target_headers: dict[str, str] | None = None,
    ) -> tuple[httpx.Response, str]:
        if copy_routes is not None:
            target_headers = {**(target_headers or {}), WORKSPACE_COPY_ROUTES_HEADER: copy_routes.model_dump_json()}
        try:
            return await self.requests.request(
                call, path, json_body=json_body, target_headers=target_headers, read_timeout=read_timeout,
            )
        except (TimeoutError, httpx.RequestError) as error:
            detail = (
                "无法连接 Workspace Gateway: "
                f"method={call.method}, path={path}, request_id={require_current_request_id('Gateway 请求')}, "
                f"stage=connection, error_type={type(error).__name__}"
            )
            logger.error("%s；完整诊断见异常链", detail, exc_info=error)
            raise WorkspaceSessionContextAccessError(detail) from error

    @staticmethod
    def _raise_http_error(
        response: httpx.Response, *, method: str, path: str, request_id: str | None, response_type: type[BaseModel] | None = None,
    ) -> None:
        if not response.is_success:
            try:
                payload = response.json()
            except ValueError:
                # 非 JSON 拒绝仍按原 HTTP status 抛错，不把正文升级为错误协议。
                payload = None
            identity_valid = (request_id is not None and isinstance(payload, dict)
                              and payload.get("request_id") == request_id and response.headers.get("X-Request-ID") == request_id)
            message = (
                "Gateway 上下文查询失败: "
                f"method={method}, path={path}, request_id={request_id}, "
                f"stage=http_response, status={response.status_code}"
            )
            if response.status_code == 404:
                message += "; Gateway 工作区不存在或目标资源不可访问"
            if identity_valid:
                message += GatewaySessionContextClient._http_error_codes(payload)
            logger.error("%s；原始响应=%s", message, response.text[:2000])
            federation = payload.get("detail") if isinstance(payload, dict) else None
            if (response_type in {HistoryEvidencePage, HistoryEvidenceBoundaryStatus, HistorySourceDirectoryPage}
                    and identity_valid and isinstance(federation, dict)
                    and ((federation.get("owner") == "gateway_registry" and federation.get("code") == "connection_retired"
                          and response.status_code == 404 and response.headers.get(DISPATCH_STAGE_HEADER) == "before_send"
                          and federation.get("gateway_id") == response.request.headers.get(TARGET_GATEWAY_ID_HEADER)
                          and federation.get("connection_id")
                          and federation["connection_id"] == response.request.headers.get("X-Backyard-Gateway-Connection-Id"))
                         or (federation.get("owner") == "history_evidence"
                          and federation.get("code") in ("source_invalidated", "stale_turn_cursor"))
                         or (federation.get("owner") == "session_thread_catalog"
                             and federation.get("code") == "stale_thread_catalog"))):
                raise HistorySourceInvalidatedError(message, owner_rejected=True, status_code=response.status_code)
            detail = federation.get("detail") if isinstance(federation, dict) else None
            original_message = detail.get("message") if isinstance(detail, dict) else None
            if (response_type is SessionForkTransferResultDTO and response.status_code == 409 and identity_valid
                    and isinstance(federation, dict) and federation.get("code") == FEDERATION_TARGET_OWNER_REJECTED
                    and isinstance(detail, dict) and detail.get("owner") == ForkTargetAgentUnavailableError.owner
                    and detail.get("code") == ForkTargetAgentUnavailableError.code and isinstance(original_message, str)):
                raise ForkTargetAgentUnavailableError(original_message)
            if (response_type is SessionContextSearchResultDTO and response.status_code == 409 and identity_valid
                    and isinstance(federation, dict) and federation.get("code") == FEDERATION_TARGET_OWNER_REJECTED
                    and isinstance(detail, dict) and isinstance(original_message, str)):
                for error_type in (SessionContextSearchPatternError, SessionContextSearchBudgetError):
                    if (detail.get("owner") == error_type.owner and detail.get("code") == error_type.code
                            and detail.get("reason") == error_type.reason):
                        error = error_type(original_message)
                        error.add_note(message)
                        raise error
            if (response_type in {SessionContextReadResultDTO, SessionContextSearchResultDTO}
                    and response.status_code == 409 and identity_valid
                    and isinstance(federation, dict) and federation.get("code") == FEDERATION_TARGET_OWNER_REJECTED
                    and isinstance(detail, dict) and detail.get("owner") == SessionContextCursorError.owner
                    and detail.get("code") == SessionContextCursorError.code
                    and isinstance(detail.get("reason"), str) and isinstance(original_message, str)):
                cursor_error = SessionContextCursorError(detail["reason"], original_message)
                cursor_error.add_note(message)
                raise cursor_error
            if (response_type in {SessionContextReadResultDTO, SessionContextSearchResultDTO}
                    and response.status_code == 409 and identity_valid
                    and isinstance(federation, dict) and federation.get("code") == FEDERATION_TARGET_OWNER_REJECTED
                    and isinstance(detail, dict) and detail.get("owner") == "context_revision"
                    and detail.get("code") == "snapshot_changed"):
                expected, actual = detail.get("expected_revision"), detail.get("actual_revision")
                if isinstance(expected, str) and isinstance(actual, str):
                    revision_error = SessionContextRevisionChangedError(expected_revision=expected, actual_revision=actual)
                    revision_error.add_note(message)
                    raise revision_error
            if response.status_code in MODEL_RECOVERABLE_HTTP_STATUSES or (
                response.status_code == 408 and response_type in {HistoryEvidencePage, HistoryEvidenceBoundaryStatus}
            ):
                raise WorkspaceSessionContextAccessError(
                    message, owner_rejected=identity_valid and isinstance(federation, dict)
                    and federation.get("code") == FEDERATION_TARGET_OWNER_REJECTED,
                    status_code=response.status_code,
                )
            raise RuntimeError(message)

    @staticmethod
    def _http_error_codes(payload: object) -> str:
        """只投影原 owner 登记的拒绝码，任意 message/detail 留在原始日志。"""
        if not isinstance(payload, dict):
            return ""
        detail = payload.get("detail")
        if not isinstance(detail, dict):
            return ""
        code = detail.get("code")
        if not isinstance(code, str) or code not in FEDERATION_ERROR_CODES:
            return ""
        result = f", code={code}"
        owner_detail = detail.get("detail")
        if code != FEDERATION_TARGET_OWNER_REJECTED or not isinstance(owner_detail, dict):
            return result
        owner, owner_code = owner_detail.get("owner"), owner_detail.get("code")
        if (
            owner == "resource_uri_resolver" and isinstance(owner_code, str)
            and owner_code in RESOURCE_URI_RESOLVE_REASON_CODES
        ) or (owner == "context_revision" and owner_code == "snapshot_changed") or (
            owner == IncompleteForkSourceCaptureError.owner and owner_code == IncompleteForkSourceCaptureError.code
        ):
            result += f", owner={owner}, owner_code={owner_code}"
        return result

    @staticmethod
    def _decode_response(
        response: httpx.Response, *, path: str, request_id: str | None, response_type: type[ResponseDTO],
    ) -> ResponseDTO:
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise TypeError(f"Gateway 上下文查询响应缺少 data object: path={path}")
        if request_id is not None and (payload.get("request_id") != request_id or response.headers.get("X-Request-ID") != request_id):
            raise RuntimeError("上下文资源 relay 响应 request_id 漂移")
        return response_type.model_validate(payload["data"])


class _WorkspaceCopyArtifacts:
    def __init__(self, fork_transfer: Callable[[SessionForkTransferRequest], Awaitable[SessionForkTransferResultDTO]]) -> None:
        self.fork_transfer = fork_transfer
