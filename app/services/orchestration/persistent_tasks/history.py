"""由原任务 worker 逐页推进历史取材，正文仍归历史和派生请求 owner。"""

from collections.abc import Awaitable, Callable

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.core.phase_observer import observe_phase
from app.core.resource_uri import parse_session_thread_uri
from app.domain.itemized.derived_execution import BoundedDerivedText, DerivedTextField
from app.domain.itemized.hashing import sha256_jcs
from app.schemas.internal_v2.history_evidence import (
    HistoryEvidenceRequest,
    HistorySourceDirectoryRequest,
)
from app.schemas.internal_v2.persistent_task import (
    PersistentTaskRunDTO,
    TaskDecisionDTO,
    TaskHistoryScopeDTO,
)
from app.services.infrastructure.agent_memory.store import HistoryMemory, MemorySource
from app.services.infrastructure.gateway_session_context_client import (
    GatewaySessionContextClient,
)
from app.services.infrastructure.persistent_tasks.history import HistorySourcePosition
from app.services.infrastructure.persistent_tasks.store import PersistentTaskStore
from app.services.orchestration.persistent_tasks.conditions import TaskCheckError


class HistoryBatchResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    batch_key: str
    # null 表示本页没有新材料，保留此前该来源的结果。
    summary: str | None = Field(min_length=1, max_length=4096)


def _source_lost(error: WorkspaceSessionContextAccessError) -> bool:
    return error.status_code in {401, 403, 404, 409, 410}


def history_memory_entries(
    scope: TaskHistoryScopeDTO, sources: list[HistorySourcePosition],
) -> tuple[HistoryMemory, ...]:
    entries = []
    for source in sources:
        if source.invalidated or source.summary is None:
            continue
        target = scope.targets[source.target_index]
        resource, session, thread = parse_session_thread_uri(source.thread_uri)
        if (resource.gateway_authority, resource.scope_id) != (target.gateway_id, target.workspace_id):
            raise TaskCheckError("历史记忆的实际来源与任务选定目标不一致")
        if source.boundary is None or thread is None:
            raise TaskCheckError("历史记忆缺少精确冻结来源")
        entries.append(HistoryMemory(
            MemorySource(target.gateway_id, target.workspace_id, session, thread),
            target.connection_id, source.boundary, source.summary,
        ))
    return tuple(entries)


async def lost_history_sources(
    transport: GatewaySessionContextClient, scope: TaskHistoryScopeDTO, sources: list[HistorySourcePosition],
) -> list[tuple[HistorySourcePosition, str]]:
    lost = []
    for source in sources:
        if source.boundary is None or source.invalidated:
            continue
        try:
            target = scope.targets[source.target_index]
            await transport.validate_history_evidence_boundary(source.thread_uri, source.boundary, target.connection_id)
        except WorkspaceSessionContextAccessError as error:
            if not _source_lost(error):
                raise
            lost.append((source, str(error)))
    return lost


async def check_history(
    store: PersistentTaskStore, transport: GatewaySessionContextClient, run: PersistentTaskRunDTO,
    scope: TaskHistoryScopeDTO,
    evaluate: Callable[[str, str | None, BoundedDerivedText], Awaitable[str | None]],
    *, memory_output: bool = False,
) -> TaskDecisionDTO | None:
    start, end = store.history_window(run, scope)
    directory = store.history_directory_pending(run.run_id)
    if directory is not None:
        target = scope.targets[directory.target_index]
        try:
            page = await transport.list_history_sources(
                target.gateway_id, target.workspace_id, HistorySourceDirectoryRequest(cursor=directory.cursor), target.connection_id,
            )
        except WorkspaceSessionContextAccessError as error:
            if not _source_lost(error):
                raise
            store.accept_history_directory(run, directory, gap=str(error))
        else:
            store.accept_history_directory(run, directory, page=page)
        return None

    source = store.history_source_pending(run.run_id)
    if source is not None:
        target = scope.targets[source.target_index]
        try:
            page = await transport.read_history_evidence(source.thread_uri, HistoryEvidenceRequest(
                mode="time_range", start=start, end=end, cursor=source.cursor or source.boundary,
                include_tool_results=scope.include_tool_results,
            ), target.connection_id)
            if page.boundary is None or (source.boundary is not None and page.boundary != source.boundary):
                raise TaskCheckError("原历史 owner 未返回同一冻结边界")
            if page.next_cursor is not None and page.next_cursor == source.cursor:
                raise TaskCheckError("原历史 owner 未推进续点")
            batch_key = sha256_jcs({"source": source.thread_uri, "boundary": page.boundary,
                                    "input": page.input_id, "cursor": source.cursor}) if page.items else None
            if source.batch_key is not None and source.batch_key != batch_key:
                raise TaskCheckError("完整历史任务重读的批次身份已变化")
            if source.boundary is None or source.batch_key != batch_key:
                store.freeze_history_page(run, source, page.boundary, batch_key)

            summary = source.summary
            if batch_key is not None:
                # 保留原 Item 的正文；不复用日常提取会截断文本的投影。
                evidence = BoundedDerivedText(fields=tuple(
                    DerivedTextField(name=f"{index}:{item.role}:{item.created_at.isoformat()}", item_id=item.item_id, text=item.text)
                    for index, item in enumerate(page.items)
                ))
                try:
                    model_output = await evaluate(batch_key, summary, evidence)
                except TaskCheckError:
                    # 派发前核验也可能发现来源刚失效。先向原 owner 核实，
                    # 只结算这一来源的缺口；有效来源仍保留实际模型故障。
                    await transport.validate_history_evidence_boundary(source.thread_uri, page.boundary, target.connection_id)
                    raise
                if model_output is None:
                    return None
                await transport.validate_history_evidence_boundary(source.thread_uri, page.boundary, target.connection_id)
                try:
                    result = HistoryBatchResult.model_validate_json(model_output)
                except ValidationError as error:
                    raise TaskCheckError("模型未返回有效的完整历史批次结果") from error
                if result.batch_key != batch_key or (result.summary is not None and not result.summary.strip()):
                    raise TaskCheckError("模型返回的历史批次身份或摘要无效")
                if result.summary is not None:
                    if memory_output and len(result.summary.strip().encode()) > 2048:
                        raise TaskCheckError("长期记忆的单条派生正文超过 2048 UTF-8 字节")
                    summary = result.summary

            gaps = []
            if page.oversized_item_ids:
                gaps.append("部分原项超出取材预算")
            if page.incomplete_summary_ids or page.compaction_coverage_limited:
                gaps.append("部分压缩前原文不可核实")
            gap = "\n".join(dict.fromkeys([*(source.gap or "").splitlines(), *gaps])) or None
            store.accept_history_page(run, source, page, batch_key=batch_key, summary=summary, gap=gap)
            if batch_key is not None:
                await observe_phase(run.run_id, "task.history.page_accepted", details={
                    "task_id": run.task_id, "thread_uri": source.thread_uri, "batch_key": batch_key,
                })
        except WorkspaceSessionContextAccessError as error:
            if not _source_lost(error):
                raise
            store.invalidate_history_source(run, source, str(error))
        return None

    sources = store.history_sources(run.run_id)
    lost = await lost_history_sources(transport, scope, sources)
    if lost:
        for source, reason in lost:
            store.invalidate_history_source(run, source, reason)
        return None
    directory_gaps = store.history_directory_gaps(run.run_id)
    complete = not directory_gaps and all(source.gap is None for source in sources)
    return TaskDecisionDTO(
        decision="proceed", reason="完整历史范围已处理" if complete else "已处理可用历史，存在未覆盖范围",
        result={"history": {
            "start": start.isoformat(), "end": end.isoformat(), "include_tool_results": scope.include_tool_results,
            "complete": complete,
            "directories_not_covered": [
                {"target": scope.targets[entry.target_index].model_dump(mode="json"), "reason": entry.gap}
                for entry in directory_gaps
            ],
            "sources": [{"thread_uri": source.thread_uri, "boundary": source.boundary,
                         "accepted_pages": source.accepted_pages, "summary": source.summary, "gap": source.gap}
                        for source in sources],
        }},
    )
