"""两套独立 Gateway 和 Workspace。仅 SSH 隧道走回环，模型走精确回放。"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import commentjson
import httpx
import pytest
from backyard_process_runtime import bounded_command_args

from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support import target_gateway_network as network_fixture
from tests.support.api_helpers import (
    create_session,
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.model_stream.config import model_stream_replay
from tests.support.model_stream.debug_tool_calls import _tool_call
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file


def create_observed_backend():
    from tests.support.e2e_control.backend_app import app

    return network_fixture.ObservedHttp(app)


@pytest.fixture(autouse=True)
def management_replay(request, monkeypatch, integration_workspace_config_path):
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    endpoint = f"http://127.0.0.1:{integration_ports_for_file(run.test_file).port(10)}/v1"
    # 对端在每个用例开始时复制模块级 A 配置，不能把上次回放的凭据引用或待导入定义带给 B。
    original = Path(integration_workspace_config_path).read_bytes()
    request.addfinalizer(lambda: Path(integration_workspace_config_path).write_bytes(original))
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
                workspace["llm"]["providers"]["portable"] = {
                    "name": "跨端来源", "config_ref": "#/profiles/provider.primary",
                    "models": {"small": {"model": "portable-model", "config_ref": "context:provider/portable"}},
                }
                workspace["llm"]["model_plans"]["portable"] = {
                    "name": "跨端方案", "primary": {"provider_id": "portable", "model_id": "small"}, "fallbacks": [],
                }
                workspace["agents"]["portable"] = {
                    "name": "跨端助手", "model_plan_id": "portable", "instructions": {"system_prompt": "只做测试"},
                }
                options["asgi_app"] = f"{__name__}:create_observed_backend"
                options["env_overrides"].update(replay.environment, BACKYARD_TEST_MODEL_API_KEY="private-sync-test")
                path.write_text(json.dumps(config, ensure_ascii=False))
            elif getattr(request.node, "callspec", None) and request.node.callspec.params.get("layer") == "workspace_mutable_override":
                config["extends"] = "user:workspace_local"
                path.write_text(json.dumps(config, ensure_ascii=False))
            return start(**options)

        monkeypatch.setattr(network_fixture, "start_backend_process", controlled_backend)
        yield replay, endpoint


def _pair_target(network):
    a, _ = network.clients
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text())
    paired = a.post("/api/gateway/remote-gateways", json={
        "name": "导入目标", "host": "127.0.0.1", "port": 22, "username": "settings-import",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    }).raise_for_status().json()["data"]
    peer, = [item for item in paired["items"] if item["gateway_id"] == network.gateway_ids[1]]
    return peer


def test_workspace_management_controls_one_online_window(target_gateway_network, management_replay):
    network = target_gateway_network
    peer = _pair_target(network)
    context = network.context
    artifacts = context.artifacts_dir
    replay, endpoint = management_replay
    a, b = network.clients
    source = "/api/v1/config/sources/workspace_root_mutable_override"
    before = [client.get(source).raise_for_status().json()["data"]["file_digest"] for client in (a, b)]
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium
    # Playwright 的 Electron inspector 需要 Node，沿用原生打包装具的隔离方式。
    desktop = bool(os.getenv("BACKYARD_TEST_PACKAGED_ELECTRON"))
    driver = ["xvfb-run", "-a", "node"] if desktop else ["bun"]
    native = {"BACKYARD_SETTINGS_TEST_HOME": str(context.runtime_root_for_node("desktop") / "home")} if desktop else {}
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "330",
               "--", *driver, "tests/integration/clients/web/workspace_management.mjs"]
    directory = context.runtime_root_for_node("browser") / "added-project"
    directory.mkdir(parents=True)
    with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temp:
        process = subprocess.run(command, cwd=context.project_root, text=True, capture_output=True, timeout=345, check=False,
            env=os.environ | temp | replay.environment | native | {"PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                "BACKYARD_MANAGEMENT_SCENE": json.dumps({"url": str(a.base_url), "endpoint": endpoint + "/chat/completions",
                    "artifacts": str(artifacts), "workspace": network.workspace_id, "directory": str(directory)})})
    (artifacts / "browser.log").write_text(process.stdout + process.stderr)
    assert not process.returncode, process.stderr
    assert before == [client.get(source).raise_for_status().json()["data"]["file_digest"] for client in (a, b)]
    evidence = json.loads((artifacts / "browser-result.json").read_text())
    assert evidence["task"] and len(evidence["planned"]) == 14
    record = json.loads((replay.artifacts / f"{evidence['planned'][-1]}.json").read_text())
    messages = [message for message in record["request"]["messages"] if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in messages] == [
        "discover", "clients", "ambiguous", "current", "gone", "wrong", "ui", "verify", "unsupported", "create", "connection", "navigate", "release",
    ]
    assert "workbench_ui" in messages[0]["content"]
    results = {message["tool_call_id"]: json.loads(message["content"])["result"] for message in messages[1:]}
    assert results["clients"]["total"] == 2
    assert results["ambiguous"]["state"] == "ambiguous"
    assert results["current"]["state"] == "ambiguous"
    assert results["gone"]["state"] == "unavailable"
    assert results["wrong"] == {"state": "denied", "reason": "existing_view_not_requested",
                                 "operation_id": results["wrong"]["operation_id"]}
    assert results["ui"] == ["isolated", "dispatched", "expired_control", "closed", "conflict"]
    assert results["verify"]["effective"] is False
    assert results["unsupported"]["state"] == ("opened" if desktop and evidence["updates"] else "unsupported")
    created = results["create"]
    assert created["state"] == "created" and created["gateway_id"] == network.gateway_ids[0], created
    assert created["workspace_id"] != network.workspace_id
    assert (directory / ".bkyd").is_dir()
    operations = [json.loads(line) for line in network.observation_paths["gateway-a"].read_text().splitlines()]
    creation, = [row for row in operations if row["method"] == "POST" and row["path"] == "/api/gateway/managed-workspaces"]
    assert creation["status"] == 200 and creation["response_request_id"]
    assert results["connection"] == ["已连接", "user_action_required", "unsupported"]
    assert results["navigate"]["state"] == "opened" and results["navigate"]["mode"] == "existing"
    assert evidence["takeover"] and evidence["idleRequests"] == []
    assert results["release"]["state"] == "opened"
    assert peer["gateway_id"] == network.gateway_ids[1]
    assert not any(row["method"] in {"DELETE", "PUT", "PATCH"} and "remote-gateways" in row["path"]
                   for row in operations)
    assert "private-sync-test" not in str(messages)
    if desktop and not evidence["updates"]:
        updated = json.loads((replay.artifacts / f"{evidence['updatePlan'][-1]}.json").read_text())
        message, = [m for m in updated["request"]["messages"] if m.get("tool_call_id") == "updates"]
        assert "private-source" not in message["content"]
        denied, mode, receipts, controls = json.loads(message["content"])["result"]
        assert evidence["updateTask"] and (denied, mode) == ("denied", "isolated")
        assert [row["state"] for row in receipts] == ["idle", "available", "ready"]
        assert receipts[-1]["operation"] == receipts[1]["operation"] == "test-operation"
        assert "重启并安装" not in controls and "编辑更新来源" not in controls


@pytest.mark.parametrize("layer", ["workspace_root_mutable_override", "workspace_mutable_override"])
async def test_settings_import_without_window(target_gateway_network, management_replay, layer):
    network = target_gateway_network
    _, b = network.clients
    peer = _pair_target(network)
    target = {"gateway_id": peer["gateway_id"], "workspace_id": peer["workspace_id"], "source_key": layer,
              "gateway_connection_id": peer["remote_gateways"][0]["gateway_connection_id"]}
    code = f'''async def settings(name, args):
    response = await call("invoke_extension_tool", {{"tool_name": name, "arguments": args}})
    return response["result"]
catalog = await settings("search_settings", {{"domain":"definitions", "query":"portable"}})
proposal = await settings("preview_settings", {{"definition_import":{{
    "source":catalog["source"], "source_revision":catalog["source_revision"],
    "items":[item["id"] for item in catalog["items"]], "destination":{target!r}
}}}})
if "preview_id" in proposal:
    result = await settings("apply_settings", {{"preview_id":proposal["preview_id"]}})
else:
    result = None
[catalog, proposal, result]'''
    output = await _run_settings(network, management_replay, code, "把跨端方案和助手配置导入指定来源")
    catalog, proposal, result = output["result"]
    assert {item["id"] for item in catalog["items"]} == {
        "providers/portable", "providers/portable/small", "model_plans/portable", "agents/portable",
    }
    assert proposal["credentials_transferred"] is False
    assert set(proposal["additions"]) == {item["id"] for item in catalog["items"]}
    assert result["saved"] and result["gateway_id"] == peer["gateway_id"]
    path = "/api/v1/config/sources/" + layer
    document = b.get(path).raise_for_status().json()["data"]
    assert "BACKYARD_TEST_MODEL_API_KEY" not in document["jsonc"] and "private-sync-test" not in document["jsonc"]
    assert document["source_effective"]["agents"]["portable"]["model_plan_id"] == "portable"
    assert document["source_effective"]["llm"]["providers"]["portable"]["models"]["small"]["model"] == "portable-model"
    writes = [json.loads(line) for line in network.observation_paths["backend-b"].read_text().splitlines()]
    assert len([item for item in writes if item["method"] == "PUT" and item["path"] == path]) == 1


async def test_gateway_fields_without_window(target_gateway_network, management_replay):
    network = target_gateway_network
    peer = _pair_target(network)
    target = {"gateway_id": peer["gateway_id"], "scope": "gateway",
              "gateway_connection_id": peer["remote_gateways"][0]["gateway_connection_id"]}
    code = f'''async def settings(name, args):
    response = await call("invoke_extension_tool", {{"tool_name": name, "arguments": args}})
    return response["result"]
first = await settings("search_settings", {{"domain":"field","query":"/logging","limit":1,"target":{target!r}}})
more = first["sources"]["gateway"]["next_action"]["arguments"]
second = await settings("search_settings", more)
path = "/logging/runtime/pretty"
catalog = await settings("search_settings", {{"domain":"field","query":path,"target":{target!r}}})
row = catalog["items"][0]
args = row["next_action"]["arguments"]
before = await settings("read_settings", args)
value = before["items"][0]["effective"]
proposal = await settings("preview_settings", {{"target":args["target"],"fields":{{path:not value}}}})
result = await settings("apply_settings", {{"preview_id":proposal["preview_id"]}})
after = await settings("read_settings", {{"domain":"field","target":args["target"],"identity":path}})
[row, before, proposal, result, after, first["items"][0]["id"], second["items"][0]["id"], more["target"]]'''
    output = await _run_settings(network, management_replay, code, "只在指定 Gateway 切换日志格式并核实")
    row, before, proposal, receipt, after, first, second, continued = output["result"]
    assert first != second
    assert row["id"] == "/logging/runtime/pretty"
    selected = {**target, "source_key": before["source_key"]}
    assert row["next_action"]["arguments"]["target"] == proposal["target_info"] == continued == selected
    assert receipt["saved"] and receipt["gateway_id"] == after["gateway_id"] == peer["gateway_id"]
    assert after["items"][0]["saved"] is not before["items"][0]["effective"]
    assert after["items"][0]["origins"][0]["source_key"] == selected["source_key"]
    for role, log in network.observation_paths.items():
        observed = [json.loads(line) for line in log.read_text().splitlines()]
        writes = [item for item in observed if item["method"] == "PUT" and "/config/sources/" in item["path"]]
        if role == "gateway-b":
            assert len(writes) == 1 and writes[0]["status"] == 200
        if role.startswith("backend"):
            assert not writes and not any(item["path"].endswith("/fields") for item in observed)


async def _run_settings(network, management_replay, code, prompt):
    a, _ = network.clients
    replay, endpoint = management_replay
    model = "browser-chat-tool-loop-stub"
    async with httpx.AsyncClient(base_url=a.base_url, headers=a.headers, timeout=30, trust_env=False) as client:
        session = await create_session(client, "无窗口设置")
        thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]
        interactions = []
        for index, delta in enumerate((
            {"tool_calls": [_tool_call(call_index=0, name="run_code", arguments={"code": code})]}, {"content": "已核对回执"},
        )):
            interactions.append(build_cassette(
                asset_id=f"import-{index}", model=model, url=endpoint + "/chat/completions",
                frames=chat_completion_frames(response_id=f"chatcmpl-import-{index}", model=model,
                    deltas=({"role": "assistant", **delta},), finish_reason="stop" if index else "tool_calls"),
            ).raw["interactions"][0])
        _, last = replay.control.plan_model_calls(session, thread, interactions)
        accepted = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": prompt}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        opened = await wait_for_opened_message(client, accepted.raise_for_status().json()["data"])
        await wait_for_job_done(client, opened["job_id"])
    record = json.loads((replay.artifacts / f"{last}.json").read_text())
    message, = [m for m in record["request"]["messages"] if m["role"] == "tool"]
    assert "private-sync-test" not in message["content"]
    output = json.loads(message["content"])
    assert output["status"] == "success", output
    return output
