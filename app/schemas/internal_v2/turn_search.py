"""历史消息查询与独立定位的业务约束；公开结构以 proto 为准。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.internal_v2.derived_execution import DerivedItemReferenceDTO
from app.schemas.internal_v2.llm_request_log import LLMRequestLogMatchDTO
from app.schemas.internal_v2.session_navigation.thread_search import (
    SessionThreadSearchResultDTO,
)
from app.schemas.internal_v2.trace_search import TraceMatchDTO

MessageSearchScope = Literal["user", "final", "assistant"]


class TurnMessageSearchAnchor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: str | None = Field(default=None, min_length=1, max_length=256)
    turn_id: str | None = Field(default=None, min_length=1, max_length=256)
    codepoint: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_anchor(self) -> "TurnMessageSearchAnchor":
        if (self.item_id is None) == (self.turn_id is None):
            raise ValueError("正文搜索起点须指定一个 Item 或 Turn")
        if self.codepoint is not None and self.item_id is None:
            raise ValueError("正文搜索字符位置须绑定 Item")
        return self


class TurnMessageSearchNavigation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    direction: Literal["before", "after"]
    scopes: list[MessageSearchScope] = Field(min_length=1, max_length=3)
    anchor: TurnMessageSearchAnchor | None = None

    @model_validator(mode="after")
    def validate_scopes(self) -> "TurnMessageSearchNavigation":
        if len(set(self.scopes)) != len(self.scopes):
            raise ValueError("正文搜索范围重复")
        return self


class TurnMessageSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=512)
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = Field(default=None, min_length=1, max_length=16384)
    category: Literal["message", "tool_result"] = "message"
    navigation: TurnMessageSearchNavigation | None = None

    @model_validator(mode="after")
    def validate_navigation(self) -> "TurnMessageSearchRequest":
        if self.navigation is not None:
            if self.category != "message":
                raise ValueError("Thread 定位查找只支持对话正文")
            if self.cursor is not None and self.navigation.anchor is not None:
                raise ValueError("续查游标和正文搜索起点不能同时指定")
        return self


class TurnMessageReferenceDTO(BaseModel):
    """canonical 正文中的零基 Unicode 码点半开区间。"""

    model_config = ConfigDict(extra="forbid")

    item_id: str = Field(min_length=1, max_length=256)
    content_hash: str = Field(min_length=1, max_length=256)
    start_codepoint: int = Field(ge=0)
    end_codepoint: int = Field(ge=1)
    category: Literal["message", "tool_result"] = "message"

    @model_validator(mode="after")
    def validate_range(self) -> "TurnMessageReferenceDTO":
        if self.end_codepoint <= self.start_codepoint:
            raise ValueError("消息定位的结束位置必须大于起始位置")
        return self


class TurnMessageMatchDTO(BaseModel):
    turn_id: str
    message_id: str | None
    role: Literal["user", "assistant", "tool"]
    reference: TurnMessageReferenceDTO
    preview: str
    preview_start_codepoint: int = Field(ge=0)
    tool_call_id: str | None = None
    tool_name: str | None = None


class TurnMessageLocationDTO(BaseModel):
    """本次 around 请求核验的单条原文；不写入历史投影或前端历史缓存。"""

    turn_id: str
    message_id: str | None
    role: Literal["user", "assistant", "tool"]
    reference: TurnMessageReferenceDTO
    content: str
    tool_call_id: str | None = None
    tool_name: str | None = None


class TurnMessageSearchResultsDTO(BaseModel):
    session_id: str
    thread_id: str
    items: list[TurnMessageMatchDTO]
    cursor: str | None
    complete: bool
    limited_reason: Literal["result_limit", "scan_limit", "byte_limit", "deadline", "item_size_limit"] | None
    scanned_items: int = Field(ge=0)
    scanned_bytes: int = Field(ge=0)


class WorkspaceMessageMatchDTO(BaseModel):
    thread: SessionThreadSearchResultDTO
    match: TurnMessageMatchDTO


class WorkspaceMessageSearchResultsDTO(BaseModel):
    catalog_revision: int
    items: list[WorkspaceMessageMatchDTO]
    cursor: str | None
    complete: bool
    limited_reason: Literal["result_limit", "scan_limit", "thread_limit", "byte_limit", "deadline", "item_size_limit"] | None
    scanned_sessions: int = Field(ge=0)
    scanned_threads: int = Field(ge=0)
    scanned_items: int = Field(ge=0)
    scanned_bytes: int = Field(ge=0)


class TurnToolResultDTO(BaseModel):
    """原可见 canonical 结果及历史聚合调用身份，不含输出正文。"""

    item_id: str
    turn_id: str
    tool_call_id: str
    tool_name: str
    status: str


class ThreadToolResultListDTO(BaseModel):
    session_id: str
    thread_id: str
    items: list[TurnToolResultDTO]
    next_after: int | None = None
    source_view_id: str | None
    source_view_revision: int


class CanonicalContextContentReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["item"] = "item"
    item_id: str = Field(min_length=1, max_length=256)


class SealedContextContentReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["sealed_contribution"] = "sealed_contribution"
    session_id: str = Field(min_length=1, max_length=256)
    thread_id: str = Field(min_length=1, max_length=256)
    assembly_id: str = Field(min_length=1, max_length=256)
    contribution_id: str = Field(min_length=1, max_length=256)


class ExecutionOutputContentReference(DerivedItemReferenceDTO):
    """完整派生结果的精确引用，不改变普通历史的可见选择。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["execution_output"] = "execution_output"
    execution_id: str = Field(min_length=1, max_length=256)
    item_id: str = Field(min_length=1, max_length=256)
    content_hash: str = Field(min_length=1, max_length=256)


ContextContentReference = Annotated[
    CanonicalContextContentReference | SealedContextContentReference | ExecutionOutputContentReference,
    Field(discriminator="kind"),
]


class ThreadItemInspectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: str | None = Field(default=None, min_length=1, max_length=256)
    message_id: str | None = Field(default=None, min_length=1, max_length=256)
    operation: Literal["location", "content_metadata", "content", "raw_content", "input_text", "request", "trace"]
    content_ref: ContextContentReference | None = None

    @model_validator(mode="after")
    def validate_selector(self) -> "ThreadItemInspectionRequest":
        if sum(value is not None for value in (self.item_id, self.message_id, self.content_ref)) != 1:
            raise ValueError("必须且只能提供一个真实 Item、消息 ID 或冻结内容引用")
        if self.operation in {"raw_content", "input_text"} and self.item_id is None:
            raise ValueError("原始正文读取必须指定 canonical Item")
        if isinstance(self.content_ref, SealedContextContentReference) and self.operation != "content":
            raise ValueError("冻结 contribution 引用仅用于读取来源正文")
        if isinstance(self.content_ref, ExecutionOutputContentReference) and self.operation not in {"content", "content_metadata"}:
            raise ValueError("执行输出引用仅用于读取结果正文或格式")
        return self


class ThreadItemLocationDTO(BaseModel):
    item_id: str
    turn_id: str | None = None
    execution_id: str | None = None
    job_id: str | None = None
    model_call_id: str | None = None
    message_id: str | None = None
    semantic_kind: str
    content_hash: str
    byte_length: int = Field(ge=0)
    turn_scope: str | None = None


class ThreadItemContentDTO(BaseModel):
    name: str
    language: str
    content: str | None = None
    uri: str | None = None
    mime_type: str | None = None
    encoding: Literal["utf-8", "base64"] | None = None


class ThreadItemInspectionDTO(BaseModel):
    location: ThreadItemLocationDTO | None = None
    contents: list[ThreadItemContentDTO] = Field(default_factory=list)
    request_log: "LLMRequestLogMatchDTO | None" = None
    trace: "TraceMatchDTO | None" = None
    content_ref: ContextContentReference | None = None
