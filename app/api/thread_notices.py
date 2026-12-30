"""Composer 共享提示的确认及有界状态观察。"""

from contextlib import aclosing
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.abstractions.state_conflict import ClientStateConflictError
from app.api.deps import get_thread_notice_service, verify_local_token
from app.api.errors import not_found_http_error, state_conflict_http_error
from app.core.exceptions import NotFoundError
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalSessionId, CanonicalThreadId
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import event_responses
from app.schemas.internal_v2.thread_notices import (
    NoticeId,
    ThreadActivityNoticePage,
    ThreadNoticeScope,
    ThreadNoticeState,
)
from app.services.business.communication.thread_notices import ThreadNoticeService

router = APIRouter(prefix="/sessions/{session_id}/threads/{thread_id}/status-notices",
                   tags=["thread-status-notices"], dependencies=[Depends(verify_local_token)])


@router.get("/activities", response_model=APIResponse[ThreadActivityNoticePage])
@http_operation("workspace", "read")
async def list_activity_notices(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId,
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[ThreadNoticeService, Depends(get_thread_notice_service)],
    turn_id: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    execution_id: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    after: Annotated[NoticeId | None, Query()] = None,
    before: Annotated[NoticeId | None, Query()] = None,
):
    if sum(value is not None for value in (turn_id, after, before)) != 1 or (turn_id is None and execution_id is not None):
        raise HTTPException(422, "活动提醒需要 Turn 身份或续读位置")
    try:
        page = await service.activities(session_id, thread_id, turn_id=turn_id, execution_id=execution_id, after=after, before=before)
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except (ClientStateConflictError, SessionDeletionPendingError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=page, request_id=request_id)


@router.post("/state", response_model=APIResponse[ThreadNoticeState])
@http_operation("workspace", "read", reread=True)
async def read_thread_notice_state(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId, body: ThreadNoticeScope,
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[ThreadNoticeService, Depends(get_thread_notice_service)],
):
    try:
        state = await service.snapshot(session_id, thread_id, body.notice_ids)
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except (ClientStateConflictError, SessionDeletionPendingError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=state, request_id=request_id)


@router.put("/acknowledged", response_model=APIResponse[ThreadNoticeState])
@http_operation("workspace", "write")
async def acknowledge_thread_notices(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId, body: ThreadNoticeScope,
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[ThreadNoticeService, Depends(get_thread_notice_service)],
):
    try:
        state = await service.acknowledge(session_id, thread_id, body.notice_ids)
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except (ClientStateConflictError, SessionDeletionPendingError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=state, request_id=request_id)


@router.post("/events", response_class=StreamingResponse,
             responses=event_responses("仅覆盖请求中的提醒身份", {"notice_state": ThreadNoticeState}))
@http_operation("workspace", "subscribe")
async def observe_thread_notice_state(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId, body: ThreadNoticeScope,
    service: Annotated[ThreadNoticeService, Depends(get_thread_notice_service)],
):
    async def events():
        async with aclosing(service.observe(session_id, thread_id, body.notice_ids)) as observation:
            async for state in observation:
                yield encode_event("notice_state", state)

    return StreamingResponse(stream_events_with_heartbeat(
        events(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
    ), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)
