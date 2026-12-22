from __future__ import annotations

import base64
import json
import os
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any

import httpx

from app.core.failures import failure_detail, mark_provider_failure, mark_public_failure
from app.core.filesystem import (
    atomic_write_private,
    open_private_file,
    restrict_private_path_access,
)
from app.core.path_utils import get_backyard_home
from app.runtime.network_proxy import ProxyRoutes

CHATGPT_TOKEN_DIR_ENV = "CHATGPT_TOKEN_DIR"
CHATGPT_AUTH_FILE_ENV = "CHATGPT_AUTH_FILE"
DEFAULT_CHATGPT_AUTH_FILE = "auth.json"
CHATGPT_OAUTH_TYPE = "oauth"
CHATGPT_OAUTH_METHOD = "chatgpt"
TOKEN_EXPIRY_SKEW_SECONDS = 60
_auth_refresh_lock = Lock()


def is_chatgpt_oauth_provider(provider: Mapping[str, object]) -> bool:
    """判断 provider 是否显式选择 ChatGPT OAuth。"""
    auth = provider.get("auth")
    return (
        isinstance(auth, Mapping)
        and auth.get("type") == CHATGPT_OAUTH_TYPE
        and auth.get("method") == CHATGPT_OAUTH_METHOD
    )


@dataclass(frozen=True, slots=True)
class ChatGPTAuthFiles:
    source: Path
    installed: Path
    explicit: bool = False


def resolve_chatgpt_auth_files(provider: Mapping[str, object]) -> ChatGPTAuthFiles:
    """冻结一次选中的来源和对应凭据副本，不写文件或变更进程环境。"""
    auth = provider.get("auth")
    if isinstance(auth, Mapping) and "codex_home" in auth:
        configured = auth["codex_home"]
        if not isinstance(configured, str) or "\0" in configured:
            raise mark_public_failure(ValueError("auth.codex_home 必须是本机绝对路径或 ~/ 路径"))
        directory = Path(configured)
        if directory.parts[:1] == ("~",) and configured != "~":
            directory = directory.expanduser()
        if not directory.is_absolute():
            raise mark_public_failure(ValueError("auth.codex_home 必须是本机绝对路径或 ~/ 路径"))
        source = (directory / "auth.json").resolve()
        # 同一规范来源共用一份轮换凭据，不同来源各自保存。
        source_key = sha256(os.fsencode(os.path.normcase(str(source)))).hexdigest()
        installed = get_backyard_home() / "auth" / "chatgpt" / "codex" / source_key / "auth.json"
        return ChatGPTAuthFiles(source, installed, explicit=True)

    source = (Path(os.environ.get("CODEX_HOME", "").strip() or "~/.codex").expanduser() / "auth.json").resolve()
    configured_token_dir = os.environ.get(CHATGPT_TOKEN_DIR_ENV)
    token_dir = Path(configured_token_dir).expanduser() if configured_token_dir else get_backyard_home() / "auth" / "chatgpt"
    filename = os.environ.get(CHATGPT_AUTH_FILE_ENV, DEFAULT_CHATGPT_AUTH_FILE)
    return ChatGPTAuthFiles(source, (token_dir / filename).expanduser().resolve())


def _install_chatgpt_auth(files: ChatGPTAuthFiles) -> bool:
    """调用方持认证锁，已存在的副本优先于导入。"""
    if files.installed.is_file():
        return True
    if not files.source.is_file():
        return False
    _publish_auth_record(files.installed, _build_litellm_auth_record(files.source), replace_existing=False)
    return True


@dataclass(frozen=True, slots=True)
class ChatGPTCredential:
    access_token: str = field(repr=False)
    account_id: str | None


@dataclass(frozen=True, slots=True)
class ChatGPTAccountBinding:
    """供模型封存、冷却和发送共用的账号绑定，只保留非秘密身份。"""

    files: ChatGPTAuthFiles
    account_id: str

    def read_for_send(self, *, routes: ProxyRoutes) -> ChatGPTCredential:
        credential = prepare_chatgpt_oauth(self.files, routes=routes)
        if credential.account_id != self.account_id:
            raise mark_public_failure(RuntimeError("ChatGPT OAuth 账号已切换，本次已封存的模型请求未发送"))
        return credential


def bind_chatgpt_account(files: ChatGPTAuthFiles, *, routes: ProxyRoutes) -> ChatGPTAccountBinding:
    account_id = prepare_chatgpt_oauth(files, routes=routes).account_id
    if account_id is None:
        raise mark_public_failure(RuntimeError("ChatGPT OAuth 凭据缺少可确认的账号身份"))
    return ChatGPTAccountBinding(files, account_id)


def ensure_chatgpt_oauth_ready(files: ChatGPTAuthFiles) -> str | None:
    """本地预检可采用有效 Codex 凭据，网络刷新和登录留给各自入口。"""
    return prepare_chatgpt_oauth(files, routes=None).account_id


def read_ready_chatgpt_account(files: ChatGPTAuthFiles) -> str | None:
    """只读已安装且尚未过期的认证记录，供队首判定冷却。"""
    if not files.installed.is_file():
        return None
    auth_data = _read_auth_record(files.installed)
    return None if _expires_soon(auth_data) else _account_id(auth_data)


def installed_chatgpt_account(files: ChatGPTAuthFiles) -> str | None:
    """Thread 运行代只按账号变化失效，令牌续期由发送入口处理。"""
    if not files.installed.is_file():
        with _auth_refresh_lock:
            if not _install_chatgpt_auth(files):
                return None
    return _account_id(_read_auth_record(files.installed))


def prepare_chatgpt_oauth(files: ChatGPTAuthFiles, *, routes: ProxyRoutes | None) -> ChatGPTCredential:
    """正式调用沿 Provider 路由刷新，纯本地预检只使用文件凭据。"""
    # 同一凭据文件中的 refresh token 会轮换；先重读再刷新，避免并发消费旧 token。
    with _auth_refresh_lock:
        return _ready_chatgpt_credential(files, routes=routes)


def _ready_chatgpt_credential(files: ChatGPTAuthFiles, *, routes: ProxyRoutes | None) -> ChatGPTCredential:
    if not _install_chatgpt_auth(files):
        message = (
            "auth.codex_home 指定的 Codex OAuth 凭据不存在。请在该 Codex Home 完成 codex login。"
            if files.explicit
            else "ChatGPT OAuth 凭据不存在。请先执行 codex login，再重试请求。"
        )
        raise mark_public_failure(RuntimeError(message))

    auth_data = _read_auth_record(files.installed)
    if _expires_soon(auth_data):
        source_record = _build_litellm_auth_record(files.source) if files.source.is_file() else None
        if source_record is not None and not _expires_soon(source_record):
            auth_data = source_record
        elif routes is not None and isinstance(auth_data.get("refresh_token"), str) and auth_data["refresh_token"]:
            auth_data = _refresh_chatgpt_tokens(auth_data, routes=routes)
        else:
            login = (
                "请在 auth.codex_home 指定的 Codex Home 执行 codex login。"
                if files.explicit else "请先执行 codex login，再重试请求。"
            )
            raise mark_public_failure(RuntimeError("ChatGPT OAuth 凭据已过期，且未找到有效的 Codex 凭据。" + login))
        _publish_auth_record(files.installed, auth_data, replace_existing=True)
    return ChatGPTCredential(access_token=auth_data["access_token"], account_id=_account_id(auth_data))


def _read_auth_record(auth_file: Path) -> dict[str, Any]:
    with (
        _auth_file_access(auth_file, artifact="chatgpt_auth", stage="read"),
        open_private_file(auth_file) as stream,
    ):
        auth_data = json.loads(stream.read().decode("utf-8"))
    if not isinstance(auth_data, dict):
        raise TypeError("ChatGPT OAuth 凭据必须为 JSON 对象")
    access_token = auth_data.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        reason = "ChatGPT OAuth 凭据缺少 access_token"
        error = ValueError(reason)
        error.add_note(f"OAuth 凭据位置: {auth_file}")
        raise ValueError(failure_detail(
            error, stage="validate", label=f"{reason}。artifact=chatgpt_auth",
        )) from error
    return auth_data


def _expires_soon(auth_data: Mapping[str, Any]) -> bool:
    expires_at = auth_data.get("expires_at")
    if not isinstance(expires_at, int):
        expires_at = _jwt_exp(auth_data["access_token"])
    return time.time() >= expires_at - TOKEN_EXPIRY_SKEW_SECONDS


def _account_id(auth_data: Mapping[str, Any]) -> str | None:
    account_id = auth_data.get("account_id")
    return account_id if isinstance(account_id, str) and account_id else None


def _refresh_chatgpt_tokens(auth_data: Mapping[str, Any], *, routes: ProxyRoutes) -> dict[str, Any]:
    from app.runtime.model_stream import is_model_stream_replay

    if is_model_stream_replay():
        raise RuntimeError("模型回放禁止刷新已过期的 ChatGPT OAuth 凭据；请先在真实模式更新凭据")
    # 只复用 SDK 的认证协议常量；不借用其进程级 HTTP client 或 authenticator 缓存。
    from app.runtime.litellm_runtime import load_litellm

    load_litellm()
    from litellm.llms.chatgpt.common_utils import (
        CHATGPT_CLIENT_ID,
        CHATGPT_OAUTH_TOKEN_URL,
    )

    verify = httpx.create_ssl_context(trust_env=True)
    try:
        with httpx.Client(verify=verify, trust_env=False, mounts=routes.sync_mounts(verify=verify), timeout=30) as client:
            response = client.post(CHATGPT_OAUTH_TOKEN_URL, json={
                "client_id": CHATGPT_CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": auth_data["refresh_token"],
                "scope": "openid profile email",
            })
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError) as error:
        proxy_secrets = tuple(part.decode() for _pattern, proxy in routes.routes if proxy is not None and proxy.raw_auth
                              for part in proxy.raw_auth)
        mark_provider_failure(error, secrets=(auth_data["refresh_token"], auth_data["access_token"], *proxy_secrets))
        raise
    required = ("access_token", "id_token")
    if not isinstance(data, dict) or any(not isinstance(data.get(key), str) or not data[key] for key in required):
        raise ValueError("ChatGPT OAuth 刷新响应缺少 access_token 或 id_token")
    access_token = data["access_token"]
    return {
        "access_token": access_token,
        "refresh_token": data.get("refresh_token") or auth_data["refresh_token"],
        "id_token": data["id_token"],
        "expires_at": _jwt_exp(access_token),
        "account_id": _jwt_account_id(data["id_token"]) or _jwt_account_id(access_token) or auth_data.get("account_id"),
    }


def ensure_litellm_chatgpt_model_capabilities(model: str) -> bool:
    """在 LiteLLM 尚未识别 GPT-5.6 时临时登记 Responses 能力。"""
    normalized_model = model.removeprefix("chatgpt/")
    if not normalized_model.startswith("gpt-5.6-"):
        return False

    from app.runtime.litellm_runtime import litellm

    if litellm.utils.supports_native_streaming(
        model=normalized_model,
        custom_llm_provider="chatgpt",
    ):
        return False

    # TODO: LiteLLM 原生模型目录识别 GPT-5.6 ChatGPT streaming 后删除此兼容注册。
    litellm.register_model(
        {
            f"chatgpt/{normalized_model}": {
                "litellm_provider": "chatgpt",
                "mode": "responses",
                "supported_endpoints": ["/v1/responses"],
                "supports_function_calling": True,
                "supports_parallel_function_calling": True,
                "supports_reasoning": True,
                "supports_response_schema": True,
                "supports_vision": True,
                "supports_native_streaming": True,
            }
        }
    )
    return True


@contextmanager
def _auth_file_access(source: Path, *, artifact: str, stage: str) -> Iterator[None]:
    """同一凭据链路保留原生错误事实，位置与完整原因仅留诊断。"""
    try:
        yield
    except (OSError, RuntimeError) as error:
        raise _auth_file_error(source, artifact, stage, error) from error


def _auth_file_error(source: Path, artifact: str, stage: str, error: OSError | RuntimeError) -> Exception:
    error.add_note(f"OAuth 凭据位置: {source}")
    detail = failure_detail(
        error, stage=stage, label=f"OAuth 凭据访问失败: artifact={artifact}", include_reason=False,
    )
    projected = (type(error)(error.errno, detail, None, getattr(error, "winerror", None))
                 if isinstance(error, OSError) else RuntimeError(detail))
    projected.__cause__ = error
    return mark_public_failure(projected)


def _build_litellm_auth_record(source: Path) -> dict[str, Any]:
    with _auth_file_access(source, artifact="codex_auth", stage="read"):
        source_text = source.read_text(encoding="utf-8")
    source_data = json.loads(source_text)
    tokens = source_data.get("tokens")
    if not isinstance(tokens, dict):
        reason = "Codex 认证文件缺少 tokens 对象"
        error = TypeError(reason)
        error.add_note(f"OAuth 凭据位置: {source}")
        raise TypeError(failure_detail(
            error, stage="validate", label=f"{reason}: artifact=codex_auth",
        )) from error

    required = ("access_token", "refresh_token", "id_token")
    missing = [
        key
        for key in required
        if not isinstance(tokens.get(key), str) or not tokens[key]
    ]
    if missing:
        raise ValueError(
            f"Codex 认证文件缺少 LiteLLM 所需字段: {', '.join(missing)}"
        )

    record = {
        "access_token": tokens["access_token"],
        "refresh_token": tokens["refresh_token"],
        "id_token": tokens["id_token"],
        "expires_at": _jwt_exp(tokens["access_token"]),
    }
    account_id = tokens.get("account_id")
    if not isinstance(account_id, str) or not account_id:
        account_id = _jwt_account_id(tokens["id_token"])
        if account_id is None:
            account_id = _jwt_account_id(tokens["access_token"])
    if account_id is not None:
        record["account_id"] = account_id
    return record


def _publish_auth_record(target: Path, record: dict[str, Any], *, replace_existing: bool) -> None:
    with _auth_file_access(target, artifact="chatgpt_auth", stage="prepare"):
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _auth_file_access(target, artifact="chatgpt_auth", stage="permissions"):
        restrict_private_path_access(target.parent, is_directory=True)

    def project_error(stage: str, error: BaseException) -> BaseException:
        if stage == "publish_exclusive" and isinstance(error, FileExistsError):
            return error
        if not isinstance(error, (OSError, RuntimeError)):
            return error
        return _auth_file_error(target, "chatgpt_auth", stage, error)

    try:
        atomic_write_private(
            target, json.dumps(record, ensure_ascii=False) + "\n",
            inherit=True, exclusive=not replace_existing, sync_directory=False, project_error=project_error,
        )
    except FileExistsError:
        if replace_existing:
            raise
        # 保持并发赢家；此处不使用未赢得发布的候选。
        _read_auth_record(target)


def _jwt_exp(token: str) -> int:
    claims = _jwt_claims(token)
    expires_at = claims.get("exp")
    if not isinstance(expires_at, int):
        raise TypeError("Codex access token JWT 缺少整数 exp")
    return expires_at


def _jwt_account_id(token: str) -> str | None:
    try:
        claims = _jwt_claims(token)
    except (TypeError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    auth_claims = claims.get("https://api.openai.com/auth")
    if not isinstance(auth_claims, dict):
        return None
    account_id = auth_claims.get("chatgpt_account_id")
    return account_id if isinstance(account_id, str) and account_id else None


def _jwt_claims(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) < 2:
        raise ValueError("Codex token 不是有效的 JWT")
    encoded = parts[1] + "=" * (-len(parts[1]) % 4)
    claims = json.loads(base64.urlsafe_b64decode(encoded))
    if not isinstance(claims, dict):
        raise TypeError("Codex token JWT payload 必须是对象")
    return claims
