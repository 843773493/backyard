"""双 Gateway 通过显式连接分享声明和不可变制品，安装只发生在接收方。"""

import hashlib
import json
import time
import zipfile

import commentjson
import httpx
import pytest

from app.gateway.credentials import FederationCredentialStore
from tests.support.plugin_package import install_plugin, native_plugin_target
from tests.support.target_gateway_network import TargetGatewayNetwork


def test_sharing_and_revocation(target_gateway_network: TargetGatewayNetwork) -> None:
    network = target_gateway_network
    target, source = network.clients
    a, b = network.gateway_ids
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text())
    connection = target.post("/api/gateway/remote-gateways", json={
        "name": "共享源 B", "host": "127.0.0.1", "port": 22, "username": "plugin-sharing",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    }).raise_for_status().json()["data"]
    remote, = [item for item in connection["items"] if item["gateway_id"] == b]
    route = {"gateway_id": b, "gateway_connection_id": remote["remote_gateways"][0]["gateway_connection_id"]}
    api = "/api/gateway/service-plugins/"
    alternate = target.post("/api/gateway/remote-gateways", json={
        "name": "共享源 B 第二条连接", "host": "127.0.0.1", "port": 22, "username": "plugin-alternate",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    }).raise_for_status().json()["data"]
    projected, = [entry for entry in alternate["items"] if entry["gateway_id"] == b]
    second, = {entry["gateway_connection_id"] for entry in projected["remote_gateways"]} - {route["gateway_connection_id"]}
    route["gateway_connection_id"] = second
    assert target.post(api + "shared-catalog", json={"gateway_id": b}).status_code == 409
    credential = FederationCredentialStore(storage_path=network.gateway_homes[0] /
        "state/gateway/credentials/federation.json").get(second)
    with httpx.Client(base_url=source.base_url, timeout=10, trust_env=False) as inbound:
        denied = inbound.post(api + "shared-catalog", json={"gateway_id": "third"},
            headers={"X-Backyard-Federation-Token": credential.token})
        assert denied.status_code == 403
    archive = network.context.artifacts_dir / "share.zip"
    template = {"id": "preferences", "kind": "configuration", "format_version": 1, "name": "偏好",
                "values": {"auto_summarize": True}, "depends_on": [], "shareable": True}
    manifest = {"manifest_version": 1, "package_id": "sharing.probe", "version": "1.0.0", "name": "共享",
        "extension_contract_version": 1, "redistributable": True,
        "plugins": [{"id": "declaration", "name": "声明", "instance_scope": "gateway",
            "requires": [{"extension_point": "configuration", "version": 1}],
            "contributes": {"configuration": {"type": "object", "properties": {}}}}]}
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("plugin.jsonc", json.dumps(manifest))
    content = archive.read_bytes()
    item = {"package_id": manifest["package_id"], "package_version": manifest["version"],
            "digest": "sha256:" + hashlib.sha256(content).hexdigest()}
    grant = {**item, "recipient_gateway_id": a, "archive_path": str(archive)}

    def save(entries: list[dict]) -> None:
        path = "/api/gateway/config/sources/gateway_mutable_override"
        document = source.get(path).raise_for_status().json()["data"]
        config = commentjson.loads(document["jsonc"])
        plugins = config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("plugins", {})
        plugins["sharing"] = {"entries": entries}
        response = source.put(path, json={"gateway_id": b, "source_key": "gateway_mutable_override",
            "jsonc": json.dumps(config), "base_file_digest": document["file_digest"],
            "base_layer_revision": document["layer_revision"], "base_layer_digest": document["layer_digest"],
            "expected_active_revision": document["active_revision"], "expected_active_digest": document["active_digest"],
            "idempotency_key": f"sharing-{document['active_revision']}"})
        assert response.status_code == 200, response.text
        assert response.json()["data"]["edit"]["state"] == "active", response.text

    def catalog() -> list[dict]:
        response = target.post(api + "shared-catalog", json=route)
        assert response.status_code == 200, response.text
        page = response.json()["data"]
        assert page["gateway_id"] == b and page["recipient_gateway_id"] == a
        assert "archive_path" not in response.text and "auto_summarize" not in response.text
        return page["items"]

    def settle(operation: str) -> dict:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            result = target.post(api + "install-operation", json={"gateway_id": a,
                "operation_id": operation}).raise_for_status().json()["data"]
            if result["status"] not in ("pending", "running"):
                return result
            time.sleep(.05)
        raise AssertionError("安装未结清")

    assert catalog() == []
    acquisition = {"gateway_id": a, "shared": {**route, "item": item}}
    target.post(api + "install", json={**acquisition, "operation_id": "forbidden"}).raise_for_status()
    assert settle("forbidden")["status"] == "failed"
    save([{**grant, "recipient_gateway_id": b}])
    assert not catalog()
    exported = source.post(api + "shared-archive", json={"gateway_id": b, "item": item})
    assert exported.content == content, exported.text
    large = archive.with_name("large.zip")
    with zipfile.ZipFile(large, "w") as package:
        package.writestr("plugin.jsonc", json.dumps(manifest))
        package.writestr("data.bin", bytes(16 * 1024 * 1024))
    large_item = {**item, "digest": "sha256:" + hashlib.sha256(large.read_bytes()).hexdigest()}
    save([{**large_item, "recipient_gateway_id": b, "archive_path": str(large)}])
    with source.stream("POST", api + "shared-archive", json={"gateway_id": b, "item": large_item}) as response:
        response.raise_for_status()
        chunks = response.iter_bytes()
        assert next(chunks).startswith(b"PK")
        save([])
        with pytest.raises(httpx.RemoteProtocolError):
            list(chunks)
    save([{**large_item, "recipient_gateway_id": a, "archive_path": str(large)}])
    target.post(api + "install", json={"gateway_id": a, "operation_id": "cancel",
        "shared": {**route, "item": large_item}}).raise_for_status()
    target.post(api + "cancel-install", json={"gateway_id": a, "operation_id": "cancel"}).raise_for_status()
    assert settle("cancel")["status"] == "cancelled"
    unavailable = archive.with_name("missing.zip")
    development = archive.with_name("development.zip")
    development.mkdir()
    restricted = archive.with_name("restricted.zip")
    with zipfile.ZipFile(restricted, "w") as package:
        package.writestr("plugin.jsonc", json.dumps({**manifest, "redistributable": False}))
    save([{**grant, "archive_path": str(unavailable)}, {**grant, "archive_path": str(development),
        "package_id": "development"}, {**grant, "package_id": "backyard.team"},
        {**grant, "archive_path": str(restricted), "digest": "sha256:" + hashlib.sha256(restricted.read_bytes()).hexdigest()}])
    assert not catalog()
    foreign = native_plugin_target("python")
    foreign["os"] = "windows" if foreign["os"] != "windows" else "linux"
    foreign_zip = archive.with_name("foreign.zip")
    with zipfile.ZipFile(foreign_zip, "w") as package:
        package.writestr("plugin.jsonc", json.dumps({**manifest, "target": foreign,
            "plugins": [{**manifest["plugins"][0], "runtime": "python", "entrypoint": ["main.py"],
                         "management_protocol_version": 1}]}))
        package.writestr("main.py", "")
    save([grant, {**grant, "archive_path": str(foreign_zip),
        "digest": "sha256:" + hashlib.sha256(foreign_zip.read_bytes()).hexdigest()}])
    assert source.post(api + "shared-archive", json={"gateway_id": b, "item": item}).status_code == 403
    selected, incompatible = catalog()
    assert selected["compatible"] and not incompatible["compatible"]
    assert target.post(api + "install", json={"gateway_id": a, "operation_id": "incompatible",
        "shared": {**route, "item": incompatible}}).status_code == 422
    wrong = {**route, "gateway_connection_id": "wrong"}
    assert target.post(api + "shared-catalog", json=wrong).status_code == 409
    assert target.post(api + "install", json={**acquisition, "gateway_id": "another",
        "operation_id": "relay"}).status_code == 403
    archive.write_bytes(content + b"changed")
    target.post(api + "install", json={**acquisition, "operation_id": "changed"}).raise_for_status()
    assert settle("changed")["status"] == "failed"
    archive.write_bytes(content)
    request = {**acquisition, "operation_id": "imported"}
    target.post(api + "install", json=request).raise_for_status()
    published = settle("imported")
    assert published["status"] == "succeeded", published
    save([])
    assert not catalog()
    assert target.post(api + "install", json=request).raise_for_status().json()["data"] == published
    target.post(api + "install", json={**request, "operation_id": "revoked"}).raise_for_status()
    assert settle("revoked")["status"] == "failed"
    assert target.post(api + "status", json={"gateway_id": a}).raise_for_status().json()["data"]["configured_bindings"] == []
    packages = target.post(api + "inventory", json={"gateway_id": a}).raise_for_status().json()["data"]["packages"]
    assert len([entry for entry in packages if entry["manifest"]["package_id"] == item["package_id"]]) == 1
    for home in network.gateway_homes:
        assert not list((home / "plugins/packages").glob(".source-download-*"))
        assert not list((home / "plugins/packages").glob(".share-*"))
    manifest["plugins"][0].update(requires=[{"extension_point": "templates", "version": 1}],
        contributes={"templates": [template]})
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("plugin.jsonc", json.dumps(manifest))
    declaration = {**item, "plugin_id": "declaration", "template_id": "preferences",
                   "digest": "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()}
    install_plugin(lambda path, body: source.post(path, json=body), gateway_id=b, path=str(archive))
    save([{**declaration, "recipient_gateway_id": a}])
    selected, = catalog()
    result = target.post(api + "shared-template", json={**route, "item": selected}).raise_for_status()
    assert result.json()["data"]["template"] == template
    assert "archive_path" not in result.text and "plugin.jsonc" not in result.text
    assert target.post(api + "shared-template", json={**route, "item": {**selected,
        "template_id": "another"}}).status_code == 403
    save([])
    assert target.post(api + "shared-template", json={**route, "item": selected}).status_code == 403
