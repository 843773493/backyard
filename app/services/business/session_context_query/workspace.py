from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass

import regex

from app.abstractions.session_context import (
    SessionContextAssemblySourceProtocol,
    SessionContextCursorError,
    SessionContextMessageSourceProtocol,
    SessionContextSearchBudgetError,
    SessionContextSearchPatternError,
    SessionInformationSourceProtocol,
)
from app.abstractions.session_read import SessionListReaderProtocol
from app.core.execution_identity import get_current_gateway_id
from app.core.phase_observer import observe_phase
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.session import SessionDTO
from app.schemas.internal_v2.session_context import (
    SessionContextItemDTO,
    SessionContextReadRequest,
    SessionContextReadResultDTO,
    SessionContextSearchMatchDTO,
    SessionContextSearchRequest,
    SessionContextSearchResultDTO,
    SessionContextSearchSource,
)
from app.services.business.session_context_query.assembly import (
    SessionContextAssemblyQueryService,
)
from app.services.business.session_context_query.pagination import (
    decode_session_context_cursor,
    encode_session_context_cursor,
    exact_json_result_chars,
    require_cursor_offset_in_range,
    require_session_context_revision,
    set_exact_returned_chars,
)
from app.services.business.session_context_query.projection import (
    SessionContextReadSnapshot,
    context_revision,
    is_effective_user,
    project_record_items,
    public_session_data,
    sessions_revision,
    tool_summary,
    visible_text,
)
from app.services.business.session_context_query.resources import (
    ParsedSessionContextResource,
    parse_session_context_ref,
    session_resource_identity,
    session_resource_uri,
    validate_session_context_read_view,
    workspace_session_inventory_identity,
)
from app.services.business.session_navigation.name_search_budget import NameSearchBudget
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.resource_platform.virtual_resources.values import (
    ResourceIdentity,
)


@dataclass(frozen=True, slots=True)
class _SessionContextRecords:
    resource_identity: ResourceIdentity
    uri: str
    scope: str
    session_id: str
    revision: str
    records: list[dict[str, object]]
    raw_message_count: int | None
    compacted: bool
    compaction_cutoff: int | None
    compaction: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class _SearchCandidate:
    resource_identity: ResourceIdentity
    uri: str
    scope: str
    source: SessionContextSearchSource
    text: str
    revision: str
    record_index: int | None = None


class SessionContextQueryService:
    """提供类似 read/grep 的渐进式结构化上下文查询。"""

    def __init__(
        self,
        *,
        message_source: SessionContextMessageSourceProtocol,
        session_lookup: SessionListReaderProtocol,
        assembly_source: SessionContextAssemblySourceProtocol,
        workspace_id: str,
    ) -> None:
        self._message_source = message_source
        self._session_lookup = session_lookup
        self._assembly_source = assembly_source
        self._assembly_query = SessionContextAssemblyQueryService(
            assembly_source=assembly_source
        )
        self._workspace_id = workspace_id
        self._information_source: SessionInformationSourceProtocol | None = None
        self._compaction_source: Callable[[MutationIntentOwner], dict[str, object]] | None = None

    @property
    def workspace_id(self) -> str:
        return self._workspace_id

    def bind_information_source(
        self,
        information_source: SessionInformationSourceProtocol,
    ) -> None:
        """延迟绑定组合服务，避免容器构造形成循环依赖。"""

        self._information_source = information_source

    def bind_compaction_source(self, source: Callable[[MutationIntentOwner], dict[str, object]]) -> None:
        """查询复用运行与手动入口的同一压缩 owner，不构建模型或执行图。"""
        self._compaction_source = source

    async def read_context(
        self,
        request: SessionContextReadRequest,
    ) -> SessionContextReadResultDTO:
        return (await self.freeze_read_context(request)).page(request)

    async def freeze_read_context(self, request: SessionContextReadRequest) -> SessionContextReadSnapshot:
        """一次冷读固定完整投影；通信分页复用它，不重读变化中的 target。"""
        resource = parse_session_context_ref(
            resource_identity=request.resource_identity,
            uri=request.uri,
            scope=request.scope,
        )
        validate_session_context_read_view(
            resource,
            request.view,
            record_index=request.record_index,
            assembly_ref=request.assembly_ref,
        )
        self._require_workspace_resource(resource)

        async with AsyncExitStack() as admission:
            if resource.session_id is not None:
                await admission.enter_async_context(self._session_lookup.session_read_admission(resource.session_id))
                await observe_phase(resource.session_id, "context.read.guarded", details={"kind": "freeze_read_context"})
            if request.view == "assembly":
                session = await self._load_session(resource)
                return await self._assembly_query.freeze_assembly(
                    resource,
                    request,
                    session,
                )
            if request.view == "assemblies":
                session = await self._load_session(resource)
                return await self._assembly_query.freeze_assemblies(
                    resource,
                    request,
                    session,
                )

            if resource.kind == "workspace_sessions":
                return await self._freeze_inventory(resource)

            context_records = await self._load_context_records(resource, await self._load_session(resource))
            if request.record_index is not None:
                items = self._selected_record_items(context_records, resource, request)
            elif request.view == "information":
                items = [await self._information_item(context_records)]
            elif request.view == "overview":
                items = await self._overview_items(context_records, request)
            else:
                items = project_record_items(
                    resource_identity=resource.resource_identity,
                    uri=resource.uri,
                    scope=resource.scope,
                    records=context_records.records,
                    include=set(request.include),
                    messages_only=request.view == "messages",
                )
            return SessionContextReadSnapshot(
                revision=context_records.revision,
                items=items,
                compacted=context_records.compacted,
                compaction_cutoff=context_records.compaction_cutoff,
                raw_message_count=context_records.raw_message_count,
                effective_record_count=len(context_records.records),
            )

    def _selected_record_items(
        self,
        context_records: _SessionContextRecords,
        resource: ParsedSessionContextResource,
        request: SessionContextReadRequest,
    ) -> list[SessionContextItemDTO]:
        record_index = request.record_index
        if record_index is None:
            raise RuntimeError("record_index 结构化选择缺失")
        if record_index >= len(context_records.records):
            raise ValueError(
                f"record_index 越界: index={record_index}, total={len(context_records.records)}"
            )
        return project_record_items(
            resource_identity=resource.resource_identity,
            uri=resource.uri,
            scope=resource.scope,
            records=context_records.records,
            include=set(request.include),
            messages_only=False,
            indexes=[record_index],
        )

    async def search_context(
        self,
        request: SessionContextSearchRequest,
        *,
        deadline_at: float | None = None,
    ) -> SessionContextSearchResultDTO:
        budget = NameSearchBudget.create(deadline_at)
        resource = parse_session_context_ref(
            resource_identity=request.resource_identity,
            uri=request.uri,
            scope=request.scope,
        )
        self._require_workspace_resource(resource)
        expression = self._compile_search_expression(request)
        try:
            async with asyncio.timeout(budget.remaining()), AsyncExitStack() as admission:
                if resource.session_id is not None:
                    await admission.enter_async_context(self._session_lookup.session_read_admission(resource.session_id))
                    await observe_phase(resource.session_id, "context.read.guarded", details={"kind": "search_context"})
                candidates, revision = await self._search_candidates(resource, request.sources)
                require_session_context_revision(request.revision, revision)
                query_hash = hashlib.sha256(
                    json.dumps(
                        {
                            "query": request.query,
                            "sources": request.sources,
                            "match_mode": request.match_mode,
                            "case_sensitive": request.case_sensitive,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ).encode("utf-8")
                ).hexdigest()
                offset, char_offset = decode_session_context_cursor(
                    request.cursor,
                    resource_identity=resource.resource_identity,
                    uri=resource.uri,
                    scope=resource.scope,
                    revision=revision,
                    operation=f"search:{query_hash}",
                )
                if char_offset != 0:
                    raise SessionContextCursorError("position_invalid", "search cursor 不支持 item 内字符偏移")
                found = await run_sync_shielded(
                    self._match_search_candidates, candidates, expression, budget,
                )

                require_cursor_offset_in_range(offset, len(found), uri=resource.uri)
                selected = found[offset : offset + request.max_results]
                matches: list[SessionContextSearchMatchDTO] = []
                match_json_chars = 0
                budget_truncated = False
                for candidate, match in selected:
                    preview_start = max(0, match.start() - 180)
                    preview_end = min(len(candidate.text), match.end() + 180)
                    preview = candidate.text[preview_start:preview_end]
                    dto = SessionContextSearchMatchDTO(
                        resource_identity=candidate.resource_identity,
                        uri=candidate.uri,
                        scope=candidate.scope,
                        preview=preview,
                        source=candidate.source,
                        revision=candidate.revision,
                        record_index=candidate.record_index,
                        match_start=match.start(),
                        match_end=match.end(),
                    )
                    serialized_match = dto.model_dump_json()
                    candidate_match_count = len(matches) + 1
                    empty_candidate = self._build_search_result(
                        request=request,
                        revision=revision,
                        query_hash=query_hash,
                        matches=[],
                        returned_match_count=candidate_match_count,
                        offset=offset,
                        total_matches=len(found),
                        budget_truncated=budget_truncated,
                    )
                    candidate_returned_chars = exact_json_result_chars(
                        serialized_chars=(
                            empty_candidate.returned_chars + match_json_chars + len(serialized_match) + len(matches)
                        ),
                        reported_chars=empty_candidate.returned_chars,
                    )
                    if candidate_returned_chars <= request.max_chars:
                        matches.append(dto)
                        match_json_chars += len(serialized_match)
                        continue
                    if matches:
                        budget_truncated = True
                        break
                    clipped = self._largest_fitting_search_match(
                        request=request,
                        revision=revision,
                        query_hash=query_hash,
                        match=dto,
                        offset=offset,
                        total_matches=len(found),
                    )
                    if clipped is None:
                        raise SessionContextSearchBudgetError("max_chars 太小，无法返回包含资源身份的最小搜索结果")
                    matches.append(clipped)
                    budget_truncated = True
                result = self._build_search_result(
                    request=request,
                    revision=revision,
                    query_hash=query_hash,
                    matches=matches,
                    returned_match_count=len(matches),
                    offset=offset,
                    total_matches=len(found),
                    budget_truncated=budget_truncated,
                )
                if result.returned_chars > request.max_chars:
                    raise RuntimeError("上下文搜索器生成了超过 max_chars 的响应")
                budget.check()
                return result
        except TimeoutError as error:
            raise TimeoutError("查询超过本次总执行期限，请重新查询") from error

    @classmethod

    def _largest_fitting_search_match(
        cls,
        *,
        request: SessionContextSearchRequest,
        revision: str,
        query_hash: str,
        match: SessionContextSearchMatchDTO,
        offset: int,
        total_matches: int,
    ) -> SessionContextSearchMatchDTO | None:
        low = 0
        high = min(len(match.preview), request.max_chars)
        best: SessionContextSearchMatchDTO | None = None
        while low <= high:
            length = (low + high) // 2
            clipped = match.model_copy(update={"preview": match.preview[:length]})
            result = cls._build_search_result(
                request=request,
                revision=revision,
                query_hash=query_hash,
                matches=[clipped],
                returned_match_count=1,
                offset=offset,
                total_matches=total_matches,
                budget_truncated=True,
            )
            if result.returned_chars <= request.max_chars:
                best = clipped
                low = length + 1
            else:
                high = length - 1
        return best

    @staticmethod
    def _build_search_result(
        *,
        request: SessionContextSearchRequest,
        revision: str,
        query_hash: str,
        matches: list[SessionContextSearchMatchDTO],
        returned_match_count: int,
        offset: int,
        total_matches: int,
        budget_truncated: bool,
    ) -> SessionContextSearchResultDTO:
        has_more = offset + returned_match_count < total_matches
        next_cursor = None
        if has_more:
            next_cursor = encode_session_context_cursor(
                resource_identity=request.resource_identity,
                uri=request.uri,
                scope=request.scope,
                revision=revision,
                operation=f"search:{query_hash}",
                offset=offset + returned_match_count,
            )
        result = SessionContextSearchResultDTO(
            resource_identity=request.resource_identity,
            uri=request.uri,
            scope=request.scope,
            query=request.query,
            match_mode=request.match_mode,
            revision=revision,
            truncated=budget_truncated or has_more,
            has_more=has_more,
            next_cursor=next_cursor,
            total_matches=total_matches,
            matches=matches,
        )
        return set_exact_returned_chars(result, operation="search_context")

    async def _overview_items(
        self,
        context_records: _SessionContextRecords,
        request: SessionContextReadRequest,
    ) -> list[SessionContextItemDTO]:
        session = await self._session_lookup.get(context_records.session_id)
        items = [
            SessionContextItemDTO(
                kind="session",
                resource_identity=context_records.resource_identity,
                uri=context_records.uri,
                scope=context_records.scope,
                data=public_session_data(session),
            )
        ]
        user_indexes = [
            index
            for index, record in enumerate(context_records.records)
            if is_effective_user(record)
        ]
        selected_indexes: list[int] = []
        if request.include_initial_goal and user_indexes:
            selected_indexes.append(user_indexes[0])
        if user_indexes:
            recent_start = (
                user_indexes[-request.recent_rounds]
                if len(user_indexes) >= request.recent_rounds
                else user_indexes[0]
            )
            selected_indexes.extend(range(recent_start, len(context_records.records)))

        seen: set[int] = set()
        unique_indexes: list[int] = []
        for index in selected_indexes:
            if index not in seen:
                seen.add(index)
                unique_indexes.append(index)
        record_items = project_record_items(
            resource_identity=context_records.resource_identity,
            uri=context_records.uri,
            scope=context_records.scope,
            records=context_records.records,
            include=set(request.include),
            messages_only=True,
            indexes=unique_indexes,
        )
        items.extend(record_items)
        if self._information_source is not None:
            information = await self._information_source.get_information(
                context_records.session_id
            )
            items.append(
                SessionContextItemDTO(
                    kind="execution",
                    resource_identity=context_records.resource_identity,
                    uri=context_records.uri,
                    scope=context_records.scope,
                    data=information.execution.model_dump(mode="json"),
                )
            )
        return items

    async def _information_item(
        self,
        context_records: _SessionContextRecords,
    ) -> SessionContextItemDTO:
        if self._information_source is None:
            raise RuntimeError(
                "SessionContextQueryService 尚未绑定 information source，无法读取 information view"
            )
        information = await self._information_source.get_information(
            context_records.session_id
        )
        data = information.model_dump(mode="json")
        if context_records.compaction is not None:
            data["compaction"] = context_records.compaction
        return SessionContextItemDTO(
            kind="information",
            resource_identity=context_records.resource_identity,
            uri=context_records.uri,
            scope=context_records.scope,
            data=data,
        )

    async def _freeze_inventory(self, resource: ParsedSessionContextResource) -> SessionContextReadSnapshot:
        sessions = await self._list_sessions(self._workspace_id)
        revision = sessions_revision(sessions)
        items = [
            SessionContextItemDTO(
                kind="session",
                resource_identity=session_resource_identity(
                    session.workspace_id,
                    session.session_id,
                ),
                uri=session_resource_uri(session.workspace_id, session.session_id, gateway_authority=resource.gateway_authority),
                scope="workspace",
                data=public_session_data(session),
            )
            for session in sessions
        ]
        return SessionContextReadSnapshot(revision=revision, items=items)

    async def _search_candidates(
        self,
        resource: ParsedSessionContextResource,
        sources: list[SessionContextSearchSource],
    ) -> tuple[list[_SearchCandidate], str]:
        if not sources:
            raise ValueError("sources 不能为空")
        single_session = resource.kind == "session"
        sessions = (
            [await self._load_session(resource)]
            if single_session
            else await self._list_sessions(self._workspace_id)
        )
        candidates: list[_SearchCandidate] = []
        revisions = [] if single_session else [sessions_revision(sessions)]
        for session in sessions:
            session_resource = resource if single_session else parse_session_context_ref(
                resource_identity=session_resource_identity(session.workspace_id, session.session_id),
                uri=session_resource_uri(
                    session.workspace_id, session.session_id,
                    gateway_authority=resource.gateway_authority,
                ),
                scope="workspace",
            )
            if "session_catalog" in sources:
                text = json.dumps(public_session_data(session), ensure_ascii=False)
                catalog_revision = f"catalog:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"
                revisions.append(catalog_revision)
                candidates.append(
                    _SearchCandidate(
                        resource_identity=session_resource.resource_identity,
                        uri=session_resource.uri,
                        scope=session_resource.scope,
                        source="session_catalog",
                        text=text,
                        revision=catalog_revision,
                    )
                )
            if {"effective_context", "session_information"}.intersection(sources):
                # 消息正文仍需确认物理会话及 main thread；目录搜索只消费 catalog。
                if not single_session:
                    session = await self._load_session(session_resource)
                context_records = await self._load_context_records(session_resource, session)
                revisions.append(context_records.revision)
                await self._append_session_search_candidates(candidates, context_records, sources)
        revision = (
            revisions[0] if single_session and len(revisions) == 1
            else hashlib.sha256("\n".join(revisions).encode("utf-8")).hexdigest()
        )
        return candidates, revision

    async def _append_session_search_candidates(
        self,
        candidates: list[_SearchCandidate],
        context_records: _SessionContextRecords,
        sources: list[SessionContextSearchSource],
    ) -> None:
        if "effective_context" in sources:
            for index, record in enumerate(context_records.records):
                text = visible_text(record)
                summary = tool_summary(record)
                searchable = "\n".join([text, *summary]).strip()
                if searchable:
                    candidates.append(
                        _SearchCandidate(
                            resource_identity=context_records.resource_identity,
                            uri=context_records.uri,
                            scope=context_records.scope,
                            source="effective_context",
                            text=searchable,
                            revision=context_records.revision,
                            record_index=index,
                        )
                    )
        if "session_information" in sources:
            if self._information_source is None:
                raise RuntimeError(
                    "SessionContextQueryService 尚未绑定 information source，"
                    "无法搜索 session_information"
                )
            information = await self._information_source.get_information(
                context_records.session_id
            )
            candidates.append(
                _SearchCandidate(
                    resource_identity=context_records.resource_identity,
                    uri=context_records.uri,
                    scope=context_records.scope,
                    source="session_information",
                    text=information.model_dump_json(),
                    revision=context_records.revision,
                )
            )

    async def _load_context_records(
        self,
        resource: ParsedSessionContextResource,
        session: SessionDTO,
    ) -> _SessionContextRecords:
        if resource.session_id is None:
            raise ValueError(f"URI 不是单个 session 资源: {resource.uri}")
        if session.thread_id is None:
            raise RuntimeError(
                "SessionDTO 缺少权威 main thread_id: "
                f"session_id={session.session_id}"
            )
        state = await self._message_source.get_agent_context_state(
            session.session_id,
            session.thread_id,
        )
        revision = await run_sync_shielded(context_revision, state)
        compaction = None
        if self._compaction_source is not None:
            compaction = await run_sync_shielded(self._compaction_source, MutationIntentOwner(session.session_id, session.thread_id))
            compaction = {**compaction, "session_id": session.session_id, "thread_id": session.thread_id}
            revision = "content:" + hashlib.sha256(json.dumps(
                {"context_revision": revision, "compaction": compaction}, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
        return _SessionContextRecords(
            resource_identity=resource.resource_identity,
            uri=resource.uri,
            scope=resource.scope,
            session_id=resource.session_id,
            revision=revision,
            records=state["records"],
            raw_message_count=state["raw_message_count"],
            compacted=state["compacted"],
            compaction_cutoff=state["compaction_cutoff"],
            compaction=compaction,
        )

    def _require_workspace_resource(
        self,
        resource: ParsedSessionContextResource,
    ) -> None:
        if (resource.gateway_authority is not None and resource.gateway_authority != get_current_gateway_id()) or resource.scope != "workspace" or resource.scope_id != self._workspace_id:
            raise ResourceUriResolveError(
                "scope_mismatch",
                "session context URI 未绑定当前后端工作区: "
                f"scope={resource.scope!r} scope_id={resource.scope_id!r}",
            )
        if resource.kind == "workspace_sessions":
            expected_identity = workspace_session_inventory_identity(self._workspace_id)
        elif resource.kind == "session" and resource.session_id is not None:
            expected_identity = session_resource_identity(
                self._workspace_id,
                resource.session_id,
            )
        else:
            raise ResourceUriResolveError(
                "unsupported_view",
                f"session context 不支持该 URI resource kind: {resource.uri!r}",
            )
        if resource.resource_identity != expected_identity:
            raise ValueError(
                "resource_identity 与真实 Workspace 身份和 URI 路径不一致"
            )

    async def _load_session(
        self,
        resource: ParsedSessionContextResource,
    ) -> SessionDTO:
        if resource.session_id is None:
            raise ValueError(f"URI 不是单个 session 资源: {resource.uri}")
        session = await self._session_lookup.get(resource.session_id)
        if session.workspace_id != self._workspace_id:
            raise ValueError(
                "source-mismatch: session DTO 不属于当前 backend_workspace_id: "
                f"session_id={session.session_id} workspace_id={session.workspace_id}"
            )
        if session.workspace_id != resource.scope_id:
            raise ValueError(
                "source-mismatch: URI scope_id 与 SessionDTO.workspace_id 不一致: "
                f"uri_scope_id={resource.scope_id} session_workspace_id={session.workspace_id}"
            )
        expected_identity = session_resource_identity(
            session.workspace_id,
            session.session_id,
        )
        if resource.resource_identity != expected_identity:
            raise ValueError(
                "resource_identity 与 SessionDTO 所属工作区和 session_id 不一致"
            )
        return session

    @staticmethod
    def _compile_search_expression(
        request: SessionContextSearchRequest,
    ) -> regex.Pattern[str]:
        pattern = (
            regex.escape(request.query)
            if request.match_mode == "literal"
            else request.query
        )
        flags = regex.VERSION0 | (0 if request.case_sensitive else regex.IGNORECASE)
        try:
            return regex.compile(pattern, flags)
        except regex.error as error:
            raise SessionContextSearchPatternError(f"query 不是有效正则表达式: {error}") from error

    @staticmethod
    def _match_search_candidates(
        candidates: list[_SearchCandidate],
        expression: regex.Pattern[str],
        budget: NameSearchBudget,
    ) -> list[tuple[_SearchCandidate, regex.Match[str]]]:
        found: list[tuple[_SearchCandidate, regex.Match[str]]] = []
        for candidate in candidates:
            match = expression.search(candidate.text, timeout=budget.remaining())
            if match is not None:
                found.append((candidate, match))
        return found

    async def _list_sessions(self, workspace_id: str | None) -> list[SessionDTO]:
        result = await self._session_lookup.list(
            workspace_id=workspace_id,
            limit=100_000,
        )
        return result.items
