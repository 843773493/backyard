"""一个运行图只保留当前执行最近一次预览，提交时一次性消费。"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlencode

import httpx
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from app.agents.tool_invocation_context import bind_settings_operation
from app.agents.tool_result_text import ToolFailure, require_tool_permissions
from app.core.config_sources import config_revision
from app.core.execution_admission_context import require_current_execution_admission
from app.core.execution_identity import require_current_gateway_id
from app.core.identifier import create_uuid_hex
from app.core.job_context import get_current_model_plan_binding
from app.core.phase_observer import observe_phase
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.gateway.config import (
    GatewayConfigSourceDocumentDTO,
    GatewayConfigSourceEditRequest,
    GatewayConfigSourcePreflightDTO,
    GatewayConfigSourcesDTO,
)
from app.schemas.gateway.plugin_installation import (
    InstallPluginRequest,
    PluginInstallOperationDTO,
    PluginInstallOperationRequest,
    PluginInventoryResultDTO,
)
from app.schemas.gateway.service_plugin import (
    PluginConfigurationFieldsRequest,
    PluginTarget,
    RestartPluginRequest,
)
from app.schemas.internal_v2.config import (
    ConfigDefinitionSyncExportDTO,
    ConfigDefinitionSyncPreviewDTO,
    ConfigDefinitionSyncRequest,
    ConfigSourceDocumentDTO,
    ConfigSourceEditRequest,
    ConfigSourcePreflightDTO,
    ConfigSourcesDTO,
)
from app.schemas.internal_v2.mcp import McpRegistrationRequestDTO, McpWorkspaceTargetDTO
from app.services.infrastructure.client_actions import request_client_action
from app.services.infrastructure.config.assisted_models import (
    ModelActionPreview,
    model_settings,
    provider_models,
    run_model_probe,
    select_model_credential,
)
from app.services.infrastructure.config.assisted_plugins import (
    PluginAction,
    PluginActionPreview,
    edit_plugin_binding,
    installed_plugin_settings,
    plugin_fields,
    restart_evidence,
    validate_plugin_edit,
    verify_plugin_install_source,
)
from app.services.infrastructure.config.assisted_search import (
    owner_fields,
    search_pages,
    source_results,
)
from app.services.infrastructure.config.assisted_settings import (
    WORKSPACE_SOURCE,
    DefinitionImport,
    Domain,
    SettingsChange,
    SettingsPreview,
    apply_settings,
    edit_text,
    field_edits,
    preview_settings,
    query_settings,
)
from app.services.infrastructure.config.assisted_settings_drafts import (
    SettingsDraft,
    merge_settings_change,
    remove_settings_field,
)
from app.services.infrastructure.config.assisted_settings_receipts import (
    SettingsOperation,
    SettingsTarget,
    request_settings_owner,
)
from app.services.infrastructure.config.setting_fields import (
    declared_fields,
    field_revision,
    parts,
    plugin_identity,
    search_source_fields,
    source_scope,
)
from app.services.infrastructure.config.source_document import (
    parse_source_text,
    set_source_value,
)
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.gateway_client_common import GatewayCall
from app.services.infrastructure.gateway_plugin_management import PluginOperationUnknown
from app.services.infrastructure.mcp.registrations import (
    AgentRegistrationOrigin,
    RegistrationNotActive,
)
from configs.inheritance.values import json_pointer

if TYPE_CHECKING:
    from langchain_core.messages import AIMessage, ToolCall

    from app.abstractions.tool_selection import ToolSelectionReader
    from app.agents.custom_tools import CustomToolFactoryContext
    from app.domain.itemized.execution_admission import ExecutionAdmission
    from app.services.infrastructure.config_service import ConfigService


_WORKSPACE_OBJECTS = ("model", "provider", "agent", "model_plan", "task")


class SearchSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=128)
    cursor: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    domain: Domain | Literal["client", "clients", "mcp", "definitions", "plugin_field"] | None = None
    client_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    target: SettingsTarget | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=30)


class ReadSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: Domain | Literal["context", "diagnostics", "draft", "client", "mcp", "definitions", "plugin_installation", "plugin_field"]
    client_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    identity: str = Field(min_length=1, max_length=2048, description="目录对象使用 search_settings 命中的 id，字段使用完整 JSON Pointer")
    target: SettingsTarget | None = None
    revision: str | None = Field(default=None, max_length=256, description="查询返回的修订，保存后失效。如需复查使用回执的 read_revisions 或重新搜索。")
    draft_revision: int | None = Field(default=None, ge=1)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None


@dataclass(frozen=True)
class RegistrationPreview:
    request: McpRegistrationRequestDTO
    details: dict


@dataclass(frozen=True)
class ClientPreview:
    client_ref: str
    payload: dict
    details: dict


@dataclass(frozen=True)
class SourcePreview:
    action: PluginAction | SettingsChange | DefinitionImport
    scope: Literal["workspace", "gateway", "template"]
    target: SettingsTarget
    source_key: str
    request: ConfigSourceEditRequest | GatewayConfigSourceEditRequest
    details: dict


Preview = SettingsPreview | ModelActionPreview | PluginActionPreview | ClientPreview | SourcePreview | RegistrationPreview


class ApplySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class SettingsToolError(ToolException):
    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


def _installation_result(receipt: PluginInstallOperationDTO, connection: str | None) -> dict:
    result = {"operation_id": receipt.operation_id, "state": receipt.status, "gateway_id": receipt.gateway_id,
              "artifact": receipt.artifact.model_dump(mode="json", exclude={"path"}), "error": receipt.error}
    if receipt.status in {"pending", "running", "unknown"}:
        target = SettingsTarget(scope="gateway", gateway_id=receipt.gateway_id, gateway_connection_id=connection)
        result["next_action"] = {"tool": "read_settings", "arguments": {
            "domain": "plugin_installation", "identity": receipt.operation_id,
            "target": target.model_dump(exclude_none=True),
        }}
    return result


class SettingsSession:
    def __init__(
        self, service: ConfigService, agent_id: str, selection: ToolSelectionReader,
        usage_diagnostics: Callable[..., dict] | None = None,
    ) -> None:
        self.selection = selection
        self.service = service
        self._owner_request = partial(request_settings_owner, service)
        self.agent_id = agent_id
        self.usage_diagnostics = usage_diagnostics
        self.pending: tuple[str, ExecutionAdmission, str, Preview] | None = None
        self.draft: SettingsDraft | None = None
        self.finalized_draft: tuple[str, int] | None = None
        self._editing = asyncio.Lock()
        self._issuing_model: tuple[str, tuple[str, str] | None] | None = None

    def bind_issuing_model(self, model_call_id: str, candidate: tuple[str, str] | None) -> None:
        # 每个图只保留最新一批调用的原身份。恢复或跨批次时宁可未知，不能用方案首项代替。
        self._issuing_model = (model_call_id, candidate)

    def _context(self, context: CustomToolFactoryContext, gateway_id: str, identity: str) -> dict:
        service = self.service
        plan = get_current_model_plan_binding()
        issuing = self._issuing_model
        actual = issuing[1] if issuing and issuing[0] == context.invocation_context.require_model_call_id() else None
        with service.publication_lock:
            snapshot = service.get_snapshot()
            agent = self.agent_id if identity == "current" else service.validate_agent_id(identity)
            workspace_agent = service.get_workspace_default_agent_override()
            workspace_plan = service.get_workspace_model_plan_overrides().get(agent)
            source_plan = snapshot.read_only["agents"][agent].get("model_plan_id")
            result = {
                "gateway_id": gateway_id, "workspace_id": snapshot.graph.owner_id,
                "source": {"default_agent": service.get_default_agent_id(), "agent_id": agent, "model_plan_id": source_plan},
                "workspace_overrides": {"default_agent": workspace_agent, "agent_id": agent, "model_plan_id": workspace_plan},
                "workspace_entry": "设置 → Agent → 工作区默认值（只清除所选覆盖）",
                "thread": {"agent_id": self.agent_id, "model_plan_id": plan.get("model_plan_id") if plan else None,
                           "entry": "当前 Thread 输入框 → 模型方案"},
                "actual_model": None,
            }
            if plan and (models := plan.get("models")) and isinstance(models, list):
                result["thread"]["primary"] = {k: models[0][k] for k in ("provider_id", "model_id")}
            if actual:
                provider_id, model_id = actual
                model = {"provider_id": provider_id, "model_id": model_id}
                result["actual_model"] = model
                if not plan or plan.get("config_revision") != snapshot.revision:
                    model["settings_state"] = "config_changed"
                else:
                    model["next_action"] = {"tool": "read_settings", "arguments": {
                        "domain": "model", "identity": f"{provider_id}/{model_id}", "revision": snapshot.revision,
                        "target": {"gateway_id": gateway_id, "workspace_id": snapshot.graph.owner_id},
                    }}
            return result

    def _preview(self, gateway_id: str, admission: ExecutionAdmission, preview_id: object) -> Preview | None:
        if self.pending is None or self.pending[:3] != (gateway_id, admission, preview_id):
            return None
        return self.pending[3]

    async def review(self, _assistant: AIMessage, target: ToolCall) -> str:
        preview = self._preview(require_current_gateway_id("设置审批"), require_current_execution_admission(),
                                target["args"].get("preview_id"))
        if preview is None:
            return "当前执行没有匹配的预览，仅可核对原操作回执"
        return json.dumps(preview.details, ensure_ascii=False)

    @contextmanager
    def permissions(self) -> Iterator[Callable[[str], bool]]:
        """每次调用绑定当前配置和工具选择，相关操作共用同一份权限。"""
        with self.service.use_snapshot(self.service.get_active_snapshot()):
            resolver = self.service.get_tool_policy_resolver(self.agent_id)
            enabled = self.service.resolve_agent_tool_policy(self.agent_id).enabled_extension_names
            yield partial(resolver.allows_custom_tool, enabled=enabled, selection=self.selection.snapshot(self.agent_id))

    def _plugin_client(self):
        client = self.service.gateway_plugin_management_client
        if client is None:
            raise RuntimeError("Gateway 插件管理 client 尚未装配")
        return client

    async def _read_scope_document(
        self, target: SettingsTarget, source_key: str | None = None, *, read_only: bool = False, fields: bool = False,
    ):
        listed_type = ConfigSourcesDTO if target.scope == "workspace" else GatewayConfigSourcesDTO
        list_path = "/api/v1/config/sources" if target.scope == "workspace" else "/api/gateway/config/sources"
        listed = await self._owner_request(target, list_path, GatewayCall.GET, listed_type)
        sources = sorted((item for item in listed.sources if item.source_key), key=lambda item: item.precedence, reverse=True)
        selected = next((item for item in sources if item.source_key == source_key), None) if source_key else None
        if source_key and selected is None:
            raise ValueError("source_key 不属于目标配置来源目录")
        layers = {"workspace"} if target.scope == "workspace" else {"user", "user_local", "source"}
        if fields and target.scope == "workspace" and source_key:
            layers.update(("user", "user_local", "source"))
        if selected and selected.layer not in layers:
            raise ValueError("配置来源超出目标范围，工作区动作不能写入共享层")
        default_layer = "workspace" if target.scope == "workspace" else "user_local"
        candidates = [selected] if selected else [item for item in sources if item.layer == default_layer]
        for source in candidates:
            if source is None or source.source_key is None:
                continue
            prefix = "/api/v1/config/sources/" if target.scope == "workspace" else "/api/gateway/config/sources/"
            doc_type = ConfigSourceDocumentDTO if target.scope == "workspace" else GatewayConfigSourceDocumentDTO
            document = await self._owner_request(target, prefix + source.source_key, GatewayCall.GET, doc_type)
            if document.layer != source.layer:
                raise ConfigConflictError("配置来源的归属在读取期间发生变化，请重新选择")
            if read_only or document.writable:
                return document, source.source_key
        raise ValueError("目标范围没有可写的配置来源")

    @staticmethod
    def _require_settled_source(document: ConfigSourceDocumentDTO | GatewayConfigSourceDocumentDTO) -> None:
        status = document.status
        # active/discarded 仍可携带上一候选的 pending_revision。
        if status.restart_required or (status.state not in {"active", "discarded"}
                                       and (status.state is not None or status.pending_revision is not None)):
            raise ConfigConflictError("目标配置有待生效版本，请先核对原候选")

    @staticmethod
    def _workspace_edit(target: SettingsTarget, source_key: str, document: ConfigSourceDocumentDTO,
                        jsonc: str, operation_id: str) -> ConfigSourceEditRequest:
        if not target.workspace_id:
            raise ValueError("配置变更需要精确工作区")
        return ConfigSourceEditRequest(gateway_id=target.gateway_id, workspace_id=target.workspace_id,
                source_key=source_key, jsonc=jsonc, base_file_digest=document.file_digest,
                base_layer_revision=document.layer_revision, base_layer_digest=document.layer_digest,
                expected_active_revision=document.active_revision, expected_active_digest=document.active_digest,
                idempotency_key=operation_id)

    async def _preflight_source(self, target: SettingsTarget, source_key: str, document, jsonc: str, operation_id: str):
        if target.scope == "workspace":
            request = self._workspace_edit(target, source_key, document, jsonc, operation_id)
            preflight_path = f"/api/v1/config/sources/{source_key}/preflight"
            result_type = ConfigSourcePreflightDTO
        else:
            request = GatewayConfigSourceEditRequest(gateway_id=target.gateway_id, source_key=source_key,
                jsonc=jsonc, base_file_digest=document.file_digest, base_layer_revision=document.layer_revision,
                base_layer_digest=document.layer_digest, expected_active_revision=document.active_revision,
                expected_active_digest=document.active_digest, idempotency_key=operation_id)
            preflight_path = f"/api/gateway/config/sources/{source_key}/preflight"
            result_type = GatewayConfigSourcePreflightDTO
        preflight = await self._owner_request(target, preflight_path, GatewayCall.POST, result_type, request)
        return request, preflight

    async def _definitions(self, source: SettingsTarget, revision: str | None = None, items: list[str] | None = None):
        key = source.source_key
        if (not key or not re.fullmatch(r"[A-Za-z0-9_:-]+", key)
                or source.scope != "workspace" or not source.workspace_id):
            raise ValueError("请选择工作区的已保存配置来源")
        path = f"/api/v1/config/sources/{key}/definition-sync"
        if revision:
            path += "?" + urlencode({"source_revision": revision, "item": items or []}, doseq=True)
        exported = await self._owner_request(source, path, GatewayCall.GET, ConfigDefinitionSyncExportDTO)
        if (exported.gateway_id, exported.workspace_id, exported.source_key) != (
                source.gateway_id, source.workspace_id, key) or revision and revision != exported.source_revision:
            raise ConfigConflictError("导入来源身份或修订已改变")
        return exported

    async def _import_preview(self, action: DefinitionImport, operation_id: str) -> SourcePreview:
        target = action.destination
        exported = await self._definitions(action.source, action.source_revision, action.items)
        document, key = await self._read_scope_document(target, target.source_key, fields=True)
        self._require_settled_source(document)
        intent = self._workspace_edit(target, key, document, document.jsonc, operation_id)
        definitions = dict(exported.definitions)
        if not definitions:
            raise ValueError("原来源未返回已选定义")
        kind, values = definitions.popitem()
        plan = await self._owner_request(target, f"/api/v1/config/sources/{key}/definition-sync",
            GatewayCall.POST, ConfigDefinitionSyncPreviewDTO, ConfigDefinitionSyncRequest.model_validate({
                "intent": intent, "kind": kind, "definitions": values, "related_definitions": definitions,
            }))
        request = intent.model_copy(update={"jsonc": plan.jsonc})
        return SourcePreview(action, "workspace", target, key, request, {
            **plan.model_dump(exclude={"jsonc"}), "source_info": action.source.model_dump(exclude_none=True),
            "target_info": target.model_dump(exclude_none=True), "source_revision": exported.source_revision,
            "omitted_paths": exported.omitted_paths, "credentials_transferred": False,
        })

    async def _field_preview(self, change: SettingsChange, operation_id: str) -> SourcePreview:
        target = change.target
        if target is None or target.scope == "template" or (target.scope == "workspace") != bool(target.workspace_id):
            raise ValueError("字段修改需指定 Gateway 和精确的设置归属")
        if not target.source_key:
            raise ValueError("请先查找并选择配置来源")
        document, source_key = await self._read_scope_document(target, target.source_key, fields=True)
        self._require_settled_source(document)
        paths = field_edits(change, document.json_schema, target.scope, document=document)
        text, before, after = edit_text(document.jsonc, paths, target.scope)
        request, checked = await self._preflight_source(target, source_key, document, text, operation_id)
        pointers = [json_pointer(path) for path in paths]
        if any(not any(p == actual or p.startswith(actual + "/") or actual.startswith(p + "/")
                       for p in pointers) for actual in checked.changed_paths):
            raise ConfigConflictError("预检包含所选字段之外的变更，请核对目标来源及待生效版本")
        return SourcePreview(change, target.scope, target, source_key, request, {
            "target_info": target.model_dump(exclude_none=True),
            "source_info": {"source_key": source_key, "writable": document.writable,
                            "layer_revision": document.layer_revision, "layer_digest": document.layer_digest},
            "source_changes": {"before": before, "after": after, "paths": pointers},
            "changed_paths": checked.changed_paths, "candidate_digest": checked.candidate_digest,
            "activation_conditions": {"current_execution_unchanged": True, "when": "after_save_and_apply"},
        })

    async def _config_plugin_preview(self, action: PluginAction, current_gateway_id: str, operation_id: str) -> SourcePreview:
        target = SettingsTarget(gateway_id=action.gateway_id or current_gateway_id,
            gateway_connection_id=action.gateway_connection_id, workspace_id=action.workspace_id,
            scope=action.scope, source_key=action.source_key)
        if action.scope == "workspace" and target.workspace_id is None:
            if target.gateway_id != current_gateway_id:
                raise ValueError("远端 Workspace 动作必须指定 workspace_id")
            values = await run_sync_shielded(self.service.get_source_document, source_key=WORKSPACE_SOURCE,
                gateway_id=current_gateway_id, values_only=True)
            target = target.model_copy(update={"workspace_id": values.workspace_id})
        if action.scope != "workspace" and target.workspace_id is not None:
            raise ValueError("Gateway 和新建模板配置不得携带 workspace_id")
        client = self._plugin_client()
        selected = PluginTarget(gateway_id=target.gateway_id, gateway_connection_id=target.gateway_connection_id)
        identity = action.identity.split("/")
        if len(identity) != 3 or not all(identity):
            raise ValueError("插件 identity 必须是 package_id/package_version/plugin_id")
        package_id, package_version, plugin_id = identity
        document, source_key = await self._read_scope_document(target, action.source_key)
        self._require_settled_source(document)
        config_section = "workspace" if action.scope == "workspace" else "gateway"
        config_part = "workspace_defaults" if action.scope == "template" else "runtime"
        effective = document.effective.get("plugins", {}).get(config_part, {}).get("entries", [])
        # 已有精确绑定可单独停用，即使损坏的包已无法列入库存或读取清单。
        package = None
        if action.action != "disable" or action.scope == "template":
            inventory = await client.inventory(selected)
            package = next((item for item in inventory.packages if item.manifest.package_id == package_id
                            and item.manifest.version == package_version), None)
            plugin = next((item for item in package.manifest.plugins if item.id == plugin_id), None) if package else None
            expected_scope = "gateway" if action.scope == "gateway" else "workspace"
            if plugin is None or plugin.instance_scope != expected_scope:
                raise ValueError("目标库存没有匹配作用范围的精确插件版本")
        if action.action in {"enable", "disable"}:
            if action.scope != "template":
                # 与手动入口沿用目标的运行管理准入。停用损坏绑定也只需状态，无需启动或加载包。
                await client.status(selected)
            source = parse_source_text(document.jsonc).get("settings", {}).get(config_section, {})
            inherited = document.source_inherited.get("plugins", {}).get(config_part, {}).get("entries", [])
            entries = source.get("plugins", {}).get(config_part, {}).get("entries", inherited)
            if not isinstance(entries, list) or not isinstance(effective, list):
                raise TypeError("目标来源的插件绑定不是数组")
            value = edit_plugin_binding(action, entries, effective, package.bundled_state if package else None)
            path_key = ["plugins", config_part, "entries"]
        elif action.action == "set_parameter":
            if action.scope == "template":
                raise ValueError("新建工作区模板不支持插件参数配置")
            if not any((item["package_id"], item["package_version"], item["plugin_id"]) == tuple(identity)
                       for item in effective):
                raise ConfigConflictError("插件字段修改必须与目标当前绑定版本一致")
            schemas = await client.configuration_schemas(selected, target.workspace_id)
            declaration = next((item for item in schemas.plugins if (item.package_id, item.package_version, item.plugin_id)
                                == (package_id, package_version, plugin_id)), None)
            if declaration is None or declaration.installation_id != package.installation_id:
                raise ValueError("目标插件没有匹配的配置声明")
            plugin_path = ("plugins", "configuration", "values", package_id, plugin_id)
            configured = document.effective.get("plugins", {}).get("configuration", {}).get("values", {}).get(package_id, {}).get(plugin_id, {})
            fields = declared_fields(declaration.configuration_schema, configured)
            if fields.get(action.field, {}).get("x-backyard-user-action"):
                raise SettingsToolError("user_action_required", "请由目标用户在 Gateway 的插件设置中操作")
            if action.field not in fields or fields[action.field].get("readOnly"):
                raise ValueError("目标插件字段不可写")
            field_path = parts("/" + action.field)
            validate_plugin_edit(declaration.configuration_schema, plugin_path, document, action.field, action.value)
            from jsonschema import Draft202012Validator
            if not Draft202012Validator(fields[action.field]).is_valid(action.value):
                raise ValueError("插件字段值不符合声明")
            path_key = [*plugin_path, *field_path]
            value = action.value
        else:
            raise ValueError("该插件操作不是配置来源写入")
        json_path = ("settings", config_section, *path_key)
        jsonc = set_source_value(document.jsonc, json_path, value)
        request, preflight = await self._preflight_source(target, source_key, document, jsonc, operation_id)
        pointer = json_pointer(tuple(path_key))
        if not preflight.changed_paths or any(
            path != pointer and not pointer.startswith(path + "/") and not path.startswith(pointer + "/")
            for path in preflight.changed_paths
        ):
            raise ConfigConflictError("插件变更被其它来源覆盖或包含无关改动，请重新核对目标来源")
        if action.action in {"enable", "disable"}:
            actual = preflight.candidate.get("plugins", {}).get(config_part, {}).get("entries", [])
            if actual != value:
                raise ConfigConflictError("插件绑定候选与单项编辑不一致，不能覆盖其它绑定")
        return SourcePreview(action, action.scope, target, source_key, request,
            {"action": action.action, "identity": action.identity, "scope": action.scope,
             "gateway_connection_id": target.gateway_connection_id,
             "change": ({"field": action.field, "value": value} if action.action == "set_parameter"
                        else {"enabled": action.action == "enable", "package_version": package_version}),
             "gateway_id": target.gateway_id, "workspace_id": target.workspace_id, "source_key": source_key,
             "changed_paths": preflight.changed_paths, "candidate_digest": preflight.candidate_digest,
             "active_revision": document.active_revision})

    async def _apply_source_action(self, preview: SourcePreview) -> dict:
        target, request = preview.target, preview.request
        # 预览后可能有新的待生效候选或安装声明变化，原 owner 在写入时仍校验来源 CAS。
        if isinstance(preview.action, DefinitionImport):
            # 新模型引用由导入计划分配。核对冻结的原候选，重新合并会生成另一组引用。
            await self._definitions(preview.action.source, preview.action.source_revision)
            current, key = await self._read_scope_document(target, preview.source_key, fields=True)
            self._require_settled_source(current)
            actual, check = await self._preflight_source(target, key, current, request.jsonc, request.idempotency_key)
            digest = check.candidate_digest
        else:
            if isinstance(preview.action, PluginAction):
                frozen = preview.action.model_copy(update={"source_key": preview.source_key, "workspace_id": target.workspace_id})
                checked = await self._config_plugin_preview(frozen, target.gateway_id, request.idempotency_key)
            else:
                checked = await self._field_preview(preview.action, request.idempotency_key)
            actual, digest = checked.request, checked.details["candidate_digest"]
        if actual != request or digest != preview.details["candidate_digest"]:
            raise ConfigConflictError("目标配置或候选预览已变化，请重新读取")
        route = ("/api/v1/config/sources/" if preview.scope == "workspace" else "/api/gateway/config/sources/") + preview.source_key
        doc_type = ConfigSourceDocumentDTO if preview.scope == "workspace" else GatewayConfigSourceDocumentDTO
        await bind_settings_operation(SettingsOperation(
            **target.model_dump(exclude={"source_key"}), source_key=preview.source_key,
            operation_id=request.idempotency_key, action="source",
            identity=preview.action.identity if isinstance(preview.action, PluginAction) else None,
        ))
        try:
            document = await self._owner_request(target, route, GatewayCall.PUT, doc_type, request)
        except (OSError, TimeoutError, httpx.TransportError, ValueError):
            try:
                document = await self._owner_request(target, route + f"?idempotency_key={request.idempotency_key}",
                                                     GatewayCall.GET, doc_type)
            except (OSError, TimeoutError, ValueError, httpx.HTTPError):
                return {"operation_id": request.idempotency_key, "gateway_id": target.gateway_id, "state": "unknown"}
        if document.edit is None or document.edit.idempotency_key != request.idempotency_key:
            return {"operation_id": request.idempotency_key, "gateway_id": target.gateway_id, "state": "unknown"}
        receipt = {"operation_id": document.edit.idempotency_key, "gateway_id": target.gateway_id,
                   "workspace_id": target.workspace_id, "source_key": preview.source_key,
                   "state": document.edit.state, "saved": document.edit.source_saved,
                   "restart_required": document.status.restart_required, "deferred_paths": document.status.deferred_paths,
                   "imported": document.edit.layer_imported}
        if not isinstance(preview.action, PluginAction):
            return receipt
        part = "workspace_defaults" if preview.scope == "template" else "runtime"
        entries = document.effective.get("plugins", {}).get(part, {}).get("entries", [])
        package, version, plugin = preview.action.identity.split("/")
        effective = next((entry for entry in entries
                          if (entry["package_id"], entry["plugin_id"]) == (package, plugin)), None)
        receipt["effective_binding"] = effective
        if preview.scope != "template":
            receipt["runtime_state"] = "unknown"
            try:
                status = await self._plugin_client().status(PluginTarget(
                    gateway_id=target.gateway_id, gateway_connection_id=target.gateway_connection_id))
            except (OSError, TimeoutError, ValueError, httpx.HTTPError) as error:
                receipt["runtime_error"] = type(error).__name__
            else:
                slot = next((slot for slot in status.plugins if (
                    slot.binding.workspace_id, slot.binding.package_id, slot.binding.package_version, slot.binding.plugin_id
                ) == (target.workspace_id, package, version, plugin)), None)
                if slot:
                    receipt["runtime_state"] = slot.state
        return receipt

    async def _plugin_catalog(self, target: SettingsTarget, query: str, identity: str | None,
                              offset: int, limit: int) -> dict:
        selected = PluginTarget(gateway_id=target.gateway_id, gateway_connection_id=target.gateway_connection_id)
        client = self._plugin_client()
        inventory, runtime = await asyncio.gather(client.inventory(selected), client.status(selected))
        statuses = {(slot.binding.package_id, slot.binding.package_version, slot.binding.plugin_id, slot.binding.workspace_id): slot
                    for slot in runtime.plugins}
        bindings = {(binding.package_id, binding.package_version, binding.plugin_id, binding.workspace_id): binding
                    for binding in runtime.configured_bindings}
        needle = query.casefold()
        items = []
        installed = {(p.manifest.package_id, p.manifest.version): p for p in inventory.packages}
        manifests = {(a.manifest.package_id, a.manifest.version): a.manifest for a in inventory.runtime_catalog.items}
        manifests.update({key: package.manifest for key, package in installed.items()})
        for package_key, manifest in manifests.items():
            package = installed.get(package_key)
            for plugin in manifest.plugins:
                if plugin.instance_scope != ("gateway" if target.scope == "gateway" else "workspace"):
                    continue
                key = f"{manifest.package_id}/{manifest.version}/{plugin.id}"
                if identity is not None and key != identity:
                    continue
                if needle and needle not in f"{key} {plugin.name} {manifest.name}".casefold():
                    fields = declared_fields(plugin.contributes.configuration or {})
                    if not any(needle in name.casefold() for name in fields):
                        continue
                slot_key = (manifest.package_id, manifest.version, plugin.id, target.workspace_id)
                matching = [] if target.scope == "template" or slot_key not in bindings else [
                    (bindings[slot_key], statuses.get(slot_key))
                ]
                items.append({"id": key, "domain": "plugin", "name": plugin.name, "package_id": manifest.package_id,
                              "package_version": manifest.version, "plugin_id": plugin.id,
                              "instance_scope": plugin.instance_scope,
                              "target": manifest.target.model_dump(mode="json") if manifest.target else None,
                              "services": [{"service_id": service.service_id, "service_type": service.service_type,
                                            "protocol": service.protocol,
                                            "observations": [{"id": observation.id, "query": observation.query}
                                                             for observation in service.observations]}
                                           for service in plugin.contributes.services],
                              "installed": package is not None,
                              "bundled_state": package.bundled_state if package else None,
                              "installation_id": package.installation_id if package else None,
                              "available_sources": [{"source_id": source.source_id,
                                                     "protocol_version": source.protocol_version,
                                                     "base_url": source.base_url, "enabled": source.enabled}
                                                    for source in inventory.sources.entries],
                              "runtime_artifact_digests": [artifact.digest for artifact in inventory.runtime_catalog.items
                                  if artifact.manifest.package_id == manifest.package_id and artifact.manifest.version == manifest.version],
                              "bindings": [{"workspace_id": binding.workspace_id, "enabled": binding.enabled,
                                            "status": slot.state if slot else "unknown",
                                            "revision": slot.revision if slot else None,
                                            "instance_id": (slot.instance.instance_id if slot and slot.instance else
                                                            slot.workspace_instance_id if slot else None),
                                            "attempt_id": (slot.workspace_attempt_id or slot.attempt_id) if slot else None,
                                            "workspace_config_revision": slot.workspace_config_revision if slot else None,
                                            "restart": restart_evidence(slot) if slot else None}
                                           for binding, slot in matching]})
        items.sort(key=lambda item: item["id"])
        return {"items": items[offset:offset + limit], "total": len(items), "offset": offset,
                "limit": limit, "gateway_id": selected.gateway_id,
                "workspace_id": target.workspace_id, "scope": target.scope}

    async def _check_install_catalog(
        self, target: PluginTarget, request: InstallPluginRequest, inventory: PluginInventoryResultDTO,
    ) -> None:
        source = next((item for item in inventory.sources.entries if item.source_id == request.source_id), None)
        if source is None or not source.enabled or source.base_url != request.source_base_url:
            raise ValueError("插件来源已禁用或 URL 已变化，请重新读取")
        catalog = await self._plugin_client().source_catalog(
            target, source.source_id, request.source_query, request.source_cursor,
        )
        if catalog.catalog_revision != request.catalog_revision or request.artifact not in catalog.items:
            raise ValueError("安装来源目录或精确 artifact 已变化，请重新预览")

    async def _prepare_plugin_action(self, action: PluginAction, gateway_id: str, operation_id: str) -> PluginActionPreview:
        target = PluginTarget(gateway_id=action.gateway_id or gateway_id,
                              gateway_connection_id=action.gateway_connection_id)
        pieces = action.identity.split("/")
        if len(pieces) != 3:
            raise ValueError("插件 identity 必须是 package_id/package_version/plugin_id")
        package_id, package_version, plugin_id = pieces
        client = self._plugin_client()
        inventory = await client.inventory(target)
        package = next((item for item in inventory.packages if item.manifest.package_id == package_id
                        and item.manifest.version == package_version), None)
        plugin = next((item for item in package.manifest.plugins if item.id == plugin_id), None) if package else None
        details: dict = {"action": action.action, "identity": action.identity, "gateway_id": target.gateway_id,
                         "gateway_connection_id": target.gateway_connection_id, "workspace_id": action.workspace_id,
                         "scope": action.scope, "operation_id": operation_id}
        if action.action == "install":
            action = await verify_plugin_install_source(action, gateway_id, inventory)
            preview = PluginActionPreview(action, target.gateway_id, operation_id, details)
            request = preview.install_request()
            details["artifact"] = action.artifact.model_dump(mode="json") if action.artifact else None
            if request.source_id is not None:
                await self._check_install_catalog(target, request, inventory)
                details["install_source"] = {"kind": "source", "source_id": action.source_id,
                    "base_url": action.source_base_url, "query": action.source_query,
                    "cursor": action.source_cursor, "catalog_revision": action.catalog_revision,
                    "artifact": details["artifact"]}
            elif action.shared:
                details["install_source"] = {"kind": "shared", "gateway_id": action.shared.gateway_id,
                    "item": action.shared.item.model_dump(mode="json")}
            elif action.runtime_digest:
                details["install_source"] = {"kind": "runtime", "digest": action.runtime_digest}
            else:
                details["install_source"] = {"kind": "development_directory" if action.development_directory else "local_zip",
                    "path": action.path, "expected_digest": action.expected_digest}
            return preview
        if action.action == "uninstall":
            if package is None or plugin is None or package.installation_id != action.installation_id:
                raise ValueError("卸载所见安装实例已变化或不在目标库存")
            details["installation_id"] = package.installation_id
            preview = PluginActionPreview(action, target.gateway_id, operation_id, details)
            await client.preflight_uninstall(preview.uninstall_request())
            return preview
        elif action.action == "restart":
            if package is None or plugin is None:
                raise ValueError("重启要求目标 Gateway 已安装该精确插件版本")
            runtime = await client.status(target)
            slot = next((item for item in runtime.plugins if
                (item.binding.package_id, item.binding.package_version, item.binding.plugin_id, item.binding.workspace_id)
                == (package_id, package_version, plugin_id, action.workspace_id)), None)
            if slot is None or slot.revision != action.revision:
                raise ValueError("插件实例或 revision 已变化，请重新读取")
            evidence = restart_evidence(slot)
            if not evidence:
                raise ValueError(f"插件当前状态不可重启: {slot.state}")
            if (action.expected_instance_id != evidence.get("expected_instance_id")
                    or action.expected_attempt_id != evidence.get("expected_attempt_id")
                    or action.workspace_config_revision != evidence.get("workspace_config_revision")):
                raise ValueError("插件实例身份已变化，请重新读取")
            details.update(revision=slot.revision, state=slot.state, instance_id=action.expected_instance_id,
                           attempt_id=action.expected_attempt_id, workspace_config_revision=action.workspace_config_revision)
        return PluginActionPreview(action, target.gateway_id, operation_id, details)

    async def _apply_plugin_action(self, preview: PluginActionPreview) -> dict:
        action = preview.action
        pieces = action.identity.split("/")
        package_id, package_version, plugin_id = pieces
        target = PluginTarget(gateway_id=action.gateway_id or preview.gateway_id,
                              gateway_connection_id=action.gateway_connection_id)
        client = self._plugin_client()
        operation = SettingsOperation(
            gateway_id=target.gateway_id, gateway_connection_id=target.gateway_connection_id,
            workspace_id=action.workspace_id, scope=action.scope, identity=action.identity,
            action=action.action, operation_id=preview.operation_id,
        )
        if action.action == "install":
            request = preview.install_request()
            if request.source_id is not None:
                await self._check_install_catalog(target, request, await client.inventory(target))
            await bind_settings_operation(operation)
            try:
                receipt = await client.install(request)
            except PluginOperationUnknown as unknown:
                try:
                    receipt = await client.installation(PluginInstallOperationRequest(
                        gateway_id=target.gateway_id, gateway_connection_id=target.gateway_connection_id,
                        operation_id=request.operation_id))
                except (httpx.HTTPError, OSError, TimeoutError, ValueError):
                    raise unknown
            return _installation_result(receipt, target.gateway_connection_id)
        if action.action == "uninstall":
            request = preview.uninstall_request()
            await bind_settings_operation(operation)
            receipt = await client.uninstall(request)
            return {"operation_id": receipt.operation_id, "state": "uninstalled" if receipt.uninstalled else "failed",
                    "gateway_id": receipt.gateway_id, "package_id": receipt.package_id,
                    "package_version": receipt.package_version}
        if action.action == "restart":
            request = RestartPluginRequest(gateway_id=target.gateway_id, gateway_connection_id=target.gateway_connection_id,
                package_id=package_id, package_version=package_version, plugin_id=plugin_id, operation_id=preview.operation_id,
                revision=action.revision, workspace_id=action.workspace_id, workspace_config_revision=action.workspace_config_revision,
                expected_instance_id=action.expected_instance_id, expected_attempt_id=action.expected_attempt_id)
            await bind_settings_operation(operation)
            try:
                receipt = await client.restart(request)
            except PluginOperationUnknown as unknown:
                try:
                    runtime = await client.status(target)
                except (httpx.HTTPError, OSError, TimeoutError, ValueError):
                    raise unknown
                receipt = next((slot for slot in runtime.plugins
                    if slot.operation_id == request.operation_id
                    and (slot.binding.package_id, slot.binding.package_version, slot.binding.plugin_id,
                         slot.binding.workspace_id) == (package_id, package_version, plugin_id, action.workspace_id)), None)
                if receipt is None:
                    raise
            if (receipt.gateway_id != target.gateway_id or receipt.operation_id != request.operation_id
                    or (receipt.binding.package_id, receipt.binding.package_version, receipt.binding.plugin_id,
                        receipt.binding.workspace_id) != (package_id, package_version, plugin_id, action.workspace_id)):
                raise PluginOperationUnknown("重启", target.gateway_id, request.operation_id,
                                             ValueError("重启状态不属于原目标或操作"))
            instance_id = receipt.instance.instance_id if receipt.instance else receipt.workspace_instance_id
            return {"operation_id": receipt.operation_id, "gateway_id": receipt.gateway_id, "state": receipt.state,
                    "revision": receipt.revision, "instance_id": instance_id, "error": receipt.error}
        raise ValueError("插件配置动作必须走来源预检与提交")

    async def run(self, name: str, arguments: dict, context: CustomToolFactoryContext) -> dict:
        # 普通工具和程序子调用使用同一个运行图。读取不等待写入，编辑与提交互斥。
        if name in {"preview_settings", "apply_settings"}:
            if self._editing.locked():
                raise SettingsToolError("edit_in_progress", "设置变更正在处理中，请先核对原操作")
            async with self._editing:
                return await self._run(name, arguments, context)
        return await self._run(name, arguments, context)

    def _uses_target_owner(self, target: SettingsTarget, gateway_id: str) -> bool:
        return (target.scope != "workspace" or target.gateway_id != gateway_id or bool(target.gateway_connection_id)
                or target.workspace_id is not None and target.workspace_id != self.service.get_active_snapshot().graph.owner_id)

    async def _search(self, arguments: dict, context: CustomToolFactoryContext, gateway_id: str, can_read: bool) -> dict:
        service = self.service
        domain, ref = arguments["domain"], arguments.get("client_ref")
        target = SettingsTarget.model_validate(arguments["target"]) if arguments.get("target") else None
        if target and (target.scope == "template" or target.scope == "gateway" and target.workspace_id
                       or target.scope == "workspace" and target.gateway_id != gateway_id and not target.workspace_id):
            raise SettingsToolError("target_mismatch", "请明确选择工作区或所属 Gateway")
        if domain == "client" and target or domain in ("field", "plugin_field") and ref:
            raise SettingsToolError("target_mismatch", "窗口偏好和来源字段不能混用目标")
        query, offset, limit = arguments["query"], arguments["offset"], arguments["limit"]
        cursor = arguments.get("cursor")
        if (cursor or offset) and not (cursor and (target and domain in ("field", "plugin_field") or ref and domain == "client")):
            raise SettingsToolError("cursor_invalid", "请使用原分支返回的续页参数")
        local = SettingsTarget(gateway_id=gateway_id, workspace_id=service.get_active_snapshot().graph.owner_id,
                               source_key=WORKSPACE_SOURCE)
        connected = service.has_gateway_requests
        deadline = service.gateway_requests.deadline() if connected else asyncio.get_running_loop().time() + 5

        async def fields(owner: SettingsTarget) -> dict:
            if self._uses_target_owner(owner, gateway_id):
                if not connected:
                    return {"state": "unavailable", "reason": "gateway_unbound"}
                page = await owner_fields(self._owner_request, owner, query, offset, limit)
            else:
                def load():
                    document = service.get_source_document(source_key=owner.source_key or WORKSPACE_SOURCE, gateway_id=gateway_id)
                    return search_source_fields(document, query, offset=offset, limit=limit)
                page = await asyncio.to_thread(load)
            return source_results(page, owner)

        async def installed_fields(owner: SettingsTarget) -> dict:
            if not can_read:
                return {"state": "denied"}
            if not connected:
                return {"state": "unavailable", "reason": "gateway_unbound"}
            request = PluginConfigurationFieldsRequest(gateway_id=owner.gateway_id, workspace_id=owner.workspace_id,
                gateway_connection_id=owner.gateway_connection_id, query=query, offset=offset, limit=limit)
            page = await self._plugin_client().configuration_fields(request)
            return source_results(page, owner, plugin=True)

        async def preferences() -> dict:
            if not connected:
                return {"state": "unavailable", "reason": "gateway_unbound"}
            return await request_client_action(service, context.job_service, "settings", {
                "action": "search", "query": query, "offset": offset, "limit": limit,
            }, client_ref=ref, operation_id=create_uuid_hex())

        reads = {}
        if domain == "plugin_field" and target and target.source_key:
            raise SettingsToolError("target_mismatch", "插件参数属于安装目标，不能指定文件层")
        if domain != "client":
            owners = [target or local]
            if not target and domain is None:
                owners.append(SettingsTarget(gateway_id=gateway_id, scope="gateway"))
            for owner in owners:
                if owner.scope == "workspace" and not owner.workspace_id:
                    owner = owner.model_copy(update={"workspace_id": local.workspace_id})
                if domain != "plugin_field":
                    reads[owner.scope] = fields(owner)
                if domain != "field" and not (target and target.source_key):
                    reads[owner.scope + "_plugins"] = installed_fields(owner.model_copy(update={"source_key": None}))
        if domain == "client" or domain is None and (not target or ref):
            reads["client"] = preferences()
        result = await search_pages(reads, query=query, offset=offset, limit=limit, deadline=deadline,
                                    cursor=cursor, can_read=can_read)
        with self.permissions() as current:
            require_tool_permissions(current, "search_settings")
            if can_read:
                require_tool_permissions(current, "read_settings")
        return result

    async def _run(self, name: str, arguments: dict, context: CustomToolFactoryContext) -> dict:
        gateway_id = require_current_gateway_id("工作区设置")
        service = self.service
        with self.permissions() as allowed:
            require_tool_permissions(allowed, name)
            revision = arguments.pop("revision", None)
            if name == "search_settings":
                if arguments.get("domain") in (None, "field", "client", "plugin_field"):
                    return await self._search(arguments, context, gateway_id, allowed("read_settings"))
                if arguments.pop("cursor", None):
                    raise SettingsToolError("cursor_invalid", "此目录不接受字段续点")
            if revision and arguments.get("domain") not in ("client", "field", "plugin_field", *_WORKSPACE_OBJECTS):
                raise SettingsToolError("target_mismatch", "修订仅适用于原设置目标")
            if name in {"read_settings", "search_settings"}:
                ref = arguments.pop("client_ref", None)
                domain = arguments.get("domain")
                if domain in ("client", "clients"):
                    if arguments.get("target") or any(arguments.get(k) is not None for k in ("start", "end", "draft_revision")):
                        raise SettingsToolError("target_mismatch", "工作台偏好只接受入口的窗口目标")
                    payload = {"action": "list_clients"} if domain == "clients" else {
                        "action": "read", "identity": arguments["identity"], "revision": revision,
                    }
                    return await request_client_action(service, context.job_service, "settings", payload, client_ref=ref, operation_id=create_uuid_hex())
                if ref is not None:
                    raise SettingsToolError("target_mismatch", "窗口引用只用于工作台偏好")
            if name == "read_settings":
                start, end = arguments.pop("start"), arguments.pop("end")
                draft_revision = arguments.pop("draft_revision", None)
                if arguments["domain"] == "draft":
                    binding = context.invocation_context.thread_binding
                    draft = self.draft
                    if (binding is None or draft is None or draft.draft_id != arguments["identity"]
                            or draft.revision != draft_revision
                            or draft.owner[:3] != (binding.session_id, binding.thread_id, self.agent_id)
                            or draft.owner[3] != gateway_id):
                        raise SettingsToolError("draft_revision_conflict", "当前 Thread 没有匹配的草稿修订")
                    if arguments.get("target") is not None:
                        target = SettingsTarget.model_validate(arguments["target"])
                        if (target.gateway_id != gateway_id or target.workspace_id not in (None, draft.owner[4])
                                or target.scope != "workspace" or target.source_key not in (None, draft.owner[5])
                                or target.gateway_connection_id is not None):
                            raise SettingsToolError("target_mismatch", "草稿不属于请求的工作区来源")
                    fields = draft.fields()
                    offset, limit = arguments["offset"], arguments["limit"]
                    page = fields[offset:offset + limit]
                    return {**self._draft_summary(draft), "items": page, "total": len(fields),
                            "offset": offset, "limit": limit,
                            "next_offset": offset + len(page) if offset + len(page) < len(fields) else None}
                if arguments["domain"] == "context":
                    if arguments.get("target") or start or end:
                        raise SettingsToolError("target_mismatch", "执行上下文只属于当前 Thread")
                    return await asyncio.to_thread(self._context, context, gateway_id, arguments["identity"])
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
                raw_target = arguments.pop("target", None)
                target = SettingsTarget.model_validate(raw_target) if raw_target is not None else None
                domain = arguments.get("domain")
                if domain == "plugin_installation":
                    if target is None or target.scope != "gateway" or target.source_key or target.workspace_id:
                        raise SettingsToolError("target_mismatch", "请按原目标 Gateway 和安装操作身份查询")
                    receipt = await self._plugin_client().installation(PluginInstallOperationRequest(
                        gateway_id=target.gateway_id, gateway_connection_id=target.gateway_connection_id,
                        operation_id=arguments["identity"],
                    ))
                    return _installation_result(receipt, target.gateway_connection_id)
                if domain == "definitions":
                    require_tool_permissions(allowed, "read_settings")
                    if target is None:
                        target = SettingsTarget(gateway_id=gateway_id, workspace_id=service.get_active_snapshot().graph.owner_id,
                                                source_key=WORKSPACE_SOURCE)
                    exported = await self._definitions(target)
                    query = arguments.get("query", "").casefold()
                    identity = arguments.get("identity")
                    offset, limit = arguments["offset"], arguments["limit"]
                    rows = [{"id": key, "name": label} for key, label in exported.labels.items()
                            if (identity is None or key == identity) and query in f"{key} {label}".casefold()]
                    return {"source": target.model_dump(exclude_none=True), "source_revision": exported.source_revision,
                            "items": rows[offset:offset+limit], "next_offset": offset + limit if offset + limit < len(rows) else None}
                if domain == "mcp":
                    connections = context.mcp_connection_service
                    require_tool_permissions(allowed, "connections.manage", "read_settings")
                    if not connections:
                        raise SettingsToolError("unavailable", "当前工作区不支持 MCP 注册")
                    if target and (target.gateway_id != gateway_id or target.scope != "workspace"
                                   or target.workspace_id not in (None, connections.workspace_id)
                                   or target.source_key not in (None, WORKSPACE_SOURCE) or target.gateway_connection_id):
                        raise SettingsToolError("target_mismatch", "MCP 注册仅限当前工作区")
                    query = arguments.get("query", "").casefold()
                    offset, limit = arguments["offset"], arguments["limit"]
                    rows = [row for row in connections.list_connections(arguments.get("identity"))
                            if query in f"{row['server_id']} {row['display_name']}".casefold()]
                    items = []
                    for row in rows[offset:offset + limit]:
                        item = dict(row)
                        if name == "read_settings":
                            item.update(connections.registrations.describe(row["server_id"]))
                        else:
                            item["next_action"] = {"tool": "read_settings", "arguments": {
                                "domain": "mcp", "identity": row["server_id"]}}
                        items.append(item)
                    return {"gateway_id": gateway_id, "workspace_id": connections.workspace_id, "items": items,
                            "next_offset": offset + limit if offset + limit < len(rows) else None}
                if domain in ("plugin", "plugin_field"):
                    require_tool_permissions(allowed, "read_settings")
                    if domain == "plugin_field" and (
                        not revision or target is None or target.source_key or target.scope == "template"
                        or target.scope == "workspace" and not target.workspace_id
                    ):
                        raise SettingsToolError("target_mismatch", "请沿原插件字段的安装身份读取")
                    target = target or SettingsTarget(gateway_id=gateway_id)
                    if target.scope != "workspace" and target.workspace_id is not None:
                        raise SettingsToolError("target_mismatch", "Gateway 和模板查询不得携带 workspace_id")
                    local = None
                    if target.scope == "workspace" and target.gateway_id == gateway_id:
                        if target.gateway_connection_id or target.source_key not in (None, WORKSPACE_SOURCE):
                            raise SettingsToolError("target_mismatch", "工作区查询必须指向原生工作区来源")
                        local = await run_sync_shielded(
                            service.get_source_document, source_key=WORKSPACE_SOURCE,
                            gateway_id=gateway_id, values_only=True,
                        )
                        if target.workspace_id is None:
                            target = target.model_copy(update={"workspace_id": local.workspace_id})
                        elif target.workspace_id != local.workspace_id:
                            local = None
                    elif target.scope == "workspace" and target.workspace_id is None:
                        raise SettingsToolError("target_mismatch", "远端插件查询必须指定 workspace_id")
                    writable = allowed("preview_settings") and allowed("apply_settings")
                    if local is not None:
                        document, source_key = local, WORKSPACE_SOURCE
                    else:
                        document, source_key = await self._read_scope_document(target, target.source_key, read_only=True)
                    config_part = "workspace_defaults" if target.scope == "template" else "runtime"
                    entries = document.effective.get("plugins", {}).get(config_part, {}).get("entries", [])
                    if domain == "plugin_field":
                        pointer = arguments["identity"]
                        package, version, plugin = plugin_identity(pointer)
                        field = pointer.split("/", 4)[4]
                        schemas = await self._plugin_client().configuration_schemas(
                            PluginTarget(gateway_id=target.gateway_id, gateway_connection_id=target.gateway_connection_id),
                            target.workspace_id)
                        declaration = next((schema for schema in schemas.plugins if (
                            schema.package_id, schema.package_version, schema.plugin_id, schema.installation_id
                        ) == (package, version, plugin, revision)), None)
                        if declaration is None:
                            raise ConfigConflictError("插件安装身份已变化，请重新查找")
                        return {"target": target.model_dump(exclude_none=True), "items": [{
                            "id": pointer, "domain": domain, "installation_id": revision, "source": source_key,
                            **installed_plugin_settings(declaration, document, writable=writable, field=field),
                        }]}
                    catalog = await self._plugin_catalog(target, arguments.get("query", ""),
                        arguments.get("identity"), arguments.get("offset", 0), arguments.get("limit", 10))
                    for item in catalog["items"]:
                        item["configuration_bindings"] = [
                            entry for entry in entries if (entry["package_id"], entry["package_version"], entry["plugin_id"])
                            == (item["package_id"], item["package_version"], item["plugin_id"])
                        ]
                        item["configuration_source"] = source_key
                    if local is not None:
                        plugins = await plugin_fields(service, local, arguments.get("identity")) if catalog["items"] else {}
                        if plugins:
                            configured = query_settings(local, self.agent_id, domain="plugin", identity=arguments.get("identity"),
                                plugins=plugins, plugin_writable=writable, limit=30)
                            by_id = {item["id"]: item for item in configured["items"]}
                            for item in catalog["items"]:
                                if item["id"] in by_id:
                                    item["settings"] = by_id[item["id"]]
                    elif target.scope != "template" and catalog["items"]:
                        schemas = await self._plugin_client().configuration_schemas(
                            PluginTarget(gateway_id=target.gateway_id, gateway_connection_id=target.gateway_connection_id),
                            target.workspace_id)
                        by_identity = {f"{schema.package_id}/{schema.package_version}/{schema.plugin_id}": schema
                                       for schema in schemas.plugins}
                        for item in catalog["items"]:
                            declaration = by_identity.get(item["id"])
                            if declaration is None:
                                continue
                            if declaration.installation_id != item["installation_id"]:
                                raise ConfigConflictError("插件安装身份已变化，请重新查找")
                            item["settings"] = {"source": source_key, **installed_plugin_settings(
                                declaration, document, writable=writable,
                            )}
                    for item in catalog["items"]:
                        if not item["installed"]:
                            item["actions"] = ["install"] if writable and target.scope != "template" else []
                            continue
                        actions = []
                        configured = item["configuration_bindings"]
                        if writable and document.writable:
                            actions.append("disable" if configured and configured[0]["enabled"] else "enable")
                            if configured and any(field["writable"] for field in item.get("settings", {}).get("fields", {}).values()):
                                actions.append("set_parameter")
                        if writable and any(binding["restart"] for binding in item["bindings"]):
                            actions.append("restart")
                        if writable and not configured and not item["bindings"] and target.scope != "template":
                            actions.append("uninstall")
                        item["actions"] = actions
                    return catalog
                remote = target is not None and self._uses_target_owner(target, gateway_id)
                if remote:
                    if domain not in (None, "field") or target.scope == "template":
                        raise SettingsToolError("target_mismatch", "请按选定来源查找具体字段")
                    document, _ = await self._read_scope_document(target, target.source_key, read_only=True, fields=True)
                    schema = document.json_schema
                else:
                    source = target.source_key if target and target.source_key else WORKSPACE_SOURCE
                    document = await run_sync_shielded(service.get_source_document, source_key=source,
                                                       gateway_id=gateway_id, values_only=domain != "field")
                    if target and target.workspace_id not in (None, document.workspace_id):
                        raise SettingsToolError("target_mismatch", "设置目标工作区与当前来源不一致")
                    schema = service.setting_schema()
                if revision and revision != (document.active_digest if domain in _WORKSPACE_OBJECTS else field_revision(document)):
                    raise ConfigConflictError("设置来源已变化，请重新查找")
                result = query_settings(document, self.agent_id, scope=target.scope if target else "workspace",
                                        snapshot=service.get_active_snapshot() if not remote and domain == "field" else None,
                                        schema=schema, **arguments)
                if document.source_key in {"gateway_mutable_override", "workspace_mutable_override"}:
                    result["source_notice"] = "可编辑，安装新包时会覆盖。长期设置请保存到本地或项目配置。"
                if domain in _WORKSPACE_OBJECTS and name == "search_settings" and allowed("read_settings"):
                    for item in result["items"]:
                        next_args = {"domain": domain, "identity": item["id"], "revision": document.active_digest}
                        if target:
                            next_args["target"] = target.model_dump(exclude_none=True)
                        item["next_action"] = {"tool": "read_settings", "arguments": next_args}
                if name == "read_settings" and domain in ("model", "provider"):
                    provider, _, model_id = arguments["identity"].partition("/")
                    inspection = await asyncio.to_thread(service.get_active_options_inspection, gateway_id=gateway_id,
                                                         provider_id=provider, model_id=model_id or None)
                    if inspection.active_digest != document.active_digest or inspection.workspace_id != document.workspace_id:
                        raise ConfigConflictError("读取模型能力期间设置已变化，请重新查找")
                    snapshot = service.get_active_snapshot()
                    result["connection"] = model_settings(inspection, schema, snapshot)
                    result["sources"] = [{"scope": source_scope(key), "target": {
                        "gateway_id": gateway_id, "workspace_id": document.workspace_id, "source_key": key,
                    }} for key in inspection.source_baseline if key in (WORKSPACE_SOURCE, "workspace_local_mutable_override")]
                    if domain == "provider":
                        result.update(provider_models(snapshot, provider, arguments["offset"], arguments["limit"]))
                    model = inspection.model_options
                    if model is not None:
                        info = model.options.get("api_mode", {}).get("model_info", {})
                        result["model_info"] = {key: value for key, value in info.items()
                                                if isinstance(value, (int, float, bool))}
                        result["model_origins"] = [entry.model_dump() for entry in model.origins
                                                   if entry.path.startswith("/api_mode/model_info/")]
                return result
            admission = require_current_execution_admission()
            target = SettingsTarget.model_validate(arguments["target"]) if arguments.get("target") else None
            if target and self._uses_target_owner(target, gateway_id):
                require_tool_permissions(allowed, "read_settings", "apply_settings")
                change = SettingsChange.model_validate(arguments)
                if change.draft_action:
                    raise SettingsToolError("target_mismatch", "分批草稿仅限当前工作区来源")
                preview_id = create_uuid_hex(namespace="settings_preview")
                operation_id = self._operation_id(gateway_id, admission, preview_id)
                prepared = await self._field_preview(change, operation_id)
                self.finalized_draft = None
                self.pending = (gateway_id, admission, preview_id, prepared)
                return {"preview_id": preview_id, **prepared.details}
            source_key = target.source_key if target and target.source_key else WORKSPACE_SOURCE
            if name == "preview_settings" and arguments.get("draft_action") is not None:
                document = await run_sync_shielded(service.get_source_document, source_key=source_key,
                                                   gateway_id=gateway_id)
                return await self._run_draft(arguments, document, admission, gateway_id, allowed)
            preview_id = create_uuid_hex(namespace="settings_preview") if name == "preview_settings" else arguments["preview_id"]
            operation_id = self._operation_id(gateway_id, admission, preview_id)
            prepared = self._preview(gateway_id, admission, preview_id) if name == "apply_settings" else None
            if arguments.get("definition_import"):
                require_tool_permissions(allowed, "read_settings", "apply_settings")
                prepared = await self._import_preview(DefinitionImport.model_validate(arguments["definition_import"]), operation_id)
                self.pending = (gateway_id, admission, preview_id, prepared)
                self.finalized_draft = None
                return {"preview_id": preview_id, **prepared.details}
            if arguments.get("mcp_action") or isinstance(prepared, RegistrationPreview):
                connections = context.mcp_connection_service
                if not connections:
                    raise SettingsToolError("unavailable", "当前工作区不支持 MCP 注册")
                origin = AgentRegistrationOrigin(self.agent_id, admission.session_id, admission.thread_id,
                                                 admission.execution_id, settings=True)
                workspace = McpWorkspaceTargetDTO(gateway_id=gateway_id, workspace_id=connections.workspace_id)
                registrations = connections.registrations
                if isinstance(prepared, RegistrationPreview):
                    self.pending = None
                    key = "mcp-registration:" + operation_id
                    await bind_settings_operation(SettingsOperation(
                        gateway_id=gateway_id, workspace_id=workspace.workspace_id, source_key=WORKSPACE_SOURCE,
                        operation_id=key, action="local",
                    ))
                    try:
                        receipt = await registrations.submit(prepared.request, workspace, agent=origin)
                    except (RegistrationNotActive, OSError, httpx.TransportError):
                        return await run_sync_shielded(service.settings_receipt, gateway_id, key, WORKSPACE_SOURCE)
                    return {"operation_id": key, "state": "active", "saved": True,
                            "registration": receipt.model_dump(mode="json", exclude={"preview_id"}),
                            "connection": connections.list_connections(receipt.server_id)[0] if receipt.action != "remove" else None}
                request = McpRegistrationRequestDTO(target=workspace, operation_id=operation_id, persistent=True,
                                                    **arguments["mcp_action"])
                receipt = await registrations.preview(request, workspace, agent=origin)
                details = {"target": workspace.model_dump(mode="json"), "source_key": WORKSPACE_SOURCE,
                           "registration": receipt.model_dump(mode="json", exclude={"preview_id"})}
                if request.definition:
                    details["auto_connect"] = request.definition.enabled
                else:
                    current, = connections.list_connections(receipt.server_id)
                    details.update(current=current, auto_connect=receipt.action == "enable" or
                                   (receipt.action == "retain" and current["enabled"]))
                self.pending = (gateway_id, admission, preview_id, RegistrationPreview(
                    request.model_copy(update={"preview_id": receipt.preview_id}), details,
                ))
                self.finalized_draft = None
                return {"preview_id": preview_id, **details}
            if name == "preview_settings" and arguments.get("client_ref"):
                require_tool_permissions(allowed, "read_settings", "apply_settings")
                key = next(iter(arguments["fields"] or arguments["remove"]))
                path = parts(key)
                if len(path) != 1:
                    raise ValueError("请使用查到的偏好字段路径")
                payload = {"setting": path[0], "remove": bool(arguments["remove"]), "value": arguments["fields"].get(key)}
                result = await request_client_action(service, context.job_service, "settings", {"action": "preview", **payload},
                                                     client_ref=arguments["client_ref"], operation_id=operation_id)
                if result.get("state") != "preview":
                    return result
                payload["baseline"] = result.pop("baseline")
                self.pending = (gateway_id, admission, preview_id, ClientPreview(arguments["client_ref"], payload, result))
                self.finalized_draft = None
                return {"preview_id": preview_id, **result}
            if name == "preview_settings" and arguments.get("plugin_action") is not None:
                require_tool_permissions(allowed, "read_settings", "apply_settings")
                action = PluginAction.model_validate(arguments["plugin_action"])
                if action.action in {"enable", "disable", "set_parameter"}:
                    prepared = await self._config_plugin_preview(action, gateway_id, operation_id)
                else:
                    prepared = await self._prepare_plugin_action(action, gateway_id, operation_id)
                self.finalized_draft = None
                self.pending = (gateway_id, admission, preview_id, prepared)
                return {"preview_id": preview_id, **prepared.details}
            if name == "apply_settings":
                if isinstance(prepared, ClientPreview):
                    self.pending = None
                    await bind_settings_operation(SettingsOperation(gateway_id=gateway_id, action="client", operation_id=operation_id))
                    with self.permissions() as current:
                        require_tool_permissions(current, "apply_settings", "preview_settings", "read_settings")
                    result = await request_client_action(
                        service, context.job_service, "settings", {"action": "apply", **prepared.payload},
                        client_ref=prepared.client_ref, operation_id=operation_id,
                    )
                    return {**result, "operation_id": operation_id}
                if isinstance(prepared, SourcePreview):
                    self.pending = None
                    require_tool_permissions(allowed, "read_settings", "preview_settings")
                    return await self._apply_source_action(prepared)
                if isinstance(prepared, SettingsPreview) and prepared.change.target:
                    target = prepared.change.target
                    source_key = target.source_key or WORKSPACE_SOURCE
            if name == "apply_settings" and prepared is None:
                document = await run_sync_shielded(service.get_settings_submission, gateway_id, operation_id)
                if document is None or document.edit is None:
                    raise SettingsToolError("preview_invalid", "缺少本次执行的有效预览，请重新预览")
            else:
                document = await run_sync_shielded(service.get_source_document, source_key=source_key,
                                                   gateway_id=gateway_id, idempotency_key=operation_id)
            if target and target.workspace_id not in (None, document.workspace_id):
                raise SettingsToolError("target_mismatch", "当前工作区与原目标不符")
            if name == "preview_settings":
                if arguments.get("plugin"):
                    require_tool_permissions(allowed, "read_settings")
                preview = await preview_settings(service, document, self.agent_id, SettingsChange(**arguments), operation_id)
                self.finalized_draft = None
                self.pending = (gateway_id, admission, preview_id, preview)
                return {"preview_id": preview_id, **preview.details}
            phase_details = {"session_id": admission.session_id, "thread_id": admission.thread_id}
            saved = document
            if saved.edit is None:
                preview = prepared
                if preview is None:
                    raise SettingsToolError("preview_invalid", "缺少本次执行的有效预览，请重新预览")
                self.pending = None
                require_tool_permissions(allowed, "preview_settings")
                if isinstance(preview, PluginActionPreview):
                    require_tool_permissions(allowed, "read_settings")
                    if preview.action.action in {"install", "uninstall", "restart"}:
                        return await self._apply_plugin_action(preview)
                    raise ValueError("插件配置动作未保存配置预览")
                if isinstance(preview, ModelActionPreview):
                    request = preview.request
                    if (request.workspace_id, request.expected_active_revision, request.expected_active_digest, preview.baseline) != (
                        document.workspace_id, document.active_revision, document.active_digest, document.source_baseline,
                    ):
                        raise ConfigConflictError("模型操作所属活动配置已变化")
                    if preview.action.action == "credential":
                        return await select_model_credential(preview)
                    try:
                        return await run_model_probe(service, preview, operation_id)
                    except OSError:
                        return {"operation_id": operation_id, "state": "unknown"}
                if preview.change.plugin:
                    require_tool_permissions(allowed, "read_settings")
                await bind_settings_operation(SettingsOperation(
                    gateway_id=gateway_id, operation_id=operation_id, action="local",
                    workspace_id=document.workspace_id, source_key=document.source_key,
                ))
                await observe_phase(operation_id, "programmatic.settings.before_commit", details=phase_details)
                try:
                    saved = await apply_settings(service, document, self.agent_id, preview, operation_id)
                    if saved.edit is not None and saved.edit.state != "unknown":
                        await observe_phase(operation_id, "programmatic.settings.accepted", details=phase_details)
                except (OSError, httpx.TransportError):
                    try:
                        saved = await run_sync_shielded(
                            service.get_source_document, source_key=document.source_key,
                            gateway_id=gateway_id, idempotency_key=operation_id,
                        )
                    except (OSError, httpx.TransportError) as error:
                        return {"operation_id": operation_id, "state": "unknown", "lookup_error": type(error).__name__}
            if saved.edit is None:
                return {"operation_id": operation_id, "state": "unknown"}
            if document.edit is None and saved.edit.source_saved and self.finalized_draft is not None:
                draft_id, revision = self.finalized_draft
                if self.draft is not None and (self.draft.draft_id, self.draft.revision) == (draft_id, revision):
                    self.draft = None
                self.finalized_draft = None
            result = {"operation_id": operation_id, "state": saved.edit.state, "saved": saved.edit.source_saved,
                      "imported": saved.edit.layer_imported, "restart_required": saved.status.restart_required,
                      "deferred_paths": saved.status.deferred_paths, "source_key": saved.source_key,
                      "workspace_id": saved.workspace_id, "scope": source_scope(saved.source_key)}
            if saved.fanout and saved.edit.layer_imported and allowed("read_settings"):
                result["fanout"] = saved.fanout.model_dump(exclude={"workspaces"})
                result["fanout"]["workspaces"] = [row.model_dump(include={"workspace_id", "status", "result"})
                                                  for row in saved.fanout.workspaces[:50]]
                result["fanout"]["total"] = len(saved.fanout.workspaces)
            if saved.edit.state == "active" and saved.file_digest == saved.edit.file_digest and allowed("read_settings"):
                result["read_revisions"] = {"field": field_revision(saved), "object": saved.active_digest}
                if (isinstance(prepared, SettingsPreview) and prepared.details.get("profile_impacts")
                        and saved.active_digest == prepared.candidate_digest):
                    result["active_revision"] = saved.active_revision
                    changes = prepared.details["effective_changes"]
                    assert isinstance(changes, dict)
                    result["effective"] = changes["after"]
                    result["profile_impacts"] = prepared.details["profile_impacts"]
            return result

    async def _run_draft(self, arguments: dict, document: ConfigSourceDocumentDTO, admission: ExecutionAdmission,
                         gateway_id: str, allowed: Callable[[str], bool]) -> dict:
        if arguments.get("target") and arguments["target"].get("workspace_id") not in (None, document.workspace_id):
            raise SettingsToolError("target_mismatch", "草稿不属于当前工作区")
        binding = (admission.session_id, admission.thread_id, self.agent_id, gateway_id, document.workspace_id, document.source_key)
        baseline = config_revision({"source_baseline": {key: value.model_dump(mode="json")
                                                         for key, value in document.source_baseline.items()},
                                    "active_revision": document.active_revision,
                                    "active_digest": document.active_digest})
        action = arguments["draft_action"]
        draft = self.draft
        if draft is not None and draft.owner != binding:
            raise SettingsToolError("target_mismatch", "已有草稿属于其他 Thread、Agent 或来源")
        if draft is None:
            if action != "stage" or arguments.get("draft_id") is not None:
                raise SettingsToolError("draft_revision_conflict", "草稿不存在，请重新读取设置")
            draft = SettingsDraft(create_uuid_hex(namespace="settings_draft"), binding, baseline, 0, {})
        elif (draft.draft_id, draft.revision) != (arguments.get("draft_id"), arguments.get("draft_revision")):
            raise SettingsToolError("draft_revision_conflict", "需要当前草稿的 draft_id 和 draft_revision")
        if action == "discard":
            self.draft = None
            self.finalized_draft = None
            self.pending = None
            return {"draft_id": draft.draft_id, "revision": draft.revision, "state": "discarded"}
        if draft.baseline != baseline:
            raise SettingsToolError("source_baseline_conflict", f"来源 {document.source_key} 已变化，请核对草稿后重新起草")
        if not document.writable:
            raise SettingsToolError("permission_denied", "当前工作区来源不可写")
        if action == "finalize":
            require_tool_permissions(allowed, "apply_settings")
            if draft.missing:
                raise SettingsToolError("missing_reference", "请先补齐草稿中的缺失引用")
            change = SettingsChange.model_validate({**draft.change, "target": arguments.get("target")})
            preview_id = create_uuid_hex(namespace="settings_preview")
            operation_id = self._operation_id(gateway_id, admission, preview_id)
            preview = await preview_settings(self.service, document, self.agent_id, change, operation_id)
            self.pending = (gateway_id, admission, preview_id, preview)
            self.finalized_draft = (draft.draft_id, draft.revision)
            return {"draft_id": draft.draft_id, "revision": draft.revision,
                    "preview_id": preview_id, **preview.details}
        if action == "undo":
            merged = remove_settings_field(draft.change, arguments["field_path"])
        else:
            patch = SettingsChange.model_validate(arguments["draft_change"])
            if patch.plugin or patch.plugin_action or patch.model_action or patch.mcp_action or patch.definition_import or patch.draft_action:
                raise SettingsToolError("independent_action_not_draftable", "独立动作和嵌套草稿不能进入配置草稿")
            if patch.target or patch.client_ref:
                raise SettingsToolError("target_mismatch", "目标只能在草稿外层指定")
            edits = field_edits(patch, document.json_schema, "workspace", document=document)
            if len({p[:5] for p in edits if len(p) >= 5 and p[:2] == ("llm", "providers") and p[3] == "models"}) > 12:
                raise SettingsToolError("draft_batch_limit", "每批草稿最多暂存 12 个模型")
            merged = merge_settings_change(draft.change, {"fields": patch.fields, "remove": patch.remove})
            SettingsChange.model_validate(merged)
        candidate = SettingsDraft(draft.draft_id, draft.owner, draft.baseline, draft.revision + 1, merged)
        if candidate.size_bytes > 65536 or len(candidate.fields()) > 1024:
            raise SettingsToolError("draft_capacity_exceeded", "草稿超出 64 KiB 或 1024 个字段")
        candidate.check_references(document.effective["llm"])
        self.draft = candidate
        self.pending = self.finalized_draft = None
        return self._draft_summary(candidate)

    def _operation_id(self, gateway_id: str, admission: ExecutionAdmission, preview_id: str) -> str:
        return config_revision({"gateway": gateway_id, "session": admission.session_id, "thread": admission.thread_id,
                                "execution": admission.execution_id, "agent": self.agent_id, "preview": preview_id})

    @staticmethod
    def _draft_summary(draft: SettingsDraft) -> dict:
        fields = draft.fields()
        return {"draft_id": draft.draft_id, "revision": draft.revision,
                "field_count": len(fields), "size_bytes": draft.size_bytes, "missing_references": draft.missing,
                "next_offset": 0 if fields else None}


def _tool(context: CustomToolFactoryContext, name: str, schema: type[BaseModel], description: str) -> BaseTool:
    async def invoke(**arguments: object) -> dict:
        if context.settings_session is None:
            raise ToolException("工作区设置工具必须在已绑定的对话中运行")
        try:
            return await context.settings_session.run(name, schema.model_validate(arguments).model_dump(), context)
        except ValidationError:
            return {"state": "rejected", "reason": "invalid_setting", "message": "设置参数未通过结构校验"}
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status in {401, 403}:
                return {"state": "rejected", "reason": "permission_denied", "message": "目标拒绝本次设置或插件管理请求"}
            if status == 404:
                return {"state": "rejected", "reason": "target_missing", "message": "目标或指定来源不存在"}
            if status == 422:
                return {"state": "rejected", "reason": "invalid_setting", "message": "目标拒绝了设置参数，请核实来源及字段"}
            if status == 409:
                return {"state": "rejected", "reason": "target_conflict", "message": "目标状态或引用存在冲突，请核对原目标"}
            raise
        except PermissionError:
            return {"state": "rejected", "reason": "permission_denied", "message": "当前调用没有匹配的用户授权"}
        except ConfigConflictError as error:
            return {"state": "rejected", "reason": "source_baseline_conflict", "message": str(error)}
        except ValueError as error:
            return {"state": "rejected", "reason": "invalid_setting", "message": str(error)}
        except SettingsToolError as error:
            return {"state": "rejected", "reason": error.reason, "message": str(error)}
        except ToolException as error:
            return {"state": "rejected", "reason": "operation_not_allowed", "message": str(error)}
        except PluginOperationUnknown as error:
            return {"operation_id": error.operation_id, "gateway_id": error.gateway_id,
                    "action": error.action, "state": "unknown",
                    "message": "未收到可归因的插件操作回执；请按原目标核实，不要重发。"}

    async def execute(**arguments: object) -> tuple[dict, ToolFailure | None]:
        result = await invoke(**arguments)
        state = result.get("state")
        if state == "unknown":
            return result, ToolFailure("tool_outcome_unknown", "请按原设置操作 ID 核实回执，不要重发。")
        if state in {"failed", "rejected", "denied", "conflict", "cancelled"}:
            return result, ToolFailure(result.get("reason") or ("aborted" if state == "cancelled" else "settings_error"),
                                       result.get("message") or "设置操作未完成，请核对原目标、权限及修订。")
        return result, None

    return StructuredTool.from_function(coroutine=execute, response_format="content_and_artifact", name=name, args_schema=schema,
                                        description=description, handle_tool_error=True,
                                        metadata={"ui": {"activity": {"category": "settings"}}, "backyard_read_only": name in {"search_settings", "read_settings"}})


def create_search_settings_tool(context: CustomToolFactoryContext) -> BaseTool:
    return _tool(context, "search_settings", SearchSettings, "搜索设置 Search settings。按名称、ID 或路径查找，沿 next_action 读取。可选 provider（服务商与代理）、model、model_plan、agent、task（当前助手的派生任务）等，省略 query 列目录。一次性导入的来源目录选 definitions，MCP 注册选 mcp，插件选 plugin，工作台偏好用 clients 列举窗口、client 按 client_ref 查找。其余目标可选 Gateway 或工作区。")


def create_read_settings_tool(context: CustomToolFactoryContext) -> BaseTool:
    return _tool(context, "read_settings", ReadSettings, "按稳定 ID 读取设置 Read settings 的有效值、来源、继承与待应用状态。对象按 children 定位字段，provider 和 model 返回连接及覆盖关系。context 用 current 查看本次实际模型、Thread 方案与工作区覆盖，或按 Agent ID 查看其默认方案。diagnostics 用 recent 或 attempt_id 查询当前 Thread 请求失败与缓存用量 request errors and cache usage。")


def create_preview_settings_tool(context: CustomToolFactoryContext) -> BaseTool:
    return _tool(context, "preview_settings", SettingsChange, "预览同一来源的设置。传入查询所得 target，省略时只改当前项目。fields 用叶字段路径，remove 恢复继承。核对 effective_changes 和 profile_impacts。客户端偏好带 client_ref。分批使用 draft_action 和 draft_change，提交需最新 preview_id。一次性导入用 definition_import，不传凭据。持久 MCP 服务和保留临时注册用 mcp_action。具名操作单独预览。")


def create_apply_settings_tool(context: CustomToolFactoryContext) -> BaseTool:
    return _tool(context, "apply_settings", ApplySettings, "提交本次执行的最新设置预览 Apply settings。active 表示已生效，无需重复读取。按需复查时字段用 read_revisions.field，目录对象用 object。fanout 仅含已观察到的工作区，生效不代表连通。凭据需本人在设置页办理，结果未知时不要重发。")
