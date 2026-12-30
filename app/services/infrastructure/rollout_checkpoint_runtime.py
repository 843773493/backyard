"""工作区级 rollout/checkpoint 组件组装。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from app.abstractions.background_task_registry import BackgroundTaskRegistryProtocol
from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.path_utils import get_session_path_resolver
from app.core.session_lifecycle_gate import SessionLifecycleGate
from app.core.shielded_cleanup import run_sync_shielded
from app.services.infrastructure.attachment_blob_catalog.store import (
    AttachmentBlobStore,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.reader import (
    RolloutContextReader,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.checkpoint.writer import (
    RolloutAppendWriter,
)
from app.services.infrastructure.rollout_context.operations.history_schedule import (
    HISTORY_PRUNE_BATCH,
    HISTORY_PRUNE_INTERVAL,
    HistoryPruneDue,
    RolloutHistorySchedule,
    history_schedule_path,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.activation_context import (
    FrozenResourceContextFamily,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    ContextPlanDetailStore,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
)
from app.services.infrastructure.rollout_context.store import RolloutContextStore
from app.services.infrastructure.rollout_history.reader import RolloutHistoryReader
from app.services.infrastructure.tool_output_store import ToolOutputStore

if TYPE_CHECKING:
    from app.services.infrastructure.agent_memory.view import CombinedMemoryView
    from app.services.infrastructure.resource_platform.sources.user_data_observation import (
        UserInstructions,
    )


class RolloutCheckpointRuntime:
    """为一个工作区后端组装并持有唯一的 rollout 组件集合。

    工作区清理调度库只保留一个空闲连接，随工作区关闭。各 Thread 的连接
    和读快照分别由其运行时和实际读取操作持有。
    """

    def __init__(
        self,
        sessions_dir: str | Path,
        *,
        serde: JsonPlusSerializer | None = None,
        attachment_store: AttachmentBlobStore | None = None,
        tool_outputs: ToolOutputStore | None = None,
        frozen_context_sources: tuple[FrozenResourceContextFamily, ...] = (),
        read_memory_view: Callable[[], CombinedMemoryView] | None = None,
        read_user_instructions: Callable[[], UserInstructions | None] | None = None,
    ) -> None:
        self.sessions_dir = Path(sessions_dir).resolve()
        self._path_resolver = get_session_path_resolver(self.sessions_dir)
        self._lifecycle_gate = SessionLifecycleGate(self.sessions_dir)
        self._history_schedule = RolloutHistorySchedule(history_schedule_path(self.sessions_dir))
        self.serde = serde or JsonPlusSerializer()
        self.storage = RolloutContextStore(
            self.sessions_dir,
            serde=self.serde,
            message_codec=LangChainMessageCodec(),
            register_history_prune=self._history_schedule.register,
            attachment_ref_projector=attachment_store.project_attachment if attachment_store is not None else None,
        )
        self.append_writer = RolloutAppendWriter(
            self.sessions_dir,
            storage=self.storage,
        )
        self.context_reader = RolloutContextReader(self.storage)
        self.history_reader = RolloutHistoryReader(self.context_reader, tool_outputs=tool_outputs)
        self.context_plan_detail_store = ContextPlanDetailStore(
            self.sessions_dir,
        )
        self.saver = RolloutCheckpointSaver(
            self.sessions_dir,
            serde=self.serde,
            storage=self.storage,
            writer=self.append_writer,
            context_reader=self.context_reader,
            history_reader=self.history_reader,
            detail_store=self.context_plan_detail_store,
            attachment_store=attachment_store,
            frozen_context_sources=frozen_context_sources,
            read_memory_view=read_memory_view,
            read_user_instructions=read_user_instructions,
        )

    def close(self) -> None:
        self._history_schedule.close()

    async def drain_deleted_session(self, session_id: str) -> None:
        await run_sync_shielded(self._history_schedule.forget_session, session_id)

    async def prune_rollout_history_storage(self, *, background_tasks: BackgroundTaskRegistryProtocol) -> int:
        """尝试一批到期 Thread，单条故障不会妨碍其他候选。"""
        now = datetime.now(UTC)
        failures: list[Exception] = []
        try:
            await self._bootstrap_history_prune(now)
        except Exception as error:  # noqa: BLE001 - 补登记故障进入相同维护错误回执。
            failures.append(error)
        removed = 0
        for item in await run_sync_shielded(self._history_schedule.claim_due, now):
            try:
                async with self._lifecycle_gate.shared(item.session_id, wait=False) as guard:
                    if guard.acquired:
                        count, next_due = await run_sync_shielded(self._prune_thread, item, now, background_tasks)
                        removed += count
                    else:
                        next_due = now + HISTORY_PRUNE_INTERVAL
            except Exception as error:  # noqa: BLE001 - 保留此待办并继续结算同批其他 Thread。
                error.add_note(f"rollout 磁盘清理: session_id={item.session_id}, thread_id={item.thread_id}")
                failures.append(error)
                next_due = datetime.now(UTC) + HISTORY_PRUNE_INTERVAL
            await run_sync_shielded(self._history_schedule.settle, item, next_due=next_due)
        if failures:
            raise ExceptionGroup("rollout 磁盘清理存在未结算项", failures)
        return removed

    async def _bootstrap_history_prune(self, now: datetime) -> None:
        position = await run_sync_shielded(self._history_schedule.bootstrap_position)
        if position is None:
            return
        session_id, after_thread = position
        nodes = await run_sync_shielded(self._path_resolver.maintenance_node_range, after=session_id, limit=HISTORY_PRUNE_BATCH)
        remaining = HISTORY_PRUNE_BATCH
        owners: list[tuple[str, str]] = []
        for current, active in ([(session_id, True)] if after_thread else []) + nodes:
            threads: tuple[tuple[str, bool], ...] = ()
            if active:
                try:
                    async with self._lifecycle_gate.shared(current, wait=False) as guard:
                        page = None
                        if guard.acquired:
                            page = await run_sync_shielded(
                                self._bootstrap_thread_page, current, after_thread if current == session_id else "", remaining,
                            )
                except Exception as error:
                    # 控制库故障后，从最后一个已核实的目录位置重试。
                    error.add_note(f"rollout 清理补登记: session_id={current}")
                    await run_sync_shielded(self._history_schedule.bootstrap_page, position, owners, now=now)
                    raise
                if page is None:
                    await run_sync_shielded(self._history_schedule.bootstrap_page, position, owners, now=now)
                    return
                threads, eligible = page
                owners.extend(eligible)
            remaining -= len(threads)
            if not remaining:
                await run_sync_shielded(self._history_schedule.bootstrap_page, (current, threads[-1][0]), owners, now=now)
                return
            position = (current, "")
        await run_sync_shielded(
            self._history_schedule.bootstrap_page,
            position if len(nodes) == HISTORY_PRUNE_BATCH else None, owners, now=now,
        )

    def _bootstrap_thread_page(
        self, session_id: str, after: str, limit: int,
    ) -> tuple[tuple[tuple[str, bool], ...], list[tuple[str, str]]]:
        try:
            node = self._path_resolver.get_node(session_id)
        except KeyError:
            return (), []
        if node.state != "active":
            return (), []
        threads = self.storage.checkpoints.maintenance_thread_range(session_id, after=after, limit=limit)
        eligible: list[tuple[str, str]] = []
        for thread_id, active in threads:
            if not active:
                continue
            try:
                self.storage.storage.read_lock(session_id, thread_id)
            except RolloutNotMaterializedError:
                continue
            except RuntimeError:
                # 留给原维护入口核实并报告不完整的历史；同批正常项仍可登记。
                pass
            eligible.append((session_id, thread_id))
        return threads, eligible

    def _prune_thread(
        self, item: HistoryPruneDue, now: datetime, background_tasks: BackgroundTaskRegistryProtocol,
    ) -> tuple[int, datetime | None]:
        session_id, thread_id = item.session_id, item.thread_id
        with self._path_resolver.thread_resolution_scope():
            try:
                node = self._path_resolver.get_node(session_id)
                if node.state != "active":
                    return 0, None
                collected, pending = self.storage.pruning.collect_output_publications(self._history_schedule, item, released=True)
                if collected or pending:
                    return collected, now + HISTORY_PRUNE_INTERVAL if pending else None
                self._path_resolver.resolve_readable_thread_node(session_id, thread_id)
            except KeyError:
                return 0, None
            except SessionArchiveConflictError as error:
                if error.code == "thread_deleted":
                    return 0, None
                raise

            if self.storage.storage.thread_rollout_upgrade_pending(session_id, thread_id):
                return 0, None
            tasks = [task.task_id for task in background_tasks.list_handles(session_id) if task.thread_id == thread_id]
            removed, waiting_for_compaction = self.storage.compactions.retire_settled(session_id, thread_id, active_task_ids=tasks)
            collected, pending = self.storage.pruning.collect_output_publications(self._history_schedule, item, released=False)
            removed += collected
            removed += self.storage.checkpoints.retire_settled_checkpoint_runtime(session_id, thread_id)
            removed += self.saver.retire_settled_request_replays(session_id, thread_id, now=now)
            removed += self.saver.retire_settled_resource_activations(session_id, thread_id)
            removed += len(self.saver.gc_context_plan_details(
                session_id, thread_id, expired_before=now, checkpoint_ns=None,
            ))
            more_pages = self.storage.pruning.reclaim_free_pages(session_id, thread_id)
            expiry = self.storage.assemblies.next_context_detail_expiration(session_id, thread_id, after=now)
            if removed or more_pages or waiting_for_compaction or pending:
                retry_at = now + HISTORY_PRUNE_INTERVAL
                return removed, min(expiry, retry_at) if expiry is not None else retry_at
            return removed, expiry


__all__ = ["RolloutCheckpointRuntime"]
