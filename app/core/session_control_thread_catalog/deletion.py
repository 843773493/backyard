"""Session control 中精确子 Thread 的删除提交和回执。"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import asdict, dataclass
from functools import partial
from typing import TYPE_CHECKING, Literal

from app.core.sqlite_state import load_sql

if TYPE_CHECKING:
    from app.core.session_control_store import SessionControlStore

DeleteIdentity = tuple[str, str, str]
THREAD_DELETE_RECEIPTS_DDL = load_sql(__package__, "migrations/thread_delete_operations.sql")
THREAD_DELETE_OPERATIONS_DDL = load_sql(__package__, "migrations/thread_delete_columns.sql") + THREAD_DELETE_RECEIPTS_DDL
logger = logging.getLogger(__name__)


DeleteState = Literal["confirmation_required", "rejected", "deleting", "completed"]


@dataclass(frozen=True, slots=True)
class ThreadDeleteTarget:
    thread_id: str
    parent_thread_id: str | None
    title: str


@dataclass(frozen=True, slots=True)
class ThreadDeleteOutcome:
    operation_id: str
    thread_id: str
    state: DeleteState
    receipt_revision: int
    committed_revision: int | None
    error_code: str | None
    error_detail: str | None


@dataclass(frozen=True, slots=True)
class ThreadDeleteReceipt(ThreadDeleteOutcome):
    gateway_id: str
    actor: str
    expected_session_revision: int
    expected_thread_revision: int
    preview_operation_id: str | None
    cleanup_index: int
    resources_drained: bool
    impact_tree: tuple[ThreadDeleteTarget, ...]

    @property
    def identity(self) -> DeleteIdentity:
        return self.gateway_id, self.actor, self.operation_id


def _receipt(row: sqlite3.Row) -> ThreadDeleteReceipt:
    values = dict(row)
    impact = tuple(ThreadDeleteTarget(**target) for target in json.loads(values.pop("impact_tree_json")))
    values["resources_drained"] = bool(values["resources_drained"])
    return ThreadDeleteReceipt(**values, impact_tree=impact)


def delete_receipt(control: SessionControlStore, identity: DeleteIdentity) -> ThreadDeleteReceipt | None:
    row = control.connection.execute(
        "SELECT * FROM thread_delete_operations WHERE gateway_id=? AND actor=? AND operation_id=?", identity,
    ).fetchone()
    return _receipt(row) if row is not None else None


def committed_delete(control: SessionControlStore, thread_id: str) -> ThreadDeleteOutcome | None:
    """按受影响的 Thread 定位提交结果，无需读取整棵删除树。"""
    row = control.connection.execute(
        "SELECT operation.operation_id, operation.thread_id, operation.state, operation.receipt_revision, "
        "operation.committed_revision, operation.error_code, operation.error_detail "
        "FROM thread_catalog AS target JOIN thread_delete_operations AS operation "
        "ON operation.committed_revision=target.deletion_revision WHERE target.thread_id=?", (thread_id,),
    ).fetchone()
    return ThreadDeleteOutcome(**dict(row)) if row is not None else None


def pending_deletions(control: SessionControlStore) -> tuple[ThreadDeleteReceipt, ...]:
    return tuple(_receipt(row) for row in control.connection.execute(
        "SELECT * FROM thread_delete_operations WHERE state='deleting' ORDER BY thread_id",
    ))


def shared_fork_deletion_tree(connection: sqlite3.Connection, thread_id: str) -> tuple[sqlite3.Row, ...]:
    """从已发布创建回执沿引用展开，保留尚在收尾的引用方作为阻断。"""
    return tuple(connection.execute(
        """
        WITH RECURSIVE tree(thread_id, parent_thread_id, depth, title) AS (
            SELECT thread_id, NULL, 0, display_title
            FROM thread_catalog WHERE thread_id = ?
            UNION ALL
            SELECT child.thread_id, tree.thread_id, tree.depth + 1, child.display_title
            FROM tree
            JOIN thread_creation_records AS creation
              ON json_extract(creation.fork_completion_json, '$.shared_prefix.source_thread_id') = tree.thread_id
             AND json_extract(creation.fork_completion_json, '$.shared_prefix.has_dependencies') = 1
             AND creation.state = 'published'
            JOIN thread_catalog AS child ON child.thread_id = creation.child_thread_id
            LEFT JOIN thread_delete_operations AS settlement ON settlement.committed_revision = child.deletion_revision
            WHERE settlement.state IS NOT 'completed'
        )
        SELECT thread_id, parent_thread_id, title FROM tree ORDER BY depth, thread_id
        """,
        (thread_id,),
    ))


@dataclass(frozen=True, slots=True)
class ThreadDeleteIntent:
    identity: DeleteIdentity
    thread_id: str
    expected_session_revision: int
    expected_thread_revision: int
    preview_operation_id: str | None

    @property
    def preview_identity(self) -> DeleteIdentity | None:
        if self.preview_operation_id is None:
            return None
        return (*self.identity[:2], self.preview_operation_id)


@dataclass(frozen=True, slots=True)
class ThreadDeleteScope:
    intent: ThreadDeleteIntent
    catalog_revision: int
    targets: tuple[ThreadDeleteTarget, ...]
    preview: ThreadDeleteReceipt | None


def read_thread_delete_scope(
    control: SessionControlStore, intent: ThreadDeleteIntent,
) -> ThreadDeleteScope:
    revision = control.get_thread_catalog_revision()
    targets = tuple(
        ThreadDeleteTarget(row["thread_id"], row["parent_thread_id"], row["title"] or row["thread_id"])
        for row in shared_fork_deletion_tree(control.connection, intent.thread_id)
    )
    preview_identity = intent.preview_identity
    preview = delete_receipt(control, preview_identity) if preview_identity is not None else None
    return ThreadDeleteScope(intent, revision, targets, preview)


@dataclass(frozen=True, slots=True)
class ThreadDeletePlan:
    scope: ThreadDeleteScope
    state: Literal["confirmation_required", "rejected", "deleting"]
    rejection: tuple[str, str] | None = None


def plan_thread_delete(
    *, scope: ThreadDeleteScope, rejection: tuple[str, str] | None,
) -> ThreadDeletePlan:
    if rejection is not None:
        return ThreadDeletePlan(scope, "rejected", rejection)
    preview = scope.preview
    if scope.intent.preview_operation_id is not None and (
        preview is None or preview.thread_id != scope.intent.thread_id or preview.state != "confirmation_required"
    ):
        return ThreadDeletePlan(scope, "rejected", ("delete_preview_mismatch", "删除确认与原预览不一致"))
    if (preview is not None or len(scope.targets) > 1) and (
        preview is None or tuple((node.thread_id, node.parent_thread_id) for node in preview.impact_tree)
        != tuple((node.thread_id, node.parent_thread_id) for node in scope.targets)
    ):
        if len(scope.targets) > 1:
            return ThreadDeletePlan(scope, "confirmation_required")
        return ThreadDeletePlan(scope, "rejected", ("delete_scope_changed", "引用范围已变化，请重新发起删除"))
    if preview is None and scope.catalog_revision != scope.intent.expected_thread_revision:
        return ThreadDeletePlan(scope, "rejected", ("stale_thread_catalog", "Thread 目录已更新"))
    return ThreadDeletePlan(scope, "deleting")


def _report_publication_failure(control: SessionControlStore, identity: DeleteIdentity, error: Exception) -> None:
    logger.error("Thread 删除已提交，通知失败: operation_id=%s control=%s",
                 identity[2], control.database_path, exc_info=error)


def register_thread_delete(
    control: SessionControlStore, *, plan: ThreadDeletePlan, retired_queue_revision: int,
) -> ThreadDeleteReceipt | None:
    """只提交控制库事实。目录在准备期间变化时，由调用方重新读取并准备。"""
    intent = plan.scope.intent
    identity, thread_id = intent.identity, intent.thread_id
    report = partial(_report_publication_failure, control, identity)
    revision = None
    with control._write_transaction(notify=False, on_publication_error=report) as connection:
        previous = delete_receipt(control, identity)
        if previous is not None:
            return previous
        if read_thread_delete_scope(control, intent) != plan.scope:
            return None
        if plan.state == "deleting":
            if control.get_collaboration_ledger_revision() > 0:
                control.schedule_collaboration_maintenance()
            revision = connection.execute(
                "UPDATE thread_catalog_metadata SET revision=revision+1, "
                "retired_queue_revision=retired_queue_revision+? WHERE id=1 RETURNING revision",
                (retired_queue_revision,),
            ).fetchone()[0]
            for target in plan.scope.targets:
                if connection.execute(
                    "UPDATE thread_catalog SET deletion_revision=? WHERE thread_id=? AND kind='child' AND deletion_revision IS NULL",
                    (revision, target.thread_id),
                ).rowcount != 1:
                    raise RuntimeError(f"Thread 删除目录条件已变化: {target.thread_id}")
        impact = [asdict(node) for node in plan.scope.targets] if plan.rejection is None else []
        code, detail = plan.rejection or (None, None)
        row = connection.execute(
            "INSERT INTO thread_delete_operations(gateway_id,actor,operation_id,thread_id,expected_session_revision,"
            "expected_thread_revision,preview_operation_id,impact_tree_json,state,committed_revision,error_code,error_detail)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *",
            (*identity, thread_id, intent.expected_session_revision, intent.expected_thread_revision,
             intent.preview_operation_id, json.dumps(impact),
             plan.state, revision, code, detail),
        ).fetchone()
    try:
        if revision is not None:
            control.notify_thread_directory_change(control.database_path, affected=tuple(target.thread_id for target in plan.scope.targets))
        else:
            control.notify_change(control.database_path, thread_id=thread_id)
    except Exception as error:  # noqa: BLE001 - 实时通知失败不能改变已提交的删除回执。
        report(error)
    return _receipt(row)


def record_cleanup(
    control: SessionControlStore, identity: DeleteIdentity, *, cleanup_index: int, last: bool, error: str | None,
) -> None:
    advanced = error is None
    state = "completed" if advanced and last else "deleting"
    with control._write_transaction(notify=False) as connection:
        changed = connection.execute(
            "UPDATE thread_delete_operations SET state=?,cleanup_index=?,error_code=?,error_detail=?,"
            "resources_drained=CASE WHEN ? THEN 0 ELSE resources_drained END,"
            "receipt_revision=receipt_revision+1 WHERE gateway_id=? AND actor=? AND operation_id=? "
            "AND state='deleting' AND cleanup_index=? RETURNING thread_id",
            (state, cleanup_index + int(advanced), 'cleanup_failed' if not advanced else None, error,
             advanced, *identity, cleanup_index),
        ).fetchone()
        if changed is None:
            raise RuntimeError(f"Thread 删除收尾进度已变化: {identity[2]}")
    if state == "completed" or not advanced:
        try:
            if last and cleanup_index == 0:
                control.notify_change(control.database_path, thread_id=changed["thread_id"])
            else:
                control.notify_thread_directory_change(control.database_path, affected=(changed["thread_id"],))
        except Exception as failure:  # noqa: BLE001 - 补读仍可取得已提交的收尾回执。
            _report_publication_failure(control, identity, failure)


def record_resources_drained(control: SessionControlStore, identity: DeleteIdentity, *, cleanup_index: int) -> None:
    with control._write_transaction(notify=False) as connection:
        if connection.execute(
            "UPDATE thread_delete_operations SET resources_drained=1 "
            "WHERE gateway_id=? AND actor=? AND operation_id=? AND state='deleting' AND cleanup_index=?",
            (*identity, cleanup_index),
        ).rowcount != 1:
            raise RuntimeError(f"Thread 删除资源结清进度已变化: {identity[2]}")
