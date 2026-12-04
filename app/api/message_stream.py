from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import aclosing
from typing import Annotated

from boxteam_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from google.protobuf import json_format
from pydantic import ValidationError

from app.abstractions.job_service import JobServiceProtocol
from app.api.deps import (
    get_job_service,
    get_message_stream_store,
    get_session_service,
    verify_local_token,
)
from app.api.errors import not_found_http_error
from app.api.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.core.exceptions import NotFoundError
from app.protocol.codecs.message_stream import (
    message_stream_to_json,
    message_stream_to_proto,
)
from app.schemas.canonical_params import CanonicalSessionId, CanonicalThreadId
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.message_stream import MessageStreamSnapshotDTO
from app.services.business.session_service import SessionService
from app.services.infrastructure.message_stream_store import (
    MessageStreamCursorAheadError,
    MessageStreamCursorGoneError,
    MessageStreamError,
    MessageStreamNotFoundError,
    MessageStreamStore,
)

router = APIRouter(prefix="/sessions", tags=["message-stream"])
MessageStreamEventRecord = Mapping[str, object]
# stream.snapshot 的定位字段只保留在事件信封中，payload 不重复承载。
_SNAPSHOT_ENVELOPE_FIELDS = ("session_id", "thread_id", "turn_id", "turn_stream_id")


async def _message_stream_thread(
    session_id: CanonicalSessionId,
    service: Annotated[SessionService, Depends(get_session_service)],
    thread_id: Annotated[CanonicalThreadId | None, Query()] = None,
) -> str:
    """Session-only 产品入口先解析权威 main，再进入严格的流读取链。"""
    try:
        if thread_id is None:
            return await service.resolve_main_thread(session_id)
        return await service.resolve_thread(session_id, thread_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error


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
    records: AsyncIterator[MessageStreamEventRecord],
    *,
    request: Request,
    heartbeat_interval_seconds: float = EVENT_HEARTBEAT_INTERVAL_SECONDS,
) -> AsyncIterator[str]:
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
            # 恢复快照包含整轮正文，严格协议投影不能占住事件循环。
            if item.get("type") == "stream.snapshot":
                yield await asyncio.to_thread(_event_frame, item)
            else:
                yield _event_frame(item)


@router.get(
    "/{session_id}/message-streams/availability",
    response_model=APIResponse[dict[str, str]],
    summary="查询 Turn 已持久化的消息流",
)
async def get_message_stream_availability(
    session_id: CanonicalSessionId,
    turn_ids: list[str] = Query(min_length=1, max_length=4),  # noqa: B008
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    thread_id: str = Depends(_message_stream_thread),
    store: MessageStreamStore = Depends(get_message_stream_store),  # noqa: B008
):
    try:
        streams = await store.existing_stream_ids(
            session_id=session_id,
            thread_id=thread_id,
            turn_ids=list(dict.fromkeys(turn_ids)),
        )
    except (KeyError, NotFoundError) as error:
        # 存储层先按 session_id 解析物理目录，会话缺失时抛 KeyError。
        raise not_found_http_error(error) from error
    return APIResponse(data=streams, request_id=request_id)


@router.get(
    "/{session_id}/turns/{turn_id}/message-stream",
    response_class=StreamingResponse,
    summary="订阅 Turn 消息流",
)
async def stream_message_events(
    session_id: CanonicalSessionId,
    turn_id: str,
    request: Request,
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
            turn_stream_id=turn_stream_id, execution_id=execution_id,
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
            store.stream_records(
                session_id=session_id,
                turn_stream_id=writer.turn_stream_id,
                after_seq=cursor,
            ),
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
)
async def get_message_stream_snapshot(
    session_id: CanonicalSessionId,
    turn_id: str,
    turn_stream_id: str | None = Query(default=None),
    execution_id: str | None = Query(default=None),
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
            turn_stream_id=turn_stream_id, execution_id=execution_id,
        )
        snapshot = await store.get_state(writer.turn_stream_id)
    except (KeyError, NotFoundError) as error:
        # 会话不存在由 catalog 解析器抛 KeyError，不能落成无上下文 500。
        raise not_found_http_error(error) from error
    except (MessageStreamNotFoundError, MessageStreamError, FileNotFoundError) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return APIResponse(
        data=await asyncio.to_thread(
            _public_snapshot,
            session_id=session_id,
            turn_id=turn_id,
            turn_stream_id=writer.turn_stream_id,
            snapshot=snapshot,
        ),
        request_id=request_id,
    )


@router.get(
    "/{session_id}/turns/{turn_id}/message-stream/events",
    response_model=APIResponse[list[MessageStreamEventRecord]],
    summary="获取 Turn 消息流事件",
)
async def list_message_stream_events(
    session_id: CanonicalSessionId,
    turn_id: str,
    turn_stream_id: str | None = Query(default=None),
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
        )
        events = await store.list_events(
            session_id=session_id,
            turn_stream_id=writer.turn_stream_id,
            after_seq=after_seq,
            limit=limit,
        )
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
    except (MessageStreamNotFoundError, MessageStreamError, FileNotFoundError) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return APIResponse(
        data=await asyncio.to_thread(lambda: [_public_event_json(event) for event in events]),
        request_id=request_id,
    )
