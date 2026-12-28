"""一次 Agent execution 的显式准入身份。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, TypeAlias

from app.domain.itemized.hashing import freeze_item_value, sha256_jcs

ExecutionOrigin = Literal["turn", "internal"]
TaskTrigger = Literal["goal", "persistent_task", "seed", "delegation", "communication", "follow_up"]
DISPATCH_REJECTED = "dispatch_rejected"
EXECUTION_LOST_MESSAGE = (
    "本次执行中断，无法安全续接。最近的进度可能未保存，模型请求可能已产生费用。"
    "继续前请先核对已完成的操作。"
)


@dataclass(frozen=True, slots=True)
class TurnExecutionIdentity:
    """独立 Thread 任务的 Job、Turn 与执行准入身份。"""

    job_id: str
    turn_id: str
    admission_idempotency_key: str

    def __post_init__(self) -> None:
        for name in ("job_id", "turn_id", "admission_idempotency_key"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"TurnExecutionIdentity.{name} 必须是非空字符串")
        if len({self.job_id, self.turn_id, self.admission_idempotency_key}) != 3:
            raise ValueError("Job、Turn 与 admission identity 必须彼此独立")


@dataclass(frozen=True, slots=True)
class DerivedExecutionReference:
    """原后台 task 中一次执行计划的引用；业务分块坐标归各自计划。"""

    task_id: str
    plan_id: str

    def __post_init__(self) -> None:
        for name in ("task_id", "plan_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"DerivedExecutionReference.{name} 必须是非空字符串")


@dataclass(frozen=True, slots=True)
class InternalExecutionIntent:
    """Turn-less 请求身份；通知、初始 seed 与摘要派生输入明确区分。"""

    message_id: str
    execution_id: str
    admission_idempotency_key: str
    input_reference_json: str | None = None
    derived_reference: DerivedExecutionReference | None = None

    def __post_init__(self) -> None:
        for name in (
            "message_id",
            "execution_id",
            "admission_idempotency_key",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"InternalExecutionIntent.{name} 必须是非空字符串"
                )
        if (
            len({self.message_id, self.execution_id, self.admission_idempotency_key})
            != 3
        ):
            raise ValueError("message、execution 与 admission identity 必须彼此独立")
        if self.derived_reference is not None:
            if not isinstance(self.derived_reference, DerivedExecutionReference):
                raise TypeError("派生输入必须是 DerivedExecutionReference")
            if self.input_reference_json is not None:
                raise ValueError("派生输入不得同时绑定 seed/reference")
        if self.input_reference_json is not None:
            reference = json.loads(self.input_reference_json)
            if not isinstance(reference, dict) or set(reference) != {
                "creation_idempotency_key", "task_seed_hash", "reference_binding_hash",
            }:
                raise ValueError("初始 execution 必须引用完整冻结 seed/reference identity")
            if any(not isinstance(value, str) or not value for value in reference.values()):
                raise ValueError("初始 execution reference 字段必须是非空字符串")

    @property
    def notice_item_id(self) -> str:
        return f"item-{self.message_id}"


ExecutionBinding: TypeAlias = TurnExecutionIdentity | InternalExecutionIntent


def internal_execution_request_preimage(
    *,
    session_id: str,
    thread_id: str,
    execution_id: str,
    job_id: str,
    admission_idempotency_key: str,
    request_input: Mapping[str, object],
) -> dict[str, object]:
    """所有 internal 输入共用的唯一 canonical request preimage。"""
    kind = request_input.get("kind")
    if kind == "runtime_notice":
        expected = {"kind", "payload"}
    elif kind in {"seed_reference", "derived_reference"}:
        expected = {"kind", "reference"}
    else:
        raise ValueError(f"未知 internal execution input kind: {kind!r}")
    if set(request_input) != expected:
        raise ValueError("internal execution input 缺失字段或包含未知字段")
    if kind == "derived_reference":
        reference = request_input["reference"]
        if not isinstance(reference, Mapping):
            raise TypeError("派生输入 reference 必须是结构化引用")
        # 冷恢复与写入沿同一类型检查，不从当前任务或文件补造历史输入。
        DerivedExecutionReference(**reference)
    return {
        "session_id": session_id,
        "thread_id": thread_id,
        "execution_id": execution_id,
        "job_id": job_id,
        "admission_idempotency_key": admission_idempotency_key,
        "input": dict(request_input),
    }


def turn_admission_payload_hash(
    *,
    session_id: str,
    thread_id: str,
    turn_id: str,
    execution_id: str,
    job_id: str,
    accepted_ingress_id: str | None,
    admission_idempotency_key: str,
    payload_hash: str,
) -> str:
    """计算绑定任务接收与 Thread owner 的执行 preimage hash。"""
    return sha256_jcs(
        {
            "session_id": session_id,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "execution_id": execution_id,
            "job_id": job_id,
            "accepted_ingress_id": accepted_ingress_id,
            "admission_idempotency_key": admission_idempotency_key,
            "payload_hash": payload_hash,
        }
    )


@dataclass(frozen=True, slots=True)
class ExecutionAdmission:
    """绑定执行到精确 SessionThread、Job 与可选真实 Turn。"""

    session_id: str
    thread_id: str
    execution_id: str
    job_id: str
    admission_idempotency_key: str
    execution_origin: ExecutionOrigin
    turn_id: str | None

    def __post_init__(self) -> None:
        for name in (
            "session_id",
            "thread_id",
            "execution_id",
            "job_id",
            "admission_idempotency_key",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"ExecutionAdmission.{name} 必须是非空字符串")
        if self.execution_origin == "turn":
            if not isinstance(self.turn_id, str) or not self.turn_id.strip():
                raise ValueError("Turn execution admission 必须绑定真实 turn_id")
        elif self.execution_origin == "internal":
            if self.turn_id is not None:
                raise ValueError("internal execution admission 的 turn_id 必须为 None")
        else:
            raise ValueError(
                f"未知 execution_origin: {self.execution_origin!r}"
            )


@dataclass(frozen=True, slots=True)
class ExecutionAdmissionCursor:
    """同一 thread 的准入提交顺序；可不连续，不表示全部 context 的排序。"""

    admission: ExecutionAdmission
    commit_id: int
    commit_kind: Literal["acceptance", "execution_admission"]

    def __post_init__(self) -> None:
        if not isinstance(self.admission, ExecutionAdmission):
            raise TypeError("准入游标必须绑定完整 ExecutionAdmission")
        if not isinstance(self.commit_id, int) or isinstance(self.commit_id, bool) or self.commit_id < 1:
            raise ValueError("准入游标必须引用真实 storage commit")
        if self.commit_kind == "acceptance" and self.admission.execution_origin != "turn":
            raise ValueError("准入游标 commit kind 与 execution origin 不一致")


@dataclass(frozen=True, slots=True)
class TurnExecutionInterrupt:
    """原 Turn 的受理结果；展示与提示均按这次冻结的身份恢复。"""

    admission: ExecutionAdmission
    interrupt_request_id: str
    reason: Literal["user_requested", "collaboration_requested"]
    reminder: str
    response_metadata: Mapping[str, object]

    def __post_init__(self) -> None:
        if self.admission.execution_origin != "turn":
            raise ValueError("Turn 中断必须绑定真实 Turn")
        if not isinstance(self.interrupt_request_id, str) or not self.interrupt_request_id.strip():
            raise ValueError("Turn 中断缺少请求身份")
        if not isinstance(self.reminder, str) or not self.reminder.strip():
            raise ValueError("Turn 中断缺少冻结提示")
        if self.response_metadata.get("checkpoint_event_id") != self.interrupt_request_id:
            raise ValueError("Turn 中断与提示身份不一致")
        if self.reason not in {"user_requested", "collaboration_requested"} or (
            (self.reason == "collaboration_requested") != isinstance(self.response_metadata.get("collaboration"), Mapping)
        ):
            raise ValueError("Turn 中断原因与来源不一致")
        object.__setattr__(self, "response_metadata", freeze_item_value(self.response_metadata))

    @property
    def payload(self) -> dict[str, object]:
        source = self.response_metadata.get("collaboration")
        return {"interrupt_request_id": self.interrupt_request_id, "reason": self.reason,
                **({"source": source} if source is not None else {})}


@dataclass(frozen=True, slots=True)
class InternalExecutionInterrupt:
    """原 owner 接受的内部执行中断；历史复制不赋予目标操作权。"""

    admission: ExecutionAdmission
    interrupt_request_id: str
    reminder_item_id: str
    reason: Literal["user_requested", "collaboration_requested"] = "user_requested"

    def __post_init__(self) -> None:
        if not isinstance(self.admission, ExecutionAdmission) or self.admission.execution_origin != "internal":
            raise ValueError("内部中断必须绑定 Turn-less internal admission")
        for name in ("interrupt_request_id", "reminder_item_id"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"InternalExecutionInterrupt.{name} 必须是非空身份")
        if self.reason not in {"user_requested", "collaboration_requested"}:
            raise ValueError("内部 execution 中断必须保留明确的请求原因")


__all__ = [
    "DerivedExecutionReference",
    "ExecutionAdmission",
    "ExecutionAdmissionCursor",
    "ExecutionBinding",
    "ExecutionOrigin",
    "InternalExecutionIntent",
    "InternalExecutionInterrupt",
    "TurnExecutionIdentity",
    "TurnExecutionInterrupt",
    "internal_execution_request_preimage",
    "turn_admission_payload_hash",
]


@dataclass(frozen=True, slots=True)
class ExecutionTerminalResult:
    """原 convergence 提交的只读结果；commit_id 也是消息镜像的稳定身份。"""

    commit_id: int
    outcome: str
    failure: dict[str, object] | None = None
    after_interrupt_requested: bool = False
    interrupt_request_id: str | None = None
