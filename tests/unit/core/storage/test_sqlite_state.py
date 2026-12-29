from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from textwrap import dedent

import portalocker
import pytest

from app.core import sqlite_state
from app.core.config_migration_guard import config_migration_marker
from app.core.sqlite_state import SQLiteStateDatabase, utc_now_text


def test_utc_now_text_is_iso8601_utc():
    """时间戳契约：UTC ISO-8601，带 ``+00:00`` 偏移且可被 fromisoformat 解析。

    该值会被写入多张持久化表的 ``created_at``/``updated_at`` 列并被其它
    reader 解析，格式漂移（换时区、换分隔符、换精度）会破坏跨模块契约。
    """
    text = utc_now_text()
    parsed = datetime.fromisoformat(text)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == UTC.utcoffset(None)
    assert text == parsed.isoformat()


def test_utc_now_text_advances_with_wall_clock():
    first = datetime.fromisoformat(utc_now_text())
    second = datetime.fromisoformat(utc_now_text())
    assert second >= first


def test_sqlite_state_initializes_wal_and_migrations(tmp_path):
    database = SQLiteStateDatabase(
        path=tmp_path / "state.sqlite",
        schema_version=1,
        migrations=(
            "CREATE TABLE sample (value TEXT NOT NULL);",
        ),
    )

    try:
        diagnostics = database.diagnostics()
        assert diagnostics.schema_version == 1
        assert diagnostics.applied_migrations == (1,)
        assert diagnostics.journal_mode.lower() == "wal"
        connection = database.connection()
        try:
            connection.execute("INSERT INTO sample(value) VALUES ('ok')")
            assert connection.execute("SELECT value FROM sample").fetchone()[0] == "ok"
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        finally:
            connection.close()
    finally:
        database.close()


def test_unversioned_existing_tables_are_not_adopted(tmp_path):
    path = tmp_path / "state.sqlite"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE sample(value TEXT NOT NULL)")
        connection.execute("INSERT INTO sample VALUES ('已存在的数据')")
    with pytest.raises(RuntimeError, match="SQLite 迁移来源未知"):
        SQLiteStateDatabase(path=path, schema_version=1,
                            migrations=("CREATE TABLE IF NOT EXISTS sample(value TEXT NOT NULL);",))
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("sample",)]
        assert connection.execute("SELECT value FROM sample").fetchall() == [("已存在的数据",)]
    assert not list(tmp_path.glob("*.bak"))


def test_sqlite_state_rejects_second_owner_in_same_process(tmp_path):
    first = SQLiteStateDatabase(
        path=tmp_path / "state.sqlite",
        schema_version=1,
        migrations=("CREATE TABLE sample (value TEXT NOT NULL);",),
    )
    try:
        with pytest.raises(RuntimeError, match="已被另一个进程占用"):
            SQLiteStateDatabase(
                path=tmp_path / "state.sqlite",
                schema_version=1,
                migrations=("CREATE TABLE sample (value TEXT NOT NULL);",),
            )
    finally:
        first.close()


def test_sqlite_state_rechecks_migration_barrier_after_acquiring_owner(tmp_path, monkeypatch):
    path = tmp_path / "state.sqlite"
    journal = tmp_path / ".runtime-logging-migration.json"
    marker = config_migration_marker(path)
    acquire = sqlite_state.SQLiteProcessOwnership.acquire

    def acquire_after_interrupted_migration(ownership):
        journal.write_text('{"state":"applying"}', encoding="utf-8")
        marker.write_text(json.dumps({"journal": str(journal)}), encoding="utf-8")
        acquire(ownership)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_state.SQLiteProcessOwnership, "acquire", acquire_after_interrupted_migration)
        with pytest.raises(RuntimeError, match="迁移尚未完成"):
            SQLiteStateDatabase(path=path, schema_version=1, migrations=("CREATE TABLE sample(value TEXT);",))
    assert not path.exists()
    journal.write_text('{"state":"completed"}', encoding="utf-8")
    with SQLiteStateDatabase(path=path, schema_version=1, migrations=("CREATE TABLE sample(value TEXT);",)):
        assert path.exists()


def test_sqlite_state_rejects_owner_in_separate_process(tmp_path):
    database_path = tmp_path / "state.sqlite"
    first = SQLiteStateDatabase(
        path=database_path,
        schema_version=1,
        migrations=("CREATE TABLE sample (value TEXT NOT NULL);",),
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                dedent(
                    """\
                    import sys
                    from pathlib import Path
                    from app.core.sqlite_state import SQLiteStateDatabase
                    SQLiteStateDatabase(
                        path=Path(sys.argv[1]),
                        schema_version=1,
                        migrations=("CREATE TABLE sample (value TEXT NOT NULL);",),
                    )
                    """
                ),
                str(database_path),
            ],
            cwd=Path.cwd(),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    finally:
        first.close()

    assert result.returncode != 0
    assert "SQLite 状态库已被另一个进程占用" in result.stderr


def test_sqlite_process_ownership_uses_portable_nonblocking_exclusive_lock(
    monkeypatch,
    tmp_path,
):
    lock_calls = []
    unlock_calls = []

    def record_lock(handle, flags):
        lock_calls.append((handle, flags))

    def record_unlock(handle):
        unlock_calls.append(handle)

    monkeypatch.setattr(sqlite_state.portalocker, "lock", record_lock)
    monkeypatch.setattr(sqlite_state.portalocker, "unlock", record_unlock)
    ownership = sqlite_state.SQLiteProcessOwnership(tmp_path / "state.sqlite")
    ownership.acquire()
    assert (tmp_path / ".state.sqlite.lock").read_bytes() == b"\0"
    ownership.release()

    assert lock_calls[0][0].name == str(sqlite_state.native_io_path(tmp_path / ".state.sqlite.lock"))
    assert lock_calls[0][1] == portalocker.LOCK_EX | portalocker.LOCK_NB
    assert unlock_calls == [lock_calls[0][0]]
    assert lock_calls[0][0].closed

    failed_handles = []

    def reject_contended_lock(handle, _flags):
        failed_handles.append(handle)
        raise portalocker.AlreadyLocked("锁区已占用")

    monkeypatch.setattr(sqlite_state.portalocker, "lock", reject_contended_lock)
    with pytest.raises(RuntimeError, match="已被另一个进程占用"):
        sqlite_state.SQLiteProcessOwnership(tmp_path / "state.sqlite").acquire()
    assert failed_handles[0].closed


def test_sqlite_state_allows_explicit_shared_processes(tmp_path):
    first = SQLiteStateDatabase(
        path=tmp_path / "state.sqlite",
        schema_version=1,
        migrations=("CREATE TABLE sample (value TEXT NOT NULL);",),
        allow_shared_processes=True,
    )
    second = SQLiteStateDatabase(
        path=tmp_path / "state.sqlite",
        schema_version=1,
        migrations=("CREATE TABLE sample (value TEXT NOT NULL);",),
        allow_shared_processes=True,
    )
    try:
        first_connection = first.connection()
        second_connection = second.connection()
        try:
            first_connection.execute("INSERT INTO sample(value) VALUES ('first')")
            second_connection.execute("INSERT INTO sample(value) VALUES ('second')")
            values = {
                row[0]
                for row in second_connection.execute(
                    "SELECT value FROM sample ORDER BY value"
                ).fetchall()
            }
            assert values == {"first", "second"}
        finally:
            first_connection.close()
            second_connection.close()
    finally:
        second.close()
        first.close()


def test_sqlite_state_rejects_migration_ledger_gap(tmp_path):
    """迁移账本被外部改出缺号时必须响亮失败，不得静默忽略缺号迁移。"""

    path = tmp_path / "state.sqlite"
    database = SQLiteStateDatabase(
        path=path,
        schema_version=3,
        migrations=(
            "CREATE TABLE a (value TEXT NOT NULL);",
            "CREATE TABLE b (value TEXT NOT NULL);",
            "CREATE TABLE c (value TEXT NOT NULL);",
        ),
    )
    database.close()

    connection = sqlite3.connect(path)
    try:
        connection.execute("DELETE FROM schema_migrations WHERE version = 2")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="迁移账本被外部改写"):
        SQLiteStateDatabase(
            path=path,
            schema_version=3,
            migrations=(
                "CREATE TABLE a (value TEXT NOT NULL);",
                "CREATE TABLE b (value TEXT NOT NULL);",
                "CREATE TABLE c (value TEXT NOT NULL);",
            ),
        )


def test_sqlite_state_rejects_migration_ledger_ahead_of_program(tmp_path):
    """账本版本高于程序支持的迁移数量时必须 fail-closed。"""

    path = tmp_path / "state.sqlite"
    database = SQLiteStateDatabase(
        path=path,
        schema_version=1,
        migrations=("CREATE TABLE a (value TEXT NOT NULL);",),
    )
    database.close()

    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (2, 'x')"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="高于当前程序支持范围"):
        SQLiteStateDatabase(
            path=path,
            schema_version=1,
            migrations=("CREATE TABLE a (value TEXT NOT NULL);",),
        )


def test_sqlite_state_rejects_lost_migrated_table_on_reopen(tmp_path):
    """已登记迁移建出的表被外部删掉时重开必须响亮失败，不得静默重建空表。

    若外部进程把某次迁移建出的表删除而 ``schema_migrations`` 仍登记该版本，
    此前 ``CREATE TABLE IF NOT EXISTS`` 会因``version <= current``被跳过，
    库以“健康”姿态打开，直到首次真实查询才报 ``no such table``。这既不是
    响亮失败也不是真实默认值。重开必须在建表前 fail closed 并指明缺表。
    """
    path = tmp_path / "state.sqlite"
    migrations = (
        "CREATE TABLE a (value TEXT NOT NULL);",
        "CREATE TABLE b (value TEXT NOT NULL);",
    )
    database = SQLiteStateDatabase(
        path=path, schema_version=2, migrations=migrations
    )
    database.close()

    connection = sqlite3.connect(path)
    try:
        connection.execute("DROP TABLE b")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="b"):
        SQLiteStateDatabase(
            path=path, schema_version=2, migrations=migrations
        )


def test_sqlite_state_releases_ownership_when_initialize_fails(tmp_path):
    """初始化失败时必须在构造体内释放进程所有权锁。

    ``__init__`` 在 ``_ownership.acquire()`` 之后才开始迁移；迁移失败
    （非法 SQL、磁盘错误等）时若不释放，锁 fd 会随异常对象的 traceback
    一起存活。调用方捕获并记录该异常后重试同一路径，只会看到
    「已被另一个进程占用」这一错误分类，真实迁移错误被掩盖。
    """
    path = tmp_path / "state.sqlite"

    failure = None
    try:
        SQLiteStateDatabase(
            path=path,
            schema_version=1,
            migrations=("THIS IS NOT SQL;",),
        )
    except sqlite3.OperationalError as error:
        # 真实运行时同样会保留该异常对象（日志、异常链、测试断言）。
        failure = error
    assert failure is not None

    # 修复后：所有权锁已随构造失败释放，同路径可重新初始化。
    database = SQLiteStateDatabase(
        path=path,
        schema_version=1,
        migrations=("CREATE TABLE a (value TEXT NOT NULL);",),
    )
    try:
        assert database.diagnostics().schema_version == 1
    finally:
        database.close()


def test_supported_upgrade_backs_up_wal_and_publishes_entire_chain(tmp_path):
    path = tmp_path / "state.sqlite"
    first = "CREATE TABLE sample (value TEXT NOT NULL);"
    with closing(sqlite3.connect(path)) as keep_wal:
        with SQLiteStateDatabase(path=path, schema_version=1, migrations=(first,)) as store:
            keep_wal.execute("PRAGMA journal_mode=WAL")
            with closing(store.connection()) as connection:
                connection.execute("INSERT INTO sample VALUES ('original;保留')")
        assert path.with_name(path.name + "-wal").stat().st_size > 0
        migrations = (first,
            "ALTER TABLE sample ADD COLUMN count INTEGER DEFAULT 0; UPDATE sample SET count=2;",
            "CREATE TRIGGER update_count AFTER INSERT ON sample BEGIN UPDATE sample SET count=3; END;",
        )
        with (SQLiteStateDatabase(path=path, schema_version=3, migrations=migrations) as store,
              closing(store.connection()) as connection):
            assert tuple(connection.execute("SELECT * FROM sample").fetchone()) == ("original;保留", 2)
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    backups = list(tmp_path.glob("state.sqlite.v1-*.bak"))
    assert len(backups) == 1
    with closing(sqlite3.connect(backups[0])) as connection:
        assert connection.execute("SELECT * FROM sample").fetchall() == [("original;保留",)]
        assert connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 1
    with SQLiteStateDatabase(path=path, schema_version=3, migrations=migrations):
        pass
    assert list(tmp_path.glob("state.sqlite.v*-*.bak")) == backups


def test_failed_supported_upgrade_rolls_back_all_steps_and_releases_owner(tmp_path):
    path = tmp_path / "state.sqlite"
    first = "CREATE TABLE sample (value TEXT NOT NULL);"
    with SQLiteStateDatabase(path=path, schema_version=1, migrations=(first,)):
        pass

    def reject_final_step(connection):
        connection.execute("INSERT INTO sample(value) VALUES ('must roll back')")
        raise ValueError("拒绝发布")

    with pytest.raises(ValueError, match="拒绝发布"):
        SQLiteStateDatabase(path=path, schema_version=3, migrations=(
            first, "ALTER TABLE sample ADD COLUMN count INTEGER;", reject_final_step,
        ))
    with SQLiteStateDatabase(path=path, schema_version=1, migrations=(first,)) as restored:
        assert restored.diagnostics().applied_migrations == (1,)
        with closing(restored.connection()) as connection:
            assert connection.execute("SELECT * FROM sample").fetchall() == []
            assert len(connection.execute("PRAGMA table_info(sample)").fetchall()) == 1
    assert len(list(tmp_path.glob("state.sqlite.v1-*.bak"))) == 1


def test_shared_generation_cannot_upgrade_existing_schema(tmp_path):
    path = tmp_path / "state.sqlite"
    first = "CREATE TABLE sample (value TEXT NOT NULL);"
    with (SQLiteStateDatabase(path=path, schema_version=1, migrations=(first,)),
          pytest.raises(RuntimeError, match="共享运行时升级")):
        SQLiteStateDatabase(path=path, schema_version=2, migrations=(
            first, "ALTER TABLE sample ADD COLUMN count INTEGER;",
        ), allow_shared_processes=True)
    assert not list(tmp_path.glob("*.bak"))


def test_borrow_exclusively_reuses_only_clean_live_connections(tmp_path):
    with SQLiteStateDatabase(path=tmp_path / "state.sqlite", schema_version=1,
                             migrations=("CREATE TABLE sample (value TEXT);",)) as database:
        with database.borrow() as first:
            first.execute("INSERT INTO sample VALUES ('durable')")
        with database.borrow() as outer:
            assert outer is first
            with database.borrow() as inner:
                assert inner is not outer
                assert inner.execute("SELECT * FROM sample").fetchone()[0] == "durable"
        with pytest.raises(sqlite3.ProgrammingError):
            outer.execute("SELECT 1")
        with database.borrow() as unfinished:
            assert unfinished is inner
            unfinished.execute("BEGIN")
            unfinished.execute("DELETE FROM sample")
        with pytest.raises(sqlite3.ProgrammingError):
            unfinished.execute("SELECT 1")
        with pytest.raises(ValueError, match="取消操作"), database.borrow() as failed:
            assert failed.execute("SELECT * FROM sample").fetchone()[0] == "durable"
            raise ValueError("取消操作")
        with pytest.raises(sqlite3.ProgrammingError):
            failed.execute("SELECT 1")
        with database.borrow() as last:
            database.close()
    with pytest.raises(sqlite3.ProgrammingError):
        last.execute("SELECT 1")
    with pytest.raises(RuntimeError, match="状态库已关闭"), database.borrow():
        pytest.fail("关闭后不得接纳新借用")


def test_borrow_discards_replaced_file_identity(tmp_path, monkeypatch):
    path = tmp_path / "state.sqlite"
    with SQLiteStateDatabase(path=path, schema_version=1,
                             migrations=("CREATE TABLE sample (value TEXT);",)) as database:
        with database.borrow() as original:
            original.execute("SELECT 1")
        # Windows 上不能直接换掉使用中的文件，模拟同一位置出现不同文件身份。
        stat = Path.stat
        other = tmp_path / "other"
        other.touch()
        monkeypatch.setattr(Path, "stat", lambda self, **kw: stat(other if self == path else self, **kw))
        with database.borrow() as replacement:
            assert replacement is not original
            with pytest.raises(sqlite3.ProgrammingError):
                original.execute("SELECT 1")
