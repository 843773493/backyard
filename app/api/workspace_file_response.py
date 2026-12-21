"""Workspace 下载沿用 Starlette 的 Range/响应头实现，收口延迟 I/O 与临时文件生命周期。"""

from __future__ import annotations

import hashlib
import sys
from contextlib import AsyncExitStack
from typing import Literal

import anyio
from anyio import to_thread
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response
from starlette.types import Message, Receive, Scope, Send

from app.api.errors import forbidden_http_error, state_conflict_http_error
from app.core.exceptions import ForbiddenError
from app.core.failures import file_access, file_access_error_detail
from app.core.filesystem import native_io_path
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.services.infrastructure.file_transfers.content import (
    UploadIntegrityError,
)
from app.services.infrastructure.file_transfers.reception import ReceptionConflictError
from app.services.infrastructure.file_transfers.up2k import (
    UploadUpstreamError,
)
from app.services.infrastructure.workspace_files.filesystem import (
    PreparedFileDownload,
)
from app.services.infrastructure.workspace_files.store import (
    WorkspaceFileOperationConflictError,
)


class WorkspaceFileResponse(FileResponse):
    def __init__(self, download: PreparedFileDownload, *, disposition: Literal["inline", "attachment"],
                 preview_owner: str | None = None) -> None:
        self.download = download
        self.preview_owner = preview_owner if disposition == "inline" and not download.temporary else None
        super().__init__(
            native_io_path(download.path),
            stat_result=download.metadata,
            media_type=download.media_type,
            filename=download.filename,
            content_disposition_type=disposition,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        pending_start: Message | None = None

        async def send_file(message: Message) -> None:
            nonlocal pending_start
            if message["type"] == "http.response.start":
                pending_start = message
                return
            # 首次打开、读取失败时尚未发头，TraceMiddleware 可返回原请求的错误。
            if pending_start is not None:
                await send(pending_start)
                pending_start = None
            await send(message)

        # 原生 I/O 必须经过本 owner，不能交给服务器 pathsend 后再失去错误边界。
        extensions = {key: value for key, value in scope.get("extensions", {}).items()
                      if key != "http.response.pathsend"}
        try:
            async with AsyncExitStack() as access:
                if self.download.admission is not None:
                    await access.enter_async_context(self.download.admission())
                with file_access(self.download.uri, "文件传输"):
                    headers = Headers(scope=scope)
                    if scope["method"] == "HEAD":
                        # 与原 GET 核验相同的原生读取权限，只打开而不读取正文。
                        async with await anyio.open_file(self.path, "rb"):
                            pass
                    if self.preview_owner is not None and scope["method"] == "GET" and "range" not in headers:
                        metadata = self.download.metadata
                        # 只散列身份与 stat 观察值；这是弱校验器，不是正文 hash 或保存 CAS。
                        observation = (self.preview_owner, self.download.uri, metadata.st_dev, metadata.st_ino,
                                       metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns)
                        etag = 'W/"' + hashlib.sha256(repr(observation).encode()).hexdigest() + '"'
                        self.headers["ETag"] = etag
                        self.headers["Cache-Control"] = "private, no-cache"
                        self.headers.add_vary_header(
                            "X-Backyard-Workspace-Id, X-Backyard-Target-Gateway-Id, X-Backyard-Gateway-Id, "
                            "X-Local-Token, X-Backyard-Federation-Token, Cookie"
                        )
                        candidates = {value.strip().removeprefix("W/") for value in headers.get("if-none-match", "").split(",")}
                        if "*" in candidates or etag.removeprefix("W/") in candidates:
                            # stat 可见不表示仍可读取；空读打开检查当前权限，不读取正文。
                            async with await anyio.open_file(self.path, "rb"):
                                pass
                            await Response(status_code=304, headers={key: self.headers[key]
                                for key in ("ETag", "Cache-Control", "Vary")})(scope, receive, send)
                            return
                    await super().__call__({**scope, "extensions": extensions}, receive, send_file)
        finally:
            if self.download.temporary:
                primary_error = sys.exception()
                try:
                    with anyio.CancelScope(shield=True), file_access(self.download.uri, "临时文件清理"):
                        await to_thread.run_sync(native_io_path(self.download.path).unlink)
                except OSError as cleanup_error:
                    if primary_error is not None:
                        raise BaseExceptionGroup("文件传输失败且临时文件清理失败", [primary_error, cleanup_error]) from None
                    raise


def file_operation_http_error(error: Exception) -> HTTPException:
    """工作区文件写操作的统一异常翻译。

    create/paste/copy/upload 四个入口逐字重复同一套映射，这里收敛为唯一实现；
    判定顺序与原有 except 子句顺序一致（子类优先，OSError 兜底落 500）。
    """
    if isinstance(error, ValidationError):
        # 内部结构损坏不能落成参数400或将input_value复制到普通错误。
        raise error
    if isinstance(error, KeyError):
        return HTTPException(status_code=404, detail="文件传输或条目不存在")
    if isinstance(error, UploadUpstreamError):
        return HTTPException(status_code=502, detail=str(error))
    if isinstance(error, FileNotFoundError):
        return HTTPException(status_code=404, detail=file_access_error_detail(error))
    if isinstance(error, FileExistsError):
        return HTTPException(status_code=409, detail=file_access_error_detail(error))
    if isinstance(error, (WorkspaceFileOperationConflictError, ReceptionConflictError, SessionDeletionPendingError, UploadIntegrityError)):
        return state_conflict_http_error(error)
    if isinstance(error, ForbiddenError):
        return forbidden_http_error(error)
    if isinstance(error, PermissionError):
        return HTTPException(status_code=403, detail=file_access_error_detail(error))
    if isinstance(error, (NotADirectoryError, ValueError)):
        return HTTPException(status_code=400, detail=file_access_error_detail(error))
    return HTTPException(status_code=500, detail=file_access_error_detail(error))
