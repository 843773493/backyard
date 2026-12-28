"""为真实通信和联邦装具准备带确定性模型回放的工作区。"""

import json
from pathlib import Path

import commentjson

from tests.harness.python.run_context import TestRunContext
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


def prepare_communication_workspace(
    context: TestRunContext, model_port: int, gateway_port: int, *, fresh_identity: bool = False,
) -> Path:
    workspace = prepare_default_test_workspace(
        workspace_root=context.workspace_root,
        fresh_identity=fresh_identity,
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace",
    )
    config_path = install_test_workspace_config(
        workspace_root=workspace, config_path=context.project_root / "configs/tests/workspace/default.jsonc",
        schema_path=context.project_root / "configs/workspace_schema.jsonc",
    )
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    workspace_settings = config["settings"]["workspace"]
    workspace_settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = f"http://127.0.0.1:{gateway_port}"
    provider = workspace_settings["llm"]["providers"]["primary"]
    config["profiles"]["provider.primary"]["settings"]["model_options"] = {
        "endpoint": f"http://127.0.0.1:{model_port}/v1",
        "api_key": "", "custom_llm_provider": "openai",
        "api_mode": {"protocol": "chat_completions", "model_info": {
            "supports_function_calling": True, "supports_reasoning": True,
        }, "supports_reasoning": {"reasoning_content": True}},
    }
    provider["models"]["default"]["model"] = "e2e-stub-model"
    workspace_settings["llm"]["model_plans"]["default"]["fallbacks"] = []
    for agent in workspace_settings["agents"].values():
        agent.setdefault("execution", {})["require_delegated_report"] = False
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return workspace
