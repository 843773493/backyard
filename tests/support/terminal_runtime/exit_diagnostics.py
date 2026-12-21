"""真实终端的 原生 PTY 退出与诊断故障装具。"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

import psutil
import pytest

from tests.harness.python.developer_tools_process import (
    DeveloperToolsPluginProcess,
    start_developer_tools_plugin,
    stop_developer_tools_plugin,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import TestFilePorts
from tests.support.workspaces import prepare_default_test_workspace

TerminalService = tuple[TestRunContext, DeveloperToolsPluginProcess, str, str, Path, Path, list[psutil.Process]]


@pytest.fixture
def terminal_service(integration_backend_port: int, integration_service_ports: TestFilePorts, monkeypatch: pytest.MonkeyPatch,
                     request: pytest.FixtureRequest, prepared_developer_tools_package: Path) -> Iterator[TerminalService]:
    with TestRunContext.from_test_file(Path(request.node.path)) as run:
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
            env.setenv("BACKYARD_TEST_TERMINAL_EXIT_CONTROL", str(control))
            process = start_developer_tools_plugin(
                plugin_id="terminal", backend_port=integration_service_ports.port(63), workspace_root=str(root), artifacts_dir=run.artifacts_dir,
                prepared_package_root=prepared_developer_tools_package,
            )
        tracked: list[psutil.Process] = []
        try:
            yield run, process, process.http_url, process.workspace_id, root, control, tracked
        finally:
            try:
                stop_developer_tools_plugin(process)
            finally:
                # 产品停止证明失败时才兜底回收本例已冻结创建时间的精确实例。
                for observed in tracked:
                    with suppress(psutil.NoSuchProcess):
                        if executing(observed):
                            observed.kill()


def executing(process: psutil.Process) -> bool:
    try:
        return process.is_running() and process.status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}
    except psutil.NoSuchProcess:
        return False
