"""在原 catalog 与 Session 读准入内编排请求日志查询，不建立搜索副本。"""

import asyncio
import base64
import binascii
from time import monotonic
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.resource_uri import resource_display_uri
from app.core.search_deadline import SearchDeadline
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.llm_request_log import (
    WorkspaceLLMRequestLogMatchDTO,
    WorkspaceLLMRequestLogSearchResultsDTO,
)
from app.schemas.internal_v2.search import WorkspaceSearchRequest
from app.services.business.session_navigation.read_service import (
    SessionCatalogReadService,
)
from app.services.business.session_service import SessionService
from app.services.infrastructure.llm_request_log_reader import (
    LLMRequestLogError,
    LLMRequestLogReader,
    LLMRequestLogSearchBudget,
    LLMRequestLogSearchPosition,
)

MAX_SCANNED_NODES = 64


class _Cursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[2] = 2
    gateway_id: str
    workspace_id: str
    query: str
    catalog_revision: int
    after_node_id: str = Field(default="", max_length=128)
    position: LLMRequestLogSearchPosition | None = None


async def search_workspace_llm_requests(
    catalog: SessionCatalogReadService, sessions: SessionService, logs: LLMRequestLogReader,
    request: WorkspaceSearchRequest, *, gateway_id: str,
) -> WorkspaceLLMRequestLogSearchResultsDTO:
    admission = SearchDeadline.create(request.deadline_at)
    budget = LLMRequestLogSearchBudget(check=admission.check, deadline=monotonic() + min(admission.remaining(), 1.0))
    previous = None
    if request.cursor is not None:
        try:
            raw = base64.b64decode(request.cursor + "=" * (-len(request.cursor) % 4), altchars=b"-_", validate=True)
            previous = _Cursor.model_validate_json(raw)
        except (ValueError, binascii.Error, ValidationError) as error:
            raise LLMRequestLogError("invalid_request_log_cursor", "malformed", "请求日志搜索 cursor 格式无效") from error
        if (previous.gateway_id, previous.workspace_id) != (gateway_id, sessions.workspace_id):
            raise LLMRequestLogError("invalid_request_log_cursor", "owner_mismatch", "请求日志搜索 cursor 的归属不符，请重新查询")
        if previous.query != request.query:
            raise LLMRequestLogError("invalid_request_log_cursor", "query_mismatch", "请求日志搜索 cursor 的查询不符，请重新查询")

    revision, nodes = await catalog.diagnostic_session_range(
        after=previous.after_node_id if previous else "", limit=MAX_SCANNED_NODES,
    )
    state = previous or _Cursor(gateway_id=gateway_id, workspace_id=sessions.workspace_id,
                                query=request.query, catalog_revision=revision)
    if state.catalog_revision != revision:
        raise LLMRequestLogError("stale_request_log_cursor", "catalog_changed", "请求日志搜索 cursor 的目录版本不符，请重新查询")
    if state.position is not None and (not nodes or nodes[0][1] is None):
        raise LLMRequestLogError("invalid_request_log_cursor", "position_out_of_bounds", "请求日志搜索 cursor 目录位置越界")

    items: list[WorkspaceLLMRequestLogMatchDTO] = []
    reason = None
    continuable = True
    for node_id, title in nodes:
        reason = budget.limited_reason()
        if reason or len(items) >= request.limit:
            reason = reason or "result_limit"
            break
        if title is not None:
            async with asyncio.timeout(admission.remaining()):
                async with sessions.session_read_admission(node_id):
                    page = await run_sync_shielded(logs.search_session_logs, node_id, request.query,
                        limit=request.limit - len(items), position=state.position, budget=budget)
            uri = resource_display_uri(scope="workspace", scope_id=sessions.workspace_id, kind="session",
                                       tail_segments=(node_id,), gateway_authority=gateway_id)
            items.extend(WorkspaceLLMRequestLogMatchDTO(session_uri=uri, session_title=title, match=hit)
                         for hit in page.items)
            if not page.complete:
                state.position = page.position
                continuable = page.position is not None or page.limited_reason == "deadline"
                reason = page.limited_reason
                break
        state.after_node_id = node_id
        state.position = None
    else:
        if len(nodes) == MAX_SCANNED_NODES:
            reason = "scan_limit"

    current = await run_sync_shielded(catalog.version)
    if current.catalog_revision != revision:
        raise LLMRequestLogError("stale_request_log_cursor", "catalog_changed", "请求日志搜索期间目录已更新，请重新查询")
    admission.check()
    return WorkspaceLLMRequestLogSearchResultsDTO(
        catalog_revision=revision, items=items, complete=reason is None, limited_reason=reason,
        scanned_nodes=len(nodes), scanned_records=budget.scanned_records, scanned_bytes=budget.scanned_bytes,
        cursor=base64.urlsafe_b64encode(state.model_dump_json().encode()).decode().rstrip("=")
        if reason is not None and continuable else None,
    )
