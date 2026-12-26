"""两套独立 Gateway 和 Workspace。仅 SSH 隧道走回环，模型走精确回放。"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import commentjson
import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support import target_gateway_network as network_fixture
from tests.support.model_stream.config import model_stream_replay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file


@pytest.fixture(autouse=True)
def management_replay(request, monkeypatch, integration_workspace_config_path):
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    endpoint = f"http://127.0.0.1:{integration_ports_for_file(run.test_file).port(10)}/v1"
    start = network_fixture.start_backend_process
    with model_stream_replay(run.artifacts_dir, runtime_root=run.runtime_root_for_node(request.node.nodeid),
                             business_assertion="workspace-management-sync") as replay:
        def controlled_backend(**options):
            path = Path(options["workspace_root"]) / ".bkyd/workspace.jsonc"
            config = commentjson.loads(path.read_text())
            workspace = config["settings"]["workspace"]
            if options["log_name"] == "backend-a":
                # 双端装具已经复制相同 UUID 的独立工作区，只有发起端包含待同步的定义。
                assert path == Path(integration_workspace_config_path)
                workspace["agents"]["default"]["tools"].pop("custom", None)
                workspace["agents"]["sync-proof"] = {"name": "双端验收", "model_plan_id": "default",
                                                      "instructions": {"system_prompt": "仅在目标保存"}}
                config["profiles"]["provider.primary"]["settings"]["model_options"].update({
                    "endpoint": endpoint, "custom_llm_provider": "openai", "api_key": "${BACKYARD_TEST_MODEL_API_KEY}",
                })
                workspace["llm"]["providers"]["primary"]["models"]["default"]["model"] = "browser-chat-tool-loop-stub"
                workspace["llm"]["model_plans"]["default"]["fallbacks"] = []
                workspace["llm"]["providers"]["sync-origin"] = {
                    "config_ref": "#/profiles/provider.primary", "name": "同名连接",
                    "models": {"only": {"model": "portable-model", "config_ref": "context:provider/sync-origin"}},
                }
                workspace["llm"]["model_plans"]["sync-plan"] = {
                    "name": "跨端新方案", "primary": {"provider_id": "sync-origin", "model_id": "only"},
                }
                options["asgi_app"] = "tests.support.e2e_control.backend_app:app"
                options["env_overrides"].update(replay.environment, BACKYARD_TEST_MODEL_API_KEY="private-sync-test")
            else:
                config["extends"] = "user:workspace_local"
                workspace["llm"]["providers"]["primary"]["name"] = "同名连接"
            path.write_text(json.dumps(config, ensure_ascii=False))
            return start(**options)

        monkeypatch.setattr(network_fixture, "start_backend_process", controlled_backend)
        yield replay, endpoint


def test_sync_to_selected_gateway(target_gateway_network, management_replay):
    network = target_gateway_network
    context = network.context
    artifacts = context.artifacts_dir
    replay, endpoint = management_replay
    a, b = network.clients
    topology = json.loads((artifacts / "topology.json").read_text())
    connections = []
    for name in ("第一条连接", "第二条连接"):
        directory = a.post("/api/gateway/remote-gateways", json={
            "name": name, "host": "127.0.0.1", "port": 22, "username": f"management-{len(connections)}",
            "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
        }).raise_for_status().json()["data"]
        target, = [item for item in directory["items"] if item["gateway_id"] == network.gateway_ids[1]]
        connections.append(next(c["gateway_connection_id"] for c in target["remote_gateways"]
                                if c["gateway_connection_id"] not in connections))
    source = "/api/v1/config/sources/workspace_root_mutable_override"
    before = a.get(source).raise_for_status().json()["data"]["file_digest"]
    assert "sync-proof" not in b.get(source).raise_for_status().json()["data"]["jsonc"]
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "330",
               "--", "bun", "tests/integration/clients/web/workspace_management.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temp:
        process = subprocess.run(command, cwd=context.project_root, text=True, capture_output=True, timeout=345, check=False,
            env=os.environ | temp | replay.environment | {"PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                "BACKYARD_MANAGEMENT_SCENE": json.dumps({"url": str(a.base_url), "endpoint": endpoint + "/chat/completions",
                    "artifacts": str(artifacts), "gateway": network.gateway_ids[1], "workspace": network.workspace_id,
                    "connection": connections[1]})})
    (artifacts / "browser.log").write_text(process.stdout + process.stderr)
    assert not process.returncode, process.stderr
    assert before == a.get(source).raise_for_status().json()["data"]["file_digest"]
    saved = commentjson.loads(b.get(source).raise_for_status().json()["data"]["jsonc"])
    assert "sync-proof" in saved["settings"]["workspace"]["agents"]
    assert saved["profiles"]["provider.primary"]["settings"]["model_options"]["api_key"] == "${OPENCODE_ZEN_API_KEY}"
    shared = "/api/v1/config/sources/workspace_mutable_override"
    document = b.get(shared).raise_for_status().json()["data"]
    config = commentjson.loads(document["jsonc"])
    llm = config["settings"]["workspace"]["llm"]
    assert llm["model_plans"]["sync-plan"]["primary"]["provider_id"] == "sync-origin"
    profile = llm["providers"]["sync-origin"]["config_ref"].removeprefix("#/profiles/")
    assert config["profiles"][profile]["settings"]["model_options"]["api_key"] == ""
    receipts = json.loads((artifacts / "browser-result.json").read_text())["results"]
    assert len({receipt["operation_id"] for receipt in receipts}) == 3
    for receipt in receipts:
        path = shared if receipt["scope"] == "backend" else source
        confirmed = b.get(path, params={"idempotency_key": receipt["operation_id"]}).raise_for_status().json()["data"]
        assert confirmed["edit"]["idempotency_key"] == receipt["operation_id"]
        assert confirmed["edit"]["source_saved"]
