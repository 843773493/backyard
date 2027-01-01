"""catalog 启动、只读备份与显式版本转换共用的物理 schema 闸门，不修复数据。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from app.core.session_catalog_store._schema import (
    _CATALOG_METADATA_TABLE_DDL,
    _CREATION_RECORDS_TABLE_DDL,
    _FORK_SOURCE_CAPTURES_TABLE_DDL,
    _NAVIGATION_QUEUE_DDLS,
    _NAVIGATION_QUEUE_SCHEMA_OBJECTS,
    _NAVIGATION_REVISION_TRIGGER_DDLS,
    _NODES_TABLE_DDL,
    _REQUIRED_NAVIGATION_REVISION_TRIGGERS,
    _REQUIRED_TABLES,
    _SIBLING_ORDER_DDL,
    _WORKSPACE_COPY_DDLS,
    _WORKSPACE_COPY_OBJECTS,
    _WORKSPACE_COPY_TABLES,
)
from app.core.session_catalog_store.contracts import CatalogMaintenanceRequiredError
from app.core.session_catalog_store.diagnostics import catalog_failure
from app.core.sqlite_state import _execute_migration_sql, load_sql


def require_catalog_schema(
    connection: sqlite3.Connection, *, database_path: Path, current: int, database_label: str,
) -> None:
    """校验登记版本的必需结构；缺表说明库被外部改写。

    绝不允许用 ``CREATE TABLE IF NOT EXISTS`` 把权威表当空表重建：
    ``nodes`` 一空，所有会话位置与父子关系即静默丢失。缺表一律响亮
    失败并列出缺失表名，交由用户从备份恢复或执行维护迁移。
    """
    present = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    missing = [
        table
        for table in _REQUIRED_TABLES
        if table not in present
    ]
    if current >= 17:
        missing.extend(table for table in _WORKSPACE_COPY_TABLES if table not in present)
    if missing:
        error = RuntimeError(
            f"{database_label} 缺表，拒绝以空表重建（库被外部改写）: "
            f"path={database_path}, user_version={current}, "
            f"missing={missing}"
        )
        raise RuntimeError(catalog_failure(
            error, database_path=database_path, stage="catalog-schema",
            reason=f"{database_label} 缺表，拒绝以空表重建（库被外部改写）: "
            f"user_version={current}, missing={missing}",
        )) from error
    node_columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(nodes)").fetchall()
    }
    creation_columns = {
        str(row[1])
        for row in connection.execute(
            "PRAGMA table_info(session_creation_records)"
        ).fetchall()
    }
    # 旧列仅由显式 v10→v11、v11→v12 转换核验；普通 Store 只接受当前版本。
    old_selection_columns = {"current_agent_id", "current_provider_id", "current_model_json", "current_model_plan_id"}
    model_column = {10: "current_provider_id", 11: "current_provider_id", 12: "current_model_json"}.get(current, "current_model_plan_id")
    old_selection = {"current_agent_id", model_column} if current <= 13 else set()
    if (
        node_columns & old_selection_columns != old_selection
        or (current >= 18 and not {"sibling_position", "manual_children"} <= node_columns)
        or (current >= 15 and "archived_at" not in node_columns)
        or (current >= 16 and "model_cache_affinity_id" not in creation_columns)
        or not {"title_source", "session_kind", "context_source_session_id", "updated_at"}
        <= node_columns
        or not {"title_source", "purpose", "session_metadata_json", "request_intent_json",
                "graph_id", "graph_revision", "graph_schema_hash", "capability_profile_hash"}
        <= creation_columns
    ):
        error = CatalogMaintenanceRequiredError(
            f"{database_label} 缺少权威会话字段，拒绝自动修复: "
            f"path={database_path}, nodes={sorted(node_columns)}, "
            f"creation_records={sorted(creation_columns)}"
        )
        raise CatalogMaintenanceRequiredError(catalog_failure(
            error, database_path=database_path, stage="catalog-schema",
            reason=f"{database_label} 缺少权威会话字段，拒绝自动修复",
        )) from error
    metadata_columns = {
        str(row[1])
        for row in connection.execute(
            "PRAGMA table_info(catalog_metadata)"
        ).fetchall()
    }
    missing_columns = {
        "generation",
        "navigation_revision",
    } - metadata_columns
    if current >= 18 and "manual_children" not in metadata_columns:
        missing_columns.add("manual_children")
    if missing_columns:
        error = CatalogMaintenanceRequiredError(
            f"{database_label} metadata 缺少必需列，拒绝自动修复: "
            f"path={database_path}, missing={sorted(missing_columns)}"
        )
        raise CatalogMaintenanceRequiredError(catalog_failure(
            error, database_path=database_path, stage="catalog-schema",
            reason=f"{database_label} metadata 缺少必需列，拒绝自动修复: missing={sorted(missing_columns)}",
        )) from error
    metadata_row = connection.execute(
        "SELECT 1 FROM catalog_metadata WHERE singleton_id = 1"
    ).fetchone()
    if metadata_row is None:
        error = CatalogMaintenanceRequiredError(
            f"{database_label} 缺少 catalog_metadata 单例行，"
            "拒绝重置备份或导航 revision: "
            f"path={database_path}"
        )
        raise CatalogMaintenanceRequiredError(catalog_failure(
            error, database_path=database_path, stage="catalog-schema",
            reason=f"{database_label} 缺少 catalog_metadata 单例行，拒绝重置备份或导航 revision",
        )) from error
    capture_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(fork_source_captures)")}
    if current >= 11 and "source_point_json" not in capture_columns:
        error = CatalogMaintenanceRequiredError(
            f"{database_label} 缺少实际冻结 source point 列，拒绝自动修复"
        )
        raise CatalogMaintenanceRequiredError(catalog_failure(
            error, database_path=database_path, stage="catalog-schema",
            reason=str(error),
        )) from error
    canonical = sqlite3.connect(":memory:")
    try:
        canonical.execute(load_sql(__package__, "migrations/nodes_v12.sql") if current <= 12 else _NODES_TABLE_DDL)
        canonical.execute(_CATALOG_METADATA_TABLE_DDL)
        for trigger_name, trigger_ddl in zip(
            _REQUIRED_NAVIGATION_REVISION_TRIGGERS, _NAVIGATION_REVISION_TRIGGER_DDLS, strict=True,
        ):
            if current in {10, 11} and trigger_name == "nodes_navigation_revision_update":
                # 同一旧列也属于 revision 触发器合同；不能拿 v12 定义校验旧库。
                trigger_ddl = load_sql(__package__, "migrations/nodes_navigation_revision_update_v10_v11.sql")
            elif current == 12 and trigger_name == "nodes_navigation_revision_update":
                trigger_ddl = load_sql(__package__, "migrations/nodes_navigation_revision_update_v12.sql")
            elif current == 13 and trigger_name == "nodes_navigation_revision_update":
                trigger_ddl = load_sql(__package__, "migrations/nodes_navigation_revision_update_v13.sql")
            canonical.execute(trigger_ddl)
        for queue_ddl in _NAVIGATION_QUEUE_DDLS:
            canonical.execute(queue_ddl)
        journal_objects = _NAVIGATION_QUEUE_SCHEMA_OBJECTS
        if current >= 17:
            canonical.execute(_CREATION_RECORDS_TABLE_DDL)
            canonical.execute(_FORK_SOURCE_CAPTURES_TABLE_DDL)
            for copy_ddl in _WORKSPACE_COPY_DDLS:
                canonical.execute(copy_ddl)
            journal_objects += ("session_creation_records", "fork_source_captures", *_WORKSPACE_COPY_OBJECTS)
        if current >= 18:
            _execute_migration_sql(canonical, _SIBLING_ORDER_DDL)
            journal_objects += ("idx_nodes_position",)
        canonical_queue_sql = {
            str(row[0]): str(row[1]) for row in canonical.execute(
                "SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'index')"
            ) if row[0] in journal_objects
        }
        canonical_trigger_sql = {
            str(row[0]): str(row[1])
            for row in canonical.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
            ).fetchall()
        }
    finally:
        canonical.close()

    present_queue_sql = {
        str(row[0]): str(row[1]) for row in connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'index')"
        ) if row[0] in journal_objects
    }
    mismatched_queue_schema = [
        name for name in journal_objects
        if present_queue_sql.get(name) != canonical_queue_sql[name]
    ]
    if mismatched_queue_schema:
        error = CatalogMaintenanceRequiredError(
            f"{database_label} navigation queue schema 缺失或定义不符，拒绝自动修复: "
            f"path={database_path}, objects={mismatched_queue_schema}"
        )
        raise CatalogMaintenanceRequiredError(catalog_failure(
            error, database_path=database_path, stage="catalog-schema",
            reason=f"{database_label} navigation queue schema 缺失或定义不符，拒绝自动修复: "
            f"objects={mismatched_queue_schema}",
        )) from error

    present_trigger_sql = {
        str(row[0]): str(row[1])
        for row in connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
        ).fetchall()
    }
    missing_triggers = (
        set(_REQUIRED_NAVIGATION_REVISION_TRIGGERS)
        - present_trigger_sql.keys()
    )
    mismatched_triggers = {
        name
        for name in _REQUIRED_NAVIGATION_REVISION_TRIGGERS
        if name in present_trigger_sql
        and present_trigger_sql[name] != canonical_trigger_sql[name]
    }
    if missing_triggers or mismatched_triggers:
        error = CatalogMaintenanceRequiredError(
            f"{database_label} 缺少导航 revision triggers 或定义不符，"
            "拒绝继续读写: "
            f"path={database_path}, "
            f"missing={sorted(missing_triggers)}, "
            f"definition_mismatch={sorted(mismatched_triggers)}"
        )
        raise CatalogMaintenanceRequiredError(catalog_failure(
            error, database_path=database_path, stage="catalog-schema",
            reason=f"{database_label} 缺少导航 revision triggers 或定义不符，拒绝继续读写: "
            f"missing={sorted(missing_triggers)}, definition_mismatch={sorted(mismatched_triggers)}",
        )) from error
