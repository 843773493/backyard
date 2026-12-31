"""真实 Gateway Terminal 与 Workspace 工具 owner 的集成装具。"""

from __future__ import annotations

import os
import shlex
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest

from tests.harness.python.developer_tools_gateway import (
    developer_tools_gateway_for_workspace,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import integration_ports_for_file
from tests.support.terminal_runtime.startup_failure import workload
from tests.support.workspace_tool_runtime import (
    WorkspaceToolRuntime,
    workspace_tool_runtime,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@pytest.fixture
def terminal_workspace_root_path(
    integration_workspace_root_path: str,
    integration_config_path: str,
) -> str:
    """每例启动完整 runtime，不能继承另一例手工准入留下的执行状态。"""
    project = Path.cwd()
    root = prepare_default_test_workspace(
        workspace_root=Path(integration_workspace_root_path) / uuid4().hex,
        template_root=project / "tests/fixtures/workspaces/default_test_workspace",
        shared_skill_root=project / "resources/skills",
    )
    install_test_workspace_config(
        workspace_root=root, config_path=Path(integration_config_path),
        schema_path=project / "configs/workspace_schema.jsonc",
    )
    return str(root)


@pytest.fixture
async def terminal_runtime(
    request: pytest.FixtureRequest,
    terminal_workspace_root_path: str,
    monkeypatch: pytest.MonkeyPatch,
    prepared_developer_tools_package: Path,
) -> AsyncIterator[WorkspaceToolRuntime]:
    root = Path(terminal_workspace_root_path)
    startup_mode = getattr(request, "param", None)
    run = TestRunContext.from_test_file(Path(request.node.path))
    if startup_mode == "capacity":
        preload = run.runtime_root_for_node(request.node.nodeid) / "terminal-capacity.mjs"
        preload.parent.mkdir(parents=True, exist_ok=True)
        preload.write_text("""
import { existsSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const entry = process.argv[1] ?? '';
if (entry.split(path.sep).slice(-3).join('/') === 'terminal/server/entry.js') {
  const { TerminalManager, MAX_ACTIVE_EXECUTIONS_PER_WORKSPACE } = await import(
    pathToFileURL(path.join(path.dirname(entry), 'terminalManager.js'))
  );
  const check = TerminalManager.prototype.ensureExecutionCapacity;
  TerminalManager.prototype.ensureExecutionCapacity = function () {
    if (!existsSync(path.join(this.workspaceRoot, 'terminal-capacity-full'))) return check.call(this);
    // 只为真实容量检查补足背景占用，不启动或持久化另外 63 个 PTY。
    const records = this.terminalsById;
    records.values = function* () {
      yield* Map.prototype.values.call(this);
      for (let i = 1; i < MAX_ACTIVE_EXECUTIONS_PER_WORKSPACE; i += 1) yield { status: 'running' };
    };
    try { return check.call(this); }
    finally { delete records.values; }
  };
}
""", encoding="utf-8")
        previous = os.environ.get("NODE_OPTIONS", "")
        monkeypatch.setenv("NODE_OPTIONS", f"{previous} --import={preload.as_uri()}".strip())
    elif startup_mode == "missing":
        if sys.platform != "linux":
            pytest.skip("真实 Linux 原生启动错误")
        monkeypatch.setenv("SHELL", "./missing-native-shell")
    elif startup_mode == "before-ready":
        if sys.platform != "linux":
            pytest.skip("真实 Linux PTY 创建后、就绪前故障")
        control = run.runtime_root_for_node(request.node.nodeid) / "terminal-startup-control"
        control.mkdir(parents=True)
        (control / "mode").write_text("stop-succeeds", encoding="utf-8")
        shell = root / "gated-terminal-startup-cleanup"
        shell.write_text("#!/bin/sh\nexec " + shlex.join([
            sys.executable, "-c", workload(control, ignore_sigterm=False),
        ]) + "\n", encoding="utf-8")
        shell.chmod(0o700)
        preload = Path.cwd() / "tests/support/terminal_runtime/terminal_startup_failure.mjs"
        monkeypatch.setenv("SHELL", str(shell))
        monkeypatch.setenv("NODE_OPTIONS", f"{os.environ.get('NODE_OPTIONS', '')} --import={preload.as_uri()}".strip())
        monkeypatch.setenv("BACKYARD_TEST_TERMINAL_CONTROL", str(control))
    port = integration_ports_for_file(Path(request.node.path)).port(40)
    home = run.backyard_home_for_node(request.node.nodeid)
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    async with developer_tools_gateway_for_workspace(
        workspace_root=root, artifacts_dir=run.artifacts_dir,
        gateway_port=port, backyard_home=home,
        plugin_id="terminal",
        prepared_package_root=prepared_developer_tools_package,
    ) as plugin:
        monkeypatch.setenv("BACKYARD_GATEWAY_URL", plugin.gateway_url)
        async with workspace_tool_runtime(root, gateway_id=plugin.gateway_id) as runtime:
            yield runtime
