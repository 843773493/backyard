"""共享记忆的可见性和提交条件通过真实 SQLite 验证。"""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from app.core.sqlite_state import SQLiteStateDatabase, load_sql
from app.domain.agent_memory import HistoryMemory, MemorySource
from app.schemas.internal_v2.agent_memory import MemoryTarget
from app.services.infrastructure.agent_memory.store import (
    AgentMemoryStore,
    DerivedMemory,
    MemoryEvidence,
    MemoryWriteConflict,
)
from configs.maintenance.startup import prepare_startup_migrations


@pytest.fixture
def memory_home(tmp_path):
    with closing(AgentMemoryStore(tmp_path)) as writer, closing(AgentMemoryStore(tmp_path)) as observer:
        yield writer, observer


def test_v1_memory_upgrade_preserves_entries_and_settles_withdrawal_before_publication(tmp_path):
    schema = load_sql("app.services.infrastructure.agent_memory", "schema.sql")
    with closing(SQLiteStateDatabase(path=tmp_path / "state/agent-memory.sqlite", schema_version=1, migrations=(schema,),
                                     allow_shared_processes=True)) as old, closing(old.connection()) as connection:
        connection.execute("INSERT INTO memory_entries(memory_id,audience,edited_text) VALUES ('existing','','原用户记忆')")
    source = MemorySource("gateway-b", "workspace-b", "session-b", "thread-b")
    other = MemorySource("gateway-a", "workspace-a", "session-a", "thread-a")
    action, actor, workspace = "delayed-action", "gateway-a", "workspace-c"
    entries = (HistoryMemory(source, "route-b", "boundary-b", "已经失效的来源"),
               HistoryMemory(other, None, "boundary-a", "仍有效的来源"))
    startup = {"backyard_home": tmp_path, "gateway_root": tmp_path / "state/gateway", "project_root": Path.cwd()}
    before = prepare_startup_migrations(**startup, preview=True)
    assert before["agent_memory"]["state"] == "migration_required"
    assert not list((tmp_path / "state").glob("agent-memory.sqlite.v1-*.bak"))
    assert prepare_startup_migrations(**startup)["agent_memory"]["state"] == "completed"
    assert "agent_memory" not in prepare_startup_migrations(**startup)
    [backup] = (tmp_path / "state").glob("agent-memory.sqlite.v1-*.bak")
    with closing(sqlite3.connect(backup)) as original:
        assert original.execute("SELECT version FROM schema_migrations").fetchall() == [(1,)]
        assert original.execute("SELECT memory_id,edited_text FROM memory_entries").fetchall() == [("existing", "原用户记忆")]
    with closing(AgentMemoryStore(tmp_path)) as store:
        store.retire_forwarded_publication(workspace, actor, action, source)
    with closing(AgentMemoryStore(tmp_path)) as store:
        revision = store.publish_history(action, workspace_id=workspace, actor=actor, entries=entries, audience_workspace_id=None)
        assert store.forwarded_publication_revision(workspace, actor, action) == revision
        with pytest.raises(MemoryWriteConflict):
            store.retire_forwarded_publication(workspace, "other-gateway", action, other)
        store.retire_forwarded_publication(workspace, actor, action, source)
        assert store.publish_history(action, workspace_id=workspace, actor=actor, entries=entries,
                                     audience_workspace_id=None) == revision
        assert {entry.text for entry in store.read_view(workspace).entries} == {"原用户记忆", "仍有效的来源"}


def test_frozen_write_route_is_owned_by_the_origin_workspace(memory_home):
    writer, observer = memory_home
    target = MemoryTarget(gateway_id="gateway_" + "c" * 32, workspace_id="00000000-0000-4000-8000-000000000001",
                          connection_id="route-c")
    operation = "remember-preference"
    assert writer.write_route(operation, "same-input", target, origin_workspace_id="workspace-a") == target
    assert observer.delivery_target(operation, origin_workspace_id="workspace-a") == target
    assert observer.delivery_target(operation, origin_workspace_id="workspace-b") is None
    with pytest.raises(MemoryWriteConflict):
        observer.write_route(operation, "same-input", origin_workspace_id="workspace-b")


def test_memory_receipt_is_atomic_and_edits_survive_extraction_retry(memory_home):
    writer, observer = memory_home
    source = MemorySource("gateway", "first-workspace", "session", "thread")
    proof = (MemoryEvidence("item", "content-version"),)
    initial = writer.extraction_receipt(source)
    assert initial.revision == 0
    saved = writer.submit_extraction(
        source, expected_revision=initial.revision, input_id="input", policy_id="policy",
        candidates=(DerivedMemory("communication", "优先展示实际结果", proof),), audience_workspace_id=None,
    )
    base = observer.read_view("second-workspace")
    entry, = base.entries
    assert observer.extraction_receipt(source) == saved
    assert observer.read_view("first-workspace") == base

    with pytest.raises(ValueError, match="迟到"):
        observer.submit_extraction(
            source, expected_revision=initial.revision, input_id="stale", policy_id="policy",
            candidates=(), audience_workspace_id=None,
        )
    empty = observer.submit_extraction(
        source, expected_revision=saved.revision, input_id="empty", policy_id="policy",
        candidates=(), audience_workspace_id=None,
    )
    assert writer.extraction_receipt(source) == empty
    assert writer.read_view("second-workspace") == base

    corrected = writer.edit(entry.memory_id, workspace_id="first-workspace", text="优先展示用户可验证的实际结果")
    assert corrected == observer.read(entry.memory_id, workspace_id="second-workspace")
    updated = writer.submit_extraction(
        source, expected_revision=empty.revision, input_id="later", policy_id="policy",
        candidates=(DerivedMemory("communication", "模型重新提炼", proof),), audience_workspace_id=None,
    )
    assert observer.read(entry.memory_id, workspace_id="second-workspace") == corrected
    writer.edit(entry.memory_id, workspace_id="first-workspace", text=None)
    writer.submit_extraction(
        source, expected_revision=updated.revision, input_id="later-again", policy_id="policy",
        candidates=(DerivedMemory("communication", "已撤回的内容", proof),), audience_workspace_id=None,
    )
    assert not observer.read_view("second-workspace").entries


def test_source_invalidation_withdraws_only_its_audience_filtered_entries(memory_home):
    writer, observer = memory_home
    source = MemorySource("gateway", "local-workspace", "session", "thread")
    independent = writer.create("用户独立保存的记忆", workspace_id=None)
    published = writer.submit_extraction(
        source, expected_revision=0, input_id="bounded", policy_id="policy",
        candidates=(DerivedMemory("workspace", "仅原工作区可用", (MemoryEvidence("item", "version"),)),),
        audience_workspace_id=source.workspace_id,
    )
    assert set(observer.read_view(source.workspace_id).entries) > {independent}
    assert observer.read_view("other-workspace").entries == (independent,)
    writer.invalidate_local_history(workspace_id=source.workspace_id, session_id=source.session_id, thread_id=source.thread_id)
    assert observer.read_view(source.workspace_id).entries == (independent,)
    invalid = observer.extraction_receipt(source)
    assert invalid.revision > published.revision and invalid.input_id is None
    with pytest.raises(ValueError, match="迟到"):
        observer.submit_extraction(
            source, expected_revision=published.revision, input_id="before-invalidation",
            policy_id="policy", candidates=(), audience_workspace_id=source.workspace_id,
        )


def test_source_rewind_withdraws_only_entries_depending_on_the_replaced_evidence(memory_home):
    writer, observer = memory_home
    source = MemorySource("gateway", "workspace", "session", "thread")
    retained = MemoryEvidence("original", "unchanged")
    replaced = MemoryEvidence("rewound", "old")
    published = writer.submit_extraction(
        source, expected_revision=0, input_id="before-rewind", policy_id="policy",
        candidates=(
            DerivedMemory("retained", "仍有原文证据", (retained,)),
            DerivedMemory("replaced", "依赖被回退内容", (retained, replaced)),
        ),
        audience_workspace_id=None,
    )
    base = {entry.text: entry.memory_id for entry in observer.read_view("workspace").entries}
    assert set(base) == {"仍有原文证据", "依赖被回退内容"}

    writer.invalidate_local_history(
        workspace_id=source.workspace_id, session_id=source.session_id, thread_id=source.thread_id,
        evidence=((replaced.item_id, replaced.version),),
    )
    view, = observer.read_view("workspace").entries
    assert view.memory_id == base["仍有原文证据"]
    assert observer.extraction_receipt(source).input_id is None
    with pytest.raises(ValueError, match="迟到"):
        observer.submit_extraction(
            source, expected_revision=published.revision, input_id="stale",
            policy_id="policy", candidates=(), audience_workspace_id=None,
        )


def test_history_publication_reuses_original_receipt_and_keeps_extraction_separate(memory_home):
    writer, observer = memory_home
    local = MemorySource("gateway", "workspace", "s1", "t1")
    remote = MemorySource("remote-gateway", "remote-workspace", "s2", "t2")
    entries = (
        HistoryMemory(local, None, "local-boundary", "本地工作约定"),
        HistoryMemory(remote, "connection", "remote-boundary", "远端工作约定"),
    )
    revision = writer.publish_history("run", workspace_id="workspace", audience_workspace_id="workspace", entries=entries)
    assert observer.history_publication_revision("run") == revision
    original = observer.read_view("workspace")
    assert {entry.text for entry in original.entries} == {"本地工作约定", "远端工作约定"}
    assert not observer.read_view("remote-workspace").entries
    assert observer.extraction_receipt(local).revision == observer.extraction_receipt(remote).revision == 0
    assert observer.publish_history("run", workspace_id="workspace", audience_workspace_id="workspace", entries=entries[::-1]) == revision
    with pytest.raises(ValueError, match="受众"):
        observer.publish_history("run", workspace_id="workspace", audience_workspace_id=None, entries=entries)
    assert observer.read_view("workspace") == original
    owner = {"workspace_id": local.workspace_id, "session_id": local.session_id, "thread_id": local.thread_id}
    assert writer.begin_local_history_recheck(local.workspace_id, local.session_id, local.thread_id)
    assert {entry.text for entry in observer.read_view("workspace").entries} == {"远端工作约定"}
    (memory_id, boundary), = writer.pending_history_publications(**owner)
    assert boundary == "local-boundary"
    writer.invalidate_local_history(**owner, evidence=(), invalidated_publications=(memory_id,))
    assert {entry.text for entry in observer.read_view("workspace").entries} == {"远端工作约定"}
    assert observer.publish_history("run", workspace_id="workspace", audience_workspace_id="workspace", entries=entries) == revision
    assert {entry.text for entry in observer.read_view("workspace").entries} == {"远端工作约定"}
