from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.canonical_params import CanonicalWorkspaceId
from app.schemas.gateway.management_targets import GatewayConnectionStateDTO
from app.schemas.gateway.workspace_identity import GatewaySearchWorkspaceOwnerDTO
from app.schemas.internal_v2.session_navigation.copy_scope import SessionCopyScope

GatewayConnectionKind = Literal["local", "remote_gateway"]


GatewayWorkspaceStatus = Literal["ready", "offline"]


GatewayServiceStatus = Literal["ready", "offline", "unavailable"]


GatewayRuntimeAction = Literal[
    "start_managed_backend",
    "safe_restart_managed_backend",
    "force_restart_managed_backend",
    "reconnect_remote_gateway",
    "probe_external_backend",
]


class WorkspaceIdentityMappingDTO(BaseModel):
    legacy_workspace_id: str
    gateway_id: str
    workspace_id: str


class WorkspaceIdentityRecoveryDTO(BaseModel):
    format_version: Literal[1]
    migration_id: str
    registry_gateway_id: str
    mappings: list[WorkspaceIdentityMappingDTO]


class GatewayClientRecoveryDTO(BaseModel):
    gateway_id: str
    workspace_identity: WorkspaceIdentityRecoveryDTO | None = None


class GatewayServiceStatusDTO(BaseModel):
    status: GatewayServiceStatus
    health_path: str
    local_url: str | None = None
    local_port: int | None = None
    remote_host: str | None = None
    remote_port: int | None = None
    error: str | None = None


class GatewayRemoteConnectionSummaryDTO(GatewayConnectionStateDTO):
    gateway_connection_id: str
    registration_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    gateway_id: str
    name: str
    host: str
    port: int
    username: str
    ssh_config_host: str | None = None
    remote_gateway_port: int
    config_event_cursor: int | None = None
    config_reload_state: str | None = None
    restart_required: bool = False
    candidate_ref: str | None = None


class GatewayWorkspaceDTO(BaseModel):
    backend_id: str | None = None
    gateway_id: str
    workspace_id: str
    backend_generation: str | None = None
    affected_workspace_ids: list[str] = Field(default_factory=list)
    parent_workspace: GatewaySearchWorkspaceOwnerDTO | None = None
    name: str
    backend_url: str
    connection_kind: GatewayConnectionKind
    status: GatewayWorkspaceStatus
    starting: bool = False
    active: bool = False
    managed: bool = False
    removable: bool = True
    system_default: bool = False
    runtime_action: GatewayRuntimeAction
    remote_gateways: list[GatewayRemoteConnectionSummaryDTO] = Field(default_factory=list)
    services: dict[str, GatewayServiceStatusDTO] = Field(default_factory=dict)
    connection_error: str | None = None
    checked_at: str


class GatewayManagedWorkspaceDTO(BaseModel):
    gateway_id: str
    workspace_id: str
    name: str
    status: GatewayWorkspaceStatus
    removable: bool
    system_default: bool


class GatewayManagedWorkspaceListDTO(BaseModel):
    gateway_connection_id: str | None = None
    gateway_id: str
    gateway_name: str
    connection_kind: GatewayConnectionKind
    items: list[GatewayManagedWorkspaceDTO] = Field(default_factory=list)
    created_workspace_id: str | None = None


class CreateFederationManagedWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    root_path: str = Field(min_length=1, description="目标 Gateway 的目录 URI 或原生绝对目录")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    create_directory: bool = Field(
        default=True,
        description="目录不存在时由远端 Gateway 创建目录",
    )


class CreateGatewayManagedWorkspaceRequest(CreateFederationManagedWorkspaceRequest):
    gateway_connection_id: str | None = Field(
        default=None,
        description="为空时管理本机 Gateway；否则管理指定远程 Gateway",
    )
    navigation_parent_node_id: str | None = Field(
        default=None, min_length=1, description="入口 Gateway 中接收新工作区的导航文件夹",
    )


class GatewayWorkspaceCopyConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_catalog_revision: int = Field(ge=0)
    source_backend_generation: str = Field(min_length=1)
    target_backend_generation: str = Field(min_length=1)


class GatewayWorkspaceCopyPreviewDTO(GatewayWorkspaceCopyConfirmation):
    source_workspace_id: str
    target_workspace_id: str
    session_count: int
    archived_session_count: int
    unavailable_session_count: int
    folder_count: int


class WorkspaceCopyRoute(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: CanonicalWorkspaceId
    generation: str = Field(min_length=1)
    revision: int = Field(ge=0)


class RunWorkspaceCopy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_workspace_id: CanonicalWorkspaceId
    target: WorkspaceCopyRoute
    confirmation: GatewayWorkspaceCopyConfirmation | None


class WorkspaceCopyRoutes(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: WorkspaceCopyRoute
    target: WorkspaceCopyRoute


class WorkspaceCopySourceBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    routes: WorkspaceCopyRoutes
    source_name: str
    scope: SessionCopyScope | None = None


class GatewayWorkspaceListDTO(BaseModel):
    active_workspace: GatewaySearchWorkspaceOwnerDTO | None = None
    items: list[GatewayWorkspaceDTO] = Field(default_factory=list)
    directory_cursor: str | None = None


class AddLocalWorkspaceRequest(BaseModel):
    root_path: str = Field(description="本机 Gateway 的目录 URI 或原生绝对目录")
    name: str | None = Field(default=None, description="工作区显示名称")
    backend_url: str | None = Field(
        default=None,
        description="已有后端 URL；未提供时 Gateway 会为该工作区启动本机后端。",
    )


class ReorderGatewayWorkspacesRequest(BaseModel):
    workspaces: list[GatewaySearchWorkspaceOwnerDTO] = Field(
        description="按展示顺序排列的全部 Gateway／工作区归属"
    )


class UpdateGatewayWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, description="工作区显示名称")
    parent_workspace: GatewaySearchWorkspaceOwnerDTO | None = Field(
        default=None,
        description="父工作区归属；显式传入 null 表示移出父工作区",
    )

    @model_validator(mode="after")
    def validate_update_fields(self) -> UpdateGatewayWorkspaceRequest:
        if not self.model_fields_set:
            raise ValueError("工作区更新至少需要一个字段")
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("Gateway 工作区名称不能为 null")
        return self


class ActivateGatewayWorkspaceResultDTO(BaseModel):
    active_workspace: GatewaySearchWorkspaceOwnerDTO
