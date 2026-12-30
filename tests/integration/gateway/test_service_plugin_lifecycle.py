"""通过真实 Launcher 验证 Gateway 换代接管和完整停机中的插件生命周期。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import commentjson
import httpx
import psutil
import pytest

from app.core.filesystem import atomic_write_private
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from tests.harness.python.run_context import TestRunContext
from tests.support.gateway_config import (
    prepare_test_home,
    write_source_launcher_manifest,
)
from tests.support.plugin_package import install_plugin, native_plugin_target
from tests.support.processes.scope import (
    process_is_alive,
    register_test_process,
    unregister_test_process,
)
from tests.support.processes.workspace import resolve_workspace_python_executable
from tests.support.workspaces import clear_test_provider_api_keys

_PLUGIN_SOURCE = '''
import asyncio, json, os
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn
from backyard_plugin_sdk.logging import configure_application_logging
from backyard_plugin_sdk.commands import plugin_command_router

configure_application_logging(service='lifecycle-probe')
async def shutdown(): server.should_exit = True
app = FastAPI()
app.include_router(plugin_command_router({}, shutdown=shutdown))
reject_warning = False
@app.post('/services/probe/reject-logging')
async def reject_logging(request: Request):
    global reject_warning
    reject_warning = (await request.json())['enabled']
    return {'enabled': reject_warning}
@app.middleware('http')
async def apply_logging(request: Request, call_next):
    if reject_warning and request.method == 'POST' and request.url.path == '/internal/runtime-logging':
        if (await request.json())['level'] == 'warning':
            return JSONResponse({'detail': 'controlled plugin logging rejection'}, status_code=409)
    return await call_next(request)
@app.get('/services/probe/value')
async def value(request: Request):
    return {**json.loads(os.environ['BACKYARD_PLUGIN_INSTANCE']),
        'pid': os.getpid(), 'request_id': request.headers.get('X-Request-ID')}
server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=int(os.environ['BACKYARD_PLUGIN_PORT']),
    log_config=None))
asyncio.run(server.serve())
'''


def _json_request(
    client: httpx.Client,
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    response = client.request(method, path, json=payload)
    response.raise_for_status()
    value = response.json()
    if not isinstance(value, dict):
        raise TypeError(f"Gateway API 响应必须是对象: {path}")
    return value


def _wait_for(
    client: httpx.Client,
    path: str,
    predicate,
    *,
    method: str = "GET",
    payload: dict[str, object] | None = None,
    process: subprocess.Popen[str] | None = None,
    timeout_seconds: float = 120,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_seconds
    last_value: dict[str, object] | None = None
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"Launcher 提前退出: returncode={process.returncode}")
        try:
            value = _json_request(client, method, path, payload)
            last_value = value
            if predicate(value):
                return value
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise TimeoutError(f"Gateway 响应未在期限内满足条件: path={path}, last={last_value}")


def _package_archive(path: Path) -> None:
    import zipfile

    manifest = {
        "manifest_version": 1,
        "package_id": "launcher.lifecycle",
        "version": "1.0.0",
        "name": "Launcher lifecycle probe",
        "target": native_plugin_target("python"),
        "extension_contract_version": 1,
        "plugins": [{
            "id": "probe",
            "name": "Lifecycle probe",
            "instance_scope": "gateway",
            "requires": [{"extension_point": "services", "version": 1},
                         {"extension_point": "skills", "version": 1}],
            "contributes": {"services": [{
                "service_id": "probe",
                "service_type": "terminal",
                "protocol": "http",
            }], "skills": [{"id": "guide", "path": "guides/runtime"}]},
            "runtime": "python",
            "entrypoint": ["nested/runtime/plugin.py"],
            "management_protocol_version": 1,
        }, {
            "id": "instructions", "name": "无进程说明", "instance_scope": "gateway",
            "requires": [{"extension_point": "skills", "version": 1}],
            "contributes": {"skills": [{"id": "guide", "path": "guides/declarative"}]},
        }, {
            "id": "workspace-probe", "name": "工作区实例", "instance_scope": "workspace",
            "requires": [{"extension_point": "services", "version": 1}],
            "contributes": {"services": [{"service_id": "probe", "service_type": "terminal", "protocol": "http"}]},
            "runtime": "python", "entrypoint": ["nested/runtime/plugin.py"],
            "management_protocol_version": 1,
        }],
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps(manifest))
        archive.writestr("nested/runtime/plugin.py", _PLUGIN_SOURCE)
        for kind in ("runtime", "declarative"):
            archive.writestr(f"guides/{kind}/SKILL.md",
                f"---\nname: launcher-{kind}-guide\ndescription: 换代说明验证\n---\n{kind}\n")


def _install_and_enable(
    client: httpx.Client,
    *,
    gateway_id: str,
    archive: Path,
) -> dict[str, object]:
    from hashlib import sha256

    install_plugin(
        lambda path, payload: client.post(path, json=payload),
        gateway_id=gateway_id,
        path=str(archive),
        expected_digest=sha256(archive.read_bytes()).hexdigest(),
    )
    source_path = "/api/gateway/config/sources/gateway_mutable_override"
    document = _json_request(client, "GET", source_path)["data"]
    if not isinstance(document, dict):
        raise TypeError("Gateway 来源文档 data 无效")
    config = commentjson.loads(str(document["jsonc"]))
    config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("plugins", {})["runtime"] = {"entries": [{
        "package_id": "launcher.lifecycle",
        "plugin_id": "probe",
        "package_version": "1.0.0",
        "enabled": True,
    }, {
        "package_id": "launcher.lifecycle", "plugin_id": "instructions",
        "package_version": "1.0.0", "enabled": True,
    }]}
    saved = _json_request(client, "PUT", source_path, {
        "gateway_id": gateway_id,
        "source_key": "gateway_mutable_override",
        "jsonc": json.dumps(config, ensure_ascii=False, indent=2),
        "base_file_digest": document["file_digest"],
        "base_layer_revision": document["layer_revision"],
        "base_layer_digest": document["layer_digest"],
        "expected_active_revision": document["active_revision"],
        "expected_active_digest": document["active_digest"],
        "idempotency_key": "launcher-plugin-lifecycle-enable",
    })
    saved_data = saved["data"]
    assert isinstance(saved_data, dict)
    assert saved_data["edit"]["state"] == "active"
    return saved


def _wait_for_plugin(
    client: httpx.Client,
    gateway_id: str,
    process: subprocess.Popen[str],
    *,
    plugin_id: str = "probe",
    workspace_id: str | None = None,
    state: str = "ready",
) -> dict[str, object]:
    response = _wait_for(
        client,
        "/api/gateway/service-plugins/status",
        lambda value: (
            isinstance(value.get("data"), dict)
            and any(
                isinstance(item, dict)
                and item.get("binding", {}).get("plugin_id") == plugin_id
                and item.get("binding", {}).get("workspace_id") == workspace_id
                and item.get("state") == state
                for item in value["data"].get("plugins", [])
            )
        ),
        method="POST",
        payload={"gateway_id": gateway_id},
        process=process,
        timeout_seconds=90,
    )
    data = response["data"]
    assert isinstance(data, dict)
    return next(item for item in data["plugins"] if item["binding"]["plugin_id"] == plugin_id
                and item["binding"].get("workspace_id") == workspace_id)


def _stop_launcher(
    launcher: subprocess.Popen[str],
    *,
    node: str,
    project_root: Path,
    environment: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    stopper = subprocess.Popen(
        [node, "packages/launcher/bin/bkyd.mjs", "stop"],
        cwd=project_root,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    # stop 等待 launcher PID 消失；由本测试持有的 Popen 同步回收 PID，避免
    # Linux zombie 在同一父进程内被误认为 Launcher 仍存活。
    launcher.wait(timeout=180)
    stdout, stderr = stopper.communicate(timeout=20)
    return subprocess.CompletedProcess(stopper.args, stopper.returncode, stdout, stderr)


@pytest.fixture
def launcher_environment(request, unused_tcp_port: int, integration_workspace_root_path: str) -> dict[str, str]:
    project_root = Path.cwd().resolve()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    home = context.backyard_home_for_node(request.node.nodeid)
    prepare_test_home(home)
    artifacts = context.artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)
    workspace = Path(integration_workspace_root_path).resolve()
    # 生命周期验收不调用模型，隔离配置不能依赖开发机的 Provider 凭据。
    config_path = workspace / ".bkyd/workspace.jsonc"
    workspace_config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    clear_test_provider_api_keys(workspace_config)
    workspace_config["settings"]["workspace"].setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = (
        f"http://127.0.0.1:{unused_tcp_port}"
    )
    config_path.write_text(json.dumps(workspace_config), encoding="utf-8")
    python = resolve_workspace_python_executable(project_root)
    node = shutil.which("node")
    bun = shutil.which("bun")
    if node is None or bun is None:
        raise RuntimeError("Launcher lifecycle 集成需要 Node 与 Bun")
    runtime_manifest = write_source_launcher_manifest(
        context.runtime_root_for_node(request.node.nodeid) / "runtime-manifest.json",
        python_executable=python,
    )

    token = "launcher-plugin-lifecycle-token"
    token_path = home / "state/gateway/credentials/local-token"
    token_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_private(token_path, token + "\n", sync_directory=False)
    return {
        **os.environ,
        "BACKYARD_HOME": str(home),
        "BACKYARD_PROJECT_ROOT": str(project_root),
        "BACKYARD_RUNTIME_MANIFEST": str(runtime_manifest),
        "BACKYARD_PYTHON_BIN": str(python),
        "BACKYARD_NODE_BIN": node,
        "BACKYARD_GATEWAY_PORT": str(unused_tcp_port),
        "BACKYARD_DEFAULT_USER_WORKSPACE_ROOT": str(workspace),
        "WORKSPACE_ROOT": str(workspace),
        "BACKYARD_DEVELOPMENT_RESTART_RUNNER": bun,
        "BACKYARD_DEVELOPMENT_RESTART_SCRIPT": str(project_root / "scripts/launch/dev.mjs"),
        "BACKYARD_DEVELOPMENT_RESTART_CWD": str(project_root),
    }


def test_supervisor_records_gateway_crash_once_and_recovers(
    request, launcher_environment: dict[str, str], unused_tcp_port: int,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    home = Path(launcher_environment["BACKYARD_HOME"])
    token = (home / "state/gateway/credentials/local-token").read_text().strip()
    node = launcher_environment["BACKYARD_NODE_BIN"]
    environment = {**launcher_environment, "BACKYARD_DEFAULT_BACKEND_URL": "http://127.0.0.1:1"}
    handoff = home / "state/gateway/diagnostic-handoff.json"
    with (context.artifacts_dir / "supervisor.log").open("w") as log, httpx.Client(
        base_url=f"http://127.0.0.1:{unused_tcp_port}", headers={"X-Local-Token": token}, trust_env=False,
    ) as client:
        for attempt in range(2):
            launcher = subprocess.Popen([node, "packages/launcher/bin/bkyd.mjs", "start", "--no-open"],
                env=environment, stdout=log, stderr=log, text=True)
            register_test_process(launcher, launcher.terminate)
            try:
                current = _wait_for(client, "/api/gateway/health", lambda reply: reply["code"] == 0,
                                    process=launcher, timeout_seconds=60)["data"]
                page = client.get("/api/gateway/diagnostics/history", params={"kind": "events", "window_ms": 86_400_000},
                                  headers={TARGET_GATEWAY_ID_HEADER: current["gateway_id"]}).raise_for_status().json()["data"]
                assert not page["enabled"] and not handoff.exists()
                if attempt == 0:
                    assert page["events"] == []
                    runtime_id = client.get("/api/gateway/health").raise_for_status().headers["X-Gateway-Runtime-Instance-ID"]
                    process = psutil.Process(current["process_id"])
                    assert launcher.pid in {parent.pid for parent in process.parents()}
                    process.kill()
                    assert launcher.wait(timeout=30) != 0
                    receipt = json.loads(handoff.read_text())
                    assert receipt["gateway_id"] == current["gateway_id"]
                    incident, = receipt["events"]
                    assert incident["instance_id"] == runtime_id
                    assert token not in json.dumps(receipt)
                else:
                    row, = page["events"]
                    assert row["kind"] == "gateway" and row["instance_id"] == incident["instance_id"]
                    assert row["reason"] in {"signal", "exit"} and (row["signal"] or row["exit_code"])
                    assert row["recovered_ms"] >= row["at_ms"] and not row["log_expired"]
                    (context.artifacts_dir / "gateway-events.json").write_text(json.dumps(page))
            finally:
                if launcher.poll() is None:
                    result = _stop_launcher(launcher, node=node, project_root=Path.cwd(), environment=environment)
                    assert result.returncode == 0, result.stderr
                unregister_test_process(launcher)
    assert not handoff.exists()


def test_launcher_handoff_preserves_plugin_instance_and_full_stop_exits_it(
    request,
    unused_tcp_port: int,
    launcher_environment: dict[str, str],
    plugin_source: dict,
) -> None:
    project_root = Path.cwd().resolve()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.artifacts_dir
    home = Path(launcher_environment["BACKYARD_HOME"])
    token = (home / "state/gateway/credentials/local-token").read_text().strip()
    node = launcher_environment["BACKYARD_NODE_BIN"]
    environment = launcher_environment
    archive = artifacts / "plugin.zip"
    _package_archive(archive)
    stdout_path, stderr_path = artifacts / "launcher.stdout.log", artifacts / "launcher.stderr.log"
    launcher = None
    launcher_stdout = stdout_path.open("w", encoding="utf-8")
    launcher_stderr = stderr_path.open("w", encoding="utf-8")
    plugin_process: psutil.Process | None = None
    try:
        launcher = subprocess.Popen(
            [node, "packages/launcher/bin/bkyd.mjs", "start", "--no-open"],
            cwd=project_root,
            env=environment,
            stdout=launcher_stdout,
            stderr=launcher_stderr,
            text=True,
        )
        register_test_process(launcher, launcher.terminate)
        base_url = f"http://127.0.0.1:{unused_tcp_port}"
        with httpx.Client(base_url=base_url, headers={"X-Local-Token": token},
            timeout=10, trust_env=False) as client:
            health_path = "/api/gateway/health"
            initial = _wait_for(client, health_path,
                lambda value: value.get("code") == 0,
                process=launcher, timeout_seconds=90)
            initial_data = initial["data"]
            assert isinstance(initial_data, dict)
            initial_gateway_pid = initial_data["process_id"]
            gateway_id = initial_data["gateway_id"]
            _install_and_enable(client, gateway_id=gateway_id, archive=archive)
            before_handoff = _wait_for_plugin(client, gateway_id, launcher)
            workspaces = _wait_for(client, "/api/gateway/workspaces",
                lambda value: isinstance(value.get("data"), dict) and bool(value["data"].get("items")),
                process=launcher)["data"]
            assert isinstance(workspaces, dict)
            workspace_id = workspaces["items"][0]["workspace_id"]
            # Gateway 已就绪时，实际工作区仍可能在独立恢复。
            _wait_for(client, f"/api/v1/workspaces/{workspace_id}/workspace",
                      lambda value: value.get("code") == 0, process=launcher)
            workspace_source_path = f"/api/v1/workspaces/{workspace_id}/config/sources/workspace_root_mutable_override"
            workspace_document = _json_request(client, "GET", workspace_source_path)["data"]
            assert isinstance(workspace_document, dict)
            workspace_config = commentjson.loads(str(workspace_document["jsonc"]))
            workspace_config["settings"]["workspace"].setdefault("plugins", {})["runtime"] = {"entries": [{
                "package_id": "launcher.lifecycle", "plugin_id": "workspace-probe",
                "package_version": "1.0.0", "enabled": True,
            }]}
            workspace_saved = _json_request(client, "PUT", workspace_source_path, {
                "gateway_id": gateway_id, "workspace_id": workspace_id,
                "source_key": "workspace_root_mutable_override", "jsonc": json.dumps(workspace_config),
                "base_file_digest": workspace_document["file_digest"],
                "base_layer_revision": workspace_document["layer_revision"],
                "base_layer_digest": workspace_document["layer_digest"],
                "expected_active_revision": workspace_document["active_revision"],
                "expected_active_digest": workspace_document["active_digest"],
                "idempotency_key": "launcher-workspace-plugin-enable",
            })
            workspace_saved_data = workspace_saved["data"]
            assert isinstance(workspace_saved_data, dict)
            assert workspace_saved_data["edit"]["state"] == "active"
            workspace_before = _wait_for_plugin(client, gateway_id, launcher,
                plugin_id="workspace-probe", workspace_id=workspace_id, state="sleeping")
            assert workspace_before["instance"] is None

            def call_plugin(item: dict) -> None:
                binding, instance = item["binding"], item["instance"]
                query = f"package_version={binding['package_version']}"
                if binding["workspace_id"] is not None:
                    query += f"&workspace_id={binding['workspace_id']}"
                response = client.get(f"/api/gateway/service-plugins/launcher.lifecycle/{binding['plugin_id']}/instances/"
                    f"{instance['instance_id']}/services/probe/value?{query}",
                    headers={"X-Request-ID": f"launcher-business-{instance['instance_id']}"})
                value = response.raise_for_status().json()
                assert value["pid"] == instance["process_id"]
                assert value["instance_id"] == instance["instance_id"]
                assert value["workspace_id"] == binding["workspace_id"]
                assert value["request_id"] == response.headers["X-Request-ID"]

            call_plugin(before_handoff)
            skills_path = f"/api/gateway/skill-sources/{gateway_id}/workspaces/{workspace_id}"
            original_skills = _json_request(client, "GET", skills_path)["data"]
            assert isinstance(original_skills, dict)
            assert {entry["plugin"]["plugin_id"] for entry in original_skills["entries"] if entry.get("plugin")} == {"probe", "instructions"}
            current = _json_request(client, "POST", "/api/gateway/service-plugins/status", {"gateway_id": gateway_id})["data"]
            assert isinstance(current, dict)
            declarative, = [item for item in current["plugins"] if item["binding"]["plugin_id"] == "instructions"]
            assert declarative["declarative"] is True and declarative["instance"] is None
            original_instance = before_handoff["instance"]
            assert isinstance(original_instance, dict)
            plugin_pid_before = original_instance["process_id"]
            instance_id_before = original_instance["instance_id"]

            def logging_state() -> dict:
                diagnostics = _json_request(client, "GET", "/api/gateway/diagnostics")["data"]
                assert isinstance(diagnostics, dict)
                processes = diagnostics["processes"]
                process, = [item for item in processes if item["service"] == "launcher.lifecycle/probe"]
                assert process["error"] is None, process
                return process["state"]

            initial_logging = logging_state()
            assert initial_logging["service"] == "lifecycle-probe"
            assert initial_logging["pid"] == plugin_pid_before

            source_path = "/api/gateway/config/sources/gateway_mutable_override"
            document = _json_request(client, "GET", source_path)["data"]
            assert isinstance(document, dict)
            config = commentjson.loads(str(document["jsonc"]))
            config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("plugins", {})["sources"] = {"entries": [{
                "source_id": "proof", "protocol_version": 1, "base_url": plugin_source["base_url"], "enabled": True,
            }]}
            source_saved = _json_request(client, "PUT", source_path, {
                "gateway_id": gateway_id, "source_key": "gateway_mutable_override", "jsonc": json.dumps(config),
                "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
                "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
                "expected_active_digest": document["active_digest"], "idempotency_key": "launcher-plugin-source",
            })["data"]
            assert isinstance(source_saved, dict) and source_saved["edit"]["state"] == "active"
            catalog = _json_request(client, "POST", "/api/gateway/service-plugins/source-catalog",
                {"gateway_id": gateway_id, "source_id": "proof", "query": "source"})["data"]
            assert isinstance(catalog, dict)
            acquisition = {"gateway_id": gateway_id, "source_id": "proof", "catalog_revision": catalog["catalog_revision"],
                "artifact": catalog["items"][0], "source_base_url": plugin_source["base_url"], "source_query": "source"}
            operation = {"gateway_id": gateway_id, "operation_id": "launcher-inflight-install"}
            plugin_source["download_wait_seconds"] = 120
            accepted = _json_request(client, "POST", "/api/gateway/service-plugins/install", acquisition | operation)["data"]
            assert isinstance(accepted, dict) and accepted["status"] in {"pending", "running"}
            assert plugin_source["download_started"].wait(10), "下载尚未到达原HTTP来源"

            document = _json_request(client, "GET", source_path)["data"]
            assert isinstance(document, dict)
            config = commentjson.loads(str(document["jsonc"]))
            gateway = config["settings"]["gateway"]
            interval = document["effective"]["runtime"]["gateway"]["process"]["health"]["poll_interval_seconds"]
            health = gateway["runtime"].setdefault("gateway", {}).setdefault("process", {}).setdefault("health", {})
            health["poll_interval_seconds"] = interval + 0.25
            gateway.setdefault("logging", {})["runtime"] = {"level": "warning", "pretty": False}
            pending_save = _json_request(client, "PUT", source_path, {
                "gateway_id": gateway_id,
                "source_key": "gateway_mutable_override",
                "jsonc": json.dumps(config, ensure_ascii=False, indent=2),
                "base_file_digest": document["file_digest"],
                "base_layer_revision": document["layer_revision"],
                "base_layer_digest": document["layer_digest"],
                "expected_active_revision": document["active_revision"],
                "expected_active_digest": document["active_digest"],
                "idempotency_key": "launcher-plugin-lifecycle-handoff",
            })
            pending_data = pending_save["data"]
            assert isinstance(pending_data, dict)
            assert pending_data["edit"]["state"] == "pending_restart"
            assert logging_state() == initial_logging, "pending 不得提前改变仍在使用的实例"
            pending = _wait_for(client, "/api/gateway/config/reload-status",
                lambda value: isinstance(value.get("data"), dict)
                and value["data"].get("state") == "pending_restart",
                process=launcher)
            pending_status = pending["data"]
            assert isinstance(pending_status, dict)
            candidate_ref = pending_status["candidate_ref"]
            assert isinstance(candidate_ref, str)

            # 先让已接管的真实插件拒绝候选日志应用，失败候选不能关闭原实例。
            rejection_path = (f"/api/gateway/service-plugins/launcher.lifecycle/probe/instances/"
                f"{instance_id_before}/services/probe/reject-logging?package_version=1.0.0")
            assert _json_request(client, "POST", rejection_path, {"enabled": True}) == {"enabled": True}
            failed_restart = _json_request(client, "POST", "/api/gateway/runtime/restart-development")["data"]
            assert isinstance(failed_restart, dict)
            assert failed_restart["previous_process_id"] == initial_gateway_pid
            failed_candidate = _wait_for(client, "/api/gateway/config/reload-status",
                lambda value: isinstance(value.get("data"), dict)
                and value["data"].get("state") == "recovery_required",
                process=launcher)["data"]
            assert isinstance(failed_candidate, dict)
            assert failed_candidate["candidate_ref"] == candidate_ref
            assert failed_candidate["active_revision"] == document["active_revision"]
            assert failed_candidate["last_error"], failed_candidate
            # recovery_required 是配置终态；辅助命令仍需完成候选进程的退出与输出结算。
            helper_pid = failed_restart["helper_process_id"]
            assert isinstance(helper_pid, int)
            try:
                helper = psutil.Process(helper_pid)
            except psutil.NoSuchProcess:
                helper = None
            helper_deadline = time.monotonic() + 60
            while helper is not None and process_is_alive(helper):
                assert time.monotonic() < helper_deadline, "失败候选的辅助命令尚未退出"
                time.sleep(0.1)
            still_active = _json_request(client, "GET", health_path)["data"]
            assert isinstance(still_active, dict) and still_active["process_id"] == initial_gateway_pid
            for previous in (before_handoff, workspace_before):
                previous_binding = previous["binding"]
                assert isinstance(previous_binding, dict)
                actual = _wait_for_plugin(client, gateway_id, launcher,
                    plugin_id=previous_binding["plugin_id"], workspace_id=previous_binding["workspace_id"],
                    state=previous["state"])
                assert actual["instance"] == previous["instance"]
                if actual["instance"] is not None:
                    call_plugin(actual)
            assert logging_state() == initial_logging
            assert _json_request(client, "GET", skills_path)["data"] == original_skills
            surviving_install = _json_request(client, "POST", "/api/gateway/service-plugins/install-operation", operation)["data"]
            assert isinstance(surviving_install, dict) and surviving_install["status"] == "running"
            assert surviving_install["artifact"] == accepted["artifact"]
            assert _json_request(client, "POST", rejection_path, {"enabled": False}) == {"enabled": False}
            retried = _json_request(client, "POST",
                f"/api/gateway/config/retry-restart?candidate_ref={candidate_ref}")["data"]
            assert isinstance(retried, dict) and retried["state"] == "pending_restart"
            assert retried["candidate_ref"] == candidate_ref

            restart = _json_request(client, "POST", "/api/gateway/runtime/restart-development")
            restart_data = restart["data"]
            assert isinstance(restart_data, dict)
            assert restart_data["previous_process_id"] == initial_gateway_pid
            next_health = _wait_for(client, health_path,
                lambda value: isinstance(value.get("data"), dict)
                and value["data"].get("process_id") != initial_gateway_pid,
                process=launcher)
            next_data = next_health["data"]
            assert isinstance(next_data, dict)
            assert next_data["gateway_id"] == gateway_id
            in_flight = _json_request(client, "POST", "/api/gateway/service-plugins/install-operation", operation)["data"]
            # Launcher 切换公开监听后就请求旧代停止，旧安装 owner 可能已经结清取消。
            assert isinstance(in_flight, dict) and in_flight["status"] in {"running", "cancelled"}
            assert in_flight["artifact"] == accepted["artifact"], "换代不能另建安装或改写冻结制品"
            cancelled = _json_request(client, "POST", "/api/gateway/service-plugins/cancel-install", operation)["data"]
            assert isinstance(cancelled, dict) and cancelled["cancel_requested"]
            plugin_source["release_download"].set()
            terminal = _wait_for(client, "/api/gateway/service-plugins/install-operation",
                lambda value: isinstance(value.get("data"), dict) and value["data"]["status"] == "cancelled",
                method="POST", payload=operation, process=launcher)["data"]
            # 首次受理复核目录一次；安装操作查询和跨代重启不重读目录，制品只下载一次。
            assert plugin_source["calls"] == [
                {"path": "/catalog", "query": {"query": ["source"]}},
                {"path": "/catalog", "query": {"query": ["source"]}},
                {"path": "/plugin.zip", "query": {}},
            ], "查询／跨代取消不得再次请求来源"
            after_cancel = _json_request(client, "POST", "/api/gateway/service-plugins/inventory", {"gateway_id": gateway_id})["data"]
            assert isinstance(after_cancel, dict)
            assert all(item["manifest"]["package_id"] != "source.proof" for item in after_cancel["packages"])
            _wait_for(client, "/api/gateway/config/reload-status",
                lambda value: isinstance(value.get("data"), dict)
                and value["data"].get("state") == "active"
                and value["data"].get("candidate_ref") is None,
                process=launcher)
            # 失败候选留下一次重启失败。随后成功的交接不应把旧代退役算成崩溃。
            events = client.get("/api/gateway/diagnostics/history", params={"kind": "events", "window_ms": 86_400_000},
                                headers={TARGET_GATEWAY_ID_HEADER: gateway_id}).raise_for_status().json()["data"]["events"]
            failure, = events
            assert failure["kind"] == "gateway" and failure["reason"] == "restart_failed"
            assert failure["recovered_ms"] >= failure["at_ms"]
            plugin_after = _wait_for_plugin(client, gateway_id, launcher)
            instance_after = plugin_after["instance"]
            assert isinstance(instance_after, dict)
            assert instance_after["process_id"] == plugin_pid_before
            assert instance_after["instance_id"] == instance_id_before
            workspace_after = _wait_for_plugin(client, gateway_id, launcher,
                plugin_id="workspace-probe", workspace_id=workspace_id, state="sleeping")
            assert workspace_after["instance"] == workspace_before["instance"], "Gateway 接管不能替换工作区实例"
            call_plugin(plugin_after)
            adopted_skills = _json_request(client, "GET", skills_path)["data"]
            # 订阅游标随 Gateway 进程换代，来源内容和 revision 必须保持一致。
            assert adopted_skills["user_binding_cursor"] != original_skills["user_binding_cursor"]
            assert adopted_skills == {**original_skills, "user_binding_cursor": adopted_skills["user_binding_cursor"]}
            active_config = _json_request(client, "GET", source_path)["data"]
            assert isinstance(active_config, dict)
            adopted_logging = logging_state()
            assert adopted_logging == initial_logging | {
                "level": "warning", "pretty": False, "applied_revision": active_config["active_digest"],
            }
            plugin_pid = instance_after["process_id"]
            plugin_process = psutil.Process(plugin_pid)
            instance_id = instance_after["instance_id"]
            assert plugin_pid > 0 and instance_id
            assert workspace_after["instance"] is None

            stopped = _stop_launcher(launcher, node=node, project_root=project_root,
                environment=environment)
            assert stopped.returncode == 0, stopped.stderr
            plugin_process.wait(timeout=20)
            assert not process_is_alive(plugin_process)
            unregister_test_process(launcher)

            # 完整停机后的恢复沿已保存配置，不复用旧进程或手工补建运行状态。
            launcher = subprocess.Popen(
                [node, "packages/launcher/bin/bkyd.mjs", "start", "--no-open"],
                cwd=project_root, env=environment, stdout=launcher_stdout, stderr=launcher_stderr, text=True,
            )
            register_test_process(launcher, launcher.terminate)
            cold_plugins = [_wait_for_plugin(client, gateway_id, launcher, plugin_id=plugin_id,
                workspace_id=owner, state=state) for plugin_id, owner, state in (
                    ("probe", None, "ready"), ("workspace-probe", workspace_id, "sleeping"),
                )]
            assert _json_request(client, "POST", "/api/gateway/service-plugins/install-operation", operation)["data"] == terminal
            assert sum(call["path"] == "/plugin.zip" for call in plugin_source["calls"]) == 1, \
                "普通冷启动不得重放已取消下载"
            cold_processes = []
            for old, cold in zip((plugin_after, workspace_after), cold_plugins, strict=True):
                cold_instance, old_instance = cold["instance"], old["instance"]
                assert (cold_instance is None) == (old_instance is None)
                if cold_instance is None:
                    assert cold["state"] == "sleeping" and old["state"] == "sleeping"
                    continue
                assert isinstance(old_instance, dict)
                assert cold_instance["instance_id"] != old_instance["instance_id"]
                assert cold["binding"] == old["binding"]
                call_plugin(cold)
                cold_processes.append(psutil.Process(cold_instance["process_id"]))
            # 冷启动时插件先恢复并不代表共享 Backend 已完成挂载。
            backend = _wait_for(client, "/api/v1/health",
                                lambda value: isinstance(value.get("process_id"), int), process=launcher)
            gateway = _json_request(client, "GET", health_path)["data"]
            cold_processes.extend(psutil.Process(pid) for pid in (backend["process_id"], gateway["process_id"]))
            crash_started = time.monotonic()
            launcher.kill()
            crash_result = launcher.wait(timeout=20)
            unregister_test_process(launcher)
            try:
                _, running = psutil.wait_procs(cold_processes, timeout=20)
                assert not any(process_is_alive(process) for process in running), running
                client.close()
                with socket.create_server(("127.0.0.1", unused_tcp_port)):
                    rebind_ms = (time.monotonic() - crash_started) * 1000
            finally:
                for process in cold_processes:
                    if process_is_alive(process):
                        process.kill()
                        process.wait(timeout=5)
            (artifacts / "lifecycle.json").write_text(json.dumps({
                "initial_gateway_pid": initial_gateway_pid,
                "replaced_gateway_pid": next_data["process_id"],
                "plugin_pid": plugin_pid,
                "plugin_instance_id": instance_id,
                "candidate_ref": candidate_ref,
                "failed_candidate": failed_candidate,
                "retry": retried,
                "launcher_stop_returncode": stopped.returncode,
                "plugin_exited": True,
                "workspace_preserved_instance": workspace_after["instance"],
                "workspace_exited": True,
                "cold_restored_instances": [item["instance"] for item in cold_plugins],
                "launcher_crash_returncode": crash_result,
                "crash_exited_pids": [process.pid for process in cold_processes],
                "crash_rebind_ms": rebind_ms,
                "inflight_install": {"accepted": accepted, "after_handoff": in_flight, "terminal": terminal,
                    "source_calls": plugin_source["calls"]},
            }, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        if launcher is not None:
            if launcher.poll() is None:
                try:
                    _stop_launcher(launcher, node=node, project_root=project_root,
                        environment=environment)
                finally:
                    if launcher.poll() is None:
                        launcher.terminate()
                        launcher.wait(timeout=10)
            unregister_test_process(launcher)
        launcher_stdout.close()
        launcher_stderr.close()
