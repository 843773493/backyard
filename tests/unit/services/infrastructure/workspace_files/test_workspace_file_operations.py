"""真实文件owner、SQLite受理、目录CAS与原operation恢复合同。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import aclosing
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from backyard_plugin_sdk.http import get_request_id
from fastapi import FastAPI

from app.api import workspace as workspace_api
from app.api.deps import get_workspace_service, verify_local_token
from app.api.workspace_file_transfers import (
    file_transfer_events,
    get_file_transfer_details,
)
from app.core.identifier import create_prefixed_id
from app.core.workspace_upload_paths import upload_staging_root
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceFileMutationIntentDTO,
)
from app.schemas.internal_v2.workspace_file_transfers import (
    AttachmentUploadStart,
    WorkspaceUploadStart,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.file_transfers.up2k import (
    Up2kEndpoint,
    wire_chunk_hash,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files import operations as operations_module
from app.services.infrastructure.workspace_files.attachment_transfers import (
    AttachmentUploadOwner,
)
from app.services.infrastructure.workspace_files.events import file_events
from app.services.infrastructure.workspace_files.filesystem import (
    FileEffectUnverifiedError,
)
from app.services.infrastructure.workspace_files.store import (
    WorkspaceFileOperationConflictError,
    WorkspaceTransferPublicationDeniedError,
)
from app.services.infrastructure.workspace_service import WorkspaceService
from tests.harness.python.run_context import TestRunContext
from tests.support.workspace_file_transfers import deliver_upload


@pytest.fixture
async def file_case(empty_workspace_scope):
    _, workspace = empty_workspace_scope
    (workspace / "target").mkdir()
    (workspace / "other").mkdir()
    config = Mock(spec=ConfigService)
    config.get_workspace_file_default_limit.return_value = 500
    config.get_workspace_preview_max_bytes.return_value = 1024 * 1024
    config.get_workspace_preview_binary_sample_bytes.return_value = 8192
    service = WorkspaceService(config_service=config, workspace_root=workspace)
    await service.start()
    case = SimpleNamespace(service=service, owner=service.file_operations, workspace=workspace)
    yield case
    await service.stop()
    service.close()


async def intent(case, path="target", **overrides):
    snapshot = await case.service.list_files(path=path)
    return WorkspaceFileMutationIntentDTO(client_operation_id="op_" + uuid4().hex, client_sequence=1,
                                           directory_key=snapshot.directory_key,
                                           expected_directory_revision=snapshot.directory_revision, **overrides)


async def terminal(case, receipt):
    for _ in range(300):
        result = case.owner.status([receipt.operation_id], actor="local").operations[0]
        if result.state in ("committed", "rejected", "cancelled", "dependency_failed"):
            return result
        if case.owner.worker_state == "failed":
            raise RuntimeError(case.owner.worker_error)
        await asyncio.sleep(0.01)
    raise AssertionError("文件操作未在有界时间收口")


async def test_transfer_read_is_scoped_to_actor_and_actual_commit(file_case, monkeypatch):
    receiver = file_case.owner.upload_receiver
    actor = "federation:source"
    command = await intent(file_case)
    upload = WorkspaceUploadStart(intent=command, client_id=uuid4().hex,
                                  files=[{"path": "a.txt", "size": 0, "hashes": []}])
    accepted = await receiver.begin("target", "workspace", upload, actor)
    operation = accepted.operation_id
    captured, release = Event(), Event()
    get = receiver.get

    def hold_first(*args):
        record = get(*args)
        if not captured.is_set():
            captured.set()
            assert release.wait(5)
        return record

    reads = Mock(side_effect=hold_first)
    monkeypatch.setattr(receiver, "get", reads)
    first = asyncio.create_task(receiver.observe_transfer(operation, actor))
    try:
        assert await asyncio.to_thread(captured.wait, 2)
        joined = asyncio.create_task(get_file_transfer_details(operation, file_case.service, actor, "detail"))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert reads.call_count == 1 and not joined.done()
        with pytest.raises(KeyError):
            await receiver.observe_transfer(operation, "federation:other")
        assert (await receiver.observe_transfer(operation, "local")).actor == actor
        paused = receiver.request_pause(get(operation, actor))
        assert paused.state == "paused"
        assert (await receiver.observe_transfer(operation, actor)).receipt == paused
        assert reads.call_count == 4
    finally:
        release.set()
    assert (await joined).data["receipt"]["state"] == "receiving"
    assert (await receiver.observe_transfer(operation, actor)).receipt == paused
    assert reads.call_count == 5


async def test_transfer_observers_share_sql_reads_and_idle_wait(file_case):
    case = file_case
    reads = []
    database = case.owner.store._db
    database.set_trace_callback(lambda sql: reads.append(sql) if "json_type(payload,'$.transfer')" in sql else None)
    subscriptions = [(await file_transfer_events(case.service, "local")).body_iterator for _ in range(2)]
    async with asyncio.timeout(2):
        for frame in await asyncio.gather(*(anext(source) for source in subscriptions)):
            assert '"event":"snapshot_begin"' in frame
        for frame in await asyncio.gather(*(anext(source) for source in subscriptions)):
            assert '"event":"snapshot_end"' in frame
    consumers = [asyncio.create_task(anext(source)) for source in subscriptions]
    try:
        await asyncio.sleep(0.1)
        assert len(reads) == 1 and all(not consumer.done() for consumer in consumers)
        command = await intent(case)
        start = WorkspaceUploadStart(intent=command, client_id=uuid4().hex,
                                     files=[{"path": "shared.txt", "size": 3, "hashes": [wire_chunk_hash(b"abc")]}])
        accepted = await case.owner.upload_receiver.begin("target", "workspace", start, "local")
        async with asyncio.timeout(2):
            left, right = await asyncio.gather(*consumers)
        assert left == right and accepted.operation_id in left
        assert len(reads) == 2
    finally:
        database.set_trace_callback(None)
        for consumer in consumers:
            consumer.cancel()
        await asyncio.gather(*consumers, return_exceptions=True)
        for source in subscriptions:
            await source.aclose()
    assert case.owner.upload_receiver._observed_records is None


async def test_slow_transfer_observer_recovers_during_real_owner_progress(file_case, monkeypatch, request):
    owner = file_case.owner
    receiver = owner.upload_receiver
    command = await intent(file_case)
    pieces = [(f"buffer-{index}.txt", bytes([65 + index])) for index in range(7)]
    manifest = WorkspaceUploadStart(intent=command, client_id=uuid4().hex,
        files=[{"path": name, "size": len(data), "hashes": [wire_chunk_hash(data)]} for name, data in pieces])
    accepted = await receiver.begin("target", "workspace", manifest, "local")
    operation_id = accepted.operation_id
    receiver.claim(receiver.get(operation_id, "local"), manifest.files, "local")
    endpoint = Mock(spec=Up2kEndpoint)

    async def handshake(part, *, recover_conflict):
        assert recover_conflict
        return "temporary-transfer-handle", part.hashes

    async def write_part(part, handle, chunk_hash, length, body):
        data = b"".join([piece async for piece in body])
        assert handle == "temporary-transfer-handle" and len(data) == length and wire_chunk_hash(data) == chunk_hash
        part.directory.mkdir(parents=True)
        part.path.write_bytes(data)

    async def body(data):
        yield data

    endpoint.handshake = AsyncMock(side_effect=handshake)
    endpoint.chunk = AsyncMock(side_effect=write_part)
    changes = owner.transfer_changes
    pending = [(await receiver.handshake(receiver.get(operation_id, "local"), index, endpoint))[0]
               for index in range(len(pieces))]
    async with asyncio.timeout(2):
        while changes._scheduled:
            await asyncio.sleep(0.01)
    channel = changes._channel
    publish = channel.publish
    actual_sizes = []
    overflows = []

    def measure(event):
        receipts = publish(event)
        actual_sizes.append(max(item.queue.qsize() for item in channel._subscribers.values()))
        overflows.extend(receipt.subscription_id for receipt in receipts if receipt.overflow)
        return receipts

    wakeups = Mock(wraps=changes._arm)
    reads = Mock(wraps=owner.store.transfer_changes)
    fast, slow = [(await file_transfer_events(file_case.service, "local")).body_iterator for _ in range(2)]
    async with aclosing(fast), aclosing(slow), asyncio.timeout(8):
        for expected in ("snapshot_begin", "snapshot_item", "snapshot_end"):
            frames = await asyncio.gather(anext(fast), anext(slow))
            assert frames[0] == frames[1] and json.loads(frames[0])["event"] == expected
        with monkeypatch.context() as patch:
            patch.setattr(changes, "_arm", wakeups)
            patch.setattr(channel, "publish", measure)
            patch.setattr(owner.store, "transfer_changes", reads)
            for index, (_, data) in enumerate(pieces):
                async with receiver.lock(operation_id):
                    current = receiver.get(operation_id, "local")
                    await receiver.chunk(current, index, pending[index], len(data), body(data), endpoint)
                frame = json.loads(await anext(fast))
                assert frame["event"] == "transfer"
                view = frame["data"]
                assert view["receipt"]["operation_id"] == operation_id
                assert sum(part["confirmed"] for part in view["files"]) == index + 1
            assert overflows and max(actual_sizes) == 4 and channel._history is None
            assert wakeups.call_count == reads.call_count == len(pieces)
        assert json.loads(await anext(slow))["event"] == "snapshot_begin"
        recovered = json.loads(await anext(slow))
        assert recovered["event"] == "snapshot_item" and recovered["data"] == view
        assert json.loads(await anext(slow))["event"] == "snapshot_end"
        await slow.aclose()
        async with receiver.lock(operation_id):
            queued = await receiver.ready(receiver.get(operation_id, "local"), "local", "file-pressure-product")
        committed = await terminal(file_case, queued)
        assert committed.state == "committed"
        async for frame in fast:
            event = json.loads(frame)
            if event["event"] == "transfer" and event["data"]["receipt"]["state"] == "committed":
                assert event["data"]["receipt"]["receipt_revision"] == committed.receipt_revision
                break
        assert all((file_case.workspace / "target" / name).read_bytes() == data for name, data in pieces)
    with owner.store.transaction() as db:
        assert db.execute("SELECT count(*) FROM operations").fetchone()[0] == 1
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name = 'events'").fetchone() is None
    artifacts = TestRunContext.from_test_file(request.node.path).artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "transfer-pressure.json").write_text(json.dumps({
        "confirmed_parts": endpoint.chunk.await_count, "operations": 1, "retained_observation_rows": 0,
        "queue_depths": actual_sizes, "overflow_count": len(overflows),
        "wakeups": wakeups.call_count, "projection_reads": reads.call_count,
        "final_revision": committed.receipt_revision,
    }) + "\n", encoding="utf-8")


async def test_transfer_commit_handoff_failure_refreshes_without_another_commit(file_case, monkeypatch):
    case = file_case
    owner = case.owner
    command = await intent(case)
    start = WorkspaceUploadStart(intent=command, client_id=uuid4().hex,
                                 files=[{"path": "handoff.txt", "size": 0, "hashes": []}])
    source = (await file_transfer_events(case.service, "local")).body_iterator
    async with aclosing(source), asyncio.timeout(6):
        assert json.loads(await anext(source))["event"] == "snapshot_begin"
        assert json.loads(await anext(source))["event"] == "snapshot_end"
        with owner.store.transaction() as db:
            db.execute("CREATE TEMP TRIGGER test_abort_transfer BEFORE UPDATE OF receipt ON operations "
                       "BEGIN SELECT RAISE(ABORT, 'test rollback'); END")
        with pytest.raises(sqlite3.IntegrityError, match="test rollback"):
            await owner.upload_receiver.begin("target", "workspace", start, "local")
        assert owner.store.transfer_snapshot("local")["items"] == []
        assert owner.transfer_changes.generation == (0, 0)
        with owner.store.transaction() as db:
            db.execute("DROP TRIGGER test_abort_transfer")

        loop = asyncio.get_running_loop()
        original = loop.call_soon_threadsafe

        def broken_handoff(callback, *args, **kwargs):
            if callback == owner.transfer_changes._arm:
                raise RuntimeError("test handoff lost")
            return original(callback, *args, **kwargs)

        monkeypatch.setattr(loop, "call_soon_threadsafe", broken_handoff)
        next_frame = asyncio.create_task(anext(source))
        await asyncio.sleep(0)
        accepted = await owner.upload_receiver.begin("target", "workspace", start, "local")
        assert accepted.operation_id == command.client_operation_id
        assert json.loads(await next_frame)["event"] == "snapshot_begin"
        recovered = json.loads(await anext(source))
        assert recovered["event"] == "snapshot_item"
        assert recovered["data"]["receipt"]["operation_id"] == accepted.operation_id
        assert recovered["data"]["receipt"]["receipt_revision"] == accepted.receipt_revision
        assert json.loads(await anext(source))["event"] == "snapshot_end"


async def test_directory_observation_invalidates_original_scope_when_publication_fails(file_case, monkeypatch):
    case = file_case
    owner = case.owner
    root = case.workspace / "target"
    before = await case.service.list_files(path="target")
    command = await intent(case)
    watcher = WorkspaceFileWatchService(workspace_root=case.workspace)
    stream = file_events(owner, watcher, (case.workspace,), {root: before.path})
    try:
        async with aclosing(stream), asyncio.timeout(8):
            ready = await anext(stream)
            assert ready.ready and ready.invalidated_roots == (before.path,)
            with monkeypatch.context() as patch:
                failed_publish = Mock(side_effect=RuntimeError("测试目录通知投递失败"))
                patch.setattr(owner.directory_changes._channel, "publish", failed_publish)
                accepted = await owner.enqueue(kind="create", directory_path="target", scope="workspace",
                    intent=command, actor="local", data={"name": "committed.txt", "kind": "file"})
                committed = await terminal(case, accepted)
                assert committed.state == "committed"
                async for batch in stream:
                    assert batch.error is None
                    if batch.overflow:
                        assert batch.invalidated_roots == (before.path,)
                        break
                else:
                    pytest.fail("目录通知失败后原订阅提前结束")
                failed_publish.assert_called_once()
            after = await case.service.list_files(path="target")
            assert after.directory_key == before.directory_key
            assert after.directory_revision > before.directory_revision
            assert [item.name for item in after.items] == ["committed.txt"]
    finally:
        await watcher.shutdown()


async def test_recent_transfers_read_low_hit_actor_without_scanning_history(file_case):
    receiver = file_case.owner.upload_receiver
    owner = file_case.owner
    actor = "federation:observed"
    start = WorkspaceUploadStart(intent=await intent(file_case), client_id=uuid4().hex,
                                 files=[{"path": "visible.txt", "size": 0, "hashes": []}])
    receipt = await receiver.begin("target", "workspace", start, actor)
    # 用无权查看的最小行制造低命中历史。可见记录通过原受理入口写入。
    with owner.store.transaction() as db:
        db.execute("""
            WITH RECURSIVE history(n) AS (
                VALUES(1) UNION ALL SELECT n+1 FROM history WHERE n<20000
            )
            INSERT INTO operations(operation_id, actor, request_hash, payload, payload_hash, state, steps, steps_hash, receipt)
            SELECT printf('op_%032x', n), 'federation:other', '', '{"transfer":{}}', '', 'committed', '[]', '', '{}'
            FROM history
        """)
    steps = []
    owner.store._db.set_progress_handler(lambda: steps.append(1) or 0, 50)
    try:
        snapshot = owner.store.transfer_snapshot(actor)
        before = owner.store.transfer_snapshot(actor, receipt.queue_seq)
    finally:
        owner.store._db.set_progress_handler(None, 0)
    assert [item["receipt"]["operation_id"] for item in snapshot["items"]] == [receipt.operation_id]
    assert before == {"items": [], "before": None}
    assert len(steps) < 10


async def test_transfer_outside_recent_page_keeps_terminal_delivery_and_original_receipt(file_case):
    case = file_case
    receiver = case.owner.upload_receiver
    actor = "federation:observed"
    initial = await intent(case)
    for index in range(101):
        command = initial if index == 0 else initial.model_copy(update={"client_operation_id": create_prefixed_id("op")})
        await receiver.begin("target", "workspace", WorkspaceUploadStart(
            intent=command, client_id="recent-transfer-page",
            files=[{"path": f"file-{index}.txt", "size": 0, "hashes": []}],
        ), actor)

    operation_id = initial.client_operation_id
    first = receiver.get(operation_id, actor).receipt
    async with asyncio.timeout(6):
        # 先等批量受理的唤醒交接完成，下一条变化只来自页外任务的取消。
        async with aclosing(case.owner.transfer_changes.subscribe()) as updates:
            await anext(updates)
            if case.owner.transfer_changes._scheduled:
                await anext(updates)
        stream = (await file_transfer_events(case.service, actor)).body_iterator
        async with aclosing(stream):
            assert json.loads(await anext(stream))["event"] == "snapshot_begin"
            for _ in range(100):
                item = json.loads(await anext(stream))
                assert item["event"] == "snapshot_item" and item["data"]["receipt"]["operation_id"] != operation_id
            end = json.loads(await anext(stream))
            assert end["event"] == "snapshot_end" and end["data"]["before"] > first.queue_seq
            async with receiver.lock(operation_id):
                terminal = await receiver.cancel(receiver.get(operation_id, actor), None)
            event = json.loads(await anext(stream))
            assert event["event"] == "transfer" and event["data"]["receipt"]["operation_id"] == operation_id
            assert event["data"]["receipt"]["state"] == "cancelled"
            assert event["data"]["receipt"]["receipt_revision"] == terminal.receipt_revision > first.receipt_revision

    recovered = await get_file_transfer_details(operation_id, case.service, actor, "transfer-page-recovery")
    assert recovered.data["receipt"]["operation_id"] == operation_id
    assert recovered.data["receipt"]["receipt_revision"] == terminal.receipt_revision


@pytest.mark.parametrize(("outcome", "state"), [("absent", "rejected"), ("published", "committed")])
async def test_attachment_recovery_honors_revocation_before_new_ingest(file_case, monkeypatch, outcome, state):
    case = file_case
    receiver = case.owner.upload_receiver
    uploads = receiver.attachment_transfers
    attachments = Mock(spec=AttachmentUploadOwner)
    attachments.verified_draft_outcome.return_value = (outcome, None)
    attachments.accept_verified_draft = AsyncMock()
    monkeypatch.setattr(uploads, "_attachments", attachments)
    publication = Mock(side_effect=WorkspaceTransferPublicationDeniedError("发布权限已撤销"))
    monkeypatch.setattr(receiver, "authorize_publication", publication)
    operation = "op_" + uuid4().hex
    actor = "federation:test-origin"
    upload = AttachmentUploadStart(operation_id=operation, client_id=uuid4().hex, result_key=uuid4().hex,
        session_id=create_prefixed_id("ses"), thread_id=create_prefixed_id("thr"), content_type="text/plain",
        file={"path": "draft.txt", "size": 0, "hashes": []})
    await uploads.begin(upload, actor)
    receiver.claim(receiver.get(operation, actor), [upload.file], actor)
    record = receiver.get(operation, actor)
    incoming = upload_staging_root(case.workspace) / operation
    assert incoming.exists()
    receiver._update_receiving(record, state="processing", payload=record.payload)

    await uploads.recover()

    receipt = case.owner.store.get_attachment_transfer(operation, actor).receipt
    assert receipt.state == state
    assert publication.call_count == int(outcome == "absent")
    attachments.accept_verified_draft.assert_not_awaited()
    assert not incoming.exists()
    assert not case.owner.store.attachment_transfer_cleanup_pending()


async def test_durable_202_original_id_replay_and_terminal_directory_version(file_case, monkeypatch):
    case = file_case
    entered, release = Event(), Event()
    original = case.owner._execute
    def blocked(record):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("测试执行gate未释放")
        original(record)
    monkeypatch.setattr(case.owner, "_execute", blocked)
    app = FastAPI()
    app.include_router(workspace_api.router, prefix="/api/v1")
    app.dependency_overrides[get_workspace_service] = lambda: case.service
    app.dependency_overrides[verify_local_token] = lambda: "测试已认证local-token"
    app.dependency_overrides[get_request_id] = lambda: "req_file_202"
    listing = await case.service.list_files(path="target")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://file.test") as client:
            revision = await client.get("/api/v1/workspace/files/directory-revision", params={"path": listing.path, "scope": "workspace"})
            assert revision.status_code == 200, revision.text
            observed = revision.json()["data"]
            assert observed == {"directory_key": listing.directory_key.model_dump(),
                                "directory_revision": listing.directory_revision, "exists": True}
            command = WorkspaceFileMutationIntentDTO(
                client_operation_id="op_" + uuid4().hex, client_sequence=1,
                directory_key=observed["directory_key"], expected_directory_revision=observed["directory_revision"],
            )
            payload = {"name": "中文 空格.txt", "kind": "file", "intent": command.model_dump()}
            response = await client.post("/api/v1/workspace/files/entries?path=target", json=payload)
            assert response.status_code == 202
            accepted = response.json()["data"]
            assert accepted["state"] == "queued" and not (case.workspace / "target/中文 空格.txt").exists()
            assert case.owner.store.get(command.client_operation_id, "local").receipt.state == "queued"
            replay = await client.post("/api/v1/workspace/files/entries?path=target", json=payload)
            assert replay.status_code == 202 and replay.json()["data"]["operation_id"] == accepted["operation_id"]
            conflict = await client.post("/api/v1/workspace/files/entries?path=target", json={**payload, "name": "漂移.txt"})
            assert conflict.status_code == 409
        release.set()
        result = await terminal(case, case.owner.store.get(command.client_operation_id, "local").receipt)
        assert result.state == "committed" and result.effect == "complete"
        listing = await case.service.list_files(path="target")
        assert [item.name for item in listing.items] == ["中文 空格.txt"]
        assert listing.directory_revision == next(value.directory_revision for value in result.directories if value.directory_key.path == listing.path)
        assert result.snapshots and result.directories
    finally:
        release.set()


async def test_four_entries_worker_only_and_upload_body_is_durable(file_case):
    case = file_case
    source = case.workspace / "other/源.txt"
    source.write_text("原正文", encoding="utf-8")
    directory = case.workspace / "other/源目录"
    directory.mkdir()
    (directory / "child.txt").write_text("目录正文", encoding="utf-8")
    commands = [
        ("create", {"name": "new", "kind": "directory"}),
        ("copy", {"source_path": "other/源.txt", "source_scope": "workspace"}),
        ("paste", {"source_paths": [str(directory)]}),
    ]
    for kind, data in commands:
        command = await intent(case)
        accepted = await case.owner.enqueue(kind=kind, directory_path="target", scope="workspace", intent=command, actor="local", data=data)
        assert accepted.state == "queued"
        assert (await terminal(case, accepted)).state == "committed"
    command = await intent(case)
    receipt = await deliver_upload(case.service, directory_path="target", intent=command,
                                   entries=[("子文件夹/上传.txt", b"durable bytes"), ("独立.bin", b"\x00\x01")])
    frozen = case.owner.store.get(receipt.operation_id, "local")
    incoming = case.owner._incoming_path(frozen)
    assert (incoming / "body/子文件夹/上传.txt").read_bytes() == b"durable bytes"
    result = await terminal(case, receipt)
    assert result.state == "committed"
    assert (case.workspace / "target/子文件夹/上传.txt").read_bytes() == b"durable bytes"
    # terminal 先持久化再回收暂存，等待的是回收边界而非再次提交操作。
    for _ in range(300):
        if not incoming.exists():
            break
        if case.owner.worker_state == "failed":
            raise RuntimeError(case.owner.worker_error)
        await asyncio.sleep(0.01)
    assert not incoming.exists()


@pytest.mark.parametrize("invalid_path", [
    "/private-upload-marker/file.txt", "private-upload-marker/", "private-upload-marker//file.txt",
    r"C:\private-upload-marker\file.txt", r"C:private-upload-marker.txt",
    r"\\private-upload-marker\share\file.txt", "../private-upload-marker/file.txt",
    "private-upload-marker/./file.txt", "private-upload-marker/../file.txt",
    "private-upload-marker\x00.txt", "", ".",
])
async def test_upload_names_are_relative_and_fail_before_acceptance(file_case, invalid_path):
    case = file_case
    command = await intent(case)
    with pytest.raises(ValueError, match="上传文件必须使用目标目录下的非空相对路径") as failure:
        await deliver_upload(case.service, directory_path="target", intent=command,
                             entries=[("first.txt", b"first"), (invalid_path, b"invalid")])
    assert "private-upload-marker" not in str(failure.value)
    assert not upload_staging_root(case.workspace).exists()
    assert case.owner.store.pending() == ()
    with pytest.raises(KeyError):
        case.owner.store.get(command.client_operation_id, "local")
    assert list((case.workspace / "target").iterdir()) == []


async def test_duplicate_upload_paths_are_rejected_before_body_or_staging(file_case):
    case = file_case
    with pytest.raises(FileExistsError, match="上传清单包含重复路径"):
        await deliver_upload(case.service, directory_path="target", intent=await intent(case),
                             entries=[("目录/文件.txt", b"first"), (r"目录\文件.txt", b"duplicate")])
    assert not upload_staging_root(case.workspace).exists()
    assert list((case.workspace / "target").iterdir()) == []


@pytest.mark.parametrize("name", ["/private-name-marker/file.txt", r"C:\private-name-marker\file.txt",
                                 r"\\private-name-marker\share", " private-name-marker ", "private-name-marker\x00.txt"])
async def test_invalid_entry_names_do_not_echo_native_input(file_case, name):
    case = file_case
    command = await intent(case)
    with pytest.raises(ValueError) as failure:
        await case.owner.enqueue(kind="create", directory_path="target", scope="workspace",
                                 intent=command, actor="local", data={"name": name, "kind": "file"})
    assert "private-name-marker" not in str(failure.value)
    assert case.owner.store.pending() == ()
    with pytest.raises(KeyError):
        case.owner.store.get(command.client_operation_id, "local")
    assert list((case.workspace / "target").iterdir()) == []


async def test_directory_revision_pins_cursor_and_ignores_unrelated_change(file_case):
    case = file_case
    for name in ("a", "b", "c"):
        (case.workspace / "target" / name).touch()
    first = await case.service.list_files(path="target", limit=1)
    assert (await case.service.list_files(path="target")).directory_revision == first.directory_revision
    (case.workspace / "other/unrelated").touch()
    assert (await case.service.list_files(path="target")).directory_revision == first.directory_revision
    (case.workspace / "target/new").touch()
    with pytest.raises(WorkspaceFileOperationConflictError, match="游标"):
        await case.service.list_files(path="target", limit=1, cursor=first.next_cursor)


async def test_external_source_and_target_conflicts_do_not_overwrite(file_case, monkeypatch):
    case = file_case
    release = Event()
    original = case.owner._execute
    def blocked(record):
        if not release.wait(10):
            raise RuntimeError("测试gate未释放")
        original(record)
    monkeypatch.setattr(case.owner, "_execute", blocked)
    source = case.workspace / "other/source.txt"
    source.write_text("before", encoding="utf-8")
    accepted = await case.service.copy_file_entry(directory_path="target", scope="workspace", source_path="other/source.txt",
                                                source_scope="workspace", intent=await intent(case), actor="local")
    source.write_text("changed", encoding="utf-8")
    (case.workspace / "target/source.txt").write_text("外部目标", encoding="utf-8")
    release.set()
    result = await terminal(case, accepted)
    assert result.state == "rejected" and result.effect == "none"
    assert (case.workspace / "target/source.txt").read_text(encoding="utf-8") == "外部目标"


async def test_created_by_dependency_uses_original_result_and_fails_without_it(file_case, monkeypatch):
    case = file_case
    first = await case.service.create_file_entry(directory_path="target", scope="workspace", name="created", kind="directory",
                                               intent=await intent(case), actor="local")
    successor = WorkspaceFileMutationIntentDTO(client_operation_id="op_" + uuid4().hex, client_sequence=2,
                                               directory_key=case.owner.store.get(first.operation_id, "local").payload["directory_key"] | {"path": case.service.file_paths.reference(case.workspace / "target/created")},
                                               depends_on=[first.operation_id], created_by_operation_id=first.operation_id,
                                               directory_revision_from_operation_id=first.operation_id)
    second = await case.service.create_file_entry(directory_path="", scope="workspace", name="child.txt", kind="file", intent=successor, actor="local")
    assert (await terminal(case, first)).state == "committed"
    assert (await terminal(case, second)).state == "committed"
    assert (case.workspace / "target/created/child.txt").is_file()


async def test_partial_publish_retains_each_effect_and_independent_intent_progresses(file_case, monkeypatch):
    case = file_case
    original = operations_module.publish_step
    calls = 0
    def conflict_after_first(stage, target, kind):
        nonlocal calls
        calls += 1
        if calls == 2:
            target.write_text("外部新增", encoding="utf-8")
        original(stage, target, kind)
    monkeypatch.setattr(operations_module, "publish_step", conflict_after_first)
    receipt = await deliver_upload(case.service, directory_path="target", intent=await intent(case),
                                   entries=[("a.txt", b"a"), ("b.txt", b"b")])
    result = await terminal(case, receipt)
    assert result.state == "rejected" and result.effect == "partial"
    assert [item.state for item in result.items] == ["published", "conflict"]
    assert (case.workspace / "target/a.txt").read_bytes() == b"a"
    assert (case.workspace / "target/b.txt").read_text(encoding="utf-8") == "外部新增"
    independent = await case.service.create_file_entry(directory_path="other", scope="workspace", name="independent", kind="file",
                                                     intent=await intent(case, "other"), actor="local")
    assert (await terminal(case, independent)).state == "committed"


async def test_frozen_payload_damage_is_explicit_not_rebuilt(file_case):
    case = file_case
    command = await intent(case)
    result = await case.service.create_file_entry(directory_path="target", scope="workspace", name="frozen", kind="file", intent=command, actor="local")
    await terminal(case, result)
    with case.owner.store.transaction() as db:
        payload = case.owner.store.get(result.operation_id, "local").payload
        payload["target"] = str(case.workspace / "other")
        db.execute("UPDATE operations SET payload=? WHERE operation_id=?", (json.dumps(payload), result.operation_id))
    with pytest.raises(RuntimeError, match="冻结内容损坏"):
        case.owner.status([result.operation_id], actor="local")


async def test_list_observation_cannot_publish_an_old_scan_after_worker_publication(file_case, monkeypatch):
    case = file_case
    ready, publish_allowed, scanned, scan_allowed, waiting, published = (Event() for _ in range(6))
    original_check, original_scan = case.owner._check_preconditions, case.service._scan_directory
    original_publish, original_lock = operations_module.publish_step, case.owner.observation_lock
    checks = 0
    scan_once = True

    def check(record):
        nonlocal checks
        original_check(record)
        checks += 1
        if checks == 2:
            ready.set()
            if not publish_allowed.wait(10):
                raise RuntimeError("测试发布屏障未释放")

    def scan(*args):
        nonlocal scan_once
        value = original_scan(*args)
        if ready.is_set() and scan_once:
            scan_once = False
            scanned.set()
            if not scan_allowed.wait(10):
                raise RuntimeError("测试旧扫描屏障未释放")
        return value

    def publish(*args):
        published.set()
        return original_publish(*args)

    baseline = await case.service.list_files(path="target")
    monkeypatch.setattr(case.owner, "_check_preconditions", check)
    monkeypatch.setattr(case.service, "_scan_directory", scan)
    # 只观察原 RLock 的竞争，不替代生产锁或文件事实。
    class LockObserver:
        def __enter__(self):
            if scanned.is_set() and not scan_allowed.is_set():
                waiting.set()
            return original_lock.__enter__()

        def __exit__(self, *args):
            return original_lock.__exit__(*args)

    monkeypatch.setattr(case.owner, "observation_lock", LockObserver())
    monkeypatch.setattr(operations_module, "publish_step", publish)
    accepted = await case.service.create_file_entry(directory_path="target", scope="workspace",
        name="race.txt", kind="file", intent=await intent(case), actor="local")
    listing = None
    try:
        assert await asyncio.to_thread(ready.wait, 5), "worker 必须先完成 staging"
        listing = asyncio.create_task(case.service.list_files(path="target"))
        assert await asyncio.to_thread(scanned.wait, 5), "列表必须先捕获旧目录"
        publish_allowed.set()
        assert await asyncio.to_thread(waiting.wait, 5), "发布必须等待同一观察锁"
        assert not published.is_set(), "旧扫描尚未提交时不得发布文件副作用"
        scan_allowed.set()
        old = await listing
        result = await terminal(case, accepted)
        current = await case.service.list_files(path="target")
        committed = next(value for value in result.directories if value.directory_key == current.directory_key)
        assert old.items == [] and old.directory_revision == baseline.directory_revision
        assert [item.name for item in current.items] == ["race.txt"]
        assert current.directory_revision == committed.directory_revision > old.directory_revision
    finally:
        publish_allowed.set()
        scan_allowed.set()
        if listing is not None:
            await listing


async def test_created_directory_replaced_by_same_named_external_directory_is_rejected(file_case, monkeypatch):
    case = file_case
    creator = await case.service.create_file_entry(directory_path="target", scope="workspace",
        name="created", kind="directory", intent=await intent(case), actor="local")
    creator_result = await terminal(case, creator)
    key = next(value.directory_key for value in creator_result.directories if value.directory_key.path == case.service.file_paths.reference(case.workspace / "target/created"))
    entered, release = Event(), Event()
    original = case.owner._execute

    def blocked(record):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("测试后继屏障未释放")
        original(record)

    monkeypatch.setattr(case.owner, "_execute", blocked)
    child = WorkspaceFileMutationIntentDTO(client_operation_id="op_" + uuid4().hex, client_sequence=2,
        directory_key=key, depends_on=[creator.operation_id], created_by_operation_id=creator.operation_id,
        directory_revision_from_operation_id=creator.operation_id)
    accepted = await case.service.create_file_entry(directory_path="", scope="workspace",
        name="child.txt", kind="file", intent=child, actor="local")
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        original_directory = case.workspace / "other/original-created"
        (case.workspace / "target/created").rename(original_directory)
        (case.workspace / "target/created").mkdir()
        release.set()
        result = await terminal(case, accepted)
        assert result.state == "rejected" and result.effect == "none"
        assert "被替换" in result.error_detail
        assert list((case.workspace / "target/created").iterdir()) == []
        assert list(original_directory.iterdir()) == []
    finally:
        release.set()


@pytest.mark.parametrize("creator_kind", ["copy", "upload", "upload_many"])
async def test_copy_and_upload_directory_output_owns_nested_successor(file_case, creator_kind):
    case = file_case
    if creator_kind == "copy":
        source = case.workspace / "other/copy-tree/nested"
        source.mkdir(parents=True)
        (source / "seed.bin").write_bytes(b"copy")
        creator = await case.service.copy_file_entry(directory_path="target", scope="workspace",
            source_path="other/copy-tree", source_scope="workspace", intent=await intent(case), actor="local")
        path, relative = "target/copy-tree/nested", "nested"
    else:
        entries = [("one/nested/seed.bin", b"upload")]
        if creator_kind == "upload_many":
            entries.append(("two/seed.bin", b"second"))
        creator = await deliver_upload(case.service, directory_path="target", intent=await intent(case), entries=entries)
        path, relative = "target/one/nested", "one/nested" if creator_kind == "upload_many" else "nested"
    creator_result = await terminal(case, creator)
    key = next(value.directory_key for value in creator_result.directories if value.directory_key.path == case.service.file_paths.reference(case.workspace / path))
    successor = WorkspaceFileMutationIntentDTO(client_operation_id="op_" + uuid4().hex, client_sequence=2,
        directory_key=key, depends_on=[creator.operation_id], created_by_operation_id=creator.operation_id,
        directory_revision_from_operation_id=creator.operation_id, relative_child_path=relative)
    accepted = await case.service.create_file_entry(directory_path="", scope="workspace",
        name="successor.txt", kind="file", intent=successor, actor="local")
    assert (await terminal(case, accepted)).state == "committed"
    assert (case.workspace / path / "successor.txt").is_file()
    assert (case.workspace / path / "seed.bin").read_bytes() == (b"copy" if creator_kind == "copy" else b"upload")


async def test_failed_creator_terminates_dependency_and_keeps_independent_intent(file_case, monkeypatch):
    case = file_case
    entered, release = Event(), Event()
    original = case.owner._execute

    def blocked(record):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("测试受理屏障未释放")
        original(record)

    monkeypatch.setattr(case.owner, "_execute", blocked)
    creator = await case.service.create_file_entry(directory_path="target", scope="workspace",
        name="created", kind="directory", intent=await intent(case), actor="local")
    key = case.owner.directory_key("target/created", "workspace")[0]
    successor = WorkspaceFileMutationIntentDTO(client_operation_id="op_" + uuid4().hex, client_sequence=2,
        directory_key=key, depends_on=[creator.operation_id], created_by_operation_id=creator.operation_id,
        directory_revision_from_operation_id=creator.operation_id)
    child = await case.service.create_file_entry(directory_path="", scope="workspace",
        name="child.txt", kind="file", intent=successor, actor="local")
    independent = await case.service.create_file_entry(directory_path="other", scope="workspace",
        name="independent.txt", kind="file", intent=await intent(case, "other"), actor="local")
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        (case.workspace / "target/created").mkdir()
        (case.workspace / "target/created/external.txt").write_text("外部目录", encoding="utf-8")
        release.set()
        assert (await terminal(case, creator)).state == "rejected"
        result = await terminal(case, child)
        assert result.state == "dependency_failed" and result.effect == "none"
        assert (await terminal(case, independent)).state == "committed"
        assert not (case.workspace / "target/created/child.txt").exists()
        assert (case.workspace / "target/created/external.txt").read_text(encoding="utf-8") == "外部目录"
    finally:
        release.set()


@pytest.mark.parametrize("column,value,detail", [
    ("steps", '[{"state":"published"}]', "发布证明损坏"),
    ("token", -1, "执行 token 损坏"),
])
async def test_damaged_steps_or_token_fail_without_rebuilding(file_case, column, value, detail):
    case = file_case
    accepted = await case.service.create_file_entry(directory_path="target", scope="workspace",
        name="proof.txt", kind="file", intent=await intent(case), actor="local")
    await terminal(case, accepted)
    async with asyncio.timeout(5):
        while case.owner.store.cleanup_pending():
            await asyncio.sleep(0.01)
    with case.owner.store.transaction() as db:
        db.execute(f"UPDATE operations SET {column}=? WHERE operation_id=?", (value, accepted.operation_id))
    with pytest.raises(RuntimeError, match=detail):
        case.owner.status([accepted.operation_id], actor="local")
    assert (case.workspace / "target/proof.txt").is_file()


async def test_stale_token_cannot_claim_publish_or_settle_original_operation(file_case, monkeypatch):
    case = file_case
    entered, release = Event(), Event()
    original = case.owner._execute

    def blocked(record):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("测试 token 屏障未释放")
        original(case.owner.store.get(record.operation_id, record.actor))

    monkeypatch.setattr(case.owner, "_execute", blocked)
    accepted = await case.service.create_file_entry(directory_path="target", scope="workspace",
        name="cas.txt", kind="file", intent=await intent(case), actor="local")
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        queued = case.owner.store.get(accepted.operation_id, "local")
        first = case.owner.store.claim(queued)
        current = case.owner.store.claim(first)
        with pytest.raises(RuntimeError, match="token CAS"):
            case.owner.store.claim(queued)
        with pytest.raises(RuntimeError, match="owner/token"):
            case.owner.store.save_steps(first, [])
        with pytest.raises(RuntimeError, match="owner/token"):
            case.owner.store.settle(first, state="committed", effect="none", items=[], observations=[], snapshots=[])
        assert case.owner.store.get(accepted.operation_id, "local") == current
        release.set()
        assert (await terminal(case, accepted)).state == "committed"
        with pytest.raises(RuntimeError, match="owner/token"):
            case.owner.store.complete_cleanup(first)
        assert (case.workspace / "target/cas.txt").is_file()
    finally:
        release.set()


async def test_unverified_effect_stops_worker_without_cleanup_or_successor_execution(file_case, monkeypatch):
    case = file_case
    entered, release = Event(), Event()
    original, execute = operations_module.publish_step, case.owner._execute

    def blocked(record):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("测试未知效果屏障未释放")
        execute(record)

    def lost_proof(stage, target, kind):
        original(stage, target, kind)
        target.unlink()
        target.write_bytes(b"external replacement")
        raise OSError("原发布后文件被外部替换")

    monkeypatch.setattr(operations_module, "publish_step", lost_proof)
    monkeypatch.setattr(case.owner, "_execute", blocked)
    accepted = await deliver_upload(case.service, directory_path="target",
        intent=await intent(case), entries=[("unknown.bin", b"original")])
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        successor = await case.service.create_file_entry(directory_path="other", scope="workspace",
            name="never.txt", kind="file", intent=await intent(case, "other"), actor="local")
        release.set()
        async with asyncio.timeout(5):
            while case.owner.worker_state != "failed":
                await asyncio.sleep(0.01)
        frozen = case.owner.store.get(accepted.operation_id, "local")
        result = frozen.receipt
        assert result.state == "running" and result.effect == "unverified"
        assert result.error_code == "reconcile_required" and result.items[0].state == "unverified"
        assert frozen.token > 0 and case.owner._incoming_path(frozen).is_dir()
        assert all(case.owner._stage_root(frozen, index).is_dir() for index in range(len(frozen.steps)))
        assert case.owner.store.cleanup_pending() == ()
        assert case.owner.store.get(successor.operation_id, "local").state == "queued"
        assert not (case.workspace / "other/never.txt").exists()
        assert (case.workspace / "target/unknown.bin").read_bytes() == b"external replacement"
        with pytest.raises(RuntimeError, match="worker 不可用"):
            case.owner.require_ready()
        with pytest.raises(FileEffectUnverifiedError, match="原效果待核实"):
            await case.service.stop()
    finally:
        release.set()


@pytest.mark.parametrize("cancel_waiter", [False, True])
async def test_stop_retains_original_writer_and_storage_until_publication_finishes(
    file_case, monkeypatch, cancel_waiter,
):
    case = file_case
    entered, release, settled = Event(), Event(), Event()
    execute = case.owner._execute

    def blocked(record):
        entered.set()
        try:
            if not release.wait(10):
                raise RuntimeError("测试文件关闭屏障未释放")
            execute(record)
        finally:
            settled.set()

    monkeypatch.setattr(case.owner, "_execute", blocked)
    receipt = await case.service.create_file_entry(
        directory_path="target", scope="workspace", name="closing.txt", kind="file",
        intent=await intent(case), actor="local",
    )
    worker = case.owner._worker
    waiters = []
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        first = asyncio.create_task(case.service.stop())
        waiters.append(first)
        await asyncio.sleep(0)
        if cancel_waiter:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        assert case.owner._worker is worker and not worker.done()
        with pytest.raises(RuntimeError, match="尚未排空"):
            case.service.close()
        with pytest.raises(RuntimeError, match="worker 不可用"):
            case.owner.require_ready()
        waiters.append(asyncio.create_task(case.service.stop()))
        await asyncio.sleep(0)
        assert not waiters[-1].done()
        assert case.owner.store.get(receipt.operation_id, "local").state == "queued"
        release.set()
        await asyncio.wait_for(asyncio.gather(*[task for task in waiters if not task.cancelled()]), 5)
        assert settled.is_set() and worker.done() and not worker.cancelled()
        result = case.owner.store.get(receipt.operation_id, "local")
        assert result.state == "committed" and result.receipt.effect == "complete"
        assert (case.workspace / "target/closing.txt").is_file()
        assert case.owner.store.pending() == () and case.owner.store.cleanup_pending() == ()
        assert case.owner.worker_state == "stopped"
    finally:
        release.set()
        await asyncio.gather(*waiters, return_exceptions=True)
        assert await asyncio.to_thread(settled.wait, 5)


async def test_stop_waits_for_admitted_preparation_and_restart_executes_original_intent(file_case, monkeypatch):
    case = file_case
    entered, release, settled = Event(), Event(), Event()
    target = case.owner._target

    def blocked(*args):
        entered.set()
        try:
            if not release.wait(10):
                raise RuntimeError("测试文件准备屏障未释放")
            return target(*args)
        finally:
            settled.set()

    command = await intent(case)
    monkeypatch.setattr(case.owner, "_target", blocked)
    preparation = asyncio.create_task(case.service.create_file_entry(
        directory_path="target", scope="workspace", name="prepared.txt", kind="file",
        intent=command, actor="local",
    ))
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        closing = asyncio.create_task(case.service.stop())
        async with asyncio.timeout(5):
            while not case.owner._worker.done():
                await asyncio.sleep(0)
        assert not closing.done()
        with pytest.raises(RuntimeError, match="尚未排空"):
            case.service.close()
        release.set()
        receipt = await asyncio.wait_for(preparation, 5)
        await asyncio.wait_for(closing, 5)
        assert receipt.operation_id == command.client_operation_id
        assert case.owner.store.get(receipt.operation_id, "local").state == "queued"
        assert not (case.workspace / "target/prepared.txt").exists()
        await case.service.start()
        result = await terminal(case, receipt)
        assert result.state == "committed" and result.effect == "complete"
        assert (case.workspace / "target/prepared.txt").is_file()
        assert case.owner.store.pending() == ()
    finally:
        release.set()
        await asyncio.gather(preparation, *([] if closing is None else [closing]), return_exceptions=True)
        assert await asyncio.to_thread(settled.wait, 5)


async def test_stop_rejects_request_still_waiting_for_acceptance_lock(file_case):
    case = file_case
    command = await intent(case)
    await case.owner._accept_lock.acquire()
    request = asyncio.create_task(case.service.create_file_entry(
        directory_path="target", scope="workspace", name="late.txt", kind="file",
        intent=command, actor="local",
    ))
    closing = None
    try:
        await asyncio.sleep(0)
        assert not request.done()
        closing = asyncio.create_task(case.service.stop())
        await asyncio.sleep(0)
        case.owner._accept_lock.release()
        with pytest.raises(RuntimeError, match="worker 不可用"):
            await asyncio.wait_for(request, 5)
        await asyncio.wait_for(closing, 5)
        with pytest.raises(KeyError):
            case.owner.store.get(command.client_operation_id, "local")
        assert not (case.workspace / "target/late.txt").exists()
        assert case.owner.store.pending() == ()
    finally:
        if case.owner._accept_lock.locked():
            case.owner._accept_lock.release()
        await asyncio.gather(request, *([] if closing is None else [closing]), return_exceptions=True)


async def test_relocation_accepts_dot_directory_without_overwriting_existing_destination(file_case):
    case = file_case
    source = case.workspace / "target" / "source"
    source.mkdir()
    dot_dir = source / ".bkyd"
    dot_dir.mkdir()
    other = case.workspace / "other"
    command = await intent(case, "other")
    uri = case.owner.paths.workspace_uri + "/target/source"
    (other / "destination").write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        await case.owner.enqueue(kind="move", directory_path="other", scope="workspace",
                                 intent=command, actor="local", data={"source_path": uri, "name": "destination"})
    assert source.is_dir()
    assert (other / "destination").read_text(encoding="utf-8") == "keep"

    (other / "destination").unlink()
    receipt = await case.owner.enqueue(kind="move", directory_path="other", scope="workspace",
                                       intent=await intent(case, "other"), actor="local",
                                       data={"source_path": uri, "name": "destination"})
    assert (await terminal(case, receipt)).state == "committed"
    assert not source.exists()
    assert (other / "destination" / ".bkyd").is_dir()
