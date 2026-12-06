"""准备使用统一模型回放的独立工作区。"""

import json
from pathlib import Path

import commentjson

from tests.harness.python.run_context import TestRunContext
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


def prepare_source_workspace(
    context: TestRunContext, port: int, *, delegated_report: bool = False,
    workspace_template: str = "default_test_workspace",
    model_protocol: str = "chat_completions",
    fallback_protocol: str | None = None,
) -> Path:
    workspace = prepare_default_test_workspace(
        workspace_root=context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces" / workspace_template,
    )
    config_path = install_test_workspace_config(
        workspace_root=workspace,
        config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    workspace_settings = config["settings"]["workspace"]
    for provider_id, provider in workspace_settings["llm"]["providers"].items():
        profile_name = provider["config_ref"].removeprefix("#/profiles/")
        profile = config["profiles"][profile_name]
        if "auth" in profile["settings"]["model_options"]:
            continue
        protocol = fallback_protocol if provider_id == "backup_1" and fallback_protocol else model_protocol
        profile["settings"]["model_options"] = {
            "endpoint": f"http://127.0.0.1:{port}/v1",
            "api_key": "${BOXTEAM_E2E_MODEL_KEY}", "custom_llm_provider": "openai",
            "api_mode": {"protocol": protocol, "model_info": {
                "supports_function_calling": True, "supports_reasoning": True,
            }, **({"supports_reasoning": {"reasoning_content": True}} if protocol == "chat_completions" else {})},
        }
        provider["models"]["default"]["model"] = "e2e-stub-model"
    workspace_settings.setdefault("runtime", {}).setdefault("agent", {}).setdefault("run", {})["mode"] = "team"
    workspace_settings["llm"]["model_plans"]["default"].update(
        primary={"provider_id": "primary", "model_id": "default"},
        fallbacks=[{"provider_id": "backup_1", "model_id": "default"}] if fallback_protocol else [],
    )
    for agent in workspace_settings["agents"].values():
        agent["model_plan_id"] = "default"
        agent.setdefault("execution", {})["require_delegated_report"] = delegated_report
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return workspace
