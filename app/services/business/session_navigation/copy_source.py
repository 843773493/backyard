"""从来源 owner 核定整会话捕获输入，不复制控制库或触发执行。"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.session_control_thread_catalog.search import (
    ThreadNameRow,
    read_thread_name_page,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.session_navigation.copy_scope import (
    SessionCopyCapturePlan,
    SessionCopyThread,
)
from app.services.business.session_navigation.read_service import (
    SessionCopyScopeChangedError,
)

if TYPE_CHECKING:
    from pathlib import Path

    from app.abstractions.job_service import JobServiceProtocol
    from app.services.business.session_service import SessionService
    from app.services.infrastructure.rollout_context.checkpoint.fork_source import (
        CheckpointForkSource,
    )


class SessionCopySourceBusy(RuntimeError):
    """本次不能捕获；等来源活动结束，不排空、不打断来源。"""


def _read_threads(database: Path, session_id: str, main_thread_id: str) -> tuple[int, list[ThreadNameRow]]:
    with closing(SessionControlStore(database, read_only=True)) as control, control.read_transaction():
        control.verify_matches_catalog_main_thread(main_thread_id)
        # 历史保留和远程只读观察不改变 Thread 目录或已提交的 rollout。
        if (control.list_pending_thread_creations()
                or any(lease.operation_kind not in {"fork_retention", "remote_observation"}
                       for lease in control.list_non_terminal_leases())
                or any(row["state"] == "running" for row in control.active_thread_archive_operations())):
            raise SessionCopySourceBusy(f"来源会话存在未结算的控制操作: session_id={session_id}")
        revision = control.get_thread_catalog_revision()
        rows: list[ThreadNameRow] = []
        after = None
        while True:
            page, more = read_thread_name_page(control.connection, after_thread_id=after, limit=256, scope="all")
            rows.extend(page)
            if not more:
                return revision, rows
            after = page[-1].thread_id


async def read_session_copy_plan(
    sessions: SessionService, jobs: JobServiceProtocol, source: CheckpointForkSource,
    *, session_id: str, expected_node_revision: int,
) -> SessionCopyCapturePlan:
    """核对单个会话的目录、全部 Thread 与已提交 rollout 坐标。

    持久捕获方仍须按这些坐标核验原件；此前不保活附件，也不宣称快照已写盘。
    """
    resolver = sessions.path_resolver
    async with sessions.session_write_admission(session_id):
        node = await run_sync_shielded(resolver.catalog_store.get_node, session_id)
        if node.revision != expected_node_revision:
            raise SessionCopyScopeChangedError(f"来源会话目录已变化: session_id={session_id}")
        if (archive := resolver.catalog_store.session_archive_operation(session_id)) is not None and archive["state"] == "running":
            raise SessionCopySourceBusy(f"来源会话正在归档或恢复: session_id={session_id}")
        if jobs.has_session_preparation(session_id):
            raise SessionCopySourceBusy(f"来源会话正在准备执行: session_id={session_id}")
        database = resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
        assert node.main_thread_id is not None  # 已由原 Session 准入核定，不接受 Folder。
        revision, rows = await run_sync_shielded(_read_threads, database, session_id, node.main_thread_id)
        if any(jobs.thread_has_execution_slot(session_id, row.thread_id) for row in rows):
            raise SessionCopySourceBusy(f"来源会话仍在运行: session_id={session_id}")
        await run_sync_shielded(resolver.resolve_thread_nodes, session_id, [row.thread_id for row in rows])
        threads = []
        for row in rows:
            point = await source.read_full_copy_point(MutationIntentOwner(session_id=session_id, thread_id=row.thread_id))
            threads.append(SessionCopyThread(
                thread_id=row.thread_id, kind=row.kind, title=row.title, archived_at=row.archived_at, rollout=point,
            ))
        return SessionCopyCapturePlan(
            workspace_id=resolver.workspace_id, session_id=session_id,
            node_revision=node.revision, thread_revision=revision, captured_at=datetime.now(UTC), threads=tuple(threads),
        )
