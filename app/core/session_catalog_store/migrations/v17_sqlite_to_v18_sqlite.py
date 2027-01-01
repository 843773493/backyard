"""仅在停写维护候选中为同级排序增加字段，原目录沿用自动顺序。"""

import sqlite3
from pathlib import Path

from app.core.session_catalog_store._schema import _SIBLING_ORDER_DDL
from app.core.session_catalog_store.queries import _register_session_list_functions
from app.core.session_catalog_store.schema_validation import require_catalog_schema
from app.core.session_catalog_store.sqlite_integrity import (
    verify_catalog_sqlite_integrity,
)
from app.core.sqlite_state import _execute_migration_sql


def upgrade_catalog_v17(connection: sqlite3.Connection, *, path: Path) -> None:
    _register_session_list_functions(connection)
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 17:
            raise ValueError(f"会话排序升级仅接受会话目录 v17: {path}")
        require_catalog_schema(connection, database_path=path, current=17, database_label="迁移来源")
        _execute_migration_sql(connection, _SIBLING_ORDER_DDL)
        connection.execute("PRAGMA user_version=18")
        require_catalog_schema(connection, database_path=path, current=18, database_label="迁移候选")
        verify_catalog_sqlite_integrity(connection, database_path=path, database_label="迁移候选")
