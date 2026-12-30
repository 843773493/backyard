from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    ExecutionTerminalResult,
    InternalExecutionInterrupt,
    TurnExecutionInterrupt,
)
from app.domain.itemized.execution_queue import ExecutionQueueRecord
from app.domain.itemized.hashing import freeze_item_value
from app.domain.itemized.identity.item_projection import ToolExecutionEvidence
from app.domain.itemized.records import CanonicalItemRecord

ToolResultRecovery = Literal["observation", "restart"]
ToolResultContent = str | list[str | dict[str, object]]


def failure_result(code: str, message: str, result: object = None, *, partial: bool = False) -> dict:
    return {"status": "partial" if partial else "error", "result": result,
            "error": {"code": code, "message": message}}


def program_result(calls: list[dict], value: object, error: str | None = None) -> dict:
    """程序的退出状态不能覆盖已登记操作的执行结论。"""
    ordered = sorted(calls, key=lambda call: call["sequence"])
    unknown = [call["operation_id"] for call in ordered
               if call.get("error", {}).get("code") == "tool_outcome_unknown"]
    if error is None and all(call["status"] == "success" for call in ordered):
        return {"status": "success", "result": value, "calls": ordered}
    reason = error or "有子操作未成功，请逐项检查 calls 中的原操作和错误。"
    if unknown:
        reason += f" 操作 {', '.join(unknown)} 的结果尚未确认，请按原身份核实，不要重跑程序。"
    return {**failure_result("tool_outcome_unknown" if unknown else "program_error" if error else "subcall_error",
                             reason, value, partial=any(call["status"] in {"success", "partial"} for call in ordered)),
            "calls": ordered}


def tool_result_content_text(content: object) -> str:
    """工具事件与 request carrier 共用同一正文文本投影。"""
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence):
        return "".join(
            str(block.get("text", block.get("content", "")) if isinstance(block, Mapping) else block)
            for block in content
        )
    return str(content)


@dataclass(frozen=True, slots=True)
class ToolResultCompletion:
    """真实工具 attempt 的终态通知；canonical item 只由持久化 owner 创建。"""

    model_call_id: str
    tool_call_id: str
    tool_invocation_id: str
    tool_attempt_id: str
    tool_name: str
    content: ToolResultContent
    tool_outcome: Literal["success", "failure", "cancelled", "unknown"]
    artifact: object = None
    tool_execution: ToolExecutionEvidence | None = None

    def __post_init__(self) -> None:
        for name in ("model_call_id", "tool_call_id", "tool_invocation_id", "tool_attempt_id", "tool_name"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError(f"ToolResultCompletion.{name} 必须是真实非空身份")
        if not isinstance(self.content, (str, list)):
            raise TypeError("工具终态正文必须是字符串或有序内容块")
        # 交接时脱离工具的可复用容器，Item owner 可直接沿用已冻结的子树。
        object.__setattr__(self, "content", freeze_item_value(self.content))
        object.__setattr__(self, "artifact", freeze_item_value(self.artifact))
        if self.tool_outcome not in {"success", "failure", "cancelled", "unknown"}:
            raise ValueError(f"未知工具终态: {self.tool_outcome}")
        if self.tool_execution is not None and (
            self.tool_execution.tool_invocation_id != self.tool_invocation_id
            or self.tool_execution.tool_attempt_id != self.tool_attempt_id
        ):
            raise ValueError("工具终态通知的执行证据与 invocation/attempt 不一致")

    @property
    def item_id(self) -> str:
        return f"item-{self.tool_attempt_id}-result-{self.tool_call_id}"


class TurnTerminalStatusWriter(Protocol):
    """把已准入 execution 的控制终态交给唯一 convergence owner。"""

    def job_settlement(
        self, session_id: str, *, thread_id: str, job_id: str,
    ) -> tuple[ExecutionAdmission, ExecutionTerminalResult | None]: ...

    def execution_terminal_result(self, admission: ExecutionAdmission, *, checkpoint_ns: str = "") -> ExecutionTerminalResult | None: ...

    def execution_queue_record(self, session_id: str, thread_id: str, job_id: str) -> ExecutionQueueRecord: ...

    def turn_execution_interrupt(self, admission: ExecutionAdmission) -> TurnExecutionInterrupt | None: ...

    def internal_execution_interrupt(self, admission: ExecutionAdmission) -> InternalExecutionInterrupt | None: ...

    def execution_admission_for_job(self, session_id: str, *, thread_id: str, job_id: str, checkpoint_ns: str = "") -> ExecutionAdmission | None: ...

    def commit_tool_result(
        self, *, session_id: str, thread_id: str, job_id: str,
        completion: ToolResultCompletion, recovery: ToolResultRecovery | None = None,
        checkpoint_ns: str = "",
    ) -> CanonicalItemRecord | None: ...

    def mark_job_terminal_status(
        self,
        *,
        session_id: str,
        thread_id: str,
        job_id: str,
        status: str,
        interrupt_request_id: str | None = None,
        failure: Mapping[str, object] | None = None,
    ) -> bool: ...

    def mark_turn_terminal_status(
        self,
        *,
        session_id: str,
        thread_id: str,
        turn_id: str,
        status: str,
    ) -> bool: ...


__all__ = ["ToolResultCompletion", "ToolResultContent", "TurnTerminalStatusWriter", "tool_result_content_text"]
