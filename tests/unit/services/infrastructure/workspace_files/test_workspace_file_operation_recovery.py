"""独立进程 os._exit 覆盖原上传 operation 的 durable acceptance 与发布恢复。"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.core.workspace_upload_paths import upload_staging_root
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceFileMutationIntentDTO,
)
from app.schemas.internal_v2.workspace_file_transfers import (
    WorkspaceUploadFile,
    WorkspaceUploadStart,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.file_transfers.up2k import wire_chunk_hash
from app.services.infrastructure.workspace_files.store import WorkspaceFileStore
from app.services.infrastructure.workspace_service import WorkspaceService
from tests.harness.python.run_context import TestRunContext
from tests.support.workspace_file_transfers import deliver_upload
from tests.support.workspaces import prepare_test_workspace

PROBE = r'''
import asyncio, os, sys
from pathlib import Path
from unittest.mock import Mock, patch
from app.schemas.internal_v2.workspace_file_operations import WorkspaceFileMutationIntentDTO
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_service import WorkspaceService
from app.services.infrastructure.workspace_files import operations
from tests.support.workspace_file_transfers import deliver_upload

async def main():
    workspace, boundary, operation_id = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    config = Mock(spec=ConfigService)
    config.get_workspace_file_default_limit.return_value = 500
    service = WorkspaceService(config_service=config, workspace_root=workspace)
    await service.start()
    owner = service.file_operations
    snapshot = await service.list_files(path="target")
    intent = WorkspaceFileMutationIntentDTO(client_operation_id=operation_id, client_sequence=1,
        directory_key=snapshot.directory_key, expected_directory_revision=snapshot.directory_revision)
    accept, check, publish, settle = owner.store.accept, owner._check_preconditions, operations.publish_step, owner._settle
    checks = publications = 0
    def acceptance(**values):
        if boundary == "before_accept": os._exit(86)
        receipt = accept(**values)
        if boundary == "after_accept": os._exit(86)
        return receipt
    def preconditions(record):
        nonlocal checks
        checks += 1
        check(record)
        if boundary == "after_staging" and checks == 2: os._exit(86)
    def publication(stage, target, kind):
        nonlocal publications
        publications += 1
        if boundary == "publishing_before": os._exit(86)
        if boundary == "partial" and publications == 2:
            with target.open("xb") as output:
                output.write(b"external"); output.flush(); os.fsync(output.fileno())
            os._exit(86)
        publish(stage, target, kind)
    def terminal(record, **values):
        if boundary == "after_effect": os._exit(86)
        return settle(record, **values)
    def cleanup(record):
        if boundary == "terminal_before_cleanup": os._exit(86)
        raise AssertionError("非清理边界不应触达此探针")
    with patch.object(owner.store, "accept", acceptance), patch.object(owner, "_check_preconditions", preconditions), patch.object(operations, "publish_step", publication), patch.object(owner, "_settle", terminal):
        if boundary == "terminal_before_cleanup": owner._cleanup = cleanup
        if len(sys.argv) == 5:
            action = sys.argv[4]
            source = owner.paths.workspace_uri + "/target/source.txt"
            await owner.enqueue(kind=action, directory_path="target", scope="workspace", intent=intent,
                                actor="local", data={"source_path": source, "name": "moved.txt" if action == "move" else None})
        else:
            await deliver_upload(service, directory_path="target", intent=intent, entries=[("a.txt", b"a"), ("b.txt", b"b")])
        await asyncio.sleep(10)
    raise AssertionError("崩溃探针没有命中")
asyncio.run(main())
'''


@pytest.fixture
def recovery_case(request):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace = prepare_test_workspace(
        workspace_root=context.runtime_root_for_node(request.node.nodeid) / "workspace",
        template_root=Path.cwd() / "tests/fixtures/workspaces/model_tool_test_workspace",
        template_items=(),
    )
    (workspace / "target").mkdir()
    config = Mock(spec=ConfigService)
    config.get_workspace_file_default_limit.return_value = 500
    yield context, workspace, config
    context.close()


@pytest.mark.parametrize("boundary", ["before_accept", "after_accept", "after_staging", "publishing_before",
                                      "partial", "after_effect", "terminal_before_cleanup"])
async def test_upload_crash_resumes_original_operation_and_retains_external_effect(recovery_case, boundary):
    context, workspace, config = recovery_case
    operation_id = "op_" + uuid4().hex
    child = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", PROBE, str(workspace), boundary, operation_id],
                                   cwd=Path.cwd(), env=os.environ.copy(), capture_output=True, timeout=25, check=False)
    (context.artifacts_dir / f"{boundary}.log").write_bytes(child.stdout + child.stderr)
    assert child.returncode == 86, child.stderr.decode(errors="replace")
    service = WorkspaceService(config_service=config, workspace_root=workspace)
    await service.start()
    try:
        owner = service.file_operations
        if boundary == "before_accept":
            with pytest.raises(KeyError):
                owner.status([operation_id], actor="local")
            assert list((workspace / "target").iterdir()) == []
            assert list(upload_staging_root(workspace).iterdir()) == []
            return
        receipt = owner.status([operation_id], actor="local").operations[0]
        if boundary == "after_accept":
            assert receipt.state == "receiving"
            assert list((workspace / "target").iterdir()) == []
            snapshot = await service.list_files(path="target")
            intent = WorkspaceFileMutationIntentDTO(client_operation_id=operation_id, client_sequence=1,
                directory_key=snapshot.directory_key, expected_directory_revision=snapshot.directory_revision)
            await deliver_upload(service, directory_path="target", intent=intent, entries=[("a.txt", b"a"), ("b.txt", b"b")])
            async with asyncio.timeout(5):
                while receipt.state != "committed":
                    await asyncio.sleep(0.02)
                    receipt = owner.status([operation_id], actor="local").operations[0]
                while owner.store.cleanup_pending():
                    await asyncio.sleep(0.02)
        assert receipt.operation_id == operation_id and receipt.client_sequence == 1
        assert receipt.state == ("rejected" if boundary == "partial" else "committed")
        assert receipt.effect == ("partial" if boundary == "partial" else "complete")
        assert (workspace / "target/a.txt").read_bytes() == b"a"
        assert (workspace / "target/b.txt").read_bytes() == (b"external" if boundary == "partial" else b"b")
        listing = await service.list_files(path="target")
        assert [item.name for item in listing.items] == ["a.txt", "b.txt"]
        assert listing.directory_revision == next(value.directory_revision for value in receipt.directories if value.directory_key.path == listing.path)
        assert owner.store.pending() == () and owner.store.cleanup_pending() == ()
        assert receipt.snapshots and receipt.directories
        assert list(upload_staging_root(workspace).iterdir()) == []
        assert not list((workspace / "target").glob(".boxteam-file-*"))
    finally:
        await service.stop()
        service.close()


@pytest.mark.parametrize("old_version", [3, 4])
async def test_file_database_upgrade_preserves_original_transfer(recovery_case, old_version):
    _, workspace, config = recovery_case
    service = WorkspaceService(config_service=config, workspace_root=workspace)
    await service.start()
    owner = service.file_operations
    operation_id = "op_" + uuid4().hex
    stage_root = upload_staging_root(workspace)
    try:
        listing = await service.list_files(path="target")
        intent = WorkspaceFileMutationIntentDTO(client_operation_id=operation_id, client_sequence=1,
            directory_key=listing.directory_key, expected_directory_revision=listing.directory_revision)
        content = b"pending transfer"
        files = [WorkspaceUploadFile(path="existing.txt", size=len(content), hashes=[wire_chunk_hash(content)])]
        receipt = await owner.upload_receiver.begin("target", "workspace",
            WorkspaceUploadStart(intent=intent, client_id=uuid4().hex, files=files), "local")
        owner.upload_receiver.claim(owner.upload_receiver.get(operation_id, "local"), files, "local")
        accepted = owner.upload_receiver.get(operation_id, "local")
        marker = (stage_root / operation_id / "owner.json").read_bytes()
    finally:
        await service.stop()
        service.close()

    database = workspace / ".boxteam/navigation/workspace-files.sqlite"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DROP INDEX file_transfers_recent")
        connection.execute("DROP INDEX file_transfers_actor_recent")
        if old_version == 3:
            connection.execute("ALTER TABLE operations DROP COLUMN domain")
        connection.execute("CREATE TABLE events (event_id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL)")
        connection.execute("INSERT INTO events(payload) VALUES ('{}')")
        connection.execute(f"PRAGMA user_version={old_version}")
    before = database.read_bytes()

    original = database
    if old_version == 3:
        with pytest.raises(RuntimeError, match="原库保留.*version=3"):
            WorkspaceFileStore(workspace, owner.workspace_id)
        assert database.read_bytes() == before
    else:
        recovered = WorkspaceService(config_service=config, workspace_root=workspace)
        await recovered.start()
        try:
            current = recovered.file_operations.upload_receiver.get(operation_id, "local")
            assert current == accepted
            with closing(sqlite3.connect(database)) as connection:
                assert connection.execute("PRAGMA user_version").fetchone() == (5,)
                assert connection.execute("SELECT name FROM sqlite_schema WHERE name='events'").fetchone() is None
        finally:
            await recovered.stop()
            recovered.close()
        original, = database.parent.glob("workspace-files.sqlite.v4-*.bak")

    assert (stage_root / operation_id / "owner.json").read_bytes() == marker
    with closing(sqlite3.connect(original)) as connection:
        assert connection.execute("SELECT operation_id,state,queue_seq FROM operations").fetchall() == [
            (receipt.operation_id, "receiving", receipt.queue_seq),
        ]
        assert connection.execute("SELECT count(*) FROM events").fetchone() == (1,)


@pytest.mark.parametrize("action", ["delete", "move"])
async def test_relocation_restart_reconciles_original_inode_without_touching_replacement(recovery_case, action):
    context, workspace, config = recovery_case
    source = workspace / "target/source.txt"
    source.write_bytes(b"original")
    original_inode = source.stat().st_ino
    operation_id = "op_" + uuid4().hex
    child = await asyncio.to_thread(subprocess.run,
        [sys.executable, "-c", PROBE, str(workspace), "after_effect", operation_id, action],
        cwd=Path.cwd(), capture_output=True, timeout=25, check=False)
    (context.artifacts_dir / f"relocation-{action}.log").write_bytes(child.stdout + child.stderr)
    assert child.returncode == 86, child.stderr.decode(errors="replace")
    assert not source.exists()
    source.write_bytes(b"new file at same name")

    service = WorkspaceService(config_service=config, workspace_root=workspace)
    await service.start()
    try:
        owner = service.file_operations
        receipt = owner.status([operation_id], actor="local").operations[0]
        assert (receipt.kind, receipt.state, receipt.effect) == (action, "committed", "complete")
        assert source.read_bytes() == b"new file at same name"
        if action == "move":
            moved = workspace / "target/moved.txt"
            assert moved.read_bytes() == b"original"
            assert moved.stat().st_ino == original_inode
        assert not list(source.parent.glob(".boxteam-file-*"))
        assert not owner.store.cleanup_pending()
    finally:
        await service.stop()
        service.close()
