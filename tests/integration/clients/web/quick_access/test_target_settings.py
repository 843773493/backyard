"""默认 Agent 来源命令经过正式 Workbench、真实 Gateway 与来源 writer。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import commentjson
import httpx
import pytest
from boxteam_process_runtime import bounded_command_args

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.workbench.metadata import (
    metadata_case as metadata_case,  # noqa: PLC0414
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@pytest.fixture(autouse=True)
def metadata_web_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    assets = source_workbench_assets(request, os.getenv("BOXTEAM_SOURCE_WEB_ASSETS"))
    monkeypatch.setenv("BOXTEAM_WEB_ASSETS", str(assets))


async def test_default_agent_source_command_preserves_owner_and_source(
    request: pytest.FixtureRequest,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
) -> None:
    client, context, workspace, provider = metadata_case
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "默认 Agent 来源验收需要 Chromium"
    other = prepare_default_test_workspace(
        workspace_root=workspace.with_name("target-settings-B"),
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace", fresh_identity=True,
    )
    install_test_workspace_config(workspace_root=other, config_path=workspace / ".boxteam/workspace.jsonc",
                                  schema_path=context.project_root / "configs/workspace_schema.jsonc")
    result_path = context.artifacts_dir / "target-settings.json"
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "150", "--",
               "node", "tests/integration/clients/web/quick_access/target_settings.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            env={**os.environ, **temporary, "BOXTEAM_BROWSER_BASE_URL": str(client.base_url).rstrip("/"),
                 "BOXTEAM_BROWSER_RESULT_PATH": str(result_path), "BOXTEAM_SETTINGS_OTHER_WORKSPACE": str(other),
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
            capture_output=True, text=True, timeout=165, check=False)
    (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
        "command": command, "exit_code": completed.returncode,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = json.loads(result_path.read_text())
    assert result["phase"] == "complete" and result["pageErrors"] == []
    assert result["cancelledTargetWithoutWrite"] and result["cancelledSourceWithoutWrite"]
    assert result["readonlyWithoutWrite"]
    assert result["enteredAgentFormAndEditedDraft"] and result["savedToFrozenOwner"]
    assert result["unknownSaveResolvedByOriginalKey"]
    assert result["appliedStatusShown"]
    assert result["forbiddenWrites"] == []
    text = (workspace / ".boxteam/workspace.jsonc").read_text()
    assert text.startswith("// 原来源注释：经来源 API 保存\n")
    config = commentjson.loads(text)
    other_config = commentjson.loads((other / ".boxteam/workspace.jsonc").read_text())
    assert config["settings"]["workspace"]["default_agent"] == "reviewer", "Agent 表单改动经原来源保存"
    assert {
        name: profile["settings"]["model_options"].get("api_key") for name, profile in config["profiles"].items()
    } == {
        name: profile["settings"]["model_options"].get("api_key") for name, profile in other_config["profiles"].items()
    }, "脱敏投影不能覆盖原秘密"
    assert other_config["settings"]["workspace"]["default_agent"] == "default"
    with provider.control._condition:
        calls = {key: count for key, count in provider.control._counters.items() if key.startswith("model_call/")}
    assert calls == {}, "设置来源管理不能触发 Agent 模型请求"
