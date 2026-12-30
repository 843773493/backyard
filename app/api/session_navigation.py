from __future__ import annotations

import os
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Annotated

from backyard_plugin_sdk.http import (
    get_request_id,
    verify_local_control_request,
    verify_runtime_control_token,
)
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import FiniteFloat, ValidationError

from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.session_context import (
    WorkspaceCopySourceProtocol,
    WorkspaceCopyTransportError,
    WorkspaceSessionContextAccessError,
)
from app.api.deps import (
    get_job_service,
    get_rollout_checkpoint_saver,
    get_session_catalog_service,
    get_session_context_fork_service,
    get_session_service,
    get_workspace_copy_source,
    get_workspace_search_service,
    verify_local_token,
)
from app.api.errors import (
    client_error_message,
    not_found_http_error,
    state_conflict_http_error,
)
from app.core.exceptions import NotFoundError
from app.core.execution_identity import (
    require_current_gateway_id,
    require_current_navigation_actor,
)
from app.core.failures import report_failure
from app.core.search_deadline import (
    SEARCH_DEADLINE_HEADER,
)
from app.core.session_catalog_store.workspace_copy import WorkspaceCopyConflict
from app.core.session_control_thread_catalog.search import (
    ThreadCatalogRevisionChangedError,
)
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalSessionId, CanonicalWorkspaceId
from app.schemas.gateway.workspaces import RunWorkspaceCopy
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.search import WorkspaceSearchRequest
from app.schemas.internal_v2.session_navigation import (
    SessionCatalogBreadcrumbDTO,
    SessionCatalogExportDTO,
    SessionCatalogPageDTO,
    SessionCatalogSearchResultsDTO,
    SessionCatalogSyncDTO,
    SessionCatalogVersionDTO,
)
from app.schemas.internal_v2.session_navigation.copy_scope import (
    SessionCopyCapturePlan,
    SessionCopyScope,
    SessionCopySummary,
    WorkspaceCopyCapture,
    WorkspaceCopyFailure,
    WorkspaceCopyProgress,
    WorkspaceCopyStatus,
)
from app.schemas.internal_v2.session_navigation.models import SessionCatalogDiscoveryDTO
from app.schemas.internal_v2.session_navigation.operations import (
    NavigationEventsPageDTO,
    NavigationMutationEnqueueRequest,
    NavigationMutationEnqueueResultDTO,
    NavigationMutationStatusPageDTO,
    NavigationSnapshotDTO,
)
from app.schemas.internal_v2.session_navigation.thread_search import (
    SessionThreadSearchResultsDTO,
)
from app.schemas.internal_v2.sse import event_responses
from app.services.business.search.service import WorkspaceSearchService
from app.services.business.session_context_fork_service import SessionContextForkService
from app.services.business.session_navigation.catalog_query import CatalogCursorError
from app.services.business.session_navigation.copy_source import (
    SessionCopySourceBusy,
    read_session_copy_plan,
)
from app.services.business.session_navigation.copy_target import (
    WorkspaceSessionCopyOwner,
)
from app.services.business.session_navigation.operations_service import (
    NavigationAuthScope,
)
from app.services.business.session_navigation.queue_store import (
    NavigationBackpressureError,
    NavigationMutationConflictError,
    NavigationQueueOwnerError,
)
from app.services.business.session_navigation.read_service import (
    SessionCopyScopeChangedError,
)
from app.services.business.session_navigation.service import SessionCatalogService
from app.services.business.session_navigation.thread_search import (
    ThreadSearchCursorError,
)
from app.services.business.session_service import SessionService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)

router = APIRouter(tags=["session-navigation"])


@router.get("/session-threads/search", response_model=APIResponse[SessionThreadSearchResultsDTO])
@http_operation("workspace", "read")
async def search_workspace_threads(
    query: Annotated[str, Query(min_length=1, max_length=512)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[WorkspaceSearchService, Depends(get_workspace_search_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(max_length=4096)] = None,
    deadline_at: Annotated[FiniteFloat | None, Header(alias=SEARCH_DEADLINE_HEADER)] = None,
):
    try:
        page = await service.search(
            WorkspaceSearchRequest(workspace_id=service.workspace_id, category="thread",
                                   query=query, limit=limit, cursor=cursor, deadline_at=deadline_at),
            gateway_id=require_current_gateway_id("Thread 名称查询"),
        )
        result = page.threads
        assert result is not None
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except (ThreadSearchCursorError, ThreadCatalogRevisionChangedError) as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except (ValueError, RuntimeError, TimeoutError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


def _navigation_scope(service: SessionCatalogService) -> NavigationAuthScope:
    """构造导航 operation scope：Gateway/actor 来自已认证代理上下文。"""
    return NavigationAuthScope(
        gateway_id=require_current_gateway_id("Session catalog navigation operation"),
        workspace_id=service.workspace_id,
        actor=require_current_navigation_actor("Session catalog navigation operation"),
    )


@router.post(
    "/session-catalog/operations:enqueue",
    status_code=202,
    response_model=APIResponse[NavigationMutationEnqueueResultDTO],
)
@http_operation("workspace", "write")
async def enqueue_session_catalog_operations(
    payload: NavigationMutationEnqueueRequest,
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    service: SessionCatalogService = Depends(get_session_catalog_service),
):
    """typed 导航 operation 批量入队：202 只表示 durable acceptance。"""
    try:
        result = await service.submit_operation_batch(payload, _navigation_scope(service))
    except NavigationBackpressureError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except NavigationQueueOwnerError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except NavigationMutationConflictError as error:
        raise state_conflict_http_error(error) from error
    except ValidationError:
        raise
    except (KeyError, ValueError, TypeError) as error:
        raise HTTPException(status_code=400, detail=client_error_message(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/session-catalog/operations",
    response_model=APIResponse[NavigationMutationStatusPageDTO],
)
@http_operation("workspace", "read")
async def get_session_catalog_operation_status(
    operation_id: list[str] = Query(min_length=1),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    service: SessionCatalogService = Depends(get_session_catalog_service),
):
    """按精确 operation ID 返回 durable 状态；未知 ID 显式回报。"""
    try:
        result = service.operation_status(operation_id, _navigation_scope(service))
    except NavigationQueueOwnerError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ValidationError:
        raise
    except (KeyError, ValueError, TypeError) as error:
        raise HTTPException(status_code=400, detail=report_failure(error, detail=client_error_message(error))) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/session-catalog/snapshot",
    response_model=APIResponse[NavigationSnapshotDTO],
)
@http_operation("workspace", "read")
async def get_session_catalog_snapshot(
    minimum_catalog_revision: Annotated[int, Query(ge=0)] = 0,
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    service: SessionCatalogService = Depends(get_session_catalog_service),
):
    """revision-pinned catalog snapshot：同一只读事务返回 revision 与事件水位。"""
    try:
        result = service.navigation_snapshot(minimum_catalog_revision=minimum_catalog_revision)
    except NavigationQueueOwnerError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except RuntimeError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/session-catalog/navigation-events",
    response_model=APIResponse[NavigationEventsPageDTO],
)
@http_operation("workspace", "read")
async def list_session_catalog_navigation_events(
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
    cursor: str | None = None,
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    service: SessionCatalogService = Depends(get_session_catalog_service),
):
    """独立 navigation channel 的终态事件页（cursor 可恢复）。"""
    try:
        if cursor is not None:
            after, _watermark = service.decode_navigation_events_cursor(cursor)
        result = service.navigation_events(after=after, limit=limit)
    except NavigationQueueOwnerError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ValidationError:
        raise
    except (ValueError, TypeError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


def _catalog_sync(service: SessionCatalogService) -> SessionCatalogSyncDTO:
    return SessionCatalogSyncDTO(
        gateway_id=require_current_gateway_id("Session catalog read"), workspace_id=service.workspace_id,
        source="authoritative", stale=False, authoritative_confirmed_at=datetime.now(UTC),
    )


@router.get("/session-catalog/archived", response_model=APIResponse[SessionCatalogPageDTO])
@http_operation("workspace", "read")
async def list_archived_sessions(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[SessionCatalogService, Depends(get_session_catalog_service)],
    query: Annotated[str, Query(max_length=512)] = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 40,
    cursor: Annotated[str | None, Query(max_length=4096)] = None,
):
    try:
        result = await service.list_archived(query=query, limit=limit, cursor=cursor)
    except CatalogCursorError as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    return APIResponse(data=result, request_id=request_id)


workspace_copy_router = APIRouter(
    include_in_schema=False,
    dependencies=[Depends(verify_local_control_request), Depends(verify_runtime_control_token)],
)


@workspace_copy_router.get("/session-catalog/copy-preview", response_model=APIResponse[SessionCopySummary])
@http_operation("local", "read")
async def preview_session_copy_scope(
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[SessionCatalogService, Depends(get_session_catalog_service)],
) -> APIResponse[SessionCopySummary]:
    return APIResponse(data=await service.preview_copy_scope(), request_id=request_id)


@workspace_copy_router.get("/session-catalog/copy-scope", response_model=APIResponse[SessionCopyScope])
@http_operation("local", "read")
async def read_session_copy_scope(
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[SessionCatalogService, Depends(get_session_catalog_service)],
    expected_catalog_revision: Annotated[int, Query(ge=0)],
) -> APIResponse[SessionCopyScope]:
    try:
        scope = await service.freeze_copy_scope(expected_catalog_revision=expected_catalog_revision)
    except SessionCopyScopeChangedError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=scope, request_id=request_id)


@workspace_copy_router.get("/session-catalog/copy-source/{session_id}", response_model=APIResponse[WorkspaceCopyCapture])
@http_operation("local", "read")
async def read_session_capture_plan(
    session_id: CanonicalSessionId,
    expected_node_revision: Annotated[int, Query(ge=1)],
    request_id: Annotated[str, Depends(get_request_id)],
    sessions: Annotated[SessionService, Depends(get_session_service)],
    jobs: Annotated[JobServiceProtocol, Depends(get_job_service)],
    checkpoint: Annotated[RolloutCheckpointSaver, Depends(get_rollout_checkpoint_saver)],
) -> APIResponse[WorkspaceCopyCapture]:
    outcome: SessionCopyCapturePlan | WorkspaceCopyFailure
    try:
        outcome = await read_session_copy_plan(
            sessions, jobs, checkpoint.forks.source, session_id=session_id, expected_node_revision=expected_node_revision,
        )
    except (KeyError, NotFoundError, SessionCopySourceBusy, ValueError) as error:
        outcome = WorkspaceCopyFailure(source_node_id=session_id, message=(str(error) or "无法捕获来源会话")[:2000],
                                       retryable=isinstance(error, SessionCopySourceBusy))
    return APIResponse(data=WorkspaceCopyCapture(result=outcome), request_id=request_id)


CopyService = Annotated[SessionContextForkService, Depends(get_session_context_fork_service)]
CopyTraceId = Annotated[str, Depends(get_request_id)]


@workspace_copy_router.put("/session-catalog/copies/{operation_id}", response_model=APIResponse[WorkspaceCopyStatus])
@http_operation("local", "write")
async def run_workspace_copy(
    workspace_id: CanonicalWorkspaceId, operation_id: str, payload: RunWorkspaceCopy, service: CopyService,
    source: Annotated[WorkspaceCopySourceProtocol, Depends(get_workspace_copy_source)], request_id: CopyTraceId,
):
    if (payload.target.workspace_id != workspace_id
            or payload.target.generation != os.environ.get("BACKYARD_BACKEND_GENERATION")):
        raise HTTPException(409, detail="目标 Backend 与迁移命令绑定不一致")
    try:
        status = await service.workspace_copy.run(operation_id, payload, source, delivery_request_id=request_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except WorkspaceCopyConflict as error:
        raise HTTPException(409, detail={"code": error.code, "message": str(error)}) from error
    except WorkspaceCopyTransportError as error:
        raise HTTPException(error.status_code, detail=error.detail) from error
    except WorkspaceSessionContextAccessError as error:
        # 传输结果未知时保留原捕获身份，避免重抓变化后的历史。
        if not error.owner_rejected:
            raise HTTPException(502, detail=str(error)) from error
        raise state_conflict_http_error(error) from error
    except ValueError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=status, request_id=request_id)


@workspace_copy_router.get("/session-catalog/copies/{operation_id}", response_model=APIResponse[WorkspaceCopyStatus])
@http_operation("local", "read")
async def get_workspace_copy(operation_id: str, source_workspace_id: CanonicalWorkspaceId, service: CopyService, request_id: CopyTraceId):
    try:
        status = await service.workspace_copy.status(operation_id, source_workspace_id=source_workspace_id)
    except KeyError as error:
        raise not_found_http_error(error) from error
    except WorkspaceCopyConflict as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=status, request_id=request_id)


@workspace_copy_router.delete("/session-catalog/copies/{operation_id}", response_model=APIResponse[WorkspaceCopyStatus])
@http_operation("local", "write")
async def cancel_workspace_copy(
    operation_id: str, source_workspace_id: CanonicalWorkspaceId, expected_backend_generation: str,
    service: CopyService, request_id: CopyTraceId,
):
    if expected_backend_generation != os.environ.get("BACKYARD_BACKEND_GENERATION"):
        raise HTTPException(409, detail="目标 Backend 与取消请求绑定不一致")
    try:
        status = await service.workspace_copy.cancel(operation_id, source_workspace_id=source_workspace_id)
    except KeyError as error:
        raise not_found_http_error(error) from error
    except WorkspaceCopyConflict as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=status, request_id=request_id)


@router.get("/session-catalog/version", response_model=APIResponse[SessionCatalogVersionDTO])
@http_operation("workspace", "read")
async def get_session_catalog_version(
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[SessionCatalogService, Depends(get_session_catalog_service)],
    after_catalog_revision: Annotated[int | None, Query(ge=0)] = None,
):
    result = service.version()
    if after_catalog_revision is not None:
        await service.add_navigation_delta(result, after_catalog_revision)
    return APIResponse(data=result, request_id=request_id)


catalog_discovery_router = APIRouter(
    include_in_schema=False, dependencies=[Depends(verify_local_token)],
)


@catalog_discovery_router.get("/session-catalog/discovery/{session_id}")
@http_operation("local", "read")
async def discover_session_catalog_entry(
    session_id: CanonicalSessionId,
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[SessionCatalogService, Depends(get_session_catalog_service)],
) -> APIResponse[SessionCatalogDiscoveryDTO]:
    return APIResponse(data=SessionCatalogDiscoveryDTO(
        workspace_id=service.workspace_id,
        session_id=session_id,
        main_thread_id=await service.discover_main_thread(session_id),
    ), request_id=request_id)


@router.get(
    "/session-catalog/children",
    response_model=APIResponse[SessionCatalogPageDTO],
)
@http_operation("workspace", "read")
async def list_session_catalog_children(
    parent_node_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    cursor: str | None = None,
    minimum_catalog_revision: Annotated[int, Query(ge=0)] = 0,
    request_id: str = Depends(get_request_id),
    service: SessionCatalogService = Depends(get_session_catalog_service),
):
    try:
        result = await service.list_children(
            parent_node_id=parent_node_id,
            limit=limit,
            cursor=cursor,
            minimum_catalog_revision=minimum_catalog_revision,
        )
    except KeyError as error:
        raise not_found_http_error(error) from error
    except CatalogCursorError as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except ValidationError:
        raise
    except (TypeError, ValueError, RuntimeError) as error:
        raise state_conflict_http_error(error) from error
    result.sync = _catalog_sync(service)
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/session-catalog/roots",
    response_model=APIResponse[SessionCatalogPageDTO],
)
@http_operation("workspace", "read")
async def list_session_catalog_roots(
    limit: int = Query(default=100, ge=1, le=500),
    cursor: str | None = None,
    minimum_catalog_revision: Annotated[int, Query(ge=0)] = 0,
    request_id: str = Depends(get_request_id),
    service: SessionCatalogService = Depends(get_session_catalog_service),
):
    try:
        result = await service.list_children(
            parent_node_id=None,
            limit=limit,
            cursor=cursor,
            minimum_catalog_revision=minimum_catalog_revision,
        )
    except CatalogCursorError as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except ValidationError:
        raise
    except (TypeError, ValueError, RuntimeError) as error:
        raise state_conflict_http_error(error) from error
    result.sync = _catalog_sync(service)
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/session-catalog/refresh",
    response_model=APIResponse[SessionCatalogPageDTO],
)
@http_operation("workspace", "read", reread=True)
async def refresh_session_catalog(
    _: str = Depends(verify_local_token),
    minimum_catalog_revision: Annotated[int, Query(ge=0)] = 0,
    request_id: str = Depends(get_request_id),
    service: SessionCatalogService = Depends(get_session_catalog_service),
):
    try:
        result = await service.refresh(minimum_catalog_revision=minimum_catalog_revision)
    except RuntimeError as error:
        raise state_conflict_http_error(error) from error
    result.sync = _catalog_sync(service)
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/session-catalog/breadcrumb/{node_id}",
    response_model=APIResponse[SessionCatalogBreadcrumbDTO],
)
@http_operation("workspace", "read")
async def get_session_catalog_breadcrumb(
    node_id: str,
    minimum_catalog_revision: Annotated[int, Query(ge=0)] = 0,
    request_id: str = Depends(get_request_id),
    service: SessionCatalogService = Depends(get_session_catalog_service),
):
    try:
        result = await service.breadcrumb(node_id, minimum_catalog_revision=minimum_catalog_revision)
    except KeyError as error:
        raise not_found_http_error(error) from error
    except RuntimeError as error:
        raise state_conflict_http_error(error) from error
    result.sync = _catalog_sync(service)
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/session-catalog/export",
    response_model=APIResponse[SessionCatalogExportDTO],
)
@http_operation("workspace", "read")
async def export_session_catalog(
    node_id: Annotated[list[CanonicalSessionId] | None, Query()] = None,
    minimum_catalog_revision: Annotated[int, Query(ge=0)] = 0,
    request_id: str = Depends(get_request_id),
    service: SessionCatalogService = Depends(get_session_catalog_service),
):
    try:
        result = await service.export_index(node_ids=node_id, minimum_catalog_revision=minimum_catalog_revision)
    except RuntimeError as error:
        raise state_conflict_http_error(error) from error
    result.sync = _catalog_sync(service)
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/session-catalog/search",
    response_model=APIResponse[SessionCatalogSearchResultsDTO],
)
@http_operation("workspace", "read")
async def search_session_catalog(
    service: Annotated[WorkspaceSearchService, Depends(get_workspace_search_service)],
    query: str = Query(min_length=1),
    limit: int = Query(default=100, ge=1, le=500),
    cursor: str | None = None,
    request_id: str = Depends(get_request_id),
    deadline_at: Annotated[FiniteFloat | None, Header(alias=SEARCH_DEADLINE_HEADER)] = None,
):
    try:
        page = await service.search(WorkspaceSearchRequest(
            workspace_id=service.workspace_id, category="catalog", query=query,
            limit=limit, cursor=cursor, deadline_at=deadline_at,
        ))
        result = page.catalog
        assert result is not None
    except CatalogCursorError as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except ValidationError:
        raise
    except (TypeError, ValueError, RuntimeError, TimeoutError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/session-catalog/snapshot/events", response_class=StreamingResponse, responses=event_responses(
    "目录快照变更", {"session_navigation": NavigationSnapshotDTO, "workspace_copy_progress": WorkspaceCopyProgress},
))
@http_operation("workspace", "subscribe")
async def session_catalog_snapshot_events(
    _: Annotated[str, Depends(verify_local_token)],
    service: Annotated[SessionCatalogService, Depends(get_session_catalog_service)],
    copies: CopyService,
    copy_operation_id: Annotated[str | None, Query(pattern=r"^copy_[0-9a-f]{32}$")] = None,
):
    return StreamingResponse(
        _stream_navigation_changes(service, copies.workspace_copy, copy_operation_id),
        media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS,
    )


async def _stream_navigation_changes(
    service: SessionCatalogService, copies: WorkspaceSessionCopyOwner, copy_operation_id: str | None,
):
    revision = None
    previous = None
    async with aclosing(stream_events_with_heartbeat(
        service.navigation_changes(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
        close_source_on_exit=True,
    )) as changes:
        async for snapshot in changes:
            if isinstance(snapshot, str):
                yield snapshot
            else:
                yield encode_event('session_navigation', snapshot)
                if copy_operation_id is not None:
                    progress = await copies.progress(copy_operation_id, after_revision=revision, previous=previous)
                    if progress is not None:
                        revision, current = progress
                        if current != previous:
                            previous = current
                            yield encode_event("workspace_copy_progress", current)
