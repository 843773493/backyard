"""Workspace owner 返回给本机 Gateway 的已提交插件绑定快照。"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from app.schemas.gateway.plugin_installation import PluginCleanupVersion
from app.schemas.gateway.plugin_private_inputs import PluginParameterDelivery
from app.schemas.gateway.service_plugin import (
    PluginBinding,
    PluginSlotStatusDTO,
    WorkspacePluginActivityRequest,
)
from configs.plugin_parameters import PluginParameters
from configs.plugin_versions import BUNDLED_PLUGIN_VERSION, resolve_plugin_version


class WorkspacePluginCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    bindings: list[PluginBinding]
    parameters: PluginParameters = Field(default_factory=dict)


class WorkspacePluginValidation(WorkspacePluginCandidate):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    delivery: PluginParameterDelivery


class WorkspacePluginApplyIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    apply_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1)
    candidate_revision: str = Field(min_length=1)
    binding: PluginBinding


class WorkspacePluginApplyReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    operation: WorkspacePluginApplyIdentity
    status: PluginSlotStatusDTO


class WorkspacePluginPrepareAuthorization(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    operation: WorkspacePluginApplyIdentity
    fencing_token: SecretStr = Field(min_length=1)


class WorkspacePluginCandidateApply(WorkspacePluginPrepareAuthorization):
    """原 Workspace claim 内对一个插件执行一次性参数替换。"""

    parameters: PluginParameters
    delivery: PluginParameterDelivery


class WorkspacePluginOwnerIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    workspace_id: str = Field(min_length=1)
    backend_id: str = Field(min_length=1)
    backend_generation: str = Field(min_length=1)


class WorkspacePluginPrepareApproval(WorkspacePluginOwnerIdentity):
    operation: WorkspacePluginApplyIdentity


class WorkspacePluginRecoveryReceipt(WorkspacePluginOwnerIdentity):
    status: PluginSlotStatusDTO


class WorkspacePluginPackageReference(PluginCleanupVersion):
    plugin_id: str
    candidate_id: str | None = None


class WorkspacePluginPackageReferences(WorkspacePluginOwnerIdentity):
    references: list[WorkspacePluginPackageReference]


class WorkspacePluginCreation(BaseModel):
    """创建 owner 冻结的非秘密模板；交接后由工作区原配置接替引用。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    intent_id: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    bindings: list[PluginBinding]
    follow_bundled: list[str] = Field(default_factory=list, exclude_if=lambda entries: not entries)

    def config_entries(self) -> list[dict[str, object]]:
        entries = [binding.model_dump(mode="json", exclude={"workspace_id"}) for binding in self.bindings]
        for entry in entries:
            if f"{entry['package_id']}/{entry['plugin_id']}" in self.follow_bundled:
                version = entry["package_version"]
                entry["package_version"] = BUNDLED_PLUGIN_VERSION
                if resolve_plugin_version(entry)["package_version"] != version:
                    raise ValueError("发行版本已变更，不能替代未结清创建中的冻结插件版本")
        return entries

    @model_validator(mode="after")
    def template_has_no_workspace(self) -> WorkspacePluginCreation:
        keys = [(binding.package_id, binding.plugin_id) for binding in self.bindings]
        if len(keys) != len(set(keys)) or any(binding.workspace_id is not None for binding in self.bindings):
            raise ValueError("创建模板必须是唯一且不含 workspace_id 的插件绑定")
        if not set(self.follow_bundled).issubset(
            f"{binding.package_id}/{binding.plugin_id}" for binding in self.bindings if not binding.pinned
        ):
            raise ValueError("跟随内置版必须对应未固定的创建绑定")
        return self


class WorkspacePluginSnapshot(WorkspacePluginCandidate, WorkspacePluginOwnerIdentity):
    activity: WorkspacePluginActivityRequest

    revision: str = Field(min_length=1)
    referenced_bindings: list[PluginBinding]
    retained_bindings: list[PluginBinding] = Field(default_factory=list)
    host_plugins: list[PluginSlotStatusDTO] = Field(default_factory=list)

    @model_validator(mode="after")
    def bindings_match_workspace(self) -> WorkspacePluginSnapshot:
        for binding in (*self.bindings, *self.referenced_bindings):
            if binding.workspace_id != self.workspace_id:
                raise ValueError("Workspace 插件绑定归属与快照 workspace_id 不一致")
        if any(not item.enabled or item not in self.bindings for item in self.retained_bindings):
            raise ValueError("持有资源只能保留当前工作区已启用的精确插件绑定")
        if any(slot.binding not in self.bindings or slot.revision != self.revision
               or slot.instance_scope != "workspace" or slot.declarative or slot.instance is not None
               or (slot.state == "ready" and slot.workspace_instance_id is None) for slot in self.host_plugins):
            raise ValueError("进程内插件状态必须对应当前 Workspace 的已提交绑定和修订")
        return self


__all__ = [
    "WorkspacePluginApplyIdentity", "WorkspacePluginApplyReceipt", "WorkspacePluginCandidate",
    "WorkspacePluginCandidateApply", "WorkspacePluginCreation", "WorkspacePluginOwnerIdentity",
    "WorkspacePluginPackageReference", "WorkspacePluginPackageReferences", "WorkspacePluginPrepareApproval",
    "WorkspacePluginPrepareAuthorization", "WorkspacePluginSnapshot",
]
