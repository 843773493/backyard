"""受管服务器源经现有 Gateway 路由调用同一文件传输入口。"""

from __future__ import annotations

import asyncio
import logging
import os
import stat
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

import httpx
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_process_runtime import process_supervisor_path, spawn_owned_process

from app.core.exceptions import ForbiddenError
from app.core.filesystem import native_io_path
from app.core.resource_uri import file_uri_child, parse_resource_uri
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.file_transfer import UPLOAD_LONG_REQUEST_SECONDS, upload_chunk_size
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceFileOperationReceiptDTO,
)
from app.schemas.internal_v2.workspace_file_transfers import (
    WorkspaceServerTransferStart,
    WorkspaceUploadFile,
    server_file_source,
)
from app.services.infrastructure.workspace_files.store import (
    WorkspaceFileOperationConflictError,
    digest,
)

if TYPE_CHECKING:
    from app.services.infrastructure.workspace_files.operations import (
        WorkspaceFileOperations,
    )

logger = logging.getLogger(__name__)
TRANSFER_PATH = "/api/v1/workspace/files/transfers"
MAX_CONCURRENT_SENDERS = 2
READ_SIZE = 256 * 1024
HASH_TIMEOUT_SECONDS = 300


def source_version(value: os.stat_result) -> tuple[int, ...]:
    return (value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


@dataclass(frozen=True, slots=True)
class SourceEntry:
    uri: str
    path: Path
    version: tuple[int, ...]

    def check(self, owner: WorkspaceFileOperations) -> None:
        current, _ = owner.paths.resolve(self.uri, reject_symlink=True, allow_external=False)
        if current != self.path or source_version(native_io_path(current).lstat()) != self.version:
            raise WorkspaceFileOperationConflictError("服务器源文件或目录已变更，请重新提交传输")

    @contextmanager
    def open_file(self) -> Iterator[BinaryIO]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(native_io_path(self.path), flags), "rb") as stream:
            if source_version(os.fstat(stream.fileno())) != self.version:
                raise WorkspaceFileOperationConflictError("服务器源文件在打开时已变更")
            yield stream
            if source_version(os.fstat(stream.fileno())) != self.version:
                raise WorkspaceFileOperationConflictError("服务器源文件在读取时已变更")


@dataclass(frozen=True, slots=True)
class SourceTree:
    files: list[tuple[SourceEntry, WorkspaceUploadFile]]
    directories: list[str]
    entries: list[SourceEntry]

    def fingerprint(self) -> str:
        root = self.entries[0].path
        return digest(sorted((item.path.relative_to(root).as_posix(), item.version) for item in self.entries))

    def check(self, owner: WorkspaceFileOperations) -> None:
        for entry in self.entries:
            entry.check(owner)


class WorkspaceServerFileSender:
    def __init__(self, owner: WorkspaceFileOperations) -> None:
        self.owner = owner
        self.active: dict[str, asyncio.Task[None] | None] = {}
        self._stopping: set[str] = set()

    async def close(self) -> None:
        tasks = [task for task in self.active.values() if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def collect(self, uri: str, authorize_read: Callable[[str], None] | None, authorize_write: Callable[[str], None] | None,
                target: str, *, hash_files: bool) -> SourceTree:
        files: list[tuple[SourceEntry, WorkspaceUploadFile]] = []
        directories: list[str] = []
        entries: list[SourceEntry] = []

        def visit(reference: str, relative: tuple[str, ...]) -> None:
            if authorize_read is not None:
                authorize_read(reference)
            if authorize_write is not None:
                authorize_write(file_uri_child(target, *relative))
            path, canonical = self.owner.paths.resolve(reference, reject_symlink=True, allow_external=False)
            metadata = native_io_path(path).lstat()
            entry = SourceEntry(canonical, path, source_version(metadata))
            entries.append(entry)
            if len(entries) > 100:
                raise ValueError("单次服务器源传输最多登记 100 个文件和目录")
            name = "/".join(relative)
            if stat.S_ISDIR(metadata.st_mode):
                with os.scandir(native_io_path(path)) as children:
                    count = len(entries)
                    for child in children:
                        visit(file_uri_child(canonical, child.name), (*relative, child.name))
                if len(entries) == count:
                    directories.append(name)
            elif not stat.S_ISREG(metadata.st_mode):
                raise ValueError("服务器源只允许普通文件和目录")
            elif hash_files:
                size = metadata.st_size
                if size > 2**40:
                    raise ValueError("服务器源文件超过单文件传输上限")
                hashes = []
                if size:
                    with entry.open_file() as stream:
                        # u2c 只核算已打开的源文件。发包必须走 Gateway 的任务级入口。
                        command = [sys.executable, "-B", "-m", "copyparty.web.a.u2c", "--stdin", "--chs", "-", str(size)]
                        deadline = time.monotonic() + HASH_TIMEOUT_SECONDS
                        try:
                            process = spawn_owned_process(
                                process_supervisor_path(Path.cwd()), command,
                                stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            )
                            code, stdout, stderr = process.capture(timeout=max(0, deadline - time.monotonic()))
                            if code:
                                raise subprocess.CalledProcessError(code, command, stdout, stderr)
                        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, TimeoutError) as error:
                            raise WorkspaceFileOperationConflictError("本机 u2c 生成服务器源分片清单失败") from error
                    rows = stdout.decode("ascii").splitlines()
                    if not rows or rows[0] != "chs:":
                        raise ValueError("随发行版提供的 u2c 未返回分片清单")
                    hashes = [line.split(" ", 1)[0] for line in rows[1:-1]]
                files.append((entry, WorkspaceUploadFile(path=name, size=size, hashes=hashes)))

        source = server_file_source(uri)
        visit(uri, (source.tail_segments[-1],))
        tree = SourceTree(sorted(files, key=lambda pair: pair[1].path), sorted(directories), entries)
        tree.check(self.owner)
        return tree

    def client(self, gateway: str, workspace: str, request_id: str) -> httpx.AsyncClient:
        token = os.environ.get("BACKYARD_RUNTIME_CONTROL_TOKEN")
        url = httpx.URL(self.owner.gateway_url())
        if not token or (url.scheme not in {"http", "https"} or url.host not in {"127.0.0.1", "::1", "localhost"}
                         or url.path != "/" or url.userinfo or url.query or url.fragment):
            raise WorkspaceFileOperationConflictError("服务器文件传输需要本机 Gateway 管理通道")
        return httpx.AsyncClient(base_url=url, headers={
            "X-Local-Token": token, "X-Request-ID": request_id,
            "X-Backyard-Workspace-Id": workspace, "X-Backyard-Target-Gateway-Id": gateway,
        }, trust_env=False, timeout=60)

    @staticmethod
    async def request(client: httpx.AsyncClient, path: str, *, method: str = "POST", **kwargs) -> dict:
        response = await client.request(method, path, **kwargs)
        response.raise_for_status()
        result = response.json()
        request_id = client.headers["X-Request-ID"]
        if response.headers.get("X-Request-ID") != request_id or result.get("request_id") != request_id:
            raise WorkspaceFileOperationConflictError("服务器文件传输回执的请求身份不一致")
        return result["data"]

    async def begin(self, payload: WorkspaceServerTransferStart, *, local_gateway: str,
                    request_id: str, authorize_read: Callable[[str], None] | None = None,
                    authorize_write: Callable[[str], None] | None = None) -> WorkspaceFileOperationReceiptDTO:
        self.owner.require_ready()
        source = server_file_source(payload.source_uri)
        if (source.gateway_authority, source.scope_id) != (local_gateway, self.owner.workspace_id):
            raise ForbiddenError("服务器源必须由其所属 Gateway 和工作区提交")
        key = payload.intent.directory_key
        target_gateway = payload.target_gateway
        operation_id = payload.intent.client_operation_id
        # 目标可能已发布暂停，源端仍在等待同一停止通知的响应。仅等待已停止发送的原任务。
        if payload.resume and operation_id in self._stopping and (previous := self.active.get(operation_id)):
            await asyncio.shield(previous)
            self.owner.require_ready()
        if operation_id in self.active or len(self.active) >= MAX_CONCURRENT_SENDERS:
            raise WorkspaceFileOperationConflictError("服务器源传输已在准备或发送，请查询原任务")
        self.active[operation_id] = None
        try:
            tree = await run_sync_shielded(self.collect, payload.source_uri, authorize_read, authorize_write,
                                           key.path, hash_files=local_gateway != target_gateway)
            self.owner.require_ready()
            async with self.client(target_gateway, key.workspace_id, request_id) as client:
                if local_gateway == target_gateway:
                    if payload.retry_path is not None:
                        raise WorkspaceFileOperationConflictError("本机复制沿原文件操作处理，请重新提交未完成的来源")
                    result = await self.request(client, TRANSFER_PATH + "/server-copy", json={
                        **payload.model_dump(mode="json"), "native_source": str(tree.entries[0].path),
                        "source_version": tree.fingerprint(),
                    })
                    return WorkspaceFileOperationReceiptDTO.model_validate(result)
                files = [descriptor.model_dump() for _, descriptor in tree.files]
                recipient = {"client_id": payload.client_id, "files": files}
                data = await self.request(client, TRANSFER_PATH, params={"path": key.path, "scope": key.scope}, json={
                    **recipient, "intent": payload.intent.model_dump(mode="json"), "empty_directories": tree.directories,
                    "server_source": payload.source_uri,
                    "source_version": tree.fingerprint(),
                })
                receipt = WorkspaceFileOperationReceiptDTO.model_validate(data)
                retry_path = payload.retry_path
                if receipt.state not in {"receiving", "paused"} and not (retry_path and receipt.state == "rejected"):
                    return receipt
                operation = f"{TRANSFER_PATH}/{operation_id}"
                if retry_path is not None:
                    destination = parse_resource_uri(retry_path)
                    root = parse_resource_uri(key.path)
                    relative = "/".join(destination.tail_segments[len(root.tail_segments):])
                    files = [(entry, descriptor) for entry, descriptor in tree.files
                             if descriptor.path == relative or descriptor.path.startswith(relative + "/")]
                    tree = SourceTree(files, tree.directories, tree.entries)
                    recipient["files"] = [descriptor.model_dump() for _, descriptor in tree.files]
                sender = await self.request(client, operation + "/claim", json={**recipient, "resume": payload.resume,
                                                                                 "retry_path": retry_path})
                self.active[operation_id] = asyncio.create_task(self.send(
                    target_gateway, key.workspace_id, request_id, operation, sender["sender"], tree,
                ), name=f"server-file-transfer:{operation_id}")
                if retry_path is not None:
                    return WorkspaceFileOperationReceiptDTO.model_validate(await self.request(client, operation, method="GET"))
                return receipt
        finally:
            if self.active.get(operation_id) is None:
                self.active.pop(operation_id, None)

    async def send(self, gateway: str, workspace: str, request_id: str, operation: str, sender: str,
                   tree: SourceTree) -> None:
        operation_id = operation.rsplit("/", 1)[1]
        headers = {"X-Backyard-Upload-Sender": sender}
        try:
            async with self.client(gateway, workspace, request_id) as client:
                try:
                    for index, (entry, descriptor) in enumerate(tree.files):
                        part = f"{operation}/parts/{index}/"
                        pending = await self.request(client, part + "handshake", headers=headers)
                        width = upload_chunk_size(descriptor.size)
                        with entry.open_file() as stream:
                            for value in pending["missing"]:
                                offset = descriptor.hashes.index(value) * width
                                length = min(width, descriptor.size - offset)
                                await run_sync_shielded(stream.seek, offset)
                                async with aclosing(self.read_part(stream, length)) as body:
                                    reply = await self.request(client, part + "chunk", headers={
                                        **headers, "X-Backyard-Upload-Hash": value, "Content-Type": "application/octet-stream",
                                        "Content-Length": str(length),
                                    }, content=body, timeout=UPLOAD_LONG_REQUEST_SECONDS + 30)
                                if reply.get("confirmed") != value:
                                    raise WorkspaceFileOperationConflictError("目标未确认本次服务器源分片")
                    await run_sync_shielded(tree.check, self.owner)
                    await self.request(client, operation + "/complete", headers=headers,
                                       timeout=UPLOAD_LONG_REQUEST_SECONDS + 30)
                except (OSError, ValueError, httpx.HTTPError, WorkspaceFileOperationConflictError, asyncio.CancelledError) as error:
                    self._stopping.add(operation_id)
                    try:
                        async def notify_target() -> None:
                            await self.request(client, operation + "/source-stopped", headers=headers, timeout=5)
                        await run_cleanup_shielded(notify_target)
                    except (httpx.HTTPError, WorkspaceFileOperationConflictError):
                        logger.warning("目标未确认服务器源已停止: operation=%s request_id=%s", operation, request_id)
                    if not isinstance(error, asyncio.CancelledError):
                        logger.warning("服务器源传输中止: operation=%s request_id=%s", operation, request_id, exc_info=True)
        finally:
            self._stopping.discard(operation_id)
            self.active.pop(operation_id, None)

    @staticmethod
    async def read_part(stream: BinaryIO, remaining: int) -> AsyncIterator[bytes]:
        while remaining:
            raw = await run_sync_shielded(stream.read, min(READ_SIZE, remaining))
            if not raw:
                raise WorkspaceFileOperationConflictError("服务器源分片在发送时被截断")
            remaining -= len(raw)
            yield raw
