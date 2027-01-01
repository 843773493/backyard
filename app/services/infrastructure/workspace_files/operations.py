"""WorkspaceService 唯一文件 operation owner；受理不执行集合成员写入。"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import stat
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from threading import RLock

from app.core.exceptions import ForbiddenError
from app.core.failures import failure_detail, mark_public_failure, report_failure
from app.core.filesystem import fsync_directory, native_io_path
from app.core.path_utils import is_resource_uri_input, safe_join
from app.core.resource_uri import file_uri_child, file_uri_root, parse_resource_uri
from app.core.session_lifecycle_gate import OperationHolderGate
from app.core.workspace_upload_paths import upload_staging_root
from app.schemas.internal_v2.session_navigation.operations import (
    NAVIGATION_MUTATION_TERMINAL_STATES,
)
from app.schemas.internal_v2.workspace import (
    WorkspaceFilePlacement,
    WorkspaceFilePlacementResult,
)
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceDirectoryKeyDTO,
    WorkspaceFileMutationIntentDTO,
    WorkspaceFileOperationReceiptDTO,
    WorkspaceFileOperationStatusDTO,
)
from app.services.infrastructure.file_transfers.reception import (
    remove_private_reception,
)
from app.services.infrastructure.workspace_files.attachment_transfers import (
    AttachmentUploadOwner,
)
from app.services.infrastructure.workspace_files.commit_observation import (
    CommittedFileChanges,
)
from app.services.infrastructure.workspace_files.filesystem import (
    FileEffectUnverifiedError,
    captured_source,
    cleanup_steps,
    prepare_stage_root,
    publish_step,
    stage_step,
    verify_published,
)
from app.services.infrastructure.workspace_files.mutation_lock import (
    workspace_file_mutation_lock,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
from app.services.infrastructure.workspace_files.receiving import (
    WorkspaceUploadReceiver,
)
from app.services.infrastructure.workspace_files.sending import (
    WorkspaceServerFileSender,
    source_version,
)
from app.services.infrastructure.workspace_files.store import (
    FileOperationRecord,
    WorkspaceFileOperationConflictError,
    WorkspaceFileStore,
    canonical_json,
    digest,
)

logger = logging.getLogger(__name__)
DirectoryObservation = tuple[WorkspaceDirectoryKeyDTO, str, str, bool]
DirectoryChange = tuple[WorkspaceDirectoryKeyDTO, int, bool]
_RELOCATIONS = {"move", "delete"}
_STAGE_PREFIX = ".backyard-file-"
_STAGE_NAME = re.compile(rf"{re.escape(_STAGE_PREFIX)}(op_[0-9a-f]{{32}})-(\d{{1,5}})")


def _raise_walk_error(error: OSError) -> None:
    raise error


class WorkspaceFileOperations:
    def __init__(self, *, workspace: Path, workspace_id: str,
                 resolve: Callable[..., tuple[Path, str]],
                 validate_name: Callable[[str], str],
                 observe: Callable[[WorkspaceDirectoryKeyDTO, Path, bool], tuple[DirectoryObservation, dict | None]],
                 paths: WorkspaceFilePaths, gateway_url: Callable[[], str],
                 attachment_uploads: AttachmentUploadOwner | None = None) -> None:
        self.workspace, self.workspace_id = workspace, workspace_id
        self.store = WorkspaceFileStore(workspace, workspace_id)
        # 扫描与发布观察必须同序；迟到的旧扫描不能把新事实反向发布。
        self.observation_lock = RLock()
        self._resolve, self._validate_name, self._observe = resolve, validate_name, observe
        self.paths = paths
        self._known_staging: OrderedDict[Path, None] = OrderedDict()
        self._staging_lock = RLock()
        self.gateway_url = gateway_url
        # 一个已验证的 workspace worker 执行原有序意图；所有 scope 别名、源/目标
        # 与祖先链共享此 OS 执行归属，CAS 仍只核受影响目录。
        self._holder = OperationHolderGate(workspace / ".bkyd/sessions", namespace="workspace_files")
        self._accept_lock = asyncio.Lock()
        self._changed = asyncio.Event()
        self._ready = asyncio.Event()
        self._stopping = False
        self._worker: asyncio.Task[None] | None = None
        self.worker_state = "stopped"
        self.worker_error: str | None = None
        self._incoming = workspace / ".bkyd/navigation/workspace-files-staging"
        self.upload_receiver = WorkspaceUploadReceiver(self, attachment_uploads)
        self.server_sender = WorkspaceServerFileSender(self)
        self.transfer_changes = CommittedFileChanges[str]("transfers")
        self.directory_changes = CommittedFileChanges[DirectoryChange]("directories", delay=0)
        self.operation_changes = CommittedFileChanges[tuple[str, str]]("operations", delay=0)
        self.store.on_transfer_change = self.transfer_changes.offer
        self.store.on_operation_change = self.operation_changes.offer

    async def start(self) -> None:
        if self._worker is not None:
            raise RuntimeError("文件 operation worker 已启动")
        self._stopping = False
        self.transfer_changes.start()
        self.directory_changes.start()
        self.operation_changes.start()
        self._ready.clear()
        self.worker_state, self.worker_error = "starting", None
        self._worker = asyncio.create_task(self._run(), name="workspace-file-operations")
        self._worker.add_done_callback(self._observe_exit)
        await asyncio.wait_for(self._ready.wait(), timeout=30)
        self.require_ready()

    def _observe_exit(self, task: asyncio.Task[None]) -> None:
        self.transfer_changes.stop()
        self.directory_changes.stop()
        self.operation_changes.stop()
        if task.cancelled():
            self.worker_state, self.worker_error = "failed", "文件 operation worker 被意外取消"
        elif (error := task.exception()) is not None:
            self.worker_state, self.worker_error = "failed", failure_detail(
                error, stage="workspace-file-worker",
                label=f"{type(error).__name__}: workspace_id={self.workspace_id}", include_reason=False,
            )
        self._ready.set()

    def require_ready(self) -> None:
        if self._stopping or self.worker_state != "running" or self._worker is None or self._worker.done():
            state = "stopping" if self._stopping else self.worker_state
            raise RuntimeError(f"文件 operation worker 不可用: state={state}, error={self.worker_error}")

    async def stop(self) -> None:
        if self._worker is None:
            return
        self._stopping = True
        self._changed.set()
        # 已准入的准备先完成持久受理；等待者取消不能取消仍在线程中写盘的原worker。
        async with self._accept_lock:
            await self.server_sender.close()
            task = self._worker
            if task is None:
                return
            try:
                await asyncio.shield(task)
            finally:
                if task.done():
                    self._worker = None
                    if not task.cancelled() and task.exception() is None:
                        self.worker_state = "stopped"

    def close(self) -> None:
        if self._accept_lock.locked() or (self._worker is not None and not self._worker.done()):
            raise RuntimeError("文件 operation owner 尚未排空，不能关闭存储")
        self.store.close()

    async def _run(self) -> None:
        async with self._holder.lock_for(self.workspace_id):
            # 恢复只按原数据库记录与 staging 证明执行；不扫业务树推测操作。
            for operation_id, actor in self.store.cleanup_pending():
                await asyncio.to_thread(self._cleanup, self.store.get(operation_id, actor))
            await self.upload_receiver.collect_expired()
            for operation_id, actor in self.store.pending():
                record = self.store.get(operation_id, actor)
                await asyncio.to_thread(self._execute, record)
                await self.paths.settle_accesses(*self._attachment_references(record))
            self.worker_state = "running"
            self._ready.set()
            next_cleanup = time.monotonic() + 3600
            while not self._stopping:
                self._changed.clear()
                if time.monotonic() >= next_cleanup:
                    await self.upload_receiver.attachment_transfers.recover()
                    await self.upload_receiver.collect_expired()
                    next_cleanup = time.monotonic() + 3600
                pending = self.store.pending()
                for operation_id, actor in pending:
                    record = self.store.get(operation_id, actor)
                    await asyncio.to_thread(self._execute, record)
                    await self.paths.settle_accesses(*self._attachment_references(record))
                    if self._stopping:
                        break
                remaining = [self.store.get(operation_id, actor) for operation_id, actor in self.store.pending()]
                if any(value.state == "running" for value in remaining):
                    raise RuntimeError("原文件 operation 未核实收口，禁止释放其执行归属或继续后继")
                if not self._stopping:
                    try:
                        await asyncio.wait_for(self._changed.wait(), timeout=max(0, next_cleanup - time.monotonic()))
                    except TimeoutError:
                        pass

    def status(self, operation_ids: list[str], *, actor: str) -> WorkspaceFileOperationStatusDTO:
        return WorkspaceFileOperationStatusDTO(operations=[self.store.get(value, actor).receipt for value in operation_ids],
                                                worker_state=self.worker_state, worker_error=self.worker_error)

    def directory_key(self, path: str, scope: str) -> tuple[WorkspaceDirectoryKeyDTO, Path]:
        target, display = self._resolve(path, scope=scope, allow_empty=True)
        return self.directory_key_for_uri(display), target

    def directory_key_for_uri(self, display: str) -> WorkspaceDirectoryKeyDTO:
        root = file_uri_root(display)
        scope = "workspace" if parse_resource_uri(display).scope == "workspace" else "filesystem"
        return WorkspaceDirectoryKeyDTO(workspace_id=self.workspace_id, scope=scope, root=root, path=display)

    def _incoming_path(self, record: FileOperationRecord) -> Path | None:
        name = record.payload["incoming"]
        # 已受理的旧上传仍从原持久 payload 恢复，退出条件为支持基线不再产生旧记录。
        root = upload_staging_root(self.workspace) if "transfer" in record.payload else self._incoming
        return None if name is None else safe_join(root, self._validate_name(name))

    def _source_path(self, record: FileOperationRecord, entry: dict) -> Path | None:
        source = entry["source"]
        if source is None:
            return None
        if "uri" in source:
            return self.paths.native(source["uri"])
        incoming = self._incoming_path(record)
        if incoming is None:
            raise RuntimeError("上传来源缺少原 operation staging 归属")
        return safe_join(incoming / "body", source["upload"])

    def _capture_source(self, source: Path, entry: dict) -> dict:
        # 上传暂存属于 owner 私有载体；公开来源递归校验，上传内容在目的路径校验。
        validate = (lambda path: self.paths.require_access(path, root_uri=entry["source"]["uri"])) if "uri" in entry["source"] else None
        return captured_source(source, validate=validate)

    def _validate_destination(self, target: Path, manifest: dict, *, root_uri: str) -> None:
        self.paths.require_access(target, root_uri=root_uri, for_write=True)
        for name, child in manifest.get("children", {}).items():
            self._validate_destination(target / name, child, root_uri=root_uri)

    def _stage_root(self, record: FileOperationRecord, index: int) -> Path:
        key = WorkspaceDirectoryKeyDTO.model_validate(record.payload["directory_key"])
        root = self.paths.native(key.path, materialize=False)
        target = root / record.steps[index]["relative_path"]
        return target.parent / f"{_STAGE_PREFIX}{record.operation_id}-{index}"

    def is_staging_change(self, path: Path) -> bool:
        if _STAGE_PREFIX not in str(path):
            return False
        for candidate in (path, *path.parents):
            match = _STAGE_NAME.fullmatch(candidate.name)
            if match is not None:
                with self._staging_lock:
                    if candidate in self._known_staging:
                        self._known_staging.move_to_end(candidate)
                        return True
                    # 极迟的批次也按原操作 ID 和发布步骤核对实际位置。
                    record = self.store.find_directory_operation(match[1])
                    index = int(match[2])
                    if record is not None and index < len(record.steps) and self._stage_root(record, index) == candidate:
                        self._known_staging[candidate] = None
                        if len(self._known_staging) > 256:
                            self._known_staging.popitem(last=False)
                        return True
        return False

    def observe_directories(self, directories: list[tuple[WorkspaceDirectoryKeyDTO, Path]]):
        with self.observation_lock:
            return self.store.observe([self._observe(key, path, False)[0] for key, path in directories])

    @staticmethod
    def _relative_child_path(value: str) -> str:
        normalized = value.replace("\\", "/")
        parts = normalized.split("/")
        if (normalized.startswith("/") or PureWindowsPath(value).drive
                or is_resource_uri_input(value) or "\x00" in value or ".." in parts):
            logger.warning("文件后继路径校验失败: relative_child_path=%r", value)
            raise ValueError("relative_child_path 必须是原创建输出下不含上级目录的相对路径")
        return "/".join(part for part in parts if part not in ("", "."))

    def _target(self, directory_path: str, scope: str, intent: WorkspaceFileMutationIntentDTO,
                actor: str) -> tuple[WorkspaceDirectoryKeyDTO, Path]:
        if intent.created_by_operation_id is None:
            return self.directory_key(directory_path, scope)
        creator = self.store.get(intent.created_by_operation_id, actor)
        if creator.receipt.kind in _RELOCATIONS:
            raise ValueError("删除或移动结果不能作为目录创建证明")
        outputs = [entry for entry in creator.payload["entries"] if entry["kind"] == "directory"]
        if not outputs:
            raise ValueError("created_by_operation_id 必须指向原目录输出")
        original_key = WorkspaceDirectoryKeyDTO.model_validate(creator.payload["directory_key"])
        relative = self._relative_child_path(intent.relative_child_path)
        base = creator.payload["target"]
        if len(outputs) == 1:
            base = file_uri_child(base, *Path(outputs[0]["relative_path"]).parts)
        elif not any(relative == entry["relative_path"] or relative.startswith(entry["relative_path"] + "/") for entry in outputs):
            raise ValueError("多目录输出的后继必须用 relative_child_path 选择原目录输出")
        display = file_uri_child(base, *Path(relative).parts) if relative else base
        target = self.paths.native(display)
        if directory_path and self._resolve(directory_path, scope=scope, allow_empty=True)[1] != display:
            raise ValueError("后继路径与原创建者的输出不一致")
        return original_key.model_copy(update={"path": display}), target

    async def enqueue(self, *, kind: str, directory_path: str, scope: str,
                      intent: WorkspaceFileMutationIntentDTO, actor: str, data: dict) -> WorkspaceFileOperationReceiptDTO:
        self.require_ready()
        async with self._accept_lock:
            self.require_ready()
            key, target = await asyncio.to_thread(self._target, directory_path, scope, intent, actor)
            if intent.directory_key != key:
                raise WorkspaceFileOperationConflictError("文件 intent 的原 workspace/scope/root/path 与路由目标不一致，禁止改投")
            request = {"workspace_id": self.workspace_id, "directory_key": key.model_dump(),
                       "kind": kind, "intent": intent.model_dump(), "data": data}
            request_hash = digest(request)
            replay = self.store.replay(intent.client_operation_id, actor, request_hash)
            if replay is not None:
                return replay
            receipt = await asyncio.to_thread(self._accept, kind, key, target, intent, actor, data, None, request_hash)
            self._changed.set()
            return receipt

    def _accept(self, kind: str, key: WorkspaceDirectoryKeyDTO, target: Path,
                intent: WorkspaceFileMutationIntentDTO, actor: str, data: dict,
                incoming: Path | None, request_hash: str) -> WorkspaceFileOperationReceiptDTO:
        values = [key.path, *data.get("source_paths", [])]
        if "source_path" in data:
            values.append(data["source_path"])
        # holder 保护正文准备至原 pending operation 持久受理的交接。
        with self.paths.access(*values):
            payload = self._prepare(kind, key, target, intent, actor, data, incoming, request_hash)
            return self.store.accept(actor=actor, kind=kind, intent=intent, request_hash=request_hash, payload=payload,
                                     receiving=kind == "upload" and "transfer" in payload)

    def _prepare(self, kind: str, key: WorkspaceDirectoryKeyDTO, target: Path,
                 intent: WorkspaceFileMutationIntentDTO, actor: str, data: dict,
                 incoming: Path | None, request_hash: str) -> dict:
        if intent.created_by_operation_id is None:
            if not native_io_path(target).exists():
                error = FileNotFoundError(f"目标目录不存在: {key.path or '.'}")
                raise mark_public_failure(error, str(error))
            if not native_io_path(target).is_dir():
                error = NotADirectoryError(f"目标路径不是目录: {key.path or '.'}")
                raise mark_public_failure(error, str(error))
        entries = []
        relocation = None
        preconditions = {}
        if native_io_path(target).is_dir():
            observation = self.observe_directories([(key, target)])[0]
            preconditions[key.path] = {"key": key.model_dump(), "path": key.path,
                                     "revision": intent.expected_directory_revision or observation.directory_revision}
        if kind == "create":
            name = self._validate_name(data["name"])
            if data["kind"] not in ("file", "directory"):
                raise ValueError(f"不支持的文件条目类型: {data['kind']}")
            entries.append({"relative_path": name, "kind": data["kind"], "source": None, "source_proof": None})
        elif kind in _RELOCATIONS:
            relocation = self._prepare_relocation(kind, key, target, data)
            parent_key, parent = self.directory_key(relocation["parent"], key.scope)
            if parent_key != key:
                version = self.observe_directories([(parent_key, parent)])[0]
                # 同一原生目录的不同 URI 仍各使用声明的目录键。
                preconditions[parent_key.path] = {"key": parent_key.model_dump(), "path": parent_key.path, "revision": version.directory_revision}
            entries.append({"relative_path": relocation["name"], "kind": relocation["kind"],
                            "source": {"uri": relocation["uri"]}, "source_proof": None})
        elif kind in ("copy", "paste"):
            raw_paths = [data["source_path"]] if kind == "copy" else data["source_paths"]
            source_scope = data["source_scope"] if kind == "copy" else "workspace"
            paths = [self._resolve(raw, scope=source_scope, allow_empty=False) for raw in raw_paths]
            for source, uri in paths:
                expected = data.get("transfer", {}).get("source_version")
                versions = []
                def authorize(path: Path, *, uri=uri, expected=expected, source=source, versions=versions) -> None:
                    self.paths.require_access(path, root_uri=uri)
                    if expected is not None:
                        versions.append((path.relative_to(source).as_posix(), source_version(native_io_path(path).lstat())))

                proof = captured_source(source, validate=authorize)
                if expected is not None and digest(sorted(versions)) != expected:
                    raise WorkspaceFileOperationConflictError("同主机复制的已授权来源在受理前发生变化")
                if not source.name or (native_io_path(source).is_dir() and target.is_relative_to(source)):
                    raise ValueError(f"不能把目录复制到自身内部或复制文件系统根: {uri}")
                if data.get("expected_source_version") is not None:
                    if file_uri_root(uri) != key.root:
                        raise ForbiddenError("跨根复制请使用显式文件传输")
                    self._check_source_version(self._relocation_identity(native_io_path(source).lstat()), data["expected_source_version"])
                name = self._validate_name(data["name"]) if data.get("name") else source.name
                entries.append({"relative_path": name, "kind": proof["manifest"]["kind"],
                                "source": {"uri": uri}, "source_proof": proof})
        elif kind == "upload":
            transfer = data["transfer"]
            relatives = {Path(value["path"]) for value in transfer["files"]}
            directories = [Path(value) for value in transfer["empty_directories"]]
            groups = set()
            for relative in (*relatives, *directories):
                self.paths.require_access(safe_join(target, *relative.parts), root_uri=key.path, for_write=True)
                parent = target
                first_missing = None
                for index, part in enumerate(relative.parts[:-1]):
                    parent /= part
                    if not native_io_path(parent).exists():
                        first_missing = Path(*relative.parts[:index + 1])
                        break
                    if native_io_path(parent).is_symlink() or not native_io_path(parent).is_dir():
                        raise ValueError(f"上传父路径不是普通目录: {file_uri_child(key.path, *parent.relative_to(target).parts)}")
                groups.add(str(first_missing or relative))
            for relative in sorted(groups):
                entry_kind = "file" if Path(relative) in relatives else "directory"
                entries.append({"relative_path": relative, "kind": entry_kind,
                                "source": {"upload": relative}, "source_proof": None})
                parent = (target / relative).parent
                parent_uri = file_uri_child(key.path, *parent.relative_to(target).parts)
                if parent_uri not in preconditions and native_io_path(parent).is_dir():
                    parent_key, _ = self.directory_key(parent_uri, key.scope)
                    version = self.observe_directories([(parent_key, parent)])[0]
                    preconditions[parent_uri] = {"key": parent_key.model_dump(), "path": parent_key.path, "revision": version.directory_revision}
        destinations = set()
        for entry in entries:
            destination = target / entry["relative_path"] if relocation is not None else safe_join(target, entry["relative_path"])
            manifest = entry["source_proof"]["manifest"] if entry["source_proof"] is not None else {}
            self._validate_destination(destination, manifest, root_uri=key.path)
            if destination in destinations:
                error = FileExistsError(f"多个来源具有相同名称: {destination.name}")
                raise mark_public_failure(error, str(error))
            if kind != "delete" and (native_io_path(destination).exists() or native_io_path(destination).is_symlink()):
                error = FileExistsError(f"目标已存在: {file_uri_child(key.path, *Path(entry['relative_path']).parts)}")
                raise mark_public_failure(error, str(error))
            destinations.add(destination)
        payload = {"workspace_id": self.workspace_id, "actor": actor, "directory_key": key.model_dump(),
                   "target": key.path, "intent": intent.model_dump(), "entries": entries,
                   "preconditions": list(preconditions.values()), "request_hash": request_hash,
                   "incoming": None if incoming is None else incoming.name}
        if kind == "create":
            payload["created_path"] = file_uri_child(key.path, entries[0]["relative_path"])
        if relocation is not None:
            payload["relocation"] = relocation
        if "transfer" in data:
            payload["transfer"] = data["transfer"]
        return payload

    def preview_placement(self, items: list[WorkspaceFilePlacement]) -> list[WorkspaceFilePlacementResult]:
        """只读核对目标端名称和原件。建议名不是预留，最终发布仍排他占名。"""
        self.require_ready()
        reserved: set[Path] = set()
        results = []
        with self.paths.access(*(value for item in items for value in (item.source_path, item.directory_path))):
            for item in items:
                target, display = self.paths.resolve(item.directory_path, reject_symlink=True, for_write=True)
                if not native_io_path(target).is_dir():
                    raise NotADirectoryError(display)
                key = self.directory_key_for_uri(display)
                entry = self._prepare_relocation(item.kind, key, target, item.model_dump())
                name = entry["name"]
                destination = target / name
                self.paths.require_access(destination, root_uri=display, for_write=True)
                conflict = None
                if item.kind != "delete":
                    if destination in reserved:
                        conflict = "batch"
                    else:
                        try:
                            mode = native_io_path(destination).lstat().st_mode
                        except FileNotFoundError:
                            pass
                        else:
                            conflict = "file" if stat.S_ISREG(mode) else "directory" if stat.S_ISDIR(mode) else "other"
                    if conflict:
                        suffix = destination.suffix if entry["kind"] == "file" else ""
                        stem = name.removesuffix(suffix)
                        for index in range(2, 10002):
                            name = self._validate_name(f"{stem} ({index}){suffix}")
                            destination = target / name
                            if destination not in reserved and not os.path.lexists(native_io_path(destination)):
                                break
                        else:
                            raise WorkspaceFileOperationConflictError("找不到可用的副本名称")
                    reserved.add(destination)
                results.append(WorkspaceFilePlacementResult(source_path=item.source_path, source_version=digest(entry["proof"]),
                                                           conflict=conflict, available_name=name))
        return results

    @staticmethod
    def _check_source_version(proof: list[int], expected: str | None) -> None:
        if expected is not None and digest(proof) != expected:
            raise WorkspaceFileOperationConflictError("原文件或目录在确认后已变化，请重新选择")

    def _prepare_relocation(self, kind: str, key: WorkspaceDirectoryKeyDTO, target: Path, data: dict) -> dict:
        source, uri = self.paths.resolve(data["source_path"], allow_empty=False, reject_symlink=True, for_write=kind != "copy")
        if file_uri_root(uri) != key.root:
            raise ForbiddenError("不能跨授权根整理文件，请使用显式文件传输")
        parsed = parse_resource_uri(uri)
        if (parsed.kind != "files" or len(parsed.tail_segments) == 1 or parse_resource_uri(key.root).kind != "files"
                or self.workspace.is_relative_to(source) or self.is_staging_change(source) or self.is_staging_change(target)):
            raise ForbiddenError("只能操作普通文件条目，不能操作根、附件或操作暂存")
        parent_uri = file_uri_child(file_uri_root(uri), *parsed.tail_segments[1:-1])
        if kind == "delete" and parent_uri != key.path:
            raise ValueError("删除必须绑定源条目的原父目录")
        if target.is_relative_to(source):
            raise ValueError("不能移动文件夹到自身或其子目录")
        proof = self._relocation_source(source)
        self._check_source_version(proof, data.get("expected_source_version"))
        return {"uri": uri, "parent": parent_uri, "proof": proof,
                "name": self._validate_name(data["name"]) if kind != "delete" else source.name,
                "kind": "directory" if stat.S_ISDIR(proof[2]) else "file"}

    def _relocation_source(self, source: Path) -> list[int]:
        # 移动原 inode，不读取文件正文；遍历仅用于检查实际操作暂存与挂载边界。
        info = native_io_path(source).lstat()
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError("只支持移动或删除普通文件和目录")
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or native_io_path(source).is_mount():
            raise ForbiddenError("不能删除或移动挂载点或重解析点")
        if stat.S_ISDIR(info.st_mode):
            physical = native_io_path(source)
            for directory, dirs, files in os.walk(physical, followlinks=False, onerror=_raise_walk_error):
                logical = source / Path(directory).relative_to(physical)
                for name in dirs:
                    child = native_io_path(logical / name)
                    member = child.lstat()
                    if (member.st_dev != info.st_dev
                            or getattr(member, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                            or child.is_mount()):
                        raise ForbiddenError("不能移动或删除包含挂载点或重解析点的目录")
                if any(_STAGE_NAME.fullmatch(name) and self.is_staging_change(logical / name)
                       for name in (*dirs, *files)):
                    raise ForbiddenError("不能移动或删除包含操作暂存的目录")
        return self._relocation_identity(info)

    @staticmethod
    def _relocation_identity(info: os.stat_result) -> list[int]:
        return [info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]

    def _check_preconditions(self, record: FileOperationRecord) -> None:
        payload = record.payload
        key = WorkspaceDirectoryKeyDTO.model_validate(payload["directory_key"])
        resolved, _ = self._resolve(key.path, scope=key.scope, allow_empty=True)
        if key.path != payload["target"] or not native_io_path(resolved).is_dir():
            raise WorkspaceFileOperationConflictError("文件 operation 的原目录路径事实已失效")
        intent = WorkspaceFileMutationIntentDTO.model_validate(payload.get("execution_intent", payload["intent"]))
        if intent.created_by_operation_id is not None:
            creator = self.store.get(intent.created_by_operation_id, record.actor)
            proofs = [(step, str(resolved.relative_to(self.paths.native(step["target"], for_write=True)))) for step in creator.steps
                      if step["kind"] == "directory" and resolved.is_relative_to(self.paths.native(step["target"], for_write=True))]
            if len(proofs) != 1:
                raise WorkspaceFileOperationConflictError("原创建结果没有后继目录的唯一发布证明")
            step, relative = proofs[0]
            original = step["proof"]["directories"].get(relative)
            actual = native_io_path(resolved).stat(follow_symlinks=False)
            if original != {"device": actual.st_dev, "inode": actual.st_ino}:
                raise WorkspaceFileOperationConflictError("原创建目录或子目录已被替换，拒绝使用当前同名路径")
        expectations = list(payload["preconditions"])
        if not any(item["key"] == key.model_dump() for item in expectations):
            expectations.insert(0, {"key": key.model_dump(), "path": key.path, "revision": None})
        for expectation in expectations:
            directory_key = WorkspaceDirectoryKeyDTO.model_validate(expectation["key"])
            expected = expectation["revision"]
            if directory_key == key and intent.directory_revision_from_operation_id is not None:
                preceding = self.store.get(intent.directory_revision_from_operation_id, record.actor)
                candidates = [item.directory_revision for item in preceding.receipt.directories if item.directory_key == directory_key and item.exists]
                if len(candidates) != 1:
                    raise WorkspaceFileOperationConflictError("原前序结果缺少精确目录 revision，禁止借当前版本补缺")
                expected = candidates[0]
            observed = self.observe_directories([(directory_key, self.paths.native(expectation["path"]))])[0]
            if not observed.exists or observed.directory_revision != expected:
                raise WorkspaceFileOperationConflictError(f"文件目录 revision 冲突: {directory_key.path}, expected={expected}, actual={observed.directory_revision}")
        if record.receipt.kind in _RELOCATIONS:
            return
        for entry in payload["entries"]:
            target = self.paths.native(file_uri_child(payload["target"], *Path(entry["relative_path"]).parts), for_write=True)
            if native_io_path(target).exists() or native_io_path(target).is_symlink():
                raise WorkspaceFileOperationConflictError(f"执行前目标已存在: {file_uri_child(key.path, *Path(entry['relative_path']).parts)}")
            adopts_upload = record.receipt.kind == "upload" and "transfer" in payload
            if entry["source"] is not None and not adopts_upload and self._capture_source(self._source_path(record, entry), entry) != entry["source_proof"]:
                raise WorkspaceFileOperationConflictError(f"执行前原来源事实已变化: {entry['source']}")

    def _observations(self, record: FileOperationRecord):
        key = WorkspaceDirectoryKeyDTO.model_validate(record.payload["directory_key"])
        root = self.paths.native(record.payload["target"])
        paths = {root}
        relocation = record.payload.get("relocation")
        if relocation is not None:
            parents = {key.path, relocation["parent"]}
            uris = set(parents)
            if relocation["kind"] == "directory":
                uris.add(relocation["uri"])
                if record.receipt.kind == "move":
                    uris.add(file_uri_child(key.path, relocation["name"]))
            observations, snapshots = [], []
            for uri in sorted(uris):
                parent = uri if uri in parents else (relocation["parent"] if uri == relocation["uri"] else key.path)
                directory_key, path = self.directory_key(parent, key.scope)
                if uri != parent:
                    path /= parse_resource_uri(uri).tail_segments[-1]
                    directory_key = directory_key.model_copy(update={"path": uri})
                observation, snapshot = self._observe(directory_key, path, uri in parents)
                observations.append(observation)
                if snapshot is not None:
                    snapshots.append((directory_key, snapshot))
            return observations, snapshots
        for entry in record.payload["entries"]:
            target = root / entry["relative_path"]
            paths.add(target.parent)
            manifest = entry["source_proof"]["manifest"] if entry["source_proof"] is not None else {"kind": entry["kind"], "children": {}}
            def add_directories(base: Path, value: dict) -> None:
                if value["kind"] == "directory":
                    paths.add(base)
                    for name, child in value["children"].items():
                        add_directories(base / name, child)
            add_directories(target, manifest)
        parents = {record.payload["target"]} | {
            file_uri_child(record.payload["target"], *Path(entry["relative_path"]).parent.parts)
            for entry in record.payload["entries"]
        }
        observations, snapshots = [], []
        for path in sorted(paths):
            display = file_uri_child(key.path, *path.relative_to(root).parts)
            directory_key = key.model_copy(update={"path": display})
            # 父目录的 revision 和分页快照来自同一次扫描。
            observation, snapshot = self._observe(directory_key, path, display in parents)
            observations.append(observation)
            if snapshot is not None:
                snapshots.append((directory_key, snapshot))
        return observations, snapshots

    @staticmethod
    def _attachment_references(record: FileOperationRecord) -> tuple[str, ...]:
        values = [record.payload["target"]]
        values.extend(entry["source"]["uri"] for entry in record.payload["entries"]
                      if entry["source"] is not None and "uri" in entry["source"])
        return tuple(values)

    def attachment_directory_in_use(self, attachment_id: str) -> bool:
        """原待处理 operation 是唯一排队事实，不为附件复制队列或 lease。"""
        for operation_id, actor in self.store.pending():
            record = self.store.get(operation_id, actor)
            for uri in self._attachment_references(record):
                parsed = parse_resource_uri(uri)
                if parsed.kind == "attachments" and parsed.scope_id == self.workspace_id and parsed.tail_segments[0] == attachment_id:
                    return True
        return False

    def _execute(self, original: FileOperationRecord) -> None:
        with self.paths.access(*self._attachment_references(original), for_write=True):
            self._execute_with_access(original)

    def _execute_with_access(self, original: FileOperationRecord) -> None:
        intent = WorkspaceFileMutationIntentDTO.model_validate(original.payload.get("execution_intent", original.payload["intent"]))
        dependencies = [self.store.get(value, original.actor) for value in intent.depends_on]
        if any(value.state not in NAVIGATION_MUTATION_TERMINAL_STATES for value in dependencies):
            return
        if any(value.state != "committed" for value in dependencies):
            self._settle(original, state="dependency_failed", effect="none", items=[],
                         error_code="dependency_failed", error_detail="原前序操作未提交，后继不以当前同名路径代替原输出")
            self._cleanup(original)
            return
        record = self.store.claim(original)
        if record.receipt.kind in _RELOCATIONS:
            self._execute_relocation(record)
            return
        steps = record.steps
        adopting = record.receipt.kind == "upload" and "transfer" in record.payload
        try:
            if steps and all(step["state"] in ("preparing", "staged") for step in steps):
                self._check_preconditions(record)
            if not steps:
                self._check_preconditions(record)
                for index, entry in enumerate(record.payload["entries"]):
                    steps.append({"target": file_uri_child(record.payload["target"], *Path(entry["relative_path"]).parts),
                                  "kind": entry["kind"], "relative_path": entry["relative_path"],
                                  "state": "preparing", "proof": None})
                self.store.save_steps(record, steps)
            for step_index, step in enumerate(steps):
                if step["state"] != "preparing":
                    continue
                entry = record.payload["entries"][step_index]
                source = self._source_path(record, entry)
                if source is not None and not adopting and self._capture_source(source, entry) != entry["source_proof"]:
                    raise WorkspaceFileOperationConflictError(f"完整 staging 前原来源已变化: {entry['source']}")
                _stage, proof = stage_step(stage_root=self._stage_root(record, step_index), operation_id=record.operation_id,
                                            request_hash=record.payload["request_hash"], source=source, kind=step["kind"],
                                            adoption_manifest=entry["source_proof"]["manifest"] if adopting else None)
                if source is not None and not adopting and (self._capture_source(source, entry) != entry["source_proof"] or proof["manifest"] != entry["source_proof"]["manifest"]):
                    raise WorkspaceFileOperationConflictError(f"staging 与原来源内容不一致: {entry['source']}")
                step.update(state="staged", proof=proof)
                self.store.save_steps(record, steps)
            # 全部目标完成 preflight/staging 后才发布第一个成员。
            if all(step["state"] == "staged" for step in steps):
                self._check_preconditions(record)
            for step_index, step in enumerate(steps):
                target, stage = self.paths.native(step["target"], for_write=True), self._stage_root(record, step_index) / "entry"
                if step["state"] in ("publishing", "published"):
                    if verify_published(target, step["proof"]):
                        step["state"] = "published"
                        self.store.save_steps(record, steps)
                        continue
                    if step["state"] == "publishing" and verify_published(stage, step["proof"]):
                        # 原 inode 仍在 staging，独占 rename 尚未发生；可沿原证明发布。
                        step["state"] = "staged"
                    else:
                        raise FileEffectUnverifiedError(f"原发布效果的 inode/内容无法核实: {target}")
                if step["state"] != "staged" or not verify_published(stage, step["proof"]):
                    raise FileEffectUnverifiedError(f"原 staging 证明失效: {stage}")
                entry = record.payload["entries"][step_index]
                if adopting:
                    self.upload_receiver.authorize_publication(record)
                elif entry["source"] is not None and self._capture_source(self._source_path(record, entry), entry) != entry["source_proof"]:
                    raise WorkspaceFileOperationConflictError(f"发布前原来源事实已变化: {entry['source']}")
                with self.observation_lock:
                    step["state"] = "publishing"
                    self.store.save_steps(record, steps)
                    try:
                        publish_step(stage, target, step["kind"])
                    except FileExistsError as error:
                        step.update(state="conflict", error=self._error_detail(record, error))
                        self.store.save_steps(record, steps)
                        raise WorkspaceFileOperationConflictError(f"原发布目标被外部创建，拒绝覆盖: {step['target']}") from error
                    step["state"] = "published"
                    self.store.save_steps(record, steps)
            self._settle(record, state="committed", effect="complete", items=self._result_items(record, steps))
        except FileEffectUnverifiedError as error:
            self._settle(record, state="running", effect="unverified", items=self._result_items(record, steps, unverified=True),
                         error_code="reconcile_required", error_detail=self._error_detail(record, error))
            raise
        except (OSError, ValueError, ForbiddenError, WorkspaceFileOperationConflictError) as error:
            for step_index, step in enumerate(steps):
                if step["state"] != "publishing":
                    continue
                if verify_published(self.paths.native(step["target"], for_write=True), step["proof"]):
                    step["state"] = "published"
                elif verify_published(self._stage_root(record, step_index) / "entry", step["proof"]):
                    step["state"] = "staged"
                else:
                    self._settle(record, state="running", effect="unverified", items=self._result_items(record, steps, unverified=True),
                                 error_code="reconcile_required", error_detail=self._error_detail(record, error))
                    raise FileEffectUnverifiedError(f"文件发布失败且原效果待核实: {error}") from error
            self.store.save_steps(record, steps)
            items = self._result_items(record, steps)
            effect = "partial" if any(item["state"] == "published" for item in items) else "none"
            self._settle(record, state="rejected", effect=effect, items=items,
                         error_code="file_operation_conflict" if isinstance(error, WorkspaceFileOperationConflictError) else "file_operation_failed", error_detail=self._error_detail(record, error))
        # terminal 和目录版本已提交。清理失败会停止 worker，重启时只回收原暂存。
        self._cleanup(self.store.get(record.operation_id, record.actor))

    def _execute_relocation(self, record: FileOperationRecord) -> None:
        relocation = record.payload["relocation"]
        entry, = record.payload["entries"]
        steps = record.steps
        if not steps:
            steps.append({"relative_path": entry["relative_path"], "state": "preparing"})
            self.store.save_steps(record, steps)
        step, = steps
        source_uri = relocation["uri"]
        deleting = record.receipt.kind == "delete"

        def has_original(path: Path) -> bool:
            try:
                info = native_io_path(path).lstat()
            except FileNotFoundError:
                return False
            return [info.st_dev, info.st_ino, info.st_mode] == relocation["proof"][:3]

        source_parent = self.paths.native(relocation["parent"], for_write=True)
        source = source_parent / parse_resource_uri(source_uri).tail_segments[-1]
        try:
            target_parent = self.paths.native(record.payload["target"], for_write=True)
            target = self._stage_root(record, 0) / "entry" if deleting else target_parent / relocation["name"]
            if step["state"] == "preparing" or (step["state"] == "publishing" and has_original(source)):
                self._check_preconditions(record)
                if self._relocation_source(source) != relocation["proof"]:
                    raise WorkspaceFileOperationConflictError(f"源条目已变化: {source_uri}")
                with workspace_file_mutation_lock(self.workspace), self.observation_lock:
                    if self._relocation_identity(native_io_path(source).lstat()) != relocation["proof"]:
                        raise WorkspaceFileOperationConflictError(f"源条目已变化: {source_uri}")
                    if deleting:
                        prepare_stage_root(target.parent, operation_id=record.operation_id, request_hash=record.payload["request_hash"])
                    step["state"] = "publishing"
                    self.store.save_steps(record, steps)
                    publish_step(source, target, entry["kind"])
                    if not deleting:
                        # 仅在本次发布时签发撤销依据。崩溃后不能将后来的改写认作当时的版本。
                        published = self._relocation_identity(native_io_path(target).lstat())
                        if published[:5] == relocation["proof"][:5]:
                            step["published_version"] = digest(published)
            if not has_original(target):
                raise FileEffectUnverifiedError(f"无法核实原条目的移动结果: {source_uri}")
            if source.parent != target.parent:
                fsync_directory(source.parent)
            step["state"] = "published"
            self.store.save_steps(record, steps)
            self._settle(record, state="committed", effect="complete", items=self._result_items(record, steps))
        except (OSError, ValueError, ForbiddenError, WorkspaceFileOperationConflictError, FileEffectUnverifiedError) as error:
            if step["state"] == "published" or (step["state"] == "publishing" and
                    (isinstance(error, FileEffectUnverifiedError) or not has_original(source))):
                self._settle(record, state="running", effect="unverified", items=self._result_items(record, steps, unverified=True),
                             error_code="reconcile_required", error_detail=self._error_detail(record, error))
                raise FileEffectUnverifiedError(f"文件变更效果无法核实: {source_uri}") from error
            conflict = isinstance(error, (FileExistsError, WorkspaceFileOperationConflictError))
            step.update(state="conflict" if conflict else "preparing", error=self._error_detail(record, error))
            self.store.save_steps(record, steps)
            self._settle(record, state="rejected", effect="none", items=self._result_items(record, steps),
                         error_code="file_operation_conflict" if conflict else "file_operation_failed", error_detail=step["error"])
        self._cleanup(self.store.get(record.operation_id, record.actor))

    def _settle(self, record: FileOperationRecord, **result):
        if result["state"] == "committed" and any(item["state"] != "published" for item in result["items"]):
            result.update(state="rejected", effect="partial", error_code="transfer_items_remaining")
        with self.observation_lock:
            observations, snapshots = self._observations(record)
            receipt = self.store.settle(record, observations=observations, snapshots=snapshots, **result)
        self.directory_changes.offer(*(
            (value.directory_key, value.directory_revision, value.exists) for value in receipt.directories
        ))
        return receipt

    @staticmethod
    def _error_detail(record: FileOperationRecord, error: BaseException) -> str:
        message = (str(error) if isinstance(error, WorkspaceFileOperationConflictError) else
                   f"{type(error).__name__}: operation_id={record.operation_id}, target={record.payload['target']}, errno={getattr(error, 'errno', None)}")
        if isinstance(error, (OSError, FileEffectUnverifiedError)):
            # 持久回执使用目标 URI，系统路径和私有暂存位置只进入目标 Backend 日志。
            return report_failure(error, detail=message)
        return failure_detail(error, stage="workspace-file-operation", label=message)

    @staticmethod
    def _result_items(record: FileOperationRecord, steps: list[dict], *, unverified: bool = False) -> list[dict]:
        updated = [{"path": file_uri_child(record.payload["target"], *Path(entry["relative_path"]).parts), "kind": entry["kind"],
                 "state": "published" if index < len(steps) and steps[index]["state"] == "published" else
                 "unverified" if unverified and index < len(steps) and steps[index]["state"] == "publishing" else
                 "conflict" if index < len(steps) and steps[index]["state"] == "conflict" else "pending",
                 "published_version": None if index >= len(steps) else steps[index].get("published_version"),
                 "error": None if index >= len(steps) else steps[index].get("error")}
                for index, entry in enumerate(record.payload["entries"])]
        if not record.payload.get("transfer", {}).get("retry_path"):
            return updated
        results = {item.path: item.model_dump() for item in record.receipt.items}
        results.update((item["path"], item) for item in updated)
        return list(results.values())

    def upload_owner_marker(self, operation_id: str) -> str:
        return canonical_json({"workspace_id": self.workspace_id, "operation_id": operation_id})

    def _cleanup(self, record: FileOperationRecord) -> None:
        if record.receipt.kind != "move":
            cleanup_steps([{**step, "stage_root": str(self._stage_root(record, index))} for index, step in enumerate(record.steps)],
                          operation_id=record.operation_id, request_hash=record.payload["request_hash"])
        if (root := self._incoming_path(record)) is not None:
            remove_private_reception(root, self.upload_owner_marker(record.operation_id))
        self.store.complete_cleanup(record)
