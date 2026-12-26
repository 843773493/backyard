"""文件级 durability 原语：目录/文件 fsync 与原子写。

会话创建、child thread 创建、catalog 迁移与子树删除四条链路共享同一套
崩溃安全语义（tempfile + fsync 文件 + os.replace + fsync 目录项），此处
单点承载，避免同一实现散落多处后漂移。
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from time import sleep
from typing import TextIO

from . import _windows
from ._windows import native_io_path

_DARWIN_RENAME_EXCL = 0x00000004
_WINDOWS_REPLACE_RETRY_DELAYS = (0.025, 0.05, 0.1)


def rename_entry_exclusive(source: Path, target: Path) -> None:
    if os.name == "nt":
        _windows.rename_entry_exclusive(native_io_path(source), native_io_path(target))
        return
    if sys.platform == "darwin":
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(
            os.fsencode(source),
            os.fsencode(target),
            _DARWIN_RENAME_EXCL,
        ) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(target))
        return
    if sys.platform != "linux":
        raise RuntimeError("当前平台没有已验证的文件条目无覆盖原子发布能力")
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def fsync_directory(directory: Path) -> None:
    """请求目标文件系统同步目录元数据；不支持时明确抛错。"""
    if os.name == "nt":
        _windows.flush_directory(native_io_path(directory))
        return
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def fsync_file(path: Path) -> None:
    """fsync 已存在文件（durability barrier 组成部分）。"""
    # Windows CRT 的 _commit 需要可写描述符；只读描述符会直接返回 EBADF。
    descriptor = os.open(native_io_path(path), os.O_RDWR if os.name == "nt" else os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write(
    path: Path, payload: bytes | str | Callable[[TextIO], None], *,
    prepare_file: Callable[[Path, int], None] | None = None,
    before_publish: Callable[[], None] | None = None,
    exclusive: bool = False,
    mode: int | None = None,
    sync_file: bool = True,
    sync_directory: bool = True,
    retry_windows_replace: bool = False,
    project_error: Callable[[str, BaseException], BaseException] | None = None,
) -> None:
    """在同目录准备候选并一次发布。调用方选择持久性及原路径的发布规则。"""
    path = native_io_path(path)
    descriptor: int | None = None
    temporary_path: Path | None = None
    errors: list[BaseException] = []
    candidate_readonly = False

    def save_error(stage: str, error: BaseException) -> None:
        if stage == "sync_directory":
            action = "发布" if exclusive else "替换"
            error.add_note(f"文件已{action}，目录同步失败: stage=sync_directory, path={path}")
        if project_error is None and errors:
            errors[0].add_note(f"原子写入收尾失败: stage={stage}, path={temporary_path}, error={error!r}")
        else:
            errors.append(error if project_error is None else project_error(stage, error))

    stage = "prepare"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stage = "create_temp"
        descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary_path = Path(name)
        stage = "open_stream"
        handle = (os.fdopen(descriptor, "w", encoding="utf-8") if not isinstance(payload, bytes)
                  else os.fdopen(descriptor, "wb"))
        descriptor = None
        with handle:
            try:
                stage = "permissions"
                if prepare_file is not None:
                    prepare_file(temporary_path, handle.fileno())
                stage = "write"
                if callable(payload):
                    payload(handle)
                else:
                    handle.write(payload)
                stage = "flush"
                handle.flush()
                if mode is not None:
                    stage = "file_mode"
                    temporary_path.chmod(mode)
                    candidate_readonly = not mode & stat.S_IWRITE
                if sync_file:
                    stage = "fsync"
                    os.fsync(handle.fileno())
            except BaseException as error:  # noqa: BLE001 — 保留原异常，仍须关闭临时文件。
                save_error(stage, error)
            stage = "close"
        if not errors:
            if before_publish is not None:
                stage = "before_publish"
                before_publish()
            if exclusive:
                stage = "publish_exclusive"
                rename_entry_exclusive(temporary_path, path)
            else:
                stage = "replace"
                retries = iter(_WINDOWS_REPLACE_RETRY_DELAYS if retry_windows_replace else ())
                while True:
                    try:
                        temporary_path.replace(path)
                        break
                    except OSError as error:
                        # Windows 短暂拒绝替换时复用已经同步的候选，不重做准备或业务操作。
                        if getattr(error, "winerror", None) not in {5, 32} or (delay := next(retries, None)) is None:
                            raise
                        sleep(delay)
            temporary_path = None
            if sync_directory:
                stage = "sync_directory"
                fsync_directory(path.parent)
    except BaseException as error:  # noqa: BLE001 — 继续收尾并交还首错。
        save_error(stage, error)
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError as error:
                save_error("close_descriptor", error)
        if temporary_path is not None:
            try:
                if candidate_readonly and os.name == "nt":
                    temporary_path.chmod(0o600)
                temporary_path.unlink(missing_ok=True)
            except OSError as error:
                save_error("cleanup", error)
    if len(errors) > 1:
        raise BaseExceptionGroup("原子写入失败，且原发布或清理另有错误", errors) from errors[0]
    if errors:
        raise errors[0]
