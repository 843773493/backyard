"""真实管理停止的原生进程失败只在诊断中保留原文，修复后沿原身份重试。"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from uuid import uuid4

import httpx
import psutil
import pytest

from tests.harness.python.developer_tools_process import (
    DeveloperToolsPluginProcess,
    start_developer_tools_plugin,
    stop_developer_tools_plugin,
)
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.terminal_state import read_terminal_state
from tests.support.ports import TestFilePorts
from tests.support.workspaces import prepare_default_test_workspace

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="真实Linux进程元数据与PTY；不代其它平台验收")
TerminalService = tuple[DeveloperToolsPluginProcess, Path, Path, TestRunContext, list[psutil.Process]]


@pytest.fixture
def terminal_service(integration_backend_port: int, integration_service_ports: TestFilePorts, monkeypatch: pytest.MonkeyPatch, prepared_developer_tools_package: Path) -> Iterator[TerminalService]:
    with TestRunContext.from_test_file(Path(__file__)) as run:
        root = prepare_default_test_workspace(
            workspace_root=run.workspace_root / uuid4().hex,
            template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        )
        control = run.artifacts_dir / "control"
        control.mkdir()
        (control / "log-parent").write_text("真实ENOTDIR", encoding="utf-8")
        preload = Path.cwd() / "tests/support/terminal_runtime/terminal_exit_diagnostics.mjs"
        with monkeypatch.context() as env:
            env.setenv("NODE_OPTIONS", f"{os.environ.get('NODE_OPTIONS', '')} --import={preload.as_uri()}".strip())
            env.setenv("BOXTEAM_TEST_TERMINAL_EXIT_CONTROL", str(control))
            port = integration_service_ports.port(63)
            backend = start_developer_tools_plugin(plugin_id="terminal", backend_port=port, workspace_root=str(root), artifacts_dir=run.artifacts_dir, prepared_package_root=prepared_developer_tools_package)
        tracked: list[psutil.Process] = []
        try:
            yield backend, root, control, run, tracked
        finally:
            try:
                stop_developer_tools_plugin(backend)
            finally:
                for observed in tracked:
                    with suppress(psutil.NoSuchProcess):
                        if observed.is_running() and observed.status() != psutil.STATUS_ZOMBIE:
                            observed.kill()


@pytest.mark.parametrize("fail_sink", [False, True], ids=["healthy-log", "failed-log"])
async def test_native_process_failure_keeps_unknown_identity_and_management_retry(
    terminal_service: TerminalService, fail_sink: bool,
) -> None:
    plugin, root, control, run, observed_processes = terminal_service
    workspace_id = plugin.workspace_id
    terminal_id = f"term_{uuid4().hex}"
    headers = plugin.headers
    marker = control / "fail-stop"
    async with httpx.AsyncClient(base_url=plugin.http_url, headers=headers, timeout=15, trust_env=False) as client, AsyncExitStack() as cleanup:
        created = await client.post("/api/terminals", json={
            "terminal_id": terminal_id, "workspace_id": workspace_id, "owner_revision": 7,
            "command": sys.executable, "args": ["-c", "import time; time.sleep(120)"],
        })
        assert created.status_code == 200, created.text
        original = created.json()["data"]
        observed_processes.extend(psutil.Process(original[key]) for key in ("os_pid", "pty_worker_pid"))
        cleanup.push_async_callback(client.delete, f"/api/terminals/{terminal_id}")
        cleanup.callback(marker.unlink, missing_ok=True)
        marker.touch()
        if fail_sink:
            (control / "fail-sink").touch()
        failed = await client.post(f"/api/terminals/{terminal_id}/kill", json={})
        assert failed.status_code == 500, failed.text
        assert failed.json()["error"] == f"终端原生停止请求失败: pid={original['os_pid']}, code=EPERM"
        current_response = await client.get(f"/api/terminals/{terminal_id}")
        assert current_response.status_code == 200, current_response.text
        current = current_response.json()["data"]
        assert current["status"] == "running" and current["reconciliation_status"] == "unknown"
        for key in ("os_pid", "pty_worker_pid", "process_group_id", "process_session_id", "process_start_time", "transport_owner_revision", "created_at"):
            assert current[key] == original[key]
        assert all(process.is_running() and process.status() != psutil.STATUS_ZOMBIE for process in observed_processes)
        state_file = root / ".boxteam/terminal-manager/terminals.sqlite"
        persisted = read_terminal_state(state_file)["terminals"][0]
        assert all(current[key] == value for key, value in persisted.items() if key != "buffer_dimensions")
        attempts = [json.loads(line)["chunk"] for line in (control / "attempts.jsonl").read_text().splitlines()]
        assert len(attempts) == 1
        assert str(control / "private-stop") in attempts[0]
        for payload in (failed.json(), current, persisted):
            assert str(control / "private-stop") not in json.dumps(payload)
        marker.unlink()
        (control / "fail-sink").unlink(missing_ok=True)
        stopped = await client.post(f"/api/terminals/{terminal_id}/kill", json={})
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["data"]["killed"] is True
        terminal = stopped.json()["data"]["terminal"]
        assert terminal["reconciliation_status"] == "verified" and terminal["status"] == "terminated"
        assert terminal["os_pid"] == original["os_pid"] and terminal["transport_owner_revision"] == 7
        assert all(not process.is_running() or process.status() == psutil.STATUS_ZOMBIE for process in observed_processes)
        run.write_result("passed", {"fail_sink": fail_sink, "original": original,
                                   "failure": failed.json(), "unknown": current, "stopped": terminal,
                                   "scope": "真实HTTP/PTY、原生失败及同身份管理重试；不代Gateway/Web、Python lease、Backend重启或Windows"})
