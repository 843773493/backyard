"""当前工作区持久任务的管理接口；Gateway 只转发。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, TypeVar

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from pydantic_core import PydanticSerializationError

from app.abstractions.state_conflict import ClientStateConflictError
from app.api.deps import get_persistent_task_service, verify_local_token
from app.api.errors import (
    client_error_message,
    not_found_http_error,
    state_conflict_http_error,
)
from app.core.exceptions import NotFoundError
from app.core.shielded_cleanup import run_sync_shielded
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.persistent_task import (
    PersistentTaskChangedDTO,
    PersistentTaskCheckRequest,
    PersistentTaskControlRequest,
    PersistentTaskCreateRequest,
    PersistentTaskDTO,
    PersistentTaskListDTO,
    PersistentTaskNotificationRequest,
    PersistentTaskRunDetailDTO,
    PersistentTaskRunDTO,
    PersistentTaskRunListDTO,
    PersistentTaskUpdateRequest,
    TaskLifecycle,
    TaskListKind,
    TaskListView,
)
from app.schemas.internal_v2.sse import SseErrorDTO, event_responses
from app.services.business.persistent_task_service import PersistentTaskService

router = APIRouter(prefix="/persistent-tasks", tags=["persistent-tasks"], dependencies=[Depends(verify_local_token)])
Result = TypeVar("Result")
TaskService = Annotated[PersistentTaskService, Depends(get_persistent_task_service)]
RequestId = Annotated[str, Depends(get_request_id)]


async def _apply(operation: Callable[[], Awaitable[Result]]) -> Result:
    try:
        return await operation()
    except ClientStateConflictError as error:
        raise state_conflict_http_error(error) from error
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except (ValidationError, PydanticSerializationError):
        raise
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("", response_model=APIResponse[PersistentTaskListDTO])
@http_operation("workspace", "read")
def list_tasks(request_id: RequestId, service: TaskService, session_id: str | None = None,
               view: TaskListView = "all", before: str | None = None, lifecycle: TaskLifecycle | None = None,
               kind: TaskListKind | None = None):
    try:
        return APIResponse(data=service.snapshot(session_id, view=view, before=before, lifecycle=lifecycle, kind=kind),
                           request_id=request_id)
    except (KeyError, NotFoundError) as error:
        raise not_found_http_error(error) from error
    except (ValidationError, PydanticSerializationError):
        raise
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("", response_model=APIResponse[PersistentTaskDTO])
@http_operation("workspace", "write")
async def create_task(payload: PersistentTaskCreateRequest, request_id: RequestId,
                      service: TaskService):
    return APIResponse(data=await _apply(lambda: service.create(payload)), request_id=request_id)


@router.get("/events", response_class=StreamingResponse,
            responses=event_responses("持久任务初始快照与精确更新", {
                "snapshot": PersistentTaskListDTO, "changed": PersistentTaskChangedDTO, "error": SseErrorDTO,
            }))
@http_operation("workspace", "subscribe")
async def task_events(service: TaskService, session_id: str | None = None, current: bool = False):
    return StreamingResponse(stream_events_with_heartbeat(
        open_persistent_task_events(service, session_id, current=current), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
        close_source_on_exit=True), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


async def open_persistent_task_events(service: PersistentTaskService, session_id: str | None = None, *, current: bool = False):
    """按工作区或会话交付任务快照、增量事件及间隙恢复快照。"""
    view: TaskListView = "current" if current else "all"
    with service.runtime.events.subscribe(session_id) as (scope, subscription):
        try:
            failures = scope.failures
            snapshot = await scope.read(
                ("snapshot", view, scope.channel.last_sequence, failures),
                lambda: run_sync_shielded(service.snapshot, session_id, view=view),
            )
            yield encode_event("snapshot", snapshot)
            async for delivery in scope.deliveries(subscription, failures):
                event = delivery.event if delivery is not None else None
                if delivery is None or delivery.gap or event.task_id is None:
                    snapshot = await scope.read(
                        ("snapshot", view, scope.channel.last_sequence, scope.failures),
                        lambda: run_sync_shielded(service.snapshot, session_id, view=view),
                    )
                    invalidate = delivery is None or delivery.gap or event.history_invalidated
                    yield encode_event("snapshot", snapshot.model_copy(update={"history_invalidated": invalidate}))
                else:
                    changed = await scope.read(
                        ("changed", delivery.sequence, scope.failures),
                        lambda event=event: run_sync_shielded(service.changed, event.task_id, event.run_id, session_id),
                    )
                    yield encode_event("changed", changed)
        except (KeyError, NotFoundError) as error:
            # 会话已删除时显式结束订阅。
            failure = SseErrorDTO(message=client_error_message(error))
            yield encode_event("error", failure)


@router.get("/{task_id}", response_model=APIResponse[PersistentTaskDTO])
@http_operation("workspace", "read")
def get_task(task_id: str, request_id: RequestId,
             service: TaskService, session_id: str | None = None):
    try:
        return APIResponse(data=service.get(task_id, session_id=session_id), request_id=request_id)
    except KeyError as error:
        raise not_found_http_error(error) from error


@router.put("/{task_id}", response_model=APIResponse[PersistentTaskDTO])
@http_operation("workspace", "write")
async def update_task(task_id: str, payload: PersistentTaskUpdateRequest, request_id: RequestId,
                      service: TaskService):
    return APIResponse(data=await _apply(lambda: service.update(task_id, payload)), request_id=request_id)


@router.post("/{task_id}/control", response_model=APIResponse[PersistentTaskDTO])
@http_operation("workspace", "write")
async def control_task(task_id: str, payload: PersistentTaskControlRequest, request_id: RequestId,
                       service: TaskService):
    return APIResponse(data=await _apply(lambda: service.control(task_id, payload)), request_id=request_id)


@router.post("/{task_id}/checks", response_model=APIResponse[PersistentTaskRunDTO])
@http_operation("workspace", "write")
async def check_task(task_id: str, payload: PersistentTaskCheckRequest, request_id: RequestId,
                     service: TaskService):
    return APIResponse(data=await _apply(lambda: service.check(task_id, payload)), request_id=request_id)


@router.get("/{task_id}/runs", response_model=APIResponse[PersistentTaskRunListDTO])
@http_operation("workspace", "read")
def task_runs(task_id: str, request_id: RequestId,
              service: TaskService, before: str | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 50):
    try:
        return APIResponse(data=service.runs(task_id, before=before, limit=limit), request_id=request_id)
    except KeyError as error:
        raise not_found_http_error(error) from error
    except (ValidationError, PydanticSerializationError):
        raise
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/{task_id}/notifications", response_model=APIResponse[PersistentTaskRunDTO])
@http_operation("workspace", "write")
async def notify_task(task_id: str, payload: PersistentTaskNotificationRequest, request_id: RequestId,
                      service: TaskService):
    return APIResponse(data=await _apply(lambda: service.check(task_id, payload)), request_id=request_id)


@router.get("/{task_id}/runs/{run_id}", response_model=APIResponse[PersistentTaskRunDetailDTO])
@http_operation("workspace", "read")
async def inspect_task_run(task_id: str, run_id: str, request_id: RequestId, service: TaskService):
    return APIResponse(data=await _apply(lambda: service.inspect_run(task_id, run_id)), request_id=request_id)
