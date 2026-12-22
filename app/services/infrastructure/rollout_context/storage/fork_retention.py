"""本地 Rollout 的 pinned Fork 引用，由原 SQLite 索引持久化。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.core.filesystem import native_io_path
from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import utc_now_text
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
)
from app.services.infrastructure.rollout_context.storage.transaction import strict_text

if TYPE_CHECKING:
    import sqlite3

    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )

logger = logging.getLogger(__name__)


def _fork_refs(
    storage: RolloutStorage, connection: sqlite3.Connection, *, session_id: str, thread_id: str, fork_id: str,
) -> list[tuple[str, str, str | None]]:
    storage._require_current_rollout_format(connection)
    owner = connection.execute("SELECT session_id, thread_id FROM database_meta WHERE singleton_id = 1").fetchone()
    if owner != (session_id, thread_id):
        raise RuntimeError("fork retention source rollout owner 不一致")
    return connection.execute(
        "SELECT owner_session_id, status, target_view_id "
        "FROM retention_refs WHERE reference_kind = 'fork' AND reference_id = ?",
        (fork_id,),
    ).fetchall()


def retain_fork_reference(
    storage: RolloutStorage, *, session_id: str, thread_id: str, checkpoint_ns: str,
    fork_id: str, target_session_id: str, view_id: str | None,
) -> None:
    if storage.fork_paths.source_snapshot(session_id) is not None:
        raise RuntimeError("fork retention 不能写入冻结 source snapshot")
    if storage.fork_source_view_is_inherited(session_id, thread_id, view_id):
        return
    thread_id = storage.fork_paths.thread_identity(session_id, thread_id)
    index = storage.index_path(session_id, checkpoint_ns, thread_id=thread_id)
    if not native_io_path(index).is_file():
        raise RuntimeError(f"fork retention source index 缺失: {index}")
    with storage._lock(thread_id, checkpoint_ns, session_id=session_id), storage._connect(
        thread_id, checkpoint_ns, session_id=session_id,
    ) as connection:
        existing = _fork_refs(storage, connection, session_id=session_id, thread_id=thread_id, fork_id=fork_id)
        if existing:
            if existing != [(target_session_id, "active", view_id)]:
                raise RuntimeError("fork retention source ref 与冻结 target/view 不一致")
            return
        connection.execute(
            "INSERT INTO retention_refs(retention_id, reference_kind, reference_id, target_view_id, "
            "target_message_sequence, owner_session_id, expires_at, status, created_at) "
            "VALUES (?, 'fork', ?, ?, NULL, ?, NULL, 'active', ?)",
            (create_uuid_hex(), fork_id, view_id, target_session_id, utc_now_text()),
        )


def release_fork_reference(
    storage: RolloutStorage, *, session_id: str, thread_id: str, checkpoint_ns: str,
    fork_id: str, target_session_id: str, view_id: str | None, require_reference: bool,
) -> bool:
    """结清本地索引中的引用。未物化的准备操作和继承段没有本地引用。"""
    if storage.fork_source_view_is_inherited(session_id, thread_id, view_id):
        return False
    index = storage.index_path(session_id, checkpoint_ns, thread_id=thread_id)
    if not native_io_path(index).is_file():
        if not require_reference:
            return False
        detail = (
            "active fork retention source index 缺失: "
            f"session_id={session_id}, thread_id={thread_id}, artifact=source_index, stage=retention_release"
        )
        logger.error("%s; path=%s", detail, index)
        raise RuntimeError(detail)
    with storage._lock(thread_id, checkpoint_ns, session_id=session_id), storage._connect(
        thread_id, checkpoint_ns, session_id=session_id,
    ) as connection:
        refs = _fork_refs(storage, connection, session_id=session_id, thread_id=thread_id, fork_id=fork_id)
        if (require_reference and not refs) or any(
            (owner, frozen_view) != (target_session_id, view_id) or state not in {"active", "released"}
            for owner, state, frozen_view in refs
        ):
            raise RuntimeError("fork retention release source ref 缺失或与 target/view 前像冲突")
        if any(state == "active" for _, _, state in refs):
            storage.register_history_prune(session_id, thread_id)
        connection.execute(
            "UPDATE retention_refs SET status = 'released' WHERE reference_kind = 'fork' "
            "AND reference_id = ? AND owner_session_id = ? AND status = 'active'",
            (fork_id, target_session_id),
        )
    return True


def pinned_fork_children(storage: RolloutStorage, source_session_id: str, checkpoint_ns: str = "") -> tuple[str, ...]:
    source_session_id = strict_text(source_session_id, field="source_session_id")
    if not isinstance(checkpoint_ns, str):
        raise TypeError("pinned_fork_children.checkpoint_ns 必须是字符串")
    thread_id = storage.main_thread_id(source_session_id)
    if storage._is_removed_rollout_layout(storage.root(source_session_id, checkpoint_ns, thread_id=thread_id)):
        # 删除旧布局时无需打开原索引。
        return ()
    try:
        with storage.read_connection(source_session_id, thread_id, checkpoint_ns) as connection:
            rows = connection.execute(
                "SELECT DISTINCT owner_session_id FROM retention_refs WHERE reference_kind = 'fork' "
                "AND status = 'active' AND owner_session_id IS NOT NULL ORDER BY owner_session_id",
            ).fetchall()
    except RolloutNotMaterializedError:
        return ()
    return tuple(strict_text(row[0], field="retention_refs.owner_session_id") for row in rows)
