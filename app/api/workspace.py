from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Annotated

from boxteam_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import ValidationError

from app.api.deps import (
    get_workspace_file_watch_service,
    get_workspace_service,
    verify_local_token,
)
from app.api.errors import forbidden_http_error, state_conflict_http_error
from app.api.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.api.workspace_file_response import WorkspaceFileResponse
from app.core.exceptions import ForbiddenError
from app.core.failures import failure_detail, report_failure
from app.core.resource_uri import parse_resource_uri
from app.core.shielded_cleanup import run_sync_shielded
from app.protocol.codecs.workspace_events import (
    file_change_batch_to_json,
    file_change_batch_to_proto,
    sse_error_to_json,
    sse_error_to_proto,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import SseErrorDTO, event_responses
from app.schemas.internal_v2.workspace import (
    WorkspaceContextDTO,
    WorkspaceDTO,
    WorkspaceFileChangeBatchDTO,
    WorkspaceFileContentDTO,
    WorkspaceFileCopyRequest,
    WorkspaceFileCreateRequest,
    WorkspaceFilePasteRequest,
    WorkspaceFileReferencesDTO,
    WorkspaceFileReferencesRequest,
    WorkspaceFileRevealDTO,
    WorkspaceFileRootsDTO,
    WorkspaceFileScope,
    WorkspaceFileUpdateRequest,
    WorkspaceFileWatchRequest,
    WorkspaceIndexRebuildDTO,
    WorkspaceIndexStatusDTO,
)
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceFileListDTO,
    WorkspaceFileMutationIntentDTO,
    WorkspaceFileOperationReceiptDTO,
    WorkspaceFileOperationStatusDTO,
)
from app.services.business.session_navigation.operations_service import (
    local_navigation_scope,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileChangeBatch,
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files.events import file_events
from app.services.infrastructure.workspace_files.filesystem import (
    file_access_error_detail,
)
from app.services.infrastructure.workspace_files.store import (
    WorkspaceFileOperationConflictError,
)
from app.services.infrastructure.workspace_service import (
    WorkspaceFileConflictError,
    WorkspaceService,
)

router = APIRouter(prefix="/workspace", tags=["workspace"])


def _file_operation_error(error: Exception) -> HTTPException:
    """工作区文件写操作的统一异常翻译。

    create/paste/copy/upload 四个入口逐字重复同一套映射，这里收敛为唯一实现；
    判定顺序与原有 except 子句顺序一致（子类优先，OSError 兜底落 500）。
    """
    if isinstance(error, ValidationError):
        # 内部结构损坏不能落成参数400或将input_value复制到普通错误。
        raise error
    if isinstance(error, FileNotFoundError):
        return HTTPException(status_code=404, detail=file_access_error_detail(error))
    if isinstance(error, FileExistsError):
        return HTTPException(status_code=409, detail=file_access_error_detail(error))
    if isinstance(error, WorkspaceFileOperationConflictError):
        return state_conflict_http_error(error)
    if isinstance(error, ForbiddenError):
        return forbidden_http_error(error)
    if isinstance(error, PermissionError):
        return HTTPException(status_code=403, detail=file_access_error_detail(error))
    if isinstance(error, (NotADirectoryError, ValueError)):
        return HTTPException(status_code=400, detail=file_access_error_detail(error))
    return HTTPException(status_code=500, detail=file_access_error_detail(error))


@router.get("/files/roots", response_model=APIResponse[WorkspaceFileRootsDTO])
async def get_workspace_file_roots(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
):
    return APIResponse(data=await workspace_service.file_roots(), request_id=request_id)


@router.post("/files/references", response_model=APIResponse[WorkspaceFileReferencesDTO])
async def resolve_workspace_file_references(
    payload: WorkspaceFileReferencesRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
):
    try:
        return APIResponse(data=await workspace_service.file_references(payload.paths), request_id=request_id)
    except (ValueError, OSError, ForbiddenError) as error:
        raise _file_operation_error(error) from error


@router.post(
    "/files/events",
    response_class=StreamingResponse,
    summary="订阅工作区和快捷路径文件变更",
    responses=event_responses(
        "文件变更事件流",
        {
            "changes": WorkspaceFileChangeBatchDTO,
            "error": SseErrorDTO,
        },
    ),
)
async def stream_workspace_file_events(
    payload: WorkspaceFileWatchRequest,
    _: str = Depends(verify_local_token),
    watch_service: WorkspaceFileWatchService = Depends(
        get_workspace_file_watch_service
    ),
    *,
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
):
    try:
        cursor = payload.after_event_id
        if cursor is None:
            cursor = await asyncio.to_thread(workspace_service.file_operations.store.latest_event_id)
            payload = payload.model_copy(update={"after_event_id": cursor})
        source = await asyncio.to_thread(open_workspace_file_events, payload, watch_service, workspace_service)
    except (OSError, RuntimeError) as error:
        detail = report_failure(error, detail=failure_detail(error, stage="workspace-files-open", label="文件订阅失败"))
        raise HTTPException(500, detail=detail) from error
    return StreamingResponse(
        source,
        media_type="application/x-ndjson",
        headers={**EVENT_NO_CACHE_HEADERS, "X-Workspace-File-Cursor": str(cursor)},
    )


def open_workspace_file_events(
    payload: WorkspaceFileWatchRequest,
    watch_service: WorkspaceFileWatchService,
    workspace_service: WorkspaceService,
) -> AsyncIterator[str]:
    try:
        references = {workspace_service.file_paths.workspace: workspace_service.file_paths.workspace_uri}
        watch_paths = []
        for value in payload.paths:
            native, uri = workspace_service.file_paths.resolve(value, materialize=False, require_directory=True)
            references[native] = uri
            # 附件 locator 位于原工作区 watcher 内；工作副本释放不使订阅失效。
            if parse_resource_uri(uri).kind != "attachments":
                watch_paths.append(str(native))
        roots = watch_service.resolve_watch_roots(watch_paths)
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=file_access_error_detail(error)) from error
    except (NotADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error

    def encode_changes(batch: WorkspaceFileChangeBatch) -> str:
        data = file_change_batch_to_json(
            file_change_batch_to_proto(
                {
                    "overflow": batch.overflow,
                    "directories": [item.model_dump() for item in batch.directories],
                    "event_id": batch.event_id,
                    "invalidated_roots": list(batch.invalidated_roots),
                    "snapshots": [item.model_dump() for item in batch.snapshots],
                    "changes": [
                        {"kind": change.kind, "path": change.path}
                        for change in batch.changes
                    ],
                }
            )
        )
        return encode_event("changes", data)

    async def generate():
        try:
            async with aclosing(
                stream_events_with_heartbeat(
                    file_events(workspace_service.file_operations, watch_service, roots, payload.after_event_id, references),
                    heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
                    close_source_on_exit=True,
                )
            ) as stream:
                async for batch in stream:
                    if isinstance(batch, str):
                        yield batch
                        continue
                    if batch.error is not None:
                        data = sse_error_to_json(sse_error_to_proto(batch.error))
                        yield encode_event("error", data)
                        return
                    yield await run_sync_shielded(encode_changes, batch)
        except (OSError, RuntimeError) as error:
            message = report_failure(error, detail=failure_detail(error, stage="workspace-files-stream", label="文件订阅失败"))
            data = sse_error_to_json(sse_error_to_proto(message))
            yield encode_event("error", data)

    return generate()


@router.get("", response_model=APIResponse[WorkspaceDTO], summary="获取当前工作区信息")
async def get_workspace(
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    result = await workspace_service.get()
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/context",
    response_model=APIResponse[WorkspaceContextDTO],
    summary="获取工作区上下文",
)
async def get_workspace_context(
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    result = await workspace_service.get_context()
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/index",
    response_model=APIResponse[WorkspaceIndexStatusDTO],
    summary="获取工作区索引状态",
)
async def get_workspace_index(
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    result = await workspace_service.get_index_status()
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/index/rebuild",
    response_model=APIResponse[WorkspaceIndexRebuildDTO],
    summary="重建工作区索引",
)
async def rebuild_workspace_index(
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    result = await workspace_service.rebuild_index()
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/files",
    response_model=APIResponse[WorkspaceFileListDTO],
    summary="获取工作区文件树目录",
)
async def list_workspace_files(
    path: str = Query(default="", description="相对工作区根目录的目录路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    limit: int | None = Query(
        default=None,
        ge=1,
        le=1000,
        description="单个目录最多返回的子项数量",
    ),
    cursor: str | None = Query(
        default=None,
        min_length=1,
        max_length=2048,
        description="继续读取同一目录下一页的游标",
    ),
    complete: bool = Query(default=False, description="完整读取单层目录；不能与 limit 或 cursor 同时使用"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.list_files(
            path=path,
            scope=scope,
            limit=limit,
            cursor=cursor,
            complete=complete,
        )
    except WorkspaceFileOperationConflictError as error:
        raise state_conflict_http_error(error) from error
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=file_access_error_detail(error)) from error
    except (NotADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/files/content",
    response_model=APIResponse[WorkspaceFileContentDTO],
    summary="获取工作区文件预览内容",
)
async def get_workspace_file_content(
    path: str = Query(description="相对工作区根目录或绝对文件系统文件路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.get_file_content(path=path, scope=scope)
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except (IsADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.head(
    "/files/raw",
    response_class=FileResponse,
    summary="读取工作区原始文件响应头，不传输正文",
)
@router.get(
    "/files/raw",
    response_class=FileResponse,
    summary="获取工作区原始文件",
    description="完整 GET 允许私有缓存但每次复用前校验 ETag；未修改返回空正文304。Range及失败响应禁止缓存。",
    responses={304: {"description": "当前授权及目标校验通过，stat弱ETag未变，无响应正文"}},
)
async def get_workspace_raw_file(
    path: str = Query(description="相对工作区根目录或绝对文件系统文件路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        download = await asyncio.to_thread(workspace_service.prepare_file_download,
            path=path,
            scope=scope,
            archive_directory=False,
        )
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except (IsADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    return WorkspaceFileResponse(download, disposition="inline", preview_owner=workspace_service.workspace_id)


@router.get(
    "/files/download",
    response_class=FileResponse,
    summary="下载工作区文件或目录",
)
async def download_workspace_file_entry(
    path: str = Query(description="需要下载的文件或目录路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        download = await asyncio.to_thread(workspace_service.prepare_file_download, path=path, scope=scope)
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except (IsADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    return WorkspaceFileResponse(download, disposition="attachment")


@router.put(
    "/files/content",
    response_model=APIResponse[WorkspaceFileContentDTO],
    summary="保存工作区文本文件",
)
async def update_workspace_file_content(
    payload: WorkspaceFileUpdateRequest,
    path: str = Query(description="相对工作区根目录或绝对文件系统文件路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.update_file_content(
            path=path,
            content=payload.content,
            expected_revision=payload.expected_revision,
            scope=scope,
        )
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except WorkspaceFileConflictError as error:
        raise state_conflict_http_error(error) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except (IsADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/files/entries",
    response_model=APIResponse[WorkspaceFileOperationReceiptDTO],
    status_code=202,
    summary="在目录中创建文件或文件夹",
)
async def create_workspace_file_entry(
    payload: WorkspaceFileCreateRequest,
    path: str = Query(default="", description="目标目录路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.create_file_entry(
            directory_path=path,
            scope=scope,
            name=payload.name,
            kind=payload.kind,
            intent=payload.intent,
            actor=local_navigation_scope(workspace_service.workspace_id).actor,
        )
    except (ForbiddenError, OSError, ValueError, WorkspaceFileOperationConflictError) as error:
        raise _file_operation_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/files/paste",
    response_model=APIResponse[WorkspaceFileOperationReceiptDTO],
    status_code=202,
    summary="把剪贴板路径对应的文件或目录复制到目标目录",
)
async def paste_workspace_file_entries(
    payload: WorkspaceFilePasteRequest,
    path: str = Query(default="", description="目标目录路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.paste_file_entries(
            directory_path=path,
            scope=scope,
            source_paths=payload.source_paths,
            intent=payload.intent,
            actor=local_navigation_scope(workspace_service.workspace_id).actor,
        )
    except (ForbiddenError, OSError, ValueError, WorkspaceFileOperationConflictError) as error:
        raise _file_operation_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/files/copy",
    response_model=APIResponse[WorkspaceFileOperationReceiptDTO],
    status_code=202,
    summary="在工作区主机内复制文件或目录",
)
async def copy_workspace_file_entry(
    payload: WorkspaceFileCopyRequest,
    path: str = Query(default="", description="目标目录路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.copy_file_entry(
            directory_path=path,
            scope=scope,
            source_path=payload.source_path,
            source_scope=payload.source_scope,
            intent=payload.intent,
            actor=local_navigation_scope(workspace_service.workspace_id).actor,
        )
    except (ForbiddenError, OSError, ValueError, WorkspaceFileOperationConflictError) as error:
        raise _file_operation_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/files/upload",
    response_model=APIResponse[WorkspaceFileOperationReceiptDTO],
    status_code=202,
    summary="上传本地文件到工作区目录",
)
async def upload_workspace_file_entries(
    files: list[UploadFile] = File(min_length=1, max_length=100),
    relative_paths: list[str] = Form(min_length=1, max_length=100),
    intent: str = Form(description="与其它文件入口相同的 JSON mutation intent"),
    path: str = Query(default="", description="目标目录路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    if len(files) != len(relative_paths):
        raise HTTPException(status_code=400, detail="上传文件与相对路径数量不一致")
    try:
        parsed_intent = WorkspaceFileMutationIntentDTO.model_validate_json(intent)
    except ValidationError as error:
        detail = failure_detail(error, stage="file-upload-intent", label="上传文件操作意图无效")
        # extra字段名及validator上下文也可能是原生位置；只公布固定规则类别。
        rules = ",".join(sorted({item["type"] for item in error.errors(
            include_input=False, include_context=False, include_url=False,
        )}))
        raise HTTPException(status_code=400, detail=f"{detail}, rules={rules}") from error
    try:
        result = await workspace_service.upload_file_entries(
            directory_path=path,
            scope=scope,
            intent=parsed_intent,
            actor=local_navigation_scope(workspace_service.workspace_id).actor,
            entries=[
                (relative_path, upload.file)
                for upload, relative_path in zip(files, relative_paths, strict=True)
            ],
        )
    except (ForbiddenError, OSError, ValueError, WorkspaceFileOperationConflictError) as error:
        raise _file_operation_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/files/operations", response_model=APIResponse[WorkspaceFileOperationStatusDTO], summary="查询原文件操作的持久受理和逐项效果")
async def get_workspace_file_operations(
    operation_id: Annotated[list[str], Query(min_length=1, max_length=100)],
    expected_workspace_id: Annotated[str, Query(min_length=1)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
):
    if expected_workspace_id != workspace_service.workspace_id:
        raise HTTPException(status_code=409, detail="原文件 operation 的工作区 owner 与当前 route 不一致，禁止改投")
    try:
        result = workspace_service.file_operations.status(operation_id, actor=local_navigation_scope(workspace_service.workspace_id).actor)
    except ValidationError:
        raise
    except KeyError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=400, detail=report_failure(error, detail=file_access_error_detail(error))) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/files/reveal",
    response_model=APIResponse[WorkspaceFileRevealDTO],
    summary="在工作区主机的系统文件管理器中显示路径",
)
async def reveal_workspace_file_entry(
    path: str = Query(default="", description="需要显示的路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await asyncio.to_thread(workspace_service.reveal_file_entry, path=path, scope=scope)
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=file_access_error_detail(error)) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except ValueError as error:
        # 路径形态非法来自查询参数，属于客户端输入错误。
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    except (RuntimeError, OSError) as error:
        # 缺少系统文件管理器或 Popen 失败属于本机环境故障。
        raise HTTPException(status_code=500, detail=file_access_error_detail(error)) from error
    return APIResponse(
        data=WorkspaceFileRevealDTO(path=str(result)),
        request_id=request_id,
    )
