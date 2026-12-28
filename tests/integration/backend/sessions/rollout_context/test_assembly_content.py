"""共享assembly内容的真实prepare/seal、冷读、损坏及显式旧库升级。"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import zstandard

from app.core.exceptions import NotFoundError
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.services.infrastructure.rollout_context.assembly import content_store
from app.services.infrastructure.rollout_context.assembly.content_store import (
    load_snapshot,
    pack_snapshot_manifest,
    read_snapshot_manifest,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_key,
)
from app.services.infrastructure.rollout_context.assembly.reader import (
    read_committed_assembly_manifest,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime import detail_store
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    DetailUnavailableError,
)
from app.services.infrastructure.rollout_context.storage import (
    rollout_maintenance_owner,
)
from app.services.infrastructure.rollout_context.storage.catalog.context_notices import (
    context_notice_metadata,
)
from app.services.infrastructure.rollout_context.storage.migrations.assembly.content_dag_through_v56 import (
    expand_snapshot_content,
)
from app.services.infrastructure.rollout_context.storage.migrations.v42_sqlite_to_v86_sqlite import (
    upgrade_rollout_v42_to_v86,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ASSEMBLY_CONTENT_SCHEMA_SQL,
)
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.rollout_context._channel_version_fixtures import (
    restore_schema21,
)
from tests.integration.backend.sessions.rollout_context.test_context_production_prefix import (
    production_context as production_context,  # noqa: PLC0414 - 复用真实prepare链
)
from tests.support.e2e_control.harness import E2ETestControlHarness
from tests.support.rollout.context_registry import (
    mutate_seal_projection,
    restore_rollout_v42,
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)
from tests.support.rollout.detail_payloads import DetailPayload

pytestmark = pytest.mark.parametrize("registry_db", ["protected"], indirect=True)


def test_ordinary_adoption_checks_frame_and_rejects_replay_tail(production_context):
    saver, session, thread, connection, _, prepare = production_context
    snapshot = prepare("ordinary-frame")["snapshot"]
    raw, = connection.execute(
        "SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (snapshot.assembly_id,),
    ).fetchone()
    assert raw.startswith(b"AA01")
    assert saver.get_context_assembly(session, thread, assembly_id=snapshot.assembly_id) == snapshot
    before = connection.total_changes
    with pytest.raises(ValueError, match="压缩清单损坏"):
        read_snapshot_manifest(raw[:-1] + bytes([raw[-1] ^ 1]))
    unchecked = zstandard.ZstdCompressor(write_checksum=False).compress(canonical_json_bytes(read_snapshot_manifest(raw)))
    with pytest.raises(ValueError, match="压缩清单损坏"):
        read_snapshot_manifest(b"AA01" + len(unchecked).to_bytes(4, "big") + unchecked)
    with pytest.raises(ValueError, match="普通采用不能附带"):
        read_snapshot_manifest(raw + b"replay")
    with pytest.raises(ValueError, match="普通采用不能附带"):
        pack_snapshot_manifest({**read_snapshot_manifest(raw), "_replay": b"replay"})
    assert connection.total_changes == before


@pytest.mark.parametrize("damage", ["latest", "link", "owner"])
def test_retry_chain_rejects_changed_dispatch_evidence(production_context, damage):
    saver, session, thread, connection, _, prepare = production_context
    snapshot = prepare("retry-chain")["snapshot"]
    assembly_id = snapshot.assembly_id
    previous = None
    for attempt, call_id in enumerate((snapshot.model_call_id, "middle", "last"), 1):
        saver.register_model_call(
            session, thread_id=thread, execution_id=snapshot.execution_id, model_call_id=call_id,
            attempt=attempt, provider="marker-provider", assembly_id=assembly_id,
            retry_of_model_call_id=previous, dispatch_state="dispatched",
        )
        if attempt < 3:
            saver.update_model_call_outcome(
                session, thread_id=thread, model_call_id=call_id, outcome="failed", dispatch_state="failed",
            )
        previous = call_id
    assert saver.get_context_assembly(session, thread, assembly_id=assembly_id) == snapshot
    with connection:
        if damage == "latest":
            connection.execute("UPDATE context_assemblies SET model_call_id=? WHERE assembly_id=?",
                               (snapshot.model_call_id, assembly_id))
        elif damage == "link":
            connection.execute("UPDATE model_calls SET retry_of_model_call_id=? WHERE model_call_id='last'",
                               (snapshot.model_call_id,))
        else:
            connection.execute("UPDATE model_calls SET thread_id='foreign' WHERE assembly_id=?", (assembly_id,))
    before = connection.total_changes
    with pytest.raises(RuntimeError, match="source-mismatch"):
        read_committed_assembly_manifest(connection, session, thread, assembly_id=assembly_id)
    with pytest.raises(RuntimeError, match="source-mismatch"):
        saver.get_context_assembly(session, thread, assembly_id=assembly_id)
    assert connection.total_changes == before


def test_context_markers_follow_dispatched_versions_without_loading_bodies(production_context, monkeypatch, tmp_path):
    saver, session, thread, connection, manager, prepare = production_context
    snapshots = []
    for attempt, revision in enumerate(("instructions:1", "instructions:1", "instructions:2", "instructions:1"), 1):
        if attempt > 2:
            manager.observe("instruction:R01", "基础规则第二版" if attempt == 3 else "基础规则第一版", revision=revision)
        snapshot = prepare(f"marker-version-{attempt}", exact_replay=True)["snapshot"]
        saver.register_model_call(session, thread_id=thread, execution_id=snapshot.execution_id,
            model_call_id=snapshot.model_call_id, attempt=attempt, provider="marker-provider",
            assembly_id=snapshot.assembly_id, dispatch_state="ready" if attempt == 1 else "dispatched")
        if attempt == 1:
            assert context_notice_metadata(connection, snapshot.active_view_id,
                turn_ids=[snapshot.turn_id], execution_ids=[]) == []
            saver.update_model_call_outcome(session, thread_id=thread, model_call_id=snapshot.model_call_id,
                outcome="unknown", dispatch_state="dispatched")
        if attempt == 3:
            saver.update_model_call_outcome(session, thread_id=thread, model_call_id=snapshot.model_call_id,
                outcome="failed", dispatch_state="failed")
        snapshots.append(snapshot)
    # 同一冻结请求的真实重试绑定不应产生第二组标记。
    saver.update_model_call_outcome(session, thread_id=thread, model_call_id=snapshot.model_call_id,
        outcome="failed", dispatch_state="failed")
    saver.register_model_call(session, thread_id=thread, execution_id=snapshot.execution_id,
        model_call_id="marker-version-retry", retry_of_model_call_id=snapshot.model_call_id,
        attempt=5, provider="marker-provider", assembly_id=snapshot.assembly_id, dispatch_state="dispatched")

    def forbidden(*args, **kwargs):
        raise AssertionError("标记元数据不得读取正文或恢复 assembly")

    def explicit_markers_only(action, table, _column, _database, _trigger):
        if action == sqlite3.SQLITE_READ and table == "context_assembly_ranges":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with monkeypatch.context() as patch:
        patch.setattr(content_store, "load_snapshot", forbidden)
        connection.set_authorizer(explicit_markers_only)
        try:
            rows = context_notice_metadata(connection, snapshots[-1].active_view_id,
                turn_ids=[snapshots[-1].turn_id], execution_ids=[])
        finally:
            connection.set_authorizer(None)
    assert [(row.model_call_id, row.source_revision) for row in rows] == [
        (snapshots[0].model_call_id, "instructions:1"),
        (snapshots[2].model_call_id, "instructions:2"),
        (snapshots[3].model_call_id, "instructions:1"),
    ]
    assert rows[0].anchor == "before_user_message"
    assert [row.anchor for row in rows[1:]] == ["before_model_call", "before_model_call"]
    assert rows[1].before_item_id is None
    assert rows[1].anchor_ordinal > rows[0].anchor_ordinal

    # 从真实旧结构进入原迁移链，经过 v65 时按每次派发的原 view 补算标记。
    jsonl = tmp_path / "rollout.jsonl"
    jsonl.write_bytes(saver._storage.storage.jsonl_path(session, thread_id=thread).read_bytes())
    with closing(sqlite3.connect(tmp_path / "index.sqlite")) as candidate:
        connection.backup(candidate)
        with candidate:
            restore_rollout_v42(candidate)
        assert "context_notice_projection" not in {row[1] for row in candidate.execute("PRAGMA table_info(model_calls)")}
        upgrade_rollout_v42_to_v86(candidate, jsonl=jsonl)
        assert context_notice_metadata(candidate, snapshots[-1].active_view_id,
            turn_ids=[snapshots[-1].turn_id], execution_ids=[]) == rows


@pytest.fixture
def canonical_files(monkeypatch):
    opened = []
    open_path = Path.open

    def observe_open(path, *args, **kwargs):
        stream = open_path(path, *args, **kwargs)
        if path.name == "rollout.jsonl" and sys._getframe(1).f_code.co_filename == content_store.__file__:
            opened.append(stream)
        return stream

    monkeypatch.setattr(Path, "open", observe_open)
    return opened


@pytest.fixture
def shared_assemblies(production_context):
    saver, session, thread, connection, manager, prepare = production_context
    tools = ToolSetSnapshot(selection_revision=sha256_jcs("shared-tools"), tools=({
        "type": "function", "function": {"name": "read_file", "description": "不可变工具定义。" * 100,
                                         "parameters": {"type": "object"}},
    },))
    first = prepare("shared-first", exact_replay=True, supplier=lambda: tools)["snapshot"]
    second = prepare("shared-second", exact_replay=True, supplier=lambda: tools)["snapshot"]
    yield saver, session, thread, connection, manager, first, second


def test_prepare_shares_tools_and_frozen_prefix_then_cold_reads_without_current_sources(
    shared_assemblies, canonical_files,
):
    saver, session, thread, connection, manager, first, second = shared_assemblies
    blobs = [connection.execute("SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (s.assembly_id,)).fetchone()[0] for s in (first, second)]
    assert all(isinstance(blob, bytes) for blob in blobs)
    assert len(blobs[0]) < len(canonical_json_bytes(first.to_dict()))
    # 当前源改变后，历史请求仍使用原封存，不能重新调用producer猜测旧输入。
    manager.observe("instruction:R01", "当前规则已经改变", revision="instructions:changed")
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        for original in (first, second):
            restored = cold.get_context_assembly(session, thread, assembly_id=original.assembly_id)
            restored.validate_hashes()
            assert restored.to_dict() == original.to_dict()
    assert canonical_files == []


def test_cold_assembly_fetches_snapshot_body_once(shared_assemblies, monkeypatch, request):
    saver, session, thread, connection, _manager, first, _second = shared_assemblies
    body_reads = 0

    def observe_read(action, table, column, _database, _trigger):
        nonlocal body_reads
        if action == sqlite3.SQLITE_READ and (table, column) == ("context_assemblies", "snapshot_json"):
            body_reads += 1
        return sqlite3.SQLITE_OK

    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        connect = cold._storage.storage._connect

        def observed_connection(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_authorizer(observe_read)
            return db

        monkeypatch.setattr(cold._storage.storage, "_connect", observed_connection)
        restored = cold.get_context_assembly(session, thread, assembly_id=first.assembly_id)
        assert restored.to_dict() == first.to_dict()
    body_bytes = connection.execute(
        "SELECT length(CAST(snapshot_json AS BLOB)) FROM context_assemblies WHERE assembly_id=?",
        (first.assembly_id,),
    ).fetchone()[0]
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    (context.artifacts_dir / "cold-snapshot-body-reads.json").write_text(
        json.dumps({"snapshot_bytes": body_bytes, "body_column_reads": body_reads}, indent=2), encoding="utf-8",
    )
    # header 只消费标量；整份历史正文只交给 registry 读取与校验一次。
    assert body_reads == 1


def test_contribution_cold_read_uses_only_selected_frozen_detail(shared_assemblies, monkeypatch):
    saver, session, thread, connection, manager, first, _second = shared_assemblies
    contribution_id = "source-full:instruction:R01:instructions:1"
    manager.observe("instruction:R01", "已修改的当前来源不能替代历史", revision="instructions:changed")
    before = connection.execute("SELECT snapshot_json FROM context_assemblies ORDER BY rowid").fetchall()
    reads = []

    def metadata_only(action, table, column, _database, _trigger):
        if action == sqlite3.SQLITE_READ and (
            (table, column) == ("context_assemblies", "snapshot_json")
        ):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        connect = cold._storage.storage._connect
        read = cold._detail_store._read_payload

        def observed_connection(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_authorizer(metadata_only)
            return db

        def observed_detail(ref, **kwargs):
            reads.append(ref)
            return read(ref, **kwargs)

        monkeypatch.setattr(cold._storage.storage, "_connect", observed_connection)
        monkeypatch.setattr(cold._detail_store, "_read_payload", observed_detail)
        assert cold.read_context_contribution(
            session, thread, historical_owner=(session, thread),
            assembly_id=first.assembly_id, contribution_id=contribution_id,
        ) == "基础规则第一版"
    expected = next(entry.detail_ref for entry in first.selection if entry.included
                    and entry.contribution_id == contribution_id)
    assert reads == [expected]
    assert connection.execute("SELECT snapshot_json FROM context_assemblies ORDER BY rowid").fetchall() == before


def test_retained_contribution_remains_readable_after_gc_retention(shared_assemblies, monkeypatch):
    saver, session, thread, _connection, _manager, first, _second = shared_assemblies
    cutoff = datetime.now(UTC) + timedelta(days=31)

    class AfterRetention(datetime):
        @classmethod
        def now(cls, tz=None):
            return cutoff.astimezone(tz)

    monkeypatch.setattr(detail_store, "datetime", AfterRetention)
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        assert cold.gc_context_plan_details(session, thread, expired_before=cutoff) == ()
        assert cold.read_context_contribution(
            session, thread, historical_owner=(session, thread),
            assembly_id=first.assembly_id, contribution_id="source-full:instruction:R01:instructions:1",
        ) == "基础规则第一版"


@pytest.mark.parametrize("damage", ["owner", "excluded", "version", "protected", "oversized", "missing", "corrupt", "content_hash"])
def test_contribution_read_rejects_invalid_binding_or_body_without_repair(shared_assemblies, damage):
    saver, session, thread, connection, _manager, first, _second = shared_assemblies
    contribution_id = "source-full:instruction:R01:instructions:1"
    selection = next(entry for entry in first.selection if entry.included and entry.contribution_id == contribution_id)
    record = saver._storage.assemblies.get_context_plan_detail(session, thread, detail_ref=selection.detail_ref)
    target = DetailPayload.for_owner(saver._detail_store, record.detail_ref)
    owner = (session, thread)
    expected = "source-mismatch"
    errors = (ValueError, KeyError, DetailUnavailableError)
    if damage == "owner":
        owner = (session, "other-thread")
    elif damage == "excluded":
        mutate_seal_projection(connection,"UPDATE context_assembly_selections SET included=0,source_cut_position_kind=NULL,source_cut_item_id=NULL WHERE assembly_id=? AND contribution_id=?",
                           (first.assembly_id, contribution_id))
        expected = "没有可见的封存贡献"
        errors = (NotFoundError,)
    elif damage == "version":
        mutate_seal_projection(connection,"UPDATE context_assembly_contributions SET source_revision='changed' WHERE assembly_id=? AND contribution_id=?",
                           (first.assembly_id, contribution_id))
    elif damage in {"protected", "oversized"}:
        field, value = ("protection", "protected") if damage == "protected" else ("content_length", 8 * 1024 * 1024 + 1)
        for table in ("context_assembly_contributions", "context_assembly_selections"):
            mutate_seal_projection(connection,f"UPDATE {table} SET {field}=? WHERE assembly_id=? AND contribution_id=?",
                               (value, first.assembly_id, contribution_id))
        # detail_ref 的 SQL key 由原 owner 编码，不从正文或当前来源重建。
        connection.execute(f"UPDATE context_plan_details SET {field}=? WHERE detail_ref=?", (value, detail_ref_key(record.detail_ref)))
        if damage == "protected":
            connection.execute("UPDATE context_plan_details SET sensitive=1 WHERE detail_ref=?", (detail_ref_key(record.detail_ref),))
        expected = "受保护" if damage == "protected" else "8 MiB"
    elif damage == "missing":
        target.replace(None)
        expected = "正文缺失"
    elif damage == "corrupt":
        target.replace(b"{}")
        expected = "manifest"
    else:
        mutate_seal_projection(connection,"UPDATE context_assembly_contributions SET content_hash=? WHERE assembly_id=? AND contribution_id=?",
                           (sha256_jcs("different-body"), first.assembly_id, contribution_id))
    connection.commit()
    before = connection.execute("SELECT * FROM context_assembly_contributions ORDER BY assembly_id,contribution_ordinal").fetchall()
    with (RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold,
          pytest.raises(errors, match=expected)):
        cold.read_context_contribution(session, thread, historical_owner=owner,
                                       assembly_id=first.assembly_id, contribution_id=contribution_id)
    assert connection.execute("SELECT * FROM context_assembly_contributions ORDER BY assembly_id,contribution_ordinal").fetchall() == before


@pytest.fixture
def assembly_control(shared_assemblies, tmp_path):
    saver, session, thread, _connection, _manager, first, second = shared_assemblies
    control = E2ETestControlHarness(tmp_path / "control")
    try:
        control.bind_trace_root("owner", saver._storage.storage.root(session, thread_id=thread))
        yield control, {
            "action": "read_assemblies", "name": "owner", "relative_path": "index.sqlite",
            "session_id": session, "thread_id": thread,
            "model_call_ids": [second.model_call_id, first.model_call_id],
        }
    finally:
        control.close()


def test_browser_observer_materializes_frozen_snapshots_and_preserves_raw_bytes(
    assembly_control, shared_assemblies,
):
    control, request = assembly_control
    _saver, _session, _thread, connection, manager, first, second = shared_assemblies
    raw = dict(connection.execute("SELECT model_call_id,snapshot_json FROM context_assemblies"))
    manager.observe("instruction:R01", "当前规则不属于历史请求", revision="instructions:changed")

    observed = control._dispatch(request)

    assert [row["call"] for row in observed] == request["model_call_ids"]
    for row, original in zip(observed, (second, first), strict=True):
        assert bytes.fromhex(row["bytes"]) == raw[original.model_call_id]
        assert canonical_json_bytes(row["snapshot"]) == canonical_json_bytes(original.to_dict())
    assert dict(connection.execute("SELECT model_call_id,snapshot_json FROM context_assemblies")) == raw


@pytest.mark.parametrize("scope", ["session_id", "thread_id"])
def test_browser_observer_rejects_other_owner_without_rewriting_history(
    assembly_control, shared_assemblies, scope,
):
    control, request = assembly_control
    _saver, _session, _thread, connection, _manager, _first, _second = shared_assemblies
    before = connection.execute("SELECT * FROM context_assemblies ORDER BY assembly_id").fetchall()
    with pytest.raises(LookupError, match="当前SessionThread缺少sealed assembly"):
        control._dispatch({**request, scope: "other-owner"})
    assert connection.execute("SELECT * FROM context_assemblies ORDER BY assembly_id").fetchall() == before


def test_browser_observer_exposes_missing_content_without_repair(assembly_control, shared_assemblies):
    control, request = assembly_control
    _saver, _session, _thread, connection, _manager, first, _second = shared_assemblies
    raw = connection.execute("SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (first.assembly_id,)).fetchone()[0]
    manifest = read_snapshot_manifest(raw)
    manifest["_replay"] = b"broken"
    connection.execute("UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?",
                       (pack_snapshot_manifest(manifest), first.assembly_id))
    connection.commit()
    before = connection.execute("SELECT snapshot_json FROM context_assemblies ORDER BY rowid").fetchall()

    with pytest.raises(ValueError, match="assembly content 精确正文损坏"):
        control._dispatch(request)

    assert connection.execute("SELECT snapshot_json FROM context_assemblies ORDER BY rowid").fetchall() == before


def test_schema21_upgrade_preserves_historical_jcs_hashes_and_jsonl(shared_assemblies):
    saver, session, thread, connection, _manager, _first, _second = shared_assemblies
    restore_schema21(connection)
    old = connection.execute("SELECT assembly_id,snapshot_json FROM context_assemblies ORDER BY assembly_id").fetchall()
    jsonl = saver._storage.storage.jsonl_path(session, thread_id=thread)
    before = jsonl.read_bytes()
    saver._storage.storage.migrate_schema(thread, session_id=session, to_version=22,
                                         migration_name="assembly_shared_content", migration_sql=ASSEMBLY_CONTENT_SCHEMA_SQL)
    rebuilt = []
    for key, raw in connection.execute("SELECT assembly_id,snapshot_json FROM context_assemblies ORDER BY assembly_id"):
        manifest = json.loads(raw)
        assert manifest.pop("_storage_format") == "assembly_content_v1"
        rebuilt.append((key, canonical_json_bytes(expand_snapshot_content(connection, manifest)).decode()))
    assert rebuilt == old
    assert jsonl.read_bytes() == before
    assert connection.execute("SELECT schema_version,database_state FROM database_meta").fetchone() == (22, "active")


def test_interrupted_content_migration_restores_old_manifest_and_backup(shared_assemblies, monkeypatch):
    saver, session, thread, connection, _manager, _first, _second = shared_assemblies
    restore_schema21(connection)
    old = connection.execute("SELECT * FROM context_assemblies ORDER BY assembly_id").fetchall()
    migrate = rollout_maintenance_owner.migrate_assembly_content

    def interrupted(db):
        migrate(db)
        raise RuntimeError("内容迁移已转引用后中断")

    monkeypatch.setattr(rollout_maintenance_owner, "migrate_assembly_content", interrupted)
    with pytest.raises(RuntimeError, match="转引用后中断"):
        saver._storage.storage.migrate_schema(thread, session_id=session, to_version=22,
                                             migration_name="assembly_shared_content", migration_sql=ASSEMBLY_CONTENT_SCHEMA_SQL)
    assert connection.execute("SELECT * FROM context_assemblies ORDER BY assembly_id").fetchall() == old
    assert connection.execute("SELECT schema_version,database_state FROM database_meta").fetchone() == (21, "recovery_required")
    assert connection.execute("SELECT name FROM sqlite_master WHERE name='assembly_content_nodes'").fetchone() is None
    assert list(saver._storage.storage.root(session, thread_id=thread).glob("index.sqlite.migration-*.backup"))


def test_packed_replay_restores_independent_json_fields(shared_assemblies):
    _saver, _session, _thread, connection, _manager, first, _second = shared_assemblies
    raw = connection.execute("SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (first.assembly_id,)).fetchone()[0]
    decoded = load_snapshot(connection, raw)
    original = canonical_json_bytes(decoded["tool_set_refs"])
    decoded["tool_snapshot"][0]["function"]["description"] = "只编辑这个字段"
    assert canonical_json_bytes(decoded["tool_set_refs"]) == original
    assert canonical_json_bytes(load_snapshot(connection, raw)) == canonical_json_bytes(first.to_dict())


def test_seal_failure_rolls_back_packed_assembly(production_context, monkeypatch):
    from app.services.infrastructure.rollout_context.assembly import sealing

    saver, session, thread, connection, _manager, prepare = production_context
    first = prepare("before-failed-publish")["snapshot"]
    assemblies = connection.execute("SELECT * FROM context_assemblies ORDER BY assembly_id").fetchall()
    bind = sealing.bind_sealed_registration

    def interrupted(db, seal, *, snapshot_blob):
        bind(db, seal, snapshot_blob=snapshot_blob)
        raise RuntimeError("封存节点发布前中断")

    monkeypatch.setattr(sealing, "bind_sealed_registration", interrupted)
    with pytest.raises(RuntimeError, match="封存节点发布前中断"):
        prepare("failed-publish")
    assert connection.execute("SELECT * FROM context_assemblies ORDER BY assembly_id").fetchall() == assemblies
    assert saver.get_context_assembly(session, thread, assembly_id=first.assembly_id).to_dict() == first.to_dict()
