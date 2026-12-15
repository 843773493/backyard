"""子 Thread 目录删除及原 owner 的精确收尾。"""

from __future__ import annotations

import logging
import shutil
import sqlite3
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from boxteam_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.exceptions import NotFoundError
from app.core.filesystem import fsync_directory
from app.core.key_lock_pool import KeyLockPool
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.session_control_thread_catalog.deletion import (
    DeleteIdentity,
    delete_receipt,
    pending_deletions,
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

if TYPE_CHECKING:
    from app.abstractions.session_subagent import OwnerThreadCreationFactoryProtocol
    from app.services.business.session_service import SessionService

logger = logging.getLogger(__name__)
BindingCommit = Callable[[sqlite3.Connection], None]
DeleteParticipant = Callable[[SessionControlStore, str, str, str], BindingCommit | None]


def thread_delete_result(session_id: str, row: sqlite3.Row) -> ThreadDeleteResultDTO:
    return ThreadDeleteResultDTO(session_id=session_id, **dict(row))


def _identity(row: sqlite3.Row) -> DeleteIdentity:
    return row["gateway_id"], row["actor"], row["operation_id"]


class ThreadDeletionService:
    def __init__(
        self, sessions: SessionService, factory: OwnerThreadCreationFactoryProtocol,
        cleanup: Callable[[str, str], Awaitable[None]], participants: tuple[DeleteParticipant, ...],
        queue_revision: Callable[[str, str], int],
        covering_delete: Callable[[str], NavigationMutationReceiptDTO | None],
    ) -> None:
        self._sessions = sessions
        self._factory = factory
        self._cleanup = cleanup
        self._participants = participants
        self._queue_revision = queue_revision
        self._covering_delete = covering_delete
        self._scope = LifetimeScope(f"thread-deletion:{sessions.workspace_id}")
        self._running: set[tuple[str, DeleteIdentity]] = set()
        self._locks = KeyLockPool()
        self._gate = SessionLifecycleGate(sessions.path_resolver.sessions_root)

    async def delete(
        self, session_id: str, thread_id: str, request: ThreadDeleteRequest, *, gateway_id: str, actor: str,
    ) -> ThreadDeleteResultDTO:
        identity = (gateway_id, actor, request.operation_id)

        result: ThreadDeleteResultDTO

        async def admit() -> None:
            nonlocal result
            async with self._sessions.archive_admission(session_id, require_active=False):
                result = await run_sync_shielded(self._register, session_id, thread_id, identity, request)
                if result.state == "deleting":
                    self._schedule(session_id, result.thread_id, identity)

        await run_cleanup_shielded(admit, propagate_cancel=True)
        return result

    def _find_receipt(self, session_id: str, identity: DeleteIdentity) -> sqlite3.Row | None:
        resolver = self._sessions.path_resolver
        try:
            node = resolver.catalog_store.get_node(session_id)
        except KeyError:
            return None
        if node.storage_relative_locator is None:
            return None
        path = resolver.catalog_store.resolve_session_locator(node.storage_relative_locator) / CONTROL_DATABASE_NAME
        if node.state != "active" and not path.is_file():
            return None
        with self._factory.for_owner_session(session_id, read_only=True) as owner:
            return delete_receipt(owner.control_store, identity)

    async def read(self, session_id: str, thread_id: str, identity: DeleteIdentity) -> ThreadDeleteResultDTO | None:
        async with self._sessions.archive_admission(session_id, require_active=False):
            return await run_sync_shielded(self._replay, session_id, thread_id, identity)

    def _replay(
        self, session_id: str, thread_id: str, identity: DeleteIdentity, request: ThreadDeleteRequest | None = None,
    ) -> ThreadDeleteResultDTO | None:
        previous = self._find_receipt(session_id, identity)
        child = self._match_receipt(session_id, thread_id, previous, request) if previous is not None else None
        if child is not None and child.state == "rejected":
            return child
        try:
            self._sessions.assert_session_active(session_id)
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
        session_id: str, thread_id: str, row: sqlite3.Row, request: ThreadDeleteRequest | None,
    ) -> ThreadDeleteResultDTO:
        if row["thread_id"] != thread_id or (request is not None and (
            row["expected_session_revision"], row["expected_thread_revision"],
        ) != (request.expected_session_node_revision, request.expected_thread_catalog_revision)):
            raise SessionArchiveConflictError("operation_conflict", session_id, thread_id, "同一删除操作的输入已变化")
        return thread_delete_result(session_id, row)

    def _register(self, session_id: str, thread_id: str, identity: DeleteIdentity,
                  request: ThreadDeleteRequest) -> ThreadDeleteResultDTO:
        resolver = self._sessions.path_resolver
        try:
            self._sessions.assert_session_active(session_id)
        except (SessionDeletionPendingError, NotFoundError):
            previous = self._replay(session_id, thread_id, identity, request)
            if previous is None:
                raise
            return previous
        with self._factory.for_owner_session(session_id) as owner:
            control = owner.control_store
            previous = delete_receipt(control, identity)
            if previous is not None:
                return self._match_receipt(session_id, thread_id, previous, request)
            rejection = None
            settlements: list[BindingCommit] = []
            try:
                target = control.require_thread_archive_open(session_id, thread_id, allow_archived=True)
                if target["kind"] != "child":
                    raise SessionArchiveConflictError("main_thread", session_id, thread_id, "主 Thread 随会话删除")
                if resolver.get_node(session_id).node_revision != request.expected_session_node_revision:
                    raise SessionArchiveConflictError("stale_session_catalog", session_id, thread_id, "会话目录已更新")
                if control.get_thread_catalog_revision() != request.expected_thread_catalog_revision:
                    raise SessionArchiveConflictError("stale_thread_catalog", session_id, thread_id, "Thread 目录已更新")
                resolver.resolve_thread_node(session_id, thread_id, control=control)
                claim_id = resolver.catalog_store.blocking_thread_retention_claim(session_id, thread_id)
                if claim_id is not None:
                    raise SessionArchiveConflictError("fork_retention", session_id, thread_id, f"Thread 仍被 Fork 保留: {claim_id}")
            except SessionArchiveConflictError as error:
                rejection = (error.code, str(error))
            except KeyError as error:
                rejection = ("thread_not_found", str(error))
            except RuntimeError as error:
                rejection = ("target_unverified", str(error))

            if rejection is None:
                for check in self._participants:
                    try:
                        commit = check(control, session_id, thread_id, request.operation_id)
                    except Exception as error:
                        logger.warning("删除参与者 %s 未通过: %s", check, error, exc_info=True)
                        rejection = ("binding_blocked", str(error))
                        break
                    if commit is not None:
                        settlements.append(commit)

            def settle(connection: sqlite3.Connection) -> None:
                for commit in settlements:
                    commit(connection)

            return thread_delete_result(session_id, register_thread_delete(
                control, identity=identity, thread_id=thread_id,
                session_revision=request.expected_session_node_revision,
                thread_revision=request.expected_thread_catalog_revision,
                queue_revision=self._queue_revision(session_id, thread_id) if rejection is None else 0,
                rejection=rejection, settle_bindings=settle,
            ))

    def _schedule(self, session_id: str, thread_id: str, identity: DeleteIdentity) -> None:
        key = session_id, identity
        if key not in self._running:
            task = self._scope.start_task(lambda: self._finish(session_id, thread_id, identity), label=identity[2])
            self._running.add(key)
            task.add_done_callback(lambda _: self._running.discard(key))

    def _pending(self, session_id: str) -> tuple[sqlite3.Row, ...]:
        with self._factory.for_owner_session(session_id, read_only=True) as owner:
            return pending_deletions(owner.control_store)

    async def recover(self) -> None:
        def pending():
            _, nodes = self._sessions.path_resolver.catalog_store.read_nodes_snapshot(kind="session")
            return [(node.node_id, row) for node in nodes if node.state == "active" for row in self._pending(node.node_id)]

        for session_id, row in await run_sync_shielded(pending):
            self._schedule(session_id, row["thread_id"], _identity(row))

    async def drain_for_session_delete(self, session_id: str) -> None:
        for row in await run_sync_shielded(self._pending, session_id):
            await self._finish(session_id, row["thread_id"], _identity(row), require_complete=True)

    async def close(self) -> None:
        await self._scope.close()

    async def _finish(self, session_id: str, thread_id: str, identity: DeleteIdentity, *, require_complete: bool = False) -> None:
        def receipt() -> sqlite3.Row | None:
            with self._factory.for_owner_session(session_id, read_only=True) as owner:
                return delete_receipt(owner.control_store, identity)

        def publish(error: str | None) -> None:
            with self._factory.for_owner_session(session_id) as owner:
                record_cleanup(owner.control_store, identity, error=error)

        def remove_directory() -> None:
            session_dir = self._sessions.path_resolver.resolve_session_node(session_id)
            with self._factory.for_owner_session(session_id, read_only=True) as owner:
                locator = owner.control_store.get_published_child_thread_locator(thread_id)
            path = session_dir / locator
            if path.is_symlink() or path.parent.is_symlink():
                raise RuntimeError(f"Thread 清理拒绝符号链接: {path}")
            # 已记录清理原资源，目录缺失只可能位于物理清理的重启窗口。
            if path.exists():
                shutil.rmtree(path)
            fsync_directory(path.parent)

        async with self._locks.lock_for(f"{session_id}/{thread_id}"):
            previous = await run_sync_shielded(receipt)
            if previous is None or previous["state"] != "deleting":
                return
            try:
                if not previous["resources_drained"]:
                    await self._cleanup(session_id, thread_id)
                    async with self._gate.exclusive(session_id):
                        with self._factory.for_owner_session(session_id) as owner:
                            record_resources_drained(owner.control_store, identity)
                # 原读者已在提交标记前结清。上级删除也等待此收尾，兄弟 Thread 无需等待清理磁盘。
                await run_sync_shielded(remove_directory)
            except Exception as error:
                logger.exception("子 Thread 删除收尾失败: %s/%s", session_id, thread_id)
                await run_sync_shielded(publish, str(error))
                if require_complete:
                    raise
            else:
                await run_sync_shielded(publish, None)
