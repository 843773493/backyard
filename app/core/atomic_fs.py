"""文件级 durability 原语：目录/文件 fsync 与原子写。

会话创建、child thread 创建、catalog 迁移与子树删除四条链路共享同一套
崩溃安全语义（tempfile + fsync 文件 + os.replace + fsync 目录项），此处
单点承载，避免同一实现散落多处后漂移。
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from pathlib import Path

from app.runtime import windows_fs

__all__ = ["atomic_write_bytes", "atomic_write_text", "fsync_directory", "fsync_file", "native_io_path"]


def native_io_path(path: Path) -> Path:
    """只在原生 I/O 边界扩展 Windows 路径，不用于逻辑归属或 URI。"""
    if os.name != "nt":
        return path
    value = os.path.abspath(path)
    if value.startswith("\\\\?\\"):
        return Path(value)
    return Path("\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value)


def fsync_directory(directory: Path) -> None:
    """请求目标文件系统同步目录元数据；不支持时明确抛错。"""
    if os.name == "nt":
        windows_fs.flush_directory(native_io_path(directory))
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


def atomic_write_bytes(
    path: Path, payload: bytes, *, prepare_file: Callable[[Path, int], None] | None = None,
) -> None:
    """原子发布完整的二进制文件，同步文件与目录项。"""
    _publish_file(path, payload, prepare_file=prepare_file, sync_directory=True, project_error=None)


def atomic_write_text(
    path: Path, text: str, *,
    prepare_file: Callable[[Path, int], None],
    sync_directory: bool,
    project_error: Callable[[str, BaseException], BaseException] | None = None,
) -> None:
    """原子发布完整的 UTF-8 控制文件，由调用方指定文件权限与目录同步要求。"""
    _publish_file(
        path, text, prepare_file=prepare_file, sync_directory=sync_directory, project_error=project_error,
    )


def _publish_file(
    path: Path, payload: bytes | str, *,
    prepare_file: Callable[[Path, int], None] | None,
    sync_directory: bool,
    project_error: Callable[[str, BaseException], BaseException] | None,
) -> None:
    path = native_io_path(path)
    descriptor: int | None = None
    temporary_path: Path | None = None
    errors: list[BaseException] = []

    def save_error(stage: str, error: BaseException) -> None:
        if stage == "sync_directory":
            error.add_note(f"文件已替换，目录同步失败: stage=sync_directory, path={path}")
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
        handle = (os.fdopen(descriptor, "w", encoding="utf-8") if isinstance(payload, str)
                  else os.fdopen(descriptor, "wb"))
        descriptor = None
        with handle:
            try:
                stage = "permissions"
                if prepare_file is not None:
                    prepare_file(temporary_path, handle.fileno())
                stage = "write"
                handle.write(payload)
                stage = "flush"
                handle.flush()
                stage = "fsync"
                os.fsync(handle.fileno())
            except BaseException as error:  # noqa: BLE001 — 保留原异常，仍须关闭临时文件。
                save_error(stage, error)
            stage = "close"
        if not errors:
            stage = "replace"
            os.replace(temporary_path, path)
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
                temporary_path.unlink(missing_ok=True)
            except OSError as error:
                save_error("cleanup", error)
    if len(errors) > 1:
        raise BaseExceptionGroup("原子写入失败，且原发布或清理另有错误", errors)
    if errors:
        raise errors[0]
