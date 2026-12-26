from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.domain.reasoning_effort import ReasoningEffort
from app.domain.session_catalog import NavigationDeleteSettlement, SessionKind
from app.schemas.canonical_params import CanonicalThreadId

from .agent import ModelPlanId
from .common import TimestampedDTO
from .session_context import (
    SessionContextScope,
    SessionContextURI,
    SessionResourceIdentity,
)
from .session_resource import SessionResourceKind
from .workspace_resource import WorkspaceResourceDTO

TitleSource = Literal["default", "user", "auto"]
SessionForkMode = Literal["last_completed_turn_fork", "view_prefix_fork", "full_rollout_copy"]
ThreadActivityStatus = Literal[
    "idle", "pending", "queued", "running", "waiting_user", "paused", "completed", "failed", "interrupted", "cancelled",
]
SessionForkCreationKind = Literal["new_session_main", "new_child_thread"]
SessionForkResourceAction = Literal["reuse_reference", "retain_reference", "copy_snapshot", "omit", "unsupported"]


class SessionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = "新会话"
    agent_id: str | None = None
    folder_id: str | None = None
    operation_id: str | None = Field(default=None, min_length=1, max_length=200)


class ForkItemSelector(BaseModel):
    """精确来源 Thread 内的 item 前缀选择；不携带调用方观察 revision。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    item_id: str = Field(min_length=1)
    view_id: str | None = Field(default=None, min_length=1)
    anchor_mode: Literal["inclusive", "before"] = "inclusive"


class SessionTaskEmptyContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["empty"] = "empty"


class SessionTaskCompletedContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["last_completed_turn_fork"] = "last_completed_turn_fork"


class SessionTaskPrefixContext(ForkItemSelector):
    mode: Literal["view_prefix_fork"] = "view_prefix_fork"


SessionTaskContext = Annotated[
    SessionTaskEmptyContext | SessionTaskCompletedContext | SessionTaskPrefixContext,
    Field(discriminator="mode"),
]


class SessionForkOwnerReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["terminal", "browser"]
    resource_id: str = Field(min_length=1)
    workspace_id: str = Field(min_length=1)
    expected_revision: int = Field(ge=1, description="attach 的 CAS 预期版本，必须为正数并与当前 owner revision 匹配。")


class SessionForkResourceChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_uri: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    action: SessionForkResourceAction
    owner_reference: SessionForkOwnerReference | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if (self.resource_uri is None) == (self.owner_reference is None):
            raise ValueError("fork resource 必须且只能提供静态 URI 或 typed owner reference")
        if self.owner_reference is not None and self.action not in {"reuse_reference", "omit"}:
            raise ValueError("live resource 只能显式复用原实例或不继承")
        return self


class SessionForkGoalSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_budget: int | None = Field(default=None, gt=0)


class SessionForkResourceResult(BaseModel):
    resource_uri: SessionContextURI | None = Field(default=None, exclude_if=lambda value: value is None)
    action: SessionForkResourceAction
    availability: Literal["available", "unavailable"]
    target_uri: SessionContextURI | None = None
    reason: str | None = None
    owner_reference: SessionForkOwnerReference | None = Field(default=None, exclude_if=lambda value: value is None)
    owner_resource: WorkspaceResourceDTO | None = Field(default=None, exclude_if=lambda value: value is None)
    operation_state: Literal["not_dispatched", "dispatching", "committed", "rejected"] | None = Field(default=None, exclude_if=lambda value: value is None)
    committed_revision: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="本次 attach 的历史提交 revision；尚未提交时省略，当前 owner 版本见 owner_resource.owner_revision。",
    )


class SessionForkBranchContext(BaseModel):
    """用户分支的独立上下文；空对象也启用历史参考边界。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    instructions: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )


class SessionNameSuggestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str = Field(pattern=r"^op_[0-9a-f]{32}$")
    expected_revision: int = Field(ge=1, strict=True)


class SessionNameSuggestionDTO(BaseModel):
    title: str
    task_id: str


class SessionNameSuggestionPolicyDTO(BaseModel):
    enabled: bool
    revision: int = Field(ge=1)


class SessionForkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=1)
    source_uri: str = Field(min_length=1, description="精确来源 Thread URI；Session 兼容入口由 service 按 catalog main 归一。")
    source_view_id: str | None = Field(default=None, min_length=1, description="显式 view 约束；前缀模式省略时按 item 定位。")
    source_view_revision: int | None = Field(default=None, ge=0, description="前缀模式为调用方观察位置；其它模式保持严格 revision 约束。")
    anchor_item_id: str | None = Field(default=None, min_length=1, description="冻结来源 view 中点击的稳定 item 身份。")
    mode: SessionForkMode = "view_prefix_fork"
    anchor_mode: Literal["inclusive", "before"] = Field(default="inclusive", description="inclusive 包含点击 item；before 不包含点击 item。")
    target_container_uri: str = Field(min_length=1, description="创建容器 URI；结果 thread_uri/thread_id 才是实际新目标 Thread。")
    creation_kind: SessionForkCreationKind = "new_child_thread"
    title: str | None = None
    reset_fork_number: bool = Field(default=False, exclude_if=lambda value: not value)
    relationship: Literal["detached", "pinned"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
        description="显式请求独立副本或带保留的副本。省略时由目标创建 owner 决定。",
    )
    resources: list[SessionForkResourceChoice] = Field(default_factory=list)
    goal: SessionForkGoalSelection | None = None
    target_agent_id: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    persistent_task_ids: list[str] = Field(default_factory=list, max_length=100, exclude_if=lambda value: not value)
    branch_context: SessionForkBranchContext | None = Field(default=None, exclude_if=lambda value: value is None)
    naming_intent: Literal["after_publish"] | None = Field(default=None, exclude_if=lambda value: value is None)
    use_target_idle_timing: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def validate_fork_point(self) -> Self:
        if self.naming_intent is not None and (self.mode != "view_prefix_fork" or self.title is not None):
            raise ValueError("Fork 自动命名要求未指定名称的显式前缀 Fork")
        if self.mode == "view_prefix_fork" and self.anchor_item_id is None:
            raise ValueError("view_prefix_fork 必须提供点击 item")
        if self.mode != "view_prefix_fork" and (self.source_view_id is None or self.source_view_revision is None):
            raise ValueError("非前缀 fork 必须提供 source view/revision")
        if self.mode == "full_rollout_copy" and (self.anchor_item_id is not None or self.anchor_mode != "inclusive"):
            raise ValueError("full_rollout_copy 不能携带截断锚点")
        if self.creation_kind == "new_child_thread" and self.goal is not None:
            raise ValueError("Goal 只能在显式创建新 Session main 时继承")
        if self.creation_kind == "new_child_thread" and self.target_agent_id is not None:
            raise ValueError("只能为新会话指定目标 Agent")
        identities = [
            ("uri", choice.resource_uri) if choice.owner_reference is None else
            (choice.owner_reference.kind, choice.owner_reference.workspace_id, choice.owner_reference.resource_id)
            for choice in self.resources
        ]
        if len(set(identities)) != len(identities):
            raise ValueError("同一 fork resource 不能重复选择")
        if len(set(self.persistent_task_ids)) != len(self.persistent_task_ids):
            raise ValueError("同一持续任务不能重复复制")
        return self

    @property
    def item_selector(self) -> ForkItemSelector | None:
        if self.mode != "view_prefix_fork":
            return None
        assert self.anchor_item_id is not None
        return ForkItemSelector(item_id=self.anchor_item_id, view_id=self.source_view_id, anchor_mode=self.anchor_mode)


class SessionForkResourceSourceDTO(BaseModel):
    """冻结正文依赖及可选静态资源的来源事实；不表示目标许可。"""

    resource_uri: SessionContextURI
    name: str | None = Field(description="领域 owner 的资源名称展示投影，不由 URI 推断。")
    content_type: str | None = Field(description="领域 owner 的资源正文类型展示投影。")
    availability: Literal["available", "unavailable"] = Field(description="来源 owner/blob 的可用性事实，不表示目标授权或可复制许可。")
    required_for_context: bool = Field(description="本次冻结选择的正文依赖，不表示附件的永久属性或目标授权。")


class SessionForkSourcePointDTO(BaseModel):
    """服务按真实 Thread 索引冻结的弹窗来源；前端不猜 item 或追随 latest。"""

    source_uri: SessionContextURI
    source_view_id: str
    source_view_revision: int
    anchor_item_id: str | None = Field(description="所选范围的有效截止 item；完整历史或无默认点击锚点时为空。")
    child_container_uri: SessionContextURI
    main_container_uri: SessionContextURI
    title: str = Field(description="下一分支名称的预览；提交时由来源 Thread 分配实际编号。")
    source_title: str = Field(description="来源 Thread 的显示名称。")
    goal_available: bool = Field(description="来源 Session 是否有可选 Goal，不表示已经继承到目标。")
    source_agent_id: str
    resources: list[SessionForkResourceSourceDTO]
    resource_mode: SessionForkMode
    resource_anchor_mode: Literal["inclusive", "before"]
    live_resources: list[WorkspaceResourceDTO] = Field(default_factory=list)
    anchor_kind: str | None = Field(default=None, exclude_if=lambda value: value is None)
    anchor_preview: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ArchiveOperationDTO(BaseModel):
    operation_id: str
    sequence: int
    state: Literal["running", "committed", "rejected", "cancelled", "dependency_failed"]
    receipt_revision: int
    error_detail: str | None = None


class ThreadDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str = Field(pattern=r"^op_[0-9a-f]{32}$")
    expected_session_node_revision: int = Field(ge=1)
    expected_thread_catalog_revision: int = Field(ge=1)
    preview_operation_id: str | None = Field(default=None, pattern=r"^op_[0-9a-f]{32}$")


class ThreadDeleteTargetDTO(BaseModel):
    thread_id: str
    parent_thread_id: str | None
    title: str


class ThreadDeleteResultDTO(BaseModel):
    session_id: str
    thread_id: str
    operation_id: str
    state: Literal["confirmation_required", "rejected", "deleting", "completed", "parent_deletion"]
    receipt_revision: int
    committed_revision: int | None = None
    parent_operation_id: str | None = None
    parent_settlement: NavigationDeleteSettlement | None = None
    parent_receipt_revision: int | None = None
    error_code: str | None = None
    error_detail: str | None = None
    impact_tree: list[ThreadDeleteTargetDTO] = Field(default_factory=list)


class ThreadSelectionDTO(BaseModel):
    session_id: str
    thread_id: str
    agent_id: str
    model_plan_id: ModelPlanId
    revision: int
    reasoning_effort: ReasoningEffort | None = None
    display_title: str | None = None
    session_node_revision: int | None = None
    thread_catalog_revision: int | None = None
    session_archived_at: datetime | None = None
    archived_at: datetime | None = None
    session_archive_operation: ArchiveOperationDTO | None = None
    thread_archive_operation: ArchiveOperationDTO | None = None
    thread_delete_operation: ThreadDeleteResultDTO | None = None
    idle_timing_source: Literal["fork", "agent"] | None = None


class ThreadArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    archived: bool
    operation_id: str = Field(pattern=r"^op_[0-9a-f]{32}$")
    expected_session_node_revision: int = Field(ge=1)
    expected_thread_catalog_revision: int = Field(ge=1)


class ThreadArchiveResultDTO(BaseModel):
    selection: ThreadSelectionDTO
    operation: ArchiveOperationDTO


class ThreadSelectionUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    agent_id: str | None = Field(default=None, min_length=1)
    model_plan_id: ModelPlanId | None = None
    use_agent_default: bool = False
    reasoning_effort: ReasoningEffort | None = None
    clear_reasoning_effort: bool = False
    use_agent_idle_timing: bool = False

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if self.model_plan_id is not None and self.use_agent_default:
            raise ValueError("显式模型方案与采用 Agent 默认互斥")
        if self.reasoning_effort is not None and self.clear_reasoning_effort:
            raise ValueError("设置与清除思考强度互斥")
        changes_model = (self.agent_id is not None or self.model_plan_id is not None or self.use_agent_default
                         or "reasoning_effort" in self.model_fields_set or self.clear_reasoning_effort)
        if self.use_agent_idle_timing and changes_model:
            raise ValueError("恢复静默计时继承须独立提交")
        if not changes_model and not self.use_agent_idle_timing:
            raise ValueError("请选择 Agent、模型方案、思考强度或采用默认")
        return self


class SessionDTO(TimestampedDTO):
    """Session catalog 投影；导航祖先、fork 来源及会话时间各有独立来源。"""

    created_at: datetime = Field(description="Session 创建 intent 冻结并由 catalog 投影的 UTC 创建时刻；导航改名和移动不重写。")
    updated_at: datetime = Field(description="catalog 记录的 Session UTC 时间；导航改名、移动与 Thread 改选不推进。")
    session_id: str
    workspace_id: str
    resource_identity: SessionResourceIdentity
    uri: SessionContextURI
    scope: SessionContextScope
    title: str
    title_source: TitleSource = "default"
    node_revision: int | None = None
    archived_at: datetime | None = None
    parent_session_id: str | None = Field(default=None, description="catalog 导航父链中最近祖先 Session 的稳定 ID；随导航移动派生，不表示物理父目录。")
    context_source_session_id: str | None = Field(default=None, description="创建 metadata 冻结的 fork 来源 Session 稳定 ID；独立于导航祖先，普通 Session 可为空。")
    kind: SessionKind = "normal"
    # 普通 Session 入口显式解析出的 main thread 身份；child thread 只能经
    # 精确 (session_id, thread_id) 定位，这里不回退成 session_id。
    thread_id: str | None = None

    @model_validator(mode="after")
    def validate_internal_origin(self) -> Self:
        if self.kind == "context_fork" and self.context_source_session_id is None:
            raise ValueError("context_fork 会话缺少 context_source_session_id")
        return self


class SessionListResultDTO(BaseModel):
    items: list[SessionDTO]
    total: int
    next_cursor: str | None = None
    has_more: bool = False


class SessionForkExportReleaseDTO(BaseModel):
    state: Literal["pending", "confirmed"]
    error: str | None = None


class SessionForkResultDTO(BaseModel):
    session: SessionDTO = Field(description="实际目标 Thread 所属的完整目标 Session；不表示应切换主会话。")
    title: str = Field(description="实际创建时冻结的分支名称。")
    thread_id: str = Field(description="实际新目标 Thread 的稳定身份。")
    thread_uri: SessionContextURI = Field(description="实际新目标 Thread URI，区别于请求的创建容器 URI。")
    target_gateway_id: str = Field(min_length=1, description="实际发布目标的稳定 Gateway 身份；客户端据此匹配已登记路由，不自行解析 URI。")
    creation_kind: SessionForkCreationKind
    source_uri: SessionContextURI
    source_view_id: str
    source_view_revision: int
    anchor_item_id: str | None = None
    mode: SessionForkMode
    resources: list[SessionForkResourceResult] = Field(default_factory=list)
    goal_id: str | None = None
    export_release: SessionForkExportReleaseDTO | None = None
    pending_persistent_tasks: dict[str, str] = Field(default_factory=dict)


class SessionForkOriginDTO(BaseModel):
    source_uri: str
    source_title: str | None = None
    anchor_preview: str | None = None
    mode: SessionForkMode
    anchor_mode: Literal["inclusive", "before"]
    pending_persistent_tasks: list[str] = Field(default_factory=list)


class ChildThreadBlockerDTO(BaseModel):
    kind: str
    reason: str


class ChildThreadRuntimeDTO(BaseModel):
    residency: Literal["cold", "loading", "resident", "unloading"]
    cold_eligible: bool
    execution_state: str
    last_activity_at: datetime | None
    idle_deadline: datetime | None
    blockers: list[ChildThreadBlockerDTO]


class SessionDirectoryChangeDTO(BaseModel):
    resource_ids: list[str] | None
    generation: str
    previous_revision: int | None
    revision: int


class ThreadActivityDTO(BaseModel):
    thread_id: str
    status: ThreadActivityStatus
    paused: bool
    job_id: str | None = None
    execution_id: str | None = None


class ChildThreadSummaryDTO(BaseModel):
    """同一 Session 下子 Thread 的目录、初始执行及报告投影。"""

    archive_operation: ArchiveOperationDTO | None = None
    thread_id: str
    created_at: datetime
    delegation_id: str | None = None
    subagent_type: str | None = None
    title: str | None = None
    admission_state: str | None = None
    activity: ThreadActivityDTO
    sort_at: datetime
    runtime: ChildThreadRuntimeDTO | None = None
    report_execution_id: str | None = None
    report_status: str | None = None
    report_turn_id: str | None = None


class ChildThreadListDTO(BaseModel):
    generation: str
    revision: int
    main_activity: ThreadActivityDTO | None = None
    removed_thread_ids: list[str] = Field(default_factory=list)
    parent_session_id: str
    items: list[ChildThreadSummaryDTO] = Field(default_factory=list)
    total: int
    next_cursor: str | None = None


class SessionMainThreadDTO(BaseModel):
    """Session 唯一权威 main thread 解析结果（8.6 工作区合同）。"""

    session_id: str
    thread_id: str = Field(min_length=1)


class SessionCreatedDTO(SessionDTO):
    initial_thread_selection: ThreadSelectionDTO


class SessionInformationWorkspaceDTO(BaseModel):
    workspace_id: str
    name: str


class SessionInformationSessionDTO(BaseModel):
    """信息面板直接投影同一 Session catalog 时间和导航、来源事实。"""

    session_id: str
    workspace_id: str
    title: str = Field(max_length=512)
    parent_session_id: str | None = Field(default=None, description="catalog 导航父链中最近祖先 Session 的稳定 ID；随导航移动派生，不表示物理父目录。")
    context_source_session_id: str | None = Field(default=None, description="创建 metadata 冻结的 fork 来源 Session 稳定 ID；独立于导航祖先，普通 Session 可为空。")
    kind: SessionKind
    created_at: datetime = Field(description="Session 创建 intent 冻结并由 catalog 投影的 UTC 创建时刻；导航改名和移动不重写。")
    updated_at: datetime = Field(description="catalog 记录的 Session UTC 时间；导航改名、移动与 Thread 改选不推进。")
    title_truncated: bool = False


class SessionInformationExecutionDTO(BaseModel):
    job_id: str | None = None
    status: str = "idle"
    current_tool: str | None = None
    last_error: str | None = None
    last_error_truncated: bool = False


class SessionInformationTraceDTO(BaseModel):
    observed_event_count: int = 0
    last_event_id: str | None = None
    last_event_type: str | None = None
    last_event_at: datetime | None = Field(default=None, description="本次已读取 Trace 中最后一项的来源事件时间；保留显式时区偏移，无 Trace 时为 null，不是诊断快照生成时刻。")
    truncated: bool = False


class SessionInformationResourceDTO(BaseModel):
    resource_id: str = Field(max_length=256)
    kind: SessionResourceKind
    name: str = Field(max_length=512)
    status: str = Field(max_length=128)
    updated_at: datetime
    ended_at: datetime | None = None
    name_truncated: bool = False


class SessionInformationResourceSummaryDTO(BaseModel):
    active: list[SessionInformationResourceDTO] = Field(
        default_factory=list,
        max_length=32,
    )
    recent_closed: list[SessionInformationResourceDTO] = Field(
        default_factory=list,
        max_length=16,
    )
    active_count: int = 0
    recent_closed_count: int = 0
    active_truncated: bool = False
    recent_closed_truncated: bool = False
    historical_omitted: bool = True


class SessionInformationRelationsDTO(BaseModel):
    child_count: int = 0
    child_ids: list[str] = Field(default_factory=list, max_length=32)
    child_ids_truncated: bool = False


class SessionInformationErrorDTO(BaseModel):
    event_id: str
    job_id: str
    type: str
    message: str = Field(max_length=2048)
    timestamp: datetime = Field(description="所选错误 Trace 的来源事件时间；保留其时刻与显式时区偏移，不在收集诊断信息时重新取时。")
    message_truncated: bool = False


class SessionInformationSnapshotDTO(BaseModel):
    kind: Literal["session_diagnostic_snapshot"] = "session_diagnostic_snapshot"
    schema_version: int = 2
    generated_at: datetime = Field(description="诊断读取完成后构造快照时取得的当前 UTC 时刻，接口按 ISO8601 表达；不等同于所含事件时间，也不代表跨 owner 的事务快照。")
    session: SessionInformationSessionDTO
    workspace: SessionInformationWorkspaceDTO
    execution: SessionInformationExecutionDTO
    trace: SessionInformationTraceDTO
    relations: SessionInformationRelationsDTO = Field(
        default_factory=SessionInformationRelationsDTO
    )
    resources: SessionInformationResourceSummaryDTO = Field(
        default_factory=SessionInformationResourceSummaryDTO
    )
    recent_errors: list[SessionInformationErrorDTO] = Field(
        default_factory=list,
        max_length=5,
    )


class DeleteSessionResultDTO(BaseModel):
    session_id: str
    status: str


class SessionControlResultDTO(BaseModel):
    session_id: str
    action: str
    status: str


class SessionInterruptResultDTO(BaseModel):
    session_id: str
    thread_id: CanonicalThreadId
    job_id: str
    execution_id: str
    status: str
    interrupt_request_id: str
    phase: str
    tool_name: str | None = None
    interrupted_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class SessionCompactResultDTO(BaseModel):
    session_id: str
    thread_id: str
    task_id: str | None = None
    status: Literal["scheduled", "compacted", "skipped"]
    message: str
    before_message_count: int
    effective_message_count_before: int
    effective_message_count_after: int
    summarized_message_count: int
    retained_message_count: int
    summary: str | None = None
    strategy: Literal["cache_preserving", "cache_replacement"] | None = None
    compacted_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ThreadCompactionStatusDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str
    thread_id: str
    status: Literal["idle", "preparing_idle", "waiting", "compressing", "recompressing", "scheduled", "generating", "ready", "failed"]
    task_id: str | None = None
    error: str | None = None
    attempt: int | None = Field(default=None, ge=0)


class SessionSkillUntrackRequest(BaseModel):
    """受信 Session untrack 请求：只接受 Skill 逻辑名，不接受路径。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, description="Skill 逻辑名，不是文件路径。")


class SessionSkillUntrackErrorDTO(BaseModel):
    """untrack 确定性失败的闭合错误码与脱敏消息。"""

    code: str
    message: str


class SessionSkillUntrackResultDTO(BaseModel):
    """复用生产 CSM load_skill(mode=untrack) 的同一结果合同（脱敏 DTO）。

    不含物理路径、locator、credential 或正文；display_uri 只能是
    backyard:// 虚拟资源 URI。
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    session_id: str
    thread_id: str
    name: str
    mode: Literal["untrack"]
    status: Literal[
        "loaded", "already_active", "not_tracked", "rebound", "error"
    ]
    display_uri: SessionContextURI | None = None
    revision: str | None = None
    content_hash: str | None = None
    append_status: Literal["appended", "already_active", "none"] = "none"
    tracked: bool = False
    queued: bool = False
    error: SessionSkillUntrackErrorDTO | None = None
