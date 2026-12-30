"""同一 Home 和工作区在原生 Gateway 重启升级后使用当前内置插件。"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import commentjson
import httpx
import psutil
import pytest

from configs.installer import install_bundled_plugins
from configs.runtime import read_jsonc_object
from tests.harness.python.run_context import TestRunContext
from tests.support.gateway_config import (
    prepare_test_home,
    set_test_workspace_plugin_defaults,
    write_source_launcher_manifest,
)
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workspace_plugin_probe import _package
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)


@pytest.fixture
def upgrade_home(request: pytest.FixtureRequest):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    home = context.backyard_home_for_node(request.node.nodeid)
    root = prepare_test_workspace(workspace_root=context.workspace_root / "project",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace", template_items=())
    workspace_config = install_test_workspace_config(workspace_root=root, config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc")
    document = read_jsonc_object(workspace_config)
    for profile in document["profiles"].values():
        options = profile["settings"].get("model_options", {})
        if "api_key" in options:
            options["api_key"] = ""
    workspace_config.write_text(json.dumps(document), encoding="utf-8")
    source = prepare_test_home(home)
    set_test_workspace_plugin_defaults(source, [
        {"package_id": "probe.bundled", "package_version": "@bundled", "plugin_id": "probe", "enabled": True},
        {"package_id": "probe.exact", "package_version": "1.0.0", "plugin_id": "probe", "enabled": True},
        {"package_id": "probe.pinned", "package_version": "1.0.0", "plugin_id": "probe", "enabled": False, "pinned": True},
    ])
    return context, home, root


def test_bundled_upgrade_switches_only_following_binding(
    upgrade_home, unused_tcp_port: int,
) -> None:
    context, home, root = upgrade_home
    source = root / ".bkyd/workspace.jsonc"
    previous_identity = None
    previous_process: psutil.Process | None = None
    previous_exact_instance: str | None = None
    saved_source = None
    for label in ("original", "updated"):
        artifacts = context.artifacts_dir / label
        manifest = write_source_launcher_manifest(artifacts / "runtime-manifest.json", python_executable=Path(sys.executable))
        version = f"1.0.0+bundle.{label}"
        current = []
        for package_id in ("probe.bundled", "probe.exact", "probe.pinned"):
            versions = (version,) if package_id == "probe.bundled" or label == "updated" else ("1.0.0", version)
            for candidate in versions:
                archive = _package(artifacts / f"{package_id}-{candidate}.zip", package_id=package_id, version=candidate)
                entry = {"package_id": package_id, "package_version": candidate, "archive": str(archive)}
                install_bundled_plugins(backyard_home=home, packages=[entry])
                if candidate == version:
                    current.append(entry)
        document = read_jsonc_object(manifest)
        document["bundled_plugins"] = current
        manifest.write_text(json.dumps(document), encoding="utf-8")

        gateway = start_gateway_process(workspace_root=root, default_backend_url=None, port=unused_tcp_port,
            backyard_home=home, artifacts_dir=artifacts, extra_env={"BACKYARD_RUNTIME_MANIFEST": str(manifest)})
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
                              timeout=10, trust_env=False) as client:
                identity = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
                template_document = client.get(
                    "/api/gateway/config/sources/gateway_mutable_override"
                ).raise_for_status().json()["data"]
                template_entries = commentjson.loads(template_document["jsonc"])["settings"]["gateway"]["plugins"]["workspace_defaults"]["entries"]
                template_binding, = [item for item in template_entries if item["package_id"] == "probe.bundled"]
                assert template_binding["package_version"] == "@bundled"
                # health 只表示 Gateway 已监听。工作区列表会等待真实 Backend 恢复，
                # 避免把启动期间的暂不可达当成升级失败。
                client.get("/api/gateway/workspaces", timeout=65).raise_for_status()
                deadline = time.monotonic() + 65
                activated = False
                while True:
                    status = client.post("/api/gateway/service-plugins/status", json={"gateway_id": identity}).raise_for_status().json()["data"]
                    assert all(item["state"] != "failed" for item in status["workspace_configurations"]), status
                    slots = {slot["binding"]["package_id"]: slot for slot in status["plugins"]}
                    if not activated and slots.get("probe.bundled", {}).get("state") == "sleeping":
                        assert slots["probe.exact"]["state"] == "sleeping"
                        assert slots["probe.bundled"]["binding"]["package_version"] == version
                        assert slots["probe.bundled"]["instance"] is None
                        workspace_id = slots["probe.bundled"]["binding"]["workspace_id"]
                        # 只有工作区自己的健康请求成功后，路由才属于本次启动的 Backend。
                        health = client.get(f"/api/v1/workspaces/{workspace_id}/health", timeout=65)
                        if health.status_code == 503 and time.monotonic() < deadline:
                            time.sleep(0.15)
                            continue
                        health.raise_for_status()
                        workspaces = client.get("/api/gateway/workspaces").raise_for_status().json()["data"]["items"]
                        workspace = next(item for item in workspaces if item["workspace_id"] == workspace_id)
                        if workspace["backend_generation"]:
                            (artifacts / "idle-status.json").write_text(json.dumps(status), encoding="utf-8")
                            activation = client.post(f"/api/internal/service-plugins/workspaces/{workspace_id}/activity",
                                json={"activity_revision": 1, "active": True},
                                headers={"X-Backyard-Backend-Generation": workspace["backend_generation"]})
                            assert activation.is_success, activation.text
                            activated = True
                    if activated and set(slots) == {"probe.bundled", "probe.exact", "probe.pinned"} and all(
                        slots[key]["state"] == "ready" for key in ("probe.bundled", "probe.exact")
                    ):
                        break
                    assert time.monotonic() < deadline, {name: (value["state"], value["error"]) for name, value in slots.items()}
                    time.sleep(0.15)
                (artifacts / "plugin-status.json").write_text(json.dumps(status), encoding="utf-8")
                slot = slots["probe.bundled"]
                binding, instance = slot["binding"], slot["instance"]
                assert binding["package_version"] == instance["package_version"] == version
                # 未固定的内置精确绑定默认跟随当前清单，配置来源不被改写。
                assert slots["probe.exact"]["instance"]["package_version"] == version
                assert slots["probe.pinned"]["binding"]["package_version"] == "1.0.0"
                assert slots["probe.pinned"].get("instance") is None
                workspace_id = binding["workspace_id"]
                route = f"/api/gateway/service-plugins/probe.bundled/probe/instances/{instance['instance_id']}/services/echo/value"
                response = client.get(route, params={"package_version": version, "workspace_id": workspace_id}).raise_for_status().json()
                assert response["pid"] == instance["process_id"]
                source_key = "workspace_root_mutable_override"
                source_url = f"/api/v1/workspaces/{workspace_id}/config/sources/{source_key}"
                source_document = client.get(source_url).raise_for_status().json()["data"]
                settings = commentjson.loads(source_document["jsonc"])
                raw = settings["settings"]["workspace"]["plugins"]["runtime"]["entries"]
                assert raw[0]["package_version"] == "@bundled"
                assert source_document["effective"]["plugins"]["runtime"]["entries"][0]["package_version"] == version
                if previous_identity is not None:
                    assert previous_identity == (identity, workspace_id)
                    assert source.read_bytes() == saved_source
                    # 未固定的内置精确绑定自动跟随新制品；配置来源保留用户写入的确切版本，
                    # 只有 `pinned` 才能阻止跟随。
                    exact_entry = next(item for item in raw if item["package_id"] == "probe.exact")
                    assert exact_entry["package_version"] == "@bundled"
                    assert exact_entry.get("pinned") is not True
                    pinned_entry = next(item for item in raw if item["package_id"] == "probe.pinned")
                    assert pinned_entry["package_version"] == "1.0.0"
                    effective = {item["package_id"]: item["package_version"]
                                 for item in source_document["effective"]["plugins"]["runtime"]["entries"]}
                    assert effective["probe.exact"] == version
                    assert effective["probe.pinned"] == "1.0.0"
                    assert slots["probe.exact"]["instance"]["instance_id"] != previous_exact_instance
                previous_exact_instance = slots["probe.exact"]["instance"]["instance_id"]
                previous_identity = (identity, workspace_id)
                previous_process = psutil.Process(instance["process_id"])
                saved_source = source.read_bytes()
        finally:
            close_gateway_process(gateway)
        assert previous_process is not None
        previous_process.wait(timeout=5)
