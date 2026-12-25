from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import aclosing
from functools import partial
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from google.protobuf import json_format
from pydantic import ValidationError

from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.api.deps import (
    get_derived_execution_service,
    get_job_service,
    get_message_stream_store,
    get_session_service,
    get_session_turn_history_service,
    verify_local_token,
)
from app.api.errors import (
    not_found_http_error,
    state_conflict_error,
    state_conflict_http_error,
)
from app.core.exceptions import NotFoundError
from app.core.phase_observer import observe_phase
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.protocol.codecs.message_stream import (
    message_stream_to_json,
    message_stream_to_proto,
)
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.realtime import REALTIME_MAX_LINE_BYTES
from app.protocol.request_lifetime import cancel_on_client_disconnect
from app.schemas.canonical_params import CanonicalSessionId, CanonicalThreadId
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.message_stream import (
    ComposerPredictionDTO,
    ComposerPredictionRequest,
    MessageStreamSnapshotDTO,
    TranscriptPositionDTO,
    TranscriptSettledDTO,
    TranscriptSnapshotReferenceDTO,
)
from app.schemas.internal_v2.sse import event_responses
from app.schemas.internal_v2.turn import TranscriptContextNoticesDTO
from app.services.business.derived_execution_service import DerivedExecutionService
from app.services.business.session_service import SessionService
from app.services.business.session_turn_history import SessionTurnHistoryService
from app.services.infrastructure.message_stream_store import (
    ComposerPredictionEvent,
    MessageStreamCursorAheadError,
    MessageStreamCursorGoneError,
    MessageStreamError,
    MessageStreamExpiredError,
    MessageStreamNotFoundError,
    MessageStreamRead,
    MessageStreamStore,
)

router = APIRouter(prefix="/sessions", tags=["message-stream"])
MessageStreamEventRecord = Mapping[str, object]
# stream.snapshot 的定位字段只保留在事件信封中，payload 不重复承载。
_SNAPSHOT_ENVELOPE_FIELDS = ("session_id", "thread_id", "turn_id", "turn_stream_id")


async def _message_stream_read_scope() -> AsyncIterator[MessageStreamRead]:
    read = MessageStreamRead()
    with read.scope:
        yield read


MessageStreamReadScope = Annotated[MessageStreamRead, Depends(_message_stream_read_scope)]


@router.post("/{session_id}/threads/{thread_id}/composer-predictions",
             response_model=APIResponse[ComposerPredictionDTO], response_model_exclude_none=True)
async def observe_composer_prediction(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId, body: ComposerPredictionRequest,
    request: Request, response: Response,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    derived: Annotated[DerivedExecutionService, Depends(get_derived_execution_service)],
    jobs: Annotated[JobServiceProtocol, Depends(get_job_service)],
    streams: Annotated[MessageStreamStore, Depends(get_message_stream_store)],
) -> APIResponse[ComposerPredictionDTO]:
    def live():
        source = streams.composer_prediction_event(session_id, thread_id, body.event_id)
        return source if source is not None and jobs.can_start_thread_derivation(session_id, thread_id) else None

    async def claim(source: ComposerPredictionEvent) -> bool:
        return await jobs.claim_idle_thread_derivation(session_id, thread_id, lambda: live() == source)

    response.headers["Cache-Control"] = "no-store"
    try:
        async with cancel_on_client_disconnect(request):
            await observe_phase(request_id, "composer_prediction.before_observe")
            status, suggestion = await derived.observe_composer_prediction(
                session_id, thread_id, live=live, claim=claim, request_key=body.request_key, draft=body.draft,
            )
    finally:
        await observe_phase(request_id, "composer_prediction.request_closed")
    return APIResponse(data=ComposerPredictionDTO(status=status, suggestion=suggestion), request_id=request_id)


async def _admit_read(
    session_id: str, thread_id: str | None, service: SessionService, store: MessageStreamStore, read: MessageStreamRead,
) -> str:
    try:
        if thread_id is None:
            thread_id = await service.resolve_main_thread(session_id)
        await store.admit_public_read(session_id, thread_id, read, admission=service.session_read_admission(session_id))
        return thread_id
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except ClientStateConflictError as error:
        raise state_conflict_error(error) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error


async def _message_stream_thread(
    session_id: CanonicalSessionId,
    service: Annotated[SessionService, Depends(get_session_service)],
    store: Annotated[MessageStreamStore, Depends(get_message_stream_store)],
    read: MessageStreamReadScope,
    thread_id: Annotated[CanonicalThreadId | None, Query()] = None,
) -> str:
    return await _admit_read(session_id, thread_id, service, store, read)


_EXPIRED_RESPONSE = {410: {"description": "消息流原始过程已过期（message_stream_expired）"}}


def _expired_response(error: MessageStreamExpiredError) -> HTTPException:
    return HTTPException(410, detail={
        "code": "message_stream_expired", "message": str(error), "turn_stream_id": error.turn_stream_id,
    })


def _parse_after_seq(after_seq: int | None, last_event_id: str | None) -> int:
    if last_event_id is None:
        return max(after_seq or 0, 0)
    try:
        parsed = int(last_event_id)
    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail="Last-Event-ID 必须是整数 event_seq",
        ) from error
    if after_seq is not None and after_seq != parsed:
        raise HTTPException(status_code=409, detail="after_seq 与 Last-Event-ID 不一致")
    return max(parsed, 0)


def _event_frame(event: MessageStreamEventRecord) -> str:
    value = _public_event_json(event)
    return encode_event(str(value["type"]), value, id=str(value["event_seq"]))


def _bounded_snapshot_frame(event: MessageStreamEventRecord) -> bytes:
    frame = _event_frame({**event, "payload": _transcript_snapshot_payload(event["payload"])}).encode("utf-8")
    # 长度含换行，原 Gateway 要求去掉换行后的 NDJSON 行严格小于上限。
    if len(frame) <= REALTIME_MAX_LINE_BYTES:
        return frame
    reference = TranscriptSnapshotReferenceDTO.model_validate({
        key: event[key] for key in ("turn_id", "turn_stream_id", "event_seq", "job_id") if key in event
    })
    return encode_event("transcript.snapshot_reference", reference, id=str(reference.event_seq)).encode("utf-8")


def _transcript_snapshot_payload(snapshot: Mapping[str, object]) -> dict[str, object]:
    """正文观察只传未交接正文与定位。原诊断快照仍暴露其完整流投影。"""
    calls = snapshot.get("tool_calls", ())
    result_ids = {call["tool_call_id"] for call in calls if call.get("result_anchor")}
    return {
        **snapshot,
        "blocks": [{key: value for key, value in block.items() if key not in {"text", "items"}}
                   if block.get("history_anchor") else block for block in snapshot.get("blocks", ())],
        "tool_calls": [{key: value for key, value in call.items() if key != "arguments"}
                       if call.get("arguments_anchor") else call for call in calls],
        "tool_executions": [{key: value for key, value in execution.items() if key not in {"result", "error"}}
                            if execution["tool_call_id"] in result_ids and execution["status"] != "running"
                            and execution["tool_name"] != "workspace_file_transfer" else execution
                            for execution in snapshot.get("tool_executions", ())],
    }


def _public_event_json(event: MessageStreamEventRecord) -> dict[str, object]:
    """事件流与 HTTP 共用的公共线格式投影。"""
    event_json = message_stream_to_json(message_stream_to_proto(event))
    if event_json["type"] != "stream.snapshot":
        return event_json
    snapshot = _snapshot_projection(event, event_json=event_json).model_dump(
        mode="json", exclude_none=True
    )
    for field_name in _SNAPSHOT_ENVELOPE_FIELDS:
        snapshot.pop(field_name, None)
    return {**event_json, "payload": snapshot}


def _snapshot_projection(
    event: MessageStreamEventRecord,
    *,
    event_json: Mapping[str, object] | None = None,
) -> MessageStreamSnapshotDTO:
    """stream.snapshot 的唯一公共投影：事件帧与 HTTP 快照共用同一份实现。"""
    try:
        if event_json is None:
            event_json = message_stream_to_json(message_stream_to_proto(event))
    except (TypeError, ValueError, json_format.ParseError) as error:
        raise MessageStreamError("消息流快照编解码失败") from error
    payload = event_json["payload"]
    if not isinstance(payload, Mapping):
        raise MessageStreamError("消息流快照编解码结果不是对象")
    source = event.get("payload")
    if not isinstance(source, Mapping):
        raise MessageStreamError("消息流快照源数据不是对象")
    projected = dict(payload)
    # 快照序号、尝试次数和可恢复性是存储状态的标量来源；protobuf JSON 为零值
    # 省略它们，公共 DTO 仍需把同一真实值明确返回。
    projected.update(
        {
            "session_id": event["session_id"],
            "thread_id": event["thread_id"],
            "turn_id": event["turn_id"],
            "turn_stream_id": event["turn_stream_id"],
            "snapshot_seq": source["snapshot_seq"],
            "current_attempt": source["current_attempt"],
            "resumable": source["resumable"],
            "stream_status": source["stream_status"],
            "agent_loop_status": source["agent_loop_status"],
        }
    )
    try:
        return MessageStreamSnapshotDTO.model_validate(projected)
    except ValidationError as error:
        raise MessageStreamError("消息流快照不符合公共 DTO") from error


def _public_snapshot(
    *,
    session_id: CanonicalSessionId,
    turn_id: str,
    turn_stream_id: str,
    snapshot: Mapping[str, object],
) -> MessageStreamSnapshotDTO:
    """通过 v1 编解码边界返回快照，避免内部 checkpoint 字段泄漏。"""
    event = {
        "event_id": f"snapshot_{turn_stream_id}_{snapshot['snapshot_seq']}",
        "session_id": session_id,
        "thread_id": snapshot["thread_id"],
        "turn_id": turn_id,
        "turn_stream_id": turn_stream_id,
        "event_seq": int(snapshot["snapshot_seq"]),
        "type": "stream.snapshot",
        "payload": snapshot,
    }
    return _snapshot_projection(event)


async def _stream_message_events(
    records: AsyncIterator[MessageStreamEventRecord | TranscriptPositionDTO | TranscriptSettledDTO | TranscriptContextNoticesDTO],
    *,
    request: Request,
    heartbeat_interval_seconds: float = EVENT_HEARTBEAT_INTERVAL_SECONDS,
    bounded_transcript: bool = False,
) -> AsyncIterator[str | bytes]:
    """消息事件与结构化心跳共用取消和收尾。"""
    async with aclosing(
        stream_events_with_heartbeat(
            records,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            close_source_on_exit=True,
            is_disconnected=request.is_disconnected,
        )
    ) as stream:
        async for item in stream:
            if isinstance(item, str):
                yield item
                continue
            if isinstance(item, TranscriptPositionDTO):
                yield encode_event("transcript.history_version", item)
                continue
            if isinstance(item, TranscriptContextNoticesDTO):
                yield encode_event("transcript.context_notices", item)
                continue
            if isinstance(item, TranscriptSettledDTO):
                yield encode_event("transcript.settled", item.model_dump(mode="json", exclude_none=True))
                continue
            # 恢复快照包含整轮正文，严格协议投影不能占住事件循环。
            if item.get("type") == "stream.snapshot":
                yield await asyncio.to_thread(_bounded_snapshot_frame if bounded_transcript else _event_frame, item)
            else:
                yield _event_frame(item)

@router.get(
    "/{session_id}/threads/{thread_id}/transcript/events",
    response_class=StreamingResponse,
    responses=event_responses("Thread 正文、索引版本与调度收敛", {
        "transcript.history_version": TranscriptPositionDTO, "transcript.settled": TranscriptSettledDTO,
        "transcript.context_notices": TranscriptContextNoticesDTO,
        "transcript.snapshot_reference": TranscriptSnapshotReferenceDTO,
    }),
)
async def thread_transcript_events(
    session_id: CanonicalSessionId,
    thread_id: CanonicalThreadId,
    request: Request,
    _: Annotated[str, Depends(verify_local_token)],
    service: Annotated[SessionService, Depends(get_session_service)],
    history: Annotated[SessionTurnHistoryService, Depends(get_session_turn_history_service)],
    store: Annotated[MessageStreamStore, Depends(get_message_stream_store)],
    read_scope: MessageStreamReadScope,
    turn_stream_id: Annotated[str | None, Query(max_length=64)] = None,
    after_seq: Annotated[int, Query(ge=0)] = 0,
) -> StreamingResponse:
    await _admit_read(session_id, thread_id, service, store, read_scope)
    if after_seq and not turn_stream_id:
        raise HTTPException(400, detail="Thread 正文续点需要 turn_stream_id")

    return StreamingResponse(
        _stream_message_events(read_scope.observe(store.thread_records(
            session_id=session_id, thread_id=thread_id, turn_stream_id=turn_stream_id, after_seq=after_seq,
            read_history_version=partial(history.transcript_version, session_id, thread_id),
            read_context_notices=partial(history.transcript_context_notices, session_id, thread_id),
        )), request=request, bounded_transcript=True),
        media_type="application/x-ndjson",
        headers=EVENT_NO_CACHE_HEADERS,
    )


@router.get(
    "/{session_id}/threads/{thread_id}/history/events",
    response_class=StreamingResponse,
    responses=event_responses("Thread 已提交历史版本", {
        "transcript.history_version": TranscriptPositionDTO,
    }),
)
async def thread_history_events(
    session_id: CanonicalSessionId,
    thread_id: CanonicalThreadId,
    request: Request,
    _: Annotated[str, Depends(verify_local_token)],
    service: Annotated[SessionService, Depends(get_session_service)],
    history: Annotated[SessionTurnHistoryService, Depends(get_session_turn_history_service)],
    store: Annotated[MessageStreamStore, Depends(get_message_stream_store)],
    read_scope: MessageStreamReadScope,
) -> StreamingResponse:
    await _admit_read(session_id, thread_id, service, store, read_scope)
    return StreamingResponse(
        _stream_message_events(read_scope.observe(store.thread_records(
            session_id=session_id, thread_id=thread_id, turn_stream_id=None, after_seq=0,
            read_history_version=partial(history.transcript_version, session_id, thread_id),
            history_only=True,
        )), request=request),
        media_type="application/x-ndjson",
        headers=EVENT_NO_CACHE_HEADERS,
    )


@router.get(
    "/{session_id}/turns/{turn_id}/message-stream",
    response_class=StreamingResponse,
    summary="订阅 Turn 消息流",
    responses=_EXPIRED_RESPONSE,
)
async def stream_message_events(
    session_id: CanonicalSessionId,
    turn_id: str,
    request: Request,
    read_scope: MessageStreamReadScope,
    turn_stream_id: str | None = Query(default=None),
    execution_id: str | None = Query(default=None),
    after_seq: int | None = Query(default=None, ge=0),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    thread_id: str = Depends(_message_stream_thread),
    store: MessageStreamStore = Depends(get_message_stream_store),  # noqa: B008
    jobs: JobServiceProtocol = Depends(get_job_service),  # noqa: B008
):
    cursor = _parse_after_seq(after_seq, last_event_id)
    try:
        writer = await store.open_existing(
            session_id=session_id,
            turn_id=turn_id,
            thread_id=thread_id,
            turn_stream_id=turn_stream_id, execution_id=execution_id, read_scope=read_scope.scope,
        )
    except (KeyError, NotFoundError) as error:
        # 会话不存在由 catalog 解析器抛 KeyError，不能落成无上下文 500。
        raise not_found_http_error(error) from error
    except MessageStreamNotFoundError as error:
        if turn_stream_id is None:
            active = await jobs.thread_control_snapshot(session_id, thread_id)
            if active.job_id is not None and active.turn_id == turn_id and (
                execution_id is None or active.execution_id == execution_id
            ):
                raise HTTPException(503, detail={
                    "code": "message_stream_not_ready", "message": "已受理执行的消息流尚未建立",
                }) from error
        raise HTTPException(404, detail=str(error)) from error
    except MessageStreamExpiredError as error:
        raise _expired_response(error) from error
    except (MessageStreamError, FileNotFoundError) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error

    try:
        # 越界游标必须在建流前 fail-closed：异常一旦落到 StreamingResponse 内部就
        # 会变成裸 500，客户端拿不到明确的 400 就只会带着同一个坏游标重连。
        await store.require_cursor_reachable(
            turn_stream_id=writer.turn_stream_id,
            after_seq=cursor,
        )
    except MessageStreamCursorAheadError as error:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "message_stream_cursor_ahead",
                "message": str(error),
                "turn_stream_id": error.turn_stream_id,
                "after_seq": error.after_seq,
                "high_water_seq": error.high_water_seq,
            },
        ) from error

    return StreamingResponse(
        _stream_message_events(
            read_scope.observe(store.stream_records(
                session_id=session_id,
                turn_stream_id=writer.turn_stream_id,
                after_seq=cursor,
            )),
            request=request,
            heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
        ),
        media_type="application/x-ndjson",
        headers={
            **EVENT_NO_CACHE_HEADERS,
            "X-Message-Stream-ID": writer.turn_stream_id,
            "X-Request-ID": request_id,
        },
    )


@router.get(
    "/{session_id}/turns/{turn_id}/message-stream/snapshot",
    response_model=APIResponse[MessageStreamSnapshotDTO],
    response_model_exclude_none=True,
    summary="获取 Turn 消息流快照",
    responses=_EXPIRED_RESPONSE,
)
async def get_message_stream_snapshot(
    session_id: CanonicalSessionId,
    turn_id: str,
    read_scope: MessageStreamReadScope,
    turn_stream_id: str | None = Query(default=None),
    execution_id: str | None = Query(default=None),
    transcript: bool = Query(default=False),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    thread_id: str = Depends(_message_stream_thread),
    store: MessageStreamStore = Depends(get_message_stream_store),  # noqa: B008
):
    try:
        writer = await store.open_existing(
            session_id=session_id,
            turn_id=turn_id,
            thread_id=thread_id,
            turn_stream_id=turn_stream_id, execution_id=execution_id, read_scope=read_scope.scope,
        )
        snapshot = await store.get_state(writer.turn_stream_id)
    except (KeyError, NotFoundError) as error:
        # 会话不存在由 catalog 解析器抛 KeyError，不能落成无上下文 500。
        raise not_found_http_error(error) from error
    except MessageStreamExpiredError as error:
        raise _expired_response(error) from error
    except (MessageStreamError, FileNotFoundError) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return APIResponse(
        data=await asyncio.to_thread(
            _public_snapshot,
            session_id=session_id,
            turn_id=turn_id,
            turn_stream_id=writer.turn_stream_id,
            snapshot=_transcript_snapshot_payload(snapshot) if transcript else snapshot,
        ),
        request_id=request_id,
    )


@router.get(
    "/{session_id}/turns/{turn_id}/message-stream/events",
    response_model=APIResponse[list[MessageStreamEventRecord]],
    summary="获取 Turn 消息流事件",
    responses={410: {"description": "消息流原始过程已过期（message_stream_expired）或事件游标已裁剪（message_stream_cursor_gone）"}},
)
async def list_message_stream_events(
    session_id: CanonicalSessionId,
    turn_id: str,
    read_scope: MessageStreamReadScope,
    turn_stream_id: str | None = Query(default=None),
    execution_id: str | None = Query(default=None),
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=1000, ge=1, le=5000),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    thread_id: str = Depends(_message_stream_thread),
    store: MessageStreamStore = Depends(get_message_stream_store),  # noqa: B008
):
    try:
        writer = await store.open_existing(
            session_id=session_id,
            turn_id=turn_id,
            thread_id=thread_id,
            turn_stream_id=turn_stream_id,
            execution_id=execution_id,
            read_scope=read_scope.scope,
        )
        events = await store.list_events(
            session_id=session_id,
            turn_stream_id=writer.turn_stream_id,
            after_seq=after_seq,
            limit=limit,
        )
    except MessageStreamExpiredError as error:
        raise _expired_response(error) from error
    except MessageStreamCursorGoneError as error:
        raise HTTPException(
            status_code=410,
            detail={
                "code": "message_stream_cursor_gone",
                "message": str(error),
                "turn_stream_id": error.turn_stream_id,
                "first_seq": error.first_seq,
            },
        ) from error
    except MessageStreamCursorAheadError as error:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "message_stream_cursor_ahead",
                "message": str(error),
                "turn_stream_id": error.turn_stream_id,
                "after_seq": error.after_seq,
                "high_water_seq": error.high_water_seq,
            },
        ) from error
    except (KeyError, NotFoundError) as error:
        # 会话不存在由 catalog 解析器抛 KeyError，不能落成无上下文 500。
        raise not_found_http_error(error) from error
    except (MessageStreamError, FileNotFoundError) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return APIResponse(
        data=await asyncio.to_thread(lambda: [_public_event_json(event) for event in events]),
        request_id=request_id,
    )
