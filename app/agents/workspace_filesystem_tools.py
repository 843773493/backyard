import asyncio
import base64
import json
import time
from collections.abc import Callable
from functools import partial, update_wrapper
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

import httpx
from deepagents.backends.utils import (
    check_empty_content,
    format_content_with_line_numbers,
)
from deepagents.middleware.filesystem import (
    FilesystemMiddleware,
    FilesystemState,
    _check_fs_permission,
)
from deepagents.middleware.permissions import FilesystemPermission
from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolArg, StructuredTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.abstractions.resource_file_content import ResourceFileReader
from app.agents.file_read_ahead import (
    PreparedRead,
    WorkspaceReadTool,
    current_file_read,
)
from app.agents.middleware_prompts import FILESYSTEM_TOOL_DESCRIPTIONS
from app.agents.tool_invocation_context import tool_execution_boundary
from app.agents.tool_result_text import model_tool_message
from app.core.execution_identity import require_current_gateway_id
from app.core.execution_pause import current_execution_pause, recheck_execution_pause
from app.core.failures import (
    file_access_error_detail,
    mark_public_failure,
    report_failure,
)
from app.core.path_utils import is_resource_uri_input
from app.core.resource_uri import (
    ParsedResourceUri,
    ResourceUriGrammarError,
    parse_resource_uri,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.core.turn_execution_scope import (
    ScopeCancelledError,
    get_current_turn_execution_scope,
)
from app.protocol.federation import FederationError
from app.runtime.image_preparation import prepare_image
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationReadRule,
    ResourceNavigationRequest,
    ResourceNavigationResultDTO,
    ResourceNavigationSearchOptions,
)
from app.schemas.internal_v2.text_mutation import CreateText, EditText, TextMutation
from app.services.infrastructure.resource_platform.navigation_contract import (
    ResourceFileOperationError,
)
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    ResourceNavigation,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.workspace_files.text_mutation import (
    text_mutation_failure,
)
from app.services.infrastructure.workspace_files.text_owner import (
    WorkspaceTextMutationOwner,
)

GrepOutputMode = Literal["files_with_matches", "content", "count"]
DEFAULT_MAX_LINES = 2_000
class _ToolSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


def require_workspace_file_write_permission(
    target: ParsedResourceUri, permissions: list[FilesystemPermission] | None, native_path: str | None,
) -> None:
    # 目录绑定可以从不同层级开始，不能借更短的 URI 后缀绕过原生绝对路径拒绝规则。
    paths = ["/" + "/".join(target.tail_segments[1:])]
    if native_path is not None and target.kind == "files":
        paths.append(native_path)
    if any(_check_fs_permission(permissions or [], "write", path) == "deny" for path in paths):
        raise ResourceUriResolveError("capability_denied", "文件目标被当前工具写入规则拒绝")


class WorkspaceReadFileSchema(_ToolSchema):
    path: str = Field(
        description="A specific file path (workspace-relative or native) or a resource URI for a file. Use glob for directories."
    )
    line_offset: int = Field(
        default=1,
        ge=1,
        description="1-indexed line number to start reading from.",
    )
    max_lines: int | None = Field(
        default=None,
        ge=1,
        description="Maximum number of lines to return. Omit to use the bounded default.",
    )
    max_bytes: int = Field(default=16777216, ge=1, le=33554432)
    max_response_bytes: int = Field(default=25165824, ge=1024, le=50331648)
    timeout_ms: int = Field(default=10000, ge=1, le=30000)
    runtime: Annotated[object, InjectedToolArg]


class WorkspaceWriteFileSchema(_ToolSchema):
    file_path: str = Field(
        description="New file path relative to the workspace, an absolute path on this machine (including outside the workspace), or a writable file URI."
    )
    content: str = Field(description="Text content to write.")
    runtime: Annotated[object, InjectedToolArg]


class WorkspaceEditFileSchema(_ToolSchema):
    file_path: str = Field(
        description="Existing file path relative to the workspace, an absolute path on this machine (including outside the workspace), or a writable file URI."
    )
    old_string: str = Field(description="Exact text to replace.")
    new_string: str = Field(description="Replacement text; must differ from old_string.")
    replace_all: bool = Field(
        default=False,
        description="Replace every occurrence instead of requiring a unique match.",
    )
    runtime: Annotated[object, InjectedToolArg]


class _SearchSchema(_ToolSchema):
    limit: int = Field(default=100, ge=1, le=1000)
    cursor: str | None = Field(default=None, min_length=1, max_length=2048)
    runtime: Annotated[object, InjectedToolArg]


class WorkspaceGlobSchema(_SearchSchema):
    pattern: str | None = Field(default=None, min_length=1, description="省略时列目录第一层；非空模式递归查找文件。")
    path: str = Field(default=".", description="当前目标的相对／原生绝对路径或资源 URI。")
    ignore_mode: Literal["respect", "none"] = "respect"


class WorkspaceGrepSchema(_SearchSchema):
    pattern: str = Field(min_length=1, description="查询词；默认字面量。例：grep({\"pattern\":\"配置\"})。")
    path: str | None = None
    glob: str | None = Field(default=None, min_length=1)
    output_mode: GrepOutputMode = "files_with_matches"
    is_regex: bool = False
    case_mode: Literal["sensitive", "insensitive", "smart"] = "sensitive"
    ignore_mode: Literal["respect", "none"] = "respect"
    context_lines: int = Field(default=0, ge=0, le=100)


def _path_error(
    tool_name: str,
    runtime: ToolRuntime[None, FilesystemState],
    error: OSError | RuntimeError | ValueError | httpx.HTTPError | FederationError,
) -> ToolMessage:
    if isinstance(error, ResourceFileOperationError):
        content = json.dumps(error.detail(), ensure_ascii=False)
    elif isinstance(error, FederationError):
        content = json.dumps({"owner": "federation", **error.to_wire()}, ensure_ascii=False)
    elif isinstance(error, (ResourceUriGrammarError, ResourceUriResolveError)):
        content = json.dumps({
            "owner": "resource_uri_grammar" if isinstance(error, ResourceUriGrammarError) else "resource_uri_resolver",
            "code": error.reason_code, "message": str(error),
        }, ensure_ascii=False)
    elif tool_name in {"read_file", "glob", "grep"} and isinstance(error, (OSError, httpx.HTTPError)):
        content = json.dumps({
            "owner": "resource_file_operations", "code": "execution_failed",
            "reason": "filesystem" if isinstance(error, OSError) else "transport",
            "type": type(error).__name__, "errno": getattr(error, "errno", None),
            "message": file_access_error_detail(error) if isinstance(error, OSError) else report_failure(
                error, detail="文件导航传输失败"
            ),
        }, ensure_ascii=False)
    else:
        content = f"Error: {error}"
    return ToolMessage(
        content=content,
        name=tool_name,
        tool_call_id=runtime.tool_call_id,
        status="error",
    )


def _read_navigation_message(
    result: ResourceNavigationResultDTO, runtime: ToolRuntime[None, FilesystemState], max_response_bytes: int,
) -> ToolMessage:
    """普通文件 owner 的读取结果投影为既有模型文本或媒体合同。"""
    if result.content is None:
        raise ValueError("文件 owner 未返回读取内容")
    metadata = {"resource_navigation": result.model_dump(exclude={"content", "entries"})}
    if result.content_encoding == "base64":
        content, mime_type = result.content, result.mime_type
        blocks = []
        if result.media_type == "image":
            preview = prepare_image(BytesIO(base64.b64decode(content, validate=True)))
            content = base64.b64encode(preview.data).decode("ascii")
            mime_type = preview.content_type
            blocks.append({"type": "text", "text": f"已读取图像：{result.node.uri}"})
        blocks.append({"type": result.media_type, "base64": content, "mime_type": mime_type})
        message = ToolMessage(
            content_blocks=blocks,
            name="read_file", tool_call_id=runtime.tool_call_id, status="success",
            additional_kwargs={**metadata, "read_file_path": result.node.uri, "read_file_media_type": mime_type},
        )
        if len(message.model_dump_json().encode()) > max_response_bytes:
            raise ResourceFileOperationError("output_limit_exceeded", "媒体工具结果超过响应字节上限", reason="response_byte_limit")
        return message
    content = (check_empty_content(result.content) if not result.truncated else None) or format_content_with_line_numbers(
        result.content, start_line=result.line_offset or 1,
    )
    def message_for(text: str, reason: str | None) -> ToolMessage:
        if reason is not None:
            text += f"\n[内容已截断：{reason}；目标 {result.node.uri}。按行继续或显式增加字节预算。]"
        return ToolMessage(content=text, name="read_file", tool_call_id=runtime.tool_call_id,
                           status="success", additional_kwargs=metadata)

    message = message_for(content, result.truncation_reason)
    if len(message.model_dump_json().encode()) <= max_response_bytes:
        return message
    metadata["resource_navigation"].update(truncated=True, truncation_reason="response_byte_limit")
    low, high = 0, len(content)
    while low < high:
        middle = (low + high + 1) // 2
        if len(message_for(content[:middle], "response_byte_limit").model_dump_json().encode()) <= max_response_bytes:
            low = middle
        else:
            high = middle - 1
    message = message_for(content[:low], "response_byte_limit")
    if len(message.model_dump_json().encode()) > max_response_bytes:
        raise ResourceFileOperationError("output_limit_exceeded", "响应预算不足以容纳读取回执", reason="response_byte_limit")
    return message


def _validate_glob_pattern(pattern: str) -> None:
    normalized = pattern.replace("\\", "/")
    if ".." in PurePosixPath(normalized).parts:
        raise ValueError("glob 模式不能包含越界路径段")


def configure_workspace_filesystem_tools(
    middleware: FilesystemMiddleware,
    *,
    workspace_root: Path,
    resource_navigation: ResourceNavigation,
    text_mutations: WorkspaceTextMutationOwner,
    artifact_reader: ResourceFileReader | None = None,
    response_byte_limit: int = 50 * 1024,
) -> None:
    """普通目录和文件读取交共享 owner；产物继续交其独立业务 owner。"""

    if artifact_reader is None:
        def deny_artifact(_uri: str, _max_bytes: int):
            error = PermissionError("产物读取缺少当前 SessionThread capability")
            raise mark_public_failure(error, str(error))
        artifact_reader = deny_artifact

    def sync_read_file(
        path: str,
        runtime: ToolRuntime[None, FilesystemState],
        line_offset: int = 1,
        max_lines: int | None = None,
        max_bytes: int = 16777216, max_response_bytes: int = 25165824, timeout_ms: int = 10000,
    ) -> ToolMessage:
        deadline = time.monotonic() + timeout_ms / 1000
        try:
            gateway_id = require_current_gateway_id("read_file")
            uri = resource_navigation.input_uri(path)
            request = read_request(uri, line_offset, max_lines, max_bytes, max_response_bytes, timeout_ms)
            result = resource_navigation.navigate_sync(
                request, local_gateway_id=gateway_id, artifact_reader=artifact_reader, deadline=deadline,
            )
            message = _read_navigation_message(result, runtime, max_response_bytes)
            if time.monotonic() >= deadline:
                raise TimeoutError
            return message
        except (TimeoutError, httpx.TimeoutException):
            return _path_error("read_file", runtime, ResourceFileOperationError(
                "output_limit_exceeded", "文件读取超过本次总期限", reason="deadline",
            ))
        except (OSError, RuntimeError, ValueError, httpx.HTTPError, FederationError) as error:
            return _path_error("read_file", runtime, error)


    def read_rules() -> tuple[ResourceNavigationReadRule, ...]:
        return tuple(ResourceNavigationReadRule(paths=tuple(rule.paths), mode=rule.mode)
                     for rule in middleware._permissions if "read" in rule.operations)

    def read_request(uri: str, line_offset: int, max_lines: int | None, max_bytes: int,
                     max_response_bytes: int, timeout_ms: int) -> ResourceNavigationRequest:
        return ResourceNavigationRequest(
            uri=uri, operation="read", read_format="auto", line_offset=line_offset, read_rules=read_rules(),
            max_lines=max_lines or DEFAULT_MAX_LINES, max_bytes=max_bytes,
            max_response_bytes=max_response_bytes, timeout_ms=timeout_ms,
        )

    async def prepare_read(
        tool: WorkspaceReadTool, arguments: dict[str, object], tool_deadline: float | None,
        permitted: Callable[[], bool],
    ) -> PreparedRead | None:
        if "runtime" in arguments or (pause := current_execution_pause()) and pause.requested:
            return None
        try:
            options = WorkspaceReadFileSchema.model_validate({**arguments, "runtime": None})
        except ValidationError:
            # 非法参数仍由原工具框架拒绝，不提前产生结果。
            return None
        deadline = time.monotonic() + options.timeout_ms / 1000
        if tool_deadline is not None:
            deadline = min(deadline, tool_deadline)
        gateway_id = require_current_gateway_id("read_file")
        async with tool_execution_boundary(tool), asyncio.timeout(max(0, deadline - time.monotonic())):
            parsed = await asyncio.to_thread(resource_navigation.workspace_text_target, options.path, gateway_id)
            if parsed is None:
                return None
            request = read_request(parsed.display_uri, options.line_offset, options.max_lines, options.max_bytes,
                                   options.max_response_bytes, options.timeout_ms)
            version = await asyncio.to_thread(
                resource_navigation.workspace_read_version, parsed, request, inline_limit=response_byte_limit,
            )
            if version is None or not permitted() or pause and pause.requested or request.read_rules != read_rules():
                return None
            if scope := get_current_turn_execution_scope():
                scope.raise_if_cancelled()
            try:
                result = await resource_navigation.navigate(
                    request, local_gateway_id=gateway_id, deadline=deadline, pre_read_version=version,
                )
            except ResourceFileOperationError as error:
                if error.reason != "file_changed":
                    raise
                result = None
            return PreparedRead(result, version, deadline, permitted)

    async def async_read_file(
        path: str,
        runtime: ToolRuntime[None, FilesystemState],
        line_offset: int = 1,
        max_lines: int | None = None,
        max_bytes: int = 16777216, max_response_bytes: int = 25165824, timeout_ms: int = 10000,
    ) -> ToolMessage:
        deadline = time.monotonic() + timeout_ms / 1000
        try:
            gateway_id = require_current_gateway_id("read_file")
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                task = current_file_read.get()
                prepared = await task if task is not None else None
                if prepared is not None:
                    deadline = min(deadline, prepared.deadline)
                    await recheck_execution_pause()
                    if scope := get_current_turn_execution_scope():
                        scope.raise_if_cancelled()
                # 等待预读或暂停期间，路径、链接和读取规则都可能改变。
                uri = path if is_resource_uri_input(path) else await asyncio.to_thread(resource_navigation.input_uri, path)
                request = read_request(uri, line_offset, max_lines, max_bytes, max_response_bytes, timeout_ms)
                result = None
                if prepared is not None:
                    parsed = parse_resource_uri(uri, local_gateway_id=gateway_id)
                    if prepared.result is not None and prepared.result.node.uri == parsed.display_uri:
                        version = await asyncio.to_thread(
                            resource_navigation.workspace_read_version, parsed, request, inline_limit=response_byte_limit,
                        )
                        if version == prepared.version:
                            result = prepared.result
                    if not prepared.permitted():
                        raise ResourceUriResolveError("capability_denied", "文件工具权限或检查策略已变化")
                    # 版本核验在线程池执行，期间若规则变动，让正式读取按新规则重新准入。
                    if request.read_rules != (current_rules := read_rules()):
                        request = request.model_copy(update={"read_rules": current_rules})
                        result = None
                if result is None:
                    result = await resource_navigation.navigate(
                        request, local_gateway_id=gateway_id, artifact_reader=artifact_reader, deadline=deadline,
                    )
                message = await run_sync_shielded(_read_navigation_message, result, runtime, max_response_bytes)
                if time.monotonic() >= deadline:
                    raise TimeoutError
                return message
        except ScopeCancelledError:
            raise
        except (TimeoutError, httpx.TimeoutException):
            return _path_error("read_file", runtime, ResourceFileOperationError(
                "output_limit_exceeded", "文件读取超过本次总期限", reason="deadline",
            ))
        except (OSError, RuntimeError, ValueError, httpx.HTTPError, FederationError) as error:
            return _path_error("read_file", runtime, error)

    def authorize_write(uri: str, native_path: str | None) -> None:
        require_workspace_file_write_permission(parse_resource_uri(uri), middleware._permissions, native_path)

    def mutation_message(tool_name: str, result: dict[str, object], runtime: ToolRuntime[None, FilesystemState]) -> ToolMessage:
        return ToolMessage(content=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                           name=tool_name, tool_call_id=runtime.tool_call_id, status=result["status"])

    def mutate_file(tool_name: str, request: TextMutation, runtime: ToolRuntime[None, FilesystemState]) -> ToolMessage:
        try:
            result = text_mutations.execute(request, authorize=authorize_write)
        except (OSError, RuntimeError, ValueError) as error:
            result = text_mutation_failure(error)
        return mutation_message(tool_name, result, runtime)

    async def mutate_file_async(tool_name: str, request: TextMutation, runtime: ToolRuntime[None, FilesystemState]) -> ToolMessage:
        try:
            result = await text_mutations.execute_async(request, authorize=authorize_write)
        except (OSError, RuntimeError, ValueError) as error:
            result = text_mutation_failure(error)
        return mutation_message(tool_name, result, runtime)

    def sync_write_file(file_path: str, content: str,
                        runtime: ToolRuntime[None, FilesystemState]) -> ToolMessage:
        return mutate_file("write_file", CreateText(target=file_path, content=content), runtime)

    async def async_write_file(file_path: str, content: str,
                               runtime: ToolRuntime[None, FilesystemState]) -> ToolMessage:
        return await mutate_file_async("write_file", CreateText(target=file_path, content=content), runtime)

    def sync_edit_file(file_path: str, old_string: str, new_string: str,
                       runtime: ToolRuntime[None, FilesystemState], replace_all: bool = False) -> ToolMessage:
        return mutate_file("edit_file", EditText(target=file_path, old_string=old_string, new_string=new_string,
            replace_all=replace_all), runtime)

    async def async_edit_file(file_path: str, old_string: str, new_string: str,
                              runtime: ToolRuntime[None, FilesystemState], replace_all: bool = False) -> ToolMessage:
        return await mutate_file_async("edit_file", EditText(target=file_path, old_string=old_string, new_string=new_string,
            replace_all=replace_all), runtime)

    search_byte_limit = min(32 * 1024, response_byte_limit)

    def search_request(
        tool_name: str, runtime: ToolRuntime[None, FilesystemState], pattern: str | None, path: str | None,
        glob: str | None, output_mode: GrepOutputMode, limit: int, cursor: str | None,
        is_regex: bool, case_mode: Literal["sensitive", "insensitive", "smart"],
        ignore_mode: Literal["respect", "none"], context_lines: int,
    ) -> ResourceNavigationRequest:
        if pattern == "" or (tool_name == "grep" and pattern is None):
            raise ValueError('提供非空 pattern，例如 grep({"pattern":"配置"})；glob({})可列目录。')
        if tool_name == "glob" and pattern is not None:
            _validate_glob_pattern(pattern)
        uri = resource_navigation.input_uri(path or ".")
        overview = tool_name == "glob" and pattern is None
        # 资源端按紧凑 JSON 逐项计费。只扣除将被实际结果替换的 null 四个字节。
        empty = model_tool_message(ToolMessage(content="null", name=tool_name, tool_call_id=runtime.tool_call_id))
        return ResourceNavigationRequest(
            uri=uri, operation="list" if overview else "search", query=pattern,
            search_mode="path" if overview else "glob" if tool_name == "glob" else "content",
            file_glob=glob, limit=limit, cursor=cursor, timeout_ms=10000, scan_limit=50000,
            max_response_bytes=search_byte_limit, max_bytes=10 * 1024 * 1024, max_snippet_bytes=512,
            response_envelope_bytes=len(empty.model_dump_json().encode()) - len(b"null") - 2,
            read_rules=read_rules(),
            search_options=None if overview else ResourceNavigationSearchOptions(
                ignore_mode=ignore_mode, content_output=output_mode if tool_name == "grep" else "content",
                is_regex=is_regex, case_mode=case_mode, context_lines=context_lines),
        )

    def search_message(tool_name: str, result: ResourceNavigationResultDTO,
                       runtime: ToolRuntime[None, FilesystemState]) -> ToolMessage:
        message = ToolMessage(content=result.model_dump_json(), name=tool_name,
            tool_call_id=runtime.tool_call_id, status="success")
        if len(model_tool_message(message).model_dump_json().encode()) > search_byte_limit:
            raise ResourceFileOperationError("output_limit_exceeded", "搜索回执超过最终字节预算", reason="response_byte_limit")
        return message

    def sync_search(
        runtime: ToolRuntime[None, FilesystemState], pattern: str | None = None, path: str | None = None,
        glob: str | None = None, output_mode: GrepOutputMode = "files_with_matches",
        limit: int = 100, cursor: str | None = None, is_regex: bool = False,
        case_mode: Literal["sensitive", "insensitive", "smart"] = "sensitive",
        ignore_mode: Literal["respect", "none"] = "respect", context_lines: int = 0, *, tool_name: str,
    ) -> ToolMessage:
        deadline = time.monotonic() + 10
        try:
            gateway_id = require_current_gateway_id(tool_name)
            request = search_request(tool_name, runtime, pattern, path, glob, output_mode, limit, cursor,
                                     is_regex, case_mode, ignore_mode, context_lines)
            result = resource_navigation.navigate_sync(request, local_gateway_id=gateway_id,
                artifact_reader=artifact_reader, deadline=deadline)
            return search_message(tool_name, result, runtime)
        except (OSError, RuntimeError, ValueError, httpx.HTTPError, FederationError) as error:
            return _path_error(tool_name, runtime, error)

    async def async_search(
        runtime: ToolRuntime[None, FilesystemState], pattern: str | None = None, path: str | None = None,
        glob: str | None = None, output_mode: GrepOutputMode = "files_with_matches",
        limit: int = 100, cursor: str | None = None, is_regex: bool = False,
        case_mode: Literal["sensitive", "insensitive", "smart"] = "sensitive",
        ignore_mode: Literal["respect", "none"] = "respect", context_lines: int = 0, *, tool_name: str,
    ) -> ToolMessage:
        deadline = time.monotonic() + 10
        try:
            gateway_id = require_current_gateway_id(tool_name)
            request = await asyncio.to_thread(search_request, tool_name, runtime, pattern, path, glob, output_mode,
                limit, cursor, is_regex, case_mode, ignore_mode, context_lines)
            result = await resource_navigation.navigate(request, local_gateway_id=gateway_id,
                artifact_reader=artifact_reader, deadline=deadline)
            return search_message(tool_name, result, runtime)
        except (OSError, RuntimeError, ValueError, httpx.HTTPError, FederationError) as error:
            return _path_error(tool_name, runtime, error)

    activities = {
        "read_file": {"category": "read", "target_field": "path",
                      "running": {"zh-cn": "正在读取文件", "en": "Reading files"}},
        "write_file": {"category": "write", "target_field": "file_path",
                      "running": {"zh-cn": "正在写入文件", "en": "Writing files"}},
        "edit_file": {"category": "edit", "target_field": "file_path",
                      "running": {"zh-cn": "正在编辑代码", "en": "Editing code"}},
        "glob": {"category": "glob", "target_field": "pattern",
                      "running": {"zh-cn": "正在查找文件", "en": "Finding files"}},
        "grep": {"category": "grep", "target_field": "pattern",
                      "running": {"zh-cn": "正在搜索内容", "en": "Searching content"}},
    }
    replacements = {
        "read_file": (sync_read_file, async_read_file, WorkspaceReadFileSchema),
        "write_file": (sync_write_file, async_write_file, WorkspaceWriteFileSchema),
        "edit_file": (sync_edit_file, async_edit_file, WorkspaceEditFileSchema),
        "glob": (update_wrapper(partial(sync_search, tool_name="glob"), sync_search), update_wrapper(partial(async_search, tool_name="glob"), async_search), WorkspaceGlobSchema),
        "grep": (update_wrapper(partial(sync_search, tool_name="grep"), sync_search), update_wrapper(partial(async_search, tool_name="grep"), async_search), WorkspaceGrepSchema),
    }
    middleware.tools = [tool for tool in middleware.tools if tool.name != "ls"]
    for index, tool in enumerate(middleware.tools):
        replacement = replacements.get(tool.name)
        if replacement is None:
            continue
        sync_implementation, async_implementation, schema = replacement
        tool_type = WorkspaceReadTool if schema is WorkspaceReadFileSchema else StructuredTool
        middleware.tools[index] = tool_type.from_function(
            name=tool.name,
            metadata={"ui": {"activity": activities[tool.name]},
                      "backyard_read_only": tool.name in {"read_file", "glob", "grep"},
                      "backyard_parallel_safe": tool.name in {"read_file", "glob", "grep"}},
            description=FILESYSTEM_TOOL_DESCRIPTIONS[tool.name],
            func=sync_implementation,
            coroutine=async_implementation,
            infer_schema=False,
            args_schema=schema,
            **({"prepare_read": prepare_read} if tool_type is WorkspaceReadTool else {}),
        )


__all__ = [
    "WorkspaceEditFileSchema",
    "WorkspaceGlobSchema",
    "WorkspaceGrepSchema",
    "WorkspaceReadFileSchema",
    "WorkspaceWriteFileSchema",
    "configure_workspace_filesystem_tools",
]
