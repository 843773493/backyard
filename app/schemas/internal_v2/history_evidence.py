"""原历史 owner 对工具和任务交付的有限对话证据。"""

from __future__ import annotations

from typing import Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    model_validator,
)

from app.schemas.internal_v2.message_stream import TranscriptHistoryVersionDTO


class HistoryEvidenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["recent", "time_range", "program_calls"]
    item_uri: str | None = Field(default=None, min_length=1, max_length=2048)
    sequence: int | None = Field(default=None, ge=0, lt=100, strict=True)
    expected_version: TranscriptHistoryVersionDTO | None = None
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    limit: int = Field(default=32, ge=1, le=64)
    cursor: str | None = Field(default=None, min_length=1, max_length=2048)
    include_tool_results: bool = False

    @model_validator(mode="after")
    def validate_range(self) -> HistoryEvidenceRequest:
        if self.mode == "program_calls":
            if not self.item_uri or self.start or self.end or self.include_tool_results:
                raise ValueError("编排明细需要父结果 Item URI，不接受时间范围或其他工具正文")
            if self.cursor and self.sequence is not None:
                raise ValueError("按序号选读不接受列表续点")
            return self
        if self.item_uri is not None or self.sequence is not None or self.expected_version is not None:
            raise ValueError("仅编排明细可按父结果和原序号读取")
        if self.mode == "time_range":
            if self.start is None or self.end is None or self.start >= self.end:
                raise ValueError("时间取材需要有效的半开区间")
        elif self.start is not None or self.end is not None:
            raise ValueError("近期取材不接受时间区间")
        return self


class HistoryEvidenceItem(BaseModel):
    item_uri: str | None = None
    item_id: str
    version: str
    created_at: AwareDatetime
    role: Literal["user", "assistant", "tool"]
    text: str


class HistoryEvidenceBoundaryCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    boundary: str = Field(min_length=1, max_length=2048)


class HistoryEvidenceBoundaryStatus(BaseModel):
    valid: Literal[True]


class HistoryEvidencePage(BaseModel):
    program_calls: tuple[dict[str, JsonValue], ...] = ()
    detail_state: Literal["available", "not_retained", "expired", "limited"] | None = None
    detail_reason: str | None = None
    version: TranscriptHistoryVersionDTO | None = None
    input_id: str
    boundary: str | None = None
    next_cursor: str | None = None
    complete: bool
    items: tuple[HistoryEvidenceItem, ...] = ()
    oversized_item_ids: tuple[str, ...] = ()
    incomplete_summary_ids: tuple[str, ...] = ()
    compaction_coverage_limited: bool = False
    scanned_candidates: int = 0
    read_bytes: int = 0


class HistorySourceDirectoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cursor: str | None = Field(default=None, min_length=1, max_length=2048)
    limit: int = Field(default=32, ge=1, le=64)


class HistorySourceDirectoryPage(BaseModel):
    catalog_revision: int
    thread_uris: tuple[str, ...]
    next_cursor: str | None
