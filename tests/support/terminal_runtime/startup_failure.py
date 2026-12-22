"""终端就绪前故障装具及原生进程观察。"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

from tests.harness.python.developer_tools_process import (
    DeveloperToolsPluginProcess,
    start_developer_tools_plugin,
    stop_developer_tools_plugin,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import TestFilePorts
from tests.support.workspaces import prepare_default_test_workspace


def process_identity(pid: int) -> dict[str, int | str] | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return None
    fields = raw.rsplit(") ", 1)[1].split()
    return {"pid": pid, "state": fields[0], "processSessionId": int(fields[3]), "processStartTime": int(fields[19])}


def is_executing(identity: dict[str, int | str]) -> bool:
    current = process_identity(int(identity["pid"]))
    return current is not None and current["processStartTime"] == identity["processStartTime"] and current["state"] not in {"Z", "X", "x"}


@dataclass
class TerminalService:
    run: TestRunContext
    url: str
    workspace_id: str
    control: Path
    root: Path
    process: DeveloperToolsPluginProcess

    @property
    def headers(self) -> dict[str, str]:
        return self.process.headers


@pytest.fixture
def terminal_service(integration_backend_port: int, integration_service_ports: TestFilePorts, monkeypatch: pytest.MonkeyPatch,
                     request: pytest.FixtureRequest, prepared_developer_tools_package: Path) -> Iterator[TerminalService]:
    with TestRunContext.from_test_file(Path(request.node.path)) as run:
        root = prepare_default_test_workspace(
            workspace_root=run.workspace_root / uuid4().hex,
            template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        )
        control = run.artifacts_dir / "control"
        control.mkdir(parents=True)
        (control / "log-parent").write_text("诊断writer的原生目录冲突", encoding="utf-8")
        with monkeypatch.context() as env:
            env.setenv("NODE_OPTIONS", f"--import={(Path.cwd() / 'tests/support/terminal_runtime/terminal_startup_failure.mjs').as_uri()}")
            env.setenv("BACKYARD_TEST_TERMINAL_CONTROL", str(control))
            process = start_developer_tools_plugin(
                plugin_id="terminal", backend_port=integration_service_ports.port(47), workspace_root=str(root), artifacts_dir=run.artifacts_dir,
                prepared_package_root=prepared_developer_tools_package,
            )
        service = TerminalService(run, process.http_url, process.workspace_id, control, root, process)
        try:
            yield service
        finally:
            try:
                stop_developer_tools_plugin(service.process)
            finally:
                # 失败收尾只停止本fixture观察到的精确实例，不替产品签回执或修改恢复状态。
                identities: list[dict[str, int | str]] = []
                if (control / "starts.jsonl").exists():
                    identities.extend(json.loads(line) for line in (control / "starts.jsonl").read_text().splitlines())
                if (control / "observed.json").exists():
                    identities.extend(json.loads((control / "observed.json").read_text()).values())
                for identity in identities:
                    if is_executing(identity):
                        os.kill(int(identity["pid"]), signal.SIGKILL)


async def wait_observed(control: Path) -> dict[str, dict[str, int | str]]:
    async with asyncio.timeout(8):
        while not (control / "observed.json").is_file():
            await asyncio.sleep(0.02)
    return json.loads((control / "observed.json").read_text())


def workload(control: Path, *, ignore_sigterm: bool = True) -> str:
    return f"""# gated-terminal-startup-cleanup
import json, os, signal
from pathlib import Path
control = Path({str(control)!r})
{"signal.signal(signal.SIGTERM, signal.SIG_IGN)" if ignore_sigterm else ""}
read_fd, write_fd = os.pipe()
child = os.fork()
if child == 0:
    os.close(read_fd)
    os.write(write_fd, b'ready')
    os.close(write_fd)
    while True:
        signal.pause()
os.close(write_fd)
assert os.read(read_fd, 5) == b'ready'
os.close(read_fd)
(control / 'workload.pending').write_text(json.dumps({{'pid': os.getpid(), 'child_pid': child}}))
(control / 'workload.pending').replace(control / 'workload.json')
while True:
    signal.pause()
"""
