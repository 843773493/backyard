"""转换已授权 dev 的 catalog 及已结算创建回执。"""

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

from app.core.session_catalog_store._schema import (
    _IDX_NODES_PARENT_DDL,
    _IDX_NODES_SESSION_LIST_DDL,
    _IDX_NODES_WORKSPACE_DDL,
    _NAVIGATION_REVISION_TRIGGER_DDLS,
    _V14_NODE_COLUMNS,
)
from app.core.session_catalog_store.creation_envelope import (
    compute_session_creation_preimage_hash,
    serialize_session_creation_metadata,
    validate_session_creation_envelope,
)
from app.core.session_catalog_store.creation_record_rows import (
    session_creation_record_from_row,
)
from app.core.session_catalog_store.queries import _register_session_list_functions
from app.core.session_catalog_store.schema_validation import require_catalog_schema
from app.core.session_catalog_store.sqlite_integrity import (
    verify_catalog_sqlite_integrity,
)
from app.core.sqlite_state import load_sql

_V13_COLUMNS = _V14_NODE_COLUMNS.replace("session_kind, ", "session_kind, current_agent_id, current_model_plan_id, ")
_V13_NODES_DDL = load_sql("app.core.session_catalog_store", "migrations/nodes_v13.sql")
_V13_UPDATE_TRIGGER = load_sql("app.core.session_catalog_store", "migrations/nodes_navigation_revision_update_v13.sql")


def upgrade_catalog_v12(connection: sqlite3.Connection, *, primary: dict) -> None:
    connection.row_factory = sqlite3.Row
    _register_session_list_functions(connection)
    path = Path("session-catalog.sqlite")
    if connection.execute("PRAGMA user_version").fetchone()[0] != 12:
        raise ValueError("模型方案转换只接受 catalog v12")
    require_catalog_schema(connection, database_path=path, current=12, database_label="dev 转换来源")
    if (connection.execute("SELECT 1 FROM nodes WHERE state<>'active'").fetchone()
            or connection.execute("SELECT 1 FROM fork_source_captures WHERE state NOT IN ('materialized','aborted') OR export_release_state='pending'").fetchone()):
        raise ValueError("catalog 有未结算的导航删除或 fork，须先在旧运行时结算")
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        for name in ("insert", "update", "delete"):
            connection.execute(f"DROP TRIGGER nodes_navigation_revision_{name}")
        connection.execute(_V13_NODES_DDL.replace("nodes (", "nodes_v13 (", 1))
        columns = _V13_COLUMNS.split(", ")
        markers = ",".join("?" for _ in columns)
        for row in connection.execute("SELECT * FROM nodes"):
            if row["kind"] == "session" and json.loads(row["current_model_json"] or "null") != primary:
                raise ValueError("会话首选模型与已登记 dev 方案不匹配")
            plan = "default" if row["kind"] == "session" else None
            values = [plan if name == "current_model_plan_id" else row[name] for name in columns]
            connection.execute(f"INSERT INTO nodes_v13({_V13_COLUMNS}) VALUES ({markers})", values)
        connection.execute("DROP TABLE nodes")
        connection.execute("ALTER TABLE nodes_v13 RENAME TO nodes")
        for ddl in (_IDX_NODES_PARENT_DDL, _IDX_NODES_WORKSPACE_DDL, _IDX_NODES_SESSION_LIST_DDL, _NAVIGATION_REVISION_TRIGGER_DDLS[0], _V13_UPDATE_TRIGGER, _NAVIGATION_REVISION_TRIGGER_DDLS[2]):
            connection.execute(ddl)
        for row in connection.execute("SELECT * FROM session_creation_records").fetchall():
            record = session_creation_record_from_row(row)
            metadata = validate_session_creation_envelope(record, model_field="current_model_json")
            if (record.state != "published" or record.request_intent_json is not None
                    or json.loads(metadata.pop("current_model_json") or "null") != primary):
                raise ValueError("dev catalog 有此转换未覆盖的创建意图，原件保留")
            metadata["current_model_plan_id"] = "default"
            canonical = serialize_session_creation_metadata(metadata)
            digest = compute_session_creation_preimage_hash(
                workspace_id=record.workspace_id, parent_node_id=record.parent_node_id,
                title=record.display_name, title_source=record.title_source, purpose=record.purpose,
                graph_binding=record.graph_binding, session_metadata=metadata,
            )
            validate_session_creation_envelope(replace(record, session_metadata_json=canonical, preimage_hash=digest))
            connection.execute(
                "UPDATE session_creation_records SET session_metadata_json=?,preimage_hash=? WHERE session_creation_idempotency_key=?",
                (canonical, digest, record.session_creation_idempotency_key),
            )
        connection.execute("PRAGMA user_version=13")
        require_catalog_schema(connection, database_path=path, current=13, database_label="dev 转换候选")
        verify_catalog_sqlite_integrity(connection, database_path=path, database_label="dev 转换候选")
