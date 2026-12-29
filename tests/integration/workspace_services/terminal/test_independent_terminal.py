"""通过正式工具、Workspace owner 和 Gateway 核对独立命令的恢复边界。"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from app.agents.tools.terminal import (
    create_exec_command_tool,
    create_write_stdin_tool,
)
from app.services.business.workspace_resources.records import ThreadRef
from tests.harness.python.developer_tools_gateway import (
    DeveloperToolsGateway,
    developer_tools_gateway_for_workspace,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import integration_ports_for_file
from tests.support.terminal_runtime.attachment_shell import process_running
from tests.support.terminal_runtime.gateway_owner import (
    terminal_workspace_root_path as terminal_workspace_root_path,  # noqa: PLC0414
)
from tests.support.workspace_tool_runtime import (
    WorkspaceToolRuntime,
    workspace_tool_runtime,
)


@pytest.fixture
async def independent_workspace(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
    terminal_workspace_root_path: str, prepared_developer_tools_package: Path,
) -> AsyncIterator[tuple[WorkspaceToolRuntime, DeveloperToolsGateway]]:
    systemctl = shutil.which("systemctl")
    if sys.platform != "linux" or systemctl is None:
        pytest.skip("独立后台命令需要 Linux systemd 用户管理器")
    version = await asyncio.to_thread(
        subprocess.run,
        [systemctl, "--user", "show", "--property=Version", "--value"],
        check=False, capture_output=True, text=True, timeout=4,
    )
    match = re.match(r"\d+", version.stdout)
    if version.returncode or match is None or int(match[0]) < 254:
        pytest.skip("独立后台命令需要可用的 systemd 254 或更新版本的用户管理器")
    test_file = Path(request.node.path)
    run = TestRunContext.from_test_file(test_file).prepare()
    root = Path(terminal_workspace_root_path)
    home = run.backyard_home_for_node(request.node.nodeid)
    port = integration_ports_for_file(test_file).port(40)
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    async with developer_tools_gateway_for_workspace(
        workspace_root=root, artifacts_dir=run.artifacts_dir, gateway_port=port,
        backyard_home=home, plugin_id="terminal", prepared_package_root=prepared_developer_tools_package,
    ) as gateway:
        monkeypatch.setenv("BACKYARD_GATEWAY_URL", gateway.gateway_url)
        async with workspace_tool_runtime(root) as runtime:
            yield runtime, gateway


async def test_independent_command_survives_terminal_plugin_restart(independent_workspace) -> None:
    (container, session_id, context), gateway = independent_workspace
    owner = container.terminal_resource_owner
    execute = create_exec_command_tool(session_id, terminal_owner=owner, invocation_context=context)
    read = create_write_stdin_tool(session_id, terminal_owner=owner, invocation_context=context)
    async def stop(resource_id: str) -> None:
        current = await owner.get_resource(resource_id)
        revision = current["owner_revision"]
        assert type(revision) is int
        await owner.command(resource_id, action="stop", expected_revision=revision,
                            holder_id="request:independent-stop", operation_id="independent-stop")
    for options in ({"tty": True}, {"retention_scope": "thread"}):
        outcome = json.loads(await execute.ainvoke({
            "cmd": "touch forbidden", "lifetime": "independent", **options,
        }))
        assert outcome["submission"] == "not_dispatched"
    assert not (gateway.context.workspace_root / "forbidden").exists()
    managed = await execute.ainvoke({"cmd": "sleep 60", "retention_scope": "workspace", "yield_time_ms": 10})
    managed_id = managed["terminal_id"]
    managed_pid = int((await owner.get_resource(managed_id))["os_pid"])
    assert process_running(managed_pid)

    independent = await execute.ainvoke({
        "cmd": "test \"$(command -v rg)\" = \"$BACKYARD_TERMINAL_TOOLS_DIR/rg\" || exit 1; "
               "printf '1\n' >> launches; printf 'before\n'; "
               "while [ ! -f resume ]; do sleep .1; done; "
               "sleep 90 & echo $! > child_pid; printf 'after\n'; wait",
        "login": False, "lifetime": "independent", "yield_time_ms": 600,
    })
    rid = independent["terminal_id"]
    try:
        assert independent["output"].strip() == "before"
        old = await owner.get_resource(rid)
        root = gateway.context.workspace_root
        assert old["lifetime"] == "independent" and old["retention_scope"] == "workspace"
        pid = int(old["os_pid"])
        assert process_running(pid)

        await gateway.restart()
        recovered = await owner.get_resource(rid)
        assert (recovered["terminal_id"], recovered["os_pid"], recovered["status"]) == (rid, pid, "running")
        assert not process_running(managed_pid) and process_running(pid)
        assert (root / "launches").read_text() == "1\n"
        (root / "resume").touch()

        async with asyncio.timeout(8):
            while not (root / "child_pid").exists():
                await asyncio.sleep(0.05)
        child = int((root / "child_pid").read_text())
        assert process_running(child)
        prefix = await read.ainvoke({"session_id": rid, "chars": "forbidden"})
        assert json.loads(prefix)["submission"] == "not_dispatched"
        output = await read.ainvoke({"session_id": rid, "chars": "", "yield_time_ms": 600})
        assert output["output"].strip() == "after"
        await stop(rid)
        assert not process_running(pid) and not process_running(child)
        stopped = await owner.get_resource(rid, include_output=True)
        assert stopped["status"] == "terminated"
        assert stopped["reconciliation_status"] == "verified"
        assert "after" in stopped["buffer"]
    finally:
        current = await owner.get_resource(rid)
        if current["status"] in {"running", "creating"}:
            await stop(rid)


@pytest.mark.parametrize("lifetime", ["independent", "managed"])
async def test_lost_creation_receipt_recovers_completed_command(
    independent_workspace, monkeypatch: pytest.MonkeyPatch, lifetime: str,
) -> None:
    (container, session_id, context), gateway = independent_workspace
    owner = container.terminal_resource_owner
    execute = create_exec_command_tool(session_id, terminal_owner=owner, invocation_context=context)
    request = httpx.AsyncClient.request
    receipts = []

    async def lose_receipt(client, method, url, **kwargs):
        response = await request(client, method, url, **kwargs)
        if method == "POST" and response.request.url.path.endswith("/services/http/api/terminals"):
            response.raise_for_status()
            receipts.append(response.json()["data"]["terminal_id"])
            raise httpx.ReadTimeout("已收到创建回执，模拟响应丢失", request=response.request)
        return response

    with monkeypatch.context() as patch:
        patch.setattr(httpx.AsyncClient, "request", lose_receipt)
        result = json.loads(await execute.ainvoke({
            "cmd": "printf 'started\n' >> launch-receipt; printf 'recorded\n'; exit 37",
            "lifetime": lifetime, "retention_scope": "workspace", "login": False,
        }))
    assert result["submission"] == "unknown" and result["operation_id"] == "workspace-real-tool"
    rid, = receipts
    current = await owner.get_resource(rid, include_output=True)
    assert (current["status"], current["reconciliation_status"], current["exit_code"]) == ("completed", "verified", 37)
    assert current["buffer"].strip() == "recorded"
    assert (gateway.context.workspace_root / "launch-receipt").read_text() == "started\n"
    assert not owner._leases.leases_for_resource(rid)
    revision = current["owner_revision"]
    assert type(revision) is int
    binding = context.thread_binding
    assert binding is not None
    detached = await owner.command(
        rid, action="detach", expected_revision=revision, thread=ThreadRef(
            session_id=binding.session_id, thread_id=binding.thread_id,
        ), holder_id="request:independent-detach", operation_id="independent-detach",
    )
    revision = detached["owner_revision"]
    assert type(revision) is int
    await owner.command(rid, action="delete", expected_revision=revision,
                        holder_id="request:independent-delete", operation_id="independent-delete")
