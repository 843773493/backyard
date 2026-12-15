"""Session control 中精确子 Thread 的删除提交和回执。"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.core.session_control_store import SessionControlStore

DeleteIdentity = tuple[str, str, str]
logger = logging.getLogger(__name__)


def delete_receipt(control: SessionControlStore, identity: DeleteIdentity) -> sqlite3.Row | None:
    return control.connection.execute(
        "SELECT * FROM thread_delete_operations WHERE gateway_id=? AND actor=? AND operation_id=?", identity,
    ).fetchone()


def committed_delete(control: SessionControlStore, thread_id: str) -> sqlite3.Row | None:
    return control.connection.execute(
        "SELECT * FROM thread_delete_operations WHERE thread_id=? AND committed_revision IS NOT NULL", (thread_id,),
    ).fetchone()


def pending_deletions(control: SessionControlStore) -> tuple[sqlite3.Row, ...]:
    return tuple(control.connection.execute(
        "SELECT * FROM thread_delete_operations WHERE state='deleting' ORDER BY thread_id",
    ))


def _report_publication_failure(control: SessionControlStore, identity: DeleteIdentity, error: Exception) -> None:
    logger.error("Thread 删除已提交，通知失败: operation_id=%s control=%s",
                 identity[2], control.database_path, exc_info=error)


def register_thread_delete(
    control: SessionControlStore, *, identity: DeleteIdentity, thread_id: str,
    session_revision: int, thread_revision: int, queue_revision: int,
    rejection: tuple[str, str] | None, settle_bindings: Callable[[sqlite3.Connection], None],
) -> sqlite3.Row:
    report = partial(_report_publication_failure, control, identity)
    with control._write_transaction(notify=False, on_publication_error=report) as connection:
        revision = None
        if rejection is None:
            revision = connection.execute(
                "UPDATE thread_catalog_metadata SET revision=revision+1, "
                "retired_queue_revision=retired_queue_revision+? WHERE id=1 RETURNING revision",
                (queue_revision,),
            ).fetchone()[0]
            if connection.execute(
                "UPDATE thread_catalog SET deletion_revision=? WHERE thread_id=? AND kind='child' AND deletion_revision IS NULL",
                (revision, thread_id),
            ).rowcount != 1:
                raise RuntimeError(f"Thread 删除目录条件已变化: {thread_id}")
            settle_bindings(connection)
        code, detail = rejection or (None, None)
        row = connection.execute(
            "INSERT INTO thread_delete_operations(gateway_id,actor,operation_id,thread_id,expected_session_revision,"
            "expected_thread_revision,state,committed_revision,error_code,error_detail) VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING *",
            (*identity, thread_id, session_revision, thread_revision, 'rejected' if rejection else 'deleting', revision, code, detail),
        ).fetchone()
    try:
        if revision is not None:
            control.notify_thread_directory_change(control.database_path)
        else:
            control.notify_change(control.database_path, thread_id=thread_id)
    except Exception as error:  # noqa: BLE001 - 实时通知失败不能改变已提交的删除回执。
        report(error)
    return row


def record_cleanup(control: SessionControlStore, identity: DeleteIdentity, *, error: str | None) -> None:
    state = "completed" if error is None else "deleting"
    with control._write_transaction(notify=False) as connection:
        changed = connection.execute(
            "UPDATE thread_delete_operations SET state=?,error_code=?,error_detail=?,receipt_revision=receipt_revision+1 "
            "WHERE gateway_id=? AND actor=? AND operation_id=? AND state='deleting' "
            "AND (state IS NOT ? OR error_detail IS NOT ?) RETURNING thread_id",
            (state, 'cleanup_failed' if error else None, error,
             *identity, state, error),
        ).fetchone()
    if changed is not None:
        try:
            control.notify_change(control.database_path, thread_id=changed["thread_id"])
        except Exception as failure:  # noqa: BLE001 - 补读仍可取得已提交的收尾回执。
            _report_publication_failure(control, identity, failure)


def record_resources_drained(control: SessionControlStore, identity: DeleteIdentity) -> None:
    with control._write_transaction(notify=False) as connection:
        connection.execute(
            "UPDATE thread_delete_operations SET resources_drained=1 "
            "WHERE gateway_id=? AND actor=? AND operation_id=? AND state='deleting'", identity,
        )
