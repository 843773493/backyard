"""附件目录上传、读取与回收的唯一链路；每次独立上传拥有独立可变目录。"""

from __future__ import annotations

import base64
import hashlib
import mimetypes
import os
import shutil
import sqlite3
import sys
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote_to_bytes

import portalocker
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.abstractions.resource_file_content import ResourceFileContent
from app.core.exceptions import ForbiddenError
from app.core.execution_identity import get_current_gateway_id
from app.core.filesystem import fsync_directory, restrict_private_path_access
from app.core.path_utils import get_session_path_resolver
from app.core.phase_observer import observe_phase, observe_phase_sync
from app.core.resource_uri import (
    ParsedResourceUri,
    file_uri_child,
    parse_resource_uri,
    resource_display_uri,
)
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_control_store import SessionControlStore
from app.core.session_lifecycle_gate import (
    NavigationTopologyGate,
    OperationHolderGate,
    SessionDeletionPendingError,
    SessionLifecycleGate,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_identity import read_workspace_id
from app.domain.itemized.hashing import canonical_json_bytes
from app.runtime.image_preparation import (
    IMAGE_SOURCE_MAX_BYTES,
    MODEL_IMAGE_MAX_EDGE,
    prepare_image,
)
from app.schemas.internal_v2.message import AttachmentRef
from app.schemas.internal_v2.turn import ThreadAttachmentListDTO, TurnAttachmentDTO
from app.services.infrastructure.attachment_blob_catalog.catalog import (
    CATALOG_DATABASE_NAME,
    AttachmentBlobCatalog,
    AttachmentDirectoryRetainedError,
)
from app.services.infrastructure.attachment_blob_catalog.directories import (
    protect_original,
    remove_directory,
    save_file_version,
    verify_content,
)
from app.services.infrastructure.attachment_blob_catalog.fork_store import (
    ForkAttachmentStoreMixin,
)
from app.services.infrastructure.attachment_blob_catalog.legacy_references import (
    resolve_legacy_attachment,
)
from app.services.infrastructure.attachment_blob_catalog.locator import (
    resolve_attachment_directory,
    resolve_attachment_file,
    resolve_staging_path,
)
from app.services.infrastructure.attachment_blob_catalog.records import (
    AttachmentFileVersion,
    DirectoryIngestRecord,
)
from app.services.infrastructure.attachment_blob_catalog.recovery import (
    AttachmentIngestRecoveryMixin,
)
from app.services.infrastructure.attachment_blob_catalog.uploads import (
    MAX_ATTACHMENT_BYTES,
    AttachmentUploadsMixin,
    is_draft_upload,
)
from app.services.infrastructure.attachment_blob_catalog.working_copies import (
    AttachmentDirectoryHolderGate,
    WorkingCopiesMixin,
)
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.file_transfers.content import VerifiedFile
from app.services.infrastructure.workspace_files.mutation_lock import (
    workspace_file_mutation_lock,
)

ATTACHMENT_ROOT_DIRECTORY_NAME = "attachments"

if TYPE_CHECKING:
    from app.services.infrastructure.attachment_blob_catalog.recovery import (
        AttachmentMessageReader,
    )
    from app.services.infrastructure.workspace_files.operations import (
        WorkspaceFileOperations,
    )


class AttachmentBlobStore(AttachmentUploadsMixin, WorkingCopiesMixin, ForkAttachmentStoreMixin, AttachmentIngestRecoveryMixin):
    """原附件服务的目录实现；不再写入或读取旧 blob 表。"""

    def __init__(self, workspace_root: Path, *, path_resolver: SessionCatalogPathResolver | None = None,
                 leases: ExternalResourceLeaseLedger | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._workspace_root = workspace_root.expanduser().resolve()
        self.workspace_id = read_workspace_id(self._workspace_root)
        self._clock = clock
        self._leases = leases
        self._file_operations: WorkspaceFileOperations | None = None
        self._message_reader: AttachmentMessageReader | None = None
        self._sessions_root = self._workspace_root / ".bkyd/sessions"
        self._attachments_root = self._workspace_root / ".bkyd/attachments"
        self._catalog = AttachmentBlobCatalog(self._attachments_root / CATALOG_DATABASE_NAME, workspace_id=self.workspace_id)
        self._path_resolver = path_resolver or get_session_path_resolver(self._sessions_root)
        self._gate = SessionLifecycleGate(self._sessions_root)
        self._topology_gate = NavigationTopologyGate(self._sessions_root)
        self.deletion_holder = OperationHolderGate(self._sessions_root, namespace="attachment_ingest")
        self._fork_imports = OperationHolderGate(self._sessions_root, namespace="attachment_fork_import")
        self._directory_operations = AttachmentDirectoryHolderGate(self._sessions_root)

    def close_admission(self) -> None:
        self._catalog.close_admission()

    def bind_file_operations(self, operations: WorkspaceFileOperations) -> None:
        self._file_operations = operations

    def bind_message_reader(self, messages: AttachmentMessageReader) -> None:
        self._message_reader = messages

    def close(self) -> None:
        self._catalog.close()

    def directory_uri(self, attachment_id: str) -> str:
        return resource_display_uri(scope="workspace", scope_id=self.workspace_id, kind="attachments", tail_segments=(attachment_id,), gateway_authority=get_current_gateway_id())

    def reference(self, attachment_id: str) -> str:
        return file_uri_child(self.directory_uri(attachment_id), "original", "content")

    def reference_for_path(self, target: Path) -> str | None:
        """仅按路径中的稳定 ID 核 catalog；不扫描日期桶或吸收未知目录。"""
        if not target.is_relative_to(self._attachments_root):
            return None
        parts = target.relative_to(self._attachments_root).parts
        if len(parts) < 4:
            return None
        record = self._catalog.get_directory(parts[3])
        if record is None or tuple(record.relative_locator.split("/")) != parts[:4]:
            return None
        directory = resolve_attachment_directory(self._attachments_root, record.relative_locator)
        resolve_attachment_file(directory, parts[4:])
        return file_uri_child(self.directory_uri(record.attachment_id), *parts[4:])

    def _resource_id(self, file_id: str, *, session_id: str | None, thread_id: str | None = None, canonical: bool = False) -> tuple[str, tuple[str, ...]]:
        parsed = parse_resource_uri(file_id, local_gateway_id=parse_resource_uri(file_id).gateway_authority if canonical else get_current_gateway_id())
        if session_id is not None and thread_id is not None:
            snapshot = self._catalog.fork_attachment_snapshot_for_alias(
                target_session_id=session_id, target_thread_id=thread_id, source_file_id=file_id,
            )
            if snapshot is not None:
                target = parse_resource_uri(snapshot.target_file_id, local_gateway_id=get_current_gateway_id())
                if target.scope != "workspace" or target.scope_id != self.workspace_id or (target.gateway_authority is not None and not canonical):
                    raise ValueError("附件目录 alias 不属于本工作区 owner")
                claim = self._catalog.connection.execute(
                    "SELECT state FROM attachment_directory_fork_claims WHERE claim_id=?", (snapshot.claim_id,),
                ).fetchone()
                if snapshot.availability != "available" or claim is None or claim[0] != "committed":
                    raise FileNotFoundError("历史附件没有已发布的目标目录")
                children = parsed.tail_segments[1:] if parsed.kind == "attachments" else ("original", "content")
                return snapshot.target_attachment_id, children
        if parsed.kind == "attachments":
            if parsed.scope != "workspace" or parsed.scope_id != self.workspace_id or (parsed.gateway_authority is not None and not canonical):
                raise ValueError("附件目录 URI 不属于固定目标工作区")
            return parsed.tail_segments[0], parsed.tail_segments[1:]
        if parsed.session_artifact_kind != "attachments":
            raise ValueError("附件引用必须指向目录文件或已迁移的旧历史附件")
        if session_id is None:
            raise ValueError("旧 Session 附件解析必须提供真实消费 Session")
        if thread_id is None:
            # 无消费 Thread 的原附件 HTTP 入口只能解析其精确本地旧 owner。
            owner = self._catalog.connection.execute("SELECT source_thread_id FROM attachment_legacy_bindings WHERE attachment_id=? AND source_session_id=?", (parsed.tail_segments[2], session_id)).fetchone()
            if owner is None:
                raise FileNotFoundError("旧附件引用没有精确消费 owner")
            thread_id = owner[0]
        reference = resolve_legacy_attachment(self._catalog.connection, session_id=session_id, thread_id=thread_id, file_id=file_id, workspace_id=self.workspace_id, gateway_id=parse_resource_uri(file_id).gateway_authority if canonical else get_current_gateway_id())
        if reference is None:
            raise FileNotFoundError("旧附件引用没有迁入的目录来源绑定")
        return reference.attachment_id, ("original", "content")

    def _parse_canonical_attachment_id(self, session_id: str, file_id: str, *, thread_id: str | None = None) -> str:
        return self._resource_id(file_id, session_id=session_id, thread_id=thread_id, canonical=True)[0]

    def original_download_reference(self, session_id: str, file_id: str, *, thread_id: str | None = None) -> str:
        attachment_id, _ = self._resource_id(file_id, session_id=session_id, thread_id=thread_id)
        if not self._catalog.belongs_to_session(attachment_id, session_id, thread_id):
            raise FileNotFoundError("该会话没有此附件原件")
        return self.reference(attachment_id)

    def read_session_content(self, session_id: str, file_id: str, *, thumbnail_edge: int | None) -> ResourceFileContent:
        attachment_id, _ = self._resource_id(file_id, session_id=session_id)
        if not self._catalog.belongs_to_session(attachment_id, session_id, None):
            raise FileNotFoundError("该会话没有此附件")
        if thumbnail_edge is not None:
            return self.read_thumbnail(session_id, file_id, max_edge=thumbnail_edge)
        return self.read(session_id, file_id)

    async def list_thread_attachments(self, session_id: str, thread_id: str, *, after: str = "", limit: int = 100) -> ThreadAttachmentListDTO:
        # 调用方的 Session 读取准入覆盖 worker；只读 catalog 快照不再反向取得上传 holder。
        rows = await run_sync_shielded(self._catalog.thread_originals, session_id, thread_id, after=after, limit=limit + 1)
        page = rows[:limit]
        return ThreadAttachmentListDTO(session_id=session_id, thread_id=thread_id, items=[
            TurnAttachmentDTO(file_id=self.reference(version.attachment_id), directory_uri=self.directory_uri(version.attachment_id),
                              name=version.file_name, content_type=version.mime_type,
                              availability="unavailable" if availability == "tombstoned" else "available")
            for version, availability in page
        ], next_after=page[-1][0].attachment_id if len(rows) > limit else None)

    async def persist_inline(self, session_id: str, attachments: Sequence[AttachmentRef], *, thread_id: str, message_id: str) -> list[AttachmentRef]:
        if not message_id or ":" in message_id:
            raise ValueError("附件上传必须绑定非空且不含冒号的 message_id")
        self._catalog.acquire_access()
        persisted = []
        async with self.deletion_holder.lock_for(session_id, exclusive=False):
            for ordinal, attachment in enumerate(attachments):
                if attachment.data_url:
                    attachment = await self._persist_one(session_id, thread_id, message_id, ordinal, attachment)
                else:
                    await self._pin_reference(session_id, thread_id, message_id, ordinal, attachment)
                persisted.append(attachment)
            if persisted:
                # 普通读取按工作区授权；消息上传完成仍须核对真实消费 Thread 的准入。
                async with self._topology_gate.shared(), self._gate.exclusive(session_id):
                    self._assert_session_active(session_id, thread_id)
        return persisted

    async def _pin_reference(self, session_id: str, thread_id: str, message_id: str, ordinal: int, attachment: AttachmentRef) -> None:
        """既有 URI 输入也先取得原消息 pin，覆盖读正文到 canonical 接受的窗口。"""
        if not attachment.file_id.startswith("backyard://"):
            return
        parsed = parse_resource_uri(attachment.file_id, local_gateway_id=get_current_gateway_id())
        if parsed.kind != "attachments" and parsed.session_artifact_kind != "attachments":
            return
        attachment_id, children = self._resource_id(attachment.file_id, session_id=session_id, thread_id=thread_id)
        if not children:
            raise IsADirectoryError("附件输入必须指向目录内的文件")
        operation_id = "attref_" + hashlib.sha256(f"{session_id}|{thread_id}|{message_id}|{ordinal}".encode()).hexdigest()
        preimage = hashlib.sha256(canonical_json_bytes([session_id, thread_id, message_id, operation_id, attachment_id, attachment.file_id])).hexdigest()
        control = self._open_control_store(session_id)
        try:
            async with self._directory_operations.lock_for(attachment_id):
                await run_sync_shielded(self._ensure_held_directory, attachment_id)
                async with self._topology_gate.shared(), self._gate.exclusive(session_id):
                    generation = self._assert_session_active(session_id, thread_id)
                    pin = control.create_or_get_lease(operation_kind="attachment", operation_identity=operation_id,
                        preimage_hash=preimage, expected_generation=generation,
                        recovery_ref=f"attachment-ref:{session_id}:{thread_id}:{message_id}:{attachment_id}")
                    if pin.state == "active":
                        self._catalog.attach_directory(attachment_id, session_id=session_id, thread_id=thread_id,
                            binding_token=f"reference:{operation_id}", now=self._clock())
                    elif pin.state != "completed":
                        raise RuntimeError("附件引用 pin 已终止，不能重开原操作")
        finally:
            control.close()

    async def _persist_one(self, session_id: str, thread_id: str, message_id: str, ordinal: int, attachment: AttachmentRef) -> AttachmentRef:
        mime_type, data = _parse_data_url(attachment.data_url or "")
        if attachment.content_type is not None and attachment.content_type != mime_type:
            raise ValueError("附件 content_type 与 data_url MIME 不一致")
        return await self._persist_content(session_id, thread_id, message_id, ordinal, attachment, data, mime_type)

    async def admit_draft_upload(self, session_id: str, thread_id: str) -> None:
        self._catalog.acquire_access()
        async with self._topology_gate.shared(), self._gate.exclusive(session_id):
            self._assert_session_active(session_id, thread_id)

    def verified_draft_outcome(self, session_id: str, thread_id: str, upload_id: str) -> tuple[str, AttachmentRef | None]:
        """仅查询同一 ingest 的提交事实。恢复和结果读取都沿原目录 owner。"""
        operation_id = self._ingest_operation_id(session_id, thread_id, "draft_" + upload_id, 0)
        try:
            record = self._catalog.get_ingest_record(operation_id)
        except KeyError:
            try:
                control = self._open_control_store(session_id)
            except (FileNotFoundError, KeyError):
                return "aborted", None
            try:
                pin = control.find_lease_by_operation(operation_id)
            finally:
                control.close()
            return ("aborted" if pin is not None and pin.state in ("failed", "cancelled") else "absent"), None
        if record.state != "published":
            return record.state, None
        if self._catalog.connection.execute(
            "SELECT 1 FROM attachment_directory_associations "
            "WHERE attachment_id=? AND session_id=? AND thread_id=? AND binding_token=? AND state='active'",
            (record.attachment_id, session_id, thread_id, "upload:" + operation_id),
        ).fetchone() is None:
            return "published", None
        return "published", AttachmentRef(
            file_id=self.reference(record.attachment_id), directory_uri=self.directory_uri(record.attachment_id),
            name=record.file_name, content_type=record.mime_type,
        )

    @staticmethod
    def _ingest_operation_id(session_id: str, thread_id: str, message_id: str, ordinal: int) -> str:
        return "attkey_" + hashlib.sha256(f"{session_id}|{thread_id}|{message_id}|{ordinal}".encode()).hexdigest()

    async def accept_verified_draft(
        self, session_id: str, thread_id: str, *, upload_id: str, name: str,
        content_type: str, content: VerifiedFile,
    ) -> AttachmentRef:
        self._catalog.acquire_access()
        draft_id = "draft_" + upload_id
        attachment = AttachmentRef(file_id=draft_id, name=name, content_type=content_type)
        async with self.deletion_holder.lock_for(session_id, exclusive=False):
            return await self._persist_content(session_id, thread_id, draft_id, 0, attachment, content, content_type)

    async def _persist_content(self, session_id: str, thread_id: str, message_id: str, ordinal: int,
                               attachment: AttachmentRef, data: bytes | VerifiedFile, mime_type: str) -> AttachmentRef:
        length = len(data) if isinstance(data, bytes) else data.size
        if length > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"附件超过 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MiB 限制")
        digest = "sha256:" + (hashlib.sha256(data).hexdigest() if isinstance(data, bytes) else data.sha256)
        # 操作按明确消息及序号幂等；字节相同的不同消息/序号仍是独立上传。
        operation_id = self._ingest_operation_id(session_id, thread_id, message_id, ordinal)
        preimage = hashlib.sha256(canonical_json_bytes([session_id, thread_id, message_id, operation_id, digest, length, attachment.name, mime_type])).hexdigest()
        control = self._open_control_store(session_id)
        try:
            async with self._topology_gate.shared(), self._gate.exclusive(session_id):
                generation = self._assert_session_active(session_id, thread_id)
                pin = control.create_or_get_lease(operation_kind="attachment", operation_identity=operation_id, preimage_hash=preimage, expected_generation=generation, recovery_ref=f"attachment:{session_id}:{thread_id}:{message_id}")
            details = {"session_id": session_id, "thread_id": thread_id, "message_id": message_id, "lease_id": pin.lease_id}
            await observe_phase(operation_id, "attachment.ingest.pin_acquired", details=details)
            record = self._catalog.create_ingest(operation_id=operation_id, ingest_id="ing_" + hashlib.sha256(operation_id.encode()).hexdigest()[:32], session_id=session_id, thread_id=thread_id, message_id=message_id, pin=pin, digest=digest, length=length, file_name=attachment.name, mime_type=mime_type, now=self._clock())
            if pin.state != "active":
                if pin.state != "completed" or record.state != "published":
                    raise RuntimeError("附件上传 pin 已终止，不能重开原操作")
                await run_sync_shielded(self._verify_published_original, record)
                return AttachmentRef(file_id=self.reference(record.attachment_id), directory_uri=self.directory_uri(record.attachment_id), name=record.file_name, content_type=record.mime_type)
            details["attachment_id"] = record.attachment_id
            await observe_phase(operation_id, "attachment.ingest.preparing", details=details)
            try:
                async with self._directory_operations.lock_for(record.attachment_id):
                    await run_sync_shielded(self._write_directory, record, data)
                    self._catalog.mark_ingest_durable(operation_id, now=self._clock())
                    await observe_phase(operation_id, "attachment.ingest.directory_durable", details=details)
                async with self._topology_gate.shared(), self._gate.exclusive(session_id):
                    if not control.verify_lease_token(lease_id=pin.lease_id, fencing_token=pin.fencing_token) or self._assert_session_active(session_id, thread_id) != pin.captured_lifecycle_generation:
                        raise SessionDeletionPendingError("附件 pin 或 Session 代次已失效，拒绝发布")
                    record = self._catalog.publish_ingest(operation_id, now=self._clock())
                await observe_phase(operation_id, "attachment.ingest.published", details=details)
            except BaseException:
                if self._catalog.get_ingest_record(operation_id).state == "published":
                    raise
                self._catalog.abort_ingest_record(ingest_idempotency_key=operation_id, reason="附件写入或发布失败", now=self._clock())
                # writer 已退出才清理本 intent 的目录，不能碰其它上传的正文。
                remove_directory(resolve_staging_path(self._attachments_root, record.staging_relative_locator))
                remove_directory(resolve_attachment_directory(self._attachments_root, record.relative_locator))
                if is_draft_upload(message_id):
                    await run_sync_shielded(self._remove_unused_upload_versions, (record.digest,))
                if control.verify_lease_token(lease_id=pin.lease_id, fencing_token=pin.fencing_token):
                    self._settle_pin(control, pin, outcome="failed")
                raise
            return AttachmentRef(file_id=self.reference(record.attachment_id), directory_uri=self.directory_uri(record.attachment_id), name=record.file_name, content_type=record.mime_type)
        finally:
            control.close()

    def _verify_published_original(self, record: DirectoryIngestRecord) -> None:
        with self.directory_access(record.attachment_id):
            root = self._ensure_held_directory(record.attachment_id)
            verify_content(resolve_attachment_file(root, ("original", "content")), record.digest, record.length, record.attachment_id)

    def _write_directory(self, record: DirectoryIngestRecord, data: bytes | VerifiedFile) -> None:
        with workspace_file_mutation_lock(self._workspace_root):
            version = save_file_version(self._attachments_root, data if isinstance(data, bytes) else data.source,
                                        digest=record.digest, length=record.length, attachment_id=record.attachment_id)
        destination = resolve_attachment_directory(self._attachments_root, record.relative_locator)
        if destination.exists():
            verify_content(resolve_attachment_file(destination, ("original", "content")), record.digest, record.length, record.attachment_id)
            return
        staging = resolve_staging_path(self._attachments_root, record.staging_relative_locator)
        if staging.exists():
            raise RuntimeError("上传 staging 已存在；须先沿原恢复入口核实，不能覆盖")
        staging.mkdir(parents=True, mode=0o700)
        restrict_private_path_access(staging, is_directory=True)
        for name in ("original", "preview", "derived"):
            child = staging / name
            child.mkdir(mode=0o700)
            restrict_private_path_access(child, is_directory=True)
        original = staging / "original/content"
        with original.open("xb") as stream:
            restrict_private_path_access(original, descriptor=stream.fileno())
            if isinstance(data, bytes):
                stream.write(data)
            else:
                with version.open("rb") as source:
                    shutil.copyfileobj(source, stream, length=256 * 1024)
            stream.flush()
            os.fsync(stream.fileno())
        protect_original(staging)
        for name in ("original", "preview", "derived"):
            fsync_directory(staging / name)
        fsync_directory(staging)
        details = {"session_id": record.owner_session_id, "thread_id": record.owner_thread_id,
                   "message_id": record.message_id, "attachment_id": record.attachment_id, "lease_id": record.pin_lease_id}
        observe_phase_sync(record.ingest_idempotency_key, "attachment.ingest.directory_staged", details=details)
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.rename(staging, destination)
        fsync_directory(destination.parent)
        fsync_directory(staging.parent)
        observe_phase_sync(record.ingest_idempotency_key, "attachment.ingest.directory_renamed", details=details)
        verify_content(resolve_attachment_file(destination, ("original", "content")), record.digest, record.length, record.attachment_id)

    def resolve_directory_uri(self, parsed: ParsedResourceUri, *, for_write: bool = False, materialize: bool = True) -> Path:
        if parsed.kind != "attachments" or parsed.scope != "workspace" or parsed.scope_id != self.workspace_id or parsed.gateway_authority is not None:
            raise ValueError("附件目录 URI 不属于本机固定工作区")
        attachment_id = parsed.tail_segments[0]
        children = parsed.tail_segments[1:]
        if for_write and (not children or children[0] != "derived"):
            raise ForbiddenError("附件原件和预览只读，处理结果必须写入 derived 目录")
        if materialize:
            with self.directory_access(attachment_id):
                root = self._ensure_held_directory(attachment_id)
                if not children or children[0] == "preview":
                    self._ensure_preview(attachment_id, root)
        else:
            record = self._catalog.get_directory(attachment_id)
            if record is None or record.availability == "tombstoned":
                raise FileNotFoundError(f"附件资源不存在：attachment_id={attachment_id}")
            root = resolve_attachment_directory(self._attachments_root, record.relative_locator)
        return resolve_attachment_file(root, children)

    def read(self, session_id: str | None, file_id: str, *, owner_thread_id: str | None = None, max_bytes: int | None = None) -> ResourceFileContent:
        attachment_id, children = self._resource_id(file_id, session_id=session_id, thread_id=owner_thread_id)
        with self.access_files(attachment_id), workspace_file_mutation_lock(self._workspace_root):
            root = self._ensure_directory_locked(attachment_id)
            if children == ("preview", "512.webp"):
                self._ensure_preview(attachment_id, root)
            path = resolve_attachment_file(root, children)
            if not path.is_file():
                raise FileNotFoundError(f"附件文件不存在：{file_id}")
            try:
                with path.open("rb") as stream:
                    data = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
                if max_bytes is not None and len(data) > max_bytes:
                    raise ValueError(f"附件文件超过 {max_bytes} 字节上限：{file_id}")
            except OSError as error:
                raise OSError(error.errno, error.strerror, file_id) from error
            version = self._catalog.file_version(attachment_id, "/".join(children))
            if children and children[0] in {"original", "preview"}:
                if version is None:
                    raise RuntimeError("附件原件或预览缺少已登记版本")
                verify_content(data, version.digest, version.length, attachment_id)
            mime_type = version.mime_type if version is not None else mimetypes.guess_type(path.name)[0]
            result = ResourceFileContent(data, mime_type or "application/octet-stream")
        return result

    def released_preview_length(self, parsed: ParsedResourceUri) -> int | None:
        attachment_id, children = self._resource_id(parsed.display_uri, session_id=None)
        if children != ("preview", "512.webp"):
            return None
        with self.directory_access(attachment_id):
            record = self._catalog.get_directory(attachment_id)
            if record is None or record.availability == "tombstoned":
                raise FileNotFoundError("附件资源不存在")
            if record.availability == "available":
                root = resolve_attachment_directory(self._attachments_root, record.relative_locator)
                if resolve_attachment_file(root, children).exists():
                    return None
            version = self._catalog.file_version(attachment_id, "preview/512.webp")
            if version is None:
                raise FileNotFoundError("附件预览尚未生成")
            return version.length

    def file_metadata(self, parsed: ParsedResourceUri) -> tuple[str, str]:
        """原文件入口只投影 catalog 元数据，不读取正文或自行重建目录。"""
        attachment_id, children = self._resource_id(parsed.display_uri, session_id=None)
        self._catalog.require_available_directory(attachment_id)
        if not children:
            raise IsADirectoryError("附件原件元数据必须明确指向目录内的文件")
        version = self._catalog.file_version(attachment_id, "/".join(children))
        if children[0] in {"original", "preview"} and version is None:
            raise RuntimeError("附件原件或预览缺少已登记版本")
        if version is not None:
            return version.file_name or children[-1], version.mime_type or "application/octet-stream"
        return children[-1], mimetypes.guess_type(children[-1])[0] or "application/octet-stream"

    def describe_reference(self, attachment: AttachmentRef, *, session_id: str | None) -> AttachmentRef:
        attachment_id, children = self._resource_id(attachment.file_id, session_id=session_id)
        with self.access_files(attachment_id):
            directory = self._ensure_held_directory(attachment_id)
            if children == ("preview", "512.webp"):
                self._ensure_preview(attachment_id, directory)
            if not children:
                raise IsADirectoryError("附件输入必须明确指向目录内的文件")
            if not resolve_attachment_file(directory, children).is_file():
                raise FileNotFoundError(f"附件文件不存在：{attachment.file_id}")
            directory_uri = self.directory_uri(attachment_id)
            if attachment.directory_uri is not None and parse_resource_uri(attachment.directory_uri, local_gateway_id=get_current_gateway_id()).display_uri != parse_resource_uri(directory_uri, local_gateway_id=get_current_gateway_id()).display_uri:
                raise ValueError("附件 directory_uri 与原件身份不一致")
            version = self._catalog.file_version(attachment_id, "/".join(children))
            result = attachment.model_copy(update={
                "directory_uri": directory_uri,
                "name": attachment.name or (version.file_name if version is not None else children[-1]),
                "content_type": attachment.content_type or self.read(session_id, attachment.file_id).content_type,
            })
        return result

    def read_thumbnail(self, session_id: str | None, file_id: str, *, max_edge: int = 512) -> ResourceFileContent:
        if not 64 <= max_edge <= MODEL_IMAGE_MAX_EDGE:
            raise ValueError(f"图片缩略图 max_edge 必须在 64 到 {MODEL_IMAGE_MAX_EDGE} 之间")
        attachment_id, _ = self._resource_id(file_id, session_id=session_id)
        with self.access_files(attachment_id):
            result = self._read_thumbnail_held(session_id, file_id, attachment_id=attachment_id, max_edge=max_edge)
        return result

    def _read_thumbnail_held(self, session_id: str | None, file_id: str, *, attachment_id: str, max_edge: int) -> ResourceFileContent:
        uri = file_uri_child(self.directory_uri(attachment_id), "preview", "512.webp")
        version = self._catalog.file_version(attachment_id, "preview/512.webp")
        if max_edge == 512 and version is not None:
            return self.read(session_id, uri)
        source = self.read(session_id, file_id, max_bytes=IMAGE_SOURCE_MAX_BYTES)
        if not source.content_type.startswith("image/"):
            raise ValueError(f"附件不是图片，无法生成缩略图：{file_id}")
        try:
            preview = prepare_image(BytesIO(source.data), max_edge=max_edge)
        except OSError as error:
            raise ValueError(f"附件图片已损坏或不是有效图片：{file_id}") from error
        content = preview.data
        if max_edge == 512:
            with self.directory_access(attachment_id), workspace_file_mutation_lock(self._workspace_root):
                root = self._ensure_directory_locked(attachment_id)
                path = resolve_attachment_file(root, ("preview", "512.webp"))
                if path.exists():
                    # 未登记的成品只能与本次确定生成结果一致，不能吸收半写或损坏字节。
                    verify_content(path, "sha256:" + hashlib.sha256(content).hexdigest(), len(content), attachment_id)
                else:
                    self._publish_preview(path, content)
                digest = "sha256:" + hashlib.sha256(content).hexdigest()
                self._catalog.publish_file_version(AttachmentFileVersion(attachment_id, "preview/512.webp", "preview", digest, len(content), None, "image/webp"))
        return preview

    @asynccontextmanager
    async def admit_directory(self, attachment_id: str) -> AsyncIterator[None]:
        async def settle() -> None:
            await run_sync_shielded(self._settle_directory_access, attachment_id)

        try:
            async with self._directory_operations.lock_for(attachment_id):
                await run_sync_shielded(self._ensure_held_directory, attachment_id)
                yield
        finally:
            primary_error = sys.exception()
            try:
                await run_cleanup_shielded(settle)
            except BaseException as cleanup_error:
                if primary_error is not None:
                    raise BaseExceptionGroup("附件访问失败且工作副本结清失败", [primary_error, cleanup_error]) from None
                raise

    @asynccontextmanager
    async def admit_working_directory(self, target: Path) -> AsyncIterator[str | None]:
        """短时保护准入；真实进程的持久 lease 由 Terminal owner 在此边界内发布。"""
        reference = await run_sync_shielded(self.reference_for_path, target)
        if reference is None:
            yield None
            return
        attachment_id = parse_resource_uri(reference).tail_segments[0]
        async with self._directory_operations.lock_for(attachment_id):
            # holder 覆盖排队和原生访问结算；取消不能提前释放工作副本。
            yield await run_sync_shielded(self._require_working_directory, target, reference, attachment_id)

    def _require_working_directory(self, target: Path, reference: str, attachment_id: str) -> str:
        self._ensure_held_directory(attachment_id)
        self._catalog.require_available_directory(attachment_id)
        if self.reference_for_path(target) != reference or not target.is_dir():
            raise FileNotFoundError("Shell 工作目录的附件版本不可用")
        self._catalog.request_working_copy_check(attachment_id, now=self._clock())
        if self._leases is not None:
            resource = self._leases.get(attachment_id)
            if resource is not None and resource.status != "running":
                self._leases.update_external_state(attachment_id, lifetime_scope="workspace", status="running")
        # 公开引用带当前 Gateway 身份，持久终端 intent 保存同一目标的本机规范 URI。
        return parse_resource_uri(self.directory_uri(attachment_id), local_gateway_id=get_current_gateway_id()).display_uri

    async def process_pending_directories(self, *, leases: ExternalResourceLeaseLedger | None = None,
                                          attachment_ids: Sequence[str] | None = None) -> tuple[str, ...]:
        """最后关联解除、占用结清、显式重试和启动恢复共用唯一处理入口。"""
        ledger = leases if leases is not None else self._leases
        if ledger is None:
            raise RuntimeError("附件工作副本处理尚未注入原资源占用账本")
        released = []
        failures = []
        candidates = await run_sync_shielded(self._catalog.pending_directories, attachment_ids=attachment_ids)
        for candidate in candidates:
            try:
                if await run_sync_shielded(self._try_process_directory, candidate.attachment_id, ledger):
                    released.append(candidate.attachment_id)
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as error:
                failures.append(error)
        if failures:
            if len(failures) == 1:
                raise failures[0]
            raise ExceptionGroup("附件工作副本处理失败，原目录与待处理事实已保留", failures)
        return tuple(released)

    @contextmanager
    def access_files(self, *attachment_ids: str, for_write: bool = False) -> Iterator[None]:
        """真实正文 I/O 结束后结清待处理；重开和普通读不制造解绑事件。"""
        try:
            with self.directory_access(*attachment_ids):
                try:
                    yield
                finally:
                    primary_error = sys.exception()
                    try:
                        if for_write:
                            for attachment_id in attachment_ids:
                                self._catalog.request_working_copy_check(attachment_id, now=self._clock())
                    except BaseException as cleanup_error:
                        if primary_error is not None:
                            raise BaseExceptionGroup("附件修改失败且待处理登记失败", [primary_error, cleanup_error]) from None
                        raise
        finally:
            primary_error = sys.exception()
            try:
                for attachment_id in attachment_ids:
                    self._settle_directory_access(attachment_id)
            except BaseException as cleanup_error:
                if primary_error is not None:
                    raise BaseExceptionGroup("附件访问失败且工作副本结清失败", [primary_error, cleanup_error]) from None
                raise

    def _settle_directory_access(self, attachment_id: str) -> None:
        if self._leases is None or self._directory_access_held(attachment_id):
            return
        pending = self._catalog.pending_directories(attachment_ids=(attachment_id,))
        if pending:
            self._try_process_directory(attachment_id, self._leases)

    def _try_process_directory(self, attachment_id: str, ledger: ExternalResourceLeaseLedger) -> bool:
        try:
            with self.directory_access(attachment_id, wait=False):
                if ledger.get(attachment_id) is not None and ledger.leases_for_resource(attachment_id):
                    self._catalog.retain_working_copy(attachment_id,
                        reason="真实操作仍占用附件目录，等待原 owner 核实结清", now=self._clock())
                    return False
                try:
                    return self._release_directory(attachment_id, ledger)
                except (OSError, sqlite3.Error, RuntimeError, ValueError) as error:
                    self._catalog.retain_working_copy(attachment_id,
                        reason=f"工作副本处理未完成：{type(error).__name__}: {error}", now=self._clock())
                    raise
        except portalocker.AlreadyLocked:
            return False

    def _release_directory(self, attachment_id: str, leases: ExternalResourceLeaseLedger) -> bool:
        with workspace_file_mutation_lock(self._workspace_root):
            try:
                record = self._catalog.require_releasable_directory(attachment_id, now=self._clock())
            except AttachmentDirectoryRetainedError as error:
                self._catalog.retain_working_copy(attachment_id, reason=str(error), now=self._clock())
                return False
            if self._file_operations is not None and self._file_operations.attachment_directory_in_use(attachment_id):
                self._catalog.retain_working_copy(attachment_id, reason="原文件操作尚未结清，保留附件工作副本", now=self._clock())
                return False
            if record.availability == "released":
                return False
            if record.availability == "rebuilding":
                self._ensure_directory_locked(attachment_id)
                record = self._catalog.require_available_directory(attachment_id)
            root = resolve_attachment_directory(self._attachments_root, record.relative_locator)
            if record.availability == "available":
                self._require_saved_original(attachment_id)
                if not self._matches_initial_baseline(attachment_id, root):
                    self._catalog.retain_working_copy(attachment_id, reason="目录相对上传初始基线有修改，保留原位置与处理结果", now=self._clock(), pending=False)
                    return False
                self._catalog.set_working_copy_state(attachment_id, expected="available", state="releasing", now=self._clock())
            else:
                self._require_saved_original(attachment_id)
                if root.exists() and not self._matches_initial_baseline(attachment_id, root, partial=True):
                    raise RuntimeError("释放中断后出现非基线内容，保留附件目录")
            remove_directory(root)
        # 状态及原 holder 继续关闭准入，账本不占无关文件的工作区写锁。
        if leases.get(attachment_id) is not None:
            leases.update_external_state(attachment_id, lifetime_scope="workspace", status="stopped")
        self._catalog.set_working_copy_state(attachment_id, expected="releasing", state="released", now=self._clock())
        return True

    async def settle_working_directory(self, reference: str) -> None:
        attachment_id = parse_resource_uri(reference).tail_segments[0]
        await self.process_pending_directories(attachment_ids=(attachment_id,))

    def _assert_session_active(self, session_id: str, thread_id: str) -> int:
        """gate 内 fresh 校验 catalog 节点 active、fence active 且 thread 未失效。"""
        node = self._path_resolver.catalog_store.get_node(session_id)
        if node.state != "active":
            raise SessionDeletionPendingError(
                "Session catalog 节点非 active，拒绝附件准入/发布: "
                f"session_id={session_id}, state={node.state!r}"
            )
        control = self._open_control_store(session_id)
        try:
            state, generation = control.get_fence()
            if state != "active":
                raise SessionDeletionPendingError(
                    "Session fence 非 active，拒绝附件准入/发布: "
                    f"session_id={session_id}, fence_state={state!r}"
                )
            main_thread_id = self._path_resolver.main_thread_id(session_id)
            if thread_id == main_thread_id:
                control.verify_matches_catalog_main_thread(thread_id)
            else:
                control.get_published_child_thread_locator(thread_id)
            return generation
        except KeyError as error:
            raise SessionDeletionPendingError(
                "Session 控制库缺少 fence/main row，拒绝附件准入: "
                f"session_id={session_id}: {error}"
            ) from error
        finally:
            control.close()

    def _open_control_store(self, session_id: str) -> SessionControlStore:
        self._catalog.acquire_access()
        session_dir = self._path_resolver.resolve_session_node(session_id)
        return SessionControlStore(session_dir / "session-control.sqlite")


def _parse_data_url(data_url: str) -> tuple[str, bytes]:
    if not data_url.startswith("data:"):
        raise ValueError("附件 data_url 必须以 data: 开头")
    header, separator, payload = data_url.partition(",")
    if not separator:
        raise ValueError("附件 data_url 缺少逗号分隔符")
    content_type = header.removeprefix("data:").split(";", 1)[0]
    if not content_type:
        raise ValueError("附件 data_url 缺少 MIME 类型")
    if ";base64" not in header:
        return content_type, unquote_to_bytes(payload)
    try:
        return content_type, base64.b64decode(payload, validate=True)
    except ValueError as error:
        raise ValueError("附件 data_url 包含非法 base64 数据") from error
