from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    model_validator,
)

from app.core.resource_uri import parse_session_thread_uri
from app.schemas.internal_v2.session import SessionDTO


def _require_generation_source_uri(value: str) -> str:
    # 来源允许 Session 或 Thread，保持历史字节和悬空引用，不查当前 catalog。
    parse_session_thread_uri(value)
    return value


_GenerationSourceURI = Annotated[
    str, AfterValidator(_require_generation_source_uri), PlainSerializer(_require_generation_source_uri),
]


class SessionCatalogNodeDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    node_id: str
    kind: Literal["folder", "session"]
    name: str
    parent_node_id: str | None = None
    session_id: str | None = None
    folder_id: str | None = None
    has_children: bool = False
    archived_at: datetime | None = None
    archive_parent_path: str | None = None
    node_revision: int
    # catalog 权威 state：active=已提交可见；deleting=逻辑删除中（pending）。
    # 前端据此区分 confirmed 与 pending，不把 deleting 子树当正常节点渲染。
    state: Literal["active", "deleting"] = "active"
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 会话目录节点同时携带菜单和导航所需的完整会话元数据；消息历史不属于此字段。
    session: SessionDTO | None = None


class SessionCatalogSyncDTO(BaseModel):
    gateway_id: str
    workspace_id: str
    source: Literal["authoritative", "gateway_mirror"]
    stale: bool
    authoritative_confirmed_at: datetime | None = None
    error: str | None = None


class SessionCatalogVersionDTO(BaseModel):
    workspace_id: str
    catalog_revision: int = Field(ge=0)
    projection_revision: str


class SessionCatalogPageDTO(BaseModel):
    revision: str = Field(description="catalog_revision 与配置 owner 已发布 revision 的固定大小版本摘要；Provider 默认配置变化也会使分页 cursor 失效。")
    catalog_revision: int = Field(description="SQLite 权威 catalog 的整体版本计数，与节点 node_revision 和字符串内容摘要 revision 分别独立；分页 cursor 同时绑定整体版本和内容摘要。")
    parent_node_id: str | None = None
    items: list[SessionCatalogNodeDTO] = Field(default_factory=list)
    cursor: str | None = None
    total: int = 0
    consistency_warning: str | None = None
    sync: SessionCatalogSyncDTO | None = None


class SessionCatalogBreadcrumbDTO(BaseModel):
    revision: str = Field(description="catalog_revision 与配置 owner 已发布 revision 的固定大小版本摘要；Provider 默认配置变化也会使分页 cursor 失效。")
    catalog_revision: int = Field(description="SQLite 权威 catalog 的整体版本计数，与节点 node_revision 和字符串内容摘要 revision 分别独立；分页 cursor 同时绑定整体版本和内容摘要。")
    items: list[SessionCatalogNodeDTO] = Field(default_factory=list)
    node_id: str
    sync: SessionCatalogSyncDTO | None = None


class SessionCatalogSearchResultDTO(BaseModel):
    node: SessionCatalogNodeDTO
    breadcrumb: list[SessionCatalogNodeDTO] = Field(default_factory=list)
    relative_path: str


class SessionCatalogSearchResultsDTO(BaseModel):
    revision: str = Field(description="catalog_revision 与配置 owner 已发布 revision 的固定大小版本摘要；Provider 默认配置变化也会使分页 cursor 失效。")
    catalog_revision: int = Field(description="SQLite 权威 catalog 的整体版本计数，与节点 node_revision 和字符串内容摘要 revision 分别独立；分页 cursor 同时绑定整体版本和内容摘要。")
    items: list[SessionCatalogSearchResultDTO] = Field(default_factory=list)
    cursor: str | None = None
    total: int = 0


class SessionCatalogExportDTO(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    revision: str = Field(description="catalog_revision 与配置 owner 已发布 revision 的固定大小版本摘要；Provider 默认配置变化也会使分页 cursor 失效。")
    catalog_revision: int = Field(description="SQLite 权威 catalog 的整体版本计数，与节点 node_revision 和字符串内容摘要 revision 分别独立；分页 cursor 同时绑定整体版本和内容摘要。")
    items: list[SessionCatalogNodeDTO] = Field(default_factory=list)
    node_ids: list[str] = Field(default_factory=list)
    complete: bool = True
    sync: SessionCatalogSyncDTO | None = None


class SessionGenerationGeneratorTypeDTO(BaseModel):
    type_id: str
    version: str


class SessionGenerationPlacementDTO(BaseModel):
    kind: Literal["workspace", "session", "session_folder"]
    workspace_id: str
    session_id: str | None = None
    folder_id: str | None = None

    @model_validator(mode="after")
    def validate_target(self) -> SessionGenerationPlacementDTO:
        if self.kind == "session" and self.session_id is None:
            raise ValueError("session placement 缺少 session_id")
        if self.kind == "session_folder" and self.folder_id is None:
            raise ValueError("session_folder placement 缺少 folder_id")
        return self


class SessionGenerationContextSourceDTO(BaseModel):
    kind: Literal["fresh", "live_session", "snapshot"] = "fresh"
    workspace_id: str | None = None
    session_id: str | None = None
    thread_id: str | None = None
    snapshot_id: str | None = None

    @model_validator(mode="after")
    def validate_source(self) -> SessionGenerationContextSourceDTO:
        if self.kind == "live_session" and not all((self.workspace_id, self.session_id, self.thread_id)):
            raise ValueError("live_session context source 缺少 workspace_id/session_id/thread_id")
        return self


class SessionGenerationTargetDTO(BaseModel):
    workspace_id: str
    session_id: str
    thread_id: str = Field(min_length=1)


class SessionGenerationStrategyDTO(BaseModel):
    mode: Literal[
        "new_per_run",
        "continue_existing",
        "fork_new_and_report_back",
    ]
    target: SessionGenerationTargetDTO | None = None
    concurrency: Literal["queue"] = "queue"
    report_back: Literal[
        "none",
        "link",
        "summary",
        "summary_and_link",
        "full",
        "continue_agent",
    ] = "none"

    @model_validator(mode="after")
    def validate_target(self) -> SessionGenerationStrategyDTO:
        if self.mode == "new_per_run" and self.target is not None:
            raise ValueError("new_per_run strategy 不允许 target")
        if self.mode != "new_per_run" and self.target is None:
            raise ValueError(f"{self.mode} strategy 缺少 target")
        return self


class SessionGenerationUIPolicyDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    on_run_started: Literal["stay", "open_generated"] = "stay"
    on_run_completed: Literal["none", "notify", "open_generated", "open_on_failure"] = "notify"


class SessionGenerationActionConfigDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    generator_type: SessionGenerationGeneratorTypeDTO
    config: dict[str, object] = Field(default_factory=dict)
    placement: SessionGenerationPlacementDTO
    context_source: SessionGenerationContextSourceDTO
    session_strategy: SessionGenerationStrategyDTO
    title_template: str = Field(default="{generator.name}", min_length=1, max_length=500)
    path_template: list[str] = Field(default_factory=list, max_length=20)
    created_from_uri: _GenerationSourceURI | None = None
    gateway_id: str | None = None
    ui_policy: SessionGenerationUIPolicyDTO = Field(default_factory=SessionGenerationUIPolicyDTO)
    mount_missing: Literal["pause", "fail"] = "pause"
    delete_outputs: Literal["keep", "cascade"] = "keep"


class SessionGenerationDefinitionDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    generator_type: SessionGenerationGeneratorTypeDTO
    name: str
    config: dict[str, object] = Field(default_factory=dict)
    placement: SessionGenerationPlacementDTO
    context_source: SessionGenerationContextSourceDTO
    session_strategy: SessionGenerationStrategyDTO
    execution_workspace_id: str


class SessionGenerationExecuteRequest(SessionGenerationDefinitionDTO):
    run_id: str
    generator_id: str
    idempotency_key: str
    title: str
    navigation_path: list[str] = Field(default_factory=list)


class SessionGenerationValidateRequest(SessionGenerationDefinitionDTO):
    title_template: str = Field(min_length=1, max_length=500)
    path_template: list[str] = Field(default_factory=list, max_length=20)


class SessionGenerationValidationDTO(BaseModel):
    workspace_id: str
    provider_available: bool
    reason: str | None = None

    @model_validator(mode="after")
    def validate_reason(self) -> SessionGenerationValidationDTO:
        if self.provider_available == bool(self.reason):
            raise ValueError("不可用 provider 必须提供原因，可用时不得带不可用原因")
        return self


class SessionGenerationPreviewRequest(BaseModel):
    """目标工作区内的导航命名预览，不接受物理路径。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=200)
    title_template: str = Field(min_length=1, max_length=500)
    path_template: list[str] = Field(default_factory=list, max_length=20)
    session_title: str = Field(default="生成会话", min_length=1, max_length=500)
    generated_at: datetime | None = None
    placement_kind: Literal["workspace", "session", "session_folder"] = "workspace"
    placement_node_id: str | None = None
    session_strategy: Literal[
        "new_per_run", "continue_existing", "fork_new_and_report_back"
    ] = "new_per_run"
    target_session_id: str | None = None

    @model_validator(mode="after")
    def validate_locators(self) -> SessionGenerationPreviewRequest:
        if (self.placement_kind == "workspace") != (self.placement_node_id is None):
            raise ValueError("workspace 挂载不得指定节点，其他挂载必须指定节点")
        if (self.session_strategy == "new_per_run") != (self.target_session_id is None):
            raise ValueError("new_per_run 不得指定目标，其他策略必须指定目标会话")
        return self


class SessionGenerationPreviewDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str
    title: str
    path_segments: list[str]
    navigation_path: list[str]
    physical_location: Literal["unallocated", "existing_session"]
    target_session_id: str | None = None


class SessionGenerationOutputDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    kind: Literal["session"] = "session"
    workspace_id: str
    session_id: str
    title: str | None = None
    navigation_path: list[str] = Field(default_factory=list)


class SessionGenerationExecuteResultDTO(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    run_id: str
    status: Literal["completed", "queued", "reporting", "failed", "skipped", "partial", "cancelled"]
    outputs: list[SessionGenerationOutputDTO] = Field(default_factory=list)
    message_id: str | None = None
    job_id: str | None = None
    report_back_job_id: str | None = None
    error: str | None = None


class SessionGenerationCapabilityDTO(BaseModel):
    type_id: str
    supported_versions: list[str] = Field(default_factory=list)
    config_schema: dict[str, object]


class SessionGenerationCapabilitiesDTO(BaseModel):
    items: list[SessionGenerationCapabilityDTO] = Field(default_factory=list)
