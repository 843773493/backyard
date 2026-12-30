"""真实双 Gateway／Backend 验证目标归属；仅 SSH 执行与隧道使用本机替身。"""

from __future__ import annotations

import json
import re
import signal
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import replace
from typing import cast
from uuid import uuid4

import commentjson
import httpx
import pytest

from app.gateway.control.gateway_registry.snapshot import read_workspace_registry
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation_pairing import issue_federation_token
from app.protocol.gateway_http import (
    ENTRY_GATEWAY_ID_HEADER,
    GATEWAY_REGISTRATION_ID_HEADER,
    TARGET_GATEWAY_ID_HEADER,
)
from tests.support.target_gateway_network import (
    TargetGatewayNetwork,
    read_http_observations,
)


def test_real_gateways_verify_original_registration_after_restart(target_gateway_network: TargetGatewayNetwork) -> None:
    network = target_gateway_network
    local = network.clients[0]
    entry, peer = network.gateway_ids
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
    endpoint = "/api/gateway/remote-gateways"
    pairing = {
        "name": "原登记", "host": "127.0.0.1", "port": 22, "username": "registration",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    }

    def register() -> dict[str, str]:
        items = local.post(endpoint, json=pairing).raise_for_status().json()["data"]["items"]
        remote, = [item for item in items if item["gateway_id"] == peer]
        connection, = remote["remote_gateways"]
        return connection

    original = register()
    key, registration = original["gateway_connection_id"], original["registration_id"]
    path = f"{endpoint}/{key}"
    bindings = []
    for audience, prefix in (("home", "/api/gateway"), ("workspace", "/api/v1")):
        target = {"gateway_id": peer}
        headers = {ENTRY_GATEWAY_ID_HEADER: entry, TARGET_GATEWAY_ID_HEADER: peer,
                   "X-Backyard-Gateway-Connection-Id": key, GATEWAY_REGISTRATION_ID_HEADER: registration}
        if audience == "workspace":
            target["workspace_id"] = network.workspace_id
            headers["X-Backyard-Workspace-Id"] = network.workspace_id
        resolved = local.post("/api/gateway/internal/agent-memory/route", json=target).raise_for_status().json()["data"]
        assert resolved == {"entry_gateway_id": entry, "registration_id": registration, "target": {**target, "connection_id": key}}
        operation = f"{prefix}/agent-memory/writes/{uuid4().hex}"
        body = {"action": "create", "audience": audience, "text": "原登记的写入"}
        receipt = local.post(operation, headers=headers, json=body).raise_for_status().json()["data"]
        assert receipt["status"] == "committed"
        bindings.append((operation, headers, body, receipt))

    items = local.get("/api/gateway/management/gateways").raise_for_status().json()["data"]["items"]
    current, = [item for item in items if item["gateway_connection_id"] == key]
    assert current["registration_id"] == registration
    local.patch(path, json={"name": "重命名", "expected_revision": current["configuration_revision"]}).raise_for_status()
    local = network.restart_gateway(0, None, {})
    local.post(path + "/reconnect").raise_for_status()
    for operation, headers, _, receipt in bindings:
        assert local.get(operation, headers=headers).raise_for_status().json()["data"] == receipt

    local.delete(path).raise_for_status()
    new = register()
    assert new["gateway_connection_id"] == key and new["registration_id"] != registration
    local = network.restart_gateway(0, None, {})
    local.post(path + "/reconnect").raise_for_status()
    for operation, headers, body, _ in bindings:
        for method, url, payload in (
            ("GET", operation, None), ("POST", operation, body),
            ("POST", operation.replace("/writes/", "/publications/") + "/withdraw", {"contribution_id": "old"}),
        ):
            request_id = uuid4().hex
            denied = local.request(method, url, headers={**headers, "X-Request-ID": request_id}, json=payload)
            assert denied.status_code == 404 and "登记已失效" in denied.text
            for role in ("gateway-b", "backend-b", "backend-a"):
                assert read_http_observations(network.observation_paths[role], request_id) == []
        fresh = {**headers, GATEWAY_REGISTRATION_ID_HEADER: new["registration_id"]}
        assert local.post(operation.split("/writes/")[0] + "/read", headers=fresh, json={}).is_success


def test_real_gateways_keep_same_uuid_owners_and_target_carrier_distinct(
    target_gateway_network: TargetGatewayNetwork,
) -> None:
    network = target_gateway_network
    local = network.clients[0]
    gateway_a, gateway_b = network.gateway_ids
    native_a, native_b = network.native_routes
    evidence: list[dict[str, object]] = []

    def request(
        client: httpx.Client, method: str, path: str, request_id: str, *,
        headers: dict[str, str] | None = None, json: dict[str, object] | None = None,
    ) -> httpx.Response:
        response = client.request(method, path, headers={**(headers or {}), "X-Request-ID": request_id}, json=json)
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
        evidence.append({"request_id": request_id, "path": path, "status": response.status_code, "body": response.json()})
        return response

    try:
        session_ids = []
        for index, client in enumerate(network.clients):
            created = request(client, "POST", "/api/v1/sessions", f"req_target_seed_{index}", json={"title": f"原生 Gateway {index}"})
            assert created.status_code == 200, created.text
            session_ids.append(created.json()["data"]["session_id"])
        assert session_ids[0] != session_ids[1]
        topology = json.loads((network.context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
        remote_port = topology["ports"][3]
        remote_credentials = FederationCredentialStore(
            storage_path=network.gateway_homes[1] / "state/gateway/credentials/federation.json",
        )
        with pytest.raises(ValueError, match="Gateway 身份已变更"):
            issue_federation_token(
                gateway_port=remote_port,
                connection_id="wrong-target",
                peer_gateway_id=gateway_a,
                expected_gateway_id=gateway_a,
            )
        assert remote_credentials.list_all() == ()
        registered = request(local, "POST", "/api/gateway/remote-gateways", "req_target_register", json={
            "name": "真实 Gateway B", "host": "127.0.0.1", "port": 22, "username": "integration",
            "private_key_path": topology["private_key"], "remote_gateway_port": remote_port,
        })
        assert registered.status_code == 200, registered.text
        items = registered.json()["data"]["items"]
        projected, = [item for item in items if item["connection_kind"] == "remote_gateway"]
        projection = projected["workspace_id"]
        assert projection == native_a == native_b == network.workspace_id
        assert projected["gateway_id"] == gateway_b
        first_connection = projected["remote_gateways"][0]["gateway_connection_id"]
        inbound = remote_credentials.get(f"{first_connection}:{gateway_a}")
        assert inbound.peer_gateway_id == gateway_a and inbound.issued_via_ssh_pairing
        outbound = FederationCredentialStore(
            storage_path=network.gateway_homes[0] / "state/gateway/credentials/federation.json",
        ).get(first_connection)
        assert not outbound.issued_via_ssh_pairing
        directory_path = (
            f"/api/gateway/local-directories?gateway_connection_id={first_connection}"
            "&filesystem_root=true&show_hidden=false&workspace_add=true"
        )
        remote_credentials.put(replace(inbound, issued_via_ssh_pairing=False))
        with httpx.Client(base_url=str(network.clients[1].base_url), trust_env=False) as unpaired:
            denied = request(unpaired, "GET", "/api/gateway/federation/manifest", "req_target_unpaired",
                headers={"X-Backyard-Federation-Token": inbound.token})
            assert denied.status_code == 401, denied.text
            assert "请重新连接" in denied.json()["detail"]
        reconnected = request(
            local, "POST", f"/api/gateway/remote-gateways/{first_connection}/reconnect", "req_target_reconnect",
        )
        assert reconnected.status_code == 502, reconnected.text
        assert "X-Backyard-Local-Auth-Rejected" not in reconnected.headers
        assert remote_credentials.get(inbound.connection_id) == replace(inbound, issued_via_ssh_pairing=False)
        remote_credentials.put(inbound)
        confirmed = request(local, "POST", f"/api/gateway/remote-gateways/{first_connection}/reconnect",
                            "req_target_reauthorized")
        assert confirmed.status_code == 200, confirmed.text
        assert remote_credentials.get(inbound.connection_id) == inbound
        directory_request_id = "req_target_workspace_picker"
        directories = request(local, "GET", directory_path, directory_request_id)
        assert directories.status_code == 200, directories.text
        assert directories.json()["data"]["display_path"]
        target_browse, = read_http_observations(network.observation_paths["gateway-b"], directory_request_id)
        assert target_browse["path"] == "/api/gateway/federation/directories"
        assert target_browse["status"] == 200 and target_browse["response_request_id"] == directory_request_id
        assert "backend_workspace_id" not in projected
        discovery = request(local, "GET", "/api/gateway/search/workspaces", "req_target_discovery")
        assert discovery.status_code == 200, discovery.text
        owners = {(item["owner"]["gateway_id"], item["owner"]["workspace_id"]) for item in discovery.json()["data"]["items"]}
        assert owners == {
            (gateway_a, network.workspace_id),
            (gateway_b, network.workspace_id),
        }
        activated = request(local, "POST", f"/api/gateway/workspaces/{projection}/activate", "req_target_activate_remote",
                            headers={TARGET_GATEWAY_ID_HEADER: gateway_b})
        assert activated.status_code == 200, activated.text
        canonical = f"/api/v1/workspaces/{network.workspace_id}/sessions"
        successes = [
            ("req_target_native_a", canonical, {TARGET_GATEWAY_ID_HEADER: gateway_a}, 0),
            ("req_target_native_b", canonical, {
                TARGET_GATEWAY_ID_HEADER: gateway_b, "X-Backyard-Workspace-Id": native_a,
                "X-Backyard-Gateway-Id": "gateway_" + "f" * 32,
            }, 1),
            ("req_target_native_uuid", "/api/v1/sessions", {"X-Backyard-Workspace-Id": network.workspace_id}, 0),
            ("req_target_active_remote", "/api/v1/sessions", {}, 1),
        ]
        for request_id, path, headers, index in successes:
            response = request(local, "GET", path, request_id, headers=headers)
            assert response.status_code == 200, response.text
            assert [item["session_id"] for item in response.json()["data"]["items"]] == [session_ids[index]]
            backend_role = "backend-b" if index else "backend-a"
            downstream, = read_http_observations(network.observation_paths[backend_role], request_id)
            assert downstream["sender_gateway_id"] == (gateway_b if index else gateway_a)
            assert downstream["target_gateway_id"] is None
            assert downstream["workspace_id"] == network.workspace_id
            assert downstream["response_request_id"] == request_id
            assert read_http_observations(network.observation_paths["backend-a" if index else "backend-b"], request_id) == []
            remote_hop = read_http_observations(network.observation_paths["gateway-b"], request_id)
            if index:
                forwarded, = remote_hop
                assert forwarded["target_gateway_id"] == gateway_b
                assert forwarded["sender_gateway_id"] == gateway_a
                assert forwarded["workspace_id"] == native_b
                assert forwarded["response_request_id"] == request_id
            else:
                assert remote_hop == []
        failures = [
            ("req_target_unknown", canonical, {TARGET_GATEWAY_ID_HEADER: "gateway_" + "e" * 32}, 404),
            ("req_target_mismatch", canonical, {
                TARGET_GATEWAY_ID_HEADER: gateway_b,
                "X-Backyard-Workspace-Id": "00000000-0000-4000-8000-000000000099",
            }, 400),
            ("req_target_empty", canonical, {TARGET_GATEWAY_ID_HEADER: ""}, 400),
        ]
        for request_id, path, headers, status in failures:
            rejected = request(local, "GET", path, request_id, headers=headers)
            assert rejected.status_code == status, rejected.text
            for role in ("gateway-b", "backend-a", "backend-b"):
                assert read_http_observations(network.observation_paths[role], request_id) == []

        another = request(local, "POST", "/api/gateway/remote-gateways", "req_target_second_connection", json={
            "name": "Gateway B 的另一条连接", "host": "127.0.0.1", "port": 22,
            "username": "integration-alternate", "private_key_path": topology["private_key"],
            "remote_gateway_port": topology["ports"][3],
        })
        assert another.status_code == 200, another.text
        same_source, = [item for item in another.json()["data"]["items"]
                        if item["gateway_id"] == gateway_b]
        assert same_source["workspace_id"] == network.workspace_id
        connection_ids = {item["gateway_connection_id"] for item in same_source["remote_gateways"]}
        assert first_connection in connection_ids and len(connection_ids) == 2
        assert same_source["status"] == "ready"
        assert same_source["services"]["workspace_api"]["status"] == "unavailable"
        ambiguous = request(local, "GET", canonical, "req_target_ambiguous_connection",
                            headers={TARGET_GATEWAY_ID_HEADER: gateway_b})
        assert ambiguous.status_code == 404 and "不能唯一确定" in ambiguous.json()["detail"], ambiguous.text
        for role in ("gateway-b", "backend-a", "backend-b"):
            assert read_http_observations(network.observation_paths[role], "req_target_ambiguous_connection") == []

        owner = {"gateway_id": gateway_b, "workspace_id": native_b}
        for index, connection_id in enumerate(sorted(connection_ids)):
            request_id = f"req_target_catalog_link_{index}"
            query = local.post("/api/gateway/search", headers={
                "X-Request-ID": request_id, "X-Backyard-Gateway-Connection-Id": connection_id,
            }, json={"scope": {"mode": "selected", "owners": [owner]},
                     "queries": [{"category": "catalog", "query": "原生 Gateway", "limit": 5}]})
            assert query.status_code == 200 and query.headers["X-Request-ID"] == request_id, query.text
            events = [json.loads(line[6:]) for line in query.text.splitlines() if line.startswith("data: ")]
            assert events[0]["type"] == "scope" and events[-1]["type"] == "end"
            assert all(event["request_id"] == request_id for event in events)
            page, = [event["page"]["catalog"] for event in events if event["type"] == "page"]
            assert [item["node"]["node_id"] for item in page["items"]] == [session_ids[1]]
            hop, = read_http_observations(network.observation_paths["gateway-b"], request_id)
            assert hop["sender_gateway_id"] == gateway_a and hop["target_gateway_id"] == gateway_b
            assert hop["response_request_id"] == request_id
            assert read_http_observations(network.observation_paths["backend-a"], request_id) == []
            evidence.append({"request_id": request_id, "connection_id": connection_id, "events": events})

        # 搜索完整结算后，管理入口仍可解除歧义；资源 owner 与 UUID 不变。
        unbound = request(local, "DELETE", f"/api/gateway/remote-gateways/{first_connection}", "req_target_unbind")
        assert unbound.status_code == 200, unbound.text
        retained, = [item for item in unbound.json()["data"]["items"] if item["gateway_id"] == gateway_b]
        assert retained["workspace_id"] == network.workspace_id
        assert {item["gateway_connection_id"] for item in retained["remote_gateways"]} == connection_ids - {first_connection}
        assert retained["status"] == "ready"
        resumed = request(local, "GET", canonical, "req_target_after_unbind",
                          headers={TARGET_GATEWAY_ID_HEADER: gateway_b})
        assert resumed.status_code == 200, resumed.text
        assert [item["session_id"] for item in resumed.json()["data"]["items"]] == [session_ids[1]]
        forwarded, = read_http_observations(network.observation_paths["gateway-b"], "req_target_after_unbind")
        backend, = read_http_observations(network.observation_paths["backend-b"], "req_target_after_unbind")
        assert (forwarded["sender_gateway_id"], forwarded["target_gateway_id"], forwarded["workspace_id"]) == (gateway_a, gateway_b, network.workspace_id)
        assert (backend["sender_gateway_id"], backend["target_gateway_id"], backend["workspace_id"]) == (gateway_b, None, network.workspace_id)
        assert read_http_observations(network.observation_paths["backend-a"], "req_target_after_unbind") == []
        final = request(local, "GET", "/api/gateway/workspaces", "req_target_final_state")
        assert final.status_code == 200, final.text
        assert final.json()["data"]["active_workspace"] == {"gateway_id": gateway_b, "workspace_id": network.workspace_id}
    finally:
        (network.context.artifacts_dir / "target-routing-http.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )


def test_real_gateways_authorize_source_edits_at_native_owner(
    target_gateway_network: TargetGatewayNetwork,
) -> None:
    network = target_gateway_network
    local, native = network.clients
    gateway_a, gateway_b = network.gateway_ids
    source_key = "workspace_root_mutable_override"
    source_path = f"/api/v1/workspaces/{network.workspace_id}/config/sources/{source_key}"
    target_headers = {TARGET_GATEWAY_ID_HEADER: gateway_b}
    workspace_files = tuple(root / ".bkyd/workspace.jsonc" for root in network.workspace_roots)
    originals = tuple(path.read_bytes() for path in workspace_files)
    evidence: list[dict[str, object]] = []

    def exchange(
        client: httpx.Client, method: str, path: str, request_id: str, *,
        remote: bool = False, body: dict[str, object] | None = None,
    ) -> httpx.Response:
        response = client.request(method, path, json=body, headers={
            **(target_headers if remote else {}), "X-Request-ID": request_id,
        })
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
        evidence.append({"request_id": request_id, "path": path, "status": response.status_code, "body": response.json()})
        return response

    try:
        topology = json.loads((network.context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
        registered = exchange(local, "POST", "/api/gateway/remote-gateways", "config-register-peer", body={
            "name": "配置目标 B", "host": "127.0.0.1", "port": 22, "username": "config-integration",
            "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
        })
        assert registered.status_code == 200, registered.text
        projected, = [item for item in registered.json()["data"]["items"] if item["gateway_id"] == gateway_b]
        assert projected["workspace_id"] == network.workspace_id

        baseline = exchange(native, "GET", source_path, "config-native-baseline")
        assert baseline.status_code == 200, baseline.text
        document = baseline.json()["data"]
        assert (document["gateway_id"], document["workspace_id"], document["source_key"]) == (gateway_b, network.workspace_id, source_key)
        edited = commentjson.loads(document["jsonc"])
        edited.setdefault("settings", {}).setdefault("workspace", {}).setdefault("ui", {})[
            "ignored_paths"
        ] = ["**/peer-only/**"]
        intent = {
            "gateway_id": gateway_b, "workspace_id": network.workspace_id, "source_key": source_key,
            "jsonc": json.dumps(edited, ensure_ascii=False, indent=2) + "\n",
            "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
            "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
            "expected_active_digest": document["active_digest"], "idempotency_key": "network-source-edit",
        }
        readable = exchange(local, "GET", source_path, "config-read-allowed", remote=True)
        assert readable.status_code == 200, readable.text
        assert readable.json()["data"] == document
        preflight = exchange(local, "POST", source_path + "/preflight", "config-preflight", remote=True, body=intent)
        assert preflight.status_code == 200, preflight.text
        assert preflight.json()["data"]["candidate"]["ui"]["ignored_paths"] == ["**/peer-only/**"]
        assert preflight.json()["data"]["changed_paths"] == ["/ui/ignored_paths"]
        assert tuple(path.read_bytes() for path in workspace_files) == originals
        with ThreadPoolExecutor(max_workers=2) as executor:
            pending_saves = [executor.submit(
                exchange, local, "PUT", source_path, request_id, remote=True, body=intent,
            ) for request_id in ("config-save", "config-save-concurrent")]
            saved, concurrent_save = [pending.result() for pending in pending_saves]
        assert saved.status_code == concurrent_save.status_code == 200, (saved.text, concurrent_save.text)
        results = [response.json()["data"] for response in (saved, concurrent_save)]
        completed = [document for document in results if document["edit"]["state"] == "active"]
        assert completed, results
        result = completed[0]
        for document in results:
            assert document["edit"]["candidate_id"] == result["edit"]["candidate_id"]
            assert document["edit"]["idempotency_key"] == intent["idempotency_key"]
            assert document["edit"]["file_digest"] == result["edit"]["file_digest"]
        assert result["status"]["state"] == "active" and result["status"]["restart_required"] is False
        assert result["effective"]["ui"]["ignored_paths"] == ["**/peer-only/**"]
        assert workspace_files[0].read_bytes() == originals[0]
        stored = commentjson.loads(workspace_files[1].read_text(encoding="utf-8"))
        assert stored["settings"]["workspace"]["ui"]["ignored_paths"] == ["**/peer-only/**"]
        for request_id in ("config-read-allowed", "config-preflight", "config-save"):
            forwarded, = read_http_observations(network.observation_paths["gateway-b"], request_id)
            backend, = read_http_observations(network.observation_paths["backend-b"], request_id)
            assert (forwarded["sender_gateway_id"], forwarded["target_gateway_id"], forwarded["workspace_id"]) == (gateway_a, gateway_b, network.workspace_id)
            assert (backend["sender_gateway_id"], backend["target_gateway_id"], backend["workspace_id"]) == (gateway_b, None, network.workspace_id)
            assert read_http_observations(network.observation_paths["backend-a"], request_id) == []
        retried = exchange(local, "PUT", source_path, "config-save-retry", remote=True, body=intent)
        assert retried.status_code == 200, retried.text
        assert retried.json()["data"]["edit"] == result["edit"]
        recovered = exchange(local, "GET", source_path + "?idempotency_key=network-source-edit", "config-query-original", remote=True)
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["data"]["edit"] == result["edit"]
        stale = exchange(local, "PUT", source_path, "config-stale-baseline", remote=True, body={**intent, "idempotency_key": "network-stale-edit"})
        assert stale.status_code == 409, stale.text
        events = exchange(local, "GET", f"/api/v1/workspaces/{network.workspace_id}/config/events", "config-accepted-events", remote=True)
        assert events.status_code == 200, events.text
        committed = [event for event in events.json()["data"]["events"] if event["idempotency_key"] == intent["idempotency_key"]]
        assert len(committed) == 1 and committed[0]["result"] == "applied"
        assert committed[0]["candidate_id"] == result["edit"]["candidate_id"]

        assert workspace_files[0].read_bytes() == originals[0]
        local_config = exchange(local, "GET", f"/api/v1/workspaces/{network.workspace_id}/config", "config-local-owner", body=None)
        assert local_config.status_code == 200, local_config.text
        assert local_config.json()["data"]["ignored_paths"] != ["**/peer-only/**"]
    finally:
        (network.context.artifacts_dir / "configuration-source-http.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )


def test_real_gateways_recover_original_owner_after_connection_update_and_offline_restart(
    target_gateway_network: TargetGatewayNetwork,
) -> None:
    network = target_gateway_network
    local, native = network.clients
    gateway_a, gateway_b = network.gateway_ids
    owner = {"gateway_id": gateway_b, "workspace_id": network.workspace_id}
    canonical = f"/api/v1/workspaces/{network.workspace_id}/sessions"
    target_headers = {TARGET_GATEWAY_ID_HEADER: gateway_b}
    connection_id = "connection_identity_recovery"
    state_path = network.gateway_homes[0] / "state/gateway/gateway.sqlite"
    credential_store = FederationCredentialStore(
        storage_path=network.gateway_homes[0] / "state/gateway/credentials/federation.json",
    )
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
    original_port, updated_port = topology["ports"][3:5]
    evidence: list[dict[str, object]] = []
    snapshots: list[dict[str, object]] = []

    def exchange(
        client: httpx.Client, method: str, path: str, request_id: str, *,
        headers: dict[str, str] | None = None, body: dict[str, object] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        response = client.request(method, path, json=body, timeout=timeout or client.timeout, headers={
            **(headers or {}), "X-Request-ID": request_id,
        })
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
        evidence.append({"request_id": request_id, "path": path, "status": response.status_code, "body": response.json()})
        return response

    def projection_snapshot(label: str) -> tuple[dict[str, object], dict[str, object]]:
        # 只读原 writer 的完整快照；不打开第二个 owner、不构造或补写恢复事实。
        with closing(sqlite3.connect(f"{state_path.as_uri()}?mode=ro", uri=True)) as database:
            database.execute("BEGIN")
            snapshot = read_workspace_registry(database)
        assert snapshot is not None
        targets = cast(list[dict[str, object]], snapshot["targets"])
        target, = [item for item in targets if (item["gateway_id"], item["workspace_id"]) == (gateway_b, network.workspace_id)]
        connections = cast(list[dict[str, object]], snapshot["remote_gateway_connections"])
        connection, = connections
        assert target["owner"] == "remote_projection"
        assert target["remote_gateway_connection_ids"] == [connection_id]
        assert target["target_generation"] and target["runtime_lease_id"]
        assert connection["connection_id"] == connection_id
        assert connection["remote_gateway_id"] == gateway_b
        assert connection["source_owner"] == "config"
        assert connection["protocol_version"] == 2
        assert "backend_workspace_id" not in target and "remote_workspace_id" not in connection
        snapshots.append({"label": label, "registry": snapshot})
        return target, connection

    def publish_connection(port: int, label: str) -> httpx.Client:
        nonlocal local
        before = exchange(local, "GET", "/api/gateway/config/reload-status", f"{label}-before").json()["data"]
        config_path = network.gateway_config_paths[0]
        config = commentjson.loads(config_path.read_text(encoding="utf-8"))
        config.setdefault("settings", {}).setdefault("gateway", {})["workspaces"] = [{
            "kind": "remote_gateway", "connection_id": connection_id, "name": "恢复目标 B",
            "host": "127.0.0.1", "port": 22, "username": "identity-recovery",
            "private_key_path": topology["private_key"], "remote_gateway_port": port,
        }]
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        deadline = time.monotonic() + 60
        while True:
            status = exchange(local, "GET", "/api/gateway/config/reload-status", f"{label}-pending-{len(evidence)}").json()["data"]
            if status["state"] == "pending_restart" and status["candidate_ref"]:
                break
            assert time.monotonic() < deadline, status
            time.sleep(0.25)
        assert status["restart_required"] is True
        assert status["active_revision"] == before["active_revision"]
        assert "/workspaces" in status["deferred_paths"] or any(path.startswith("/workspaces/") for path in status["deferred_paths"])
        with closing(sqlite3.connect(f"{state_path.as_uri()}?mode=ro", uri=True)) as database:
            database.execute("BEGIN")
            intent = database.execute(
                "SELECT gateway_id, old_generation, target_generation, fencing_token, state, candidate_id "
                "FROM gateway_restart_intent WHERE candidate_ref = ?",
                (status["candidate_ref"],),
            ).fetchone()
            assert intent is not None and intent[0] == gateway_a and intent[1] is not None
            assert intent[4] == "pending"
            old_generation_id, new_generation_id = intent[1:3]
            pending = database.execute(
                "SELECT pending_revision FROM config_pending_candidate WHERE config_domain = 'gateway' AND candidate_id = ?",
                (intent[5],),
            ).fetchone()
            assert pending is not None and pending[0] == status["pending_revision"]
            old_serving = database.execute(
                "SELECT state, listener_state, process_id FROM gateway_runtime_generation WHERE generation_id = ?",
                (old_generation_id,),
            ).fetchone()
        assert old_serving is not None and old_serving[:2] == ("active", "serving")
        # 真实候选先在另一租约端口健康并完成 promotion，随后才停原 PID。
        local = network.handoff_gateway({
            "BACKYARD_CONFIG_CANDIDATE_REF": status["candidate_ref"],
            "BACKYARD_CONFIG_GENERATION": new_generation_id,
            "BACKYARD_CONFIG_FENCING_TOKEN": intent[3],
        })
        active = exchange(local, "GET", "/api/gateway/config/reload-status", f"{label}-active").json()["data"]
        assert active["state"] == "active" and active["restart_required"] is False
        assert active["candidate_ref"] is None and active["pending_revision"] is None
        assert active["active_revision"] > before["active_revision"]
        with closing(sqlite3.connect(f"{state_path.as_uri()}?mode=ro", uri=True)) as database:
            new_generation = database.execute(
                "SELECT state, listener_state, loaded_source, process_id FROM gateway_runtime_generation WHERE generation_id = ?",
                (new_generation_id,),
            ).fetchone()
            old_generation_row = database.execute(
                "SELECT state, listener_state, process_id FROM gateway_runtime_generation WHERE generation_id = ?",
                (old_generation_id,),
            ).fetchone()
        assert new_generation is not None and new_generation[:3] == ("active", "serving", "pending")
        assert old_generation_row is not None and old_generation_row[:2] == ("active", "draining")
        assert old_generation_row[2] == old_serving[2] != new_generation[3]
        assert not any(event["action"] == "stopped" and event["pid"] == old_serving[2] for event in network.gateway_history)
        network.finish_gateway_handoff()
        with closing(sqlite3.connect(f"{state_path.as_uri()}?mode=ro", uri=True)) as database:
            closed = database.execute(
                "SELECT state, listener_state, process_id FROM gateway_runtime_generation WHERE generation_id = ?",
                (old_generation_id,),
            ).fetchone()
        assert closed == ("closed", "closed", old_serving[2])
        stopped, = [event for event in network.gateway_history if event["action"] == "stopped" and event["pid"] == old_generation_row[2]]
        # Uvicorn 清理结束后重新抛出原 SIGTERM；POSIX 的合法退出码为 -SIGTERM。
        assert stopped["returncode"] in {0, -signal.SIGTERM}
        assert stopped["application_shutdown_complete"] is True
        assert stopped["unexpected_draining_errors"] == []
        assert stopped["shutdown_errors"] == []
        evidence.append({
            "phase": label, "new_generation": new_generation, "old_serving": old_serving,
            "old_draining": old_generation_row, "old_closed": closed,
            "old_generation_id": old_generation_id, "new_generation_id": new_generation_id,
        })
        return local

    def assert_remote_sessions(request_id: str, session_id: str, *, active: bool = False) -> None:
        response = exchange(local, "GET", "/api/v1/sessions" if active else canonical, request_id,
                            headers={} if active else target_headers)
        assert response.status_code == 200, response.text
        assert [item["session_id"] for item in response.json()["data"]["items"]] == [session_id]
        forwarded, = read_http_observations(network.observation_paths["gateway-b"], request_id)
        backend, = read_http_observations(network.observation_paths["backend-b"], request_id)
        assert (forwarded["sender_gateway_id"], forwarded["target_gateway_id"], forwarded["workspace_id"]) == (gateway_a, gateway_b, network.workspace_id)
        assert forwarded["server_port"] == updated_port
        assert (backend["sender_gateway_id"], backend["target_gateway_id"], backend["workspace_id"]) == (gateway_b, None, network.workspace_id)
        assert forwarded["response_request_id"] == backend["response_request_id"] == request_id
        assert read_http_observations(network.observation_paths["backend-a"], request_id) == []

    try:
        local_seed = exchange(local, "POST", "/api/v1/sessions", "recovery-local-seed", body={"title": "本机独有会话"})
        remote_seed = exchange(native, "POST", "/api/v1/sessions", "recovery-remote-seed", body={"title": "远端独有会话"})
        assert local_seed.status_code == remote_seed.status_code == 200
        remote_session_id = remote_seed.json()["data"]["session_id"]
        assert local_seed.json()["data"]["session_id"] != remote_session_id
        local = publish_connection(original_port, "recovery-register")
        activated = exchange(local, "POST", f"/api/gateway/workspaces/{network.workspace_id}/activate",
                             "recovery-activate", headers=target_headers)
        assert activated.status_code == 200 and activated.json()["data"]["active_workspace"] == owner
        before_target, before_connection = projection_snapshot("registered")
        old_credential = credential_store.get(connection_id)
        assert old_credential.connection_id == connection_id and old_credential.peer_gateway_id == gateway_a

        native = network.restart_gateway(1, updated_port, {})
        with (
            httpx.Client(base_url=f"http://127.0.0.1:{original_port}", trust_env=False, timeout=2) as old_listener,
            pytest.raises(httpx.ConnectError),
        ):
            old_listener.get("/api/gateway/health")
        local = publish_connection(updated_port, "recovery-update")
        updated_target, updated_connection = projection_snapshot("updated")
        assert updated_target["target_generation"] != before_target["target_generation"]
        assert updated_target["runtime_lease_id"] != before_target["runtime_lease_id"]
        assert before_connection["remote_gateway_port"] == original_port
        assert updated_connection["remote_gateway_port"] == updated_port
        current_credential = credential_store.get(connection_id)
        assert current_credential.peer_gateway_id == old_credential.peer_gateway_id
        assert current_credential == old_credential
        verified = exchange(native, "GET", "/api/gateway/federation/manifest", "recovery-original-credential", headers={
            "X-Backyard-Federation-Token": old_credential.token,
        })
        assert verified.status_code == 200, verified.text
        assert verified.json()["data"]["gateway_id"] == gateway_b
        assert_remote_sessions("recovery-after-update", remote_session_id)

        # 仅向真实 B 的正式发现端点注入旧版本声明，不模拟旧路由或改响应正文。
        native = network.restart_gateway(1, updated_port, {"BACKYARD_TEST_TARGET_FEDERATION_PROTOCOL_VERSION": "1"})
        for endpoint in ("manifest", "workspaces"):
            old_protocol = exchange(native, "GET", f"/api/gateway/federation/{endpoint}", f"recovery-old-{endpoint}", headers={
                "X-Backyard-Federation-Token": current_credential.token,
            })
            assert old_protocol.status_code == 200, old_protocol.text
            assert old_protocol.json()["data"]["protocol_version"] == 1
            assert old_protocol.json()["data"]["gateway_id"] == gateway_b
        incompatible = exchange(local, "POST", f"/api/gateway/remote-gateways/{connection_id}/reconnect", "recovery-old-rejected")
        assert incompatible.status_code == 502, incompatible.text
        assert incompatible.json()["detail"] == (
            "远端 Gateway 连接重连失败: stage=gateway_connection_reconnect, error=RemoteIdentityError, "
            "reason=远程 Gateway 协议不兼容: local=2, remote=1"
        )
        diagnostic, = [record for record in re.split(
            r"(?m)(?=^\d{4}-\d{2}-\d{2}T)",
            (network.observation_paths["gateway-a"].parent / "gateway.stderr.log").read_bytes().decode(
                "utf-8", errors="replace",
            ),
        ) if 'logger=app.core.failures request_id="recovery-old-rejected"' in record.partition("\n")[0]]
        assert "RemoteIdentityError: 远程 Gateway 协议不兼容: local=2, remote=1" in diagnostic.splitlines()
        evidence.append({"phase": "incompatible-protocol-diagnostic", "diagnostic": diagnostic})
        rejected_target, rejected_connection = projection_snapshot("incompatible-rejected")
        for field in ("target_generation", "runtime_lease_id", "backend_url"):
            assert rejected_target[field] == updated_target[field]
        assert rejected_connection["remote_config_event_cursor"] == updated_connection["remote_config_event_cursor"]
        native = network.restart_gateway(1, updated_port, {})
        compatible = exchange(local, "POST", f"/api/gateway/remote-gateways/{connection_id}/reconnect", "recovery-compatible-again")
        assert compatible.status_code == 200, compatible.text
        assert_remote_sessions("recovery-before-offline", remote_session_id, active=True)
        online_target, online_connection = projection_snapshot("before-offline")

        network.stop_gateway(1)
        # 单独 RPC 中断仍允许 HTTP。等入口确认目标不可用，再核验原路由的准入拒绝。
        deadline = time.monotonic() + 30
        while True:
            directory = local.get("/api/gateway/workspaces").raise_for_status().json()["data"]
            remote, = [item for item in directory["items"] if item["gateway_id"] == gateway_b]
            connection, = remote["remote_gateways"]
            assert connection["gateway_connection_id"] == connection_id
            if connection["failure_scope"] in ("gateway", "ssh") and connection["status"] != "connected":
                break
            assert time.monotonic() < deadline, connection
            time.sleep(0.25)
        # 普通读取等原连接确认离线（40 秒），不能把第一次重连失败当成最终结果。
        unavailable = exchange(local, "GET", canonical, "recovery-offline-request", headers=target_headers, timeout=55)
        assert unavailable.status_code == 503, unavailable.text
        assert network.workspace_id in unavailable.json()["detail"]
        for role in ("gateway-b", "backend-a", "backend-b"):
            assert read_http_observations(network.observation_paths[role], "recovery-offline-request") == []
        # B 不可达时 A 仍须从真实持久快照恢复 owner 与用户活动选择。
        local = network.restart_gateway(0, None, {})
        restored = exchange(local, "GET", "/api/gateway/workspaces", "recovery-cold-offline")
        assert restored.status_code == 200, restored.text
        restored_data = restored.json()["data"]
        assert restored_data["active_workspace"] == owner
        offline, = [item for item in restored_data["items"] if item["gateway_id"] == gateway_b]
        assert offline["workspace_id"] == network.workspace_id and offline["active"] is True
        assert offline["status"] == offline["services"]["workspace_api"]["status"] == "offline"
        assert offline["connection_error"] is None and offline["services"]["workspace_api"]["error"]
        assert offline["remote_gateways"][0]["status"] in ("connecting", "reconnecting", "offline")
        assert [item["gateway_connection_id"] for item in offline["remote_gateways"]] == [connection_id]
        cold_target, cold_connection = projection_snapshot("cold-offline")
        for field in ("target_generation", "runtime_lease_id", "backend_url"):
            assert cold_target[field] == online_target[field]
        assert cold_connection["remote_config_event_cursor"] == online_connection["remote_config_event_cursor"]

        # 模拟更新后工作台恢复标签与目录。B 仍未启动，此时 A 不应返回临时 503。
        workspace_headers = {**target_headers, "X-Backyard-Workspace-Id": network.workspace_id}
        history_path = f"/api/v1/sessions/{remote_session_id}/history"
        snapshot_path = "/api/v1/session-catalog/snapshot/events"

        def observe_directory() -> dict:
            with local.stream("GET", snapshot_path, headers={**workspace_headers, "X-Request-ID": "restore-observation"}) as response:
                response.raise_for_status()
                assert response.headers["X-Request-ID"] == "restore-observation"
                return json.loads(next(response.iter_lines()))

        with ThreadPoolExecutor(max_workers=4) as pool:
            observation = pool.submit(observe_directory)
            history = pool.submit(exchange, local, "POST", history_path, "restore-history",
                                  headers=workspace_headers, body={"direction": "tail"})
            session = pool.submit(exchange, local, "GET", f"/api/v1/sessions/{remote_session_id}", "restore-tab",
                                  headers=workspace_headers)
            children = pool.submit(exchange, local, "GET", "/api/v1/session-catalog/children?minimum_catalog_revision=0&limit=100",
                                   "restore-catalog", headers={**workspace_headers, "X-Backyard-Gateway-Connection-Id": connection_id})
            assert not wait([session, children, history, observation], timeout=0.25).done
            native = network.restart_gateway(1, updated_port, {})
            resumed = exchange(local, "POST", f"/api/gateway/remote-gateways/{connection_id}/reconnect", "recovery-final-reconnect")
            assert session.result().raise_for_status().json()["data"]["session_id"] == remote_session_id
            assert remote_session_id in children.result().raise_for_status().text
            assert history.result().raise_for_status().json()["data"]["items"] == []
            frame = observation.result()
            assert frame["event"] == "session_navigation"
            evidence.append({"request_id": "restore-observation", "path": snapshot_path, "first": frame})
        for request_id, endpoint in (("restore-history", history_path),
                                     ("restore-observation", snapshot_path),
                                     ("restore-tab", f"/api/v1/sessions/{remote_session_id}"),
                                     ("restore-catalog", "/api/v1/session-catalog/children")):
            for role in ("gateway-a", "gateway-b", "backend-b"):
                # 目录镜像校验与同步也沿用原请求 ID，按实际业务路径区分转发和内部读取。
                observed = read_http_observations(network.observation_paths[role], request_id)
                observation, = [item for item in observed if item["path"] == endpoint]
                assert observation["status"] == 200 and observation["response_request_id"] == request_id
            assert read_http_observations(network.observation_paths["backend-a"], request_id) == []
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["data"]["active_workspace"] == owner
        ready, = [item for item in resumed.json()["data"]["items"] if item["gateway_id"] == gateway_b]
        assert ready["workspace_id"] == network.workspace_id and ready["status"] == "ready"
        assert ready["connection_error"] is None
        assert_remote_sessions("recovery-final-canonical", remote_session_id)
        assert_remote_sessions("recovery-final-active", remote_session_id, active=True)
        projection_snapshot("reconnected")
    finally:
        (network.context.artifacts_dir / "target-recovery-http.json").write_text(json.dumps({
            "http": evidence, "snapshots": snapshots, "gateway_history": network.gateway_history,
            "protocol_boundary": "仅目标进程正式 manifest/workspaces 的版本常量为1；不是完整旧版本服务",
            "restart_boundary": "watcher 生成 intent 后显式启动候选并在 promotion 后停旧进程；未覆盖 Launcher 自动协调或其公开监听器",
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
