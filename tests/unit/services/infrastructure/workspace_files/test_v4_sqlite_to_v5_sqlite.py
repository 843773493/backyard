import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest

from app.core.session_lifecycle_gate import OperationHolderGate
from app.services.infrastructure.workspace_files.store import WorkspaceFileStore


@pytest.fixture
def v4_store(tmp_path):
    workspace_id = str(uuid4())
    with closing(WorkspaceFileStore(tmp_path, workspace_id)) as store:
        path = store.path
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP INDEX file_transfers_recent")
        db.execute("DROP INDEX file_transfers_actor_recent")
        db.execute("CREATE TABLE events (event_id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL)")
        db.execute("INSERT INTO events(payload) VALUES ('prior-notification')")
        db.execute("INSERT INTO directories VALUES ('key', 'uri', 7, 'signature', 1)")
        db.execute("PRAGMA user_version=4")
    return tmp_path, workspace_id, path


async def test_v4_waits_for_owner_then_preserves_state_and_backup(v4_store):
    workspace, workspace_id, path = v4_store
    holder = OperationHolderGate(workspace / ".boxteam/sessions", namespace="workspace_files")
    async with holder.lock_for(workspace_id):
        with pytest.raises(RuntimeError, match="旧运行实例持有"):
            WorkspaceFileStore(workspace, workspace_id)
        assert list(path.parent.glob("*.bak")) == []

    with closing(sqlite3.connect(path)) as writer:
        # 保持连接打开，确保备份覆盖已提交但尚未 checkpoint 的 WAL。
        with writer:
            writer.execute("UPDATE directories SET revision=8")
        with closing(WorkspaceFileStore(workspace, workspace_id)) as store, store.transaction() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 5
            assert db.execute("SELECT revision FROM directories").fetchone()[0] == 8
            names = {row[0] for row in db.execute("SELECT name FROM sqlite_schema")}
            assert "events" not in names
            assert {"file_transfers_recent", "file_transfers_actor_recent"} <= names
    backup, = path.parent.glob("workspace-files.sqlite.v4-*.bak")
    with closing(sqlite3.connect(backup)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (4,)
        assert db.execute("SELECT payload FROM events").fetchone() == ("prior-notification",)
        assert db.execute("SELECT revision FROM directories").fetchone() == (8,)
    with closing(WorkspaceFileStore(workspace, workspace_id)):
        assert list(path.parent.glob("*.bak")) == [backup]
