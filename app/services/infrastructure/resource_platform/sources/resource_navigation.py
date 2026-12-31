"""已公布文件根的轻量导航；不登记来源、快照或上下文激活。"""

from __future__ import annotations

import asyncio
import base64
import codecs
import hashlib
import json
import mimetypes
import os
import stat
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, NamedTuple

from wcmatch import glob as wcglob

from app.abstractions.resource_file_content import ResourceFileReader
from app.core.distribution_identity import load_distribution_identity
from app.core.exceptions import ForbiddenError
from app.core.failures import file_access, public_failure_message
from app.core.filesystem import native_io_path
from app.core.fuzzy import is_subsequence
from app.core.path_utils import is_resource_uri_input
from app.core.resource_uri import (
    ParsedResourceUri,
    file_uri_root,
    parse_resource_uri,
    resource_display_uri,
    skill_display_uri,
)
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationBudget,
    ResourceNavigationNodeDTO,
    ResourceNavigationRequest,
    ResourceNavigationResultDTO,
    ResourceNavigationSearchOptions,
    ResourceNavigationStatDTO,
)
from app.schemas.internal_v2.skill_sources import (
    LocalSkillMetadataDTO,
    LocalSkillsMetadataDTO,
)
from app.services.infrastructure.resource_platform.navigation_contract import (
    ResourceFileOperationError,
    _navigation_cancelled,
    check_navigation_deadline,
    navigation_deadline,
)
from app.services.infrastructure.resource_platform.sources.resource_search_ignore import (
    IgnorePatternError,
    IgnoreScope,
)
from app.services.infrastructure.resource_platform.sources.skill_source_identity import (
    CODEX_WORKSPACE_SKILL_ROOT,
    CODEX_WORKSPACE_SKILL_URI_PREFIX,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
    require_scope_binding,
    resource_navigation_node,
)
from app.services.infrastructure.resource_platform.virtual_resources.values import (
    ResolutionContext,
)

if TYPE_CHECKING:
    from app.services.infrastructure.resource_platform.sources.gateway_resource_navigation import (
        GatewayResourceNavigation,
    )
    from app.services.infrastructure.resource_platform.sources.gateway_skill_sources import (
        GatewaySkillSources,
    )
    from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths


# 保留既有 read_file 媒体集合；未知扩展名仍是严格文本，不猜测非 UTF-8 数据。
_MEDIA_EXTENSIONS = {
    **dict.fromkeys((".png", ".jpeg", ".jpg", ".webp", ".gif", ".heic", ".heif"), "image"),
    **dict.fromkeys((".mp4", ".mpeg", ".mov", ".avi", ".flv", ".mpg", ".webm", ".wmv", ".3gpp"), "video"),
    **dict.fromkeys((".wav", ".mp3", ".aiff", ".aac", ".ogg", ".flac"), "audio"),
    **dict.fromkeys((".pdf", ".ppt", ".pptx"), "file"),
}
_DEFAULT_SEARCH_OPTIONS = ResourceNavigationSearchOptions()


class FileObservation(NamedTuple):
    stat: tuple[int, ...]
    ignore: tuple[int, ...] = ()


class SearchPosition(NamedTuple):
    offset: int
    matches: int
    prefix: str


FileEntryIdentity = tuple[tuple[str, ...], tuple[str, ...]]


def _entry_identity(path: Path, resolved: Path) -> FileEntryIdentity:
    # 原生解析确认实际大小写；逻辑入口另行保留，防止链接与目标被自行合并。
    # normcase 仅消除入口的拼写差异，不能越过第一项的原生文件系统判断。
    return resolved.parts, tuple(os.path.normcase(part) for part in path.parts)


def _resolve_path(path: Path) -> Path:
    try:
        return path.resolve()
    except RuntimeError as error:
        raise ResourceUriResolveError("capability_denied", "资源路径包含符号链接循环") from error


class ResourceNavigation:
    """Workspace 与 Gateway 共用一个文件访问实现，根绑定只来自显式 owner。"""

    def __init__(
        self, *, workspace_root: Path | None = None, workspace_id: str | None = None,
        project_root: Path | None = None, gateway_sources: GatewaySkillSources | None = None,
        gateway_skills_root: Path | None = None, gateway_id: str | None = None,
        file_paths: WorkspaceFilePaths | None = None,
        gateway_navigation: GatewayResourceNavigation | None = None,
        artifact_reader: ResourceFileReader | None = None,
        terminal_reader: Callable[[str], Awaitable[str]] | None = None,
        network_skill_reader: ResourceFileReader | None = None,
        skill_root_resolver: Callable[[ParsedResourceUri], Path | None] | None = None,
        inline_skill_registered: Callable[[str, str], bool] | None = None,
        plugin_revision: str | None = None,
    ) -> None:
        if (workspace_root is None) == (gateway_skills_root is None):
            raise ValueError("导航 owner 必须且只能绑定 Workspace 或 Gateway Skill 域")
        if workspace_root is not None and not workspace_id:
            raise ValueError("Workspace 导航必须显式绑定 workspace_id")
        if gateway_skills_root is not None and not gateway_id:
            raise ValueError("Gateway Skill 导航必须显式绑定 gateway_id")
        self._workspace_root = _resolve_path(workspace_root) if workspace_root is not None else None
        self._workspace_id = workspace_id
        if workspace_root is not None and file_paths is None:
            raise ValueError("Workspace 导航必须复用已装配的文件路径 owner")
        if file_paths is not None and (file_paths.workspace_id != workspace_id or _resolve_path(file_paths.workspace) != self._workspace_root):
            raise ValueError("文件路径与导航必须绑定同一工作区及目录")
        self._file_paths = file_paths
        self._project_root = _resolve_path(project_root or Path.cwd())
        self._gateway_sources = gateway_sources
        self._gateway_navigation = gateway_navigation
        self._gateway_skills_root = gateway_skills_root.absolute() if gateway_skills_root is not None else None
        self._gateway_id = gateway_id
        self._artifact_reader = artifact_reader
        self._terminal_reader = terminal_reader
        self._network_skill_reader = network_skill_reader
        self._skill_root_resolver = skill_root_resolver
        self._inline_skill_registered = inline_skill_registered
        self._plugin_revision = plugin_revision

    async def local_skill_metadata(
        self, budget: ResourceNavigationBudget, *, deadline: float | None = None,
    ) -> LocalSkillsMetadataDTO:
        """只检查固定根下一层；不登记来源、读取正文或物化 runtime。"""
        deadline = navigation_deadline(budget, deadline=deadline)
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                return await asyncio.to_thread(self._local_skill_metadata, budget, deadline)
        except TimeoutError as error:
            raise ResourceFileOperationError("output_limit_exceeded", "文件导航超过本次总期限", reason="deadline") from error

    def _local_skill_metadata(self, budget: ResourceNavigationBudget, deadline: float) -> LocalSkillsMetadataDTO:
        check_navigation_deadline(deadline)
        if self._workspace_root is None or self._workspace_id is None:
            raise ResourceUriResolveError("unknown_resource", "此 owner 未公布工作区本地 Skill 根")
        result = LocalSkillsMetadataDTO(workspace_id=self._workspace_id, entries=())
        entries: list[LocalSkillMetadataDTO] = []
        result_bytes = len(result.model_dump_json().encode("utf-8"))
        scanned = 0
        for prefix in ("", CODEX_WORKSPACE_SKILL_URI_PREFIX):
            collection = self._skill_collection("workspace", codex=bool(prefix))
            if not collection.exists():
                continue
            if not collection.is_dir():
                raise ResourceUriResolveError("capability_denied", "Skill 固定根不是目录")
            before = self._stat(collection)
            with os.scandir(collection) as children:
                for child in children:
                    check_navigation_deadline(deadline)
                    scanned += 1
                    if scanned > budget.scan_limit:
                        raise ResourceFileOperationError("output_limit_exceeded", "目录扫描达到本次节点上限", reason="scan_limit")
                    package = collection / child.name
                    if not package.is_dir() and not package.is_symlink():
                        continue
                    # 缺少入口的目录不是 Skill；包根链接仍必须交原边界拒绝。
                    if not package.is_symlink() and not (package / "SKILL.md").exists():
                        continue
                    if not prefix and child.name.startswith(("http_", CODEX_WORKSPACE_SKILL_URI_PREFIX)):
                        raise ResourceUriResolveError("capability_denied", "本地 Skill URI 与配置来源路由冲突，无法按本地来源打开")
                    uri = skill_display_uri(scope="workspace", scope_id=self._workspace_id, skill_name=prefix + child.name)
                    parsed = parse_resource_uri(uri)
                    root, parts = self._root(parsed)
                    path = self._contained(root, parts, parsed)
                    node = self._node(parsed, path)
                    if node.resource_shape != "file":
                        continue
                    entry = LocalSkillMetadataDTO(name=child.name, node=node)
                    if len(entries) == budget.limit:
                        raise ResourceFileOperationError("output_limit_exceeded", "本地 Skill 来源超过本次条数上限，无法提供完整列表", reason="entry_limit")
                    result_bytes += len(entry.model_dump_json().encode("utf-8")) + bool(entries)
                    if result_bytes > budget.max_response_bytes:
                        raise ResourceFileOperationError("output_limit_exceeded", "资源导航响应超过总字节上限", reason="response_byte_limit")
                    entries.append(entry)
            self._skill_collection("workspace", codex=bool(prefix))
            if self._stat(collection) != before:
                raise ResourceFileOperationError("execution_failed", "目录在枚举期间改变，请重新读取", reason="directory_changed")
        check_navigation_deadline(deadline)
        return result.model_copy(update={"entries": tuple(sorted(entries, key=lambda entry: entry.name))})

    def input_uri(self, value: str) -> str:
        """原生输入只在固定文件 owner 解释；资源 URI 留给唯一 grammar 校验。"""
        if is_resource_uri_input(value):
            return value
        if self._file_paths is None:
            raise ResourceUriResolveError("capability_denied", "此 owner 不接受原生文件路径")
        try:
            return self._file_paths.resolve(value, allow_empty=False, preserve_workspace_entry=True)[1]
        except ForbiddenError as error:
            raise ResourceUriResolveError("capability_denied", "原生文件目标越出固定目录能力") from error

    def _read_allowed(
        self, request: ResourceNavigationRequest, parsed: ParsedResourceUri, *,
        resolved: tuple[Path, Path] | None = None, original_uri: str | None = None,
    ) -> bool:
        # 先核对输入，目标机解析链接后只补查不同的实际路径。会话产物由精确 capability 核权。
        if not request.read_rules or parsed.session_artifact_kind is not None:
            return True
        if resolved is not None:
            if parsed.kind != "files":
                return True
            root, path = resolved
            # 无论目录绑定从哪一级开始，都检查原生绝对路径和所属工作区路径。
            entry = root.joinpath(*parsed.tail_segments[1:])
            values = []
            for candidate in (entry,) if entry == path else (entry, path):
                values.append(candidate.as_posix())
                if parsed.scope == "workspace" and candidate == entry:
                    continue  # 输入阶段已核对工作区相对路径。
                if self._workspace_root is not None and candidate.is_relative_to(self._workspace_root):
                    values.append("/" + "/".join(candidate.relative_to(self._workspace_root).parts))
        elif parsed.scope == "workspace" and parsed.kind == "files":
            values = ["/" + "/".join(parsed.tail_segments[1:])]
        else:
            values = [parsed.display_uri]
            if original_uri is not None and original_uri != parsed.display_uri:
                values.append(original_uri)
        for value in values:
            for rule in request.read_rules:
                if any(wcglob.globmatch(value, pattern, flags=wcglob.GLOBSTAR | wcglob.BRACE) for pattern in rule.paths):
                    if rule.mode == "deny":
                        return False
                    break
        return True

    def _require_read(
        self, request: ResourceNavigationRequest, parsed: ParsedResourceUri, *,
        resolved: tuple[Path, Path] | None = None,
    ) -> None:
        if not self._read_allowed(request, parsed, resolved=resolved, original_uri=request.uri):
            raise ResourceUriResolveError("capability_denied", "文件目标被当前工具读取规则拒绝")

    def _target(
        self, request: ResourceNavigationRequest, gateway_id: str,
        artifact_reader: ResourceFileReader | None,
    ) -> ParsedResourceUri | ResourceNavigationRequest:
        """本地直接交付已核权地址。只有跨工作区或 Gateway 才构造转发请求。"""
        parsed = parse_resource_uri(request.uri, local_gateway_id=gateway_id)
        self._require_read(request, parsed)
        # 精确 SessionThread capability 只能由调用方的产物读取入口消费。
        private = parsed.session_artifact_kind is not None and artifact_reader is not None
        other_workspace = parsed.scope == "workspace" and parsed.scope_id != self._workspace_id
        if not private and (parsed.gateway_authority is not None or other_workspace):
            if self._gateway_navigation is None:
                raise ResourceUriResolveError("scope_mismatch", "此文件 owner 未装配目标 Gateway 路由")
            authority = parsed.gateway_authority or gateway_id
            uri = parsed.display_uri if parsed.gateway_authority else resource_display_uri(
                scope=parsed.scope, scope_id=parsed.scope_id, kind=parsed.kind,
                tail_segments=parsed.tail_segments, gateway_authority=authority,
            )
            # 非文件的单次读取已在来源端核权，目标只需要其自身的访问能力。
            return request.model_copy(update={
                "response_uri_prefix_bytes": len(authority) + 1, "uri": uri,
                "read_rules": () if request.operation == "read" and parsed.kind != "files" else request.read_rules,
            })
        if self._gateway_id is not None and gateway_id != self._gateway_id:
            raise ResourceUriResolveError("scope_mismatch", "Gateway Skill 导航 owner 身份不一致")
        if parsed.scope != "inline":
            require_scope_binding(parsed.scope, parsed.scope_id, ResolutionContext(
                workspace_id=self._workspace_id, gateway_id=gateway_id,
            ), kind=parsed.kind)
        return parsed

    def navigate_sync(
        self, request: ResourceNavigationRequest, *, local_gateway_id: str, artifact_reader: ResourceFileReader | None = None,
        deadline: float | None = None,
    ) -> ResourceNavigationResultDTO:
        """同步工具复用同一解析与文件执行；HTTP 传输不借用异步观察连接。"""
        deadline = navigation_deadline(request, deadline=deadline)
        parsed = self._target(request, local_gateway_id, artifact_reader)
        if isinstance(parsed, ResourceNavigationRequest):
            result = self._gateway_navigation.navigate_sync(parsed, deadline=deadline)
            return self._response(result, request, deadline, forwarded=True)
        if parsed.scope == "gateway" and parsed.kind == "skills" and self._workspace_root is not None:
            if self._gateway_sources is None:
                raise ResourceUriResolveError("unknown_resource", "没有对应的 Gateway 文件 owner")
            result = self._gateway_sources.navigate_sync(
                request.model_copy(update={"uri": parsed.display_uri}), gateway_id=local_gateway_id, deadline=deadline,
            )
            return self._response(result, request, deadline, forwarded=True)
        if parsed.kind == "terminal":
            if self._gateway_navigation is None:
                raise ResourceUriResolveError("capability_denied", "终端读取未绑定工作区运行循环")
            return self._gateway_navigation.from_worker(
                lambda: self._navigate_terminal(parsed, request, deadline), deadline=deadline,
            )
        return self._navigate_local(parsed, request, local_gateway_id, deadline, artifact_reader)

    async def navigate(
        self, request: ResourceNavigationRequest, *, local_gateway_id: str, artifact_reader: ResourceFileReader | None = None,
        deadline: float | None = None,
    ) -> ResourceNavigationResultDTO:
        deadline = navigation_deadline(request, deadline=deadline)
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                parsed = self._target(request, local_gateway_id, artifact_reader)
                if isinstance(parsed, ResourceNavigationRequest):
                    result = await self._gateway_navigation.navigate(parsed, deadline=deadline)
                    return self._response(result, request, deadline, forwarded=True)
                if parsed.scope == "gateway" and parsed.kind == "skills" and self._workspace_root is not None:
                    if self._gateway_sources is None:
                        raise ResourceUriResolveError("unknown_resource", "没有对应的 Gateway 文件 owner")
                    result = await self._gateway_sources.navigate(
                        request.model_copy(update={"uri": parsed.display_uri}), gateway_id=local_gateway_id, deadline=deadline,
                    )
                    return self._response(result, request, deadline, forwarded=True)
                if parsed.kind == "terminal":
                    return await self._navigate_terminal(parsed, request, deadline)
                # 原生 I/O 返回后，在原检查点停止已取消的扫描；保留同一总期限。
                cancelled = Event()
                token = _navigation_cancelled.set(cancelled)
                try:
                    if request.operation != "search" or request.search_mode not in {"glob", "content"}:
                        return await asyncio.to_thread(
                            self._navigate_local, parsed, request, local_gateway_id, deadline, artifact_reader,
                        )
                    worker = asyncio.create_task(asyncio.to_thread(self._navigate_local, parsed, request, local_gateway_id, deadline, artifact_reader))
                    try:
                        return await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
                        cancelled.set()
                        await run_cleanup_shielded(lambda: worker)
                        raise
                finally:
                    cancelled.set()
                    _navigation_cancelled.reset(token)
        except TimeoutError as error:
            raise ResourceFileOperationError("output_limit_exceeded", "文件导航超过本次总期限", reason="deadline") from error

    async def _navigate_terminal(
        self, parsed: ParsedResourceUri, request: ResourceNavigationRequest, deadline: float,
    ) -> ResourceNavigationResultDTO:
        node = ResourceNavigationNodeDTO.model_validate(resource_navigation_node(parsed, resource_shape="file"))
        if request.operation not in node.operations or request.binding_revision is not None or self._terminal_reader is None:
            raise ResourceUriResolveError("capability_denied", "终端只支持按精确 URI 查看当前保留的输出")
        try:
            output = await self._terminal_reader(parsed.tail_segments[0])
        except FileNotFoundError as error:
            raise ResourceUriResolveError("unknown_resource", "指定终端不存在或已删除") from error
        if request.operation == "describe":
            return self._response(ResourceNavigationResultDTO(node=node), request, deadline)
        return self._read_content(output.encode("utf-8"), node, request, deadline, media_type=None, mime_type="text/plain")

    def _navigate_local(
        self, parsed: ParsedResourceUri, request: ResourceNavigationRequest,
        gateway_id: str, deadline: float,
        artifact_reader: ResourceFileReader | None = None,
    ) -> ResourceNavigationResultDTO:
        check_navigation_deadline(deadline)
        revision = self._plugin_revision
        if parsed.scope == "inline":
            identity = load_distribution_identity()
            require_scope_binding(parsed.scope, parsed.scope_id, ResolutionContext(
                distribution=identity.distribution, distribution_id=identity.distribution_id,
            ), kind=parsed.kind)
            if parsed.kind == "skills":
                document = skill_display_uri(scope="inline", scope_id=parsed.scope_id, skill_name=parsed.tail_segments[0])
                if self._inline_skill_registered is None or not self._inline_skill_registered(document, identity.distribution_id):
                    raise ResourceUriResolveError("unknown_resource", "内置 Skill 未登记或已不可用")
                revision = identity.distribution_id
        if request.binding_revision is not None and request.binding_revision != revision:
            raise ResourceUriResolveError("unknown_resource", "资源不支持指定修订或该版本已不可用")
        if revision is not None:
            request = request.model_copy(update={"binding_revision": revision})
        options = request.search_options or _DEFAULT_SEARCH_OPTIONS
        if (options.excluded_resource_uris or options.excluded_subtree_uris) and (
            parsed.session_artifact_kind is not None or (parsed.kind == "skills" and parsed.tail_segments[0].startswith("http_"))
        ):
            raise ResourceUriResolveError("capability_denied", "私有产物或网络快照不接受文件查询排除项")
        if parsed.kind == "skills" and parsed.tail_segments[0].startswith("http_"):
            return self._navigate_owned_file(parsed, request, gateway_id, deadline, self._network_skill_reader,
                                             owner_id=self._workspace_id if self._workspace_root is not None else self._gateway_id)
        if parsed.session_artifact_kind is not None:
            return self._navigate_owned_file(parsed, request, gateway_id, deadline, artifact_reader or self._artifact_reader, owner_id=self._workspace_id)
        if parsed.kind == "browser-captures":
            return self._navigate_owned_file(parsed, request, gateway_id, deadline, self._artifact_reader, owner_id=self._workspace_id)
        root, children = self._root(parsed)
        path = self._contained(root, children, parsed)
        self._require_read(request, parsed, resolved=(root, path))
        canonical_uri = (self._file_paths.canonical_uri(parsed, root)
                         if parsed.kind == "files" and self._file_paths is not None else None)
        node = self._node(parsed, path, include_stat=request.operation == "describe", canonical_uri=canonical_uri)
        if request.operation not in node.operations:
            if request.operation == "read" and node.resource_shape == "directory":
                raise ResourceUriResolveError("capability_denied", "目标是目录，不能按文件读取；请先列出目录，再选择具体文件。")
            raise ResourceUriResolveError("capability_denied", "资源不允许所请求的导航操作")
        if request.operation == "describe":
            return self._response(ResourceNavigationResultDTO(node=node), request, deadline)
        if request.operation == "read":
            if parsed.kind == "attachments":
                # 原件无扩展名；MIME 与完整性仍由附件 owner 决定，正文投影复用原读取链。
                # 工作区附件按工作区权限访问；Session 私有产物才消费调用者的精确 capability。
                return self._navigate_owned_file(parsed, request, gateway_id, deadline, self._artifact_reader, owner_id=self._workspace_id)
            return self._read(path, parsed.tail_segments[-1], node, request, deadline)
        excluded = self._excluded_resources(parsed, options.excluded_resource_uris, gateway_id, root, path, deadline)
        subtrees = self._excluded_resources(parsed, options.excluded_subtree_uris, gateway_id, root, path, deadline)
        if subtrees and _entry_identity(root.joinpath(*children), path) in subtrees:
            raise ResourceUriResolveError("scope_mismatch", "独立查询子树必须严格位于当前查询根以内")
        if request.operation == "list" or request.search_mode in {"glob", "content"}:
            from app.services.infrastructure.resource_platform.sources.resource_file_query import (
                execute_query,
            )
            result = execute_query(self, parsed, node, request, deadline, gateway_id=gateway_id, root=root, path=path,
                excluded=excluded, subtrees=subtrees)
            return self._response(result, request, deadline)
        # 输出页预算不改变查询身份；扫描、读取、匹配选项及原文件观察仍绑定续点。
        binding = hashlib.sha256(json.dumps(
            {**request.model_dump(exclude={"uri", "cursor", "limit", "max_response_bytes"}), "uri": parsed.display_uri, "gateway_id": gateway_id},
            sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        resume = self._decode_cursor(request.cursor, binding)
        entries: list[ResourceNavigationNodeDTO] = []
        seen: set[str] = set()
        # 按扫描及单文件预算计算续点的最大编码长度，避免固定预留量挤掉合法小页。
        cursor_reserve = self._encode_cursor(binding, SearchPosition(request.scan_limit, request.max_bytes + 1, "x" * 64))
        response_bytes = self._size(ResourceNavigationResultDTO(
            node=node, truncated=True, next_cursor=cursor_reserve, truncation_reason="response_byte_limit",
        ))
        for child_node, position in self._search_items(root, children, parsed, node, request, deadline, excluded, subtrees, resume):
            if node.canonical_uri is not None:
                # 扫描的子段直接来自真实目录项；只复用本次根的规范拼写，不逐文件重查。
                child_node = child_node.model_copy(update={
                    "canonical_uri": node.canonical_uri + child_node.uri[len(node.uri):],
                })
            entry_bytes = 0 if child_node.uri in seen else len(child_node.model_dump_json().encode()) + 1
            reason = "entry_limit" if len(entries) == request.limit else (
                "response_byte_limit" if response_bytes + entry_bytes > request.max_response_bytes else None
            )
            if reason is not None:
                if not entries:
                    raise ResourceFileOperationError("output_limit_exceeded", "响应预算不足以容纳一个文件节点及续页凭据", reason="response_byte_limit")
                # 续点指向首条未交付项；页预算不能推进越过该命中。
                cursor = self._encode_cursor(binding, position)
                result = ResourceNavigationResultDTO(node=node, entries=tuple(entries),
                    truncated=True, next_cursor=cursor, truncation_reason=reason)
                break
            if child_node.uri not in seen:
                entries.append(child_node)
                seen.add(child_node.uri)
            response_bytes += entry_bytes
        else:
            result = ResourceNavigationResultDTO(node=node, entries=tuple(entries))
        return self._response(result, request, deadline)

    def _navigate_owned_file(
        self, parsed: ParsedResourceUri, request: ResourceNavigationRequest, gateway_id: str,
        deadline: float, reader: ResourceFileReader | None, *, owner_id: str | None,
    ) -> ResourceNavigationResultDTO:
        if parsed.gateway_authority is not None or parsed.scope_id != owner_id or reader is None:
            raise ResourceUriResolveError("capability_denied", "会话产物缺少此目标的原 owner 读取能力")
        node = ResourceNavigationNodeDTO.model_validate(resource_navigation_node(parsed, resource_shape="file"))
        if request.operation not in node.operations:
            raise ResourceUriResolveError("capability_denied", "会话产物只提供精确单文件能力，不开放私有目录")
        try:
            owned = reader(request.uri, request.max_bytes)
        except FileNotFoundError as error:
            raise ResourceUriResolveError("unknown_resource", "会话产物不存在或已不可用") from error
        except PermissionError as error:
            if (message := public_failure_message(error)) is None:
                raise
            raise ResourceUriResolveError("capability_denied", message) from error
        check_navigation_deadline(deadline)
        if request.operation == "describe":
            return self._response(ResourceNavigationResultDTO(node=node), request, deadline)
        mime_type = owned.content_type
        text_mime = mime_type.startswith("text/") or mime_type in {"application/json", "application/xml", "application/javascript"}
        media = None if text_mime or request.read_format != "auto" else mime_type.split("/", 1)[0]
        if media not in {None, "image", "audio", "video"}:
            media = "file"
        if request.operation == "read":
            return self._read_content(owned.data, node, request, deadline, media_type=media, mime_type=mime_type)
        if request.search_mode != "content":
            raise ResourceUriResolveError("capability_denied", "工具结果仅支持单文件正文搜索，不提供产物目录匹配")
        from app.services.infrastructure.resource_platform.sources.resource_file_query import (
            execute_query,
        )
        return self._response(execute_query(self, parsed, node, request, deadline, gateway_id=gateway_id, data=owned.data), request, deadline)

    @staticmethod
    @lru_cache(maxsize=256)
    def _glob_pattern(pattern: str) -> wcglob.WcMatcher[str]:
        # 保留原 glob 在各层目录匹配文件的语义；模式从不参与目标解析。
        return wcglob.compile("**/" + pattern.lstrip("/"), flags=wcglob.GLOBSTAR | wcglob.BRACE | wcglob.DOTGLOB)

    def _file_included(self, name: str, request: ResourceNavigationRequest) -> bool:
        options = request.search_options
        return ((request.file_glob is None or self._glob_pattern(request.file_glob).match(name))
                and (options is None or (
                    (not options.include_globs or any(self._glob_pattern(pattern).match(name) for pattern in options.include_globs))
                    and not any(self._glob_pattern(pattern).match(name) for pattern in options.exclude_globs))))

    @staticmethod
    def _excluded_resources(parsed: ParsedResourceUri, uris: tuple[str, ...], gateway_id: str,
                            root: Path, query_path: Path, deadline: float) -> frozenset[FileEntryIdentity]:
        if not uris:
            return frozenset()
        query_parts, query_entry = _entry_identity(root.joinpath(*parsed.tail_segments[1:]), query_path)
        excluded: set[FileEntryIdentity] = set()
        for uri in uris:
            check_navigation_deadline(deadline)
            target = parse_resource_uri(uri, local_gateway_id=gateway_id)
            if (target.scope, target.scope_id, target.kind, target.gateway_authority) != (
                parsed.scope, parsed.scope_id, parsed.kind, parsed.gateway_authority,
            ) or target.tail_segments[0] != parsed.tail_segments[0]:
                raise ResourceUriResolveError("scope_mismatch", "排除资源不属于本次文件查询根")
            path = root.joinpath(*target.tail_segments[1:])
            identity = _entry_identity(path, _resolve_path(path))
            parts, entry = identity
            if parts[:len(query_parts)] != query_parts or entry[:len(query_entry)] != query_entry:
                raise ResourceUriResolveError("scope_mismatch", "排除资源不属于本次文件查询根")
            excluded.add(identity)
        return frozenset(excluded)

    def _search_items(
        self, root: Path, children: tuple[str, ...], parsed: ParsedResourceUri,
        node: ResourceNavigationNodeDTO, request: ResourceNavigationRequest, deadline: float,
        excluded: frozenset[FileEntryIdentity], subtrees: frozenset[FileEntryIdentity], resume: SearchPosition,
    ) -> Iterator[tuple[ResourceNavigationNodeDTO, SearchPosition]]:
        path = self._contained(root, children, parsed)
        candidates = self._walk(root, children, parsed, request, deadline, subtrees) if node.resource_shape == "directory" else iter(((parsed, path, FileObservation(self._stat(path)), _entry_identity(root.joinpath(*children), path)),))
        root_stat = path.stat()
        prefix = hashlib.sha256(str((root_stat.st_dev, root_stat.st_ino, root_stat.st_mtime_ns)).encode())
        prefix_checked = not resume.prefix
        index = 0
        fuzzy_query = request.query.casefold() if request.search_mode == "fuzzy" and request.query is not None else ""
        for child, child_path, metadata, identity in candidates:
            check_navigation_deadline(deadline)
            is_file = stat.S_ISREG(metadata.stat[2])
            if request.search_options is not None and request.search_options.files_only and not is_file:
                continue
            if identity in excluded:
                continue
            index += 1
            # 文件观察值和 ignore 版本足以识别可变前缀；不重复序列化每条命中正文。
            previous_prefix = prefix.hexdigest()
            prefix.update(json.dumps((child.display_uri, metadata), separators=(",", ":")).encode())
            current_prefix = prefix.hexdigest()
            if index <= resume.offset:
                continue
            if index == resume.offset + 1 and resume.prefix:
                if (current_prefix if resume.matches else previous_prefix) != resume.prefix:
                    raise ResourceFileOperationError("execution_failed", "目录已改变，不能沿旧 cursor 续页", reason="stale_cursor")
                prefix_checked = True
            name = "/".join(child.tail_segments[len(parsed.tail_segments):]) or parsed.tail_segments[-1]
            included = (is_file and is_subsequence(fuzzy_query, name.casefold()) if request.search_mode == "fuzzy"
                        else request.query in "/".join(child.tail_segments[1:]))
            if included and self._file_included(name, request):
                yield self._node(child, child_path), SearchPosition(index - 1, 0, previous_prefix)
        if not prefix_checked:
            raise ResourceFileOperationError("execution_failed", "目录已改变，旧 cursor 的位置不存在", reason="stale_cursor")

    @staticmethod
    def _opened_stat(path: Path) -> os.stat_result:
        # 核权前路径可能被替换。Webview 只能复用实际打开的文件版本。
        with native_io_path(path).open("rb") as stream:
            metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ResourceUriResolveError("capability_denied", "只能读取普通文件")
        return metadata

    @staticmethod
    def _stat(path: Path | os.DirEntry[str]) -> tuple[int, ...]:
        return ResourceNavigation._version(path.stat())

    @staticmethod
    def _version(metadata: os.stat_result) -> tuple[int, ...]:
        return metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns

    def _read(
        self, path: Path, filename: str, node: ResourceNavigationNodeDTO,
        request: ResourceNavigationRequest, deadline: float,
    ) -> ResourceNavigationResultDTO:
        # 字节预算覆盖跳过的行；不为读取登记身份、快照或 activation。
        data = self._read_bytes(path, request.max_bytes, deadline)
        media_type = _MEDIA_EXTENSIONS.get(Path(filename).suffix.lower()) if request.read_format == "auto" else None
        mime_type = mimetypes.guess_type("file" + Path(filename).suffix)[0] or "application/octet-stream"
        return self._read_content(data, node, request, deadline, media_type=media_type, mime_type=mime_type)

    def _read_bytes(
        self, path: Path, maximum: int, deadline: float, *,
        before: tuple[int, ...] | None = None,
    ) -> bytes:
        with native_io_path(path).open("rb") as stream:
            observed = self._version(os.fstat(stream.fileno()))
            check_navigation_deadline(deadline)
            data = stream.read(maximum + 1)
        check_navigation_deadline(deadline)
        # Windows 的路径 stat 可能以创建时间代替变更时间，同长度改写后恢复 mtime 仍须识别。
        current = self._opened_stat(path) if os.name == "nt" else path.stat()
        if self._version(current) != observed or (before is not None and self._stat(path) != before):
            raise ResourceFileOperationError("execution_failed", "文件在读取期间改变，请重新读取", reason="file_changed")
        return data

    def _read_content(
        self, data: bytes, node: ResourceNavigationNodeDTO, request: ResourceNavigationRequest, deadline: float,
        *, media_type: str | None, mime_type: str,
    ) -> ResourceNavigationResultDTO:
        check_navigation_deadline(deadline)
        truncated = len(data) > request.max_bytes
        if media_type is not None:
            if truncated:
                raise ResourceFileOperationError("output_limit_exceeded", "媒体原件超过读取字节上限，请显式增加 max_bytes", reason="file_byte_limit")
            result = ResourceNavigationResultDTO(
                node=node, content=base64.b64encode(data).decode("ascii"), content_encoding="base64",
                media_type=media_type, mime_type=mime_type,
            )
            # 媒体必须完整；不能裁剪 base64 后伪报有效原件。
            return self._response(result, request, deadline)
        try:
            content = codecs.getincrementaldecoder("utf-8")().decode(data[:request.max_bytes], final=not truncated)
        except UnicodeDecodeError as error:
            raise ResourceFileOperationError("invalid_encoding", "文件内容不是有效的 UTF-8 文本", reason="utf8") from error
        reason = "file_byte_limit" if truncated else None
        if request.line_offset is not None or request.max_lines is not None:
            lines = content.splitlines(keepends=True)
            start = (request.line_offset or 1) - 1
            if start >= len(lines) and (start > 0 or content):
                if truncated:
                    raise ResourceFileOperationError("output_limit_exceeded", "行起点超过本次读取字节窗口，请显式增加 max_bytes", reason="file_byte_limit")
                raise ResourceFileOperationError("execution_failed", "行起点超过文件行数", reason="invalid_range")
            end = start + request.max_lines if request.max_lines is not None else len(lines)
            if end < len(lines):
                truncated, reason = True, "line_limit"
            content = "".join(lines[start:end])
        result = ResourceNavigationResultDTO(
            node=node, content=content, content_encoding="utf-8", media_type="text",
            line_offset=request.line_offset, truncated=truncated, truncation_reason=reason,
        )
        if self._size(result) > request.max_response_bytes:
            # JSON 转义计入总响应，只裁完整字符并披露截断。
            low, high = 0, len(content)
            while low < high:
                check_navigation_deadline(deadline)
                middle = (low + high + 1) // 2
                candidate = result.model_copy(update={"content": content[:middle], "truncated": True,
                                                     "truncation_reason": "response_byte_limit"})
                if self._size(candidate) <= request.max_response_bytes:
                    low = middle
                else:
                    high = middle - 1
            result = result.model_copy(update={"content": content[:low], "truncated": True,
                                              "truncation_reason": "response_byte_limit"})
        return self._response(result, request, deadline)

    def _walk(
        self, root: Path, children: tuple[str, ...], parsed: ParsedResourceUri,
        request: ResourceNavigationRequest, deadline: float, subtrees: frozenset[FileEntryIdentity],
    ) -> Iterator[tuple[ParsedResourceUri, Path, FileObservation, FileEntryIdentity]]:
        pending: list[tuple[tuple[str, ...], IgnoreScope | None]] = [(children, None)]
        visited: set[Path] = set()
        scanned = 0
        remaining_ignore_bytes = request.max_bytes

        def read_ignore(parts: tuple[str, ...]) -> tuple[str, tuple[int, ...]] | None:
            nonlocal remaining_ignore_bytes
            candidate = root.joinpath(*parts)
            if not candidate.exists() and not candidate.is_symlink():
                return None
            check_navigation_deadline(deadline)
            file = self._contained(root, parts, parsed)
            before = self._stat(file)
            if not stat.S_ISREG(before[2]):
                raise ResourceFileOperationError("execution_failed", "ignore 规则不是普通文件", reason="invalid_ignore_file")
            data = self._read_bytes(file, remaining_ignore_bytes, deadline, before=before)
            if len(data) > remaining_ignore_bytes:
                raise ResourceFileOperationError("output_limit_exceeded", "ignore 规则累计读取超过 max_bytes", reason="ignore_byte_limit")
            remaining_ignore_bytes -= len(data)
            try:
                return data.decode("utf-8-sig"), before
            except UnicodeDecodeError as error:
                raise ResourceFileOperationError("invalid_encoding", "ignore 规则不是有效 UTF-8", reason="ignore_utf8") from error

        while pending:
            check_navigation_deadline(deadline)
            relative, scope = pending.pop()
            directory = self._contained(root, relative, parsed)
            if directory in visited:
                continue
            visited.add(directory)
            if request.operation == "search" and request.search_options is not None and request.search_options.ignore_mode == "respect":
                try:
                    scope = IgnoreScope.load(relative, scope, read_ignore)
                except IgnorePatternError as error:
                    raise ResourceFileOperationError("execution_failed", str(error), reason="invalid_ignore_pattern") from error
            before = directory.stat().st_mtime_ns
            bounded_children: list[os.DirEntry[str]] = []
            # Path.iterdir 在部分 Python 版本会先调用 listdir；scandir 才真正逐项消费。
            with os.scandir(directory) as children_stream:
                for child in children_stream:
                    check_navigation_deadline(deadline)
                    scanned += 1
                    if scanned > request.scan_limit:
                        raise ResourceFileOperationError("output_limit_exceeded", "目录扫描达到本次节点上限，请缩小目标范围", reason="scan_limit")
                    bounded_children.append(child)
            if directory.stat().st_mtime_ns != before:
                raise ResourceFileOperationError("execution_failed", "目录在枚举期间改变，请重新读取", reason="directory_changed")
            for child in sorted(bounded_children, key=lambda item: item.name):
                check_navigation_deadline(deadline)
                child_parts = (*relative, child.name)
                uri = resource_display_uri(
                    scope=parsed.scope, scope_id=parsed.scope_id, kind=parsed.kind,
                    tail_segments=(parsed.tail_segments[0], *child_parts),
                )
                name = "/".join(child_parts[len(children):])
                if request.search_options is not None and any(
                    self._glob_pattern(pattern).match(name) or self._glob_pattern(pattern).match(name + "/")
                    for pattern in request.search_options.exclude_globs
                ):
                    continue
                # 子根由自己的分支应用相对过滤及 ignore，不进入父根的扫描／输出配额。
                entry_path = root.joinpath(*child_parts)
                child_entry = directory / child.name
                metadata = child.stat(follow_symlinks=False)
                # 普通节点位于已核验的实际目录下；链接和 Windows reparse point 才需重解析。
                linked = stat.S_ISLNK(metadata.st_mode) or bool(
                    getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                )
                child_path = Path(os.path.realpath(child.path)) if linked else child_entry
                if subtrees and _entry_identity(entry_path, child_path) in subtrees:
                    continue
                if scope is not None and scope.excludes(child_parts, child.is_dir()):
                    continue
                if linked:
                    child_path = self._contained(root, child_parts, parsed)
                metadata = self._stat(child)
                if not (stat.S_ISDIR(metadata[2]) or stat.S_ISREG(metadata[2])):
                    raise ResourceUriResolveError("capability_denied", "资源只公布普通文件与目录")
                # 构造器已校验 URI；保留已知文件段，后续筛选不再反复解析同一地址。
                child_uri = replace(parsed, display_uri=uri, tail_segments=(parsed.tail_segments[0], *child_parts))
                if request.read_rules and not (self._read_allowed(request, child_uri)
                                               and self._read_allowed(request, child_uri, resolved=(root, child_path))):
                    continue
                # 仅校验续页前缀的可变视图，不作为文件内容 hash 或历史 revision。
                yield child_uri, child_path, FileObservation(metadata, scope.version if scope is not None else ()), _entry_identity(entry_path, child_path)
                if stat.S_ISDIR(metadata[2]):
                    pending.append((child_parts, scope))

    @staticmethod
    def _size(result: ResourceNavigationResultDTO) -> int:
        return len(result.model_dump_json().encode("utf-8"))

    def _response(self, result: ResourceNavigationResultDTO, request: ResourceNavigationRequest,
                  deadline: float, *, forwarded: bool = False) -> ResourceNavigationResultDTO:
        check_navigation_deadline(deadline)
        if request.binding_revision is not None and not forwarded:
            result = result.model_copy(update={"binding_revision": request.binding_revision})
        if request.binding_revision is not None and result.binding_revision != request.binding_revision:
            raise ResourceUriResolveError("unknown_resource", "资源响应与请求的确切修订不符")
        if result.truncated and result.coverage != "partial":
            result = result.model_copy(update={"coverage": "partial"})
        if self._size(result) > request.max_response_bytes:
            raise ResourceFileOperationError("output_limit_exceeded", "资源导航响应超过总字节上限", reason="response_byte_limit")
        check_navigation_deadline(deadline)
        return result

    @staticmethod
    def _encode_cursor(binding: str, position: SearchPosition) -> str:
        raw = json.dumps({"v": 2, "binding": binding, "offset": position.offset,
                          "matches": position.matches, "prefix": position.prefix}, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @staticmethod
    def _decode_cursor(cursor: str | None, binding: str) -> SearchPosition:
        if cursor is None:
            return SearchPosition(0, 0, "")
        try:
            value = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
        except (ValueError, UnicodeError) as error:
            raise ResourceFileOperationError("execution_failed", "文件导航 cursor 无效", reason="invalid_cursor") from error
        if (not isinstance(value, dict) or set(value) != {"v", "binding", "offset", "matches", "prefix"}
                or value["v"] != 2 or value["binding"] != binding
                or type(value["offset"]) is not int or value["offset"] < 0
                or type(value["matches"]) is not int or value["matches"] < 0
                or value["offset"] + value["matches"] == 0
                or not isinstance(value["prefix"], str) or len(value["prefix"]) != 64):
            raise ResourceFileOperationError("execution_failed", "cursor 与目标、操作或查询限制不一致", reason="invalid_cursor")
        return SearchPosition(value["offset"], value["matches"], value["prefix"])

    def _root(self, parsed: ParsedResourceUri) -> tuple[Path, tuple[str, ...]]:
        if parsed.kind == "files" and parsed.scope == "workspace" and self._workspace_root is not None:
            # 固定根已在装配时绑定；_contained 仍在每次访问时复核根和链接。
            return self._workspace_root, parsed.tail_segments[1:]
        if parsed.kind in {"files", "attachments"} and self._file_paths is not None:
            root_uri = resource_display_uri(scope=parsed.scope, scope_id=parsed.scope_id, kind=parsed.kind,
                                            tail_segments=parsed.tail_segments[:1])
            try:
                root, _uri = self._file_paths.resolve(root_uri)
            except ForbiddenError as error:
                raise ResourceUriResolveError("capability_denied", str(error)) from error
            return root, parsed.tail_segments[1:]
        if parsed.kind == "agent-spec" and parsed.scope == "workspace" and self._workspace_root is not None:
            return self._workspace_root, ("AGENTS.md",)
        if parsed.kind != "skills":
            raise ResourceUriResolveError("capability_denied", "该资源由领域 owner 访问，不公开文件树")
        if self._skill_root_resolver is not None:
            declared_root = self._skill_root_resolver(parsed)
            if declared_root is not None:
                return declared_root, parsed.tail_segments[1:]
        name = parsed.tail_segments[0]
        codex = parsed.scope == "workspace" and name.startswith(CODEX_WORKSPACE_SKILL_URI_PREFIX)
        if codex:
            name = name.removeprefix(CODEX_WORKSPACE_SKILL_URI_PREFIX)
            if name in {"", ".", ".."}:
                raise ResourceUriResolveError("unknown_resource", "Codex Skill 包名无效")
        collection = self._skill_collection(parsed.scope, codex=codex)
        root = collection / name
        if root.is_symlink() or not _resolve_path(root).is_relative_to(_resolve_path(collection)):
            raise ResourceUriResolveError("capability_denied", "Skill 包根越出固定根")
        if not root.is_dir():
            raise ResourceUriResolveError("unknown_resource", "Skill 包不存在")
        return _resolve_path(root), parsed.tail_segments[1:]

    def _skill_collection(self, scope: str, *, codex: bool = False) -> Path:
        if scope == "workspace" and self._workspace_root is not None:
            collection = self._workspace_root / (CODEX_WORKSPACE_SKILL_ROOT if codex else ".bkyd/skills")
        elif scope == "inline" and self._workspace_root is not None:
            collection = self._project_root / "resources" / "skills"
        elif scope == "gateway" and self._gateway_skills_root is not None:
            collection = self._gateway_skills_root
        else:
            raise ResourceUriResolveError("unknown_resource", "此 owner 未公布对应的 Skill 根")
        boundary = self._workspace_root if scope == "workspace" else (
            self._project_root if scope == "inline" else collection
        )
        if collection.is_symlink() or not _resolve_path(collection).is_relative_to(boundary):
            raise ResourceUriResolveError("capability_denied", "Skill 固定根越出 owner 边界")
        return collection

    def _contained(self, root: Path, children: tuple[str, ...], parsed: ParsedResourceUri) -> Path:
        resolved_root = _resolve_path(root)
        if resolved_root != root:
            raise ResourceUriResolveError("capability_denied", "固定资源根已被符号链接替换")
        path = _resolve_path(resolved_root.joinpath(*children))
        if not path.is_relative_to(resolved_root):
            raise ResourceUriResolveError("capability_denied", "文件节点越出已公布根")
        try:
            if parsed.kind == "attachments":
                self._file_paths.require_access(resolved_root.joinpath(*children), root_uri=file_uri_root(parsed.display_uri))
        except ForbiddenError as error:
            raise ResourceUriResolveError("capability_denied", str(error)) from error
        for depth in range(1, len(children)):
            ancestor = resolved_root.joinpath(*children[:depth])
            if ancestor.exists() and not ancestor.is_dir():
                raise ResourceUriResolveError("capability_denied", "单文件节点不允许追加子路径")
        if not path.exists():
            if parsed.kind == "files":
                raise ResourceFileOperationError("file_not_found", "目标文件不存在", reason="not_found")
            raise ResourceUriResolveError("unknown_resource", "资源不存在")
        return path

    @staticmethod
    def _node(
        parsed: ParsedResourceUri, path: Path, *, include_stat: bool = False, canonical_uri: str | None = None,
    ) -> ResourceNavigationNodeDTO:
        metadata = path.stat()
        mode = metadata.st_mode
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise ResourceUriResolveError("capability_denied", "资源只公布普通文件与目录")
        node = resource_navigation_node(parsed, resource_shape="directory" if stat.S_ISDIR(mode) else "file")
        result = ResourceNavigationNodeDTO.model_validate(node)
        if canonical_uri is not None:
            result = result.model_copy(update={"canonical_uri": canonical_uri})
        if include_stat:
            if parsed.kind == "files" and stat.S_ISREG(mode):
                with file_access(result.canonical_uri, "文件描述"):
                    metadata = ResourceNavigation._opened_stat(path)
            return result.model_copy(update={"stat": ResourceNavigationStatDTO(size=metadata.st_size,
                modified_at_ms=metadata.st_mtime_ns / 1_000_000,
                changed_at_ms=metadata.st_ctime_ns / 1_000_000)})
        return result
