"""真实辅助服务信号关闭：未完成请求体不无限阻断已排空 Manager 的退出。"""

from __future__ import annotations

import asyncio
import json
import signal
import sys
import time
from pathlib import Path

import httpx
import pytest

from tests.harness.python.developer_tools_process import DeveloperToolsPluginProcess
from tests.harness.python.developer_tools_shutdown import (
    shutdown_plugin as shutdown_plugin,  # noqa: PLC0414
)
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.terminal_state import read_terminal_state

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGTERM；Windows SIGBREAK 另验")


@pytest.mark.parametrize("incomplete_body", [False, True], ids=["clean", "incomplete-body"])
async def test_signal_exit_bounds_http_drain_and_reports_timeout(
    shutdown_plugin: tuple[DeveloperToolsPluginProcess, Path, TestRunContext],
    incomplete_body: bool,
) -> None:
    plugin, root, run = shutdown_plugin
    kind, process, port = plugin.plugin_id, plugin.process, plugin.port
    client_headers = plugin.headers
    base_path = "/services/http" if kind == "terminal" else ""
    health_path = f"{base_path}/api/terminals" if kind == "terminal" else "/health"
    writer = None
    try:
        if incomplete_body:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            request = (
                f"POST {base_path}/api/{kind}s HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                + "".join(f"{name}: {value}\r\n" for name, value in client_headers.items())
                + "Content-Type: application/json\r\nContent-Length: 100000\r\n"
                + "Expect: 100-continue\r\nConnection: keep-alive\r\n\r\n"
            )
            writer.write(request.encode())
            await writer.drain()
            assert await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2) == b"HTTP/1.1 100 Continue\r\n\r\n"
            writer.write(b'{"title":')
            await writer.drain()
        async with httpx.AsyncClient(trust_env=False) as client:
            health = await client.get(f"http://127.0.0.1:{port}{health_path}", headers=client_headers)
        assert health.status_code == 200
        if kind == "terminal":
            assert health.json()["data"] == []
        else:
            assert health.json()[f"{kind}_count"] == 0
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        exit_code = await asyncio.to_thread(process.wait, 8)
        elapsed = time.monotonic() - started
        diagnostics = "\n".join(path.read_text() for path in run.artifacts_dir.glob("*.stderr.log"))
        if incomplete_body:
            assert 4.5 <= elapsed < 8
            assert exit_code == 1
            assert "http_server_drain_timeout" in diagnostics
            assert f"[{kind}-backend] transport 关闭失败" in diagnostics
        else:
            assert exit_code == 143
            assert elapsed < 5
            assert "http_server_drain_timeout" not in diagnostics
        if kind == "terminal":
            state = read_terminal_state(root / ".boxteam/terminal-manager/terminals.sqlite")
            assert state["terminals"] == [], "不完整的创建请求不得产生资源或恢复记录"
        else:
            state = json.loads((root / f".boxteam/{kind}-manager/{kind}s.json").read_text())
            assert state[f"{kind}s"] == [], "不完整的创建请求不得产生资源或恢复记录"
        (run.artifacts_dir / "http-shutdown.json").write_text(json.dumps({
            "kind": kind, "incomplete_body": incomplete_body, "exit_code": exit_code,
            "elapsed_seconds": elapsed, "workspace_id": plugin.workspace_id,
            "scope": "真实 Node/HTTP/POSIX 信号；空 Manager，不代替资源排空、Gateway/Web 或 Windows 验收",
        }, ensure_ascii=False, indent=2) + "\n")
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()
