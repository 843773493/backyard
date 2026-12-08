"""离线移除已转交给 Thread control 的 dev 会话选择。"""

import sqlite3
from pathlib import Path

from app.core.session_catalog_store._schema import (
    _IDX_NODES_PARENT_DDL,
    _IDX_NODES_SESSION_LIST_DDL,
    _IDX_NODES_WORKSPACE_DDL,
    _NAVIGATION_REVISION_TRIGGER_DDLS,
    _NODES_TABLE_DDL,
    _V14_NODE_COLUMNS,
)
from app.core.session_catalog_store.queries import _register_session_list_functions
from app.core.session_catalog_store.schema_validation import require_catalog_schema
from app.core.session_catalog_store.sqlite_integrity import (
    verify_catalog_sqlite_integrity,
)


def upgrade_catalog_v13(connection: sqlite3.Connection, *, path: Path) -> None:
    _register_session_list_functions(connection)
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 13:
            raise ValueError(f"Thread 选择转换只接受 catalog v13: {path}")
        require_catalog_schema(connection, database_path=path, current=13, database_label="dev 来源")
        for event in ("insert", "update", "delete"):
            connection.execute(f"DROP TRIGGER nodes_navigation_revision_{event}")
        connection.execute(_NODES_TABLE_DDL.replace("nodes (", "nodes_v14 (", 1))
        connection.execute(f"INSERT INTO nodes_v14 ({_V14_NODE_COLUMNS}) SELECT {_V14_NODE_COLUMNS} FROM nodes")
        connection.execute("DROP TABLE nodes")
        connection.execute("ALTER TABLE nodes_v14 RENAME TO nodes")
        for ddl in (_IDX_NODES_PARENT_DDL, _IDX_NODES_WORKSPACE_DDL, _IDX_NODES_SESSION_LIST_DDL,
                    *_NAVIGATION_REVISION_TRIGGER_DDLS):
            connection.execute(ddl)
        connection.execute("PRAGMA user_version=14")
        require_catalog_schema(connection, database_path=path, current=14, database_label="dev 候选")
        verify_catalog_sqlite_integrity(connection, database_path=path, database_label="dev 候选")
