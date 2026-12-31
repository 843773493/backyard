"""真实 SSH 联邦与 Workspace 运行实例，验证断连只结束查看。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest
import websockets

from tests.harness.python.run_context import TestRunContext
from tests.support.communication.federation import open_communication_triad
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.developer_tools import enable_developer_tools_plugins


@pytest.mark.asyncio
async def test_federated_retained_resources_survive_disconnect(
    request: pytest.FixtureRequest, prepared_developer_tools_package: Path,
) -> None:
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    async with open_communication_triad(
        run, prepare_communication_workspace, browser_plugin_nodes=("b", "c"),
        prepared_developer_tools_package=prepared_developer_tools_package,
        backend_asgi_app="tests.integration.gateway.resources.lifecycle_backend:app",
    ) as nodes:
        entry, target = nodes["a"], nodes["b"]
        await enable_developer_tools_plugins(
            target.client, gateway_id=target.gateway_id, workspace_id=target.workspace_id,
            package_version=prepared_developer_tools_package.name, plugin_ids=("terminal",),
        )
        headers = {"X-Backyard-Target-Gateway-Id": target.gateway_id, "X-Backyard-Workspace-Id": target.workspace_id}
        requests: list[dict[str, str]] = []

        async def call(path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
            if payload is None:
                response = await entry.client.get(path, headers=headers)
            else:
                response = await entry.client.post(path, json=payload, headers=headers)
            assert response.status_code == 200, response.text
            body = response.json()
            assert response.headers["X-Request-ID"] == body["request_id"]
            requests.append({"path": path, "request_id": body["request_id"]})
            return body["data"]

        workspace = await call("/api/v1/workspace")
        assert workspace["workspace_id"] == target.workspace_id
        created = await call("/api/v1/sessions", {"title": "SSH 生命周期验证"})
        session_id = created["session_id"]
        main = await call(f"/api/v1/sessions/{session_id}/main-thread")
        thread = {"session_id": session_id, "thread_id": main["thread_id"]}

        async def residency(action: str) -> dict[str, object]:
            response = await target.client.post(
                "/api/v1/__tests/resource-residency/" + action, params=thread,
                headers={"X-Backyard-Workspace-Id": target.workspace_id},
            )
            assert response.status_code == 200, response.text
            return response.json()

        assert (await residency("arm"))["clock"] == 0
        for path in ("/api/v1/resources/browsers", "/api/v1/resources/terminals"):
            for payload in (
                {"retention_scope": "thread"},
                {"retention_scope": "workspace", "thread_id": thread["thread_id"]},
            ):
                rejected = await entry.client.post(path, json=payload, headers=headers)
                assert rejected.status_code == 422, rejected.text
        url = "data:text/html," + quote("<title>ssh:0</title><script>let n=0;setInterval(()=>document.title='ssh:'+ ++n,100)</script>")
        browser = await call("/api/v1/resources/browsers", {"url": url, "retention_scope": "workspace"})
        terminal = await call("/api/v1/resources/terminals", {"retention_scope": "workspace"})

        def resource_path(resource: dict[str, object]) -> str:
            return f"/api/v1/resources/{resource['resource_id']}"

        for resource in (terminal, browser):
            assert resource["workspace_id"] == target.workspace_id
            assert resource["source_thread"] is None and "thread_associations" not in resource
            assert resource["status"] == "running"
        assert browser["metadata"]["persistent"] is False
        catalog = (await entry.client.get("/api/gateway/resources")).raise_for_status().json()["data"]
        by_id = {item["resource"]["resource_id"]: item for item in catalog["items"]}
        for resource in (terminal, browser):
            item = by_id[resource["resource_id"]]
            assert item["gateway_id"] == target.gateway_id and item["workspace_id"] == target.workspace_id
            assert item["session_id"] is None and item["session_title"] is None
        for resource in (terminal, browser):
            obsolete = await entry.client.post(resource_path(resource) + "/attach", headers=headers, json={
                "thread": thread, "expected_revision": resource["owner_revision"],
            })
            assert obsolete.status_code == 422, obsolete.text
            assert obsolete.json()["detail"][0]["loc"] == ["path", "action"]

        policy = await call(resource_path(browser) + "/browser-operation", {
            "action": "resource-policy", "expected_revision": browser["owner_revision"],
            "payload": {"policy": "keep_alive"},
        })
        browser = policy["browser"]
        assert browser["metadata"]["resource_policy"] == "keep_alive"
        other = nodes["c"]
        wrong_target = await entry.client.post(resource_path(browser) + "/browser-operation", headers={
            "X-Backyard-Target-Gateway-Id": other.gateway_id, "X-Backyard-Workspace-Id": other.workspace_id,
        }, json={
            "action": "resource-policy", "expected_revision": browser["owner_revision"],
            "payload": {"policy": "automatic"},
        })
        assert wrong_target.status_code == 404, wrong_target.text
        assert wrong_target.headers["X-Request-ID"] == wrong_target.json()["request_id"]
        requests.append({"path": resource_path(browser) + "/browser-operation (wrong workspace)",
                         "request_id": wrong_target.json()["request_id"]})
        unchanged = await call(resource_path(browser))
        assert unchanged["owner_revision"] == browser["owner_revision"]
        assert unchanged["metadata"]["resource_policy"] == "keep_alive"

        async def socket(resource: dict[str, object], kind: str):
            grant = await call(resource_path(resource) + "/transport-grant", {"expected_revision": resource["owner_revision"]})
            service = grant["service"]
            assert service["gateway_id"] == target.gateway_id and service["workspace_id"] == target.workspace_id
            assert service["plugin_id"] == kind
            base = str(entry.client.base_url).rstrip("/").replace("http:", "ws:", 1)
            query = urlencode({
                "workspace_id": target.workspace_id, "target_gateway_id": target.gateway_id,
                "package_version": service["package_version"],
            })
            path = f"/api/gateway/service-plugins/{service['package_id']}/{kind}/instances/{service['instance_id']}/services/socket/{kind}"
            return websockets.connect(base + path + "?" + query, additional_headers={
                **headers, "X-Local-Token": entry.client.headers["X-Local-Token"],
            }, open_timeout=10), grant["grant_token"]

        async def receive(connection, kind: str) -> dict[str, object]:
            async with asyncio.timeout(10):
                while True:
                    raw = await connection.recv()
                    if isinstance(raw, str):
                        message = json.loads(raw)
                        assert message["type"] != "error", message
                        if message["type"] == kind:
                            return message

        connection, token = await socket(browser, "browser")
        async with connection as viewer:
            await viewer.send(json.dumps({"type": "attach", "browserId": browser["resource_id"], "grantToken": token}))
            assert (await receive(viewer, "attached"))["browserId"] == browser["resource_id"]
        read = {"action": "read", "expected_revision": browser["owner_revision"]}
        original = (await call(resource_path(browser) + "/browser-operation", read))["browser"]
        tick = int(original["metadata"]["title"].split(":")[1])
        async with asyncio.timeout(5):
            while True:
                state = (await call(resource_path(browser) + "/browser-operation", read))["browser"]
                assert state["metadata"]["active_page_id"] == original["metadata"]["active_page_id"]
                if state["metadata"]["client_count"] == 0 and int(state["metadata"]["title"].split(":")[1]) > tick:
                    break
                await asyncio.sleep(0.1)

        async def terminal_pid(command: str, label: str) -> int:
            connection, token = await socket(terminal, "terminal")
            async with connection as viewer:
                await viewer.send(json.dumps({"type": "attach", "terminalId": terminal["resource_id"], "grantToken": token}))
                await receive(viewer, "attached")
                await viewer.send(json.dumps({"type": "input", "data": command + "\r"}))
                output = ""
                async with asyncio.timeout(10):
                    while True:
                        output += str((await receive(viewer, "output"))["data"])
                        if match := re.search(rf"{label}=(\d+):ssh-proof", output):
                            return int(match[1])

        first = await terminal_pid(
            """BKYD_CONTINUITY=ssh-proof; printf 'BEFORE=%s:%s\\n' "$$" "$BKYD_CONTINUITY"; """
            "while [ ! -f ssh-continue ]; do sleep 0.1; done", "BEFORE",
        )
        assert (await residency("before-expiry"))["unloaded"] == 0
        assert await residency("expire") == {"unloaded": 1, "clock": 1800., "residency": "cold"}
        after_unload = await call(resource_path(browser))
        assert after_unload["owner_revision"] == browser["owner_revision"]
        assert after_unload["source_thread"] is None
        assert after_unload["metadata"]["active_page_id"] == original["metadata"]["active_page_id"]
        assert after_unload["metadata"]["resource_policy"] == "keep_alive"
        browser = after_unload
        connection, token = await socket(browser, "browser")
        async with connection as viewer:
            await viewer.send(json.dumps({"type": "attach", "browserId": browser["resource_id"], "grantToken": token}))
            assert (await receive(viewer, "attached"))["browserId"] == browser["resource_id"]
        terminal_after_unload = await call(resource_path(terminal))
        assert terminal_after_unload["owner_revision"] == terminal["owner_revision"]
        assert terminal_after_unload["metadata"]["os_pid"] == terminal["metadata"]["os_pid"]
        terminal = terminal_after_unload
        (target.workspace / "ssh-continue").touch()
        second = await terminal_pid("""printf 'AFTER=%s:%s\\n' "$$" "$BKYD_CONTINUITY" """, "AFTER")
        assert first > 0 and first == second
        observed = await call(resource_path(terminal))
        assert observed["source_thread"] is None and observed["status"] == "running"
        assert observed["metadata"]["os_pid"] == terminal["metadata"]["os_pid"]
        (run.artifacts_dir / "runtime-continuity.json").write_text(json.dumps({
            "entry": entry.gateway_id, "target": target.gateway_id, "requests": requests,
            "browser": browser["resource_id"], "page": original["metadata"]["active_page_id"],
            "terminal": terminal["resource_id"], "shell_pid": first,
        }, indent=2) + "\n")
