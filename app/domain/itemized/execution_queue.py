"""执行队列只保存已准入输入的调度引用，不持有消息正文。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, NamedTuple

from app.domain.itemized.execution_admission import (
    ExecutionAdmissionCursor,
    ExecutionBinding,
    InternalExecutionIntent,
    TurnExecutionIdentity,
)
from app.domain.reasoning_effort import REASONING_EFFORTS

QueueDispatchPolicy = Literal["after_execution"]
ComposerDelivery = QueueDispatchPolicy
ComposerAdmissionDelivery = Literal["after_execution", "start_or_steer_turn"]
ComposerDisposition = Literal["queued", "pending_steering", "opened", "applied", "not_applied", "withdrawn"]
QueueWithdrawalOutcome = Literal["withdrawn", "claimed", "not_pending"]
QueueWithdrawalScope = Literal["owner", "user", "composer"]


class QueueWithdrawal(NamedTuple):
    outcomes: dict[str, QueueWithdrawalOutcome]
    communication_admissions: tuple[str, ...] = ()
QueueDispatchBoundary = Literal["idle", "execution_finished", "execution_interrupted"]
ExecutionQueuePhase = Literal["queued", "claimed", "started", "terminal"]


class TurnExecutionState(NamedTuple):
    job_id: str
    execution_id: str
    phase: ExecutionQueuePhase
    outcome: str
    pause_execution_id: str | None
    pause_id: str | None


class MessageSubmissionConflictError(ValueError):
    """同一消息操作身份不能对应另一份输入。"""


class QueueOrderConflictError(RuntimeError):
    """领取或排序期间队列已被其他已提交操作推进。"""


@dataclass(frozen=True, slots=True)
class DispatchPrerequisite:
    """领取时由原提交方核验的冻结操作引用。"""

    owner: str
    operation_sequence: int

    def __post_init__(self) -> None:
        if (not isinstance(self.owner, str) or not self.owner
                or type(self.operation_sequence) is not int or self.operation_sequence < 1):
            raise ValueError("派发前置条件必须指定 owner 和原操作序号")


@dataclass(frozen=True, slots=True)
class ComposerQueueReceipt:
    """同一队列项在受理、开轮及封存后的权威结果，不假定有待发 Job。"""

    operation_id: str
    message_id: str
    received_commit_id: int
    submission_hash: str
    delivery: ComposerAdmissionDelivery
    disposition: ComposerDisposition
    job_id: str | None
    execution_id: str | None
    turn_id: str | None
    assembly_id: str | None
    revision: int
    model_call_id: str | None = None
    model_dispatch_state: str | None = None
    execution_outcome: str | None = None


@dataclass(frozen=True, slots=True)
class ExecutionQueueStart:
    """原启动事务中确认的队列版本、首条用户输入和 Composer 开轮回执。"""

    revision: int
    first_input: tuple[str, int, str] | None
    receipt: ComposerQueueReceipt | None


@dataclass(frozen=True, slots=True)
class ComposerQueueInput:
    """待发项引用的冻结内容；调度状态由同一 Thread 的队列行持有。"""

    agent_id: str
    model_plan_id: str
    gateway_id: str | None
    request_id: str | None
    created_at: str
    payload: object
    payload_kind: str
    extensions: dict[str, object]
    reasoning_effort: str | None = None
    # 轮内交付需要在本请求的目录快照中看到原连接。独立接续重新冻结目录。
    required_catalog_member: tuple[str, str] | None = None
    # 已冻结来源的指定分量必须达到本次结果的最低提交版本。
    required_source_revision: tuple[str, str, int] | None = None


ComposerInputSource = Literal["user", "collaboration", "persistent_task"]


@dataclass(frozen=True, slots=True)
class ComposerPendingRecord:
    """不读取正文即可参与调度、摘要及有序队列投影。"""

    session_id: str
    thread_id: str
    operation_id: str
    message_id: str
    received_commit_id: int
    queue_dispatch_policy: ComposerDelivery
    created_at: str
    updated_at: str
    projection_input: ComposerQueueInput | None = None
    background_result: bool = False
    pending_steering: bool = False
    steering_not_applied: bool = False
    source: ComposerInputSource = "user"
    source_steerable: bool = False


@dataclass(frozen=True, slots=True)
class ExecutionQueueInput:
    """准入事务冻结的调度信息，保留历史输入的原始预像。"""

    execution_binding: ExecutionBinding
    message_id: str
    agent_id: str
    model_plan_id: str
    queue_dispatch_policy: QueueDispatchPolicy
    gateway_id: str | None
    request_id: str | None
    created_at: str
    # Composer 本次发送显式选择的思考强度；覆盖 Agent 与模型请求参数。
    reasoning_effort: str | None = None
    # 普通消息操作复用 admission key；hash 只校验同身份的原始请求，不复制正文。
    submission_hash: str | None = None
    # 提交方显式将持续任务设为后台；其余按 execution binding 区分用户输入和内部通知。
    # background 只影响下一项领取，不抢占正在运行的执行。
    background: bool = False
    dispatch_prerequisite: DispatchPrerequisite | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.execution_binding, (TurnExecutionIdentity, InternalExecutionIntent)):
            raise TypeError("队列输入必须携带完整 execution binding")
        if (isinstance(self.execution_binding, InternalExecutionIntent)
                and self.execution_binding.derived_reference is not None):
            raise ValueError("摘要派生 execution 不得进入普通 Agent Job 队列")
        for name in ("message_id", "agent_id", "model_plan_id", "created_at"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"队列输入 {name} 必须是非空字符串")
        for name in ("gateway_id", "request_id"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError(f"队列输入 {name} 必须是非空字符串或 None")
        # 旧冻结预像仍须可读。当前准入 writer 只允许普通投递。
        if self.queue_dispatch_policy not in {"after_execution", "after_execution_interrupt", "supplement"}:
            raise ValueError("队列输入 queue_dispatch_policy 非法")
        if isinstance(self.execution_binding, InternalExecutionIntent) and self.execution_binding.message_id != self.message_id:
            raise ValueError("队列输入与 internal message identity 不一致")
        if not isinstance(self.background, bool):
            raise TypeError("队列后台优先级必须是布尔值")
        if self.reasoning_effort is not None and self.reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(f"队列输入 reasoning_effort 非法: {self.reasoning_effort!r}")
        datetime.fromisoformat(self.created_at)

    @classmethod
    def from_frozen_record(cls, value: Mapping[str, object]) -> ExecutionQueueInput:
        """解码冻结输入；历史调度值不授予新派发资格。"""
        binding = value.get("execution_binding")
        if not isinstance(binding, dict):
            raise TypeError("队列输入缺少 execution binding")
        identity = TurnExecutionIdentity if "turn_id" in binding else InternalExecutionIntent
        # 历史记录的原始预像仍由存储校验，退役调度字段不参与投影。
        fields = {key: item for key, item in value.items() if key != "interrupt_dependency"}
        prerequisite = value.get("dispatch_prerequisite")
        return cls(**{**fields, "execution_binding": identity(**binding),
                      "dispatch_prerequisite": DispatchPrerequisite(**prerequisite) if prerequisite is not None else None})


@dataclass(frozen=True, slots=True)
class ExecutionQueueRecord:
    """原 admission cursor 与调度 claim 的只读投影。"""

    cursor: ExecutionAdmissionCursor
    input: ExecutionQueueInput
    queue_dispatch_policy: QueueDispatchPolicy
    phase: ExecutionQueuePhase
    claim_owner: str | None
    claim_generation: int
    updated_at: str
    outcome: str
    # 仅由原准入事务确定，恢复不重新授予。
    idle_eligible: bool
    queue_position: int = 0
    priority: int = 0
    turn_started_at: str | None = None
    task_trigger: str | None = None
    reorderable: bool = False
    composer_operation_id: str | None = None
    composer_source: ComposerInputSource | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.idle_eligible, bool):
            raise TypeError("执行队列空闲准入资格必须是布尔值")
        if self.phase not in {"queued", "claimed", "started", "terminal"}:
            raise ValueError("执行队列 phase 非法")
        if self.queue_dispatch_policy != "after_execution" and (
            self.phase != "terminal" or self.queue_dispatch_policy not in {"after_execution_interrupt", "supplement"}
        ):
            raise ValueError(f"执行队列调度策略与状态不匹配: {self.queue_dispatch_policy!r}, phase={self.phase}")
        if not isinstance(self.claim_generation, int) or isinstance(self.claim_generation, bool) or self.claim_generation < 0:
            raise ValueError("执行队列 claim generation 非法")
        if self.phase in {"claimed", "started"} and (not self.claim_owner or self.claim_generation < 1):
            raise ValueError("活动执行队列缺少 claim owner/generation")
        if self.phase == "queued" and (self.claim_owner is not None or self.claim_generation != 0):
            raise ValueError("未领取执行不得携带 claim")
        if (self.phase == "terminal") != (self.outcome != "unknown"):
            raise ValueError("执行队列 phase 与 canonical outcome 不一致")


@dataclass(frozen=True, slots=True)
class ExecutionQueuePause:
    """Thread 暂停意图；原执行终态仍从 executions 读取。"""

    session_id: str
    thread_id: str
    pause_id: str
    execution_id: str | None
    outcome: str | None


@dataclass(frozen=True, slots=True)
class ExecutionQueueSnapshot:
    entries: tuple[ExecutionQueueRecord | ComposerPendingRecord, ...]
    revision: int
    pause: ExecutionQueuePause | None = None
    recoverable_inputs: tuple[ComposerPendingRecord, ...] = ()

    @property
    def records(self) -> tuple[ExecutionQueueRecord, ...]:
        """仅供已绑定执行的生命周期消费者；面向输入的读写使用 entries。"""
        return tuple(entry for entry in self.entries if isinstance(entry, ExecutionQueueRecord))


@dataclass(frozen=True, slots=True)
class ComposerQueuePage:
    snapshot: ExecutionQueueSnapshot
    active_job_id: str | None
    pending_count: int
    next_after_commit: int | None


class ExecutionQueueDispatch(NamedTuple):
    phase: ExecutionQueuePhase
    outcome: str
    queue_dispatch_policy: QueueDispatchPolicy
    active_job_id: str | None
    queued_job_ids: tuple[str, ...]
    revision: int


@dataclass(frozen=True, slots=True)
class ExecutionCompletion:
    """原终态提交的只读引用，不复制执行正文或当前可变状态。"""

    commit_id: int
    execution_id: str
    job_id: str
    outcome: str
    request_id: str | None
    # 遍历按首次结束位置推进，精确终态引用可指向之后的控制修正。
    cursor_commit_id: int


@dataclass(frozen=True, slots=True)
class ExecutionCompletionPage:
    records: tuple[ExecutionCompletion, ...]
    through_commit_id: int


class BoundaryInputsChanged(RuntimeError):
    """准备的请求所引用的待采用输入前缀已变化。"""
