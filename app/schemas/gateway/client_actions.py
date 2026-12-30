"""入口 Gateway 的临时工作台订阅和单目标动作。"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ClientWindowDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")
    platform: str = Field(min_length=1, max_length=40)
    host: Literal["web", "electron"]
    profile: str = Field(min_length=1, max_length=128)
    capabilities: list[Literal["settings", "ui"]] = Field(min_length=1, max_length=2)
    browser: str = Field(max_length=64)


class ClientActionReadyDTO(BaseModel):
    channel: str


class ClientActionRequestDTO(BaseModel):
    action_id: str
    operation_id: str
    kind: str
    payload: dict[str, object]


class ClientActionDispatchDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gateway_id: str = Field(min_length=1, max_length=160)
    workspace_id: str = Field(min_length=1, max_length=160)
    operation_id: str = Field(min_length=1, max_length=160)
    kind: Literal["settings", "ui"]
    client_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    payload: dict[str, object] = Field(max_length=32)


class ClientActionReplyDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: str = Field(pattern=r"^[0-9a-f]{64}$")
    action_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    phase: Literal["begin", "finish"]
    result: dict[str, object] = Field(max_length=32)
