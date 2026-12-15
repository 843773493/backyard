"""Windows 子进程启动前的原生路径转换。"""

from __future__ import annotations

import errno
import os
from pathlib import Path


def process_working_directory(directory: str | Path | None) -> str | None:
    """CreateProcess 的 cwd 仍受 MAX_PATH 限制；短名只改变同一目录的原生表示。"""
    if directory is None:
        return None
    value = os.path.abspath(directory)
    # cwd 的末尾分隔符和 NUL 各占一个 UTF-16 单元，原目录最多为 258 单元。
    if len(value.encode("utf-16-le")) < 518:
        return value
    return _native_short_path(value, "Windows 进程工作目录超出 MAX_PATH，且没有可用的短路径", max_path_units=259)


def native_process_path(path: str | Path) -> str:
    """将现存路径交给进程时使用其 Windows 短名，避免后续 DLL/模块名越过 MAX_PATH。"""
    return _native_short_path(path, "Windows 进程路径超出 MAX_PATH，且没有可用的短路径")


def _native_short_path(path: str | Path, error_message: str, *, max_path_units: int = 260) -> str:
    value = os.path.abspath(path)
    import pywintypes
    import win32api

    try:
        shortened = win32api.GetShortPathName(value)
    except pywintypes.error as error:
        raise OSError(error.winerror, error.strerror, value, error.winerror) from error
    if len(shortened.encode("utf-16-le")) >= max_path_units * 2:
        raise OSError(errno.ENAMETOOLONG, error_message, value)
    return shortened
