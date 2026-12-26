"""真实 Gateway 复用内置包安装、配置引用和卸载入口。"""

from __future__ import annotations

import json
import sys
import time
import zipfile
from pathlib import Path

import pytest

from app.gateway.plugins.packages import PluginPackageStore
from configs.installer import install_bundled_plugins
from tests.harness.python.run_context import TestRunContext
from tests.support.gateway_config import (
    prepare_test_home,
    write_source_launcher_manifest,
)

PACKAGE = "bundled.retention.probe"


def _archive(root: Path, version: str, *, scope: str = "gateway") -> Path:
    archive = root / f"bundled-{version}.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("plugin.jsonc", json.dumps({
            "package_id": PACKAGE, "version": version, "name": "Bundled probe",
            "plugins": [{"id": "declaration", "name": "Probe", "instance_scope": scope,
                "requires": [{"extension_point": "configuration", "version": 1}],
                "contributes": {"configuration": {"type": "object", "properties": {}}}}],
        }))
    return archive


def _publish(home: Path, artifacts: Path, version: str, *, scope: str = "gateway") -> dict[str, str]:
    identity = {"package_id": PACKAGE, "package_version": version, "archive": str(_archive(artifacts, version, scope=scope))}
    install_bundled_plugins(backyard_home=home, packages=[identity])
    return identity


@pytest.fixture
def plugin_control_environment(request: pytest.FixtureRequest, integration_workspace_root_path: str) -> dict[str, str]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    home = context.backyard_home_for_node(request.node.nodeid)
    config = prepare_test_home(home)
    from configs.runtime import read_jsonc_object

    doc = read_jsonc_object(config)
    doc["settings"]["gateway"]["plugins"]["runtime"]["entries"] = [{
        "package_id": PACKAGE, "package_version": "1.0.0", "plugin_id": "declaration", "enabled": False, "pinned": True,
    }]
    config.write_text(json.dumps(doc), encoding="utf-8")
    PluginPackageStore(home / "plugins/packages").install_zip(_archive(context.artifacts_dir, "0.9.0"))
    for version in ("1.0.0", "1.1.0", "1.2.0"):
        _publish(home, context.artifacts_dir, version)
    current = _publish(home, context.artifacts_dir, "1.3.0")
    manifest_path = write_source_launcher_manifest(context.artifacts_dir / "runtime-manifest.json",
                                                   python_executable=Path(sys.executable))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bundled_plugins"] = [current]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return {"BACKYARD_RUNTIME_MANIFEST": str(manifest_path)}


def test_cleanup_keeps_configuration_rollback_and_unknown_origins(plugin_control_gateway, request: pytest.FixtureRequest) -> None:
    client, context, _ = plugin_control_gateway
    home = context.backyard_home_for_node(request.node.nodeid)
    target = {"gateway_id": client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]}

    def post(path: str, **fields):
        response = client.post(f"/api/gateway/service-plugins/{path}", json={**target, **fields})
        document = response.raise_for_status().json()
        assert response.headers["X-Request-ID"] == document["request_id"]
        return document["data"]

    def inventory() -> dict:
        return {item["manifest"]["version"]: item for item in post("inventory")["packages"]}

    deadline = time.monotonic() + 18
    while "1.1.0" in inventory():
        assert time.monotonic() < deadline, "未自动清理没有引用的旧内置包"
        time.sleep(0.1)
    result = inventory()
    assert set(result) == {"0.9.0", "1.0.0", "1.2.0", "1.3.0"}
    assert result["1.3.0"]["bundled_state"] == "current"
    assert result["1.0.0"]["bundled_state"] == "historical"
    assert result["0.9.0"].get("bundled_state") is None

    # 加入第三份内置旧版；最新的已安装回退制品会是 1.0.1。
    _publish(home, context.artifacts_dir, "1.0.1")
    preview = {item["package_version"]: item for item in post("cleanup-bundled")["entries"]}
    assert preview["1.0.0"]["reasons"] == ["configuration:declaration"]
    assert preview["0.9.0"]["reasons"] == ["unknown-origin"]
    assert preview["1.2.0"]["state"] == "eligible" and preview["1.2.0"]["bytes"] > 0
    assert preview["1.0.1"]["reasons"] == ["rollback"]
    receipt = post("cleanup-bundled", confirmed=[{"package_id": PACKAGE, "package_version": version,
        "installation_id": preview[version]["installation_id"]}
        for version in ("1.2.0", "1.0.0", "0.9.0", "1.3.0")])
    assert {item["package_version"]: item["state"] for item in receipt["entries"]} == {
        "0.9.0": "retained", "1.0.0": "retained", "1.2.0": "removed", "1.3.0": "retained",
    }
    assert set(inventory()) == {"0.9.0", "1.0.0", "1.0.1", "1.3.0"}

    # 有工作区消费范围的包不能在该原生 Backend 不可达时被推断为无引用。
    _publish(home, context.artifacts_dir, "1.0.2", scope="workspace")
    _publish(home, context.artifacts_dir, "1.1.1")
    _publish(home, context.artifacts_dir, "1.0.3")
    latest = {item["package_version"]: item for item in post("cleanup-bundled")["entries"]}
    partial = post("cleanup-bundled", confirmed=[{"package_id": PACKAGE, "package_version": version,
        "installation_id": latest[version]["installation_id"]}
        for version in ("1.0.2", "1.1.1")])
    entries = {item["package_version"]: item for item in partial["entries"]}
    assert entries["1.0.2"]["state"] == "retained"
    assert entries["1.0.2"]["reasons"][0].startswith("references-unavailable:")
    assert entries["1.1.1"]["state"] == "removed"
    (context.artifacts_dir / "retention.json").write_text(json.dumps({
        "preview": preview, "receipt": receipt, "partial": partial,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
