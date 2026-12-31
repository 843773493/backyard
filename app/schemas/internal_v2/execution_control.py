"""精确 Thread 的执行控制快照；重启后的继续从已提交上下文创建后续执行。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ThreadActivityControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["pause", "interrupt"]
    operation_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class ThreadStopControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["stop"]
    expected_execution_id: str | None


class ThreadResumeControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["resume"]
    expected_execution_id: str | None
    expected_pause_id: str = Field(min_length=1)


ThreadControlRequest = ThreadActivityControlRequest | ThreadResumeControlRequest | ThreadStopControlRequest


class ThreadInterruptReceiptDTO(BaseModel):
    operation_id: str
    execution_id: str | None


class ThreadExecutionControlDTO(BaseModel):
    session_id: str
    thread_id: str
    job_id: str | None
    execution_id: str | None
    turn_id: str | None = None
    composer_operation_id: str | None = None
    state: Literal["idle", "running", "pausing", "paused"]
    advancement_paused: bool
    can_resume: bool
    pause_id: str | None = None
    interrupt_receipt: ThreadInterruptReceiptDTO | None = None
    model_in_flight: bool | None = None
    tools_in_flight: int | None = Field(default=None, ge=0)
    paused_duration_ms: int | None = Field(default=None, ge=0)
    paused_at: str | None = None
