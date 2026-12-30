"""在 source 生命周期读 guard 内冻结 rollout 文件快照。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Literal

from app.core.filesystem import fsync_file, native_io_path, restrict_private_path_access
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.sqlite_state import sqlite_file_uri
from app.domain.session_catalog import ForkCapturedPoint
from app.services.infrastructure.attachment_blob_catalog.records import (
    ForkAttachmentDirectorySnapshot,
    ForkAttachmentSnapshot,
)
from app.services.infrastructure.rollout_context.fork.full_copy.sqlite_snapshot import (
    SQLITE_COPY_FILES,
    copy_live_sqlite_snapshot,
)
from app.services.infrastructure.rollout_context.fork.segment_artifacts import (
    FROZEN_PREFIX_NAME,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    _RolloutFileLock,
    _storage_failure,
    _storage_io,
)
from app.services.infrastructure.rollout_context.store import RolloutContextStore
from app.services.infrastructure.tool_output_store import HistoricalToolOutput

PREFIX_CONTROL_NAME = "prefix-control.json"
EXPORT_ROLLOUT_SOURCES = "rollout-sources"
_COPIED_SEPARATELY = frozenset((*SQLITE_COPY_FILES, "context-plan-details", "rollout.jsonl", "tool-results", "program-details"))

_PRIVATE_SOURCE_FILES = frozenset(
    {
        "index.sqlite-shm",
    }
)


@dataclass(frozen=True, slots=True)
class ForkSnapshotFile:
    relative_path: str
    size_bytes: int
    sha256: str | None


@dataclass(frozen=True, slots=True)
class ForkRolloutSourceSnapshot:
    source_session_id: str
    source_thread_id: str
    # 选集写入的私有节点，可位于待发布目标内。source scope 只描述历史 owner。
    captured_root: Path
    files: tuple[ForkSnapshotFile, ...]
    manifest_bytes: bytes
    manifest_sha256: str
    control_sha256: str
    source_lifecycle_generation: int
    selected_prefix: bool = False
    seed_checkpoint_id: str | None = None
    physical_owner: tuple[str, str] | None = None

    @property
    def prefix_selection(self) -> dict[str, object]:
        selection: dict[str, object] = {"seed_checkpoint_id": self.seed_checkpoint_id}
        if self.physical_owner is not None:
            selection["physical_owner"] = list(self.physical_owner)
        return selection


@dataclass(frozen=True, slots=True)
class ForkSourceSnapshot:
    """原文件与资源 ref 的冻结合同；正文仅留在既有持久化 owner 中。"""

    rollout: ForkRolloutSourceSnapshot
    source_point: ForkCapturedPoint
    attachments: tuple[ForkAttachmentSnapshot | ForkAttachmentDirectorySnapshot, ...] = ()

    @property
    def source_session_id(self) -> str:
        return self.rollout.source_session_id

    @property
    def source_thread_id(self) -> str:
        return self.rollout.source_thread_id

    @property
    def captured_root(self) -> Path:
        return self.rollout.captured_root

    @property
    def snapshot_sha256(self) -> str:
        payload = {
            "schema": "fork-source-snapshot:v3" if any(isinstance(item, ForkAttachmentDirectorySnapshot) for item in self.attachments) else "fork-source-snapshot:v2",
            "rollout_manifest_sha256": self.rollout.manifest_sha256,
            "session_control_sha256": self.rollout.control_sha256,
            "attachments": [item.to_payload() for item in self.attachments],
            "node_debug": None,  # 保留未选旧方案的冻结快照摘要。
        }
        # 选点另由原回执绑定；持久导出制品还用 marker 证明文件已就绪。
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def capture_fork_rollout_snapshot(
    storage: RolloutContextStore,
    *,
    source_session_id: str,
    source_thread_id: str,
    captured_root: Path,
    snapshot_id: str,
    rollout_lock_held: bool = False,
    add_frozen_prefix: Callable[[Path], tuple[ForkSnapshotFile, ...]] | None = None,
) -> ForkRolloutSourceSnapshot:
    """复制 source rollout 与已登记普通 detail，不触碰 live SQLite reader。"""
    source_rollout = storage.storage.root(
        source_session_id,
        thread_id=source_thread_id,
    )
    with _storage_io(source_rollout, "source-mismatch: fork source rollout 检查失败", "source_layout", artifact="fork_source"):
        if not native_io_path(source_rollout).is_dir() or native_io_path(source_rollout).is_symlink():
            raise _storage_failure(
                source_rollout, RuntimeError("source-mismatch: fork source rollout 不存在或不是普通目录"), "source_layout", artifact="fork_source",
            )
    if not snapshot_id or Path(snapshot_id).name != snapshot_id:
        raise ValueError("fork source snapshot id 必须是单一路径段")
    with _storage_io(captured_root, "source-mismatch: fork snapshot 目录创建失败", "preparation", artifact="fork_source"):
        native_io_path(captured_root).mkdir(parents=True, exist_ok=False, mode=0o700)
    snapshot_rollout = captured_root / "rollout"

    source_lock_path = source_rollout.parent / ".rollout.write.lock"
    lock = None
    try:
        with _storage_io(captured_root, "source-mismatch: fork snapshot 私有权限限制失败", "preparation", artifact="fork_source"):
            try:
                restrict_private_path_access(captured_root, is_directory=True)
            except RuntimeError as error:
                # ACL 原语将 Windows 启动/超时错误包装为 RuntimeError，保留该类别与原异常链。
                raise _storage_failure(
                    captured_root, RuntimeError("source-mismatch: fork snapshot 私有权限限制失败"), "preparation", error, artifact="fork_source",
                ) from error
        if not rollout_lock_held:
            lock = _RolloutFileLock(
                source_lock_path,
                exclusive=False,
            )
            lock.acquire()
        with _storage_io(source_lock_path, "source-mismatch: fork source 写锁复制失败", "lock_copy", artifact="fork_source"):
            if not native_io_path(source_lock_path).is_file() or native_io_path(source_lock_path).is_symlink():
                raise _storage_failure(
                    source_lock_path, RuntimeError("source-mismatch: fork source 缺少既有普通写锁文件"), "lock_copy", artifact="fork_source",
                )
            # 显式冻结副本携带既有锁，后续共享读取不得自行创建文件。
            shutil.copy2(native_io_path(source_lock_path), native_io_path(captured_root / ".rollout.write.lock"))
        excluded = _COPIED_SEPARATELY
        if add_frozen_prefix is not None:
            excluded |= {FROZEN_PREFIX_NAME, "frozen-prefix"}
        source_files = _tree_manifest(source_rollout, excluded_root_entries=excluded)
        with _storage_io(source_rollout, "source-mismatch: fork rollout 文件复制失败", "rollout_copy", artifact="fork_source"):
            shutil.copytree(
                native_io_path(source_rollout), native_io_path(snapshot_rollout),
                ignore=partial(_copy_ignore, native_io_path(source_rollout), excluded),
            )
        sqlite_files = copy_live_sqlite_snapshot(
            source_rollout, snapshot_rollout, rollout_lock_held=True,
        )
        index_path = snapshot_rollout / "index.sqlite"
        with _storage_io(index_path, "source-mismatch: fork SQLite snapshot 检查失败", "sqlite_snapshot", artifact="fork_source"):
            if not native_io_path(index_path).is_file():
                raise RuntimeError("source-mismatch: fork 缺少冻结 SQLite index")
        with closing(sqlite3.connect(sqlite_file_uri(index_path) + "?mode=ro&immutable=1", uri=True)) as connection:
            row = connection.execute("SELECT committed_jsonl_offset FROM database_meta WHERE singleton_id = 1").fetchone()
            if row is None or type(row[0]) is not int or row[0] < 0:
                raise RuntimeError("source-mismatch: fork snapshot committed JSONL offset 非法")
            committed_offset = row[0]
            source_files = (*source_files, _copy_committed_log(source_rollout, snapshot_rollout, committed_offset))
            outputs = capture_tool_outputs(
                connection, table="main", source_session_id=source_session_id,
                workspace_id=storage.storage.workspace_id,
                session_node=storage.storage.fork_paths.session_node(source_session_id),
                source_rollout=source_rollout, destination=snapshot_rollout,
            )
        # live SQLite 的源 hash 由同一个隔离复制 owner 提供；父进程只读取私有副本。
        inherited = add_frozen_prefix(snapshot_rollout) if add_frozen_prefix is not None else ()
        # 完整复制的清单包含继承段的正文摘要，沿用已有恢复合同。
        inherited = tuple(
            replace(file, sha256=_file_sha256(snapshot_rollout / file.relative_path))
            if file.sha256 is None else file for file in inherited
        )
        source_files = tuple(sorted(
            (*source_files, *outputs, *inherited, *(ForkSnapshotFile(name, size, digest) for name, size, digest in sqlite_files)),
            key=lambda file: file.relative_path,
        ))
        snapshot_files = _tree_manifest(snapshot_rollout, size_only=frozenset(
            file.relative_path for file in source_files if file.sha256 is None
        ))
        if source_files != snapshot_files:
            raise RuntimeError(
                "source-mismatch: fork source snapshot bytes 与冻结 source manifest 不一致"
            )
        copy_live_sqlite_snapshot(
            storage.storage.fork_paths.session_node(source_session_id), captured_root,
            filenames=(CONTROL_DATABASE_NAME, CONTROL_DATABASE_NAME + "-wal",
                       CONTROL_DATABASE_NAME + "-journal"),
        )
        control_path = captured_root / CONTROL_DATABASE_NAME
        with _storage_io(control_path, "source-mismatch: fork control snapshot 读取失败", "control_snapshot", artifact="fork_source"):
            if not native_io_path(control_path).is_file() or native_io_path(control_path).is_symlink():
                raise _storage_failure(
                    control_path, RuntimeError("source-mismatch: fork source 缺少 session-control snapshot"), "control_snapshot", artifact="fork_source",
                )
            control_digest = hashlib.sha256()
            for name in (CONTROL_DATABASE_NAME, CONTROL_DATABASE_NAME + "-wal",
                         CONTROL_DATABASE_NAME + "-journal"):
                path = native_io_path(captured_root / name)
                if path.exists():
                    control_digest.update(name.encode())
                    with path.open("rb") as stream:
                        while chunk := stream.read(1024 * 1024):
                            control_digest.update(chunk)
        control_sha256 = control_digest.hexdigest()
        with closing(sqlite3.connect(sqlite_file_uri(control_path) + "?mode=ro&immutable=1", uri=True)) as connection:
            owner = connection.execute(
                "SELECT kind FROM thread_catalog WHERE thread_id = ?", (source_thread_id,),
            ).fetchone()
            publication = (
                connection.execute(
                    "SELECT state FROM thread_creation_records WHERE child_thread_id = ?", (source_thread_id,),
                ).fetchone()
                if owner == ("child",) else None
            )
            fence = connection.execute(
                "SELECT state, generation FROM lifecycle_fence WHERE id = 1"
            ).fetchone()
        if (owner not in {("main",), ("child",)}
            or (owner == ("child",) and publication != ("published",))
            or fence is None or fence[0] != "active"):
            raise RuntimeError("source-mismatch: 冻结 session-control owner/fence 不一致")
        source_lifecycle_generation = fence[1]
        if type(source_lifecycle_generation) is not int or source_lifecycle_generation < 1:
            raise RuntimeError("source-mismatch: 冻结 lifecycle generation 非法")
    except BaseException:
        with _storage_io(captured_root, "source-mismatch: fork rollout snapshot 清理失败", "cleanup", artifact="fork_source"):
            shutil.rmtree(native_io_path(captured_root))
        raise
    finally:
        if lock is not None:
            lock.release()

    return write_rollout_snapshot_manifest(
        captured_root=captured_root, snapshot_id=snapshot_id,
        source_session_id=source_session_id, source_thread_id=source_thread_id,
        source_files=source_files, control_sha256=control_sha256,
        source_lifecycle_generation=source_lifecycle_generation, committed_offset=committed_offset,
    )


def write_rollout_snapshot_manifest(
    *, captured_root: Path, snapshot_id: str, source_session_id: str, source_thread_id: str,
    source_files: tuple[ForkSnapshotFile, ...], control_sha256: str,
    source_lifecycle_generation: int, committed_offset: int | None,
    selected_prefix: bool = False, seed_checkpoint_id: str | None = None,
    physical_owner: tuple[str, str] | None = None,
    persist: bool = True,
) -> ForkRolloutSourceSnapshot:
    """生成来源证明；需要独立恢复或导出时将清单写入制品。"""
    manifest_payload = {
        "schema": "fork-rollout-source-snapshot:v1",
        "snapshot_id": snapshot_id,
        "source_session_id": source_session_id,
        "source_thread_id": source_thread_id,
        "session_control_sha256": control_sha256,
        "committed_jsonl_offset": committed_offset,
        "files": [
            {
                "relative_path": file.relative_path,
                "size_bytes": file.size_bytes,
                "sha256": file.sha256,
            }
            for file in source_files
        ],
    }
    if selected_prefix:
        manifest_payload["prefix_selection"] = {"seed_checkpoint_id": seed_checkpoint_id}
        if physical_owner is not None:
            manifest_payload["prefix_selection"]["physical_owner"] = list(physical_owner)
    manifest_bytes = (
        json.dumps(
            manifest_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    if persist:
        manifest_path = captured_root / "snapshot-manifest.json"
        with _storage_io(manifest_path, "source-mismatch: fork snapshot 清单发布失败", "manifest_publish", artifact="fork_source"):
            descriptor = os.open(
                native_io_path(manifest_path),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(manifest_bytes)
    return ForkRolloutSourceSnapshot(
        source_session_id=source_session_id,
        source_thread_id=source_thread_id,
        captured_root=captured_root,
        files=source_files,
        manifest_bytes=manifest_bytes,
        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        control_sha256=control_sha256,
        source_lifecycle_generation=source_lifecycle_generation,
        selected_prefix=selected_prefix, seed_checkpoint_id=seed_checkpoint_id,
        physical_owner=physical_owner,
    )


def sync_capture_files(paths: Sequence[Path]) -> None:
    """批量同步一个私有制品的文件，失败也先等在途同步结束再清理制品。"""
    if len(paths) <= 1:
        for path in paths:
            fsync_file(path)
        return
    def sync_group(group: Sequence[Path]) -> None:
        for path in group:
            fsync_file(path)

    worker_count = min(len(paths), 8)
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        for _ in executor.map(sync_group, (paths[index::worker_count] for index in range(worker_count))):
            pass


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with native_io_path(path).open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_committed_log(source_root: Path, target_root: Path, offset: int) -> ForkSnapshotFile:
    """从原 JSONL 只读、只写已提交前缀，计算随本次快照传输的摘要。"""
    name = "rollout.jsonl"
    source = native_io_path(source_root / name)
    target = native_io_path(target_root / name)
    digest = hashlib.sha256()
    remaining = offset
    with _storage_io(source, "source-mismatch: fork JSONL snapshot 冻结失败", "jsonl_snapshot", artifact="fork_source"):
        if source.is_symlink() or not source.is_file() or source.stat().st_size < offset:
            raise RuntimeError("source-mismatch: 来源 JSONL 不存在或短于 committed offset")
        # 不让 BufferedReader 为最后一个小片段预读越过提交边界。
        with source.open("rb", buffering=0) as reader, target.open("xb") as writer:
            while remaining:
                chunk = reader.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise RuntimeError("source-mismatch: 来源 JSONL 在捕获过程中缩短")
                writer.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
    return ForkSnapshotFile(name, offset, digest.hexdigest())


def capture_tool_outputs(
    connection: sqlite3.Connection, *, table: Literal["main", "frozen"], source_session_id: str,
    workspace_id: str, session_node: Path | None, source_rollout: Path, destination: Path,
) -> tuple[ForkSnapshotFile, ...]:
    """按冻结索引定位选中 Item 的独立产物，读取 JSONL 的工作留给正文复制。"""
    def dependencies():
        for row in connection.execute(f"SELECT uri,byte_count,sha256 FROM {table}.item_tool_output_refs ORDER BY item_id"):
            yield HistoricalToolOutput(*row)
        for (locator,) in connection.execute(
            f"SELECT resource_uri FROM {table}.item_resource_references WHERE resource_kind='program_output' "
            "ORDER BY item_id, reference_ordinal"
        ):
            uri, coordinate = locator.rsplit("#", 1)
            size, digest = coordinate.split(":")
            yield HistoricalToolOutput(uri, int(size), digest)

    copied: dict[Path, tuple[int, str]] = {}
    files: list[ForkSnapshotFile] = []
    for output in dependencies():
        filename = output.local_filename(workspace_id, source_session_id) if session_node is not None else None
        relative = output.frozen_path
        prior = copied.get(relative)
        if prior is not None:
            if prior != (output.byte_count, output.sha256):
                raise ValueError("source-mismatch: 工具输出摘要对应的字节量不一致")
            continue
        source = native_io_path(
            session_node / "tool-results" / filename if session_node is not None and filename else source_rollout / relative
        )
        target = native_io_path(destination / relative)
        with _storage_io(source, "source-mismatch: 冻结工具输出失败", "tool_output_copy", artifact="fork_source"):
            if source.parent.is_symlink() or source.is_symlink() or not source.is_file():
                raise FileNotFoundError(f"source-mismatch: 工具输出不是可读原件: uri={output.uri}")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            digest = hashlib.sha256()
            remaining = output.byte_count
            with source.open("rb", buffering=0) as reader, target.open("xb") as writer:
                while remaining and (chunk := reader.read(min(remaining, 1024 * 1024))):
                    writer.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                if remaining or reader.read(1) or digest.hexdigest() != output.sha256:
                    raise ValueError(f"source-mismatch: 工具输出已变化: uri={output.uri}")
        files.append(ForkSnapshotFile(relative.as_posix(), output.byte_count, output.sha256))
        copied[relative] = (output.byte_count, output.sha256)

    return tuple(files)


def _copy_ignore(root: Path, excluded: frozenset[str], directory: str, names: list[str]) -> set[str]:
    ignored = {name for name in names if name == "index.sqlite-shm"}
    if Path(directory) == root:
        ignored.update(name for name in names if name in excluded)
    return ignored


def _tree_manifest(
    root: Path, *, excluded_root_entries: frozenset[str] = frozenset(),
    size_only: frozenset[str] = frozenset(),
) -> tuple[ForkSnapshotFile, ...]:
    root = native_io_path(root)
    def fail_walk(error: OSError) -> None:
        raise error

    with _storage_io(root, "fork source 清单读取失败", "manifest", artifact="fork_source"):
        if root.is_symlink() or not root.is_dir():
            raise _storage_failure(root, RuntimeError("source-mismatch: fork source 清单根不是普通目录"), "manifest", artifact="fork_source")
        files: list[ForkSnapshotFile] = []
        for current, directory_names, file_names in os.walk(root, followlinks=False, onerror=fail_walk):
            current_path = Path(current)
            for name in (*directory_names, *file_names):
                candidate = current_path / name
                if candidate.is_symlink():
                    raise _storage_failure(candidate, RuntimeError("source-mismatch: fork source rollout 包含符号链接"), "manifest", artifact="fork_source")
                if name in file_names and not candidate.is_file():
                    raise _storage_failure(candidate, RuntimeError("source-mismatch: fork source rollout 包含非普通文件"), "manifest", artifact="fork_source")
            directory_names[:] = [
                name
                for name in directory_names
                if not (current_path == root and name in (_PRIVATE_SOURCE_FILES | excluded_root_entries))
            ]
            for name in file_names:
                if current_path == root and name in (_PRIVATE_SOURCE_FILES | excluded_root_entries):
                    continue
                path = current_path / name
                relative_path = path.relative_to(root).as_posix()
                if relative_path in size_only:
                    files.append(ForkSnapshotFile(relative_path, path.stat().st_size, None))
                    continue
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        digest.update(chunk)
                files.append(
                    ForkSnapshotFile(
                        relative_path=relative_path,
                        size_bytes=path.stat().st_size,
                        sha256=digest.hexdigest(),
                    )
                )
        return tuple(sorted(files, key=lambda file: file.relative_path))



__all__ = [
    "ForkRolloutSourceSnapshot",
    "ForkSnapshotFile",
    "ForkSourceSnapshot",
    "capture_fork_rollout_snapshot",
]
