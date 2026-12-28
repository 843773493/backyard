"""在 Workspace 产品入口装配接收记录、授权和业务交付。"""

from __future__ import annotations

import asyncio
import os
import secrets
import shutil
import time
from collections.abc import AsyncIterator
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

import httpx
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.core.exceptions import ForbiddenError
from app.core.failures import mark_public_failure, report_failure
from app.core.filesystem import fsync_directory, native_io_path
from app.core.in_flight_read import start_in_flight_read
from app.core.path_utils import safe_join
from app.core.resource_uri import file_uri_child, parse_resource_uri
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_upload_paths import upload_staging_root
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceDirectoryKeyDTO,
    WorkspaceFileMutationIntentDTO,
)
from app.schemas.internal_v2.workspace_file_transfers import (
    UPLOAD_PUBLICATION_AUTH_PATH,
    WorkspaceUploadFile,
    WorkspaceUploadStart,
)
from app.services.infrastructure.file_transfers.content import (
    UploadIntegrityError,
)
from app.services.infrastructure.file_transfers.reception import (
    UPLOAD_LIFETIME_SECONDS,
    PartProgress,
    claim_sender,
    ensure_private_root,
    remove_private_part,
    remove_private_reception,
    require_claimable,
    require_sender,
)
from app.services.infrastructure.file_transfers.up2k import (
    Up2kEndpoint,
    UploadPart,
)
from app.services.infrastructure.workspace_files.attachment_transfers import (
    WorkspaceAttachmentTransfers,
)
from app.services.infrastructure.workspace_files.store import (
    AttachmentTransferRecord,
    FileOperationRecord,
    TransferRecord,
    WorkspaceFileOperationConflictError,
    WorkspaceTransferPublicationDeniedError,
    digest,
)

if TYPE_CHECKING:
    from app.services.infrastructure.workspace_files.attachment_transfers import (
        AttachmentUploadOwner,
    )
    from app.services.infrastructure.workspace_files.operations import (
        WorkspaceFileOperations,
    )


class WorkspaceUploadReceiver:
    def __init__(self, owner: WorkspaceFileOperations, attachments: AttachmentUploadOwner | None = None) -> None:
        self.owner = owner
        self.attachment_transfers = WorkspaceAttachmentTransfers(self, attachments)
        # 固定规模的锁覆盖认领、分片、取消、恢复和接收→发布的交接。
        self._locks = tuple(asyncio.Lock() for _ in range(64))
        self._observation_lock = asyncio.Lock()
        self._observed_sequence = 0
        self._observed_records: list[tuple[str, dict]] | None = None
        self._snapshot_reads: dict[tuple[str, int | None, object], asyncio.Task[dict]] = {}
        self._receipt_reads: dict[tuple[str, str, object], asyncio.Task[TransferRecord]] = {}

    def lock(self, operation_id: str) -> asyncio.Lock:
        return self._locks[hash(operation_id) % len(self._locks)]

    @staticmethod
    def _manifest(files: list[WorkspaceUploadFile], empty_directories: list[str]) -> tuple[list[dict], list[str]]:
        paths: set[tuple[str, ...]] = set()
        def normalized(path: str) -> str:
            parts = path.replace("\\", "/").split("/")
            if (PureWindowsPath(path).drive
                    or any(part in ("", ".", "..") or "\x00" in part for part in parts)):
                raise ValueError("上传文件必须使用目标目录下的非空相对路径")
            key = tuple(os.path.normcase(part) for part in parts)
            if key in paths:
                raise FileExistsError("上传清单包含重复路径")
            paths.add(key)
            return "/".join(parts)

        manifest = [{**item.model_dump(), "path": normalized(item.path)} for item in files]
        directories = [normalized(path) for path in empty_directories]
        if any(parts[:length] in paths for parts in paths for length in range(1, len(parts))):
            raise ValueError("上传清单中文件或空目录同时用作上级目录")
        return manifest, directories

    async def begin(self, path: str, scope: str, payload: WorkspaceUploadStart, actor: str):
        self.owner.require_ready()
        async with self.owner._accept_lock:
            self.owner.require_ready()
            return await run_sync_shielded(self._begin, path, scope, payload, actor)

    def _begin(self, path: str, scope: str, payload: WorkspaceUploadStart, actor: str):
        intent = payload.intent
        key, target = self.owner._target(path, scope, intent, actor)
        if key != intent.directory_key:
            raise WorkspaceFileOperationConflictError("上传意图的目标与原目录路由不一致")
        if actor != "local" and parse_resource_uri(key.path).kind != "files":
            raise ForbiddenError("联邦文件上传只接受普通文件目录")
        files, directories = self._manifest(payload.files, payload.empty_directories)
        request_hash = digest({"kind": "upload", "intent": intent.model_dump(), "files": files,
                               "empty_directories": directories, "client_id": payload.client_id,
                               "server_source": payload.server_source, "source_version": payload.source_version})
        original = self.owner.store.replay(intent.client_operation_id, actor, request_hash)
        if original is not None:
            return original
        root = upload_staging_root(self.owner.workspace)
        try:
            ensure_private_root(root)
        except OSError as error:
            detail = f"私有文件接收卷准备失败: error={type(error).__name__}, errno={error.errno}"
            mark_public_failure(error, report_failure(error, detail=detail))
            raise
        transfer = {"files": files, "empty_directories": directories, "server_source": payload.server_source,
                    "source_version": payload.source_version,
                    "client_id": payload.client_id, "sender": None, "sender_actor": None,
                    "expires_at": int(time.time()) + UPLOAD_LIFETIME_SECONDS, "progress": {}}
        # SQLite 持久登记先于任何上游写入。实际暂存叶目录在首次认领后创建。
        return self.owner._accept("upload", key, target, intent, actor, {"transfer": transfer},
                                  root / intent.client_operation_id, request_hash)

    def get(self, operation_id: str, actor: str) -> TransferRecord:
        return self.owner.store.get_transfer(operation_id, actor, local_observer=True)

    def require_receiving(self, record: TransferRecord, sender: str, actor: str) -> None:
        self.owner.require_ready()
        transfer = record.payload["transfer"]
        require_sender(record.state, transfer.get("expires_at", 0),
                       authorized=(transfer.get("sender"), transfer.get("sender_actor")) == (sender, actor),
                       pausing=bool(transfer.get("pause_requested")))
        if isinstance(record, FileOperationRecord):
            key = record.payload["target"]
            for item in transfer["files"]:
                self.owner.paths.native(file_uri_child(key, *item["path"].split("/")), for_write=True)

    def claim(self, record: TransferRecord, files: list[WorkspaceUploadFile], actor: str, *, resume: bool = False,
              retry_path: str | None = None) -> str:
        self.owner.require_ready()
        if isinstance(record, FileOperationRecord):
            manifest, _ = self._manifest(files, [])
            if retry_path is not None and record.state == "rejected":
                record = self._retry(record, retry_path, manifest)
        else:
            manifest = [file.model_dump() for file in files]
        transfer = record.payload["transfer"]
        pause = transfer.get("pause_requested_at", 0) if transfer.get("pause_requested") else None
        require_claimable(record.state, transfer.get("expires_at", 0), pause, resume=resume)
        if transfer["files"] != manifest or retry_path is not None and retry_path != transfer.get("retry_path"):
            raise WorkspaceFileOperationConflictError("重新选择的文件与原内容清单不一致")
        sender = claim_sender(self._incoming(record), self.owner.upload_owner_marker(record.operation_id))
        self._update_receiving(
            record, state="receiving",
            payload=self._with_transfer(record, sender=sender, sender_actor=actor, pause_requested=False),
        )
        return sender

    def _retry(self, record: FileOperationRecord, path: str, manifest: list[dict]) -> FileOperationRecord:
        transfer = record.payload["transfer"]
        result = next((item for item in record.receipt.items if item.path == path), None)
        if record.receipt.kind != "upload" or record.receipt.effect == "unverified" or result is None or result.state not in {"pending", "conflict"}:
            raise WorkspaceFileOperationConflictError("只能重试原传输中未发布且结果已核实的条目")
        target_uri = record.payload["target"]
        target_address = parse_resource_uri(target_uri)
        relative = "/".join(parse_resource_uri(path).tail_segments[len(target_address.tail_segments):])
        all_files = transfer.get("original_files", transfer["files"])
        all_directories = transfer.get("original_empty_directories", transfer["empty_directories"])
        files = [item for item in all_files if item["path"] == relative or item["path"].startswith(relative + "/")]
        directories = [item for item in all_directories if item == relative or item.startswith(relative + "/")]
        if files != manifest:
            raise WorkspaceFileOperationConflictError("重试条目与原文件内容清单不一致")
        key = WorkspaceDirectoryKeyDTO.model_validate(record.payload["directory_key"])
        with self.owner.paths.access(target_uri), self.owner.observation_lock:
            target = self.owner.paths.native(target_uri, for_write=True)
            destination = native_io_path(self.owner.paths.native(path, for_write=True))
            if destination.exists() or destination.is_symlink():
                raise WorkspaceFileOperationConflictError("重试目标仍存在，请先处理同名文件")
            current = self.owner.observe_directories([(key, target)])[0]
            original = WorkspaceFileMutationIntentDTO.model_validate(record.payload["intent"])
            if original.created_by_operation_id is not None:
                raise WorkspaceFileOperationConflictError("由前序操作创建的目标目录需要重新提交传输")
            intent = WorkspaceFileMutationIntentDTO(
                client_operation_id=record.operation_id, client_sequence=original.client_sequence,
                directory_key=key, expected_directory_revision=current.directory_revision,
            )
            attempt = {**transfer, "files": files, "empty_directories": directories, "original_files": all_files,
                       "original_empty_directories": all_directories, "retry_path": path,
                       "progress": {str(index): {"attempt": secrets.token_hex(8)} for index in range(len(files))},
                       "expires_at": int(time.time()) + UPLOAD_LIFETIME_SECONDS}
            payload = self.owner._prepare("upload", key, target, intent, record.actor, {"transfer": attempt},
                                          self.owner._incoming_path(record), record.payload["request_hash"])
            payload["execution_intent"], payload["intent"] = payload["intent"], record.payload["intent"]
            return self.owner.store.retry_receiving(record, payload)

    @staticmethod
    def _with_transfer(record: TransferRecord, **changes) -> dict:
        return {**record.payload, "transfer": {**record.payload["transfer"], **changes}}

    def _incoming(self, record: TransferRecord) -> Path:
        if isinstance(record, AttachmentTransferRecord):
            return safe_join(upload_staging_root(self.owner.workspace), record.operation_id)
        return self.owner._incoming_path(record)

    def part(self, record: TransferRecord, index: int) -> UploadPart:
        files = record.payload["transfer"]["files"]
        if index < 0 or index >= len(files):
            raise KeyError("文件不属于此传输")
        item = files[index]
        return self._part_progress(record, index).part(record.operation_id, self._incoming(record),
                                                       index, item["size"], item["hashes"])

    @staticmethod
    def _part_progress(record: TransferRecord, index: int) -> PartProgress:
        return PartProgress(**record.payload["transfer"]["progress"].get(str(index), {}))

    async def handshake(self, record: TransferRecord, index: int, endpoint: Up2kEndpoint,
                        *, recover_conflict: bool = True) -> list[str]:
        part = self.part(record, index)
        try:
            handle, pending = await endpoint.handshake(part, recover_conflict=recover_conflict)
        except (UploadIntegrityError, FileNotFoundError):
            await run_sync_shielded(self._reset_part, record, index, part, None)
            return await self.handshake(self.get(record.operation_id, record.actor), index, endpoint,
                                        recover_conflict=False)
        await run_sync_shielded(self._update_progress, record, index, handle, pending)
        return pending

    async def chunk(self, record: TransferRecord, index: int, chunk_hash: str, length: int,
                    body: AsyncIterator[bytes], endpoint: Up2kEndpoint) -> None:
        part = self.part(record, index)
        progress = self._part_progress(record, index)
        handle = progress.require_missing(chunk_hash)
        await endpoint.chunk(part, handle, chunk_hash, length, body)
        missing = [item for item in progress.missing or () if item != chunk_hash]
        await run_sync_shielded(self._update_progress, record, index, handle, missing)

    def _update_receiving(self, record: TransferRecord, *, state, payload: dict, error_detail: str | None = None,
                          error_code: str | None = None):
        if isinstance(record, AttachmentTransferRecord):
            receipt = record.receipt.model_copy(update={"state": state, "receipt_revision": record.receipt.receipt_revision + 1,
                                                        "error_detail": error_detail, "error_code": error_code})
            return self.owner.store.update_attachment_transfer(record, receipt, payload)
        return self.owner.store.update_receiving(record, state=state, payload=payload, error_detail=error_detail,
                                                 error_code=error_code)

    def _update_progress(self, record: TransferRecord, index: int, handle: str | None, missing: list[str]) -> None:
        transfer = record.payload["transfer"]
        old = transfer["progress"]
        part = {**old.get(str(index), {}), "handle": handle, "missing": missing}
        if old.get(str(index)) == part:
            return
        self._update_receiving(
            record, state="receiving", payload=self._with_transfer(record, progress={**old, str(index): part}),
        )

    def request_pause(self, record: TransferRecord):
        transfer = record.payload["transfer"]
        if record.state != "receiving" or transfer.get("pause_requested"):
            return record.receipt
        if transfer["sender"] is None:
            return self._pause(record)
        return self._update_receiving(
            record, state="receiving", payload=self._with_transfer(record, pause_requested=True, pause_requested_at=time.time()),
        )

    def _pause(self, record: TransferRecord, *, detail: str | None = None):
        return self._update_receiving(
            record, state="paused",
            payload=self._with_transfer(record, sender=None, sender_actor=None, pause_requested=False),
            error_detail=detail,
        )

    def sender_stopped(self, record: TransferRecord, sender: str, actor: str):
        transfer = record.payload["transfer"]
        if record.state != "receiving" or (transfer["sender"], transfer["sender_actor"]) != (sender, actor):
            return record.receipt
        detail = None if transfer.get("pause_requested") else "源文件发送已中断，可在文件传输中继续"
        return self._pause(record, detail=detail)

    async def cancel(self, record: TransferRecord, endpoint: Up2kEndpoint | None):
        if record.state not in ("receiving", "paused"):
            return record.receipt
        if record.state == "receiving":
            await run_sync_shielded(self.request_pause, record)
            record = self.get(record.operation_id, record.actor)
        if endpoint is not None:
            for index, progress in record.payload["transfer"]["progress"].items():
                if progress.get("handle") and progress["missing"]:
                    await endpoint.unpost(self.part(record, int(index)))
        return await run_sync_shielded(self._cancel, record)

    def _cancel(self, record: TransferRecord, *, expired: bool = False):
        retry = record.payload["transfer"].get("retry_path") is not None
        receipt = self._update_receiving(
            record, state="rejected" if retry else "cancelled", error_code="transfer_expired" if expired else None,
            error_detail="文件接收已过期" if expired else None,
            payload=self._with_transfer(record, sender=None, sender_actor=None, pause_requested=False),
        )
        self._cleanup(record)
        return receipt

    def _cleanup(self, record: TransferRecord) -> None:
        if isinstance(record, FileOperationRecord):
            self.owner._cleanup(record)
            return
        remove_private_reception(self._incoming(record), self.owner.upload_owner_marker(record.operation_id))
        self.owner.store.complete_attachment_transfer_cleanup(record.operation_id)

    async def collect_expired(self) -> None:
        for operation_id, actor in await run_sync_shielded(self.owner.store.expired_transfers):
            async with self.lock(operation_id):
                record = self.get(operation_id, actor)
                if record.state in ("receiving", "paused"):
                    await run_sync_shielded(self._cancel, record, expired=True)
        for operation_id, actor in await run_sync_shielded(self.owner.store.attachment_transfer_cleanup_pending):
            async with self.lock(operation_id):
                record = self.owner.store.get_attachment_transfer(operation_id, actor)
                await run_sync_shielded(self._cleanup, record)

    async def observation_snapshot(self, actor: str, before: int | None = None) -> dict:
        store = self.owner.store
        return await asyncio.shield(start_in_flight_read(
            self._snapshot_reads, (actor, before, store.transfer_generation),
            lambda: run_sync_shielded(store.transfer_snapshot, actor, before), name="file-transfer-snapshot",
        ))

    async def observe_transfer(self, operation_id: str, actor: str) -> TransferRecord:
        return await asyncio.shield(start_in_flight_read(
            self._receipt_reads, (actor, operation_id, self.owner.store.transfer_generation),
            lambda: run_sync_shielded(self.get, operation_id, actor), name="file-transfer-receipt",
        ))

    async def observed_changes(self, sequence: int, operation_ids: tuple[str, ...]) -> list[tuple[str, dict]] | None:
        async with self._observation_lock:
            if sequence < self._observed_sequence:
                return None
            if sequence > self._observed_sequence:
                self._observed_records = await run_sync_shielded(self.owner.store.transfer_changes, operation_ids)
                self._observed_sequence = sequence
            return self._observed_records

    def release_observation(self) -> None:
        if not self.owner.transfer_changes.has_subscribers:
            self._observed_records = None

    def _reset_part(self, record: TransferRecord, index: int, part: UploadPart, detail: str | None) -> None:
        progress = record.payload["transfer"]["progress"]
        reset = {"attempt": secrets.token_hex(8), "missing": list(dict.fromkeys(part.hashes))}
        # body 尚未交给发布队列，可以去掉上次完整校验后中断遗留的链接树。
        if isinstance(record, FileOperationRecord):
            body = native_io_path(self._incoming(record) / "body")
            if body.exists():
                shutil.rmtree(body)
                fsync_directory(body.parent)
        changes = {"sender": None, "sender_actor": None} if detail else {}
        self._update_receiving(record, state="paused" if detail else "receiving", error_detail=detail,
                                          payload=self._with_transfer(record, **changes, progress={**progress, str(index): reset}))
        remove_private_part(part)

    async def ready(self, record: TransferRecord, gateway_id: str, request_id: str):
        if isinstance(record, AttachmentTransferRecord):
            await run_cleanup_shielded(lambda: self.attachment_transfers.deliver(record, gateway_id, request_id))
            return self.owner.store.get_attachment_transfer(record.operation_id, record.actor).receipt
        try:
            return await run_sync_shielded(self._verify_and_queue, record, gateway_id, request_id)
        finally:
            # 提交可能已落盘而 HTTP 等待已取消。让发布 worker 在事件循环内醒来读取同一队列。
            self.owner._changed.set()

    def _verify_and_queue(self, record: FileOperationRecord, gateway_id: str, request_id: str):
        incoming = self.owner._incoming_path(record)
        verified = {}
        for index, item in enumerate(record.payload["transfer"]["files"]):
            self._part_progress(record, index).require_complete()
            part = self.part(record, index)
            try:
                proof = part.verify()
                verified[item["path"]] = {"kind": "file", "size": proof.size, "hash": proof.sha256}
            except (UploadIntegrityError, FileNotFoundError) as error:
                detail = "目标暂存无法通过完整性校验，请选择原文件重新续传"
                self._reset_part(record, index, part, detail)
                raise WorkspaceFileOperationConflictError(detail) from error
        for index, item in enumerate(record.payload["transfer"]["files"]):
            physical = native_io_path(self.part(record, index).path)
            destination = native_io_path(safe_join(incoming / "body", *item["path"].split("/")))
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.exists():
                os.link(physical, destination)
            elif not os.path.samestat(physical.stat(), destination.stat()):
                raise WorkspaceFileOperationConflictError("已准备的接收内容与原文件身份不一致")
            fsync_directory(destination.parent)
        for directory in record.payload["transfer"].get("empty_directories", []):
            destination = native_io_path(safe_join(incoming / "body", *directory.split("/")))
            destination.mkdir(parents=True, exist_ok=True)
            fsync_directory(destination)
            fsync_directory(destination.parent)
            verified[directory] = {"kind": "directory", "children": {}}
        entries = []
        for entry in record.payload["entries"]:
            name = Path(entry["relative_path"]).as_posix()
            manifest = verified.get(name)
            if manifest is None:
                manifest = {"kind": "directory", "children": {}}
                for relative, child in verified.items():
                    if relative.startswith(name + "/"):
                        *directories, leaf = relative[len(name) + 1:].split("/")
                        parent = manifest
                        for segment in directories:
                            parent = parent["children"].setdefault(segment, {"kind": "directory", "children": {}})
                        parent["children"][leaf] = child
            self.owner._validate_destination(
                self.owner.paths.native(file_uri_child(record.payload["target"], *name.split("/")), for_write=True),
                manifest, root_uri=record.payload["target"],
            )
            entries.append({**entry, "source_proof": {"manifest": manifest}})
        fsync_directory(incoming)
        payload = self._with_transfer(record, sender=None, sender_actor=None,
                                      publication_gateway=gateway_id, publication_request_id=request_id)
        return self.owner.store.update_receiving(record, state="queued", payload={**payload, "entries": entries})

    def authorize_publication(self, record: TransferRecord) -> None:
        self._authorize_publication(record.actor, record.payload["transfer"])

    def _authorize_publication(self, actor: str, transfer: dict) -> None:
        if not actor.startswith("federation:"):
            return
        token = os.environ.get("BACKYARD_RUNTIME_CONTROL_TOKEN")
        if not token:
            raise WorkspaceFileOperationConflictError("目标工作区缺少 Gateway 发布授权检查凭据")
        gateway = httpx.URL(self.owner.gateway_url())
        if (gateway.scheme not in {"http", "https"} or gateway.host not in {"127.0.0.1", "::1", "localhost"}
                or gateway.userinfo or gateway.path != "/" or gateway.query or gateway.fragment):
            raise WorkspaceFileOperationConflictError("文件发布核验要求 Gateway 的本机控制地址")
        params = {"workspace_id": self.owner.workspace_id, "gateway_id": transfer["publication_gateway"],
                  "peer_gateway_id": actor.removeprefix("federation:")}
        request_id = transfer["publication_request_id"]
        try:
            with httpx.Client(trust_env=False, timeout=5) as client:
                response = client.get(gateway.copy_with(path=UPLOAD_PUBLICATION_AUTH_PATH), params=params,
                                      headers={"X-Local-Token": token, "X-Request-ID": request_id})
        except httpx.RequestError as error:
            raise WorkspaceFileOperationConflictError("无法核对目标 Gateway 的当前发布权限") from error
        if response.status_code == 403:
            raise WorkspaceTransferPublicationDeniedError("原目标 Gateway 已拒绝文件发布权限 (HTTP 403)")
        if response.status_code != 204:
            raise WorkspaceFileOperationConflictError(f"目标 Gateway 未确认当前发布权限 (HTTP {response.status_code})")
        if response.headers.get("X-Request-ID") != request_id:
            raise WorkspaceFileOperationConflictError("文件发布核验的请求身份不一致")
