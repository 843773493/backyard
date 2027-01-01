"""持久传输记录使用的发送权和暂存操作。"""

import os
import secrets
import shutil
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from app.core.filesystem import (
    fsync_directory,
    native_io_path,
    restrict_private_path_access,
)
from app.domain.file_transfer import UPLOAD_LONG_REQUEST_SECONDS
from app.services.infrastructure.file_transfers.up2k import UploadPart

UPLOAD_LIFETIME_SECONDS = 12 * 3600


class ReceptionConflictError(RuntimeError):
    pass


@dataclass(frozen=True)
class PartProgress:
    attempt: str | None = None
    handle: str | None = None
    missing: Sequence[str] | None = None

    def part(self, operation_id: str, root: Path, index: int, size: int, hashes: Sequence[str]) -> UploadPart:
        leaf = str(index) if self.attempt is None else f"{index}-{self.attempt}"
        return UploadPart(operation_id, root / "parts" / leaf, size, hashes)

    def require_missing(self, chunk_hash: str) -> str:
        if self.handle is None or self.missing is None or chunk_hash not in self.missing:
            raise ReceptionConflictError("分片不属于当前缺片清单，请重新握手")
        return self.handle

    def require_complete(self) -> None:
        if self.missing is None or self.missing:
            raise ReceptionConflictError("已登记文件仍有未获确认的分片")


def remove_private_part(part: UploadPart) -> None:
    directory = native_io_path(part.directory)
    if directory.exists():
        shutil.rmtree(directory)
        fsync_directory(directory.parent)


def ensure_private_root(root: Path) -> None:
    if root.resolve() != root:
        raise ReceptionConflictError("私有接收卷路径已变更")
    native_io_path(root).mkdir(parents=True, exist_ok=True, mode=0o700)
    restrict_private_path_access(root, is_directory=True)


def _require_owner(physical: Path, owner_marker: str) -> None:
    marker = physical / "owner.json"
    if (physical.is_symlink() or not marker.is_file()
            or marker.is_symlink() or marker.read_text(encoding="utf-8") != owner_marker):
        error = ReceptionConflictError(f"私有接收目录的归属证明失效: {physical.name}")
        error.add_note(f"接收目录: {physical}")
        raise error


def remove_private_reception(root: Path, owner_marker: str) -> None:
    physical = native_io_path(root)
    if physical.exists() or physical.is_symlink():
        _require_owner(physical, owner_marker)
        shutil.rmtree(physical)
        fsync_directory(physical.parent)


def claim_sender(root: Path, owner_marker: str) -> str:
    physical = native_io_path(root)
    try:
        physical.mkdir(mode=0o700)
    except FileExistsError:
        _require_owner(physical, owner_marker)
    else:
        with (physical / "owner.json").open("x", encoding="utf-8") as stream:
            stream.write(owner_marker)
            stream.flush()
            os.fsync(stream.fileno())
        fsync_directory(physical)
        fsync_directory(physical.parent)
    return secrets.token_urlsafe(24)


def require_claimable(state: str, expires_at: int, pause_requested_at: float | None, *, resume: bool) -> None:
    if state not in ("receiving", "paused"):
        raise ReceptionConflictError("此文件传输已进入交付或已有终态")
    now = time.time()
    pause_pending = pause_requested_at is not None and now < pause_requested_at + UPLOAD_LONG_REQUEST_SECONDS
    if pause_pending or (not resume and (state == "paused" or pause_requested_at is not None)):
        raise ReceptionConflictError("文件传输已暂停或正在暂停，请显式重新选择源文件")
    if expires_at <= now:
        raise ReceptionConflictError("文件接收已过期")


def require_sender(state: str, expires_at: int, *, authorized: bool, pausing: bool) -> None:
    if state != "receiving" or not authorized:
        raise ReceptionConflictError("文件接收已停止或发送权已变更")
    if pausing:
        raise ReceptionConflictError("文件传输正在等待发送方暂停")
    if expires_at <= time.time():
        raise ReceptionConflictError("文件接收已过期")
