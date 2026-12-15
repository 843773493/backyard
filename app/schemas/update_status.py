"""升级单元、状态读取失败及维护动作回执。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class MaintenanceUnitDTO(BaseModel):
    """单个升级单元的只读投影；不包含执行句柄或原始诊断。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: str
    tier: Literal["artifact", "schema", "content"]
    resource: Literal["gateway", "workspace", "session"]
    workspace_id: str | None = None
    # 面板可读的工作区名；Gateway 汇总时补齐，工作区后端不填。
    workspace_name: str | None = None
    current: str | None = None
    target: str | None = None
    state: Literal["current", "pending", "running", "paused", "error"]
    error: str | None = None
    blocked_by: list[str] = []
    can_retry: bool = False


class WorkspaceUpdateStatusDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: str
    units: list[MaintenanceUnitDTO]


class MaintenanceSourceFailureDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: str
    workspace_name: str
    error: str


class MaintenancePauseResultDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    units: list[MaintenanceUnitDTO]
    # 自动维护是否被用户暂停；只作用于新的后台维护回合。
    paused: bool = False
    pause_action: Literal["pause", "resume"] | None = None


class MaintenanceStatusDTO(MaintenancePauseResultDTO):
    source_failures: list[MaintenanceSourceFailureDTO]


class MaintenancePauseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    paused: bool


class MaintenanceRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: str
