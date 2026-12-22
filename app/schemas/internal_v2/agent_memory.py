"""工作区之间的记忆操作参数与回执。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator

from app.domain.agent_memory import HistoryMemory, MemorySource
from app.schemas.gateway.workspace_identity import GatewaySearchWorkspaceOwnerDTO

MemoryId = Annotated[str, Field(min_length=1, max_length=128)]


class MemoryTarget(GatewaySearchWorkspaceOwnerDTO):
    connection_id: str | None = Field(default=None, min_length=1, max_length=256)


class MemoryMutation(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    action: Literal["create", "update", "delete"]
    memory_id: MemoryId | None = None
    text: str | None = Field(default=None, max_length=2048)
    audience: Literal["workspace", "home"] | None = None

    @model_validator(mode="after")
    def validate_action(self) -> "MemoryMutation":
        if self.action == "create":
            if self.memory_id is not None or self.text is None:
                raise ValueError("创建记忆需要正文，由记忆库分配身份")
        elif self.memory_id is None or self.audience is not None or (self.action == "update") != (self.text is not None):
            raise ValueError("更新需要原记忆身份和正文，删除只需要原记忆身份")
        return self


class MemoryResult(RootModel[dict[str, object]]):
    pass


class MemoryWriteReceipt(BaseModel):
    status: Literal["committed", "unknown"]
    memory_id: MemoryId | None = None
    text: str | None = None

    @model_validator(mode="after")
    def validate_receipt(self) -> "MemoryWriteReceipt":
        if (self.status == "committed") != (self.memory_id is not None):
            raise ValueError("记忆提交回执必须携带目标记忆身份")
        return self


class MemoryRead(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    memory_id: MemoryId | None = None


class HistoryMemoryPublication(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    audience: Literal["workspace", "home"]
    entries: tuple[HistoryMemory, ...]


class HistoryMemoryWithdrawal(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    source: MemorySource
