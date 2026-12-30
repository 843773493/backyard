"""真实 Gateway 插件、stdio 桥、Backend 目录与 Agent 结果的完整纵向链。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path

import psutil
import pytest

from app.gateway.runtime.process_logs import ProcessLogStore
from tests.support.api_waiters import wait_for_workspace_ready
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 唯一真实 HTTP MCP 装具
)
from tests.support.mcp.plugin_lifecycle import (
    McpPluginCase,
    _agent_call,
    _assert_tool_skill_source,
    _catalog,
    _plugin,
    _publish,
    _skill_package,
)
from tests.support.plugin_package import install_plugin_async


async def test_stdio_plugin_preserves_results_and_survives_backend_restart(
    mcp_plugin_case: McpPluginCase, http_schema_endpoint_factory, prepared_mcp_stdio_package: Path,
    request: pytest.FixtureRequest,
) -> None:
    case = mcp_plugin_case
    evidence: dict[str, object] = {}
    artifacts = case.context.artifacts_dir
    definitions = artifacts / "definitions.json"
    receipts = case.workspace_root / ".bkyd/mcp-tool-receipts.jsonl"
    home = case.context.backyard_home_for_node(request.node.nodeid)
    package_root = home / "plugins/packages/backyard.mcp-stdio" / case.package_version

    def installed_content() -> dict[str, str]:
        return {path.relative_to(package_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in package_root.rglob("*") if path.is_file()}

    def runtime_locations(plugin: dict) -> dict[str, str]:
        instance = plugin["instance"]
        cwd = Path(psutil.Process(instance["process_id"]).cwd())
        assert cwd == home / "state/gateway/service-plugins" / instance["instance_id"]
        log = ProcessLogStore(home / "state/logs").path_for("service-plugin", instance["instance_id"])
        assert log.is_file() and log.stat().st_size > 0
        assert plugin["log_id"] == f"gateway:file:{log.name}"
        return {"instance_id": instance["instance_id"], "cwd": str(cwd), "log": str(log)}
    definitions.write_text(json.dumps({"probe": {"type": "object"}, "second": {"type": "object"}}), encoding="utf-8")
    archive = _skill_package(artifacts / "mcp-bridge.zip", prepared_mcp_stdio_package)
    package_digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    tool_source: dict[str, object] = {
        "gateway_id": case.gateway_id, "workspace_id": case.workspace_id, "package_id": "backyard.mcp-stdio",
        "plugin_id": "stdio", "package_version": case.package_version, "package_digest": package_digest,
        "service_id": "mcp", "contract_version": 1,
    }
    try:
        await install_plugin_async(
            lambda path, payload: case.client.post(path, json=payload),
            gateway_id=case.gateway_id,
            path=str(archive),
            expected_digest=package_digest,
        )
        inventory = await case.client.post("/api/gateway/service-plugins/inventory", json={
            "gateway_id": case.gateway_id,
        })
        inventory.raise_for_status()
        installed = next(package for package in inventory.json()["data"]["packages"]
                         if package["manifest"]["package_id"] == "backyard.mcp-stdio"
                         and package["manifest"]["version"] == case.package_version)
        installation_id = installed["installation_id"]
        original_content = installed_content()
        assert "guides/probe/SKILL.md" in original_content
        await _publish(case, {"plugins": {
            "runtime": {"entries": [{"package_id": "backyard.mcp-stdio", "package_version": case.package_version, "plugin_id": "stdio", "enabled": True}]},
            "configuration": {"values": {"backyard.mcp-stdio": {"stdio": {
                "command": sys.executable, "args": [str(Path.cwd() / "tests/support/mcp/schema_server.py"), str(definitions), str(receipts), "--page-size", "1"],
                "cwd": str(Path.cwd()),
            }}}},
        }}, "mcp-plugin-enable")
        await _publish(case, {"mcp": {"servers": {"probe": {
            "enabled": True, "transport": "plugin", "service": {
                "gateway_id": case.gateway_id, "workspace_id": case.workspace_id,
                "package_id": "backyard.mcp-stdio", "package_version": case.package_version, "plugin_id": "stdio", "service_id": "mcp",
            },
        }}}}, "mcp-plugin-connect")
        plugin = await _plugin(case, state="ready")
        assert plugin["state"] == "ready", plugin
        before = await _catalog(case)
        locations = [runtime_locations(plugin)]
        records = await _agent_call(case, phase="before", load_skill=True)
        await _assert_tool_skill_source(case, records, phase="before",
            source={**tool_source, "instance_id": plugin["instance"]["instance_id"]})
        instance = plugin["instance"]
        plugin_process = psutil.Process(instance["process_id"])
        child_processes = plugin_process.children(recursive=True)
        children = {process.pid for process in child_processes}
        assert children, "stdio Server 必须实际由插件进程持有"
        evidence.update(plugin_before=plugin, catalog_before=before, stdio_children_before=sorted(children))
        case.client.headers.pop("X-Backyard-Target-Gateway-Id", None)
        case.client.headers.pop("X-Backyard-Gateway-Id", None)
        case.client.headers.pop("X-Backyard-Workspace-Id", None)
        case.restart_gateway()
        _, old_alive = await asyncio.to_thread(
            psutil.wait_procs, [plugin_process, *child_processes], timeout=5,
        )
        assert not old_alive, [item.pid for item in old_alive]
        response = await case.client.get("/api/gateway/workspaces")
        response.raise_for_status()
        active = response.json()["data"]["active_workspace"]
        assert active["workspace_id"] == case.workspace_id
        case.client.headers.update({
            "X-Backyard-Target-Gateway-Id": active["gateway_id"],
            "X-Backyard-Gateway-Id": active["gateway_id"],
            "X-Backyard-Workspace-Id": active["workspace_id"],
        })
        await wait_for_workspace_ready(case.client, case.workspace_id)
        cold_plugin = await _plugin(case, state="ready")
        assert cold_plugin["instance"]["instance_id"] != instance["instance_id"]
        locations.append(runtime_locations(cold_plugin))
        cold_catalog = await _catalog(case)
        records = await _agent_call(case, phase="cold-start")
        await _assert_tool_skill_source(case, records, phase="cold-start",
            source={**tool_source, "instance_id": cold_plugin["instance"]["instance_id"]})
        instance = cold_plugin["instance"]
        plugin_process = psutil.Process(instance["process_id"])
        child_processes = plugin_process.children(recursive=True)
        children = {process.pid for process in child_processes}
        assert children, "冷启动后 stdio Server 必须由新插件进程持有"
        evidence.update(cold_plugin=cold_plugin, cold_catalog=cold_catalog,
                        cold_start_receipts=receipts.read_text(encoding="utf-8").splitlines())
        response = await case.client.get("/api/gateway/workspaces")
        response.raise_for_status()
        workspace = next(
            item for item in response.json()["data"]["items"]
            if item["workspace_id"] == case.workspace_id
        )
        backend_generation_before = workspace["backend_generation"]
        assert backend_generation_before
        response = await case.client.post(
            f"/api/gateway/workspaces/{case.workspace_id}/runtime/restart-safe", timeout=150,
        )
        response.raise_for_status()
        assert response.json()["data"]["backend_generation"] != backend_generation_before
        after_plugin = await _plugin(case, state="ready")
        assert after_plugin["instance"] == cold_plugin["instance"]
        assert {process.pid for process in psutil.Process(instance["process_id"]).children(recursive=True)} == children
        after = await _catalog(case)
        assert after["connection_ref"] != cold_catalog["connection_ref"], (
            "Backend 重启必须建立新的逻辑 client generation"
        )
        records = await _agent_call(case, phase="after")
        await _assert_tool_skill_source(case, records, phase="after",
            source={**tool_source, "instance_id": after_plugin["instance"]["instance_id"]})
        # 显式重启只替换原插件实例；原 MCP owner 必须显式重连后再执行。
        response = await case.client.post("/api/gateway/service-plugins/restart", json={
            "gateway_id": case.gateway_id, "workspace_id": case.workspace_id,
            "package_id": "backyard.mcp-stdio", "package_version": case.package_version, "plugin_id": "stdio",
            "revision": after_plugin["revision"],
            "expected_instance_id": instance["instance_id"], "operation_id": "mcp-lifecycle-restart",
        })
        response.raise_for_status()
        after_plugin = response.json()["data"]
        assert after_plugin["state"] == "ready"
        assert after_plugin["instance"]["instance_id"] != instance["instance_id"]
        _, old_alive = await asyncio.to_thread(psutil.wait_procs, [plugin_process, *child_processes], timeout=5)
        assert not old_alive, [process.pid for process in old_alive]
        response = await case.client.post("/api/v1/mcp/connection-operations", json={
            "operation_id": "skill-explicit-reconnect", "server_id": "probe", "action": "connect",
        })
        response.raise_for_status()
        async with asyncio.timeout(15):
            while True:
                response = await case.client.get("/api/v1/mcp/connection-operations/skill-explicit-reconnect",
                    params={"wait_timeout_ms": 1000})
                response.raise_for_status()
                operation = response.json()["data"]
                if operation["status"] == "succeeded":
                    break
                assert operation["status"] in {"pending", "verifying"}, operation
        await _catalog(case)
        records = await _agent_call(case, phase="plugin-restart", load_skill=True)
        await _assert_tool_skill_source(case, records, phase="plugin-restart",
            source={**tool_source, "instance_id": after_plugin["instance"]["instance_id"]})
        locations.append(runtime_locations(after_plugin))
        instance = after_plugin["instance"]
        plugin_process = psutil.Process(instance["process_id"])
        child_processes = plugin_process.children(recursive=True)
        children = {process.pid for process in child_processes}
        assert children
        actual = [json.loads(line) for line in receipts.read_text(encoding="utf-8").splitlines()]
        assert sorted(actual, key=lambda row: (row["arguments"]["phase"], row["arguments"]["result_mode"])) == [
            {"name": "probe", "arguments": {"result_mode": mode, "phase": phase, **({"call_mode": "progress"} if mode == "success" else {})}}
            for phase in ("after", "before", "cold-start", "plugin-restart") for mode in ("error", "success")
        ]
        evidence.update(plugin_after=after_plugin, catalog_after=after, receipts=actual)
        observed: list[dict[str, str]] = []
        http_requests: list[dict[str, str]] = []
        async with http_schema_endpoint_factory(
            "external", required_headers={"X-MCP-Target": "external-probe"},
            request_observer=lambda headers: http_requests.append(dict(headers)),
            call_observer=lambda _name, _arguments, headers: observed.append(dict(headers)),
        ) as external:
            await _publish(case, {"mcp": {"servers": {"probe": {
                "enabled": True, "transport": "streamable_http", "url": external.url,
                "headers": {"X-MCP-Target": "external-probe"},
            }}}}, "mcp-external-connect")
            response = await case.client.get("/api/v1/mcp/servers", params={"refresh": "false"})
            response.raise_for_status()
            remote, = response.json()["data"]
            assert remote["server_id"] == "probe" and remote["status"] == "ready"
            assert remote["transport"] == "streamable_http" and remote.get("service") is None
            records = await _agent_call(case, phase="external")
            await _assert_tool_skill_source(case, records, phase="external", source=None)
            assert observed and observed[0]["x-mcp-target"] == "external-probe"
            assert "x-local-token" not in observed[0], "Gateway 管理凭据不能交付第三方 MCP"
            assert http_requests and all(headers.get("x-request-id") for headers in http_requests), (
                "外部 MCP 的所有 HTTP 请求必须经过 Gateway 的原 TraceMiddleware 和代理链"
            )
            external_receipts = [json.loads(line) for line in external.receipts.read_text(encoding="utf-8").splitlines()]
            assert sorted(external_receipts, key=lambda row: row["arguments"]["result_mode"]) == [
                {"name": "probe", "arguments": {"result_mode": mode, "phase": "external", **({"call_mode": "progress"} if mode == "success" else {})}}
                for mode in ("error", "success")
            ]
            assert (await _plugin(case))["instance"] == after_plugin["instance"]
            assert {process.pid for process in psutil.Process(instance["process_id"]).children(recursive=True)} == children
            evidence.update(external_catalog=remote, external_receipts=external_receipts,
                            external_request_ids=[headers["x-request-id"] for headers in http_requests])
            # 先沿产品入口结清连接，再关闭外部 HTTP 资产。
            await _publish(case, {"mcp": {"servers": {}}}, "mcp-disconnect-external")
        await _publish(case, {"plugins": {
            "runtime": {"entries": [{"package_id": "backyard.mcp-stdio", "package_version": case.package_version, "plugin_id": "stdio", "enabled": False}]},
        }, "mcp": {"servers": {"probe": {
            "enabled": False, "transport": "plugin", "service": {
                "gateway_id": case.gateway_id, "workspace_id": case.workspace_id,
                "package_id": "backyard.mcp-stdio", "package_version": case.package_version, "plugin_id": "stdio", "service_id": "mcp",
            },
        }}}}, "mcp-disabled-offline-config")
        stopped = await _plugin(case, state="stopped")
        assert stopped["state"] == "stopped" and stopped["instance"] is None
        _, alive = await asyncio.to_thread(psutil.wait_procs, [plugin_process, *child_processes], timeout=5)
        assert not alive, f"关闭插件后实际进程未退出: {[process.pid for process in alive]}"
        response = await case.client.get("/api/v1/mcp/servers", params={"refresh": "false"})
        response.raise_for_status()
        disabled, = response.json()["data"]
        assert disabled["status"] != "ready" and disabled["tools"] == []
        old_route = (f"/api/gateway/service-plugins/backyard.mcp-stdio/stdio/instances/{instance['instance_id']}/services/mcp/"
                     f"?package_version={case.package_version}&workspace_id={case.workspace_id}")
        response = await case.client.post(old_route, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert response.status_code == 409, response.text
        assert (await _plugin(case))["instance"] is None, "普通读取和失效调用不得重新启动插件"
        assert installed_content() == original_content, "运行、Skill加载、工具调用及重启不能改写安装内容"
        assert not (case.workspace_root / ".bkyd/plugins").exists(), "工作区不安装插件副本"
        blocked = await case.client.post("/api/gateway/service-plugins/uninstall", json={
            "gateway_id": case.gateway_id, "package_id": "backyard.mcp-stdio", "package_version": case.package_version,
            "operation_id": "mcp-lifecycle-uninstall-blocked", "installation_id": installation_id,
        })
        assert blocked.status_code == 409 and "configuration" in blocked.text
        await _publish(case, {"plugins": {"runtime": {"entries": []}}, "mcp": {"servers": {}}}, "mcp-plugin-unbind")
        response = await case.client.post("/api/gateway/service-plugins/uninstall", json={
            "gateway_id": case.gateway_id, "package_id": "backyard.mcp-stdio", "package_version": case.package_version,
            "operation_id": "mcp-lifecycle-uninstall", "installation_id": installation_id,
        })
        response.raise_for_status()
        assert not package_root.exists() and receipts.is_file()
        evidence.update(plugin_stopped=stopped, disabled_catalog=disabled, runtime_locations=locations,
            package_files_unchanged=original_content, business_receipts=str(receipts), uninstalled=True)
    finally:
        (artifacts / "mcp-plugin-lifecycle.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
