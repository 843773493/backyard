from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.config_sources import ConfigSourceLayer, ConfigSourceURI
from app.schemas.config_nodes import ConfigNodeInspectionDTO
from app.schemas.internal_v2.agent import (
    ConfiguredModelDTO,
    VoiceModelCapabilitiesDTO,
    VoiceModelStatus,
)
from app.schemas.internal_v2.model_reference import ModelReferenceDTO


class ConfigVoiceSelectionDTO(BaseModel):
    model: ModelReferenceDTO | None = None
    status: VoiceModelStatus | Literal["disabled"]
    reason: str | None = None


class ConfigVoiceDTO(BaseModel):
    transcription: ConfigVoiceSelectionDTO
    realtime: ConfigVoiceSelectionDTO


class ConfigDTO(BaseModel):
    default_model: str
    default_orchestration: str
    max_concurrent_agents: int = 4
    allow_shell_tools: bool = False
    ignored_paths: list[str] = Field(default_factory=list)
    auto_summarize: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)
    voice: ConfigVoiceDTO | None = None


class ConfigSourceDTO(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    uri: ConfigSourceURI
    layer: ConfigSourceLayer
    precedence: int
    loaded: bool
    source_key: str | None = None
    presence: Literal["present", "absent"] = "present"
    layer_revision: int | None = None
    layer_digest: str | None = None
    source_generation: int | None = None


class ConfigSourcesDTO(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    revision: str
    schema_uri: ConfigSourceURI
    sources: list[ConfigSourceDTO] = Field(default_factory=list)
    runtime_overrides: list[str] = Field(default_factory=list)
    policy_manifest: list[dict[str, object]] = Field(default_factory=list)


class ConfigUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # 当前 REST 入口只允许写入 Workspace-owned runtime_override 来源；SQLite 是内部 carrier。
    # 用户级 JSONC 物化需要独立的 source-writer 入口，不能借此接口绕过文件 CAS。
    config_layer: Literal["runtime_override"] = Field(...)
    scope: Literal["workspace"] = Field(...)
    base_layer_revision: int | None = Field(..., ge=1)
    base_layer_digest: str | None = Field(..., min_length=1)
    expected_active_revision: int | None = Field(..., ge=0)
    expected_active_digest: str | None = Field(..., min_length=1)
    idempotency_key: str = Field(..., min_length=1, max_length=200)
    default_model: str | None = None
    default_orchestration: str | None = None
    max_concurrent_agents: int | None = None
    allow_shell_tools: bool | None = None
    ignored_paths: list[str] | None = None
    auto_summarize: bool | None = None

    @model_validator(mode="after")
    def validate_cas_pairs(self) -> ConfigUpdateRequest:
        if (self.base_layer_revision is None) != (self.base_layer_digest is None):
            raise ValueError(
                "base_layer_revision 和 base_layer_digest 必须同时提供或同时为空"
            )
        if (self.expected_active_revision is None) != (
            self.expected_active_digest is None
        ):
            raise ValueError(
                "expected_active_revision 和 expected_active_digest 必须同时提供或同时为空"
            )
        return self


class McpCleanupDTO(BaseModel):
    """仅投影原 MCP Owner 持有的退役连接，不保存异常自由正文。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    server_id: str
    connection_ref: str
    phase: Literal["draining", "closing", "cleanup_failed"]
    release_verified: bool
    error_type: str | None = None


class ConfigReloadStatusDTO(BaseModel):
    healthy: bool
    revision: str
    restart_required: bool = False
    reason: Literal[
        "invalid_config",
        "restart_required",
        "apply_failed",
        "conflict",
        "rejected",
        "recovery_required",
    ] | None = None
    changed_sections: list[str] = Field(default_factory=list)
    last_success_at: str
    last_attempt_at: str
    last_error: str | None = None
    state: str | None = None
    active_revision: int | None = None
    pending_revision: int | None = None
    candidate_id: str | None = None
    candidate_ref: str | None = None
    attempt_id: str | None = None
    apply_id: str | None = None
    layer_digests: dict[str, str | None] = Field(default_factory=dict)
    applied_paths: list[str] = Field(default_factory=list)
    deferred_paths: list[str] = Field(default_factory=list)
    mcp_cleanup: list[McpCleanupDTO] = Field(default_factory=list)


class ConfigSourceEditRequest(BaseModel):
    """编辑固定来源；JSONC 保持用户格式，三个独立 CAS 基线均须显式提供。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    gateway_id: str = Field(min_length=1)
    workspace_id: str = Field(min_length=1)
    source_key: str = Field(min_length=1)
    jsonc: str
    base_file_digest: str | None
    base_layer_revision: int | None = Field(ge=1)
    base_layer_digest: str | None
    expected_active_revision: int | None = Field(ge=0)
    expected_active_digest: str | None
    idempotency_key: str = Field(min_length=1, max_length=200)


class ConfigSourceLayerViewDTO(BaseModel):
    source_key: str
    layer: ConfigSourceLayer
    precedence: int
    writable: bool
    payload: dict[str, object]


class ConfigSourceOriginDTO(BaseModel):
    path: str
    source_key: str
    shadowed_sources: list[str]


class ConfigSourceBaselineDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    uri: ConfigSourceURI
    presence: Literal["present", "absent"]
    layer_revision: int | None
    layer_digest: str | None
    source_generation: int | None
    file_presence: Literal["present", "absent"] | None
    file_digest: str | None


class ConfigSourceEditDTO(BaseModel):
    idempotency_key: str
    candidate_id: str
    state: str
    file_digest: str
    source_saved: bool
    layer_imported: bool


class ConfigSourceFanoutWorkspaceDTO(BaseModel):
    workspace_id: str
    status: str
    layer_revision: int | None
    layer_digest: str | None
    result: str | None
    error: str | None


class ConfigSourceFanoutDTO(BaseModel):
    coverage: Literal["observed_only"] = "observed_only"
    source_generation: int
    fanout_id: str
    result: str
    workspaces: list[ConfigSourceFanoutWorkspaceDTO]


class ConfigSourceValues(BaseModel):
    """工作区设置只读投影，不含文件正文、编辑基线或表单元数据。"""

    gateway_id: str
    workspace_id: str
    source_key: str
    writable: bool
    active_digest: str | None
    effective: dict[str, object]
    source_effective: dict[str, object]
    source_inherited: dict[str, object]
    active_origins: list[ConfigSourceOriginDTO]
    tool_network: dict[str, object] = Field(default_factory=dict)
    status: ConfigReloadStatusDTO


class ConfigSourceDocumentDTO(ConfigSourceValues):
    layer: ConfigSourceLayer
    jsonc: str
    file_presence: Literal["present", "absent"]
    file_digest: str | None
    layer_revision: int | None
    layer_digest: str | None
    source_generation: int | None
    active_revision: int | None
    json_schema: dict[str, object]
    source_inherited_origins: list[ConfigSourceOriginDTO]
    layers: list[ConfigSourceLayerViewDTO]
    nodes: list[ConfigNodeInspectionDTO]
    origins: list[ConfigSourceOriginDTO]
    source_baseline: dict[str, ConfigSourceBaselineDTO]
    edit: ConfigSourceEditDTO | None
    fanout: ConfigSourceFanoutDTO | None = None
    voice_models: list[ConfiguredModelDTO] = Field(default_factory=list)


class ConfigModelOptionOriginDTO(BaseModel):
    path: str
    source_key: str
    definition: Literal["node", "catalog", "builtin"]
    definition_path: str
    node_id: str | None = None


class ConfigOptionsInspectionDTO(BaseModel):
    config_ref: str
    node_id: str
    chain: list[ConfigNodeInspectionDTO]
    local_settings: dict[str, object]
    inherited_settings: dict[str, object]
    network: dict[str, object]
    shared: bool
    options: dict[str, object]
    origins: list[ConfigModelOptionOriginDTO]
    catalog_url: str | None = None


class ConfigModelInspectionDTO(ConfigOptionsInspectionDTO):
    model_ref: ModelReferenceDTO
    model: str
    voice: VoiceModelCapabilitiesDTO | None = None


class ConfigPlanModelOptionsDTO(BaseModel):
    model_ref: ModelReferenceDTO
    protocol: Literal["chat_completions", "responses", "anthropic_messages"]
    parameters: dict[str, object]
    parameter_sources: dict[str, str]


class ConfigProviderInspectionDTO(ConfigOptionsInspectionDTO):
    provider_id: str


class ConfigActiveOptionsInspectionDTO(BaseModel):
    gateway_id: str
    workspace_id: str
    active_revision: int
    active_digest: str
    source_baseline: dict[str, ConfigSourceBaselineDTO]
    provider_options: ConfigProviderInspectionDTO | None = None
    model_options: ConfigModelInspectionDTO | None = None


class ConfigSourcePreflightDTO(BaseModel):
    document: ConfigSourceDocumentDTO
    candidate: dict[str, object]
    candidate_digest: str
    changed_paths: list[str]
    model_options: ConfigModelInspectionDTO | None = None
    active_model_options: ConfigModelInspectionDTO | None = None
    provider_options: ConfigProviderInspectionDTO | None = None
    active_provider_options: ConfigProviderInspectionDTO | None = None
    voice_models: list[ConfiguredModelDTO] = Field(default_factory=list)


class ConfigDefinitionCopyEditDTO(BaseModel):
    path: list[str]
    value: dict[str, object]


class ConfigDefinitionCopyDTO(BaseModel):
    provider_id: str
    model_id: str | None = None
    edits: list[ConfigDefinitionCopyEditDTO]


ConfigDefinitionKind = Literal["providers", "model_plans", "agents"]


class ConfigDefinitionSourcesDTO(BaseModel):
    gateway_id: str
    workspace_id: str
    nodes: list[ConfigNodeInspectionDTO]
    layer_by_key: dict[str, ConfigSourceLayer]


class ConfigDefinitionSyncExportDTO(BaseModel):
    gateway_id: str
    workspace_id: str
    source_key: str
    labels: dict[str, str]
    definitions: dict[str, object]
    source_revision: str
    omitted_paths: list[str]


class ConfigDefinitionSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    intent: ConfigSourceEditRequest
    kind: ConfigDefinitionKind
    definitions: dict[str, dict[str, object]] = Field(min_length=1)
    related_definitions: dict[ConfigDefinitionKind, dict[str, dict[str, object]]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def distinct_categories(self) -> ConfigDefinitionSyncRequest:
        if self.kind in self.related_definitions or any(not items for items in self.related_definitions.values()):
            raise ValueError("导入类别不能重复或为空")
        return self


class ConfigDefinitionDraft(BaseModel):
    jsonc: str
    additions: list[str]
    updates: list[str]
    credentials_missing: list[str]
    unchanged: list[str]
    changed_paths: list[str]


class ConfigDefinitionSyncPreviewDTO(ConfigDefinitionDraft):
    candidate_digest: str
    shadowed_paths: list[str]
    restart_paths: list[str]
    effective_paths: list[str]


class ConfigRestartCandidateDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_ref: str
    pending_revision: int
    target_generation: str
    state: Literal["pending_restart", "recovery_required"]


class ConfigRestartPreparationDTO(BaseModel):
    candidate: ConfigRestartCandidateDTO | None


class ConfigStartupContractDTO(BaseModel):
    """Workspace 启动 pending 所需的元数据；不返回候选 payload。"""

    model_config = ConfigDict(hide_input_in_errors=True)

    candidate_ref: str
    target_generation: str
    fencing_token: str = Field(repr=False)
    expected_proof: ConfigPendingHealthProofRequest


class ConfigRestartFailureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error: str = Field(min_length=1, max_length=2000)
    old_runtime_recovered: bool = True


class ConfigPendingHealthProofRequest(BaseModel):
    """新 Workspace generation 返回的脱敏 pending 加载证明。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    config_domain: Literal["workspace"]
    loaded_source: Literal["pending"]
    candidate_id: str = Field(min_length=1)
    loaded_commit_revision: int = Field(ge=0)
    effective_digest: str = Field(min_length=1)
    candidate_digest: str = Field(min_length=1)
    secret_binding_digest: str = Field(min_length=1)
    generation_id: str = Field(min_length=1)
    fencing_token_digest: str = Field(min_length=1)


class ConfigRestartReceiptDTO(BaseModel):
    committed: bool


class ConfigPendingDiscardRequest(BaseModel):
    """丢弃 pending 所需的旧 active 安全基线。"""

    model_config = ConfigDict(extra="forbid")

    expected_active_revision: int = Field(ge=0)
    expected_active_digest: str = Field(min_length=1)


class ConfigEventDTO(BaseModel):
    event_seq: int
    event_id: str
    config_domain: str
    candidate_id: str | None = None
    attempt_id: str | None = None
    apply_id: str | None = None
    idempotency_key: str | None = None
    commit_revision: int | None = None
    active_revision: int | None = None
    pending_revision: int | None = None
    source: str
    result: Literal[
        "applied",
        "restart_required",
        "restart_failed",
        "apply_failed",
        "rejected",
        "conflict",
        "discarded",
        "recovery_required",
        "unchanged",
    ]
    activation_scope: Literal[
        "current",
        "next_job",
        "next_session",
        "restart_workspace",
        "restart_gateway",
        "mixed",
        "unknown",
    ] = "unknown"
    changed_paths: list[str] = Field(default_factory=list)
    applied_paths: list[str] = Field(default_factory=list)
    deferred_paths: list[str] = Field(default_factory=list)
    error: str | None = None
    occurred_at: str


class ConfigEventsDTO(BaseModel):
    cursor: int
    events: list[ConfigEventDTO] = Field(default_factory=list)
    has_more: bool = False
