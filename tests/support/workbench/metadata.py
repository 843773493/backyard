"""Web 与 Electron 共用的工作区初始化、Gateway 和模型回放装具。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

import commentjson
import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式模块产物
)
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
    wait_for_gateway_json,
)
from tests.support.workspaces import (
    clear_test_provider_api_keys,
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@pytest.fixture(autouse=True)
def metadata_web_assets(monkeypatch: pytest.MonkeyPatch, web_workbench_assets: Path) -> None:
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(web_workbench_assets))


@pytest.fixture
async def metadata_case(
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay]]:
    options = getattr(request, "param", {})
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    gateway_port = ports.port(20)
    provider_port = ports.port(10)
    (context.artifacts_dir / "port-allocation.json").write_text(
        json.dumps({"gateway": gateway_port, "provider": {"port": provider_port, "transport": "model_stream_replay"}})
        + "\n", encoding="utf-8",
    )
    workspace = prepare_default_test_workspace(
        workspace_root=context.workspace_root / context.run_root.name / context.runtime_root_for_node(request.node.nodeid).name / "metadata",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
    )
    (workspace / ".bkyd/workspace-identity.json").unlink(missing_ok=True)
    config_path = install_test_workspace_config(
        workspace_root=workspace, config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    config = commentjson.loads(config_path.read_text())
    clear_test_provider_api_keys(config, endpoint=f"http://127.0.0.1:{provider_port}/v1")
    settings = config["settings"]["workspace"]
    settings["llm"]["model_plans"]["default"]["fallbacks"] = []
    if options.get("responses"):
        settings["llm"]["providers"]["primary"]["models"]["default"]["model"] = "fixture-responses"
        config["profiles"]["provider.primary"]["settings"]["model_options"]["api_mode"] = {
            "protocol": "responses", "model_info": {"supports_function_calling": True, "supports_reasoning": True},
            "supports_reasoning": {"reasoning_items": {"summary": True, "encrypted_content": True}},
        }
    if options.get("name_suggestions", False):
        settings["agents"]["default"]["derived_tasks"] = {
            "session_naming": {"suggestion": {"enabled": True, "model_plan_id": "default"}},
        }
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    with model_stream_replay(
        context.artifacts_dir, runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="metadata-and-unregistered-native-directory-without-model-call",
    ) as provider:
        gateway = await asyncio.to_thread(
            start_gateway_process, workspace_root=workspace, default_backend_url=None, port=gateway_port,
            backyard_home=context.backyard_home_for_node(request.node.nodeid), artifacts_dir=context.artifacts_dir / "gateway",
            extra_env=provider.environment,
            asgi_app=options.get("gateway_app", "app.gateway.main:app"),
        )
        try:
            await asyncio.to_thread(
                wait_for_gateway_json, f"http://127.0.0.1:{gateway_port}/api/v1/workspace",
                LOCAL_TOKEN_HEADERS["X-Local-Token"], gateway.process,
                lambda response: isinstance(response.get("data"), dict) and bool(response["data"].get("workspace_id")),
                timeout_seconds=45,
            )
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway_port}", headers=LOCAL_TOKEN_HEADERS, timeout=90) as client:
                yield client, context, workspace, provider
        finally:
            await asyncio.to_thread(close_gateway_process, gateway)


async def metadata_data(client: httpx.AsyncClient, path: str):
    response = await client.get(path)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert response.headers["X-Request-ID"] == payload["request_id"]
    return payload["data"]
