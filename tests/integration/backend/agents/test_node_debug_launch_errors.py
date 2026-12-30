"""真实 Gateway 临时启动失败、持久动作冷读与原请求重试。"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import commentjson
import httpx
import psutil
import pytest
from websockets.asyncio.client import connect

from app.core.filesystem import native_io_path
from app.core.path_utils import get_session_path_resolver
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)
from tests.harness.python.developer_tools_process import (
    start_developer_tools_plugin,
    stop_developer_tools_plugin,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
    wait_for_developer_tools_plugins,
)
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


async def _set_node_executable(
    client: httpx.AsyncClient, *, gateway_id: str, workspace_id: str, executable: str,
) -> None:
    headers = {"X-Backyard-Workspace-Id": workspace_id}
    path = f"/api/v1/workspaces/{workspace_id}/config/sources/workspace_root_mutable_override"
    response = await client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    document = response.json()["data"]
    source = commentjson.loads(document["jsonc"])
    source["settings"]["workspace"].setdefault("runtime", {}).setdefault("debug", {}).setdefault("node", {})[
        "executable"
    ] = executable
    saved = await client.put(path, headers=headers, json={
        "gateway_id": gateway_id, "workspace_id": workspace_id,
        "source_key": "workspace_root_mutable_override",
        "jsonc": json.dumps(source, ensure_ascii=False, indent=2),
        "base_file_digest": document["file_digest"],
        "base_layer_revision": document["layer_revision"],
        "base_layer_digest": document["layer_digest"],
        "expected_active_revision": document["active_revision"],
        "expected_active_digest": document["active_digest"],
        "idempotency_key": f"node-executable-{uuid4().hex}",
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["edit"]["state"] == "pending_restart", saved.text


@pytest.mark.asyncio
async def test_missing_node_executable_preserves_safe_history_and_retries_after_restart(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    prepared_developer_tools_package: Path,
) -> None:
    ports = integration_ports_for_file(Path(request.node.fspath))
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    gateway_root = Path(integration_workspace_root_path)
    root = prepare_default_test_workspace(
        workspace_root=gateway_root.parent / "runtime/managed-workspace",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        fresh_identity=True,
    )
    config_path = install_test_workspace_config(
        workspace_root=root,
        config_path=Path(integration_workspace_config_path),
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    source = commentjson.loads(config_path.read_text(encoding="utf-8"))
    backyard_home = gateway_root.resolve().parent / "backyard-home"
    missing = context.runtime_root_for_node(request.node.nodeid) / "missing-node"
    assert not missing.exists()
    (root / "entry.mjs").write_text("setInterval(() => {}, 1000);\n")
    workspace_settings = source["settings"]["workspace"]
    workspace_settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})[
        "url"
    ] = f"http://127.0.0.1:{ports.port(1)}"
    workspace_settings.setdefault("runtime", {}).setdefault("debug", {}).setdefault("node", {})[
        "executable"
    ] = str(missing)
    # 本场景不调用模型；显式提供配置依赖，避免借用宿主凭据。
    workspace_settings["llm"]["providers"] = {"primary": {
        "config_ref": "#/profiles/provider.primary",
        "models": {"default": {"model": "unused-debug-model", "config_ref": "context:provider/primary"}},
    }}
    source["profiles"]["provider.primary"]["settings"]["model_options"] = {
        "endpoint": "http://127.0.0.1:1/v1",
        "api_key": "",
        "custom_llm_provider": "openai",
        "api_mode": {
            "protocol": "chat_completions",
            "model_info": {"supports_function_calling": True, "supports_reasoning": False},
            "supports_reasoning": {"reasoning_content": False},
        },
    }
    workspace_settings["llm"]["model_plans"] = {"default": {
        "name": "默认方案", "primary": {"provider_id": "primary", "model_id": "default"}, "fallbacks": [],
    }}
    source["$schema"] = "./workspace_schema.jsonc"
    dummy_config = json.dumps(source, ensure_ascii=False, indent=2) + "\n"
    config_path.write_text(dummy_config, encoding="utf-8")
    Path(integration_workspace_config_path).write_text(dummy_config, encoding="utf-8")
    reset_gateway_persistent_state(workspace_root=gateway_root)
    home_config = backyard_home / "config"
    home_config.mkdir(parents=True, exist_ok=True)
    shutil.copy2(config_path, home_config / "workspace.jsonc")
    shutil.copy2(
        Path.cwd() / "configs/workspace_schema.jsonc",
        home_config / "workspace_schema.jsonc",
    )
    seed_developer_tools_package(prepared_developer_tools_package, backyard_home)
    evidence = {}
    gateway = start_gateway_process(
        workspace_root=gateway_root, default_backend_url=None, port=ports.port(1),
        backyard_home=backyard_home, artifacts_dir=context.artifacts_dir,
        extra_env={"LITELLM_LOCAL_MODEL_COST_MAP": "true"},
    )
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS, timeout=30,
        ) as client:
            health = await client.get("/api/gateway/health")
            assert health.status_code == 200, health.text
            gateway_id = health.json()["data"]["gateway_id"]
            registered = await client.post("/api/gateway/managed-workspaces", json={
                "root_path": str(root), "name": "Node debug launch errors", "create_directory": False,
            }, timeout=90)
            assert registered.status_code == 200, registered.text
            item = next(
                item for item in registered.json()["data"]["items"]
                if item["gateway_id"] == gateway_id and item["name"] == "Node debug launch errors"
            )
            workspace_id = item["workspace_id"]
            enabled = await enable_developer_tools_plugins(
                client, gateway_id=gateway_id, workspace_id=workspace_id,
                package_version=prepared_developer_tools_package.name, plugin_ids=("debugging",),
            )
            assert enabled["debugging"]["state"] == "sleeping"
            client.headers.update({
                "X-Backyard-Target-Gateway-Id": gateway_id,
                "X-Backyard-Gateway-Id": gateway_id,
                "X-Backyard-Workspace-Id": workspace_id,
            })
            contributions = await client.post(
                "/api/v1/debug/node/debugger-contributions",
                params={"workspace_id": workspace_id},
            )
            assert contributions.status_code == 200, contributions.text
            debuggers = [item for item in contributions.json()["data"]["debuggers"] if item["type"] == "node"]
            assert len(debuggers) == 1, debuggers
            slots = await wait_for_developer_tools_plugins(
                client, gateway_id=gateway_id, workspace_id=workspace_id,
                package_version=prepared_developer_tools_package.name, plugin_ids=("debugging",),
            )
            assert slots["debugging"]["instance"]["instance_id"] == debuggers[0]["instance_id"]
            created = await client.post("/api/v1/sessions", json={"title": "调试启动错误"})
            assert created.status_code == 200, created.text
            session_id = created.json()["data"]["session_id"]
            main = await client.get(f"/api/v1/sessions/{session_id}/main-thread")
            assert main.status_code == 200, main.text
            owner = {"session_id": session_id, "thread_id": main.json()["data"]["thread_id"]}
            payload = {**owner, "path": "entry.mjs"}
            failed = await client.post("/api/v1/debug/node/start", json=payload)
            assert failed.status_code == 409, failed.text
            assert failed.json()["request_id"] == failed.headers["X-Request-ID"]
            assert "ENOENT" in failed.text and str(missing) in failed.text
            evidence["failed"] = failed.json()
            state_response = await client.get("/api/v1/debug/node", params=owner)
            assert state_response.status_code == 200, state_response.text
            state = state_response.json()["data"]
            assert state["status"] == "failed" and state["pid"] is None
            failures = [action for action in state["actions"] if action["action"] == "start_failed"]
            assert len(failures) == 1 and failures[0]["result"] == "error"
            assert failures[0]["message"] == failed.json()["detail"] == state["error_message"]
            resolver = get_session_path_resolver(root / ".bkyd/sessions")
            store = NodeDebugSessionStore(resolver)
            manifest = store.read_manifest(session_id, owner["thread_id"])
            assert manifest is not None
            assert [action.model_dump(mode="json") for action in manifest.actions if action.action == "start_failed"] == failures
            claim = store.read_launch_claim(session_id, owner["thread_id"])
            assert claim is not None and claim.phase == "settled" and claim.pid is None
            evidence["live"] = state_response.json()
            evidence["manifest"] = manifest.model_dump(mode="json")
            manifest_path = resolver.resolve_thread_node(session_id, owner["thread_id"]) / "debug/node/manifest.json"
            shutil.copyfile(native_io_path(manifest_path), context.artifacts_dir / "failed-manifest.json")
            executable = shutil.which("node")
            assert executable is not None
            await _set_node_executable(
                client, gateway_id=gateway_id, workspace_id=workspace_id, executable=executable,
            )
            workspaces = await client.get("/api/gateway/workspaces")
            assert workspaces.status_code == 200, workspaces.text
            target = next(
                item for item in workspaces.json()["data"]["items"]
                if item["gateway_id"] == gateway_id and item["workspace_id"] == workspace_id
            )
            restart = await client.post(
                f"/api/gateway/workspaces/{workspace_id}/runtime/restart-safe",
                json={"expected_backend_generation": target["backend_generation"],
                      "expected_workspace_ids": target["affected_workspace_ids"]},
                timeout=150,
            )
            assert restart.status_code == 200, restart.text
            restarted = restart.json()["data"]
            assert restarted["status"] == "restarted", restart.text
            assert restarted["backend_generation"] != target["backend_generation"]
            evidence["restart"] = restarted
            cold = await client.get("/api/v1/debug/node", params=owner)
            assert cold.status_code == 200, cold.text
            restored = cold.json()["data"]
            assert restored["status"] == "idle" and restored["pid"] is None
            assert [action for action in restored["actions"] if action["action"] == "start_failed"] == failures
            evidence["cold"] = cold.json()
            contributions = await client.post(
                "/api/v1/debug/node/debugger-contributions", params={"workspace_id": workspace_id},
            )
            assert contributions.status_code == 200, contributions.text
            current_debuggers = [item for item in contributions.json()["data"]["debuggers"] if item["type"] == "node"]
            assert len(current_debuggers) == 1, current_debuggers
            current_debugger = current_debuggers[0]
            ready = await wait_for_developer_tools_plugins(
                client, gateway_id=gateway_id, workspace_id=workspace_id,
                package_version=prepared_developer_tools_package.name, plugin_ids=("debugging",),
            )
            assert ready["debugging"]["instance"]["instance_id"] == current_debugger["instance_id"]
            retried = await client.post(
                "/api/v1/debug/node/start",
                json=payload,
            )
            assert retried.status_code == 200, retried.text
            assert retried.json()["data"]["status"] == "running"
            assert retried.json()["data"]["pid"] is not None
            configurations = await client.get("/api/v1/debug/node/workspace/configurations")
            assert configurations.status_code == 200 and configurations.json()["data"] == [], configurations.text
            evidence["retried"] = retried.json()
            stopped = await client.post("/api/v1/debug/node/action", json={**owner, "action": "stop"})
            assert stopped.status_code == 200, stopped.text
            assert stopped.json()["data"]["status"] == "exited"
            claim = store.read_launch_claim(session_id, owner["thread_id"])
            assert claim is not None and claim.phase == "settled"
            evidence["stopped"] = stopped.json()
            (context.artifacts_dir / "launch-errors.json").write_text(
                json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
            )
    finally:
        close_gateway_process(gateway)


@pytest.mark.asyncio
async def test_debug_plugin_crash_releases_target_and_descendant_listener(
    integration_workspace_root_path: str, prepared_developer_tools_package: Path,
) -> None:
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    root = Path(integration_workspace_root_path)
    (root / "descendant.mjs").write_text(
        "import { createServer } from 'node:net';\n"
        "import { renameSync, writeFileSync } from 'node:fs';\n"
        "const server = createServer().listen(0, '127.0.0.1', () => {\n"
        "  writeFileSync('descendant.pending', JSON.stringify({ pid: process.pid, port: server.address().port }));\n"
        "  renameSync('descendant.pending', 'descendant.json');\n"
        "});\n"
        "setTimeout(() => server.close(), 30000).unref();\n",
        encoding="utf-8",
    )
    (root / "entry.mjs").write_text(
        "import { spawn } from 'node:child_process';\n"
        "spawn(process.execPath, ['descendant.mjs'], { stdio: 'ignore' });\n"
        "setTimeout(() => {}, 30000);\n",
        encoding="utf-8",
    )
    port = integration_ports_for_file(Path(__file__)).port(2)
    plugin = start_developer_tools_plugin(plugin_id="debugging", backend_port=port, workspace_root=str(root),
        artifacts_dir=context.artifacts_dir, prepared_package_root=prepared_developer_tools_package)
    try:
        async with connect(f"ws://127.0.0.1:{port}/debug-runtime", additional_headers=plugin.headers) as channel:
            async def request(operation: str, payload: dict[str, object]) -> dict:
                await channel.send(json.dumps({"type": "request", "version": 1, "run_id": "debug-owner-crash",
                    "request_id": f"debug-{operation}", "operation_id": f"op-{operation}",
                    "operation": operation, "payload": payload}))
                async with asyncio.timeout(20):
                    async for message in channel:
                        frame = json.loads(message)
                        if frame["type"] == "response":
                            assert frame["ok"] and frame["operation_id"] == f"op-{operation}", frame
                            return frame["result"]
                raise AssertionError(f"Debug 控制通道在 {operation} 回执前结束")

            launch = await request("launch", {"node_executable": "node", "script_path": str(root / "entry.mjs"),
                "working_directory": str(root), "args": [], "inspector_host": "127.0.0.1", "inspector_port": 0,
                "process_instance_id": "debug-owner-crash-instance"})
            target_node = psutil.Process(launch["pid"])
            supervisor = target_node.parent()
            assert supervisor is not None and Path(supervisor.name()).stem == "supervise"
            assert supervisor.ppid() == plugin.process.pid
            await request("inspector.send", {"command_id": 1, "method": "Runtime.runIfWaitingForDebugger"})
            ready = root / "descendant.json"
            async with asyncio.timeout(5):
                while not ready.exists():
                    await asyncio.sleep(0.025)
            child_info = json.loads(ready.read_text(encoding="utf-8"))
            descendant = psutil.Process(child_info["pid"])
            assert descendant.ppid() == target_node.pid
            with socket.socket() as probe, pytest.raises(OSError):
                probe.bind(("127.0.0.1", child_info["port"]))
            # 强杀实际插件，确保终端口释放来自原生 owner 管道而非 JS 关闭回调。
            started = perf_counter()
            plugin.process.kill()
            await asyncio.to_thread(plugin.process.wait, timeout=5)
            _, alive = await asyncio.to_thread(psutil.wait_procs, [target_node, descendant], timeout=8)
            assert not alive, alive
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", child_info["port"]))
            (context.artifacts_dir / "owner-crash.json").write_text(json.dumps({"plugin_pid": plugin.process.pid,
                "node_pid": target_node.pid, "descendant": child_info, "request_id": "debug-launch",
                "rebind_ms": (perf_counter() - started) * 1000}) + "\n", encoding="utf-8")
    finally:
        stop_developer_tools_plugin(plugin)
