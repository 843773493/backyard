"""从真实授权等待验证用户输入、删除 fence 和原期限，关键状态均经产品入口生成。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from app.abstractions.mcp_connection_wait import mcp_wait_task_id
from app.core.identifier import create_prefixed_id
from app.core.path_utils import get_session_path_resolver
from app.domain.itemized.hash.request_hash import context_request_hash
from app.domain.itemized.identity.tool_call_identity import software_tool_operation_id
from app.domain.itemized.serialization import normalize_wire_request
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.e2e_control.harness import control_request
from tests.support.mcp.authorization import (
    authorize,
    task_resource,
)
from tests.support.mcp.authorization import (
    wait_mount as wait_mount,  # noqa: PLC0414
)
from tests.support.mcp.authorization import (
    wait_plan as wait_plan,  # noqa: PLC0414
)
from tests.support.mcp.config_recovery import RecoveryCase
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414
)
from tests.support.mcp.oauth_server import OAuthEndpoint
from tests.support.mcp.oauth_server import (
    oauth_endpoint_factory as oauth_endpoint_factory,  # noqa: PLC0414
)
from tests.support.mcp.product_control import (
    product_case as product_case,  # noqa: PLC0414
)
from tests.support.mcp.product_control import (
    product_workspace as product_workspace,  # noqa: PLC0414
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.rollout.request_snapshots import read_retained_request_snapshots


@dataclass(frozen=True)
class PendingWait:
    client: httpx.AsyncClient
    replay: ModelStreamReplay
    case: RecoveryCase
    secure: OAuthEndpoint
    session: str
    thread: str
    operation: str
    task: str
    calls: list[str]
    turn: str
    deadline: float
    index: Path


@pytest.fixture
async def pending_wait(request, product_case, oauth_endpoint_factory, http_schema_endpoint_factory, wait_plan, wait_mount):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling, startup_mount=wait_mount) as (client, replay, case),
    ):
        session = await create_session(client, "授权等待准入边界")
        thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]
        calls = wait_plan(replay, session, thread, "连接成功后检查定义并调用 probe。", interleaved_user=getattr(request, "param", False))
        operation = software_tool_operation_id("mcp_connect", session, thread, str(UUID(calls[0])), "debug-e2e-call-0")
        task = mcp_wait_task_id(session, thread, operation)
        response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "为 secure 发起连接，登记成功后自动继续，并结束当前执行。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        assert response.status_code == 200, response.text
        accepted = response.json()["data"]
        await wait_for_job_done(client, accepted["job_id"], max_attempts=140)
        await task_resource(client, session, task, "running")
        operation_response = await client.get(f"/api/v1/mcp/connection-operations/{operation}")
        assert operation_response.status_code == 200, operation_response.text
        stored = operation_response.json()["data"]
        assert stored["status"] == "waiting_user"
        resolver = get_session_path_resolver(case.mount.workspace_root / ".boxteam/sessions")
        yield PendingWait(client, replay, case, secure, session, thread, operation, task, calls, accepted["turn_id"],
                          stored["deadline"], resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite")


def verify_requests(wait: PendingWait, expected_count: int) -> list[dict]:
    records = [json.loads((wait.replay.artifacts / f"{identity}.json").read_text())["request"] for identity in wait.calls[:expected_count]]
    resolver = get_session_path_resolver(wait.case.mount.workspace_root / ".boxteam/sessions")
    with RolloutCheckpointSaver(resolver.sessions_root) as saver:
        assemblies = read_retained_request_snapshots(saver._storage, wait.session, wait.thread)
    assert len(assemblies) == expected_count
    for assembly, record in zip(assemblies, records, strict=True):
        assert (assembly.session_id, assembly.thread_id) == (wait.session, wait.thread)
        wire = normalize_wire_request(record)
        assert assembly.request_hash_preimage == wire
        assert assembly.request_hash == context_request_hash(
            assembly.as_sealed_plan(), assembly.provider_version, projector_id=assembly.projector_id,
            projector_version=assembly.projector_version, target_format=assembly.target_format, wire_request=wire,
        )
    return records


@pytest.mark.parametrize("disconnect", [False, True], ids=["catalog-ready", "connection-lost"])
async def test_active_model_call_adopts_authorization_with_original_execution(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, wait_plan, wait_mount, disconnect,
):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling, boundary="model_call", startup_mount=wait_mount) as (client, replay, case),
    ):
        session = await create_session(client, "授权完成后在同一执行采用")
        thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
        calls = wait_plan(replay, session, thread, "授权完成后调用 probe。", keep_origin=True)
        operation = software_tool_operation_id("mcp_connect", session, thread, str(UUID(calls[0])), "debug-e2e-call-0")
        task = mcp_wait_task_id(session, thread, operation)
        boundary = (calls[1], "model.response_ready")
        replay.control.arm(*boundary)
        try:
            accepted = (await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
                "message": {"content": "授权 secure，接着处理其它工具。"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))).raise_for_status().json()["data"]
            await asyncio.to_thread(replay.control.acknowledged, *boundary)
            old_request = (replay.artifacts / f"{calls[1]}.json").read_bytes()
            await authorize(client, secure, operation)
            completed = await task_resource(client, session, task, "completed")
            assert completed["metadata"]["result"]["delivery"] == "submitted"
            assert not (replay.artifacts / f"{calls[2]}.json").exists()
            if disconnect:
                disconnected = (await client.post("/api/v1/mcp/connection-operations", json={
                    "operation_id": "disconnect-after-enqueue", "server_id": "secure", "action": "disconnect",
                })).raise_for_status().json()["data"]
                await ready_operation(client, disconnected["operation_id"])
        finally:
            replay.control.release(*boundary)
        await wait_for_job_done(client, accepted["job_id"], max_attempts=140)
        resolver = get_session_path_resolver(case.mount.workspace_root / ".boxteam/sessions")
        index = resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite"
        with closing(sqlite3.connect(index)) as database:
            execution, = database.execute("SELECT execution_id,turn_id FROM executions").fetchall()
            assert execution[1] == accepted["turn_id"]
            assert database.execute("SELECT composer_result,composer_target_execution_id FROM execution_queue "
                                    "WHERE result_batch=?", (task,)).fetchall() == (
                [("withdrawn", None)] if disconnect else [("applied", execution[0])]
            )
        records = verify_requests(PendingWait(client, replay, case, secure, session, thread, operation, task, calls,
                                             accepted["turn_id"], completed["metadata"]["result"]["operation"]["deadline"], index), len(calls))
        messages = records[2]["messages"]
        notices = [index for index, message in enumerate(messages)
                   if "MCP 连接操作已核实成功" in str(message["content"]) and operation in str(message["content"])]
        tool, = [index for index, message in enumerate(messages) if message.get("tool_call_id") == "debug-e2e-call-1"]
        if disconnect:
            assert notices == []
            assert not secure.receipts.exists() or not secure.receipts.read_text().strip()
        else:
            notice, = notices
            assert tool < notice
            result = next(message for message in records[-1]["messages"] if message.get("tool_call_id") == "debug-e2e-call-3")
            assert json.loads(result["content"][0]["text"])["arguments"] == {"proof": "authorized-continuation"}
        assert (replay.artifacts / f"{calls[1]}.json").read_bytes() == old_request
        assert secure.exchanges == secure.registrations == 1


@pytest.mark.parametrize("pending_wait", [True], indirect=True)
async def test_user_input_finishes_before_authorization_continuation(pending_wait: PendingWait):
    wait = pending_wait
    wait.replay.control.arm(wait.calls[2], "model.response_ready")
    response = await wait.client.post(f"/api/v1/sessions/{wait.session}/messages", json=with_message_run_operation_id({
        "message": {"content": "授权期间的新输入：先完成这条用户消息。"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    user = response.json()["data"]
    await asyncio.to_thread(wait.replay.control.acknowledged, wait.calls[2], "model.response_ready")
    try:
        await authorize(wait.client, wait.secure, wait.operation)
        completed = await task_resource(wait.client, wait.session, wait.task, "completed")
        assert completed["metadata"]["result"]["delivery"] == "submitted"
        # 唤醒已经持久接受，但正在生成的用户回复仍被真实模型屏障阻挡。
        assert not (wait.replay.artifacts / f"{wait.calls[3]}.json").exists()
        with closing(sqlite3.connect(wait.index)) as database:
            assert database.execute("SELECT count(*) FROM execution_queue WHERE result_batch IS NOT NULL").fetchone()[0] == 1
        assert not wait.secure.receipts.exists() or not wait.secure.receipts.read_text().strip()
    finally:
        wait.replay.control.release(wait.calls[2], "model.response_ready")
    await wait_for_job_done(wait.client, user["job_id"], max_attempts=100)
    async with asyncio.timeout(45):
        while not (wait.replay.artifacts / f"{wait.calls[-1]}.json").exists():
            await asyncio.sleep(0.05)
    with closing(sqlite3.connect(wait.index)) as database:
        executions = database.execute(
            "SELECT execution_origin,turn_id,job_id FROM executions ORDER BY created_at",
        ).fetchall()
        follow_up, = database.execute("SELECT turn_id FROM turn_acceptances WHERE task_trigger='follow_up'").fetchall()
        assert [row[:2] for row in executions] == [("turn", wait.turn), ("turn", user["turn_id"]), ("turn", follow_up[0])]
        assert database.execute("SELECT count(*) FROM turns").fetchone()[0] == 3
    await wait_for_job_done(wait.client, executions[-1][2], max_attempts=100)
    records = verify_requests(wait, 6)
    assert any("授权期间的新输入" in str(message["content"]) for message in records[2]["messages"])
    assert not any("MCP 连接操作已核实成功" in str(message["content"]) for message in records[2]["messages"])
    assert any("MCP 连接操作已核实成功" in str(message["content"]) for message in records[3]["messages"])
    results = [message for message in records[-1]["messages"] if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in results] == ["debug-e2e-call-0", "debug-e2e-call-3", "debug-e2e-call-4"]
    assert json.loads(results[-2]["content"])["results"][0]["status"] == "available"
    assert json.loads(results[-1]["content"][0]["text"])["arguments"] == {"proof": "authorized-continuation"}
    assert wait.secure.exchanges == wait.secure.registrations == 1


async def delete_session(client: httpx.AsyncClient, session: str) -> dict:
    catalog = await client.get("/api/v1/session-catalog/snapshot")
    assert catalog.status_code == 200, catalog.text
    operation = create_prefixed_id("op")
    response = await client.post("/api/v1/session-catalog/operations:enqueue", json={"intents": [{
        "client_operation_id": operation, "client_sequence": 1, "kind": "delete_session",
        "target_node_id": session, "base_catalog_revision": catalog.json()["data"]["catalog_revision"],
    }]})
    assert response.status_code == 202, response.text
    async with asyncio.timeout(30):
        while True:
            response = await client.get("/api/v1/session-catalog/operations", params={"operation_id": operation})
            assert response.status_code == 200, response.text
            receipt = response.json()["data"]["items"][0]
            if receipt["state"] == "rejected":
                return receipt
            assert receipt["state"] not in {"cancelled", "dependency_failed"}, receipt
            if receipt["state"] == "committed" and receipt["settlement"] == "settled":
                return receipt
            await asyncio.sleep(0.05)


async def ready_operation(client: httpx.AsyncClient, operation: str) -> dict:
    async with asyncio.timeout(12):
        while True:
            response = await client.get(f"/api/v1/mcp/connection-operations/{operation}", params={"wait_timeout_ms": 500})
            assert response.status_code == 200, response.text
            result = response.json()["data"]
            if result["status"] == "succeeded":
                return result
            assert result["status"] not in {"failed", "expired", "cancelled"}, result


async def test_deleted_session_cannot_resume_but_shared_authorization_can_complete(pending_wait: PendingWait):
    wait = pending_wait
    verify_requests(wait, 2)
    deleted = await delete_session(wait.client, wait.session)
    assert deleted["state"] == "committed" and deleted["settlement"] == "settled", deleted
    await authorize(wait.client, wait.secure, wait.operation)
    await ready_operation(wait.client, wait.operation)
    assert (await wait.client.get(f"/api/v1/sessions/{wait.session}")).status_code == 404
    assert not wait.index.exists()
    assert all(not (wait.replay.artifacts / f"{identity}.json").exists() for identity in wait.calls[2:])
    assert not wait.secure.receipts.exists() or not wait.secure.receipts.read_text().strip()
    assert wait.secure.exchanges == wait.secure.registrations == 1


@pytest.mark.parametrize("reconnect", [False, True], ids=["disconnected", "reconnected"])
async def test_disconnect_after_mailbox_commit_blocks_original_continuation(pending_wait: PendingWait, reconnect: bool):
    wait = pending_wait
    phase = "mcp.wait.mailbox_committed"
    wait.replay.control.arm(wait.task, phase)
    try:
        await authorize(wait.client, wait.secure, wait.operation)
        await asyncio.to_thread(wait.replay.control.acknowledged, wait.task, phase)
        disconnected = await wait.client.post("/api/v1/mcp/connection-operations", json={
            "operation_id": "disconnect-before-continuation", "server_id": "secure", "action": "disconnect",
        })
        assert disconnected.status_code == 200, disconnected.text
        await ready_operation(wait.client, disconnected.json()["data"]["operation_id"])
        if reconnect:
            connected = await wait.client.post("/api/v1/mcp/connection-operations", json={
                "operation_id": "reconnect-before-continuation", "server_id": "secure", "action": "connect",
            })
            assert connected.status_code == 200, connected.text
            await ready_operation(wait.client, connected.json()["data"]["operation_id"])
    finally:
        wait.replay.control.release(wait.task, phase)

    completed = await task_resource(wait.client, wait.session, wait.task, "completed")
    assert completed["metadata"]["result"]["delivery"] == ("connection_replaced" if reconnect else "connection_not_ready")
    assert completed["metadata"]["result"]["operation"]["operation_id"] == wait.operation
    assert completed["metadata"]["result"]["operation"]["status"] == "succeeded"
    verify_requests(wait, 2)
    assert not any((wait.replay.artifacts / f"{identity}.json").exists() for identity in wait.calls[2:])
    with closing(sqlite3.connect(wait.index)) as database:
        assert database.execute("SELECT count(*) FROM execution_queue WHERE result_batch IS NOT NULL").fetchone()[0] == 0


async def test_disconnect_after_follow_up_claim_blocks_first_provider_request(pending_wait: PendingWait):
    wait = pending_wait
    barrier_id = "follow-up-before-first-seal"
    wait.replay.control.arm_match(barrier_id, "execution.queue.started", {
        "session_id": wait.session, "thread_id": wait.thread,
    })
    try:
        await authorize(wait.client, wait.secure, wait.operation)
        started = await asyncio.to_thread(wait.replay.control.acknowledged_match, barrier_id)
        disconnected = (await wait.client.post("/api/v1/mcp/connection-operations", json={
            "operation_id": "disconnect-after-follow-up-claim", "server_id": "secure", "action": "disconnect",
        })).raise_for_status().json()["data"]
        await ready_operation(wait.client, disconnected["operation_id"])
    finally:
        address = json.loads(wait.replay.environment["BOXTEAM_E2E_TEST_CONTROL"])
        control_request(address, {"action": "release_match", "barrier_id": barrier_id})

    execution_id = started["details"]["execution_id"]
    async with asyncio.timeout(30):
        while True:
            with closing(sqlite3.connect(wait.index)) as database:
                outcome, phase, disposition = database.execute(
                    "SELECT execution.outcome,queue.phase,queue.composer_result "
                    "FROM executions execution JOIN execution_queue queue USING(execution_id) "
                    "WHERE execution.execution_id=?", (execution_id,),
                ).fetchone()
            if phase == "terminal":
                break
            await asyncio.sleep(0.05)
    assert outcome == "failed" and disposition == "opened"
    verify_requests(wait, 2)
    assert all(not (wait.replay.artifacts / f"{identity}.json").exists() for identity in wait.calls[2:])


async def test_wait_registered_after_authorization_observes_original_terminal_state(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, wait_plan, wait_mount,
):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling, startup_mount=wait_mount) as (client, replay, case),
    ):
        operation = "authorized-before-wait"
        response = await client.post("/api/v1/mcp/connection-operations", json={
            "operation_id": operation, "server_id": "secure", "action": "connect",
        })
        assert response.status_code == 200, response.text
        await authorize(client, secure, operation)
        ready = await ready_operation(client, operation)
        deadline = ready["deadline"]
        session = await create_session(client, "已授权后再登记等待")
        thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]
        calls = wait_plan(replay, session, thread, "连接已经成功，读取完整定义并核实 probe。", operation_id=operation)
        task = mcp_wait_task_id(session, thread, operation)
        response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "查询已完成的连接并明确登记继续意图，结束本次执行。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        assert response.status_code == 200, response.text
        accepted = response.json()["data"]
        await wait_for_job_done(client, accepted["job_id"], max_attempts=100)
        completed = await task_resource(client, session, task, "completed")
        assert completed["metadata"]["result"]["delivery"] == "submitted"
        async with asyncio.timeout(45):
            while not (replay.artifacts / f"{calls[-1]}.json").exists():
                await asyncio.sleep(0.05)
        resolver = get_session_path_resolver(case.mount.workspace_root / ".boxteam/sessions")
        index = resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite"
        with closing(sqlite3.connect(index)) as database:
            executions = database.execute("SELECT execution_origin,turn_id,job_id FROM executions ORDER BY created_at").fetchall()
            follow_up, = database.execute("SELECT turn_id FROM turn_acceptances WHERE task_trigger='follow_up'").fetchall()
            assert [row[:2] for row in executions] == [("turn", accepted["turn_id"]), ("turn", follow_up[0])]
            assert database.execute("SELECT count(*) FROM execution_queue WHERE result_batch IS NOT NULL").fetchone()[0] == 1
        await wait_for_job_done(client, executions[-1][2], max_attempts=100)
        records = verify_requests(PendingWait(client, replay, case, secure, session, thread, operation, task, calls,
                                             accepted["turn_id"], deadline, index), 5)
        results = [message for message in records[-1]["messages"] if message["role"] == "tool"]
        assert [message["tool_call_id"] for message in results] == ["debug-e2e-call-0", "debug-e2e-call-2", "debug-e2e-call-3"]
        assert json.loads(results[0]["content"])["operation"]["status"] == "succeeded"
        assert json.loads(results[-1]["content"][0]["text"])["arguments"] == {"proof": "authorized-continuation"}
        assert secure.exchanges == secure.registrations == 1


async def test_successful_authorization_does_not_renew_wait_deadline(pending_wait: PendingWait):
    wait = pending_wait
    wait.replay.control.arm(wait.task, "mcp.wait.mailbox_committed")
    try:
        await authorize(wait.client, wait.secure, wait.operation)
        await asyncio.to_thread(wait.replay.control.acknowledged, wait.task, "mcp.wait.mailbox_committed")
        mailbox_committed_at = time.time()
        remaining = wait.deadline - time.time()
        assert 0 < remaining < 300
        # 使用产品原有300秒期限，不改时钟、不改持久记录，也不缩短被验收的期限。
        await asyncio.sleep(remaining + 0.05)
    finally:
        wait.replay.control.release(wait.task, "mcp.wait.mailbox_committed")
    completed = await task_resource(wait.client, wait.session, wait.task, "completed")
    assert completed["metadata"]["result"]["delivery"] == "deadline_exceeded"
    operation = await ready_operation(wait.client, wait.operation)
    assert operation["deadline"] == wait.deadline
    servers = await wait.client.get("/api/v1/mcp/servers")
    assert servers.status_code == 200, servers.text
    assert next(server for server in servers.json()["data"] if server["server_id"] == "secure")["status"] == "ready"
    verify_requests(wait, 2)
    with closing(sqlite3.connect(wait.index)) as database:
        assert database.execute("SELECT count(*) FROM executions").fetchone()[0] == 1
        assert database.execute("SELECT count(*) FROM execution_queue WHERE result_batch IS NOT NULL").fetchone()[0] == 0
    assert all(not (wait.replay.artifacts / f"{identity}.json").exists() for identity in wait.calls[2:])
    assert not wait.secure.receipts.exists() or not wait.secure.receipts.read_text().strip()
    assert wait.secure.exchanges == wait.secure.registrations == 1
    (wait.case.context.artifacts_dir / "wait-deadline.json").write_text(json.dumps({
        "operation_id": wait.operation, "task_id": wait.task, "deadline": wait.deadline,
        "mailbox_committed_at": mailbox_committed_at, "settled_at": time.time(),
        "delivery": completed["metadata"]["result"]["delivery"], "connection_status": "ready",
    }, ensure_ascii=False, indent=2), encoding="utf-8")
