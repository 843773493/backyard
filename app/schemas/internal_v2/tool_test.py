from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, RootModel, computed_field

from .model_reference import ModelReferenceDTO

ToolTestStatus = Literal["queued", "running", "completed", "failed"]


class ToolTestStartRequest(BaseModel):
    agent_id: str | None = None
    model_refs: list[ModelReferenceDTO] = Field(default_factory=list)
    repetitions: int = Field(default=1, ge=1, le=20)


class ToolTestAttemptDTO(BaseModel):
    # 标识一轮 case/provider/model 工具测试样本，包含其内部重试；不是单次工具执行或重试 ID。
    attempt_id: str
    case_id: str
    model_ref: ModelReferenceDTO
    model: str
    status: ToolTestStatus
    passed: bool
    tool_called: bool
    execution_succeeded: bool
    duration_ms: int
    detail: str
    model_calls: int = 0
    reasoning_only_calls: int = 0
    transient_retries: int = 0
    error: str | None = None


class ToolTestModelResultDTO(BaseModel):
    model_ref: ModelReferenceDTO
    model: str
    status: ToolTestStatus
    completed: int = 0
    total: int = 0
    passed: int = 0
    failed: int = 0
    model_calls: int = 0
    reasoning_only_calls: int = 0
    transient_retries: int = 0
    success_rate: float = 0


class ToolTestRunDTO(BaseModel):
    run_id: str
    tool_name: str
    status: ToolTestStatus
    progress: int = 0
    created_at: datetime
    updated_at: datetime
    repetitions: int
    models: list[ToolTestModelResultDTO] = Field(default_factory=list)
    attempts: list[ToolTestAttemptDTO] = Field(default_factory=list)
    error: str | None = None


class ToolTestRunListDTO(BaseModel):
    items: list[ToolTestRunDTO] = Field(default_factory=list)


class ToolTestUnconfirmedDTO(RootModel[None]):
    pass


class ToolTestHistoryModelDTO(BaseModel):
    model_ref: ModelReferenceDTO
    status: ToolTestStatus
    completed: int = Field(ge=0)
    passed: int = Field(ge=0)

    @computed_field
    @property
    def success_rate(self) -> float | None:
        return round(self.passed / self.completed * 100, 1) if self.completed else None


class ToolTestHistoryRunDTO(BaseModel):
    run_id: str
    tool_name: str
    created_at: datetime
    status: ToolTestStatus
    models: list[ToolTestHistoryModelDTO]


class ToolTestHistoryDTO(BaseModel):
    items: list[ToolTestHistoryRunDTO] = Field(max_length=5)
