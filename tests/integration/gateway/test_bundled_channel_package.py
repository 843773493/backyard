"""通道插件随源码和发行版离线预装，启动及读取均不隐式启用。"""

import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from configs.installer import install_bundled_plugins
from tests.harness.python.run_context import TestRunContext
from tests.support.gateway_config import write_source_launcher_manifest
from tests.support.plugin_package import native_plugin_target

_PACKAGE = "backyard.gateway-channels"
_BUILD = """
import { prepareDevelopmentPlugins } from "./scripts/launch/development/bundled-plugins.mjs";
import builds from "./packaging/runtime/bundled-plugin-builds.json";
const [kind, pythonExecutable, target, archive] = process.argv.slice(-4);
const options = { projectRoot: process.cwd(), nodeExecutable: Bun.which("node"), pythonExecutable,
  bunExecutable: process.execPath, target: JSON.parse(target) };
let entry;
if (kind === "directory") {
  entry = (await prepareDevelopmentPlugins(options)).find(item => item.package_id === "backyard.gateway-channels");
} else {
  const build = builds["gateway-channels"];
  if (build.registration !== "default") throw new Error("通道插件必须随应用安装");
  const pack = (await import("./packaging/runtime/" + build.module))[build.export];
  entry = { ...await pack({ ...options, output: archive, bundled: true }), archive };
}
console.log(JSON.stringify(entry));
"""


@pytest.fixture(params=["directory", "archive"])
def plugin_control_environment(request: pytest.FixtureRequest, tmp_path: Path) -> dict[str, str]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    home = context.backyard_home_for_node(request.node.nodeid)
    build = subprocess.run([
        "bun", "--no-env-file", "-e", _BUILD, request.param, sys.executable,
        json.dumps(native_plugin_target("node")), str(tmp_path / "gateway-channels.zip"),
    ], capture_output=True, text=True, timeout=300, check=False)
    (context.artifacts_dir / "assembly.log").write_text(build.stdout + build.stderr, encoding="utf-8")
    assert build.returncode == 0, build.stderr
    entry = json.loads(build.stdout.splitlines()[-1])
    assert entry["package_id"] == _PACKAGE and request.param in entry
    manifest = write_source_launcher_manifest(tmp_path / "runtime-manifest.json", python_executable=Path(sys.executable))
    payload = json.loads(manifest.read_bytes())
    payload["bundled_plugins"] = [entry]
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    node = shutil.which("node")
    assert node
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("BACKYARD_NODE_BIN", node)
        patch.setattr(socket.socket, "connect", lambda *args: pytest.fail("预装通道插件不应联网"))
        assert install_bundled_plugins(backyard_home=home, packages=[entry]) == [f"{_PACKAGE}@{entry['package_version']}"]
        assert install_bundled_plugins(backyard_home=home, packages=[entry]) == []
    return {"BACKYARD_RUNTIME_MANIFEST": str(manifest), "BACKYARD_NODE_BIN": node}


def test_channels_installed_but_inactive(plugin_control_gateway) -> None:
    client, _, restart = plugin_control_gateway
    target = {"gateway_id": client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]}

    def check_inactive() -> None:
        inventory = client.post("/api/gateway/service-plugins/inventory", json=target).raise_for_status().json()["data"]
        package, = [item for item in inventory["packages"] if item["manifest"]["package_id"] == _PACKAGE]
        assert package["bundled_state"] == "current"
        plugin, = package["manifest"]["plugins"]
        assert [channel["id"] for channel in plugin["contributes"]["channels"]] == ["channels.qq", "channels.feishu"]
        snapshot = client.post("/api/gateway/channels/snapshot", json={"target": target}).raise_for_status().json()["data"]
        assert not snapshot["providers"] and not snapshot["accounts"]
        status = client.post("/api/gateway/service-plugins/status", json=target).raise_for_status().json()["data"]
        assert all(binding["package_id"] != _PACKAGE for binding in status["configured_bindings"])
        assert all(slot["binding"]["package_id"] != _PACKAGE for slot in status["plugins"])

    check_inactive()
    restart()
    check_inactive()
