"""已结算的旧执行引导历史投影；正文仍归 canonical item。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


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
