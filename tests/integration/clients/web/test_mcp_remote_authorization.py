"""复用原 Web 授权场景，通过真实 SSH 联邦把回调交给远端工作区。"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.mounted_workspaces import MountedWorkspace
from configs.runtime import read_jsonc_object
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式 Workbench 构建装具
)
from tests.support.communication.federation import open_communication_triad
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.mcp.authorization import (
    discovery_plan as discovery_plan,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 原 MCP handler
)
from tests.support.mcp.oauth_server import (
    oauth_endpoint_factory as oauth_endpoint_factory,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.web_authorization import (
    mcp_browser_runner as mcp_browser_runner,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.web_authorization import verify_web_authorization
from tests.support.model_stream.config import model_stream_replay
from tests.support.ports import integration_ports_for_file


@pytest.fixture
def product_case(request: pytest.FixtureRequest):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(context.test_file)
    boundary = request.param

    @asynccontextmanager
    async def start(secure, sibling, *, web, gateway_environment):
        assert web is True

        def prepare(node_context, model_port, gateway_port):
            workspace = prepare_communication_workspace(node_context, model_port, gateway_port)
            path = workspace / ".boxteam/workspace.jsonc"
            payload = read_jsonc_object(path)
            workspace_settings = payload["settings"]["workspace"]
            workspace_settings["llm"] = {"providers": {"control-replay": {
                "config_ref": "#/profiles/provider.control-replay",
                "models": {"default": {"model": "control-replay-model", "config_ref": "context:provider/control-replay"}},
            }}}
            payload["profiles"]["provider.control-replay"] = {
                "extends": "context:workspace",
                "settings": {"model_options": {"endpoint": "https://opencode.ai/zen/v1", "api_key": "",
                    "custom_llm_provider": "openai",
                    "api_mode": {"protocol": "chat_completions", "model_info": {"supports_function_calling": True},
                                 "supports_reasoning": {"reasoning_content": False}}}},
            }
            agents = workspace_settings["agents"]
            assert isinstance(agents, dict)
            workspace_settings["llm"]["model_plans"] = {"default": {
                "name": "默认方案", "primary": {"provider_id": "control-replay", "model_id": "default"}, "fallbacks": [],
            }}
            tools = agents["default"].setdefault("tools", {})
            tools["custom"] = [{"tool_id": "connections.manage"}]
            workspace_settings["mcp"] = {"servers": {"schema": {
                "enabled": True, "transport": "streamable_http", "url": sibling.url,
            }}}
            if node_context.workspace_root.parent.name == "b":
                workspace_settings["mcp"]["servers"]["secure"] = secure.configuration(
                    redirect_uri=f"http://127.0.0.1:{ports.port(1)}/mcp-oauth-callback.html",
                )
            workspace_settings["context"] = {"resource_activation": {
                "default_boundary": boundary, "overrides": {"mcp_tool_catalog": boundary},
            }}
            path.write_text(json.dumps(payload), encoding="utf-8")
            return workspace

        with model_stream_replay(
            context.artifacts_dir / "model-replay", runtime_root=context.runtime_root_for_node(request.node.nodeid),
            business_assertion="mcp-remote-gateway-web-authorization",
        ) as replay:
            async with open_communication_triad(
                context, prepare, ports=ports, backend_asgi_app="tests.support.e2e_control.backend_app:app",
                backend_environment={**replay.environment, "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
                gateway_environment=gateway_environment,
            ) as nodes:
                hub, target = nodes["a"], nodes["b"]
                listing = await hub.client.get("/api/gateway/workspaces")
                assert listing.status_code == 200, listing.text
                owners = {(item["gateway_id"], item["workspace_id"]): item for item in listing.json()["data"]["items"]}
                remote = owners[target.gateway_id, target.workspace_id]
                assert remote["connection_kind"] == "remote_gateway"
                owner = {"gateway_id": target.gateway_id, "workspace_id": target.workspace_id}
                selected_headers = {"X-BoxTeam-Target-Gateway-Id": target.gateway_id,
                                    "X-BoxTeam-Workspace-Id": target.workspace_id}
                activated = await hub.client.post(
                    f"/api/gateway/workspaces/{target.workspace_id}/activate", headers=selected_headers,
                )
                assert activated.status_code == 200, activated.text
                assert activated.json()["data"]["active_workspace"] == owner
                hub.client.headers.update(selected_headers)
                case = SimpleNamespace(context=context, mount=MountedWorkspace(target.workspace_id, target.workspace))
                yield hub.client, replay, case

                operations = await target.client.get("/api/v1/mcp/connection-operations")
                assert operations.status_code == 200, operations.text
                assert operations.json()["target"] == {"kind": "workspace", **owner}
                operation, = operations.json()["data"]
                assert operation["status"] == "succeeded"
                for name in ("a", "c"):
                    node = nodes[name]
                    local_headers = {"X-BoxTeam-Target-Gateway-Id": node.gateway_id,
                                     "X-BoxTeam-Workspace-Id": node.workspace_id}
                    absent = await nodes[name].client.get(
                        f"/api/v1/mcp/connection-operations/{operation['operation_id']}", headers=local_headers,
                    )
                    assert absent.status_code == 404, absent.text
                    assert not list((nodes[name].workspace / ".boxteam/credentials/mcp-oauth").glob("*.json"))
                assert len(list((target.workspace / ".boxteam/credentials/mcp-oauth").glob("*.json"))) == 1
                secrets = [secure.authorizations[0]["code"], secure.authorizations[0]["state"], secure.access_token, secure.refresh_token]
                for name, node in nodes.items():
                    for log_root in (node.workspace / ".boxteam/logs", context.artifacts_dir / f"gateway-{name}"):
                        for path in log_root.rglob("*.log"):
                            content = path.read_text(errors="replace")
                            assert all(secret not in content for secret in secrets), path.name
                (context.artifacts_dir / "remote-owner.json").write_text(json.dumps({
                    "boundary": boundary, "hub_gateway_id": hub.gateway_id, "owner": owner,
                    "operation_id": operation["operation_id"], "credential_owner_only": True,
                }, indent=2))
    return start


@pytest.mark.parametrize("product_case", ["turn", "model_call"], indirect=True)
async def test_remote_gateway_callback_reaches_original_workspace(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan, mcp_browser_runner, web_workbench_assets,
):
    await verify_web_authorization(
        product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan, mcp_browser_runner, web_workbench_assets,
    )
