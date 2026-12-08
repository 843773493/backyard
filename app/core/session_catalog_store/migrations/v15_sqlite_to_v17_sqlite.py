"""将 v15 的已发布 Fork 缓存路由冻结到 v17，保留创建意图和来源捕获。"""

import sqlite3
from pathlib import Path

from app.core.session_catalog_store._schema import (
    _CREATION_RECORDS_TABLE_DDL,
    _FORK_SOURCE_CAPTURES_TABLE_DDL,
    _IDX_CREATION_RECORDS_STATE_DDL,
    _WORKSPACE_COPY_DDLS,
)
from app.core.session_catalog_store.queries import _register_session_list_functions
from app.core.session_catalog_store.schema_validation import require_catalog_schema
from app.core.session_catalog_store.sqlite_integrity import (
    verify_catalog_sqlite_integrity,
)
from app.core.sqlite_state import _execute_migration_sql, load_sql


def upgrade_catalog_v15(connection: sqlite3.Connection, *, path: Path) -> None:
    _register_session_list_functions(connection)
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 15:
            raise ValueError(f"工作区复制升级仅接受会话目录 v15: {path}")
        require_catalog_schema(connection, database_path=path, current=15, database_label="迁移来源")
        connection.execute("ALTER TABLE session_creation_records RENAME TO session_creation_records_v15")
        connection.execute("ALTER TABLE fork_source_captures RENAME TO fork_source_captures_v15")
        connection.execute(_CREATION_RECORDS_TABLE_DDL)
        connection.execute(_FORK_SOURCE_CAPTURES_TABLE_DDL)
        _execute_migration_sql(connection, load_sql(
            "app.core.session_catalog_store", "migrations/v15_sqlite_to_v17_sqlite.sql",
        ))
        connection.execute("DROP TABLE fork_source_captures_v15")
        connection.execute("DROP TABLE session_creation_records_v15")
        connection.execute(_IDX_CREATION_RECORDS_STATE_DDL)
        for ddl in _WORKSPACE_COPY_DDLS:
            connection.execute(ddl)
        connection.execute("PRAGMA user_version=17")
        require_catalog_schema(connection, database_path=path, current=17, database_label="迁移候选")
        verify_catalog_sqlite_integrity(connection, database_path=path, database_label="迁移候选")
