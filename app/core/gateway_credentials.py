"""Gateway 凭据文件的本机访问与故障投影，不依赖 HTTP 鉴权或联邦运行时。"""

from __future__ import annotations

import json
import logging
import os
import secrets
from pathlib import Path
from traceback import format_exception
from typing import Literal

from boxteam_plugin_sdk.request_context import get_current_request_id

from app.core.file_permissions import (
    require_private_file_access,
    restrict_private_path_access,
)
from app.core.path_utils import get_gateway_root

logger = logging.getLogger(__name__)


def get_gateway_local_token() -> str:
    credential_path = get_gateway_root() / "credentials" / "local-token"
    descriptor: int | None = None
    primary_error: BaseException | None = None
    operation: Literal["read", "write"] = "read"
    stage = "open"
    try:
        try:
            file = credential_path.open("r", encoding="utf-8")
        except FileNotFoundError:
            file = None
        if file is not None:
            with file:
                stage = "permissions"
                require_private_file_access(credential_path, descriptor=file.fileno())
                stage = "decode"
                token = file.read().strip()
                stage = "close"
            stage = "validate"
            if not token:
                raise ValueError("Gateway 本地凭据文件为空")
            return token
        operation, stage = "write", "prepare"
        credential_path.parent.mkdir(parents=True, exist_ok=True)
        token = secrets.token_urlsafe(48)
        stage = "create"
        descriptor = os.open(
            credential_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        stage = "open_stream"
        file = os.fdopen(descriptor, "w", encoding="utf-8")
        descriptor = None  # stream 创建成功才转交关闭责任；失败文件留给显式处理。
        with file:
            stage = "permissions"
            restrict_private_path_access(credential_path, descriptor=file.fileno())
            stage = "write"
            file.write(f"{token}\n")
            stage = "close"
        return token
    except (OSError, ValueError, RuntimeError) as error:
        primary_error = credential_file_error(credential_path, "local_token", operation, stage, error)
        raise primary_error from error
    except BaseException as error:
        primary_error = error
        raise
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError as error:
                cleanup_error = credential_file_error(credential_path, "local_token", "write", "close_descriptor", error)
                if primary_error is not None:
                    raise BaseExceptionGroup(
                        "Gateway 本地凭据创建与收尾均失败: artifact=local_token, stage=close_descriptor",
                        [primary_error, cleanup_error],
                    ) from primary_error
                raise cleanup_error from error


def credential_file_error(
    storage_path: Path,
    artifact: Literal["federation_credentials", "gateway_identity", "local_token"],
    operation: Literal["read", "write"],
    stage: str,
    error: OSError | ValueError | TypeError | KeyError | RuntimeError,
) -> Exception:
    action = "读取" if operation == "read" else "写入"
    label = {
        "gateway_identity": "Gateway 身份文件非法",
        "federation_credentials": f"联邦凭据{action}失败",
        "local_token": f"Gateway 本地凭据{action}失败",
    }[artifact]
    if artifact == "local_token" and stage == "validate":
        label = "Gateway 本地凭据文件为空"
    detail = f"{label}: artifact={artifact}, stage={stage}, error={type(error).__name__}"
    if isinstance(error, OSError):
        detail += f", errno={error.errno}, winerror={getattr(error, 'winerror', None)}"
    # 解码与字段校验的原异常可能含凭据正文，只保留在cause，不写入日志。
    try:
        logger.error("%s path=%s request_id=%s", detail, storage_path, get_current_request_id(),
                     exc_info=(type(error), error, error.__traceback__) if isinstance(error, (OSError, RuntimeError)) else None)
    except Exception as sink_error:  # noqa: BLE001 — 次错留在原原因，不能改变认证拒绝或阻断原收尾。
        error.add_note("诊断日志输出失败：\n" + "".join(format_exception(sink_error)))
        detail += f", diagnostic_sink_error={type(sink_error).__name__}"
    projected: Exception
    if isinstance(error, OSError):
        if error.errno is None:
            projected = type(error)(detail)
        else:
            projected = type(error)(error.errno, detail, None, getattr(error, "winerror", None))
    elif isinstance(error, UnicodeDecodeError):
        projected = UnicodeDecodeError(error.encoding, error.object, error.start, error.end, detail)
    elif isinstance(error, UnicodeEncodeError):
        projected = UnicodeEncodeError(error.encoding, error.object, error.start, error.end, detail)
    elif isinstance(error, json.JSONDecodeError):
        projected = json.JSONDecodeError(detail, error.doc, error.pos)
    else:
        projected = type(error)(detail)
    projected.__cause__ = error
    return projected
