from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import commentjson
import httpx
import pytest
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from tests.harness.python.run_context import TestRunContext
from tests.support.developer_tools import seed_developer_tools_package
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.service_plugin_probe import receive_plugin_socket_message
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)

PACKAGE_ID = "backyard.developer-tools"
PLUGIN_ID = "browser"


def _json(response: httpx.Response) -> dict[str, Any]:
    assert response.is_success, f"Gateway 请求失败: status={response.status_code}, body={response.text}"
    value = response.json()
    if not isinstance(value, dict):
        raise TypeError(f"Gateway 响应必须是 JSON 对象: {response.request.url}")
    return value


def _enable_browser(client: httpx.Client, *, gateway_id: str, workspace_id: str, package_version: str, idempotency_key: str) -> None:
    path = f"/api/v1/workspaces/{workspace_id}/config/sources/workspace_root_mutable_override"
    headers = {"X-Backyard-Workspace-Id": workspace_id}
    document = _json(client.get(path, headers=headers))["data"]
    config = commentjson.loads(str(document["jsonc"]))
    config["settings"]["workspace"].setdefault("plugins", {}).setdefault("runtime", {})["entries"] = [{
        "package_id": PACKAGE_ID,
        "package_version": package_version,
        "plugin_id": PLUGIN_ID,
        "enabled": True,
    }]
    result = _json(client.put(path, headers=headers, json={
        "gateway_id": gateway_id,
        "workspace_id": workspace_id,
        "source_key": "workspace_root_mutable_override",
        "jsonc": json.dumps(config, ensure_ascii=False, indent=2),
        "base_file_digest": document["file_digest"],
        "base_layer_revision": document["layer_revision"],
        "base_layer_digest": document["layer_digest"],
        "expected_active_revision": document["active_revision"],
        "expected_active_digest": document["active_digest"],
        "idempotency_key": idempotency_key,
    }))
    assert result["data"]["edit"]["state"] == "active", result


def _wait_for_browser_plugin(client: httpx.Client, *, gateway_id: str, workspace_id: str, state: str = "ready") -> dict[str, Any]:
    deadline = time.monotonic() + 90
    last: Any = None
    while time.monotonic() < deadline:
        data = _json(client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id}))["data"]
        last = next((plugin for plugin in data["plugins"]
            if plugin["binding"]["package_id"] == PACKAGE_ID
            and plugin["binding"]["plugin_id"] == PLUGIN_ID
            and plugin["binding"]["workspace_id"] == workspace_id), None)
        if last is not None and last["state"] in {state, "failed"}:
            break
        time.sleep(0.2)
    assert last is not None and last["state"] == state, f"Browser 插件未进入 {state}: {last}"
    return last


def test_browser_plugin_runs_through_workspace_owner_and_exact_gateway_routes(
    request: pytest.FixtureRequest,
    unused_tcp_port: int,
    prepared_developer_tools_package: Path,
) -> None:
    project_root = Path.cwd().resolve()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    template = project_root / "tests/fixtures/workspaces/default_test_workspace"
    gateway_workspace = prepare_test_workspace(
        workspace_root=context.workspace_root / "gateway-default", template_root=template, template_items=(),
    )
    workspace = prepare_test_workspace(
        workspace_root=context.workspace_root / "browser-workspace", template_root=template, template_items=(),
    )
    peer_workspace = prepare_test_workspace(
        workspace_root=context.workspace_root / "peer-browser-workspace", template_root=template, template_items=(),
    )
    for root in (gateway_workspace, workspace, peer_workspace):
        install_test_workspace_config(
            workspace_root=root,
            config_path=project_root / "configs/tests/workspace/default.jsonc",
            schema_path=project_root / "configs/workspace_schema.jsonc",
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
    gateway = start_gateway_process(
        workspace_root=gateway_workspace,
        default_backend_url=None,
        port=unused_tcp_port,
        backyard_home=context.backyard_home_for_node(request.node.nodeid),
        artifacts_dir=context.artifacts_dir,
        extra_env={name: "browser-plugin-test-key" for name in (
            "KILO_API_KEY", "TEST_REPLAY_API_KEY", "OPENROUTER_API_KEY",
        )},
    )
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
            timeout=45, trust_env=False,
        ) as client:
            gateway_id = _json(client.get("/api/gateway/health"))["data"]["gateway_id"]
            managed = _json(client.post("/api/gateway/managed-workspaces", json={
                "root_path": str(workspace), "name": "Browser plugin lifecycle", "create_directory": False,
            }, timeout=75))["data"]
            workspace_id = next(item["workspace_id"] for item in managed["items"]
                if item["gateway_id"] == gateway_id and item["name"] == "Browser plugin lifecycle")
            peers = _json(client.post("/api/gateway/managed-workspaces", json={
                "root_path": str(peer_workspace), "name": "Peer Browser plugin", "create_directory": False,
            }, timeout=75))["data"]
            peer_id = next(item["workspace_id"] for item in peers["items"]
                if item["gateway_id"] == gateway_id and item["name"] == "Peer Browser plugin")
            _enable_browser(client, gateway_id=gateway_id, workspace_id=peer_id,
                package_version=package_version, idempotency_key="peer-browser-enable")
            assert _wait_for_browser_plugin(client, gateway_id=gateway_id, workspace_id=peer_id, state="sleeping")["instance"] is None
            peer_headers = {"X-Backyard-Workspace-Id": peer_id}
            peer_session = _json(client.post("/api/v1/sessions", headers=peer_headers,
                json={"title": "Peer Browser owner"}))["data"]
            peer_resource = _json(client.post("/api/v1/resources/browsers", headers=peer_headers, json={
                "session_id": peer_session["session_id"], "thread_id": peer_session["thread_id"],
                "retention_scope": "workspace", "title": "Independent peer Browser",
                "url": "data:text/html,<title>peer-browser-preserved</title>",
            }))["data"]

            peer_plugin = _wait_for_browser_plugin(client, gateway_id=gateway_id, workspace_id=peer_id)
            # 包已由 session fixture 准备并复制到本场景隔离 Home；此用例证明 Browser 业务路由。
            _enable_browser(client, gateway_id=gateway_id, workspace_id=workspace_id,
                package_version=package_version, idempotency_key="browser-plugin-lifecycle-enable")
            assert _wait_for_browser_plugin(
                client, gateway_id=gateway_id, workspace_id=workspace_id, state="sleeping",
            )["instance"] is None

            # Gateway 发布原 Browser 页面与模块，不启动第二个前端服务。
            page = client.get("/api/gateway/attach/browser/index.html")
            assert page.status_code == 200 and 'src="./main.js"' in page.text
            assert client.get("/api/gateway/attach/browser/config.js").status_code == 404

            workspace_headers = {"X-Backyard-Workspace-Id": workspace_id}
            session = _json(client.post("/api/v1/sessions", headers=workspace_headers,
                json={"title": "Browser plugin lifecycle"}))["data"]
            resource = _json(client.post("/api/v1/resources/browsers", headers=workspace_headers, json={
                "session_id": session["session_id"], "thread_id": session["thread_id"],
                "retention_scope": "workspace", "title": "Gateway Browser plugin",
                "url": "about:blank",
            })) ["data"]
            assert resource["kind"] == "browser" and resource["status"] == "running"

            plugin = _wait_for_browser_plugin(client, gateway_id=gateway_id, workspace_id=workspace_id)
            instance = plugin["instance"]
            assert instance["instance_id"] != peer_plugin["instance"]["instance_id"]
            assert instance["process_id"] != peer_plugin["instance"]["process_id"]
            assert instance["services"] == [
                {"service_id": "http", "service_type": "browser", "protocol": "http"},
                {"service_id": "socket", "service_type": "browser", "protocol": "websocket"},
            ]

            grant = _json(client.post(f"/api/v1/resources/{resource['resource_id']}/transport-grant",
                headers=workspace_headers,
                json={"expected_revision": resource["owner_revision"]})) ["data"]
            service = grant["service"]
            assert service == {
                "gateway_id": gateway_id, "package_id": PACKAGE_ID, "package_version": package_version,
                "plugin_id": PLUGIN_ID, "instance_id": instance["instance_id"],
                "service_id": "socket", "workspace_id": workspace_id,
            }
            query = urlencode({
                "workspace_id": workspace_id, "package_version": package_version,
                "target_gateway_id": gateway_id, "token": client.headers["X-Local-Token"],
            })
            socket_url = (
                f"ws://127.0.0.1:{gateway.port}/api/gateway/service-plugins/{PACKAGE_ID}/{PLUGIN_ID}"
                f"/instances/{instance['instance_id']}/services/socket/browser?{query}"
            )
            with connect(socket_url, open_timeout=10, close_timeout=3) as socket:
                socket.send(json.dumps({
                    "type": "attach", "browserId": resource["resource_id"],
                    "grantToken": grant["grant_token"],
                }))
                attached = receive_plugin_socket_message(socket, "attached")
                assert attached["browserId"] == resource["resource_id"]

                operated = _json(client.post(
                    f"/api/v1/resources/{resource['resource_id']}/browser-operation",
                    headers=workspace_headers,
                    json={
                        "expected_revision": resource["owner_revision"],
                        "thread": resource["source_thread"],
                        "action": "navigate",
                        "payload": {"type": "url", "url": "data:text/html,<title>plugin-route</title>"},
                    },
                ))["data"]["browser"]
                assert operated["metadata"]["pages"][0]["title"] == "plugin-route", operated

                service_root = (
                    f"/api/gateway/service-plugins/{PACKAGE_ID}/{PLUGIN_ID}"
                    f"/instances/{instance['instance_id']}/services/http"
                )
                service_params = {"workspace_id": workspace_id, "package_version": package_version}
                owner_headers = {
                    "X-Backyard-Workspace-Id": workspace_id,
                    "X-Backyard-Target-Gateway-Id": gateway_id,
                    "X-Backyard-Resource-Owner": "workspace-browser",
                }
                locked = _json(client.patch(
                    f"{service_root}/api/browsers/{resource['resource_id']}/agent-lock",
                    params=service_params, headers=owner_headers,
                    json={"locked": True, "owner_id": "user_browser_plugin_lifecycle"},
                ))["data"]
                assert locked["browser"]["agent_access_locked"] is True
                blocked = client.post(
                    f"{service_root}/api/browsers/{resource['resource_id']}/navigate",
                    params=service_params,
                    headers={**owner_headers, "X-Backyard-Actor": "agent"},
                    json={"type": "url", "url": "data:text/html,<title>must-stay-locked</title>"},
                )
                assert blocked.status_code == 423, blocked.text
                missing_owner_control = client.post(
                    f"{service_root}/api/browsers/{resource['resource_id']}/navigate",
                    params=service_params,
                    headers={"X-Backyard-Workspace-Id": workspace_id,
                             "X-Backyard-Target-Gateway-Id": gateway_id,
                             "X-Backyard-Actor": "user:http"},
                    json={"type": "url", "url": "data:text/html,<title>must-not-run</title>"},
                )
                assert missing_owner_control.status_code == 403, missing_owner_control.text
                unlocked = _json(client.patch(
                    f"{service_root}/api/browsers/{resource['resource_id']}/agent-lock",
                    params=service_params, headers=owner_headers,
                    json={"locked": False, "owner_id": "user_browser_plugin_lifecycle"},
                ))["data"]
                assert unlocked["browser"]["agent_access_locked"] is False
                navigated = _json(client.post(
                    f"{service_root}/api/browsers/{resource['resource_id']}/navigate",
                    params=service_params,
                    headers={**owner_headers, "X-Backyard-Actor": "user:http"},
                    json={"type": "url", "url": "data:text/html,<title>artifact-read</title>"},
                ))["data"]
                screenshot = _json(client.post(
                    f"{service_root}/api/browsers/{resource['resource_id']}/screenshot",
                    params=service_params, headers=owner_headers, json={"selector": "body"},
                ))["data"]
                screenshot_id = screenshot["screenshot_id"]
                artifact = client.get(
                    f"{service_root}/api/browsers/{resource['resource_id']}/screenshots/{screenshot_id}",
                    params=service_params,
                    headers={"X-Backyard-Workspace-Id": workspace_id,
                             "X-Backyard-Target-Gateway-Id": gateway_id},
                )
                assert artifact.status_code == 200, artifact.text
                assert artifact.content.startswith(b"\x89PNG\r\n\x1a\n")
                missing_artifact = client.get(
                    f"{service_root}/api/browsers/{resource['resource_id']}/screenshots/screenshot_missing",
                    params=service_params,
                    headers={"X-Backyard-Workspace-Id": workspace_id,
                             "X-Backyard-Target-Gateway-Id": gateway_id},
                )
                assert missing_artifact.status_code == 404, missing_artifact.text
                assert navigated["browser"]["pages"][0]["title"] == "artifact-read"

                endpoint = f"/api/gateway/workspaces/{workspace_id}/runtime/restart-safe"
                group = _json(client.post(endpoint, timeout=150))["data"]
                assert group["status"] == "blocked" and group["blockers"][0]["kind"] == "backend_group"
                assert {peer_id, workspace_id} <= set(group["affected_workspace_ids"])
                restarted_group = _json(client.post(endpoint, json={
                    "expected_backend_generation": group["backend_generation"],
                    "expected_workspace_ids": group["affected_workspace_ids"],
                }, timeout=150))["data"]
                assert restarted_group["status"] == "restarted", restarted_group
                assert restarted_group["backend_generation"] != group["backend_generation"]
                retained = _wait_for_browser_plugin(client, gateway_id=gateway_id, workspace_id=workspace_id)
                assert retained["instance"] == instance
                recovered = _json(client.get(
                    f"/api/v1/resources/{resource['resource_id']}", headers=workspace_headers,
                ))["data"]
                assert recovered["resource_id"] == resource["resource_id"]
                assert recovered["workspace_id"] == workspace_id
                assert recovered["status"] == "running"
                assert recovered["reconciliation_status"] == "verified"
                assert recovered["owner_revision"] > operated["owner_revision"]
                assert recovered["metadata"]["pages"] == navigated["browser"]["pages"]
                with pytest.raises(ConnectionClosed):
                    receive_plugin_socket_message(socket, "attached", timeout=10)
                recovered_grant = _json(client.post(
                    f"/api/v1/resources/{resource['resource_id']}/transport-grant",
                    headers=workspace_headers, json={"expected_revision": recovered["owner_revision"]},
                ))["data"]
                assert recovered_grant["service"] == service
                with connect(socket_url, open_timeout=10, close_timeout=3) as recovered_socket:
                    recovered_socket.send(json.dumps({
                        "type": "attach", "browserId": resource["resource_id"],
                        "grantToken": recovered_grant["grant_token"],
                    }))
                    assert receive_plugin_socket_message(recovered_socket, "attached")["browserId"] == resource["resource_id"]
                    assert client.get(
                        f"{service_root}/api/browsers/{resource['resource_id']}/screenshots/{screenshot_id}",
                        params=service_params, headers=owner_headers,
                    ).content == artifact.content

                stopped = _json(client.post(f"/api/v1/resources/{resource['resource_id']}/stop",
                    headers=workspace_headers,
                    json={"expected_revision": recovered["owner_revision"]})) ["data"]
                assert stopped["status"] == "closed", stopped
                socket.close()

            survivor = _json(client.post("/api/v1/resources/browsers", headers=workspace_headers, json={
                "session_id": session["session_id"], "thread_id": session["thread_id"],
                "retention_scope": "workspace", "title": "Explicit plugin restart", "url": "about:blank",
            }))["data"]
            survivor_grant = _json(client.post(
                f"/api/v1/resources/{survivor['resource_id']}/transport-grant", headers=workspace_headers,
                json={"expected_revision": survivor["owner_revision"]},
            ))["data"]
            unused_survivor_grant = _json(client.post(
                f"/api/v1/resources/{survivor['resource_id']}/transport-grant", headers=workspace_headers,
                json={"expected_revision": survivor["owner_revision"]},
            ))["data"]
            with connect(socket_url, open_timeout=10, close_timeout=3) as old_socket:
                old_socket.send(json.dumps({"type": "attach", "browserId": survivor["resource_id"],
                    "grantToken": survivor_grant["grant_token"]}))
                assert receive_plugin_socket_message(old_socket, "attached")["browserId"] == survivor["resource_id"]
                restarted = _json(client.post("/api/gateway/service-plugins/restart", json={
                    "gateway_id": gateway_id, "workspace_id": workspace_id, "package_id": PACKAGE_ID,
                    "package_version": package_version, "plugin_id": PLUGIN_ID, "revision": retained["revision"],
                    "expected_instance_id": instance["instance_id"], "operation_id": "browser-live-restart",
                }))["data"]
                assert restarted["state"] == "ready"
                assert restarted["instance"]["instance_id"] != instance["instance_id"]
                with pytest.raises(ConnectionClosed):
                    receive_plugin_socket_message(old_socket, "attached", timeout=10)
            with pytest.raises(InvalidStatus) as retired_route:
                connect(socket_url, open_timeout=5, close_timeout=1)
            assert retired_route.value.response.status_code == 409
            assert client.get(f"{service_root}/api/browsers", params=service_params,
                headers=owner_headers).status_code == 409
            checkpointed = _json(client.get(
                f"/api/v1/resources/{survivor['resource_id']}", headers=workspace_headers,
            ))["data"]
            # Browser 原合同允许检查点冷恢复；保留同一资源，旧实例的传输授权不能复用。
            assert checkpointed["resource_id"] == survivor["resource_id"]
            assert checkpointed["status"] == "running"
            assert checkpointed["reconciliation_status"] == "verified"
            assert checkpointed["metadata"]["resource_state"] == "discarded"
            assert checkpointed["metadata"]["release_reason"] == "browser_manager_startup_checkpoint_recovery"
            current_socket_url = socket_url.replace(instance["instance_id"], restarted["instance"]["instance_id"])
            with connect(current_socket_url, open_timeout=10, close_timeout=3) as current_socket:
                current_socket.send(json.dumps({"type": "attach", "browserId": survivor["resource_id"],
                    "grantToken": unused_survivor_grant["grant_token"]}))
                assert receive_plugin_socket_message(current_socket, "error")["type"] == "error"
            rejected = client.post(f"/api/v1/resources/{resource['resource_id']}/transport-grant",
                headers=workspace_headers, json={"expected_revision": stopped["owner_revision"]})
            assert rejected.status_code == 409, rejected.text
            current_root = service_root.replace(instance["instance_id"], restarted["instance"]["instance_id"])
            records = _json(client.get(f"{current_root}/api/browsers", params=service_params,
                headers=owner_headers))["data"]
            assert {record["browser_id"] for record in records} == {resource["resource_id"], survivor["resource_id"]}
            # 一个实例重启及资源停止不能扰动另一工作区的同包 Browser 实例。
            peer_after = _wait_for_browser_plugin(client, gateway_id=gateway_id, workspace_id=peer_id)
            assert peer_after["instance"] == peer_plugin["instance"]
            peer_state = _json(client.get(f"/api/v1/resources/{peer_resource['resource_id']}",
                headers=peer_headers))["data"]
            assert peer_state["status"] == "running" and peer_state["reconciliation_status"] == "verified"
            assert peer_state["source_thread"] == peer_resource["source_thread"]
            assert peer_state["metadata"]["pages"][0]["title"] == "peer-browser-preserved"
    finally:
        close_gateway_process(gateway)
