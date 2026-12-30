"""真实 Backend 中断后，插件存活与原执行丢失分别结算。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import cast

import httpx
import psutil
import pytest

from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.mcp.approvals import (
    read_approvals as read_approvals,  # noqa: PLC0414 - 原产品确认入口
)
from tests.support.mcp.plugin_lifecycle import (
    McpPluginCase,
    _catalog,
    _plugin,
    _publish,
)
from tests.support.plugin_package import install_plugin_async
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS
from tests.support.processes.scope import process_is_alive
from tests.support.sealed_request_audit import assert_ordinary_dispatch


@pytest.fixture
def mcp_plugin_tool_restrictions(boundary: str) -> dict[str, list[str]]:
    # 确认策略属于启动配置；关键执行／审批状态仍全部由产品消息入口建立。
    return {"confirmation_required": ["mcp__probe__probe"]} if boundary == "approval" else {}


@pytest.mark.parametrize("boundary", ["approval", "inflight"])
async def test_backend_loss_keeps_plugin_and_never_replays_original_call(
    mcp_plugin_case: McpPluginCase, prepared_mcp_stdio_package: Path, read_approvals, boundary: str,
) -> None:
    case = mcp_plugin_case
    artifacts = case.context.artifacts_dir
    definitions, receipts = artifacts / "definitions.json", artifacts / "receipts.jsonl"
    definitions.write_text('{"probe":{"type":"object"},"second":{"type":"object"}}', encoding="utf-8")
    server = Path.cwd() / "tests/support/mcp/schema_server.py"
    server_args = [str(server), str(definitions), str(receipts)]
    if boundary == "inflight":
        # Server 会因 stdin EOF 自行离开，真正的回归是仍在运行的非交互后代。
        launcher = artifacts / "stdio_server_with_child.py"
        launcher.write_text(
            "import runpy, subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "sys.argv.pop(0)\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n",
            encoding="utf-8",
        )
        server_args.insert(0, str(launcher))
    await install_plugin_async(lambda path, payload: case.client.post(path, json=payload),
        gateway_id=case.gateway_id, path=str(prepared_mcp_stdio_package))
    inventory = await case.client.post("/api/gateway/service-plugins/inventory", json={
        "gateway_id": case.gateway_id,
    })
    inventory.raise_for_status()
    installed = next(package for package in inventory.json()["data"]["packages"]
                     if package["manifest"]["package_id"] == "backyard.mcp-stdio"
                     and package["manifest"]["version"] == case.package_version)
    installation_id = installed["installation_id"]
    await _publish(case, {"plugins": {
        "runtime": {"entries": [{"package_id": "backyard.mcp-stdio", "package_version": case.package_version,
            "plugin_id": "stdio", "enabled": True}]},
        "configuration": {"values": {"backyard.mcp-stdio": {"stdio": {
            "command": sys.executable, "args": server_args, "cwd": str(Path.cwd()),
        }}}},
    }}, f"loss-enable-{boundary}")
    await _publish(case, {"mcp": {"servers": {"probe": {
        "enabled": True, "transport": "plugin", "service": {
            "gateway_id": case.gateway_id, "workspace_id": case.workspace_id,
            "package_id": "backyard.mcp-stdio", "package_version": case.package_version,
            "plugin_id": "stdio", "service_id": "mcp",
        },
    }}}}, f"loss-connect-{boundary}")
    original_plugin = await _plugin(case, state="ready")
    before_catalog = await _catalog(case)
    session = await create_session(case.client, f"插件执行中断 {boundary}")
    thread = (await case.client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]

    def plan(phase: str, *, complete: bool) -> tuple[list[str], str]:
        call_id = f"loss-{boundary}-{phase}"
        calls = [{"id": f"{call_id}-discover", "type": "function", "function": {
            "name": "search_tools", "arguments": json.dumps({"tool_ids": ["mcp__probe__probe"]}),
        }}, {"id": call_id, "type": "function", "function": {
            "name": "invoke_extension_tool", "arguments": json.dumps({"tool_name": "mcp__probe__probe",
                "arguments": {"proof": phase, **({"call_mode": "wait"} if phase == "lost" and boundary == "inflight" else {})}}),
        }}]
        deltas: list[dict[str, object]] = [{"tool_calls": [call]} for call in calls]
        if complete:
            deltas.append({"content": "独立新执行已完成。"})
        interactions = [cast(dict[str, list[dict[str, object]]], build_cassette(
            asset_id=f"{call_id}-{index}", model="mcp-plugin-model",
            url="https://provider.invalid/v1/chat/completions",
            frames=chat_completion_frames(response_id=f"chatcmpl-{call_id}-{index}", model="mcp-plugin-model",
                deltas=({"role": "assistant", **delta},),
                finish_reason="tool_calls" if "tool_calls" in delta else "stop"),
        ).raw)["interactions"][0] for index, delta in enumerate(deltas)]
        return case.replay.control.plan_model_calls(session, thread, interactions), call_id

    async def send(phase: str) -> str:
        response = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": f"发现并调用 probe，验证 {phase}。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }), headers={"X-Request-ID": f"loss-{boundary}-{phase}"})
        response.raise_for_status()
        assert response.json()["request_id"] == response.headers["X-Request-ID"] == f"loss-{boundary}-{phase}"
        return response.json()["data"]["job_id"]

    lost_calls, lost_call = plan("lost", complete=False)
    lost_job = await send("lost")
    approval = None
    if boundary == "approval":
        approval, = await read_approvals(case.client, lost_job)
        assert [action["tool_call_id"] for action in approval["actions"]] == [lost_call]
        assert not receipts.exists()
    else:
        async with asyncio.timeout(30):
            while not receipts.exists():
                await asyncio.sleep(0.05)
        assert json.loads(receipts.read_text().splitlines()[0])["arguments"] == {"proof": "lost", "call_mode": "wait"}
        assert (await case.client.get(f"/api/v1/jobs/{lost_job}/approvals")).json()["data"] == []

    targets = (await case.client.get("/api/gateway/workspaces")).json()["data"]["items"]
    target = next(item for item in targets if item["workspace_id"] == case.workspace_id)
    # 只用已有本机诊断取得本测试 Backend 的实际 PID；业务始终经过 Gateway。
    async with httpx.AsyncClient(headers=LOCAL_TOKEN_HEADERS, trust_env=False, timeout=5) as diagnostic:
        runtime = (await diagnostic.get(target["services"]["workspace_api"]["local_url"].rstrip("/")
            + "/api/v1/internal/runtime-logging")).raise_for_status().json()["data"]
    backend = psutil.Process(runtime["pid"])
    assert backend.pid != original_plugin["instance"]["process_id"]
    backend.kill()
    async with asyncio.timeout(10):
        while process_is_alive(backend):
            await asyncio.sleep(0.05)
    assert (await _plugin(case, state="ready"))["instance"] == original_plugin["instance"]
    restarted = await case.client.post(f"/api/gateway/workspaces/{case.workspace_id}/runtime/start", timeout=120)
    restarted.raise_for_status()
    assert (await _plugin(case, state="ready"))["instance"] == original_plugin["instance"]
    after_catalog = await _catalog(case)
    assert after_catalog["connection_ref"] != before_catalog["connection_ref"]
    assert after_catalog["tools"] == before_catalog["tools"]
    # 冷恢复的权威终态在 rollout executions 账本中核验。这个故障窗口不会
    # 为所有恢复路径都生成 session_interrupted Trace 事件。
    assert (await case.client.get("/api/v1/jobs/tool-approvals", params={"session_id": session, "thread_id": thread})).json()["data"] == []
    if approval is not None:
        late = await case.client.post(f"/api/v1/jobs/{lost_job}/approvals", json={
            "command_id": "lost-plugin-handle", "checkpoint_id": approval["checkpoint_id"], "responses": [{
                "approval_id": approval["approval_id"], "decisions": [{"tool_call_id": lost_call, "type": "approve"}],
            }],
        })
        assert late.status_code == 404 and lost_job in late.text, late.text
        assert not receipts.exists()

    new_calls, new_call = plan("new", complete=True)
    new_job = await send("new")
    assert new_job != lost_job
    if approval is not None:
        current, = await read_approvals(case.client, new_job)
        assert current["approval_id"] != approval["approval_id"]
        response = await case.client.post(f"/api/v1/jobs/{new_job}/approvals", json={
            "command_id": "new-plugin-execution", "checkpoint_id": current["checkpoint_id"], "responses": [{
                "approval_id": current["approval_id"], "decisions": [{"tool_call_id": new_call, "type": "approve"}],
            }],
        })
        response.raise_for_status()
    await wait_for_job_done(case.client, new_job, max_attempts=60)
    plugin_crash: dict[str, object] | None = None
    resumed_calls: list[str] = []
    resumed_job: str | None = None
    if boundary == "inflight":
        process = psutil.Process(original_plugin["instance"]["process_id"])
        children = process.children(recursive=True)
        sleeper, = [child for child in children if "import time; time.sleep(90)" in child.cmdline()]
        assert process_is_alive(sleeper)
        process.kill()
        failed = await _plugin(case, state="failed")
        assert failed["binding"]["enabled"] is True
        assert failed["instance"] == original_plugin["instance"]
        old_route = (f"/api/gateway/service-plugins/backyard.mcp-stdio/stdio/instances/"
            f"{original_plugin['instance']['instance_id']}/services/mcp/?package_version={case.package_version}"
            f"&workspace_id={case.workspace_id}")
        rejected = await case.client.post(old_route, json={"jsonrpc": "2.0", "id": "old-instance", "method": "tools/list"})
        assert rejected.status_code == 409, rejected.text
        assert (await _plugin(case, state="failed"))["instance"] == original_plugin["instance"], "状态或业务访问不能重启插件"
        restarted_plugin = await case.client.post("/api/gateway/service-plugins/restart", json={
            "gateway_id": case.gateway_id, "workspace_id": case.workspace_id,
            "package_id": "backyard.mcp-stdio", "package_version": case.package_version, "plugin_id": "stdio",
            "revision": failed["revision"],
            "expected_attempt_id": failed["attempt_id"],
            "operation_id": f"mcp-loss-restart-{boundary}",
        })
        restarted_plugin.raise_for_status()
        replacement = restarted_plugin.json()["data"]
        assert replacement["state"] == "ready" and replacement["instance"]["instance_id"] != original_plugin["instance"]["instance_id"]
        async with asyncio.timeout(10):
            while any(process_is_alive(owned) for owned in [process, *children]):
                await asyncio.sleep(0.05)
        assert (await case.client.post(old_route, json={"jsonrpc": "2.0", "id": "old-instance", "method": "tools/list"})).status_code == 409
        reconnect = await case.client.post("/api/v1/mcp/connection-operations", json={
            "operation_id": "loss-explicit-plugin-reconnect", "server_id": "probe", "action": "connect",
        })
        reconnect.raise_for_status()
        async with asyncio.timeout(15):
            while True:
                operation_response = await case.client.get("/api/v1/mcp/connection-operations/loss-explicit-plugin-reconnect",
                    params={"wait_timeout_ms": 1000})
                operation_response.raise_for_status()
                operation = operation_response.json()["data"]
                if operation["status"] == "succeeded":
                    break
                assert operation["status"] in {"pending", "verifying"}, operation
        replacement_catalog = await _catalog(case)
        assert replacement_catalog["connection_ref"] != after_catalog["connection_ref"]
        assert replacement_catalog["tools"] == after_catalog["tools"]
        resumed_calls, _ = plan("after-plugin-crash", complete=True)
        resumed_job = await send("after-plugin-crash")
        await wait_for_job_done(case.client, resumed_job, max_attempts=60)
        plugin_crash = {"failed": failed, "replacement": replacement, "catalog": replacement_catalog,
            "old_route_status": rejected.status_code, "old_children": [owned.pid for owned in children],
            "stubborn_child": sleeper.pid,
            "new_job": resumed_job}
    actual = [json.loads(line) for line in receipts.read_text().splitlines()]
    assert [row["arguments"] for row in actual if not row.get("cancelled")] == ([
        {"proof": "lost", "call_mode": "wait"},
    ] if boundary == "inflight" else []) + [{"proof": "new"}] + ([{"proof": "after-plugin-crash"}] if resumed_job else [])
    with RolloutCheckpointSaver(case.workspace_root / ".bkyd/sessions") as cold:
        with cold._storage.storage.read_connection(session, thread) as connection:
            executions = connection.execute("SELECT job_id,outcome FROM executions ORDER BY created_at").fetchall()
        assert executions == [(lost_job, "execution_lost"), (new_job, "completed")] + ([(resumed_job, "completed")] if resumed_job else [])
        # 强退后保留原调用，不补写虚构的结果。下一轮仅在请求投影时补齐配对。
        interrupted, = [item for item in cold._storage.storage.read_items(session, thread)
            if item.semantic_kind in {"tool_call", "tool_result"} and item.tool_call_id is not None
            and provider_tool_call_id(item.projection_identity, item.tool_call_id) == lost_call]
        assert interrupted.semantic_kind == "tool_call" and interrupted.projection_identity is not None
        assert interrupted.projection_identity.model_call_id == lost_calls[-1]
        expected = ("重启前仍在等待审批，工具未执行。旧决定已失效，禁止自动重试。" if boundary == "approval"
                    else "结果未知，可能已执行，先核实，禁止自动重试。")
        for call_id in [*lost_calls, *new_calls, *resumed_calls]:
            record = json.loads((case.replay.artifacts / f"{call_id}.json").read_text())
            with cold._storage.storage.read_connection(session, thread) as connection:
                assembly_id, = connection.execute("SELECT assembly_id FROM context_assemblies WHERE model_call_id=?",
                    (record["identity"]["model_call_id"],)).fetchone()
            assembly = cold.get_context_assembly(session, thread, assembly_id=assembly_id)
            assert_ordinary_dispatch(cold, assembly, record["request"])
            if call_id not in lost_calls:
                messages = record["request"]["messages"]
                index, = [i for i, message in enumerate(messages) if message.get("tool_call_id") == lost_call]
                assert index > 0 and messages[index - 1]["tool_calls"][0]["id"] == lost_call
                receipt = messages[index]
                assert receipt["role"] == "tool" and receipt["tool_call_id"] == lost_call
                result = json.loads(receipt["content"])
                assert result["status"] == "error"
                assert result["error"]["code"] == (
                    "aborted_before_dispatch" if boundary == "approval" else "tool_outcome_unknown"
                )
                assert result["error"]["message"] == expected
    await _publish(case, {"mcp": {"servers": {}}, "plugins": {"runtime": {"entries": []}}}, "loss-unbind")
    async with asyncio.timeout(20):
        while True:
            inventory_state = await case.client.post("/api/gateway/service-plugins/status", json={
                "gateway_id": case.gateway_id,
            })
            inventory_state.raise_for_status()
            plugin_status = inventory_state.json()["data"]
            configured = any(
                binding["package_id"] == "backyard.mcp-stdio" and binding["workspace_id"] == case.workspace_id
                for binding in plugin_status["configured_bindings"]
            )
            running = any(
                plugin["binding"]["package_id"] == "backyard.mcp-stdio"
                and plugin["binding"].get("workspace_id") == case.workspace_id
                and plugin.get("instance") is not None
                for plugin in plugin_status["plugins"]
            )
            if not configured and not running:
                break
            await asyncio.sleep(0.1)
    response = await case.client.post("/api/gateway/service-plugins/uninstall", json={
        "gateway_id": case.gateway_id, "package_id": "backyard.mcp-stdio", "package_version": case.package_version,
        "operation_id": f"mcp-loss-uninstall-{boundary}", "installation_id": installation_id,
    })
    assert response.is_success, response.text
    assert receipts.is_file(), "物理卸载不能删除业务收据"
    (artifacts / "execution-loss.json").write_text(json.dumps({"boundary": boundary,
        "plugin": original_plugin, "catalog_before": before_catalog, "catalog_after": after_catalog,
        "backend_pid": backend.pid, "lost_job": lost_job, "new_job": new_job,
        "receipts": actual, "plugin_crash": plugin_crash, "uninstall": response.json(),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
