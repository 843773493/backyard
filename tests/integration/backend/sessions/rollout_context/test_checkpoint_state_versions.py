"""非 messages 状态版本的复用、碰撞、冷读和旧库迁移。"""

from __future__ import annotations

import hashlib
import sqlite3

import pytest
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from app.core.checkpoint_config import build_checkpoint_config
from app.domain.itemized.hashing import sha256_jcs
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    HistoricalNamespaceBinding,
)
from app.services.infrastructure.rollout_context.storage.schema_channel_versions import (
    CHANNEL_VALUES_MIGRATION_SQL,
)
from tests.integration.backend.sessions.rollout_context._channel_version_fixtures import (
    restore_schema19,
)
from tests.integration.backend.sessions.rollout_context.test_rollout_checkpoint_saver import (
    SESSION_ID,
    _accept_user_execution,
    _checkpoint,
    _execution_scope,
)


class CountingSerializer(JsonPlusSerializer):
    def __init__(self):
        super().__init__()
        self.large_writes = 0

    def dumps_typed(self, obj):
        if isinstance(obj, dict) and "large_version_probe" in obj:
            self.large_writes += 1
        return super().dumps_typed(obj)


@pytest.fixture
def version_case(tmp_path, session_bundle_factory):
    sessions = tmp_path / "sessions"
    session_bundle_factory(sessions, SESSION_ID)
    serde = CountingSerializer()
    saver = RolloutCheckpointSaver(sessions, serde=serde)
    thread = saver.forks.source.resolve_main_thread_owner(SESSION_ID).thread_id
    user = HumanMessage(content="验证不可变状态版本", id="state-version-user")
    admission = _accept_user_execution(saver, SESSION_ID, thread, user, turn_id="state-version-turn")
    index = saver._storage.storage.root(SESSION_ID, thread_id=thread) / "index.sqlite"
    return saver, serde, admission, user, index


def _put(case, parent, name, value, *, version="v1", changed=False):
    saver, _serde, _admission, user, _index = case
    checkpoint = _checkpoint(name, [user], state=value)
    checkpoint["channel_versions"]["state"] = version
    return saver.put(parent, checkpoint, {"source": "unit"}, {"state": version} if changed else {})


@pytest.mark.parametrize("include_messages", [True, False])
def test_child_checkpoint_reads_parent_in_its_only_writer(version_case, monkeypatch, include_messages):
    saver, _serde, admission, user, _index = version_case
    storage = saver._storage.storage
    connections = []
    connect = storage._connect

    def track(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connections.append(connection)
        return connection

    with _execution_scope(admission):
        root = _put(version_case, build_checkpoint_config(admission.thread_id), "parent", 1, changed=True)
        checkpoint = _checkpoint("child", [user], state=2)
        del checkpoint["channel_versions"]["messages"]
        checkpoint["updated_channels"] = ["state"]
        if not include_messages:
            del checkpoint["channel_values"]["messages"]
        with monkeypatch.context() as patch:
            patch.setattr(storage, "_connect", track)
            child = saver.put(root, checkpoint, {"source": "unit"}, {"state": "child"})
        assert len(connections) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connections[0].execute("SELECT 1")
        cold = RolloutCheckpointSaver(storage.sessions_dir)
        parent = cold.get_tuple(root).checkpoint
        assert parent["channel_versions"] == {"messages": "parent", "state": "v1"}
        restored = cold.get_tuple(child)
        assert restored.checkpoint["channel_versions"] == {"messages": "parent", "state": "child"}
        assert restored.checkpoint["channel_values"] == {**parent["channel_values"], "state": 2}


def test_inherited_channels_share_one_read_and_validate_every_body(version_case, monkeypatch):
    saver, _, admission, user, index = version_case
    storage = saver._storage.storage
    connect = storage._connect
    reads = []

    def trace(sql):
        if sql.startswith("SELECT") and "checkpoint_state_values" in sql:
            reads.append(sql)

    def track(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(trace)
        return connection

    channels = {f"state_{i}": {"data": i} for i in range(12)}
    with _execution_scope(admission):
        root = saver.put(build_checkpoint_config(admission.thread_id), _checkpoint("base", [user], **channels),
                         {}, dict.fromkeys(channels, "base"))
        child = _checkpoint("child", [user], **channels)
        child["channel_versions"].update(dict.fromkeys(channels, "base"))
        with monkeypatch.context() as patch:
            patch.setattr(storage, "_connect", track)
            next_head = saver.put(root, child, {}, {})
        assert len(reads) == 1
        with sqlite3.connect(index) as connection:
            connection.execute("UPDATE checkpoint_state_values SET value_hash='broken' WHERE channel_name='state_9'")
        child["id"] = "rejected"
        with pytest.raises(RuntimeError, match="BLOB 校验失败: state_9"):
            saver.put(next_head, child, {}, {})
        with sqlite3.connect(index) as connection:
            assert connection.execute("SELECT count(*) FROM checkpoints WHERE checkpoint_id='rejected'").fetchone() == (0,)


@pytest.mark.parametrize("rich_value", [False, True])
def test_unchanged_version_has_one_body_and_one_serialization_after_reopen(version_case, rich_value):
    saver, serde, admission, _user, index = version_case
    value = {"large_version_probe": ["正文 Ω" * 1000], "optional": None}
    if rich_value:
        value["summary_message"] = HumanMessage(content="摘要正文 Ω" * 1000, id="state-summary")
    with _execution_scope(admission):
        root = _put(version_case, build_checkpoint_config(admission.thread_id), "version-root", value, changed=True)
        child = _put(version_case, root, "version-child", value)
        # 用新对象与冷 saver 继续；不能依赖对象地址或进程缓存。
        saver = RolloutCheckpointSaver(saver._storage.storage.sessions_dir, serde=serde)
        cold_case = (saver, *version_case[1:])
        cold_value = {**value, "large_version_probe": list(value["large_version_probe"])}
        if rich_value:
            cold_value["summary_message"] = value["summary_message"].model_copy(deep=True)
        latest = _put(cold_case, child, "version-cold", cold_value)
        assert serde.large_writes == 1
        restored = saver.get_tuple(latest)
        assert restored.checkpoint["channel_values"]["state"] == value
        restored.checkpoint["channel_values"]["state"]["large_version_probe"].append("只修改已读对象")
        assert saver.get_tuple(latest).checkpoint["channel_values"]["state"] == value
    with sqlite3.connect(index) as connection:
        assert connection.execute("SELECT count(*) FROM checkpoint_state_values WHERE channel_name='state'").fetchone() == (1,)
        assert connection.execute("SELECT count(DISTINCT value_id),count(*) FROM checkpoint_channels WHERE channel_name='state'").fetchone() == (1, 3)


@pytest.mark.parametrize("changed", [False, True])
def test_same_version_rejects_in_place_mutation_atomically(version_case, changed):
    saver, _serde, admission, _user, index = version_case
    value = {"large_version_probe": ["原正文"]}
    with _execution_scope(admission):
        root = _put(version_case, build_checkpoint_config(admission.thread_id), "mutation-root", value, changed=True)
        canonical = index.with_name("rollout.jsonl").read_bytes()
        value["large_version_probe"].append("原地篡改")
        with pytest.raises(ValueError, match="同版本异内容"):
            _put(version_case, root, "mutation-rejected", value, changed=changed)
        assert saver.get_tuple(root).checkpoint["channel_values"]["state"] == {"large_version_probe": ["原正文"]}
        assert index.with_name("rollout.jsonl").read_bytes() == canonical
    with sqlite3.connect(index) as connection:
        assert connection.execute("SELECT count(*) FROM checkpoints WHERE checkpoint_id='mutation-rejected'").fetchone() == (0,)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_new_version_declaration_must_match_checkpoint_atomically(version_case, asynchronous):
    saver, _serde, admission, user, index = version_case
    value = {"large_version_probe": ["已提交正文"]}
    with _execution_scope(admission):
        root = _put(version_case, build_checkpoint_config(admission.thread_id), "declaration-root", value, changed=True)
        canonical = index.with_name("rollout.jsonl").read_bytes()
        checkpoint = _checkpoint("declaration-rejected", [user], state=value)
        checkpoint["channel_versions"]["state"] = "v1"
        with pytest.raises(ValueError, match="new_versions 与 channel_versions 不一致"):
            if asynchronous:
                await saver.aput(root, checkpoint, {"source": "unit"}, {"state": "v2"})
            else:
                saver.put(root, checkpoint, {"source": "unit"}, {"state": "v2"})
        assert saver.get_tuple(root).checkpoint["channel_values"]["state"] == value
        assert index.with_name("rollout.jsonl").read_bytes() == canonical
        # 相同checkpoint幂等重入也必须校验声明，不能由重试捷径绕过。
        with pytest.raises(ValueError, match="new_versions 与 channel_versions 不一致"):
            saver.put(root, saver.get_tuple(root).checkpoint, {"source": "unit"}, {"state": "v2"})
    with sqlite3.connect(index) as connection:
        assert connection.execute("SELECT count(*) FROM checkpoints WHERE checkpoint_id='declaration-rejected'").fetchone() == (0,)


@pytest.mark.parametrize("collision", [False, True])
def test_schema19_upgrade_deduplicates_or_rejects_conflicting_history(version_case, collision):
    saver, _serde, admission, _user, index = version_case
    value = {"large_version_probe": ["旧库正文"]}
    with _execution_scope(admission):
        root = _put(version_case, build_checkpoint_config(admission.thread_id), "migration-root", value, changed=True)
        _put(version_case, root, "migration-child", value)
    with sqlite3.connect(index) as connection:
        restore_schema19(connection)
        if collision:
            serializer, blob = JsonPlusSerializer().dumps_typed({"large_version_probe": ["冲突正文"]})
            connection.execute("UPDATE checkpoint_channels SET serializer_name=?,value_blob=?,value_length=?,value_hash=? "
                               "WHERE checkpoint_id='migration-child' AND channel_name='state'",
                               (serializer, blob, len(blob), hashlib.sha256(blob).hexdigest()))
            connection.commit()
    arguments = {"session_id": SESSION_ID, "to_version": 20, "migration_name": "checkpoint_state_versions", "migration_sql": CHANNEL_VALUES_MIGRATION_SQL}
    if collision:
        with pytest.raises(ValueError, match="同版本异内容"):
            saver._storage.storage.migrate_schema(admission.thread_id, **arguments)
        with sqlite3.connect(index) as connection:
            assert connection.execute("SELECT schema_version,database_state FROM database_meta").fetchone() == (19, "recovery_required")
            assert connection.execute("SELECT count(*) FROM checkpoint_channels WHERE channel_name='state'").fetchone() == (2,)
    else:
        saver._storage.storage.migrate_schema(admission.thread_id, **arguments)
        with sqlite3.connect(index) as connection:
            assert connection.execute("SELECT schema_version FROM database_meta").fetchone() == (20,)
            (value_id, serializer, body), = connection.execute(
                "SELECT value_id,serializer_name,value_blob FROM checkpoint_state_values WHERE channel_name='state'",
            )
            assert JsonPlusSerializer().loads_typed((serializer, body)) == value
            assert connection.execute(
                "SELECT checkpoint_id,value_id FROM checkpoint_channels WHERE channel_name='state' ORDER BY checkpoint_id",
            ).fetchall() == [("migration-child", value_id), ("migration-root", value_id)]


def test_reference_cannot_switch_to_another_authorized_historical_owner(version_case):
    saver, _serde, admission, _user, index = version_case
    with _execution_scope(admission):
        root = _put(version_case, build_checkpoint_config(admission.thread_id), "owner-root", {"large_version_probe": ["当前正文"]}, changed=True)
        with sqlite3.connect(index) as connection:
            binding = HistoricalNamespaceBinding(
                SESSION_ID, "thr_00000000400070008000000000000999", "backyard://history/source", "source-rollout", "source-snapshot",
            )
            connection.execute("INSERT INTO history_namespace_bindings VALUES (?,?,?,?,?,?)", (*binding.to_dict().values(), sha256_jcs(binding.to_dict())))
            result = connection.execute(
                "INSERT INTO checkpoint_state_values(session_id,thread_id,checkpoint_ns,channel_name,channel_version,serializer_name,value_blob,value_length,value_hash) "
                "SELECT ?,?,checkpoint_ns,channel_name,channel_version,serializer_name,value_blob,value_length,value_hash "
                "FROM checkpoint_state_values WHERE channel_name='state'", (binding.session_id, binding.thread_id),
            )
            connection.execute("UPDATE checkpoint_channel_bindings SET value_id=? WHERE checkpoint_sequence=(SELECT control_sequence FROM checkpoints WHERE checkpoint_id='owner-root') AND channel_name='state'", (result.lastrowid,))
            connection.commit()
        with pytest.raises(RuntimeError, match="版本引用不匹配"):
            saver.get_tuple(root)


def test_equal_channel_version_remains_isolated_between_namespaces(version_case):
    saver, _serde, admission, _user, index = version_case
    expected = {"left": {"large_version_probe": ["左侧正文"]}, "right": {"large_version_probe": ["右侧正文"]}}
    with _execution_scope(admission):
        heads = {
            namespace: _put(version_case, build_checkpoint_config(admission.thread_id, checkpoint_ns=namespace),
                            f"namespace-{namespace}", value, changed=True)
            for namespace, value in expected.items()
        }
        cold = RolloutCheckpointSaver(saver._storage.storage.sessions_dir)
        for namespace, config in heads.items():
            assert cold.get_tuple(config).checkpoint["channel_values"]["state"] == expected[namespace]
    with sqlite3.connect(index) as connection:
        assert connection.execute("SELECT checkpoint_ns,channel_version FROM checkpoint_state_values WHERE channel_name='state' ORDER BY checkpoint_ns").fetchall() == [("left", "v1"), ("right", "v1")]


def test_gc_preserves_every_checkpoint_version_and_rejects_corrupt_reference(version_case):
    from app.services.infrastructure.rollout_context.storage.catalog.unreferenced_content import (
        collect_unreferenced_content,
    )

    saver, _serde, admission, _user, index = version_case
    first = {"large_version_probe": ["历史版本一" * 100]}
    second = {"large_version_probe": ["历史版本二" * 100]}
    with _execution_scope(admission):
        root = _put(version_case, build_checkpoint_config(admission.thread_id), "gc-root", first, changed=True)
        child = _put(version_case, root, "gc-child", second, version="v2", changed=True)
    with sqlite3.connect(index) as connection:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            assert collect_unreferenced_content(connection)["state_values"] == 0
        assert connection.execute("SELECT count(*) FROM checkpoint_state_values WHERE channel_name='state'").fetchone() == (2,)
        with _execution_scope(admission):
            assert saver.get_tuple(root).checkpoint["channel_values"]["state"] == first
            assert saver.get_tuple(child).checkpoint["channel_values"]["state"] == second
        with connection:
            connection.execute("UPDATE checkpoint_state_values SET value_hash='corrupt' WHERE channel_name='state' AND channel_version='v1'")
        before = connection.execute("SELECT * FROM checkpoint_state_values ORDER BY value_id").fetchall()
        with pytest.raises(RuntimeError, match="BLOB 校验失败"), connection:
            connection.execute("BEGIN IMMEDIATE")
            collect_unreferenced_content(connection)
        assert connection.execute("SELECT * FROM checkpoint_state_values ORDER BY value_id").fetchall() == before
