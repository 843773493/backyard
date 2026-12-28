"""三个独立 Gateway 的来源选择。仅 SSH 使用回环配对装具。"""

import json
from uuid import uuid4

import commentjson
import httpx
import pytest

from tests.integration.gateway.test_gateway_config_source_network import _edit_request
from tests.integration.gateway.test_memory_observation import _pair, _write
from tests.integration.gateway.test_user_data_import import PREFIX, _select, _skill
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.target_gateway_network import (
    TargetGatewayNetwork,
    read_http_observations,
)


@pytest.fixture
def third_gateway(target_gateway_network: TargetGatewayNetwork, request):
    network = target_gateway_network
    context = network.context
    root = context.runtime_root_for_node(request.node.nodeid) / "third"
    workspace = root / "empty"
    workspace.mkdir(parents=True)
    evidence = context.artifacts_dir / "gateway-c"
    port = integration_ports_for_file(context.test_file).port("third")
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=None, port=port, bootstrap_workspace=False,
        backyard_home=root / "home", artifacts_dir=evidence,
        asgi_app="tests.integration.gateway.test_user_data_management:create_unregistered_gateway",
        extra_env={"BACKYARD_TEST_TARGET_HTTP_LOG": str(evidence / "http.jsonl"),
                   "BACKYARD_TEST_TARGET_LOOPBACK_SSH": "1"},
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=LOCAL_TOKEN_HEADERS,
                          trust_env=False, timeout=25) as client:
            yield client, root / "home"
    finally:
        close_gateway_process(gateway)


def _check_source_layers(network, parent, other_id):
    client, peer = network.clients
    gateway, peer_id = network.gateway_ids
    workspace = {"X-Backyard-Target-Gateway-Id": gateway, "X-Backyard-Workspace-Id": network.workspace_id}
    client.post("/api/v1/agent-memory/writes/" + uuid4().hex, headers=workspace, json={
        "action": "create", "audience": "workspace", "text": "project-only",
    }).raise_for_status()
    key = "sec_" + uuid4().hex
    binding = {"purpose": "model", "target": "https://models.example/v1", "provider_id": "primary"}
    for endpoint, owner in ((client, gateway), (peer, peer_id)):
        endpoint.post("/api/gateway/secrets", json={
            "id": key, "name": "同名凭据", "purpose": "model", "bindings": [binding], "value": owner,
        }).raise_for_status()

    def independent_data():
        for endpoint, owner in ((client, gateway), (peer, peer_id)):
            resolved = endpoint.post("/api/gateway/internal/secrets/resolve", json={
                "gateway_id": owner, "uses": [{"id": key, "binding": binding}],
            }).raise_for_status().json()["data"]
            assert resolved["items"][key]["value"] == owner
        directory = client.get("/api/gateway/management/gateways").raise_for_status().json()["data"]
        connections = {row["registration_id"]: (row["gateway_connection_id"], row["configuration_revision"])
                       for row in directory["items"] if row["connection_kind"] == "remote_gateway"}
        assert len(connections) == 2
        source = "/api/v1/config/sources/workspace_root_mutable_override"
        effective = client.get(source, headers=workspace).raise_for_status().json()["data"]["effective"]
        memory = client.post("/api/v1/agent-memory/read", headers=workspace, json={}).raise_for_status().json()["data"]
        assert [entry["text"] for entry in memory["entries"]] == ["project-only"]
        return connections, effective["llm"], memory

    before = independent_data()
    _select(client, {"shared_source": parent, "memory": {"enabled": False}})
    path = "/api/gateway/config/sources/gateway_local_mutable_override"
    local = {"gateway_id": None, "connection_id": None}
    for override, expected in (({"gateway_id": other_id}, {**local, "gateway_id": other_id}), (local, local), (None, parent)):
        current = client.get(path).raise_for_status().json()["data"]
        assert current["source_inherited"]["user_data"]["shared_source"] == parent
        candidate = commentjson.loads(current["jsonc"])
        settings = candidate["settings"].setdefault("gateway", {})
        child = settings.setdefault("user_data", {"skills": {"enabled": False}})
        if override is None:
            del child["shared_source"]
        else:
            child["shared_source"] = override
        request = _edit_request(current, json.dumps(candidate), uuid4().hex)
        client.post(path + "/preflight", json=request).raise_for_status()
        saved = client.put(path, json=request).raise_for_status().json()["data"]
        assert saved["edit"]["state"] == "active"
        assert saved["effective"]["user_data"] == {
            "shared_source": expected, "memory": {"enabled": False},
            "skills": {"enabled": False}, "instructions": {"enabled": True},
        }
        status = client.get(PREFIX + "/status").raise_for_status().json()["data"]
        assert status["source"] == expected and status["memory"]["state"] == status["skills"]["state"] == "disabled"
        files = client.get(PREFIX + "/files", params={"kind": "instructions"}).raise_for_status().json()["data"]
        assert files["target_gateway_id"] == (expected["gateway_id"] or gateway)
        assert independent_data() == before


def test_native_sources_do_not_chain_or_fall_back(target_gateway_network, third_gateway):
    network = target_gateway_network
    middle, last = network.clients
    first, first_home = third_gateway
    middle_id, last_id = network.gateway_ids
    first_id = first.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text())
    for client, home, gateway, marker in (
        (first, first_home, first_id, "first"),
        (middle, network.gateway_homes[0], middle_id, "middle"),
        (last, network.gateway_homes[1], last_id, "last"),
    ):
        _write(client, gateway, marker)
        _skill(home, "unique", marker)
        (home / "AGENTS.md").write_text(marker, encoding="utf-8")

    def pair(client, target, target_id):
        def routes():
            directory = client.get("/api/gateway/management/gateways").raise_for_status().json()["data"]
            return {row["gateway_connection_id"] for row in directory["items"]
                    if row["gateway_id"] == target_id and row["connection_kind"] == "remote_gateway"}

        before = routes()
        client.post("/api/gateway/remote-gateways", json={
            "name": uuid4().hex, "host": "127.0.0.1", "port": 22, "username": "source-" + uuid4().hex[:8],
            "private_key_path": topology["private_key"], "remote_gateway_port": target.base_url.port,
        }).raise_for_status()
        connection, = routes() - before
        return {"gateway_id": target_id, "connection_id": connection}

    def check(client, gateway, marker, expected_connection=None):
        if expected_connection is not None:
            preview = client.get(PREFIX + "/import/preview").raise_for_status().json()["data"]
            assert (preview["target_gateway_id"], preview["connection_id"]) == (gateway, expected_connection)
        for kind in ("memory", "instructions", "skills"):
            response = client.get(PREFIX + "/files", params={"kind": kind}).raise_for_status()
            data = response.json()["data"]
            assert data["target_gateway_id"] == gateway
            assert len(data["files"]) == 1 and marker in data["files"][0]["text"]
            if client is first and gateway == middle_id:
                identity = response.headers["X-Request-ID"]
                assert not read_http_observations(network.observation_paths["gateway-b"], identity)

    def unavailable():
        status = first.get(PREFIX + "/status").raise_for_status().json()["data"]
        for kind in ("memory", "instructions", "skills"):
            assert status[kind]["state"] == "unavailable"
            rejected = first.get(PREFIX + "/files", params={"kind": kind})
            assert rejected.status_code == 503, rejected.text
            assert not read_http_observations(network.observation_paths["gateway-a"], rejected.headers["X-Request-ID"])

    def write_instructions(client, expected_home, text):
        data = client.get(PREFIX + "/files", params={"kind": "instructions"}).raise_for_status().json()["data"]
        file, = data["files"]
        result = client.post(PREFIX + "/files", json={
            "operation_id": uuid4().hex, "kind": "instructions", "name": file["name"],
            "revision": file["revision"], "text": text,
        }).raise_for_status().json()["data"]
        assert result["state"] == "committed"
        assert (expected_home / "AGENTS.md").read_text(encoding="utf-8") == text

    check(first, first_id, "first")
    original = pair(first, middle, middle_id)
    _select(first, {"shared_source": {"gateway_id": middle_id}})
    onward = _pair(network)
    _select(middle, {"shared_source": onward})
    check(first, middle_id, "middle", original["connection_id"])
    check(middle, last_id, "last", onward["connection_id"])
    write_instructions(first, network.gateway_homes[0], "middle-from-first")
    write_instructions(middle, network.gateway_homes[1], "last-from-middle")
    assert (first_home / "AGENTS.md").read_text(encoding="utf-8") == "first"
    # 远端设置管理不能借中间节点的选择再代理一次。
    denied = first.get(PREFIX + "/files", params={"kind": "instructions"},
                       headers={"X-Backyard-Target-Gateway-Id": middle_id})
    assert denied.status_code == 403, denied.text
    assert not read_http_observations(network.observation_paths["gateway-b"], denied.headers["X-Request-ID"])
    reverse = pair(middle, first, first_id)
    path = "/api/gateway/config/sources/gateway_mutable_override"
    active = middle.get(path).raise_for_status().json()["data"]
    candidate = commentjson.loads(active["jsonc"])
    settings = candidate["settings"]["gateway"]
    settings["user_data"] = {"shared_source": {**reverse, "connection_id": "missing"}}
    invalid = _edit_request(active, json.dumps(candidate), uuid4().hex)
    assert middle.post(path + "/preflight", json=invalid).status_code == 422
    assert middle.put(path, json=invalid).status_code == 422
    check(middle, last_id, "last", onward["connection_id"])

    # 同时修改需重启项，候选即使已经写盘，也不能改变实际读取与导入目标。
    settings["user_data"] = {"shared_source": reverse}
    health = settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("process", {}).setdefault("health", {})
    health["request_timeout_seconds"] = 3
    pending = middle.put(path, json=_edit_request(active, json.dumps(candidate), uuid4().hex)).raise_for_status().json()["data"]
    assert pending["edit"]["state"] == "pending_restart"
    assert pending["active_revision"] == active["active_revision"]
    check(middle, last_id, "last", onward["connection_id"])
    discarded = middle.post(
        "/api/gateway/config/discard-restart",
        params={"candidate_ref": pending["status"]["candidate_ref"]},
        json={"expected_active_revision": active["active_revision"], "expected_active_digest": active["active_digest"]},
    ).raise_for_status().json()["data"]
    assert discarded["state"] == "discarded"
    check(middle, last_id, "last", onward["connection_id"])
    # 丢弃不会回写用户文件。用当前文件身份提交仅改变来源的完整文档。
    current = middle.get(path).raise_for_status().json()["data"]
    restored = commentjson.loads(active["jsonc"])
    restored["settings"]["gateway"]["user_data"] = {"shared_source": reverse}
    promoted = middle.put(path, json=_edit_request(current, json.dumps(restored), uuid4().hex)).raise_for_status().json()["data"]
    assert promoted["edit"]["state"] == "active"
    check(middle, first_id, "first", reverse["connection_id"])
    check(first, middle_id, "middle", original["connection_id"])
    write_instructions(middle, first_home, "first-from-middle")
    assert (network.gateway_homes[0] / "AGENTS.md").read_text(encoding="utf-8") == "middle-from-first"
    assert (network.gateway_homes[1] / "AGENTS.md").read_text(encoding="utf-8") == "last-from-middle"
    _select(middle, {"shared_source": onward})
    check(middle, last_id, "last", onward["connection_id"])

    alternate = pair(first, middle, middle_id)
    unavailable()
    _select(first, {"shared_source": alternate})
    check(first, middle_id, "middle", alternate["connection_id"])
    first.delete("/api/gateway/remote-gateways/" + alternate["connection_id"]).raise_for_status()
    unavailable()
    _select(first, {"shared_source": original})
    check(first, middle_id, "middle", original["connection_id"])
    _check_source_layers(network, onward, first_id)
