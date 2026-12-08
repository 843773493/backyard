"""文本 owner 的原字节前置校验与单文件原子发布。"""

from __future__ import annotations

import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from app.core.atomic_fs import native_io_path
from app.core.failures import file_access, mark_public_failure, public_failure_message
from app.core.hashing import sha256_hex
from app.services.infrastructure.workspace_files.runtime import rename_entry_exclusive


class WorkspaceFileConflictError(RuntimeError):
    """文件打开后已被其他写入者修改。"""


class FilePublicationUnverifiedError(RuntimeError):
    """已调用发布，但无法核实最终文件；调用者不得自动重放或回滚。"""

    def __init__(self, reference: str, expected_hash: str, observed_hash: str | None) -> None:
        self.reference = reference
        self.expected_hash = expected_hash
        self.observed_hash = observed_hash
        super().__init__(f"文件发布后无法核实，实际效果未知，请重新读取原目标: {reference}; "
                         f"expected_hash={expected_hash}; observed_hash={observed_hash}")


@dataclass(frozen=True, slots=True)
class FilePreimage:
    content: bytes
    metadata: os.stat_result

    @property
    def mode(self) -> int:
        return stat.S_IMODE(self.metadata.st_mode)

    @property
    def content_hash(self) -> str:
        return "sha256:" + sha256_hex(self.content)


def read_file_preimage(path: Path, *, reference: str, max_bytes: int | None = None) -> FilePreimage:
    physical = native_io_path(path)
    with file_access(reference, "read"):
        before = physical.lstat()
    if stat.S_ISLNK(before.st_mode):
        raise ValueError(f"不允许编辑符号链接: {reference}")
    if stat.S_ISDIR(before.st_mode):
        error = IsADirectoryError(f"目标不是文件: {reference}")
        raise mark_public_failure(error, str(error))
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"目标不是普通文件: {reference}")
    if max_bytes is not None and before.st_size > max_bytes:
        raise ValueError(f"文件过大，暂不预览: {reference} ({before.st_size} bytes)")
    with file_access(reference, "read"):
        with physical.open("rb") as stream:
            content = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
        after = physical.lstat()
    if (before.st_dev, before.st_ino, before.st_mode, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        after.st_dev, after.st_ino, after.st_mode, after.st_size, after.st_mtime_ns, after.st_ctime_ns,
    ):
        raise WorkspaceFileConflictError(f"文件在读取期间发生变化，请重新载入: {reference}")
    if max_bytes is not None and len(content) > max_bytes:
        raise ValueError(f"文件过大，暂不预览: {reference} ({len(content)} bytes)")
    return FilePreimage(content, after)


def require_file_preimage(path: Path, *, before: FilePreimage | None, reference: str) -> None:
    if before is None:
        with file_access(reference, "verify"):
            physical = native_io_path(path)
            exists = physical.exists() or physical.is_symlink()
        if exists:
            raise WorkspaceFileConflictError(f"目标不满足 expected_absent: {reference}")
        return
    try:
        latest = read_file_preimage(path, reference=reference, max_bytes=len(before.content))
    except (FileNotFoundError, IsADirectoryError, ValueError) as error:
        conflict = WorkspaceFileConflictError(f"文件在保存期间发生变化，请重新载入后再保存: {reference}")
        if (detail := public_failure_message(error)) is not None:
            mark_public_failure(conflict, f"{conflict}; cause={detail}")
        raise conflict from error
    if latest.content != before.content:
        raise WorkspaceFileConflictError(f"文件在保存期间发生变化，请重新载入后再保存: {reference}")


def publish_file_content(path: Path, content: bytes, *, before: FilePreimage | None,
                         reference: str, mode: int | None = None) -> FilePreimage:
    """调用者持有同一 Workspace mutation lock；外部 writer 仍可在核对后竞争。"""
    with file_access(reference, "publish"):
        physical = native_io_path(path)
        temporary_path: Path | None = None
        try:
            physical.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=physical.parent)
            temporary_path = Path(temporary_name)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            # TODO：Windows 使用继承 ACL；不要把 POSIX mode bits 当作安全边界。
            publish_mode = before.mode if before is not None else mode
            if os.name != "nt" and publish_mode is not None:
                os.chmod(temporary_path, publish_mode)
            require_file_preimage(path, before=before, reference=reference)
            if before is None:
                rename_entry_exclusive(temporary_path, physical)
            else:
                os.replace(temporary_path, physical)
            temporary_path = None
            # 发布后不恢复旧内容；外部 writer 的新内容不能被自动回滚覆盖。
            try:
                observed = read_file_preimage(path, reference=reference, max_bytes=len(content))
            except (OSError, ValueError, WorkspaceFileConflictError) as error:
                failure = FilePublicationUnverifiedError(reference, "sha256:" + sha256_hex(content), None)
                if (detail := public_failure_message(error)) is not None:
                    mark_public_failure(failure, f"{failure}; cause={detail}")
                raise failure from error
            if observed.content != content:
                raise FilePublicationUnverifiedError(reference, "sha256:" + sha256_hex(content), observed.content_hash)
            return observed
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


def delete_file_content(path: Path, *, before: FilePreimage, reference: str) -> None:
    with file_access(reference, "delete"):
        require_file_preimage(path, before=before, reference=reference)
        physical = native_io_path(path)
        physical.unlink()
        if physical.exists() or physical.is_symlink():
            raise FilePublicationUnverifiedError(reference, "absent", None)
