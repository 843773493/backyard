"""Agent 执行的消息事件发布与 canonical item sink 绑定。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, cast

from app.abstractions.turn_terminal_status import (
    ToolResultCompletion,
    TurnTerminalStatusWriter,
)
from app.agents.extension_dispatch_batch import current_extension_dispatch_batch
from app.core.execution_admission_context import require_current_execution_admission
from app.core.phase_observer import observe_phase
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    current_execution_writes,
)
from app.services.infrastructure.rollout_context.execution.item_commits import (
    PrecedingWrites,
    TranscriptCommit,
    declared_tool_name,
    freeze_tool_result,
)
from app.services.orchestration.event_stream.contracts import CanonicalItemObserverError


class ExecutionEventPublisher:
    """为一次执行固定 job/agent 身份，防止事件串流。"""

    def __init__(self, bus: Any, *, job_id: str, agent_id: str) -> None:
        self._bus = bus
        self._job_id = job_id
        self._agent_id = agent_id

    async def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        await self._bus.publish(
            job_id=self._job_id,
            event_type=event_type,
            payload=payload,
            agent_id=self._agent_id,
        )


class CanonicalItemSink:
    """把实时 canonical item draft 交给 Saver-owned v2 append API。"""

    def __init__(
        self,
        checkpointer: object,
        *,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        committed_item_observer: Callable[[str, str, Sequence[CanonicalItemRecord]], None] | None = None,
        on_history_changed: Callable[[TranscriptCommit | None], None] | None = None,
        on_items_committed: Callable[[dict[str, tuple[str, dict[str, object]]], TranscriptCommit | None], None] | None = None,
    ) -> None:
        append_items = getattr(checkpointer, "append_items", None)
        if not callable(append_items):
            raise TypeError("canonical item sink 必须绑定 Saver append_items 端口")
        self._append_items = append_items
        complete_tool = getattr(checkpointer, "commit_tool_result", None)
        if not callable(complete_tool):
            raise TypeError("canonical item sink 必须绑定 Saver commit_tool_result 端口")
        self._complete_tool = cast(TurnTerminalStatusWriter, checkpointer).commit_tool_result
        self._session_id = session_id
        self._thread_id = thread_id
        self._checkpoint_ns = checkpoint_ns
        self._committed_item_observer = committed_item_observer
        self._on_history_changed = on_history_changed
        self._on_items_committed = on_items_committed

    async def append(
        self, items: Sequence[object], *, context_selected: bool = True, blocks: Sequence[tuple[str, str, int, str]] = (),
    ) -> None:
        typed_items = tuple(
            item for item in items if isinstance(item, CanonicalItemRecord)
        )
        if len(typed_items) != len(items):
            raise TypeError("canonical item sink 收到非法 item")
        for item in typed_items:
            if item.semantic_kind == "tool_result" and item.tool_call_id is not None:
                await observe_phase(item.tool_call_id, "canonical.tool_result.before_commit")

        await self._submit(typed_items, context_selected=context_selected, blocks=blocks)

    async def _submit(
        self, items: tuple[CanonicalItemRecord, ...], *, context_selected: bool,
        blocks: Sequence[tuple[str, str, int, str]] = (),
    ) -> tuple[CanonicalItemRecord, ...]:
        batch = current_extension_dispatch_batch.get()
        queue = current_execution_writes()

        transcript = TranscriptCommit() if self._on_items_committed or self._on_history_changed else None

        def accept() -> None:
            nonlocal items
            if queue is not None:
                items = queue.selection.append(items, context_selected=context_selected)

        def commit(*, preceding_writes: PrecedingWrites | None = None) -> None:
            self._append_items(
                self._session_id, items, thread_id=self._thread_id,
                checkpoint_ns=self._checkpoint_ns, context_selected=context_selected, transcript=transcript,
                preceding_writes=preceding_writes,
            )
            self._observe_committed(items)

        def published() -> None:
            if batch is not None:
                batch.acknowledge(items)
            if items and self._on_history_changed is not None:
                self._on_history_changed(transcript)
            if self._on_items_committed is not None:
                self._on_items_committed(TranscriptCommit.anchor_candidates(items, blocks), transcript)

        if queue is None:
            await run_sync_shielded(commit)
            published()
        else:
            if queue.owner != (self._session_id, self._thread_id) or self._checkpoint_ns:
                raise RuntimeError("活动写入与当前消息所属 Thread 不一致")
            await queue.submit(commit, retained=items, accepts_preceding_writes=True, on_accepted=accept, on_committed=published)
        return items

    async def complete_tool_result(self, completion: ToolResultCompletion) -> CanonicalItemRecord:
        """实时完成只提交原 admission 的通知；payload 创建权归 Saver。"""
        admission = require_current_execution_admission(langgraph_thread_id=self._thread_id)
        if (admission.session_id, admission.thread_id) != (self._session_id, self._thread_id):
            raise RuntimeError("工具终态 sink 与原 admission owner 不一致")
        await observe_phase(completion.tool_call_id, "canonical.tool_result.before_commit")

        queue = current_execution_writes()
        if queue is not None:
            declarations = queue.selection.tool_declarations(completion.model_call_id)
            if declarations and completion.tool_outcome != "unknown" and completion.program_calls is None:
                name = declared_tool_name(admission, completion.model_call_id, completion.tool_call_id, declarations)
                existing = queue.selection.known_items_by_id.get(completion.item_id)
                frozen = freeze_tool_result(
                    admission, completion, name, created_at=existing.created_at if existing else None,
                )
                return (await self._submit((frozen,), context_selected=True))[0]
            # 编排明细由原写锁内的制品 owner 发布。冷恢复及未知终态也须核对已提交结果。
            await queue.flush()

        def commit() -> CanonicalItemRecord:
            item = self._complete_tool(
                session_id=self._session_id, thread_id=self._thread_id,
                job_id=admission.job_id, completion=completion, checkpoint_ns=self._checkpoint_ns,
                # 未知结果是收尾观察；工具可能已经先于事件消费者提交真实结果。
                recovery="observation" if completion.tool_outcome == "unknown" else None,
            )
            if item is None:
                raise RuntimeError("实时工具终态提交缺少原 attempt 的结果")
            self._observe_committed((item,))
            return item

        item = await run_sync_shielded(commit)
        if batch := current_extension_dispatch_batch.get():
            batch.acknowledge((item,))
        if self._on_items_committed is not None:
            self._on_items_committed(TranscriptCommit.anchor_candidates((item,)), None)
        if self._on_history_changed is not None:
            self._on_history_changed(None)
        return item

    def _observe_committed(self, items: Sequence[CanonicalItemRecord]) -> None:
        # TODO(5.4)：MCP 确认仍持目录 publication 锁，其它同步入口及关闭总期限另行收口。
        if self._committed_item_observer is not None:
            try:
                self._committed_item_observer(self._session_id, self._thread_id, items)
            except Exception as error:
                raise CanonicalItemObserverError(
                    error, committed_item_ids=tuple(item.item_id for item in items),
                ) from error


__all__ = ["CanonicalItemSink", "ExecutionEventPublisher"]
