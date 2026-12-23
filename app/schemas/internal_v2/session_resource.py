from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, field_validator

from app.schemas.public_metadata import PublicResourceMetadata

SessionResourceKind = Literal["background_task", "terminal", "browser"]
SessionResourceAction = Literal["pause", "resume", "cancel", "delete", "reconcile"]


class SessionResourceDTO(BaseModel):
    """会话后台连接。

    这里只描述可保留、可重新打开或可连接的长生命周期对象，例如持久终端、
    浏览器页面和持续后台任务。一次性 agent job 属于执行状态/事件流，不进入该列表。
    """

    resource_id: str
    session_id: str
    kind: SessionResourceKind
    name: str
    status: str
    created_at: AwareDatetime
    updated_at: AwareDatetime
    started_at: AwareDatetime | None = None
    ended_at: AwareDatetime | None = None
    available_actions: list[SessionResourceAction] = Field(default_factory=list)
    metadata: PublicResourceMetadata = Field(default_factory=dict)

    @field_validator("created_at", "updated_at", "started_at", "ended_at")
    @classmethod
    def normalize_time(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class SessionResourceListDTO(BaseModel):
    session_id: str
    items: list[SessionResourceDTO]


class SessionResourceControlRequest(BaseModel):
    action: SessionResourceAction
    params: dict[str, object] = Field(default_factory=dict)


class SessionResourceControlResultDTO(BaseModel):
    session_id: str
    resource_id: str
    kind: SessionResourceKind
    action: SessionResourceAction
    status: str
    resource: SessionResourceDTO | None = None
