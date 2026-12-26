from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from app.domain.itemized.enums import ControlOutcome
from app.domain.itemized.execution_queue import (
    ComposerAdmissionDelivery,
    ComposerDisposition,
)

from .attachment import AttachmentRef, ResolvedAttachmentRef
from .common import MessageRole, RunMode, TimestampedDTO
from .job import (
    JobDispatchSnapshotDTO,
    JobDispatchStatus,
)


class MessageSkillSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skill_refs: list[Annotated[str, Field(min_length=1, max_length=1024)]] = Field(default_factory=list, max_length=8)

    plugin_refs: list[Annotated[str, Field(pattern=r"^plugin:v1:[a-f0-9]{64}$")]] = Field(
        default_factory=list, max_length=8, exclude_if=lambda refs: not refs,
    )

    @field_validator("skill_refs", "plugin_refs")
    @classmethod
    def unique_skill_refs(cls, refs: list[str]) -> list[str]:
        if len(set(refs)) != len(refs):
            raise ValueError("同一条消息不能重复选择同一来源")
        return refs


class ComposerSkillDTO(BaseModel):
    id: str
    name: str
    description: str


class MessageCreateRequest(BaseModel):
    role: MessageRole = MessageRole.user
    content: str
    attachments: list[AttachmentRef] = Field(default_factory=list)
    metadata: dict[str, object] = Field(default_factory=dict)
    skill_selection: MessageSkillSelection | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("metadata")
    @classmethod
    def validate_channel_source(cls, value: dict[str, object]) -> dict[str, object]:
        if value.get("channel_source") is not None:
            ChannelMessageSource.model_validate(value["channel_source"])
        return value


class ChannelMessageSource(BaseModel):
    """外部聊天的来源数据；不包含执行目标，也不授予路由或审批权限。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gateway_id: str = Field(min_length=1)
    package_id: str = Field(min_length=1)
    plugin_id: str = Field(min_length=1)
    provider_id: str = Field(min_length=1)
    account_id: str = Field(min_length=1)
    tenant_id: str | None = None
    conversation_kind: Literal["direct", "group"]
    conversation_id: str = Field(min_length=1)
    topic_id: str | None = None
    source_message_id: str = Field(min_length=1)
    sender_id: str = Field(min_length=1)
    sender_name: str = Field(min_length=1)


class RunOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal[RunMode.single_agent] = RunMode.single_agent
    agent_id: str | None = None
    response_mode: Literal["stream"] = "stream"
    async_run: Literal[True] = Field(default=True, alias="async")
    max_steps: Literal[20] = 20
    timeout_seconds: Literal[600] = 600
    context: dict[str, object] = Field(default_factory=dict, max_length=0)
    delivery: ComposerAdmissionDelivery = "after_execution"


class MessageRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: MessageCreateRequest
    run: RunOptions
    operation_id: str = Field(min_length=1, max_length=200)
    selection_revision: int | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)


class MessageRunAccepted(BaseModel):
    operation_id: str | None = None
    message_id: str
    job_id: str
    # 独立任务返回真实 Turn；不创建 Turn 的执行显式为空。
    turn_id: str | None
    status: JobDispatchStatus
    dispatch: JobDispatchSnapshotDTO
    # 普通 Session 聊天入口显式解析出的 main thread；实际执行 Turn 归属该 thread。
    thread_id: str


class ComposerInputAccepted(BaseModel):
    operation_id: str
    session_id: str
    thread_id: str
    message_id: str
    delivery: ComposerAdmissionDelivery
    disposition: ComposerDisposition
    received_commit_id: int
    revision: int
    job_id: str | None
    execution_id: str | None
    turn_id: str | None
    assembly_id: str | None
    model_call_id: str | None = None
    model_dispatch_state: str | None = None
    execution_outcome: ControlOutcome | None = None


class MessageSubmissionResultDTO(BaseModel):
    session_id: str
    thread_id: str
    operation_id: str
    status: Literal["accepted", "unknown"]
    accepted: ComposerInputAccepted | None = None


class ExecutionSteerReceiptDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    operation_id: str
    session_id: str
    thread_id: str
    execution_id: str
    job_id: str
    turn_id: str
    message_id: str
    item_id: str
    status: Literal["pending", "applied", "not_applied"]
    revision: int
    created_at: str
    reason: str | None = None
    assembly_id: str | None = None
    model_call_id: str | None = None
    after_model_call_id: str | None = None


TurnReplayAction = Literal["retry_failed", "regenerate", "edit_and_continue"]


class MessageReplayAttachmentSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attachments: list[AttachmentRef] = Field(default_factory=list)


class MessageReplayRequest(BaseModel):
    operation_id: str | None = Field(default=None, min_length=1, max_length=200)
    action: TurnReplayAction
    content: str | None = None
    acknowledge_context_only: bool = False
    selection_revision: int | None = Field(default=None, ge=1)
    attachment_selection: MessageReplayAttachmentSelection | None = None
    skill_selection: MessageSkillSelection | None = None


class MessageReplayAccepted(ComposerInputAccepted):
    action: TurnReplayAction
    replaced_message_id: str
    workspace_changes_reverted: Literal[False] = False
    notice: str


class MessageDTO(TimestampedDTO):
    message_id: str
    session_id: str
    # 该可见消息所属的权威 thread；由服务层按 catalog 冻结 main pointer 回填，
    # 不得用 session_id 冒充（普通 Session 入口恒为 main thread）。
    thread_id: str = Field(min_length=1)
    role: MessageRole
    content: str
    attachments: list[ResolvedAttachmentRef] = Field(default_factory=list)
    metadata: dict[str, object] = Field(default_factory=dict)
    _skill_blocks: tuple[dict[str, object], ...] = PrivateAttr(default=())


class AgentStateMessagesDTO(BaseModel):
    session_id: str
    message_count: int
    jsonl: str


class ClientActionReadyDTO(BaseModel):
    channel: str


class ClientActionRequestDTO(BaseModel):
    action_id: str
    operation_id: str
    session_id: str
    thread_id: str
    kind: str
    payload: dict[str, object]


class ClientActionReplyDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: str = Field(pattern=r"^[0-9a-f]{64}$")
    action_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    phase: Literal["begin", "finish"]
    result: dict[str, object] = Field(max_length=32)
