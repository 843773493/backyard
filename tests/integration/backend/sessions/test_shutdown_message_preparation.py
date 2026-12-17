"""关闭等待真实发送入口的准备与持久提交，不提前释放其依赖。"""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import threading
from contextlib import closing

import httpx
import pytest

from app import backend_lifecycle, main
from app.core.sqlite_state import sqlite_file_uri
from app.domain.itemized.execution_queue import ComposerQueueReceipt
from app.schemas.internal_v2.message import MessageDTO
from app.services.business.job.service import JobService
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS
from tests.support.resource_owners.workspace_lifespan import (
    MountedCase,
    assert_closed,
)
from tests.support.resource_owners.workspace_lifespan import (
    mounted_case as mounted_case,  # noqa: PLC0414 - 工作区按当前测试文件隔离。
)


@pytest.mark.parametrize("stage", ["message", "enqueue"])
@pytest.mark.parametrize("observation", ["timeout", "cancel"])
async def test_shutdown_preserves_preparation_until_original_message_commit_finishes(
    mounted_case: MountedCase, monkeypatch: pytest.MonkeyPatch, stage: str, observation: str,
    inprocess_model_replay,
) -> None:
    entered, release_async = asyncio.Event(), asyncio.Event()
    release_sync = threading.Event()
    loop = asyncio.get_running_loop()
    committed: list[tuple[MessageDTO, ComposerQueueReceipt]] = []
    body = b"shutdown must retain the original attachment and accepted input\n"
    replay, _ = inprocess_model_replay
    async with main.lifespan(main.app) as _main_lifespan_state:
        await _main_lifespan_state["after_http_startup"]()
        owner, peer = mounted_case.containers
        jobs = owner.job_service
        assert isinstance(jobs, JobService)
        backend = main.app.state.workspace_lifespan
        observation_timeout = backend_lifecycle.timeout
        base = f"/api/v1/workspaces/{owner.workspace_id}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://workspace.test",
            headers=LOCAL_TOKEN_HEADERS,
        ) as client:
            created = await client.post(base + "/sessions", json={"title": "关闭中的原准备窗口"})
            assert created.status_code == 200, created.text
            session_id = created.json()["data"]["session_id"]
            thread = await client.get(base + f"/sessions/{session_id}/main-thread")
            assert thread.status_code == 200, thread.text
            thread_id = thread.json()["data"]["thread_id"]
            storage = owner.checkpointer._storage.storage
            index_path = storage.index_path(session_id, thread_id=thread_id)
            create_message = owner.message_service.create
            enqueue = owner.message_service.enqueue_composer_input

            async def prepare(*args, **kwargs):
                if stage == "message":
                    entered.set()
                    await release_async.wait()
                return await create_message(*args, **kwargs)

            def commit(message, **kwargs):
                if stage == "enqueue":
                    loop.call_soon_threadsafe(entered.set)
                    if not release_sync.wait(10):
                        raise TimeoutError("原消息提交屏障未释放")
                receipt = enqueue(message, **kwargs)
                committed.append((message, receipt))
                return receipt

            monkeypatch.setattr(owner.message_service, "create", prepare)
            monkeypatch.setattr(owner.message_service, "enqueue_composer_input", commit)
            request = asyncio.create_task(client.post(base + f"/sessions/{session_id}/messages", json=with_message_run_operation_id({
                "message": {"content": "关闭不能抢先关闭本次提交的存储", "attachments": [{
                    "file_id": "inline:shutdown", "name": "shutdown.txt", "content_type": "text/plain",
                    "data_url": "data:text/plain;base64," + base64.b64encode(body).decode(),
                }]}, "run": {},
            })))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                assert jobs.has_session_preparation(session_id)
                assert jobs._jobs == {}
                if observation == "timeout":
                    # 只缩短超时场景的观察预算，取消场景需要先等另一工作区关闭。
                    monkeypatch.setattr(backend_lifecycle, "timeout", lambda seconds: asyncio.timeout(0.1))
                closing_waiter = asyncio.create_task(backend.close())
                if observation == "timeout":
                    with pytest.raises(TimeoutError, match="Backend关闭等待超过30秒"):
                        await asyncio.wait_for(asyncio.shield(closing_waiter), 5)
                else:
                    async with asyncio.timeout(5):
                        while not peer.resource_platform.process_root_scope.is_closed:
                            await asyncio.sleep(0)
                    closing_waiter.cancel("取消关闭观察")
                    with pytest.raises(asyncio.CancelledError, match="取消关闭观察"):
                        await closing_waiter
                close_owner = backend._close_owner
                assert close_owner is not None and not close_owner.done()
                assert main.app.state.workspace_lifespan is backend
                assert not jobs.accepting_jobs
                assert not owner.resource_platform.process_root_scope.is_closed
                assert owner.session_catalog.resolver.catalog_store.connection is not None
                assert owner.attachment_blob_store._catalog.connection is not None
                assert not request.done()
                assert jobs.has_session_preparation(session_id)
                rejected = await client.post(base + f"/sessions/{session_id}/messages", json=with_message_run_operation_id({
                    "message": {"content": "关闭后拒绝的新输入"}, "run": {},
                }))
                assert rejected.status_code == 503, rejected.text
                assert rejected.headers["X-Request-ID"] == rejected.json()["request_id"]
            finally:
                monkeypatch.setattr(backend_lifecycle, "timeout", observation_timeout)
                release_async.set()
                release_sync.set()
                result, = await asyncio.wait_for(asyncio.gather(request, return_exceptions=True), 5)
                await asyncio.wait_for(backend.close(), 5)
            assert isinstance(result, httpx.Response)
            assert result.status_code == 200, result.text
            assert result.headers["X-Request-ID"] == result.json()["request_id"]
            assert backend._close_owner is close_owner and close_owner.done()
            assert not jobs.has_session_preparation(session_id)
            assert jobs._jobs == {} and not jobs._finalization_tasks
    assert_closed(mounted_case)
    message, receipt = committed.pop()
    assert committed == [] and message.thread_id == thread_id
    accepted = result.json()["data"]
    assert (accepted["session_id"], accepted["thread_id"]) == (session_id, thread_id)
    assert (accepted["operation_id"], accepted["message_id"], accepted["received_commit_id"]) == (
        receipt.operation_id, message.message_id, receipt.received_commit_id,
    )
    assert (accepted["disposition"], accepted["job_id"], accepted["execution_id"], accepted["turn_id"]) == (
        "queued", None, None, None,
    )
    attachment, = message.attachments
    assert attachment.directory_uri is not None and attachment.file_id.startswith("boxteam://")
    with closing(sqlite3.connect(sqlite_file_uri(index_path) + "?mode=ro", uri=True)) as connection:
        row, = connection.execute(
            "SELECT composer_operation_id,composer_message_id,composer_received_commit_id,phase,job_id,claim_owner,payload_json "
            "FROM execution_queue JOIN composer_input_payloads ON received_commit_id=composer_received_commit_id"
        ).fetchall()
        assert connection.execute("SELECT COUNT(*) FROM turn_acceptances").fetchone() == (0,)
    assert row[:6] == (receipt.operation_id, message.message_id, receipt.received_commit_id, "queued", None, None)
    frozen = json.loads(row[6])["payload"]
    assert message.content in json.dumps(frozen["content"], ensure_ascii=False)
    assert [entry["file_id"] for entry in frozen["attachments"]] == [attachment.file_id]
    assert not any(event["phase"] == "model.response_ready" for event in replay.control.events)
    assert [path.read_bytes() for path in owner.workspace_root.glob(".boxteam/attachments/*/*/*/*/original/*")] == [body]
