"""用明确的源、目标路由转交会话数据迁移，不读写工作区存储。"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, TypeVar

import httpx
from boxteam_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import ValidationError

from app.core.gateway_credentials import get_gateway_local_token
from app.gateway.auth import verify_gateway_token
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes._shared import get_registry
from app.gateway.server.workspace_proxy import _http_client
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.schemas.canonical_params import CanonicalWorkspaceId
from app.schemas.gateway.workspaces import (
    GatewayWorkspaceCopyConfirmation,
    GatewayWorkspaceCopyPreviewDTO,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.session_navigation.copy_scope import (
    BeginWorkspaceCopy,
    SessionCopyScope,
    WorkspaceCopyCapture,
    WorkspaceCopyContinuation,
    WorkspaceCopyFailure,
    WorkspaceCopyNodeRequest,
    WorkspaceCopyStatus,
    WorkspaceCopyStep,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.gateway.registry import WorkspaceRouteLease, WorkspaceTarget

router = APIRouter(prefix="/api/gateway/workspaces/{workspace_id}", dependencies=[Depends(verify_gateway_token)])
CopyOperationId = Annotated[str, Path(pattern=r"^copy_[0-9a-f]{32}$")]
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class MigrationRoute:
    target: WorkspaceTarget
    url: str
    lease: WorkspaceRouteLease
    generation: str


class WorkspaceMigrationTransport:
    """按步骤重新准入二端；既不持全组锁，也不为人工重试占住路由。"""

    def __init__(
        self, request: Request, registry: GatewayWorkspaceRegistry,
        request_id: str,
    ) -> None:
        self.registry = registry
        self.request = request
        self.client = _http_client(request)
        self.request_id = request_id
        self.headers = {
            "X-Request-ID": request_id, "X-BoxTeam-Gateway-Id": registry.gateway_id,
            "X-Local-Token": get_gateway_local_token(),
        }

    def source_id(self, workspace_id: str, target_id: str) -> str:
        if workspace_id == target_id:
            raise HTTPException(400, "请选择两个不同的本机托管工作区")
        # 已提交的回执允许来源下线或移除后查询；显式的远程路由仍一律拒绝。
        gateway = self.request.headers.get(TARGET_GATEWAY_ID_HEADER)
        if (gateway is not None and gateway != self.registry.gateway_id
                or self.request.headers.get("X-BoxTeam-Workspace-Id", workspace_id) != workspace_id):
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

    async def call(
        self, route: MigrationRoute, method: str, path: str, model: type[T], *,
        payload: dict | None = None, query: dict | None = None,
    ) -> T:
        url = f"{route.url}/api/internal/workspaces/{route.target.workspace_id}/session-catalog{path}"
        try:
            response = await self.client.request(
                method, url, headers=self.headers, json=payload, params=query,
                timeout=300 if path.endswith("/step/advance") else self.client.timeout,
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

    async def read_scope(self, route: MigrationRoute, revision: int | None = None) -> SessionCopyScope:
        scope = await self.call(route, "GET", "/copy-scope", SessionCopyScope,
                                query={"expected_catalog_revision": revision} if revision is not None else None)
        if scope.workspace_id != route.target.workspace_id:
            raise HTTPException(502, "会话目录不属于所选来源工作区")
        return scope

    async def status(self, route: MigrationRoute, path: str, source_id: str) -> WorkspaceCopyStatus:
        status = await self.call(route, "GET", path, WorkspaceCopyStatus)
        return self.check_status(route, path, source_id, status)

    def check_status(self, route: MigrationRoute, path: str, source_id: str, status: WorkspaceCopyStatus) -> WorkspaceCopyStatus:
        if (status.source_workspace_id, status.target_workspace_id, status.operation_id) != (
            source_id, route.target.workspace_id, path.rsplit("/", 1)[-1],
        ):
            raise HTTPException(409, "迁移批次与源或目标工作区不匹配")
        return status


def get_transport(
    request: Request,
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> WorkspaceMigrationTransport:
    return WorkspaceMigrationTransport(request, registry, request_id)


CopyTransport = Annotated[WorkspaceMigrationTransport, Depends(get_transport)]


@router.get("/migration-preview", response_model=APIResponse[GatewayWorkspaceCopyPreviewDTO])
async def preview_workspace_session_copy(
    workspace_id: CanonicalWorkspaceId, target_workspace_id: CanonicalWorkspaceId,
    transport: CopyTransport,
) -> APIResponse[GatewayWorkspaceCopyPreviewDTO]:
    source_id = transport.source_id(workspace_id, target_workspace_id)
    with transport.routes(source_id, target_workspace_id) as routes:
        scope = await transport.read_scope(routes[0])
        generations = tuple(route.generation for route in routes)
        transport.check_routes(routes, generations)
    sessions = [node for node in scope.nodes if node.kind == "session"]
    return APIResponse(data=GatewayWorkspaceCopyPreviewDTO(
        source_workspace_id=source_id, target_workspace_id=target_workspace_id,
        source_catalog_revision=scope.catalog_revision,
        source_backend_generation=generations[0], target_backend_generation=generations[1],
        session_count=len(sessions), archived_session_count=sum(node.archived_at is not None for node in sessions),
        unavailable_session_count=len(scope.unavailable_session_ids), folder_count=len(scope.nodes) - len(sessions),
    ), request_id=transport.request_id)


@router.get("/migrations/{operation_id}", response_model=APIResponse[WorkspaceCopyStatus])
async def get_workspace_session_copy(
    workspace_id: CanonicalWorkspaceId, target_workspace_id: CanonicalWorkspaceId,
    operation_id: CopyOperationId, transport: CopyTransport,
) -> APIResponse[WorkspaceCopyStatus]:
    source_id = transport.source_id(workspace_id, target_workspace_id)
    with transport.routes(target_workspace_id) as (target,):
        status = await transport.status(target, f"/copies/{operation_id}", source_id)
    return APIResponse(data=status, request_id=transport.request_id)


@router.delete("/migrations/{operation_id}", response_model=APIResponse[WorkspaceCopyStatus])
async def cancel_workspace_session_copy(
    workspace_id: CanonicalWorkspaceId, target_workspace_id: CanonicalWorkspaceId,
    operation_id: CopyOperationId, transport: CopyTransport,
) -> APIResponse[WorkspaceCopyStatus]:
    source_id = transport.source_id(workspace_id, target_workspace_id)
    path = f"/copies/{operation_id}"
    with transport.routes(target_workspace_id) as routes:
        (target,) = routes
        await transport.status(target, path, source_id)
        transport.check_routes(routes, (target.generation,))
        status = await transport.call(target, "DELETE", path, WorkspaceCopyStatus)
    return APIResponse(data=status, request_id=transport.request_id)


@router.put("/migrations/{operation_id}", response_model=APIResponse[WorkspaceCopyStatus])
async def run_workspace_session_copy(
    workspace_id: CanonicalWorkspaceId, target_workspace_id: CanonicalWorkspaceId,
    operation_id: CopyOperationId, transport: CopyTransport,
    confirmation: GatewayWorkspaceCopyConfirmation | None = None,
) -> APIResponse[WorkspaceCopyStatus]:
    source_id = transport.source_id(workspace_id, target_workspace_id)
    path = f"/copies/{operation_id}"
    with transport.routes(target_workspace_id) as (target,):
        try:
            continuation = await transport.call(target, "GET", path + "/continuation", WorkspaceCopyContinuation)
        except HTTPException as error:
            if error.status_code != 404:
                raise
            continuation = None
        if continuation is not None:
            status = transport.check_status(target, path, source_id, continuation.status)
            if confirmation is not None and status.source_catalog_revision != confirmation.source_catalog_revision:
                raise HTTPException(409, "同一迁移批次不能改变已确认的来源范围")
            if not continuation.pending_nodes:
                return APIResponse(data=status, request_id=transport.request_id)

    with transport.routes(source_id, target_workspace_id) as routes:
        source, target = routes
        generations = (source.generation, target.generation)
        if continuation is None:
            if confirmation is None:
                raise HTTPException(409, "首次迁移前需要确认来源范围")
            transport.check_routes(routes, (
                confirmation.source_backend_generation, confirmation.target_backend_generation,
            ))
            scope = await transport.read_scope(source, confirmation.source_catalog_revision)
            transport.check_routes(routes, generations)
            continuation = await transport.call(target, "PUT", path, WorkspaceCopyContinuation, payload=BeginWorkspaceCopy(
                source=scope, folder_name=f"{source.target.name[:480]} · 导入的会话",
            ).model_dump(mode="json"))
            transport.check_status(target, path, source_id, continuation.status)
    for node_id in continuation.pending_nodes:
        with transport.routes(source_id, target_workspace_id) as routes:
            source, target = routes
            transport.check_routes(routes, generations)
            input_data = WorkspaceCopyNodeRequest(source_node_id=node_id)
            step = await transport.call(target, "POST", path + "/step/advance", WorkspaceCopyStep,
                                        payload=input_data.model_dump(mode="json"))
            if step.action == "capture":
                capture = await transport.call(source, "GET", f"/copy-source/{node_id}", WorkspaceCopyCapture,
                                               query={"expected_node_revision": step.source_revision})
                transport.check_routes(routes, generations)
                if isinstance(capture.result, WorkspaceCopyFailure):
                    if capture.result.source_node_id != node_id:
                        raise HTTPException(502, "来源会话失败回执归属不一致")
                    await transport.call(target, "POST", path + "/failure", bool, payload=capture.result.model_dump(mode="json"))
                    continue
                input_data.plan = capture.result
                step = await transport.call(target, "POST", path + "/step/advance", WorkspaceCopyStep,
                                            payload=input_data.model_dump(mode="json"))
            if step.action == "publish":
                transport.check_routes(routes, generations)
                step = await transport.call(target, "POST", path + "/step/publish", WorkspaceCopyStep,
                                            payload={"source_node_id": node_id})
            if step.action == "cancelled":
                break
            if step.action != "done":
                raise HTTPException(502, "目标会话复制步骤未结算")
    with transport.routes(target_workspace_id) as (target,):
        status = await transport.status(target, path, source_id)
    return APIResponse(data=status, request_id=transport.request_id)
