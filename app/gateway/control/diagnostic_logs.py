"""原 diagnostics 来源的正文查询和定位；工作区只筛选关联进程，不拥有日志正文。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.diagnostics import (
    _MAX_GATEWAY_LOG_ENTRIES,
    _candidate_gateway_logs,
    _LogCandidate,
    _read_log,
    _workspace_candidates,
    resolve_gateway_log,
)
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.runtime.log_query import (
    LogFileObservation,
    LogQueryBudget,
    LogQueryLimit,
    LogRecordReference,
    RuntimeLogQueryError,
    query_runtime_log,
    read_runtime_log_record,
)
from app.gateway.runtime.log_window import (
    LogBoundary,
    LogWindow,
    locate_log_window,
    read_log_window,
)
from app.schemas.gateway.diagnostics import (
    GatewayDiagnosticLogCutDTO,
    GatewayDiagnosticLogHistoryRequest,
    GatewayDiagnosticLogLocateRequest,
    GatewayDiagnosticLogLocationDTO,
    GatewayDiagnosticLogMatchDTO,
    GatewayDiagnosticLogPositionDTO,
    GatewayDiagnosticLogQueryRequest,
    GatewayDiagnosticLogQueryResultDTO,
    GatewayDiagnosticLogQueryScopeDTO,
    GatewayDiagnosticLogQuerySourceDTO,
    GatewayDiagnosticLogRangeDTO,
    GatewayDiagnosticLogReferenceDTO,
    GatewayDiagnosticLogSelectionDTO,
    GatewayDiagnosticLogWindowDTO,
)

MAX_QUERY_SOURCES = 64


@dataclass(frozen=True, slots=True)
class _Source:
    candidate: _LogCandidate
    workspace_ids: tuple[str, ...]

    def describe(self) -> GatewayDiagnosticLogQuerySourceDTO:
        log = _read_log(self.candidate, 300, include_tail=False)
        return GatewayDiagnosticLogQuerySourceDTO(
            log_id=log.log_id, source=log.source, service=log.service,
            label=log.label, workspace_ids=list(self.workspace_ids), status=log.status, error=log.error,
        )


class _Cursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    gateway_id: str
    scope: GatewayDiagnosticLogQueryScopeDTO
    query: str
    sources_version: str
    source_offset: int = Field(default=0, ge=0, strict=True)
    file: LogFileObservation | None = None
    line_offset: int = Field(default=0, ge=0, strict=True)
    match_offset: int = Field(default=0, ge=0, strict=True)
    unavailable: bool = False


@dataclass(frozen=True, slots=True)
class _LogScope:
    gateway_id: str
    log_id: str
    workspace_id: str | None

    def cursor(self, identity: tuple[str, str], boundary: LogBoundary) -> str:
        data = ("log-window", self.gateway_id, self.log_id, self.workspace_id, *identity,
                boundary.offset, boundary.witness)
        return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")

    def open_cursor(self, token: str) -> tuple[tuple[str, str], LogBoundary]:
        try:
            raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
            kind, owner, source, workspace, device, inode, offset, witness = json.loads(raw)
            if (kind != "log-window" or not isinstance(device, str) or not isinstance(inode, str)
                    or type(offset) is not int or offset < 0 or not isinstance(witness, str) or len(witness) != 64):
                raise ValueError("日志续点格式无效")
        except (ValueError, TypeError, binascii.Error) as error:
            raise RuntimeLogQueryError("invalid_runtime_log_cursor", "malformed", "日志续点格式无效") from error
        if (owner, source, workspace) != (self.gateway_id, self.log_id, self.workspace_id):
            raise RuntimeLogQueryError("invalid_runtime_log_cursor", "scope_mismatch", "日志续点的来源范围不符")
        return (device, inode), LogBoundary(offset, witness)

    def range(self, window: LogWindow) -> GatewayDiagnosticLogRangeDTO:
        return GatewayDiagnosticLogRangeDTO(
            file_id=":".join(window.identity), start_offset=window.start.offset, end_offset=window.end.offset,
            start_cursor=self.cursor(window.identity, window.start), end_cursor=self.cursor(window.identity, window.end),
        )

    def window(self, window: LogWindow) -> GatewayDiagnosticLogWindowDTO:
        return GatewayDiagnosticLogWindowDTO(
            gateway_id=self.gateway_id, log_id=self.log_id, workspace_id=self.workspace_id,
            text=window.text, range=self.range(window), has_newer=window.has_newer,
        )


def diagnostic_log_position(
    window: LogWindow, observation_id: str, *, gateway_id: str, log_id: str, workspace_id: str | None,
) -> GatewayDiagnosticLogPositionDTO:
    scope = _LogScope(gateway_id, log_id, workspace_id)
    return GatewayDiagnosticLogPositionDTO(
        range=scope.range(window), observation_id=observation_id,
        cuts=[GatewayDiagnosticLogCutDTO(offset=cut.boundary.offset, codepoint=cut.codepoints,
                                         cursor=scope.cursor(window.identity, cut.boundary)) for cut in window.cuts],
    )


async def read_diagnostic_log_history(
    registry: GatewayWorkspaceRegistry, request: GatewayDiagnosticLogHistoryRequest, *, gateway_id: str,
) -> GatewayDiagnosticLogWindowDTO:
    scope = _LogScope(gateway_id, request.log_id, request.workspace_id)
    identity, boundary = scope.open_cursor(request.cursor)
    floor = request.floor_offset or 0
    if floor > boundary.offset:
        raise RuntimeLogQueryError("invalid_runtime_log_cursor", "position_out_of_bounds", "日志展示下限超出边界")
    try:
        candidate, _ = await resolve_gateway_log(
            registry, request.log_id, workspace_ids=(request.workspace_id,) if request.workspace_id else (),
        )
    except LookupError as error:
        raise RuntimeLogQueryError("stale_runtime_log_cursor", "source_unavailable", str(error)) from error
    if candidate.log_path is None or candidate.workspace_id != request.workspace_id:
        raise LookupError("运行日志不属于指定工作区")
    window = await run_sync_shielded(read_log_window, candidate.log_path, identity, boundary, request.direction, floor=floor)
    return scope.window(window)


async def _sources(
    registry: GatewayWorkspaceRegistry, scope: GatewayDiagnosticLogQueryScopeDTO,
) -> tuple[list[_Source], str, bool]:
    targets = sorted((target for target in registry.targets() if target.connection_kind == "local"),
                     key=lambda target: target.workspace_id)
    known_workspaces = {target.workspace_id for target in targets}
    if any(workspace_id not in known_workspaces for workspace_id in scope.workspace_ids):
        raise LookupError("运行日志范围包含未登记的本机工作区")
    candidates = [candidate for target in targets for candidate in _workspace_candidates(target, registry)]
    grouped: dict[Path | str, list[_LogCandidate]] = {}
    for candidate in candidates:
        grouped.setdefault(candidate.log_path or candidate.log_id, []).append(candidate)
    source_limit = False
    if scope.source == "gateway":
        candidates = await run_sync_shielded(
            _candidate_gateway_logs,
            {candidate.log_path.name for candidate in candidates if candidate.log_path is not None},
            max_entries=_MAX_GATEWAY_LOG_ENTRIES + 1,
        )
        source_limit = len(candidates) > _MAX_GATEWAY_LOG_ENTRIES + 1
        sources = [_Source(candidate, ()) for candidate in candidates[:_MAX_GATEWAY_LOG_ENTRIES + 1]]
    else:
        sources = []
        for group in grouped.values():
            selected = next((item for item in group if item.workspace_id in scope.workspace_ids), None)
            if selected is not None:
                sources.append(_Source(selected, tuple(item.workspace_id for item in group if item.workspace_id is not None)))
    sources.sort(key=lambda source: source.candidate.log_id)
    # 仅摘要来源定位与关联事实；不读取正文，也不把本机路径放入 cursor。
    version = hashlib.sha256(json.dumps([
        (source.candidate.log_id, str(source.candidate.log_path), source.workspace_ids) for source in sources
    ], ensure_ascii=False).encode()).hexdigest()
    return sources, version, source_limit


def _state(request: GatewayDiagnosticLogQueryRequest, gateway_id: str, sources_version: str) -> _Cursor:
    current = _Cursor(gateway_id=gateway_id, scope=request.scope, query=request.query, sources_version=sources_version)
    if request.cursor is None:
        return current
    try:
        raw = base64.b64decode(request.cursor + "=" * (-len(request.cursor) % 4), altchars=b"-_", validate=True)
        previous = _Cursor.model_validate_json(raw)
    except (ValueError, binascii.Error, ValidationError) as error:
        raise RuntimeLogQueryError("invalid_runtime_log_cursor", "malformed", "运行日志 cursor 格式无效", requery=True) from error
    if previous.gateway_id != gateway_id:
        raise RuntimeLogQueryError("invalid_runtime_log_cursor", "owner_mismatch", "运行日志 cursor 属于其它 Gateway", requery=True)
    if previous.scope != request.scope:
        raise RuntimeLogQueryError("invalid_runtime_log_cursor", "scope_mismatch", "运行日志 cursor 的来源范围不符", requery=True)
    if previous.query != request.query:
        raise RuntimeLogQueryError("invalid_runtime_log_cursor", "query_mismatch", "运行日志 cursor 的查询不符", requery=True)
    if previous.sources_version != sources_version:
        raise RuntimeLogQueryError("stale_runtime_log_cursor", "sources_changed", "运行日志来源或工作区关联已变化", requery=True)
    return previous


def _query(
    request: GatewayDiagnosticLogQueryRequest, gateway_id: str,
    sources: list[_Source], sources_version: str, source_limit: bool,
) -> GatewayDiagnosticLogQueryResultDTO:
    state = _state(request, gateway_id, sources_version)
    if state.source_offset > len(sources) or state.source_offset == len(sources) and (
        state.file is not None or state.line_offset or state.match_offset
    ):
        raise RuntimeLogQueryError("invalid_runtime_log_cursor", "position_out_of_bounds", "运行日志来源续点越界", requery=True)
    if state.file is None and (state.line_offset or state.match_offset):
        raise RuntimeLogQueryError("invalid_runtime_log_cursor", "malformed", "运行日志续点缺少当前文件观察版本", requery=True)
    budget = LogQueryBudget.create(request.deadline_at)
    items: list[GatewayDiagnosticLogMatchDTO] = []
    descriptions: list[GatewayDiagnosticLogQuerySourceDTO] = []
    reason: LogQueryLimit | Literal["source_limit", "source_unavailable"] | None = None
    while state.source_offset < len(sources):
        reason = budget.limited_reason
        if reason is not None:
            break
        if len(descriptions) == MAX_QUERY_SOURCES or len(items) == request.limit:
            reason = "scan_limit" if len(descriptions) == MAX_QUERY_SOURCES else "result_limit"
            break
        source = sources[state.source_offset]
        description = source.describe()
        descriptions.append(description)
        state.unavailable = state.unavailable or description.status == "unavailable"
        path = source.candidate.log_path
        if path is not None and description.status != "unavailable":
            try:
                page = query_runtime_log(path, request.query, limit=request.limit - len(items), budget=budget,
                    offset=state.line_offset, match_offset=state.match_offset, observation=state.file)
            except FileNotFoundError as error:
                raise RuntimeLogQueryError("stale_runtime_log_cursor", "file_deleted", "运行日志在查询时已删除", requery=True) from error
            for hit in page.items:
                ref = hit.reference
                items.append(GatewayDiagnosticLogMatchDTO(source=description, reference=GatewayDiagnosticLogReferenceDTO(
                    gateway_id=gateway_id, log_id=description.log_id, device=ref.device, inode=ref.inode,
                    line_start=ref.offset, line_end=ref.offset + ref.length, content_version=ref.content_version,
                    start_codepoint=ref.start, end_codepoint=ref.end,
                ), preview=hit.preview, preview_start_codepoint=hit.preview_start))
            if page.limited_reason is not None:
                state.file, state.line_offset, state.match_offset = page.observation, page.offset, page.match_offset
                reason = page.limited_reason
                break
        elif state.file is not None:
            raise RuntimeLogQueryError("stale_runtime_log_cursor", "file_deleted", "续查的运行日志文件已不可用", requery=True)
        state.source_offset += 1
        state.file, state.line_offset, state.match_offset = None, 0, 0
    exhausted = state.source_offset == len(sources)
    if exhausted and source_limit:
        reason = "source_limit"
    elif exhausted and state.unavailable:
        reason = "source_unavailable"
    return GatewayDiagnosticLogQueryResultDTO(
        gateway_id=gateway_id, scope=request.scope, query=request.query, items=items, sources=descriptions,
        complete=exhausted and not source_limit and not state.unavailable, limited_reason=reason,
        cursor=base64.urlsafe_b64encode(state.model_dump_json().encode()).decode().rstrip("=")
        if not exhausted and reason != "item_size_limit" else None,
        scanned_sources=len(descriptions), scanned_lines=budget.lines, scanned_bytes=budget.bytes_read,
    )


async def query_diagnostic_logs(
    registry: GatewayWorkspaceRegistry, request: GatewayDiagnosticLogQueryRequest, *, gateway_id: str,
) -> GatewayDiagnosticLogQueryResultDTO:
    sources, version, limited = await _sources(registry, request.scope)
    result = await run_sync_shielded(_query, request, gateway_id, sources, version, limited)
    if (await _sources(registry, request.scope))[1] != version:
        raise RuntimeLogQueryError("stale_runtime_log_cursor", "sources_changed", "查询期间运行日志来源已变化", requery=True)
    return result


async def locate_diagnostic_log(
    registry: GatewayWorkspaceRegistry, request: GatewayDiagnosticLogLocateRequest, *, gateway_id: str,
) -> GatewayDiagnosticLogLocationDTO:
    reference = request.reference
    if reference.gateway_id != gateway_id:
        raise RuntimeLogQueryError("stale_runtime_log_reference", "owner_mismatch", "运行日志命中属于其它 Gateway")
    try:
        candidate, associated = await resolve_gateway_log(registry, reference.log_id, workspace_ids=request.scope.workspace_ids)
    except LookupError as error:
        raise RuntimeLogQueryError("stale_runtime_log_reference", "source_unavailable", str(error)) from error
    if candidate.log_path is None:
        raise RuntimeLogQueryError("stale_runtime_log_reference", "source_unavailable", "运行日志未落盘")
    record = LogRecordReference(
        reference.device, reference.inode, reference.line_start, reference.line_end - reference.line_start,
        reference.content_version, reference.start_codepoint, reference.end_codepoint,
    )
    source = await run_sync_shielded(_Source(candidate, associated).describe)
    if not request.include_context:
        text = await run_sync_shielded(read_runtime_log_record, candidate.log_path, record)
        return GatewayDiagnosticLogLocationDTO(source=source, reference=reference, text=text)
    window, start, end = await run_sync_shielded(locate_log_window, candidate.log_path, record)
    scope = _LogScope(gateway_id, reference.log_id, candidate.workspace_id)
    return GatewayDiagnosticLogLocationDTO(
        source=source, reference=reference, window=scope.window(window),
        selection=GatewayDiagnosticLogSelectionDTO(start_codepoint=start, end_codepoint=end),
    )
