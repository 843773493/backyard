"""工作区记忆与个人记忆的操作参数和回执。"""

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from app.schemas.canonical_params import CanonicalGatewayId, CanonicalWorkspaceId

MEMORY_OPERATION_ID_PATTERN = r"^[a-zA-Z0-9_-]{1,128}$"
MEMORY_CONTRIBUTION_ID_PATTERN = r"^(?:[a-zA-Z0-9_-]{1,128}|sha256:jcs:v1:[0-9a-f]{64})$"
MemoryContributionId = Annotated[str, Field(pattern=MEMORY_CONTRIBUTION_ID_PATTERN)]
MemoryId = Annotated[str, Field(min_length=1, max_length=128)]
MemoryVersion = Annotated[int, Field(strict=True, ge=1)]
MemoryAudience = Literal["workspace", "home"]


class MemoryTarget(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    gateway_id: CanonicalGatewayId
    workspace_id: CanonicalWorkspaceId | SkipJsonSchema[None] = Field(
        default_factory=lambda: None, exclude_if=lambda value: value is None,
        description="项目库的稳定工作区 UUID。个人库必须省略此字段。",
    )
    connection_id: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("workspace_id")
    @classmethod
    def validate_workspace(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("个人记忆目标必须省略 workspace_id")
        return value

    @property
    def audience(self) -> MemoryAudience:
        return "home" if self.workspace_id is None else "workspace"


class MemoryRoute(BaseModel, frozen=True):
    """入口解析后冻结的原登记，不能由模型指定。"""

    model_config = ConfigDict(extra="forbid")

    target: MemoryTarget
    entry_gateway_id: CanonicalGatewayId
    registration_id: str | None = Field(pattern=r"^[0-9a-f]{32}$")

    @model_validator(mode="after")
    def validate_binding(self) -> "MemoryRoute":
        remote = self.entry_gateway_id != self.target.gateway_id
        if remote != (self.target.connection_id is not None) or remote != (self.registration_id is not None):
            raise ValueError("远端记忆操作需要原连接和登记标识，本地操作禁止携带远端登记")
        return self


class DefaultMemoryRoute(BaseModel, frozen=True, extra="forbid"):
    route: MemoryRoute | None

    @field_validator("route")
    @classmethod
    def personal_only(cls, route: MemoryRoute | None) -> MemoryRoute | None:
        if route is not None and route.target.workspace_id is not None:
            raise ValueError("默认个人记忆来源不能指向工作区库")
        return route


class MemoryMutation(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    action: Literal["create", "update", "delete"]
    memory_id: MemoryId | None = None
    expected_version: MemoryVersion | None = None
    text: str | None = Field(default=None, min_length=1, max_length=2048)
    audience: MemoryAudience | None = None

    @model_validator(mode="after")
    def validate_action(self) -> "MemoryMutation":
        if self.action == "create":
            if self.memory_id is not None or self.expected_version is not None or self.text is None:
                raise ValueError("创建记忆需要正文，由记忆库分配身份和版本")
        elif self.memory_id is None or self.expected_version is None or self.audience is not None:
            raise ValueError("更正和撤回需要原记忆身份和条目版本，不能指定受众")
        elif (self.action == "update") != (self.text is not None):
            raise ValueError("更正需要新正文，撤回不能指定正文")
        return self

    def validate_target(self, target: MemoryTarget | None) -> None:
        if self.action == "create":
            if target is not None and target.audience != (self.audience or "workspace"):
                raise ValueError("创建记忆的受众与目标库不一致")
        elif target is None:
            raise ValueError("更正和撤回需要查询结果中的原记忆库 target")


class MemoryResult(RootModel[dict[str, object]]):
    pass


class MemoryWriteReceipt(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    status: Literal["committed", "unknown"]
    memory_id: MemoryId | None = None
    version: MemoryVersion | None = None

    @model_validator(mode="after")
    def validate_receipt(self) -> "MemoryWriteReceipt":
        committed = self.status == "committed"
        if committed != (self.memory_id is not None) or committed != (self.version is not None):
            raise ValueError("仅已提交的记忆回执须携带条目身份和版本")
        return self


class MemoryRead(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    memory_id: MemoryId | None = None


class HistoryMemoryContribution(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    contribution_id: MemoryContributionId
    text: str = Field(min_length=1, max_length=2048)


class HistoryMemoryPublication(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    audience: MemoryAudience
    entries: tuple[HistoryMemoryContribution, ...]


class HistoryMemoryWithdrawal(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    contribution_id: MemoryContributionId
