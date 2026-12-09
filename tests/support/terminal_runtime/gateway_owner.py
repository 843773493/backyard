"""真实 Gateway Terminal 与 Workspace 工具 owner 的集成装具。"""

from __future__ import annotations

import os
import signal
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
if (entry.split(path.sep).slice(-3).join('/') === 'terminal/server/backend.js') {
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
    elif startup_mode is not None:
        if sys.platform != "linux":
            pytest.skip("真实 Linux forkpty 启动退出与 SID 后代核实")
        if startup_mode == "missing":
            monkeypatch.setenv("SHELL", "./missing-native-shell")
        else:
            shell = root / "startup-shell"
            shell.write_text(
                "#!/bin/sh\ntrap '' HUP\n"
                + ("sleep 600 </dev/null >/dev/null 2>&1 &\nIFS= read -r child_stat < /proc/$!/stat\nprintf '%s\\n' \"$child_stat\" > startup-child.stat\n"
                   if startup_mode == "orphan" else "")
                + "IFS= read -r root_stat < /proc/$$/stat\nprintf '%s\\n' \"$root_stat\" > startup-root.stat\nexit 13\n",
                encoding="utf-8",
            )
            shell.chmod(0o700)
            monkeypatch.setenv("SHELL", "./startup-shell")
    port = integration_ports_for_file(Path(request.node.path)).port(40)
    home = run.boxteam_home_for_node(request.node.nodeid)
    monkeypatch.setenv("BOXTEAM_HOME", str(home))
    try:
        async with developer_tools_gateway_for_workspace(
            workspace_root=root, artifacts_dir=run.artifacts_dir,
            gateway_port=port, boxteam_home=home,
            plugin_id="terminal",
            prepared_package_root=prepared_developer_tools_package,
        ) as plugin:
            monkeypatch.setenv("BOXTEAM_GATEWAY_URL", plugin.gateway_url)
            async with workspace_tool_runtime(root) as runtime:
                yield runtime
    finally:
        # 失败的候选也必须回收本例子进程；按原生启动标记核身份，不能杀复用 PID。
        for marker in root.glob("startup-*.stat"):
            original = marker.read_text()
            pid = int(original.split(" ", 1)[0])
            stat_path = Path(f"/proc/{pid}/stat")
            if stat_path.exists():
                current = stat_path.read_text().rsplit(") ", 1)[1].split()
                expected = original.rsplit(") ", 1)[1].split()
                if current[19] == expected[19] and current[0] not in {"Z", "X"}:
                    os.kill(pid, signal.SIGKILL)
