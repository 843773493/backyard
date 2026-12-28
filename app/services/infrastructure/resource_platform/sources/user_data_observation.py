"""个人资源在两跳间共用的发布序号、绑定与剩余有效期。"""

import hashlib
from dataclasses import dataclass
from functools import cached_property
from typing import ClassVar, Generic, Literal, Self, TypeVar

from pydantic import BaseModel, Field, field_validator, model_validator

from app.protocol.event_stream import encode_event
from app.protocol.realtime import (
    REALTIME_MAX_CONTROL_BYTES,
    REALTIME_MAX_LINE_BYTES,
    realtime_frame,
)
from app.schemas.canonical_params import CanonicalGatewayId
from app.services.infrastructure.resource_platform.sources.observed_source import (
    MAX_STABLE_READ_BYTES,
)

SOURCE_STALL_SECONDS = 15.0
SOURCE_HEARTBEAT_SECONDS = 5.0
View = TypeVar("View")


class PersonalTarget(BaseModel, frozen=True, extra="forbid"):
    gateway_id: CanonicalGatewayId
    connection_id: str | None = Field(default=None, min_length=1, max_length=256)


class PersonalEvent(BaseModel, Generic[View], frozen=True, extra="forbid"):
    name: ClassVar[str]
    resource: ClassVar[Literal["memory", "instructions"]]
    path: ClassVar[str]
    line_limit: ClassVar[int] = REALTIME_MAX_CONTROL_BYTES
    gateway_id: CanonicalGatewayId
    generation: str = Field(pattern=r"^[0-9a-f]{32}$")
    sequence: int = Field(strict=True, ge=0)
    kind: Literal["snapshot", "heartbeat", "unavailable"]
    target: PersonalTarget | None
    view: View | None
    valid_for_seconds: float = Field(strict=True, ge=0, le=SOURCE_STALL_SECONDS)

    @model_validator(mode="after")
    def check_publication(self) -> Self:
        if self.kind == "unavailable":
            if self.view is not None or self.target is not None or self.valid_for_seconds:
                raise ValueError("不可用通知不能携带个人资源或续期")
            return self
        if self.target is None or not self.valid_for_seconds:
            raise ValueError("个人资源缺少有效的来源或时限")
        if (self.kind == "snapshot") != (self.view is not None):
            raise ValueError("只有完整快照须携带发布视图")
        return self

    def encoded(self) -> str:
        return encode_event(self.name, self, id=self.sequence)

    @classmethod
    def from_line(cls, line: bytes) -> Self:
        frame = realtime_frame(line)
        if frame["type"] != "event" or frame.get("event") != cls.name:
            raise ValueError("个人资源流收到非本项通知")
        event = cls.model_validate(frame["data"])
        if frame.get("id") != str(event.sequence):
            raise ValueError("个人资源通知序号不符")
        return event


class InstructionView(BaseModel, frozen=True, extra="forbid"):
    """None 表示已确认不存在，空字符串表示已创建的空文件。"""

    content: str | None

    @cached_property
    def revision(self) -> str:
        if self.content is None:
            raise ValueError("不存在的用户指令文件没有正文版本")
        return "sha256:" + hashlib.sha256(self.content.encode()).hexdigest()

    @field_validator("content")
    @classmethod
    def check_length(cls, value: str | None) -> str | None:
        if value is not None and len(value.encode()) > MAX_STABLE_READ_BYTES:
            raise ValueError("用户指令超过文件来源的读取上限")
        return value


class InstructionEvent(PersonalEvent[InstructionView]):
    name = "personal_instructions"
    resource = "instructions"
    path = "/api/gateway/user-instructions/events"
    line_limit = REALTIME_MAX_LINE_BYTES


@dataclass(slots=True)
class PersonalCursor(Generic[View]):
    """每次订阅先取完整边界，跨绑定沿消费端序号前进，不保留历史正文。"""

    gateway_id: str
    latest: PersonalEvent[View] | None = None
    expires: float = 0

    def reset(self) -> None:
        self.latest = None
        self.expires = 0

    def accept(self, event: PersonalEvent[View], now: float) -> bool:
        if event.gateway_id != self.gateway_id:
            raise ValueError("个人资源通知不属于此消费 Gateway")
        previous = self.latest
        if previous is not None and event.sequence < previous.sequence:
            return False
        if event.kind == "heartbeat":
            if (previous is None or previous.view is None or now >= self.expires
                    or event.generation != previous.generation or event.sequence != previous.sequence
                    or event.target != previous.target):
                raise ValueError("个人资源心跳缺少有效的同代完整快照")
        elif previous is not None and event.sequence == previous.sequence:
            if (event.generation, event.kind, event.target, event.view) != (
                previous.generation, previous.kind, previous.target, previous.view,
            ):
                raise ValueError("个人资源同序号的通知内容冲突")
            return False
        else:
            self.latest = event
        self.expires = now + event.valid_for_seconds
        return True

    def current(self, now: float) -> tuple[View, PersonalTarget] | None:
        event = self.latest
        if event is None or event.view is None or event.target is None or now >= self.expires:
            return None
        return event.view, event.target


UserInstructions = tuple[InstructionView, PersonalTarget]
