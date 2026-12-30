"""用独立通道 ZIP 构造可选制品，验证显式安装与运行归属。"""

import hashlib
import json
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import commentjson
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.support.gateway_config import write_source_launcher_manifest
from tests.support.plugin_package import (
    install_plugin,
    native_plugin_target,
    plugin_uninstall_payload,
)


@pytest.fixture
def plugin_control_environment(request: pytest.FixtureRequest) -> dict[str, str]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    archive = context.artifacts_dir / "gateway-channels.zip"
    bun, node = shutil.which("bun"), shutil.which("node")
    assert bun and node
    subprocess.run([bun, "scripts/plugins/pack-gateway-channels.mjs", "--out", str(archive),
                    "--target-json", json.dumps(native_plugin_target("node")), "--bun", bun, "--node", node],
                   timeout=300, check=True)
    path = write_source_launcher_manifest(context.artifacts_dir / "runtime-manifest.json",
                                          python_executable=Path(sys.executable))
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["optional_plugins"] = [{"archive": archive.name,
                                    "digest": "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()}]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return {"BACKYARD_RUNTIME_MANIFEST": str(path), "BACKYARD_NODE_BIN": node}


def test_optional_channels_are_only_installed_and_enabled_explicitly(
    plugin_control_gateway, prepared_channel_provider_package: Path,
) -> None:
    client, context, restart = plugin_control_gateway
    target = {"gateway_id": client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]}

    def post(path: str, **fields):
        response = client.post("/api/gateway/service-plugins/" + path, json={**target, **fields})
        assert response.is_success, response.text
        return response.json()["data"]

    denied = client.post("/api/gateway/service-plugins/inventory", json=target, headers={"X-Local-Token": "invalid"})
    assert denied.status_code in (401, 403)
    wrong_target = client.post("/api/gateway/service-plugins/inventory", json={"gateway_id": "other-gateway"})
    assert wrong_target.is_error
    inventory = post("inventory")
    assert not inventory["packages"] and not inventory["runtime_catalog"]["errors"]
    item, = inventory["runtime_catalog"]["items"]
    manifest = item["manifest"]
    plugin, = manifest["plugins"]
    assert [channel["id"] for channel in plugin["contributes"]["channels"]] == ["channels.qq", "channels.feishu"]
    identity = {"package_id": manifest["package_id"], "package_version": manifest["version"]}
    assert not post("status")["plugins"]
    for fields in ({"runtime_digest": "sha256:" + "0" * 64}, {"runtime_digest": item["digest"], "path": "foreign.zip"}):
        response = client.post("/api/gateway/service-plugins/install", json={**target, **fields, "operation_id": "invalid"})
        assert response.status_code == 422, response.text
    operation = post("install", operation_id="explicit", runtime_digest=item["digest"])
    deadline = time.monotonic() + 30
    while operation["status"] in ("pending", "running") and time.monotonic() < deadline:
        time.sleep(0.1)
        operation = post("install-operation", operation_id="explicit")
    assert operation["status"] == "succeeded", operation
    assert len(post("inventory")["packages"]) == 1
    assert not post("status")["configured_bindings"]

    def configure(enabled: bool | None, secondary_version: str | None = None) -> None:
        path = "/api/gateway/config/sources/gateway_mutable_override"
        doc = client.get(path).raise_for_status().json()["data"]
        source = commentjson.loads(doc["jsonc"])
        settings = source.setdefault("settings", {}).setdefault("gateway", {})
        settings.setdefault("plugins", {})["runtime"] = {"entries": [] if enabled is None else [
            {**identity, "plugin_id": plugin["id"], "enabled": enabled}]}
        if secondary_version:
            settings["plugins"]["runtime"]["entries"].append({
                "package_id": "proof.channel-fixture", "plugin_id": "fixture",
                "package_version": secondary_version, "enabled": True})
        response = client.put(path, json={**target, "source_key": "gateway_mutable_override",
            "jsonc": json.dumps(source), "base_file_digest": doc["file_digest"],
            "base_layer_revision": doc["layer_revision"], "base_layer_digest": doc["layer_digest"],
            "expected_active_revision": doc["active_revision"], "expected_active_digest": doc["active_digest"],
            "idempotency_key": f"channels-{enabled}-{secondary_version}"})
        assert response.is_success and response.json()["data"]["edit"]["state"] == "active", response.text

    configure(True)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        slots = post("status")["plugins"]
        if slots and slots[0]["state"] in ("ready", "failed"):
            break
        time.sleep(0.1)
    assert slots and slots[0]["state"] == "ready", slots
    # 第二个独立插件启动失败后仍可见。更新后切换绑定，原发行包继续运行。
    broken = context.artifacts_dir / "broken-channel.zip"
    with zipfile.ZipFile(prepared_channel_provider_package) as source, zipfile.ZipFile(broken, "w") as output:
        for entry in source.infolist():
            content = source.read(entry)
            if entry.filename == "plugin.jsonc":
                content = json.dumps({**json.loads(content), "version": "0.9.0"}).encode()
            elif entry.filename == "entry.mjs":
                content = b'throw new Error("controlled channel startup failure");'
            output.writestr(entry, content)
    for package, version, state in [(broken, "0.9.0", "failed"), (prepared_channel_provider_package, "1.0.0", "ready")]:
        install_plugin(lambda path, body: client.post(path, json=body), gateway_id=target["gateway_id"], path=str(package))
        configure(True, version)
        states = {slot["binding"]["plugin_id"]: slot for slot in post("status")["plugins"]}
        assert states["fixture"]["state"] == state, states
        assert states["channels"]["instance"] == slots[0]["instance"]
        assert {entry["manifest"]["package_id"] for entry in post("inventory")["packages"]} == {
            "proof.channel-fixture", manifest["package_id"]}
    configure(False)
    for version in ("0.9.0", "1.0.0"):
        post("uninstall", **plugin_uninstall_payload(
            post("inventory"), package_id="proof.channel-fixture", package_version=version,
        ))
    restart()
    assert not post("status")["configured_bindings"][0]["enabled"]
    configure(None)
    post("uninstall", **plugin_uninstall_payload(post("inventory"), **identity))
    restart()
    assert post("inventory") == inventory
    assert not post("status")["plugins"]
    (context.artifacts_dir / "gateway-channels.zip").unlink()
    missing = post("inventory")["runtime_catalog"]
    assert not missing["items"] and "gateway-channels.zip" in missing["errors"][0]
