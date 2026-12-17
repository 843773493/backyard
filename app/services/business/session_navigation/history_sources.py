"""由原会话和 Thread 目录分页枚举历史来源。"""

from __future__ import annotations

import base64
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.abstractions.state_conflict import ClientStateConflictError
from app.core.resource_uri import thread_resource_uri
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.history_evidence import (
    HistorySourceDirectoryPage,
    HistorySourceDirectoryRequest,
)
from app.services.business.session_service import SessionService

_NODE_PAGE_LIMIT = 32


class HistorySourceDirectoryChangedError(ClientStateConflictError):
    """原目录版本已改变，无法继续确认原来源集合。"""


class _DirectoryCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    gateway_id: str
    workspace_id: str
    catalog_revision: int
    after_node_id: str = ""
    after_thread_id: str | None = None
    thread_revision: int | None = None

    def encode(self) -> str:
        return base64.urlsafe_b64encode(self.model_dump_json().encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, cursor: str) -> _DirectoryCursor:
        return cls.model_validate_json(base64.b64decode(
            cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True,
        ))


async def read_history_source_page(
    sessions: SessionService, request: HistorySourceDirectoryRequest, *, gateway_id: str,
) -> HistorySourceDirectoryPage:
    resolver = sessions.path_resolver
    state = _DirectoryCursor.decode(request.cursor) if request.cursor else None
    owner = gateway_id, sessions.workspace_id
    if state is not None and (state.gateway_id, state.workspace_id) != owner:
        raise ValueError("历史来源目录续点不属于当前工作区")
    revision, nodes = await run_sync_shielded(
        resolver.catalog_store.history_source_node_range,
        after=state.after_node_id if state else "", limit=_NODE_PAGE_LIMIT + 1,
    )
    if state is None:
        state = _DirectoryCursor(gateway_id=owner[0], workspace_id=owner[1], catalog_revision=revision)
    elif state.catalog_revision != revision:
        raise HistorySourceDirectoryChangedError("原历史来源目录已改变")

    uris: list[str] = []
    exhausted = len(nodes) <= _NODE_PAGE_LIMIT
    for node_id, is_session in nodes[:_NODE_PAGE_LIMIT]:
        if len(uris) == request.limit:
            exhausted = False
            break
        if is_session:
            _, thread_revision, rows, _, has_more = await sessions.thread_directory_page(
                node_id, query="", limit=request.limit - len(uris), scope="all", session_revision=None,
                thread_revision=state.thread_revision, after_thread_id=state.after_thread_id, recent_thread_ids=(),
            )
            uris.extend(thread_resource_uri(
                owner[1], node_id, row.thread_id, gateway_authority=owner[0],
            ) for row in rows)
            if has_more:
                state.after_thread_id = "" if rows[-1].kind == "main" else rows[-1].thread_id
                state.thread_revision = thread_revision
                exhausted = False
                break
        state.after_node_id = node_id
        state.after_thread_id = None
        state.thread_revision = None
    if await run_sync_shielded(lambda: resolver.revision) != revision:
        raise HistorySourceDirectoryChangedError("读取期间历史来源目录已改变")
    return HistorySourceDirectoryPage(
        catalog_revision=revision, thread_uris=tuple(uris), next_cursor=None if exhausted else state.encode(),
    )
