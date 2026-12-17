"""确认检查点存储升级只收缩重复选集和来源控制集合。"""

from app.services.infrastructure.rollout_context.storage.migrations.v44_sqlite_to_v45_sqlite import (
    upgrade_rollout_v44,
)
from tests.integration.backend.sessions.rollout_context.test_context_epoch_transition import (
    epoch_case as epoch_case,  # noqa: PLC0414 - 注入真实封存和检查点入口
)
from tests.integration.backend.sessions.rollout_context.test_context_epoch_transition import (
    epoch_db as epoch_db,  # noqa: PLC0414 - 测试使用独立的 SQLite 和 JSONL
)
from tests.support.rollout.context_registry import restore_rollout_v44


def test_checkpoint_storage_reuses_source_sets_and_preserves_checkpoint_payload(epoch_case):
    case = epoch_case
    case.load_snapshot()
    case.snapshot(case.prepare("before-checkpoint-storage-migration"))
    case.checkpoint("checkpoint-storage-first")
    case.checkpoint("checkpoint-storage-second")
    case.checkpoint("checkpoint-storage-third")
    connection = case.connection
    storage = case.saver._storage.storage
    index = storage.index_path(case.owner.session_id, thread_id=case.owner.thread_id)
    jsonl = index.with_name("rollout.jsonl")
    old_body = jsonl.read_bytes()
    old_ranges = connection.execute(
        "SELECT checkpoint_id,submitted_message_ranges_json FROM checkpoint_runtime ORDER BY checkpoint_id",
    ).fetchall()
    assert any(ranges != "[]" for _, ranges in old_ranges)
    with connection:
        restore_rollout_v44(connection)
    old_sources = connection.execute(
        "SELECT * FROM checkpoint_context_source_states ORDER BY checkpoint_id,source_id",
    ).fetchall()
    assert len({row[0] for row in old_sources}) >= 2
    upgrade_rollout_v44(connection, jsonl=jsonl)
    assert connection.execute("SELECT schema_version FROM database_meta").fetchone() == (45,)
    assert connection.execute(
        "SELECT * FROM checkpoint_context_source_entries ORDER BY checkpoint_id,source_id",
    ).fetchall() == old_sources
    assert connection.execute(
        "SELECT state_set_id FROM checkpoint_context_source_snapshots WHERE checkpoint_id IN (?,?) "
        "GROUP BY state_set_id HAVING state_set_id IS NOT NULL AND COUNT(*)=2",
        ("checkpoint-storage-second", "checkpoint-storage-third"),
    ).fetchone() is not None
    assert connection.execute(
        "SELECT checkpoint_id,submitted_message_ranges_json FROM checkpoints ORDER BY checkpoint_id",
    ).fetchall() == old_ranges
    assert jsonl.read_bytes() == old_body
