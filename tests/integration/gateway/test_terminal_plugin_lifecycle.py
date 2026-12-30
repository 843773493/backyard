"""通过 Gateway 与 Workspace owner 验证正式 Terminal 插件的核心生命周期。"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import commentjson
import httpx
import pytest
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from tests.harness.performance.report import distribution
from tests.harness.python.run_context import TestRunContext
from tests.support.developer_tools import seed_developer_tools_package
from tests.support.paths import chromium_temporary_environment
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.service_plugin_probe import (
    receive_terminal_output,
    wait_for_terminal_plugin,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)

PACKAGE_ID = "backyard.developer-tools"
PLUGIN_ID = "terminal"


def _json(response: httpx.Response) -> dict[str, Any]:
    response.raise_for_status()
    value = response.json()
    if not isinstance(value, dict):
        raise TypeError(f"Gateway 响应必须是 JSON 对象: {response.request.url}")
    return value


def _cas_workspace_binding(
    client: httpx.Client,
    *,
    gateway_id: str,
    workspace_id: str,
    enabled: bool,
    package_version: str,
    idempotency_key: str,
) -> dict[str, Any]:
    source_path = f"/api/v1/workspaces/{workspace_id}/config/sources/workspace_root_mutable_override"
    headers = {"X-Backyard-Workspace-Id": workspace_id}
    document = _json(client.get(source_path, headers=headers))["data"]
    if not isinstance(document, dict):
        raise TypeError("Workspace 配置来源没有 data 对象")
    source = commentjson.loads(str(document["jsonc"]))
    source["settings"]["workspace"].setdefault("plugins", {})["runtime"] = {
        "entries": [{
            "package_id": PACKAGE_ID,
            "package_version": package_version,
            "plugin_id": PLUGIN_ID,
            "enabled": enabled,
        }],
    }
    response = _json(client.put(source_path, headers=headers, json={
        "gateway_id": gateway_id,
        "workspace_id": workspace_id,
        "source_key": "workspace_root_mutable_override",
        "jsonc": json.dumps(source, ensure_ascii=False, indent=2),
        "base_file_digest": document["file_digest"],
        "base_layer_revision": document["layer_revision"],
        "base_layer_digest": document["layer_digest"],
        "expected_active_revision": document["active_revision"],
        "expected_active_digest": document["active_digest"],
        "idempotency_key": idempotency_key,
    }))
    assert response["data"]["edit"]["state"] == "active"
    return response


def _wait_for_close(socket, *, timeout_seconds: float = 10, expected_code: int | None = None) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            socket.recv(timeout=max(0.1, deadline - time.monotonic()))
        except ConnectionClosed as error:
            if expected_code is not None:
                assert error.rcvd is not None and error.rcvd.code == expected_code
            return
    raise TimeoutError("Terminal WebSocket 未在期限内观察到 owner 版本撤权")


def _run_terminal_page(
    *,
    project_root: Path,
    context: TestRunContext,
    gateway_url: str,
    gateway_id: str,
    workspace_id: str,
    resource_id: str,
    instance_id: str,
    cookies: list[dict[str, Any]],
) -> dict[str, Any]:
    executable = (
        os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
    )
    if executable is None:
        raise FileNotFoundError("Terminal 页面验收需要可用的 Chromium")
    artifacts = context.artifacts_dir / "terminal-plugin-page"
    artifacts.mkdir(parents=True, exist_ok=True)
    input_path = artifacts / "input.json"
    input_path.write_text(json.dumps({
        "gatewayUrl": gateway_url,
        "gatewayId": gateway_id,
        "workspaceId": workspace_id,
        "resourceId": resource_id,
        "instanceId": instance_id,
        "artifactsDir": str(artifacts.resolve()),
        "chromiumExecutable": str(Path(executable).resolve()),
        "cookies": cookies,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    command = ["bun", "tests/integration/gateway/terminal_plugin_page.mjs", str(input_path.resolve())]
    protected = ["timeout", "240", "bash", "-c", 'ulimit -d 4194304; exec "$@"', "bash", *command]
    with chromium_temporary_environment(artifacts / "chromium-tmp") as temporary:
        result = subprocess.run(
            protected,
            cwd=project_root,
            env={
                **os.environ,
                **temporary,
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": str(Path(executable).resolve()),
            },
            check=False,
            capture_output=True,
            text=True,
            timeout=195,
        )
    (artifacts / "browser.stdout.raw").write_text(result.stdout, encoding="utf-8")
    (artifacts / "browser.stderr.raw").write_text(result.stderr, encoding="utf-8")
    (artifacts / "browser-process.json").write_text(json.dumps({
        "command": command,
        "protected_command": protected,
        "exit_code": result.returncode,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads((artifacts / "result.json").read_text(encoding="utf-8"))
    assert observed["gatewayId"] == gateway_id
    assert observed["workspaceId"] == workspace_id
    assert observed["resourceId"] == resource_id
    assert observed["instanceId"] == instance_id
    assert observed["pageErrors"] == []
    return observed


def _wait_for_owner_revision(
    client: httpx.Client,
    *,
    workspace_id: str,
    resource_id: str,
    previous_revision: int,
    timeout_seconds: float = 30,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    headers = {"X-Backyard-Workspace-Id": workspace_id}
    while time.monotonic() < deadline:
        resource = _json(client.get(f"/api/v1/resources/{resource_id}", headers=headers))["data"]
        if resource["owner_revision"] > previous_revision:
            return resource
        time.sleep(0.1)
    raise TimeoutError(f"Workspace owner 未递增 Terminal owner_revision: resource_id={resource_id}")


def _assert_terminal_observation_recovers(
    client: httpx.Client,
    socket,
    *,
    workspace_id: str,
    package_version: str,
    resource_id: str,
    artifacts: Path,
) -> None:
    path = f"/api/gateway/service-plugins/{PACKAGE_ID}/{PLUGIN_ID}/services/http/api/terminals/events"
    headers = {"X-Backyard-Workspace-Id": workspace_id, "X-Backyard-Resource-Owner": "workspace-terminal",
               "X-Request-ID": "terminal-observation-peer"}
    with client.stream("GET", path, headers=headers, params={"workspace_id": workspace_id,
                       "package_version": package_version}, timeout=15) as response:
        response.raise_for_status()
        events = (json.loads(line) for line in response.iter_lines())
        assert next(events)["data"] == {"resource_ids": None}
        (artifacts / "fill-terminal-observation-buffer").touch()
        socket.send(json.dumps({"type": "resize", "cols": 111, "rows": 35}))
        assert any(resource_id in (event.get("data", {}).get("resource_ids") or ()) for event in events)
        trace = artifacts / "terminal-observation-pressure.ndjson"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            records = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
            pressure = next((item for item in records if item["event"] == "pressure"), None)
            if pressure and any(item["event"] == "close" and item["id"] == pressure["id"] for item in records) and any(
                item["event"] == "open" and not item["peer"] and item["id"] > pressure["id"] for item in records
            ):
                assert not any(item["event"] == "close" and item["peer"] for item in records)
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"Backend 未恢复原 Terminal 观察: {trace}")
        marker = f"terminal-observation-recovered-{time.time_ns()}"
        socket.send(json.dumps({"type": "input", "data": f"printf '{marker}\\n'\n"}))
        receive_terminal_output(socket, marker)


def test_terminal_package_runs_through_gateway_owner_and_exact_instance_routes(
    request: pytest.FixtureRequest,
    unused_tcp_port: int,
    prepared_developer_tools_package: Path,
) -> None:
    project_root = Path.cwd().resolve()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    context.artifacts_dir.mkdir(parents=True, exist_ok=True)
    template = project_root / "tests/fixtures/workspaces/default_test_workspace"
    workspace_config = project_root / "configs/tests/workspace/default.jsonc"
    workspace_schema = project_root / "configs/workspace_schema.jsonc"
    gateway_workspace = prepare_test_workspace(
        workspace_root=context.workspace_root / "gateway-default",
        template_root=template,
        template_items=(),
    )
    workspace = prepare_test_workspace(
        workspace_root=context.workspace_root / "terminal-workspace",
        template_root=template,
        template_items=(),
    )
    for root in (gateway_workspace, workspace):
        install_test_workspace_config(
            workspace_root=root,
            config_path=workspace_config,
            schema_path=workspace_schema,
        )
        config_path = root / ".bkyd/workspace.jsonc"
        config = commentjson.loads(config_path.read_text(encoding="utf-8"))
        config["settings"]["workspace"].setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})[
            "url"
        ] = f"http://127.0.0.1:{unused_tcp_port}"
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    gateway_home = context.backyard_home_for_node(request.node.nodeid)
    package_version = prepared_developer_tools_package.name
    seed_developer_tools_package(prepared_developer_tools_package, gateway_home)
    pressure_preload = project_root / "tests/integration/gateway/terminal_observation_pressure.mjs"
    gateway = start_gateway_process(
        workspace_root=gateway_workspace,
        default_backend_url=None,
        port=unused_tcp_port,
        backyard_home=gateway_home,
        artifacts_dir=context.artifacts_dir,
        extra_env={
            "NODE_OPTIONS": (os.environ.get("NODE_OPTIONS", "") + " --import=" + pressure_preload.as_uri()).strip(),
            "BACKYARD_TEST_TERMINAL_OBSERVATION_DIR": str(context.artifacts_dir),
        },
    )
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=30,
            trust_env=False,
        ) as client:
            gateway_id = str(_json(client.get("/api/gateway/health"))["data"]["gateway_id"])
            managed = _json(client.post("/api/gateway/managed-workspaces", json={
                "root_path": str(workspace),
                "name": "Terminal plugin lifecycle",
                "create_directory": False,
            }, timeout=75))["data"]
            workspace_id = next(
                item["workspace_id"] for item in managed["items"]
                if item["gateway_id"] == gateway_id and item["name"] == "Terminal plugin lifecycle"
            )
            _cas_workspace_binding(client, gateway_id=gateway_id, workspace_id=workspace_id,
                enabled=True, package_version=package_version, idempotency_key="terminal-plugin-lifecycle-enable")
            sleeping = wait_for_terminal_plugin(client, gateway_id=gateway_id, workspace_id=workspace_id, state="sleeping")
            assert sleeping["instance"] is None
            workspace_headers = {"X-Backyard-Workspace-Id": workspace_id}
            session = _json(client.post("/api/v1/sessions", headers=workspace_headers,
                json={"title": "Gateway Terminal plugin lifecycle"}))["data"]
            resource = _json(client.post("/api/v1/resources/terminals", headers=workspace_headers, json={
                "session_id": session["session_id"],
                "thread_id": session["thread_id"],
                "retention_scope": "workspace",
                "title": "Gateway plugin PTY",
                "cwd_relative": ".",
                "cols": 100,
                "rows": 30,
            }, timeout=45))["data"]
            assert resource["status"] == "running"
            assert resource["retention_scope"] == "workspace"
            ready = wait_for_terminal_plugin(client, gateway_id=gateway_id, workspace_id=workspace_id, state="ready")
            old_instance = ready["instance"]
            assert old_instance["services"] == [
                {"service_id": "http", "service_type": "terminal", "protocol": "http"},
                {"service_id": "socket", "service_type": "terminal", "protocol": "websocket"},
            ]

            # 旧 Terminal Manager 代理已下线；产品只能经 Gateway 管理的正式插件实例访问。
            legacy_http = client.get(
                f"/api/gateway/workspaces/{workspace_id}/terminal-manager/health",
            )
            assert legacy_http.status_code == 404, legacy_http.text
            legacy_socket_url = (
                f"ws://127.0.0.1:{gateway.port}/api/gateway/workspaces/"
                f"{workspace_id}/terminal-manager/terminal"
            )
            with pytest.raises(InvalidStatus) as legacy_socket:
                connect(legacy_socket_url, open_timeout=5, close_timeout=1)
            # 已删除的 WebSocket 路由沿 Starlette 的未接受连接合同返回 403。
            assert legacy_socket.value.response.status_code == 403

            plugin_http_root = (
                f"/api/gateway/service-plugins/{PACKAGE_ID}/{PLUGIN_ID}/instances/"
                f"{old_instance['instance_id']}/services/http"
            )
            plugin_query = {"package_version": package_version, "workspace_id": workspace_id}
            missing_owner = client.get(
                f"{plugin_http_root}/api/terminals", params=plugin_query,
                headers={"X-Backyard-Workspace-Id": workspace_id},
            )
            assert missing_owner.status_code == 403, missing_owner.text

            samples = []
            for index in range(21):
                started = time.perf_counter()
                observed = client.get(f"{plugin_http_root}/api/terminals", params=plugin_query, headers={
                    "X-Backyard-Resource-Owner": "workspace-terminal",
                    "X-Request-ID": f"terminal-plugin-warm-{index}",
                })
                envelope = _json(observed)
                elapsed_ms = (time.perf_counter() - started) * 1000
                assert resource["resource_id"] in {item["terminal_id"] for item in envelope["data"]}
                request_id = observed.headers["X-Request-ID"]
                assert request_id == f"terminal-plugin-warm-{index}"
                samples.append({"elapsed_ms": elapsed_ms, "response_bytes": len(observed.content), "request_id": request_id})
            warm = distribution([sample["elapsed_ms"] for sample in samples[1:]])
            (context.artifacts_dir / "terminal-plugin-warm-read.json").write_text(json.dumps({
                "terminal_count": len(envelope["data"]), "http_requests_per_sample": 1,
                "external_wait": None, "first": samples[0], "samples": samples[1:], "distribution": warm,
            }, indent=2), encoding="utf-8")
            assert warm["p95_ms"] <= 500 and warm["max_ms"] <= 1500, warm
            grant = _json(client.post(
                f"/api/v1/resources/{resource['resource_id']}/transport-grant",
                headers=workspace_headers,
                json={"expected_revision": resource["owner_revision"]},
            ))["data"]
            service = grant["service"]
            unused_pre_restart_grant = _json(client.post(
                f"/api/v1/resources/{resource['resource_id']}/transport-grant",
                headers=workspace_headers,
                json={"expected_revision": resource["owner_revision"]},
            ))["data"]
            assert service == {
                "gateway_id": gateway_id,
                "package_id": PACKAGE_ID,
                "package_version": package_version,
                "plugin_id": PLUGIN_ID,
                "instance_id": old_instance["instance_id"],
                "service_id": "socket",
                "workspace_id": workspace_id,
            }
            query = urlencode({
                "workspace_id": service["workspace_id"],
                "package_version": service["package_version"],
                "token": client.headers["X-Local-Token"],
                "target_gateway_id": service["gateway_id"],
            })
            old_socket_url = (
                f"ws://127.0.0.1:{gateway.port}/api/gateway/service-plugins/{PACKAGE_ID}/{PLUGIN_ID}"
                f"/instances/{service['instance_id']}/services/socket/terminal?{query}"
            )
            socket = connect(old_socket_url, open_timeout=10, close_timeout=3)
            try:
                socket.send(json.dumps({
                    "type": "attach",
                    "terminalId": resource["resource_id"],
                    "grantToken": grant["grant_token"],
                    "cols": 100,
                    "rows": 30,
                }))
                attached = json.loads(socket.recv(timeout=10))
                assert attached["type"] == "attached"
                managed_workspaces = _json(client.get("/api/gateway/workspaces"))["data"]["items"]
                managed_workspace = next(item for item in managed_workspaces if item["workspace_id"] == workspace_id)
                backend_generation = managed_workspace["backend_generation"]
                assert backend_generation
                control_token = client.headers["X-Local-Token"]
                # 用原认证交接入口推进到期边沿；该 Workspace 和 Gateway Home 均由本测试隔离。
                activity_path = f"/api/internal/service-plugins/workspaces/{workspace_id}/activity"
                idle_revision = 1_000_000
                activity_headers = {
                    "X-Backyard-Backend-Generation": backend_generation,
                    "X-Local-Token": control_token,
                }
                _json(client.post(activity_path, headers=activity_headers, json={
                    "activity_revision": idle_revision, "active": False,
                }))
                after_idle = wait_for_terminal_plugin(
                    client, gateway_id=gateway_id, workspace_id=workspace_id, state="ready",
                )
                assert after_idle["instance"]["instance_id"] == old_instance["instance_id"]
                assert after_idle["instance"]["process_id"] == old_instance["process_id"]
                idle_resource = _json(client.get(
                    f"/api/v1/resources/{resource['resource_id']}", headers=workspace_headers,
                ))["data"]
                assert idle_resource["status"] == "running", idle_resource
                assert idle_resource["metadata"]["os_pid"] == resource["metadata"]["os_pid"]
                idle_marker = f"terminal-after-idle-{time.time_ns()}"
                socket.send(json.dumps({"type": "input", "data": f"printf '{idle_marker}\\n'\n"}))
                receive_terminal_output(socket, idle_marker)

                _json(client.post(activity_path, headers=activity_headers, json={
                    "activity_revision": idle_revision + 1, "active": True,
                }))
                after_resume = wait_for_terminal_plugin(
                    client, gateway_id=gateway_id, workspace_id=workspace_id, state="ready",
                )
                assert after_resume["instance"]["instance_id"] == old_instance["instance_id"]
                assert after_resume["instance"]["process_id"] == old_instance["process_id"]
                (context.artifacts_dir / "terminal-actual-idle-handoff.json").write_text(json.dumps({
                    "workspace_id": workspace_id,
                    "backend_generation": backend_generation,
                    "control_token_source": "isolated Gateway client local-token header",
                    "simulated_idle_activity_revision": idle_revision,
                    "instance_id": old_instance["instance_id"],
                    "plugin_process_id": old_instance["process_id"],
                    "terminal_resource_id": resource["resource_id"],
                    "terminal_pid": resource["metadata"]["os_pid"],
                    "terminal_status_after_idle": idle_resource["status"],
                    "resumed_activity_revision": idle_revision + 1,
                    "instance_id_after_resume": after_resume["instance"]["instance_id"],
                    "plugin_process_id_after_resume": after_resume["instance"]["process_id"],
                    "resource_command_after_idle": idle_marker,
                }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                socket.send(json.dumps({"type": "resize", "cols": 120, "rows": 45}))
                resize_deadline = time.monotonic() + 5
                while True:
                    resized = _json(client.get(
                        f"/api/v1/resources/{resource['resource_id']}", headers=workspace_headers,
                    ))["data"]
                    if (resized["metadata"]["cols"], resized["metadata"]["rows"]) == (120, 45):
                        break
                    assert time.monotonic() < resize_deadline, resized
                    time.sleep(0.05)
                stamp = time.time_ns()
                marker = f"gateway-plugin-{stamp}"
                bundled_rg = shlex.quote(str(project_root / "out/native/ripgrep/rg"))
                # 分开传入标记的两部分，避免把终端的输入回显当成执行结果。
                command = f'test "$(command -v rg)" = {bundled_rg} && printf "gateway-plugin-%s\\n" {stamp}'
                socket.send(json.dumps({"type": "input", "data": command + "\n"}))
                output = receive_terminal_output(socket, marker)
                assert output["terminalId"] == resource["resource_id"]
                _assert_terminal_observation_recovers(
                    client, socket, workspace_id=workspace_id, package_version=package_version,
                    resource_id=resource["resource_id"], artifacts=context.artifacts_dir,
                )

                def connect_thread(thread):
                    current = _json(client.get(
                        f"/api/v1/resources/{resource['resource_id']}", headers=workspace_headers,
                    ))["data"]
                    ticket = _json(client.post(
                        f"/api/v1/resources/{resource['resource_id']}/transport-grant", headers=workspace_headers,
                        json={"expected_revision": current["owner_revision"], "thread": thread},
                    ))["data"]
                    connection = connect(old_socket_url, open_timeout=10, close_timeout=3)
                    connection.send(json.dumps({"type": "attach", "terminalId": resource["resource_id"],
                                                "grantToken": ticket["grant_token"]}))
                    assert json.loads(connection.recv(timeout=10))["type"] == "attached"
                    return connection

                thread_a = {"session_id": session["session_id"], "thread_id": session["thread_id"]}
                peer = _json(client.post("/api/v1/sessions", headers=workspace_headers,
                                        json={"title": "Terminal peer"}))["data"]
                thread_b = {"session_id": peer["session_id"], "thread_id": peer["thread_id"]}
                with connect_thread(thread_a) as socket_a:
                    associated = _json(client.post(
                        f"/api/v1/resources/{resource['resource_id']}/attach", headers=workspace_headers,
                        json={"expected_revision": resource["owner_revision"], "thread": thread_b},
                    ))["data"]
                    # 新增关联不踢掉仍合法的Thread和workspace面板连接。
                    marker_a = f"still-associated-{time.time_ns()}"
                    socket_a.send(json.dumps({"type": "input", "data": f"printf '{marker_a}\\n'\n"}))
                    receive_terminal_output(socket_a, marker_a)
                    receive_terminal_output(socket, marker_a)
                    with connect_thread(thread_b) as socket_b:
                        detached = _json(client.post(
                            f"/api/v1/resources/{resource['resource_id']}/detach", headers=workspace_headers,
                            json={"expected_revision": associated["owner_revision"], "thread": thread_a},
                        ))["data"]
                        _wait_for_close(socket_a, expected_code=4009)
                        denied = client.post(
                            f"/api/v1/resources/{resource['resource_id']}/transport-grant", headers=workspace_headers,
                            json={"expected_revision": detached["owner_revision"], "thread": thread_a},
                        )
                        assert denied.status_code == 409, denied.text
                        marker_b = f"surviving-association-{time.time_ns()}"
                        socket_b.send(json.dumps({"type": "input", "data": f"printf '{marker_b}\\n'\n"}))
                        receive_terminal_output(socket_b, marker_b)
                        receive_terminal_output(socket, marker_b)
                        _json(client.post(
                            f"/api/v1/resources/{resource['resource_id']}/detach", headers=workspace_headers,
                            json={"expected_revision": detached["owner_revision"], "thread": thread_b},
                        ))
                        _wait_for_close(socket_b, expected_code=4009)
                page = _run_terminal_page(
                    project_root=project_root,
                    context=context,
                    gateway_url=f"http://127.0.0.1:{gateway.port}",
                    gateway_id=gateway_id,
                    workspace_id=workspace_id,
                    resource_id=resource["resource_id"],
                    instance_id=old_instance["instance_id"],
                    cookies=[{"name": cookie.name, "value": cookie.value,
                              "url": f"http://127.0.0.1:{gateway.port}"} for cookie in client.cookies.jar],
                )
                assert str(page["marker"]).startswith("terminal-page-")

                client.post(
                    f"/api/gateway/workspaces/{workspace_id}/runtime/restart-safe",
                    timeout=150,
                ).raise_for_status()
                after_backend_restart = wait_for_terminal_plugin(
                    client, gateway_id=gateway_id, workspace_id=workspace_id, state="ready",
                )
                assert after_backend_restart["instance"]["instance_id"] == old_instance["instance_id"]
                assert after_backend_restart["instance"]["process_id"] == old_instance["process_id"]
                recovered_resource = _wait_for_owner_revision(
                    client, workspace_id=workspace_id, resource_id=resource["resource_id"],
                    previous_revision=grant["owner_revision"],
                )
                assert recovered_resource["resource_id"] == resource["resource_id"]
                assert recovered_resource["workspace_id"] == workspace_id
                assert recovered_resource["metadata"]["os_pid"] == resource["metadata"]["os_pid"]
                _wait_for_close(socket)

                socket.close()
                stale_socket = connect(old_socket_url, open_timeout=10, close_timeout=3)
                stale_socket.send(json.dumps({
                    "type": "attach",
                    "terminalId": resource["resource_id"],
                    "grantToken": unused_pre_restart_grant["grant_token"],
                }))
                stale_grant = json.loads(stale_socket.recv(timeout=5))
                assert stale_grant["type"] == "error", stale_grant
                with pytest.raises(ConnectionClosed) as handshake_failed:
                    stale_socket.recv(timeout=5)
                assert handshake_failed.value.rcvd.code == 4008
                stale_socket.close()

                recovered_grant = _json(client.post(
                    f"/api/v1/resources/{resource['resource_id']}/transport-grant",
                    headers=workspace_headers,
                    json={"expected_revision": recovered_resource["owner_revision"]},
                ))["data"]
                assert recovered_grant["owner_revision"] == recovered_resource["owner_revision"]
                assert recovered_grant["service"] == service
                socket = connect(old_socket_url, open_timeout=10, close_timeout=3)
                socket.send(json.dumps({
                    "type": "attach",
                    "terminalId": resource["resource_id"],
                    "grantToken": recovered_grant["grant_token"],
                    "cols": 100,
                    "rows": 30,
                }))
                reattached = json.loads(socket.recv(timeout=10))
                assert reattached["type"] == "attached", reattached
                marker_after_restart = f"gateway-backend-restart-{time.time_ns()}"
                socket.send(json.dumps({"type": "input", "data": f"printf '{marker_after_restart}\\n'\n"}))
                receive_terminal_output(socket, marker_after_restart)

                closed = _json(client.post(
                    f"/api/v1/resources/{resource['resource_id']}/stop", headers=workspace_headers,
                    json={"expected_revision": recovered_resource["owner_revision"]},
                ))["data"]
                assert closed["status"] == "terminated", closed
                assert closed["reconciliation_status"] == "verified", closed
                _wait_for_close(socket)

                survivor = _json(client.post("/api/v1/resources/terminals", headers=workspace_headers, json={
                    "session_id": session["session_id"], "thread_id": session["thread_id"],
                    "retention_scope": "workspace", "title": "Explicit plugin restart",
                    "cwd_relative": ".", "cols": 100, "rows": 30,
                }))["data"]
                survivor_grant = _json(client.post(
                    f"/api/v1/resources/{survivor['resource_id']}/transport-grant", headers=workspace_headers,
                    json={"expected_revision": survivor["owner_revision"]},
                ))["data"]
                socket.close()
                socket = connect(old_socket_url, open_timeout=10, close_timeout=3)
                socket.send(json.dumps({"type": "attach", "terminalId": survivor["resource_id"],
                    "grantToken": survivor_grant["grant_token"]}))
                assert json.loads(socket.recv(timeout=10))["type"] == "attached"
                restart_request = {
                    "gateway_id": gateway_id,
                    "workspace_id": workspace_id,
                    "package_id": PACKAGE_ID,
                    "package_version": package_version,
                    "plugin_id": PLUGIN_ID,
                    "revision": after_backend_restart["revision"],
                    "expected_instance_id": old_instance["instance_id"],
                    "operation_id": "terminal-live-restart",
                }
                restart_route = "/api/gateway/service-plugins/restart"
                restarted = _json(client.post(restart_route, json=restart_request))["data"]
                assert _json(client.post(restart_route, json=restart_request))["data"] == restarted
                assert restarted["operation_id"] == restart_request["operation_id"]
                assert restarted["revision"] == restart_request["revision"]
                stale = client.post(restart_route, json=restart_request | {"operation_id": "stale-client"})
                assert stale.status_code == 409, stale.text
                new_instance = restarted["instance"]
                assert new_instance["instance_id"] != old_instance["instance_id"]
                _wait_for_close(socket)
                with pytest.raises(InvalidStatus) as old_route:
                    connect(old_socket_url, open_timeout=5, close_timeout=1)
                assert old_route.value.response.status_code == 409
                old_http_route = (
                    f"/api/gateway/service-plugins/{PACKAGE_ID}/{PLUGIN_ID}/instances/"
                    f"{old_instance['instance_id']}/services/http/api/terminals"
                    f"?package_version={package_version}&workspace_id={workspace_id}"
                )
                assert client.get(old_http_route, headers={
                    "X-Backyard-Resource-Owner": "workspace-terminal",
                }).status_code == 409
                missing = _json(client.get(
                    f"/api/v1/resources/{survivor['resource_id']}", headers=workspace_headers,
                ))["data"]
                assert missing["status"] == "exited"
                assert missing["reconciliation_status"] == "verified"
                assert missing["metadata"]["os_pid"] == survivor["metadata"]["os_pid"]
                assert missing["error"] is None
                rejected = client.post(f"/api/v1/resources/{survivor['resource_id']}/transport-grant",
                    headers=workspace_headers, json={"expected_revision": missing["owner_revision"]})
                assert rejected.status_code == 409 and "不在运行状态" in rejected.text, rejected.text
                current_http_route = old_http_route.replace(old_instance["instance_id"], new_instance["instance_id"])
                records = _json(client.get(current_http_route, headers={
                    "X-Backyard-Resource-Owner": "workspace-terminal",
                }))["data"]
                retained, = [record for record in records if record["terminal_id"] == survivor["resource_id"]]
                assert retained["release_reason"] == "terminal_plugin_control" and retained["ended_at"]
                page_resources = set(page["embeddedResult"]["createdIds"])
                assert len(page_resources) == 5
                assert {record["terminal_id"] for record in records} == {
                    resource["resource_id"], survivor["resource_id"], *page_resources,
                }
                assert {record["terminal_id"] for record in records
                        if record["status"] == "deleted" and record["reconciliation_status"] == "verified"} == page_resources

                _cas_workspace_binding(client, gateway_id=gateway_id, workspace_id=workspace_id, package_version=package_version,
                    enabled=False, idempotency_key="terminal-plugin-lifecycle-disable")
                stopped = wait_for_terminal_plugin(client, gateway_id=gateway_id, workspace_id=workspace_id, state="stopped")
                assert stopped["instance"] is None
                inventory = _json(client.post(
                    "/api/gateway/service-plugins/inventory", json={"gateway_id": gateway_id},
                ))["data"]
                entry = next(item for item in inventory["packages"] if
                             (item["manifest"]["package_id"], item["manifest"]["version"]) == (PACKAGE_ID, package_version))
                blocked = client.post("/api/gateway/service-plugins/uninstall", json={
                    "gateway_id": gateway_id,
                    "operation_id": "terminal-uninstall-referenced-package",
                    "installation_id": entry["installation_id"],
                    "package_id": PACKAGE_ID,
                    "package_version": package_version,
                })
                assert blocked.status_code == 409, blocked.text
            finally:
                socket.close()
    finally:
        close_gateway_process(gateway)
