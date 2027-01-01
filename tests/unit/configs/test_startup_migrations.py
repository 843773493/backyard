"""Gateway 支持范围内正常升级；无验收基线的 Workspace 旧来源保持原件。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from app.core.config_migration_guard import (
    ROLLOUT_V84_MIGRATION_JOURNAL,
    ROLLOUT_V86_MIGRATION_JOURNAL,
)
from app.core.config_sources import config_revision
from app.core.session_catalog_components import build_session_catalog_components
from app.core.session_catalog_store import SessionCatalogStore
from app.core.session_control_store import (
    SessionControlSchemaVersionError,
    SessionControlStore,
)
from app.core.sqlite_state import SQLiteProcessOwnership, SQLiteStateDatabase, load_sql
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.errors import FormatDispatchError
from app.domain.itemized.hashing import sha256_jcs
from app.gateway.control.gateway_state import (
    _GATEWAY_MIGRATIONS,
    GatewayStateStore,
)
from app.gateway.federation import FEDERATION_PROTOCOL_VERSION
from app.gateway.registry import REGISTRY_SCHEMA_VERSION, GatewayWorkspaceRegistry
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.storage.migrations.v42_sqlite_to_v86_sqlite import (
    ROLLOUT_STORAGE_UPGRADES,
)
from app.services.infrastructure.rollout_context.storage.migrations.v82_sqlite_to_v83_sqlite import (
    upgrade_rollout_v82,
)
from app.services.infrastructure.rollout_context.storage.migrations.v83_sqlite_to_v84_sqlite import (
    upgrade_rollout_v83,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ROLLOUT_FORMAT_VERSION,
    ROLLOUT_SCHEMA_VERSION,
)
from app.services.infrastructure.rollout_context.store import RolloutContextStore
from app.services.infrastructure.session_trace.trace_database import (
    TRACE_SCHEMA_VERSION,
    TraceDatabase,
)
from app.services.infrastructure.session_trace.trace_database import (
    _migrations as trace_migrations,
)
from app.services.infrastructure.workspace_state_store import (
    _WORKSPACE_MIGRATIONS,
    WORKSPACE_SCHEMA_VERSION,
    WorkspaceStateStore,
)
from configs import WORKSPACE_CONFIG_VERSION
from configs.cli import main
from configs.installer import install_user_configuration
from configs.maintenance import runtime_logging_commit as publisher
from configs.maintenance import session_history, startup
from configs.maintenance.session_history import (
    FORK_INDEX_JOURNAL,
    LEGACY_THREAD_DELETION_JOURNAL,
    PENDING_DELETE_CONTROL_JOURNAL,
    REPLAY_HEADER_INDEX_JOURNAL,
    ROLLOUT_STORAGE_JOURNAL,
    SESSION_ARCHIVE_JOURNAL,
    SESSION_NAMING_JOURNAL,
    SESSION_SIBLING_ORDER_JOURNAL,
    THREAD_DELETION_JOURNAL,
    THREAD_REASONING_EFFORT_JOURNAL,
    TURNLESS_EXECUTION_INDEX_JOURNAL,
    V33_THREAD_DELETION_JOURNAL,
    WORKSPACE_COPY_JOURNAL,
    UnsupportedHistorySchemaError,
    migrate_session_history,
    preview_request_budget_index,
)
from configs.maintenance.startup import prepare_startup_migrations
from configs.runtime import read_jsonc_object
from tests.support.canonical_id_at import session_id_at, thread_id_at
from tests.support.catalog_session_bundle import seed_catalog_session_bundle
from tests.support.graph_binding import TEST_THREAD_GRAPH_BINDING
from tests.support.rollout.context_registry import (
    restore_rollout_v42,
    restore_rollout_v46,
    restore_rollout_v82,
    restore_rollout_v86,
)
from tests.support.workspaces import write_model_fixture_inline
from tests.unit.configs.conftest import LegacyGateway


@pytest.mark.parametrize("strategy", ["after_execution", "after_execution_interrupt", "supplement"])
def test_startup_previews_legacy_task_action_without_changing_source(tmp_path: Path, strategy: str) -> None:
    workspace = tmp_path / "workspace"
    database = workspace / ".bkyd/state/workspace.sqlite"
    with (
        closing(SQLiteStateDatabase(path=database, schema_version=34, migrations=_WORKSPACE_MIGRATIONS[:34])) as source,
        source.connection() as connection,
    ):
        connection.execute(
            "INSERT INTO persistent_tasks(task_id,workspace_id,creation_key,creation_hash,revision,definition_revision,"
            "lifecycle,created_at,updated_at) VALUES ('task-example','workspace','key','hash',1,1,'active','date','date')"
        )
        connection.execute(
            "INSERT INTO persistent_task_definitions VALUES ('task-example',1,?)",
            (json.dumps({"action": {"queue_dispatch_policy": strategy, "content": "原文"}}),),
        )
    source_bytes = database.read_bytes()

    def preview() -> dict[str, object]:
        return prepare_startup_migrations(
            backyard_home=tmp_path / "home", project_root=Path.cwd(), gateway_root=tmp_path / "gateway",
            workspaces=(workspace,), preview=True,
        )

    if strategy == "after_execution":
        assert preview()["sqlite"] == {"state": "migration_required", "databases": [{
            "path": str(database), "current_schema_version": 34, "target_schema_version": WORKSPACE_SCHEMA_VERSION,
        }]}
    else:
        with pytest.raises(ValueError, match="持久任务动作仍使用旧投递策略.*task-example"):
            preview()
    assert database.read_bytes() == source_bytes


def _restore_v17_catalog_shape(source: sqlite3.Connection) -> None:
    source.execute("DROP INDEX idx_nodes_position")
    source.execute("ALTER TABLE nodes DROP COLUMN sibling_position")
    source.execute("ALTER TABLE nodes DROP COLUMN manual_children")
    source.execute("ALTER TABLE catalog_metadata DROP COLUMN manual_children")
    source.execute("PRAGMA user_version=17")


def _restore_v15_catalog_shape(source: sqlite3.Connection) -> None:
    _restore_v17_catalog_shape(source)
    source.execute("DROP INDEX idx_workspace_copy_capture_owner")
    source.execute("DROP TABLE workspace_copy_entries")
    source.execute("DROP TABLE workspace_copy_operations")
    source.execute("ALTER TABLE fork_source_captures DROP COLUMN workspace_copy_creation_key")
    source.execute("ALTER TABLE session_creation_records DROP COLUMN model_cache_affinity_id")
    source.execute("PRAGMA user_version=15")


def _remove_thread_directory(source: sqlite3.Connection) -> None:
    for name in ("thread_directory_insert", "thread_directory_order"):
        source.execute(f"DROP TRIGGER {name}")
    for name in ("thread_directory_page", "thread_directory_pending"):
        source.execute(f"DROP INDEX {name}")
    source.execute("ALTER TABLE thread_catalog DROP COLUMN directory_sort_at")
    for table in ("thread_catalog", "thread_catalog_metadata"):
        for column in source.execute(f"PRAGMA table_info({table})").fetchall():
            if column[1].startswith("directory_"):
                source.execute(f"ALTER TABLE {table} DROP COLUMN {column[1]}")


def _restore_old_control_shape(source: sqlite3.Connection, *, has_delete_receipts: bool = False) -> None:
    _remove_thread_directory(source)
    if has_delete_receipts:
        for column in ("preview_operation_id", "impact_tree_json", "cleanup_index"):
            source.execute(f"ALTER TABLE thread_delete_operations DROP COLUMN {column}")
    else:
        source.execute("DROP TABLE thread_delete_operations")
        source.execute("ALTER TABLE thread_catalog DROP COLUMN deletion_revision")
        source.execute("ALTER TABLE thread_catalog_metadata DROP COLUMN retired_queue_revision")
    source.execute("DROP INDEX idx_thread_shared_fork_source")
    source.execute("ALTER TABLE thread_creation_records ADD COLUMN collaboration_precondition_revision INTEGER")
    source.execute("ALTER TABLE thread_creation_records ADD COLUMN membership_preimage_hash TEXT")
    source.execute("CREATE TABLE collaboration_members (delegation_id TEXT PRIMARY KEY)")
    source.execute("ALTER TABLE collaboration_team_memberships ADD COLUMN delegation_id TEXT REFERENCES collaboration_members")
    source.execute("ALTER TABLE collaboration_boards DROP COLUMN task_version")
    source.execute("DROP INDEX idx_background_mailbox_owner")
    for table in ("background_mailbox", "background_consumptions"):
        source.execute(f"ALTER TABLE {table} ADD COLUMN agent_id TEXT NOT NULL")
    source.execute("CREATE INDEX idx_background_mailbox_owner ON background_mailbox(thread_id,agent_id,sequence)")


@pytest.fixture
def startup_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    monkeypatch.delenv("BACKYARD_GATEWAY_ROOT", raising=False)
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--project-root", str(Path.cwd())])
    return home


@pytest.fixture
def rollout_v37_schema() -> Callable[[sqlite3.Connection], None]:
    """按当时的新库 DDL 形态预备停写升级的来源。"""
    def prepare(connection: sqlite3.Connection) -> None:
        restore_rollout_v86(connection)
        restore_rollout_v46(connection)
        connection.execute("DROP INDEX item_catalog_turnless_execution_index")
        connection.execute("DROP INDEX checkpoints_active_parent")
        connection.execute("DROP INDEX checkpoint_commit_index")
        connection.execute("CREATE INDEX checkpoint_commit_index ON checkpoints(commit_id DESC)")
        connection.execute("ALTER TABLE checkpoints DROP COLUMN rewind_base_control_sequence")
        connection.execute("ALTER TABLE context_view_item_blocks DROP COLUMN rewind_root_headers_json")
        connection.execute("ALTER TABLE context_view_item_blocks DROP COLUMN rewind_root_headers_control_sequence")
        connection.execute("UPDATE database_meta SET schema_version=37")
        connection.execute(
            "UPDATE schema_migrations SET to_version=37, migration_name='rollout_sqlite_v37',migration_checksum=?",
            (sha256(b"rollout_sqlite_v37").hexdigest(),),
        )

    return prepare


@pytest.fixture
def pre_archive_session(tmp_path: Path) -> tuple[Path, Path, Path, str, str]:
    workspace = tmp_path / "workspace"
    workspace_id = load_or_create_workspace_id(workspace)
    box = workspace / ".bkyd"
    moment = datetime(2026, 11, 29, tzinfo=UTC)
    session_id, thread_id = session_id_at(moment), thread_id_at(moment)
    locator = f"sessions/{moment:%Y/%m/%d}/{session_id}"
    control = box / locator / "session-control.sqlite"
    control.parent.mkdir(parents=True)
    catalog = box / "navigation/session-catalog.sqlite"
    with closing(SessionCatalogStore(catalog, box / "sessions")) as store:
        store.create_session_node(session_id, workspace_id, None, "旧会话", moment, locator, thread_id)
    with closing(SessionControlStore(control)) as store:
        store.initialize_main_thread(thread_id, moment, TEST_THREAD_GRAPH_BINDING, agent_id="test", model_plan_id="test")
    with closing(sqlite3.connect(catalog)) as source, source:
        _restore_v15_catalog_shape(source)
        source.execute("DROP INDEX idx_nodes_archived")
        source.execute("DROP INDEX idx_navigation_archive_target")
        source.execute("ALTER TABLE nodes DROP COLUMN archived_at")
        source.execute("PRAGMA user_version=14")
    with closing(sqlite3.connect(control)) as source, source:
        _restore_old_control_shape(source)
        # 归档的 v24 来源没有后来 v26 增加的通信结构。
        source.executescript("""
            DROP TABLE communication_withdrawal_results;
            DROP TABLE communication_withdrawals;
            DROP TRIGGER communication_inbox_assign_sequence;
            DROP INDEX communication_inbox_acceptance_sequence;
            DROP INDEX communication_inbox_pending_scope;
            DROP INDEX communication_inbox_bound_job;
            DROP INDEX communication_inbox_bound_admission;
            DROP INDEX collaboration_fanouts_pending_target;
            ALTER TABLE communication_inbox DROP COLUMN acceptance_sequence;
            ALTER TABLE communication_inbox DROP COLUMN collaboration_json;
            ALTER TABLE communication_outbox DROP COLUMN collaboration_json;
        """)
        source.execute("DROP TRIGGER thread_catalog_revision_title")
        source.execute("ALTER TABLE thread_catalog DROP COLUMN display_title")
        source.execute("DROP TRIGGER thread_catalog_revision_archive")
        source.execute("DROP TRIGGER thread_catalog_revision_insert")
        source.execute("DROP INDEX idx_thread_catalog_archived")
        source.execute("DROP TABLE thread_archive_operations")
        source.execute("DROP TABLE thread_catalog_metadata")
        source.execute("ALTER TABLE thread_catalog DROP COLUMN archived_at")
        ddl = source.execute("SELECT sql FROM sqlite_schema WHERE name='thread_execution_intents'").fetchone()[0]
        source.execute("DROP TABLE thread_execution_intents")
        source.execute(ddl.replace(", 'cancelled'", ""))
        source.execute("""INSERT INTO thread_execution_intents
            VALUES (?, ?, ?, 'creation', 'running', 'bound', 'binding', 'job', 'hash', NULL, NULL, NULL, ?, ?)""",
            ("admission", session_id, thread_id, moment.isoformat(), moment.isoformat()))
        source.execute("PRAGMA user_version=24")
    return workspace, catalog, control, session_id, thread_id


@pytest.mark.parametrize("interrupt", [False, True])
def test_initialize_upgrades_session_archive_and_resumes_publication(
    startup_home: Path, pre_archive_session: tuple[Path, Path, Path, str, str],
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], interrupt: bool,
) -> None:
    workspace, catalog, control, session_id, thread_id = pre_archive_session
    arguments = ["backyard", "initialize", "--workspace", str(workspace)]
    originals = {path: path.read_bytes() for path in (catalog, control)}
    monkeypatch.setattr("sys.argv", [*arguments, "--preview"])
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["session_history"]["state"] == "migration_required"
    assert {path: path.read_bytes() for path in originals} == originals
    assert not startup_home.exists()

    monkeypatch.setattr("sys.argv", arguments)
    journal = workspace / ".bkyd" / SESSION_ARCHIVE_JOURNAL
    if interrupt:
        with monkeypatch.context() as patch:
            atomic_write = publisher.atomic_write

            def fail_on_catalog(path: Path, data: bytes, mode: int) -> None:
                if path == catalog:
                    raise OSError("模拟会话目录发布中断")
                atomic_write(path, data, mode)

            patch.setattr(publisher, "atomic_write", fail_on_catalog)
            with pytest.raises(OSError, match="发布中断"):
                main()
        assert json.loads(journal.read_text())["state"] == "applying"
        assert catalog.read_bytes() == originals[catalog] and control.read_bytes() != originals[control]
        monkeypatch.setattr("sys.argv", [*arguments, "--preview"])
        main()
        assert json.loads(capsys.readouterr().out)["upgrades"]["session_history"]["state"] == "migration_required"
        monkeypatch.setattr("sys.argv", arguments)

    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["session_history"]["state"] == "completed"
    record = json.loads(journal.read_text())
    assert {Path(asset["path"]): Path(asset["before"]).read_bytes() for asset in record["assets"]} == originals
    with closing(SessionCatalogStore(catalog, workspace / ".bkyd/sessions", read_only=True)) as store:
        node = store.get_node(session_id)
        assert node.sibling_position is None
        with store.read_transaction() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 18
            assert connection.execute("SELECT manual_children FROM catalog_metadata").fetchone()[0] == 0
        assert (node.display_name, node.main_thread_id, node.archived_at) == ("旧会话", thread_id, None)
    with closing(SessionControlStore(control)) as store:
        assert store.get_main_thread()["thread_id"] == thread_id
        assert store.get_thread_catalog_revision() == 0
        assert tuple(store.connection.execute("SELECT state, job_id FROM thread_execution_intents").fetchone()) == ("bound", "job")
        store.connection.execute("UPDATE thread_execution_intents SET state='cancelled'")

    files = (*originals, journal)
    upgraded = {path: path.read_bytes() for path in files}
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {}
    assert {path: path.read_bytes() for path in files} == upgraded


def test_initialize_upgrades_v17_catalog_after_completed_workspace_copy(
    startup_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "source-v17"
    box = workspace / ".bkyd"
    sessions = box / "sessions"
    bundle = seed_catalog_session_bundle(sessions, session_id_at(datetime(2026, 12, 1, tzinfo=UTC)))
    catalog = box / "navigation/session-catalog.sqlite"
    control = bundle.directory / "session-control.sqlite"
    with closing(sqlite3.connect(catalog)) as source, source:
        _restore_v17_catalog_shape(source)
    # 旧复制回执只负责自己的目标，不能挡住后一版本的目录升级。
    previous_receipt = box / WORKSPACE_COPY_JOURNAL
    previous_receipt.write_text('{"state":"completed"}', encoding="utf-8")
    originals = {path: path.read_bytes() for path in (catalog, control, previous_receipt)}
    args = ["backyard", "initialize", "--workspace", str(workspace)]
    monkeypatch.setattr("sys.argv", [*args, "--preview"])
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["session_sibling_order"]["state"] == "migration_required"
    assert {path: path.read_bytes() for path in originals} == originals
    assert not startup_home.exists()

    monkeypatch.setattr("sys.argv", args)
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["session_sibling_order"]["state"] == "completed"
    receipt_path = box / SESSION_SIBLING_ORDER_JOURNAL
    receipt = json.loads(receipt_path.read_bytes())
    assert [(asset["path"], Path(asset["before"]).read_bytes()) for asset in receipt["assets"]] == [
        (str(catalog), originals[catalog]),
    ]
    assert control.read_bytes() == originals[control]
    assert previous_receipt.read_bytes() == originals[previous_receipt]
    with closing(SessionCatalogStore(catalog, sessions, read_only=True)) as store, store.read_transaction() as connection:
        assert connection.execute(
            "SELECT node_id, main_thread_id, manual_children, sibling_position FROM nodes WHERE kind='session'",
        ).fetchone()[:] == (bundle.session_id, bundle.main_thread_id, 0, None)

    upgraded = {path: path.read_bytes() for path in (catalog, receipt_path)}
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {}
    assert {path: path.read_bytes() for path in upgraded} == upgraded


def test_initialize_upgrades_v15_local_fork_lineage_and_control_before_serving(
    startup_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "source-v15"
    sessions = workspace / ".bkyd/sessions"
    base = seed_catalog_session_bundle(sessions, session_id_at(datetime(2026, 12, 1, tzinfo=UTC)))
    child = seed_catalog_session_bundle(sessions, session_id_at(datetime(2026, 12, 2, tzinfo=UTC)))
    catalog = sessions.parent / "navigation/session-catalog.sqlite"
    controls = [bundle.directory / "session-control.sqlite" for bundle in (base, child)]
    with closing(sqlite3.connect(catalog)) as source, source:
        _restore_v15_catalog_shape(source)
        source.execute(
            """INSERT INTO session_creation_records (
                session_creation_idempotency_key, session_id, main_thread_id, workspace_id,
                display_name, title_source, purpose, graph_id, graph_revision, graph_schema_hash,
                capability_profile_hash, session_metadata_json, request_intent_json,
                created_at, storage_relative_locator, preimage_hash, state, record_created_at, record_updated_at
            )
            SELECT node_id, node_id, main_thread_id, workspace_id, display_name, title_source,
                   CASE WHEN node_id=? THEN 'context_fork' ELSE 'normal' END,
                   'graph', 1, 'graph-hash', 'capability-hash', '{}',
                   CASE WHEN node_id=? THEN ? ELSE NULL END,
                   created_at, storage_relative_locator, 'old-preimage', 'published', created_at, created_at
            FROM nodes WHERE kind='session'""",
            (child.session_id, child.session_id,
             json.dumps({"source_session_id": base.session_id, "capture_decision": {"capture_owner": "local"}})),
        )
        before = source.execute(
            "SELECT session_id, request_intent_json, preimage_hash FROM session_creation_records ORDER BY session_id",
        ).fetchall()
    for control in controls:
        with closing(sqlite3.connect(control)) as source, source:
            _restore_old_control_shape(source)
            source.execute("DROP TRIGGER thread_catalog_revision_title")
            source.execute("ALTER TABLE thread_catalog DROP COLUMN display_title")
            source.execute("PRAGMA user_version=26")
    originals = {path: path.read_bytes() for path in (catalog, *controls)}
    arguments = ["backyard", "initialize", "--workspace", str(workspace)]
    monkeypatch.setattr("sys.argv", [*arguments, "--preview"])
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["workspace_copy"]["state"] == "migration_required"
    assert {path: path.read_bytes() for path in originals} == originals
    assert not startup_home.exists()

    monkeypatch.setattr("sys.argv", arguments)
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["workspace_copy"]["state"] == "completed"
    journal = json.loads((sessions.parent / WORKSPACE_COPY_JOURNAL).read_bytes())
    assert {Path(asset["path"]): Path(asset["before"]).read_bytes() for asset in journal["assets"]} == originals
    with closing(SessionCatalogStore(catalog, sessions, read_only=True)) as store:
        assert store.get_model_cache_affinity_id(
            child.session_id, workspace_id=child.node.workspace_id,
        ) == base.session_id
        with store.read_transaction() as connection:
            assert [tuple(row) for row in connection.execute(
                "SELECT session_id, request_intent_json, preimage_hash FROM session_creation_records ORDER BY session_id",
            )] == before
    for control, bundle in zip(controls, (base, child), strict=True):
        with closing(SessionControlStore(control, read_only=True)) as store:
            assert store.get_main_thread()["thread_id"] == bundle.main_thread_id


def test_initialize_rejects_unrecognized_session_control_before_writing(
    startup_home: Path, pre_archive_session: tuple[Path, Path, Path, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, catalog, control, _, _ = pre_archive_session
    with closing(sqlite3.connect(control)) as source, source:
        source.execute("PRAGMA user_version=999")
    originals = {path: path.read_bytes() for path in (catalog, control)}
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--workspace", str(workspace)])
    with pytest.raises(ValueError, match="要求会话控制库 v24，实际 v999"):
        main()
    assert {path: path.read_bytes() for path in originals} == originals
    assert not (workspace / ".bkyd" / SESSION_ARCHIVE_JOURNAL).exists()
    assert not startup_home.exists()


def test_initialize_leaves_trace_v3_for_first_access(
    tmp_path: Path, startup_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "workspace"
    bundle = seed_catalog_session_bundle(
        workspace / ".bkyd/sessions", session_id_at(datetime(2026, 12, 1, tzinfo=UTC)),
    )
    path = bundle.directory / "logs/traces/trace.sqlite"
    raw = json.dumps({"event_id": "evt_old", "job_id": "job_old", "type": "text_delta"}) + "\n"
    with (
        SQLiteStateDatabase(path=path, schema_version=3, migrations=trace_migrations()[:3]) as source,
        closing(source.connection()) as connection,
    ):
        connection.execute("INSERT INTO trace_events(start,raw) VALUES(0,?)", (raw,))
    original = path.read_bytes()
    cold = seed_catalog_session_bundle(
        workspace / ".bkyd/sessions", session_id_at(datetime(2026, 12, 2, tzinfo=UTC)),
    ).directory / "logs/traces/trace.sqlite"
    cold.parent.mkdir(parents=True)
    shutil.copyfile(path, cold)
    arguments = ["backyard", "initialize", "--workspace", str(workspace)]
    monkeypatch.setattr("sys.argv", [*arguments, "--preview"])
    main()
    assert "session_trace" not in json.loads(capsys.readouterr().out)["upgrades"]

    monkeypatch.setattr("sys.argv", arguments)
    main()
    assert "session_trace" not in json.loads(capsys.readouterr().out)["upgrades"]
    assert path.read_bytes() == cold.read_bytes() == original
    assert not list(path.parent.glob("trace.sqlite.v*.bak"))

    def open_trace(write: bool) -> int:
        with TraceDatabase(path).connection(write=write) as db:
            assert db is not None
            return db.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        reader = pool.submit(open_trace, False)
        writer = pool.submit(open_trace, True)
        assert reader.result() == writer.result() == TRACE_SCHEMA_VERSION
    assert cold.read_bytes() == original
    backup, = path.parent.glob("trace.sqlite.v3-*.bak")
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (TRACE_SCHEMA_VERSION,)
        assert connection.execute("SELECT start,end,raw FROM trace_events").fetchone() == (0, len(raw.encode()), raw)
    with closing(sqlite3.connect(backup)) as connection:
        assert connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (3,)
        assert connection.execute("SELECT raw FROM trace_events").fetchone() == (raw,)
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {}
    assert list(path.parent.glob("trace.sqlite.v*.bak")) == [backup]


def test_initialize_leaves_v37_to_workspace_but_recovers_frozen_fork_journal(
    tmp_path: Path, startup_home: Path, monkeypatch: pytest.MonkeyPatch,
    rollout_v37_schema: Callable[[sqlite3.Connection], None],
) -> None:
    workspace = tmp_path / "workspace"
    sessions = workspace / ".bkyd/sessions"
    session_id = session_id_at(datetime(2026, 11, 29, tzinfo=UTC))
    bundle = seed_catalog_session_bundle(sessions, session_id)
    thread_id = bundle.main_thread_id
    storage = RolloutContextStore(sessions).storage
    storage.initialize(session_id, thread_id=thread_id)
    index = storage.index_path(session_id, thread_id=thread_id)
    jsonl = index.with_name("rollout.jsonl")
    with closing(sqlite3.connect(index)) as connection, connection:
        rollout_v37_schema(connection)
        for action in ("insert", "update", "delete"):
            connection.execute(f"DROP TRIGGER view_block_bounds_{action}")
        connection.execute("DROP TABLE context_view_block_bounds")
        connection.execute("DROP INDEX checkpoint_view_namespace_commit")
    sqlite_before, jsonl_before = index.read_bytes(), jsonl.read_bytes()
    jsonl_time = jsonl.stat().st_mtime_ns
    journal = workspace / ".bkyd" / FORK_INDEX_JOURNAL
    arguments = ["backyard", "initialize", "--workspace", str(workspace)]

    monkeypatch.setattr("sys.argv", [*arguments, "--preview"])
    with pytest.raises(ValueError, match="会话历史升级不支持 rollout v37"):
        main()
    with pytest.raises(FormatDispatchError, match=f"current=4, expected={ROLLOUT_FORMAT_VERSION}"), storage.read_connection(session_id, thread_id):
        pytest.fail("旧 rollout 不能被当前 Workspace 打开")
    assert not journal.exists() and not startup_home.exists()
    assert index.read_bytes() == sqlite_before

    monkeypatch.setattr("sys.argv", arguments)
    with monkeypatch.context() as patch:
        atomic_write = publisher.atomic_write

        def fail_on_index(path: Path, data: bytes, mode: int) -> None:
            if path == index:
                raise OSError("模拟 Fork 索引发布中断")
            atomic_write(path, data, mode)

        patch.setattr(publisher, "atomic_write", fail_on_index)
        with pytest.raises(OSError, match="发布中断"):
            migrate_session_history(workspace, fork_indexes=True)
    frozen = json.loads(journal.read_bytes())
    assert frozen["state"] == "applying" and index.read_bytes() == sqlite_before

    main()
    finished = json.loads(journal.read_bytes())
    assert finished["backup_root"] == frozen["backup_root"]
    original, = finished["assets"]
    assert Path(original["before"]).read_bytes() == sqlite_before
    with closing(sqlite3.connect(index)) as connection:
        assert connection.execute("SELECT * FROM context_view_block_bounds").fetchall() == []
        assert connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='checkpoint_view_namespace_commit'"
        ).fetchone() == (1,)
    assert jsonl.read_bytes() == jsonl_before and jsonl.stat().st_mtime_ns == jsonl_time

    upgraded = index.read_bytes()
    main()
    assert index.read_bytes() == upgraded


@pytest.mark.parametrize("frozen_v85", [False, True])
@pytest.mark.parametrize("snapshot_lease", [False, True])
async def test_startup_preview_and_first_history_read_upgrade_v85(
    tmp_path: Path, startup_home: Path, frozen_v85: bool, snapshot_lease: bool,
) -> None:
    from app.core.config_migration_guard import ROLLOUT_V85_MIGRATION_JOURNAL
    from app.services.infrastructure.rollout_context.storage.migrations.v84_sqlite_to_v85_sqlite import (
        upgrade_rollout_v84,
    )

    workspace = tmp_path / "workspace"
    sessions = workspace / ".bkyd/sessions"
    session_id = session_id_at(datetime(2026, 11, 29, tzinfo=UTC))
    thread_id = seed_catalog_session_bundle(sessions, session_id).main_thread_id
    storage = RolloutContextStore(sessions).storage
    storage.initialize(session_id, thread_id=thread_id)
    index = storage.index_path(session_id, thread_id=thread_id)
    jsonl = index.with_name("rollout.jsonl")

    def convert_to_v85(connection: sqlite3.Connection) -> None:
        upgrade_rollout_v82(connection, jsonl=jsonl)
        upgrade_rollout_v83(connection, jsonl=jsonl)
        upgrade_rollout_v84(connection, jsonl=jsonl)

    with closing(sqlite3.connect(index)) as connection:
        with connection:
            restore_rollout_v82(connection)
        if not frozen_v85:
            convert_to_v85(connection)
    previous_journal = index.with_name(ROLLOUT_V85_MIGRATION_JOURNAL)
    if frozen_v85:
        source_commit, _ = ROLLOUT_STORAGE_UPGRADES[82]
        plan = session_history.SessionHistoryPlan(workspace, ((index, convert_to_v85),), (), source_commit)
        journal = session_history._prepare(plan, ROLLOUT_V85_MIGRATION_JOURNAL)
        journal["guards"] = []
        previous_journal.write_text(json.dumps(journal), encoding="utf-8")
    before, canonical = index.read_bytes(), jsonl.read_bytes()
    prepare_startup_migrations(
        backyard_home=startup_home, project_root=Path.cwd(), gateway_root=startup_home / "state/gateway",
        workspaces=(workspace,), preview=True, include_deferred_rollouts=True,
    )
    assert index.read_bytes() == before
    if snapshot_lease:
        async with storage.read_lease(session_id, thread_id, "", allow_unmaterialized=False, with_snapshot=True) as live:
            assert live is not None
            assert live.connection.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)
        assert live.closed
    with storage.read_connection(session_id, thread_id) as connection:
        assert connection.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert jsonl.read_bytes() == canonical
    assert not previous_journal.exists()


def test_initialize_accepts_current_rollout_without_migration(
    tmp_path: Path, startup_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "workspace"
    sessions = workspace / ".bkyd/sessions"
    session = session_id_at(datetime(2026, 11, 29, tzinfo=UTC))
    thread = seed_catalog_session_bundle(sessions, session).main_thread_id
    storage = RolloutContextStore(sessions).storage
    storage.initialize(session, thread_id=thread)
    index = storage.index_path(session, thread_id=thread)
    before = index.read_bytes()
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--workspace", str(workspace)])
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {}
    assert index.read_bytes() == before and startup_home.is_dir()


def test_rollout_prune_schema_is_upgraded_before_shared_backend_start(
    tmp_path: Path, startup_home: Path,
) -> None:
    from app.services.infrastructure.rollout_context.operations.history_schedule import (
        RolloutHistorySchedule,
        history_schedule_path,
    )

    workspace = tmp_path / "workspace"
    sessions = workspace / ".bkyd/sessions"
    index = history_schedule_path(sessions)
    package = "app.services.infrastructure.rollout_context.operations"
    database = SQLiteStateDatabase(path=index, schema_version=1, migrations=(load_sql(package, "migrations/001.sql"),))
    with database.borrow() as connection:
        connection.execute("INSERT INTO history_prune_due VALUES ('session','thread','due','pending')")
    database.close()
    startup = {"backyard_home": startup_home, "project_root": Path.cwd(), "gateway_root": startup_home / "state/gateway",
               "workspaces": (workspace,)}
    preview = prepare_startup_migrations(**startup, preview=True)
    assert preview["rollout_history_prune"]["state"] == "migration_required"
    assert not list(index.parent.glob("*.v1-*.bak"))
    ownership = SQLiteProcessOwnership(workspace / ".bkyd/state/workspace.sqlite")
    ownership.acquire()
    try:
        with pytest.raises(RuntimeError, match="占用"):
            prepare_startup_migrations(**startup)
    finally:
        ownership.release()
    result = prepare_startup_migrations(**startup)
    assert result["rollout_history_prune"]["state"] == "completed"
    backup, = index.parent.glob("*.v1-*.bak")
    with closing(sqlite3.connect(backup)) as original:
        assert original.execute("SELECT * FROM history_prune_due").fetchall() == [("session", "thread", "due", "pending")]
    with closing(RolloutHistorySchedule(index)), closing(sqlite3.connect(index)) as current:
        assert current.execute("SELECT * FROM history_prune_due").fetchall() == [("session", "thread", "due", "pending")]
        assert current.execute("SELECT COUNT(*) FROM output_publications").fetchone() == (0,)
    assert "rollout_history_prune" not in prepare_startup_migrations(**startup)
    assert list(index.parent.glob("*.v1-*.bak")) == [backup]


def test_insiders_134_rollout_upgrades_index_on_history_access_without_replacing_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    sessions = workspace / ".bkyd/sessions"
    session_id = session_id_at(datetime(2026, 11, 29, tzinfo=UTC))
    thread_id = seed_catalog_session_bundle(sessions, session_id).main_thread_id
    storage = RolloutContextStore(sessions).storage
    storage.initialize(session_id, thread_id=thread_id)
    index = storage.index_path(session_id, thread_id=thread_id)
    body = index.with_name("rollout.jsonl")
    with closing(sqlite3.connect(index)) as connection, connection:
        connection.execute("DROP TABLE derived_outputs")
        connection.execute("UPDATE database_meta SET schema_version=91")
        connection.execute(
            "UPDATE schema_migrations SET to_version=91,migration_name='rollout_sqlite_v91',migration_checksum=?",
            (sha256(b"rollout_sqlite_v91").hexdigest(),),
        )
    body_identity = body.stat().st_ino, body.stat().st_mtime_ns
    source = session_history.preview_rollout_schema_upgrades(workspace, startup_preview=True)
    assert source.storage is not None and source.requires_upgrade
    assert source.storage.source_commit == "40433e39f1abc4cb3ed06db6f67bd27edc1ea329"
    with storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
        assert connection.execute("SELECT schema_version FROM database_meta").fetchone() == (91,)
    def interrupt(*args, **kwargs):
        raise OSError("发布索引前中断")

    with monkeypatch.context() as patch:
        patch.setattr(session_history, "_publish", interrupt)
        with pytest.raises(OSError, match="发布索引前中断"), storage.read_connection(session_id, thread_id):
            pass
    journal_path = index.with_name(ROLLOUT_STORAGE_JOURNAL)
    receipt = json.loads(journal_path.read_bytes())
    assert [asset["path"] for asset in receipt["assets"]] == [str(index)]
    with storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
        assert connection.execute("SELECT schema_version FROM database_meta").fetchone() == (91,)
    for _ in range(2):
        with storage.read_connection(session_id, thread_id) as connection:
            assert connection.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)
            assert connection.execute("SELECT COUNT(*) FROM derived_outputs").fetchone() == (0,)
    backup = Path(receipt["backup_root"])
    with closing(sqlite3.connect(backup / "db-0.before.sqlite")) as original:
        assert original.execute("SELECT schema_version FROM database_meta").fetchone() == (91,)
    assert not journal_path.exists()
    assert list(backup.parent.iterdir()) == [backup]
    assert (body.stat().st_ino, body.stat().st_mtime_ns) == body_identity


@pytest.mark.parametrize(("scope", "target", "phase", "legacy"), [
    ("thread", 84, "prepared", False), ("workspace", 84, "prepared", False),
    ("workspace", 84, "completed", False),
    ("thread", 84, "prepared", True), ("thread", 84, "completed", True),
    ("workspace", 84, "prepared", True), ("workspace", 84, "completed", True),
    ("workspace", 84, "restoring", True),
    ("thread", 86, "applying", True),
    ("workspace", 86, "applying", True),
    ("thread", 86, "prepared", True),
    ("workspace", 86, "prepared", True),
    ("thread", ROLLOUT_SCHEMA_VERSION, "prepared", False),
    ("workspace", ROLLOUT_SCHEMA_VERSION, "prepared", False),
    ("workspace", ROLLOUT_SCHEMA_VERSION, "completed", False),
])
def test_frozen_rollout_target_is_verified_before_resuming(
    tmp_path: Path, startup_home: Path, scope: str, target: int, phase: str, legacy: bool,
) -> None:
    workspace = tmp_path / "workspace"
    sessions = workspace / ".bkyd/sessions"
    session_id = session_id_at(datetime(2026, 11, 29, tzinfo=UTC))
    thread_id = seed_catalog_session_bundle(sessions, session_id).main_thread_id
    storage = RolloutContextStore(sessions).storage
    storage.initialize(session_id, thread_id=thread_id)
    index = storage.index_path(session_id, thread_id=thread_id)
    jsonl = index.with_name("rollout.jsonl")
    with closing(sqlite3.connect(index)) as connection, connection:
        restore_rollout_v82(connection)
    source_commit, upgrade_to_current = ROLLOUT_STORAGE_UPGRADES[82]

    def convert(candidate: sqlite3.Connection) -> None:
        if target == 84:
            upgrade_rollout_v82(candidate, jsonl=jsonl)
            upgrade_rollout_v83(candidate, jsonl=jsonl)
        else:
            upgrade_to_current(candidate, jsonl=jsonl)

    journal_dir = index.parent if scope == "thread" else workspace / ".bkyd"
    # 曾有 v86 候选沿用 v84 回执，另覆盖真正的 v86 回执。
    old_version = 86 if target == 86 and phase == "prepared" else 84
    old_journal = ROLLOUT_V86_MIGRATION_JOURNAL if old_version == 86 else ROLLOUT_V84_MIGRATION_JOURNAL
    journal_path = journal_dir / (old_journal if legacy else ROLLOUT_STORAGE_JOURNAL)
    plan = session_history.SessionHistoryPlan(workspace, ((index, convert),), (), source_commit)
    journal = session_history._prepare(
        plan, ROLLOUT_STORAGE_JOURNAL if target == ROLLOUT_SCHEMA_VERSION else old_journal,
    )
    if scope == "thread":
        journal["guards"] = []
    journal_path.write_text(json.dumps(journal), encoding="utf-8")
    if phase != "prepared":
        publisher._publish(journal_path, journal, {}, restore=False)
        if phase != "completed":
            # 索引已切换，模拟最终发布回执或回退尚未落盘。
            journal["state"] = phase
            journal_path.write_text(json.dumps(journal), encoding="utf-8")
    asset = journal["assets"][-1]
    files = (index, jsonl, journal_path, Path(asset["before"]), Path(asset["after"]))
    frozen = {path: path.read_bytes() for path in files}

    def preview() -> dict[str, object]:
        return prepare_startup_migrations(
            backyard_home=startup_home, project_root=Path.cwd(), gateway_root=startup_home / "state/gateway",
            workspaces=(workspace,), preview=True, include_deferred_rollouts=True,
        )

    def resume() -> None:
        if scope == "thread":
            with storage.read_connection(session_id, thread_id):
                pass
        elif legacy and journal["state"] != "completed":
            report = prepare_startup_migrations(
                backyard_home=startup_home, project_root=Path.cwd(), gateway_root=startup_home / "state/gateway",
                workspaces=(workspace,), preview=False,
            )
            assert report[f"rollout_storage_v{old_version}"]["state"] == "completed"
            with closing(sqlite3.connect(index)) as current:
                assert current.execute("SELECT schema_version FROM database_meta").fetchone() == (target,)
            assert not (workspace / ".bkyd" / ROLLOUT_STORAGE_JOURNAL).exists()
        else:
            result = migrate_session_history(workspace, rollout_storage=True)
            assert result is not None and result["state"] == "completed"

    if target == 84 and not legacy:
        frozen_target_error = "冻结的 Rollout v84 候选.*保留原件"
        if scope == "workspace" and phase == "completed":
            preview()
        else:
            with pytest.raises(UnsupportedHistorySchemaError, match=frozen_target_error):
                preview()
        with pytest.raises(UnsupportedHistorySchemaError, match=frozen_target_error):
            resume()
        assert {path: path.read_bytes() for path in files} == frozen
        if scope == "workspace":
            restored = migrate_session_history(workspace, rollout_storage=True, restore=True)
            assert restored is not None and restored["state"] == "restored"
            assert index.read_bytes() == frozen[Path(asset["before"])]
            with pytest.raises(ValueError, match="已显式回退"):
                resume()
    elif phase == "restoring":
        preview()
        with pytest.raises(RuntimeError, match="已完成原回退"):
            resume()
        assert json.loads(journal_path.read_bytes())["state"] == "restored"
        assert index.read_bytes() == frozen[Path(asset["before"])]
        assert jsonl.read_bytes() == frozen[jsonl]
        with pytest.raises(RuntimeError, match="已显式回退"):
            resume()
    else:
        preview()
        resume()
        if legacy:
            receipt = Path(journal["backup_root"]) / journal_path.name if scope == "thread" else journal_path
            assert json.loads(receipt.read_bytes())["state"] == "completed"
            assert Path(asset["after"]).read_bytes() == frozen[Path(asset["after"])]
        elif phase == "completed":
            assert {path: path.read_bytes() for path in files} == frozen
        with storage.read_connection(session_id, thread_id) as connection:
            assert connection.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)
        assert Path(asset["before"]).read_bytes() == frozen[Path(asset["before"])]
        assert jsonl.read_bytes() == frozen[jsonl]


@pytest.mark.parametrize(("source_version", "control_version"), [(40, 27), (41, 27), (41, 28)])
def test_initialize_upgrades_control_and_defers_naming_history(
    tmp_path: Path, startup_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    source_version: int, control_version: int,
) -> None:
    workspace = tmp_path / "workspace"
    sessions = workspace / ".bkyd/sessions"
    session_id = session_id_at(datetime(2026, 11, 29, tzinfo=UTC))
    bundle = seed_catalog_session_bundle(sessions, session_id)
    thread_id = bundle.main_thread_id
    storage = RolloutContextStore(sessions).storage
    storage.initialize(session_id, thread_id=thread_id)
    index = storage.index_path(session_id, thread_id=thread_id)
    jsonl = index.with_name("rollout.jsonl")
    control = index.parents[3] / "session-control.sqlite"
    with closing(sqlite3.connect(control)) as connection, connection:
        _restore_old_control_shape(connection)
        if control_version == 27:
            connection.execute("DROP TRIGGER thread_catalog_revision_title")
            connection.execute("ALTER TABLE thread_catalog DROP COLUMN display_title")
        connection.execute(f"PRAGMA user_version={control_version}")
    stage, journal_name = "session_naming", SESSION_NAMING_JOURNAL
    if control_version == 28:
        (workspace / ".bkyd" / SESSION_NAMING_JOURNAL).write_text('{"state":"completed"}', encoding="utf-8")
        stage, journal_name = "thread_reasoning_effort", THREAD_REASONING_EFFORT_JOURNAL
    with closing(sqlite3.connect(index)) as connection, connection:
        restore_rollout_v42(connection)
        if source_version == 40:
            for trigger in ("context_block_text_insert", "context_view_text_insert",
                            "context_view_text_update", "context_view_text_delete", "context_view_text_final"):
                connection.execute(f"DROP TRIGGER {trigger}")
            connection.execute("DROP TABLE context_view_text_bounds")
            connection.execute("DROP TABLE context_block_text_bounds")
            connection.execute("DROP VIEW context_text_members")
            connection.execute("DROP INDEX execution_queue_first_human_text")
            connection.execute("ALTER TABLE execution_queue DROP COLUMN human_text_admitted")
        connection.execute("DROP TABLE thread_notice_acknowledgements")
        connection.execute("UPDATE database_meta SET schema_version=?", (source_version,))
        name = f"rollout_sqlite_v{source_version}"
        connection.execute(
            "UPDATE schema_migrations SET to_version=?, migration_name=?, migration_checksum=?",
            (source_version, name, sha256(name.encode()).hexdigest()),
        )
    arguments = ["backyard", "initialize", "--workspace", str(workspace)]
    before = {path: path.read_bytes() for path in (control, index, jsonl)}
    monkeypatch.setattr("sys.argv", [*arguments, "--preview"])
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"][stage]["state"] == "migration_required"
    journal = workspace / ".bkyd" / journal_name
    assert not journal.exists() and not startup_home.exists()
    assert {path: path.read_bytes() for path in before} == before

    monkeypatch.setattr("sys.argv", arguments)
    main()
    upgrades = json.loads(capsys.readouterr().out)["upgrades"]
    assert upgrades[stage]["state"] == "completed"
    assert upgrades["thread_deletion"]["workspaces"] == [str(workspace)]
    assert "thread_notices" not in upgrades and "rollout_storage" not in upgrades
    completed = json.loads(journal.read_bytes())
    assert {Path(entry["path"]): Path(entry["before"]).read_bytes()
            for entry in completed["assets"]} == {control: before[control]}
    assert index.read_bytes() == before[index]
    rollback_check = prepare_startup_migrations(
        backyard_home=startup_home, project_root=Path.cwd(), gateway_root=startup_home / "state/gateway",
        workspaces=(workspace,), preview=True, include_deferred_rollouts=True,
    )
    assert rollback_check["deferred_rollouts"] == {"state": "migration_required", "workspaces": [str(workspace)]}
    assert index.read_bytes() == before[index]
    with RolloutCheckpointSaver(sessions) as saver:
        assert saver.execution_queue_snapshot(session_id, thread_id, validate_inputs=True).entries == ()
    assert index.read_bytes() == before[index]
    with closing(SessionControlStore(control, read_only=True)) as opened, storage.read_connection(session_id, thread_id) as rollout:
        assert opened.get_main_thread()["thread_id"] == thread_id
        assert rollout.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)
        assert rollout.execute("SELECT COUNT(*) FROM thread_notice_acknowledgements").fetchone() == (0,)
    migrated, = (workspace / ".bkyd/session-history-migrations").glob(f"*/{ROLLOUT_STORAGE_JOURNAL}")
    body, original = json.loads(migrated.read_bytes())["assets"]
    assert Path(body["before"]).read_bytes() == before[jsonl]
    assert Path(original["before"]).read_bytes() == before[index]
    assert jsonl.read_bytes() == before[jsonl]
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {}


@pytest.mark.parametrize("version", [29, 30, 33])
def test_initialize_upgrades_thread_deletion(
    tmp_path: Path, startup_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    version: int,
) -> None:
    workspace = tmp_path / "workspace"
    session = session_id_at(datetime(2026, 12, 1, tzinfo=UTC))
    bundle = seed_catalog_session_bundle(workspace / ".bkyd/sessions", session)
    control = bundle.directory / "session-control.sqlite"
    sessions = workspace / ".bkyd/sessions"
    with RolloutCheckpointSaver(sessions) as saver:
        saver.accept_turn(
            session, thread_id=bundle.main_thread_id, accepted_ingress_id="directory-input",
            acceptance_idempotency_key="directory-accept", job_id="directory-job",
            admission_idempotency_key="directory-admit", payload="保留此轮", turn_id="directory-turn",
        )
        assert saver.mark_job_terminal_status(
            session_id=session, thread_id=bundle.main_thread_id, job_id="directory-job", status="failed",
        )
    storage = RolloutContextStore(sessions).storage
    index = storage.index_path(session, thread_id=bundle.main_thread_id)
    history = index.read_bytes()
    message = {
        "message_id": "old-mail", "session_id": session, "thread_id": bundle.main_thread_id,
        "source_id": "old-source", "kind": "normal", "content": "原消息",
        "payload": {}, "timestamp": "2026-12-01T00:00:00Z",
    }
    old_message = {**message, "agent_id": "test"}
    legacy_journal = workspace / ".bkyd" / (V33_THREAD_DELETION_JOURNAL if version == 33 else LEGACY_THREAD_DELETION_JOURNAL)
    prior_receipt = b'{"state":"completed","format_version":1}'
    with closing(sqlite3.connect(control)) as source, source:
        if version == 33:
            _remove_thread_directory(source)
        else:
            _restore_old_control_shape(source, has_delete_receipts=version == 30)
        if version >= 30:
            legacy_journal.write_bytes(prior_receipt)
            extra_columns = ",impact_tree_json,cleanup_index" if version == 33 else ""
            extra_values = ",'[]',0" if version == 33 else ""
            source.execute(
                "INSERT INTO thread_delete_operations(gateway_id,actor,operation_id,thread_id,"
                "expected_session_revision,expected_thread_revision,state,error_code,error_detail"
                f"{extra_columns}) VALUES ('gateway','actor','reject',?,2,3,'rejected','main_thread','主 Thread 随会话删除'{extra_values})",
                (bundle.main_thread_id,),
            )
        if version == 33:
            source.execute(
                "INSERT INTO background_mailbox(sequence,message_id,session_id,thread_id,source_id,preimage_hash,message_json) "
                "VALUES (8,?,?,?,?,?,?)",
                ("old-mail", session, bundle.main_thread_id, "old-source",
                 sha256_jcs({key: value for key, value in message.items() if key != "timestamp"}), json.dumps(message)),
            )
        else:
            source.execute(
                "INSERT INTO background_mailbox(sequence,message_id,session_id,thread_id,agent_id,source_id,preimage_hash,message_json) "
                "VALUES (8,?,?,?,?,?,?,?)",
                ("old-mail", session, bundle.main_thread_id, "test", "old-source",
                 sha256_jcs({key: value for key, value in old_message.items() if key != "timestamp"}), json.dumps(old_message)),
            )
        source.execute(f"PRAGMA user_version={version}")
    original = control.read_bytes()
    arguments = ["backyard", "initialize", "--workspace", str(workspace)]
    monkeypatch.setattr("sys.argv", [*arguments, "--preview"])
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["thread_deletion"]["state"] == "migration_required"
    assert control.read_bytes() == original and not startup_home.exists()

    monkeypatch.setattr("sys.argv", arguments)
    if version >= 30:
        with monkeypatch.context() as patch:
            atomic_write = publisher.atomic_write

            def interrupt(path, data, mode):
                if path == control:
                    raise OSError("模拟目录候选发布中断")
                atomic_write(path, data, mode)

            patch.setattr(publisher, "atomic_write", interrupt)
            with pytest.raises(OSError, match="候选发布中断"):
                main()
        assert control.read_bytes() == original and index.read_bytes() == history
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["thread_deletion"]["state"] == "completed"
    journal = json.loads((workspace / ".bkyd" / THREAD_DELETION_JOURNAL).read_bytes())
    assert [(Path(entry["path"]), Path(entry["before"]).read_bytes()) for entry in journal["assets"]] == [(control, original)]
    with closing(SessionControlStore(control, read_only=True)) as opened, closing(sqlite3.connect(control)) as source:
        assert opened.get_main_thread()["thread_id"] == bundle.main_thread_id
        assert source.execute("PRAGMA user_version").fetchone() == (SessionControlStore.SCHEMA_VERSION,)
        assert source.execute(
            "SELECT directory_turn_id,directory_job_id,directory_outcome,directory_pending "
            "FROM thread_catalog WHERE kind='main'"
        ).fetchone() == ("directory-turn", "directory-job", "failed", None)
        receipts = source.execute(
            "SELECT operation_id,state,impact_tree_json,cleanup_index,error_code FROM thread_delete_operations"
        ).fetchall()
        assert receipts == ([("reject", "rejected", "[]", 0, "main_thread")] if version >= 30 else [])
        if version >= 30:
            assert legacy_journal.read_bytes() == prior_receipt
        saved, = opened.list_background_messages(bundle.main_thread_id)
        assert saved.model_dump(mode="json") == message
        assert source.execute("SELECT sequence FROM background_mailbox").fetchone() == (8,)
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {}
    assert index.read_bytes() == history


def test_startup_rejects_v34_directory_mislabeled_as_v33(tmp_path, startup_home, monkeypatch):
    workspace = tmp_path / "workspace"
    session = session_id_at(datetime(2026, 12, 1, tzinfo=UTC))
    control = seed_catalog_session_bundle(workspace / ".bkyd/sessions", session).directory / "session-control.sqlite"
    with closing(sqlite3.connect(control)) as source, source:
        source.execute("PRAGMA user_version=33")
    original = control.read_bytes()
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--workspace", str(workspace), "--preview"])
    with pytest.raises(UnsupportedHistorySchemaError, match="v33"):
        main()
    with pytest.raises(SessionControlSchemaVersionError):
        SessionControlStore(control)
    assert control.read_bytes() == original and not startup_home.exists()


def test_initialize_reports_unmapped_control_history_before_writing(
    tmp_path: Path, startup_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    session = session_id_at(datetime(2026, 12, 1, tzinfo=UTC))
    bundle = seed_catalog_session_bundle(workspace / ".bkyd/sessions", session)
    control = bundle.directory / "session-control.sqlite"
    with closing(sqlite3.connect(control)) as source, source:
        _restore_old_control_shape(source)
        source.execute("INSERT INTO collaboration_boards VALUES ('old-team', 1, '{}')")
        source.execute("PRAGMA user_version=29")
    original = control.read_bytes()
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--workspace", str(workspace), "--preview"])
    with pytest.raises(UnsupportedHistorySchemaError, match="collaboration_boards.*保留原件"):
        main()
    assert control.read_bytes() == original and not startup_home.exists()


@pytest.mark.parametrize("schema_version", [25, SessionControlStore.SCHEMA_VERSION])
def test_unsettled_legacy_communication_blocks_only_its_workspace(
    tmp_path: Path, startup_home: Path, schema_version: int,
) -> None:
    workspace = tmp_path / "workspace"
    session = session_id_at(datetime(2026, 12, 1, tzinfo=UTC))
    bundle = seed_catalog_session_bundle(workspace / ".bkyd/sessions", session)
    control = bundle.directory / "session-control.sqlite"
    communication_id = "comm_" + "a" * 32
    with closing(SessionControlStore(control)) as store:
        store.create_or_get_communication_outbox(
            session_id=session, source_workspace_id=bundle.node.workspace_id,
            source_thread_id=bundle.main_thread_id, source_gateway_id="source-gateway",
            send_operation_id="legacy-outbox", communication_id=communication_id,
            target_workspace_id="target-workspace", target_gateway_id="target-gateway",
            target_session_id=session, target_thread_id=bundle.main_thread_id, target_ref="frozen-target",
            kind="progress", reply_to_communication_id=None, payload_hash="b" * 64,
            content="原投递正文", request_id="original-request",
            queue_dispatch_policy="after_execution_interrupt" if schema_version == 25 else "after_execution",
            collaboration_json=None if schema_version == 25 else json.dumps({
                "directed": {"mode": "steer", "execution_id": "original-execution"},
            }),
        )
    if schema_version == 25:
        with closing(sqlite3.connect(control)) as source, source:
            source.execute("ALTER TABLE communication_inbox DROP COLUMN collaboration_json")
            source.execute("ALTER TABLE communication_outbox DROP COLUMN collaboration_json")
            source.execute("PRAGMA user_version=25")
    original = control.read_bytes()
    startup_options = {
        "backyard_home": startup_home, "project_root": Path.cwd(),
        "gateway_root": startup_home / "state/gateway", "workspaces": (workspace,),
    }
    with pytest.raises(UnsupportedHistorySchemaError, match=f"旧 Thread 通信尚未结算.*{communication_id}"):
        prepare_startup_migrations(**startup_options, preview=True, allow_incompatible_workspaces=True)
    with pytest.raises(UnsupportedHistorySchemaError, match=f"旧 Thread 通信尚未结算.*{communication_id}"):
        prepare_startup_migrations(**startup_options)
    assert prepare_startup_migrations(**startup_options, allow_incompatible_workspaces=True) == {}
    assert control.read_bytes() == original


async def test_initialize_upgrades_pending_delete_after_previous_upgrade_completed(
    tmp_path: Path, startup_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "workspace"
    box = workspace / ".bkyd"
    sessions = box / "sessions"
    session_id = session_id_at(datetime(2026, 11, 29, tzinfo=UTC))
    bundle = seed_catalog_session_bundle(sessions, session_id)
    workspace_id = bundle.node.workspace_id
    control = bundle.directory / "session-control.sqlite"
    key = "pending-delete-control"
    components = build_session_catalog_components(sessions, workspace_id)
    with closing(components), RolloutCheckpointSaver(sessions) as saver:
        async def fail_with_legacy_control(target_session_id: str) -> None:
            # 删除已提交时旧版留下控制库，新版复用原回收入口会被 schema 拒绝。
            with closing(sqlite3.connect(control)) as connection, connection:
                _restore_old_control_shape(connection)
                connection.execute("DROP TRIGGER thread_catalog_revision_title")
                connection.execute("ALTER TABLE thread_catalog DROP COLUMN display_title")
                connection.execute("ALTER TABLE thread_catalog DROP COLUMN reasoning_effort")
                connection.execute("PRAGMA user_version=27")
            await saver.release_fork_retentions(target_session_id)

        components.resolver.bind_fork_retention_release_callback(fail_with_legacy_control)
        with pytest.raises(SessionControlSchemaVersionError):
            await components.resolver.delete_subtree(idempotency_key=key, root_node_id=session_id)
        original_record = components.resolver.catalog_store.get_subtree_delete_record(key)
        assert original_record.state == "deleting" and original_record.drained_session_ids == ()
    original = control.read_bytes()

    prior_journals = (box / SESSION_NAMING_JOURNAL, box / THREAD_REASONING_EFFORT_JOURNAL)
    for path in prior_journals:
        path.write_text('{"state":"completed"}', encoding="utf-8")
    journal = box / PENDING_DELETE_CONTROL_JOURNAL
    argv = ["backyard", "initialize", "--workspace", str(workspace)]
    monkeypatch.setattr("sys.argv", [*argv, "--preview"])
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["pending_delete_control"]["state"] == "migration_required"
    assert not journal.exists() and not startup_home.exists()
    assert control.read_bytes() == original

    monkeypatch.setattr("sys.argv", argv)
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["pending_delete_control"]["state"] == "completed"
    evidence = json.loads(journal.read_bytes())["assets"]
    assert [(Path(entry["path"]), Path(entry["before"]).read_bytes()) for entry in evidence] == [(control, original)]
    assert all(path.read_text(encoding="utf-8") == '{"state":"completed"}' for path in prior_journals)

    components = build_session_catalog_components(sessions, workspace_id)
    with closing(components), RolloutCheckpointSaver(sessions) as saver:
        components.resolver.bind_fork_retention_release_callback(saver.release_fork_retentions)
        assert components.resolver.catalog_store.get_subtree_delete_record(key) == original_record
        await components.resolver.recover_pending_subtree_deletes()
        recovered = components.resolver.catalog_store.get_subtree_delete_record(key)
        assert recovered.state == "completed" and recovered.drained_session_ids == (session_id,)
        assert recovered.frozen_session_locators == original_record.frozen_session_locators
    assert not bundle.directory.exists()
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {}


def test_explicit_request_budget_index_upgrade_preserves_original(
    tmp_path: Path, rollout_v37_schema: Callable[[sqlite3.Connection], None],
) -> None:
    workspace = tmp_path / "workspace"
    sessions = workspace / ".bkyd/sessions"
    session_id = session_id_at(datetime(2026, 11, 29, tzinfo=UTC))
    thread_id = seed_catalog_session_bundle(sessions, session_id).main_thread_id
    with RolloutCheckpointSaver(sessions) as saver:
        saver.accept_turn(session_id, thread_id=thread_id, accepted_ingress_id="budget-index-input",
            acceptance_idempotency_key="budget-index-accept", job_id="budget-index-job",
            admission_idempotency_key="budget-index-admit", payload="保留原始消息", payload_kind="text")
    storage = RolloutContextStore(sessions).storage
    index = storage.index_path(session_id, thread_id=thread_id)
    jsonl = storage.jsonl_path(session_id, thread_id=thread_id)
    with closing(sqlite3.connect(index)) as connection, connection:
        rollout_v37_schema(connection)
        connection.execute("DROP INDEX item_catalog_reported_input_index")
    before, jsonl_before = index.read_bytes(), jsonl.read_bytes()
    assert "保留原始消息".encode() in jsonl_before

    plan = preview_request_budget_index(workspace)
    assert plan is not None and [path for path, _ in plan.databases] == [index]
    assert index.read_bytes() == before
    report = migrate_session_history(workspace, request_budget_index=True)
    assert report is not None and report["state"] == "completed"
    assert preview_request_budget_index(workspace) is None
    assert migrate_session_history(workspace, request_budget_index=True) == report
    assert jsonl.read_bytes() == jsonl_before

    restored = migrate_session_history(workspace, request_budget_index=True, restore=True)
    assert restored is not None and restored["state"] == "restored"
    assert index.read_bytes() == before


@pytest.mark.parametrize("interrupted_step", ["replay_header_index", "turnless_execution_index"])
def test_startup_rollout_index_upgrade_resumes_and_restores(
    tmp_path: Path, startup_home: Path, monkeypatch: pytest.MonkeyPatch,
    rollout_v37_schema: Callable[[sqlite3.Connection], None], interrupted_step: str,
) -> None:
    workspace = tmp_path / "workspace"
    sessions = workspace / ".bkyd/sessions"
    session_id = session_id_at(datetime(2026, 11, 29, tzinfo=UTC))
    thread_id = seed_catalog_session_bundle(sessions, session_id).main_thread_id
    storage = RolloutContextStore(sessions).storage
    storage.initialize(session_id, thread_id=thread_id)
    index = storage.index_path(session_id, thread_id=thread_id)
    jsonl = storage.jsonl_path(session_id, thread_id=thread_id)
    with closing(sqlite3.connect(index)) as connection, connection:
        rollout_v37_schema(connection)
    if interrupted_step == "turnless_execution_index":
        # 构造已明确选择旧维护阶段的来源，当前启动不得再开启新阶段。
        migrate_session_history(workspace, replay_header_index=True)
    before, body = index.read_bytes(), jsonl.read_bytes()
    body_mtime = jsonl.stat().st_mtime_ns
    journal = workspace / ".bkyd" / (
        REPLAY_HEADER_INDEX_JOURNAL if interrupted_step == "replay_header_index"
        else TURNLESS_EXECUTION_INDEX_JOURNAL
    )
    arguments = ["backyard", "initialize", "--workspace", str(workspace)]
    monkeypatch.setattr("sys.argv", [*arguments, "--preview"])
    old_version = 37 if interrupted_step == "replay_header_index" else 38
    with pytest.raises(ValueError, match=f"会话历史升级不支持 rollout v{old_version}"):
        main()
    with pytest.raises(FormatDispatchError, match=f"current=4, expected={ROLLOUT_FORMAT_VERSION}"), storage.read_connection(session_id, thread_id):
        pytest.fail("旧 rollout 不能被当前 Workspace 打开")
    assert not journal.exists() and not startup_home.exists() and index.read_bytes() == before

    monkeypatch.setattr("sys.argv", arguments)
    with monkeypatch.context() as patch:
        atomic_write = publisher.atomic_write

        def fail_on_index(path: Path, data: bytes, mode: int) -> None:
            if path == index:
                raise OSError("模拟 Replay 索引发布中断")
            atomic_write(path, data, mode)

        patch.setattr(publisher, "atomic_write", fail_on_index)
        with pytest.raises(OSError, match="发布中断"):
            migrate_session_history(workspace, **{interrupted_step: True})
    frozen = json.loads(journal.read_bytes())
    assert frozen["state"] == "applying" and index.read_bytes() == before

    new_version = old_version + 1
    main()
    completed = json.loads(journal.read_bytes())
    assert completed["backup_root"] == frozen["backup_root"]
    original, = completed["assets"]
    assert Path(original["before"]).read_bytes() == before
    with closing(sqlite3.connect(index)) as connection:
        assert connection.execute(
            "SELECT schema_version,rollout_format_version FROM database_meta",
        ).fetchone() == (new_version, 4)
        assert connection.execute(
            "SELECT partial FROM pragma_index_list('item_catalog') WHERE name='item_catalog_turnless_execution_index'",
        ).fetchone() == ((1,) if new_version == 39 else None)
    upgraded = index.read_bytes()
    main()
    assert index.read_bytes() == upgraded

    restored = migrate_session_history(workspace, restore=True, **{interrupted_step: True})
    assert restored is not None and restored["state"] == "restored" and index.read_bytes() == before
    assert jsonl.read_bytes() == body and jsonl.stat().st_mtime_ns == body_mtime
    with pytest.raises(RuntimeError, match="已显式回退"):
        main()



@pytest.mark.parametrize(
    "journal_location,expected",
    [
        ("home/config/.model-plans-migration.json", "configs.maintenance.model_plans"),
        ("workspace/.bkyd/.session-queue-dispatch-migration.json", "--queue-dispatch"),
        ("workspace/.bkyd/.session-history-migration.json", "configs.maintenance.session_history"),
    ],
)
@pytest.mark.parametrize("preview", [True, False])
def test_startup_preflight_blocks_offline_journal_before_markers_are_published(tmp_path, journal_location, expected, preview):
    journal = tmp_path / journal_location
    journal.parent.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    state = json.dumps({"format_version": 1, "state": "prepared", "action": "session-history", "workspaces": [str(workspace)]})
    journal.write_text(state)
    with pytest.raises(RuntimeError, match=expected):
        prepare_startup_migrations(
            backyard_home=tmp_path / "home", project_root=Path.cwd(),
            gateway_root=tmp_path / "home/state/gateway", workspaces=(workspace,), preview=preview,
        )
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == [journal]
    assert journal.read_text() == state


@pytest.fixture
def legacy_workspace_payload() -> dict[str, object]:
    payload = read_jsonc_object(Path.cwd() / "configs/workspace_inline.jsonc")
    payload["config_version"] = 4
    return payload


@pytest.mark.parametrize("upgrade_gateway", [False, True])
def test_initialize_current_workspace_reenters_without_rewriting_it(
    startup_home: Path, capsys: pytest.CaptureFixture[str], upgrade_gateway: bool,
) -> None:
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {}
    config = startup_home / "config"
    workspace = config / "workspace.jsonc"
    assert read_jsonc_object(workspace)["config_version"] == WORKSPACE_CONFIG_VERSION
    original = workspace.read_bytes()
    if upgrade_gateway:
        gateway = config / "gateway.jsonc"
        gateway.write_text(json.dumps({"config_version": 4}), encoding="utf-8")

    main()
    upgrades = json.loads(capsys.readouterr().out)["upgrades"]
    if upgrade_gateway:
        assert upgrades["configuration"]["state"] == "completed"
    else:
        assert upgrades == {}
    assert workspace.read_bytes() == original
    after = {path: path.read_bytes() for path in config.rglob("*") if path.is_file()}
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {}
    assert {path: path.read_bytes() for path in config.rglob("*") if path.is_file()} == after


@pytest.mark.parametrize("status", ["pending", "failed"])
@pytest.mark.parametrize("upgrade_gateway", [False, True])
@pytest.mark.parametrize("recover_candidate", [False, True])
def test_current_configuration_fanout_only_blocks_an_actual_migration(
    startup_home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    status: str, upgrade_gateway: bool, recover_candidate: bool,
) -> None:
    from app.services.infrastructure.config.source_owner import WorkspaceSourceOwner

    main()
    capsys.readouterr()
    owner = WorkspaceSourceOwner(path=startup_home / "config/workspace-source.sqlite")
    event = owner.observe(uri=None, presence="present", layer_digest="current-source", origin="test")
    owner.prepare_fanout(workspace_id="workspace_awaiting")
    receipt = owner.record_fanout(
        source_generation=event.source_generation, workspace_id="workspace_awaiting",
        status=status, error="原投递失败" if status == "failed" else None,
    )
    workspace = startup_home / "workspace"
    if recover_candidate:
        workspace.mkdir()
        monkeypatch.setattr("sys.argv", [
            "backyard", "initialize", "--project-root", str(Path.cwd()), "--workspace", str(workspace),
        ])
        inline = read_jsonc_object(Path.cwd() / "configs/workspace_inline.jsonc")
        payload = {"config_version": WORKSPACE_CONFIG_VERSION, **inline["settings"]["workspace"], "network": inline["settings"]["network"]}
        with WorkspaceStateStore(workspace_root=workspace) as store:
            store.create_pending_config_candidate(
                config_domain="workspace", candidate_id="obsolete", idempotency_key="obsolete",
                payload={"config_version": WORKSPACE_CONFIG_VERSION}, source_baseline={}, candidate_digest="obsolete",
                effective_digest="obsolete", target_generation=None, fencing_token=None, state="candidate_validated",
            )
            store.ensure_active_config_snapshot(
                config_domain="workspace", payload=payload, source_baseline={}, source_generation=0,
                layer_revisions={}, layer_digests={}, effective_digest=config_revision(payload),
                secret_bindings={}, schema_version=WORKSPACE_CONFIG_VERSION,
            )
    if upgrade_gateway:
        (startup_home / "config/gateway.jsonc").write_text(json.dumps({"config_version": 4}))
    files = {path: path.read_bytes() for path in (startup_home / "config").glob("*.jsonc")}

    if upgrade_gateway:
        with pytest.raises(ValueError, match="自动升级需要用户决定配置取舍或结算未完成操作"):
            main()
    else:
        main()
        upgrades = json.loads(capsys.readouterr().out)["upgrades"]
        if recover_candidate:
            assert upgrades["configuration"]["state"] == "completed"
            with WorkspaceStateStore(workspace_root=workspace) as store:
                assert store.get_pending_config_candidate(config_domain="workspace", candidate_id="obsolete").state == "discarded"
            main()
            assert json.loads(capsys.readouterr().out)["upgrades"] == {}
        else:
            assert upgrades == {}
    assert owner.get_fanout(
        source_key=event.source_key, source_generation=event.source_generation, workspace_id="workspace_awaiting",
    ) == receipt
    assert {path: path.read_bytes() for path in files} == files
    assert (startup_home / "config/.runtime-logging-migration.json").exists() == (recover_candidate and not upgrade_gateway)


def test_gateway_upgrade_validates_workspace_source_environment_refs_as_configuration(
    startup_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    workspace = startup_home / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setattr("sys.argv", [
        "backyard", "initialize", "--project-root", str(Path.cwd()), "--workspace", str(workspace),
    ])
    main()
    capsys.readouterr()
    payload = read_jsonc_object(write_model_fixture_inline(tmp_path / "workspace_inline.jsonc"))
    with WorkspaceStateStore(workspace_root=workspace) as store:
        source = store.sync_config_source(
            config_key="inline:0", uri=None, config_version=WORKSPACE_CONFIG_VERSION, presence="present",
            payload=payload, layer_digest=config_revision(payload),
        )
    (startup_home / "config/gateway.jsonc").write_text(json.dumps({"config_version": 4}))
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["configuration"]["state"] == "completed"
    with WorkspaceStateStore(workspace_root=workspace) as store:
        assert store.get_source_layer("inline:0") == source


@pytest.mark.parametrize("domain,current_version", [("gateway", 6), ("workspace", WORKSPACE_CONFIG_VERSION)])
@pytest.mark.parametrize("old_version", [False, True])
def test_initialize_absent_source_upgrades_only_its_old_version(
    startup_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    domain: str, current_version: int, old_version: bool,
) -> None:
    workspace = startup_home / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setattr("sys.argv", [
        "backyard", "initialize", "--project-root", str(Path.cwd()), "--workspace", str(workspace),
    ])
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {}
    database = startup_home / "state/gateway/gateway.sqlite"
    key = f"{domain}_mutable_override"
    with (GatewayStateStore(path=database) if domain == "gateway"
          else WorkspaceStateStore(workspace_root=workspace)) as store:
        source = store.sync_config_source(
            config_key=key, uri=None, config_version=1 if old_version else current_version,
            presence="absent", payload=None, layer_digest=None,
        )

    for attempt in range(2):
        if domain == "workspace" and old_version:
            with pytest.raises(ValueError, match="缺少已验收升级基线"):
                main()
            with WorkspaceStateStore(workspace_root=workspace) as store:
                assert store.get_source_layer(key) == source
            continue
        main()
        upgrades = json.loads(capsys.readouterr().out)["upgrades"]
        if old_version and attempt == 0:
            assert upgrades["configuration"]["state"] == "completed"
        else:
            assert upgrades == {}
        with (GatewayStateStore(path=database) if domain == "gateway"
              else WorkspaceStateStore(workspace_root=workspace)) as store:
            current = store.get_source_layer(key)
        assert current is not None
        assert current.config_version == current_version
        assert current.presence == "absent" and current.payload is None and current.layer_digest is None
        if old_version and attempt == 0:
            assert current.layer_revision == source.layer_revision + 1
        else:
            assert current == source
        source = current


@pytest.mark.parametrize("preview", [False, True])
def test_initialize_rejects_legacy_models_without_an_accepted_baseline(
    startup_home: Path, monkeypatch: pytest.MonkeyPatch, preview: bool,
    legacy_model_configuration: dict[str, object],
) -> None:
    path = startup_home / "config/workspace.jsonc"
    path.parent.mkdir(parents=True)
    original = ('// 保留原始注释\n' + json.dumps(legacy_model_configuration)).encode()
    path.write_bytes(original)
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", *(["--preview"] if preview else [])])
    with pytest.raises(ValueError, match="缺少已验收升级基线"):
        main()
    assert list(path.parent.iterdir()) == [path]
    assert path.read_bytes() == original




@pytest.mark.parametrize("version", [1, 3, 4, 999])
@pytest.mark.parametrize("preview", [False, True])
def test_initialize_preserves_unsupported_workspace_source_before_installation(
    startup_home: Path, monkeypatch: pytest.MonkeyPatch, version: int, preview: bool,
) -> None:
    path = startup_home / "config/workspace.jsonc"
    path.parent.mkdir(parents=True)
    original = ('// 用户原始注释\n' + json.dumps({"config_version": version, "logger": {"level": "debug"}})).encode()
    path.write_bytes(original)
    before = {file: file.read_bytes() for file in startup_home.rglob("*") if file.is_file()}
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", *(["--preview"] if preview else [])])
    with pytest.raises(ValueError, match="缺少已验收升级基线"):
        main()
    assert {file: file.read_bytes() for file in startup_home.rglob("*") if file.is_file()} == before




def test_initialize_automatically_migrates_supported_identity_and_preserves_backup(
    legacy_gateway: LegacyGateway, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    case = legacy_gateway
    original = case.dump()
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--project-root", str(Path.cwd())])
    main()
    upgrades = json.loads(capsys.readouterr().out)["upgrades"]
    result = upgrades["workspace_identity"]
    assert result["state"] == "completed"
    with closing(sqlite3.connect(Path(result["backup_root"]) / "gateway.before.sqlite")) as connection:
        assert "\n".join(connection.iterdump()) == original
    with closing(sqlite3.connect(case.database)) as connection:
        rows = connection.execute("SELECT gateway_id,workspace_id FROM gateway_workspace_registry").fetchall()
        current = connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    assert upgrades["sqlite"] == {"state": "pending_owner_startup", "databases": [{
        "path": str(case.database), "current_schema_version": current,
        "target_schema_version": len(_GATEWAY_MIGRATIONS),
    }]}
    assert set(rows) == {(case.gateway_id, value["workspace_id"])
                         for alias, value in case.metadata["workspaces"].items() if alias.startswith("gw_local_")}
    after = case.dump()
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {"sqlite": upgrades["sqlite"]}
    assert case.dump() == after


@pytest.mark.parametrize("state", ["restoring", "restored"])
def test_initialize_preserves_explicit_restore_direction(
    legacy_gateway: LegacyGateway, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    from configs.maintenance.workspace_identity_commit import (
        commit_workspace_identity_migration,
    )

    case = legacy_gateway
    original = case.dump()
    commit_workspace_identity_migration(gateway_root=case.root, project_root=Path.cwd())
    journal_path = case.root / ".workspace-identity-migration.json"
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    journal["state"] = "restoring"
    journal_path.write_text(json.dumps(journal), encoding="utf-8")
    if state == "restored":
        commit_workspace_identity_migration(gateway_root=case.root, project_root=Path.cwd(), restore=True)
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--project-root", str(Path.cwd())])
    with pytest.raises(RuntimeError, match="回退"):
        main()
    assert case.dump() == original
    assert json.loads(journal_path.read_text(encoding="utf-8"))["state"] == "restored"


def test_running_owner_blocks_gateway_upgrade_before_any_file_changes(
    startup_home: Path,
) -> None:
    config = startup_home / "config"
    config.mkdir(parents=True)
    legacy = config / "gateway.jsonc"
    original = json.dumps({"config_version": 4, "logging": {"runtime": {"level": "debug"}}}).encode()
    legacy.write_bytes(original)
    ownership = SQLiteProcessOwnership(startup_home / "state/gateway/gateway.sqlite")
    ownership.acquire()
    try:
        with pytest.raises(RuntimeError, match="已被另一个进程占用"):
            main()
    finally:
        ownership.release()
    assert {path.name for path in config.iterdir()} == {legacy.name, ".runtime-logging-migration.lock"}
    assert not (config / ".runtime-logging-migration.json").exists()
    assert legacy.read_bytes() == original


def test_live_gateway_upgrade_preflight_is_read_only_then_initialization_applies(
    startup_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    config = startup_home / "config"
    config.mkdir(parents=True)
    path = config / "gateway.jsonc"
    original = b'{"config_version":4,"logging":{"runtime":{"level":"debug"}}}\n'
    path.write_bytes(original)
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--preview"])
    main()
    assert json.loads(capsys.readouterr().out)["upgrade_required"] is True
    assert list(config.iterdir()) == [path] and path.read_bytes() == original
    monkeypatch.setattr("sys.argv", ["backyard", "initialize"])
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["configuration"]["state"] == "completed"
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--preview"])
    main()
    assert json.loads(capsys.readouterr().out)["upgrade_required"] is False


def test_startup_resumes_failed_sql_and_repairs_committed_data_forward(
    startup_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只在隔离的原 owner 上模拟两个新版本，不改变生产迁移链。"""
    memory = startup.memory
    path = startup_home / memory.PERSONAL_DATABASE
    initial = memory._MIGRATIONS
    gateway_id = startup.load_or_create_gateway_id(startup_home / "state/gateway/identity.json")
    with closing(memory.AgentMemoryStore.personal(startup_home, gateway_id)), closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        db.execute("INSERT INTO facts VALUES (1, '原始')")

    def migrate(*steps: str, preview: bool = False) -> dict[str, object]:
        monkeypatch.setattr(memory, "_MIGRATIONS", (*initial, *steps))
        return prepare_startup_migrations(
            backyard_home=startup_home, gateway_root=startup_home / "state/gateway",
            project_root=Path.cwd(), preview=preview,
        )

    def rows(file: Path) -> list[tuple[int, str]]:
        with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT * FROM facts ORDER BY id").fetchall()

    incorrect = "UPDATE facts SET body='待修正' WHERE id=1;"
    broken = "INSERT INTO missing_step VALUES (1);"
    original = [(1, "原始")]
    assert "agent_memory" in migrate(incorrect, broken, preview=True)
    with pytest.raises(sqlite3.OperationalError, match="stage=initialize") as failure:
        migrate(incorrect, broken)
    assert failure.value.sqlite_errorcode == sqlite3.SQLITE_ERROR
    assert "missing_step" not in str(failure.value) and str(path) not in str(failure.value)
    assert isinstance(failure.value.__cause__, sqlite3.OperationalError)
    assert "missing_step" in str(failure.value.__cause__)
    assert rows(path) == original
    assert SQLiteStateDatabase.preview_upgrade(path, (*initial, incorrect, broken)) == len(initial)
    backup = next(path.parent.glob(f"agent-memory.sqlite.v{len(initial)}-*.bak"))
    assert rows(backup) == original

    completed = "CREATE INDEX idx_body ON facts(body);"
    migrate(incorrect, completed)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO facts VALUES (2, '升级后新增')")
    repair = "UPDATE facts SET body='修正' WHERE id=1 AND body='待修正';"
    migrate(incorrect, completed, repair)
    assert rows(path) == [(1, "修正"), (2, "升级后新增")]
    assert rows(next(path.parent.glob(f"agent-memory.sqlite.v{len(initial)+2}-*.bak"))) == [(1, "待修正"), (2, "升级后新增")]
    assert rows(backup) == original
    assert "agent_memory" not in migrate(incorrect, completed, repair)


def test_migrate_checks_missing_configuration_before_writing_memory(
    startup_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = startup_home / startup.memory.PERSONAL_DATABASE
    startup.load_or_create_gateway_id(startup_home / "state/gateway/identity.json")
    with SQLiteStateDatabase(path=path, schema_version=2, migrations=startup.memory._MIGRATIONS[:2]):
        pass
    original = path.read_bytes()
    monkeypatch.setattr("sys.argv", ["backyard", "migrate", "--project-root", str(Path.cwd())])
    with pytest.raises(FileNotFoundError, match="没有可迁移的完整用户配置"):
        main()
    assert path.read_bytes() == original
    assert not list(path.parent.glob("agent-memory.sqlite.v2-*.bak"))


def test_rollback_checks_are_read_only_and_reject_pending_migrations(
    startup_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    config = startup_home / "config"
    config.mkdir(parents=True)
    source = config / "gateway.jsonc"
    original = b'{"config_version":4,"logging":{"runtime":{"level":"debug"}}}\n'
    source.write_bytes(original)
    monkeypatch.setattr("sys.argv", ["backyard", "migrate", "--preview", "--rollback-check"])
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["rollback_check"] == 1 and result["read_only"] is True
    assert result["upgrade_required"] is True
    assert list(config.iterdir()) == [source] and source.read_bytes() == original


@pytest.mark.parametrize("preview", [True, False])
@pytest.mark.parametrize("fault,reason", [
    ("config_version", "支持范围"),
    ("sqlite_version", "账本版本未知"),
    ("sqlite_missing_table", "迁移账本声明的表缺失"),
    ("logging_conflict", "需要用户决定"),
    ("target_schema", "配置验证失败"),
    ("identity_conflict", "workspace_identity_mismatch"),
    ("resource_ledger", "旧资源账本非空"),
])
def test_registered_legacy_layout_checks_all_sources_before_any_write(
    legacy_gateway: LegacyGateway, monkeypatch: pytest.MonkeyPatch,
    legacy_workspace_payload: dict[str, object], preview: bool, fault: str, reason: str,
) -> None:
    case = legacy_gateway
    workspace = case.directory / "workspace-0"
    legacy = workspace / ".bkyd/workspace.jsonc"
    legacy.write_text(json.dumps({**legacy_workspace_payload, "config_version": WORKSPACE_CONFIG_VERSION}), encoding="utf-8")
    config = case.directory / "home/config"
    config.mkdir(parents=True)
    if fault in {"sqlite_version", "sqlite_missing_table"}:
        with closing(sqlite3.connect(case.database)) as connection:
            if fault == "sqlite_version":
                connection.execute("INSERT INTO schema_migrations VALUES (?, 'future')", (len(_GATEWAY_MIGRATIONS) + 1,))
            else:
                connection.execute("DROP TABLE guest_tracking")
            connection.commit()
    elif fault == "resource_ledger":
        (workspace / ".bkyd/resources.json").write_text('{"records":[{}],"leases":[]}', encoding="utf-8")
    elif fault == "identity_conflict":
        identity_path = workspace / ".bkyd/workspace-identity.json"
        identity = json.loads(identity_path.read_text(encoding="utf-8"))
        identity["workspace_id"] = case.metadata["workspaces"]["gw_local_1"]["workspace_id"]
        identity_path.write_text(json.dumps(identity), encoding="utf-8")
    else:
        payloads = {
            "config_version": {"config_version": 999},
            "logging_conflict": {"config_version": 4, "ui": {"theme": {"default_theme_id": "custom", "custom_themes": []}}},
            "target_schema": {"config_version": 4, "unsupported_setting": True},
        }
        (config / "gateway.jsonc").write_text(json.dumps(payloads[fault]), encoding="utf-8")
    before = {path.relative_to(case.directory): path.read_bytes() if path.is_file() else None
              for path in case.directory.rglob("*")}
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--project-root", str(Path.cwd()),
                                    *(["--preview"] if preview else [])])
    with pytest.raises(ValueError, match=reason):
        main()
    assert {path.relative_to(case.directory): path.read_bytes() if path.is_file() else None
            for path in case.directory.rglob("*")} == before


@pytest.mark.parametrize("preview", [True, False])
@pytest.mark.parametrize("fault", ["generation", "route"])
def test_unsettled_identity_is_rejected_before_gateway_configuration_publish(
    legacy_gateway: LegacyGateway, monkeypatch: pytest.MonkeyPatch,
    preview: bool, fault: str,
) -> None:
    case = legacy_gateway
    config = case.directory / "home/config"
    config.mkdir(parents=True)
    payload = {"config_version": 4, "logging": {"runtime": {"level": "info"}}}
    (config / "gateway.jsonc").write_text(json.dumps(payload), encoding="utf-8")
    with closing(sqlite3.connect(case.database)) as connection:
        if fault == "generation":
            connection.execute(
                "INSERT INTO gateway_runtime_generation "
                "(config_domain,generation_id,loaded_source,effective_digest,listener_state,state,created_at,updated_at) "
                "VALUES ('gateway','unsettled','active','digest','serving','active','before','before')"
            )
        else:
            raw = connection.execute("SELECT payload_json FROM gateway_workspace_registry WHERE workspace_id='gw_local_0'").fetchone()[0]
            target = json.loads(raw)
            target["active_request_count"] = 1
            connection.execute("UPDATE gateway_workspace_registry SET payload_json=? WHERE workspace_id='gw_local_0'", (json.dumps(target),))
        connection.commit()
    before = {path.relative_to(case.directory): path.read_bytes() if path.is_file() else None
              for path in case.directory.rglob("*")}
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--project-root", str(Path.cwd()),
                                    *(["--preview"] if preview else [])])
    with pytest.raises(ValueError, match="身份迁移存在冲突或未结算来源"):
        main()
    assert {path.relative_to(case.directory): path.read_bytes() if path.is_file() else None
            for path in case.directory.rglob("*")} == before


@pytest.mark.parametrize("legacy_gateway", [True], indirect=True)
@pytest.mark.parametrize("preview", [True, False])
def test_unverified_remote_is_rejected_before_gateway_configuration_publish(
    legacy_gateway: LegacyGateway, monkeypatch: pytest.MonkeyPatch,
    preview: bool,
) -> None:
    case = legacy_gateway
    config = case.directory / "home/config"
    config.mkdir(parents=True)
    payload = {"config_version": 4, "logging": {"runtime": {"level": "info"}}}
    (config / "gateway.jsonc").write_text(json.dumps(payload), encoding="utf-8")
    before = {path.relative_to(case.directory): path.read_bytes() if path.is_file() else None
              for path in case.directory.rglob("*")}
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--project-root", str(Path.cwd()),
                                    *(["--preview"] if preview else [])])
    with pytest.raises(ValueError, match="remote_identity_probe_failed"):
        main()
    assert {path.relative_to(case.directory): path.read_bytes() if path.is_file() else None
            for path in case.directory.rglob("*")} == before


def test_only_live_preview_defers_generation_settlement_to_original_stop(
    legacy_gateway: LegacyGateway, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    case = legacy_gateway
    with closing(sqlite3.connect(case.database)) as connection:
        connection.execute(
            "INSERT INTO gateway_runtime_generation "
            "(config_domain,generation_id,process_id,loaded_source,effective_digest,listener_state,state,created_at,updated_at) "
            "VALUES ('gateway','live',?,'active','digest','serving','active','before','before')", (os.getpid(),),
        )
        connection.commit()
    before = case.dump()
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--preview", "--project-root", str(Path.cwd())])
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["workspace_identity"] == {"state": "migration_required"}
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--project-root", str(Path.cwd())])
    with pytest.raises(ValueError, match="unsettled_control_state"):
        main()
    assert case.dump() == before


@pytest.mark.parametrize("preview", [False, True])
def test_legacy_workspace_layout_is_preserved_without_an_accepted_baseline(
    startup_home: Path, monkeypatch: pytest.MonkeyPatch,
    legacy_workspace_payload: dict[str, object], preview: bool,
) -> None:
    config = startup_home / "config"
    config.mkdir(parents=True)
    legacy = config / "backyard.jsonc"
    legacy.write_text(json.dumps(legacy_workspace_payload), encoding="utf-8")
    original = legacy.read_bytes()
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", *(["--preview"] if preview else [])])
    with pytest.raises(ValueError, match="缺少已验收升级基线"):
        main()
    assert list(startup_home.rglob("*")) == [config, legacy]
    assert legacy.read_bytes() == original




def test_registered_and_explicit_workspace_layout_refuses_before_identity_publication(
    legacy_gateway: LegacyGateway, monkeypatch: pytest.MonkeyPatch,
    legacy_workspace_payload: dict[str, object],
) -> None:
    case = legacy_gateway
    workspace = case.directory / "workspace-0"
    source = workspace / ".bkyd/backyard.jsonc"
    source.write_text(json.dumps(legacy_workspace_payload), encoding="utf-8")
    before = {path: path.read_bytes() for path in case.directory.rglob("*") if path.is_file()}
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--project-root", str(Path.cwd()),
                                    "--workspace", str(workspace)])
    with pytest.raises(ValueError, match="缺少已验收升级基线"):
        main()
    assert {path: path.read_bytes() for path in case.directory.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("state", ["prepared", "applying"])
def test_initialize_resumes_original_identity_plan_after_publish_interruption(
    legacy_gateway: LegacyGateway, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], state: str,
) -> None:
    case = legacy_gateway
    journal_path = case.root / ".workspace-identity-migration.json"
    original_write = publisher.atomic_write

    def interrupt(path: Path, content: bytes, mode: int = 0o600) -> None:
        if (state == "prepared" and path == journal_path and json.loads(content).get("state") == "applying"
                or state == "applying" and path == case.root / "navigation/workspace-tree.json"):
            raise OSError("身份发布中断")
        original_write(path, content, mode)

    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--project-root", str(Path.cwd())])
    with monkeypatch.context() as patch:
        patch.setattr(publisher, "atomic_write", interrupt)
        with pytest.raises(OSError, match="身份发布中断"):
            main()
    frozen = json.loads(journal_path.read_text(encoding="utf-8"))
    assert frozen["state"] == state
    backups = {path: path.read_bytes() for path in Path(frozen["backup_root"]).rglob("*") if path.is_file()}
    with monkeypatch.context() as patch:
        patch.setattr("sys.argv", ["backyard", "initialize", "--preview"])
        main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {"recovery": {"state": "migration_required"}}
    assert json.loads(journal_path.read_text(encoding="utf-8")) == frozen
    main()
    result = json.loads(capsys.readouterr().out)["upgrades"]["workspace_identity"]
    assert result["state"] == "completed"
    assert result["migration_id"] == frozen["migration_id"]
    assert result["backup_root"] == frozen["backup_root"]
    assert list(Path(frozen["backup_root"]).parent.iterdir()) == [Path(frozen["backup_root"])]
    assert {path: path.read_bytes() for path in backups} == backups
    with closing(sqlite3.connect(case.database)) as connection:
        rows = connection.execute("SELECT gateway_id,workspace_id FROM gateway_workspace_registry").fetchall()
    assert set(rows) == {(case.gateway_id, value["workspace_id"])
                         for alias, value in case.metadata["workspaces"].items() if alias.startswith("gw_local_")}


@pytest.mark.parametrize("preview", [True, False])
def test_old_home_source_is_not_moved_before_other_config_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_workspace_payload: dict[str, object], preview: bool,
) -> None:
    home = tmp_path / "user-home"
    source = home / ".bkyd/backyard.jsonc"
    source.parent.mkdir(parents=True)
    source.write_text(json.dumps(legacy_workspace_payload), encoding="utf-8")
    config = home / ".backyard/config"
    config.mkdir(parents=True)
    (config / "workspace_local.jsonc").write_text('{"config_version":999}', encoding="utf-8")
    monkeypatch.delenv("BACKYARD_HOME", raising=False)
    monkeypatch.delenv("BACKYARD_GATEWAY_ROOT", raising=False)
    monkeypatch.delenv("BACKYARD_DEFAULT_USER_WORKSPACE_ROOT", raising=False)
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--home", str(home),
                                    *(["--preview"] if preview else [])])
    before = {path.relative_to(home): path.read_bytes() if path.is_file() else None for path in home.rglob("*")}
    with pytest.raises(ValueError, match="缺少已验收升级基线"):
        main()
    assert {path.relative_to(home): path.read_bytes() if path.is_file() else None for path in home.rglob("*")} == before


@pytest.mark.parametrize("preview", [True, False])
@pytest.mark.parametrize("inherited", [True, False])
def test_startup_loads_gateway_root_from_env_without_overriding_inherited_value(
    startup_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    preview: bool, inherited: bool,
) -> None:
    root = startup_home / "configured-gateway"
    root.mkdir(parents=True)
    database = root / "gateway.sqlite"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT)")
        connection.execute("INSERT INTO schema_migrations VALUES(999, 'future')")
        connection.commit()
    config = startup_home / "config"
    config.mkdir()
    (config / ".env").write_text(f"BACKYARD_GATEWAY_ROOT={root}\n", encoding="utf-8")
    if inherited:
        monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(startup_home / "inherited-gateway"))
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", *(["--preview"] if preview else [])])
    before = database.read_bytes()
    if inherited:
        main()
        assert json.loads(capsys.readouterr().out)["upgrades"] == {}
    else:
        with pytest.raises(ValueError, match="账本版本未知"):
            main()
        assert sorted(path.name for path in config.iterdir()) == [".env"]
    assert database.read_bytes() == before


@pytest.mark.parametrize("preview", [True, False])
def test_selected_gateway_checks_extra_old_gateway_before_moving_it(
    legacy_gateway: LegacyGateway, monkeypatch: pytest.MonkeyPatch,
    legacy_workspace_payload: dict[str, object], preview: bool,
) -> None:
    case = legacy_gateway
    home = case.directory / "user-home"
    backyard_home = home / ".backyard"
    legacy_gateway_root = backyard_home / "backyard_workspace/.bkyd/gateway"
    shutil.copytree(case.root, legacy_gateway_root)
    with closing(sqlite3.connect(legacy_gateway_root / "gateway.sqlite")) as connection:
        connection.execute("INSERT INTO schema_migrations VALUES (?, 'future')", (len(_GATEWAY_MIGRATIONS) + 1,))
        connection.commit()
    workspace = case.directory / "workspace-0"
    (workspace / ".bkyd/workspace.jsonc").write_text(
        json.dumps({**legacy_workspace_payload, "config_version": WORKSPACE_CONFIG_VERSION}), encoding="utf-8",
    )
    config = backyard_home / "config"
    config.mkdir()
    (config / ".env").write_text(f"BACKYARD_GATEWAY_ROOT={case.directory / 'selected-gateway'}\n", encoding="utf-8")
    monkeypatch.delenv("BACKYARD_HOME", raising=False)
    monkeypatch.delenv("BACKYARD_GATEWAY_ROOT", raising=False)
    monkeypatch.delenv("BACKYARD_DEFAULT_USER_WORKSPACE_ROOT", raising=False)
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--home", str(home),
                                    *(["--preview"] if preview else [])])
    before = {path.relative_to(case.directory): path.read_bytes() if path.is_file() else None
              for path in case.directory.rglob("*")}
    with pytest.raises(ValueError, match="账本版本未知"):
        main()
    assert {path.relative_to(case.directory): path.read_bytes() if path.is_file() else None
            for path in case.directory.rglob("*")} == before


def test_initialize_previews_and_retires_only_empty_resource_ledger(
    startup_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "workspace"
    ledger = workspace / ".bkyd/resources.json"
    ledger.parent.mkdir(parents=True)
    original = b'{\n  "records": [], "leases": []\n}\n'
    ledger.write_bytes(original)
    arguments = ["backyard", "initialize", "--workspace", str(workspace)]
    monkeypatch.setattr("sys.argv", [*arguments, "--preview"])
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {"empty_resource_ledgers": {
        "state": "migration_required", "workspaces": [str(workspace)],
    }}
    assert ledger.read_bytes() == original and list(ledger.parent.iterdir()) == [ledger]
    assert not startup_home.exists()
    monkeypatch.setattr("sys.argv", arguments)
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"]["empty_resource_ledgers"] == {
        "state": "completed", "workspaces": [str(workspace)],
    }
    assert not ledger.exists()
    assert ledger.with_name("resources.json.retired-empty.bak").read_bytes() == original
    assert not (workspace / ".bkyd/resources.sqlite").exists()
    assert not (workspace / ".bkyd/state/workspace.sqlite").exists()
    main()
    assert json.loads(capsys.readouterr().out)["upgrades"] == {}


@pytest.mark.parametrize("storage", ["sqlite", "json"])
def test_registration_upgrade_requires_verified_source_and_survives_restart(
    startup_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], storage: str,
) -> None:
    install_user_configuration(config_root=startup_home / "config", profile="default")
    root = startup_home / "state/gateway"
    gateway_id = startup.load_or_create_gateway_id(root / "identity.json")
    source = root / "workspaces.json"
    database = root / "gateway.sqlite"
    payload = {
        "schema_version": 14, "gateway_id": gateway_id, "targets": [], "managed_backends": [],
        "remote_gateway_connections": [{
            "connection_id": "rgw_upgrade", "name": "remote", "host": "remote.example", "port": 22,
            "username": "user", "remote_gateway_port": 8014, "remote_gateway_id": "gateway_" + "1" * 32,
            "protocol_version": FEDERATION_PROTOCOL_VERSION, "source_owner": "manual",
        }],
    }
    if storage == "sqlite":
        with GatewayStateStore(path=database) as store:
            store.replace_workspace_registry(payload, expected_revision=0)
    else:
        source.write_text(json.dumps(payload))

    def run(*args: str) -> dict:
        monkeypatch.setattr("sys.argv", ["backyard", *args, "--project-root", str(Path.cwd())])
        main()
        return json.loads(capsys.readouterr().out)["upgrades"]

    original = startup._registry(root)
    with monkeypatch.context() as mismatch:
        mismatch.setattr(startup, "load_or_create_gateway_id", lambda *args, **kwargs: "gateway_" + "2" * 32)
        with pytest.raises(ValueError, match="原 Gateway 注册身份缺失或不一致"):
            run("migrate", "--preview")
    assert run("migrate", "--preview")["connection_registrations"]["state"] == "migration_required"
    assert startup._registry(root) == original and not (root / "migration-backups").exists()
    report = run("migrate")["connection_registrations"]
    assert report["state"] == "completed"
    backup = Path(report["backup_root"])
    if storage == "sqlite":
        with closing(sqlite3.connect(backup / "gateway.before.sqlite")) as connection:
            assert startup.read_workspace_registry(connection) == original
    else:
        assert json.loads((backup / "workspaces.before.json").read_text()) == original
    current = startup._registry(root)
    assert current["schema_version"] == REGISTRY_SCHEMA_VERSION
    registration = current["remote_gateway_connections"][0]["registration_id"]
    assert len(registration) == 32
    assert "connection_registrations" not in run("migrate", "--preview")
    assert "connection_registrations" not in run("initialize", "--gateway-startup")
    with GatewayStateStore(path=database) as store, closing(GatewayWorkspaceRegistry(
        gateway_id=gateway_id, storage_path=source, state_store=store,
    )) as registry:
        assert registry.connection_registration_id("rgw_upgrade") == registration
    assert startup._registry(root)["remote_gateway_connections"][0]["registration_id"] == registration
