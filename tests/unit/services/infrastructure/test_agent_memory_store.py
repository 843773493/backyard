"""用真实 SQLite 核对两种记忆库的身份、事务和发布回执。"""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from app.core.sqlite_state import SQLiteStateDatabase
from app.core.workspace_identity import (
    load_or_create_workspace_id,
    workspace_identity_path,
)
from app.domain.agent_memory import HistoryMemory, MemorySource
from app.gateway.credentials import load_or_create_gateway_id
from app.schemas.internal_v2.agent_memory import (
    HistoryMemoryContribution,
    MemoryMutation,
    MemoryRoute,
    MemoryTarget,
)
from app.services.infrastructure.agent_memory.store import (
    _MIGRATIONS,
    PERSONAL_DATABASE,
    WORKSPACE_DATABASE,
    AgentMemoryStore,
    DerivedMemory,
    MemoryEvidence,
    MemoryWriteConflict,
    history_contribution_id,
    plan_memory_upgrade,
)
from configs.maintenance.startup import prepare_startup_migrations


@pytest.fixture
def startup(tmp_path):
    return {"backyard_home": tmp_path, "gateway_root": tmp_path / "state/gateway", "project_root": Path.cwd()}


@pytest.fixture
def workspace_stores(tmp_path):
    with (closing(AgentMemoryStore.workspace(tmp_path, "workspace")) as writer,
          closing(AgentMemoryStore.workspace(tmp_path, "workspace")) as observer):
        yield writer, observer


@pytest.fixture
def empty_v2_home(tmp_path, startup):
    path = tmp_path / PERSONAL_DATABASE
    gateway = load_or_create_gateway_id(startup["gateway_root"] / "identity.json")
    with SQLiteStateDatabase(path=path, schema_version=2, migrations=_MIGRATIONS[:2]):
        pass
    return path, gateway


def test_startup_migrates_empty_insiders_memory_once(tmp_path, startup, empty_v2_home):
    path, gateway = empty_v2_home
    original = path.read_bytes()
    assert prepare_startup_migrations(**startup, preview=True)["agent_memory"]["state"] == "migration_required"
    with pytest.raises(RuntimeError, match="停写升级"):
        AgentMemoryStore.personal(tmp_path, gateway)
    assert path.read_bytes() == original
    assert not list(path.parent.glob("*.bak"))
    assert prepare_startup_migrations(**startup, preview=False)["agent_memory"]["state"] == "completed"
    with closing(AgentMemoryStore.personal(tmp_path, gateway)) as store:
        assert not store.read_view().entries
        store.create("升级后个人记忆")
    assert "agent_memory" not in prepare_startup_migrations(**startup, preview=False)
    with closing(AgentMemoryStore.personal(tmp_path, gateway)) as store:
        assert store.read_view().entries[0].text == "升级后个人记忆"
    backup, = path.parent.glob("agent-memory.sqlite.v2-*.bak")
    with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall() == [(1,), (2,)]
        assert not db.execute("SELECT 1 FROM memory_entries").fetchall()


@pytest.mark.parametrize(("table", "values"), [
    ("memory_write_receipts", "'actor','op','workspace','input','{}'"),
    ("history_publication_early_withdrawals", "'actor','action','workspace','source'"),
])
def test_empty_memory_upgrade_rechecks_late_facts(startup, empty_v2_home, table, values):
    path, gateway = empty_v2_home
    plan = plan_memory_upgrade(path, "home", lambda: gateway)
    assert plan is not None
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute(f"INSERT INTO {table} VALUES ({values})")
    with pytest.raises(RuntimeError, match=table):
        plan.commit(lambda: gateway)
    with pytest.raises(RuntimeError, match=table):
        prepare_startup_migrations(**startup, preview=True)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (2,)
        assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (1,)
    assert not list(path.parent.glob("*.bak"))


def test_empty_memory_upgrade_requires_original_structure_and_owner(startup, empty_v2_home):
    path, gateway = empty_v2_home
    with pytest.raises(RuntimeError, match="混合库"):
        plan_memory_upgrade(path, "workspace", lambda: "workspace")
    plan = plan_memory_upgrade(path, "home", lambda: gateway)
    assert plan is not None
    with pytest.raises(RuntimeError, match="预检后发生变化"):
        plan.commit(lambda: "another")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE memory_entries ADD COLUMN unknown TEXT")
    with pytest.raises(RuntimeError, match="结构不符"):
        prepare_startup_migrations(**startup, preview=False)
    assert not list(path.parent.glob("*.bak"))


@pytest.mark.parametrize("version", [1, 2, 4])
def test_memory_mixed_or_unknown_database_never_claimed(tmp_path, startup, version):
    path = tmp_path / PERSONAL_DATABASE
    migrations = (*_MIGRATIONS[:2], "SELECT 1;", "SELECT 1;")[:version]
    with (closing(SQLiteStateDatabase(path=path, schema_version=version, migrations=migrations)) as old,
          closing(old.connection()) as connection):
        connection.execute("INSERT INTO memory_entries(memory_id,audience,edited_text) VALUES ('old','project','原文')")
    original = path.read_bytes()
    reason = "混合库" if version < 3 else "版本未知"
    for preview in (True, False):
        with pytest.raises(RuntimeError, match=reason):
            prepare_startup_migrations(**startup, preview=preview)
    with pytest.raises(RuntimeError, match=reason):
        AgentMemoryStore.personal(tmp_path, "gateway")
    assert path.read_bytes() == original
    assert not list(path.parent.glob("*.bak"))


def test_owner_and_original_identity_are_required_for_startup(tmp_path, startup):
    root = tmp_path / "project"
    assert "agent_memory" not in prepare_startup_migrations(**startup, preview=True)
    assert not (tmp_path / PERSONAL_DATABASE).exists()
    gateway = load_or_create_gateway_id(startup["gateway_root"] / "identity.json")
    root.mkdir()
    workspace = load_or_create_workspace_id(root)
    with (closing(AgentMemoryStore.personal(tmp_path, gateway)) as personal,
          closing(AgentMemoryStore.workspace(root, workspace)) as project):
        personal.create("个人偏好")
        project.create("项目约定")
        with pytest.raises(MemoryWriteConflict):
            personal.extraction_receipt(MemorySource(gateway, workspace, "s", "t"))
    assert (tmp_path / PERSONAL_DATABASE).exists() and (root / WORKSPACE_DATABASE).exists()
    for preview in (True, False):
        assert "agent_memory" not in prepare_startup_migrations(**startup, workspaces=(root,), preview=preview)
    with pytest.raises(RuntimeError, match="归属冲突"):
        AgentMemoryStore.workspace(root, "another")
    home_bytes = (tmp_path / PERSONAL_DATABASE).read_bytes()
    (root / WORKSPACE_DATABASE).write_bytes(home_bytes)
    with pytest.raises(RuntimeError, match="归属冲突"):
        prepare_startup_migrations(**startup, workspaces=(root,), preview=True)
    assert (root / WORKSPACE_DATABASE).read_bytes() == home_bytes


def test_missing_workspace_identity_never_reassigns_project_memory(tmp_path, startup):
    root = tmp_path / "project"
    root.mkdir()
    with closing(AgentMemoryStore.workspace(root, load_or_create_workspace_id(root))) as project:
        project.create("仅原项目可读")
    original = (root / WORKSPACE_DATABASE).read_bytes()
    identity = workspace_identity_path(root)
    identity.unlink()
    for preview in (True, False):
        with pytest.raises(FileNotFoundError, match="workspace_identity"):
            prepare_startup_migrations(**startup, workspaces=(root,), preview=preview)
        assert not identity.exists()
        assert (root / WORKSPACE_DATABASE).read_bytes() == original
        assert not (tmp_path / PERSONAL_DATABASE).exists()


def test_memory_receipt_is_atomic_and_edits_survive_extraction_retry(workspace_stores):
    writer, observer = workspace_stores
    source = MemorySource("gateway", "workspace", "session", "thread")
    proof = (MemoryEvidence("item", "content-version"),)
    initial = writer.extraction_receipt(source)
    assert initial.revision == 0
    saved = writer.submit_extraction(
        source, expected_revision=initial.revision, input_id="input", policy_id="policy",
        candidates=(DerivedMemory("communication", "优先展示实际结果", proof),),
    )
    base = observer.read_view()
    entry, = base.entries
    assert observer.extraction_receipt(source) == saved

    with pytest.raises(ValueError, match="迟到"):
        observer.submit_extraction(
            source, expected_revision=initial.revision, input_id="stale", policy_id="policy",
            candidates=(),
        )
    empty = observer.submit_extraction(
        source, expected_revision=saved.revision, input_id="empty", policy_id="policy",
        candidates=(),
    )
    assert writer.extraction_receipt(source) == empty
    assert writer.read_view() == base

    corrected = writer.edit(entry.memory_id, expected_version=entry.version, text="优先展示用户可验证的实际结果")
    assert corrected == observer.read(entry.memory_id)
    updated = writer.submit_extraction(
        source, expected_revision=empty.revision, input_id="later", policy_id="policy",
        candidates=(DerivedMemory("communication", "模型重新提炼", proof),),
    )
    refreshed = observer.read(entry.memory_id)
    assert refreshed.text == corrected.text and refreshed.version > corrected.version
    writer.edit(entry.memory_id, expected_version=refreshed.version, text=None)
    writer.submit_extraction(
        source, expected_revision=updated.revision, input_id="later-again", policy_id="policy",
        candidates=(DerivedMemory("communication", "已撤回的内容", proof),),
    )
    assert not observer.read_view().entries


def test_source_invalidation_keeps_manual_entries(workspace_stores):
    writer, observer = workspace_stores
    source = MemorySource("gateway", "workspace", "session", "thread")
    independent = writer.create("用户独立保存的记忆")
    published = writer.submit_extraction(
        source, expected_revision=0, input_id="bounded", policy_id="policy",
        candidates=(DerivedMemory("workspace", "仅原工作区可用", (MemoryEvidence("item", "version"),)),),
    )
    assert set(observer.read_view().entries) > {independent}
    writer.invalidate_local_history(workspace_id=source.workspace_id, session_id=source.session_id, thread_id=source.thread_id)
    assert observer.read_view().entries == (independent,)
    invalid = observer.extraction_receipt(source)
    assert invalid.revision > published.revision and invalid.input_id is None
    with pytest.raises(ValueError, match="迟到"):
        observer.submit_extraction(
            source, expected_revision=published.revision, input_id="before-invalidation",
            policy_id="policy", candidates=(),
        )


def test_source_rewind_withdraws_only_entries_depending_on_the_replaced_evidence(workspace_stores):
    writer, observer = workspace_stores
    source = MemorySource("gateway", "workspace", "session", "thread")
    retained = MemoryEvidence("original", "unchanged")
    replaced = MemoryEvidence("rewound", "old")
    published = writer.submit_extraction(
        source, expected_revision=0, input_id="before-rewind", policy_id="policy",
        candidates=(
            DerivedMemory("retained", "仍有原文证据", (retained,)),
            DerivedMemory("replaced", "依赖被回退内容", (retained, replaced)),
        ),
    )
    base = {entry.text: entry.memory_id for entry in observer.read_view().entries}
    assert set(base) == {"仍有原文证据", "依赖被回退内容"}

    writer.invalidate_local_history(
        workspace_id=source.workspace_id, session_id=source.session_id, thread_id=source.thread_id,
        evidence=((replaced.item_id, replaced.version),),
    )
    view, = observer.read_view().entries
    assert view.memory_id == base["仍有原文证据"]
    assert observer.extraction_receipt(source).input_id is None
    with pytest.raises(ValueError, match="迟到"):
        observer.submit_extraction(
            source, expected_revision=published.revision, input_id="stale",
            policy_id="policy", candidates=(),
        )


@pytest.mark.parametrize("gateway,connection", [("gateway", None), ("remote-gateway", "connection")])
def test_history_publication_reuses_original_receipt_and_keeps_extraction_separate(workspace_stores, gateway, connection):
    writer, observer = workspace_stores
    local = MemorySource("gateway", "workspace", "s1", "t1")
    remote = MemorySource(gateway, "remote-workspace", "s1", "t1")
    entries = (
        HistoryMemory(local, None, "local-boundary", "本地工作约定"),
        HistoryMemory(remote, connection, "remote-boundary", "远端工作约定"),
    )
    revision = writer.publish_history("run", workspace_id="workspace", entries=entries)
    assert observer.history_publication_revision("run") == revision
    original = observer.read_view()
    assert {entry.text for entry in original.entries} == {"本地工作约定", "远端工作约定"}
    assert observer.extraction_receipt(local).revision == 0
    with pytest.raises(MemoryWriteConflict):
        observer.extraction_receipt(remote)
    assert observer.publish_history("run", workspace_id="workspace", entries=entries[::-1]) == revision
    with pytest.raises(MemoryWriteConflict):
        observer.publish_history("run", workspace_id="workspace", entries=entries[:1])
    assert observer.read_view() == original
    (route,) = writer.remote_history_routes("workspace")
    (remote_id, _, _, remote_boundary), = writer.remote_history_boundaries("workspace", *route, session_id=None, after="", limit=8)
    assert route == (gateway, remote.workspace_id, connection) and remote_boundary == "remote-boundary"
    writer.set_history_recheck((remote_id,), pending=True)
    assert {entry.text for entry in observer.read_view().entries} == {"本地工作约定"}
    writer.set_history_recheck((remote_id,), pending=False)
    assert observer.read_view() == original
    owner = {"workspace_id": local.workspace_id, "session_id": local.session_id, "thread_id": local.thread_id}
    assert writer.begin_local_history_recheck(local.workspace_id, local.session_id, local.thread_id)
    assert {entry.text for entry in observer.read_view().entries} == {"远端工作约定"}
    (memory_id, boundary), = writer.pending_history_publications(**owner)
    assert boundary == "local-boundary"
    writer.invalidate_local_history(**owner, evidence=(), invalidated_publications=(memory_id,))
    assert {entry.text for entry in observer.read_view().entries} == {"远端工作约定"}
    assert observer.publish_history("run", workspace_id="workspace", entries=entries) == revision
    assert {entry.text for entry in observer.read_view().entries} == {"远端工作约定"}
    writer.withdraw_history_publications((remote_id,))
    assert not observer.read_view().entries and not observer.remote_history_routes("workspace")


def test_writes_are_conditional_and_receipts_do_not_disclose_text(workspace_stores):
    writer, observer = workspace_stores
    actor = "gateway/w1"
    create = MemoryMutation(action="create", text="初始内容")
    receipt = writer.apply_write(actor, "create-id", create)
    assert set(receipt) == {"status", "version", "memory_id"}
    assert observer.write_receipt("gateway/w2", "create-id") is None
    with pytest.raises(MemoryWriteConflict):
        observer.apply_write("gateway/w2", "create-id", create)
    with pytest.raises(MemoryWriteConflict):
        observer.apply_write(actor, "create-id", MemoryMutation(action="create", text="另一个输入"))
    with pytest.raises(MemoryWriteConflict):
        writer.apply_write(actor, "wrong", MemoryMutation(action="create", text="不可见", audience="home"))
    entry = observer.read(receipt["memory_id"])
    writer.create("其他条目不干扰版本")
    edit = MemoryMutation(action="update", memory_id=entry.memory_id, text="更正", expected_version=entry.version)
    corrected = writer.apply_write(actor, "edit-id", edit)
    assert corrected["version"] == entry.version + 1
    with pytest.raises(MemoryWriteConflict):
        observer.apply_write(actor, "stale", edit)
    assert writer.write_receipt(actor, "stale") is None
    delete = MemoryMutation(action="delete", memory_id=entry.memory_id, expected_version=corrected["version"])
    deleted = writer.apply_write(actor, "delete-id", delete)
    assert observer.apply_write(actor, "edit-id", edit) == corrected
    assert observer.apply_write(actor, "create-id", create) == receipt
    assert observer.write_receipt(actor, "delete-id") == deleted
    with pytest.raises(MemoryWriteConflict):
        writer.apply_write(actor, "revive", edit.model_copy(update={"expected_version": deleted["version"]}))
    with pytest.raises(KeyError):
        observer.read(entry.memory_id)


def test_cross_database_handoff_and_early_withdrawal_survive_restart(tmp_path):
    target = MemoryTarget(gateway_id="gateway_" + "c" * 32, connection_id="route-c")
    route = MemoryRoute(target=target, entry_gateway_id="gateway_" + "a" * 32, registration_id="b" * 32)
    actor, action = "gateway-a/workspace-a", "delayed-action"
    source = MemorySource("gateway-b", "workspace-b", "original-session-id", "original-thread-id")
    entry = HistoryMemory(source, "source-connection", "source-boundary", "已失效的来源")
    first = HistoryMemoryContribution(contribution_id=history_contribution_id(action, source), text=entry.text)
    second = HistoryMemoryContribution(contribution_id="independent", text="仍有效的来源")
    origin = {"origin_workspace_id": "workspace-a"}
    with closing(AgentMemoryStore.workspace(tmp_path, "workspace-a")) as sender:
        assert sender.write_route(action, "input", route, **origin) == route
        assert sender.delivery_target(action, origin_workspace_id="another") is None
        assert sender.handed_off_target(action, **origin) is None
    with closing(AgentMemoryStore.workspace(tmp_path, "workspace-a")) as sender:
        assert sender.begin_delivery(action, "input", route, sources=(entry,), **origin)
        with pytest.raises(MemoryWriteConflict):
            sender.begin_delivery(action, "input", route.model_copy(update={"registration_id": "d" * 32}), **origin)
        with pytest.raises(MemoryWriteConflict):
            sender.write_route(action, "input", route.model_copy(update={"entry_gateway_id": "gateway_" + "e" * 32}), **origin)
        with pytest.raises(MemoryWriteConflict):
            sender.write_route(action, "input", origin_workspace_id="another")
        assert sender.begin_forwarded_withdrawal(action, source)
    with closing(AgentMemoryStore.personal(tmp_path, target.gateway_id)) as receiver:
        receiver.retire_forwarded_publication(actor, action, first.contribution_id)
        assert not receiver.forwarded_withdrawal_receipt("gateway-a/workspace-b", action, first.contribution_id)
        with pytest.raises(MemoryWriteConflict):
            receiver.publish_forwarded_history("gateway-a/workspace-b", action, (first, second))
    with (closing(AgentMemoryStore.workspace(tmp_path, "workspace-a")) as sender,
          closing(AgentMemoryStore.personal(tmp_path, target.gateway_id)) as receiver):
        assert sender.handed_off_target(action, **origin) == route
        assert not sender.begin_delivery(action, "input", route, sources=(entry,), **origin)
        assert not sender.begin_forwarded_withdrawal(action, source)
        (source_route,) = sender.forwarded_history_routes("workspace-a")
        (pending,) = sender.forwarded_history_sources("workspace-a", source_route, session_id=None, after=("", ""), limit=4)
        assert pending.route == route
        assert pending.invalidated and pending.withdrawal_pending and pending.contribution_id == first.contribution_id
        assert receiver.forwarded_withdrawal_receipt(actor, action, pending.contribution_id)
        sender.settle_forwarded_withdrawal(action, source, delivered=True)
        assert sender.forwarded_history_routes("workspace-a") == ()
        revision = receiver.publish_forwarded_history(actor, action, (first, second))
        assert receiver.forwarded_publication_revision(actor, action) == revision
        assert receiver.forwarded_publication_revision("gateway-a/workspace-b", action) is None
        assert receiver.publish_forwarded_history(actor, action, (second, first)) == revision
        assert {row.text for row in receiver.read_view().entries} == {second.text}
        with pytest.raises(MemoryWriteConflict):
            receiver.retire_forwarded_publication("gateway-a/workspace-b", action, second.contribution_id)
        receiver.retire_forwarded_publication(actor, action, second.contribution_id)
        assert not receiver.read_view().entries
    with closing(sqlite3.connect(tmp_path / PERSONAL_DATABASE)) as database:
        dump = "\n".join(database.iterdump())
        for private in (*source.scope, entry.connection_id, entry.boundary):
            assert private not in dump


def test_independent_workspaces_and_personal_store_allow_equal_ids(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.infrastructure.agent_memory.store.create_uuid_hex", lambda: "same-id")
    with (closing(AgentMemoryStore.personal(tmp_path, "g")) as personal,
          closing(AgentMemoryStore.workspace(tmp_path / "left", "a")) as left,
          closing(AgentMemoryStore.workspace(tmp_path / "right", "b")) as right):
        for store, audience, text in ((personal, "home", "偏好"), (left, "workspace", "左"), (right, "workspace", "右")):
            store.apply_write("g/a", "same-action", MemoryMutation(action="create", audience=audience, text=text))
        left.close()
        assert personal.read("same-id").text == "偏好"
        assert right.read("same-id").text == "右"
        with closing(AgentMemoryStore.workspace(tmp_path / "left", "a")) as restarted:
            assert restarted.read("same-id").text == "左"


def test_published_view_tracks_only_commits_without_opening_a_connection(workspace_stores, monkeypatch):
    writer, observer = workspace_stores
    changes = []
    release = writer.subscribe(lambda: changes.append(writer.published_view))
    create = MemoryMutation(action="create", text="提交后可见")
    receipt = writer.apply_write("a", "id", create)
    frozen = writer.published_view
    assert frozen == observer.read_view() and changes == [frozen]
    assert writer.apply_write("a", "id", create) == receipt
    writer.submit_extraction(MemorySource("g", "workspace", "s", "t"), expected_revision=0,
                             input_id="empty", policy_id="policy", candidates=())
    with pytest.raises(MemoryWriteConflict):
        writer.apply_write("a", "id", MemoryMutation(action="create", text="冲突"))
    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStateDatabase, "connection", lambda _: pytest.fail("快照读取不应打开数据库"))
        assert writer.published_view is frozen
    assert changes == [frozen]
    release()
    writer.create("已取消订阅")
    assert writer.published_view != frozen and changes == [frozen]


def test_publication_serializes_reentrant_and_concurrent_callbacks(workspace_stores):
    from concurrent.futures import ThreadPoolExecutor

    writer, observer = workspace_stores
    changes = []
    with ThreadPoolExecutor(max_workers=1) as executor:
        def observe():
            changes.append(writer.published_view)
            if len(changes) == 1:
                executor.submit(writer.create, "通知期间提交").result(timeout=5)
                writer.create("重入")

        release = writer.subscribe(observe)
        writer.create("首次")
        release()
    assert [len(view.entries) for view in changes] == [1, 3]
    assert changes[-1] == observer.read_view() == writer.published_view


def test_partial_publication_rolls_back_without_notification(workspace_stores):
    writer, observer = workspace_stores
    calls = []
    writer.subscribe(lambda: calls.append(writer.published_view))
    with pytest.raises(ValueError, match="不能为空"):
        writer.publish_forwarded_history("actor", "id", (
            HistoryMemoryContribution(contribution_id="a", text="首条"),
            HistoryMemoryContribution(contribution_id="b", text=" "),
        ))
    assert not calls and writer.published_view == observer.read_view() and not writer.published_view.entries
    assert observer.forwarded_publication_revision("actor", "id") is None


@pytest.mark.parametrize("remote", [False, True])
def test_frozen_route_keeps_personal_edit_hidden_across_restart_and_reconnect(tmp_path, remote):
    gateway_id = "gateway_" + "c" * 32
    target = MemoryTarget(gateway_id=gateway_id, connection_id="connection" if remote else None)
    route = MemoryRoute(target=target, entry_gateway_id="gateway_" + "a" * 32 if remote else gateway_id,
                        registration_id="d" * 32 if remote else None)
    with closing(AgentMemoryStore.personal(tmp_path, gateway_id)) as receiver:
        entry = receiver.create("更正前")
        stale = receiver.published_view
        receiver.edit(entry.memory_id, expected_version=entry.version, text="更正后")
        fresh = receiver.published_view
    mutation = MemoryMutation(action="update", memory_id=entry.memory_id, expected_version=entry.version, text="更正后")
    with closing(AgentMemoryStore.workspace(tmp_path, "w")) as writer:
        assert writer.write_route("operation", "input", route, origin_workspace_id="w") == route
        assert writer.filter_personal_view(stale, target) == stale
        assert writer.begin_delivery("operation", "input", route, origin_workspace_id="w", mutation=mutation)
        assert not writer.filter_personal_view(stale, target).entries
    with closing(AgentMemoryStore.workspace(tmp_path, "w")) as writer:
        assert writer.delivery_target("operation", origin_workspace_id="w") == route
        assert writer.handed_off_target("operation", origin_workspace_id="w") == route
        assert not writer.filter_personal_view(stale, target.model_copy(update={"connection_id": "other"})).entries
        assert writer.filter_personal_view(fresh, target) == fresh
        writer.reject_personal_edit("operation", "another-gateway", entry.memory_id)
        assert not writer.filter_personal_view(stale, target).entries
        writer.reject_personal_edit("operation", gateway_id, entry.memory_id)
        assert writer.filter_personal_view(stale, target) == stale
