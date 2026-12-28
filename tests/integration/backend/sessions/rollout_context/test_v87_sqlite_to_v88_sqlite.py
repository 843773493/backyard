"""旧正文与索引成套发布，保留已发布 pending 消息的重试身份。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.core.checkpoint_config import build_checkpoint_config
from app.core.config_migration_guard import config_migration_marker
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ROLLOUT_SCHEMA_VERSION,
)
from configs.maintenance import runtime_logging_commit
from configs.maintenance.session_history import (
    ROLLOUT_STORAGE_JOURNAL,
    UnsupportedHistorySchemaError,
    preview_rollout_storage,
    validate_frozen_rollout_storage_target,
)
from tests.integration.backend.sessions.rollout_context.test_pending_message_references import (
    _descriptor,
    _pending_row,
)
from tests.integration.backend.sessions.rollout_context.test_rollout_checkpoint_saver import (
    SESSION_ID,
    _accept_user_execution,
    _checkpoint,
    _execution_scope,
)
from tests.support.rollout.context_registry import restore_rollout_v86


@pytest.fixture
def published_v86(tmp_path, session_bundle_factory):
    workspace = tmp_path / "workspace"
    sessions = workspace / ".bkyd/sessions"
    session_bundle_factory(sessions, SESSION_ID)
    with RolloutCheckpointSaver(sessions) as saver:
        thread = saver.forks.source.resolve_main_thread_owner(SESSION_ID).thread_id
        user = HumanMessage(content="旧消息", id="user")
        answer = AIMessage(content="保留待写入正文 Ω", id="answer")
        admission = _accept_user_execution(saver, SESSION_ID, thread, user, turn_id="migration-turn")
        index = saver._storage.storage.index_path(SESSION_ID, thread_id=thread)
        with _execution_scope(admission):
            root = saver.put(build_checkpoint_config(thread), _checkpoint("root", [user]), {}, {})
            saver.put_writes(root, [("messages", [answer])], "task", "model")
            saver.put(root, _checkpoint("child", [user, answer]), {}, {})
        body = index.with_name("rollout.jsonl").read_bytes()
        published = _pending_row(index)
        descriptor = _descriptor(saver, published)
        with closing(sqlite3.connect(index)) as connection, connection:
            restore_rollout_v86(connection)
            group = descriptor["write"]["values"][0]["reference"]["group"]
            for entry in group:
                entry[1], = connection.execute("SELECT content_hash FROM item_catalog WHERE item_id=?", (entry[0],)).fetchone()
            kind, blob, length, digest = saver._storage.storage._encode(descriptor)
            connection.execute(
                "UPDATE pending_writes SET serializer_name=?,value_blob=?,value_length=?,value_hash=? WHERE channel='messages'",
                ("canonical_message_write_v1:" + kind, blob, length, digest),
            )
    return workspace, index, root, admission, answer, body, published


def test_interruption_between_body_and_index_resumes_original_pair(published_v86, monkeypatch):
    workspace, index, root, admission, answer, body, published = published_v86
    jsonl = index.with_name("rollout.jsonl")
    journal = index.with_name(ROLLOUT_STORAGE_JOURNAL)
    # 断电遗留的未提交尾部只能留在备份，不能吸收为已提交正文。
    with jsonl.open("ab") as stream:
        stream.write(b'{"partial":')
    original = jsonl.read_bytes()
    plan = preview_rollout_storage(workspace)
    assert plan and [path for path, _ in plan.databases] == [index]
    assert jsonl.read_bytes() == original != body
    write = runtime_logging_commit.atomic_write

    def interrupt(path, data, mode):
        if path == index:
            raise OSError("索引切换前中断")
        write(path, data, mode)

    with monkeypatch.context() as patch, RolloutCheckpointSaver(workspace / ".bkyd/sessions") as saver:
        patch.setattr(runtime_logging_commit, "atomic_write", interrupt)
        with _execution_scope(admission), pytest.raises(OSError, match="索引切换前中断"):
            saver.get_tuple(root)
    assert jsonl.read_bytes() == body
    assert _pending_row(index)[0].startswith("canonical_message_write_v1:")
    receipt = json.loads(journal.read_bytes())
    assert receipt["state"] == "applying"
    backup = Path(receipt["backup_root"])
    assert (backup / "db-0.before.jsonl").read_bytes() == original
    for missing_pair in (receipt["assets"][1:], receipt["assets"][:1]):
        with pytest.raises(UnsupportedHistorySchemaError, match="正文"):
            validate_frozen_rollout_storage_target(journal, {**receipt, "assets": missing_pair})
    with (
        RolloutCheckpointSaver(workspace / ".bkyd/sessions") as saver,
        saver._storage.storage.read_connection(SESSION_ID, admission.thread_id, stable_metadata=True) as connection,
    ):
        assert connection.execute("SELECT schema_version FROM database_meta").fetchone()[0] == 86
    assert json.loads(journal.read_bytes()) == receipt
    for _ in range(2):
        with RolloutCheckpointSaver(workspace / ".bkyd/sessions") as saver, _execution_scope(admission):
            assert saver.get_tuple(root).pending_writes == [("task", "messages", [answer])]
            saver.put_writes(root, [("messages", [answer])], "task", "model")
            assert _pending_row(index) == published
        assert jsonl.read_bytes() == body
        assert not any(path.exists() for path in (journal, config_migration_marker(index), config_migration_marker(jsonl)))
        assert list(backup.parent.iterdir()) == [backup]
    with closing(sqlite3.connect(index)) as connection:
        assert connection.execute("SELECT schema_version, rollout_format_version FROM database_meta").fetchone() == (
            ROLLOUT_SCHEMA_VERSION, 5,
        )
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("damage", ["digest", "schema", "intermediate"])
def test_reject_unverifiable_v86_before_publication(published_v86, damage):
    workspace, index, root, admission, *_ = published_v86
    jsonl = index.with_name("rollout.jsonl")
    with closing(sqlite3.connect(index)) as connection, connection:
        if damage == "digest":
            connection.execute("UPDATE item_catalog SET content_hash=?", ("0" * 64,))
        elif damage == "schema":
            connection.execute("ALTER TABLE execution_queue RENAME COLUMN composer_root_assembly_id TO invalid_column")
        else:
            connection.execute("UPDATE database_meta SET schema_version=87")
        connection.commit()
        assert connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    original = index.read_bytes(), jsonl.read_bytes()
    if damage == "digest":
        with (
            RolloutCheckpointSaver(workspace / ".bkyd/sessions") as saver, _execution_scope(admission),
            pytest.raises(ValueError, match="目录身份或摘要不符"),
        ):
            saver.get_tuple(root)
    else:
        with pytest.raises((ValueError, UnsupportedHistorySchemaError), match="v86|v87"):
            preview_rollout_storage(workspace)
    assert (index.read_bytes(), jsonl.read_bytes()) == original
    assert not index.with_name(ROLLOUT_STORAGE_JOURNAL).exists()
