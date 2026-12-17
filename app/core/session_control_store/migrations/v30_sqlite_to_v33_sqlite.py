"""把已交付 v30 的精确删除回执接入当前删除收尾。"""

import sqlite3

from app.core.session_control_store.migrations.v29_sqlite_to_v33_sqlite import (
    UnmappedControlHistoryError,
    upgrade_control_to_v33,
)
from app.core.session_control_thread_catalog.deletion import THREAD_DELETE_RECEIPTS_DDL
from app.core.sqlite_state import _execute_migration_sql, load_sql


def require_v30_delete_receipt_targets(connection: sqlite3.Connection) -> None:
    if connection.execute(
        "SELECT 1 FROM thread_delete_operations AS receipt "
        "LEFT JOIN thread_catalog AS target ON target.thread_id=receipt.thread_id AND target.kind='child' "
        "AND target.deletion_revision=receipt.committed_revision "
        "WHERE (receipt.state!='rejected' AND target.thread_id IS NULL) "
        "OR (receipt.state='rejected' AND receipt.committed_revision IS NOT NULL) LIMIT 1"
    ).fetchone() is not None:
        raise UnmappedControlHistoryError("v30 删除回执与原子 Thread 删除提交不符")


def _upgrade_delete_receipts(connection: sqlite3.Connection) -> None:
    require_v30_delete_receipt_targets(connection)
    connection.execute("DROP INDEX thread_delete_pending")
    connection.execute("ALTER TABLE thread_delete_operations RENAME TO prior_thread_delete_operations")
    _execute_migration_sql(connection, THREAD_DELETE_RECEIPTS_DDL)
    _execute_migration_sql(connection, load_sql(
        "app.core.session_control_store", "migrations/v30_sqlite_to_v33_sqlite.sql",
    ))


def upgrade_control_v30_to_v33(connection: sqlite3.Connection) -> None:
    upgrade_control_to_v33(connection, source_version=30, upgrade_delete_receipts=_upgrade_delete_receipts)
