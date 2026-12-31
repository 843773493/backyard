from __future__ import annotations

from typing import Literal

from backyard_plugin_sdk.tool_ui import ActivityTiming, ToolCallUi
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.domain.itemized.derived_execution import COMPOSER_PREDICTION_DRAFT_BYTES
from app.schemas.event import ModelTokenUsagePayload

MessageStreamJsonObject = dict[str, JsonValue]

StreamStatus = Literal[
    "open",
    "interrupting",
    "completed",
    "interrupted",
    "failed",
]
ToolExecutionStatus = Literal["running", "completed", "failed"]
ToolExecutionOutcome = Literal[
    "success",
    "provider_error",
    "execution_lost",
    "outcome_unknown",
    "cancelled",
]
ActivityStatus = Literal[
    "running",
    "waiting",
    "stopping",
    "completed",
    "failed",
    "unknown",
]
ActivityOutcome = Literal[
    "success",
    "user_interrupt",
    "provider_error",
    "execution_lost",
    "outcome_unknown",
]


class _MessageStreamDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

class TranscriptHistoryVersionDTO(_MessageStreamDTO):
    projection_epoch: int = Field(ge=1)
    history_view_revision: int = Field(ge=0)

class TranscriptPositionDTO(TranscriptHistoryVersionDTO):
    active_turn_stream_id: str | None
    stream_epoch: str | None = Field(min_length=1, max_length=64)
    internal_execution_id: str | None = Field(default=None, min_length=1)


class TranscriptSettledDTO(_MessageStreamDTO):
    job_id: str = Field(min_length=1)
    prediction_event_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class TranscriptSnapshotReferenceDTO(_MessageStreamDTO):
    stream_epoch: str = Field(min_length=1, max_length=64)
    turn_id: str = Field(min_length=1)
    turn_stream_id: str = Field(min_length=1)
    event_seq: int = Field(ge=0)
    job_id: str | None = None


class ComposerPredictionRequest(_MessageStreamDTO):
    model_config = ConfigDict(hide_input_in_errors=True)

    event_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    request_key: str = Field(pattern=r"^[0-9a-f]{32}$")
    draft: str = Field(max_length=COMPOSER_PREDICTION_DRAFT_BYTES)

    @model_validator(mode="after")
    def _validate_draft(self) -> ComposerPredictionRequest:
        if len(self.draft.encode("utf-8")) > COMPOSER_PREDICTION_DRAFT_BYTES:
            raise ValueError("预测草稿超出上传上限")
        return self


class ComposerPredictionDTO(_MessageStreamDTO):
    status: Literal["ready", "empty", "stale", "busy", "failed"]
    suggestion: str | None = Field(default=None, min_length=1, max_length=480)


class MessageStreamFailureDTO(_MessageStreamDTO):
    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    details: dict[str, JsonValue] | None = None
    after_interrupt_requested: bool | None = None
    resumable: bool | None = None
    terminal_commit_id: int | None = Field(default=None, ge=1)
    terminal_outcome: str | None = None


class MessageStreamItemAnchorDTO(_MessageStreamDTO):
    item_id: str = Field(min_length=1)
    view_id: str = Field(min_length=1)
    view_revision: int = Field(ge=0)
    carrier_type: str | None = None
    tool_attempt_id: str | None = Field(default=None, min_length=1)


class StreamHistoryHandoffDTO(_MessageStreamDTO):
    view_id: str = Field(min_length=1)
    view_revision: int = Field(ge=0)
    snapshot_seq: int = Field(ge=1)
    tool_count: int = Field(ge=0)
    reasoning_count: int = Field(ge=0)
    subcall_count: int = Field(ge=0)
    item_count: int = Field(ge=0)


class MessageStreamBlockSnapshotDTO(_MessageStreamDTO):
    activity_timing: ActivityTiming | None = None
    block_id: str = Field(min_length=1)
    block_index: int | None = Field(default=None, ge=0)
    carrier_type: str | None = None
    status: str | None = None
    text: str | None = None
    items: list[MessageStreamJsonObject] = Field(default_factory=list)
    redacted: bool | None = None
    projection: str | None = None
    model_call_id: str | None = Field(default=None, min_length=1)
    completion_reason: str | None = None
    partial: bool | None = None
    started_seq: int | None = Field(default=None, ge=0)
    last_event_seq: int | None = Field(default=None, ge=0)
    completed_seq: int | None = Field(default=None, ge=0)
    started_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None
    history_anchor: MessageStreamItemAnchorDTO | None = None


class MessageStreamToolExecutionSnapshotDTO(_MessageStreamDTO):
    ui: ToolCallUi | None = None
    activity_timing: ActivityTiming | None = None
    # tool_execution_id 标识一次工具执行；tool_call_id 是对应模型调用作用域内
    # 的规范工具调用身份。当前工具执行事件将 tool_attempt_id 写成同一个执行 ID；
    # 它是执行关联标识，不是模型调用序号，也不表示工具重试次数。
    tool_execution_id: str = Field(min_length=1)
    tool_call_id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    status: ToolExecutionStatus
    result: str | None = None
    error: str | None = None
    outcome: ToolExecutionOutcome | None = None
    completion_reason: str | None = None
    started_seq: int | None = Field(default=None, ge=0)
    last_event_seq: int | None = Field(default=None, ge=0)
    completed_seq: int | None = Field(default=None, ge=0)
    started_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None
    # 真实完成观察，区别于完成事件的 completed_at 镜像发布时间。
    execution_completed_at: str | None = None
    tool_invocation_id: str | None = None
    # 当前与 tool_execution_id 相同，用于关联这次执行；不是模型调用序号或重试计数。
    tool_attempt_id: str | None = None


class MessageStreamToolCallDTO(_MessageStreamDTO):
    # tool_call_id 是对应模型调用作用域内的规范工具调用身份。
    tool_call_id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    arguments: MessageStreamJsonObject | None = None
    status: str | None = None
    arguments_complete: bool | None = None
    adopted: bool | None = None
    completion_reason: str | None = None
    started_seq: int | None = Field(default=None, ge=0)
    last_event_seq: int | None = Field(default=None, ge=0)
    completed_seq: int | None = Field(default=None, ge=0)
    started_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None
    tool_invocation_id: str | None = None
    # 若投影提供此关联标识，表示对应工具执行；当前执行事件将它写成执行 ID，
    # 不用它表示模型调用序号或工具重试次数。
    tool_attempt_id: str | None = None
    provider_call_index: int | None = Field(default=None, ge=0)
    model_call_id: str | None = Field(default=None, min_length=1)
    arguments_anchor: MessageStreamItemAnchorDTO | None = None
    result_anchor: MessageStreamItemAnchorDTO | None = None


class MessageStreamModelCallSnapshotDTO(_MessageStreamDTO):
    model_call_id: str = Field(min_length=1)
    # 模型调用在本轮消息流中的递增序号；由每次 model.started 推进，区别于工具执行 ID。
    attempt: int | None = Field(default=None, ge=0)
    status: str | None = None
    outcome: str | None = None
    completion_reason: str | None = None
    retryable: bool | None = None
    model: str | None = None
    usage: ModelTokenUsagePayload | None = None
    started_seq: int | None = Field(default=None, ge=0)
    last_event_seq: int | None = Field(default=None, ge=0)
    completed_seq: int | None = Field(default=None, ge=0)
    started_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None


class MessageStreamActivityDTO(_MessageStreamDTO):
    activity_id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    parent_activity_id: str | None = None
    scope_ref: str | None = None
    status: ActivityStatus
    outcome: ActivityOutcome | None = None
    summary: str | None = None
    cancellable: bool | None = None
    resumable: bool | None = None
    side_effect_policy: str | None = None
    resource_refs: list[str] = Field(default_factory=list)
    detail: MessageStreamJsonObject | None = None
    detail_ref: str | None = None
    updated_at: str | None = None
    detail_available: bool | None = None
    detail_error: str | None = None
    settled_by_stream_failure: bool | None = None
    started_seq: int | None = Field(default=None, ge=0)
    last_event_seq: int | None = Field(default=None, ge=0)
    completed_seq: int | None = Field(default=None, ge=0)
    started_at: str | None = None
    completed_at: str | None = None


class MessageStreamResourceRefDTO(_MessageStreamDTO):
    resource_id: str = Field(min_length=1)
    lease_id: str | None = None
    operation_id: str | None = None
    status: str | None = None


class MessageStreamActiveStateDTO(_MessageStreamDTO):
    kind: str = Field(min_length=1)
    phase: str = Field(min_length=1)
    entity_id: str = Field(min_length=1)
    carrier_type: str | None = None
    block_id: str | None = None
    tool_call_id: str | None = None
    tool_execution_id: str | None = None
    activity_id: str | None = None
    activity_kind: str | None = None
    status: str = Field(min_length=1)
    outcome: ToolExecutionOutcome | None = None
    last_kind: str | None = None
    last_phase: str | None = None
    reason: str | None = None
    detail_ref: str | None = None
    tool_invocation_id: str | None = None
    tool_attempt_id: str | None = None


class MessageStreamInterruptStateDTO(_MessageStreamDTO):
    request_id: str = Field(min_length=1)
    status: str = Field(min_length=1)
    reason: str | None = None
    fact_confirmed: bool | None = None


class MessageStreamRecoveryStateDTO(_MessageStreamDTO):
    status: str = Field(min_length=1)
    code: str | None = None
    message: str | None = None
    resumable: bool | None = None


class MessageStreamSnapshotDTO(_MessageStreamDTO):
    """消息流快照 HTTP 投影；字段与 message_stream.proto 的公共投影一一对应。"""

    session_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    turn_id: str = Field(min_length=1)
    turn_stream_id: str = Field(min_length=1)
    workspace_id: str | None = Field(default=None, min_length=1)
    terminal_commit_id: int | None = Field(default=None, ge=1)
    terminal_outcome: str | None = None
    execution_id: str | None = None
    started_at: str | None = None
    snapshot_seq: int = Field(ge=0)
    history_handoff: StreamHistoryHandoffDTO | None = None
    stream_epoch: str = Field(min_length=1, max_length=64)
    stream_status: StreamStatus
    agent_loop_status: str = Field(min_length=1)
    current_model_call_id: str | None = None
    # 当前模型调用的轮内序号；每次 model.started 递增，不是工具执行 attempt。
    current_attempt: int = Field(ge=0)
    blocks: list[MessageStreamBlockSnapshotDTO] = Field(default_factory=list)
    tool_executions: list[MessageStreamToolExecutionSnapshotDTO] = Field(
        default_factory=list
    )
    failure: MessageStreamFailureDTO | None = None
    resumable: bool
    tool_calls: list[MessageStreamToolCallDTO] = Field(default_factory=list)
    model_calls: list[MessageStreamModelCallSnapshotDTO] = Field(
        default_factory=list
    )
    activities: list[MessageStreamActivityDTO] = Field(default_factory=list)
    resource_refs: list[MessageStreamResourceRefDTO] = Field(default_factory=list)
    active_state: MessageStreamActiveStateDTO | None = None
    interrupt_state: MessageStreamInterruptStateDTO | None = None
    recovery: MessageStreamRecoveryStateDTO | None = None
