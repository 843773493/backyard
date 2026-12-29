"""文件输入在目标机器归一；持久引用只使用统一资源 URI。"""

from __future__ import annotations

import mimetypes
import os
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
)
from pathlib import Path
from typing import Protocol, TypeVar

import httpx
from backyard_plugin_sdk.request_context import get_current_request_id
from pydantic import ValidationError

from app.core import resource_uri
from app.core.exceptions import ForbiddenError
from app.core.execution_identity import get_current_gateway_id
from app.core.failures import failure_detail, file_access
from app.core.filesystem import native_io_path
from app.core.path_utils import (
    SafePathRoot,
    is_resource_uri_input,
    resolve_native_file_path,
)
from app.core.resource_uri import (
    ParsedResourceUri,
    parse_resource_uri,
    resource_display_uri,
)
from app.schemas.gateway.native_directories import (
    NativeDirectoryBindingDTO,
    NativeDirectoryResolveDTO,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection

_NativeReply = TypeVar("_NativeReply", NativeDirectoryBindingDTO, NativeDirectoryResolveDTO)


class AttachmentDirectoryPaths(Protocol):
    def resolve_directory_uri(self, parsed: ParsedResourceUri, *, for_write: bool = False, materialize: bool = True) -> Path: ...

    def access_files(self, *attachment_ids: str, for_write: bool = False) -> AbstractContextManager[None]: ...

    def released_preview_length(self, parsed: ParsedResourceUri) -> int | None: ...

    def file_metadata(self, parsed: ParsedResourceUri) -> tuple[str, str]: ...

    async def settle_working_directory(self, reference: str) -> None: ...

    def admit_directory(self, attachment_id: str) -> AbstractAsyncContextManager[None]: ...


class NativeDirectoryBindings(Protocol):
    def bind(self, root: Path) -> str: ...
    def resolve(self, parsed: ParsedResourceUri) -> Path: ...


class GatewayNativeDirectoryClient:
    """仅经同机认证控制链临时取根；重启后不依赖请求缓存。"""

    def __init__(self, *, workspace_id: str, connection: GatewayTransportConnection,
                 local_token_supplier: Callable[[], str]) -> None:
        self._workspace_id = workspace_id
        self._connection = connection
        self._token = local_token_supplier

    def _request(self, method: str, suffix: str, *, response_type: type[APIResponse[_NativeReply]],
                 body: dict[str, str] | None = None) -> _NativeReply:
        gateway = httpx.URL(self._connection.resolve_gateway_url())
        if (gateway.scheme not in {"http", "https"}
                or gateway.host not in {"127.0.0.1", "::1", "localhost"}
                or gateway.userinfo or gateway.path != "/" or gateway.query or gateway.fragment):
            raise ValueError("原生目录控制链 Gateway URL 必须是无凭据、路径和查询的同机 loopback 地址")
        request_id = get_current_request_id()
        headers = {"X-Local-Token": self._token()}
        if request_id is not None:
            headers["X-Request-ID"] = request_id
        with httpx.Client(trust_env=False, follow_redirects=False) as client:
            response = client.request(
                method, gateway.copy_with(path=f"/api/gateway/native-directories/workspaces/{self._workspace_id}" + suffix),
                json=body, headers=headers, timeout=self._connection.resolve_timeout_seconds(),
            )
        response.raise_for_status()
        received = response.headers.get("X-Request-ID")
        if not received or (request_id is not None and received != request_id):
            raise ValueError("原生根绑定控制链 request_id 不一致")
        operation = "bind" if method == "POST" else "resolve"
        try:
            result = response_type.model_validate_json(response.content)
        except ValidationError as error:
            rules = sorted({item["type"] for item in error.errors(
                include_url=False, include_context=False, include_input=False,
            )})
            detail = (f"原生目录控制链回包校验失败: operation={operation}, "
                      f"error_count={error.error_count()}, rules={','.join(rules)}")
            error.add_note(f"原始响应={response.content!r}")
            raise ValueError(failure_detail(error, stage="response", label=detail)) from error
        if result.code != 0 or result.data is None or result.request_id != received:
            invalid = ValueError("原生目录控制链回执无效")
            invalid.add_note(f"原始响应={response.content!r}")
            raise ValueError(failure_detail(invalid, stage="envelope",
                             label=f"原生目录控制链回执无效: operation={operation}")) from invalid
        return result.data

    def bind(self, root: Path) -> str:
        result = self._request("POST", "", response_type=APIResponse[NativeDirectoryBindingDTO],
                               body={"native_root": str(root)})
        return result.uri

    def resolve(self, parsed: ParsedResourceUri) -> Path:
        root_uri = resource_uri.file_uri_root(parsed.display_uri)
        result = self._request("GET", f"/{parsed.scope_id}/{parsed.tail_segments[0]}",
                               response_type=APIResponse[NativeDirectoryResolveDTO])
        if result.uri != root_uri:
            raise ValueError("原生根解析控制链 owner 或 request_id 不一致")
        root = Path(result.native_root)
        if not root.is_absolute():
            raise ValueError("原生根解析控制链返回了相对路径")
        return root


class WorkspaceFilePaths:
    def __init__(self, *, workspace: Path, workspace_id: str, bindings: NativeDirectoryBindings | None,
                 attachments: AttachmentDirectoryPaths | None = None, allow_external: bool = True) -> None:
        self.workspace, self.workspace_id, self.bindings = workspace, workspace_id, bindings
        self.attachments = attachments
        self.allow_external = allow_external
        self.workspace_uri = resource_display_uri(scope="workspace", scope_id=workspace_id, kind="files", tail_segments=("root",))

    def released_preview_length(self, reference: str) -> int | None:
        if self.attachments is None or not is_resource_uri_input(reference):
            return None
        parsed = parse_resource_uri(reference, local_gateway_id=get_current_gateway_id())
        if parsed.kind != "attachments":
            return None
        return self.attachments.released_preview_length(parsed)

    def file_metadata(self, reference: str) -> tuple[str, str]:
        parsed = parse_resource_uri(reference, local_gateway_id=get_current_gateway_id())
        if parsed.kind == "attachments":
            if self.attachments is None:
                raise RuntimeError("文件 owner 尚未装配附件目录解析")
            return self.attachments.file_metadata(parsed)
        filename = parsed.tail_segments[-1]
        return filename, mimetypes.guess_type(filename)[0] or "application/octet-stream"

    @contextmanager
    def access(self, *values: str, for_write: bool = False) -> Iterator[None]:
        """原文件操作持有附件原 holder 至正文 I/O 结束，不产生永久关联。"""
        references = []
        for value in values:
            if is_resource_uri_input(value):
                parsed = parse_resource_uri(value, local_gateway_id=get_current_gateway_id())
                if parsed.kind == "attachments":
                    references.append(parsed)
        if not references:
            yield
            return
        if self.attachments is None:
            raise RuntimeError("文件 owner 尚未装配附件目录解析")
        with self.attachments.access_files(*(value.tail_segments[0] for value in references), for_write=for_write):
            for value in references:
                self.attachments.resolve_directory_uri(value)
            yield

    async def settle_accesses(self, *values: str) -> None:
        if self.attachments is not None:
            roots = {resource_uri.file_uri_root(value) for value in values
                     if is_resource_uri_input(value) and parse_resource_uri(value).kind == "attachments"}
            for root in sorted(roots):
                await self.attachments.settle_working_directory(root)

    @asynccontextmanager
    async def admit(self, value: str) -> AsyncIterator[None]:
        parsed = parse_resource_uri(value, local_gateway_id=get_current_gateway_id())
        if parsed.kind != "attachments":
            yield
            return
        if self.attachments is None:
            raise RuntimeError("文件 owner 尚未装配附件目录解析")
        if parsed.scope_id != self.workspace_id or parsed.gateway_authority is not None:
            raise ValueError("附件目录 URI 不属于固定目标工作区")
        async with self.attachments.admit_directory(parsed.tail_segments[0]):
            yield

    def _bindings(self) -> NativeDirectoryBindings:
        if self.bindings is None:
            raise RuntimeError("目标文件 owner 尚未装配原生 Gateway 目录根绑定")
        return self.bindings

    def canonical_uri(self, parsed: ParsedResourceUri, root: Path) -> str:
        """目标 owner 只归一现存逻辑路径段；未创建后缀保留请求拼写。"""
        if os.name != "nt" or parsed.kind != "files":
            return parsed.display_uri
        from app.core.filesystem import entry_name

        parts: list[str] = []
        current = root
        for index, name in enumerate(parsed.tail_segments[1:]):
            current = current / name
            try:
                actual = entry_name(native_io_path(current))
            except FileNotFoundError:
                # 新建操作沿原父目录 holder 发布后才产生文件身份，不能猜测未存在的段。
                parts.extend(parsed.tail_segments[index + 1:])
                break
            parts.append(actual)
            current = current.with_name(actual)
        return resource_display_uri(scope=parsed.scope, scope_id=parsed.scope_id, kind=parsed.kind,
                                    tail_segments=(parsed.tail_segments[0], *parts),
                                    gateway_authority=parsed.gateway_authority)

    def require_access(self, target: Path, *, root_uri: str, for_write: bool = False) -> None:
        """附件访问始终保留原 URI 根与原件或派生区操作能力。"""
        if parse_resource_uri(root_uri).kind != "attachments":
            return
        root, _ = self.resolve(root_uri)
        if not target.is_relative_to(root):
            raise ForbiddenError("文件节点越出明确的附件根")
        uri = resource_uri.file_uri_child(root_uri, *target.relative_to(root).parts)
        resolved, _ = self.resolve(uri, for_write=for_write)
        if resolved != target:
            raise ForbiddenError("文件节点与附件 URI 的目标不一致")

    def resolve(self, value: str, *, scope: str = "workspace", allow_empty: bool = True,
                reject_symlink: bool = False, allow_external: bool = True, for_write: bool = False,
                materialize: bool = True, external_directory_anchor: bool = False,
                preserve_workspace_entry: bool = False) -> tuple[Path, str]:
        if is_resource_uri_input(value):
            parsed = parse_resource_uri(value, local_gateway_id=get_current_gateway_id())
            if parsed.kind == "attachments":
                if self.attachments is None:
                    raise RuntimeError("文件 owner 尚未装配附件目录解析")
                return self.attachments.resolve_directory_uri(parsed, for_write=for_write, materialize=materialize), parsed.display_uri
            if parsed.kind != "files" or parsed.scope not in {"workspace", "gateway"}:
                raise ValueError("文件入口必须指向 Workspace 或 Gateway files 资源")
            if parsed.gateway_authority is not None:
                raise ValueError("文件 URI 的 Gateway authority 与目标机器不符")
            with file_access(parsed.display_uri, "目标解析"):
                if parsed.scope == "workspace":
                    if parsed.scope_id != self.workspace_id:
                        raise ValueError("文件 URI 的工作区与固定目标不符")
                    root = self.workspace
                else:
                    root = self._bindings().resolve(parsed)
                bound = SafePathRoot(root)
                if bound.path != root:
                    raise ForbiddenError("已绑定的文件根被链接重定向")
                if reject_symlink and native_io_path(root.joinpath(*parsed.tail_segments[1:])).is_symlink():
                    raise ValueError(f"不允许编辑符号链接: {parsed.display_uri}")
                target = bound.join(*parsed.tail_segments[1:])
                return target, self.canonical_uri(parsed, root)
        if not value and not allow_empty:
            raise ValueError("文件路径不能为空")
        with file_access(None, "目标解析"):
            native = Path(value).expanduser()
            unresolved = native if native.is_absolute() else self.workspace / native
            if reject_symlink and native_io_path(unresolved).is_symlink():
                raise ValueError("不允许通过文件预览编辑符号链接")
            if not native.is_absolute() and scope == "filesystem":
                if value:
                    raise ValueError("原生目录入口必须是绝对路径或资源 URI")
                target = Path(self.workspace.anchor)
            else:
                target = resolve_native_file_path(self.workspace, value, allow_absolute_outside=allow_external and self.allow_external)
            # 模型读写保留工作区内的逻辑入口，同时核对入口与实际目标。
            if preserve_workspace_entry and unresolved != target:
                # 只解析到最后一个 ..，保留其后的入口名。不能用字符串消除链接之后的 ..。
                parts = unresolved.parts
                if ".." in parts:
                    end = len(parts) - parts[::-1].index("..")
                    unresolved = Path(*parts[:end]).resolve().joinpath(*parts[end:])
                if unresolved.is_relative_to(self.workspace):
                    if not target.is_relative_to(self.workspace):
                        raise ForbiddenError("工作区文件入口经链接越出固定目录")
                    return target, self.reference(unresolved)
            return target, self.reference(target, external_directory_anchor=external_directory_anchor)

    def reference(self, target: Path, *, root_uri: str | None = None, external_directory_anchor: bool = False) -> str:
        if root_uri is not None and parse_resource_uri(root_uri).kind == "attachments":
            self.require_access(target, root_uri=root_uri)
            root, _ = self.resolve(root_uri)
            return resource_uri.file_uri_child(root_uri, *target.relative_to(root).parts)
        if target.is_relative_to(self.workspace):
            return resource_uri.file_uri_child(self.workspace_uri, *target.relative_to(self.workspace).parts)
        if native_io_path(target).is_dir():
            root = Path(target.anchor) if external_directory_anchor else target
        else:
            root = target.parent
        uri = self._bindings().bind(root)
        return resource_uri.file_uri_child(uri, *target.relative_to(root).parts)

    def native(self, uri: str, *, for_write: bool = False, materialize: bool = True) -> Path:
        return self.resolve(uri, for_write=for_write, materialize=materialize)[0]

    def file_tree_reference(self, reference: str) -> tuple[str, str | None]:
        """为文件树返回规范地址和工作区之外的实际根标签。"""
        parsed = parse_resource_uri(reference)
        if parsed.scope == "workspace" and parsed.kind == "files":
            return self.canonical_uri(parsed, self.workspace), None
        root, _ = self.resolve(resource_uri.file_uri_root(reference))
        return self.canonical_uri(parsed, root), root.name or root.anchor
