"""一个运行图只保留当前执行最近一次预览，审批后一次性消费。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.agents.policy import parse_custom_tool_spec
from app.agents.policy.tool_capability import metadata_for_custom_tool
from app.core.config_sources import config_revision
from app.core.execution_admission_context import require_current_execution_admission
from app.core.execution_identity import require_current_gateway_id
from app.core.identifier import create_uuid_hex
from app.core.shielded_cleanup import run_sync_shielded
from app.services.infrastructure.config.assisted_models import (
    ModelActionPreview,
    run_model_probe,
    select_model_credential,
)
from app.services.infrastructure.config.assisted_plugins import plugin_fields
from app.services.infrastructure.config.assisted_settings import (
    WORKSPACE_SOURCE,
    Domain,
    SettingsChange,
    SettingsPreview,
    apply_settings,
    preview_settings,
    query_settings,
    save_model_credential,
)
from app.services.infrastructure.config.state import ConfigConflictError

if TYPE_CHECKING:
    from app.agents.custom_tools import CustomToolFactoryContext
    from app.domain.itemized.execution_admission import ExecutionAdmission
    from app.services.infrastructure.config_service import ConfigService


class SearchSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=128)
    domain: Domain | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=30)


class ReadSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: Domain | Literal["diagnostics"]
    identity: str = Field(min_length=1, max_length=160)
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None


class ApplySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class SettingsSession:
    def __init__(self, service: ConfigService, agent_id: str, usage_diagnostics: Callable[..., dict] | None = None) -> None:
        self.service = service
        self.agent_id = agent_id
        self.usage_diagnostics = usage_diagnostics
        self.pending: tuple[str, ExecutionAdmission, str, SettingsPreview | ModelActionPreview] | None = None

    def review(self, arguments: dict) -> str | None:
        admission = require_current_execution_admission()
        if self.pending is None or admission.execution_origin != "turn":
            return None
        gateway_id, owner, preview_id, preview = self.pending
        if (require_current_gateway_id("设置审批"), admission, arguments) != (
            gateway_id, owner, {"preview_id": preview_id}
        ):
            return None
        return json.dumps(preview.details, ensure_ascii=False)

    async def run(self, name: str, arguments: dict, context: CustomToolFactoryContext) -> dict:
        gateway_id = require_current_gateway_id("工作区设置")
        service = self.service
        with service.use_snapshot(service.get_active_snapshot()):
            policy = service.get_tool_policy_resolver(self.agent_id)
            enabled = service.resolve_agent_tool_policy(self.agent_id).enabled_extension_names

            def allowed(tool: str) -> bool:
                metadata = metadata_for_custom_tool(parse_custom_tool_spec({"tool_id": tool}))
                return tool in enabled and policy.resolve(metadata).execution_enabled

            if not allowed(name):
                raise ToolException("当前 Agent 已无权执行该设置工具")
            if name == "read_settings":
                start, end = arguments.pop("start"), arguments.pop("end")
                if arguments["domain"] == "diagnostics":
                    binding = context.invocation_context.thread_binding
                    if binding is None or self.usage_diagnostics is None:
                        raise ToolException("当前对话无法访问请求计量")
                    identity = arguments["identity"]
                    if identity != "recent" and not re.fullmatch("[0-9a-f]{32}", identity):
                        raise ToolException("请提供 recent 或请求计量中的 attempt_id")
                    try:
                        return await run_sync_shielded(
                            self.usage_diagnostics, gateway_id=gateway_id, session_id=binding.session_id,
                            thread_id=binding.thread_id, attempt_id=None if identity == "recent" else identity,
                            start=start, end=end,
                        )
                    except ValueError:
                        raise ToolException("请检查请求计量及时间范围，限最近 30 天内的连续 24 小时") from None
                if start is not None or end is not None:
                    raise ToolException("仅请求诊断支持时间范围")
            if name in {"search_settings", "read_settings"}:
                document = service.get_source_document(source_key=WORKSPACE_SOURCE, gateway_id=gateway_id)
                plugins = None
                if arguments.get("domain") in (None, "plugin") and allowed("read_settings"):
                    plugins = await plugin_fields(service, document, arguments.get("identity"))
                return query_settings(document, self.agent_id, plugins=plugins,
                                      plugin_writable=bool(plugins) and allowed("preview_settings") and allowed("apply_settings"),
                                      **arguments)
            admission = require_current_execution_admission()
            if admission.execution_origin != "turn":
                raise ToolException("设置变更需要用户在当前对话中确认")
            preview_id = create_uuid_hex(namespace="settings_preview") if name == "preview_settings" else arguments["preview_id"]
            operation_id = config_revision({"gateway": gateway_id, "session": admission.session_id, "thread": admission.thread_id,
                                             "execution": admission.execution_id, "agent": self.agent_id, "preview": preview_id})
            document = service.get_source_document(source_key=WORKSPACE_SOURCE, gateway_id=gateway_id,
                                                   idempotency_key=operation_id)
            if name == "preview_settings":
                if arguments.get("plugin") and not allowed("read_settings"):
                    raise ToolException("当前 Agent 已无权查看插件设置")
                preview = await preview_settings(service, document, self.agent_id, SettingsChange(**arguments), operation_id)
                self.pending = (gateway_id, admission, preview_id, preview)
                return {"preview_id": preview_id, **preview.details}
            binding_status = {}
            if document.edit is not None:
                saved = document
            else:
                if self.pending is None or self.review(arguments) is None or context.tool_approvals is None:
                    raise ToolException("缺少本次执行的用户确认，请重新预览")
                context.tool_approvals.consume(name, context.invocation_context.require_tool_call_id(), arguments)
                preview = self.pending[3]
                self.pending = None
                if isinstance(preview, ModelActionPreview):
                    request = preview.request
                    if (request.workspace_id, request.expected_active_revision, request.expected_active_digest, preview.baseline) != (
                        document.workspace_id, document.active_revision, document.active_digest, document.source_baseline,
                    ):
                        raise ConfigConflictError("模型操作所属活动配置已变化")
                    if preview.action.action != "credential":
                        try:
                            return await run_model_probe(service, preview, operation_id)
                        except OSError as error:
                            raise ToolException("模型探测未取得终态，请核对测试记录后重新确认") from error
                    selection = await select_model_credential(preview)
                    if selection["state"] != "selected":
                        return selection
                    binding_status = {"credential_bound": True, "verified": False}
                try:
                    if isinstance(preview, ModelActionPreview):
                        saved = await save_model_credential(service, document, preview, selection["reference"], operation_id)
                    else:
                        if preview.change.plugin and not (allowed("read_settings") and allowed("preview_settings")):
                            raise ToolException("当前 Agent 已无权查看或预览插件设置")
                        saved = await apply_settings(service, document, self.agent_id, preview, operation_id)
                except (ConfigConflictError, ValueError):
                    if binding_status:
                        return {**binding_status, "operation_id": operation_id, "state": "reference_failed", "saved": False}
                    raise
                except OSError:
                    saved = service.get_source_document(
                        source_key=WORKSPACE_SOURCE, gateway_id=gateway_id, idempotency_key=operation_id)
            if saved.edit is None:
                return {**binding_status, "operation_id": operation_id, "state": "unknown"}
            return {**binding_status, "operation_id": operation_id, "state": saved.edit.state, "saved": saved.edit.source_saved,
                    "imported": saved.edit.layer_imported, "restart_required": saved.status.restart_required,
                    "deferred_paths": saved.status.deferred_paths}


def _tool(context: CustomToolFactoryContext, name: str, schema: type[BaseModel], description: str) -> BaseTool:
    async def invoke(**arguments: object) -> dict:
        if context.settings_session is None:
            raise ToolException("工作区设置工具必须在已绑定的对话中运行")
        try:
            return await context.settings_session.run(name, schema.model_validate(arguments).model_dump(), context)
        except PermissionError as error:
            raise ToolException("当前调用没有匹配的用户授权") from error
        except ConfigConflictError as error:
            raise ToolException("配置基线冲突，请重新读取并预览") from error
        except ValueError as error:
            raise ToolException("设置或模型引用无效，请核对稳定 ID 及工作区设置页的校验结果") from error

    return StructuredTool.from_function(coroutine=invoke, name=name, args_schema=schema,
                                        description=description, handle_tool_error=True)


def create_search_settings_tool(context: CustomToolFactoryContext) -> BaseTool:
    return _tool(context, "search_settings", SearchSettings, "搜索当前工作区设置 Search settings、Provider、模型方案、Agent、派生任务与插件（plugin），返回稳定 ID。")


def create_read_settings_tool(context: CustomToolFactoryContext) -> BaseTool:
    return _tool(context, "read_settings", ReadSettings, "按稳定 ID 读取设置 Read settings 的有效值、来源、继承与待应用状态。diagnostics 用 recent 或 attempt_id 查询当前 Thread 请求失败与缓存用量 request errors and cache usage。")


def create_preview_settings_tool(context: CustomToolFactoryContext) -> BaseTool:
    return _tool(context, "preview_settings", SettingsChange, "预览单个插件字段（plugin 的 identity、field、value）或工作区 Provider、凭据绑定、模型发现或测试（model_action 单独确认）、模型、模型方案、Agent、自动命名、重命名推荐、消息预测或静默压缩设置 Preview settings，返回一次性 preview_id。")


def create_apply_settings_tool(context: CustomToolFactoryContext) -> BaseTool:
    return _tool(context, "apply_settings", ApplySettings, "提交本次设置预览 Apply settings。仅在用户确认后执行对应操作，返回实际状态。")
