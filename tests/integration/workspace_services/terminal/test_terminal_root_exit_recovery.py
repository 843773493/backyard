"""PTY 根自行退出时，原生监督器回收同一会话中的其他作业组。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from uuid import uuid4

import httpx
import psutil
import pytest

from tests.harness.python.terminal_state import read_terminal_state
from tests.support.terminal_runtime.exit_diagnostics import (
    TerminalService,
    executing,
)
from tests.support.terminal_runtime.exit_diagnostics import (
    terminal_service as terminal_service,  # noqa: PLC0414 - 复用真实PTY及精确进程身份收尾。
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="真实Linux SID与/proc；不代替其它平台")


async def test_native_exit_reaps_original_pty_session_after_root_exit(
    terminal_service: TerminalService,
) -> None:
    run, plugin, url, workspace_id, root, control, tracked = terminal_service
    terminal_id = f"term_{uuid4().hex}"
    workload = f"""
import json, os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.signal(signal.SIGHUP, signal.SIG_IGN)
child = os.fork()
if child == 0:
    os.setpgid(0, 0)
    while True: signal.pause()
os.setpgid(child, child)
Path({str(control / 'workload.pending')!r}).write_text(json.dumps({{'child_pid': child}}))
Path({str(control / 'workload.pending')!r}).replace({str(control / 'workload.json')!r})
while not Path({str(control / 'exit-root')!r}).exists(): time.sleep(0.02)
os._exit(0)
"""
    headers = plugin.headers
    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=15, trust_env=False) as client:
        created = await client.post("/api/terminals", json={
            "terminal_id": terminal_id, "workspace_id": workspace_id, "owner_revision": 4,
            "command": sys.executable, "args": ["-c", workload],
        })
        assert created.status_code == 200, created.text
        original = created.json()["data"]
        root_process, worker = psutil.Process(original["os_pid"]), psutil.Process(original["pty_worker_pid"])
        tracked.extend([root_process, worker])
        async with asyncio.timeout(8):
            while not (control / "workload.json").is_file():
                await asyncio.sleep(0.02)
        child = psutil.Process(json.loads((control / "workload.json").read_text())["child_pid"])
        tracked.append(child)
        identities = [{"pid": process.pid, "created_at": process.create_time()} for process in tracked]
        assert os.getsid(child.pid) == original["process_session_id"]
        assert os.getpgid(child.pid) == child.pid
        assert os.getpgid(root_process.pid) == root_process.pid
        assert all(executing(process) for process in tracked)
        (control / "exit-root").touch()
        state_file = root / ".boxteam/terminal-manager/terminals.sqlite"
        async with asyncio.timeout(8):
            while True:
                record, = read_terminal_state(state_file)["terminals"]
                if record["status"] == "exited":
                    break
                await asyncio.sleep(0.02)
        response = await client.get(f"/api/terminals/{terminal_id}")
        assert response.status_code == 200, response.text
        final = response.json()["data"]
        assert final["status"] == "exited"
        assert all(not executing(process) for process in tracked)
        assert final["reconciliation_status"] == "verified" and final["pty_worker_pid"] is None
        assert final["exit_code"] == 0
        for key in ("os_pid", "process_group_id", "process_session_id", "process_start_time", "created_at", "transport_owner_revision"):
            assert final[key] == original[key]
        assert {key: final[key] for key in record if key != "buffer_dimensions"} == {
            key: value for key, value in record.items() if key != "buffer_dimensions"
        }
        assert len((control / "starts.jsonl").read_text().splitlines()) == 1
        run.write_result("passed", {"identities": identities, "before": original, "after": final})
