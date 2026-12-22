"""既有 captured artifact 的有界传输；不读取 live source 或持有目标 gate。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import stat
import sys
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.abstractions.session_context import (
    SessionForkTransportProtocol,
    WorkspaceSessionContextAccessError,
)
from app.core.execution_identity import (
    require_current_gateway_id,
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.failures import failure_detail
from app.core.filesystem import fsync_directory, native_io_path
from app.core.phase_observer import observe_phase
from app.core.resource_uri import parse_resource_uri
from app.core.session_catalog_store import SessionCatalogStore
from app.core.shielded_cleanup import run_sync_shielded
from app.core.sqlite_state import sqlite_file_uri
from app.domain.session_catalog import ForkSourceCaptureRecord
from app.schemas.gateway.federation_targets import ForkGrantTarget
from app.schemas.internal_v2.session import SessionForkRequest
from app.schemas.internal_v2.session_fork_transfer import (
    FORK_TRANSFER_CHUNK_BYTES,
    FORK_TRANSFER_FILE_BATCH,
    FORK_TRANSFER_INLINE_BYTES,
    ForkExportReleaseState,
    ForkSourceCaptureDTO,
    ForkTransferAction,
    ForkTransferFileDTO,
    SessionForkTransferRequest,
    SessionForkTransferResultDTO,
    is_fork_rollout_body,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    _storage_failure,
    _storage_io,
)

from .source_capture import (
    TRANSFER_INDEX_NAME,
    capture_directory,
    read_captured_snapshot,
    remove_captured_snapshot,
)
from .source_snapshot import EXPORT_ROLLOUT_SOURCES, ForkSourceSnapshot, _file_sha256

_TRANSFER_FILE_CONCURRENCY = 4


def source_transfer_request(
    request: SessionForkRequest, capture: ForkSourceCaptureRecord | None, *, action: ForkTransferAction,
    cursor: int = 0, file_name: str | None = None, offset: int = 0,
    release_state: ForkExportReleaseState | None = None,
) -> SessionForkTransferRequest:
    origin = require_current_gateway_id("fork source artifact transport")
    source = parse_resource_uri(request.source_uri, local_gateway_id=origin)
    return SessionForkTransferRequest(
        source_gateway_id=origin,
        fork_target=ForkGrantTarget(gateway_id=source.gateway_authority or origin, uri=request.source_uri, fork_role="source"),
        action=action, request=request, capture=ForkSourceCaptureDTO.from_record(capture) if capture is not None else None,
        cursor=cursor, file_name=file_name, offset=offset, release_state=release_state,
    )


def _artifact_file(root: Path, record: ForkSourceCaptureRecord, name: str, *, stage: str) -> Path:
    relative = PurePosixPath(name)
    if relative.is_absolute() or relative.as_posix() != name or any(part in {".", ".."} for part in relative.parts):
        raise ValueError("fork artifact 文件名必须是固定快照内的规范相对路径")
    if name not in {"captured.json", TRANSFER_INDEX_NAME} and (
        not relative.parts or relative.parts[0] != record.source_session_id
    ):
        raise ValueError("fork artifact 文件不属于精确 source snapshot")
    current = native_io_path(root)
    for part in ("", *relative.parts):
        current = current / part
        if current.is_symlink():
            raise _storage_failure(current, RuntimeError("fork artifact 不能经过符号链接"), stage,
                                   artifact="fork_transfer")
    return current


@contextmanager
def _transfer_index(root: Path, record: ForkSourceCaptureRecord, *, stage: str) -> Iterator[sqlite3.Connection]:
    path = _artifact_file(root, record, TRANSFER_INDEX_NAME, stage=stage)
    marker = _artifact_file(root, record, "captured.json", stage=stage)
    _verify_transfer_index(path, marker, record.marker_sha256, (_file_revision(path), _file_revision(marker)))
    with closing(sqlite3.connect(sqlite_file_uri(path) + "?mode=ro&immutable=1", uri=True)) as connection:
        yield connection


def _file_revision(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError("fork artifact 的冻结证明不是普通文件")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=32)
def _verify_transfer_index(
    path: Path, marker: Path, marker_sha256: str | None,
    revisions: tuple[tuple[int, int, int, int, int], tuple[int, int, int, int, int]],
) -> None:
    # 冻结索引按操作和文件版本复用验证，后续页及分块只定点查当前成员。
    encoded = marker.read_bytes()
    if hashlib.sha256(encoded).hexdigest() != marker_sha256:
        raise RuntimeError("fork artifact marker hash 与冻结回执不一致")
    index_sha256 = json.loads(encoded).get("transfer_index_sha256")
    if index_sha256 is None or _file_sha256(path) != index_sha256:
        raise RuntimeError("fork artifact 文件索引 hash 与冻结回执不一致")
    if revisions != (_file_revision(path), _file_revision(marker)):
        raise RuntimeError("fork artifact 文件索引验证期间发生变化")


def _artifact_size(path: Path, size: int | None) -> int:
    metadata = path.stat()
    if not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError("fork artifact 包含非普通文件")
    actual_size = metadata.st_size
    if size is not None and size != actual_size:
        raise RuntimeError("fork artifact 文件长度与冻结清单不一致")
    return actual_size


def _prefix_body_path(record: ForkSourceCaptureRecord, name: str) -> str | None:
    prefix = f"{record.source_session_id}/rollout/"
    relative = name.removeprefix(prefix)
    if relative != name and is_fork_rollout_body(relative) and json.loads(record.request_json)["mode"] != "full_rollout_copy":
        return relative
    return None


def _virtual_rollout_source(root: Path, record: ForkSourceCaptureRecord, name: str, *, stage: str) -> Path | None:
    relative = _prefix_body_path(record, name)
    if relative is None:
        return None
    source = _artifact_file(root, record, f"{record.source_session_id}/{EXPORT_ROLLOUT_SOURCES}/{relative}", stage=stage)
    return source if source.exists() else None


def _read_frozen_ranges(
    root: Path, record: ForkSourceCaptureRecord, source: Path, name: str, *, offset: int, length: int,
) -> bytes:
    if length == 0:
        return b""
    index = _artifact_file(root, record, name.removesuffix("rollout.jsonl") + "index.sqlite", stage="export_chunk")
    end = offset + length
    output = bytearray()
    with closing(sqlite3.connect(sqlite_file_uri(index) + "?mode=ro&immutable=1", uri=True)) as connection, (
        source.open("rb", buffering=0)
    ) as stream:
        rows = connection.execute(
            "SELECT target_offset,source_offset,byte_length FROM fork_export_extents "
            "WHERE target_offset>=(SELECT max(target_offset) FROM fork_export_extents WHERE target_offset<=?) "
            "AND target_offset<? ORDER BY target_offset", (offset, end),
        )
        current = offset
        for target_offset, source_offset, extent_length in rows:
            start = max(offset, target_offset)
            stop = min(end, target_offset + extent_length)
            if start != current or stop <= start:
                raise RuntimeError("fork artifact 正文区间不连续")
            stream.seek(source_offset + start - target_offset)
            raw = stream.read(stop - start)
            if len(raw) != stop - start:
                raise RuntimeError("fork artifact 来源提交范围短读")
            output.extend(raw)
            current = stop
    if current != end:
        raise RuntimeError("fork artifact 缺少完整正文区间")
    return bytes(output)


def export_file_batch(sessions_root: Path, record: ForkSourceCaptureRecord, cursor: int) -> SessionForkTransferResultDTO:
    root = capture_directory(sessions_root, record)
    files = []
    inline_bytes = 0
    with _storage_io(root, "fork artifact 批内正文读取失败", "export_manifest", artifact="fork_transfer"):
        with _transfer_index(root, record, stage="export_manifest") as connection:
            batch = connection.execute(
                "SELECT name,size_bytes FROM transfer_files WHERE ordinal>=? ORDER BY ordinal LIMIT ?",
                (cursor, FORK_TRANSFER_FILE_BATCH + 1),
            ).fetchall()
        for name, frozen_size in batch[:FORK_TRANSFER_FILE_BATCH]:
            path = _artifact_file(root, record, name, stage="export_manifest")
            virtual = _virtual_rollout_source(root, record, name, stage="export_manifest")
            size = frozen_size if virtual is not None else _artifact_size(path, frozen_size)
            if size is None:
                raise RuntimeError("fork artifact 缺少冻结正文长度")
            content_base64 = None
            if size <= FORK_TRANSFER_CHUNK_BYTES:
                if inline_bytes + size > FORK_TRANSFER_INLINE_BYTES:
                    break
                if virtual is not None:
                    content = _read_frozen_ranges(root, record, virtual, name, offset=0, length=size)
                else:
                    with path.open("rb") as stream:
                        content = stream.read(size + 1)
                if len(content) != size:
                    raise RuntimeError("fork artifact 批内正文长度与冻结清单不一致")
                content_base64 = base64.b64encode(content).decode("ascii")
                inline_bytes += len(content)
            files.append(ForkTransferFileDTO(name=name, size_bytes=size, content_base64=content_base64))
    return SessionForkTransferResultDTO(
        capture=ForkSourceCaptureDTO.from_record(record), files=files,
        next_cursor=cursor + len(files) if len(batch) > len(files) else None,
    )


def export_file_chunk(sessions_root: Path, record: ForkSourceCaptureRecord, name: str, offset: int) -> SessionForkTransferResultDTO:
    root = capture_directory(sessions_root, record)
    with _storage_io(root, "fork artifact 导出分块读取失败", "export_chunk", artifact="fork_transfer"):
        path = _artifact_file(root, record, name, stage="export_chunk")
        with _transfer_index(root, record, stage="export_chunk") as connection:
            row = connection.execute("SELECT size_bytes FROM transfer_files WHERE name=?", (name,)).fetchone()
        if row is None:
            raise ValueError("fork chunk 文件未登记在冻结清单")
        virtual = _virtual_rollout_source(root, record, name, stage="export_chunk")
        size = row[0] if virtual is not None else _artifact_size(path, row[0])
        if size is None or not 0 <= offset <= size:
            raise ValueError("fork chunk 文件缺失或 bytes offset 超出冻结文件")
        length = min(size - offset, FORK_TRANSFER_CHUNK_BYTES)
        if virtual is not None:
            chunk = _read_frozen_ranges(root, record, virtual, name, offset=offset, length=length)
        else:
            with path.open("rb") as stream:
                stream.seek(offset)
                chunk = stream.read(length)
        if len(chunk) != length:
            raise RuntimeError("fork artifact 分块正文长度与冻结清单不一致")
    return SessionForkTransferResultDTO(
        capture=ForkSourceCaptureDTO.from_record(record), offset=offset,
        chunk_base64=base64.b64encode(chunk).decode("ascii"),
        chunk_sha256=None if virtual is not None else hashlib.sha256(chunk).hexdigest(),
    )


def verify_capture_identity(expected: ForkSourceCaptureRecord, received: ForkSourceCaptureDTO | None) -> ForkSourceCaptureRecord:
    if received is None:
        raise RuntimeError("fork transport 缺少 source capture 回执")
    record = received.to_record()
    ignored = {"state", "snapshot_sha256", "marker_sha256", "abort_reason", "source_point_json"}
    if {key: value for key, value in asdict(expected).items() if key not in ignored} != {
        key: value for key, value in asdict(record).items() if key not in ignored
    }:
        raise RuntimeError("fork transport operation/preimage/snapshot identity 漂移")
    if expected.snapshot_sha256 not in {None, record.snapshot_sha256} or expected.marker_sha256 not in {None, record.marker_sha256}:
        raise RuntimeError("fork transport 冻结 hash 漂移")
    if expected.source_point_json not in {None, record.source_point_json}:
        raise RuntimeError("fork transport 冻结 source point 漂移")
    return record


def verify_capture_receipt(expected: ForkSourceCaptureRecord, received: ForkSourceCaptureDTO | None) -> ForkSourceCaptureRecord:
    record = verify_capture_identity(expected, received)
    if record.state != "source_captured" or record.snapshot_sha256 is None or record.marker_sha256 is None or record.source_point_json is None:
        raise RuntimeError("fork transport source 尚未完整 captured")
    return record


@contextmanager
def fork_delivery_context(
    intent: dict[str, object], request_id: str | None,
) -> Iterator[None]:
    """复用目标 creation record 冻结的 Trace，不改变任何业务 identity。"""
    gateway_id = intent["target_gateway_id"]
    if gateway_id is not None and (not isinstance(gateway_id, str) or not gateway_id.strip()):
        raise RuntimeError("fork creation record 的冻结 Gateway 身份非法")
    if intent["source_remote"] and (
        gateway_id is None or not isinstance(request_id, str) or not request_id.strip()
    ):
        raise RuntimeError("fork creation record 缺少冻结 Gateway/delivery request_id，拒绝补造")
    gateway_token = set_current_gateway_id(gateway_id)
    request_token = set_current_request_id(request_id) if intent["source_remote"] else None
    try:
        yield
    finally:
        if request_token is not None:
            reset_current_request_id(request_token)
        reset_current_gateway_id(gateway_token)


async def settle_export_release(
    catalog: SessionCatalogStore, transport: SessionForkTransportProtocol | None,
    capture: ForkSourceCaptureRecord, *, frozen_request: SessionForkRequest, committed: bool,
) -> None:
    key = capture.copy_operation_id
    if transport is None:
        raise RuntimeError("fork_transport_unavailable: 无法释放冻结远端 export")
    payload = source_transfer_request(
        frozen_request, capture, action="release", release_state="committed" if committed else "aborted",
    )

    def record_pending(error: BaseException) -> None:
        reason = failure_detail(
            error, stage="source_export_release", label=(
                f"fork 来源 export 释放待确认: operation_id={key}, "
                f"session_id={capture.target_session_id}, thread_id={capture.target_thread_id}"
            ),
        )
        catalog.record_fork_export_release(capture, error=reason)

    try:
        reply = await transport.fork_transfer(payload)
    except asyncio.CancelledError as error:
        record_pending(error)
        raise
    except (WorkspaceSessionContextAccessError, ConnectionError, TimeoutError) as error:
        # Gateway 的 relay 可能在来源 owner 已提交释放后丢失响应；保留传输错误为 pending。
        record_pending(error)
        return
    released = verify_capture_identity(capture, reply.capture)
    if released.state != ("materialized" if committed else "aborted"):
        raise RuntimeError("fork source export 未返回同 operation 的终结回执")
    catalog.record_fork_export_release(capture, receipt=released)


async def import_captured_artifact(
    transport: SessionForkTransportProtocol, request: SessionForkRequest,
    sessions_root: Path, record: ForkSourceCaptureRecord,
) -> tuple[ForkSourceSnapshot, str]:
    root = capture_directory(sessions_root, record)
    pages = files_received = chunks = content_bytes = 0

    async def receive_file(file: ForkTransferFileDTO) -> None:
        nonlocal files_received, chunks, content_bytes
        path = await run_sync_shielded(_received_file_path, root, record, file.name)
        count = await receive_transfer_file(transport, request, frozen, path=path, size_bytes=file.size_bytes,
                                            file_name=file.name, content_base64=file.content_base64)
        files_received += 1
        chunks += count
        content_bytes += file.size_bytes

    async def receive_files(files: Iterator[ForkTransferFileDTO]) -> None:
        # 同页共用迭代器；空闲 worker 立即取下一文件，不等待最慢文件结束。
        for file in files:
            await receive_file(file)

    try:
        reply = await transport.fork_transfer(source_transfer_request(request, record, action="capture"))
        frozen = verify_capture_receipt(record, reply.capture)
        cursor = 0
        marker = None
        while True:
            page = await transport.fork_transfer(source_transfer_request(request, frozen, action="files", cursor=cursor))
            verify_capture_receipt(frozen, page.capture)
            pages += 1
            for file in page.files:
                if file.name == "captured.json":
                    if marker is not None:
                        raise RuntimeError("fork artifact 重复 captured marker")
                    marker = file
            files = (file for file in page.files if file.name != "captured.json")
            transfers = [asyncio.create_task(receive_files(files)) for _ in range(_TRANSFER_FILE_CONCURRENCY)]
            try:
                await asyncio.gather(*transfers)
            except BaseException:
                # 先回收同页写入者，再由外层清理快照；保留原失败类型与身份。
                for task in transfers:
                    task.cancel()
                await asyncio.gather(*transfers, return_exceptions=True)
                raise
            if page.next_cursor is None:
                break
            if not page.files or page.next_cursor != cursor + len(page.files):
                raise RuntimeError("fork artifact 文件分页未按冻结顺序前进")
            cursor = page.next_cursor
        if marker is None:
            raise RuntimeError("fork artifact 缺少 captured marker")
        await receive_file(marker)
        result = await run_sync_shielded(_publish_received_snapshot, sessions_root, frozen)
        await observe_phase(record.copy_operation_id, "copy.target.transfer_verified", details={
            "pages": pages, "files": files_received, "chunk_requests": chunks, "content_bytes": content_bytes,
        })
        return result
    except BaseException as error:
        try:
            await run_sync_shielded(_discard_failed_snapshot, sessions_root, record, error)
        except asyncio.CancelledError as interrupted:
            # await传入的取消没有隐式异常链，仍须保留导致本次清理的原失败。
            raise interrupted from error
        raise


def _discard_failed_snapshot(sessions_root: Path, record: ForkSourceCaptureRecord, error: BaseException) -> None:
    # 在线程内恢复原失败上下文，清理次错的原生cause和此前传输失败才能同时保留。
    try:
        raise error
    except BaseException:  # noqa: BLE001 - 这里只恢复worker异常上下文；原调用重抛同一错误。
        remove_captured_snapshot(sessions_root, record)


def _received_file_path(root: Path, record: ForkSourceCaptureRecord, name: str) -> Path:
    with _storage_io(root, "fork artifact 接收位置检查失败", "receive_path", artifact="fork_transfer"):
        return _artifact_file(root, record, name, stage="receive_path")


@contextmanager
def _received_stream(path: Path) -> Iterator[BinaryIO]:
    with _storage_io(path, "fork artifact 接收文件准备失败", "receive_open", artifact="fork_transfer"):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stream = path.open("xb")
    try:
        yield stream
    finally:
        with _storage_io(path, "fork artifact 接收文件关闭失败", "receive_close", artifact="fork_transfer"):
            stream.close()


def _write_received_chunk(path: Path, stream: BinaryIO, payload: bytes) -> None:
    with _storage_io(path, "fork artifact 接收文件写入失败", "receive_write", artifact="fork_transfer"):
        stream.write(payload)


def _flush_received_file(path: Path, stream: BinaryIO) -> None:
    with _storage_io(path, "fork artifact 接收文件同步失败", "receive_flush", artifact="fork_transfer"):
        stream.flush()
        os.fsync(stream.fileno())


def _sync_received_directory(path: Path) -> None:
    with _storage_io(path, "fork artifact 接收目录发布失败", "receive_publish", artifact="fork_transfer"):
        fsync_directory(path)


def _publish_received_snapshot(sessions_root: Path, record: ForkSourceCaptureRecord) -> tuple[ForkSourceSnapshot, str]:
    _sync_received_directory(capture_directory(sessions_root, record))
    return read_captured_snapshot(sessions_root, record)


async def receive_transfer_file(
    transport: SessionForkTransportProtocol, request: SessionForkRequest, capture: ForkSourceCaptureRecord,
    *, path: Path, size_bytes: int, file_name: str,
    content_base64: str | None = None,
) -> int:
    """全部冻结文件共用固定块 reader；正文总长度不影响单次内存。"""
    path = native_io_path(path)
    lifetime = ExitStack()
    chunks = 0
    try:
        # worker 先将句柄登记到原调用；打开后取消但尚未交付返回值也不能泄漏句柄。
        stream = await run_sync_shielded(lifetime.enter_context, _received_stream(path))
        offset = 0
        while offset < size_bytes or content_base64 is not None:
            if content_base64 is not None:
                payload = base64.b64decode(content_base64, validate=True)
                content_base64 = None
                if len(payload) != size_bytes:
                    raise RuntimeError("fork transport 批内正文长度与冻结清单不一致")
            else:
                chunk = await transport.fork_transfer(source_transfer_request(
                    request, capture, action="chunk", file_name=file_name, offset=offset,
                ))
                chunks += 1
                verify_capture_receipt(capture, chunk.capture)
                if chunk.offset != offset or chunk.chunk_base64 is None:
                    raise RuntimeError("fork transport 分块 bytes offset 或正文回执缺失")
                payload = base64.b64decode(chunk.chunk_base64, validate=True)
                if chunk.chunk_sha256 is None:
                    if _prefix_body_path(capture, file_name) is None:
                        raise RuntimeError("fork transport 分块缺少冻结正文校验")
                elif hashlib.sha256(payload).hexdigest() != chunk.chunk_sha256:
                    raise RuntimeError("fork transport 分块 hash 不一致")
            if (not payload and size_bytes != 0) or len(payload) > min(FORK_TRANSFER_CHUNK_BYTES, size_bytes - offset):
                raise RuntimeError("fork transport 正文长度不一致")
            await run_sync_shielded(_write_received_chunk, path, stream, payload)
            offset += len(payload)
        await run_sync_shielded(_flush_received_file, path, stream)
    finally:
        # 将原异常交给同一 contextmanager，保持正文失败与关闭次错的原 cause/context。
        await run_sync_shielded(lifetime.__exit__, *sys.exc_info())
    await run_sync_shielded(_sync_received_directory, path.parent)
    return chunks
