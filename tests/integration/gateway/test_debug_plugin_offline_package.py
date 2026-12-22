"""验证开发工具离线包中的 Node SDK 经 Gateway 完成真实 Debug 生命周期。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import commentjson
import httpx
import psutil
import pytest
from websockets.asyncio.client import connect as connect_async
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import ClientConnection, connect

from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import create_session
from tests.support.communication.cases import FederatedCommunicationCase
from tests.support.communication.cases import (
    communication_triad as communication_triad,  # noqa: PLC0414 — 复用真实 Gateway 和 SSH
)
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)


def _data(response: httpx.Response) -> Any:
    response.raise_for_status()
    return response.json()["data"]


def _dap_until(connection: ClientConnection, *, response_to: int | None = None, event: str = "",
               events: set[str] | None = None) -> dict:
    deadline = time.monotonic() + 15
    while (remaining := deadline - time.monotonic()) > 0:
        frame = json.loads(connection.recv(timeout=remaining))
        if events is not None and frame.get("type") == "event":
            events.add(frame["event"])
        if response_to is not None and frame.get("request_seq") == response_to:
            assert frame["success"], frame
            return frame
        if event and frame.get("event") == event:
            return frame
    pytest.fail(f"DAP 未交付 response_to={response_to} event={event}")


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_triad", [{"browser_plugin_nodes": ("c",)}], indirect=True)
async def test_federated_dap_keeps_selected_route_and_lets_workspace_bind_run(
    communication_triad: FederatedCommunicationCase, prepared_developer_tools_package: Path,
) -> None:
    entry, target = (communication_triad.nodes[key] for key in ("a", "c"))
    await enable_developer_tools_plugins(
        target.client, gateway_id=target.gateway_id, workspace_id=target.workspace_id,
        plugin_ids=("debugging",), package_version=prepared_developer_tools_package.name,
    )
    script = "dap-owner-test.mjs"
    (target.workspace / script).write_text("setInterval(() => {}, 1000);\n", encoding="utf-8")
    session_id = await create_session(target.client, "远端 Thread 调试")
    thread_id = _data(await target.client.get(f"/api/v1/sessions/{session_id}/main-thread"))["thread_id"]
    thread_owner = {"session_id": session_id, "thread_id": thread_id}
    thread = _data(await target.client.post("/api/v1/debug/node/start", json={
        **thread_owner, "path": script, "working_directory": ".", "breakpoints": [{"path": script, "line": 1}],
    }))
    config = _data(await target.client.post("/api/v1/debug/node/workspace/configurations", json={
        "name": "远端 Workspace 调试", "script_path": script, "working_directory": ".",
        "breakpoints": [{"path": script, "line": 1}],
    }))
    workspace_owner = {"configuration_id": config["configuration_id"]}
    workspace = _data(await target.client.post(
        f"/api/v1/debug/node/workspace/configurations/{config['configuration_id']}/start",
        params={"expected_revision": config["revision"]},
    ))
    connection_id = "rgw_c3_c"
    origin = entry.client.base_url.copy_with(scheme="ws")
    request_headers = {**LOCAL_TOKEN_HEADERS, "X-Request-ID": "req_remote_dap_owner"}

    def attach(run_id: str, owner: dict[str, str], connection: str = connection_id):
        params = urlencode({
            "gateway_id": target.gateway_id, "workspace_id": target.workspace_id,
            "gateway_connection_id": connection, **owner,
        })
        url = origin.join(f"/api/v1/debug/node/runs/{run_id}/dap?{params}")
        return connect_async(str(url), additional_headers=request_headers, proxy=None, open_timeout=10, close_timeout=3)

    for run, owner in ((thread, thread_owner), (workspace, workspace_owner)):
        try:
            async with attach(run["run_id"], owner) as socket:
                await socket.send(json.dumps({"type": "request", "seq": 1, "command": "initialize"}))
                response = json.loads(await asyncio.wait_for(socket.recv(), 5))
                assert response["success"] and response["command"] == "initialize"
        except InvalidStatus as error:
            error.add_note(f"DAP 握手拒绝正文: {bytes(error.response.body).decode('utf-8')}")
            raise
    with pytest.raises(InvalidStatus) as denied:
        async with attach(thread["run_id"], {**thread_owner, **workspace_owner}):
            pytest.fail("Workspace 同时接受了两种归属")
    assert denied.value.response.status_code == 403
    assert json.loads(denied.value.response.body) == {
        "detail": "debug owner identity incomplete", "request_id": request_headers["X-Request-ID"],
    }
    with pytest.raises(InvalidStatus) as wrong_route:
        async with attach(thread["run_id"], thread_owner, connection="rgw_c3_b"):
            pytest.fail("入口接受了未关联该工作区的连接")
    assert wrong_route.value.response.status_code == 409

    assert target.gateway_home is not None
    policy_file = target.gateway_home / "config/gateway.jsonc"
    original = policy_file.read_text(encoding="utf-8")
    denied_policy = commentjson.loads(original)
    target_settings = denied_policy.setdefault("settings", {}).setdefault("gateway", {})
    target_settings.setdefault("permissions", {}).setdefault("federation", {})["rules"] = [
        {"capability": "read", "effect": "deny", "origin_gateway_id": entry.gateway_id},
    ]

    async def apply_policy(document: str) -> None:
        url = "/api/gateway/config/reload-status"
        before = _data(await target.client.get(url))["active_revision"]
        policy_file.write_text(document, encoding="utf-8")
        async with asyncio.timeout(15):
            while True:
                state = _data(await target.client.get(url))
                assert state["last_error"] is None, state
                if state["active_revision"] != before:
                    return
                await asyncio.sleep(0.1)

    await apply_policy(json.dumps(denied_policy))
    try:
        with pytest.raises(InvalidStatus) as forbidden:
            async with attach(thread["run_id"], thread_owner):
                pytest.fail("目标 Gateway 接受了已撤权连接的调试请求")
        assert forbidden.value.response.status_code == 403
        assert json.loads(forbidden.value.response.body)["detail"] == "目标 Gateway 未授权 read"
    finally:
        await apply_policy(original)

    async with attach(thread["run_id"], thread_owner) as socket:
        reconnected = await entry.client.post(f"/api/gateway/remote-gateways/{connection_id}/reconnect")
        assert reconnected.status_code == 200, reconnected.text
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(socket.recv(), 10)
    still_running = _data(await target.client.get("/api/v1/debug/node", params=thread_owner))
    assert still_running["run_id"] == thread["run_id"] and still_running["status"] == "paused"


def test_debug_plugin_runs_from_prepared_offline_package(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    unused_tcp_port: int,
    prepared_developer_tools_package: Path,
) -> None:
    project_root = Path.cwd().resolve()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    template = project_root / "tests/fixtures/workspaces/default_test_workspace"
    gateway_workspace = prepare_test_workspace(
        workspace_root=context.workspace_root / "gateway-default",
        template_root=template,
        template_items=(),
    )
    workspace = prepare_test_workspace(
        workspace_root=context.workspace_root / "debug-workspace",
        template_root=template,
        template_items=(),
    )
    for root in (gateway_workspace, workspace):
        install_test_workspace_config(
            workspace_root=root,
            config_path=project_root / "configs/tests/workspace/default.jsonc",
            schema_path=project_root / "configs/workspace_schema.jsonc",
        )
        config_path = root / ".bkyd/workspace.jsonc"
        config = commentjson.loads(config_path.read_text(encoding="utf-8"))
        config["settings"]["workspace"].setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})[
            "url"
        ] = f"http://127.0.0.1:{unused_tcp_port}"
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    backyard_home = context.backyard_home_for_node(request.node.nodeid)
    seed_developer_tools_package(prepared_developer_tools_package, backyard_home)
    gateway = start_gateway_process(
        workspace_root=Path(integration_workspace_root_path),
        default_backend_url=None,
        port=unused_tcp_port,
        backyard_home=backyard_home,
        artifacts_dir=context.artifacts_dir,
    )
    evidence: list[dict[str, object]] = []
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=45,
            trust_env=False,
        ) as client:
            gateway_id = _data(client.get("/api/gateway/health"))["gateway_id"]
            managed = _data(client.post("/api/gateway/managed-workspaces", json={
                "root_path": str(workspace),
                "name": "离线 SDK Debug 验收",
                "create_directory": False,
            }, timeout=75))
            workspace_id = next(
                item["workspace_id"] for item in managed["items"]
                if item["gateway_id"] == gateway_id and item["name"] == "离线 SDK Debug 验收"
            )
            headers = {"X-Backyard-Workspace-Id": workspace_id}
            source_path = f"/api/v1/workspaces/{workspace_id}/config/sources/workspace_root_mutable_override"
            document = _data(client.get(source_path, headers=headers))
            config = commentjson.loads(document["jsonc"])
            config["settings"]["workspace"].setdefault("plugins", {})["runtime"] = {"entries": [{
                "package_id": "backyard.developer-tools",
                "package_version": prepared_developer_tools_package.name,
                "plugin_id": "debugging",
                "enabled": True,
            }]}
            edited = _data(client.put(source_path, headers=headers, json={
                "gateway_id": gateway_id,
                "workspace_id": workspace_id,
                "source_key": "workspace_root_mutable_override",
                "jsonc": json.dumps(config, ensure_ascii=False),
                "base_file_digest": document["file_digest"],
                "base_layer_revision": document["layer_revision"],
                "base_layer_digest": document["layer_digest"],
                "expected_active_revision": document["active_revision"],
                "expected_active_digest": document["active_digest"],
                "idempotency_key": "offline-debug-sdk-bind",
            }))
            assert edited["edit"]["state"] == "active"

            deadline = time.monotonic() + 30
            plugin: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                status = _data(client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id}))
                plugin = next((item for item in status["plugins"]
                    if item["binding"].get("workspace_id") == workspace_id
                    and item["binding"]["plugin_id"] == "debugging"), None)
                if plugin is not None and plugin["state"] in {"ready", "failed"}:
                    break
                time.sleep(0.1)
            assert plugin is not None and plugin["state"] == "ready", plugin

            script = workspace / "offline-debug.mjs"
            script.write_text(
                "const state = { counter: 1 };\n"
                "state.counter += 2;\n"
                "state.counter += 3;\n"
                "console.log('offline-debug-result', state.counter);\n"
                "console.log('offline-debug-large ' + 'x'.repeat(1_100_000));\n"
                "let sent = 0;\n"
                "const flood = ('offline-dap-flood ' + '中'.repeat(1200) + '\\n').repeat(8);\n"
                "const timer = setInterval(() => {\n"
                "  if (process.stdout.writableNeedDrain) return;\n"
                "  if (++sent <= 450) process.stdout.write(flood);\n"
                "  if (sent === 450) { clearInterval(timer); process.stdout.write('offline-dap-flood-complete\\n'); }\n"
                "}, 10);\n"
                "setInterval(() => {}, 1000);\n",
                encoding="utf-8",
            )
            owner = _data(client.post("/api/v1/sessions", headers=headers, json={
                "title": "离线 SDK Debug 验收",
            }))
            owner = {"session_id": owner["session_id"], "thread_id": owner["thread_id"]}
            run = _data(client.post("/api/v1/debug/node/start", headers=headers, json={
                **owner, "path": "offline-debug.mjs", "working_directory": ".",
                "breakpoints": [{"path": "offline-debug.mjs", "line": 2}],
            }))
            assert run["status"] == "paused" and run["call_stack"][0]["line"] == 2, run
            assert run["debugger_binding"]["instance_id"] == plugin["instance"]["instance_id"]
            assert Path(psutil.Process(run["pid"]).exe()).resolve() == Path(
                psutil.Process(plugin["instance"]["process_id"]).exe()
            ).resolve()

            evaluated = _data(client.post("/api/v1/debug/node/action", headers=headers, json={
                **owner,
                "action": "evaluate",
                "params": {"expression": "state.counter += 10"},
            }))
            assert evaluated["last_evaluation"]["value"] == "11"
            stepped = _data(client.post("/api/v1/debug/node/action", headers=headers, json={
                **owner,
                "action": "step_over",
            }))
            assert stepped["call_stack"][0]["line"] == 3
            dap_url = f"ws://127.0.0.1:{gateway.port}/api/v1/debug/node/runs/{run['run_id']}/dap?" + urlencode({
                **owner, "workspace_id": workspace_id, "gateway_id": gateway_id,
            })
            socket_headers = {**LOCAL_TOKEN_HEADERS, **headers}
            with (connect(dap_url, additional_headers=socket_headers, compression=None,
                          open_timeout=10, close_timeout=3) as normal,
                  connect(dap_url, additional_headers=socket_headers, compression=None,
                          max_queue=1, open_timeout=10, close_timeout=3) as slow):
                pauses = []
                for connection in (normal, slow):
                    for sequence, command in enumerate(("initialize", "attach", "configurationDone"), start=1):
                        connection.send(json.dumps({"type": "request", "seq": sequence, "command": command}))
                        _dap_until(connection, response_to=sequence)
                    pauses.append(_dap_until(connection, event="stopped")["body"]["backyardPauseGeneration"])
                assert pauses[0] == pauses[1]
                normal.send(json.dumps({"type": "request", "seq": 4, "command": "continue",
                                        "arguments": {"threadId": 1, "backyardPauseGeneration": pauses[0]}}))
                deadline = time.monotonic() + 20
                normal_lines = 0
                continued = complete = saw_result = saw_truncation = False
                while (remaining := deadline - time.monotonic()) > 0:
                    frame = json.loads(normal.recv(timeout=remaining))
                    if frame.get("request_seq") == 4:
                        assert frame["success"] and frame["body"]["allThreadsContinued"], frame
                        continued = True
                    if frame.get("event") == "output":
                        line = frame["body"]["output"].strip()
                    else:
                        line = ""
                    saw_result |= line == "offline-debug-result 16"
                    if line.startswith("offline-debug-large "):
                        assert len(line.encode()) <= 4200 and "输出截断" in line
                        saw_truncation = True
                    normal_lines += line.startswith("offline-dap-flood ")
                    complete |= line == "offline-dap-flood-complete"
                    if continued and complete:
                        break
                assert continued and complete and saw_result and saw_truncation and normal_lines >= 500, (
                    continued, complete, saw_result, saw_truncation, normal_lines)
                observed = _data(client.get("/api/v1/debug/node", headers=headers, params=owner))
                assert observed["status"] == "running" and len(observed["output"]) <= 100
                normal.send(json.dumps({"type": "request", "seq": 5, "command": "terminate", "arguments": {}}))
                normal_events: set[str] = set()
                _dap_until(normal, response_to=5, events=normal_events)
                if "terminated" not in normal_events:
                    _dap_until(normal, event="terminated")
                slow_gap = False
                slow_terminal = None
                slow_lines = 0
                deadline = time.monotonic() + 30
                while (remaining := deadline - time.monotonic()) > 0:
                    try:
                        frame = json.loads(slow.recv(timeout=remaining))
                    except ConnectionClosed as error:
                        slow_terminal = error.rcvd.code if error.rcvd else "closed"
                        break
                    except TimeoutError:
                        pytest.fail(f"慢 DAP 排空超时: slow={slow_lines}, normal={normal_lines}, gap={slow_gap}")
                    line = frame.get("body", {}).get("output", "").strip()
                    slow_gap |= line.startswith("[调试输出缺口")
                    slow_lines += line.startswith("offline-dap-flood ")
                    if frame.get("event") == "terminated":
                        slow_terminal = "terminated"
                        break
                assert slow_terminal is not None
                assert slow_gap or slow_terminal != "terminated", (slow_lines, normal_lines)
                assert slow_lines < normal_lines, (slow_lines, normal_lines)
            stopped = _data(client.get("/api/v1/debug/node", headers=headers, params=owner))
            assert stopped["status"] == "exited" and not psutil.pid_exists(run["pid"]), stopped
            evidence.append({"gateway_id": gateway_id, "workspace_id": workspace_id,
                "instance_id": plugin["instance"]["instance_id"], "debug_run_id": run["run_id"],
                "debug_pid": run["pid"], "output_tail_lines": len(observed["output"]),
                "normal_dap_lines": normal_lines, "slow_dap_lines": slow_lines,
                "slow_dap_gap": slow_gap, "slow_dap_terminal": slow_terminal})
    finally:
        (context.artifacts_dir / "offline-debug-lifecycle.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        close_gateway_process(gateway)
