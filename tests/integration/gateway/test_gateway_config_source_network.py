"""真实配对主体经 socket 操作原生 Gateway 来源；不替代客户端 Relay 验收。"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import commentjson
import httpx

from app.gateway.credentials import FederationCredentialStore
from tests.support.target_gateway_network import (
    TargetGatewayNetwork,
    read_http_observations,
)


def _edit_request(document: dict[str, object], text: str, key: str) -> dict[str, object]:
    return {"gateway_id": document["gateway_id"], "source_key": document["source_key"], "jsonc": text,
            "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
            "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
            "expected_active_digest": document["active_digest"], "idempotency_key": key}


def test_user_data_selection_survives_restart_and_can_leave_a_removed_route(
    target_gateway_network: TargetGatewayNetwork,
) -> None:
    network = target_gateway_network
    client, _ = network.clients
    _, peer = network.gateway_ids
    source_path = "/api/gateway/config/sources/gateway_mutable_override"
    local_path, peer_path = network.gateway_config_paths
    local_original, peer_original = local_path.read_bytes(), peer_path.read_bytes()
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
    paired = client.post("/api/gateway/remote-gateways", json={
        "name": "用户数据来源", "host": "127.0.0.1", "port": 22, "username": "user-data",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    })
    paired.raise_for_status()
    remote, = [item for item in paired.json()["data"]["items"] if item["gateway_id"] == peer]
    connection = remote["remote_gateways"][0]["gateway_connection_id"]
    document = client.get(source_path).raise_for_status().json()["data"]
    defaults = document["effective"]["user_data"]
    assert defaults == {
        "shared_source": {"gateway_id": None, "connection_id": None},
        "memory": {"enabled": True}, "skills": {"enabled": True}, "instructions": {"enabled": True},
    }
    config = commentjson.loads(document["jsonc"])
    selection = {"shared_source": {"gateway_id": peer, "connection_id": "missing"}, "memory": {"enabled": False}}
    config["settings"]["gateway"]["user_data"] = selection
    invalid = _edit_request(document, json.dumps(config), "unknown-connection")
    assert client.post(source_path + "/preflight", json=invalid).status_code == 422
    assert client.put(source_path, json=invalid).status_code == 422
    assert local_path.read_bytes() == local_original

    selection["shared_source"]["connection_id"] = connection
    request = _edit_request(document, json.dumps(config), "select-peer")
    preview = client.post(source_path + "/preflight", json=request).raise_for_status().json()["data"]
    assert preview["candidate"]["user_data"] == {**defaults, **selection}
    assert preview["document"]["effective"]["user_data"] == defaults
    assert local_path.read_bytes() == local_original
    saved = client.put(source_path, json=request).raise_for_status().json()["data"]
    assert saved["edit"]["state"] == "active" and not saved["status"]["restart_required"]
    assert saved["effective"]["user_data"] == preview["candidate"]["user_data"]
    status_path = "/api/gateway/config/user-data/status"
    status = client.get(status_path).raise_for_status().json()["data"]
    assert "shared_source" not in status and status["source"] == selection["shared_source"]
    assert status["memory"]["state"] == "disabled" and status["skills"]["enabled"]
    assert commentjson.loads(local_path.read_text())["settings"]["gateway"]["user_data"] == selection

    client = network.restart_gateway(0, None, {})
    restored = client.get(source_path).raise_for_status().json()["data"]
    assert restored["effective"]["user_data"] == saved["effective"]["user_data"]
    assert restored["active_revision"] == saved["active_revision"]
    original = local_path.read_bytes()
    for mixed in (False, True):
        candidate = commentjson.loads(restored["jsonc"])
        legacy = {"source": defaults["shared_source"]}
        candidate["settings"]["gateway"]["user_data"] = {**(selection if mixed else {}), **legacy}
        invalid = _edit_request(restored, json.dumps(candidate), f"reject-old-key-{mixed}")
        for response in (client.post(source_path + "/preflight", json=invalid), client.put(source_path, json=invalid)):
            assert response.status_code == 422, response.text
            assert "settings.gateway.user_data.source" in response.text
            assert "settings.gateway.user_data.shared_source" in response.text
        assert local_path.read_bytes() == original
        assert client.get(status_path).raise_for_status().json()["data"]["source"] == selection["shared_source"]
    client.delete(f"/api/gateway/remote-gateways/{connection}").raise_for_status()
    selection["instructions"] = {"enabled": False}
    disable = _edit_request(restored, json.dumps(config), "disable-instructions")
    result = client.put(source_path, json=disable).raise_for_status().json()["data"]
    assert result["effective"]["user_data"] == {**defaults, **selection}
    selection["shared_source"] = defaults["shared_source"]
    reset = _edit_request(result, json.dumps(config), "back-to-local")
    result = client.put(source_path, json=reset).raise_for_status().json()["data"]
    assert result["edit"]["state"] == "active"
    assert result["effective"]["user_data"] == {**defaults, **selection}
    assert client.get(status_path).raise_for_status().json()["data"]["source"] == defaults["shared_source"]
    assert peer_path.read_bytes() == peer_original


def test_paired_gateway_principal_edits_only_native_gateway_source(
    target_gateway_network: TargetGatewayNetwork,
) -> None:
    network = target_gateway_network
    local, native = network.clients
    gateway_a, gateway_b = network.gateway_ids
    source_key = "gateway_mutable_override"
    source_path = f"/api/gateway/config/sources/{source_key}"
    originals = tuple(path.read_bytes() for path in network.gateway_config_paths)
    evidence: list[dict[str, object]] = []

    def exchange(
        client: httpx.Client, method: str, path: str, request_id: str, *,
        body: dict[str, object] | None = None,
    ) -> httpx.Response:
        response = client.request(method, path, json=body, headers={"X-Request-ID": request_id})
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
        evidence.append({"request_id": request_id, "path": path, "status": response.status_code, "body": response.json()})
        return response

    try:
        topology = json.loads((network.context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
        paired = exchange(local, "POST", "/api/gateway/remote-gateways", "gateway-source-pair", body={
            "name": "来源目标 B", "host": "127.0.0.1", "port": 22, "username": "source-integration",
            "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
        })
        assert paired.status_code == 200, paired.text
        projected, = [item for item in paired.json()["data"]["items"] if item["gateway_id"] == gateway_b]
        assert projected["workspace_id"] == network.workspace_id
        # 读取产品配对生成的原凭据；不伪造认证主体，不把秘密写入证据。
        credential_path = network.gateway_config_paths[1].parent.parent / "state/gateway/credentials/federation.json"
        credential, = [item for item in FederationCredentialStore(storage_path=credential_path).list_valid()
                        if item.peer_gateway_id == gateway_a]
        with httpx.Client(base_url=str(native.base_url), headers={
            "X-Backyard-Federation-Token": credential.token, "X-Backyard-Gateway-Id": gateway_a,
        }, timeout=25, trust_env=False) as peer:
            baseline = exchange(peer, "GET", source_path, "gateway-source-baseline")
            assert baseline.status_code == 200, baseline.text
            document = baseline.json()["data"]
            config = commentjson.loads(document["jsonc"])
            rules = [{"capability": "transit", "effect": "allow", "principal_ref": "prn_test"}]
            config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("permissions", {})["federation"] = {"rules": rules}
            text = "// 原生来源网络验收\n" + json.dumps(config, ensure_ascii=False, indent=2) + "\n"
            request = _edit_request(document, text, "gateway-source-concurrent-save")
            before = tuple(path.read_bytes() for path in network.gateway_config_paths)
            preview = exchange(peer, "POST", source_path + "/preflight", "gateway-source-preview", body=request)
            assert preview.status_code == 200, preview.text
            assert preview.json()["data"]["candidate"]["permissions"]["federation"]["rules"] == rules
            assert any(path.startswith("/permissions") for path in preview.json()["data"]["changed_paths"])
            assert tuple(path.read_bytes() for path in network.gateway_config_paths) == before
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(exchange, peer, "PUT", source_path, request_id, body=request)
                           for request_id in ("gateway-source-save", "gateway-source-concurrent")]
                responses = [future.result() for future in futures]
            assert all(response.status_code == 200 for response in responses), [response.text for response in responses]
            results = [response.json()["data"] for response in responses]
            completed = [result for result in results if result["edit"]["state"] == "active"]
            assert completed, results
            result = completed[0]
            assert all(item["edit"]["candidate_id"] == result["edit"]["candidate_id"] for item in results)
            assert result["effective"]["permissions"]["federation"]["rules"] == rules
            assert network.gateway_config_paths[0].read_bytes() == originals[0]
            assert network.gateway_config_paths[1].read_text(encoding="utf-8") == text
            retried = exchange(peer, "PUT", source_path, "gateway-source-retry", body=request)
            assert retried.status_code == 200 and retried.json()["data"]["edit"] == result["edit"], retried.text
            queried = exchange(peer, "GET", source_path + "?idempotency_key=gateway-source-concurrent-save", "gateway-source-query")
            assert queried.status_code == 200 and queried.json()["data"]["edit"] == result["edit"], queried.text
            stale = exchange(peer, "PUT", source_path, "gateway-source-stale", body={**request, "idempotency_key": "gateway-source-stale"})
            assert stale.status_code == 409, stale.text
            misbound = exchange(peer, "PUT", source_path, "gateway-source-misbound", body={
                **_edit_request(result, text, "gateway-source-misbound"), "gateway_id": gateway_a,
            })
            assert misbound.status_code == 409, misbound.text
            events = exchange(peer, "GET", "/api/gateway/config/events", "gateway-source-events")
            assert events.status_code == 200, events.text
            accepted = [item for item in events.json()["data"]["events"] if item["idempotency_key"] == request["idempotency_key"]]
            assert len(accepted) == 1 and accepted[0]["result"] == "applied"
            assert accepted[0]["candidate_id"] == result["edit"]["candidate_id"]
            for request_id in ("gateway-source-preview", "gateway-source-save", "gateway-source-misbound"):
                observed, = read_http_observations(network.observation_paths["gateway-b"], request_id)
                assert observed["sender_gateway_id"] == gateway_a
                assert read_http_observations(network.observation_paths["gateway-a"], request_id) == []
                assert read_http_observations(network.observation_paths["backend-a"], request_id) == []
                assert read_http_observations(network.observation_paths["backend-b"], request_id) == []
            assert network.gateway_config_paths[0].read_bytes() == originals[0]
    finally:
        (network.context.artifacts_dir / "gateway-configuration-source-http.json").write_text(json.dumps({
            "boundary": "真实产品配对主体A直接HTTP访问原生Gateway B；不含客户端Relay或真实SSH传输",
            "exchanges": evidence,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
