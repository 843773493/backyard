"""经真实 Gateway／Backend 读取 MCP 目标归属及目录、连接的独立代际。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from time import perf_counter_ns
from urllib.parse import parse_qs, urlparse

import commentjson
import httpx
from websockets.asyncio.client import connect

from tests.harness.performance.report import distribution
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 唯一 schema MCP HTTP 资产
)
from tests.support.mcp.oauth_server import (
    oauth_endpoint_factory as oauth_endpoint_factory,  # noqa: PLC0414 - 唯一标准 OAuth HTTP 资产
)
from tests.support.mcp.product_control import (
    product_case as product_case,  # noqa: PLC0414 - 复用唯一 Gateway／Backend 产品装具
)
from tests.support.mcp.product_control import (
    product_workspace as product_workspace,  # noqa: PLC0414 - 本文件独立的正式工作区与产物
)


async def test_gateway_mcp_receipts_keep_exact_owner_and_independent_generations(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory,
) -> None:
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("schema") as schema,
        product_case(secure, schema) as (client, _replay, case),
    ):
        health = await client.get("/api/gateway/health")
        assert health.status_code == 200, health.text
        gateway_id = health.json()["data"]["gateway_id"]
        expected = {"kind": "workspace", "gateway_id": gateway_id, "workspace_id": case.mount.workspace_id}
        client.headers.update({"X-Backyard-Target-Gateway-Id": gateway_id, "X-Backyard-Workspace-Id": case.mount.workspace_id})
        registered = await client.get("/api/gateway/workspaces")
        assert registered.status_code == 200, registered.text
        assert any(item["gateway_id"] == gateway_id and item["workspace_id"] == case.mount.workspace_id
                   for item in registered.json()["data"]["items"])
        workspace = await client.get("/api/v1/workspace")
        assert workspace.status_code == 200, workspace.text
        assert workspace.json()["data"]["workspace_id"] == case.mount.workspace_id
        receipts: list[dict[str, object]] = []

        async def request(method, path, **kwargs):
            request_id = f"mcp-target-proof-{len(receipts)}"
            started = perf_counter_ns()
            response = await client.request(method, "/api/v1/mcp/" + path, headers={"X-Request-ID": request_id}, **kwargs)
            # 授权 URL 只供用户读取，不写入普通状态证据。
            assert response.status_code == 200, response.text
            body = response.json()
            receipts.append({"method": method, "path": path, "status": response.status_code, "request_id": request_id,
                             "elapsed_ms": (perf_counter_ns() - started) / 1e6, "target": body["target"]})
            assert body["target"] == expected and body["protocol_version"] == 1
            assert body["request_id"] == response.headers["X-Request-ID"] == request_id
            return response, body

        async def observe(operation_id, status):
            async with asyncio.timeout(15):
                while True:
                    _, body = await request("GET", f"connection-operations/{operation_id}", params={"wait_timeout_ms": 100})
                    operation = body["data"]
                    if operation["status"] == status:
                        return operation
                    assert operation["status"] not in {"succeeded", "failed", "expired", "cancelled"}, operation

        _, first = await request("GET", "servers")
        servers = {item["server_id"]: item for item in first["data"]}
        assert servers["schema"]["status"] == "ready" and servers["schema"]["connection_ref"]
        assert servers["secure"]["status"] == "authorization_required" and servers["secure"]["connection_ref"] is None
        _, unchanged = await request("GET", "servers")
        assert (unchanged["catalog_revision"], unchanged["catalog_generation"], unchanged["data"]) == (
            first["catalog_revision"], first["catalog_generation"], first["data"],
        )

        @asynccontextmanager
        async def subscribe():
            url = str(client.base_url).replace("http://", "ws://").rstrip("/") + "/api/gateway/realtime"
            async with connect(url, proxy=None) as socket:
                await socket.send(json.dumps({"type": "auth", "token": client.headers["X-Local-Token"]}))
                assert json.loads(await socket.recv())["type"] == "ready"
                await socket.send(json.dumps({"type": "subscribe", "subscription_id": 1,
                    "path": "/api/v1/mcp/events", "headers": {
                        "X-Backyard-Target-Gateway-Id": gateway_id,
                        "X-Backyard-Workspace-Id": case.mount.workspace_id,
                    },
                }))
                assert json.loads(await socket.recv())["status"] == 200
                yield socket

        async def next_event(socket, *, event: str, status: str | None = None):
            async with asyncio.timeout(15):
                while True:
                    raw = await socket.recv()
                    frame = json.loads(raw)
                    assert frame["type"] in {"event", "heartbeat"}, frame
                    await socket.send(json.dumps({"type": "ack", "subscription_id": 1,
                        "consumed_bytes": len(raw.encode("utf-8"))}))
                    if frame.get("event") != event:
                        continue
                    assert frame["data"]["target"] == expected
                    data = frame["data"]["data"]
                    if status is None or data["status"] == status:
                        return data

        async with subscribe() as left, subscribe() as right:
            for socket in (left, right):
                assert await next_event(socket, event="servers") == first["data"]
                assert await next_event(socket, event="operations") == []
            await request("POST", "connection-operations", json={
                "operation_id": "observed-disconnect", "server_id": "schema", "action": "disconnect"})
            disconnected = await next_event(left, event="operation", status="succeeded")
            assert disconnected["operation_id"] == "observed-disconnect"
            assert await next_event(right, event="operation", status="succeeded") == disconnected
            await left.close()
            await request("POST", "connection-operations", json={
                "operation_id": "observed-connect", "server_id": "schema", "action": "connect"})
            reconnected = await next_event(right, event="operation", status="succeeded")
            assert reconnected["operation_id"] == "observed-connect"
        async with subscribe() as restored:
            assert {server["server_id"] for server in await next_event(restored, event="servers")} == {"schema", "secure"}
            assert await next_event(restored, event="operations") == [reconnected]

        operations = []
        for action in ("disconnect", "connect"):
            identity = "schema-" + action
            intent = {"operation_id": identity, "server_id": "schema", "action": action}
            await request("POST", "connection-operations", json=intent)
            operation = await observe(identity, "succeeded")
            assert operation["operation_id"] == identity
            assert operation["connection_id"] == f"mcp-server:v1:{case.mount.workspace_id}:schema"
            operations.append(operation)
            # 同一 operation 的重复意图仍指向原持久身份和期限。
            _, duplicate = await request("POST", "connection-operations", json=intent)
            assert duplicate["data"] == operation
            _, current = await request("GET", "servers")
            schema_server = next(item for item in current["data"] if item["server_id"] == "schema")
            assert (current["catalog_revision"], current["catalog_generation"]) == (
                first["catalog_revision"], first["catalog_generation"],
            )
            if action == "disconnect":
                assert schema_server["connection_ref"] is None and schema_server["tools"] == []
            else:
                assert schema_server["connection_ref"] and schema_server["connection_ref"] != servers["schema"]["connection_ref"]
        _, listed = await request("GET", "connection-operations")
        assert listed["data"] == [operations[-1]]
        for original in operations:
            _, historical = await request("GET", "connection-operations/" + original["operation_id"])
            assert historical["data"] == original

        schema.definitions.write_text(json.dumps({"probe": {"type": "object"}, "added": {"type": "object"}}))
        _, changed = await request("GET", "servers")
        assert changed["catalog_revision"] != first["catalog_revision"]
        assert changed["catalog_generation"] == first["catalog_generation"] + 1
        changed_schema = next(item for item in changed["data"] if item["server_id"] == "schema")
        assert changed_schema["connection_ref"] == schema_server["connection_ref"]

        await request("POST", "connection-operations", json={"operation_id": "secure-cancel", "server_id": "secure", "action": "connect"})
        await observe("secure-cancel", "waiting_user")
        _, cancelled = await request("POST", "connection-operations/secure-cancel/cancel")
        assert cancelled["data"]["status"] == "cancelled"
        await request("POST", "connection-operations", json={"operation_id": "secure-connect", "server_id": "secure", "action": "connect"})
        await observe("secure-connect", "waiting_user")
        response, authorization = await request("GET", "connection-operations/secure-connect/authorization")
        assert response.headers["Cache-Control"] == "no-store"
        async with httpx.AsyncClient() as browser:
            redirect = await browser.get(authorization["data"]["authorization_url"])
        assert redirect.status_code == 303
        callback = {name: values[0] for name, values in parse_qs(urlparse(redirect.headers["location"]).query).items()}
        await request("POST", "connection-operations/secure-connect/callback", json=callback)
        connected = await observe("secure-connect", "succeeded")
        assert connected["connection_id"] == f"mcp-server:v1:{case.mount.workspace_id}:secure"
        _, final = await request("GET", "servers")
        assert all(item["status"] == "ready" and item["connection_ref"] for item in final["data"])
        assert secure.exchanges == 1
        duplicate_callback = await client.post("/api/v1/mcp/connection-operations/secure-connect/callback", json=callback)
        assert duplicate_callback.status_code in {400, 409}
        assert callback["code"] not in duplicate_callback.text and callback["state"] not in duplicate_callback.text

        timings = {}
        for route, expected_items in (("servers", final["data"]), ("connection-operations", [operations[-1], connected])):
            first_read = next(item for item in receipts if item["method"] == "GET" and item["path"] == route)
            sample_start = len(receipts)
            for _ in range(20):
                _, current = await request("GET", route)
                assert current["data"] == expected_items
            warm = receipts[sample_start:]
            timings[route] = {"items": len(expected_items), "first_sample": first_read,
                              "warm": distribution([item["elapsed_ms"] for item in warm]), "samples": warm}
        (case.context.artifacts_dir / "management-api-latency.json").write_text(json.dumps(timings, indent=2) + "\n")
        assert all(measurement["warm"]["p95_ms"] <= 500 and measurement["warm"]["max_ms"] <= 1500
                   for measurement in timings.values()), timings

        async with subscribe() as left, subscribe() as right:
            for socket in (left, right):
                assert await next_event(socket, event="servers") == final["data"]
                assert {item["operation_id"] for item in await next_event(socket, event="operations")} == {
                    "schema-connect", "secure-connect",
                }
            path = "/api/v1/config/sources/workspace_root_mutable_override"
            source = (await client.get(path)).raise_for_status().json()["data"]
            document = commentjson.loads(source["jsonc"])
            del document["settings"]["workspace"]["mcp"]["servers"]["schema"]
            saved = (await client.put(path, json={
                "gateway_id": gateway_id, "workspace_id": case.mount.workspace_id,
                "source_key": source["source_key"],
                "jsonc": json.dumps(document, ensure_ascii=False), "base_file_digest": source["file_digest"],
                "base_layer_revision": source["layer_revision"], "base_layer_digest": source["layer_digest"],
                "expected_active_revision": source["active_revision"], "expected_active_digest": source["active_digest"],
                "idempotency_key": "mcp-observation-remove-schema",
            })).raise_for_status().json()["data"]
            assert saved["edit"]["state"] == "active", saved
            for socket in (left, right):
                assert [server["server_id"] for server in await next_event(socket, event="servers")] == ["secure"]
        async with subscribe() as restored:
            assert [server["server_id"] for server in await next_event(restored, event="servers")] == ["secure"]
            assert await next_event(restored, event="operations") == [connected]
        _, historical = await request("GET", "connection-operations/schema-connect")
        assert historical["data"] == operations[-1]

        (case.context.artifacts_dir / "management-contract.json").write_text(json.dumps({
            "target": expected, "initial": first, "changed": changed, "final": final, "receipts": receipts,
            "removed_schema_kept_original_receipt": True,
        }, ensure_ascii=False, indent=2) + "\n")
