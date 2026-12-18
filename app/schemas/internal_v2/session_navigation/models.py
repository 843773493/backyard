from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.canonical_params import (
    CanonicalSessionId,
    CanonicalThreadId,
    CanonicalWorkspaceId,
)
from app.schemas.internal_v2.session import SessionDTO


class SessionCatalogNodeDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    node_id: str
    kind: Literal["folder", "session"]
    name: str
    parent_node_id: str | None = None
    session_id: str | None = None
    folder_id: str | None = None
    has_children: bool = False
    archived_at: datetime | None = None
    archive_parent_path: str | None = None
    node_revision: int
    # catalog 权威 state：active=已提交可见；deleting=逻辑删除中（pending）。
    # 前端据此区分 confirmed 与 pending，不把 deleting 子树当正常节点渲染。
    state: Literal["active", "deleting"] = "active"
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 会话目录节点同时携带菜单和导航所需的完整会话元数据；消息历史不属于此字段。
    session: SessionDTO | None = None


class SessionCatalogSyncDTO(BaseModel):
    gateway_id: str
    workspace_id: str
    source: Literal["authoritative", "gateway_mirror"]
    stale: bool
    authoritative_confirmed_at: datetime | None = None
    error: str | None = None


class NavigationSessionInsertionDTO(BaseModel):
    node: SessionCatalogNodeDTO
    index: int = Field(ge=0)


class NavigationNodeUpdateDTO(NavigationSessionInsertionDTO):
    operation_id: str
    previous_parent_node_id: str | None = None
    replace_existing: bool
    parents: list[SessionCatalogNodeDTO]


class SessionCatalogVersionDTO(BaseModel):
    workspace_id: str
    catalog_revision: int = Field(ge=0)
    projection_revision: str
    session_insertion: NavigationSessionInsertionDTO | None = Field(default=None, exclude_if=lambda value: value is None)
    node_update: NavigationNodeUpdateDTO | None = Field(default=None, exclude_if=lambda value: value is None)


class SessionCatalogDiscoveryDTO(BaseModel):
    workspace_id: CanonicalWorkspaceId
    session_id: CanonicalSessionId
    main_thread_id: CanonicalThreadId | None


class SessionCatalogPageDTO(BaseModel):
    revision: str = Field(description="catalog_revision 与配置 owner 已发布 revision 的固定大小版本摘要；Provider 默认配置变化也会使分页 cursor 失效。")
    catalog_revision: int = Field(description="SQLite 权威 catalog 的整体版本计数，与节点 node_revision 和字符串内容摘要 revision 分别独立；分页 cursor 同时绑定整体版本和内容摘要。")
    parent_node_id: str | None = None
    items: list[SessionCatalogNodeDTO] = Field(default_factory=list)
    cursor: str | None = None
    total: int = 0
    consistency_warning: str | None = None
    sync: SessionCatalogSyncDTO | None = None


class SessionCatalogBreadcrumbDTO(BaseModel):
    revision: str = Field(description="catalog_revision 与配置 owner 已发布 revision 的固定大小版本摘要；Provider 默认配置变化也会使分页 cursor 失效。")
    catalog_revision: int = Field(description="SQLite 权威 catalog 的整体版本计数，与节点 node_revision 和字符串内容摘要 revision 分别独立；分页 cursor 同时绑定整体版本和内容摘要。")
    items: list[SessionCatalogNodeDTO] = Field(default_factory=list)
    node_id: str
    sync: SessionCatalogSyncDTO | None = None


class SessionCatalogSearchResultDTO(BaseModel):
    node: SessionCatalogNodeDTO
    breadcrumb: list[SessionCatalogNodeDTO] = Field(default_factory=list)
    relative_path: str


class SessionCatalogSearchResultsDTO(BaseModel):
    revision: str = Field(description="catalog_revision 与配置 owner 已发布 revision 的固定大小版本摘要；Provider 默认配置变化也会使分页 cursor 失效。")
    catalog_revision: int = Field(description="SQLite 权威 catalog 的整体版本计数，与节点 node_revision 和字符串内容摘要 revision 分别独立；分页 cursor 同时绑定整体版本和内容摘要。")
    items: list[SessionCatalogSearchResultDTO] = Field(default_factory=list)
    cursor: str | None = None
    total: int = 0


class SessionCatalogExportDTO(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    revision: str = Field(description="catalog_revision 与配置 owner 已发布 revision 的固定大小版本摘要；Provider 默认配置变化也会使分页 cursor 失效。")
    catalog_revision: int = Field(description="SQLite 权威 catalog 的整体版本计数，与节点 node_revision 和字符串内容摘要 revision 分别独立；分页 cursor 同时绑定整体版本和内容摘要。")
    items: list[SessionCatalogNodeDTO] = Field(default_factory=list)
    node_ids: list[str] = Field(default_factory=list)
    complete: bool = True
    sync: SessionCatalogSyncDTO | None = None


