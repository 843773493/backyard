"""Provider／Agent 表单经正式 Workbench、Gateway 和原来源 writer 保存。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    InstructionEvent,
)
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.mcp.plugin_lifecycle import McpPluginCase
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin_async
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS
from tests.support.target_gateway_network import TargetGatewayNetwork


@pytest.fixture(autouse=True)
def entity_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    prepared = os.getenv("BACKYARD_ENTITIES_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))


def _pair_user_data(network: TargetGatewayNetwork, client: httpx.Client, target: int, name: str, username: str) -> dict:
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
    remote = network.gateway_ids[target]

    def connections():
        directory = client.get("/api/gateway/management/gateways").raise_for_status().json()["data"]
        return {row["gateway_connection_id"] for row in directory["items"] if row["gateway_id"] == remote}

    before = connections()
    client.post("/api/gateway/remote-gateways", json={
        "name": name, "host": "127.0.0.1", "port": 22, "username": username,
        "private_key_path": topology["private_key"], "remote_gateway_port": network.clients[target].base_url.port,
    }).raise_for_status()
    connection, = connections() - before
    return {"gateway_id": remote, "connection_id": connection}


async def _run_browser(case: McpPluginCase | TargetGatewayNetwork, script: str, **options: object) -> dict:
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable, "管理表单验收需要 Chromium"
    command = ["node", f"tests/integration/clients/web/{script}"]
    if isinstance(case, TargetGatewayNetwork):
        client, gateway = case.clients[0], case.gateway_ids[0]
        if "remote" not in options:
            options["remote"] = _pair_user_data(case, client, 1, "开发机 B", "user-data")
    else:
        client, gateway = case.client, case.gateway_id
    with chromium_temporary_environment(case.context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
        # 完整流程跨多次保存和重载；单步仍由浏览器超时约束。
        result = await asyncio.to_thread(subprocess.run, command, cwd=case.context.project_root,
            capture_output=True, check=False, timeout=300,
            env={**os.environ, **temporary, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                 "BACKYARD_BROWSER_ARTIFACTS": str(case.context.artifacts_dir), "BACKYARD_ENTITIES_FIXTURE": json.dumps({
                     "baseUrl": str(client.base_url), "gatewayId": gateway, "workspaceId": case.workspace_id, **options})})
    (case.context.artifacts_dir / "browser.stdout.raw").write_bytes(result.stdout)
    (case.context.artifacts_dir / "browser.stderr.raw").write_bytes(result.stderr)
    (case.context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": result.returncode}) + "\n")
    assert result.returncode == 0, f"{result.stderr.decode('utf-8', errors='replace')}\n{case.context.artifacts_dir}"
    observed = json.loads((case.context.artifacts_dir / "result.json").read_bytes())
    assert observed["phase"] == "completed"
    assert observed["pageErrors"] == []
    return observed


@pytest.mark.parametrize("mcp_plugin_case", ["user:workspace_local"], indirect=True, ids=["explicit-user-chain"])
async def test_configuration_entities_use_original_source_model(mcp_plugin_case: McpPluginCase, request: pytest.FixtureRequest) -> None:
    case = mcp_plugin_case
    # 本场景首次请求直接读取工作区，仅等待原目标明确的启动回执。
    async with asyncio.timeout(60):
        while True:
            health = await case.client.get("/api/v1/health")
            detail = health.json().get("detail") if health.status_code == 503 else None
            if not (isinstance(detail, dict) and detail.get("code") == "workspace_starting"
                    and detail.get("workspace_id") == case.workspace_id and detail.get("gateway_id") == case.gateway_id):
                health.raise_for_status()
                break
            await asyncio.sleep(0.2)
    observed = await _run_browser(case, "configuration_entities.mjs")
    secret = observed["namedSecret"]
    home = case.context.backyard_home_for_node(request.node.nodeid)
    vault = home / "state/gateway/credentials/secrets/vault.json"
    assert b"integration-secret-" not in vault.read_bytes()
    # 重启真实 Gateway 和所属后端，再核对同一稳定 ID、修订和可解密性。
    await asyncio.to_thread(case.restart_gateway)
    keys = await case.client.get("/api/gateway/secrets")
    keys.raise_for_status()
    restored = next(item for item in keys.json()["data"]["items"] if item["id"] == secret["id"])
    assert restored == secret
    resolved = await case.client.post("/api/gateway/internal/secrets/resolve", json={
        "gateway_id": case.gateway_id, "uses": [{"id": secret["id"], "binding": secret["bindings"][0]}],
    })
    resolved.raise_for_status()
    value = resolved.json()["data"]["items"][secret["id"]]
    assert value["revision"] == 4 and value["value"].endswith("-rotated")
    (case.context.artifacts_dir / "secret-restart.json").write_text(json.dumps({
        "metadata": restored, "decrypted_after_restart": True, "request_id": resolved.json()["request_id"],
    }, ensure_ascii=False) + "\n")


@pytest.mark.parametrize("mcp_plugin_case", ["user:workspace_local"], indirect=True, ids=["explicit-user-chain"])
async def test_configuration_entities_create_codex_provider(mcp_plugin_case: McpPluginCase) -> None:
    await _run_browser(mcp_plugin_case, "configuration_entities_codex.mjs")


@pytest.mark.parametrize("mcp_plugin_case", ["user:workspace_local"], indirect=True, ids=["management"])
async def test_workbench_management_layout(mcp_plugin_case: McpPluginCase) -> None:
    case = mcp_plugin_case
    if os.getenv("BACKYARD_ENTITIES_CONTRAST") == "1":
        archive = case.context.artifacts_dir / "alpine-lake.zip"
        await asyncio.to_thread(subprocess.run, ["bun", "scripts/plugins/pack-alpine-lake.mjs", "--output", str(archive)],
            cwd=case.context.project_root, check=True, timeout=60)
        await install_plugin_async(lambda path, data: case.client.post(path, json=data),
            gateway_id=case.gateway_id, path=str(archive))
    await _run_browser(case, "management_layout.mjs")


@pytest.mark.parametrize("mcp_plugin_case", ["user:workspace_local"], indirect=True, ids=["credentials"])
async def test_configuration_credentials_two_workbenches(mcp_plugin_case: McpPluginCase) -> None:
    await _run_browser(mcp_plugin_case, "configuration_credentials.mjs")


@pytest.fixture
def user_data_network(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> TargetGatewayNetwork:
    monkeypatch.setenv("BACKYARD_RUNTIME_CONTROL_TOKEN", LOCAL_TOKEN_HEADERS["X-Local-Token"])
    return request.getfixturevalue("target_gateway_network")


async def test_workbench_user_data_settings(user_data_network: TargetGatewayNetwork) -> None:
    network = user_data_network
    client = network.clients[0]
    alternate = _pair_user_data(network, client, 1, "开发机 B", "user-data-alternate")
    sessions = []
    headers = {"X-Backyard-Target-Gateway-Id": network.gateway_ids[0], "X-Backyard-Workspace-Id": network.workspace_id}
    for title in ("共享观察一", "共享观察二"):
        session = client.post("/api/v1/sessions", headers=headers, json={"title": title, "agent_id": "default"})
        sessions.append(session.raise_for_status().json()["data"]["session_id"])
    await _run_browser(network, "configuration_user_data.mjs", alternate=alternate, sessions=sessions)
    # 另一个窗口仍观察时，切会话、进入其他分类和重新连接不应复制 A→B 的指令流。
    rows = [json.loads(line) for line in network.observation_paths["gateway-b"].read_text().splitlines()]
    streams = [row for row in rows if row["path"] == InstructionEvent.path and row["sender_gateway_id"] == network.gateway_ids[0]]
    assert len(streams) == 1 and streams[0]["status"] == 200, streams


async def test_workbench_user_data_import(user_data_network: TargetGatewayNetwork) -> None:
    """从配置端预览并复制到所选远端，核对逐项确认、丢回执和原件保留。"""
    local, remote = user_data_network.gateway_homes
    for home, text in ((local, "本机指令原件"), (remote, "目标已有指令")):
        (home / "AGENTS.md").write_text(text, encoding="utf-8")
    skill = Path("skills/panel-example/SKILL.md")
    (local / skill).parent.mkdir(parents=True, exist_ok=True)
    content = "---\nname: panel-example\ndescription: Import test\n---\n本机技能原件"
    (local / skill).write_text(content, encoding="utf-8")
    client = user_data_network.clients[0]
    client.post("/api/gateway/agent-memory/writes/0123456789abcdef0123456789abcdef",
                headers={"X-Backyard-Target-Gateway-Id": user_data_network.gateway_ids[0]},
                json={"action": "create", "audience": "home", "text": "面板手工记忆"}).raise_for_status()
    await _run_browser(user_data_network, "configuration_user_import.mjs")
    assert (local / "AGENTS.md").read_text(encoding="utf-8") == "本机指令原件"
    assert (remote / "AGENTS.md").read_text(encoding="utf-8") == "编辑后的目标指令"
    assert (local / skill).read_text(encoding="utf-8") == (remote / skill).read_text(encoding="utf-8") == content


def create_slow_user_data_peer():
    """只延迟 B 的首次指令管理请求，消费端配置、观察、连接和后续写入均为真实链路。"""
    from tests.support.target_gateway_network import create_gateway_app

    app = create_gateway_app()
    delayed = False

    async def serve(scope, receive, send):
        nonlocal delayed
        if (not delayed and scope["type"] == "http" and scope["method"] == "GET"
                and scope["path"] == "/api/gateway/user-data/owned-files" and scope["query_string"] == b"kind=instructions"):
            delayed = True
            await asyncio.sleep(18)
        await app(scope, receive, send)

    return serve


@pytest.fixture
def slow_user_data_network(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> TargetGatewayNetwork:
    from tests.support import target_gateway_network as support

    launch = support.start_gateway_process

    def start(**options):
        if "BACKYARD_TEST_TARGET_LOOPBACK_SSH" not in options["extra_env"]:
            options["asgi_app"] = __name__ + ":create_slow_user_data_peer"
        return launch(**options)

    monkeypatch.setattr(support, "start_gateway_process", start)
    return request.getfixturevalue("user_data_network")


async def test_workbench_user_data_timeout(slow_user_data_network: TargetGatewayNetwork) -> None:
    local, remote = slow_user_data_network.gateway_homes
    (local / "AGENTS.md").write_text("消费端原件", encoding="utf-8")
    assert not (remote / "AGENTS.md").exists()
    await _run_browser(slow_user_data_network, "configuration_user_timeout.mjs")
    assert (local / "AGENTS.md").read_text(encoding="utf-8") == "消费端原件"
    assert not (remote / "AGENTS.md").exists()
