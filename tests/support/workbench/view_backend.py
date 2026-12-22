"""会话视图与附件恢复复用的真实 Backend 和受控模型回放。"""

from __future__ import annotations

import json
from collections.abc import Generator
from pathlib import Path

import commentjson
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式 Workbench 产物
)
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.ports import integration_ports_for_file
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)


@pytest.fixture(scope="module")
def browser_backend(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
) -> Generator[tuple[str, Path, ModelStreamReplay], None, None]:
    port_block = integration_ports_for_file(Path(request.node.fspath))
    workspace_root = Path(integration_workspace_root_path).resolve()
    config_path = Path(integration_workspace_config_path)
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    workspace_settings = config["settings"]["workspace"]
    provider = workspace_settings["llm"]["providers"]["primary"]
    config["profiles"]["provider.primary"]["settings"]["model_options"] = {
        "endpoint": f"http://127.0.0.1:{port_block.port(10)}/v1",
         "api_key": "",
        "custom_llm_provider": "openai",
        "api_mode": {"protocol": "chat_completions", "model_info": {
            "supports_function_calling": True, "supports_reasoning": True,
        }, "supports_reasoning": {"reasoning_content": True}},
    }
    provider["models"]["default"]["model"] = "e2e-stub-model"
    workspace_settings["llm"]["model_plans"]["default"]["fallbacks"] = []
    config_path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with model_stream_replay(
        context.run_root / "artifacts" / "model-replay", runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="browser-view-isolation-and-real-background-result-notification",
    ) as replay:
        backend = start_backend_process(
            workspace_root=str(workspace_root),
            port=port_block.port(0),
            log_name="browser-view-backend",
            asgi_app="tests.support.e2e_control.backend_app:app",
            env_overrides={**replay.environment, "BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{port_block.port(20)}"},
        )
        try:
            yield f"http://127.0.0.1:{backend.port}", workspace_root, replay
        finally:
            close_backend_process(backend)
