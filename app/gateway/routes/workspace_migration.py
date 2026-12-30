"""用明确的源、目标路由转交会话数据迁移，不读写工作区存储。"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, TypeVar

import httpx
from backyard_plugin_sdk.http import get_request_id, verify_local_control_request
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import ValidationError

from app.gateway.auth import verify_gateway_token
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes._shared import get_registry
from app.gateway.server.workspace_proxy import _http_client
from app.protocol.gateway_http import (
    TARGET_GATEWAY_ID_HEADER,
    WORKSPACE_COPY_SOURCE_PATH,
)
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalSessionId, CanonicalWorkspaceId
from app.schemas.gateway.workspaces import (
    GatewayWorkspaceCopyConfirmation,
    GatewayWorkspaceCopyPreviewDTO,
    RunWorkspaceCopy,
    WorkspaceCopyRoute,
    WorkspaceCopyRoutes,
    WorkspaceCopySourceBinding,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.session_navigation.copy_scope import (
    SessionCopyScope,
    SessionCopySummary,
    WorkspaceCopyCapture,
    WorkspaceCopyStatus,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.gateway.registry import WorkspaceRouteLease, WorkspaceTarget

router = APIRouter(dependencies=[Depends(verify_gateway_token)])
WORKSPACE = "/api/gateway/workspaces/{workspace_id}"
CopyOperationId = Annotated[str, Path(pattern=r"^copy_[0-9a-f]{32}$")]
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class MigrationRoute:
    target: WorkspaceTarget
    url: str
    lease: WorkspaceRouteLease
    generation: str

    @property
    def proof(self) -> WorkspaceCopyRoute:
        return WorkspaceCopyRoute(workspace_id=self.target.workspace_id, generation=self.generation, revision=self.lease.revision)


class WorkspaceMigrationTransport:
    """对原生托管工作区的拷贝请求执行准入、代次校验和转发。"""

    def __init__(
        self, request: Request, registry: GatewayWorkspaceRegistry,
        request_id: str,
    ) -> None:
        self.registry = registry
        self.request = request
        self.client = _http_client(request)
        self.request_id = request_id
        self.headers = {
            "X-Request-ID": request_id, "X-Backyard-Gateway-Id": registry.gateway_id,
            "X-Local-Token": request.headers["X-Local-Token"],
        }

    def source_id(self, workspace_id: str, target_id: str) -> str:
        if workspace_id == target_id:
            raise HTTPException(400, "请选择两个不同的本机托管工作区")
        # 已提交的回执允许来源下线或移除后查询；显式的远程路由仍一律拒绝。
        gateway = self.request.headers.get(TARGET_GATEWAY_ID_HEADER)
        if (gateway is not None and gateway != self.registry.gateway_id
                or "X-Backyard-Gateway-Connection-Id" in self.request.headers
                or self.request.headers.get("X-Backyard-Workspace-Id", workspace_id) != workspace_id):
            raise HTTPException(400, "迁移只接受本机 Gateway 的明确工作区身份")
        return workspace_id

    @contextmanager
    def routes(self, *workspace_ids: str) -> Iterator[tuple[MigrationRoute, ...]]:
        with ExitStack() as stack:
            routes = []
            for workspace_id in workspace_ids:
                key = (self.registry.gateway_id, workspace_id)
                try:
                    target = self.registry.resolve(key)
                except LookupError as error:
                    raise HTTPException(404, str(error)) from error
                if target.connection_kind != "local" or not target.managed:
                    raise HTTPException(400, "只可在本机托管工作区之间复制会话数据")
                try:
                    url = self.registry.resolve_service_url(key, "workspace_api")
                    owner = self.registry.backend_owner(key)
                    if owner is None:
                        raise LookupError("工作区没有已启动的托管 Backend")
                    lease = self.registry.acquire_route_reference(key, streaming=False)
                except (LookupError, RuntimeError) as error:
                    raise HTTPException(409, str(error)) from error
                stack.callback(self.registry.release_route_reference, lease, streaming=False)
                routes.append(MigrationRoute(target, url, lease, owner.contract.generation))
            if len(routes) == 2 and routes[0].target.root_path == routes[1].target.root_path:
                raise HTTPException(400, "源和目标不能共用物理根")
            yield tuple(routes)

    def check_routes(self, routes: tuple[MigrationRoute, ...], generations: tuple[str, ...]) -> None:
        for route, generation in zip(routes, generations, strict=True):
            try:
                if route.lease.invalidated.is_set() or route.generation != generation:
                    raise LookupError("工作区代次或路由已变化")
                key = route.target.key
                owner = self.registry.backend_owner(key)
                if owner is None or owner.contract.generation != generation or self.registry.resolve_service_url(key, "workspace_api") != route.url:
                    raise LookupError("工作区 owner 已变化")
            except (LookupError, RuntimeError) as error:
                raise HTTPException(409, "工作区运行路由已变化；请确认后重试同一迁移批次") from error

    @contextmanager
    def bound_routes(self, binding: WorkspaceCopyRoutes) -> Iterator[tuple[MigrationRoute, ...]]:
        source_id = self.source_id(binding.source.workspace_id, binding.target.workspace_id)
        with self.routes(source_id, binding.target.workspace_id) as routes:
            if (routes[0].proof, routes[1].proof) != (binding.source, binding.target):
                raise HTTPException(409, "工作区路由已变化；请重试同一迁移批次")
            yield routes
            self.check_routes(routes, (binding.source.generation, binding.target.generation))

    async def call(
        self, route: MigrationRoute, method: str, path: str, model: type[T], *,
        payload: dict | None = None, query: dict | None = None, wait_for_batch: bool = False,
    ) -> T:
        url = f"{route.url}/api/internal/workspaces/{route.target.workspace_id}/session-catalog{path}"
        try:
            response = await self.client.request(
                method, url, headers=self.headers, json=payload, params=query,
                timeout=httpx.Timeout(**{**self.client.timeout.as_dict(), "read": None}) if wait_for_batch else self.client.timeout,
            )
        except httpx.RequestError as error:
            raise HTTPException(502, "无法确认工作区执行结果；可使用原批次重试") from error
        if response.headers.get("X-Request-ID") != self.request_id:
            raise HTTPException(502, "工作区迁移响应的 request_id 不一致")
        if response.is_error:
            try:
                failure = response.json()
                detail = failure.get("detail") or failure.get("message")
            except ValueError:
                detail = None
            raise HTTPException(response.status_code, detail or "工作区迁移请求失败")
        try:
            result = APIResponse[model].model_validate_json(response.content)
        except ValidationError as error:
            raise HTTPException(502, "工作区迁移响应不符合协议") from error
        if result.request_id != self.request_id or result.data is None:
            raise HTTPException(502, "工作区迁移响应缺少本次请求的数据")
        return result.data


def get_transport(
    request: Request,
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> WorkspaceMigrationTransport:
    return WorkspaceMigrationTransport(request, registry, request_id)


CopyTransport = Annotated[WorkspaceMigrationTransport, Depends(get_transport)]


@router.get(WORKSPACE + "/migration-preview", response_model=APIResponse[GatewayWorkspaceCopyPreviewDTO])
@http_operation("gateway", "read")
async def preview_workspace_session_copy(
    workspace_id: CanonicalWorkspaceId, target_workspace_id: CanonicalWorkspaceId,
    transport: CopyTransport,
) -> APIResponse[GatewayWorkspaceCopyPreviewDTO]:
    source_id = transport.source_id(workspace_id, target_workspace_id)
    with transport.routes(source_id, target_workspace_id) as routes:
        source, target = routes
        summary = await transport.call(source, "GET", "/copy-preview", SessionCopySummary)
        if summary.workspace_id != source_id:
            raise HTTPException(502, "复制预览不属于所选来源工作区")
        transport.check_routes(routes, (source.generation, target.generation))
    return APIResponse(data=GatewayWorkspaceCopyPreviewDTO(
        source_workspace_id=source_id, target_workspace_id=target_workspace_id,
        source_catalog_revision=summary.catalog_revision,
        source_backend_generation=source.generation, target_backend_generation=target.generation,
        **summary.model_dump(include={"session_count", "archived_session_count", "unavailable_session_count", "folder_count"}),
    ), request_id=transport.request_id)


@router.get(WORKSPACE + "/migrations/{operation_id}", response_model=APIResponse[WorkspaceCopyStatus])
@http_operation("gateway", "read")
async def get_workspace_session_copy(
    workspace_id: CanonicalWorkspaceId, target_workspace_id: CanonicalWorkspaceId,
    operation_id: CopyOperationId, transport: CopyTransport,
) -> APIResponse[WorkspaceCopyStatus]:
    source_id = transport.source_id(workspace_id, target_workspace_id)
    with transport.routes(target_workspace_id) as (target,):
        status = await transport.call(target, "GET", f"/copies/{operation_id}", WorkspaceCopyStatus,
                                      query={"source_workspace_id": source_id})
    return APIResponse(data=status, request_id=transport.request_id)


@router.delete(WORKSPACE + "/migrations/{operation_id}", response_model=APIResponse[WorkspaceCopyStatus])
@http_operation("gateway", "write")
async def cancel_workspace_session_copy(
    workspace_id: CanonicalWorkspaceId, target_workspace_id: CanonicalWorkspaceId,
    operation_id: CopyOperationId, transport: CopyTransport,
) -> APIResponse[WorkspaceCopyStatus]:
    source_id = transport.source_id(workspace_id, target_workspace_id)
    with transport.routes(target_workspace_id) as (target,):
        status = await transport.call(target, "DELETE", f"/copies/{operation_id}", WorkspaceCopyStatus,
                                      query={"source_workspace_id": source_id, "expected_backend_generation": target.generation})
    return APIResponse(data=status, request_id=transport.request_id)


@router.put(WORKSPACE + "/migrations/{operation_id}", response_model=APIResponse[WorkspaceCopyStatus])
@http_operation("gateway", "write")
async def run_workspace_session_copy(
    workspace_id: CanonicalWorkspaceId, target_workspace_id: CanonicalWorkspaceId,
    operation_id: CopyOperationId, transport: CopyTransport,
    confirmation: GatewayWorkspaceCopyConfirmation | None = None,
) -> APIResponse[WorkspaceCopyStatus]:
    source_id = transport.source_id(workspace_id, target_workspace_id)
    with transport.routes(target_workspace_id) as (target,):
        command = RunWorkspaceCopy(source_workspace_id=source_id, target=target.proof, confirmation=confirmation)
        status = await transport.call(target, "PUT", f"/copies/{operation_id}", WorkspaceCopyStatus,
                                      payload=command.model_dump(mode="json"), wait_for_batch=True)
    return APIResponse(data=status, request_id=transport.request_id)


@router.post(WORKSPACE_COPY_SOURCE_PATH + "/bind", include_in_schema=False, dependencies=[Depends(verify_local_control_request)])
@http_operation("local", "write")
async def bind_workspace_copy_source(
    command: RunWorkspaceCopy, transport: CopyTransport,
) -> APIResponse[WorkspaceCopySourceBinding]:
    source_id = transport.source_id(command.source_workspace_id, command.target.workspace_id)
    with transport.routes(source_id, command.target.workspace_id) as routes:
        source, target = routes
        if target.proof != command.target:
            raise HTTPException(409, "目标工作区路由已变化；请重试同一迁移批次")
        confirmation = command.confirmation
        scope = None
        if confirmation is not None:
            transport.check_routes(routes, (confirmation.source_backend_generation, confirmation.target_backend_generation))
            scope = await transport.call(source, "GET", "/copy-scope", SessionCopyScope,
                                         query={"expected_catalog_revision": confirmation.source_catalog_revision})
            if (scope.workspace_id, scope.catalog_revision) != (source_id, confirmation.source_catalog_revision):
                raise HTTPException(502, "冻结范围与确认的来源工作区或目录版本不一致")
        transport.check_routes(routes, (source.generation, target.generation))
        binding = WorkspaceCopySourceBinding(
            routes=WorkspaceCopyRoutes(source=source.proof, target=target.proof), source_name=source.target.name, scope=scope,
        )
    return APIResponse(data=binding, request_id=transport.request_id)


@router.post(WORKSPACE_COPY_SOURCE_PATH + "/check", include_in_schema=False, dependencies=[Depends(verify_local_control_request)])
@http_operation("local", "read")
async def check_workspace_copy_source(
    binding: WorkspaceCopyRoutes, transport: CopyTransport,
) -> APIResponse[bool]:
    with transport.bound_routes(binding):
        return APIResponse(data=True, request_id=transport.request_id)


@router.post(WORKSPACE_COPY_SOURCE_PATH + "/capture/{session_id}", include_in_schema=False, dependencies=[Depends(verify_local_control_request)])
@http_operation("local", "write")
async def capture_workspace_copy_source(
    session_id: CanonicalSessionId, expected_node_revision: Annotated[int, Query(ge=1)],
    binding: WorkspaceCopyRoutes, transport: CopyTransport,
) -> APIResponse[WorkspaceCopyCapture]:
    with transport.bound_routes(binding) as (source, _target):
        capture = await transport.call(
            source, "GET", f"/copy-source/{session_id}", WorkspaceCopyCapture,
            query={"expected_node_revision": expected_node_revision},
        )
    return APIResponse(data=capture, request_id=transport.request_id)
