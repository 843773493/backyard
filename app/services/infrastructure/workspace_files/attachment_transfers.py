"""工作区传输与附件 ingest 的交付边界。"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_upload_paths import upload_staging_root
from app.schemas.internal_v2.workspace_file_transfers import (
    AttachmentTransferFromFile,
    AttachmentTransferIntent,
    AttachmentUploadReceipt,
    AttachmentUploadStart,
)
from app.services.infrastructure.attachment_blob_catalog.uploads import (
    MAX_ATTACHMENT_BYTES,
)
from app.services.infrastructure.file_transfers.content import (
    UploadIntegrityError,
    VerifiedFile,
)
from app.services.infrastructure.file_transfers.reception import (
    UPLOAD_LIFETIME_SECONDS,
    ensure_private_root,
)
from app.services.infrastructure.workspace_files.store import (
    AttachmentTransferRecord,
    TransferRecord,
    WorkspaceFileOperationConflictError,
    WorkspaceTransferPublicationDeniedError,
    digest,
)

if TYPE_CHECKING:
    from app.schemas.internal_v2.message import AttachmentRef
    from app.services.infrastructure.workspace_files.filesystem import (
        PreparedFileDownload,
    )
    from app.services.infrastructure.workspace_files.receiving import (
        WorkspaceUploadReceiver,
    )


class AttachmentUploadOwner(Protocol):
    async def admit_draft_upload(self, session_id: str, thread_id: str) -> None: ...

    def verified_draft_outcome(self, session_id: str, thread_id: str, upload_id: str) -> tuple[str, AttachmentRef | None]: ...

    async def accept_verified_draft(self, session_id: str, thread_id: str, *, upload_id: str, name: str,
                                    content_type: str, content: VerifiedFile) -> AttachmentRef: ...


class WorkspaceAttachmentTransfers:
    def __init__(self, receiver: WorkspaceUploadReceiver, attachments: AttachmentUploadOwner | None) -> None:
        self.receiver = receiver
        self.owner = receiver.owner
        self._attachments = attachments

    @property
    def attachments(self) -> AttachmentUploadOwner:
        if self._attachments is None:
            raise RuntimeError("附件上传 owner 尚未装配")
        return self._attachments

    async def begin(self, payload: AttachmentUploadStart, actor: str) -> AttachmentUploadReceipt:
        if payload.file.size > MAX_ATTACHMENT_BYTES or not 1 <= len(payload.file.path) <= 255 or "\0" in payload.file.path:
            raise ValueError("附件名称或大小不符合上传限制")
        await self.attachments.admit_draft_upload(payload.session_id, payload.thread_id)
        async with self.owner._accept_lock:
            self.owner.require_ready()
            return await run_sync_shielded(self._begin, payload, actor)

    def _begin(self, payload: AttachmentUploadStart, actor: str) -> AttachmentUploadReceipt:
        ensure_private_root(upload_staging_root(self.owner.workspace))
        state = self._attachment_state(payload, payload.file.model_dump(), payload.content_type)
        return self.owner.store.accept_attachment_transfer(payload.operation_id, actor, digest(payload.model_dump()), state)

    def _attachment_state(self, payload: AttachmentTransferIntent, manifest: dict, content_type: str) -> dict:
        return {"session_id": payload.session_id, "thread_id": payload.thread_id, "content_type": content_type,
                "result_key_hash": digest(payload.result_key),
                "transfer": {"files": [manifest], "client_id": payload.client_id, "sender": None,
                             "sender_actor": None, "progress": {}, "expires_at": int(time.time()) + UPLOAD_LIFETIME_SECONDS}}

    async def begin_from_file(
        self, payload: AttachmentTransferFromFile, resolve_source: Callable[[], PreparedFileDownload], actor: str, gateway_id: str, request_id: str,
    ) -> AttachmentUploadReceipt:
        await self.attachments.admit_draft_upload(payload.session_id, payload.thread_id)
        if "\0" in payload.name:
            raise ValueError("附件名称不能包含空字符")
        request_hash = digest(payload.model_dump())
        async with self.receiver.lock(payload.operation_id):
            receipt = await run_sync_shielded(self.owner.store.replay_attachment_transfer, payload.operation_id, actor, request_hash)
            if receipt is None:
                source = await run_sync_shielded(resolve_source)
                async with self.owner.paths.admit(source.uri):
                    verified = await run_sync_shielded(VerifiedFile.inspect_source, source.path, limit=MAX_ATTACHMENT_BYTES)
                manifest = {"path": payload.name, "size": verified.size, "hashes": []}
                state = self._attachment_state(payload, manifest, payload.content_type or source.media_type)
                state["transfer"].update(source_reference=source.uri, verified_size=verified.size, verified_sha256=verified.sha256,
                                         publication_gateway=gateway_id, publication_request_id=request_id)
                async with self.owner._accept_lock:
                    self.owner.require_ready()
                    receipt = await run_sync_shielded(self.owner.store.accept_attachment_transfer, payload.operation_id, actor,
                                                       request_hash, state, state="processing")
            if receipt.state == "processing":
                record = await run_sync_shielded(self.owner.store.get_attachment_transfer, receipt.operation_id, actor)
                return await self.receiver.ready(record, gateway_id, request_id)
            return receipt

    async def admit(self, record: TransferRecord) -> None:
        if isinstance(record, AttachmentTransferRecord):
            await self.attachments.admit_draft_upload(record.payload["session_id"], record.payload["thread_id"])

    def outcome(self, record: AttachmentTransferRecord) -> tuple[str, AttachmentRef | None]:
        return self.attachments.verified_draft_outcome(
            record.payload["session_id"], record.payload["thread_id"], record.operation_id,
        )

    async def _settle_attachment(self, record: AttachmentTransferRecord, state: str, detail: str | None = None) -> None:
        await run_sync_shielded(self.receiver._update_receiving, record, state=state, payload=record.payload,
                                error_code="attachment_unavailable" if detail else None, error_detail=detail)
        await run_sync_shielded(self.receiver._cleanup, record)

    async def _record_pending(self, record: AttachmentTransferRecord, detail: str) -> None:
        if record.receipt.error_detail != detail:
            await run_sync_shielded(
                self.receiver._update_receiving, record, state="processing", payload=record.payload,
                error_code="attachment_delivery_pending", error_detail=detail,
            )

    async def recover(self) -> None:
        after = 0
        while records := await run_sync_shielded(self.owner.store.attachment_deliveries_pending, after):
            for record in records:
                async with self.receiver.lock(record.operation_id):
                    current = self.owner.store.get_attachment_transfer(record.operation_id, record.actor)
                    if current.state == "processing":
                        await self.deliver(current, "", "")
            after = records[-1].receipt.queue_seq

    async def deliver(self, record: AttachmentTransferRecord, gateway_id: str, request_id: str) -> None:
        if record.state != "processing":
            part = self.receiver.part(record, 0)
            self.receiver._part_progress(record, 0).require_complete()
            try:
                proof = await run_sync_shielded(part.verify)
            except (UploadIntegrityError, FileNotFoundError) as error:
                detail = "目标暂存无法通过完整性校验，请选择原文件重新续传"
                await run_sync_shielded(self.receiver._reset_part, record, 0, part, detail)
                raise WorkspaceFileOperationConflictError(detail) from error
            payload = self.receiver._with_transfer(record, verified_sha256=proof.sha256, publication_gateway=gateway_id,
                                          publication_request_id=request_id)
            # 权限核对成功后才取得不可取消的交付准入。
            await run_sync_shielded(self.receiver._authorize_publication, record.actor, payload["transfer"])
            await run_sync_shielded(self.receiver._update_receiving, record, state="processing", payload=payload)
            record = self.owner.store.get_attachment_transfer(record.operation_id, record.actor)
        else:
            outcome, _ = await run_sync_shielded(self.outcome, record)
            if outcome == "published":
                await self._settle_attachment(record, "committed")
                return
            if outcome == "aborted":
                await self._settle_attachment(record, "rejected", "附件原件未发布，原上传已中止")
                return
            if outcome != "absent":
                await self._record_pending(record, "附件原件交付尚未核实")
                return
            try:
                await run_sync_shielded(self.receiver.authorize_publication, record)
            except WorkspaceTransferPublicationDeniedError as error:
                await self._settle_attachment(record, "rejected", str(error))
                return
            except WorkspaceFileOperationConflictError as error:
                await self._record_pending(record, str(error))
                return
        transfer = record.payload["transfer"]
        try:
            if source := transfer.get("source_reference"):
                async with self.owner.paths.admit(source):
                    path = await run_sync_shielded(self.owner.paths.native, source)
                    content = VerifiedFile(path, transfer["verified_size"], transfer["verified_sha256"])
                    await self._accept_attachment_bytes(record, content)
            else:
                part = self.receiver.part(record, 0)
                await self._accept_attachment_bytes(record, VerifiedFile(part.path, part.size, transfer["verified_sha256"]))
        except Exception as error:
            outcome, _ = await run_sync_shielded(self.outcome, record)
            if outcome == "published":
                await self._settle_attachment(record, "committed")
                return
            if outcome == "aborted" or isinstance(error, (SessionDeletionPendingError, FileNotFoundError, KeyError, UploadIntegrityError)):
                await self._settle_attachment(record, "rejected", "附件原件未交付，请检查文件和会话状态")
                return
            raise
        else:
            await self._settle_attachment(record, "committed")

    async def _accept_attachment_bytes(self, record: AttachmentTransferRecord, content: VerifiedFile) -> None:
        await self.attachments.accept_verified_draft(
            record.payload["session_id"], record.payload["thread_id"], upload_id=record.operation_id,
            name=record.payload["transfer"]["files"][0]["path"], content_type=record.payload["content_type"], content=content,
        )
