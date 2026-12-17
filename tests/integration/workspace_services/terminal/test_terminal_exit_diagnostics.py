"""真实PTY输出错误与诊断writer次错不能跳过PTY停止及退出状态发布。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import psutil
import pytest

from tests.harness.python.developer_tools_process import (
    start_developer_tools_plugin,
    stop_developer_tools_plugin,
)
from tests.harness.python.terminal_state import read_terminal_state

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="真实Linux PTY父子及信号；不代替Windows验收")
from tests.support.terminal_runtime.exit_diagnostics import TerminalService, executing
from tests.support.terminal_runtime.exit_diagnostics import (
    terminal_service as terminal_service,  # noqa: PLC0414 - pytest fixture
)


@pytest.mark.parametrize("fail_sink", [False, True], ids=["healthy-log", "failed-log"])
async def test_output_failure_stops_real_tree_and_persists_before_diagnostic_failure_exit(
    terminal_service: TerminalService, fail_sink: bool,
    prepared_developer_tools_package: Path,
) -> None:
    run, plugin, url, workspace_id, root, control, tracked = terminal_service
    backend = plugin.process
    terminal_id = f"term_{uuid4().hex}"
    workload = f"""
import json, os, signal
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.signal(signal.SIGHUP, signal.SIG_IGN)
child = os.fork()
if child == 0:
    while True: signal.pause()
Path({str(control / 'workload.pending')!r}).write_text(json.dumps({{'child_pid': child}}))
Path({str(control / 'workload.pending')!r}).replace({str(control / 'workload.json')!r})
while True: signal.pause()
"""
    headers = plugin.headers
    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=15, trust_env=False) as client:
        created = await client.post("/api/terminals", json={
            "terminal_id": terminal_id, "workspace_id": workspace_id, "owner_revision": 4,
            "command": sys.executable, "args": ["-c", workload],
        })
        assert created.status_code == 200, created.text
        snapshot = created.json()["data"]
        tracked.extend([psutil.Process(snapshot["os_pid"]), psutil.Process(snapshot["pty_worker_pid"])])
        async with asyncio.timeout(8):
            while not (control / "workload.json").exists():
                await asyncio.sleep(0.02)
        tracked.append(psutil.Process(json.loads((control / "workload.json").read_text())["child_pid"]))
        assert all(executing(process) for process in tracked)
        identities = [{"pid": process.pid, "created_at": process.create_time()} for process in tracked]
        if fail_sink:
            (control / "fail-sink").touch()
        (control / "fail-output").touch()
        if fail_sink:
            assert await asyncio.to_thread(backend.wait, timeout=10) == 1
            before_fatal = json.loads((control / "before-fatal.json").read_text())
            assert before_fatal["state"]["terminals"][0]["status"] == "exited"
            assert before_fatal["state"]["terminals"][0]["release_reason"] == "pty_exit_cleanup_failed"
        else:
            async with asyncio.timeout(8):
                while True:
                    current = await client.get(f"/api/terminals/{terminal_id}")
                    assert current.status_code == 200, current.text
                    if current.json()["data"]["release_reason"] == "pty_exit_cleanup_failed":
                        break
                    await asyncio.sleep(0.02)
            assert backend.poll() is None
        async with asyncio.timeout(8):
            while any(executing(process) for process in tracked):
                await asyncio.sleep(0.02)
        async with asyncio.timeout(8):
            while True:
                record = read_terminal_state(root / ".boxteam/terminal-manager/terminals.sqlite")["terminals"][0]
                if record["status"] == "exited":
                    break
                await asyncio.sleep(0.02)
        assert record["terminal_id"] == terminal_id
        assert record["os_pid"] == snapshot["os_pid"]
        assert record["process_session_id"] == snapshot["process_session_id"]
        assert record["process_start_time"] == snapshot["process_start_time"]
        assert record["transport_owner_revision"] == 4
        assert record["status"] == "exited" and record["reconciliation_status"] == "verified"
        assert record["release_reason"] == "pty_exit_cleanup_failed"
        assert record["args"] == ["-c", workload], "用户原生输入仍按原合同保留"
        attempts = [json.loads(line)["chunk"] for line in (control / "attempts.jsonl").read_text().splitlines()]
        assert len(attempts) == 1
        assert "受控 PTY 输出失败" in attempts[0] and str(control / "private-pty") in attempts[0]
        if fail_sink:
            diagnostics = "\n".join(file.read_text() for file in run.artifacts_dir.glob("terminal-plugin-*.stderr.log"))
            assert "受控 PTY 输出失败" in diagnostics and "ENOTDIR" in diagnostics
            # 独立重启只读原产品发布记录；不代填恢复状态或重发输出故障。
            cold = start_developer_tools_plugin(plugin_id="terminal", backend_port=plugin.port, workspace_root=str(root), artifacts_dir=run.artifacts_dir, prepared_package_root=prepared_developer_tools_package)
            try:
                client.headers.update(cold.headers)
                current = await client.get(f"/api/terminals/{terminal_id}")
                assert current.status_code == 200, current.text
                assert all(current.json()["data"][key] == value for key, value in record.items() if key != "buffer_dimensions")
            finally:
                stop_developer_tools_plugin(cold)
        run.write_result("passed", {"fail_sink": fail_sink, "identities": identities,
                                   "scope": "真实HTTP/Node/PTY父子及输出错误、日志writer、冷Manager读取；不代Gateway/Web、Windows或未知停止接管"})


@pytest.mark.parametrize("drop_receipt", [False, True], ids=["confirmed", "missing-receipt"])
async def test_natural_exit_preserves_identity_and_reconciles_missing_receipt(
    terminal_service: TerminalService, drop_receipt: bool,
) -> None:
    run, plugin, url, workspace_id, root, control, tracked = terminal_service
    backend = plugin.process
    terminal_id = f"term_{uuid4().hex}"
    if drop_receipt:
        (control / "drop-exit-receipt").touch()
    workload = f"""
import time
from pathlib import Path
while not Path({str(control / 'exit-pty')!r}).exists(): time.sleep(0.02)
"""
    headers = plugin.headers
    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=15, trust_env=False) as client:
        created = await client.post("/api/terminals", json={
            "terminal_id": terminal_id, "workspace_id": workspace_id, "owner_revision": 4,
            "command": sys.executable, "args": ["-c", workload],
        })
        assert created.status_code == 200, created.text
        original = created.json()["data"]
        tracked.extend([psutil.Process(original["os_pid"]), psutil.Process(original["pty_worker_pid"])])
        identities = [{"pid": process.pid, "created_at": process.create_time()} for process in tracked]
        (control / "exit-pty").touch()
        async with asyncio.timeout(8):
            while True:
                observed = await client.get(f"/api/terminals/{terminal_id}")
                assert observed.status_code == 200, observed.text
                snapshot = observed.json()["data"]
                if snapshot["status"] == "exited" and snapshot["pty_worker_pid"] is None:
                    break
                await asyncio.sleep(0.02)
        assert all(not executing(process) for process in tracked)
        if drop_receipt:
            assert snapshot["reconciliation_status"] == "unknown"
            assert snapshot["release_reason"] == "pty_exit_cleanup_failed"
            verify = await client.post(f"/api/terminals/{terminal_id}/kill", json={})
            assert verify.status_code == 200, verify.text
            snapshot = verify.json()["data"]["terminal"]
        else:
            assert snapshot["release_reason"] is None
        assert snapshot["reconciliation_status"] == "verified"
        assert all(snapshot[key] == original[key] for key in (
            "os_pid", "process_session_id", "process_start_time", "transport_owner_revision", "created_at",
        ))
        record = read_terminal_state(root / ".boxteam/terminal-manager/terminals.sqlite")["terminals"][0]
        assert all(snapshot[key] == value for key, value in record.items() if key != "buffer_dimensions")
        assert backend.poll() is None
        run.write_result("passed", {"identities": identities, "scope": "真实HTTP/PTY和监督器实际退出及缺失回执恢复；不代Gateway/Web或Windows"})
