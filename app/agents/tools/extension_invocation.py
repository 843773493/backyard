from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, AsyncExitStack
from typing import Any

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from jsonschema import ValidationError as JsonSchemaValidationError
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, ToolException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agents.model_tool_schema import (
    CallBoundStructuredTool,
    export_model_tool_json_schema,
    validate_model_tool_arguments,
)
from app.agents.tool_identity import (
    EXTENSION_TOOL_INVOKER_NAME,
    WORKSPACE_TOOL_REGISTRATION_METADATA,
)
from app.agents.tool_invocation_context import (
    ToolInvocationContext,
    tool_execution_boundary,
)
from app.core.failures import failure_detail
from app.schemas.internal_v2.mcp import McpInvocationReceipt
from app.services.infrastructure.mcp.extension_catalog import (
    ExtensionCatalogBindingError,
    ExtensionCatalogBindingRef,
    ExtensionTargetBinding,
    ExtensionTargetBindingInput,
    ExtensionTargetResolutionError,
    build_extension_catalog_binding,
    extension_schema_hash,
    payload_digest,
)
from app.services.infrastructure.mcp.invocation import (
    ExtensionExecutionTarget,
    McpResourceUse,
    extension_execution_scope,
    mcp_progress_scope,
)
from app.services.infrastructure.rollout_context.activation.common import (
    ResourceActivationStoreError,
)
from app.services.orchestration.message_stream.activities import (
    current_activity_runtime,
)


class CustomToolInvocationInput(BaseModel):
    """固定扩展工具入口参数。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    tool_name: str = Field(
        min_length=1,
        description="要调用的目标扩展工具名称；名称来自当前已生效的扩展目录或指引。",
    )
    arguments: dict[str, Any] = Field(
        description="传给目标扩展工具的参数对象；目标工具不需要参数时传空对象 {}。",
    )


def _normalize_arguments(arguments: dict[str, Any] | None) -> dict[str, Any]:
    if arguments is None:
        return {}
    if not isinstance(arguments, dict):
        raise ToolException(
            f"arguments 必须是 object，实际类型: {type(arguments).__name__}"
        )
    return arguments


def _validate_target_arguments(
    target_tool: BaseTool,
    arguments: dict[str, Any] | None,
) -> dict[str, Any]:
    normalized_arguments = _normalize_arguments(arguments)
    try:
        return validate_model_tool_arguments(target_tool, normalized_arguments)
    except (TypeError, ValueError, JsonSchemaValidationError) as error:
        detail = failure_detail(
            error, stage="extension-tool-arguments", label=f"扩展工具 {target_tool.name} 参数校验失败",
        )
        # 顶层参数名只按标识符表达；嵌套键和非标识符可能本身就是原生路径。
        violations: list[tuple[Sequence[str | int], str | None]] = []
        if isinstance(error, ValidationError):
            violations = [(item["loc"], item["type"]) for item in error.errors(
                include_input=False, include_context=False, include_url=False,
            )]
        elif isinstance(error, JsonSchemaValidationError):
            violations = [(list(error.absolute_path), error.validator if isinstance(error.validator, str) else None)]
        issues = [{"parameter": path[0] if path and isinstance(path[0], str) and path[0].isidentifier() else None,
                   "depth": len(path), "rule": rule} for path, rule in violations]
        raise ToolException(f"{detail}, issues={json.dumps(issues, ensure_ascii=False)}") from error


# 解析器返回当前 model-call 封存的扩展目录 binding ref。
ExtensionCatalogBindingResolver = Callable[[], ExtensionCatalogBindingRef]


def sealed_extension_catalog_binding_resolver(
    binding: ExtensionCatalogBindingRef,
) -> ExtensionCatalogBindingResolver:
    """把已封存的 binding ref 适配为 invoker 的 typed resolve 端口。"""

    def resolve() -> ExtensionCatalogBindingRef:
        return binding

    return resolve


def create_extension_catalog_resolver_from_tools(
    tools: Sequence[BaseTool],
) -> ExtensionCatalogBindingResolver:
    """从工具注册快照构造固定目录解析器；执行恢复使用 Saver 的持久解析器。"""
    entries: list[ExtensionTargetBindingInput] = []
    for tool_item in sorted(tools, key=lambda item: item.name):
        metadata = tool_item.metadata or {}
        server_id = metadata.get("mcp_server_id")
        entries.append(
            ExtensionTargetBindingInput(
                target_id=tool_item.name, origin="mcp" if server_id else "custom",
                server_id=server_id, input_schema=export_model_tool_json_schema(tool_item),
                connection_ref=metadata.get("mcp_connection_ref") if server_id else None,
                workspace_registration=metadata.get(WORKSPACE_TOOL_REGISTRATION_METADATA),
            )
        )
    binding = build_extension_catalog_binding(
        catalog_revision=payload_digest(
            [[entry.target_id, entry.origin, entry.server_id, entry.input_schema] for entry in entries],
            context="扩展工具封存目录", error_type=ExtensionCatalogBindingError,
        ),
        generation=1,
        targets=entries,
    )
    return sealed_extension_catalog_binding_resolver(binding)


def _assert_sealed_target_matches_registration(
    sealed_target: ExtensionTargetBinding,
    target_tool: BaseTool,
) -> None:
    """封存 target 与可执行注册身份不一致时显式失败，不回退 live 目录。"""
    metadata = getattr(target_tool, "metadata", None)
    registered_server_id = (
        metadata.get("mcp_server_id") if isinstance(metadata, dict) else None
    )
    registered_schema_hash = extension_schema_hash(export_model_tool_json_schema(target_tool))
    if registered_schema_hash != sealed_target.schema_hash:
        raise ExtensionTargetResolutionError(
            "sealed target 与可执行注册参数 schema 不一致: "
            f"tool_name={sealed_target.target_id!r}, sealed={sealed_target.schema_hash}, "
            f"registered={registered_schema_hash}"
        )
    expected_origin = "mcp" if sealed_target.server_id else "custom"
    registered_origin = "mcp" if registered_server_id else "custom"
    if expected_origin != registered_origin or (
        sealed_target.server_id is not None
        and registered_server_id != sealed_target.server_id
    ):
        raise ExtensionTargetResolutionError(
            "sealed target 与可执行注册身份不一致: "
            f"tool_name={sealed_target.target_id!r} "
            f"sealed_origin={sealed_target.origin!r} "
            f"sealed_server_id={sealed_target.server_id!r} "
            f"registered_origin={registered_origin!r} "
            f"registered_server_id={registered_server_id!r}"
        )
    if sealed_target.connection_ref != (metadata or {}).get("mcp_connection_ref"):
        raise ExtensionTargetResolutionError(
            f"sealed target 与可执行注册连接身份不一致: tool_name={sealed_target.target_id!r}"
        )
    if sealed_target.workspace_registration != (metadata or {}).get(WORKSPACE_TOOL_REGISTRATION_METADATA):
        raise ExtensionTargetResolutionError(
            f"sealed target 与 Workspace 当前工具注册代次不一致: tool_name={sealed_target.target_id!r}"
        )


async def _invoke_target_tool_without_nested_callbacks(
    target_tool: BaseTool,
    call_arguments: dict[str, Any],
    *, tool_call_id: str, envelope_name: str,
) -> Any:
    # 复用 BaseTool 的结果格式、错误策略与同步／异步执行；只隔离内层继承的事件回调。
    tool_input = {"type": "tool_call", "name": target_tool.name, "id": tool_call_id, "args": call_arguments} if tool_call_id else call_arguments
    result = await target_tool.ainvoke(tool_input, config={"callbacks": []})
    if isinstance(result, ToolMessage):
        if tool_call_id and result.tool_call_id != tool_call_id:
            raise RuntimeError("扩展工具返回了与原调用不一致的 tool_call_id")
        return result.model_copy(update={"name": envelope_name})
    return result


def create_extension_tool_invoker_tool(
    extension_tools: Sequence[BaseTool],
    *,
    is_tool_execution_enabled: Callable[[BaseTool], bool] | None = None,
    catalog_binding_resolver: ExtensionCatalogBindingResolver | None = None,
    invocation_context: ToolInvocationContext | None = None,
    target_resolver: Callable[[ExtensionTargetBinding, McpResourceUse | None], AbstractContextManager[ExtensionExecutionTarget]] | None = None,
) -> BaseTool:
    """创建固定扩展工具入口，按封存目录调用 MCP 或工作区自定义工具。"""
    tools_by_name: dict[str, BaseTool] = {}
    tool_names: set[str] = set()
    for extension_tool in extension_tools:
        if extension_tool.name in tool_names:
            raise ValueError(f"重复的扩展工具: {extension_tool.name}")
        tool_names.add(extension_tool.name)
        if target_resolver is None:
            tools_by_name[extension_tool.name] = extension_tool
    if catalog_binding_resolver is None:
        raise ValueError(
            "extension invoker 必须显式提供 sealed catalog binding resolver；"
            "无 binding 时 fail closed，禁止回退 live 目录解析"
        )

    async def invoke_extension_tool(
        tool_call_id: str, envelope_name: str, parameters: dict[str, Any], /,
    ) -> Any:
        resolved_tool_name = parameters["tool_name"]
        arguments = parameters.get("arguments")

        async with AsyncExitStack() as access:
            # 旧 tool call 只按封存 ref 解析；live 目录后续增删改
            # 不参与解析，缺失 target 显式 paired failure，不回退 live 目录。
            try:
                binding_ref = catalog_binding_resolver()
                sealed_target = binding_ref.resolve(resolved_tool_name)
                use = None
                if sealed_target.origin == "mcp" and invocation_context is not None:
                    thread = invocation_context.thread_binding
                    if thread is None:
                        raise ExtensionTargetResolutionError("MCP 缺少精确 Thread 归属")
                    operation_id = invocation_context.require_operation_id("mcp_call")
                    use = McpResourceUse(
                        # 持久占用归原 operation；Turn 收尾不能代替远端结果核实。
                        holder_id=operation_id,
                        operation_id=operation_id, session_id=thread.session_id, thread_id=thread.thread_id,
                        model_call_id=invocation_context.require_model_call_id(),
                        programmatic_parent_call_id=invocation_context.programmatic_parent_call_id,
                    )
                if sealed_target.origin == "mcp":
                    # 获取实际连接占用也属于本次调用，提交并复核暂停后才领取。
                    await access.enter_async_context(tool_execution_boundary(None))
                if target_resolver is not None:
                    execution = access.enter_context(target_resolver(sealed_target, use))
                    target_tool = execution.tool
                else:
                    target_tool = tools_by_name.get(resolved_tool_name)
                    execution = ExtensionExecutionTarget(target_tool) if target_tool is not None else None
                if target_tool is None:
                    raise ExtensionTargetResolutionError(
                        "sealed extension catalog binding 中的 target 缺少可执行注册: "
                        f"tool_name={resolved_tool_name!r} binding_id={binding_ref.binding_id}"
                    )
                _assert_sealed_target_matches_registration(sealed_target, target_tool)
            except (ExtensionCatalogBindingError, ResourceActivationStoreError) as error:
                return ToolMessage(content=str(error), status="error", name=envelope_name, tool_call_id=tool_call_id,
                                   response_metadata={"error_code": "tool_not_found"})
            if sealed_target.origin == "custom":
                await access.enter_async_context(tool_execution_boundary(target_tool))
            if is_tool_execution_enabled is not None and not is_tool_execution_enabled(
                target_tool
            ):
                # 权限撤销在执行点拒绝，并按 envelope 合同返回真实 paired result。
                return ToolMessage(content=f"扩展工具 {resolved_tool_name!r} 已被策略禁用", status="error",
                                   name=envelope_name, tool_call_id=tool_call_id,
                                   response_metadata={"error_code": "permission_denied"})

            from backyard_plugin_sdk.tool_ui import ToolUi

            from app.core.model_delta_context import get_current_model_delta_sink
            sink = get_current_model_delta_sink()
            if sink is not None and invocation_context is not None:
                raw_ui = (target_tool.metadata or {}).get("ui")
                await sink.bind_tool_ui(invocation_context.require_model_call_id(), tool_call_id,
                                        None if raw_ui is None else ToolUi.model_validate(raw_ui))
            try:
                call_arguments = _validate_target_arguments(target_tool, arguments)
            except ToolException as error:
                return ToolMessage(content=str(error), status="error", name=envelope_name, tool_call_id=tool_call_id,
                                   response_metadata={"error_code": "invalid_arguments"})
            binding_token = (
                invocation_context.set_extension_catalog_binding(binding_ref)
                if invocation_context is not None
                else None
            )
            activities = current_activity_runtime() if sealed_target.origin == "mcp" else None
            activity_id = None
            try:
                if activities is not None:
                    if invocation_context is None or sealed_target.connection_ref is None:
                        raise RuntimeError("MCP activity 缺少受信调用上下文或原连接身份")
                    activity_id = invocation_context.require_operation_id("mcp_call")
                    await activities.started(
                        activity_id=activity_id, kind="resource.operation", summary="MCP 调用执行中",
                        cancellable=True, resumable=False, side_effect_policy="external",
                        resource_refs=(sealed_target.connection_ref,),
                        detail={"resource_id": sealed_target.connection_ref, "operation": resolved_tool_name, "phase": "calling"},
                    )

                async def progress(value: float, total: float | None) -> None:
                    if activities is not None and activity_id is not None:
                        await activities.updated(
                            activity_id=activity_id, kind="resource.operation",
                            detail={"phase": "running", "progress": value, "total": total},
                        )

                assert execution is not None
                try:
                    with mcp_progress_scope(progress), extension_execution_scope(execution):
                        execution.started = True
                        result = await _invoke_target_tool_without_nested_callbacks(
                            target_tool, call_arguments, tool_call_id=tool_call_id, envelope_name=envelope_name,
                        )
                except (Exception, asyncio.CancelledError):
                    if activities is not None and activity_id is not None:
                        # SDK 已确认的回复继续沿原异常交付，不能改报远端结果未知。
                        confirmed = execution.result_confirmed
                        async def record_failure() -> None:
                            await activities.failed(
                                activity_id=activity_id, kind="resource.operation",
                                outcome="provider_error" if confirmed else "outcome_unknown",
                                summary="MCP 返回后调用失败" if confirmed else "MCP 调用结束，远端结果未确认",
                                detail={"phase": "ended", "code": "mcp_result_error" if confirmed else "mcp_outcome_unknown",
                                        "retryable": False},
                            )

                        await run_cleanup_shielded(record_failure)
                    raise
                unknown = isinstance(result, ToolMessage) and McpInvocationReceipt.from_artifact(result.artifact) is not None
                if sealed_target.origin != "mcp":
                    execution.result_confirmed = True
                if activities is not None and activity_id is not None:
                    failed = isinstance(result, ToolMessage) and result.status == "error"
                    if failed:
                        await activities.failed(
                            activity_id=activity_id, kind="resource.operation",
                            outcome="outcome_unknown" if unknown else "provider_error",
                            summary="MCP 远端结果未确认" if unknown else "MCP 返回业务错误",
                        )
                    else:
                        await activities.completed(activity_id=activity_id, kind="resource.operation", summary="MCP 调用已返回")
                return result
            finally:
                if invocation_context is not None and binding_token is not None:
                    invocation_context.reset_extension_catalog_binding(binding_token)

    description = (
        "调用工作区配置的扩展工具。"
        "当需要执行未直接出现在 tools 列表中的目标扩展工具时，必须真实调用本工具，"
        "不要在正文里复述或伪造调用。"
        "目标工具名称和参数来自 search_tools 返回的完整定义、当前已生效的扩展目录、AGENTS.md、SKILL.md 或普通说明文档。"
        '调用参数只有 tool_name 和 arguments，例如 {"tool_name": "<目标工具名>", "arguments": {}}。'
    )
    return CallBoundStructuredTool.from_function(
        coroutine=invoke_extension_tool,
        name=EXTENSION_TOOL_INVOKER_NAME,
        description=description,
        args_schema=CustomToolInvocationInput,
        handle_tool_error=True,
    )
