"""转换已排空的 dev 队列投影，保留请求和模型调用历史。"""

import json
import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.domain.itemized.execution_queue import ExecutionQueueInput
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


def upgrade_rollout_v35(
    connection: sqlite3.Connection, *, jsonl_path: Path, session_id: str, thread_id: str, primary: dict,
) -> None:
    owner = connection.execute("SELECT session_id,thread_id,schema_version FROM database_meta WHERE singleton_id=1").fetchone()
    if tuple(owner or ()) != (session_id, thread_id, 35):
        raise ValueError("模型方案转换只接受原 Thread 的 rollout v35")
    RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=35)
    RolloutSchemaIntrospectionMixin._validate_commit_offsets(connection, jsonl_path)
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if (connection.execute("SELECT 1 FROM execution_queue WHERE phase<>'terminal'").fetchone()
                or connection.execute("SELECT 1 FROM executions WHERE outcome='unknown'").fetchone()
                or connection.execute("SELECT 1 FROM runtime_execution_wakeups").fetchone()
                or connection.execute("SELECT 1 FROM context_compaction_candidates").fetchone()):
            raise ValueError("dev rollout 含未结算执行、唤醒或旧压缩输入，需要在旧运行时结算")
        for ns, job_id, body, digest in connection.execute("SELECT checkpoint_ns,job_id,input_json,input_hash FROM execution_queue").fetchall():
            payload = json.loads(body)
            if sha256_jcs(payload) != digest or payload.pop("model") != primary:
                raise ValueError(f"旧队列输入 hash 或首选模型不匹配: job={job_id}")
            # 旧 v34→v35 只升级了可编辑的调度列，已结算输入仍可能保留原字段。
            if "delivery_policy" in payload:
                payload["queue_dispatch_policy"] = {
                    "after_turn": "after_execution",
                    "after_interrupt": "after_execution_interrupt",
                }[payload.pop("delivery_policy")]
            payload["model_plan_id"] = "default"
            ExecutionQueueInput.from_frozen_record(payload)
            connection.execute("UPDATE execution_queue SET input_json=?,input_hash=? WHERE checkpoint_ns=? AND job_id=?",
                               (canonical_json_text(payload), sha256_jcs(payload), ns, job_id))
        migrate_schema_snapshot(
            connection, current_version=35, to_version=36, migration_name="v35_sqlite_to_v36_sqlite",
            migration_sql=load_sql(__package__, "v35_sqlite_to_v36_sqlite.sql"), jsonl_path=jsonl_path,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("rollout v36 候选外键校验失败")
