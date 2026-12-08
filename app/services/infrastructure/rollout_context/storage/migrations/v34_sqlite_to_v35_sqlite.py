"""用户授权的 dev 历史索引 v34→v35；只转换队列的调度字段。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.domain.itemized.hashing import sha256_jcs
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)

_DISPATCH_POLICIES = {"after_turn": "after_execution", "after_interrupt": "after_execution_interrupt"}


def validate_rollout_v34(
    connection: sqlite3.Connection, jsonl_path: Path, *, session_id: str, thread_id: str,
) -> list[tuple[str, str, str, str]]:
    owner = connection.execute("SELECT session_id,thread_id,schema_version FROM database_meta WHERE singleton_id=1").fetchone()
    if tuple(owner or ()) != (session_id, thread_id, 34):
        raise ValueError("历史索引转换只接受原 Thread 的 v34，保留原件")
    RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=34)
    RolloutSchemaIntrospectionMixin._validate_commit_offsets(connection, jsonl_path)
    # TODO：仅支持本次用户授权的已排空 dev 队列；不重解释活跃执行或 after_tool_result。
    if connection.execute("SELECT 1 FROM execution_queue WHERE phase<>'terminal' OR delivery_policy NOT IN ('after_turn','after_interrupt') LIMIT 1").fetchone():
        raise ValueError("v34 队列含未结算执行或不支持的旧投递策略，保留原件")
    if connection.execute("SELECT 1 FROM runtime_execution_wakeups LIMIT 1").fetchone():
        raise ValueError("v34 唤醒账本非空，须先结算原运行时，保留原件")
    inputs = []
    for namespace, job, content, digest in connection.execute(
        "SELECT checkpoint_ns, job_id, input_json, input_hash FROM execution_queue"
    ):
        payload = json.loads(content)
        if not isinstance(payload, dict) or sha256_jcs(payload) != digest:
            raise ValueError(f"v34 队列冻结输入与 hash 不一致: job={job}")
        policy = payload.pop("delivery_policy", None)
        if not isinstance(policy, str) or policy not in _DISPATCH_POLICIES or "queue_dispatch_policy" in payload:
            raise ValueError(f"v34 队列冻结输入含不支持的投递策略: job={job}")
        payload["queue_dispatch_policy"] = _DISPATCH_POLICIES[policy]
        inputs.append((canonical_json_text(payload), sha256_jcs(payload), namespace, job))
    return inputs


def upgrade_rollout_v34(connection: sqlite3.Connection, jsonl_path: Path, *, session_id: str, thread_id: str) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        inputs = validate_rollout_v34(connection, jsonl_path, session_id=session_id, thread_id=thread_id)
        revision = connection.execute("SELECT revision FROM execution_queue_revision WHERE singleton_id=1").fetchone()[0]
        migrate_schema_snapshot(
            connection, current_version=34, to_version=35, migration_name="v34_sqlite_to_v35_sqlite",
            migration_sql=load_sql(__package__, "execution/v34_sqlite_to_v35_sqlite.sql"),
            jsonl_path=jsonl_path, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        connection.executemany(
            "UPDATE execution_queue SET input_json=?, input_hash=? WHERE checkpoint_ns=? AND job_id=?",
            inputs,
        )
        connection.execute("UPDATE execution_queue_revision SET revision=? WHERE singleton_id=1", (revision,))
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("历史索引转换后外键校验失败")
