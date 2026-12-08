"""为候选会话目录增加归档状态，原有节点与导航修订保持不变。"""

import sqlite3
from pathlib import Path

from app.core.session_catalog_store._schema import (
    _IDX_NAVIGATION_ARCHIVE_TARGET_DDL,
    _IDX_NODES_ARCHIVED_DDL,
    _NODES_ARCHIVE_COLUMN_DDL,
)
from app.core.session_catalog_store.queries import _register_session_list_functions
from app.core.session_catalog_store.schema_validation import require_catalog_schema
from app.core.session_catalog_store.sqlite_integrity import (
    verify_catalog_sqlite_integrity,
)


def upgrade_catalog_v14(connection: sqlite3.Connection, *, path: Path) -> None:
    _register_session_list_functions(connection)
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 14:
            raise ValueError(f"归档升级只接受会话目录 v14: {path}")
        require_catalog_schema(connection, database_path=path, current=14, database_label="迁移来源")
        for ddl in (_NODES_ARCHIVE_COLUMN_DDL, _IDX_NODES_ARCHIVED_DDL, _IDX_NAVIGATION_ARCHIVE_TARGET_DDL):
            connection.execute(ddl)
        connection.execute("PRAGMA user_version=15")
        require_catalog_schema(connection, database_path=path, current=15, database_label="迁移候选")
        verify_catalog_sqlite_integrity(connection, database_path=path, database_label="迁移候选")
