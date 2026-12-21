"""真实空窗口 Profile、隔离工作区和旧浏览器文件保留。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.workbench.metadata import (
    metadata_case as metadata_case,  # noqa: PLC0414
)
from tests.support.workbench.metadata import (
    metadata_data,
)
from tests.support.workspaces import prepare_default_test_workspace


def _protected_command(context: TestRunContext, command: list[str], seconds: int) -> list[str]:
    return [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304",
            "--timeout-seconds", str(seconds), "--", *command]


@pytest.fixture(autouse=True)
def metadata_web_assets(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    assets = source_workbench_assets(request, os.getenv("BACKYARD_CONFIGURATION_WEB_ASSETS"))
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))


async def _owned_data(client: httpx.AsyncClient, path: str, owner: dict[str, str]) -> dict:
    response = await client.get(path, headers={
        "X-Backyard-Target-Gateway-Id": owner["gatewayId"], "X-Backyard-Workspace-Id": owner["workspaceId"],
    })
    assert response.status_code == 200, response.text
    payload = response.json()
    assert response.headers["X-Request-ID"] == payload["request_id"]
    return payload


@pytest.mark.asyncio
async def test_empty_window_real_profile_and_normal_close(
    request: pytest.FixtureRequest,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
) -> None:
    client, context, workspace, provider = metadata_case
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "配置缓存页面验收需要 Chromium"
    runtime = context.runtime_root_for_node(request.node.nodeid)
    other = prepare_default_test_workspace(
        workspace_root=context.workspace_root / context.run_root.name / runtime.name / "configuration-B",
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace",
    )
    (other / ".bkyd/workspace-identity.json").unlink(missing_ok=True)
    shutil.copyfile(workspace / ".bkyd/workspace.jsonc", other / ".bkyd/workspace.jsonc")
    # 两个普通业务文件内容冲突；Workbench 的实际设置只来自 Profile。
    for target, font_size in ((workspace, 17), (other, 23)):
        (target / ".vscode").mkdir(exist_ok=True)
        (target / ".vscode/settings.json").write_text(
            json.dumps({"editor.fontSize": font_size, "files.autoSave": "off"}, indent=2) + "\n",
            encoding="utf-8",
        )
    registered = await client.post("/api/gateway/managed-workspaces", json={
        "root_path": str(other), "name": "ConfigurationCache B",
    })
    assert registered.status_code == 200, registered.text
    assert registered.headers["X-Request-ID"] == registered.json()["request_id"]
    workspaces = await metadata_data(client, "/api/gateway/workspaces")
    active = workspaces["active_workspace"]
    second = next(item for item in workspaces["items"] if item["name"] == "ConfigurationCache B")
    owners = {}
    initialization = {}
    for label, item in (("A", active), ("B", second)):
        owner = {"gatewayId": item["gateway_id"], "workspaceId": item["workspace_id"]}
        metadata = await _owned_data(client, "/api/v1/workspace", owner)
        roots = await _owned_data(client, "/api/v1/workspace/files/roots", owner)
        assert metadata["data"]["workspace_id"] == owner["workspaceId"]
        owner["root"] = roots["data"]["workspace_uri"]
        owners[label] = owner
        initialization[label] = {"metadata": metadata, "roots": roots}
    assert owners["A"]["workspaceId"] != owners["B"]["workspaceId"]
    (context.artifacts_dir / "configuration-input.json").write_text(
        json.dumps(initialization, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    result_path = context.artifacts_dir / "configuration-cache-browser.json"
    command = ["node", "tests/integration/clients/web/quick_access/configuration_cache_browser.mjs"]
    supervised = _protected_command(context, command, 180)
    with chromium_temporary_environment(runtime / "chromium-tmp") as temporary:
        process = await asyncio.to_thread(
            subprocess.run, supervised, cwd=context.project_root,
            env={**os.environ, **temporary, "BACKYARD_BROWSER_BASE_URL": str(client.base_url).rstrip("/"),
                 "BACKYARD_BROWSER_FIXTURE": json.dumps({"owners": owners}),
                 "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
                 "BACKYARD_BROWSER_SCREENSHOT_PATH": str(context.artifacts_dir / "configuration-cache-browser.png"),
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
            capture_output=True, text=True, timeout=195, check=False,
        )
    (context.artifacts_dir / "browser.stdout.raw").write_text(process.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.raw").write_text(process.stderr, encoding="utf-8")
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
        "command": command, "supervised_command": supervised, "exit_code": process.returncode,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert process.returncode == 0, f"{process.stdout}\n{process.stderr}\n{result_path}"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["pageErrors"] == []
    assert result["localSettingsNotDuplicated"] is True
    assert result["profileSettingsIsolated"] is True
    assert result["workspaceSettingsIgnored"] is True
    assert result["sharedWindowBucket"] is True
    assert result["normalCloseReopened"] is True
    assert result["protectedSettingsRetained"] is True
    assert json.loads((workspace / ".vscode/settings.json").read_text())["editor.fontSize"] == 17
    assert json.loads((other / ".vscode/settings.json").read_text())["editor.fontSize"] == 23
    with provider.control._condition:
        calls = {namespace: count for namespace, count in provider.control._counters.items()
                 if namespace.startswith("model_call/")}
    (context.artifacts_dir / "provider-call-counts.json").write_text(json.dumps(calls) + "\n", encoding="utf-8")
    assert calls == {}, "配置与 Profile 操作不应发送模型请求"
