from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Protocol

from app.core.exceptions import ForbiddenError
from app.core.failures import failure_detail
from app.core.workspace_identity import (
    load_or_create_workspace_id,
    validate_workspace_id,
)

if TYPE_CHECKING:
    from app.core.session_catalog_resolver import SessionCatalogPathResolver
    from app.core.session_creation import SessionCreationService


_WORKSPACE_CONTEXT: ContextVar[tuple[str, Path] | None] = ContextVar(
    "backyard_workspace_context",
    default=None,
)


def is_resource_uri_input(value: str) -> bool:
    """只识别输入开头的 URI 协议；原生绝对路径优先按目标平台解释。"""
    return not Path(value).is_absolute() and re.match(r"[A-Za-z][A-Za-z0-9+.-]*://", value) is not None


@dataclass(slots=True)
class SessionCatalogComponents:
    """由显式生命周期 owner 持有的同一组 catalog 组件。"""

    sessions_root: Path
    resolver: SessionCatalogPathResolver
    creation_service: SessionCreationService
    _closed: bool = False

    def get_catalog_components(
        self, sessions_root: Path, workspace_id: str
    ) -> SessionCatalogComponents:
        if self._closed:
            raise RuntimeError("Session catalog owner 已关闭，禁止重新打开")
        if (
            sessions_root != self.sessions_root
            or workspace_id != self.resolver.workspace_id
        ):
            raise RuntimeError(
                "Session catalog 与请求工作区不一致: "
                f"requested={workspace_id}:{sessions_root}, "
                f"owned={self.resolver.workspace_id}:{self.sessions_root}"
            )
        return self

    def close(self) -> None:
        if not self._closed:
            self.resolver.catalog_store.close()
            self._closed = True


class SessionCatalogProvider(Protocol):
    def get_catalog_components(
        self, sessions_root: Path, workspace_id: str
    ) -> SessionCatalogComponents: ...


_CATALOG_PROVIDER: ContextVar[SessionCatalogProvider | None] = ContextVar(
    "backyard_session_catalog_provider", default=None
)


@contextmanager
def catalog_provider_scope(provider: SessionCatalogProvider) -> Iterator[None]:
    """只委派当前显式 owner，不创建或缓存第二套组件。"""
    token = _CATALOG_PROVIDER.set(provider)
    try:
        yield
    finally:
        _CATALOG_PROVIDER.reset(token)


@contextmanager
def workspace_context(
    workspace_id: str,
    workspace_root: Path,
    *,
    session_catalog: SessionCatalogComponents | None = None,
) -> Iterator[None]:
    """在当前请求/任务上下文中绑定已解析的工作区身份与根目录。"""

    binding = (
        validate_workspace_id(workspace_id),
        workspace_root.expanduser().resolve(strict=True),
    )
    token: Token[tuple[str, Path] | None] = _WORKSPACE_CONTEXT.set(binding)
    try:
        if session_catalog is None:
            yield
        else:
            session_catalog.get_catalog_components(
                binding[1] / ".bkyd" / "sessions", binding[0]
            )
            with catalog_provider_scope(session_catalog):
                yield
    finally:
        _WORKSPACE_CONTEXT.reset(token)


def resolve_backyard_home(home: Path | None = None) -> Path:
    """按显式环境变量或指定用户目录解析 Backyard 全局根目录。"""
    configured_root = os.environ.get("BACKYARD_HOME")
    if configured_root:
        return Path(configured_root).expanduser().resolve()
    return (home or Path.home()).expanduser().resolve() / ".backyard"


def get_backyard_home() -> Path:
    """获取 Backyard 的用户级安装与全局数据根目录。"""
    return resolve_backyard_home()


def get_user_config_root() -> Path:
    """获取用户级全局配置目录。"""
    return get_backyard_home() / "config"


def get_user_gateway_config_path() -> Path:
    """获取 Gateway 用户级控制面配置文件。"""
    return get_user_config_root() / "gateway.jsonc"


def get_user_gateway_local_config_path() -> Path:
    """获取 Gateway 用户级本地覆盖配置文件。"""
    return get_user_config_root() / "gateway_local.jsonc"


def get_user_workspace_config_path() -> Path:
    """获取 Workspace Backend 用户级业务配置文件。"""
    return get_user_config_root() / "workspace.jsonc"


def get_user_workspace_local_config_path() -> Path:
    """获取 Workspace 用户级本地覆盖配置文件。"""
    return get_user_config_root() / "workspace_local.jsonc"


def get_user_gateway_schema_path() -> Path:
    """获取安装后的 Gateway 配置 schema。"""
    return get_user_config_root() / "gateway_schema.jsonc"


def get_user_workspace_schema_path() -> Path:
    """获取安装后的 Workspace 配置 schema。"""
    return get_user_config_root() / "workspace_schema.jsonc"


def get_workspace_config_path(workspace_root: Path) -> Path:
    """获取显式工作区的业务配置覆盖文件。"""
    return workspace_root.expanduser().resolve() / ".bkyd" / "workspace.jsonc"


def get_user_env_path() -> Path:
    """获取用户级统一环境配置文件。"""
    return get_user_config_root() / ".env"


def resolve_default_workspace_root(backyard_home: Path) -> Path:
    """仅在没有首次安装选址时，从 Launcher 参数解析初始工作区根。"""
    configured = os.environ.get("BACKYARD_DEFAULT_USER_WORKSPACE_ROOT") or os.environ.get("BACKYARD_USER_WORKSPACE_ROOT")
    return Path(configured).expanduser().resolve() if configured else backyard_home / "backyard_workspace"


def get_gateway_root() -> Path:
    """获取跨工作区 Gateway 控制面数据目录。"""
    configured_root = os.environ.get("BACKYARD_GATEWAY_ROOT")
    if configured_root:
        return Path(configured_root).expanduser().resolve()
    return get_backyard_home() / "state" / "gateway"


def current_workspace_root() -> Path | None:
    """读取已绑定的根，供可选展示投影使用，不解析默认工作区。"""
    binding = _WORKSPACE_CONTEXT.get()
    return binding[1] if binding else None


def get_workspace_root() -> Path:
    """取得显式寻址请求绑定的工作区根目录，不读取进程环境默认值。"""
    root = current_workspace_root()
    if root is None:
        raise RuntimeError("工作区根目录解析必须位于显式 workspace_id 请求上下文中")
    return root


def get_workspace_id() -> str:
    """取得显式寻址请求绑定的 workspace UUID。"""

    binding = _WORKSPACE_CONTEXT.get()
    if binding is None:
        raise RuntimeError("workspace_id 解析必须位于显式工作区请求上下文中")
    return binding[0]


def get_backyard_root() -> Path:
    return get_workspace_root() / ".bkyd"


def get_sessions_dir() -> Path:
    return get_backyard_root() / "sessions"


def _resolve_session_scope(
    sessions_root: Path | None,
    workspace_id: str | None,
) -> tuple[Path, str]:
    if sessions_root is None:
        binding = _WORKSPACE_CONTEXT.get()
        if binding is None:
            raise RuntimeError(
                "获取 Session catalog 必须传入 sessions_root 或位于显式工作区请求上下文中"
            )
        root = binding[1] / ".bkyd" / "sessions"
        resolved_workspace_id = binding[0]
    else:
        root = sessions_root.expanduser().resolve()
        if root.name == "sessions" and root.parent.name == ".bkyd":
            workspace_root = root.parent.parent
        else:
            # TODO: 测试与嵌入式调用仍允许传入任意 sessions 根目录；统一工作区
            # 根目录约定后删除该分支。
            workspace_root = root.parent
        resolved_workspace_id = workspace_id or load_or_create_workspace_id(
            workspace_root
        )
    if workspace_id is not None:
        explicit_id = validate_workspace_id(workspace_id)
        if explicit_id != resolved_workspace_id:
            raise RuntimeError(
                "Session catalog 显式 workspace UUID 与上下文身份不一致: "
                f"explicit={explicit_id}, context={resolved_workspace_id}"
            )
    return root.resolve(), validate_workspace_id(resolved_workspace_id)



def get_session_catalog_components(
    sessions_root: Path | None = None,
    *,
    workspace_id: str | None = None,
) -> SessionCatalogComponents:
    resolved_root, resolved_workspace_id = _resolve_session_scope(
        sessions_root, workspace_id
    )
    provider = _CATALOG_PROVIDER.get()
    if provider is None:
        raise RuntimeError(
            "获取 Session catalog 必须绑定显式生命周期 owner: "
            f"workspace_id={resolved_workspace_id}, sessions_root={resolved_root}"
        )
    return provider.get_catalog_components(resolved_root, resolved_workspace_id)


def get_session_path_resolver(
    sessions_root: Path | None = None,
    *,
    workspace_id: str | None = None,
) -> SessionCatalogPathResolver:
    """从当前 owner 取得唯一 SQLite catalog 路径解析器。"""
    return get_session_catalog_components(
        sessions_root, workspace_id=workspace_id
    ).resolver


def get_session_creation_service(
    sessions_root: Path | None = None,
    *,
    workspace_id: str | None = None,
) -> SessionCreationService:
    """从当前 owner 取得与 resolver 共用 store 的原子创建服务。"""
    return get_session_catalog_components(
        sessions_root, workspace_id=workspace_id
    ).creation_service


def get_logs_dir() -> Path:
    return get_backyard_root() / "logs"


def get_artifacts_dir() -> Path:
    return get_backyard_root() / "artifacts"


def get_cache_dir() -> Path:
    return get_backyard_root() / "cache"


def initialize_directories(workspace_id: str, workspace_root: Path) -> None:
    """初始化 mount 集合中一个显式工作区的业务数据目录与 catalog。"""
    resolved_root = workspace_root.expanduser().resolve(strict=True)
    backyard_root = resolved_root / ".bkyd"
    (backyard_root / "sessions").mkdir(exist_ok=True, parents=True)
    for name in ("logs", "artifacts", "cache"):
        (backyard_root / name).mkdir(exist_ok=True, parents=True)
    get_session_path_resolver(
        backyard_root / "sessions",
        workspace_id=workspace_id,
    ).initialize()


def _resolve_native_path(path: Path) -> Path:
    """Path.resolve 的 RuntimeError 只发布阶段和类别，原生位置留在诊断。"""
    try:
        return path.resolve()
    except RuntimeError as error:
        raise RuntimeError(failure_detail(
            error, stage="native-path-resolution", label="文件路径解析失败", include_reason=False,
        )) from error


def resolve_native_file_path(
    base_path: Path, value: str, *, allow_absolute_outside: bool = False,
) -> Path:
    """只在目标机器解释原生路径；相对输入始终锚定显式目录。"""
    if "\x00" in value:
        raise ValueError("文件路径不能包含 NUL 字符")
    if os.name != "nt" and PureWindowsPath(value).drive:
        raise ValueError("Windows 盘符或 UNC 路径必须交给 Windows 目标解释")
    resolved_base = _resolve_native_path(base_path)
    requested_path = Path(value).expanduser()
    if requested_path.drive and not requested_path.is_absolute():
        raise ValueError("Windows 盘符路径必须提供绝对根，不能依赖目标进程的盘符当前目录")
    resolved_path = _resolve_native_path(
        requested_path
        if requested_path.is_absolute()
        else resolved_base / requested_path
    )
    if not resolved_path.is_relative_to(resolved_base) and not (
        requested_path.is_absolute() and allow_absolute_outside
    ):
        raise ForbiddenError("文件路径超出当前目标目录的访问能力")
    return resolved_path


class SafePathRoot:
    """单次受保护操作内固定的真实根；逐个目标仍解析链接并检查边界。"""

    def __init__(self, base_path: Path) -> None:
        self.path = _resolve_native_path(base_path)

    def join(self, *paths: str) -> Path:
        joined = _resolve_native_path(self.path.joinpath(*paths))
        if not joined.is_relative_to(self.path):
            raise ForbiddenError("Path traversal detected")
        return joined


def safe_join(base_path: Path, *paths: str) -> Path:
    """单次拼接沿同一个真实根解析与边界检查实现。"""
    return SafePathRoot(base_path).join(*paths)


def get_session_path(session_id: str) -> Path:
    """通过稳定 ID 解析会话当前所在的物理目录。"""
    try:
        return get_session_path_resolver().resolve_session_node(session_id)
    except KeyError as error:
        raise FileNotFoundError(f"会话物理目录不存在: {session_id}") from error


def get_session_file(session_id: str) -> Path:
    """Get the JSON metadata file path for a session"""
    return get_session_path(session_id) / "session.json"


def validate_workspace_path(path: str) -> Path:
    """Validate a path is within the workspace root"""
    return safe_join(get_workspace_root(), path)
