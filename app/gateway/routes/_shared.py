"""Gateway 路由与 lifespan 共享的辅助函数。"""

from __future__ import annotations

import asyncio
import os
import stat
from heapq import nsmallest
from itertools import chain, islice
from pathlib import Path

from fastapi import (
    HTTPException,
    Request,
)
from starlette.requests import HTTPConnection

from app.core.exceptions import ForbiddenError
from app.core.failures import (
    HttpFailureContext,
    failure_detail,
    mark_http_failure,
    mark_public_failure,
    public_failure_message,
    report_failure,
)
from app.core.filesystem import logical_drive_roots
from app.core.path_utils import (
    get_gateway_root,
    is_resource_uri_input,
    resolve_native_file_path,
    safe_join,
)
from app.core.resource_uri import (
    file_uri_child,
    parse_resource_uri,
    resource_display_uri,
)
from app.core.workspace_identity import WorkspaceIdentityAccessDenied
from app.gateway.config import GatewayConfigReloadService
from app.gateway.control.navigation import WorkspaceNavigationStore
from app.gateway.credentials import load_or_create_gateway_id
from app.gateway.managed_workspaces import list_direct_managed_workspaces
from app.gateway.proxy_upstream import parse_target_gateway_id
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceKey
from app.gateway.runtime.controller import GatewayWorkspaceRuntimeController
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.schemas.gateway.directory import (
    GatewayDirectoryEntryDTO,
    GatewayDirectoryListDTO,
    GatewayMissingDirectoryDTO,
)
from app.schemas.gateway.workspaces import GatewayManagedWorkspaceListDTO

_DIRECTORY_FULL_SORT_THRESHOLD = 1024
WORKSPACE_DIRECTORY_ACCESS_DENIED = "workspace_directory_access_denied"


def require_installation_origin(request: Request) -> None:
    if request.query_params or any(header in request.headers for header in (
        TARGET_GATEWAY_ID_HEADER, "X-Backyard-Gateway-Connection-Id", "X-Backyard-Workspace-Id",
    )):
        raise HTTPException(403, "安装入口不接受目标路由")
    origin = request.headers.get("origin")
    if (request.headers.get("sec-fetch-site") not in {None, "same-origin"}
            or (origin and origin != f"{request.url.scheme}://{request.headers.get('host')}")
            or (os.environ.get("BACKYARD_LINUX_NPM_UPDATE") == "1" and (
                request.url.hostname not in {"127.0.0.1", "localhost"}
                or not request.client or request.client.host != "127.0.0.1"
                or not request.scope.get("server") or request.url.port != request.scope["server"][1]
            ))):
        raise HTTPException(403, "安装操作只接受同源请求")


def _gateway_root() -> Path:
    return get_gateway_root()


def workspace_creation_access_error(
    error: Exception, directory_reference: str, *, remote_gateway_id: str | None = None,
) -> HTTPException:
    # 仅展示调用方自己选择的路径或 URI，真实解析位置及系统诊断留给目标 Gateway。
    message = report_failure(error, detail=(
        f"工作区创建失败：目标 Gateway 无法访问所选目录或写入 .bkyd（{directory_reference}）。"
        "请检查目标机器上 Gateway 运行用户的目录权限。"
    ))
    context: HttpFailureContext = {"stage": "workspace_create", "error_type": WorkspaceIdentityAccessDenied.__name__}
    if remote_gateway_id is not None:
        context["source"] = {"component": "gateway", "gateway_id": remote_gateway_id}
    mark_http_failure(error, context)
    return HTTPException(422, detail={"code": WORKSPACE_DIRECTORY_ACCESS_DENIED, "message": message})


def resolve_management_directory(
    request: Request, directory_reference: str, *, base_path: str | None = None,
) -> Path:
    """目录选择与注册共用目标 Gateway 的根绑定；相对输入必须有显式基准。"""
    if is_resource_uri_input(directory_reference):
        parsed = parse_resource_uri(
            directory_reference,
            local_gateway_id=request.app.state.gateway_id,
        )
        if (parsed.scope != "gateway" or parsed.kind != "files"
                or parsed.scope_id != request.app.state.gateway_id
                or parsed.gateway_authority is not None):
            raise ValueError("目录 URI 不属于选定的 Gateway 原生目录")
        try:
            native_root = request.app.state.gateway_state.resolve_native_directory(
                gateway_id=parsed.scope_id, directory_id=parsed.tail_segments[0],
            )
        except KeyError as error:
            raise HTTPException(404, "所选目录绑定不存在") from error
        try:
            return safe_join(Path(native_root), *parsed.tail_segments[1:])
        except ForbiddenError as error:
            raise HTTPException(403, "目录 URI 超出选定根的访问能力") from error
    native_directory_path = Path(directory_reference).expanduser()
    if not native_directory_path.is_absolute() and base_path is None:
        raise ValueError("原生目录必须是绝对路径；相对路径需要选定目录 URI")
    base_directory = (
        resolve_management_directory(request, base_path)
        if base_path
        else Path.home()
    )
    try:
        return resolve_native_file_path(
            base_directory,
            directory_reference,
            allow_absolute_outside=True,
        )
    except ForbiddenError as error:
        raise HTTPException(403, "相对路径超出选定目录的访问能力") from error


def _management_directory_uri(request: Request, root: Path) -> str:
    gateway_id = request.app.state.gateway_id
    directory_id = request.app.state.gateway_state.bind_native_directory(
        gateway_id=gateway_id, native_root=str(root),
    )
    return resource_display_uri(
        scope="gateway", scope_id=gateway_id, kind="files", tail_segments=(directory_id,),
    )


def _scan_local_directories(
    root_path: Path,
    limit: int,
    *,
    show_hidden: bool = True,
) -> tuple[list[Path], bool]:
    with os.scandir(root_path) as directory_iterator:
        candidate_directories = (
            entry
            for entry in directory_iterator
            if entry.is_dir(follow_symlinks=False)
            and (show_hidden or not _is_hidden_directory(entry))
        )
        initial_directories = list(
            islice(candidate_directories, _DIRECTORY_FULL_SORT_THRESHOLD + 1)
        )
        if len(initial_directories) <= _DIRECTORY_FULL_SORT_THRESHOLD:
            directories = initial_directories
            directories.sort(key=_directory_entry_sort_key)
        else:
            # 小目录用内置排序；大目录只保留排序最前的 limit + 1 项。
            directories = nsmallest(
                limit + 1,
                chain(initial_directories, candidate_directories),
                key=_directory_entry_sort_key,
            )
    entries = [Path(entry.path) for entry in directories[:limit]]
    return entries, len(directories) > limit


def _is_hidden_directory(entry: os.DirEntry[str]) -> bool:
    return entry.name.startswith(".") or (
        os.name == "nt"
        and bool(entry.stat(follow_symlinks=False).st_file_attributes
                 & (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM))
    )


def _directory_entry_sort_key(entry: os.DirEntry[str]) -> tuple[str, str]:
    return entry.name.lower(), entry.name


def directory_failure_detail(error: Exception, *, stage: str = "directory_browse") -> str:
    # 浏览器错误只接收公开原因；实际失败路径留在 Gateway 诊断中。
    if public_failure_message(error) is not None:
        return failure_detail(error, stage=stage, label="目录浏览失败")
    if isinstance(error, PermissionError):
        message = "目标设备拒绝访问目录"
    elif isinstance(error, FileNotFoundError):
        message = "所选目录不存在"
    elif isinstance(error, ValueError):
        message = "路径无效，或不属于所选设备"
    else:
        message = "无法读取目标设备上的目录"
    return failure_detail(mark_public_failure(error, message), stage=stage, label="目录浏览失败")


def _directory_address(path: Path, home: Path) -> str:
    return str(Path("~") / path.relative_to(home)) if path.is_relative_to(home) else str(path)


async def _directory_listing(
    request: Request,
    raw_path: str | None,
    *,
    limit: int,
    base_path: str | None = None,
    filesystem_root: bool = False,
    show_hidden: bool = True,
    workspace_add: bool = False,
) -> GatewayDirectoryListDTO:
    def collect() -> GatewayDirectoryListDTO:
        home = Path.home().resolve()
        if filesystem_root:
            location = resolve_management_directory(request, base_path) if base_path else home
            root = Path(location.anchor)
        else:
            root = resolve_management_directory(request, raw_path or str(home), base_path=base_path)
        missing = None
        while True:
            try:
                mode = root.stat().st_mode
            except FileNotFoundError as error:
                if not workspace_add or not raw_path or root.parent == root:
                    raise HTTPException(400, "所选目录不存在") from error
                missing = missing or root
                root = root.parent
                continue
            except NotADirectoryError as error:
                raise HTTPException(400, "路径包含不是目录的资源") from error
            if not stat.S_ISDIR(mode):
                raise HTTPException(400, "所选资源不是目录")
            break
        try:
            entries, truncated = _scan_local_directories(root, limit, show_hidden=show_hidden)
            volumes = logical_drive_roots() if os.name == "nt" and root.parent == root else []
        except OSError as error:
            raise HTTPException(403 if isinstance(error, PermissionError) else 400,
                                directory_failure_detail(error, stage="directory_scan")) from error
        drive_label = root.drive if len(root.drive) == 2 else ""
        root_uri = _management_directory_uri(request, root)
        return GatewayDirectoryListDTO(
            name=root.name or drive_label or "文件系统根目录",
            path=root_uri,
            parent_path=_management_directory_uri(request, root.parent) if root.parent != root else None,
            home_path=_management_directory_uri(request, home),
            entries=[GatewayDirectoryEntryDTO(name=entry.name, path=_management_directory_uri(request, entry.resolve()))
                     for entry in entries],
            volumes=[GatewayDirectoryEntryDTO(name=volume.drive, path=_management_directory_uri(request, volume))
                     for volume in volumes if volume != root],
            truncated=truncated, limit=limit,
            display_path=_directory_address(root, home) if workspace_add else None,
            missing=GatewayMissingDirectoryDTO(
                path=file_uri_child(root_uri, *missing.relative_to(root).parts),
                display_path=_directory_address(missing, home),
            ) if missing is not None else None,
        )

    return await asyncio.to_thread(collect)


async def _managed_workspace_list(
    registry: GatewayWorkspaceRegistry, *, check_health: bool = True,
) -> GatewayManagedWorkspaceListDTO:
    return GatewayManagedWorkspaceListDTO(
        gateway_id=load_or_create_gateway_id(_gateway_root() / "identity.json"),
        gateway_name="本机 Gateway",
        connection_kind="local",
        items=await list_direct_managed_workspaces(registry, check_health=check_health),
    )


def get_registry(request: HTTPConnection) -> GatewayWorkspaceRegistry:
    registry = getattr(request.app.state, "registry", None)
    if not isinstance(registry, GatewayWorkspaceRegistry):
        raise RuntimeError("Gateway registry 尚未初始化")
    return registry


def get_workspace_navigation_store(request: Request) -> WorkspaceNavigationStore:
    value = getattr(request.app.state, "workspace_navigation_store", None)
    if not isinstance(value, WorkspaceNavigationStore):
        raise RuntimeError("Gateway 工作区导航存储尚未初始化")  # noqa: TRY004 - 初始化时序错误。
    return value


def get_gateway_config_reload_service(
    request: Request,
) -> GatewayConfigReloadService:
    service = getattr(request.app.state, "gateway_config_reload", None)
    if not isinstance(service, GatewayConfigReloadService):
        raise RuntimeError("Gateway 配置重载服务尚未初始化")
    return service








def get_workspace_runtime_controller(
    request: Request,
) -> GatewayWorkspaceRuntimeController:
    controller = getattr(request.app.state, "workspace_runtime_controller", None)
    if not isinstance(controller, GatewayWorkspaceRuntimeController):
        raise TypeError("Gateway 工作区运行时控制器尚未初始化")
    return controller


def resolve_workspace_key(request: Request, workspace_id: str, registry: GatewayWorkspaceRegistry) -> WorkspaceKey:
    """管理路径与业务代理采用同样的原生 UUID 与目标归属规则。"""
    try:
        header_id = request.headers.get("X-Backyard-Workspace-Id")
        if header_id is not None and header_id != workspace_id:
            raise ValueError("路径与请求头的工作区 UUID 不一致")
        return registry.resolve_request_target(workspace_id, parse_target_gateway_id(request.headers.get(TARGET_GATEWAY_ID_HEADER))).key
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (ValueError, RuntimeError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
