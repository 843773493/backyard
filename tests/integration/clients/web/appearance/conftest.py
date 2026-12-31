"""外观回归共用的实际工作区和 Workbench 构建。"""
from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.ports import integration_ports_for_file
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.workspaces import (
    clear_test_provider_api_keys,
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@pytest.fixture
def theme_workbench_assets(request: pytest.FixtureRequest) -> Path:
    prepared = os.getenv("BACKYARD_SOURCE_WEB_ASSETS")
    return source_workbench_assets(request, prepared)


@pytest.fixture
def theme_preview_backend(request: pytest.FixtureRequest, integration_workspace_config_path: str,
) -> Iterator[tuple[Path, str, ModelStreamReplay]]:
    import commentjson

    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    backend_port, model_port, gateway_port = (ports.port(offset) for offset in (0, 10, 20))
    workspace = prepare_default_test_workspace(workspace_root=context.workspace_root / "theme-ui",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        shared_skill_root=Path.cwd() / "resources/skills", fresh_identity=True)
    configuration_path = install_test_workspace_config(workspace_root=workspace,
        config_path=Path(integration_workspace_config_path), schema_path=Path.cwd() / "configs/workspace_schema.jsonc")
    configuration = commentjson.loads(configuration_path.read_text())
    clear_test_provider_api_keys(configuration)
    configuration["profiles"]["provider.primary"]["settings"]["model_options"].update({
        "endpoint": f"http://127.0.0.1:{model_port}/v1", "api_key": "${BACKYARD_TEST_MODEL_API_KEY}",
        "custom_llm_provider": "openai",
    })
    settings = configuration["settings"]["workspace"]
    if "bundled_workspace_team" in request.fixturenames:
        request.getfixturevalue("bundled_workspace_team")(context.backyard_home_for_node(request.node.nodeid))
        settings["plugins"] = {"runtime": {"entries": [
            {"package_id": "backyard.team", "package_version": "@bundled", "plugin_id": "team", "enabled": True},
        ]}}
    settings["llm"]["providers"]["primary"]["models"]["default"]["model"] = "theme-preview"
    settings["llm"]["model_plans"]["default"]["fallbacks"] = []
    for agent in settings["agents"].values():
        tools = agent.get("tools", {})
        if "custom" in tools:
            tools["custom"] = []
    settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = f"http://127.0.0.1:{gateway_port}"
    configuration_path.write_text(json.dumps(configuration) + "\n")
    with model_stream_replay(context.artifacts_dir, runtime_root=context.runtime_root_for_node("model"),
        business_assertion="theme-real-composer-and-message-surfaces") as replay:
        backend = start_backend_process(workspace_root=str(workspace), port=backend_port,
            log_name="theme-preview-backend", asgi_app="tests.support.e2e_control.backend_app:app",
            backyard_home=context.backyard_home_for_node(request.node.nodeid), env_overrides={**replay.environment,
            "BACKYARD_TEST_MODEL_API_KEY": "theme-isolated-model-key", "BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{gateway_port}"})
        try:
            yield workspace, f"http://127.0.0.1:{backend.port}", replay
        finally:
            close_backend_process(backend)
