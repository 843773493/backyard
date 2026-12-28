from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .common import TimestampedDTO

TeamMemberSource = Literal["coordinator", "delegated", "joined"]
TeamMemberStatus = Literal["active", "pending", "cancelled"]
TeamWorkMode = Literal["write", "read_only"]
TeamTaskPhase = Literal["development", "review", "test", "fix", "other"]
TeamTaskControlAction = Literal["pause", "resume", "interrupt", "cancel"]


class TeamCreateRequest(BaseModel):
    name: str = Field(description="团队名称，例如：认证模块交付团队")


class TeamTaskControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_execution_id: str | None
    expected_pause_id: str | None = Field(default=None, min_length=1)


TeamTaskExecutionState = Literal["queued", "running", "paused", "finished"]
TeamTaskStatus = Literal[
    "queued",
    "in_progress",
    "blocked",
    "completed",
    "failed",
    "cancelled",
]


class TeamMemberDTO(BaseModel):
    # 旧跨Session成员字段必须拒绝，不能丢弃后伪装成当前child成员。
    model_config = ConfigDict(extra="forbid")

    thread_id: str
    delegation_id: str | None = None
    role: str
    source: TeamMemberSource
    work_mode: TeamWorkMode
    instructions: str = ""
    status: TeamMemberStatus = Field(
        default="active",
        description="手动加入即为 active；委派成员在初始 execution intent 已绑定时为 active，尚未绑定为 pending，委派创建撤销为 cancelled。",
    )
    joined_at: datetime
    updated_at: datetime = Field(
        description="手动加入取资格登记时刻，协调者取 TeamBoard 创建时刻，委派成员取 child 初始 execution intent 最近更新时间。",
    )


class TeamTaskDTO(TimestampedDTO):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    title: str
    description: str
    phase: TeamTaskPhase
    cycle: int = Field(ge=1)
    assignee_thread_id: str
    status: TeamTaskStatus
    depends_on_task_ids: list[str] = Field(default_factory=list)
    # 原派发的 Job 用于追溯。后续执行沿同一个任务 Turn 定位。
    assigned_job_id: str | None = None
    assigned_turn_id: str | None = None
    plan_reference: str | None = None
    summary: str | None = None
    error: str | None = None
    updated_by_thread_id: str


class TeamEventDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    team_id: str
    type: str
    session_id: str
    actor_thread_id: str
    created_at: datetime
    payload: dict[str, object] = Field(default_factory=dict)


class TeamBoardDTO(TimestampedDTO):
    model_config = ConfigDict(extra="forbid")

    team_id: str
    name: str
    session_id: str
    coordinator_thread_id: str
    version: int = Field(ge=1)
    members: list[TeamMemberDTO] = Field(default_factory=list)
    tasks: list[TeamTaskDTO] = Field(default_factory=list)
    recent_events: list[TeamEventDTO] = Field(default_factory=list)


class TeamListDTO(BaseModel):
    items: list[TeamBoardDTO]


class TeamMemberSummaryDTO(BaseModel):
    thread_id: str
    role: str
    work_mode: TeamWorkMode
    blocking_task_id: str | None = None


class TeamTaskSummaryDTO(BaseModel):
    task_id: str
    title: str
    status: TeamTaskStatus
    assignee_thread_id: str
    phase: TeamTaskPhase
    cycle: int = Field(ge=1)
    summary: str | None = None
    error: str | None = None
    plan_reference: str | None = None
    assigned_turn_id: str | None = None
    execution_id: str | None = None
    execution_state: TeamTaskExecutionState | None = None
    pause_id: str | None = None
    cancellable: bool = False


class TeamBoardSummaryDTO(BaseModel):
    team_id: str
    name: str
    session_id: str
    coordinator_thread_id: str
    version: int = Field(ge=1)
    members: list[TeamMemberSummaryDTO] = Field(default_factory=list)
    tasks: list[TeamTaskSummaryDTO] = Field(default_factory=list)
    running_count: int = 0
    queued_count: int = 0
    paused_count: int = 0


class TeamThreadDTO(BaseModel):
    thread_id: str
    title: str | None = None


class SessionTeamDirectoryDTO(BaseModel):
    generation: str
    revision: int
    session_id: str
    items: list[TeamBoardSummaryDTO]
    threads: list[TeamThreadDTO] = Field(default_factory=list)


class TeamMemberOperationDTO(BaseModel):
    board: TeamBoardDTO
    member: TeamMemberDTO
    child_thread_id: str | None = None
    child_delegation_id: str | None = None
    child_admission_state: str | None = Field(
        default=None,
        description="成员启动任务的准入状态。bound 表示原任务已受理，Job 仍可能排队。",
    )


class TeamTaskOperationDTO(BaseModel):
    board: TeamBoardDTO
    task: TeamTaskDTO
    dispatched_job_id: str | None = None
