from __future__ import annotations

import asyncio
import codecs
import heapq
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from app.core.failures import file_access, mark_public_failure
from app.core.filesystem import native_io_path
from app.core.hashing import sha256_hex
from app.core.path_utils import (
    get_workspace_root,
)
from app.core.resource_uri import file_uri_child, file_uri_root
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_identity import load_or_create_workspace_id
from app.schemas.internal_v2.workspace import (
    WorkspaceContextDTO,
    WorkspaceDTO,
    WorkspaceFileContentDTO,
    WorkspaceFileReferencesDTO,
    WorkspaceFileReferenceTargetDTO,
    WorkspaceFileRootsDTO,
    WorkspaceFileScope,
    WorkspaceIndexRebuildDTO,
    WorkspaceIndexStatusDTO,
)
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceDirectoryKeyDTO,
    WorkspaceDirectoryRevisionDTO,
    WorkspaceFileListDTO,
    WorkspaceFileMutationIntentDTO,
    WorkspaceFileNodeDTO,
    WorkspaceFileOperationReceiptDTO,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_files.attachment_transfers import (
    AttachmentUploadOwner,
)
from app.services.infrastructure.workspace_files.filesystem import (
    PreparedFileDownload,
)
from app.services.infrastructure.workspace_files.git_workspace import WorkspaceGit
from app.services.infrastructure.workspace_files.mutation_lock import (
    workspace_file_mutation_lock,
)
from app.services.infrastructure.workspace_files.operations import (
    WorkspaceFileOperations,
)
from app.services.infrastructure.workspace_files.paths import (
    AttachmentDirectoryPaths,
    NativeDirectoryBindings,
    WorkspaceFilePaths,
)
from app.services.infrastructure.workspace_files.store import (
    WorkspaceFileOperationConflictError,
    decode_directory_cursor,
    digest,
    encode_directory_cursor,
)
from app.services.infrastructure.workspace_files.text_publication import (
    FilePreimage,
    WorkspaceFileConflictError,
    publish_file_content,
    read_file_preimage,
)

LANGUAGE_BY_EXTENSION = {
    ".css": "css",
    ".html": "html",
    ".js": "javascript",
    ".json": "json",
    ".jsonc": "jsonc",
    ".jsx": "javascript",
    ".md": "markdown",
    ".mjs": "javascript",
    ".py": "python",
    ".sh": "shell",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".txt": "plaintext",
    ".yaml": "yaml",
    ".yml": "yaml",
}

LANGUAGE_BY_FILENAME = {
    ".env": "dotenv",
    ".env.example": "dotenv",
    ".gitignore": "ignore",
    "AGENTS.md": "markdown",
    "README.md": "markdown",
}


class WorkspaceService:
    def __init__(
        self,
        *,
        config_service: ConfigService,
        workspace_root: Path | None = None,
        native_directories: NativeDirectoryBindings | None = None,
        attachments: AttachmentDirectoryPaths | None = None,
        attachment_uploads: AttachmentUploadOwner | None = None,
    ):
        self._workspace_root = (
            workspace_root or get_workspace_root()
        ).expanduser().resolve()
        self._workspace_id: str | None = None
        self.root_path = str(self._workspace_root)
        self.name = os.path.basename(self.root_path)
        self._config_service = config_service
        self._attachment_uploads = attachment_uploads
        self._file_operations: WorkspaceFileOperations | None = None
        self.file_paths = WorkspaceFilePaths(workspace=self._workspace_root, workspace_id=self.workspace_id, bindings=native_directories, attachments=attachments)
        self.git = WorkspaceGit(self.file_paths)

    @property
    def file_operations(self) -> WorkspaceFileOperations:
        if self._file_operations is None:
            self._file_operations = WorkspaceFileOperations(
                workspace=self._workspace_root, workspace_id=self.workspace_id,
                resolve=self.file_paths.resolve,
                validate_name=self._validate_entry_name, observe=self._directory_observation,
                paths=self.file_paths, gateway_url=self._config_service.get_gateway_connection_url,
                attachment_uploads=self._attachment_uploads,
            )
        return self._file_operations

    async def start(self) -> None:
        await self.file_operations.start()

    async def stop(self) -> None:
        if self._file_operations is not None:
            await self._file_operations.stop()

    def close(self) -> None:
        if self._file_operations is not None:
            self._file_operations.close()

    @property
    def workspace_id(self) -> str:
        if self._workspace_id is None:
            self._workspace_id = load_or_create_workspace_id(self._workspace_root)
        return self._workspace_id

    async def get(self) -> WorkspaceDTO:
        return WorkspaceDTO(
            workspace_id=self.workspace_id,
            name=self.name,
            data_directory=str(self._workspace_root / ".bkyd"),
            project_type="python",
            git={
                "enabled": False,
                "branch": "main"
            },
            runtime={
                "pid": os.getpid(),
                "started_at": datetime.now(UTC).isoformat() + "Z"
            }
        )

    async def get_context(self) -> WorkspaceContextDTO:
        return WorkspaceContextDTO(
            workspace_id=self.workspace_id,
            project_type="python",
            languages=["python", "javascript", "typescript"],
            git={},
            index_status={"status": "ready", "indexed_at": datetime.now(UTC).isoformat() + "Z"},
            config={}
        )

    async def get_index_status(self) -> WorkspaceIndexStatusDTO:
        return WorkspaceIndexStatusDTO(
            status="ready",
            indexed_files=0,
            last_updated=datetime.now(UTC).isoformat() + "Z",
        )

    async def rebuild_index(self) -> WorkspaceIndexRebuildDTO:
        return WorkspaceIndexRebuildDTO(
            status="started",
            job_id="index_001",
        )

    async def list_files(
        self,
        *,
        path: str = "",
        scope: WorkspaceFileScope = "workspace",
        limit: int | None = None,
        cursor: str | None = None,
        complete: bool = False,
    ) -> WorkspaceFileListDTO:
        if complete and (limit is not None or cursor is not None):
            raise ValueError("完整目录读取不能同时指定分页上限或游标")
        resolved_limit = None if complete else (
            self._config_service.get_workspace_file_default_limit()
            if limit is None
            else limit
        )
        owner = self.file_operations
        cursor_value = decode_directory_cursor(cursor) if cursor else None
        cursor_key = None if cursor_value is None else cursor_value["after"]

        def snapshot():
            with self.file_paths.access(path):
                target_path, display_path = self.file_paths.resolve(path, scope=scope)
                physical = native_io_path(target_path)
                if not physical.exists():
                    error = FileNotFoundError(f"文件树路径不存在: {display_path or '.'}")
                    raise mark_public_failure(error, str(error))
                if not physical.is_dir():
                    error = NotADirectoryError(f"文件树路径不是目录: {display_path or '.'}")
                    raise mark_public_failure(error, str(error))
                key = owner.directory_key_for_uri(display_path)
                with owner.observation_lock:
                    items, next_key, signature = self._scan_directory(
                        target_path, display_path, resolved_limit, cursor_key,
                    )
                    revision = owner.store.observe([(key, key.path, signature, True)])[0].directory_revision
                return items, next_key, revision, key, display_path
        items, next_key, revision, key, display_path = await run_sync_shielded(snapshot)
        if cursor_value is not None and (cursor_value["directory_key"] != key.model_dump() or cursor_value["revision"] != revision):
            raise WorkspaceFileOperationConflictError("目录分页游标的原 revision 已失效，请重新读取目录")
        next_cursor = None if next_key is None else encode_directory_cursor(key, revision, next_key)

        return WorkspaceFileListDTO(
            root_path=key.root,
            path=display_path,
            items=items,
            truncated=next_cursor is not None,
            limit=len(items) if resolved_limit is None else resolved_limit,
            next_cursor=next_cursor,
            directory_key=key,
            directory_revision=revision,
        )

    async def file_roots(self) -> WorkspaceFileRootsDTO:
        native, filesystem_uri = await asyncio.to_thread(self.file_paths.resolve, "", scope="filesystem")
        return WorkspaceFileRootsDTO(workspace_uri=self.file_paths.workspace_uri,
                                     filesystem_uri=filesystem_uri, filesystem_label=native.anchor)

    async def file_directory_revision(self, path: str, scope: WorkspaceFileScope) -> WorkspaceDirectoryRevisionDTO:
        owner = self.file_operations

        def observe() -> WorkspaceDirectoryRevisionDTO:
            with self.file_paths.access(path):
                key, target = owner.directory_key(path, scope)
                return owner.observe_directories([(key, target)])[0]

        return await run_sync_shielded(observe)

    async def file_display_path(self, uri: str, *, relative: bool) -> str:
        """仅供用户复制；资源操作和持久引用仍使用原 URI。"""
        def resolve() -> str:
            with self.file_paths.access(uri):
                native, _ = self.file_paths.resolve(uri, materialize=False)
                return str(native.relative_to(self._workspace_root) if relative else native)

        return await asyncio.to_thread(resolve)

    async def file_references(self, paths: list[str]) -> WorkspaceFileReferencesDTO:
        def resolve():
            return [self.file_paths.resolve(path, allow_empty=False, materialize=False)[1] for path in paths]
        return WorkspaceFileReferencesDTO(uris=await asyncio.to_thread(resolve))

    async def file_reference_target(self, path: str, *, preview_text: bool) -> WorkspaceFileReferenceTargetDTO:
        def read() -> WorkspaceFileReferenceTargetDTO:
            with self.file_paths.access(path):
                target, reference = self.file_paths.resolve(path, allow_empty=False, external_directory_anchor=True)
                physical = native_io_path(target)
                with file_access(reference, "文件引用"):
                    metadata = physical.lstat()
                directory = stat.S_ISDIR(metadata.st_mode)
                if not directory and not stat.S_ISREG(metadata.st_mode):
                    raise ValueError(f"目标不是普通文件或目录: {reference}")
                uri, root_label = self.file_paths.file_tree_reference(reference)
                previewable = False
                if not directory:
                    # 类型检查只读有界前缀；右键不构建文本快照、revision 或正文回执。
                    limit = self._config_service.get_workspace_preview_binary_sample_bytes()
                    with file_access(reference, "文件引用类型"), physical.open("rb") as stream:
                        sample = stream.read(limit)
                    decoder = codecs.getincrementaldecoder("utf-8-sig")()
                    try:
                        decoder.decode(sample, final=len(sample) >= metadata.st_size)
                        previewable = not self._looks_like_binary(sample)
                    except UnicodeDecodeError:
                        pass
                return WorkspaceFileReferenceTargetDTO(
                    path=uri, kind="directory" if directory else "file", root_label=root_label,
                    previewable=previewable,
                    preview=self._read_file_content(target, uri) if preview_text and previewable else None,
                    native_reveal=sys.platform in {"win32", "darwin"} or bool(
                        (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
                        and (shutil.which("gio") or shutil.which("xdg-open"))),
                )

        return await run_sync_shielded(read)

    def _scan_directory(
        self,
        target_path: Path,
        display_path: str,
        limit: int | None,
        cursor_key: tuple[bool, str, str] | None,
    ) -> tuple[list[WorkspaceFileNodeDTO], tuple[bool, str, str] | None, str]:
        fingerprint = 0
        count = 0

        def observed_entries(directory_entries):
            nonlocal fingerprint, count
            for entry in directory_entries:
                child = target_path / entry.name
                if self._file_operations is not None and self._file_operations.is_staging_change(child):
                    continue
                uri = file_uri_child(display_path, entry.name)
                kind = ("directory" if entry.is_dir(follow_symlinks=False) else
                        "symlink" if entry.is_symlink() else
                        "file" if entry.is_file(follow_symlinks=False) else "other")
                # 目录版本反映成员变化，不因已列出的文件（包括观察账本）更新正文而推进。
                fingerprint ^= int(digest((entry.name, kind)), 16)
                count += 1
                key = (kind != "directory", entry.name.lower(), entry.name)
                if cursor_key is None or key > cursor_key:
                    yield key, entry, uri, kind
        with (file_access(display_path, "目录扫描"),
              os.scandir(native_io_path(target_path)) as directory_entries):
            resolved_directory = Path(os.path.realpath(target_path))
            # 全目录只校验名字和成员类型，大小与修改时间只读取响应页。
            if limit == 0:
                for _ in observed_entries(directory_entries):
                    pass
                entries = []
            else:
                entries = (sorted(observed_entries(directory_entries), key=lambda row: row[0]) if limit is None
                           else heapq.nsmallest(limit + 1, observed_entries(directory_entries), key=lambda row: row[0]))
            page = entries[:limit]
            items = [WorkspaceFileNodeDTO(**self._entry_to_file_node(entry, uri, kind))
                     for _, entry, uri, kind in page]
            if Path(os.path.realpath(target_path)) != resolved_directory:
                raise WorkspaceFileOperationConflictError("目录扫描期间路径发生改变，请重新读取目录")
        next_cursor = (
            page[-1][0]
            if limit is not None and len(entries) > limit and page
            else None
        )
        return (
            items,
            next_cursor,
            digest({"count": count, "members": f"{fingerprint:064x}"}),
        )

    def _directory_observation(self, key: WorkspaceDirectoryKeyDTO, target: Path, include_snapshot: bool):
        physical = native_io_path(target)
        if physical.is_symlink() or target.resolve() != target or not physical.is_dir():
            return (key, key.path, digest({"directory_missing": True}), False), None
        limit = self._config_service.get_workspace_file_default_limit() if include_snapshot else 0
        items, after, signature = self._scan_directory(target, key.path, limit, None)
        snapshot = ({"root_path": key.root,
                     "path": key.path, "items": [item.model_dump() for item in items],
                     "limit": limit, "after": after} if include_snapshot else None)
        return (key, key.path, signature, True), snapshot

    def _entry_to_file_node(
        self,
        entry: os.DirEntry[str],
        uri: str,
        kind: str,
    ) -> dict:
        is_directory = kind == "directory"
        stat_result = None if is_directory else entry.stat(follow_symlinks=False)
        return {
            "name": entry.name,
            "path": uri,
            "kind": kind,
            "has_children": is_directory,
            "size": None if stat_result is None else stat_result.st_size,
            "modified_at": (
                None
                if stat_result is None
                else datetime.fromtimestamp(
                    stat_result.st_mtime,
                    UTC,
                ).isoformat()
            ),
        }

    async def get_file_content(
        self,
        *,
        path: str,
        scope: WorkspaceFileScope = "workspace",
    ) -> WorkspaceFileContentDTO:
        def read():
            with self.file_paths.access(path):
                target_path, relative_path = self.file_paths.resolve(path, scope=scope, allow_empty=False)
                return self._read_file_content(target_path, relative_path)
        return await run_sync_shielded(read)

    def _read_file_content(self, target: Path, reference: str) -> WorkspaceFileContentDTO:
        observed = read_file_preimage(target, reference=reference,
            max_bytes=self._config_service.get_workspace_preview_max_bytes())
        return self._file_content_dto(target, reference, observed)

    def _file_content_dto(self, target_path: Path, reference: str, observed: FilePreimage) -> WorkspaceFileContentDTO:
        raw_content, metadata = observed.content, observed.metadata
        max_preview_bytes = self._config_service.get_workspace_preview_max_bytes()
        if len(raw_content) > max_preview_bytes:
            raise ValueError(f"文件过大，暂不预览: {reference} ({len(raw_content)} bytes)")
        if self._looks_like_binary(raw_content):
            raise ValueError(f"文件不是可预览文本: {reference}")
        try:
            content = raw_content.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise ValueError(f"文件不是 UTF-8 文本，暂不预览: {reference}") from error
        return WorkspaceFileContentDTO(
            root_path=file_uri_root(reference), path=reference, name=target_path.name,
            content=content, language=self._guess_language(target_path.name), size=len(raw_content),
            modified_at=datetime.fromtimestamp(metadata.st_mtime, UTC).isoformat(),
            revision=sha256_hex(raw_content),
        )

    async def update_file_content(
        self,
        *,
        path: str,
        content: str,
        expected_revision: str,
        scope: WorkspaceFileScope = "workspace",
    ) -> WorkspaceFileContentDTO:
        loop = asyncio.get_running_loop()

        def committed(target: Path) -> None:
            loop.call_soon_threadsafe(self.git.files_changed, (target,))

        return await run_sync_shielded(self._update_file_content, path, content, expected_revision, scope, committed)

    def _update_file_content(self, path: str, content: str, expected_revision: str,
                             scope: WorkspaceFileScope, committed: Callable[[Path], None]) -> WorkspaceFileContentDTO:
        with self.file_paths.access(path, for_write=True), workspace_file_mutation_lock(self._workspace_root):
            target_path, reference = self.file_paths.resolve(path, scope=scope, allow_empty=False, reject_symlink=True, for_write=True)
            observed = read_file_preimage(target_path, reference=reference,
                                          max_bytes=self._config_service.get_workspace_preview_max_bytes())
            if sha256_hex(observed.content) != expected_revision:
                raise WorkspaceFileConflictError(f"文件已在编辑期间发生变化，请重新载入后再保存: {reference}")
            # 先核原件的既有文本/预算能力；不把媒体或无效编码转换成文本。
            self._file_content_dto(target_path, reference, observed)
            encoded = content.encode("utf-8")
            if observed.content.startswith(codecs.BOM_UTF8):
                encoded = codecs.BOM_UTF8 + encoded
            if len(encoded) > self._config_service.get_workspace_preview_max_bytes():
                raise ValueError(f"文件过大，暂不允许保存: {reference} ({len(encoded)} bytes)")
            if encoded != observed.content:
                observed = publish_file_content(target_path, encoded, before=observed, reference=reference)
                committed(target_path)
            return self._file_content_dto(target_path, reference, observed)

    async def create_file_entry(self, *, directory_path: str, scope: WorkspaceFileScope,
                                name: str, kind: str, intent: WorkspaceFileMutationIntentDTO,
                                actor: str) -> WorkspaceFileOperationReceiptDTO:
        return await self.file_operations.enqueue(kind="create", directory_path=directory_path, scope=scope,
                                                  intent=intent, actor=actor, data={"name": name, "kind": kind})

    async def paste_file_entries(self, *, directory_path: str, scope: WorkspaceFileScope,
                                 source_paths: list[str], intent: WorkspaceFileMutationIntentDTO,
                                 actor: str) -> WorkspaceFileOperationReceiptDTO:
        return await self.file_operations.enqueue(kind="paste", directory_path=directory_path, scope=scope,
                                                  intent=intent, actor=actor, data={"source_paths": source_paths})

    async def copy_file_entry(self, *, directory_path: str, scope: WorkspaceFileScope,
                              source_path: str, source_scope: WorkspaceFileScope,
                              name: str | None = None, expected_source_version: str | None = None,
                              intent: WorkspaceFileMutationIntentDTO, actor: str) -> WorkspaceFileOperationReceiptDTO:
        return await self.file_operations.enqueue(kind="copy", directory_path=directory_path, scope=scope,
                                                  intent=intent, actor=actor,
                                                  data={"source_path": source_path, "source_scope": source_scope,
                                                        **({"name": name} if name is not None else {}),
                                                        **({"expected_source_version": expected_source_version}
                                                           if expected_source_version is not None else {})})

    def prepare_file_download(
        self,
        *,
        path: str,
        scope: WorkspaceFileScope = "workspace",
        archive_directory: bool = True,
    ) -> PreparedFileDownload:
        with self.file_paths.access(path):
            return self._prepare_file_download(path=path, scope=scope, archive_directory=archive_directory)

    def _prepare_file_download(self, *, path: str, scope: WorkspaceFileScope,
                               archive_directory: bool) -> PreparedFileDownload:
        target, display_path, metadata = self._download_source(path, scope)
        if stat.S_ISREG(metadata.st_mode):
            filename, media_type = self.file_paths.file_metadata(display_path)
            return PreparedFileDownload(target, display_path, filename, media_type, metadata,
                                        admission=lambda: self.file_paths.admit(display_path))
        if not archive_directory:
            error = IsADirectoryError(f"工作区路径不是文件: {display_path}")
            raise mark_public_failure(error, str(error))
        return self._prepare_directory_download(target, display_path)

    def check_file_download(self, *, path: str, scope: WorkspaceFileScope) -> None:
        with self.file_paths.access(path):
            target, display_path, metadata = self._download_source(path, scope)
            with file_access(display_path, "下载源读取检查"):
                if stat.S_ISREG(metadata.st_mode):
                    with native_io_path(target).open("rb"):
                        pass
                else:
                    with os.scandir(native_io_path(target)):
                        pass

    def _download_source(self, path: str, scope: WorkspaceFileScope) -> tuple[Path, str, os.stat_result]:
        with file_access(None, "目标解析"):
            target, display_path = self.file_paths.resolve(
                path,
                scope=scope,
                allow_empty=False,
            )
        with file_access(display_path, "文件检查"):
            physical = native_io_path(target)
            if physical.is_symlink():
                raise ValueError(f"暂不支持下载符号链接: {display_path}")
            metadata = physical.stat()
        if not (stat.S_ISREG(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode)):
            raise ValueError(f"下载路径不是文件或目录: {display_path}")
        return target, display_path, metadata

    def _prepare_directory_download(self, target: Path, display_path: str) -> PreparedFileDownload:
        with file_access(display_path, "临时文件创建"):
            temporary_fd, temporary_name = tempfile.mkstemp(
                prefix=f"{target.name or 'workspace'}-",
                suffix=".zip",
            )
        temporary_path = Path(temporary_name)
        try:
            with file_access(display_path, "目录归档"), os.fdopen(temporary_fd, "w+b") as output, zipfile.ZipFile(
                output,
                mode="w",
                compression=zipfile.ZIP_DEFLATED,
            ) as archive:
                def add_children(directory: Path) -> None:
                    for entry in sorted(native_io_path(directory).iterdir()):
                        child = directory / entry.name
                        self.file_paths.require_access(child, root_uri=display_path)
                        if entry.is_symlink():
                            raise ValueError(f"下载目录包含暂不支持的符号链接: {file_uri_child(display_path, *child.relative_to(target).parts)}")
                        archive.write(entry, Path(target.name) / child.relative_to(target))
                        if entry.is_dir():
                            add_children(child)
                add_children(target)
            with file_access(display_path, "归档检查"):
                metadata = temporary_path.stat()
        except BaseException as error:
            try:
                with file_access(display_path, "临时文件清理"):
                    temporary_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                raise BaseExceptionGroup("目录下载准备失败且临时文件清理失败", [error, cleanup_error]) from None
            raise
        return PreparedFileDownload(
            temporary_path,
            display_path,
            f"{target.name or 'workspace'}.zip",
            "application/zip",
            metadata,
            temporary=True,
        )

    def reveal_file_entry(
        self,
        *,
        path: str,
        scope: WorkspaceFileScope,
    ) -> str:
        with self.file_paths.access(path):
            target, display_path = self.file_paths.resolve(
                path,
                scope=scope,
                allow_empty=True,
            )
            if not target.exists():
                error = FileNotFoundError(f"系统定位路径不存在: {display_path or '.'}")
                raise mark_public_failure(error, str(error))

            if sys.platform == "darwin":
                command = ["open", "-R", str(target)] if target.is_file() else ["open", str(target)]
            elif os.name == "nt":
                command = (
                    ["explorer.exe", f"/select,{target}"]
                    if target.is_file()
                    else ["explorer.exe", str(target)]
                )
            else:
                opener = shutil.which("gio") or shutil.which("xdg-open")
                if opener is None:
                    raise RuntimeError("当前系统未安装 gio 或 xdg-open，无法在系统文件管理器中显示")
                command = (
                    [opener, "open", str(target if target.is_dir() else target.parent)]
                    if Path(opener).name == "gio"
                    else [opener, str(target if target.is_dir() else target.parent)]
                )
            process_group_options = (
                {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                if os.name == "nt"
                else {"start_new_session": True}
            )
            # TODO(attachment-reveal): 启动器退出不能证明外部文件管理器关闭；持续使用期尚无可靠占用身份。
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **process_group_options,
            )
        return display_path

    @staticmethod
    def _validate_entry_name(name: str) -> str:
        normalized = name.strip()
        if normalized != name or normalized in {"", ".", ".."}:
            raise ValueError("文件名无效：名称不能为空、点段或包含首尾空白")
        if "/" in normalized or "\\" in normalized or "\x00" in normalized:
            raise ValueError("文件名只能包含一个不含 NUL 的路径片段")
        return normalized

    def _looks_like_binary(self, raw_content: bytes) -> bool:
        sample_size = self._config_service.get_workspace_preview_binary_sample_bytes()
        sample = raw_content[:sample_size]
        return b"\x00" in sample or sample.startswith(b"%PDF-")

    def _guess_language(self, filename: str) -> str:
        if filename in LANGUAGE_BY_FILENAME:
            return LANGUAGE_BY_FILENAME[filename]
        _, extension = os.path.splitext(filename)
        return LANGUAGE_BY_EXTENSION.get(extension.lower(), "plaintext")
