"""真实内置包安装到独立 Home，在无外部 Cua 和项目依赖的环境中核验入口。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from configs.installer import install_bundled_plugins
from tests.harness.python.run_context import TestRunContext
from tests.support.gateway_config import write_source_launcher_manifest
from tests.support.plugin_package import native_plugin_target

_PACKAGE = "backyard.cua-driver"
_BUILD = """
import { prepareDevelopmentPlugins } from "./scripts/launch/development/bundled-plugins.mjs";
import builds from "./packaging/runtime/bundled-plugin-builds.json";
const [kind, pythonExecutable, target, archive] = process.argv.slice(-4);
const options = { projectRoot: process.cwd(), nodeExecutable: Bun.which("node"), pythonExecutable,
  bunExecutable: process.execPath, uvExecutable: Bun.which("uv"), target: JSON.parse(target) };
let entry;
if (kind === "directory") {
  entry = (await prepareDevelopmentPlugins(options)).find(item => item.package_id === "backyard.cua-driver");
} else {
  const build = builds["cua-driver"];
  if (build.registration !== "default") throw new Error("Cua 必须随应用安装");
  const pack = (await import("./packaging/runtime/" + build.module))[build.export];
  if (kind === "switch-version") options.packageVersion = "0.1.0-test.2";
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
        json.dumps(native_plugin_target("python")), str(tmp_path / "cua.zip"),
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
    empty = tmp_path / "empty-path"
    empty.mkdir()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", str(empty))
        patch.setattr(socket.socket, "connect", lambda *args: pytest.fail("内置插件安装不应联网"))
        install_bundled_plugins(backyard_home=home, packages=[entry])
    return {"BACKYARD_RUNTIME_MANIFEST": str(manifest), "BACKYARD_NODE_BIN": node, "PATH": str(empty),
            "DISPLAY": "", "WAYLAND_DISPLAY": "", "DBUS_SESSION_BUS_ADDRESS": ""}


def test_cua_installs_offline_without_enabling(
    plugin_control_gateway, request: pytest.FixtureRequest, plugin_control_environment: dict[str, str],
) -> None:
    client, context, _ = plugin_control_gateway
    target = {"gateway_id": client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]}
    samples = []
    for _ in range(21):
        start = time.perf_counter_ns()
        response = client.post("/api/gateway/service-plugins/inventory", json=target).raise_for_status()
        body = response.json()
        elapsed = (time.perf_counter_ns() - start) / 1_000_000
        packages = body["data"]["packages"]
        package, = [p for p in packages if p["manifest"]["package_id"] == _PACKAGE]
        assert package["bundled_state"] == "current"
        assert body["request_id"] and response.headers["X-Request-ID"] == body["request_id"]
        samples.append({"request_id": body["request_id"], "bytes": len(response.content),
                        "packages": len(packages), "digest": package["digest"], "ms": elapsed})
    warm = sorted(sample["ms"] for sample in samples[1:])
    stats = {f"p{q}": warm[math.ceil(q * len(warm) / 100) - 1] for q in (50, 95)}
    (context.artifacts_dir / "inventory.json").write_text(json.dumps({
        "first": samples[0], "warm": samples[1:], **stats, "max": warm[-1],
    }, indent=2), encoding="utf-8")
    assert len({sample["digest"] for sample in samples}) == 1
    assert max(sample["bytes"] for sample in samples) <= 512 * 1024
    assert samples[0]["ms"] <= 3000 and stats["p95"] <= 500 and warm[-1] <= 1500
    status = client.post("/api/gateway/service-plugins/status", json=target).raise_for_status().json()["data"]
    assert all(binding["package_id"] != _PACKAGE for binding in status["configured_bindings"])
    assert all(slot["binding"]["package_id"] != _PACKAGE for slot in status["plugins"])
    manifest = package["manifest"]
    plugin, = manifest["plugins"]
    assert plugin["instance_scope"] == "gateway"
    assert plugin["contributes"]["configuration"]["properties"]["allow_foreground_control"]["default"] is False

    home = context.backyard_home_for_node(request.node.nodeid)
    root = home / "plugins/packages" / _PACKAGE / manifest["version"]
    lock = json.loads((root / "upstream.lock.json").read_bytes())
    platform = manifest["target"]
    files = lock["targets"][f"{platform['os']}-{platform['architecture']}"]["files"]
    for name, digest in files.items():
        assert hashlib.sha256((root / "bin" / name).read_bytes()).hexdigest() == digest
    skill = root / plugin["contributes"]["skills"][0]["path"] / "SKILL.md"
    assert hashlib.sha256(skill.read_bytes()).hexdigest() == lock["skill"]["sha256"]
    binary, = [root / path for path in manifest["executables"] if Path(path).stem == "cua-driver"]
    env = {"PATH": plugin_control_environment["PATH"], "HOME": str(home), "USERPROFILE": str(home),
           "CUA_DRIVER_RS_TELEMETRY_ENABLED": "false", "CUA_DRIVER_RS_UPDATE_CHECK": "false"}
    if sys.platform == "win32":
        env["SystemRoot"] = os.environ["SystemRoot"]
    version = subprocess.run([str(binary), "--version"], cwd=home, env=env, capture_output=True, text=True, timeout=10, check=False)
    assert version.returncode == 0 and version.stdout.strip() == f"cua-driver {lock['version']}", version
    # 只开放已安装的插件目录和依赖，禁止从测试进程或仓库导入。
    check = subprocess.run([sys.executable, "-I", "-B", "-S", "-c",
        "import sys; root=sys.argv[1]; sys.path[:0]=[root,root+'/python/site-packages']; import bridge",
        str(root)], cwd=home, env=env, capture_output=True, text=True, timeout=15, check=False)
    assert check.returncode == 0, check.stderr
    (context.artifacts_dir / "installed.json").write_text(json.dumps({
        "version": version.stdout.strip(), "binary": str(binary), "digest": package["digest"],
        "executables": manifest["executables"], "enabled": False, "target": platform,
    }, indent=2), encoding="utf-8")
