"""将真实提交的现行状态还原成旧表，供显式迁移与损坏边界测试使用。"""

from __future__ import annotations

import hashlib
import json
import sqlite3

from app.domain.itemized.hashing import canonical_json_bytes
from app.services.infrastructure.rollout_context.storage import schema
from app.services.infrastructure.rollout_context.storage.migrations.assembly.content_dag_through_v56 import (
    expand_snapshot_content,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    EXECUTION_QUEUE_SCHEMA_SQL,
)
from tests.support.rollout.context_registry import restore_rollout_v44


def create_legacy_team_observations(connection: sqlite3.Connection) -> None:
    ddl = schema.load_sql(schema.__package__, "migrations/context_sources/team_source_observations.sql")
    connection.execute(ddl.replace("facet_hashes_json", "payload_json"))


def restore_schema26(connection: sqlite3.Connection) -> None:
    """移除27版的调度与留言结构，保留原队列及历史。"""
    restore_rollout_v44(connection)
    # 这些历史 fixture 没有团队投递；不能将新 hash 内容伪装成旧正文。
    create_legacy_team_observations(connection)
    assert connection.execute("SELECT 1 FROM execution_queue WHERE composer_operation_id IS NOT NULL LIMIT 1").fetchone() is None
    revision = connection.execute("SELECT revision FROM execution_queue_revision").fetchone()[0]
    connection.executescript("""
        DROP TRIGGER user_question_insert;
        DROP TRIGGER user_question_update;
        DROP TABLE user_questions;
        DROP TABLE user_question_state;
        DROP TABLE composer_input_payloads;
        DROP TRIGGER execution_queue_terminal;
        DROP TRIGGER execution_queue_insert_revision;
        DROP TRIGGER execution_queue_update_revision;
        DROP INDEX execution_queue_single_active;
        DROP INDEX execution_queue_runnable;
        ALTER TABLE execution_queue RENAME TO execution_queue_current_fixture;
    """ + EXECUTION_QUEUE_SCHEMA_SQL + """
        INSERT INTO execution_queue
        SELECT checkpoint_ns,job_id,execution_id,admission_commit_id,input_json,input_hash,
            CASE queue_dispatch_policy WHEN 'after_execution_interrupt' THEN 'after_interrupt' ELSE 'after_turn' END,
            phase,claim_owner,claim_generation,created_at,updated_at
        FROM execution_queue_current_fixture;
        DROP TABLE execution_queue_current_fixture;
        UPDATE database_meta SET schema_version=26;
    """)
    connection.execute("UPDATE execution_queue_revision SET revision=?", (revision,))
    connection.execute("UPDATE schema_migrations SET to_version=26,migration_name='rollout_sqlite_v26',migration_checksum=? WHERE from_version=0",
                       (hashlib.sha256(b"rollout_sqlite_v26").hexdigest(),))
    connection.commit()


def restore_schema25(connection: sqlite3.Connection) -> None:
    """还原创建顺序列引入前的真实结构，保留原 view rowid 插入顺序。"""
    restore_schema26(connection)
    connection.execute("DROP TRIGGER context_views_assign_creation_sequence")
    connection.execute("DROP TRIGGER context_views_preserve_creation_sequence")
    connection.execute("DROP INDEX context_views_creation_sequence")
    connection.execute("ALTER TABLE context_views DROP COLUMN creation_sequence")
    connection.execute("UPDATE database_meta SET schema_version=25")
    connection.execute("UPDATE schema_migrations SET to_version=25,migration_name='rollout_sqlite_v25',migration_checksum=? WHERE from_version=0",
                       (hashlib.sha256(b"rollout_sqlite_v25").hexdigest(),))
    connection.commit()


def restore_schema24(connection: sqlite3.Connection) -> None:
    """还原选择次序引入前的结构；业务内容仍由真实产品写入方生成。"""
    restore_schema25(connection)
    for table in ("context_source_control_states", "checkpoint_context_source_states"):
        connection.execute(f"ALTER TABLE {table} DROP COLUMN latest_visible_selection_sequence")
        connection.execute(f"ALTER TABLE {table} DROP COLUMN selection_sequence")
    connection.execute("UPDATE database_meta SET schema_version=24")
    connection.execute("UPDATE schema_migrations SET to_version=24,migration_name='rollout_sqlite_v24',migration_checksum=? WHERE from_version=0",
                       (hashlib.sha256(b"rollout_sqlite_v24").hexdigest(),))
    connection.commit()


def restore_schema22(connection: sqlite3.Connection) -> None:
    restore_schema24(connection)
    rows = connection.execute("SELECT * FROM context_view_items").fetchall()
    connection.executescript("""
        DROP TRIGGER IF EXISTS context_block_text_insert;
        DROP TRIGGER IF EXISTS context_view_text_insert;
        DROP TRIGGER IF EXISTS context_view_text_update;
        DROP TRIGGER IF EXISTS context_view_text_delete;
        DROP TRIGGER IF EXISTS context_view_text_final;
        DROP TABLE IF EXISTS context_view_text_bounds;
        DROP TABLE IF EXISTS context_block_text_bounds;
        DROP VIEW IF EXISTS context_text_members;
        DROP TABLE IF EXISTS context_view_block_bounds;
        DROP VIEW context_view_items;
        CREATE TABLE context_view_items (
            view_id TEXT NOT NULL, item_id TEXT NOT NULL, logical_item_ordinal INTEGER NOT NULL,
            visible INTEGER NOT NULL DEFAULT 1, source_kind TEXT NOT NULL DEFAULT 'canonical',
            context_selected INTEGER NOT NULL DEFAULT 1 CHECK(context_selected IN (0,1)), context_ordinal INTEGER,
            PRIMARY KEY(view_id,item_id), UNIQUE(view_id,logical_item_ordinal), UNIQUE(view_id,context_ordinal)
        );
        CREATE INDEX context_view_items_ordinal_index ON context_view_items(view_id,logical_item_ordinal);
        DROP TABLE context_view_item_blocks;
        DROP TABLE context_membership_items;
        DROP TABLE context_membership_blocks;
        UPDATE database_meta SET schema_version=22;
    """)
    connection.executemany("INSERT INTO context_view_items VALUES (?,?,?,?,?,?,?)", rows)
    connection.execute("UPDATE schema_migrations SET to_version=22,migration_name='rollout_sqlite_v22',migration_checksum=? WHERE from_version=0", (hashlib.sha256(b"rollout_sqlite_v22").hexdigest(),))
    connection.commit()


def restore_schema21(connection: sqlite3.Connection) -> None:
    restore_schema22(connection)
    for key, raw in connection.execute("SELECT assembly_id,snapshot_json FROM context_assemblies").fetchall():
        manifest = json.loads(raw)
        assert manifest.pop("_storage_format") == "assembly_content_v1"
        original = expand_snapshot_content(connection, manifest)
        connection.execute("UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?",
                           (canonical_json_bytes(original).decode(), key))
    connection.execute("DROP TABLE assembly_content_nodes")
    connection.execute("UPDATE database_meta SET schema_version=21")
    connection.execute("UPDATE schema_migrations SET to_version=21,migration_name='rollout_sqlite_v21',migration_checksum=? WHERE from_version=0", (hashlib.sha256(b"rollout_sqlite_v21").hexdigest(),))
    connection.commit()


def restore_schema20(connection: sqlite3.Connection) -> None:
    restore_schema21(connection)
    connection.executescript("""
        ALTER TABLE messages RENAME TO messages_v21;
        DROP INDEX messages_turn_index;
        DROP INDEX IF EXISTS messages_role_index;
        DROP INDEX messages_offset_index;
        DROP INDEX messages_execution_index;
        DROP INDEX messages_logical_identity;
        CREATE TABLE messages (
            message_sequence INTEGER PRIMARY KEY, message_id TEXT NOT NULL UNIQUE,
            turn_id TEXT, execution_id TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('user','assistant','tool')),
            jsonl_offset INTEGER NOT NULL, jsonl_length INTEGER NOT NULL,
            content_length INTEGER NOT NULL, content_hash TEXT NOT NULL,
            visibility TEXT NOT NULL, commit_id INTEGER NOT NULL, created_at TEXT NOT NULL
        );
        INSERT INTO messages SELECT message_sequence,message_id,turn_id,execution_id,role,jsonl_offset,jsonl_length,
            content_length,content_hash,visibility,commit_id,created_at FROM messages_v21;
        DROP TABLE messages_v21;
        CREATE INDEX messages_turn_index ON messages(turn_id, message_sequence);
        CREATE INDEX messages_role_index ON messages(role, message_sequence);
        CREATE INDEX messages_offset_index ON messages(jsonl_offset);
        CREATE INDEX messages_execution_index ON messages(execution_id, message_sequence);
        UPDATE database_meta SET schema_version=20;
    """)
    connection.execute(
        "UPDATE schema_migrations SET to_version=20,migration_name='rollout_sqlite_v20',migration_checksum=? WHERE from_version=0",
        (hashlib.sha256(b"rollout_sqlite_v20").hexdigest(),),
    )
    connection.commit()


def restore_schema19(connection: sqlite3.Connection) -> None:
    restore_schema20(connection)
    connection.executescript("""
        ALTER TABLE checkpoint_channels RENAME TO checkpoint_channels_v20;
        DROP INDEX checkpoint_channels_value;
        CREATE TABLE checkpoint_channels (
            checkpoint_id TEXT NOT NULL, channel_name TEXT NOT NULL,
            storage_kind TEXT NOT NULL, value_state TEXT NOT NULL, channel_version TEXT,
            serializer_name TEXT, value_blob BLOB, value_length INTEGER, value_hash TEXT,
            context_view_id TEXT, updated_index INTEGER, created_at TEXT NOT NULL,
            PRIMARY KEY(checkpoint_id, channel_name)
        );
        INSERT INTO checkpoint_channels
        SELECT channel.checkpoint_id,channel.channel_name,channel.storage_kind,channel.value_state,
            channel.channel_version,value.serializer_name,value.value_blob,value.value_length,value.value_hash,
            channel.context_view_id,channel.updated_index,channel.created_at
        FROM checkpoint_channels_v20 channel LEFT JOIN checkpoint_state_values value ON value.value_id=channel.value_id;
        DROP TABLE checkpoint_channels_v20;
        DROP TABLE checkpoint_state_values;
        UPDATE database_meta SET schema_version=19;
    """)
    connection.execute(
        "UPDATE schema_migrations SET to_version=19,migration_name='rollout_sqlite_v19',migration_checksum=? WHERE from_version=0",
        (hashlib.sha256(b"rollout_sqlite_v19").hexdigest(),),
    )
    connection.commit()
