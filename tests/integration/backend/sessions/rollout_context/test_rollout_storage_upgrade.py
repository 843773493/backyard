"""验证已登记 Thread 的延迟升级、失败回滚与封存请求及修订事实的保留。"""

import asyncio
import errno
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from zlib import decompress

import pytest

from app.core.filesystem import native_io_path
from app.core.identifier import create_uuid_hex
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.plans.request import ContextRequestPlan
from app.services.business.job.service import JobService
from app.services.infrastructure.message_stream_store import MessageStreamStore
from app.services.infrastructure.rollout_checkpoint_runtime import (
    RolloutCheckpointRuntime,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.execution.directory import (
    read_directory_activity,
)
from app.services.infrastructure.rollout_context.storage.migrations.v42_sqlite_to_v43_sqlite import (
    upgrade_rollout_v42,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ROLLOUT_PAGE_SIZE,
    ROLLOUT_SCHEMA_VERSION,
)
from configs.maintenance import runtime_logging_commit
from configs.maintenance.session_history import (
    LEGACY_ROLLOUT_STORAGE_JOURNAL,
    ROLLOUT_STORAGE_JOURNAL,
    UnsupportedHistorySchemaError,
    migrate_session_history,
    preview_rollout_schema_upgrades,
    preview_rollout_storage,
)
from configs.maintenance.startup import prepare_startup_migrations
from tests.support.rollout.context_registry import (
    read_assembly_v2_signatures,
    restore_rollout_v42,
    restore_rollout_v44,
    restore_rollout_v82,
    restore_rollout_v86,
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)


def _assert_migrated_manifest(actual: bytes, expected: bytes) -> None:
    migrated = json.loads(decompress(actual))
    current = json.loads(decompress(expected))
    assert migrated.pop("v2_evidence") == []
    assert migrated.pop("plan_hash") and current.pop("plan_hash")
    assert migrated == current


@pytest.mark.parametrize(("source_version", "interrupt_publish"), [(42, False), (43, False), (43, True), (82, False), (82, True)])
def test_upgrade_compacts_in_one_publication(registry_db, source_version, interrupt_publish, monkeypatch, session_bundle_factory):
    saver, session, connection, accepted = registry_db
    storage = saver._storage.storage
    thread = storage.main_thread_id(session)
    workspace = storage.sessions_dir.parent.parent
    index = storage.index_path(session, thread_id=thread)
    jsonl = index.with_name("rollout.jsonl")
    body = {"instructions": "保留原请求正文"}
    ref = ContextRef.request_only_ref(
        "manifest-ref", session_id=session, thread_id=thread, plan_id="sealed",
        source_ref="manifest-ref", source_revision="1", content=body,
    )
    sealed_input = ContextRequestPlan(
        session, thread, "sealed", refs=(ref,), plan_creation_idempotency_key="sealed-key",
    )
    registered = saver.create_context_plan(session, sealed_input)
    sealed = saver.seal_context_plan(
        session, thread, registered.draft, turn_id=accepted["turn_id"],
        execution_id=accepted["initial_execution_id"], provider_version="migration-test",
        wire_profile=None, wire_params=None, seal_idempotency_key="seal",
        request_only_content={ref.ref_id: body},
    )
    detail_ref = next(entry.detail_ref for entry in sealed.selection if entry.detail_ref is not None)
    original_detail = saver.read_context_plan_detail(
        session, thread, detail_ref=detail_ref, include_sensitive=True,
    )
    original_sealed = saver.get_context_plan_registration(session, thread_id=thread, plan_id="sealed")
    draft = ContextRequestPlan(session, thread, "revised", refs=(), plan_creation_idempotency_key="draft-key")
    original_draft = saver.create_context_plan(session, draft)
    revised = saver.revise_context_plan(session, replace(draft, history_view_revision=1), expected_revision=0)
    members = connection.execute(
        "SELECT * FROM context_view_items ORDER BY view_id,logical_item_ordinal",
    ).fetchall()
    turn_coordinates = connection.execute(
        "SELECT * FROM context_view_turns ORDER BY view_id,logical_turn_ordinal",
    ).fetchall()
    prior_epoch, = connection.execute("SELECT projection_epoch FROM checkpoint_namespace_state").fetchone()
    old_details = index.with_name("context-plan-details")
    detail_relative = Path(detail_ref.assembly_id, detail_ref.detail_id)
    old_detail_path = old_details / detail_relative
    previous_journal = workspace / ".bkyd" / LEGACY_ROLLOUT_STORAGE_JOURNAL
    previous_receipt = b'{"format_version":1,"state":"completed"}'
    queue_snapshot = saver.execution_queue_snapshot(session, thread)
    admission = saver.execution_admission_for_job(session, thread_id=thread, job_id="registry-job")
    terminal = saver.execution_terminal_result(admission)
    activity = saver.execution_queue_activity(session, thread, limit=8)
    completions = saver.execution_completions(session, thread, after_commit_id=None)
    notice_ids = [f"execution:{admission.execution_id}"]
    notices = saver.thread_notices.snapshot(session, thread, notice_ids)
    questions = saver.user_questions.summary(session, thread)
    explicit_recovery = source_version == 43 and interrupt_publish
    with connection:
        if source_version == 82:
            payload, = connection.execute("SELECT payload FROM context_plan_details").fetchone()
            old_detail_path.parent.mkdir(parents=True)
            old_detail_path.write_bytes(payload)
            restore_rollout_v82(connection)
            previous_journal.write_bytes(previous_receipt)
        else:
            restore_rollout_v42(connection)
    original_signatures = read_assembly_v2_signatures(connection)
    if source_version == 43:
        upgrade_rollout_v42(connection, jsonl=jsonl)
    connection.close()
    original_jsonl = jsonl.read_bytes()
    original = index.read_bytes()
    detail_bytes = old_detail_path.read_bytes()
    plan = preview_rollout_storage(workspace)
    assert plan is not None and [path for path, _ in plan.databases] == [index]
    assert index.read_bytes() == original

    home = workspace.with_name("backyard-home")
    startup = {
        "backyard_home": home, "gateway_root": home / "state/gateway", "project_root": Path.cwd(),
        "workspaces": (workspace,),
    }
    journal_path = workspace / ".bkyd" / ROLLOUT_STORAGE_JOURNAL
    if source_version == 82:
        open_file = Path.open

        def open_without_detail_access(path, *args, **kwargs):
            if path == native_io_path(old_detail_path):
                raise PermissionError(errno.EACCES, "Access denied", str(path))
            return open_file(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", open_without_detail_access)
            assert "rollout_storage" not in prepare_startup_migrations(**startup, preview=True)
            with pytest.raises(PermissionError, match="当前用户无法读取升级原件") as denied:
                preview_rollout_schema_upgrades(workspace, check_detail_access=True)
        assert Path(denied.value.filename) == native_io_path(old_detail_path)
        assert index.read_bytes() == original
        assert not (workspace / ".bkyd/session-history-migrations").exists()
        assert not journal_path.exists()
    assert "rollout_storage" not in prepare_startup_migrations(**startup, preview=True)
    assert "rollout_storage" not in prepare_startup_migrations(**startup)
    assert index.read_bytes() == original
    assert not journal_path.exists()
    assert old_detail_path.read_bytes() == detail_bytes
    if interrupt_publish:
        rename = runtime_logging_commit.rename_entry_exclusive

        def interrupt_after_move(source, target):
            assert source == old_details
            with closing(sqlite3.connect(index)) as published:
                assert published.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)
            rename(source, target)
            raise OSError("模拟目录改名后的中断")

        if explicit_recovery:
            with monkeypatch.context() as patch:
                patch.setattr(runtime_logging_commit, "rename_entry_exclusive", interrupt_after_move)
                with pytest.raises(OSError, match="模拟目录改名后的中断"):
                    migrate_session_history(workspace, rollout_storage=True)
            assert json.loads(journal_path.read_bytes())["state"] == "applying"
            assert not old_details.exists()

    if not explicit_recovery:
        cold_session = f"ses_{create_uuid_hex()}"
        session_bundle_factory(storage.sessions_dir, cold_session)
        cold_thread = storage.main_thread_id(cold_session)
        storage.initialize(cold_session, thread_id=cold_thread)
        cold_index = storage.index_path(cold_session, thread_id=cold_thread)
        with closing(sqlite3.connect(cold_index)) as cold_source, cold_source:
            restore_rollout_v82(cold_source)
        cold_bytes = cold_index.read_bytes()
        assert "rollout_storage" not in prepare_startup_migrations(**startup)
        assert index.read_bytes() == original
        assert not journal_path.exists()
        assert old_detail_path.read_bytes() == detail_bytes
        assert saver.execution_admission_for_job(session, thread_id=thread, job_id="registry-job") == admission
        assert saver.execution_terminal_result(admission) == terminal
        assert saver.pending_runtime_wakeups(session, thread) == ()
        assert saver.execution_queue_activity(session, thread, limit=8) == activity
        assert saver.execution_completions(session, thread, after_commit_id=None) == completions
        assert saver.thread_notices.snapshot(session, thread, notice_ids) == notices
        assert saver.user_questions.summary(session, thread) == questions
        if source_version == 82:
            assert saver.execution_queue_snapshot(session, thread) == queue_snapshot
        assert saver._storage.executions.local_internal_interrupts(session, thread) == ()
        with storage.read_connection(session, thread, stable_metadata=True) as connection:
            assert read_directory_activity(
                connection, session, thread, None, deferred_version=storage._deferred_rollout_version(connection),
            ).accepted_at is not None
        assert index.read_bytes() == original
        assert cold_index.read_bytes() == cold_bytes

        def open_thread():
            with storage.open_read_snapshot(session, thread) as snapshot:
                return snapshot.connection.execute("SELECT schema_version FROM database_meta").fetchone()[0]

        async def open_with_lease():
            async with (
                saver._context_reader.read_lease(session, thread),
                saver._context_reader.read_lease(session, thread),
            ):
                return open_thread()

        if interrupt_publish:
            with monkeypatch.context() as patch:
                patch.setattr(runtime_logging_commit, "rename_entry_exclusive", interrupt_after_move)
                with pytest.raises(OSError, match="模拟目录改名后的中断"):
                    open_thread()
            assert json.loads(index.with_name(ROLLOUT_STORAGE_JOURNAL).read_bytes())["state"] == "applying"
            assert saver.execution_admission_for_job(session, thread_id=thread, job_id="registry-job") == admission
            assert "rollout_storage" not in prepare_startup_migrations(**startup, preview=True)
            assert "rollout_storage" not in prepare_startup_migrations(**startup)
            with pytest.raises(RuntimeError, match="独立 Rollout 升级记录"):
                preview_rollout_storage(workspace)
            assert json.loads(index.with_name(ROLLOUT_STORAGE_JOURNAL).read_bytes())["state"] == "applying"

        with ThreadPoolExecutor(max_workers=2) as pool:
            opened = pool.submit(open_thread)
            leased = pool.submit(lambda: asyncio.run(open_with_lease()))
            assert opened.result() == leased.result() == ROLLOUT_SCHEMA_VERSION
        assert cold_index.read_bytes() == cold_bytes
        journal_path, = (workspace / ".bkyd/session-history-migrations").glob(f"*/{ROLLOUT_STORAGE_JOURNAL}")
        result = json.loads(journal_path.read_bytes())
    else:
        result, = prepare_startup_migrations(**startup)["rollout_storage"]["migrations"]
    assert result["state"] == "completed"
    body_asset, asset, moved = json.loads(journal_path.read_bytes())["assets"]
    assert Path(body_asset["before"]).read_bytes() == original_jsonl
    assert moved["path"] == str(old_details)
    archived_details = Path(moved["before"])
    assert archived_details.parent == Path(str(result["backup_root"]))
    assert (archived_details / detail_relative).read_bytes() == detail_bytes
    assert not old_details.exists()
    assert len(list((workspace / ".bkyd/session-history-migrations").iterdir())) == 1
    with closing(sqlite3.connect(asset["before"])) as backup:
        assert backup.execute("SELECT schema_version FROM database_meta").fetchone() == (source_version,)
        if source_version == 42:
            assert backup.execute("SELECT ref_id FROM context_plan_refs").fetchall() == [(ref.ref_id,)]
            assert backup.execute("SELECT creation_json=draft_json FROM context_plans WHERE plan_id='sealed'").fetchone() == (1,)

    with closing(sqlite3.connect(index)) as new:
        assert new.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)
        assert new.execute(
            "SELECT payload FROM context_plan_details WHERE relative_path=?",
            ((Path("rollout", old_details.name) / detail_relative).as_posix(),),
        ).fetchone() == (detail_bytes,)
        assert new.execute("PRAGMA page_size").fetchone() == (ROLLOUT_PAGE_SIZE,)
        assert new.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert new.execute("SELECT projection_epoch FROM checkpoint_namespace_state").fetchone() == (prior_epoch + 1,)
        assert new.execute(
            "SELECT name FROM sqlite_schema WHERE name IN ('context_plan_contributions','context_plan_refs',"
            "'tool_set_snapshots','context_view_text_locations')",
        ).fetchall() == []
        assert new.execute("SELECT * FROM context_view_items ORDER BY view_id,logical_item_ordinal").fetchall() == members
        assert new.execute(
            "SELECT * FROM context_view_turns ORDER BY view_id,logical_turn_ordinal",
        ).fetchall() == turn_coordinates
        assert new.execute("SELECT assembly_id,replay_retired_at FROM context_assemblies").fetchall() == [
            (sealed.assembly_id, None),
        ]
        assert read_assembly_v2_signatures(new) == original_signatures
        creations = dict(new.execute("SELECT plan_id,creation_manifest FROM context_plans"))
        assert creations["sealed"] == b""
        _assert_migrated_manifest(creations["revised"], original_draft.draft_manifest)
        assert new.execute(
            "SELECT from_version,to_version FROM schema_migrations WHERE from_version>=? "
            "AND status='completed' ORDER BY migration_id", (source_version,),
        ).fetchall() == [(old, old + 1) for old in range(source_version, ROLLOUT_SCHEMA_VERSION)]
        assert new.execute(
            "SELECT count(*) FROM sqlite_schema WHERE type='index' AND name IN ("
            "'item_catalog_created_at_seek','execution_queue_pending_result_batch',"
            "'execution_queue_pending_result_boundary','tool_calls_fork_missing_result_item')"
        ).fetchone() == (4,)
        assert new.execute("SELECT count(*) FROM item_catalog WHERE created_at_utc_us IS NOT NULL").fetchone()[0] > 0
        assert new.execute("PRAGMA foreign_key_check").fetchall() == []
    assert jsonl.read_bytes() == Path(body_asset["after"]).read_bytes()
    old_items = [json.loads(line) for line in original_jsonl.splitlines()]
    new_items = [json.loads(line) for line in jsonl.read_bytes().splitlines()]
    assert old_items and all(item.pop("format_version") == 4 and item.pop("content_hash") for item in old_items)
    assert all(item.pop("format_version") == 5 for item in new_items)
    assert new_items == old_items
    if not explicit_recovery:
        with storage.write_connection(cold_session, cold_thread) as writer:
            assert writer.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)
    assert preview_rollout_storage(workspace) is None
    assert "rollout_storage" not in prepare_startup_migrations(**startup)
    if source_version == 82:
        assert previous_journal.read_bytes() == previous_receipt
    if explicit_recovery:
        # 显式回退只接受尚未开放业务写入的冻结 SQLite。
        restored = migrate_session_history(workspace, rollout_storage=True, restore=True)
        assert restored is not None and restored["state"] == "restored"
        assert not archived_details.exists()
        assert old_detail_path.read_bytes() == detail_bytes
        assert jsonl.read_bytes() == original_jsonl
        with closing(sqlite3.connect(index)) as old:
            assert old.execute("SELECT schema_version FROM database_meta").fetchone() == (source_version,)
    else:
        with RolloutCheckpointSaver(storage.sessions_dir) as cold:
            snapshot = cold.get_context_assembly(session, thread, assembly_id=sealed.assembly_id)
            snapshot.validate_hashes()
            assert snapshot.v2_evidence == ()
            assert replace(snapshot, v2_evidence=None, plan_hash=sealed.plan_hash, request_hash=sealed.request_hash) == sealed
            assert cold.read_context_plan_detail(
                session, thread, detail_ref=detail_ref, include_sensitive=True,
            ) == original_detail
            for actual, expected in (
                (cold.get_context_plan_registration(session, thread_id=thread, plan_id="sealed"), original_sealed),
                (cold.create_context_plan(session, draft), revised),
            ):
                _assert_migrated_manifest(actual.draft_manifest, expected.draft_manifest)
                assert actual.draft.v2_evidence == ()
                assert replace(
                    actual, draft=replace(actual.draft, v2_evidence=None), draft_manifest=expected.draft_manifest,
                    creation_hash=expected.creation_hash, draft_hash=expected.draft_hash, seal_hash=expected.seal_hash,
                ) == expected


async def test_message_stream_recovery_and_periodic_retirement_leave_v82_rollout_unchanged(registry_db):
    saver, session, connection, accepted = registry_db
    storage = saver._storage.storage
    thread = storage.main_thread_id(session)
    admission = saver.execution_admission_for_job(session, thread_id=thread, job_id="registry-job")
    assert admission is not None
    store = MessageStreamStore(path_resolver=storage._path_resolver)
    await store.open(
        session_id=session, thread_id=thread, turn_id=accepted["turn_id"],
        job_id=admission.job_id, execution_id=admission.execution_id,
    )
    saver.converge_execution(
        session, thread_id=thread, turn_id=accepted["turn_id"], execution_id=admission.execution_id,
        outcome="failed", turn_status="failed", failure={"code": "execution_error", "message": "测试失败"},
    )
    index = storage.index_path(session, thread_id=thread)
    with connection:
        restore_rollout_v82(connection)
    connection.close()
    before = index.read_bytes()
    cold = MessageStreamStore(path_resolver=storage._path_resolver)
    assert await cold.reconcile_thread(session, thread, terminal_status_writer=saver) == 1
    batch = await cold.retire_settled_streams(saver, lambda _: nullcontext())
    assert batch.expired == batch.cleaned == 1
    runtime = RolloutCheckpointRuntime(storage.sessions_dir)
    assert await runtime.prune_rollout_history_storage(
        background_tasks=SimpleNamespace(list_handles=lambda _session_id: ()),
    ) == 0
    assert index.read_bytes() == before
    with closing(sqlite3.connect(index)) as source:
        assert source.execute("SELECT schema_version FROM database_meta").fetchone() == (82,)
    assert not (storage.sessions_dir.parent / "session-history-migrations").exists()


def test_pending_v42_queue_upgrades_only_when_recovery_reads_its_input(registry_db):
    saver, session, connection, accepted = registry_db
    storage = saver._storage.storage
    thread = storage.main_thread_id(session)
    saver.converge_execution(
        session, thread_id=thread, turn_id=accepted["turn_id"], execution_id=accepted["initial_execution_id"],
        outcome="cancelled", turn_status="cancelled",
    )
    identity = JobService.reserve_user_execution_identity()
    message_id = "queued-v42"
    frozen = ExecutionQueueInput(
        identity, message_id, "default", "default", "after_execution", None, None, datetime.now(UTC).isoformat(),
    )
    saver.accept_turn(
        session, thread_id=thread, accepted_ingress_id=message_id, turn_id=identity.turn_id,
        acceptance_idempotency_key=identity.admission_idempotency_key, job_id=identity.job_id,
        admission_idempotency_key=identity.admission_idempotency_key, payload="保留待发输入", payload_kind="text",
        root_item_id=f"item-{message_id}", queue_input=frozen,
    )
    index = storage.index_path(session, thread_id=thread)
    with connection:
        restore_rollout_v42(connection)
    connection.close()
    original = index.read_bytes()
    assert saver.execution_queue_pause(session, thread) is None
    assert saver.composer_queue_receipt(session, thread, "missing-composer-operation") is None
    assert saver.thread_has_pending_execution_work(session, thread)
    _terminal_admission, terminal = saver.job_settlement(
        session, thread_id=thread, job_id=accepted["job_id"],
    )
    assert terminal is not None and terminal.outcome == "cancelled"
    queued, = saver.execution_queue_activity(session, thread, limit=1)["queue"]
    assert queued["job_id"] == identity.job_id and not queued["pending_steering"]
    assert saver.execution_queue_phase(session, thread, identity.job_id) == "queued"
    assert saver.execution_queue_dispatch(session, thread, identity.job_id).phase == "queued"
    assert index.read_bytes() == original
    record, = saver.execution_queue_snapshot(session, thread, validate_inputs=True).records
    assert record.phase == "queued" and record.input == frozen
    with closing(sqlite3.connect(index)) as current:
        assert current.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)


def test_upgrade_rejects_unpublished_intermediate_and_preserves_original(registry_db):
    saver, session, connection, _ = registry_db
    storage = saver._storage.storage
    thread = storage.main_thread_id(session)
    workspace = storage.sessions_dir.parent.parent
    index = storage.index_path(session, thread_id=thread)
    jsonl = index.with_name("rollout.jsonl")
    with connection:
        restore_rollout_v86(connection)
        restore_rollout_v44(connection)
    before = index.read_bytes(), jsonl.read_bytes()

    with pytest.raises(UnsupportedHistorySchemaError, match="不支持 rollout v44"):
        preview_rollout_storage(workspace)

    assert (index.read_bytes(), jsonl.read_bytes()) == before
    assert not (workspace / ".bkyd/session-history-migrations").exists()
