"""真实 SQLite 连接上的查询预算、故障归因与嵌套清理。"""

import sqlite3
from contextlib import closing

import pytest

from app.services.infrastructure.rollout_context.storage.catalog.read_budget import read_budget

_LONG = "WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<10000) SELECT sum(i) FROM n"
_TOOL = "SELECT catalog_tool_call_id('m','call')"


@pytest.fixture
def database(tmp_path):
    with closing(sqlite3.connect(tmp_path / "catalog.db", timeout=0)) as connection:
        yield connection


@pytest.mark.parametrize("first", ["cpu", "wall"])
def test_nested_clocks_restore_previous_scope(database, first):
    now = {"cpu": 0, "wall": 0}
    with read_budget(database, 1, "wall", clock=lambda: now["wall"], tool_ids=True):
        with pytest.raises(TimeoutError, match=first) as caught:
            with read_budget(database, 1, "cpu", clock=lambda: now["cpu"], tool_ids=True):
                now[first] = 2
                database.execute(_LONG)
        assert caught.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
        now[first] = 0
        assert database.execute(_TOOL).fetchone() == ("call",)
        now["wall"] = 2
        with pytest.raises(TimeoutError, match="wall"):
            with read_budget(database, 10, "later", clock=lambda: now["wall"]):
                pytest.fail("短语句也应在执行前中止")
    with pytest.raises(sqlite3.OperationalError):
        database.execute(_TOOL)
    assert database.execute(_LONG).fetchone() == (50005000,)


def test_inner_deadline_and_prepare_failure(database):
    now = 0
    with read_budget(database, 20, "outer", clock=lambda: now):
        with pytest.raises(TimeoutError, match="inner"):
            with read_budget(database, 5, "inner", clock=lambda: now):
                now = 6
                database.execute(_LONG)
        assert database.execute(_LONG).fetchone() == (50005000,)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        with read_budget(database, 10, "prepare", clock=lambda: now, tool_ids=True):
            database.execute("SELECT * FROM missing")
    with pytest.raises(sqlite3.OperationalError):
        database.execute(_TOOL)


def test_external_interrupt_and_late_lock_are_not_timeouts(database, tmp_path):
    now = 0
    with pytest.raises(sqlite3.OperationalError) as caught:
        with read_budget(database, 1, "deadline", clock=lambda: now):
            database.create_function("external_interrupt", 0, database.interrupt)
            database.execute("SELECT external_interrupt()").fetchall()
    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
    with closing(sqlite3.connect(tmp_path / "catalog.db")) as blocker:
        blocker.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError) as caught:
            with read_budget(database, 1, "deadline", clock=lambda: now):
                now = 2
                database.execute("SELECT * FROM sqlite_master").fetchall()
        assert caught.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
    assert database.execute(_LONG).fetchone() == (50005000,)
