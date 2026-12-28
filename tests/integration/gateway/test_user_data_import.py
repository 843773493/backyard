"""真实双 Gateway 逐项预览、明确确认、回执丢失和重启。SSH 使用本机配对装具。"""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import commentjson
import httpx
import pytest
from starlette.responses import Response

from app.gateway.credentials import FederationCredentialStore
from tests.support import target_gateway_network as network_support
from tests.support.target_gateway_network import (
    TargetGatewayNetwork,
    read_http_observations,
)

PREFIX = "/api/gateway/config/user-data"
MEMORY = "/api/gateway/agent-memory"


def create_observed_peer():
    """丢弃 B 唯一一次已提交的记忆回执。产品 owner 与数据库不替换。"""
    app = network_support.create_gateway_app()
    lost = False

    async def observe(scope, receive, send):
        nonlocal lost
        if scope["type"] == "http" and scope["method"] == "GET" and scope["path"].startswith("/api/gateway/user-data/owned-files"):
            headers = dict(scope["headers"])
            assert headers.get(b"content-length", b"0") == b"0" and b"transfer-encoding" not in headers
            assert all(part.startswith((b"kind=", b"name=")) for part in scope["query_string"].split(b"&") if part)
        if scope["type"] != "http" or not scope["path"].startswith(MEMORY + "/writes/import_") or scope["method"] != "POST" or lost:
            return await app(scope, receive, send)
        messages = []
        await app(scope, receive, _capture(messages))
        if messages[0]["status"] == 200:
            lost = True
            await Response(status_code=502)(scope, receive, send)
        else:
            for message in messages:
                await send(message)

    return observe


def _capture(messages):
    async def send(message):
        messages.append(message)
    return send


@pytest.fixture
def import_network(monkeypatch, request) -> TargetGatewayNetwork:
    launch = network_support.start_gateway_process

    def start(**kwargs):
        if "BACKYARD_TEST_TARGET_LOOPBACK_SSH" not in kwargs["extra_env"]:
            kwargs["asgi_app"] = __name__ + ":create_observed_peer"
        return launch(**kwargs)

    monkeypatch.setattr(network_support, "start_gateway_process", start)
    return request.getfixturevalue("target_gateway_network")


def _select(client: httpx.Client, settings: dict) -> None:
    path = "/api/gateway/config/sources/gateway_mutable_override"
    source = client.get(path).raise_for_status().json()["data"]
    document = commentjson.loads(source["jsonc"])
    document["settings"]["gateway"]["user_data"] = settings
    result = client.put(path, json={
        "gateway_id": source["gateway_id"], "source_key": source["source_key"], "jsonc": json.dumps(document),
        "base_file_digest": source["file_digest"], "base_layer_revision": source["layer_revision"],
        "base_layer_digest": source["layer_digest"], "expected_active_revision": source["active_revision"],
        "expected_active_digest": source["active_digest"], "idempotency_key": str(uuid4()),
    }).raise_for_status().json()["data"]
    assert result["edit"]["state"] == "active"


def _skill(home: Path, name: str, body: str) -> Path:
    path = home / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: Demo\n---\n{body}", encoding="utf-8")
    return path


def test_import_requires_exact_source_target_and_original_receipt(import_network: TargetGatewayNetwork):
    network = import_network
    client, peer = network.clients
    gateway, target = network.gateway_ids
    home, remote = network.gateway_homes
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text())
    paired = client.post("/api/gateway/remote-gateways", json={
        "name": "导入目标", "host": "127.0.0.1", "port": 22, "username": "user-data-import",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    }).raise_for_status().json()["data"]
    item, = [item for item in paired["items"] if item["gateway_id"] == target]
    connection = item["remote_gateways"][0]["gateway_connection_id"]
    selection = {"shared_source": {"gateway_id": target, "connection_id": connection}}
    headers = {"X-Backyard-Target-Gateway-Id": gateway}

    def memory(path, payload):
        return client.post(MEMORY + path, headers=headers, json=payload).raise_for_status().json()["data"]

    def manual(text):
        return memory("/writes/" + uuid4().hex, {"action": "create", "audience": "home", "text": text})["memory_id"]

    primary = manual("仅复制我一次")
    another = manual("双端确认一次")
    revoked_memory = manual("撤权后不能发送记忆")
    memory("/publications/" + uuid4().hex, {"audience": "home", "entries": [{"contribution_id": "derived", "text": "派生原件"}]})
    derived, = [entry for entry in memory("/read", {})["entries"] if entry["text"] == "派生原件"]
    memory("/writes/" + uuid4().hex, {"action": "update", "memory_id": derived["memory_id"],
                                    "expected_version": derived["version"], "text": "更正后的派生内容"})
    guide = _skill(home, "guide", "A 初版")
    old = _skill(remote, "guide", "B 初版")
    changed = _skill(home, "changed", "发送前变化")
    _skill(home, "locked", "A 不可替换")
    locked = _skill(remote, "locked", "B 只读")
    locked.chmod(0o444)
    _skill(home, "new-skill", "新技能")
    link_source = _skill(home, "link-source", "拒绝从链接读取")
    _skill(home, "link-target", "拒绝写入链接")
    _skill(home, "revoked", "撤权后不能写入")
    instruction = home / "AGENTS.md"
    instruction.write_text("本机指令", encoding="utf-8")
    _select(client, selection)

    def preview():
        deadline = time.monotonic() + 20
        while True:
            reply = client.get(PREFIX + "/import/preview")
            if reply.status_code != 503:
                break
            assert time.monotonic() < deadline, reply.text
            time.sleep(0.2)
        assert reply.status_code == 200, reply.text
        data = reply.json()["data"]
        assert (data["gateway_id"], data["target_gateway_id"], data["connection_id"]) == (gateway, target, connection)
        assert "更正后的派生内容" not in reply.text
        return {entry["name"]: entry for entry in data["items"]}, reply.headers["X-Request-ID"]

    def confirm(entry, replace=False):
        response = client.post(PREFIX + "/import/confirm", json={
            "operation_id": entry["operation_id"], "preview_token": entry["preview_token"], "replace": replace,
        })
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        return response.json()["data"]

    items, identity = preview()
    observed = read_http_observations(network.observation_paths["gateway-b"], identity)
    assert observed and all(entry["method"] == "GET" for entry in observed)
    assert items[derived["memory_id"]]["state"] == "excluded" and items[derived["memory_id"]]["source_text"] is None
    assert items["locked"]["state"] == "readonly" and items["locked"]["preview_token"] is None
    assert "B 只读" in locked.read_text()
    assert items["guide"]["state"] == "conflict" and items["guide"]["target_text"] == old.read_text()
    assert items["AGENTS.md"]["state"] == "create" and not (remote / "AGENTS.md").exists()
    assert confirm(items["guide"])["state"] == "skipped" and "B 初版" in old.read_text()
    changed.write_text("不能交付")
    assert confirm(items["changed"])["state"] == "conflict" and not (remote / "skills/changed/SKILL.md").exists()
    (remote / "AGENTS.md").write_text("并发创建")
    assert confirm(items["AGENTS.md"])["state"] == "conflict"
    assert (remote / "AGENTS.md").read_text() == "并发创建"
    assert confirm(items["guide"], True)["state"] == "committed"
    assert old.read_bytes() == guide.read_bytes() and "A 初版" in guide.read_text()
    assert confirm(items["new-skill"])["state"] == "committed"
    assert (remote / "skills/new-skill/SKILL.md").read_bytes() == (home / "skills/new-skill/SKILL.md").read_bytes()
    missed = confirm(items[primary])
    assert missed["state"] == "unknown"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(confirm, (items[another], items[another])))
    assert all(entry["state"] in {"committed", "unknown"} for entry in results)
    assert any(entry["state"] == "committed" for entry in results)
    client = network.restart_gateway(0, None, {})
    reopened, _ = preview()
    assert reopened[primary]["state"] == reopened[another]["state"] == "committed"
    assert confirm(items[primary])["state"] == "committed"
    receipt = client.get(PREFIX + "/import/receipts/" + items[primary]["operation_id"]).raise_for_status().json()["data"]
    assert receipt["state"] == "committed" and receipt["target_id"]
    target_items = peer.post(MEMORY + "/read", headers={"X-Backyard-Target-Gateway-Id": target}, json={}).raise_for_status().json()["data"]["entries"]
    assert sorted(entry["text"] for entry in target_items) == sorted(["仅复制我一次", "双端确认一次"])
    assert next(entry for entry in target_items if entry["text"] == "仅复制我一次")["memory_id"] == receipt["target_id"]
    observations = [json.loads(line) for line in network.observation_paths["gateway-b"].read_text().splitlines()]
    for name in (primary, another):
        path = MEMORY + "/writes/" + items[name]["operation_id"]
        assert sum(record["path"] == path and record["method"] == "POST" for record in observations) == 1
    listed = client.get(PREFIX + "/files?kind=memory").raise_for_status().json()["data"]
    assert listed["target_gateway_id"] == target
    assert {record["name"] for record in listed["files"]} == {entry["memory_id"] for entry in target_items}
    assert instruction.read_text() == "本机指令"
    active, = client.get(PREFIX + "/files?kind=instructions").raise_for_status().json()["data"]["files"]
    payload = {"kind": "instructions", "name": "AGENTS.md", "text": "真实编辑", "revision": active["revision"], "operation_id": uuid4().hex}
    assert client.post(PREFIX + "/files", json=payload).raise_for_status().json()["data"]["state"] == "committed"
    assert (remote / "AGENTS.md").read_text() == "真实编辑" and instruction.read_text() == "本机指令"
    active, = client.get(PREFIX + "/files?kind=instructions").raise_for_status().json()["data"]["files"]
    payload = {**payload, "revision": active["revision"], "text": "不应提交"}
    assert client.post(PREFIX + "/files", json=payload).raise_for_status().json()["data"]["state"] == "conflict"
    stale = preview()[0]["AGENTS.md"]
    _select(client, {})
    assert confirm(stale, True)["state"] == "conflict"
    assert client.post(PREFIX + "/files", json={**payload, "operation_id": uuid4().hex}).raise_for_status().json()["data"]["state"] == "conflict"
    assert instruction.read_text() == "本机指令"
    _select(client, selection)
    current, _ = preview()
    assert confirm(stale, True)["state"] == "conflict" and (remote / "AGENTS.md").read_text() == "真实编辑"
    assert client.post(PREFIX + "/files", json={**payload, "operation_id": uuid4().hex}).raise_for_status().json()["data"]["state"] == "conflict"
    if os.name != "nt":
        outside = network.context.artifacts_dir / "outside"
        outside.mkdir()
        link_source.parent.rename(outside / "original")
        link_source.parent.symlink_to(outside / "original", target_is_directory=True)
        target_link = remote / "skills/link-target"
        target_link.symlink_to(outside, target_is_directory=True)
        try:
            assert confirm(current["link-source"])["state"] == "conflict"
            assert confirm(current["link-target"])["state"] == "conflict"
            blocked, _ = preview()
            assert blocked["link-source"]["state"] == blocked["link-target"]["state"] == "excluded"
            assert not (outside / "SKILL.md").exists() and not (remote / "skills/link-source").exists()
        finally:
            target_link.unlink()
            link_source.parent.unlink()
            (outside / "original").rename(link_source.parent)
    credentials = FederationCredentialStore(storage_path=remote / "state/gateway/credentials/federation.json")
    inbound, = [item for item in credentials.list_valid() if item.peer_gateway_id == gateway]
    credentials.remove(inbound.connection_id)
    for name in (revoked_memory, "revoked"):
        entry = current[name]
        denied = client.post(PREFIX + "/import/confirm", json={
            "operation_id": entry["operation_id"], "preview_token": entry["preview_token"], "replace": False,
        })
        assert denied.status_code in {403, 503} and "撤权后不能" not in denied.text
    path = MEMORY + "/writes/" + current[revoked_memory]["operation_id"]
    observations = [json.loads(line) for line in network.observation_paths["gateway-b"].read_text().splitlines()]
    assert not any(record["path"] == path and record["method"] == "POST" for record in observations)
    assert not (remote / "skills/revoked").exists()
    assert client.get(PREFIX + "/import/receipts/" + items[primary]["operation_id"]).raise_for_status().json()["data"] == receipt
