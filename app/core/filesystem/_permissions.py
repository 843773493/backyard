"""跨平台私有权限、只读保护与指定目录的只读清理原语。"""

from __future__ import annotations

import errno
import os
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, Literal, overload

from . import _windows
from ._atomic import atomic_write
from ._windows import native_io_path


def _is_windows() -> bool:
    return os.name == "nt"


def restrict_private_path_access(
    path: Path,
    *,
    is_directory: bool = False,
    descriptor: int | None = None,
) -> None:
    """POSIX 只授权所有者，Windows 只授权当前用户、SYSTEM 和本机管理员。"""
    path = native_io_path(path)
    if _is_windows():
        if not _windows.private_acl_is_current(path, is_directory=is_directory):
            _windows.set_private_acl(path, is_directory=is_directory)
        return
    mode = 0o700 if is_directory else 0o600
    if descriptor is None:
        path.chmod(mode)
    else:
        os.fchmod(descriptor, mode)


def require_private_file_access(path: Path, *, descriptor: int) -> None:
    """校验已经打开的实际文件，不在读取时重设 ACL。"""
    if _is_windows():
        private = _windows.private_acl_is_current(native_io_path(path), is_directory=False, descriptor=descriptor)
    else:
        private = not os.fstat(descriptor).st_mode & 0o077
    if not private:
        raise PermissionError(errno.EACCES, "私有文件权限必须仅对所有者开放", str(path))


@overload
def open_private_file(
    path: Path, *, missing_ok: Literal[False] = False,
    project_error: Callable[[str, OSError], BaseException] | None = None,
) -> BinaryIO: ...


@overload
def open_private_file(
    path: Path, *, missing_ok: Literal[True],
    project_error: Callable[[str, OSError], BaseException] | None = None,
) -> BinaryIO | None: ...


def open_private_file(
    path: Path, *, missing_ok: bool = False,
    project_error: Callable[[str, OSError], BaseException] | None = None,
) -> BinaryIO | None:
    """打开且检查同一个对象。文件缺失交给原存储 owner 处理。"""
    physical = native_io_path(path)
    stage = "open"
    try:
        stream = _windows.open_file_for_security_read(physical) if _is_windows() else physical.open("rb")
        try:
            stage = "permissions"
            require_private_file_access(path, descriptor=stream.fileno())
        except BaseException as error:
            try:
                stream.close()
            except OSError as close_error:
                error.add_note(f"关闭未通过私有权限检查的文件失败: {close_error!r}")
            raise
        return stream
    except OSError as error:
        if missing_ok and stage == "open" and isinstance(error, FileNotFoundError):
            return None
        if project_error is None:
            raise
        raise project_error(stage, error) from error


def open_append_for_security_check(path: Path) -> int:
    """打开既有文件用于追加，取得校验此文件权限所需的访问权。"""
    physical = native_io_path(path)
    if _is_windows():
        return _windows.open_existing_append_for_security(physical)
    flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    return os.open(physical, flags)


def atomic_write_private(
    path: Path,
    payload: bytes | str,
    *,
    inherit: bool = False,
    exclusive: bool = False,
    readonly: bool = False,
    sync_file: bool = True,
    sync_directory: bool = True,
    project_error: Callable[[str, BaseException], BaseException] | None = None,
) -> None:
    """私有正文的发布边界。inherit 只用于 owner 已建立私有继承的目录。"""
    def prepare(candidate: Path, descriptor: int) -> None:
        # 独立文件在仍持有候选句柄时建立访问范围，再确认实际对象。
        restrict_private_path_access(candidate, descriptor=descriptor)
        require_private_file_access(candidate, descriptor=descriptor)

    atomic_write(
        path, payload, prepare_file=None if inherit else prepare, exclusive=exclusive,
        mode=0o400 if readonly else None, sync_file=sync_file, sync_directory=sync_directory, project_error=project_error,
    )


def protect_readonly_file(path: Path) -> None:
    """同一文件句柄内设置只读并同步；Windows 重试先撤下只读位。"""
    path = native_io_path(path)
    if _is_windows():
        path.chmod(0o600)
    with path.open("r+b" if _is_windows() else "rb") as stream:
        path.chmod(0o400)
        os.fsync(stream.fileno())


def prepare_readonly_directory_removal(directory: Path) -> None:
    """仅恢复指定目录及其直接普通文件的写位，不递归提权或跟随链接。"""
    directory = native_io_path(directory)
    if directory.is_symlink():
        raise RuntimeError("只读目录清理不能经过符号链接")
    if directory.is_dir():
        directory.chmod(0o700)
        for path in directory.iterdir():
            if not path.is_symlink() and path.is_file():
                path.chmod(0o600)
