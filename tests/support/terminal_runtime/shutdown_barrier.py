"""真实终端的就绪屏障、关闭信号及清理装具。"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from collections.abc import Iterator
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

TerminalService = tuple[TestRunContext, DeveloperToolsPluginProcess, str, str, Path, Path]


@pytest.fixture
def terminal_service(
    integration_backend_port: int, integration_service_ports: TestFilePorts, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
    prepared_developer_tools_package: Path,
) -> Iterator[TerminalService]:
    with TestRunContext.from_test_file(Path(request.node.path)) as run:
        root = prepare_default_test_workspace(
            workspace_root=run.workspace_root / uuid4().hex,
            template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        )
        control = run.artifacts_dir / "control"
        control.mkdir(parents=True)
        node = shutil.which("node")
        assert node is not None
        with monkeypatch.context() as env:
            env.setenv("NODE_OPTIONS", f"--import={(Path.cwd() / 'tests/support/terminal_runtime/terminal_start_barrier.mjs').as_uri()}")
            env.setenv("BACKYARD_TEST_TERMINAL_CONTROL", str(control))
            process = start_developer_tools_plugin(
                plugin_id="terminal", backend_port=integration_service_ports.port(46), workspace_root=str(root), artifacts_dir=run.artifacts_dir,
                prepared_package_root=prepared_developer_tools_package,
            )
        try:
            yield run, process, process.http_url, process.workspace_id, control, root
        finally:
            (control / "release").touch()
            try:
                stop_developer_tools_plugin(process)
            finally:
                # Manager正常退出沿既有合同保留PTY；只回收本fixture记录的精确进程实例。
                script = """
import {readFile} from 'node:fs/promises';
import {terminateProcessTree} from '@backyard/plugin-sdk/process-lifecycle';
let raw;
try { raw = await readFile(process.argv[1], 'utf8'); } catch (error) { if (error.code !== 'ENOENT') throw error; }
for (const line of (raw ?? '').trim().split('\\n').filter(Boolean)) {
  const identity = JSON.parse(line);
  const result = await terminateProcessTree(identity);
  console.log(JSON.stringify({ identity, result }));
}
"""
                result = subprocess.run([node, "--input-type=module", "-e", script, str(control / "starts.jsonl")],
                                        cwd=prepared_developer_tools_package, capture_output=True,
                                        text=True, timeout=15, check=False)
                (run.artifacts_dir / "cleanup.stdout.raw").write_text(result.stdout)
                (run.artifacts_dir / "cleanup.stderr.raw").write_text(result.stderr)
                assert result.returncode == 0, result.stderr


async def wait_file(path: Path) -> str:
    async with asyncio.timeout(8):
        while not path.is_file():
            await asyncio.sleep(0.02)
        return path.read_text()


async def wait_diagnostic(run: TestRunContext, process: subprocess.Popen[str], marker: str) -> str:
    async with asyncio.timeout(8):
        while True:
            diagnostics = "\n".join(file.read_text() for file in run.artifacts_dir.glob("terminal-plugin-*.stderr.log"))
            if marker in diagnostics:
                return diagnostics
            assert process.poll() is None, diagnostics
            await asyncio.sleep(0.02)
