"""正式 rollout schema 的 Session、执行准入与 registry 连接前提。"""

import sqlite3
from hashlib import sha256
from pathlib import Path

import pytest

from app.core.identifier import create_uuid_hex
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ROLLOUT_SCHEMA_VERSION,
)
from tests.harness.python.run_context import TestRunContext


def restore_v42_plan_storage(connection: sqlite3.Connection) -> None:
    """为历史迁移装具恢复旧版的两份清单和逐条引用投影。"""
    connection.executescript("""
        CREATE TABLE context_plan_refs (
            session_id TEXT NOT NULL,
            thread_id TEXT NOT NULL,
            plan_id TEXT NOT NULL,
            ref_thread_id TEXT NOT NULL,
            ref_type TEXT NOT NULL CHECK(ref_type IN ('canonical_item', 'request_only')),
            ref_id TEXT NOT NULL,
            ref_json TEXT NOT NULL,
            PRIMARY KEY(session_id, thread_id, plan_id, ref_type, ref_id, ref_thread_id),
            FOREIGN KEY(session_id, thread_id, plan_id)
                REFERENCES context_plans(session_id, thread_id, plan_id)
        );
        INSERT INTO context_plan_refs
        SELECT p.session_id, p.thread_id, p.plan_id, ref.value->>'thread_id',
               ref.value->>'ref_type', ref.value->>'ref_id', ref.value
        FROM context_plans p, json_each(p.draft_json, '$.refs') ref;
        UPDATE context_plans SET creation_json = draft_json WHERE creation_json = '';
    """)


def restore_rollout_v42(connection: sqlite3.Connection) -> None:
    restore_v42_plan_storage(connection)
    connection.execute("UPDATE database_meta SET schema_version=42")
    connection.execute(
        "UPDATE schema_migrations SET to_version=42,migration_name='rollout_sqlite_v42',migration_checksum=?",
        (sha256(b"rollout_sqlite_v42").hexdigest(),),
    )


@pytest.fixture
def registry_db(request, session_bundle_factory):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace = context.runtime_root_for_node(request.node.nodeid) / "workspace"
    sessions = workspace / ".boxteam" / "sessions"
    session_id = f"ses_{create_uuid_hex()}"
    session_bundle_factory(sessions, session_id)
    saver = RolloutCheckpointSaver(
        sessions,
    )
    accepted = saver.accept_turn(
        session_id,
        thread_id=saver._storage.storage.main_thread_id(session_id), accepted_ingress_id="registry-ingress",
        acceptance_idempotency_key="registry-root",
        job_id="registry-job",
        admission_idempotency_key="registry-admission",
        payload="独立草稿",
        payload_kind="text",
    )
    with saver._storage.storage._connect(
        saver._storage.storage.main_thread_id(session_id), "", session_id=session_id
    ) as owner_connection:
        database_path = owner_connection.execute("PRAGMA database_list").fetchone()[2]
    connection = sqlite3.connect(database_path)
    connection.execute("PRAGMA foreign_keys = ON")
    assert connection.execute(
        "SELECT schema_version, database_state FROM database_meta"
    ).fetchone() == (ROLLOUT_SCHEMA_VERSION, "active")
    try:
        yield saver, session_id, connection, accepted
    finally:
        connection.close()
