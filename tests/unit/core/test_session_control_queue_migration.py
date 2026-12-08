"""已授权 dev v20→v21：固定来源通信 DDL、记录保护与事务回滚。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from app.core.config_migration_guard import (
    config_migration_marker,
    require_settled_config_migration,
)
from app.core.session_control_store.migrations.v20_sqlite_to_v21_sqlite import (
    upgrade_control_v20,
)
from configs.maintenance import session_history

# 冻结来源 cecd06d38778a28d7ec0de4eef66a3446fa2eb17 的真实 DDL；不从现行结构倒造来源。
_SOURCE_SQL = """
CREATE TABLE IF NOT EXISTS communication_outbox (
    send_operation_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    source_gateway_id TEXT NOT NULL,
    source_workspace_id TEXT NOT NULL,
    source_thread_id TEXT NOT NULL,
    communication_id TEXT NOT NULL UNIQUE,
    target_gateway_id TEXT NOT NULL,
    target_workspace_id TEXT NOT NULL,
    target_session_id TEXT NOT NULL,
    target_thread_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('question', 'reply', 'progress', 'result')),
    reply_to_communication_id TEXT,
    payload_hash TEXT NOT NULL,
    content TEXT NOT NULL CHECK(length(trim(content)) > 0),
    delivery_policy TEXT NOT NULL,
    request_id TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'accepted', 'routing', 'target_accepted', 'execution_bound',
        'terminal', 'failed', 'cancelled')),
    latest_receipt TEXT,
    abort_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((kind = 'reply') = (reply_to_communication_id IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS communication_inbox (
    communication_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    source_gateway_id TEXT NOT NULL,
    source_workspace_id TEXT NOT NULL,
    source_session_id TEXT NOT NULL,
    source_thread_id TEXT NOT NULL,
    target_gateway_id TEXT NOT NULL,
    target_workspace_id TEXT NOT NULL,
    target_thread_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('question', 'reply', 'progress', 'result')),
    reply_to_communication_id TEXT,
    payload_hash TEXT NOT NULL,
    content TEXT NOT NULL CHECK(length(trim(content)) > 0),
    delivery_policy TEXT NOT NULL,
    request_id TEXT NOT NULL,
    admission_id TEXT NOT NULL UNIQUE,
    wakeup_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'target_accepted', 'execution_bound', 'terminal', 'failed', 'cancelled')),
    job_id TEXT,
    execution_id TEXT,
    turn_id TEXT,
    admission_claim_owner TEXT,
    admission_claim_generation INTEGER,
    last_error TEXT,
    terminal_outcome TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((kind = 'reply') = (reply_to_communication_id IS NOT NULL)),
    CHECK ((admission_claim_owner IS NULL) = (admission_claim_generation IS NULL)),
    CHECK (admission_claim_generation IS NULL OR admission_claim_generation >= 1),
    CHECK ((job_id IS NULL) = (execution_id IS NULL)),
    CHECK (job_id IS NULL OR state IN ('execution_bound', 'terminal'))
);
"""


@pytest.fixture
def source() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(":memory:")
    connection.executescript(_SOURCE_SQL)
    connection.execute("CREATE TABLE retained (id INTEGER PRIMARY KEY, value TEXT)")
    connection.execute("INSERT INTO retained VALUES (7,'会话记录')")
    connection.execute("PRAGMA user_version=20")
    connection.commit()
    yield connection
    connection.close()


def test_upgrade_preserves_records_and_installs_current_constraints(source: sqlite3.Connection) -> None:
    upgrade_control_v20(source)
    assert source.execute("PRAGMA user_version").fetchone()[0] == 21
    assert source.execute("SELECT * FROM retained").fetchall() == [(7, "会话记录")]
    for table in ("communication_inbox", "communication_outbox"):
        columns = {row[1] for row in source.execute(f"PRAGMA table_info({table})")}
        assert "queue_dispatch_policy" in columns
        assert "delivery_policy" not in columns
        ddl = source.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
        assert "queue_dispatch_policy IN ('after_execution','after_execution_interrupt')" in ddl
    with pytest.raises(ValueError, match="只接受 v20"):
        upgrade_control_v20(source)


def test_second_table_failure_rolls_back_whole_conversion(source: sqlite3.Connection) -> None:
    def deny_drop_inbox(action: int, name: str | None, *_args: object) -> int:
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_DROP_TABLE and name == "communication_inbox" else sqlite3.SQLITE_OK
    source.set_authorizer(deny_drop_inbox)
    with pytest.raises(sqlite3.DatabaseError):
        upgrade_control_v20(source)
    source.set_authorizer(None)
    assert source.execute("PRAGMA user_version").fetchone()[0] == 20
    for table in ("communication_inbox", "communication_outbox"):
        assert "delivery_policy" in {row[1] for row in source.execute(f"PRAGMA table_info({table})")}


def test_nonempty_communication_rejected_before_any_write(source: sqlite3.Connection) -> None:
    columns = [row[1] for row in source.execute("PRAGMA table_info(communication_outbox)") if row[3] or row[5]]
    values = {column: "value" for column in columns}
    values.update(kind="question", state="accepted", delivery_policy="after_turn")
    source.execute(f"INSERT INTO communication_outbox ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})", tuple(values[c] for c in columns))
    source.commit()
    with pytest.raises(ValueError, match="通信账本非空"):
        upgrade_control_v20(source)
    assert source.execute("PRAGMA user_version").fetchone()[0] == 20
    assert source.execute("SELECT count(*) FROM communication_outbox").fetchone()[0] == 1


def test_interrupted_publish_points_to_same_explicit_recovery(tmp_path: Path) -> None:
    target = tmp_path / "workspace.sqlite"
    journal = tmp_path / ".session-queue-dispatch-migration.json"
    journal.write_text(json.dumps({"action": "session-history", "state": "applying", "workspaces": [str(tmp_path)]}))
    config_migration_marker(target).write_text(json.dumps({"journal": str(journal)}))
    with pytest.raises(RuntimeError, match="--queue-dispatch.*--restore"):
        require_settled_config_migration(target)


def test_publish_rejects_source_changed_during_candidate_conversion(
    source: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / ".boxteam/session-control.sqlite"
    target.parent.mkdir()
    with closing(sqlite3.connect(target)) as original:
        source.backup(original)
        assert original.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)

        def convert(candidate: sqlite3.Connection) -> None:
            upgrade_control_v20(candidate)
            before = target.read_bytes()
            with original:
                original.execute("UPDATE retained SET value='转换期间写入'")
            assert target.read_bytes() == before

        plan = session_history.SessionHistoryPlan(tmp_path, ((target, convert),), ())
        monkeypatch.setattr(session_history, "preview_queue_dispatch", lambda _workspace: plan)
        with pytest.raises(RuntimeError, match="外部修改"):
            session_history.migrate_session_history(tmp_path, queue_dispatch=True)
        assert original.execute("PRAGMA user_version").fetchone()[0] == 20
        assert original.execute("SELECT value FROM retained").fetchone()[0] == "转换期间写入"
