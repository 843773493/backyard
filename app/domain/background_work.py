"""后台任务状态、步骤与持久邮箱消息的纯数据合同。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class BackgroundMessageKind(str, Enum):
    normal = "normal"
    interrupt = "interrupt"


class BackgroundMessageDTO(BaseModel):
    message_id: str
    session_id: str
    thread_id: str
    source_id: str
    kind: BackgroundMessageKind
    content: str
    payload: dict[str, JsonValue] = Field(default_factory=dict)
    timestamp: datetime


class BackgroundToolResultIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    model_call_id: str = Field(min_length=1)
    tool_call_id: str = Field(min_length=1)


class BackgroundMessageBatchMetadata(BaseModel):
    session_id: str
    thread_id: str
    consumption_id: str
    source_id: str | None = None
    interrupted: bool = False
    timed_out: bool = False
    last_message_id: str | None = None
    collected_at: datetime
    tool_result_identity: BackgroundToolResultIdentity | None = None


class BackgroundMessageBatchDTO(BackgroundMessageBatchMetadata):
    messages: list[BackgroundMessageDTO] = Field(default_factory=list)


class BackgroundConsumptionState(BackgroundMessageBatchMetadata):
    """消费只冻结原邮箱的范围与完成事实，不复制消息正文。"""

    after_sequence: int = Field(ge=0)
    through_sequence: int = Field(ge=0)
    message_count: int = Field(ge=0)


ACTIVE_BACKGROUND_TASK_STATUSES = frozenset({"pending", "running", "reconcile_required"})
BackgroundTaskStatus = Literal[
    "pending", "running", "reconcile_required", "completed", "cancelled", "failed", "deleted"
]


class BackgroundTaskDescriptor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str = Field(min_length=1)
    version: int = Field(ge=1)
    payload: dict[str, JsonValue]


class PersistentTaskEvaluationOwner(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    batch_key: str | None = Field(default=None, min_length=1, max_length=128, exclude_if=lambda value: value is None)
    recovery_attempt: bool = Field(default=False, exclude_if=lambda value: not value)


@dataclass(slots=True)
class BackgroundTaskHandle:
    task_id: str
    session_id: str
    thread_id: str
    agent_id: str
    descriptor: BackgroundTaskDescriptor
    checkpoint: dict[str, JsonValue]
    status: BackgroundTaskStatus
    created_at: datetime
    lease_id: str
    fencing_token: int = 0
    runtime_generation: int = 0
    started_at: datetime | None = None
    ended_at: datetime | None = None
    metadata: dict[str, JsonValue] = field(default_factory=dict)
    external_effect_pending: bool = False

    @property
    def task_name(self) -> str:
        return self.descriptor.kind

    @property
    def descriptor_version(self) -> int:
        return self.descriptor.version

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id, "session_id": self.session_id,
            "thread_id": self.thread_id, "agent_id": self.agent_id,
            "task_name": self.task_name, "status": self.status,
            "created_at": self.created_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
            "descriptor": self.descriptor.model_dump(mode="json"),
            "checkpoint": self.checkpoint, "metadata": self.metadata,
            "fencing_token": self.fencing_token,
            "runtime_generation": self.runtime_generation,
            "lease_id": self.lease_id,
            "external_effect_pending": self.external_effect_pending,
        }


@dataclass(frozen=True, slots=True)
class BackgroundTaskSummary:
    task_id: str
    session_id: str
    thread_id: str
    agent_id: str
    task_name: str
    descriptor_version: int
    status: BackgroundTaskStatus
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    metadata: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class BackgroundTaskStep:
    checkpoint: dict[str, JsonValue]
    completed: bool = False
    messages: tuple[BackgroundMessageDTO, ...] = ()
    result: dict[str, JsonValue] | None = None
    result_message_ids: tuple[str, ...] = ()
