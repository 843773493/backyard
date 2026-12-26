"""真实 Gateway、两个工作区和 Workbench 的升级／维护投影及动作。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
    wait_for_gateway_json,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)

WORKSPACE_UNIT_OWNERS = {
    "workspace_config", "workspace_state", "session_catalog", "workspace_files",
    "compaction_policy", "resource_leases", "attachment_catalog",
}


@pytest.fixture
def maintenance_case(request: pytest.FixtureRequest):
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    home = context.backyard_home_for_node(request.node.nodeid)
    primary, secondary = (context.workspace_root / name for name in ("primary", "secondary"))
    for root in (primary, secondary):
        prepare_test_workspace(
            workspace_root=root, template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
            template_items=(),
        )
        install_test_workspace_config(
            workspace_root=root, config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
            schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
        )

    fixture = context.runtime_root_for_node(request.node.nodeid)
    fixture.mkdir(parents=True, exist_ok=True)
    (fixture / "job-blocked").touch()
    gateway = start_gateway_process(
        workspace_root=primary, default_backend_url=None, port=ports.port("gateway"),
        backyard_home=home, artifacts_dir=context.artifacts_dir,
        asgi_app="tests.integration.gateway.maintenance_status_app:create_gateway_app",
        extra_env={
            "BACKYARD_WEB_ASSETS": str(assets),
            "BACKYARD_MAINTENANCE_TEST_FIXTURE": str(fixture),
            "LITELLM_LOCAL_MODEL_COST_MAP": "true",
        },
    )
    try:
        # Gateway 开始监听后才恢复受管 Backend，先等待默认工作区完成启动。
        wait_for_gateway_json(
            f"http://127.0.0.1:{gateway.port}/api/gateway/workspaces",
            LOCAL_TOKEN_HEADERS["X-Local-Token"], gateway.process,
            lambda body: any(item["system_default"] and item["status"] == "ready"
                             for item in body["data"]["items"]),
            timeout_seconds=90,
        )
        with httpx.Client(
            base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS, timeout=90, trust_env=False,
        ) as client:
            yield client, context, fixture, secondary
    finally:
        close_gateway_process(gateway)


def test_gateway_reports_units_and_maintenance_actions(maintenance_case) -> None:
    client, context, fixture, secondary = maintenance_case
    base = "/api/gateway/maintenance"

    def data(response: httpx.Response) -> dict:
        payload = response.raise_for_status().json()
        assert response.headers["X-Request-ID"] == payload["request_id"]
        return payload["data"]

    primary = next(item for item in data(client.get("/api/gateway/workspaces"))["items"] if item["system_default"])
    assert primary["status"] == "ready"
    added = data(client.post("/api/gateway/workspaces/local", json={"root_path": str(secondary), "name": "续用工作区"}))
    second = next(item for item in added["items"] if item["name"] == "续用工作区")
    assert second["status"] == "ready"
    primary_id, second_id = primary["workspace_id"], second["workspace_id"]
    before = data(client.get(f"{base}/status"))
    assert before["source_failures"] == []
    for identity in (primary_id, second_id):
        owners = {unit["owner_id"] for unit in before["units"] if unit["workspace_id"] == identity}
        assert WORKSPACE_UNIT_OWNERS <= owners, owners
    job = next(unit for unit in before["units"] if unit["owner_id"] == "retryable_maintenance_probe")
    assert job["state"] == "error" and job["can_retry"] is True
    preview = next(unit for unit in before["units"] if unit["owner_id"] == "readonly_preflight_probe")
    assert preview["state"] == "error" and preview["can_retry"] is False
    invalid_retry = client.post(f"{base}/retry", json={"owner_id": preview["owner_id"]})
    assert invalid_retry.status_code == 404, invalid_retry.text

    mismatch = fixture / "mismatched-status"
    mismatch.write_text(f"{second_id} {primary_id}", encoding="utf-8")
    mismatched = data(client.get(f"{base}/status"))
    mismatch.unlink()
    failure, = mismatched["source_failures"]
    assert (failure["workspace_id"], failure["workspace_name"]) == (second_id, "续用工作区")
    assert "归属与管理路由不一致" in failure["error"]
    assert [unit for unit in mismatched["units"] if unit["workspace_id"] is not None] == [
        unit for unit in before["units"] if unit["workspace_id"] == primary_id
    ]

    data(client.post(f"/api/gateway/workspaces/{second_id}/runtime/stop"))
    disconnected = data(client.get(f"{base}/status"))
    assert all(unit["workspace_id"] != second_id for unit in disconnected["units"])
    failure, = disconnected["source_failures"]
    assert (failure["workspace_id"], failure["workspace_name"]) == (second_id, "续用工作区")
    (fixture / "job-blocked").unlink()

    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "维护面板验收需要 Chromium"
    cdp_port = integration_ports_for_file(Path(__file__)).port("maintenance-theme-contrast")
    command = ["bun", "tests/integration/gateway/maintenance_status.mjs"]
    with chromium_temporary_environment(fixture / "chromium-tmp") as temporary:
        result = subprocess.run(
            command, cwd=context.project_root, check=False, text=True, capture_output=True, timeout=120,
            env={**os.environ, **temporary, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                 "BACKYARD_BROWSER_ARTIFACTS": str(context.artifacts_dir),
                 "BACKYARD_MAINTENANCE_TEST_BROWSER": json.dumps({
                     "baseUrl": str(client.base_url), "cdpPort": cdp_port,
                 })},
        )
    (context.artifacts_dir / "browser.stdout.log").write_text(result.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.log").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}\n{context.artifacts_dir}"
    browser = json.loads((context.artifacts_dir / "maintenance-browser.json").read_text(encoding="utf-8"))
    assert [receipt["path"] for receipt in browser["receipts"]] == ["status", "pause", "retry", "pause"]
    gateway_log = (context.artifacts_dir / "gateway.stderr.log").read_text(encoding="utf-8")
    for receipt in browser["receipts"]:
        reads = [line for line in gateway_log.splitlines() if f'request_id="{receipt["requestId"]}"' in line
                 and "logger=httpx " in line and "/api/internal/update-status " in line]
        assert len(reads) == (1 if receipt["path"] == "status" else 0), reads

    deadline = time.monotonic() + 10
    while not (fixture / "job-completed").exists():
        assert time.monotonic() < deadline, "原维护作业没有在继续后执行"
        time.sleep(0.1)
    final = data(client.get(f"{base}/status"))
    finished = next(unit for unit in final["units"] if unit["owner_id"] == "retryable_maintenance_probe")
    assert finished["state"] == "current" and finished["can_retry"] is False
    (context.artifacts_dir / "maintenance-status.json").write_text(json.dumps({
        "before": before, "mismatched": mismatched, "disconnected": disconnected, "finished": finished,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
