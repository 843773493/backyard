"""源码外 Linux／Windows 发行物的插件安装、运行、切版与卸载闭环。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import time
from io import BytesIO
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode
from zipfile import ZipFile

import commentjson
import httpx
import psutil
import pytest
from websockets.sync.client import connect

from tests.support.developer_tools import DEVELOPER_TOOLS_PACKAGE_ID
from tests.support.packaged_plugin_runtime import (
    distribution_gateway as distribution_gateway,  # noqa: PLC0414 - pytest fixture
)
from tests.support.packaged_plugin_runtime import (
    distribution_model_stream as distribution_model_stream,  # noqa: PLC0414 - pytest fixture
)
from tests.support.packaged_plugin_runtime import process_path
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import (
    expect_plugin_install_failure,
    install_plugin,
    native_plugin_target,
    write_prepared_node_dependencies,
)
from tests.support.service_plugin_probe import (
    NODE_PLUGIN,
    PYTHON_PLUGIN,
    probe_dependency_wheel,
    probe_python_lock,
    receive_terminal_output,
    wait_for_terminal_plugin,
)

pytestmark = pytest.mark.skipif(sys.platform not in {"linux", "win32"}, reason="本用例验证 Linux／Windows 发行物")


def test_relocated_distribution_completes_service_plugin_lifecycle(
    distribution_gateway, request: pytest.FixtureRequest,
) -> None:
    client, context, distribution, home = distribution_gateway
    evidence: list[dict[str, object]] = []
    gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    workspace_id = client.headers["X-Backyard-Workspace-Id"]
    manifest = json.loads((distribution / "runtime-manifest.json").read_text(encoding="utf-8"))
    bundled_developer_tools, = [entry for entry in manifest["bundled_plugins"]
        if entry["package_id"] == DEVELOPER_TOOLS_PACKAGE_ID]
    developer_tools_version = bundled_developer_tools["package_version"]
    bundled_package = home / "plugins/packages" / DEVELOPER_TOOLS_PACKAGE_ID / developer_tools_version
    python = distribution / manifest["python_executable"]
    node = distribution / manifest["node"]["executable"]
    python_target = subprocess.run([process_path(python), "-c",
        "import json,platform,sys;print(json.dumps({'version':platform.python_version(),'abi':f'cp{sys.version_info.major}{sys.version_info.minor}'}))"],
        text=True, capture_output=True, check=True, timeout=10)
    node_target = subprocess.run([process_path(node), "--print",
        "JSON.stringify({version:process.versions.node,abi:process.versions.modules})"],
        text=True, capture_output=True, check=True, timeout=10)
    target = {**native_plugin_target(), "python": json.loads(python_target.stdout), "node": json.loads(node_target.stdout)}

    def exchange(method: str, path: str, body: dict[str, object] | None = None,
        headers: dict[str, str] | None = None) -> httpx.Response:
        request_id = f"distribution-plugin-{len(evidence)}"
        response = client.request(method, path, json=body,
            headers={"X-Request-ID": request_id, **(headers or {})})
        assert response.headers["X-Request-ID"] == request_id
        payload = response.json()
        if "request_id" in payload:
            assert payload["request_id"] == request_id
        evidence.append({"method": method, "path": path, "status": response.status_code, "body": payload})
        return response

    def states(*, workspace: bool = False) -> dict[str, dict]:
        result = exchange("POST", "/api/gateway/service-plugins/status", {"gateway_id": gateway_id}).raise_for_status()
        owner_id = workspace_id if workspace else None
        return {item["binding"]["plugin_id"]: item for item in result.json()["data"]["plugins"]
            if item["binding"].get("workspace_id") == owner_id}

    def bind(entries: list[dict[str, object]], *,
        scope: Literal["gateway", "workspace", "defaults"] = "gateway",
    ) -> dict[str, dict]:
        workspace = scope == "workspace"
        source_key = "workspace_root_mutable_override" if workspace else "gateway_mutable_override"
        path = f"/api/v1/workspaces/{workspace_id}/config/sources/{source_key}" if workspace else f"/api/gateway/config/sources/{source_key}"
        document = exchange("GET", path).raise_for_status().json()["data"]
        source = commentjson.loads(document["jsonc"])
        if workspace:
            source["settings"]["workspace"].setdefault("plugins", {})["runtime"] = {"entries": entries}
        else:
            source.setdefault("settings", {}).setdefault("gateway", {}).setdefault("plugins", {})[
                "workspace_defaults" if scope == "defaults" else "runtime"
            ] = {"entries": entries}
        reply = exchange("PUT", path, {"gateway_id": gateway_id,
            **({"workspace_id": workspace_id} if workspace else {}), "source_key": source_key,
            "jsonc": json.dumps(source), "base_file_digest": document["file_digest"],
            "base_layer_revision": document["layer_revision"], "base_layer_digest": document["layer_digest"],
            "expected_active_revision": document["active_revision"], "expected_active_digest": document["active_digest"],
            "idempotency_key": f"distribution-bind-{len(evidence)}"}).raise_for_status()
        assert reply.json()["data"]["edit"]["state"] == "active"
        return states(workspace=workspace)

    def install(path: Path) -> None:
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        install_plugin(lambda endpoint, payload: exchange("POST", endpoint, payload),
            gateway_id=gateway_id, path=str(path), expected_digest=digest)

    def echo(item: dict) -> dict:
        binding, instance = item["binding"], item["instance"]
        path = (f"/api/gateway/service-plugins/{binding['package_id']}/{binding['plugin_id']}/instances/"
            f"{instance['instance_id']}/services/echo/value?package_version={binding['package_version']}")
        result = exchange("GET", path).raise_for_status().json()
        assert result["instance_id"] == instance["instance_id"]
        assert result["version"] == binding["package_version"]
        assert result["pid"] == instance["process_id"]
        return result

    def entries(version: str, *, enabled: bool = True) -> list[dict[str, object]]:
        return [{"package_id": "distribution.probe", "plugin_id": runtime,
            "package_version": version, "enabled": enabled} for runtime in ("python", "node")]

    def require_exited(items: dict[str, dict]) -> None:
        processes = [psutil.Process(item["instance"]["process_id"]) for item in items.values()
            if item.get("instance") and psutil.pid_exists(item["instance"]["process_id"])]
        _, alive = psutil.wait_procs(processes, timeout=5)
        assert not alive, [process.pid for process in alive]

    def installation_id(package_id: str, version: str) -> str:
        packages = exchange("POST", "/api/gateway/service-plugins/inventory", {"gateway_id": gateway_id}) \
            .raise_for_status().json()["data"]["packages"]
        return next(item["installation_id"] for item in packages
            if item["manifest"]["package_id"] == package_id and item["manifest"]["version"] == version)

    def uninstall(package_id: str, version: str) -> None:
        exchange("POST", "/api/gateway/service-plugins/uninstall", {"gateway_id": gateway_id,
            "package_id": package_id, "package_version": version,
            "installation_id": installation_id(package_id, version),
            "operation_id": f"distribution-uninstall-{package_id}-{version}"}).raise_for_status()
        assert not (home / "plugins/packages" / package_id / version).exists()

    def package(version: str, *, package_target: dict | None = None, missing_dependency: str | None = None) -> Path:
        archive_path = context.artifacts_dir / f"distribution-probe-{version}.zip"
        probe = {"manifest_version": 1, "package_id": "distribution.probe", "version": version,
            "name": "发行闭环探针", "extension_contract_version": 1,
            "target": target if package_target is None else package_target,
            "plugins": [{"id": runtime, "name": runtime, "instance_scope": "gateway",
                "runtime": runtime, "entrypoint": ["entry.py" if runtime == "python" else "entry.mjs"],
                "management_protocol_version": 1,
                "requires": [{"extension_point": "services", "version": 1}],
                "contributes": {"services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]}}
                for runtime in ("python", "node")]}
        with ZipFile(archive_path, "w") as archive:
            archive.writestr("plugin.jsonc", json.dumps(probe))
            archive.writestr("pyproject.toml", "[project]\nname='plugin-dependency-fixture'\nversion='1.0.0'\n"
                "requires-python='==3.12.*'\ndependencies=['plugin-dependency==1.0.0']\n")
            archive.writestr("uv.lock", probe_python_lock())
            archive.writestr("entry.py", PYTHON_PLUGIN)
            archive.writestr("entry.mjs", NODE_PLUGIN)
            archive.writestr("local_module.py", "from plugin_dependency import VALUE\nassert VALUE == 'locked-dependency-ready'\n")
            if missing_dependency != "python":
                with ZipFile(BytesIO(probe_dependency_wheel())) as dependency:
                    for entry in dependency.infolist():
                        archive.writestr(f"python/site-packages/{entry.filename}", dependency.read(entry.filename))
            if missing_dependency == "node":
                dependencies = {"distribution-dependency": "1.0.0"}
                archive.writestr("package.json", json.dumps({"name": "distribution-probe", "dependencies": dependencies}))
                archive.writestr("bun.lock", json.dumps({"lockfileVersion": 1,
                    "workspaces": {"": {"name": "distribution-probe", "dependencies": dependencies}},
                    "packages": {"distribution-dependency": ["distribution-dependency@1.0.0", "", {}, "sha512-fixture"]}}))
            else:
                write_prepared_node_dependencies(archive, bundled_package)
        return archive_path

    try:
        installed = exchange("POST", "/api/gateway/service-plugins/inventory",
            {"gateway_id": gateway_id}).raise_for_status().json()["data"]["packages"]
        bundled, = [item["manifest"] for item in installed if item["manifest"]["package_id"] == DEVELOPER_TOOLS_PACKAGE_ID]
        assert bundled["version"] == developer_tools_version
        terminal = wait_for_terminal_plugin(client, gateway_id=gateway_id, workspace_id=workspace_id, state="ready")
        assert terminal["binding"]["package_version"] == developer_tools_version
        install(package("1.0.0"))
        assert states() == {}, "安装及读取不能启动插件"
        original = bind(entries("1.0.0"))
        for runtime, executable in (("python", python), ("node", node)):
            assert original[runtime]["state"] == "ready", original[runtime]
            result = echo(original[runtime])
            process = psutil.Process(result["pid"])
            assert Path(process.exe()).resolve() == executable.resolve()
            assert process.environ()["PATH"].endswith("empty-path")
            assert Path(process.environ()["BACKYARD_PROJECT_ROOT"]) == distribution / "application"
        source_path = "/api/gateway/config/sources/gateway_mutable_override"
        source = exchange("GET", source_path).raise_for_status().json()["data"]
        incompatible_targets = {}
        for runtime in ("node", "python"):
            for field, value in (("version", "0.0.0"), ("abi", "000" if runtime == "node" else "cp000")):
                incompatible = json.loads(json.dumps(target))
                incompatible[runtime][field] = value
                incompatible_targets[f"{runtime}-{field}"] = incompatible
        opposite_os = "windows" if target["os"] != "windows" else "linux"
        incompatible_targets["os"] = {**target, "os": opposite_os,
            "system_baseline": "windows-10.0.19041" if opposite_os == "windows" else "glibc-2.39"}
        incompatible_targets["architecture"] = {**target, "architecture": "arm64" if target["architecture"] == "x64" else "x64"}
        for index, (label, incompatible) in enumerate(incompatible_targets.items()):
            rejected = expect_plugin_install_failure(lambda endpoint, payload: exchange("POST", endpoint, payload),
                gateway_id=gateway_id, path=str(package(f"0.1.{index}", package_target=incompatible)))
            assert rejected.error and "package=" in rejected.error and "gateway=" in rejected.error, (label, rejected)
            assert "完整插件 ZIP" in rejected.error
            assert states() == original
            for item in original.values():
                echo(item)
        for index, runtime in enumerate(("python", "node")):
            rejected = expect_plugin_install_failure(lambda endpoint, payload: exchange("POST", endpoint, payload),
                gateway_id=gateway_id, path=str(package(f"0.2.{index}", missing_dependency=runtime)))
            expected = "python/site-packages" if runtime == "python" else "node_modules"
            assert rejected.error and f"缺少已准备的 {expected}" in rejected.error
            assert states() == original
            for item in original.values():
                echo(item)
        candidate = commentjson.loads(source["jsonc"])
        candidate["settings"]["gateway"]["plugins"]["runtime"]["entries"] = entries("99.0.0")
        rejected = exchange("PUT", source_path, {"gateway_id": gateway_id, "source_key": "gateway_mutable_override",
            "jsonc": json.dumps(candidate), "base_file_digest": source["file_digest"],
            "base_layer_revision": source["layer_revision"], "base_layer_digest": source["layer_digest"],
            "expected_active_revision": source["active_revision"], "expected_active_digest": source["active_digest"],
            "idempotency_key": "distribution-missing-version"})
        assert rejected.status_code == 422
        assert "distribution.probe@99.0.0" in rejected.text and "此确切版本" in rejected.text
        retained = exchange("GET", source_path).raise_for_status().json()["data"]
        for field in ("jsonc", "file_digest", "layer_revision", "layer_digest", "active_revision", "active_digest"):
            assert retained[field] == source[field]
        assert states() == original
        for item in original.values():
            echo(item)
        inventory = exchange("POST", "/api/gateway/service-plugins/inventory", {"gateway_id": gateway_id})
        assert {item["manifest"]["version"] for item in inventory.raise_for_status().json()["data"]["packages"]
            if item["manifest"]["package_id"] == "distribution.probe"} == {"1.0.0"}
        assert {path.name for path in (home / "plugins/packages/distribution.probe").iterdir()} == {"1.0.0"}
        install(package("2.0.0"))
        assert states() == original, "安装新版不能暗中换绑或更换实例"
        current = bind(entries("2.0.0"))
        require_exited(original)
        for runtime in ("python", "node"):
            echo(current[runtime])
            assert current[runtime]["instance"]["instance_id"] != original[runtime]["instance"]["instance_id"]
        uninstall("distribution.probe", "1.0.0")
        restart_operation_id = "distribution-python-restart"
        previous_python_instance_id = current["python"]["instance"]["instance_id"]
        restarted = exchange("POST", "/api/gateway/service-plugins/restart", {"gateway_id": gateway_id,
            "package_id": "distribution.probe", "package_version": "2.0.0", "plugin_id": "python",
            "revision": current["python"]["revision"], "expected_instance_id": previous_python_instance_id,
            "operation_id": restart_operation_id}).raise_for_status().json()["data"]
        require_exited({"python": current["python"]})
        echo(restarted)
        assert restarted["operation_id"] == restart_operation_id
        assert restarted["instance"]["instance_id"] != previous_python_instance_id
        assert states()["node"]["instance"] == current["node"]["instance"]
        current["python"] = restarted
        disabled = bind(entries("2.0.0", enabled=False))
        require_exited(current)
        assert {item["state"] for item in disabled.values()} == {"stopped"}
        blocked = exchange("POST", "/api/gateway/service-plugins/uninstall", {"gateway_id": gateway_id,
            "package_id": "distribution.probe", "package_version": "2.0.0",
            "installation_id": installation_id("distribution.probe", "2.0.0"),
            "operation_id": "distribution-blocked-uninstall-probe"})
        assert blocked.status_code == 409, "关闭仍保留绑定，不能卸载"
        assert bind([]) == {}
        uninstall("distribution.probe", "2.0.0")

        # 正式自带包通过随产品发行的原生监督器创建 PTY，而不止探针 ready。
        session = exchange("POST", "/api/v1/sessions", {"title": "源码外发行 PTY"}).raise_for_status().json()["data"]
        resource = exchange("POST", "/api/v1/resources/terminals", {"session_id": session["session_id"],
            "thread_id": session["thread_id"], "retention_scope": "workspace", "title": "发行 PTY",
            "cwd_relative": ".", "cols": 100, "rows": 30}).raise_for_status().json()["data"]
        grant = exchange("POST", f"/api/v1/resources/{resource['resource_id']}/transport-grant",
            {"expected_revision": resource["owner_revision"]}).raise_for_status().json()["data"]
        query = urlencode({"workspace_id": workspace_id, "package_version": developer_tools_version,
            "token": client.headers["X-Local-Token"], "target_gateway_id": gateway_id})
        socket_url = str(client.base_url).rstrip("/").replace("http://", "ws://") + (
            f"/api/gateway/service-plugins/backyard.developer-tools/terminal/instances/"
            f"{terminal['instance']['instance_id']}/services/socket/terminal?{query}")
        with connect(socket_url, open_timeout=10, close_timeout=3) as socket:
            socket.send(json.dumps({"type": "attach", "terminalId": resource["resource_id"],
                "grantToken": grant["grant_token"], "cols": 100, "rows": 30}))
            assert json.loads(socket.recv(timeout=10))["type"] == "attached"
            # 让 shell 执行后再拼成标记，避免把输入回显误认为命令输出。
            terminal_command = ("set distribution_part=native-ready\r\necho distribution-%distribution_part%\r\n"
                if sys.platform == "win32" else "printf 'distribution-%s\\n' 'native-ready'\n")
            socket.send(json.dumps({"type": "input", "data": terminal_command}))
            output = receive_terminal_output(socket, "distribution-native-ready")
            evidence.append({"terminal_output": output})
        latest = exchange("GET", f"/api/v1/resources/{resource['resource_id']}").raise_for_status().json()["data"]
        exchange("POST", f"/api/v1/resources/{resource['resource_id']}/stop",
            {"expected_revision": latest["owner_revision"]}).raise_for_status()
        # 同一发行包的 Debug 插件也必须在空 PATH 下真实启动目标，不能只验管理 ready。
        bind([{"package_id": "backyard.developer-tools", "package_version": developer_tools_version,
            "plugin_id": "debugging", "enabled": True}], scope="workspace")
        require_exited({"terminal": terminal})
        debug_plugin: dict | None = None
        deadline = time.monotonic() + 30
        while debug_plugin is None or debug_plugin["state"] != "ready":
            assert debug_plugin is None or debug_plugin["state"] != "failed", debug_plugin
            assert time.monotonic() < deadline, debug_plugin
            time.sleep(0.1)
            debug_plugin = states(workspace=True).get("debugging")
        assert debug_plugin is not None
        owner = {"session_id": session["session_id"], "thread_id": session["thread_id"]}
        start = {**owner, "path": "distribution-debug.mjs", "working_directory": ".",
            "breakpoints": [{"path": "distribution-debug.mjs", "line": 2}]}
        run = exchange("POST", "/api/v1/debug/node/start", start).raise_for_status().json()["data"]
        assert run["status"] == "paused" and run["call_stack"][0]["line"] == 2, run
        assert run["debugger_binding"]["instance_id"] == debug_plugin["instance"]["instance_id"]
        assert Path(psutil.Process(run["pid"]).exe()).resolve() == node.resolve()
        evaluated = exchange("POST", "/api/v1/debug/node/action", {**owner, "action": "evaluate",
            "params": {"expression": "state.counter += 10"}}).raise_for_status().json()["data"]
        assert evaluated["run_id"] == run["run_id"] and evaluated["last_evaluation"]["value"] == "11"
        stepped = exchange("POST", "/api/v1/debug/node/action", {**owner, "action": "step_over"}).raise_for_status().json()["data"]
        assert stepped["run_id"] == run["run_id"] and stepped["call_stack"][0]["line"] == 3
        exchange("POST", "/api/v1/debug/node/action", {**owner, "action": "continue"}).raise_for_status()
        deadline = time.monotonic() + 10
        while True:
            observed = exchange("GET", f"/api/v1/debug/node?{urlencode(owner)}").raise_for_status().json()["data"]
            if "distribution-debug-result 16" in observed["output"]:
                break
            assert time.monotonic() < deadline, observed
            time.sleep(0.1)
        stopped = exchange("POST", "/api/v1/debug/node/action", {**owner, "action": "stop"}).raise_for_status().json()["data"]
        assert stopped["status"] == "exited" and not psutil.pid_exists(run["pid"]), stopped
        restart_operation_id = "distribution-debugging-restart"
        previous_debug_instance_id = debug_plugin["instance"]["instance_id"]
        restarted = exchange("POST", "/api/gateway/service-plugins/restart", {"gateway_id": gateway_id,
            "package_id": "backyard.developer-tools", "package_version": developer_tools_version, "plugin_id": "debugging",
            "workspace_id": workspace_id, "revision": debug_plugin["revision"],
            "expected_instance_id": previous_debug_instance_id, "operation_id": restart_operation_id}).raise_for_status().json()["data"]
        assert restarted["state"] == "ready"
        assert restarted["operation_id"] == restart_operation_id
        assert restarted["instance"]["instance_id"] != previous_debug_instance_id
        require_exited({"debugging": debug_plugin})
        second_run = exchange("POST", "/api/v1/debug/node/start", start).raise_for_status().json()["data"]
        assert second_run["status"] == "paused" and second_run["run_id"] != run["run_id"]
        assert second_run["debugger_binding"]["instance_id"] == restarted["instance"]["instance_id"]
        second_stop = exchange("POST", "/api/v1/debug/node/action", {**owner, "action": "stop"}).raise_for_status().json()["data"]
        assert second_stop["status"] == "exited" and not psutil.pid_exists(second_run["pid"]), second_stop
        evidence.append({"debug_runs": [run["run_id"], second_run["run_id"]],
            "debug_pids_exited": [run["pid"], second_run["pid"]],
            "debug_instances": [debug_plugin["instance"]["instance_id"], restarted["instance"]["instance_id"]]})
        bind([{"package_id": "backyard.developer-tools", "package_version": developer_tools_version,
            "plugin_id": "browser", "enabled": True}], scope="workspace")
        require_exited({"debugging": restarted})
        deadline = time.monotonic() + 30
        while True:
            browser_plugin = states(workspace=True).get("browser")
            if browser_plugin is not None and browser_plugin["state"] == "ready":
                break
            assert (browser_plugin is None or browser_plugin["state"] != "failed") and time.monotonic() < deadline, browser_plugin
            time.sleep(0.1)
        browser_create = exchange("POST", "/api/v1/resources/browsers", {**owner,
            "retention_scope": "workspace", "title": "源码外发行 Browser", "url": "about:blank"})
        if browser_create.status_code == 503 and "browser_creation_paused_memory_pressure" in browser_create.text:
            rejection: dict[str, object] = {"incident_observed_at_unix_ns": time.time_ns()}
            try:
                browser_process = psutil.Process(browser_plugin["instance"]["process_id"])
                browser_port = int(browser_process.environ()["BACKYARD_PLUGIN_PORT"])
                rejection["health_requested_at_unix_ns"] = time.time_ns()
                browser_health = httpx.get(f"http://127.0.0.1:{browser_port}/health", timeout=5, trust_env=False)
                browser_health.raise_for_status()
                rejection["health_received_at_unix_ns"] = time.time_ns()
                rejection["browser_health"] = browser_health.json()
            except (psutil.Error, KeyError, TypeError, ValueError, httpx.HTTPError) as error:
                rejection["browser_health_capture_error"] = f"{type(error).__name__}: {error}"
            if sys.platform == "win32":
                try:
                    rejection["windows_host_memory_observed_at_unix_ns"] = time.time_ns()
                    rejection["windows_host_memory"] = psutil.virtual_memory()._asdict()
                except psutil.Error as error:
                    rejection["windows_host_memory_capture_error"] = f"{type(error).__name__}: {error}"
            evidence.append({"browser_memory_pressure_rejection": rejection})
        browser_resource = browser_create.raise_for_status().json()["data"]
        operated = exchange("POST", f"/api/v1/resources/{browser_resource['resource_id']}/browser-operation", {
            "expected_revision": browser_resource["owner_revision"], "thread": browser_resource["source_thread"],
            "action": "navigate", "payload": {"type": "url", "url": "data:text/html,<title>distribution-browser-api</title>"},
        }).raise_for_status().json()["data"]["browser"]
        assert operated["metadata"]["pages"][0]["title"] == "distribution-browser-api"
        attach = client.get("/api/gateway/attach/browser/index.html").raise_for_status()
        assert 'src="./main.js"' in attach.text
        if os.environ.get("BACKYARD_TEST_DISTRIBUTION_WORKBENCH") == "1":
            result_path = context.artifacts_dir / "workbench.json"
            temporary = context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp"
            electron_asset = os.environ.get("BACKYARD_TEST_ELECTRON_ASSET")
            command = [process_path(node), "tests/integration/packaging/service_plugin_distribution_workbench.mjs"]
            if electron_asset and sys.platform == "linux":
                command = ["/usr/bin/xvfb-run", "-a", *command]
            with chromium_temporary_environment(temporary) as browser_environment:
                native: dict[str, str] = {}
                if electron_asset:
                    destination = context.runtime_root_for_node(request.node.nodeid) / "electron"
                    with tarfile.open(electron_asset) as archive:
                        archive.extractall(destination, filter="data")
                    executable, = destination.glob("*/backyard.exe" if sys.platform == "win32" else "*/backyard")
                    # Chromium 的存储子目录也受路径限长约束，复用同一正式 runtime 的短别名。
                    native = {"electron": process_path(executable), "cwd": str(temporary),
                        "profile": str(Path(browser_environment["TEMP"]) / "electron-home"),
                        "emptyPath": str(temporary / "empty-path")}
                    Path(native["emptyPath"]).mkdir(parents=True)
                environment = {**os.environ, "HOME": str(temporary),
                    "XDG_CACHE_HOME": str(temporary / "cache"),
                    "BACKYARD_DISTRIBUTION_WORKBENCH": json.dumps({"baseUrl": str(client.base_url),
                        "application": str(distribution / manifest["application_root"]),
                        "chromium": process_path(distribution / manifest["chromium_executable"]),
                        "browserResource": {"resourceId": browser_resource["resource_id"], "workspaceId": workspace_id,
                            "gatewayId": gateway_id, "instanceId": browser_plugin["instance"]["instance_id"]},
                        "packages": [str(context.artifacts_dir / f"distribution-probe-{version}.zip")
                            for version in ("1.0.0", "2.0.0")],
                        "resultPath": str(result_path), "screenshot": str(context.artifacts_dir / "workbench.png"), **native})}
                browser = subprocess.run(command, env=environment | browser_environment,
                    capture_output=True, text=True, timeout=180, check=False)
            (context.artifacts_dir / "browser.stdout.raw").write_text(browser.stdout, encoding="utf-8")
            (context.artifacts_dir / "browser.stderr.raw").write_text(browser.stderr, encoding="utf-8")
            assert browser.returncode == 0, f"源码外 Workbench 插件闭环失败：{result_path}；{browser.stderr}"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            assert result["phase"] == "complete" and not result["pageErrors"] and not result["externalRequests"]
            assert result["browserAttachment"]["reconnected"] and result["browserAttachment"]["connections"] == 2
            assert all(not psutil.pid_exists(pid) for pid in result["exitedPids"])
            assert not (home / "plugins/packages/distribution.probe").exists()
            if electron_asset:
                assert len(result["native"]["launches"]) == len(result["native"]["exits"]) == 2
                assert not result["native"]["storageErrors"]
        latest_browser = exchange("GET", f"/api/v1/resources/{browser_resource['resource_id']}").raise_for_status().json()["data"]
        stopped_browser = exchange("POST", f"/api/v1/resources/{browser_resource['resource_id']}/stop", {
            "expected_revision": latest_browser["owner_revision"],
        }).raise_for_status().json()["data"]
        assert stopped_browser["status"] == "closed"
        bind([], scope="workspace")
        require_exited({"browser": browser_plugin})
        blocked = exchange("POST", "/api/gateway/service-plugins/uninstall", {"gateway_id": gateway_id,
            "package_id": "backyard.developer-tools", "package_version": developer_tools_version,
            "installation_id": installation_id("backyard.developer-tools", developer_tools_version),
            "operation_id": "distribution-blocked-uninstall-developer-tools"})
        assert blocked.status_code == 409, "新建工作区模板仍引用自带包，不能卸载"
        bind([], scope="defaults")
        uninstall(DEVELOPER_TOOLS_PACKAGE_ID, developer_tools_version)
        context.write_result("passed", {"target": target, "exchanges": len(evidence)})
    finally:
        (context.artifacts_dir / "lifecycle.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
