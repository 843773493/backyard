"""真实 Gateway／Agent 生成长授权等待，完成后由原 thread 独立执行继续。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from uuid import UUID

import httpx
import pytest

from app.abstractions.mcp_connection_wait import mcp_wait_task_id
from app.core.path_utils import get_session_path_resolver
from app.domain.itemized.identity.tool_call_identity import software_tool_operation_id
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.fork_deadline import ForkDeadlineRegistry
from tests.support.mcp.authorization import authorize, task_resource
from tests.support.mcp.authorization import (
    discovery_plan as discovery_plan,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.authorization import (
    wait_mount as wait_mount,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.authorization import (
    wait_plan as wait_plan,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 复用真实 MCP
)
from tests.support.mcp.oauth_server import (
    oauth_endpoint_factory as oauth_endpoint_factory,  # noqa: PLC0414 - 复用真实 OAuth
)
from tests.support.mcp.product_control import (
    product_case as product_case,  # noqa: PLC0414 - Gateway／Backend 产品装具
)
from tests.support.mcp.product_control import (
    product_workspace as product_workspace,  # noqa: PLC0414 - 本文件正式隔离工作区
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.processes.workspace import start_backend_process, terminate_process
from tests.support.rollout.request_snapshots import read_retained_request_snapshots
from tests.support.sealed_request_audit import assert_ordinary_dispatch


@pytest.fixture
def idle_child(product_workspace):
    registry = None

    async def create(client: httpx.AsyncClient, replay: ModelStreamReplay, session: str, main_thread: str) -> str:
        nonlocal registry
        seed = build_cassette(
            asset_id="mcp-child-source", model="control-replay-model",
            url="https://provider.invalid/v1/chat/completions",
            frames=chat_completion_frames(
                response_id="chatcmpl-mcp-child-source", model="control-replay-model",
                deltas=({"role": "assistant", "content": "主线程来源已完成。"},), finish_reason="stop",
            ),
        ).raw["interactions"]
        assert isinstance(seed, list) and isinstance(seed[0], dict)
        replay.control.plan_model_calls(session, main_thread, [seed[0]])
        response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "准备独立 child 的历史来源。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        assert response.status_code == 200, response.text
        await wait_for_job_done(client, response.json()["data"]["job_id"], max_attempts=100)
        # 关键 child 和历史由公开 fork 入口创建，不预填 Thread／checkpoint。
        registry = ForkDeadlineRegistry(product_workspace.context.artifacts_dir)
        deadline = registry.for_operation(session, "mcp-cold-child")
        response = await deadline.wait(client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
            "thread_id": main_thread, "mode": "last_completed_turn_fork",
        }), "MCP child source point")
        assert response.status_code == 200, response.text
        point = response.json()["data"]
        response = await deadline.wait(client.post(f"/api/v1/sessions/{session}/fork-context", json={
            "idempotency_key": "mcp-cold-child", "source_uri": point["source_uri"],
            "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
            "anchor_item_id": point["anchor_item_id"], "mode": "last_completed_turn_fork",
            "creation_kind": "new_child_thread", "target_container_uri": point["child_container_uri"],
        }), "MCP child public fork")
        deadline.complete()
        assert response.status_code == 200, response.text
        assert response.json()["data"]["session"]["session_id"] == session
        child = response.json()["data"]["thread_id"]
        assert child != main_thread
        return child

    yield create
    if registry is not None:
        registry.close()


@pytest.mark.parametrize(("boundary", "fault", "child"), [
    ("turn", None, False), ("model_call", None, False),
    ("turn", "mcp.wait.mailbox_committed", False), ("turn", "mcp.wait.dispatcher_accepted", False),
    pytest.param("turn", "mcp.wait.mailbox_committed", True, id="child-cold-recovery"),
])
async def test_authorization_continues_without_new_user_turn(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, wait_plan, wait_mount, idle_child, boundary, fault, child,
):
    backends = []
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling, boundary=boundary, startup_mount=wait_mount, backend_processes=backends) as (client, replay, case),
    ):
        session = await create_session(client, "持久授权等待")
        main_thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]
        thread = await idle_child(client, replay, session, main_thread) if child else main_thread
        resolver = get_session_path_resolver(case.mount.workspace_root / ".bkyd/sessions")
        inherited = {}
        inherited_turns = 0
        # 新 child 在首个实际 Turn 前可以只有来源引用，不为读取基线创建空 rollout。
        if child and (resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite").is_file():
            with RolloutCheckpointSaver(resolver.sessions_root) as saver:
                inherited = {item.assembly_id: item.to_dict() for item in read_retained_request_snapshots(saver._storage, session, thread)}
            with closing(sqlite3.connect(resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite")) as database:
                inherited_turns = database.execute("SELECT count(*) FROM turns").fetchone()[0]
        call_ids = wait_plan(replay, session, thread, "授权完成后检查 secure 的完整定义，再调用 probe 核实连接。")
        operation_id = software_tool_operation_id("mcp_connect", session, thread, str(UUID(call_ids[0])), "debug-e2e-call-0")
        task_id = mcp_wait_task_id(session, thread, operation_id)
        response = await client.post(f"/api/v1/sessions/{session}/threads/{thread}/messages", json=with_message_run_operation_id({
            "message": {"content": "为 secure 发起连接并登记授权后继续，结束本次执行。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        assert response.status_code == 200, response.text
        accepted = response.json()["data"]
        await wait_for_job_done(client, accepted["job_id"], max_attempts=140)
        waiting = await task_resource(client, session, task_id, "running")
        assert waiting["metadata"]["thread_id"] == thread and "cancel" in waiting["available_actions"]
        if not child:
            source = await create_session(client, "只读检查 MCP 唤醒")
            source_thread = (await client.get(f"/api/v1/sessions/{source}/main-thread")).raise_for_status().json()["data"]["thread_id"]
            gateway = (await client.get("/api/gateway/health")).raise_for_status().json()["data"]["gateway_id"]
            workspace = (await client.get("/api/v1/workspace")).raise_for_status().json()["data"]["workspace_id"]
            target = {"gateway_id": gateway, "workspace_id": workspace, "session_id": session, "thread_id": thread}
            response = await client.post("/api/gateway/federation/relay", json={
                "operation": "thread_activity", "target": target,
                "body": {"source": {**target, "session_id": source, "thread_id": source_thread}, "target": target},
            })
            summary = response.raise_for_status().json()["data"]
            assert summary["execution"] is None and summary["queue"] == []
            wakeup, = summary["background_wakeups"]["tasks"]
            assert wakeup == {"task_id": task_id, "status": "running", "phase": "observe",
                              "kind": "mcp_connection_wait", "delivery": "conditional_wake_thread", "job_id": None}
        original = json.loads((replay.artifacts / f"{call_ids[1]}.json").read_text())["request"]
        result = next(message for message in original["messages"] if message["role"] == "tool")
        assert result["tool_call_id"] == "debug-e2e-call-0"
        wait = json.loads(result["content"])["result"]["wait"]
        assert wait["task_id"] == task_id and wait["delivery"] == "next_model_boundary_or_follow_up"
        if fault is not None:
            replay.control.arm(task_id, fault)
        callback = await authorize(client, secure, operation_id)
        if fault is not None:
            await asyncio.to_thread(replay.control.acknowledged, task_id, fault)
            if fault == "mcp.wait.dispatcher_accepted":
                # Job 已接受且完成，但后台投递尚未结算；恢复不能再次执行它。
                async with asyncio.timeout(45):
                    while not (replay.artifacts / f"{call_ids[-1]}.json").exists():
                        await asyncio.sleep(0.05)
                resolver = get_session_path_resolver(case.mount.workspace_root / ".bkyd/sessions")
                with closing(sqlite3.connect(resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite")) as database:
                    follow_up = database.execute(
                        "SELECT e.job_id FROM executions e JOIN turn_acceptances a ON a.turn_id=e.turn_id "
                        "WHERE a.task_trigger='follow_up' AND e.accepted_ingress_id IS NULL"
                    ).fetchone()
                assert follow_up is not None
                await wait_for_job_done(client, follow_up[0], max_attempts=100)
            await asyncio.to_thread(terminate_process, backends[0].process, force=True)
            replay.control.release(task_id, fault)
            replacement = await asyncio.to_thread(
                start_backend_process, workspace_root=str(case.mount.workspace_root), port=backends[0].port,
                log_name="mcp-wait-restarted", asgi_app="tests.support.e2e_control.backend_app:app",
                backyard_home=case.context.backyard_home_for_node(f"mcp-product-gateway:{case.mount.workspace_id}"),
                refresh_user_configuration=False,
                startup_mount=wait_mount, env_overrides={
                    **replay.environment,
                    "BACKYARD_GATEWAY_URL": str(client.base_url).rstrip("/"),
                },
            )
            backends.append(replacement)
        await task_resource(client, session, task_id, "completed")
        completed = await client.get(f"/api/v1/sessions/{session}/resources/background_task/{task_id}")
        assert completed.status_code == 200, completed.text
        assert completed.json()["data"]["metadata"]["result"]["delivery"] == "submitted"
        async with asyncio.timeout(45):
            while not (replay.artifacts / f"{call_ids[-1]}.json").exists():
                await asyncio.sleep(0.05)
        with closing(sqlite3.connect(resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite")) as database:
            executions = database.execute(
                "SELECT execution_id,execution_origin,turn_id,job_id FROM executions "
                "WHERE session_id=? AND thread_id=? ORDER BY created_at", (session, thread),
            ).fetchall()
            assert len(executions) == 2 and executions[0][1:3] == ("turn", accepted["turn_id"])
            follow_up, = database.execute("SELECT turn_id FROM turn_acceptances WHERE task_trigger='follow_up'").fetchall()
            assert executions[1][1:3] == ("turn", follow_up[0])
            assert database.execute("SELECT count(*) FROM turns").fetchone()[0] == inherited_turns + 2
            assert database.execute("SELECT count(*) FROM execution_queue WHERE result_batch IS NOT NULL").fetchone()[0] == 1
        if fault != "mcp.wait.dispatcher_accepted":
            await wait_for_job_done(client, executions[1][3], max_attempts=100)
        records = [json.loads((replay.artifacts / f"{identity}.json").read_text())["request"] for identity in call_ids]
        saver = RolloutCheckpointSaver(resolver.sessions_root)
        assert saver.runtime_execution_outcome(session, thread, executions[1][0]) == "completed"
        all_assemblies = read_retained_request_snapshots(saver._storage, session, thread)
        assert {item.assembly_id: item.to_dict() for item in all_assemblies if item.assembly_id in inherited} == inherited
        assemblies = [item for item in all_assemblies if item.assembly_id not in inherited]
        assert len(assemblies) == len(records)
        for assembly, record in zip(assemblies, records, strict=True):
            assert (assembly.session_id, assembly.thread_id) == (session, thread)
            assert_ordinary_dispatch(saver, assembly, record)
            if child:
                # 首个请求、工具后续跑和重启后的授权回执均须保留同一对共享历史。
                inherited_pair = [message for message in record["messages"]
                                  if message.get("content") in ("准备独立 child 的历史来源。",
                                                                [{"type": "text", "text": "主线程来源已完成。"}])]
                assert [message["role"] for message in inherited_pair] == ["user", "assistant"]
        assert {assembly.execution_id for assembly in assemblies[:2]} == {executions[0][0]}
        assert {assembly.execution_id for assembly in assemblies[2:]} == {executions[1][0]}
        resumed = records[2]
        assert any("MCP 连接操作已核实成功" in str(message["content"]) and operation_id in str(message["content"]) for message in resumed["messages"])
        final_results = [message for message in records[-1]["messages"] if message["role"] == "tool"]
        found = next(json.loads(message["content"])["result"] for message in final_results if message["tool_call_id"] == "debug-e2e-call-2")
        assert found["results"][0]["status"] == "available"
        invocation = next(message for message in final_results if message["tool_call_id"] == "debug-e2e-call-3")
        assert json.loads(invocation["content"][1]["text"])["arguments"] == {"proof": "authorized-continuation"}
        assert secure.exchanges == secure.registrations == 1
        if child:
            compiled = [event for event in replay.control.events if event["phase"] == "agent.graph.compiled" and event.get("details", {}).get("thread_id") == thread]
            assert len({event["pid"] for event in compiled}) == 2, "child 必须在原进程和新进程各自真实编译"
            with closing(sqlite3.connect(resolver.resolve_thread_node(session, main_thread) / "rollout/index.sqlite")) as database:
                assert database.execute("SELECT count(*) FROM executions").fetchone()[0] == 1
                assert database.execute("SELECT count(*) FROM execution_queue WHERE result_batch IS NOT NULL").fetchone()[0] == 0
        raw = json.dumps(records)
        assert all(secret not in raw for secret in (secure.access_token, secure.refresh_token, callback["code"], callback["state"]))


async def test_current_agent_reads_original_thread_mailbox_after_backend_restart(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, wait_mount, idle_child, discovery_plan,
):
    backends = []
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling, startup_mount=wait_mount, backend_processes=backends) as (client, replay, case),
    ):
        session = await create_session(client, "Thread 信箱换 Agent")
        main = (await client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
        child = await idle_child(client, replay, session, main)
        messages = f"/api/v1/sessions/{session}/threads/{child}/messages"
        calls = discovery_plan(replay, session, child, [
            ("emit_system_time_messages", {"interval_seconds": 0.01, "message_count": 1, "source_id": "original-clock"}),
            ("invoke_extension_tool", {"tool_name": "connections.manage", "arguments": {"request": {
                "operation": "connect", "server_id": "secure", "continuation": "授权后由原 Agent 继续。",
            }}}),
        ], key="original-thread-mailbox")
        operation = software_tool_operation_id("mcp_connect", session, child, str(UUID(calls[1])), "debug-e2e-call-1")
        task = mcp_wait_task_id(session, child, operation)
        accepted = await client.post(messages, json=with_message_run_operation_id({
            "message": {"content": "发送时间消息并登记授权等待。"}, "run": {"agent_id": "default"},
        }))
        await wait_for_job_done(client, accepted.raise_for_status().json()["data"]["job_id"], max_attempts=120)
        await task_resource(client, session, task, "running")

        for thread in (main, child):
            selection = f"/api/v1/sessions/{session}/threads/{thread}/selection"
            before = (await client.get(selection)).raise_for_status().json()["data"]
            updated = await client.patch(selection, json={"expected_revision": before["revision"], "agent_id": "coder"})
            assert updated.raise_for_status().json()["data"]["agent_id"] == "coder"
        await authorize(client, secure, operation)
        result = await task_resource(client, session, task, "completed")
        assert result["metadata"]["result"]["delivery"] == "agent_changed"

        backend = backends[0]
        await asyncio.to_thread(terminate_process, backend.process, force=True)
        backends.append(await asyncio.to_thread(
            start_backend_process, workspace_root=str(case.mount.workspace_root), port=backend.port,
            log_name="mcp-mailbox-agent-changed", asgi_app="tests.support.e2e_control.backend_app:app",
            backyard_home=case.context.backyard_home_for_node(f"mcp-product-gateway:{case.mount.workspace_id}"),
            refresh_user_configuration=False, startup_mount=wait_mount,
            env_overrides={**replay.environment, "BACKYARD_GATEWAY_URL": str(client.base_url).rstrip("/")},
        ))

        for label, thread, expected in (("main", main, set()), ("child", child, {"original-clock", task})):
            calls = discovery_plan(replay, session, thread, [
                ("collect_background_messages", {"timeout_seconds": 1}),
            ], key=f"read-mailbox-{label}")
            accepted = await client.post(f"/api/v1/sessions/{session}/threads/{thread}/messages", json=with_message_run_operation_id({
                "message": {"content": "读取这个 Thread 的信箱。"}, "run": {"agent_id": "coder"},
            }))
            await wait_for_job_done(client, accepted.raise_for_status().json()["data"]["job_id"], max_attempts=120)
            wire = json.loads((replay.artifacts / f"{calls[-1]}.json").read_text())["request"]
            batch = json.loads(next(message["content"] for message in reversed(wire["messages"]) if message["role"] == "tool"))["result"]
            assert batch["thread_id"] == thread
            assert {message["source_id"] for message in batch["messages"]} == expected
            assert all(message["session_id"] == session and message["thread_id"] == thread for message in batch["messages"])


async def test_cancelling_one_thread_wait_preserves_other_waiter_and_shared_connection(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, wait_plan, wait_mount,
):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling, startup_mount=wait_mount) as (client, replay, case),
    ):
        waits = []
        operation_id = None
        for index in range(2):
            session = await create_session(client, f"独立等待 {index}")
            thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]
            calls = wait_plan(replay, session, thread, "连接成功后核查并调用 probe", operation_id=operation_id)
            if operation_id is None:
                operation_id = software_tool_operation_id("mcp_connect", session, thread, str(UUID(calls[0])), "debug-e2e-call-0")
            task_id = mcp_wait_task_id(session, thread, operation_id)
            response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
                "message": {"content": "为 secure 登记等待，授权成功后继续。"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            assert response.status_code == 200, response.text
            await wait_for_job_done(client, response.json()["data"]["job_id"], max_attempts=140)
            await task_resource(client, session, task_id, "running")
            waits.append((session, thread, task_id, calls))
        cancelled_session, cancelled_thread, cancelled_task, cancelled_calls = waits[0]
        response = await client.post(
            f"/api/v1/sessions/{cancelled_session}/resources/background_task/{cancelled_task}/control", json={"action": "cancel"},
        )
        assert response.status_code == 200 and response.json()["data"]["status"] == "cancelled", response.text
        status = await client.get(f"/api/v1/mcp/connection-operations/{operation_id}")
        assert status.json()["data"]["status"] == "waiting_user" and secure.exchanges == 0
        await authorize(client, secure, operation_id)
        session, thread, task_id, calls = waits[1]
        completed = await task_resource(client, session, task_id, "completed")
        assert completed["metadata"]["result"]["delivery"] == "submitted"
        async with asyncio.timeout(45):
            while not (replay.artifacts / f"{calls[-1]}.json").exists():
                await asyncio.sleep(0.05)
        resolver = get_session_path_resolver(case.mount.workspace_root / ".bkyd/sessions")
        follow_up = None
        for selected_session, selected_thread, expected_count in [(cancelled_session, cancelled_thread, 1), (session, thread, 2)]:
            with closing(sqlite3.connect(resolver.resolve_thread_node(selected_session, selected_thread) / "rollout/index.sqlite")) as database:
                assert database.execute("SELECT count(*) FROM executions").fetchone()[0] == expected_count
                if selected_session == session:
                    follow_up = database.execute(
                        "SELECT e.job_id FROM executions e JOIN turn_acceptances a ON a.turn_id=e.turn_id "
                        "WHERE a.task_trigger='follow_up' AND e.accepted_ingress_id IS NULL"
                    ).fetchone()
        assert follow_up is not None
        await wait_for_job_done(client, follow_up[0], max_attempts=100)
        assert not (replay.artifacts / f"{cancelled_calls[2]}.json").exists()
        assert secure.exchanges == secure.registrations == 1
