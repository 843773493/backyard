"""个人记忆发布视图的接收校验。"""

import re
from typing import Self

from pydantic import field_validator, model_validator

from app.services.infrastructure.agent_memory.store import (
    ENTRY_BYTES,
    VIEW_BYTES,
    VIEW_LIMIT,
    MemoryView,
)
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    PersonalEvent,
)


class MemoryEvent(PersonalEvent[MemoryView]):
    name = "personal_memory"
    resource = "memory"
    path = "/api/gateway/agent-memory/events"

    @field_validator("view", mode="before")
    @classmethod
    def check_wire_versions(cls, value: object) -> object:
        if isinstance(value, dict):
            entries = value.get("entries")
            if not isinstance(entries, list) or len(entries) > VIEW_LIMIT or any(
                not isinstance(entry, dict) or type(entry.get("version")) is not int for entry in entries
            ):
                raise ValueError("个人记忆视图的条目或版本格式无效")
        return value

    @model_validator(mode="after")
    def check_view(self) -> Self:
        if self.view is None:
            return self
        remaining = VIEW_BYTES
        previous = ""
        for item in self.view.entries:
            size = len(item.text.encode())
            remaining -= size + len(item.memory_id)
            if (
                not re.fullmatch(r"[0-9a-f]{32}|sha256:jcs:v1:[0-9a-f]{64}", item.memory_id)
                or item.memory_id <= previous or type(item.version) is not int or item.version < 1
                or not item.text.strip() or size > ENTRY_BYTES or remaining < 0
            ):
                raise ValueError("个人记忆条目身份、顺序、版本或正文无效")
            previous = item.memory_id
        if len(self.view.entries) > VIEW_LIMIT or self.view != MemoryView.from_entries(self.view.entries):
            raise ValueError("个人记忆视图超出条数预算或内容修订不符")
        return self
