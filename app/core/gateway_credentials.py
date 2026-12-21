"""Gateway 凭据文件的本机访问与故障投影，不依赖 HTTP 鉴权或联邦运行时。"""

from __future__ import annotations

import json
import logging
import secrets
from pathlib import Path
from traceback import format_exception
from typing import Literal

from backyard_plugin_sdk.request_context import get_current_request_id

from app.core.filesystem import atomic_write_private, open_private_file
from app.core.path_utils import get_gateway_root

logger = logging.getLogger(__name__)


def get_gateway_local_token() -> str:
    credential_path = get_gateway_root() / "credentials" / "local-token"

    def read_error(stage: str, error: OSError) -> BaseException:
        return credential_file_error(credential_path, "local_token", "read", stage, error)

    stream = open_private_file(credential_path, missing_ok=True, project_error=read_error)
    if stream is None:
        token = secrets.token_urlsafe(48)

        def write_error(stage: str, error: BaseException) -> BaseException:
            if stage == "publish_exclusive" and isinstance(error, FileExistsError):
                return error
            if isinstance(error, (OSError, ValueError, RuntimeError)):
                return credential_file_error(credential_path, "local_token", "write", stage, error)
            return error

        try:
            atomic_write_private(credential_path, f"{token}\n", exclusive=True,
                                 sync_directory=False, project_error=write_error)
        except FileExistsError:
            stream = open_private_file(credential_path, project_error=read_error)
        else:
            return token

    stage = "decode"
    try:
        with stream:
            token = stream.read().decode("utf-8").strip()
            stage = "close"
        stage = "validate"
        if not token:
            raise ValueError("Gateway 本地凭据文件为空")
        return token
    except (OSError, ValueError, RuntimeError) as error:
        raise credential_file_error(credential_path, "local_token", "read", stage, error) from error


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
