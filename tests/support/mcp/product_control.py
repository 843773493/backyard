"""Gateway、Workspace 与模型回放共用的 MCP 控制装具。"""

from __future__ import annotations

import asyncio
import json
import shutil
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from configs.installer import install_workspace_configuration
from configs.runtime import read_jsonc_object
from tests.support.gateway_config import prepare_test_home
from tests.support.mcp.config_recovery import (
    prepare_recovery_workspace,
)
from tests.support.model_stream.config import model_stream_replay
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)


@pytest.fixture
def product_workspace(request: pytest.FixtureRequest):
    context, mount = prepare_recovery_workspace(request)
    return SimpleNamespace(context=context, mount=mount)


@pytest.fixture
def product_case(request: pytest.FixtureRequest, product_workspace, free_tcp_port_factory):
    case = product_workspace
    backend_port, gateway_port = free_tcp_port_factory(), free_tcp_port_factory()

    @asynccontextmanager
    async def start(secure, sibling, *, boundary="turn", startup_mount=None, backend_processes=None, tool_restrictions=None, confirmation_required=None, web=False, gateway_environment=None, oauth_redirect_uri=None, backend_app="tests.support.e2e_control.backend_app:app", sealed_call_timeout_seconds=None):
        home = case.context.backyard_home_for_node(f"mcp-product-gateway:{case.mount.workspace_id}")
        prepare_test_home(home, force=True)
        path = case.mount.workspace_root / ".bkyd/workspace.jsonc"
        payload = read_jsonc_object(install_workspace_configuration(workspace_root=case.mount.workspace_root))
        workspace_settings = payload["settings"].setdefault("workspace", {})
        workspace_settings["mcp"] = {"servers": {
            "schema": {"enabled": True, "transport": "streamable_http", "url": sibling.url},
            "secure": secure.configuration(redirect_uri=oauth_redirect_uri or f"http://127.0.0.1:{gateway_port}/mcp-oauth-callback.html") if web else secure.configuration(),
        }}
        if sealed_call_timeout_seconds is not None:
            workspace_settings["mcp"]["supervision"] = {"sealed_call_timeout_seconds": sealed_call_timeout_seconds}
        workspace_settings["context"] = {"resource_activation": {"default_boundary": boundary, "overrides": {"mcp_tool_catalog": boundary}}}
        workspace_settings["llm"] = {
            "providers": {
                "control-replay": {
                    "config_ref": "#/profiles/provider.control-replay",
                    "models": {"default": {"model": "control-replay-model", "config_ref": "context:provider/control-replay"}},
                }
            }
        }
        payload.setdefault("profiles", {})["provider.control-replay"] = {
            "extends": "context:workspace", "settings": {"model_options": {
                "endpoint": "https://opencode.ai/zen/v1", "api_key": "", "custom_llm_provider": "openai",
                "api_mode": {"protocol": "chat_completions", "model_info": {"supports_function_calling": True},
                             "supports_reasoning": {"reasoning_content": False}},
            }},
        }
        default = workspace_settings.setdefault("agents", {}).setdefault("default", {})
        workspace_settings["llm"]["model_plans"] = {"default": {
            "name": "默认方案", "primary": {"provider_id": "control-replay", "model_id": "default"}, "fallbacks": [],
        }}
        default["model_plan_id"] = "default"
        default.setdefault("tools", {})["custom"] = [{"tool_id": "connections.manage"}]
        if tool_restrictions is not None:
            default["tools"].setdefault("policy", {})["restrictions"] = tool_restrictions
        if confirmation_required is not None:
            default["tools"]["confirmation_required"] = confirmation_required
        gateway_url = f"http://127.0.0.1:{gateway_port}"
        workspace_settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = gateway_url
        path.write_text(json.dumps(payload), encoding="utf-8")
        with model_stream_replay(
            case.context.artifacts_dir / "model-replay", runtime_root=case.context.runtime_root_for_node(request.node.nodeid),
            business_assertion="mcp-first-authorization-local-control",
        ) as replay:
            owned_backends = backend_processes if backend_processes is not None else []
            gateway = await asyncio.to_thread(
                start_gateway_process, workspace_root=case.mount.workspace_root,
                default_backend_url=f"http://127.0.0.1:{backend_port}", port=gateway_port,
                backyard_home=home,
                artifacts_dir=case.context.artifacts_dir / "gateway",
                extra_env=gateway_environment or {},
            )
            try:
                backend = await asyncio.to_thread(
                    start_backend_process, workspace_root=str(case.mount.workspace_root), port=backend_port,
                    log_name="mcp-local-control", asgi_app=backend_app,
                    startup_mount=startup_mount,
                    backyard_home=home, refresh_user_configuration=False,
                    env_overrides={**replay.environment, "BACKYARD_GATEWAY_URL": gateway_url},
                )
                owned_backends.append(backend)
                async with httpx.AsyncClient(
                    base_url=gateway_url, timeout=30,
                    headers={**LOCAL_TOKEN_HEADERS, "X-Workspace-ID": case.mount.workspace_id},
                ) as client:
                    async with asyncio.timeout(60):
                        while True:
                            result = await client.get("/api/v1/health")
                            if result.status_code != 503 or result.json().get("detail", {}).get("code") != "workspace_starting":
                                result.raise_for_status()
                                break
                            await asyncio.sleep(0.2)
                    yield client, replay, case
            finally:
                try:
                    for owned in reversed(owned_backends):
                        await asyncio.to_thread(close_backend_process, owned)
                    shutil.copytree(case.mount.workspace_root / ".bkyd/logs", case.context.artifacts_dir / "backend-logs")
                finally:
                    await asyncio.to_thread(close_gateway_process, gateway)
    return start
