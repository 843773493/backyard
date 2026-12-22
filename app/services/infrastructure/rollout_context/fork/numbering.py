"""来源 Thread 自己的分支编号。空白 Thread 在首次分支时创建账本。"""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Annotated

from app.core.sqlite_state import SQLiteStateDatabase, load_sql, sqlite_file_uri

_SCHEMA_VERSION: Annotated[
    int, "backyard.version:fork.numbering.sqlite", "backyard.contract-files:migrations/fork_numbering.sql",
] = 1
_MIGRATIONS = (load_sql(__package__, "migrations/fork_numbering.sql"),)
_LAST_NUMBER = "SELECT number FROM fork_number_allocations ORDER BY allocation_id DESC LIMIT 1"


def next_fork_number(thread_node: Path) -> int:
    path = thread_node / "fork-numbering.sqlite"
    # 首次建库被中断时可能只留下空 SQLite 文件。下次写入完成初始化。
    if not path.exists():
        return 1
    with closing(sqlite3.connect(sqlite_file_uri(path) + "?mode=ro", uri=True)) as connection:
        connection.execute("BEGIN")
        version = SQLiteStateDatabase.read_registered_schema_version(connection, path=path, target=_SCHEMA_VERSION)
        SQLiteStateDatabase.require_migrated_tables(connection, version, path=path, migrations=_MIGRATIONS)
        if version == 0:
            return 1
        last = connection.execute(_LAST_NUMBER).fetchone()
        return 1 if last is None else last[0] + 1


def allocate_fork_title(thread_node: Path, operation_key: str, source_title: str, *, reset: bool) -> str:
    path = thread_node / "fork-numbering.sqlite"
    with (
        SQLiteStateDatabase(path=path, schema_version=_SCHEMA_VERSION, migrations=_MIGRATIONS,
                            allow_shared_processes=True) as database,
        closing(database.connection()) as connection,
        connection,
    ):
        connection.execute("BEGIN IMMEDIATE")
        prior = connection.execute(
            "SELECT default_title FROM fork_number_allocations WHERE operation_key = ?", (operation_key,),
        ).fetchone()
        if prior is not None:
            return prior[0]
        last = None if reset else connection.execute(_LAST_NUMBER).fetchone()
        number = 1 if last is None else last[0] + 1
        title = f"{source_title}-{number}"
        connection.execute(
            "INSERT INTO fork_number_allocations (operation_key, number, default_title) VALUES (?, ?, ?)",
            (operation_key, number, title),
        )
        return title
