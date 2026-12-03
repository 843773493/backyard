"""原辅助服务 HTTP 关闭入口：身份拒绝不停止服务，ACK 后由原 Manager 收尾。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from tests.harness.python.developer_tools_process import DeveloperToolsPluginProcess
from tests.harness.python.developer_tools_shutdown import (
    shutdown_plugin as shutdown_plugin,  # noqa: PLC0414
)
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.terminal_state import read_terminal_state
from tests.support.processes.workspace import ensure_local_port_available


async def test_authenticated_control_shuts_down_original_workspace_service(
    shutdown_plugin: tuple[DeveloperToolsPluginProcess, Path, TestRunContext],
) -> None:
    plugin, root, run = shutdown_plugin
    kind, process, port = plugin.plugin_id, plugin.process, plugin.port
    route = "/internal/plugin/shutdown"
    status_route = "/internal/plugin/status"
    headers = {"X-Local-Token": plugin.token}
    async with httpx.AsyncClient(base_url=plugin.root_url, trust_env=False, timeout=3) as client:
        before = (await client.get(status_route, headers=headers)).raise_for_status().json()
        assert before["process_id"] == process.pid
        assert before["workspace_id"] == plugin.workspace_id
        assert before["instance_id"] == plugin.instance_id
        assert before["plugin_id"] == kind
        for sent in ({}, {"X-Local-Token": "wrong-token"}):
            assert (await client.post(route, json={}, headers=sent)).status_code == 401
        for extra in ({"Origin": plugin.root_url}, {"Sec-Fetch-Site": "same-origin"}):
            assert (await client.post(route, json={}, headers=headers | extra)).status_code == 403
        assert (await client.get(route, headers=headers)).status_code == 405
        for payload in ({"extra": True}, {"process_id": process.pid + 1}, {"workspace_id": "other-workspace"}):
            assert (await client.post(route, json=payload, headers=headers)).status_code == 400
        assert (await client.get(status_route, headers=headers)).raise_for_status().json() == before
        assert process.poll() is None
        accepted = (await client.post(route, json={}, headers=headers)).raise_for_status().json()
        assert accepted == {"accepted": True, "process_id": process.pid, "instance_id": plugin.instance_id}
    assert await asyncio.to_thread(process.wait, 8) == 0
    ensure_local_port_available(port, service_name=f"已关闭的 {kind} 管理进程")
    state = read_terminal_state(root / ".boxteam/terminal-manager/terminals.sqlite") if kind == "terminal" else json.loads(
        (root / f".boxteam/{kind}-manager/{kind}s.json").read_text(encoding="utf-8"),
    )
    assert state["terminals" if kind == "terminal" else f"{kind}s"] == []
    (run.artifacts_dir / f"runtime-shutdown-{kind}.json").write_text(json.dumps({
        "kind": kind, "identity": before, "accepted": accepted, "exit_code": process.returncode,
        "scope": "真实 Node、HTTP、原 Manager 及进程退出；空资源集合，不代替有资源排空或完整 Gateway 验收",
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
