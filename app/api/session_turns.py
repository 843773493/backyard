from __future__ import annotations

from contextlib import aclosing
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import FiniteFloat, ValidationError

from app.api.deps import (
    get_llm_request_log_reader,
    get_runtime_service,
    get_session_service,
    get_session_turn_history_service,
    get_trace_event_store,
    get_workspace_search_service,
    verify_local_token,
)
from app.api.errors import (
    client_error_message,
    not_found_http_error,
    state_conflict_http_error,
    workspace_business_error,
)
from app.core.exceptions import NotFoundError
from app.core.execution_identity import require_current_gateway_id
from app.core.failures import failure_detail
from app.core.session_control_thread_catalog.search import (
    ThreadCatalogRevisionChangedError,
)
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.domain.itemized.errors import ItemSchemaError
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalSessionId, CanonicalThreadId
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.history_evidence import (
    HistoryEvidenceBoundaryCheck,
    HistoryEvidenceBoundaryStatus,
    HistoryEvidencePage,
    HistoryEvidenceRequest,
    HistorySourceDirectoryPage,
    HistorySourceDirectoryRequest,
)
from app.schemas.internal_v2.search import WorkspaceSearchRequest
from app.schemas.internal_v2.turn import (
    SessionTurnBootstrapDTO,
    TurnHistoryLoadRequest,
    TurnHistoryPageDTO,
    TurnProjectionCorruptedErrorDTO,
)
from app.schemas.internal_v2.turn_search import (
    ThreadItemInspectionDTO,
    ThreadItemInspectionRequest,
    ThreadToolResultListDTO,
    TurnMessageSearchRequest,
    TurnMessageSearchResultsDTO,
    WorkspaceMessageSearchResultsDTO,
)
from app.services.business.search.service import WorkspaceSearchService
from app.services.business.session_navigation.history_sources import (
    HistorySourceDirectoryChangedError,
    read_history_source_page,
)
from app.services.business.session_service import SessionService
from app.services.business.session_turn_history import (
    SessionTurnHistoryService,
    ThreadRecoveryFailed,
)
from app.services.business.session_turn_history.workspace_search import (
    WorkspaceMessageSearchCursorError,
)
from app.services.infrastructure.llm_request_log_reader import (
    LLMRequestLogReader,
    LLMRequestLogUnavailable,
)
from app.services.infrastructure.rollout_history.errors import (
    InvalidTurnCursorError,
    StaleTurnCursorError,
    StaleTurnReferenceError,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.orchestration.workspace_runtime_lifecycle import (
    WorkspaceRuntimeLifecycleService,
)

router = APIRouter(prefix="/sessions", tags=["sessions"])


def _invalid_history_source(error: Exception) -> HTTPException:
    if isinstance(error, StaleTurnCursorError):
        return workspace_business_error(409, {"owner": "history_evidence", **error.detail.model_dump(mode="json")})
    return workspace_business_error(404 if isinstance(error, NotFoundError) else 409, {
        "owner": "history_evidence", "code": "source_invalidated", "message": client_error_message(error),
    })


@router.get("/history/evidence/events", include_in_schema=False)
@http_operation("workspace", "subscribe")
async def observe_history_evidence_changes(
    _: Annotated[str, Depends(verify_local_token)], traces: Annotated[TraceEventStore, Depends(get_trace_event_store)],
) -> StreamingResponse:
    async def events():
        async with aclosing(traces.evidence_changes()) as changes:
            async for session_id in changes:
                yield encode_event("history_changed", {"session_id": session_id})

    return StreamingResponse(
        stream_events_with_heartbeat(
            events(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
        ),
        media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS,
    )


@router.post(
    "/history/evidence/sources",
    response_model=APIResponse[HistorySourceDirectoryPage],
    summary="从原会话目录有界枚举工作区的历史来源",
)
@http_operation("workspace", "read")
async def list_history_sources(
    payload: HistorySourceDirectoryRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    sessions: Annotated[SessionService, Depends(get_session_service)],
) -> APIResponse[HistorySourceDirectoryPage]:
    try:
        page = await read_history_source_page(
            sessions, payload, gateway_id=require_current_gateway_id("历史来源目录"),
        )
    except ThreadCatalogRevisionChangedError as error:
        raise workspace_business_error(409, error.detail()) from error
    except (HistorySourceDirectoryChangedError, NotFoundError) as error:
        raise _invalid_history_source(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=client_error_message(error)) from error
    return APIResponse(data=page, request_id=request_id)


@router.post(
    "/history/search", response_model=APIResponse[WorkspaceMessageSearchResultsDTO],
    summary="有界查询当前工作区 main／child 的可见消息正文",
)
@http_operation("workspace", "read")
async def search_workspace_history_messages(
    payload: TurnMessageSearchRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    search: Annotated[WorkspaceSearchService, Depends(get_workspace_search_service)],
    deadline_at: Annotated[FiniteFloat | None, Header(alias="X-Backyard-Content-Search-Deadline")] = None,
):
    try:
        result = await search.search(WorkspaceSearchRequest(
            workspace_id=search.workspace_id, category=payload.category, operation="content", match_mode="literal",
            query=payload.query, limit=payload.limit, cursor=payload.cursor, deadline_at=deadline_at,
        ), gateway_id=require_current_gateway_id("工作区消息搜索"))
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except WorkspaceMessageSearchCursorError as error:
        raise HTTPException(status_code=400 if error.code == "invalid_turn_cursor" else 409,
                            detail=error.detail()) from error
    except ThreadCatalogRevisionChangedError as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except InvalidTurnCursorError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except (StaleTurnCursorError, StaleTurnReferenceError) as error:
        raise HTTPException(status_code=409, detail=error.detail.model_dump(mode="json")) from error
    except (ValueError, TimeoutError, SessionDeletionPendingError) as error:
        raise state_conflict_http_error(error) from error
    assert result.messages is not None
    return APIResponse(data=result.messages, request_id=request_id)


@router.post("/{session_id}/threads/{thread_id}/items/inspect", response_model=APIResponse[ThreadItemInspectionDTO])
@http_operation("workspace", "read", reread=True)
async def inspect_thread_item(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId, payload: ThreadItemInspectionRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    history: Annotated[SessionTurnHistoryService, Depends(get_session_turn_history_service)],
    request_logs: Annotated[LLMRequestLogReader, Depends(get_llm_request_log_reader)],
):
    try:
        result = await history.inspect_item(session_id, thread_id, payload, request_logs=request_logs)
    except LLMRequestLogUnavailable as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except TimeoutError as error:
        raise HTTPException(408, detail=str(error)) from error
    except Exception as error:
        raise _turn_history_http_error(session_id, error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{session_id}/threads/{thread_id}/tool-results",
            response_model=APIResponse[ThreadToolResultListDTO], summary="列出精确 Thread 的工具结果元数据")
@http_operation("workspace", "read")
async def list_thread_tool_results(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    history: Annotated[SessionTurnHistoryService, Depends(get_session_turn_history_service)],
    after: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=100),
    view_id: str | None = Query(default=None, min_length=1, max_length=256),
    view_revision: int | None = Query(default=None, ge=0),
):
    if (view_id is None) != (view_revision is None) or after and view_id is None:
        raise HTTPException(status_code=422, detail="工具结果续页必须同时提供原 view_id 和 view_revision")
    try:
        result = await history.list_tool_results(session_id, thread_id, after=after, limit=limit,
                                                view_id=view_id, view_revision=view_revision)
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except Exception as error:
        raise _turn_history_http_error(session_id, error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/{session_id}/threads/{thread_id}/history/search",
    response_model=APIResponse[TurnMessageSearchResultsDTO],
    summary="有界查询精确 Thread 的可见消息正文（区分大小写字面量）",
)
@http_operation("workspace", "read", reread=True)
async def search_thread_history_messages(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId,
    payload: TurnMessageSearchRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    turn_history_service: Annotated[SessionTurnHistoryService, Depends(get_session_turn_history_service)],
):
    try:
        result = await turn_history_service.search_messages(session_id, thread_id, payload)
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except Exception as error:
        raise _turn_history_http_error(session_id, error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/{session_id}/threads/{thread_id}/history/evidence",
    response_model=APIResponse[HistoryEvidencePage],
    summary="按原始业务时间有界读取精确 Thread 的对话证据",
)
@http_operation("workspace", "read")
async def read_thread_history_evidence(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId, payload: HistoryEvidenceRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    history: Annotated[SessionTurnHistoryService, Depends(get_session_turn_history_service)],
):
    try:
        result = await history.read_evidence(session_id, thread_id, payload)
    except (NotFoundError, StaleTurnCursorError) as error:
        raise _invalid_history_source(error) from error
    except TimeoutError as error:
        raise HTTPException(408, detail=str(error)) from error
    except Exception as error:
        raise _turn_history_http_error(session_id, error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/{session_id}/threads/{thread_id}/history/evidence/validate",
    response_model=APIResponse[HistoryEvidenceBoundaryStatus],
    summary="核验精确 Thread 的冻结取材边界",
)
@http_operation("workspace", "read")
async def validate_thread_history_evidence(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId, payload: HistoryEvidenceBoundaryCheck,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    history: Annotated[SessionTurnHistoryService, Depends(get_session_turn_history_service)],
):
    try:
        await history.check_evidence_boundary(session_id, thread_id, payload.boundary)
    except (NotFoundError, StaleTurnCursorError) as error:
        raise _invalid_history_source(error) from error
    except TimeoutError as error:
        raise HTTPException(408, detail=str(error)) from error
    except Exception as error:
        raise _turn_history_http_error(session_id, error) from error
    return APIResponse(data=HistoryEvidenceBoundaryStatus(valid=True), request_id=request_id)


def _turn_history_http_error(
    session_id: CanonicalSessionId,
    error: Exception,
) -> HTTPException:
    if isinstance(error, SessionDeletionPendingError):
        return state_conflict_http_error(error)
    if isinstance(error, StaleTurnCursorError):
        return HTTPException(
            status_code=409, detail=error.detail.model_dump(mode="json")
        )
    if isinstance(error, StaleTurnReferenceError):
        return HTTPException(
            status_code=409, detail=error.detail.model_dump(mode="json")
        )
    if isinstance(error, KeyError):
        # rollout 历史的 KeyError 是「按 ID 查不到 Turn」；str() 会补一对引号，
        # 这里与其余 404 入口共用同一套消息抽取。
        return HTTPException(status_code=404, detail=client_error_message(error))
    if isinstance(error, InvalidTurnCursorError):
        return HTTPException(status_code=400, detail=str(error))
    if isinstance(error, ValueError) and not isinstance(error, (ValidationError, ItemSchemaError)):
        return HTTPException(status_code=400, detail=str(error))
    return HTTPException(
        status_code=500,
        detail=TurnProjectionCorruptedErrorDTO(
            session_id=session_id,
            message=failure_detail(error, stage="history_read", label=f"历史读取失败: session_id={session_id}"),
        ).model_dump(mode="json"),
    )


@router.get(
    "/{session_id}/bootstrap",
    response_model=APIResponse[SessionTurnBootstrapDTO],
    summary="获取有界会话 Turn 启动快照",
)
@http_operation("workspace", "read", reread=True)
async def get_session_turn_bootstrap(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    turn_history_service: Annotated[
        SessionTurnHistoryService,
        Depends(get_session_turn_history_service),
    ],
    thread_id: CanonicalThreadId | None = None,
):
    try:
        result = await turn_history_service.bootstrap(session_id, thread_id=thread_id)
    except ThreadRecoveryFailed as error:
        raise workspace_business_error(503, {
            "owner": "thread_recovery", "code": "thread_recovery_failed", **error.failure,
        }) from error
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except Exception as error:
        raise _turn_history_http_error(session_id, error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/{session_id}/threads/{thread_id}/recovery/retry",
    response_model=APIResponse[dict[str, bool]],
    summary="重试指定 Thread 的恢复对账",
)
@http_operation("workspace", "write")
async def retry_thread_recovery(
    session_id: CanonicalSessionId,
    thread_id: CanonicalThreadId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    runtime: Annotated[WorkspaceRuntimeLifecycleService, Depends(get_runtime_service)],
):
    retried = await runtime.retry_thread_recovery(session_id, thread_id)
    return APIResponse(data={"retried": retried}, request_id=request_id)


@router.post(
    "/{session_id}/history",
    response_model=APIResponse[TurnHistoryPageDTO],
    summary="按语义方向读取有界会话历史",
)
@http_operation("workspace", "read", reread=True)
async def load_session_history(
    session_id: CanonicalSessionId,
    payload: TurnHistoryLoadRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    turn_history_service: Annotated[
        SessionTurnHistoryService,
        Depends(get_session_turn_history_service),
    ],
):
    try:
        result = await turn_history_service.load_history(session_id, payload)
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except Exception as error:
        raise _turn_history_http_error(session_id, error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/{session_id}/threads/{thread_id}/history",
    response_model=APIResponse[TurnHistoryPageDTO],
    summary="读取精确 thread 的有界冷历史",
)
@http_operation("workspace", "read", reread=True)
async def load_thread_history(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId,
    payload: TurnHistoryLoadRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    turn_history_service: Annotated[SessionTurnHistoryService, Depends(get_session_turn_history_service)],
):
    try:
        result = await turn_history_service.load_history(session_id, payload, thread_id=thread_id)
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except Exception as error:
        raise _turn_history_http_error(session_id, error) from error
    return APIResponse(data=result, request_id=request_id)
