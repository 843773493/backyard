"""原 execution 内补充输入的权威回执；正文仍归 canonical item。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


class SteerConflictError(ValueError):
    """操作身份或精确目标与已提交事实冲突。"""


class SteerTargetExpiredError(SteerConflictError):
    """原执行已经离开活动槽，调用方可明确把原输入发送为新任务。"""

    def __init__(self, reason: Literal["ended", "replaced"]) -> None:
        self.reason = reason
        super().__init__("执行已切换" if reason == "replaced" else "上一轮已结束")


class SteerPendingError(RuntimeError):
    """准备的请求尚未包含原 owner 等待采用的队首输入。"""


class SteerModelRestart(BaseException):
    """模型局部收尾后让原图重进安全边界，不作为 Provider 错误回退。"""


@dataclass(frozen=True, slots=True)
class ExecutionSteerReceipt:
    operation_id: str
    session_id: str
    thread_id: str
    execution_id: str
    job_id: str
    turn_id: str
    message_id: str
    item_id: str
    submission_hash: str
    status: Literal["pending", "applied", "not_applied"]
    revision: int
    created_at: str
    reason: str | None = None
    assembly_id: str | None = None
    model_call_id: str | None = None
    after_model_call_id: str | None = None


@dataclass(frozen=True, slots=True)
class ExecutionSteerSnapshot:
    revision: int
    pending: tuple[ExecutionSteerReceipt, ...]
    queued_user_input: bool
