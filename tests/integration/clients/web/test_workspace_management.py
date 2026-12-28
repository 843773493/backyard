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
                             business_assertion="workspace-management-entry") as replay:
        def controlled_backend(**options):
            path = Path(options["workspace_root"]) / ".bkyd/workspace.jsonc"
            config = commentjson.loads(path.read_text())
            workspace = config["settings"]["workspace"]
            if options["log_name"] == "backend-a":
                assert path == Path(integration_workspace_config_path)
                workspace["agents"]["default"]["tools"].pop("custom", None)
                config["profiles"]["provider.primary"]["settings"]["model_options"].update({
                    "endpoint": endpoint, "custom_llm_provider": "openai", "api_key": "${BACKYARD_TEST_MODEL_API_KEY}",
                })
                workspace["llm"]["providers"]["primary"]["models"]["default"]["model"] = "browser-chat-tool-loop-stub"
                workspace["llm"]["model_plans"]["default"]["fallbacks"] = []
                options["asgi_app"] = "tests.support.e2e_control.backend_app:app"
                options["env_overrides"].update(replay.environment, BACKYARD_TEST_MODEL_API_KEY="private-sync-test")
                path.write_text(json.dumps(config, ensure_ascii=False))
            return start(**options)

        monkeypatch.setattr(network_fixture, "start_backend_process", controlled_backend)
        yield replay, endpoint


def test_workspace_management_returns_entry_without_waiting_for_user(target_gateway_network, management_replay):
    network = target_gateway_network
    context = network.context
    artifacts = context.artifacts_dir
    replay, endpoint = management_replay
    a, b = network.clients
    source = "/api/v1/config/sources/workspace_root_mutable_override"
    before = [client.get(source).raise_for_status().json()["data"]["file_digest"] for client in (a, b)]
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "330",
               "--", "bun", "tests/integration/clients/web/workspace_management.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temp:
        process = subprocess.run(command, cwd=context.project_root, text=True, capture_output=True, timeout=345, check=False,
            env=os.environ | temp | replay.environment | {"PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                "BACKYARD_MANAGEMENT_SCENE": json.dumps({"url": str(a.base_url), "endpoint": endpoint + "/chat/completions",
                    "artifacts": str(artifacts), "workspace": network.workspace_id})})
    (artifacts / "browser.log").write_text(process.stdout + process.stderr)
    assert not process.returncode, process.stderr
    assert before == [client.get(source).raise_for_status().json()["data"]["file_digest"] for client in (a, b)]
    evidence = json.loads((artifacts / "browser-result.json").read_text())
    assert len(evidence["planned"]) == 6
    for planned in evidence["planned"]:
        _, followup = planned["calls"]
        record = json.loads((replay.artifacts / f"{followup}.json").read_text())
        result, = [message["content"] for message in record["request"]["messages"]
                   if message["role"] == "tool" and message["tool_call_id"] == planned["id"]]
        assert "user_action_required" in result and "请本人" in result
        if planned["action"].startswith("sync_"):
            assert "导入配置" in result and "凭据" in result
        assert "private-sync-test" not in result
