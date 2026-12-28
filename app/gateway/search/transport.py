"""经原登记路由读取领域页；请求取消与路由失效都须结算后释放引用。"""

import json
import logging
from dataclasses import replace
from time import time
from typing import NoReturn

import httpx
from pydantic import ValidationError

from app.core.failures import report_failure
from app.core.search_deadline import SEARCH_MAX_SECONDS, bounded_seconds
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.control.catalog_search import GatewaySessionCatalogSearchService
from app.gateway.control.diagnostic_log_transport import read_diagnostic_log_target
from app.gateway.federation import RemoteGatewayConnection
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.registry.remote import RemoteGatewayUnavailable
from app.gateway.registry.routes import (
    WorkspaceQueryRoute,
    WorkspaceQueryRouteInvalidated,
)
from app.gateway.runtime.log_query import RuntimeLogQueryError
from app.gateway.search.scheduler import SearchBranchError, SearchJob, SearchPage
from app.gateway.search.scope import SearchScopeError
from app.schemas.gateway.diagnostics import GatewayDiagnosticLogQueryRequest
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.search import (
    SearchDiagnosticDTO,
    WorkspaceSearchRequest,
    WorkspaceSearchResultDTO,
)
from app.schemas.search_federation import (
    MAX_SEARCH_ERROR_CHARS,
    FederatedSearchSourceDTO,
)
from app.services.business.session_navigation.catalog_query import CatalogCursorError

logger = logging.getLogger(__name__)

class SearchTransport:
    def __init__(self, registry: GatewayWorkspaceRegistry, client: httpx.AsyncClient, *, gateway_id: str, request_id: str,
                 catalog_mirror: GatewaySessionCatalogSearchService | None = None, gateway_connection_id: str | None = None) -> None:
        self.registry = registry
        self.client = client
        self.gateway_id = gateway_id
        self.request_id = request_id
        self.catalog_mirror = catalog_mirror
        self.gateway_connection_id = gateway_connection_id

    def _connection(self, job: SearchJob) -> RemoteGatewayConnection | None:
        diagnostic = job.key.diagnostics
        if diagnostic is not None:
            selected = diagnostic.gateway_connection_id
            if self.gateway_connection_id is not None and selected not in (None, self.gateway_connection_id):
                raise SearchScopeError("route_scope_mismatch", "日志来源与请求选择了不同的 Gateway 连接")
            if diagnostic.gateway_id == self.gateway_id:
                if selected is not None:
                    raise SearchScopeError("route_scope_mismatch", "本机日志不能选择远端连接")
                return None
            return self.registry.connection_for_gateway(
                diagnostic.gateway_id, connection_id=selected or self.gateway_connection_id,
            )
        assert job.key.owner is not None
        target = self.registry.resolve((job.key.owner.gateway_id, job.key.owner.workspace_id))
        if target.connection_kind != "remote_gateway":
            return None
        return self.registry.remote_connection_for_target(target, connection_id=self.gateway_connection_id)

    def bind(self, job: SearchJob, *, explicit: bool) -> SearchJob:
        """首次显式选择整批核验。全部范围和续查只结算不可用的原分支。"""
        if job.scope_branch is not None and job.scope_branch.state != "registered":
            return job
        try:
            connection = self._connection(job)
        except LookupError as error:
            if explicit:
                raise SearchScopeError("owner_unavailable", str(error), status_code=404) from error
            return job
        return replace(job, registration_id=connection.registration_id) if connection else job

    async def wait_for_route(self, job: SearchJob, deadline: float) -> None:
        assert job.registration_id is not None
        try:
            connection = self._connection(job)
            if connection is None:
                raise LookupError("原 Gateway 连接已移除")
            await self.registry.wait_for_connection_read(
                connection.connection_id, registration_id=job.registration_id, deadline=deadline,
            )
        except RemoteGatewayUnavailable as error:
            if not job.allow_catalog_mirror or self.gateway_connection_id is not None:
                raise SearchBranchError("target_unavailable", str(error), retryable=True) from error
        except LookupError as error:
            raise SearchBranchError("route_invalidated", str(error), retryable=True) from error

    def check_registration(self, job: SearchJob) -> None:
        try:
            current = self._connection(job)
        except LookupError as error:
            raise SearchBranchError("owner_unavailable", str(error), retryable=True) from error
        if (current.registration_id if current else None) != job.registration_id or (current and not current.enabled):
            raise SearchBranchError("route_invalidated", "原 Gateway 连接登记已更换", retryable=True)

    async def query(self, job: SearchJob) -> SearchPage:
        self.check_registration(job)
        if job.key.diagnostics is not None:
            assert isinstance(job.request, GatewayDiagnosticLogQueryRequest)
            try:
                return SearchPage(await read_diagnostic_log_target(self.registry, job.request,
                    gateway_id=job.key.diagnostics.gateway_id, request_id=self.request_id,
                    gateway_connection_id=job.key.diagnostics.gateway_connection_id or self.gateway_connection_id,
                    max_bytes=job.max_bytes))
            except RuntimeLogQueryError as error:
                raise SearchBranchError(error.code, str(error), retryable=error.retryable, requery=error.requery, error_owner="runtime_log",
                                        reason=error.reason, http_status=error.http_status) from error
            except LookupError as error:
                raise SearchBranchError("owner_unavailable", str(error), retryable=True) from error
            except ValueError as error:
                raise SearchBranchError("owner_mismatch", str(error)) from error
            except httpx.HTTPStatusError as error:
                self._raise_owner_error(error.response.status_code, bytearray(error.response.content))
            except httpx.RequestError as error:
                raise self._network_error(error) from error
        assert job.key.owner is not None
        try:
            return SearchPage(await self._query_owner(job))
        except SearchBranchError as error:
            if error.code != "target_unavailable" or not job.allow_catalog_mirror or self.gateway_connection_id is not None:
                raise
            return await run_sync_shielded(self._query_mirror, job, error)

    def _query_mirror(self, job: SearchJob, unavailable: SearchBranchError) -> SearchPage:
        assert job.key.owner is not None
        if self.catalog_mirror is None:
            raise unavailable
        try:
            page, updated_at = self.catalog_mirror.search_mirror(
                job.key.owner, query=job.request.query, limit=job.request.limit,
                cursor=job.request.cursor, deadline_at=job.request.deadline_at,
            )
        except LookupError as error:
            raise SearchBranchError("target_unavailable", f"{unavailable}；{error}", retryable=True) from error
        except CatalogCursorError as error:
            raise SearchBranchError(error.code, str(error), requery=True,
                                    error_owner="session_catalog", reason=error.reason) from error
        except (ValueError, TypeError) as error:
            raise SearchBranchError("owner_rejected", str(error)) from error
        result = WorkspaceSearchResultDTO(
            provider_id="session-catalog", workspace_id=job.key.owner.workspace_id,
            category="catalog", operation="name", contract_version=1,
            state="limited" if page.cursor else "complete", limited_reason="result_limit" if page.cursor else None,
            catalog=page,
            diagnostics=(SearchDiagnosticDTO(
                severity="warning", code="stale_catalog_mirror", owner="gateway_catalog_mirror",
                message=f"目标不可达，本次使用已登记目录镜像，更新时间 {updated_at.isoformat()}；{unavailable}",
            ),),
        )
        # 镜像没有网络接收边界，在此限制完整领域页，不截断后推进原 cursor。
        if len(result.model_dump_json().encode()) > job.max_bytes:
            raise SearchBranchError("delivery_limit", "目录镜像页超过本次字节配额，请缩小页大小", retryable=True)
        return SearchPage(result, FederatedSearchSourceDTO(
            kind="gateway_catalog_mirror", updated_at=updated_at, stale=True, unavailable_reason=str(unavailable),
        ))

    async def _query_owner(self, job: SearchJob) -> WorkspaceSearchResultDTO:
        assert job.key.owner is not None and isinstance(job.request, WorkspaceSearchRequest)
        target_id = (job.key.owner.gateway_id, job.key.owner.workspace_id)
        target = self.registry.resolve(target_id)
        try:
            with self.registry.workspace_query_route(
                target, request_id=self.request_id, gateway_connection_id=self.gateway_connection_id,
            ) as route:
                return await route.read(lambda: self._read(job, route))
        except WorkspaceQueryRouteInvalidated as error:
            raise SearchBranchError("route_invalidated", str(error), retryable=True) from error
        except LookupError as error:
            raise SearchBranchError("target_unavailable", str(error), retryable=True) from error

    async def _read(self, job: SearchJob, route: WorkspaceQueryRoute) -> WorkspaceSearchResultDTO:
        assert job.key.owner is not None
        deadline = job.request.deadline_at
        assert deadline is not None
        remaining = bounded_seconds(SEARCH_MAX_SECONDS, deadline, utc_now=time())
        if remaining <= 0:
            raise SearchBranchError("deadline", "搜索总期限已到，分支未分发", retryable=True)
        try:
            async with self.client.stream(
                "POST", f"{route.base_url}/api/v1/search", headers=route.headers,
                json=job.request.model_dump(mode="json"), timeout=remaining,
            ) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(body) + len(chunk) > job.max_bytes:
                        raise SearchBranchError("delivery_limit", "领域响应超过本次字节配额，请缩小页大小后重试原页", retryable=True)
                    body.extend(chunk)
                if response.headers.get("X-Request-ID") != self.request_id:
                    raise SearchBranchError("invalid_response", "领域响应丢失本次 request_id")
                if response.status_code != 200:
                    self._raise_owner_error(response.status_code, body)
                envelope = APIResponse[WorkspaceSearchResultDTO].model_validate_json(body)
                if envelope.code != 0 or envelope.request_id != self.request_id or envelope.data is None:
                    raise SearchBranchError("invalid_response", "领域响应的 request_id 或数据不符")
                return envelope.data
        except httpx.RequestError as error:
            raise self._network_error(error) from error
        except ValidationError as error:
            detail = str(error.errors(include_input=False, include_url=False))[:MAX_SEARCH_ERROR_CHARS]
            message = report_failure(error, diagnostic_logger=logger, detail=(
                f"领域响应不符合公开合同: workspace_id={job.key.owner.workspace_id}, request_id={self.request_id}; {detail}"
            ))
            raise SearchBranchError("invalid_response", message) from error

    @staticmethod
    def _network_error(error: httpx.RequestError) -> SearchBranchError:
        if isinstance(error, httpx.TimeoutException):
            return SearchBranchError("deadline", f"领域查询超时: {type(error).__name__}: {error}", retryable=True,
                                     error_owner="search_transport", reason=type(error).__name__)
        return SearchBranchError("target_unavailable", f"领域请求失败: {error}", retryable=True,
                                 error_owner="search_transport", reason=type(error).__name__)

    @staticmethod
    def _raise_owner_error(status: int, body: bytearray) -> NoReturn:
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            payload = None
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if isinstance(detail, dict):
            code, message = detail.get("code"), detail.get("message")
        else:
            code, message = "owner_http_error", detail
        if not isinstance(code, str) or not isinstance(message, str):
            code, message = "owner_http_error", f"领域请求返回 HTTP {status}，响应没有合法错误详情"
        if len(message) > MAX_SEARCH_ERROR_CHARS:
            message = message[:MAX_SEARCH_ERROR_CHARS] + "…（详情超过搜索响应上限，请按 request_id 查看原诊断）"
        provider_id = detail.get("provider_id") if isinstance(detail, dict) and detail.get("owner") == "search_provider" else None
        owner = detail.get("owner") if isinstance(detail, dict) else None
        reason = detail.get("reason") if isinstance(detail, dict) else None
        requery = isinstance(detail, dict) and detail.get("requery") is True
        retryable = isinstance(detail, dict) and detail.get("retryable") is True
        raise SearchBranchError(code, message, retryable=retryable and not requery, requery=True if requery else None,
                                provider_id=provider_id if isinstance(provider_id, str) else None,
                                error_owner=owner if isinstance(owner, str) else None,
                                reason=reason if isinstance(reason, str) else None, http_status=status)
