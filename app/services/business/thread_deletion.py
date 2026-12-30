"""子 Thread 目录删除及原 owner 的精确收尾。"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from typing import TYPE_CHECKING

from backyard_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.exceptions import NotFoundError
from app.core.filesystem import fsync_directory
from app.core.key_lock_pool import KeyLockPool
from app.core.session_control_thread_catalog.deletion import (
    DeleteIdentity,
    ThreadDeleteIntent,
    ThreadDeleteReceipt,
    committed_delete,
    delete_receipt,
    pending_deletions,
    plan_thread_delete,
    read_thread_delete_scope,
    record_cleanup,
    record_resources_drained,
    register_thread_delete,
)
from app.core.session_lifecycle_gate import (
    SessionDeletionPendingError,
    SessionLifecycleGate,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.session import ThreadDeleteRequest, ThreadDeleteResultDTO
from app.schemas.internal_v2.session_navigation.operations import (
    NavigationMutationReceiptDTO,
)
from app.services.mapping.thread_deletion import thread_delete_result

if TYPE_CHECKING:
    from app.core.session_catalog_resolver import SessionCatalogPathResolver
    from app.core.session_control_store import SessionControlStore
    from app.services.orchestration.thread_recovery import ThreadRecovery

logger = logging.getLogger(__name__)


class ThreadDeletionService:
    def __init__(
        self, resolver: SessionCatalogPathResolver,
        open_control: Callable[[str, bool], AbstractContextManager[SessionControlStore]],
        cleanup: Callable[[str, str], Awaitable[None]],
        queue_revision: Callable[[str, str], int],
        covering_delete: Callable[[str], NavigationMutationReceiptDTO | None],
        thread_recovery: ThreadRecovery | None = None,
    ) -> None:
        self._recovery = thread_recovery
        self._resolver = resolver
        self._admit_delete = resolver.directory_write_admission
        self._open_control = open_control
        self._cleanup = cleanup
        self._commit_listeners: list[Callable[[str], None]] = []
        self._queue_revision = queue_revision
        self._covering_delete = covering_delete
        self._scope = LifetimeScope(f"thread-deletion:{resolver.workspace_id}")
        self._running: set[tuple[str, DeleteIdentity]] = set()
        self._locks = KeyLockPool()
        self._gate = SessionLifecycleGate(resolver.sessions_root)

    def register_commit_listener(self, listener: Callable[[str], None]) -> Callable[[], None]:
        self._commit_listeners.append(listener)
        return lambda: self._commit_listeners.remove(listener)

    def committed_operations(self, session_id: str, thread_ids: tuple[str, ...]) -> dict[str, str]:
        """按精确目标读取已提交的删除操作，物理收尾不影响结果。"""
        with self._open_control(session_id, True) as control:
            return {
                thread_id: row.operation_id for thread_id in thread_ids
                if (row := committed_delete(control, thread_id)) is not None
            }

    async def delete(
        self, session_id: str, thread_id: str, request: ThreadDeleteRequest, *, gateway_id: str, actor: str,
    ) -> ThreadDeleteResultDTO:
        identity = (gateway_id, actor, request.operation_id)

        result: ThreadDeleteResultDTO

        async def admit() -> None:
            nonlocal result
            async with self._admit_delete(session_id):
                with self._recovery.writing(session_id, thread_id) if self._recovery is not None else nullcontext():
                    result = await run_sync_shielded(self._register, session_id, thread_id, identity, request)
                if result.state == "deleting":
                    self._schedule(session_id, result.thread_id, identity)
                    for listener in self._commit_listeners:
                        listener(session_id)

        await run_cleanup_shielded(admit, propagate_cancel=True)
        return result

    def _find_receipt(self, session_id: str, identity: DeleteIdentity) -> ThreadDeleteReceipt | None:
        try:
            with self._open_control(session_id, True) as control:
                return delete_receipt(control, identity)
        except (KeyError, NotFoundError):
            return None

    async def read(self, session_id: str, thread_id: str, identity: DeleteIdentity) -> ThreadDeleteResultDTO | None:
        async with self._admit_delete(session_id):
            return await run_sync_shielded(self._replay, session_id, thread_id, identity)

    def _replay(
        self, session_id: str, thread_id: str, identity: DeleteIdentity, request: ThreadDeleteRequest | None = None,
    ) -> ThreadDeleteResultDTO | None:
        previous = self._find_receipt(session_id, identity)
        child = self._match_receipt(session_id, thread_id, previous, request) if previous is not None else None
        if child is not None and child.state == "rejected":
            return child
        try:
            self._resolver.require_active_session(session_id)
        except (SessionDeletionPendingError, NotFoundError):
            pass
        else:
            return child
        parent = self._covering_delete(session_id)
        if parent is None:
            return child
        return ThreadDeleteResultDTO(
            session_id=session_id, thread_id=thread_id, operation_id=identity[2],
            state="parent_deletion", receipt_revision=child.receipt_revision if child is not None else 0,
            parent_operation_id=parent.operation_id, parent_settlement=parent.settlement,
            parent_receipt_revision=parent.receipt_revision,
            error_code=parent.error_code, error_detail=parent.error_detail,
        )

    @staticmethod
    def _match_receipt(
        session_id: str, thread_id: str, row: ThreadDeleteReceipt, request: ThreadDeleteRequest | None,
    ) -> ThreadDeleteResultDTO:
        if row.thread_id != thread_id or (request is not None and (
            row.expected_session_revision, row.expected_thread_revision, row.preview_operation_id,
        ) != (request.expected_session_node_revision, request.expected_thread_catalog_revision, request.preview_operation_id)):
            raise SessionArchiveConflictError("operation_conflict", session_id, thread_id, "同一删除操作的输入已变化")
        return thread_delete_result(session_id, row, impact_tree=row.impact_tree)

    def _register(self, session_id: str, thread_id: str, identity: DeleteIdentity,
                  request: ThreadDeleteRequest) -> ThreadDeleteResultDTO:
        resolver = self._resolver
        try:
            self._resolver.require_active_session(session_id)
        except (SessionDeletionPendingError, NotFoundError):
            previous = self._replay(session_id, thread_id, identity, request)
            if previous is None:
                raise
            return previous
        intent = ThreadDeleteIntent(
            identity, thread_id, request.expected_session_node_revision,
            request.expected_thread_catalog_revision, request.preview_operation_id,
        )
        with self._open_control(session_id, False) as control:
            def validate_targets(targets: tuple[str, ...]) -> tuple[str, str] | None:
                if resolver.get_node(session_id).node_revision != intent.expected_session_revision:
                    return "stale_session_catalog", "会话目录已更新"
                for target_id in targets:
                    try:
                        target = control.require_thread_archive_open(session_id, target_id, allow_archived=True)
                        if target["kind"] != "child":
                            return "main_thread", "主 Thread 随会话删除"
                        resolver.resolve_thread_node(session_id, target_id, control=control)
                        claim_id = resolver.catalog_store.blocking_thread_retention_claim(session_id, target_id)
                        if claim_id is not None:
                            return "fork_retention", f"Thread {target_id} 仍被 Fork 保留: {claim_id}"
                    except SessionArchiveConflictError as error:
                        current = committed_delete(control, target_id) if error.code == "thread_deleted" else None
                        if current is not None and current.state == "deleting":
                            return "thread_deletion_in_progress", f"Thread {target_id} 已移出目录，正在完成删除收尾"
                        return error.code, str(error)
                    except KeyError as error:
                        return "thread_not_found", str(error)
                    except RuntimeError as error:
                        return "target_unverified", str(error)
                return None

            while True:
                previous = delete_receipt(control, identity)
                if previous is not None:
                    return self._match_receipt(session_id, thread_id, previous, request)
                scope = read_thread_delete_scope(control, intent)
                targets = tuple(node.thread_id for node in scope.targets)
                plan = plan_thread_delete(scope=scope, rejection=validate_targets(targets or (thread_id,)))
                retired_queue_revision = (
                    sum(self._queue_revision(session_id, target) for target in targets) if plan.state == "deleting" else 0
                )
                receipt = register_thread_delete(
                    control, plan=plan, retired_queue_revision=retired_queue_revision,
                )
                if receipt is not None:
                    return self._match_receipt(session_id, thread_id, receipt, request)

    def _schedule(self, session_id: str, thread_id: str, identity: DeleteIdentity) -> None:
        key = session_id, identity
        if key not in self._running:
            task = self._scope.start_task(lambda: self._finish(session_id, thread_id, identity), label=identity[2])
            self._running.add(key)
            task.add_done_callback(lambda _: self._running.discard(key))

    def _pending(self, session_id: str) -> tuple[ThreadDeleteReceipt, ...]:
        with self._open_control(session_id, True) as control:
            return pending_deletions(control)

    def recovery_state(self, session_id: str, thread_id: str) -> str | None:
        """已提交删除的成员只能交给原删除操作，不能再打开其历史。"""
        # Session main Thread 由 catalog creation owner 管理。尤其 preparing
        # Fork 可能尚无可见控制库；让 Fork owner 先结清，删除预检不应打开它。
        fork_creation = self._resolver.catalog_store.find_context_fork_creation(session_id, thread_id)
        if fork_creation is not None:
            if fork_creation.state == "aborted":
                return "aborted"
            if fork_creation.state == "preparing":
                return None
        try:
            with self._open_control(session_id, True) as control:
                child_creation = control.find_context_thread_creation(thread_id)
                if child_creation is not None and child_creation.state == "aborted":
                    return "aborted"
                row = committed_delete(control, thread_id)
                return row.state if row is not None else None
        except (KeyError, NotFoundError, SessionDeletionPendingError):
            if self._covering_delete(session_id) is None:
                raise
            return "parent_deletion"

    def pending_roots(self, session_id: str) -> tuple[str, ...]:
        return tuple(row.thread_id for row in self._pending(session_id))

    async def recover_thread(self, session_id: str, thread_id: str) -> None:
        for row in await run_sync_shielded(self._pending, session_id):
            if row.thread_id == thread_id:
                self._schedule(session_id, thread_id, row.identity)

    async def drain_for_session_delete(self, session_id: str) -> None:
        for row in await run_sync_shielded(self._pending, session_id):
            await self._finish(session_id, row.thread_id, row.identity, require_complete=True)

    async def close(self) -> None:
        await self._scope.close()

    async def _finish(self, session_id: str, thread_id: str, identity: DeleteIdentity, *, require_complete: bool = False) -> None:
        def receipt() -> ThreadDeleteReceipt | None:
            with self._open_control(session_id, True) as control:
                return delete_receipt(control, identity)

        def publish(index: int, last: bool, error: str | None) -> None:
            with self._open_control(session_id, False) as control:
                record_cleanup(control, identity, cleanup_index=index, last=last, error=error)

        def remove_directory(target_id: str) -> None:
            path = self._resolver.resolve_thread_cleanup_path(session_id, target_id)
            if path.exists():
                shutil.rmtree(path)
            fsync_directory(path.parent)

        async with self._locks.lock_for(f"{session_id}/{thread_id}"):
            previous = await run_sync_shielded(receipt)
            if previous is None or previous.state != "deleting":
                return
            targets = tuple(reversed(previous.impact_tree))
            first = previous.cleanup_index
            for index in range(first, len(targets)):
                target_id = targets[index].thread_id
                last = index == len(targets) - 1
                try:
                    if index != first or not previous.resources_drained:
                        await self._cleanup(session_id, target_id)
                        async with self._gate.exclusive(session_id):
                            with self._open_control(session_id, False) as control:
                                record_resources_drained(control, identity, cleanup_index=index)
                    await run_sync_shielded(remove_directory, target_id)
                except Exception as error:
                    logger.exception("子 Thread 删除收尾失败: %s/%s", session_id, target_id)
                    await run_sync_shielded(publish, index, last, str(error))
                    if require_complete:
                        raise
                    return
                await run_sync_shielded(publish, index, last, None)
            if self._recovery is not None:
                for target in targets:
                    self._recovery.changed(session_id, target.thread_id)
