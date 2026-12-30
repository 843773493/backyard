from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Annotated, Literal

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.abstractions.state_conflict import (
    ClientStateConflictError,
    SessionArchiveConflictError,
)
from app.abstractions.team import TeamCoordinationProtocol
from app.api.deps import (
    get_config_service,
    get_context_compaction_service,
    get_file_tree_shortcut_store,
    get_goal_service,
    get_llm_request_log_reader,
    get_optional_team_service,
    get_persistent_task_runtime,
    get_session_context_fork_service,
    get_session_information_service,
    get_session_resource_service,
    get_session_service,
    get_session_skill_untrack_service,
    get_session_stop_service,
    get_session_title_service,
    get_team_service,
    get_thread_deletion,
    get_thread_residency_tracker,
    get_tool_approval_service,
    get_trace_event_store,
    verify_local_token,
)
from app.api.errors import (
    not_found_http_error,
    state_conflict_error,
    state_conflict_http_error,
    workspace_business_error,
)
from app.core.exceptions import NotFoundError
from app.core.execution_identity import (
    require_current_gateway_id,
    require_current_navigation_actor,
)
from app.core.resource_uri import parse_session_thread_uri
from app.core.session_control_thread_catalog.search import (
    ThreadCatalogRevisionChangedError,
    ThreadDirectoryScope,
)
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.shielded_cleanup import run_sync_shielded
from app.protocol.codecs.workspace_events import trace_to_json, trace_to_proto
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalSessionId, CanonicalThreadId
from app.schemas.internal_v2.common import APIResponse, CursorPage
from app.schemas.internal_v2.goal import (
    SessionGoalClearRequest,
    SessionGoalOperationResultDTO,
    SessionGoalSetRequest,
    SessionGoalSnapshotDTO,
)
from app.schemas.internal_v2.llm_request_log import (
    LLMRequestLogLocationDTO,
    LLMRequestLogMatchDTO,
    LLMRequestLogRecordDTO,
    LLMRequestLogReferenceDTO,
    LLMRequestLogSummaryPageDTO,
)
from app.schemas.internal_v2.session import (
    ChildThreadListDTO,
    SessionCompactResultDTO,
    SessionControlResultDTO,
    SessionCreatedDTO,
    SessionCreateRequest,
    SessionDirectoryChangeDTO,
    SessionDTO,
    SessionForkMode,
    SessionForkOriginDTO,
    SessionForkRequest,
    SessionForkResultDTO,
    SessionForkSourcePointDTO,
    SessionInformationSnapshotDTO,
    SessionInterruptResultDTO,
    SessionMainThreadDTO,
    SessionNameSuggestionDTO,
    SessionNameSuggestionPolicyDTO,
    SessionNameSuggestionRequest,
    SessionSkillUntrackRequest,
    SessionSkillUntrackResultDTO,
    ThreadArchiveRequest,
    ThreadArchiveResultDTO,
    ThreadCompactionStatusDTO,
    ThreadDeleteRequest,
    ThreadDeleteResultDTO,
    ThreadSelectionDTO,
    ThreadSelectionUpdateRequest,
)
from app.schemas.internal_v2.session_fork_transfer import (
    SessionForkTransferRequest,
    SessionForkTransferResultDTO,
)
from app.schemas.internal_v2.session_navigation.thread_search import (
    SessionThreadDirectoryDTO,
)
from app.schemas.internal_v2.session_resource import (
    SessionResourceControlRequest,
    SessionResourceControlResultDTO,
    SessionResourceDTO,
    SessionResourceKind,
    SessionResourceListDTO,
)
from app.schemas.internal_v2.sse import event_responses
from app.schemas.internal_v2.team import (
    SessionTeamDirectoryDTO,
    TeamBoardDTO,
    TeamCreateRequest,
    TeamEventDTO,
    TeamTaskControlAction,
    TeamTaskControlRequest,
    TeamTaskDTO,
)
from app.schemas.internal_v2.trace import TraceEventDTO
from app.schemas.internal_v2.trace_search import TraceLocationDTO, TraceReferenceDTO
from app.schemas.internal_v2.workspace import (
    FileTreeShortcutRequest,
    SessionFileTreeSettingsDTO,
)
from app.schemas.internal_v2.workspace_resource import WorkspaceResourceChangesDTO
from app.services.business.context_compaction_service import ContextCompactionService
from app.services.business.derived_execution_service import (
    DerivedExecutionBusyError,
    DerivedExecutionConflictError,
)
from app.services.business.session_context_fork_service import SessionContextForkService
from app.services.business.session_goal_service import SessionGoalService
from app.services.business.session_information_service import SessionInformationService
from app.services.business.session_navigation.thread_search import (
    ThreadSearchCursorError,
    query_thread_directory,
)
from app.services.business.session_resources.service import SessionResourceService
from app.services.business.session_service import SessionService
from app.services.business.session_skill_untrack import (
    SessionSkillUntrackService,
)
from app.services.business.thread_deletion import ThreadDeletionService
from app.services.business.workspace_resources.owner import ResourceConflict
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.file_tree_shortcut_store import (
    FileTreeShortcutStore,
)
from app.services.infrastructure.llm_request_log_reader import (
    LLMRequestLogError,
    LLMRequestLogReader,
    LLMRequestLogUnavailable,
)
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    ToolProtocolBoundaryConflict,
)
from app.services.infrastructure.rollout_context.checkpoint.fork_source import (
    ForkSourceBoundaryConflict,
)
from app.services.infrastructure.rollout_context.fork.source_capture import (
    IncompleteForkSourceCaptureError,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.infrastructure.session_trace.trace_cursor import TraceCursorGoneError
from app.services.infrastructure.session_trace.trace_page import (
    TracePageBudgetExceededError,
)
from app.services.infrastructure.session_trace.trace_search import TraceSearchError
from app.services.orchestration.execution_step.approval import ToolApprovalService
from app.services.orchestration.persistent_tasks.goal_control import (
    clear_goal,
    set_goal,
)
from app.services.orchestration.persistent_tasks.runtime import PersistentTaskRuntime
from app.services.orchestration.session_stop import SessionStopService
from app.services.orchestration.session_title_service import SessionTitleService
from app.services.orchestration.thread_residency import ThreadResidencyTracker

router = APIRouter(prefix="/sessions", tags=["sessions"])


@router.get("/{session_id}/name-suggestion", response_model=APIResponse[SessionNameSuggestionPolicyDTO])
@http_operation("workspace", "read")
async def get_session_name_suggestion_policy(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[SessionTitleService, Depends(get_session_title_service)],
):
    try:
        result = await service.suggestion_policy(session_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/{session_id}/name-suggestion", response_model=APIResponse[SessionNameSuggestionDTO])
@http_operation("workspace", "write")
async def suggest_session_name(
    session_id: CanonicalSessionId,
    payload: SessionNameSuggestionRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[SessionTitleService, Depends(get_session_title_service)],
):
    try:
        result = await service.suggest(session_id, operation_id=payload.operation_id, expected_revision=payload.expected_revision)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except DerivedExecutionBusyError as error:
        raise HTTPException(status_code=429, detail=str(error)) from error
    except (ClientStateConflictError, SessionDeletionPendingError, DerivedExecutionConflictError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


def _not_found_or_invalid_input_http_error(error: Exception) -> HTTPException:
    """按 ID 查不到目标（KeyError/NotFoundError）→ 404；客户端输入非法 → 400。"""
    if isinstance(error, (KeyError, NotFoundError)):
        return not_found_http_error(error)
    return HTTPException(status_code=400, detail=str(error))


@router.get(
    "/{session_id}/goal",
    response_model=APIResponse[SessionGoalSnapshotDTO],
    summary="获取会话 Goal",
)
@http_operation("workspace", "read")
async def get_session_goal(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    goal_service: Annotated[SessionGoalService, Depends(get_goal_service)],
    minimum_sync_version: Annotated[int, Query(ge=0)] = 0,
):
    try:
        snapshot = await goal_service.get_snapshot(session_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    if snapshot.sync_version < minimum_sync_version:
        raise state_conflict_http_error(ClientStateConflictError(
            f"Goal 同步版本落后: {snapshot.sync_version} < {minimum_sync_version}"
        ))
    return APIResponse(data=snapshot, request_id=request_id)


@router.put(
    "/{session_id}/goal",
    response_model=APIResponse[SessionGoalOperationResultDTO],
    summary="设置会话 Goal",
)
@http_operation("workspace", "write")
async def set_session_goal(
    session_id: CanonicalSessionId,
    payload: SessionGoalSetRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    runtime: Annotated[PersistentTaskRuntime, Depends(get_persistent_task_runtime)],
):
    try:
        result = await set_goal(runtime, session_id, payload)
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except ClientStateConflictError as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError, ValueError) as error:
        raise _not_found_or_invalid_input_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.delete(
    "/{session_id}/goal",
    response_model=APIResponse[SessionGoalOperationResultDTO],
    summary="清除会话 Goal",
)
@http_operation("workspace", "write")
async def clear_session_goal(
    session_id: CanonicalSessionId,
    payload: SessionGoalClearRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    runtime: Annotated[PersistentTaskRuntime, Depends(get_persistent_task_runtime)],
):
    try:
        cleared = await clear_goal(runtime, session_id, payload)
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except ClientStateConflictError as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    return APIResponse(
        data=cleared,
        request_id=request_id,
    )


@router.get(
    "/{session_id}/goal-operations/{operation_id}",
    response_model=APIResponse[SessionGoalOperationResultDTO],
    summary="查询 Goal 原操作回执",
)
@http_operation("workspace", "receipt")
async def get_session_goal_operation(
    session_id: CanonicalSessionId,
    operation_id: str,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    goal_service: Annotated[SessionGoalService, Depends(get_goal_service)],
):
    try:
        result = await goal_service.get_operation(session_id, operation_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/fork-transfer", response_model=APIResponse[SessionForkTransferResultDTO], summary="执行精确 fork 来源导出或目标创建")
@http_operation("workspace", "write")
async def transfer_session_fork(
    payload: SessionForkTransferRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    fork_service: Annotated[SessionContextForkService, Depends(get_session_context_fork_service)],
):
    try:
        result = await fork_service.transfer(payload)
    except IncompleteForkSourceCaptureError as error:
        raise workspace_business_error(409, error.to_detail(action=payload.action)) from error
    except ClientStateConflictError as error:
        raise state_conflict_error(error) from error
    except WorkspaceSessionContextAccessError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except ValidationError:
        # 内部 DTO 损坏交给全局 500 出口；原始输入只保留在诊断中。
        raise
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("", response_model=APIResponse[SessionCreatedDTO], summary="创建会话")
@http_operation("workspace", "write")
async def create_session(
    payload: SessionCreateRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
):
    try:
        result = await session_service.create(payload)
    except ClientStateConflictError as error:
        raise state_conflict_error(error) from error
    except KeyError as error:
        raise not_found_http_error(error) from error
    except ValidationError:
        raise
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "", response_model=APIResponse[CursorPage[SessionDTO]], summary="获取会话列表"
)
@http_operation("workspace", "read")
async def list_sessions(
    limit: int = Query(default=20, ge=1, le=200),
    cursor: str | None = None,
    *,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
):
    try:
        result = await session_service.list(limit=limit, cursor=cursor)
    except ValidationError:
        raise
    except (KeyError, ValueError, TypeError, RuntimeError, TimeoutError) as error:
        # 目录索引/物理树异常属于可恢复的工作区状态；非法/过期 cursor 属于
        # 客户端输入错误。两者都不能伪装成空列表，也不能让前端收到无上下文的 500。
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/{session_id}", response_model=APIResponse[SessionDTO], summary="获取会话详情"
)
@http_operation("workspace", "read", reread=True)
async def get_session(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
):
    try:
        async with session_service.session_read_admission(session_id):
            result = await session_service.get(session_id)
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except (RuntimeError, TimeoutError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{session_id}/threads/{thread_id}/selection", response_model=APIResponse[ThreadSelectionDTO])
@http_operation("workspace", "read")
async def get_thread_selection(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[SessionService, Depends(get_session_service)],
):
    try:
        async with service.session_read_admission(session_id):
            result = await service.thread_selection(session_id, thread_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.head(
    "/{session_id}/threads/{thread_id}",
    status_code=204,
    include_in_schema=False,
    summary="确认精确 Thread 归属及读取准入",
)
@http_operation("workspace", "read")
async def check_session_thread(
    session_id: CanonicalSessionId,
    thread_id: CanonicalThreadId,
    _: Annotated[str, Depends(verify_local_token)],
    service: Annotated[SessionService, Depends(get_session_service)],
) -> Response:
    try:
        async with service.session_read_admission(session_id):
            await service.resolve_thread(session_id, thread_id)
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except (RuntimeError, TimeoutError) as error:
        raise state_conflict_http_error(error) from error
    return Response(status_code=204)


@router.get("/{session_id}/thread-directory", response_model=APIResponse[SessionThreadDirectoryDTO])
@http_operation("workspace", "read")
async def get_session_thread_directory(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[SessionService, Depends(get_session_service)],
    query: Annotated[str, Query(max_length=512)] = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 24,
    cursor: Annotated[str | None, Query(max_length=4096)] = None,
    scope: ThreadDirectoryScope = "active",
    recent: Annotated[list[CanonicalThreadId] | None, Query(max_length=12)] = None,
):
    try:
        result = await query_thread_directory(
            service, session_id, gateway_id=require_current_gateway_id("Thread 目录查询"),
            scope=scope, query=query, limit=limit, cursor=cursor,
            recent_thread_ids=tuple(dict.fromkeys(recent or ())),
        )
    except (ThreadCatalogRevisionChangedError, ThreadSearchCursorError) as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except (ClientStateConflictError, SessionDeletionPendingError) as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.put("/{session_id}/threads/{thread_id}/archival", response_model=APIResponse[ThreadArchiveResultDTO])
@http_operation("workspace", "write")
async def update_thread_archival(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId, payload: ThreadArchiveRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[SessionService, Depends(get_session_service)],
):
    try:
        result = await service.set_thread_archived(
            session_id, thread_id, payload,
            gateway_id=require_current_gateway_id("Thread 归档"),
            navigation_actor=require_current_navigation_actor("Thread 归档"),
        )
    except ThreadCatalogRevisionChangedError as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except ClientStateConflictError as error:
        raise state_conflict_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except ValueError as error:
        raise _not_found_or_invalid_input_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{session_id}/threads/{thread_id}/deletion", response_model=APIResponse[ThreadDeleteResultDTO | None])
@http_operation("workspace", "receipt")
async def read_session_thread_deletion(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId,
    operation_id: Annotated[str, Query(pattern=r"^op_[0-9a-f]{32}$")],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[ThreadDeletionService, Depends(get_thread_deletion)],
):
    try:
        result = await service.read(session_id, thread_id, (
            require_current_gateway_id("Thread 删除回执"), require_current_navigation_actor("Thread 删除回执"), operation_id,
        ))
    except ClientStateConflictError as error:
        raise state_conflict_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.put("/{session_id}/threads/{thread_id}/deletion", response_model=APIResponse[ThreadDeleteResultDTO])
@http_operation("workspace", "write")
async def delete_session_thread(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId, payload: ThreadDeleteRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[ThreadDeletionService, Depends(get_thread_deletion)],
):
    try:
        result = await service.delete(
            session_id, thread_id, payload, gateway_id=require_current_gateway_id("Thread 删除"),
            actor=require_current_navigation_actor("Thread 删除"),
        )
    except ClientStateConflictError as error:
        raise state_conflict_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.patch("/{session_id}/threads/{thread_id}/selection", response_model=APIResponse[ThreadSelectionDTO])
@http_operation("workspace", "write")
async def update_thread_selection(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId, payload: ThreadSelectionUpdateRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[SessionService, Depends(get_session_service)],
):
    try:
        result = await service.update_thread_selection(session_id, thread_id, payload)
    except ClientStateConflictError as error:
        raise state_conflict_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except ValueError as error:
        raise _not_found_or_invalid_input_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{session_id}/control/events", response_class=StreamingResponse, responses=event_responses(
    "会话控制库变更和精确线程选择事件",
    {"session_changed": SessionDirectoryChangeDTO, "thread_selection": ThreadSelectionDTO},
))
@http_operation("workspace", "subscribe")
async def session_control_events(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    service: Annotated[SessionService, Depends(get_session_service)],
    thread_id: CanonicalThreadId | None = None,
    directory: Literal["child_threads", "teams"] = "child_threads",
):
    if thread_id is None:
        await service.get(session_id)
    else:
        async with service.session_read_admission(session_id):
            await service.thread_selection(session_id, thread_id)

    async def events():
        source_events = (
            service.session_control_changes(session_id, directory=directory) if thread_id is None
            else service.thread_selection_changes(session_id, thread_id)
        )
        async with aclosing(stream_events_with_heartbeat(
            source_events,
            heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
        )) as source:
            async for change in source:
                if isinstance(change, str):
                    yield change
                else:
                    event = "thread_selection" if thread_id is not None else "session_changed"
                    yield encode_event(event, change.model_dump(mode="json"))
    return StreamingResponse(events(), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


@router.get(
    "/{session_id}/child-threads",
    response_model=APIResponse[ChildThreadListDTO],
    summary="获取会话的 child thread 列表",
)
@http_operation("workspace", "read")
async def list_session_child_threads(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    residency_tracker: Annotated[ThreadResidencyTracker, Depends(get_thread_residency_tracker)],
    approvals: Annotated[ToolApprovalService, Depends(get_tool_approval_service)],
    report_thread_id: CanonicalThreadId | None = None,
    thread_id: Annotated[list[CanonicalThreadId] | None, Query(min_length=1, max_length=128)] = None,
    cursor: Annotated[str | None, Query(min_length=1)] = None,
    limit: Annotated[int, Query(ge=1, le=128)] = 64,
):
    if cursor is not None and (report_thread_id is not None or thread_id is not None):
        raise HTTPException(status_code=422, detail="cursor 仅适用于普通 Thread 目录")
    if report_thread_id is not None and thread_id is not None:
        raise HTTPException(status_code=422, detail="report_thread_id 与 thread_id 不能同时指定")
    try:
        result = await session_service.list_child_threads(
            session_id, report_thread_id=report_thread_id, thread_ids=thread_id,
            cursor=cursor, limit=limit,
            read_residency=residency_tracker.snapshots, waiting_for_user=approvals.waiting_for_user,
        )
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except (RuntimeError, TimeoutError) as error:
        # 目录索引/物理树异常属于可恢复的工作区状态，不能伪装成空列表。
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{session_id}/teams", response_model=APIResponse[SessionTeamDirectoryDTO])
@http_operation("workspace", "read")
async def list_session_teams(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    team_service: Annotated[TeamCoordinationProtocol | None, Depends(get_optional_team_service)],
    include_details: bool = False,
):
    try:
        async with session_service.session_read_admission(session_id):
            result = (
                await team_service.list_directory(session_id, include_details=include_details)
                if team_service is not None else SessionTeamDirectoryDTO(
                    session_id=session_id, items=[], **session_service.directory_position(session_id, "teams"),
                )
            )
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except (RuntimeError, TimeoutError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/{session_id}/teams", response_model=APIResponse[TeamBoardDTO], status_code=201)
@http_operation("workspace", "write")
async def create_session_team(
    session_id: CanonicalSessionId,
    payload: TeamCreateRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    team_service: Annotated[TeamCoordinationProtocol, Depends(get_team_service)],
):
    try:
        thread_id = await session_service.resolve_main_thread(session_id)
        result = await team_service.create_team(
            requester_session_id=session_id, requester_thread_id=thread_id, name=payload.name,
        )
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except (SessionDeletionPendingError, ClientStateConflictError) as error:
        raise state_conflict_http_error(error) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{session_id}/teams/{team_id}", response_model=APIResponse[TeamBoardDTO])
@http_operation("workspace", "read")
async def get_session_team_board(
    session_id: CanonicalSessionId,
    team_id: Annotated[str, Path(pattern=r"^team_[0-9a-f]{32}$")],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    team_service: Annotated[TeamCoordinationProtocol, Depends(get_team_service)],
):
    try:
        async with session_service.session_read_admission(session_id):
            thread_id = await session_service.resolve_main_thread(session_id)
            result = await team_service.get_board(requester_session_id=session_id, requester_thread_id=thread_id, team_id=team_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except (RuntimeError, TimeoutError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{session_id}/teams/{team_id}/membership-events", response_model=APIResponse[list[TeamEventDTO]])
@http_operation("workspace", "read")
async def list_session_team_membership_events(
    session_id: CanonicalSessionId,
    team_id: Annotated[str, Path(pattern=r"^team_[0-9a-f]{32}$")],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    team_service: Annotated[TeamCoordinationProtocol, Depends(get_team_service)],
):
    try:
        async with session_service.session_read_admission(session_id):
            events = await team_service.recent_membership_changes(session_id, team_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except (RuntimeError, TimeoutError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=events, request_id=request_id)


@router.post(
    "/{session_id}/teams/{team_id}/members/{thread_id}/{action}",
    response_model=APIResponse[TeamBoardDTO],
)
@http_operation("workspace", "write")
async def change_session_team_membership(
    session_id: CanonicalSessionId,
    team_id: Annotated[str, Path(pattern=r"^team_[0-9a-f]{32}$")],
    thread_id: CanonicalThreadId,
    action: Literal["join", "leave"],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    team_service: Annotated[TeamCoordinationProtocol, Depends(get_team_service)],
):
    try:
        result = await team_service.change_membership(
            session_id=session_id, team_id=team_id, child_thread_id=thread_id, join=action == "join",
        )
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except (SessionDeletionPendingError, ClientStateConflictError, ValueError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/{session_id}/teams/{team_id}/tasks/{task_id}/control/{action}", response_model=APIResponse[TeamTaskDTO])
@http_operation("workspace", "write")
async def control_session_team_task(
    session_id: CanonicalSessionId,
    team_id: Annotated[str, Path(pattern=r"^team_[0-9a-f]{32}$")],
    task_id: Annotated[str, Path(pattern=r"^ttask_[0-9a-f]{32}$")],
    action: TeamTaskControlAction,
    payload: TeamTaskControlRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    team_service: Annotated[TeamCoordinationProtocol, Depends(get_team_service)],
):
    try:
        thread_id = await session_service.resolve_main_thread(session_id)
        result = await team_service.control_task(
            session_id=session_id, thread_id=thread_id, team_id=team_id, task_id=task_id,
            action=action, expected_execution_id=payload.expected_execution_id, expected_pause_id=payload.expected_pause_id,
        )
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except (SessionDeletionPendingError, ClientStateConflictError, ValueError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/{session_id}/main-thread",
    response_model=APIResponse[SessionMainThreadDTO],
    summary="解析会话的权威 main thread",
)
@http_operation("workspace", "read")
async def resolve_session_main_thread(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
):
    """工作区权威 main pointer 合同，供 Gateway 联邦路由解析 target main。"""
    try:
        thread_id = await session_service.resolve_main_thread(session_id)
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except (RuntimeError, TimeoutError) as error:
        # catalog 缺 main pointer 或外部改动属于工作区状态冲突，不返回假默认值。
        raise state_conflict_http_error(error) from error
    return APIResponse(
        data=SessionMainThreadDTO(session_id=session_id, thread_id=thread_id),
        request_id=request_id,
    )


@router.post(
    "/{session_id}/threads/{thread_id}/skills/untrack",
    response_model=APIResponse[SessionSkillUntrackResultDTO],
    summary="受信停止跟踪会话 Skill",
)
@http_operation("workspace", "write")
async def untrack_session_skill(
    session_id: CanonicalSessionId,
    thread_id: str,
    payload: SessionSkillUntrackRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    skill_untrack_service: Annotated[SessionSkillUntrackService, Depends(get_session_skill_untrack_service)],
):
    try:
        result = await skill_untrack_service.untrack(
            session_id=session_id,
            thread_id=thread_id,
            name=payload.name,
        )
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except ValidationError:
        raise
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except (RuntimeError, TimeoutError) as error:
        # rollout 目录/控制状态存储异常（含 owner CAS 冲突）不能伪装成功。
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/{session_id}/information",
    response_model=APIResponse[SessionInformationSnapshotDTO],
    summary="获取通用会话信息",
)
@http_operation("workspace", "read")
async def get_session_information(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    information_service: Annotated[SessionInformationService, Depends(get_session_information_service)],
):
    try:
        result = await information_service.get_information(session_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/{session_id}/fork-source-point",
    response_model=APIResponse[SessionForkSourcePointDTO],
    summary="从真实 Thread 历史索引冻结点击 item",
)
@http_operation("workspace", "write")
async def get_fork_source_point(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    fork_service: Annotated[SessionContextForkService, Depends(get_session_context_fork_service)],
    thread_id: Annotated[str | None, Query(min_length=1)] = None,
    turn_id: Annotated[str | None, Query(min_length=1)] = None,
    item_id: Annotated[str | None, Query(min_length=1)] = None,
    group_item_id: Annotated[list[str] | None, Query(min_length=2)] = None,
    upper_bound_item_id: Annotated[str | None, Query(min_length=1)] = None,
    source_view_id: Annotated[str | None, Query(min_length=1)] = None,
    source_view_revision: Annotated[int | None, Query(ge=0)] = None,
    mode: Annotated[SessionForkMode, Query()] = "view_prefix_fork",
    anchor_mode: Annotated[Literal["inclusive", "before"], Query()] = "inclusive",
    quick: Annotated[bool, Query()] = False,
):
    try:
        result = await fork_service.source_point(
            session_id=session_id, thread_id=thread_id, turn_id=turn_id, item_id=item_id,
            upper_bound_item_id=upper_bound_item_id, group_item_ids=group_item_id,
            source_view_id=source_view_id, source_view_revision=source_view_revision,
            mode=mode, anchor_mode=anchor_mode, quick=quick,
        )
    except ToolProtocolBoundaryConflict as error:
        detail: dict[str, object] = {"code": error.code, "message": str(error)}
        if isinstance(error, ForkSourceBoundaryConflict):
            detail["safe_anchor"] = error.safe_anchor
        raise HTTPException(status_code=409, detail=detail) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except ValidationError:
        raise
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{session_id}/threads/{thread_id}/fork-origin", response_model=APIResponse[SessionForkOriginDTO | None])
@http_operation("workspace", "read")
async def get_fork_origin(
    session_id: CanonicalSessionId,
    thread_id: CanonicalThreadId,
    fork_service: Annotated[SessionContextForkService, Depends(get_session_context_fork_service)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
):
    try:
        result = await fork_service.fork_origin(session_id, thread_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/{session_id}/threads/{thread_id}/fork-task-retry", response_model=APIResponse[dict[str, str]])
@http_operation("workspace", "write")
async def retry_fork_tasks(
    session_id: CanonicalSessionId,
    thread_id: CanonicalThreadId,
    fork_service: Annotated[SessionContextForkService, Depends(get_session_context_fork_service)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
):
    try:
        result = await fork_service.retry_fork_tasks(session_id, thread_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/{session_id}/fork-context",
    response_model=APIResponse[SessionForkResultDTO],
    summary="按冻结来源范围创建新 Session main 或 child Thread",
)
@http_operation("workspace", "write")
async def fork_session_context(
    session_id: CanonicalSessionId,
    payload: SessionForkRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    fork_service: Annotated[SessionContextForkService, Depends(get_session_context_fork_service)],
):
    try:
        _, source_session_id, _ = parse_session_thread_uri(payload.source_uri)
        if source_session_id != session_id:
            raise ValueError("fork_source_mismatch: source_uri 与路径 Session 不一致")
        result = await fork_service.fork(payload)
    except ToolProtocolBoundaryConflict as error:
        raise HTTPException(status_code=409, detail={"code": error.code, "message": str(error)}) from error
    except ClientStateConflictError as error:
        raise state_conflict_error(error) from error
    except WorkspaceSessionContextAccessError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except ValidationError:
        raise
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/{session_id}/traces",
    response_model=APIResponse[CursorPage[TraceEventDTO]],
    summary="分页获取会话执行轨迹",
)
@http_operation("workspace", "read")
async def list_session_traces(
    session_id: CanonicalSessionId,
    thread_id: CanonicalThreadId | None = None,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    *,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
):
    try:
        result = await session_service.list_trace_events(
            session_id,
            cursor=cursor,
            limit=limit,
            thread_id=thread_id,
        )
    except TraceCursorGoneError as exc:
        raise _trace_cursor_gone_http_error(exc) from exc
    except TracePageBudgetExceededError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except (KeyError, NotFoundError) as exc:
        raise not_found_http_error(exc) from exc
    return APIResponse(data=result, request_id=request_id)


@router.post("/{session_id}/traces/locate", response_model=APIResponse[TraceLocationDTO])
@http_operation("workspace", "read")
async def locate_session_trace(
    session_id: CanonicalSessionId,
    reference: TraceReferenceDTO,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    traces: Annotated[TraceEventStore, Depends(get_trace_event_store)],
    sessions: Annotated[SessionService, Depends(get_session_service)],
):
    if reference.session_id != session_id:
        raise HTTPException(status_code=400, detail={"owner": "trace_event_store", "code": "owner_mismatch", "message": "Trace 引用不属于目标 Session"})
    try:
        async with sessions.session_read_admission(session_id):
            result = await run_sync_shielded(traces.locate, reference)
    except TraceSearchError as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/{session_id}/llm-request-logs",
    response_model=APIResponse[LLMRequestLogSummaryPageDTO],
    summary="获取会话 LLM 请求响应日志目录摘要",
)
@http_operation("workspace", "read")
async def list_session_llm_request_logs(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    llm_request_log_reader: Annotated[LLMRequestLogReader, Depends(get_llm_request_log_reader)],
    sessions: Annotated[SessionService, Depends(get_session_service)],
    cursor: Annotated[str | None, Query(max_length=4096)] = None,
    limit: Annotated[int, Query(ge=1, le=128)] = 128,
):
    try:
        async with sessions.session_read_admission(session_id):
            result = await run_sync_shielded(
                llm_request_log_reader.list_session_log_summaries, session_id, cursor=cursor, limit=limit,
                gateway_id=require_current_gateway_id("请求日志摘要"), workspace_id=sessions.workspace_id,
            )
    except LLMRequestLogError as error:
        raise HTTPException(status_code=400 if error.code == "invalid_request_log_cursor" else 409,
                            detail={**error.detail(), "requery": error.cursor_rejected}) from error
    except LLMRequestLogUnavailable as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{session_id}/llm-request-logs/{file_name}", response_model=APIResponse[LLMRequestLogRecordDTO])
@http_operation("workspace", "read")
async def read_session_llm_request_log(
    session_id: CanonicalSessionId,
    file_name: Annotated[str, Path(pattern=r"^[0-9]+\.json$")],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    logs: Annotated[LLMRequestLogReader, Depends(get_llm_request_log_reader)],
    sessions: Annotated[SessionService, Depends(get_session_service)],
):
    try:
        async with sessions.session_read_admission(session_id):
            result = await run_sync_shielded(logs.read_session_log, session_id, file_name)
    except LLMRequestLogError as error:
        raise HTTPException(status_code=400 if error.code == "invalid_request_log_cursor" else 409,
                            detail={**error.detail(), "requery": error.cursor_rejected}) from error
    except LLMRequestLogUnavailable as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/{session_id}/threads/{thread_id}/llm-request-logs/by-model-call/{model_call_id}",
    response_model=APIResponse[LLMRequestLogMatchDTO],
)
@http_operation("workspace", "read")
async def find_thread_model_request_log(
    session_id: CanonicalSessionId,
    thread_id: CanonicalThreadId,
    model_call_id: Annotated[str, Path(min_length=1, max_length=128)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    logs: Annotated[LLMRequestLogReader, Depends(get_llm_request_log_reader)],
    sessions: Annotated[SessionService, Depends(get_session_service)],
):
    try:
        async with sessions.session_read_admission(session_id):
            thread_id = await sessions.resolve_thread(session_id, thread_id)
            result = await run_sync_shielded(
                logs.find_item_request, session_id, model_call_id=model_call_id, message_id=None, job_id=None,
                thread_id=thread_id,
            )
    except LLMRequestLogError as error:
        raise HTTPException(status_code=400 if error.code == "invalid_request_log_cursor" else 409,
                            detail={**error.detail(), "requery": error.cursor_rejected}) from error
    except LLMRequestLogUnavailable as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/{session_id}/llm-request-logs/locate", response_model=APIResponse[LLMRequestLogLocationDTO])
@http_operation("workspace", "read")
async def locate_session_llm_request_log(
    session_id: CanonicalSessionId,
    reference: LLMRequestLogReferenceDTO,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    logs: Annotated[LLMRequestLogReader, Depends(get_llm_request_log_reader)],
    sessions: Annotated[SessionService, Depends(get_session_service)],
):
    if reference.session_id != session_id:
        raise HTTPException(status_code=400, detail={"code": "owner_mismatch", "message": "请求日志引用不属于目标 Session"})
    try:
        async with sessions.session_read_admission(session_id):
            result = await run_sync_shielded(logs.locate, reference)
    except LLMRequestLogError as error:
        raise HTTPException(status_code=400 if error.code == "invalid_request_log_cursor" else 409,
                            detail={**error.detail(), "requery": error.cursor_rejected}) from error
    except LLMRequestLogUnavailable as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{session_id}/resources/events", response_class=StreamingResponse, responses=event_responses(
    "会话后台资源失效通知", {"resources_changed": WorkspaceResourceChangesDTO},
))
@http_operation("workspace", "subscribe")
async def session_resource_events(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    service: Annotated[SessionResourceService, Depends(get_session_resource_service)],
):
    async def events():
        async with aclosing(stream_events_with_heartbeat(
            service.changes(session_id),
            heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
        )) as source:
            async for change in source:
                if isinstance(change, str):
                    yield change
                else:
                    yield encode_event("resources_changed", {"resource_ids": None if change is None else sorted(change)})
    return StreamingResponse(events(), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


@router.get(
    "/{session_id}/resources",
    response_model=APIResponse[SessionResourceListDTO],
    summary="获取会话后台连接列表",
)
@http_operation("workspace", "read")
async def list_session_resources(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_resource_service: Annotated[SessionResourceService, Depends(get_session_resource_service)],
    include_history: bool = True,
    resource_id: Annotated[list[str] | None, Query(max_length=128)] = None,
):
    try:
        result = await session_resource_service.list(
            session_id,
            include_history=include_history,
            resource_ids=None if resource_id is None else frozenset(resource_id),
        )
    except SessionDeletionPendingError as exc:
        raise state_conflict_http_error(exc) from exc
    except (KeyError, NotFoundError) as exc:
        raise not_found_http_error(exc) from exc
    return APIResponse(data=result, request_id=request_id)


@router.get("/{session_id}/resources/{kind}/{resource_id}", response_model=APIResponse[SessionResourceDTO])
@http_operation("workspace", "read")
async def get_session_resource(
    session_id: CanonicalSessionId,
    kind: SessionResourceKind,
    resource_id: str,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_resource_service: Annotated[SessionResourceService, Depends(get_session_resource_service)],
):
    try:
        result = await session_resource_service.get_resource(session_id, kind, resource_id)
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/{session_id}/resources/{kind}/{resource_id}/control",
    response_model=APIResponse[SessionResourceControlResultDTO],
    summary="控制会话后台连接",
)
@http_operation("workspace", "write")
async def control_session_resource(
    session_id: CanonicalSessionId,
    kind: SessionResourceKind,
    resource_id: str,
    payload: SessionResourceControlRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_resource_service: Annotated[SessionResourceService, Depends(get_session_resource_service)],
):
    try:
        result = await session_resource_service.control(
            session_id=session_id,
            kind=kind,
            resource_id=resource_id,
            action=payload.action,
            operation_id=request_id,
        )
    except ResourceConflict as error:
        raise HTTPException(409, detail=str(error)) from error
    except (KeyError, NotFoundError, ValueError) as error:
        # 会话缺失由 SessionService.get 抛 NotFoundError：与 list_session_resources 同口径落 404。
        raise _not_found_or_invalid_input_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/{session_id}/traces/stream",
    response_class=StreamingResponse,
    summary="订阅会话执行轨迹流",
    responses=event_responses("Trace 事件流", {"trace": TraceEventDTO}),
)
@http_operation("workspace", "subscribe")
async def stream_session_traces(
    session_id: CanonicalSessionId,
    thread_id: CanonicalThreadId | None = None,
    after_event_id: str | None = Query(default=None),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    *,
    _: Annotated[str, Depends(verify_local_token)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
):
    if after_event_id and last_event_id and after_event_id != last_event_id:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "trace_cursor_conflict",
                "message": "after_event_id 与 Last-Event-ID 不一致",
                "session_id": session_id,
            },
        )
    cursor = last_event_id or after_event_id
    return StreamingResponse(
        await open_session_trace_events(session_id, cursor, session_service, config_service, thread_id=thread_id),
        media_type="application/x-ndjson",
        headers=EVENT_NO_CACHE_HEADERS,
    )


async def open_session_trace_events(
    session_id: str,
    cursor: str | None,
    session_service: SessionService,
    config_service: ConfigService,
    *,
    thread_id: str | None = None,
) -> AsyncIterator[str]:
    try:
        await session_service.ensure_trace_cursor(session_id, cursor, thread_id=thread_id)
    except TraceCursorGoneError as exc:
        raise _trace_cursor_gone_http_error(exc) from exc
    except (KeyError, NotFoundError) as exc:
        # ensure_trace_cursor 先经 SessionService.get 校验会话，缺失时抛 NotFoundError；
        # 漏接会把「找不到会话」落成无上下文 500（NotFoundError 默认 status_code=500）。
        raise not_found_http_error(exc) from exc

    return _stream_trace_events(
        session_service.stream_trace_events(session_id, cursor, thread_id=thread_id),
        heartbeat_interval_seconds=(
            config_service.get_trace_stream_heartbeat_interval_seconds()
        ),
    )


async def _stream_trace_events(
    events: AsyncIterator[tuple[TraceEventDTO, str]],
    *,
    heartbeat_interval_seconds: float = EVENT_HEARTBEAT_INTERVAL_SECONDS,
) -> AsyncIterator[str]:
    """在真实 Trace 事件之间发送 结构化心跳。"""
    if heartbeat_interval_seconds <= 0:
        raise ValueError("事件心跳间隔必须大于 0")

    async with aclosing(
        stream_events_with_heartbeat(
            events,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            close_source_on_exit=True,
        )
    ) as stream:
        async for item in stream:
            if isinstance(item, str):
                yield item
                continue
            event, cursor = item
            event_payload = event.model_dump(mode="json")
            data = trace_to_json(trace_to_proto(event_payload))
            yield encode_event("trace", data, id=cursor)


def _trace_cursor_gone_http_error(exc: TraceCursorGoneError) -> HTTPException:
    return HTTPException(
        status_code=410,
        detail={
            "code": "trace_cursor_gone",
            "message": "事件游标已不在当前会话历史中",
            "session_id": exc.session_id,
            "requested_cursor": exc.cursor,
            "recovery": "reload_snapshot",
        },
    )


@router.get(
    "/{session_id}/file-tree-settings",
    response_model=APIResponse[SessionFileTreeSettingsDTO],
    summary="获取会话文件树快捷路径配置",
)
@http_operation("workspace", "read")
async def get_session_file_tree_settings(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    shortcut_store: Annotated[FileTreeShortcutStore, Depends(get_file_tree_shortcut_store)],
):
    try:
        result = shortcut_store.read_session_shortcuts(session_id)
    except KeyError as error:
        raise not_found_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/{session_id}/file-tree-shortcuts",
    response_model=APIResponse[SessionFileTreeSettingsDTO],
    summary="添加会话级文件树快捷路径",
)
@http_operation("workspace", "write")
async def add_session_file_tree_shortcut(
    session_id: CanonicalSessionId,
    payload: FileTreeShortcutRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    shortcut_store: Annotated[FileTreeShortcutStore, Depends(get_file_tree_shortcut_store)],
):
    try:
        result = await asyncio.to_thread(shortcut_store.add_session_shortcut,
            session_id,
            path=payload.path,
            label=payload.label,
        )
    except KeyError as error:
        raise not_found_http_error(error) from error
    except (FileNotFoundError, NotADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.delete(
    "/{session_id}/file-tree-shortcuts",
    response_model=APIResponse[SessionFileTreeSettingsDTO],
    summary="删除会话级文件树快捷路径",
)
@http_operation("workspace", "write")
async def remove_session_file_tree_shortcut(
    session_id: CanonicalSessionId,
    path: str = Query(min_length=1, max_length=4096),
    *,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    shortcut_store: Annotated[FileTreeShortcutStore, Depends(get_file_tree_shortcut_store)],
):
    try:
        result = await asyncio.to_thread(shortcut_store.remove_session_shortcut,session_id, path=path)
    except KeyError as error:
        raise not_found_http_error(error) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/{session_id}/threads/{thread_id}/compaction/events",
    response_class=StreamingResponse,
    responses=event_responses("Thread 上下文压缩状态", {"compaction_status": ThreadCompactionStatusDTO}),
)
@http_operation("workspace", "subscribe")
async def thread_compaction_events(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId,
    _: Annotated[str, Depends(verify_local_token)],
    service: Annotated[ContextCompactionService, Depends(get_context_compaction_service)],
):
    try:
        progress = await service.observe_progress(session_id, thread_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error

    async def events():
        async with aclosing(progress):
            async for status in progress:
                yield encode_event("compaction_status", status)

    return StreamingResponse(stream_events_with_heartbeat(
        events(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
    ), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


@router.post(
    "/{session_id}/compact",
    response_model=APIResponse[SessionCompactResultDTO],
    summary="压缩会话上下文",
)
@http_operation("workspace", "write")
async def compact_session_context(
    session_id: CanonicalSessionId,
    *,
    thread_id: CanonicalThreadId | None = None,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    context_compaction_service: Annotated[ContextCompactionService, Depends(get_context_compaction_service)],
):
    try:
        result = await context_compaction_service.request_compaction(session_id=session_id, thread_id=thread_id)
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/{session_id}/stop",
    response_model=APIResponse[SessionControlResultDTO],
    summary="按停止策略排空会话资源，保留会话数据",
)
@http_operation("workspace", "write")
async def stop_session(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_stop_service: Annotated[SessionStopService, Depends(get_session_stop_service)],
):
    try:
        result = await session_stop_service.stop(session_id)
    except (SessionDeletionPendingError, SessionArchiveConflictError) as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/{session_id}/interrupt",
    response_model=APIResponse[SessionInterruptResultDTO],
    summary="打断会话正在执行的任务",
)
@http_operation("workspace", "write")
async def interrupt_session(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    session_stop_service: Annotated[SessionStopService, Depends(get_session_stop_service)],
    thread_id: CanonicalThreadId | None = None,
    execution_id: Annotated[str | None, Query(min_length=1, description="只打断指定执行，不应用会话资源停止策略")] = None,
):
    try:
        result = await session_stop_service.interrupt(session_id=session_id, thread_id=thread_id, execution_id=execution_id)
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except ClientStateConflictError as error:
        raise state_conflict_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return APIResponse(data=result, request_id=request_id)
