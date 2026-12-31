"""真实后端硬重启丢失审批 handle，旧决定不得迁投新连接。"""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack
from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.domain.itemized.identity.tool_call_identity import (
    provider_tool_call_id,
    software_tool_operation_id,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    interrupted_tool_receipt,
)
from configs.runtime import read_jsonc_object
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.mcp.approvals import (
    approval_plan as approval_plan,  # noqa: PLC0414 - 同一回放响应资产
)
from tests.support.mcp.approvals import (
    read_approvals as read_approvals,  # noqa: PLC0414 - 读取产品审批入口
)
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 原真实 MCP
)
from tests.support.mcp.oauth_server import (
    oauth_endpoint_factory as oauth_endpoint_factory,  # noqa: PLC0414 - 同一未授权兄弟连接
)
from tests.support.mcp.product_control import (
    product_case as product_case,  # noqa: PLC0414 - 原 Gateway／Backend 装具
)
from tests.support.mcp.product_control import (
    product_workspace as product_workspace,  # noqa: PLC0414 - 本文件正式隔离工作区
)
from tests.support.model_stream.debug_tool_calls import _tool_call
from tests.support.processes.workspace import start_backend_process, terminate_process
from tests.support.resource_owners.lease_storage import read_lease_snapshot
from tests.support.rollout.request_snapshots import read_retained_request_snapshots
from tests.support.sealed_request_audit import (
    assert_captured_inputs,
    sealed_request_inputs,
)


async def _restart_backend(case, client, replay, backends, session, thread, job):
    restarted = await asyncio.to_thread(
        start_backend_process, workspace_root=str(case.mount.workspace_root), port=backends[0].port,
        log_name="mcp-approval-restarted", asgi_app="tests.support.e2e_control.backend_app:app",
        backyard_home=case.context.backyard_home_for_node(f"mcp-product-gateway:{case.mount.workspace_id}"),
        refresh_user_configuration=False,
        env_overrides={**replay.environment,
            "BACKYARD_GATEWAY_URL": str(client.base_url).rstrip("/")},
    )
    backends.append(restarted)
    # Backend 可用早于各 Thread 恢复。按原 Job 的终态事件等待，不以服务 health 代替业务收尾。
    async with asyncio.timeout(25):
        while True:
            response = await client.get(f"/api/v1/sessions/{session}/traces", params={"thread_id": thread})
            events = response.raise_for_status().json()["data"]["items"]
            losses = [event for event in events if event["job_id"] == job and event["type"] == "session_interrupted"]
            if losses:
                loss, = losses
                assert loss["thread_id"] == thread and loss["raw"]["payload"]["code"] == "execution_lost"
                assert loss["raw"]["payload"]["phase"] == "process_exit"
                return loss
            await asyncio.sleep(0.1)


@pytest.mark.parametrize("mode", ["disable-policy", "uncommitted-tail"])
async def test_process_exit_during_approval_rejects_old_decision_and_allows_new_execution(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, approval_plan, read_approvals, mode,
):
    backends = []
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("approval-restart") as original,
        product_case(secure, original, backend_processes=backends,
                     tool_restrictions={"confirmation_required": ["mcp__schema__probe"]}) as (client, replay, case),
    ):
        session = await create_session(client, "审批等待中硬重启")
        thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]
        planned, calls = approval_plan(replay, session, thread, complete=False)
        accepted = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "调用两个 probe，等待我的审批。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        assert accepted.status_code == 200, accepted.text
        job = accepted.json()["data"]["job_id"]
        approval, = await read_approvals(client, job)
        sessions = case.mount.workspace_root / ".bkyd/sessions"
        with RolloutCheckpointSaver(sessions) as pending:
            assert pending.retire_settled_request_replays(session, thread, now=datetime.now(UTC)) == 0
            waiting = read_retained_request_snapshots(pending._storage, session, thread)
            assert [request.model_call_id for request in waiting] == list(planned)
        next_call = str(UUID(hex=replay.control.next_uuid(f"model_call/{session}/{thread}")))
        ledger_path = case.mount.workspace_root / ".bkyd/resources.sqlite"
        before = read_lease_snapshot(ledger_path)
        qualified = [lease for lease in before["leases"] if lease["holder_session_id"] == session and lease["status"] == "active"]
        assert len(qualified) == 1 and qualified[0]["lease_id"].startswith("mcp-execution:")
        old_connection, = {lease["resource_id"] for lease in qualified}
        assert not original.receipts.exists()
        await asyncio.to_thread(terminate_process, backends[0].process, force=True)
        if mode == "disable-policy":
            config_path = case.mount.workspace_root / ".bkyd/workspace.jsonc"
            config = read_jsonc_object(config_path)
            tools = config["settings"]["workspace"]["agents"]["default"]["tools"]
            tools["policy"]["restrictions"]["confirmation_required"] = []
            config_path.write_text(json.dumps(config), encoding="utf-8")
        else:
            # 后端已退出。在同一审批等待点追加一条可解析的重复记录及半行，均未获 SQLite 提交。
            with (
                RolloutCheckpointSaver(case.mount.workspace_root / ".bkyd/sessions") as saver,
                saver._storage.storage.open_read_snapshot(session, thread) as snapshot,
            ):
                path = snapshot.jsonl_path
                end, = snapshot.connection.execute("SELECT committed_jsonl_offset FROM database_meta").fetchone()
            committed = path.read_bytes()[:end]
            duplicate = committed.splitlines(keepends=True)[-1]
            with path.open("ab") as stream:
                stream.write(duplicate + b'{"uncommitted":')
        loss = await _restart_backend(case, client, replay, backends, session, thread, job)
        assert "工具未执行" in loss["raw"]["payload"]["message"]
        if mode == "uncommitted-tail":
            recovered = path.read_bytes()
            assert recovered.startswith(committed)
            assert duplicate not in recovered[end:] and b'{"uncommitted":' not in recovered[end:]
        assert (await client.get("/api/v1/jobs/tool-approvals", params={"session_id": session, "thread_id": thread})).json()["data"] == []
        late = await client.post(f"/api/v1/jobs/{job}/approvals", json={
            "command_id": "lost-handle-must-not-resume", "checkpoint_id": approval["checkpoint_id"], "responses": [{
                "approval_id": approval["approval_id"], "decisions": [{"tool_call_id": call["id"], "type": "approve"} for call in calls],
            }],
        })
        assert late.status_code == 404 and job in late.text, late.text
        after = read_lease_snapshot(ledger_path)
        assert {lease["status"] for lease in after["leases"] if lease["holder_session_id"] == session} == {"released"}
        # 冷 owner 没有原 socket 的核实证据；原账本将其标为 orphaned，不宣称已停止。
        assert next(record for record in after["records"] if record["resource_id"] == old_connection)["status"] == "orphaned"
        assert not original.receipts.exists() and not (replay.artifacts / f"{next_call}.json").exists()

        # 新用户输入必须产生独立执行与新连接资格，不能恢复丢失的旧审批。
        new_plan, new_calls = approval_plan(replay, session, thread, call_offset=3)
        assert new_plan[0] == next_call
        new_message = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "重新发起独立 probe，按当前策略处理。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        assert new_message.status_code == 200, new_message.text
        new_job = new_message.json()["data"]["job_id"]
        assert new_job != job
        if mode == "uncommitted-tail":
            new_approval, = await read_approvals(client, new_job)
            assert new_approval["approval_id"] != approval["approval_id"]
            submitted = await client.post(f"/api/v1/jobs/{new_job}/approvals", json={
                "command_id": "new-execution-approval", "checkpoint_id": new_approval["checkpoint_id"], "responses": [{
                    "approval_id": new_approval["approval_id"], "decisions": [
                        {"tool_call_id": new_calls[0]["id"], "type": "approve"},
                        {"tool_call_id": new_calls[1]["id"], "type": "reject", "message": "重启后仍拒绝第二项"},
                    ],
                }],
            })
            assert submitted.status_code == 200, submitted.text
        await wait_for_job_done(client, new_job, max_attempts=90)
        proofs = sorted(json.loads(line)["arguments"]["proof"] for line in original.receipts.read_text().splitlines())
        assert proofs == (["approval-4", "approval-5"] if mode == "disable-policy" else ["approval-4"])
        after = read_lease_snapshot(ledger_path)
        active_connections = {record["resource_id"] for record in after["records"] if record["kind"] == "mcp_connection" and record["status"] == "running"}
        assert len(active_connections) == 1 and old_connection not in active_connections
        with RolloutCheckpointSaver(case.mount.workspace_root / ".bkyd/sessions") as saver:
            with saver._storage.storage.read_connection(session, thread) as connection:
                executions = connection.execute("SELECT job_id,execution_id,outcome FROM executions ORDER BY created_at").fetchall()
            assert [(row[0], row[2]) for row in executions] == [(job, "execution_lost"), (new_job, "completed")]
            assert executions[0][1] != executions[1][1]
            items = saver._storage.storage.read_items(session, thread)
            lost_model_call = planned[-1]
            # 尚未派发的原调用只在后续请求中配对，不补造工具执行结果。
            lost_items = [item for item in items if item.projection_identity is not None
                          and item.projection_identity.model_call_id == lost_model_call]
            assert not any(item.semantic_kind == "tool_result" for item in lost_items)
            declared = [item for item in lost_items if item.semantic_kind == "tool_call"]
            ids = [call["id"] for call in calls]
            assert [provider_tool_call_id(item.projection_identity, item.tool_call_id) for item in declared] == ids
            with saver._storage.storage.read_connection(session, thread) as connection:
                terminal, = connection.execute(
                    "SELECT c.commit_id FROM storage_commits c JOIN executions e ON e.turn_id=c.subject_id "
                    "WHERE e.job_id=? AND c.commit_kind='terminal_convergence' "
                    "AND c.status='committed' AND c.outcome='execution_lost'", (job,),
                ).fetchone()
                for item in declared:
                    assert interrupted_tool_receipt(connection, item.item_id, through_commit=terminal - 1) is None
                    assert interrupted_tool_receipt(connection, item.item_id) == {
                        "call_item_id": item.item_id, "terminal_commit_id": str(terminal), "outcome": "not_executed",
                    }
            received = json.loads((replay.artifacts / f"{next_call}.json").read_text())["request"]["messages"]
            assert received[-1] == {"role": "user", "content": "重新发起独立 probe，按当前策略处理。"}
            paired = [message for message in received if message.get("tool_call_id") in ids]
            declaration = next(i for i, entry in enumerate(received)
                               if [call["id"] for call in entry.get("tool_calls", [])] == ids)
            assert paired == received[declaration + 1:declaration + 3] and [message["tool_call_id"] for message in paired] == ids
            assert str(received[declaration + 3:-1]).count("上一次执行异常中止") == 1
            assert all(message["role"] == "tool" and "工具未执行" in message["content"]
                       and "禁止自动重试" in message["content"] for message in paired)
            for identity in [*planned, *new_plan]:
                record = json.loads((replay.artifacts / f"{identity}.json").read_text())
                with saver._storage.storage.read_connection(session, thread) as connection:
                    assembly_id, = connection.execute("SELECT assembly_id FROM context_assemblies WHERE model_call_id=?", (record["identity"]["model_call_id"],)).fetchone()
                assembly = saver.get_context_assembly(session, thread, assembly_id=assembly_id)
                assert assembly.model_call_id == identity
                assert_captured_inputs(assembly, sealed_request_inputs(saver, session, thread, assembly), record["request"])
            assert saver.retire_settled_request_replays(session, thread, now=datetime.now(UTC)) == len(planned) + len(new_plan) - 1
        with RolloutCheckpointSaver(sessions) as cold:
            retained, = read_retained_request_snapshots(cold._storage, session, thread)
            assert retained.model_call_id == new_plan[-1]
            with cold._storage.storage.read_connection(session, thread) as connection:
                for item in declared:
                    assert interrupted_tool_receipt(connection, item.item_id) == {
                        "call_item_id": item.item_id, "terminal_commit_id": str(terminal), "outcome": "not_executed",
                    }


@pytest.mark.parametrize("window", ["before", "received", "confirmed"])
async def test_mcp_invocation_process_exit(
    window, product_case, oauth_endpoint_factory, http_schema_endpoint_factory, approval_plan,
):
    backends = []
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("invocation-exit") as original,
        product_case(secure, original, backend_processes=backends) as (client, replay, case),
    ):
        session = await create_session(client, f"MCP 强退 {window}")
        thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]
        arguments = {"proof": window}
        if window == "received":
            arguments["call_mode"] = "wait"
        call = _tool_call(call_index=1, name="invoke_extension_tool",
                          arguments={"tool_name": "mcp__schema__probe", "arguments": arguments})
        (model, following), _ = approval_plan(replay, session, thread, direct_calls=[call])
        scoped = model + ":tool-call:" + call["id"]
        operation = software_tool_operation_id("mcp_call", session, thread, model, call["id"])
        ledger = case.mount.workspace_root / ".bkyd/resources.sqlite"

        def leases():
            return {(row["lease_id"].split(":")[0], row["operation_id"]): row["status"]
                    for row in read_lease_snapshot(ledger)["leases"] if row["holder_session_id"] == session}

        def receipts():
            if not original.receipts.exists():
                return []
            return [entry["arguments"] for line in original.receipts.read_text().splitlines()
                    if not (entry := json.loads(line)).get("cancelled")]

        with ExitStack() as barriers:
            if window != "received":
                phase = "agent.tool.before_invoke" if window == "before" else "canonical.tool_result.before_commit"
                replay.control.arm(scoped, phase)
                barriers.callback(replay.control.release, scoped, phase)
            accepted = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
                "message": {"content": "只调用一次 probe。"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            job = accepted.raise_for_status().json()["data"]["job_id"]
            if window == "received":
                async with asyncio.timeout(40):
                    while not receipts():
                        await asyncio.sleep(0.05)
            else:
                await asyncio.to_thread(replay.control.acknowledged, scoped, phase, 40)
            expected = [] if window == "before" else [arguments]
            assert receipts() == expected
            before = leases()
            execution, = [key for key in before if key[0] == "mcp-execution"]
            invocation = ("mcp-invocation", operation)
            states = {execution: "active"}
            if window != "before":
                states[invocation] = "active" if window == "received" else "released"
            assert before == states
            if window == "before":
                # 此屏障在扩展信封解析之前。等待原提交窗口写完声明，再模拟派发前强退。
                with RolloutCheckpointSaver(case.mount.workspace_root / ".bkyd/sessions") as saver:
                    async with asyncio.timeout(15):
                        while not any(item.semantic_kind == "tool_call" for item in saver._storage.storage.read_items(session, thread)):
                            await asyncio.sleep(0.05)
            await asyncio.to_thread(terminate_process, backends[0].process, force=True)
        await _restart_backend(case, client, replay, backends, session, thread, job)
        states[execution] = "released"
        if window == "received":
            states[invocation] = "reconcile_required"
        assert leases() == states
        with RolloutCheckpointSaver(case.mount.workspace_root / ".bkyd/sessions") as saver:
            storage = saver._storage.storage
            with storage.read_connection(session, thread) as connection:
                execution_row, = connection.execute("SELECT job_id,outcome FROM executions").fetchall()
                assert tuple(execution_row) == (job, "execution_lost")
            items = storage.read_items(session, thread)
            declared, = [item for item in items if item.semantic_kind == "tool_call"]
            results = [item for item in items if item.semantic_kind == "tool_result"]
            if window == "before":
                assert not results
                with storage.read_connection(session, thread) as connection:
                    assert interrupted_tool_receipt(connection, declared.item_id)["outcome"] == "not_started"
            else:
                result, = results
                assert result.tool_call_id == scoped and result.payload["tool_outcome"] == "unknown"
                assert result.tool_execution.outcome == "outcome_unknown"
            assert len([item for item in items if item.item_id.startswith("item-checkpoint:execution_lost:")]) == 1
        assert receipts() == expected
        assert not (replay.artifacts / f"{following}.json").exists()
