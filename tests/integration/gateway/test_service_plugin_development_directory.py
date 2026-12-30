"""开发目录沿同一安装链发布不可变版本，再显式切换原运行绑定。"""

from __future__ import annotations

import json
import shutil
import stat
import sys
import zipfile
from copy import deepcopy
from pathlib import Path

import commentjson
import httpx
import psutil
import pytest

from app.schemas.gateway.service_plugin import PluginSlotStatusDTO
from tests.support.plugin_package import (
    expect_plugin_install_failure,
    install_plugin,
    native_plugin_target,
)
from tests.support.service_plugin_probe import NODE_PLUGIN


@pytest.mark.parametrize("initial_source", ["directory", "zip"] if sys.platform == "linux" else ["directory"])
def test_development_directory_update_requires_immutable_publication_and_explicit_binding(
    plugin_control_gateway, request: pytest.FixtureRequest, initial_source: str,
) -> None:
    client, context, _ = plugin_control_gateway
    evidence: list[dict[str, object]] = []
    gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    target = {"gateway_id": gateway_id}
    source = context.artifacts_dir / "development-source"
    entry = source / "arbitrary/engine/main.mjs"
    entry.parent.mkdir(parents=True)
    marker = "import { marker } from './value.mjs';\n"
    value = entry.with_name("value.mjs")
    value.write_text("export const marker = 'original';\n", encoding="utf-8")
    manifest = {"manifest_version": 1, "package_id": "development.probe", "version": "1.0.0",
        "name": "开发目录更新探针", "extension_contract_version": 1, "target": native_plugin_target("node"),
        "plugins": [{"id": "node", "name": "目录运行探针", "instance_scope": "gateway", "runtime": "node",
            "entrypoint": ["arbitrary/engine/main.mjs"], "management_protocol_version": 1,
            "requires": [{"extension_point": "services", "version": 1}],
            "contributes": {"services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]}}]}
    peer = deepcopy(manifest["plugins"][0])
    peer["id"] = "unselected"
    manifest["plugins"].append(peer)
    if sys.platform == "linux":
        # 让实际插件从安装副本直接调用程序。两种输入均不提供执行位。
        program = source / "bin/probe"
        program.parent.mkdir()
        shutil.copyfile("/bin/echo", program)
        program.chmod(0o644)
        manifest["executables"] = ["bin/probe"]
        marker = (
            "import { execFileSync } from 'node:child_process';\n"
            "import { fileURLToPath } from 'node:url';\n"
            "import { marker as input } from './value.mjs';\n"
            "const marker = execFileSync(fileURLToPath(new URL('../../bin/probe', import.meta.url)), "
            "[input], {encoding:'utf8', timeout:3000}).trim();\n"
        )
    entry.write_text(marker + NODE_PLUGIN.replace(
        "version:identity.package_version,", "marker,version:identity.package_version,"), encoding="utf-8")
    manifest_path = source / "plugin.jsonc"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def post(path: str, body: dict[str, object]) -> httpx.Response:
        request_id = f"development-plugin-{len(evidence)}"
        response = client.post(path, json=body, headers={"X-Request-ID": request_id})
        evidence.append({"path": path, "status": response.status_code, "body": response.json()})
        assert response.headers["X-Request-ID"] == request_id
        return response

    def status() -> PluginSlotStatusDTO:
        items = post("/api/gateway/service-plugins/status", target).raise_for_status().json()["data"]["plugins"]
        item, = [item for item in items if item["binding"]["package_id"] == "development.probe"
                 and item["binding"]["plugin_id"] == "node"]
        return PluginSlotStatusDTO.model_validate(item)

    def bind(version: str | None, *, enabled: bool = True) -> dict:
        path = "/api/gateway/config/sources/gateway_mutable_override"
        document = client.get(path).raise_for_status().json()["data"]
        configuration = commentjson.loads(document["jsonc"])
        plugins = configuration.setdefault("settings", {}).setdefault("gateway", {}).setdefault("plugins", {})
        plugins["runtime"] = {"entries": [] if version is None else [
            {"package_id": "development.probe", "package_version": version, "plugin_id": "node", "enabled": enabled},
            {"package_id": "development.probe", "package_version": "1.0.0", "plugin_id": "unselected", "enabled": False},
        ]}
        body = {**target, "source_key": "gateway_mutable_override",
            "jsonc": json.dumps(configuration), "base_file_digest": document["file_digest"],
            "base_layer_revision": document["layer_revision"], "base_layer_digest": document["layer_digest"],
            "expected_active_revision": document["active_revision"], "expected_active_digest": document["active_digest"],
            "idempotency_key": f"development-binding-{len(evidence)}"}
        response = client.put(path, json=body)
        evidence.append({"path": path, "status": response.status_code, "body": response.json()})
        assert response.raise_for_status().json()["data"]["edit"]["state"] == "active"
        return body

    def call(slot: PluginSlotStatusDTO) -> httpx.Response:
        assert slot.instance is not None
        return client.get(f"/api/gateway/service-plugins/development.probe/node/instances/"
            f"{slot.instance.instance_id}/services/echo/value", params={"package_version": slot.binding.package_version})

    def snapshot(root: Path) -> dict[Path, tuple[int, bytes]]:
        return {path.relative_to(root): (stat.S_IMODE(path.stat().st_mode), path.read_bytes())
                for path in root.rglob("*") if path.is_file()}

    def uninstall(version: str, operation_id: str, expected: int = 200) -> httpx.Response:
        package = next(item for item in post("/api/gateway/service-plugins/inventory", target)
            .raise_for_status().json()["data"]["packages"]
            if item["manifest"]["package_id"] == "development.probe" and item["manifest"]["version"] == version)
        response = post("/api/gateway/service-plugins/uninstall", {**target,
            "package_id": "development.probe", "package_version": version,
            "installation_id": package["installation_id"], "operation_id": operation_id})
        assert response.status_code == expected, response.text
        if expected == 200:
            receipt = response.json()["data"]
            assert receipt["operation_id"] == operation_id
            assert receipt["package_id"] == "development.probe" and receipt["package_version"] == version
            assert receipt["uninstalled"] is True
        return response

    try:
        package = source
        if initial_source == "zip":
            package = context.artifacts_dir / "development-source.zip"
            with zipfile.ZipFile(package, "w") as archive:
                for path in source.rglob("*"):
                    if path.is_file():
                        archive.write(path, path.relative_to(source))
        original = install_plugin(post, gateway_id=gateway_id, path=str(package), development_directory=package == source)
        assert original.artifact.source_kind == ("development_directory" if package == source else "local_zip")
        assert post("/api/gateway/service-plugins/status", target).json()["data"]["configured_bindings"] == []
        root = context.backyard_home_for_node(request.node.nodeid) / "plugins/packages/development.probe/1.0.0"
        before_start = snapshot(root)
        if sys.platform == "linux":
            assert before_start[Path("bin/probe")] == (0o500, program.read_bytes())
            assert not before_start[value.relative_to(source)][0] & 0o111
            assert stat.S_IMODE(program.stat().st_mode) == 0o644
        bind("1.0.0")
        first = status()
        assert first.state == "ready" and first.instance is not None
        assert call(first).raise_for_status().json()["marker"] == "original"
        assert snapshot(root) == before_start

        value.write_text("export const marker = 'edited';\n", encoding="utf-8")
        assert status().instance == first.instance
        restart_operation_id = "restart-development-directory-instance"
        restarted = PluginSlotStatusDTO.model_validate(post("/api/gateway/service-plugins/restart", {
            **target, "package_id": "development.probe", "package_version": "1.0.0", "plugin_id": "node",
            "revision": first.revision, "expected_instance_id": first.instance.instance_id,
            "operation_id": restart_operation_id}).raise_for_status().json()["data"])
        assert restarted.instance is not None and restarted.instance != first.instance
        assert restarted.operation_id == restart_operation_id
        assert not psutil.pid_exists(first.instance.process_id)
        assert call(restarted).raise_for_status().json()["marker"] == "original", "重启只消费原已发布快照"
        conflict = expect_plugin_install_failure(post, gateway_id=gateway_id, path=str(source), development_directory=True)
        assert conflict.error and "不可变" in conflict.error
        assert status() == restarted, "同版本内容冲突不能触碰原绑定或实例"

        manifest["version"] = "2.0.0"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        updated = install_plugin(post, gateway_id=gateway_id, path=str(source), development_directory=True)
        assert updated.artifact.package_version == "2.0.0" and updated.artifact.digest != original.artifact.digest
        assert status() == restarted, "显式发布开发目录也不能自动切换运行版本"
        bind("2.0.0")
        current = status()
        assert current.state == "ready" and current.instance is not None
        result = call(current).raise_for_status().json()
        assert result["version"] == "2.0.0" and result["marker"] == "edited"
        assert not psutil.pid_exists(restarted.instance.process_id)
        assert call(restarted).status_code == 409

        stale = bind("2.0.0", enabled=False)
        assert status().state == "stopped" and not psutil.pid_exists(current.instance.process_id)
        # 发布与更新禁用绑定仍由原配置 owner/reconcile 处理，不影响未选绑定或默认项。
        source_path = "/api/gateway/config/sources/gateway_mutable_override"
        before_document = client.get(source_path).raise_for_status().json()["data"]
        before = commentjson.loads(before_document["jsonc"])
        manifest["version"] = "3.0.0"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        install_plugin(post, gateway_id=gateway_id, path=str(source), development_directory=True)
        bind("3.0.0", enabled=False)
        disabled = status()
        assert disabled.state == "stopped" and not disabled.binding.enabled
        assert disabled.binding.package_version == "3.0.0" and disabled.instance is None
        document = client.get(source_path).raise_for_status().json()["data"]
        after = commentjson.loads(document["jsonc"])
        after_plugins = after["settings"]["gateway"]["plugins"]
        before_plugins = before["settings"]["gateway"]["plugins"]
        assert after_plugins["runtime"]["entries"][1] == before_plugins["runtime"]["entries"][1]
        assert after_plugins.get("workspace_defaults") == before_plugins.get("workspace_defaults")
        assert document["effective"]["plugins"]["workspace_defaults"] == before_document["effective"]["plugins"]["workspace_defaults"]
        rejected = client.put(source_path, json={**stale, "idempotency_key": "stale-development-binding"})
        assert rejected.status_code == 409, rejected.text
        assert client.get(source_path).raise_for_status().json()["data"] == document
        assert status() == disabled
        blocked = uninstall("3.0.0", "development-uninstall-referenced", expected=409)
        assert "引用" in blocked.text
        bind(None)
        for version in ("1.0.0", "2.0.0", "3.0.0"):
            uninstall(version, f"development-uninstall-{version}")
        assert post("/api/gateway/service-plugins/inventory", target).json()["data"]["packages"] == []
        assert value.read_text(encoding="utf-8") == "export const marker = 'edited';\n", "卸载不删除开发原件"
    finally:
        (context.artifacts_dir / "development-flow.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
