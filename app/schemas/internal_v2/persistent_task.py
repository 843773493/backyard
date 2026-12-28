"""持久任务的运行时校验；公开传输结构以 workspace public.proto 为准。"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jsonpointer import JsonPointer, JsonPointerException
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PlainSerializer,
    field_validator,
    model_validator,
)

from app.core.resource_uri import parse_session_thread_uri
from app.core.time_schedule import MisfirePolicy, TimeSchedule
from app.schemas.canonical_params import CanonicalGatewayId, CanonicalWorkspaceId
from app.schemas.internal_v2.agent_memory import MemoryRoute, MemoryTarget
from app.schemas.internal_v2.goal import SessionGoalDTO, SessionGoalSnapshotDTO
from app.schemas.internal_v2.task_usage import TaskUsageDTO

TaskLifecycle = Literal["active", "paused", "complete", "terminated", "needs_attention"]
TaskRunPhase = Literal["pending", "checking", "delivering", "delivered", "checked", "failed", "suppressed", "skipped"]


def _require_thread_uri(value: str) -> str:
    if parse_session_thread_uri(value)[2] is None:
        raise ValueError("持久任务引用必须明确 Thread URI")
    return value


_TaskThreadURI = Annotated[str, AfterValidator(_require_thread_uri), PlainSerializer(_require_thread_uri)]


class TaskComponentDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["1"]


class TaskTriggerDTO(TaskComponentDTO):
    type_id: Literal["builtin.manual", "builtin.interval", "builtin.cron", "builtin.external", "builtin.execution_end"]
    interval_seconds: int | None = Field(default=None, ge=1)
    expression: str | None = None
    timezone: str = "UTC"
    source_uri: _TaskThreadURI | None = None

    def schedule(self) -> TimeSchedule | None:
        if self.type_id in {"builtin.manual", "builtin.external", "builtin.execution_end"}:
            return None
        kind = "interval" if self.type_id == "builtin.interval" else "cron"
        return TimeSchedule(kind, self.interval_seconds, self.expression, self.timezone)

    @model_validator(mode="after")
    def validate_schedule(self) -> TaskTriggerDTO:
        if self.type_id in {"builtin.manual", "builtin.external", "builtin.execution_end"} and (self.interval_seconds is not None or self.expression is not None or self.timezone != "UTC"):
            raise ValueError("非时间触发不能配置时间计划")
        if (self.type_id == "builtin.execution_end") != (self.source_uri is not None):
            raise ValueError("只有execution_end触发必须配置source_uri")
        if self.type_id == "builtin.interval" and self.expression is not None:
            raise ValueError("interval trigger 不能配置 cron expression")
        if self.type_id == "builtin.cron" and self.interval_seconds is not None:
            raise ValueError("cron trigger 不能配置 interval_seconds")
        self.schedule()
        return self


class TaskScriptCheckDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    command: list[str] = Field(min_length=1)
    timeout_seconds: float = Field(gt=0)
    output_limit_bytes: int = Field(gt=0)
    memory_limit_mb: int = Field(ge=16)

    @model_validator(mode="after")
    def validate_command(self) -> TaskScriptCheckDTO:
        if not self.command[0] or any("\0" in argument for argument in self.command):
            raise ValueError("脚本命令需要非空程序且参数不能包含NUL")
        return self


class TaskRuleCheckDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    pointer: str
    expected: JsonValue

    @field_validator("pointer")
    @classmethod
    def validate_pointer(cls, value: str) -> str:
        try:
            JsonPointer(value)
        except JsonPointerException as error:
            raise ValueError("规则pointer必须是有效JSON Pointer") from error
        return value


class TaskHistoryTargetDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    gateway_id: CanonicalGatewayId
    workspace_id: CanonicalWorkspaceId
    connection_id: str | None = Field(default=None, min_length=1, max_length=128)


class TaskHistoryScopeDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    targets: tuple[TaskHistoryTargetDTO, ...] = Field(min_length=1, max_length=64)
    range: Literal["absolute", "current_week", "previous_week"]
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    timezone: str = "UTC"
    include_tool_results: bool = False

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if len({(target.gateway_id, target.workspace_id) for target in self.targets}) != len(self.targets):
            raise ValueError("完整历史任务不能重复选择同一工作区")
        if self.range == "absolute":
            if self.start is None or self.end is None or self.start >= self.end:
                raise ValueError("完整历史任务需要有效的半开区间")
        elif self.start is not None or self.end is not None:
            raise ValueError("相对时间范围不接受绝对时间")
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as error:
            raise ValueError(f"未知历史取材时区: {self.timezone}") from error
        return self

    def window(self, triggered_at: datetime) -> tuple[datetime, datetime]:
        if self.start is not None and self.end is not None:
            return self.start.astimezone(UTC), self.end.astimezone(UTC)
        zone = ZoneInfo(self.timezone)
        local = triggered_at.astimezone(zone)
        monday = local.date() - timedelta(days=local.weekday())
        if self.range == "previous_week":
            monday -= timedelta(days=7)
        start = datetime.combine(monday, time.min, tzinfo=zone)
        end = datetime.combine(monday + timedelta(days=7), time.min, tzinfo=zone)
        return start.astimezone(UTC), end.astimezone(UTC)


class TaskModelCheckDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    thread_uri: _TaskThreadURI
    instruction: str = Field(min_length=1)
    history: TaskHistoryScopeDTO | None = Field(default=None, exclude_if=lambda value: value is None)


class TaskConditionDTO(TaskComponentDTO):
    type_id: Literal["builtin.always", "builtin.script", "builtin.rule", "builtin.model"]
    script: TaskScriptCheckDTO | None = None
    rule: TaskRuleCheckDTO | None = None
    model: TaskModelCheckDTO | None = None

    @model_validator(mode="after")
    def validate_component(self) -> TaskConditionDTO:
        if ((self.type_id == "builtin.script") != (self.script is not None)
                or (self.type_id == "builtin.rule") != (self.rule is not None)
                or (self.type_id == "builtin.model") != (self.model is not None)):
            raise ValueError("判断器必须配置对应参数，不能配置其它判断器参数")
        return self


class TaskContextDTO(TaskComponentDTO):
    type_id: Literal["builtin.literal"]
    content: str
    mode: Literal["event", "state"] = "event"


class RuntimeSourceActionDTO(TaskComponentDTO):
    type_id: Literal["builtin.runtime_source"]
    target_uri: _TaskThreadURI
    delivery_mode: Literal["queue", "start_or_steer_turn", "mailbox", "context_only"] = "queue"


class HistoryMemoryActionDTO(TaskComponentDTO):
    type_id: Literal["builtin.history_memory"]
    target_uri: _TaskThreadURI
    memory_audience: Literal["workspace", "home"]
    memory_target: MemoryTarget | None = None
    memory_default: bool = False

    @model_validator(mode="after")
    def validate_memory_target(self) -> Self:
        if self.memory_target is not None and self.memory_target.audience != self.memory_audience:
            raise ValueError("长期记忆任务的受众与目标库不一致")
        if self.memory_default and self.memory_audience != "home":
            raise ValueError("只有个人记忆可以绑定默认用户数据来源")
        return self


class BoundHistoryMemoryAction(HistoryMemoryActionDTO):
    """只在确认后的不可变任务定义中保存原登记。公开请求和响应仍用父类型。"""

    memory_target: MemoryTarget
    registration_id: str | None

    @property
    def route(self) -> MemoryRoute:
        entry = parse_session_thread_uri(self.target_uri)[0].gateway_authority
        if entry is None:
            raise ValueError("长期记忆任务未绑定发起 Gateway")
        return MemoryRoute(target=self.memory_target, entry_gateway_id=entry, registration_id=self.registration_id)


TaskActionDTO = Annotated[RuntimeSourceActionDTO | HistoryMemoryActionDTO, Field(discriminator="type_id")]


class TaskPoliciesDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    completion: Literal["continuous", "after_delivery"] = "continuous"
    misfire: MisfirePolicy = "skip"
    match_mode: Literal["first_match", "rising_edge", "each_match"] = "each_match"


class PersistentTaskConfigurationDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=200)
    trigger: TaskTriggerDTO
    condition: TaskConditionDTO
    context: TaskContextDTO
    action: TaskActionDTO
    policies: TaskPoliciesDTO = Field(default_factory=TaskPoliciesDTO)
    token_budget: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def isolate_model_thread(self) -> PersistentTaskConfigurationDTO:
        if not self.context.content:
            raise ValueError("上下文动作需要非空提示内容")
        if (isinstance(self.action, RuntimeSourceActionDTO) and self.action.delivery_mode == "mailbox"
                and self.context.mode == "state"):
            raise ValueError("邮箱只接收事件内容；持续状态请使用上下文发布")
        if isinstance(self.action, HistoryMemoryActionDTO) and (
            self.condition.model is None or self.condition.model.history is None
        ):
            raise ValueError("长期记忆输出需要完整历史任务")
        if self.condition.model is not None:
            def identity(uri: str) -> tuple[str, str, str | None]:
                resource, session_id, thread_id = parse_session_thread_uri(uri)
                return resource.scope_id, session_id, thread_id

            judge = identity(self.condition.model.thread_uri)
            action_target = identity(self.action.target_uri)
            if judge == action_target or (self.trigger.source_uri is not None and judge == identity(self.trigger.source_uri)):
                raise ValueError("判断Thread必须与动作Thread及执行结束来源Thread分离，避免自触发")
        return self


class PersistentTaskDTO(TaskUsageDTO, frozen=True):
    task_id: str
    workspace_id: str
    revision: int
    definition_revision: int
    sync_version: int = 0
    application_type: Literal["persistent_task", "goal"] = "persistent_task"
    application_version: Literal["1"] = "1"
    configuration: PersistentTaskConfigurationDTO | None = None
    goal: SessionGoalDTO | None = None
    lifecycle: TaskLifecycle
    phase: str
    reason: str | None = None
    recovering: bool = False
    created_at: datetime
    updated_at: datetime
    next_run_at: datetime | None = None
    keep_visible: bool = False
    terminal_pending: bool = False

    @model_validator(mode="after")
    def validate_application(self) -> PersistentTaskDTO:
        if self.application_type == "persistent_task":
            if self.configuration is None or self.goal is not None:
                raise ValueError("持久任务必须只有组件配置")
        elif self.goal is None or self.configuration is not None or self.goal.goal_id != self.task_id:
            raise ValueError("Goal 任务必须关联同一身份的 Goal 状态，不能配置普通自动化组件")
        return self


class PersistentTaskRecordDTO(PersistentTaskDTO, frozen=True):
    """调度与组件执行的内部类型；公开管理响应统一使用 PersistentTaskDTO。"""

    application_type: Literal["persistent_task"] = "persistent_task"
    configuration: PersistentTaskConfigurationDTO = Field()
    goal: None = None


class TaskDecisionSummaryDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    decision: Literal["wait", "proceed", "complete", "needs_attention"]
    reason: str = Field(min_length=1)


class TaskDecisionDTO(TaskDecisionSummaryDTO):
    result: dict[str, JsonValue] = Field(default_factory=dict)


class TaskDeliveryDTO(BaseModel):
    state: Literal["saved", "accepted", "mailbox_received"]
    source_id: str
    item_id: str | None = None
    source_revision: str | None = None
    job_id: str | None = None
    execution_id: str | None = None
    mailbox_message_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    input_operation_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class TaskEvaluationDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    thread_uri: _TaskThreadURI
    source_item_id: str | None = None
    job_id: str | None = None
    execution_id: str | None = None
    derived_task_id: str | None = None

    @model_validator(mode="after")
    def validate_reference(self) -> Self:
        previous = (self.source_item_id, self.job_id, self.execution_id)
        if (self.derived_task_id is None and not all(previous)) or (self.derived_task_id is not None and any(previous)):
            raise ValueError("模型判断必须引用一次实际受理")
        return self


class PersistentTaskRunDTO(BaseModel):
    run_id: str
    task_id: str
    task_revision: int
    definition_revision: int
    trigger_key: str
    request_id: str | None = None
    trigger_type: Literal["manual", "interval", "cron", "external", "execution_end"] = "manual"
    scheduled_for: datetime | None = None
    trigger_payload: dict[str, JsonValue] | None = None
    evaluation: TaskEvaluationDTO | None = None
    check_only: bool
    phase: TaskRunPhase
    decision: TaskDecisionDTO | None = None
    delivery: TaskDeliveryDTO | None = None
    error: str | None = None
    created_at: datetime
    updated_at: datetime


class TaskThreadTargetDTO(BaseModel, frozen=True):
    model_config = ConfigDict(hide_input_in_errors=True)

    session_id: str
    thread_id: str
    uri: _TaskThreadURI


class TaskInputConsumptionDTO(BaseModel, frozen=True):
    execution_id: str
    model_call_id: str
    assembly_id: str
    request_hash: str | None


class TaskInputReceiptDTO(BaseModel, frozen=True):
    disposition: Literal["queued", "pending_steering", "opened", "applied", "withdrawn", "not_applied"]
    message_id: str
    execution_id: str | None = None
    job_id: str | None = None
    assembly_id: str | None = None
    model_call_id: str | None = None
    model_dispatch_state: str | None = None


class PersistentTaskRunDetailDTO(BaseModel, frozen=True):
    run: PersistentTaskRunDTO
    configuration: PersistentTaskConfigurationDTO
    check_input: dict[str, JsonValue]
    work_target: TaskThreadTargetDTO | None = None
    evaluation_target: TaskThreadTargetDTO | None = None
    action_content: str | None = None
    execution_outcome: str | None = None
    consumption: TaskInputConsumptionDTO | None = None
    input_receipt: TaskInputReceiptDTO | None = None


class PersistentTaskCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=1)
    configuration: PersistentTaskConfigurationDTO
    enabled: bool = True


class PersistentTaskUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    configuration: PersistentTaskConfigurationDTO


class PersistentTaskControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    action: Literal["pause", "resume", "terminate", "archive", "keep_visible"]
    expected_sync_version: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def require_visibility_version(self) -> PersistentTaskControlRequest:
        if self.action in {"archive", "keep_visible"} and self.expected_sync_version is None:
            raise ValueError("任务展示操作需要当前同步版本")
        return self


class PersistentTaskCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=1)
    expected_revision: int = Field(ge=1)
    check_only: bool = False


class PersistentTaskNotificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    idempotency_key: str = Field(min_length=1)
    payload: dict[str, JsonValue]


class TaskRuntimeStatusDTO(BaseModel, frozen=True):
    state: Literal["starting", "running", "stopping", "stopped", "failed"]
    recovering_tasks: int = Field(ge=0)
    error: str | None = None


class PersistentTaskRunSummaryDTO(BaseModel):
    run_id: str
    task_id: str
    run_sequence: int
    definition_revision: int
    check_only: bool
    phase: TaskRunPhase
    trigger_type: Literal["manual", "interval", "cron", "external", "execution_end"]
    scheduled_for: datetime | None = None
    created_at: datetime
    updated_at: datetime
    decision: TaskDecisionSummaryDTO | None = None
    delivery: TaskDeliveryDTO | None = None
    evaluation: TaskEvaluationDTO | None = None
    error: str | None = None


TaskListView = Literal["all", "current", "history"]
TaskListKind = Literal["goal", "task", "script", "model"]


class PersistentTaskListDTO(BaseModel):
    items: list[PersistentTaskDTO]
    runtime: TaskRuntimeStatusDTO
    active_runs: list[PersistentTaskRunSummaryDTO] = Field(default_factory=list)
    session_goal: SessionGoalSnapshotDTO | None = None
    history_invalidated: bool = True
    next_before: str | None = None


class PersistentTaskRunListDTO(BaseModel):
    items: list[PersistentTaskRunSummaryDTO]
    next_before: str | None = None


class PersistentTaskChangedDTO(BaseModel):
    task_id: str
    task: PersistentTaskDTO | None = None
    run: PersistentTaskRunSummaryDTO | None = None
