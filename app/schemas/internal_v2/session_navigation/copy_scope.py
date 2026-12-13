"""当前格式会话复制的权威目录范围，不携带业务文件路径。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.canonical_params import (
    CanonicalSessionId,
    CanonicalThreadId,
    CanonicalWorkspaceId,
)


class SessionCopyNode(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    node_id: CanonicalSessionId
    kind: Literal["folder", "session"]
    parent_node_id: CanonicalSessionId | None
    name: str
    revision: int = Field(ge=1)
    main_thread_id: CanonicalThreadId | None
    archived_at: datetime | None


class SessionCopyScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: CanonicalWorkspaceId
    catalog_revision: int = Field(ge=0)
    nodes: tuple[SessionCopyNode, ...]
    unavailable_session_ids: tuple[CanonicalSessionId, ...]


class SessionCopyRolloutPoint(BaseModel):
    """当前格式 rollout 的精确读坐标；没有 rollout 用 null 表示。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rollout_id: str
    view_id: str
    view_revision: int = Field(ge=0)
    checkpoint_id: str | None
    committed_sequence: int = Field(ge=0)
    attachment_uris: tuple[str, ...]


class SessionCopyThread(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    thread_id: CanonicalThreadId
    kind: Literal["main", "child"]
    title: str | None
    archived_at: datetime | None
    rollout: SessionCopyRolloutPoint | None


class SessionCopyCapturePlan(BaseModel):
    """经会话 owner 核定的捕获输入，不代表历史文件已经持久冻结。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: CanonicalWorkspaceId
    session_id: CanonicalSessionId
    node_revision: int = Field(ge=1)
    thread_revision: int = Field(ge=0)
    captured_at: datetime
    threads: tuple[SessionCopyThread, ...]


class BeginWorkspaceCopy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: SessionCopyScope
    folder_name: str = Field(min_length=1, max_length=512)


class WorkspaceCopyReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_node_id: CanonicalSessionId | None
    source_revision: int | None
    kind: Literal["folder", "session"]
    has_plan: bool
    captured_at: datetime | None
    name: str
    target_node_id: CanonicalSessionId
    catalog_revision: int | None
    status: Literal["pending", "published", "deleted", "failed", "retryable", "cancelled"]
    message: str | None = None


class WorkspaceCopyStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str
    source_workspace_id: CanonicalWorkspaceId
    target_workspace_id: CanonicalWorkspaceId
    source_catalog_revision: int
    unavailable_session_ids: tuple[CanonicalSessionId, ...]
    cancelled: bool
    root: WorkspaceCopyReceipt
    entries: list[WorkspaceCopyReceipt]


class WorkspaceCopyProgress(BaseModel):
    operation_id: str
    total_sessions: int = Field(ge=0)
    published_sessions: int = Field(ge=0)
    cancelled: bool


class WorkspaceCopyNodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_node_id: CanonicalSessionId | None = None
    plan: SessionCopyCapturePlan | None = None


class WorkspaceCopyContinuation(BaseModel):
    status: WorkspaceCopyStatus
    pending_nodes: tuple[CanonicalSessionId | None, ...]


class WorkspaceCopyStep(BaseModel):
    action: Literal["capture", "publish", "done", "cancelled"]
    source_revision: int | None = None


class WorkspaceCopyFailure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_node_id: CanonicalSessionId
    message: str = Field(min_length=1, max_length=2000)
    retryable: bool


class WorkspaceCopyCapture(BaseModel):
    result: SessionCopyCapturePlan | WorkspaceCopyFailure
