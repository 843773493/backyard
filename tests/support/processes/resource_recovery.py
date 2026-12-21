"""资源 owner 的真实运行进程、崩溃屏障和隔离挂载。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
from collections.abc import AsyncIterator
from contextlib import ExitStack
from pathlib import Path

import pytest

from app.core.mounted_workspaces import MountedWorkspace
from app.core.workspace_identity import load_or_create_workspace_id
from tests.harness.python.developer_tools_gateway import (
    developer_tools_gateway_for_workspace,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import integration_ports_for_file
from tests.support.processes.scope import register_test_process
from tests.support.processes.workspace import terminate_process


def _startup_mount(workspace: Path) -> MountedWorkspace:
    """子进程只使用当前 Gateway；资源服务不暴露本机直连地址。"""
    return MountedWorkspace(load_or_create_workspace_id(workspace), workspace)


def _publish_barrier(path: Path, identity: dict[str, object]) -> None:
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(identity), encoding="utf-8")
    pending.replace(path)


def _spawn(
    stack: ExitStack, command: list[str], *, cwd: Path, logs: Path,
) -> subprocess.Popen[str]:
    logs.parent.mkdir(parents=True, exist_ok=True)
    stdout = stack.enter_context(logs.with_suffix(".stdout.log").open("w"))
    stderr = stack.enter_context(logs.with_suffix(".stderr.log").open("w"))
    process = subprocess.Popen(command, cwd=cwd, stdout=stdout, stderr=stderr, text=True)
    cleanup = lambda: terminate_process(process)
    stack.callback(cleanup)
    register_test_process(process, cleanup)
    return process


def _assert_force_terminated(process: subprocess.Popen[str]) -> None:
    exit_code = process.wait(timeout=10)
    if os.name == "nt":
        # Windows 的 Popen.kill() 使用 TerminateProcess，退出码不编码 POSIX signal。
        assert exit_code != 0
    else:
        assert exit_code == -signal.SIGKILL


@pytest.fixture
async def resource_processes(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
    monkeypatch: pytest.MonkeyPatch,
    prepared_developer_tools_package: Path,
) -> AsyncIterator[tuple[Path, Path]]:
    project = Path.cwd().resolve()
    workspace = Path(integration_workspace_root_path)
    runtime = TestRunContext.from_test_file(Path(request.node.path)).runtime_root_for_node(request.node.nodeid)
    runtime.mkdir(parents=True, exist_ok=True)
    temporary = runtime / "tmp"
    temporary.mkdir(exist_ok=True)
    for name in ("TMPDIR", "TMP", "TEMP"):
        monkeypatch.setenv(name, str(temporary))
    ports = integration_ports_for_file(Path(request.node.path))
    monkeypatch.setenv("PYTHONPATH", str(project))
    monkeypatch.setenv("BACKYARD_PROJECT_ROOT", str(project))
    home = TestRunContext.from_test_file(Path(request.node.path)).backyard_home_for_node(request.node.nodeid)
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    async with developer_tools_gateway_for_workspace(
        workspace_root=workspace,
        artifacts_dir=TestRunContext.from_test_file(Path(request.node.path)).artifacts_dir,
        gateway_port=ports.port(40), backyard_home=home,
        prepared_package_root=prepared_developer_tools_package,
        plugin_id="terminal", companion_plugin_ids=("browser",),
    ) as plugin:
        monkeypatch.setenv("BACKYARD_GATEWAY_URL", plugin.gateway_url)
        yield workspace, runtime
