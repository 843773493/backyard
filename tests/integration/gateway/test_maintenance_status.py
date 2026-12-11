"""升级/维护状态经真实 Gateway 与工作区后端汇总，并覆盖暂停/重试动作。"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.support.gateway_config import (
    prepare_test_home,
    write_source_launcher_manifest,
)
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)

WORKSPACE_UNIT_OWNERS = {
    "workspace_config",
    "workspace_state",
    "session_catalog",
    "workspace_files",
    "compaction_policy",
    "resource_leases",
    "attachment_catalog",
}

# 客户端 `GatewayMaintenanceUnit` / `GatewayMaintenanceStatus` 只消费这些字段；
# 服务端 DTO 额外字段会改变前端读到的投影，必须在真实回执上锁住。
CLIENT_UNIT_FIELDS = {
    "owner_id", "tier", "resource", "workspace_id", "workspace_name",
    "current", "target", "state", "error", "blocked_by",
}
CLIENT_UNIT_STATES = {"current", "pending", "running", "paused", "error", "unavailable"}


def _assert_client_projection(status: dict) -> None:
    assert set(status) == {"units", "paused"}
    assert isinstance(status["paused"], bool)
    assert status["units"]
    for unit in status["units"]:
        assert set(unit) == CLIENT_UNIT_FIELDS, unit
        assert unit["tier"] in {"artifact", "schema", "content"}
        assert unit["resource"] in {"gateway", "workspace", "session"}
        assert unit["state"] in CLIENT_UNIT_STATES
        assert unit["workspace_id"] is None or isinstance(unit["workspace_id"], str)
        assert unit["workspace_name"] is None or isinstance(unit["workspace_name"], str)
        assert unit["error"] is None or isinstance(unit["error"], str)
        assert all(isinstance(blocker, str) for blocker in unit["blocked_by"])


@pytest.fixture
def maintenance_home(request: pytest.FixtureRequest):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    home = context.boxteam_home_for_node(request.node.nodeid)
    root = prepare_test_workspace(
        workspace_root=context.workspace_root / "project",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(),
    )
    workspace_config = install_test_workspace_config(
        workspace_root=root, config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    document = json.loads(workspace_config.read_text(encoding="utf-8"))
    for profile in document["profiles"].values():
        options = profile["settings"].get("model_options", {})
        if "api_key" in options:
            options["api_key"] = ""
    workspace_config.write_text(json.dumps(document), encoding="utf-8")
    prepare_test_home(home)
    manifest = write_source_launcher_manifest(
        context.artifacts_dir / "runtime-manifest.json", python_executable=Path(sys.executable),
    )
    return context, home, root, manifest


def test_gateway_reports_units_and_maintenance_actions(
    maintenance_home, unused_tcp_port_factory,
) -> None:
    context, home, root, manifest = maintenance_home
    backend_port = unused_tcp_port_factory()
    gateway_port = unused_tcp_port_factory()
    # 工作区后端由用例自行管理：Gateway 关闭托管进程组时只有 8s 上限等待，
    # 重负载下后端配置监听收尾会超时，导致收尾误报；外部后端同时复用真实启动/关闭入口。
    backend = start_backend_process(
        workspace_root=str(root), port=backend_port, log_name="maintenance-status-backend",
        boxteam_home=home, artifacts_dir=context.artifacts_dir,
        env_overrides={"BOXTEAM_GATEWAY_URL": f"http://127.0.0.1:{gateway_port}"},
    )
    gateway = start_gateway_process(
        workspace_root=root, default_backend_url=f"http://127.0.0.1:{backend_port}", port=gateway_port,
        boxteam_home=home, artifacts_dir=context.artifacts_dir,
        extra_env={"BOXTEAM_RUNTIME_MANIFEST": str(manifest)},
    )
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
            timeout=30, trust_env=False,
        ) as client:
            client.get("/api/gateway/health").raise_for_status()
            # 工作区列表会等待真实 Backend 恢复，避免把启动期间暂不可达当成失败。
            client.get("/api/gateway/workspaces", timeout=65).raise_for_status()
            deadline = time.monotonic() + 65
            while True:
                response = client.get("/api/gateway/maintenance/status").raise_for_status()
                payload = response.json()
                assert response.headers["X-Request-ID"] == payload["request_id"]
                status = payload["data"]
                workspace_units = [unit for unit in status["units"] if unit["workspace_id"] is not None]
                if workspace_units and all(unit["state"] in {"current", "pending"} for unit in workspace_units):
                    break
                assert time.monotonic() < deadline, status
                time.sleep(0.2)
            (context.artifacts_dir / "maintenance-status.json").write_text(
                json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            _assert_client_projection(status)
            gateway_units = [unit for unit in status["units"] if unit["workspace_id"] is None]
            assert any(unit["owner_id"] == "gateway_state" for unit in gateway_units)
            assert status["paused"] is False
            owners = {unit["owner_id"] for unit in workspace_units}
            assert WORKSPACE_UNIT_OWNERS <= owners, owners
            assert all(unit["workspace_id"] == workspace_units[0]["workspace_id"] for unit in workspace_units)
            # 工作区单元必须带可读工作区名，Gateway 自身单元不带。
            assert all(unit["workspace_name"] for unit in workspace_units), workspace_units
            assert all(unit["workspace_name"] is None for unit in gateway_units), gateway_units

            paused = client.post("/api/gateway/maintenance/pause", json={"paused": True}).raise_for_status().json()["data"]
            assert paused["paused"] is True
            _assert_client_projection(paused)
            resumed = client.post("/api/gateway/maintenance/pause", json={"paused": False}).raise_for_status().json()["data"]
            assert resumed["paused"] is False
            missing = client.post("/api/gateway/maintenance/retry", json={"owner_id": "missing"})
            assert missing.status_code == 404
    finally:
        try:
            close_gateway_process(gateway)
        finally:
            close_backend_process(backend)
