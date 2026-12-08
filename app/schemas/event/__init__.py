"""
事件模式的 discriminated union 实现。

每个事件类型都有独立的、带 `type` 字面量字段的 Schema，
使用 Pydantic 的 discriminated union 功能实现类型安全。

参考：kilocode/packages/opencode/src/session/status.ts
"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PlainSerializer,
    model_validator,
)

from app.core.resource_uri import parse_session_artifact_uri
from app.domain.itemized.execution_admission import ExecutionBinding
from app.schemas.internal_v2.job import JobDispatchSnapshotDTO
from app.schemas.internal_v2.pending_request import (
    QueueDispatchBoundary,
    QueueDispatchPolicy,
)
from app.schemas.internal_v2.session_changes import SessionChangeFileURI

# assistant 文本流的载体闭集：``markdown`` 为可见正文，``reasoning`` 为思考内容。
TextStreamKind = Literal["markdown", "reasoning"]

# ============= 1. 基础事件结构（所有事件的公共字段） =============

class BaseEvent(BaseModel):
    """所有事件的基类"""
    # 此次登记现行事件 envelope 为 v1；后续不兼容字段变化必须递增，不混用 Trace SQLite schema。
    format_version: Literal[1] = 1
    event_id: str
    part_id: str | None = None
    job_id: str
    step_id: str | None = None
    agent_id: str | None = None
    timestamp: datetime = Field(description="事件的带时区时间，接口按 ISO8601 表达；默认 EventFactory 在取得发布锁前构造事件时取当前 UTC，显式传入的合法偏移保留，非持久化或广播完成时刻。")

    @model_validator(mode="after")
    def validate_part_identity(self) -> Self:
        if self.timestamp.tzinfo is None:
            raise ValueError("事件 timestamp 必须包含时区")
        event_type = getattr(self, "type", None)
        if event_type in {
            "text_start",
            "text_delta",
            "text_end",
            "tool_call_start",
            "tool_call_end",
        } and not self.part_id:
            raise ValueError(f"{event_type} 事件缺少 part_id")
        return self


# ============= 2. 各事件的Payload Schema（不含type字段） =============

class MessageCreatedPayload(BaseModel):
    """MESSAGE_CREATED 事件的 payload"""
    message_id: str
    session_id: str
    thread_id: str = Field(min_length=1)
    role: str
    content: str
    attachments: list[Any] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class JobCreatedPayload(BaseModel):
    """JOB_CREATED 事件的 payload"""
    session_id: str
    thread_id: str = Field(min_length=1)
    message: str
    agent_id: str
    message_id: str | None = None
    attachments: list[Any] = Field(default_factory=list)
    message_created_at: datetime | None = None
    message_metadata: dict[str, Any] = Field(default_factory=dict)
    execution_binding: ExecutionBinding | None = None
    gateway_id: str | None = None
    request_id: str | None = None
    queue_dispatch_policy: QueueDispatchPolicy | None = None
    enqueue_sequence: int | None = Field(default=None, ge=1)
    queue_snapshot_version: int = Field(default=0, ge=0)


class JobStartedPayload(BaseModel):
    """JOB_STARTED 事件的 payload。"""
    # started 冻结真实执行 owner；终态与重启收口不得把 Job 映射到默认 thread。
    session_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    dispatch: JobDispatchSnapshotDTO


class JobCompletedPayload(BaseModel):
    """JOB_COMPLETED 事件的 payload"""
    result: str = ""
    session_id: str | None = None


class JobCancelledPayload(BaseModel):
    """JOB_CANCELLED 事件的 payload。"""
    session_id: str | None = None


class JobFailedPayload(BaseModel):
    """JOB_FAILED 事件的 payload"""
    error: str
    code: str | None = None
    timeout_seconds: float | None = None
    session_id: str | None = None


class StatusChangePayload(BaseModel):
    """STATUS_CHANGE 事件的 payload"""
    status: str
    reason: str
    execution_id: str | None = None
    session_id: str | None = None
    title: str | None = None
    blocked_by_job_id: str | None = None
    queued_jobs_ahead: int | None = Field(default=None, ge=0)
    queued_job_count: int | None = Field(default=None, ge=0)
    pending_job_count: int | None = Field(default=None, ge=1)
    message_id: str | None = None
    enqueue_sequence: int | None = Field(default=None, ge=1)
    queue_dispatch_policy: QueueDispatchPolicy | None = None
    boundary: QueueDispatchBoundary | None = None
    queue_snapshot_version: int = Field(default=0, ge=0)


class AgentStartPayload(BaseModel):
    """AGENT_START 事件的 payload"""
    message: str | None = None
    agent_id: str


class AgentStepPayload(BaseModel):
    """AGENT_STEP 事件的 payload"""
    phase: str | None = None


class GoalUpdatedPayload(BaseModel):
    session_id: str
    thread_id: str
    goal: dict[str, Any]


class GoalClearedPayload(BaseModel):
    session_id: str
    thread_id: str
    control_revision: int = Field(ge=0)
    sync_version: int = Field(ge=0)


class ModelTokenUsagePayload(BaseModel):
    """最后一次模型请求的 token 统计。"""

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cache_read_input_tokens: int | None = Field(default=None, ge=0)
    model_calls: int = Field(default=0, ge=0)
    reported_model_calls: int = Field(default=0, ge=0)


class AgentEndPayload(BaseModel):
    """AGENT_END 事件的 payload"""
    final_text: str = ""
    agent_id: str
    token_usage: ModelTokenUsagePayload = Field(
        default_factory=ModelTokenUsagePayload
    )


class ToolCallStartPayload(BaseModel):
    """TOOL_CALL_START 事件的 payload"""
    execution_id: str
    tool_name: str
    args: dict[str, JsonValue] = Field(default_factory=dict)
    agent_id: str | None = None
    skill_names: list[str] = Field(default_factory=list)
    invocation_tool_name: str | None = None
    call_index: int | None = Field(default=None, ge=0)


class FileEditPayload(BaseModel):
    """工具产生的可审查文件变更摘要。"""
    model_config = ConfigDict(extra="forbid")
    edit_id: str
    file_path: SessionChangeFileURI
    kind: str
    additions: int = 0
    deletions: int = 0


def _require_tool_result_uri(value: str) -> str:
    parsed = parse_session_artifact_uri(value)
    if parsed.session_artifact_kind != "tool-results":
        raise ValueError("工具输出引用必须指向工具结果产物")
    return parsed.display_uri


_ToolResultURI = Annotated[str, AfterValidator(_require_tool_result_uri), PlainSerializer(_require_tool_result_uri)]


class ToolOutputReferencePayload(BaseModel):
    """过大工具输出在工作区内的持久化引用。"""
    type: Literal["tool_output"] = "tool_output"
    path: _ToolResultURI
    read_path: _ToolResultURI
    tool_name: str
    tool_call_id: str
    byte_count: int
    line_count: int
    content_sha256: str
    truncated: bool = True


class ToolCallEndPayload(BaseModel):
    """TOOL_CALL_END 事件的 payload"""
    execution_id: str
    tool_call_id: str
    tool_name: str
    result: str = ""
    status: Literal["success", "error"] = "success"
    failed: bool = False
    agent_id: str | None = None
    invocation_tool_name: str | None = None
    skill_names: list[str] = Field(default_factory=list)
    tool_output: ToolOutputReferencePayload | None = None
    file_edit: FileEditPayload | None = None
    file_edits: list[FileEditPayload] = Field(default_factory=list)
    call_index: int | None = Field(default=None, ge=0)


class ErrorPayload(BaseModel):
    """ERROR 事件的 payload"""
    error: str
    phase: str


class LLMRequestPayload(BaseModel):
    """LLM_REQUEST 事件的 payload"""
    model: str
    timestamp: int


class ModelFailedPayload(BaseModel):
    """单个候选模型调用失败事件的 payload。"""
    provider_id: str
    model: str
    error_type: str
    error: str


class SessionInterruptedPayload(BaseModel):
    """SESSION_INTERRUPTED 事件的 payload"""
    session_id: str
    phase: str
    tool_name: str | None = None
    interrupted_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    code: str | None = None
    message: str | None = None
    resumable: bool = False


class TextDeltaPayload(BaseModel):
    """TEXT_DELTA 事件的 payload"""
    text: str
    kind: TextStreamKind
    carrier_type: str | None = None
    content_block_index: int | None = Field(default=None, ge=0)
    item_index: int | None = Field(default=None, ge=0)


class TextStartPayload(BaseModel):
    """TEXT_START 事件的 payload（标记 assistant 文本开始）"""
    kind: TextStreamKind
    carrier_type: str | None = None
    content_block_index: int | None = Field(default=None, ge=0)
    item_index: int | None = Field(default=None, ge=0)


class TextEndPayload(BaseModel):
    """TEXT_END 事件的 payload（标记 assistant 文本结束）"""
    kind: TextStreamKind
    carrier_type: str | None = None
    content_block_index: int | None = Field(default=None, ge=0)
    item_index: int | None = Field(default=None, ge=0)
    text: str = ""


# ============= 3. 具体事件类型（带type字面量） =============

class MessageCreatedEvent(BaseEvent):
    """消息已创建事件"""
    type: Literal["message_created"] = "message_created"
    payload: MessageCreatedPayload


class JobCreatedEvent(BaseEvent):
    """任务已创建事件"""
    type: Literal["job_created"] = "job_created"
    payload: JobCreatedPayload


class JobStartedEvent(BaseEvent):
    """任务已开始事件"""
    type: Literal["job_started"] = "job_started"
    payload: JobStartedPayload


class JobCompletedEvent(BaseEvent):
    """任务已完成事件"""
    type: Literal["job_completed"] = "job_completed"
    payload: JobCompletedPayload = Field(default_factory=JobCompletedPayload)


class JobCancelledEvent(BaseEvent):
    """任务已取消事件"""
    type: Literal["job_cancelled"] = "job_cancelled"
    payload: JobCancelledPayload = Field(default_factory=JobCancelledPayload)


class JobFailedEvent(BaseEvent):
    """任务失败事件"""
    type: Literal["job_failed"] = "job_failed"
    payload: JobFailedPayload


class StatusChangeEvent(BaseEvent):
    """状态变更事件"""
    type: Literal["status_change"] = "status_change"
    payload: StatusChangePayload


class GoalUpdatedEvent(BaseEvent):
    type: Literal["goal_updated"] = "goal_updated"
    payload: GoalUpdatedPayload


class GoalClearedEvent(BaseEvent):
    type: Literal["goal_cleared"] = "goal_cleared"
    payload: GoalClearedPayload


class AgentStartEvent(BaseEvent):
    """Agent开始执行事件"""
    type: Literal["agent_start"] = "agent_start"
    payload: AgentStartPayload


class AgentStepEvent(BaseEvent):
    """Agent执行步骤事件"""
    type: Literal["agent_step"] = "agent_step"
    payload: AgentStepPayload


class AgentEndEvent(BaseEvent):
    """Agent执行结束事件"""
    type: Literal["agent_end"] = "agent_end"
    payload: AgentEndPayload


class ToolCallStartEvent(BaseEvent):
    """工具调用开始事件"""
    type: Literal["tool_call_start"] = "tool_call_start"
    payload: ToolCallStartPayload


class ToolCallEndEvent(BaseEvent):
    """工具调用结束事件"""
    type: Literal["tool_call_end"] = "tool_call_end"
    payload: ToolCallEndPayload


class ErrorEvent(BaseEvent):
    """错误事件"""
    type: Literal["error"] = "error"
    payload: ErrorPayload


class LLMRequestEvent(BaseEvent):
    """LLM请求事件"""
    type: Literal["llm_request"] = "llm_request"
    payload: LLMRequestPayload


class ModelFailedEvent(BaseEvent):
    """单个候选模型调用失败事件。"""
    type: Literal["model_failed"] = "model_failed"
    payload: ModelFailedPayload


class SessionInterruptedEvent(BaseEvent):
    """session 被用户打断事件"""
    type: Literal["session_interrupted"] = "session_interrupted"
    payload: SessionInterruptedPayload


class TextStartEvent(BaseEvent):
    """Assistant 文本开始事件"""
    type: Literal["text_start"] = "text_start"
    payload: TextStartPayload


class TextDeltaEvent(BaseEvent):
    """Assistant 文本增量事件"""
    type: Literal["text_delta"] = "text_delta"
    payload: TextDeltaPayload


class TextEndEvent(BaseEvent):
    """Assistant 文本结束事件"""
    type: Literal["text_end"] = "text_end"
    payload: TextEndPayload


# ============= 4. Discriminated Union 类型 =============

"""
事件联合类型，Pydantic 会根据 `type` 字段自动推断对应的 payload 类型。

使用示例：
    event: Event = Event.parse_obj(raw_dict)
    if event.type == "agent_start":
        # event 自动推断为 AgentStartEvent
        print(event.payload.message)  # 类型安全！
"""

Event = (
    MessageCreatedEvent
    | JobCreatedEvent
    | JobStartedEvent
    | JobCompletedEvent
    | JobCancelledEvent
    | JobFailedEvent
    | StatusChangeEvent
    | GoalUpdatedEvent
    | GoalClearedEvent
    | AgentStartEvent
    | AgentStepEvent
    | AgentEndEvent
    | ToolCallStartEvent
    | ToolCallEndEvent
    | ErrorEvent
    | LLMRequestEvent
    | ModelFailedEvent
    | SessionInterruptedEvent
    | TextStartEvent
    | TextDeltaEvent
    | TextEndEvent
)
