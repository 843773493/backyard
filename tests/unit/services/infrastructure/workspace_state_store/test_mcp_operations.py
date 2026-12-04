"""旧 v14 库升级与操作意图的事务、唯一性和终态 fence。"""

from __future__ import annotations

from contextlib import closing

import pytest

from app.core.sqlite_state import SQLiteStateDatabase
from app.services.infrastructure.mcp.operation_store import McpConnectionOperationStore
from app.services.infrastructure.workspace_state_store import (
    _WORKSPACE_MIGRATIONS,
    WorkspaceStateStore,
)


@pytest.fixture
def operation_store(workspace_root):
    database = SQLiteStateDatabase(
        path=workspace_root / ".boxteam/state/workspace.sqlite", schema_version=14, migrations=_WORKSPACE_MIGRATIONS[:14],
    )
    with closing(database.connection()) as connection:
        connection.execute("INSERT INTO config_source_layers(config_key, config_version, payload_json, layer_revision, source_generation, presence, uri, layer_digest, updated_at) VALUES ('original', 1, '{}', 1, 1, 'present', NULL, 'old-digest', '2026-10-27')")
    database.close()
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        assert store.diagnostics().schema_version == len(_WORKSPACE_MIGRATIONS)
        with closing(store.connection()) as connection:
            assert connection.execute("SELECT layer_digest FROM config_source_layers WHERE config_key = 'original'").fetchone()[0] == "old-digest"
        yield McpConnectionOperationStore(store), store
    finally:
        store.close()


def test_active_connection_aliases_and_terminal_replay_are_durable(operation_store):
    operations, store = operation_store
    request = {"operation_id": "first", "connection_id": "workspace:server", "server_id": "server", "action": "connect", "configuration_ref": "config-v1", "deadline": 9999999999}
    original, created = operations.begin(**request)
    assert created
    joined, created = operations.begin(**{**request, "operation_id": "second"})
    assert not created and joined == original
    with pytest.raises(RuntimeError, match="相反操作"):
        operations.begin(**{**request, "operation_id": "disconnect", "action": "disconnect"})
    with pytest.raises(ValueError, match="不同连接意图"):
        operations.begin(**{**request, "connection_id": "another-workspace:server"})
    complete = operations.advance("first", status="succeeded", stage="complete")
    # 晚回调不能改写终态，即使原配置已改变，两个 intent 都返回同一原事实。
    assert operations.advance("first", status="waiting_user", stage="authorization") == complete
    cold = McpConnectionOperationStore(store)
    assert cold.get("second") == complete
    replay, created = cold.begin(**{**request, "operation_id": "second", "configuration_ref": "config-v2"})
    assert replay == complete and not created
    next_operation, created = cold.begin(**{**request, "operation_id": "third", "action": "disconnect"})
    assert created and next_operation.operation_id == "third" and len(cold.active()) == 1


def test_failure_reason_survives_alias_refresh_and_late_callback(operation_store):
    operations, store = operation_store
    request = {"operation_id": "failure", "connection_id": "workspace:server", "server_id": "server",
               "action": "connect", "configuration_ref": "config-v1", "deadline": 9999999999}
    operations.begin(**request)
    operations.begin(**{**request, "operation_id": "alias"})
    failure = operations.advance("failure", status="failed", stage="initialize", error_code="ConnectionError",
                                 error_message="连接被目标拒绝")
    assert operations.advance("failure", status="succeeded", stage="complete") == failure
    refreshed = McpConnectionOperationStore(store).get("alias")
    assert refreshed.error_code == "ConnectionError" and refreshed.error_message == "连接被目标拒绝"


def test_v26_rows_keep_missing_reason_after_original_owner_upgrade(workspace_root):
    database = SQLiteStateDatabase(path=workspace_root / ".boxteam/state/workspace.sqlite",
                                   schema_version=26, migrations=_WORKSPACE_MIGRATIONS[:26])
    with closing(database.connection()) as connection:
        connection.execute("INSERT INTO mcp_connection_operations VALUES ('old', 'connection', 'server', 'connect', 'ref', 'failed', 'catalog', 1, 2, 3, 'ConnectionError')")
        connection.execute("INSERT INTO mcp_connection_operation_aliases VALUES ('old', 'old')")
    database.close()
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        operation = McpConnectionOperationStore(store).get("old")
        assert operation.error_code == "ConnectionError" and operation.error_message is None
        assert store.diagnostics().schema_version == len(_WORKSPACE_MIGRATIONS)
    finally:
        store.close()


def test_latest_connection_lookup_cost_does_not_grow_with_history(operation_store, monkeypatch):
    operations, store = operation_store
    original = store.connection
    work = 0

    def count() -> int:
        nonlocal work
        work += 1
        return 0

    def tracked():
        connection = original()
        connection.set_progress_handler(count, 1)
        return connection

    def append_history(connection, prefix, start, stop):
        connection.executemany(
            "INSERT INTO mcp_connection_operations VALUES (?, ?, ?, 'connect', 'ref', 'succeeded', 'complete', 1, 1, 2, NULL, NULL)",
            ((f"{prefix}-{index}", f"workspace:{prefix}", prefix) for index in range(start, stop)),
        )

    with closing(original()) as connection:
        append_history(connection, "active", 0, 1)
        append_history(connection, "hidden", 0, 1)

    monkeypatch.setattr(store, "connection", tracked)
    assert [item.operation_id for item in operations.latest(("workspace:active", "workspace:missing"))] == ["active-0"]
    baseline = work
    with closing(original()) as connection:
        append_history(connection, "hidden", 1, 10_000)
        append_history(connection, "active", 1, 10_000)
    work = 0
    assert [item.operation_id for item in operations.latest(("workspace:active", "workspace:missing"))] == ["active-9999"]
    assert work <= baseline + 4
