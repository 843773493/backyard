from __future__ import annotations

from contextlib import aclosing
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.abstractions.job_service import JobServiceProtocol
from app.api.deps import (
    get_job_service,
    get_session_service,
    get_workspace_activity_service,
    verify_local_token,
)
from app.protocol.event_stream import (
    EVENT_HEARTBEAT,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
)
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalSessionId, CanonicalThreadId
from app.schemas.internal_v2.common import APIResponse, CursorPage
from app.schemas.internal_v2.session import SessionDTO
from app.services.business.session_service import SessionService
from app.services.infrastructure.workspace_state_store import (
    WorkspaceActivityCursorGoneError,
    WorkspaceActivityRecord,
    WorkspaceActivityService,
)


class SessionActivityDTO(BaseModel):
    event_seq: int
    event_id: str
    session_id: CanonicalSessionId
    status: str
    summary: str
    occurred_at: str
    thread_id: CanonicalThreadId | None = None
    job_id: str | None = None


class SessionActivityEventDTO(SessionActivityDTO):
    session: SessionDTO | None = None


router = APIRouter(prefix="/session-catalog/events", tags=["session-catalog-events"])


def _dto(record: WorkspaceActivityRecord) -> SessionActivityDTO:
    return SessionActivityDTO(
        event_seq=record.event_seq,
        event_id=record.event_id,
        session_id=record.session_id,
        status=record.status,
        summary=record.summary,
        occurred_at=record.occurred_at,
        thread_id=record.thread_id,
        job_id=record.job_id,
    )


@router.get("", response_model=APIResponse[CursorPage[SessionActivityDTO]])
@http_operation("workspace", "read")
async def list_session_activity(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[WorkspaceActivityService, Depends(get_workspace_activity_service)],
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=1000),
):
    try:
        records = service.list(after=after, limit=limit + 1)
    except WorkspaceActivityCursorGoneError as error:
        raise HTTPException(status_code=410, detail=str(error)) from error
    has_more = len(records) > limit
    page = records[:limit]
    return APIResponse(
        data=CursorPage(
            items=[_dto(record) for record in page],
            next_cursor=str(page[-1].event_seq) if has_more and page else None,
            has_more=has_more,
        ),
        request_id=request_id,
    )


@router.get("/stream")
@http_operation("workspace", "subscribe")
async def stream_session_activity(
    _: Annotated[str, Depends(verify_local_token)],
    service: Annotated[WorkspaceActivityService, Depends(get_workspace_activity_service)],
    sessions: Annotated[SessionService, Depends(get_session_service)],
    jobs: Annotated[JobServiceProtocol, Depends(get_job_service)],
    after: int | None = Query(default=None, ge=0),
):
    return StreamingResponse(
        _stream_session_activity_events(service, sessions, jobs, after=after),
        media_type="application/x-ndjson",
        headers=EVENT_NO_CACHE_HEADERS,
    )


async def _stream_session_activity_events(
    service: WorkspaceActivityService, sessions: SessionService, jobs: JobServiceProtocol, *, after: int | None,
):
    if after is None:
        after = service.latest_cursor()
        active = jobs.running_thread_jobs()
        for session_id, thread_id, job_id in active:
            yield encode_event("active_thread", {"session_id": session_id, "thread_id": thread_id, "job_id": job_id})
        yield encode_event("ready", {"cursor": after})
    async with aclosing(service.stream(after=after)) as stream:
        try:
            async for record in stream:
                if record is None:
                    yield EVENT_HEARTBEAT
                    continue
                payload = SessionActivityEventDTO(
                    **_dto(record).model_dump(), session=await sessions.activity_session_summary(record.session_id),
                )
                yield encode_event("session_activity", payload, id=record.event_seq)
        except WorkspaceActivityCursorGoneError as error:
            yield encode_event("cursor_gone", {"message": str(error)})
