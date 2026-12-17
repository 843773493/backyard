"""公共文件系统的 Windows 句柄、同步和私有 ACL 边界。"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import BinaryIO

_INVALID_COMPONENT_CHARACTERS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_DEVICE_NAME = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])")


def validate_portable_path_component(name: str) -> None:
    """校验产品新生成的单个文件名或目录名，使其也能在 Windows 使用。"""
    if (
        not name
        or name.endswith((".", " "))
        or _INVALID_COMPONENT_CHARACTERS.search(name)
        or _RESERVED_DEVICE_NAME.fullmatch(name.partition(".")[0].rstrip(" ").upper())
    ):
        raise ValueError(f"文件名或目录名不符合跨平台命名约定: {name!r}")


def native_io_path(path: Path) -> Path:
    """只在原生 I/O 边界扩展 Windows 路径，不用于逻辑归属或 URI。"""
    if os.name != "nt":
        return path
    value = os.path.abspath(path)
    if value.startswith("\\\\?\\"):
        return Path(value)
    return Path("\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value)


@contextmanager
def _native_errors(path: Path | None = None) -> Iterator[None]:
    """保持公共文件系统的 OSError 子类和 Windows 错误码合同。"""
    import pywintypes

    try:
        yield
    except pywintypes.error as error:
        raise OSError(error.winerror, error.strerror, str(path) if path is not None else None, error.winerror) from error


def logical_drive_roots() -> list[Path]:
    import win32api

    with _native_errors():
        return [Path(root) for root in win32api.GetLogicalDriveStrings().split("\x00") if root]


def flush_directory(directory: Path) -> None:
    import win32con
    import win32file

    with _native_errors(directory):
        handle = win32file.CreateFile(
            str(directory),
            win32con.GENERIC_WRITE,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
            None,
            win32con.OPEN_EXISTING,
            win32con.FILE_FLAG_BACKUP_SEMANTICS,
            None,
        )
        try:
            win32file.FlushFileBuffers(int(handle))
        finally:
            handle.Close()


def rename_entry_exclusive(source: Path, target: Path) -> None:
    import win32file

    with _native_errors(target):
        # 仅同步发布，不允许覆盖或跨卷 copy/delete。
        win32file.MoveFileEx(str(source), str(target), win32file.MOVEFILE_WRITE_THROUGH)


def entry_name(path: Path) -> str:
    """取原逻辑目录项拼写；不解析链接或按文件 ID 合并入口。"""
    import win32file

    # 先让真实 I/O 核验目录自身的大小写规则；FindFilesW 的匹配不能代替存在性检查。
    path.lstat()
    with _native_errors(path):
        entries = win32file.FindFilesW(str(path))
    exact = [entry[8] for entry in entries if entry[8] == path.name]
    if exact:
        return exact[0]
    if len(entries) != 1:
        raise OSError(f"文件目录项的规范拼写不唯一: {path}")
    return entries[0][8]


@cache
def _private_acl_principals() -> frozenset[str]:
    import win32api
    import win32con
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user_sid, _attributes = win32security.GetTokenInformation(token, win32security.TokenUser)
    finally:
        token.Close()
    # 提权令牌可能默认以 Administrators 为文件所有者，登录用户仍需直接授权。
    return frozenset((win32security.ConvertSidToStringSid(user_sid), "S-1-5-18", "S-1-5-32-544"))


def open_file_for_security_read(path: Path) -> BinaryIO:
    """读取权限与 READ_CONTROL 同时授予实际文件句柄，允许原路径被替换。"""
    import win32con

    descriptor = _open_file_descriptor(
        path, win32con.GENERIC_READ, os.O_RDONLY, share_delete=True,
    )
    try:
        return open(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


def open_existing_append_for_security(path: Path) -> int:
    import win32con

    return _open_file_descriptor(path, win32con.GENERIC_WRITE, os.O_WRONLY | os.O_APPEND)


def _open_file_descriptor(path: Path, access: int, flags: int, *, share_delete: bool = False) -> int:
    import msvcrt

    import win32con
    import win32file

    sharing = win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE
    if share_delete:
        sharing |= win32con.FILE_SHARE_DELETE
    with _native_errors(path):
        handle = win32file.CreateFile(
            str(path), access | win32con.READ_CONTROL, sharing,
            None, win32con.OPEN_EXISTING, win32con.FILE_ATTRIBUTE_NORMAL, None,
        )
    try:
        descriptor = msvcrt.open_osfhandle(int(handle), flags | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        handle.Close()
        raise
    else:
        handle.Detach()
        return descriptor


def file_has_open_handles(path: Path) -> bool:
    """以 Windows 独占打开确认其他进程（含继承句柄的子进程）是否仍持有文件。"""
    import win32file

    try:
        with _native_errors(path):
            handle = win32file.CreateFile(str(native_io_path(path)), win32file.GENERIC_WRITE, 0, None,
                                          win32file.OPEN_EXISTING, 0, None)
            handle.Close()
            return False
    except OSError as error:
        if getattr(error, "winerror", None) == 32:  # ERROR_SHARING_VIOLATION
            return True
        raise


def private_acl_is_current(path: Path, *, is_directory: bool, descriptor: int | None = None) -> bool:
    import win32security

    info = win32security.DACL_SECURITY_INFORMATION | win32security.OWNER_SECURITY_INFORMATION
    with _native_errors(path):
        if descriptor is None:
            security = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT, info)
        else:
            import msvcrt

            security = win32security.GetSecurityInfo(
                msvcrt.get_osfhandle(descriptor), win32security.SE_FILE_OBJECT, info,
            )
        return _private_security_descriptor(security, is_directory=is_directory)


def _private_security_descriptor(security, *, is_directory: bool) -> bool:
    import ntsecuritycon
    import win32con
    import win32security

    principals = _private_acl_principals()
    owner = security.GetSecurityDescriptorOwner()
    owner_sid = win32security.ConvertSidToStringSid(owner) if owner is not None else None
    acl = security.GetSecurityDescriptorDacl()
    if acl is None or owner_sid not in principals:
        return False
    inherited_masks: dict[str, int] = {}
    inheritance = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE
    for index in range(acl.GetAceCount()):
        (kind, flags), mask, sid = acl.GetAce(index)
        if kind != win32security.ACCESS_ALLOWED_ACE_TYPE:
            return False
        principal = win32security.ConvertSidToStringSid(sid)
        if principal == "S-1-3-4" and not is_directory:
            principal = owner_sid
        if principal not in principals:
            return False
        if is_directory and flags & (inheritance | win32con.INHERIT_ONLY_ACE | win32con.NO_PROPAGATE_INHERIT_ACE) == inheritance:
            inherited_masks[principal] = inherited_masks.get(principal, 0) | mask
    # 独立文件已由实际句柄证实能够打开。目录还要保证未来新文件的实际继承。
    return not is_directory or all(
        inherited_masks.get(principal, 0) & ntsecuritycon.FILE_ALL_ACCESS == ntsecuritycon.FILE_ALL_ACCESS
        for principal in principals
    )


def set_private_acl(path: Path, *, is_directory: bool) -> None:
    import ntsecuritycon
    import win32con
    import win32security

    inheritance = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE if is_directory else 0
    with _native_errors(path):
        acl = win32security.ACL()
        for value in sorted(_private_acl_principals()):
            acl.AddAccessAllowedAceEx(
                win32security.ACL_REVISION, inheritance, ntsecuritycon.FILE_ALL_ACCESS,
                win32security.ConvertStringSidToSid(value),
            )
        win32security.SetNamedSecurityInfo(
            str(path), win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            None, None, acl, None,
        )
