from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from errno import EACCES, ENOENT, ENOTDIR
from pathlib import Path
from stat import S_ISREG
from typing import Never
from uuid import UUID, uuid4

from backyard.gateway.v2.service_plugin_pb2 import PluginWorkspacePaths
from google.protobuf.json_format import MessageToJson

from app.core.failures import report_failure
from app.core.filesystem import fsync_directory, native_io_path
from app.core.identifier import create_uuid_hex

WORKSPACE_IDENTITY_FILE_NAME = "workspace-identity.json"
WORKSPACE_IDENTITY_PERMISSION_EXIT_CODE = 10
logger = logging.getLogger(__name__)


class WorkspaceIdentityAccessDenied(RuntimeError):
    """所选工作区或其身份数据的文件系统权限拒绝。"""


def check_workspace_mount_access(workspace_root: Path) -> None:
    """核对新挂载需要的目录条件，不写入工作区。"""
    root = native_io_path(workspace_root)
    if not root.is_dir():
        if root.exists():
            logger.error("工作区根不是目录: %s", workspace_root)
            raise NotADirectoryError(ENOTDIR, "工作区根不是目录")
        logger.error("工作区目录不存在: %s", workspace_root)
        raise FileNotFoundError(ENOENT, "工作区目录不存在")
    if not os.access(root, os.W_OK | os.X_OK):
        logger.error("工作区目录不可写: %s", workspace_root)
        raise PermissionError(EACCES, "工作区目录不可写，无法创建 .bkyd 运行时数据")
    metadata = root / ".bkyd"
    if metadata.is_dir():
        if not os.access(metadata, os.W_OK | os.X_OK):
            logger.error("工作区运行时目录不可写: %s", metadata)
            raise PermissionError(EACCES, "工作区运行时目录不可写，无法保存会话和服务状态")
    elif metadata.exists() or metadata.is_symlink():
        logger.error("工作区运行时目录不是目录: %s", metadata)
        raise NotADirectoryError(ENOTDIR, "工作区运行时目录不是目录")


def _identity_failure(identity_path: Path, stage: str, reason: str, *, error: BaseException) -> str:
    message = f"{reason}: artifact=workspace_identity, stage={stage}"
    error.add_note(f"Workspace 身份位置: {identity_path}")
    return report_failure(error, detail=message)


def _reject_identity(
    identity_path: Path, stage: str, reason: str, error_type: type[RuntimeError | TypeError] = RuntimeError,
) -> Never:
    error = error_type(reason)
    raise error_type(_identity_failure(identity_path, stage, reason, error=error)) from error


@contextmanager
def _identity_access(identity_path: Path, stage: str) -> Iterator[None]:
    try:
        yield
    except OSError as error:
        raise _identity_io_error(identity_path, stage, error) from error


def _identity_io_error(identity_path: Path, stage: str, error: OSError) -> OSError:
    message = _identity_failure(identity_path, stage,
        f"Workspace 后端身份访问失败: error={type(error).__name__}, errno={error.errno}, winerror={getattr(error, 'winerror', None)}",
        error=error)
    return type(error)(error.errno, message, None, getattr(error, "winerror", None))


def workspace_identity_path(workspace_root: Path) -> Path:
    """返回当前工作区后端身份文件的绝对路径。"""

    try:
        with _identity_access(workspace_root, "resolve"):
            return workspace_root.expanduser().resolve() / ".bkyd" / WORKSPACE_IDENTITY_FILE_NAME
    except RuntimeError as error:
        message = _identity_failure(workspace_root, "resolve", "Workspace 后端身份路径解析失败: error=RuntimeError", error=error)
        raise RuntimeError(message) from error


def plugin_workspace_paths(
    workspace_root: Path, *, workspace_id: str, plugin_id: str, instance_id: str,
) -> str:
    """只投影已登记根下的本机位置。身份文件与链接由使用目录的实例在写入前核验。"""
    if not workspace_root.is_absolute() or plugin_id not in {"terminal", "browser"}:
        raise ValueError("工作区插件缺少有效根或私有目录分配")
    metadata = workspace_root / ".bkyd"
    return MessageToJson(PluginWorkspacePaths(
        instance_id=instance_id, workspace_id=validate_workspace_id(workspace_id), plugin_id=plugin_id,
        workspace_root=str(workspace_root), identity_file=str(metadata / WORKSPACE_IDENTITY_FILE_NAME),
        state_dir=str(metadata / f"{plugin_id}-manager"),
    ), preserving_proto_field_name=True)


def validate_workspace_id(workspace_id: str, *, source: Path | None = None) -> str:
    """校验并返回标准 UUID 文本，不接受 Gateway 工作区 ID。"""

    try:
        parsed = UUID(workspace_id)
    except (AttributeError, ValueError) as error:
        failure = error
        message = "Workspace 后端工作区 ID 必须是标准 UUID"
    else:
        normalized = str(parsed)
        if normalized == workspace_id:
            return normalized
        failure = ValueError("Workspace 身份非规范文本")
        message = "Workspace 后端工作区 ID 必须使用标准 UUID 文本"
    failure.add_note(f"Workspace 身份格式拒绝: source={source} value={workspace_id!r}")
    raise RuntimeError(report_failure(failure, detail=message)) from failure


def _read_workspace_id(identity_path: Path) -> str:
    try:
        with _identity_access(identity_path, "read"):
            payload = json.loads(native_io_path(identity_path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise RuntimeError(_identity_failure(identity_path, "decode",
            f"Workspace 后端身份文件不是有效 JSON: line={error.lineno}, column={error.colno}", error=error)) from error
    except UnicodeDecodeError as error:
        message = _identity_failure(identity_path, "decode", "Workspace 后端身份文件不是有效 UTF-8", error=error)
        raise UnicodeDecodeError(error.encoding, error.object, error.start, error.end, message) from error
    if not isinstance(payload, dict):
        _reject_identity(identity_path, "validate", "Workspace 后端身份文件必须是 JSON object", TypeError)
    workspace_id = payload.get("workspace_id")
    if not isinstance(workspace_id, str):
        _reject_identity(identity_path, "validate", "Workspace 后端身份文件缺少 workspace_id", TypeError)
    return validate_workspace_id(workspace_id, source=identity_path)


def read_workspace_id(workspace_root: Path) -> str:
    """只读既有目标身份；资源解析不能顺带创建工作区。"""
    return _read_workspace_id(workspace_identity_path(workspace_root))


def _create_workspace_id(identity_path: Path, workspace_id: str | None = None) -> str:
    workspace_id = validate_workspace_id(workspace_id) if workspace_id else str(UUID(create_uuid_hex(namespace="workspace")))
    temporary_path = native_io_path(identity_path.with_name(f".{identity_path.name}.{uuid4().hex}.tmp"))
    try:
        descriptor = os.open(
            temporary_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
    except OSError as error:
        raise _identity_io_error(identity_path, "create", error) from error

    primary_error: BaseException | None = None
    try:
        with _identity_access(identity_path, "flush"):
            file = os.fdopen(descriptor, "w", encoding="utf-8")
            descriptor = None  # stream创建成功才交付关闭责任，失败仍由本次创建负责。
            with file:
                json.dump({"workspace_id": workspace_id}, file, ensure_ascii=False, indent=2)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
        # 同目录硬链接只发布完整正文，且绝不覆盖并发创建者的 UUID。
        try:
            os.link(temporary_path, native_io_path(identity_path))
        except FileExistsError:
            return _read_workspace_id(identity_path)
        except OSError as error:
            raise _identity_io_error(identity_path, "publish", error) from error
        with _identity_access(identity_path, "sync_directory"):
            fsync_directory(native_io_path(identity_path.parent))
        return workspace_id
    except BaseException as error:
        primary_error = error
        raise
    finally:
        cleanup_errors: list[BaseException] = []
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError as error:
                cleanup_error = _identity_io_error(identity_path, "close_descriptor", error)
                cleanup_error.__cause__ = error
                cleanup_errors.append(cleanup_error)
        try:
            temporary_path.unlink()
        except OSError as error:
            cleanup_error = _identity_io_error(identity_path, "remove_candidate", error)
            cleanup_error.__cause__ = error
            cleanup_errors.append(cleanup_error)
        if cleanup_errors:
            if primary_error is not None:
                cleanup_errors.insert(0, primary_error)
            if len(cleanup_errors) == 1:
                raise cleanup_errors[0]
            raise BaseExceptionGroup(
                "Workspace 身份创建与收尾均失败: artifact=workspace_identity",
                cleanup_errors,
            ) from primary_error


def _read_existing_workspace_id(identity_path: Path) -> str | None:
    with _identity_access(identity_path, "stat"):
        try:
            identity_stat = native_io_path(identity_path).stat()
        except FileNotFoundError:
            return None
    if not S_ISREG(identity_stat.st_mode):
        _reject_identity(identity_path, "validate", "Workspace 后端身份路径不是文件")
    return _read_workspace_id(identity_path)


def load_or_create_workspace_id(workspace_root: Path) -> str:
    """为工作区创建一次后端 UUID，并在后续启动中复用它。"""

    identity_path = workspace_identity_path(workspace_root)
    with _identity_access(identity_path, "directory"):
        native_io_path(identity_path.parent).mkdir(parents=True, exist_ok=True)
    existing_id = _read_existing_workspace_id(identity_path)
    return existing_id if existing_id is not None else _create_workspace_id(identity_path)


def bind_workspace_id(workspace_root: Path, workspace_id: str) -> str:
    """校验并绑定挂载契约中的 UUID；仅缺少身份文件时按显式 ID 初始化。"""

    expected_id = validate_workspace_id(workspace_id)
    identity_path = workspace_identity_path(workspace_root)
    with _identity_access(identity_path, "directory"):
        native_io_path(identity_path.parent).mkdir(parents=True, exist_ok=True)
    existing_id = _read_existing_workspace_id(identity_path)
    if existing_id is not None:
        actual_id = existing_id
        if actual_id != expected_id:
            _reject_identity(identity_path, "bind",
                f"挂载工作区 UUID 与工作区身份文件不一致: expected={expected_id}, actual={actual_id}")
        return actual_id
    actual_id = _create_workspace_id(identity_path, expected_id)
    if actual_id != expected_id:
        _reject_identity(identity_path, "bind",
            f"并发初始化得到的 Workspace 后端 UUID 与 mount 契约不一致: expected={expected_id}, actual={actual_id}")
    return actual_id


def _absolute_workspace_root(value: str) -> Path:
    workspace_root = Path(value)
    if not workspace_root.is_absolute():
        raise argparse.ArgumentTypeError(
            f"--workspace-root 必须是绝对路径: {value!r}"
        )
    return workspace_root


def _workspace_roots_from_stdin() -> tuple[Path, ...]:
    values = json.load(sys.stdin)
    if (
        not isinstance(values, list)
        or not values
        or not all(isinstance(value, str) for value in values)
    ):
        raise TypeError("Workspace 根目录标准输入必须是非空字符串数组")
    return tuple(_absolute_workspace_root(value) for value in values)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="读取或初始化显式 Workspace 的后端 UUID。"
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="只读取既有身份；缺失时直接失败，不初始化目录或 UUID",
    )
    parser.add_argument("--allow-missing", action="store_true", help="只读查询时用空行表示身份尚未初始化")
    parser.add_argument("--check-mount-access", action="store_true", help="先核对新挂载所需目录的访问条件")
    root_options = parser.add_mutually_exclusive_group(required=True)
    root_options.add_argument(
        "--workspace-root",
        action="append",
        type=_absolute_workspace_root,
        help="Workspace 根目录绝对路径；可重复传入以按序读取多个工作区",
    )
    root_options.add_argument(
        "--workspace-roots-stdin",
        action="store_true",
        help="从标准输入读取 Workspace 根目录 JSON 数组",
    )
    args = parser.parse_args(argv)
    if args.allow_missing and not args.read_only:
        parser.error("--allow-missing 只能用于 --read-only")
    workspace_roots = (
        tuple(args.workspace_root)
        if args.workspace_root is not None
        else _workspace_roots_from_stdin()
    )
    identity_reader = (
        read_workspace_id if args.read_only else load_or_create_workspace_id
    )
    if args.check_mount_access:
        for root in workspace_roots:
            check_workspace_mount_access(root)
    if args.allow_missing:
        print("\n".join(_read_existing_workspace_id(workspace_identity_path(root)) or "" for root in workspace_roots))
    else:
        print("\n".join(identity_reader(root) for root in workspace_roots))
    return 0


if __name__ == "__main__":
    try:
        exit_code = main()
    except PermissionError as error:
        report_failure(error, detail="Workspace 身份命令遇到文件系统权限拒绝", diagnostic_logger=logger)
        exit_code = WORKSPACE_IDENTITY_PERMISSION_EXIT_CODE
    raise SystemExit(exit_code)
