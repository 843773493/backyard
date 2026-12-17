"""Thread 提醒的精确确认范围，不内联错误或历史正文。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

NoticeId = Annotated[str, StringConstraints(
    min_length=3, max_length=256, pattern=r"^(activity|execution|compaction):[a-zA-Z0-9_.:/-]+$",
)]
NOTICE_PAGE_SIZE = 64


class ThreadActivityNotice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notice_id: NoticeId
    kind: str
    status: Literal["failed", "unknown"]
    message: str | None = Field(default=None, max_length=1024)


class ThreadActivityNoticePage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[ThreadActivityNotice] = Field(default_factory=list, max_length=NOTICE_PAGE_SIZE)
    next_after: NoticeId | None = None
    previous_before: NoticeId | None = None


class ThreadNoticeScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notice_ids: list[NoticeId] = Field(min_length=1, max_length=64)


class ThreadNoticeState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str
    thread_id: str
    revision: int = Field(ge=0)
    covered_ids: list[NoticeId] = Field(max_length=64)
    rejected_ids: list[NoticeId] = Field(default_factory=list, max_length=64)
    acknowledged_ids: list[NoticeId] = Field(max_length=64)
