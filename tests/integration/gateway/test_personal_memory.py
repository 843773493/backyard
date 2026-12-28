"""独立 Gateway 即使没有可用 Backend 也能直接管理本机个人记忆。"""

import asyncio
import json
import time
from uuid import uuid4

import httpx
import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.domain.agent_memory import MemorySource
from app.services.infrastructure.agent_memory.observation import MemoryEvent
from app.services.infrastructure.agent_memory.store import history_contribution_id
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection
from app.services.infrastructure.resource_platform.sources.personal_sources import (
    PersonalSources,
)
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    SOURCE_STALL_SECONDS,
)


def test_personal_memory_is_owned_by_gateway(plugin_control_gateway, request: pytest.FixtureRequest) -> None:
    client, context, restart = plugin_control_gateway
    home = context.backyard_home_for_node(request.node.nodeid)
    gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    headers = {"X-Backyard-Target-Gateway-Id": gateway_id}
    endpoint = "/api/gateway/agent-memory"

    def send(method, path, **kwargs):
        response = client.request(method, endpoint + path, headers=headers, **kwargs)
        body = response.raise_for_status().json()
        assert body["request_id"] == response.headers["X-Request-ID"]
        return body["data"]

    assert not (context.workspace_root / ".bkyd/agent-memory.sqlite").exists()
    assert (home / "state/agent-memory.sqlite").is_file()
    route = send("GET", "/default")["route"]
    assert route["target"]["gateway_id"] == route["entry_gateway_id"] == gateway_id
    assert route["registration_id"] is None
    write = "/writes/" + uuid4().hex
    body = {"action": "create", "audience": "home", "text": "保留用户偏好"}
    receipt = send("POST", write, json=body)
    assert set(receipt) == {"status", "memory_id", "version"}
    assert receipt["status"] == "committed"
    assert send("POST", write, json=body) == receipt
    assert client.post(endpoint + write, headers=headers, json={**body, "text": "不同正文"}).status_code == 409
    assert client.post(endpoint + "/read", headers={**headers, "X-Backyard-Workspace-Id": str(uuid4())}, json={}).status_code == 400
    assert client.get(endpoint + write, headers={**headers, "X-Backyard-Memory-Workspace-Id": str(uuid4())}).status_code == 403
    change = {"action": "update", "text": "已更正", "expected_version": receipt["version"], "memory_id": receipt["memory_id"]}
    edit = "/writes/" + uuid4().hex
    changed = send("POST", edit, json=change)
    assert changed["version"] > receipt["version"]
    assert client.post(endpoint + "/writes/" + uuid4().hex, headers=headers, json=change).status_code == 409
    send("POST", "/writes/" + uuid4().hex, json={
        "action": "delete", "memory_id": receipt["memory_id"], "expected_version": changed["version"],
    })
    assert send("GET", write) == receipt
    assert send("POST", edit, json=change) == changed
    assert not send("POST", "/read", json={})["entries"]

    action = uuid4().hex
    publication = "/publications/" + action
    first = history_contribution_id(action, MemorySource(gateway_id, str(uuid4()), "ses_" + uuid4().hex, "thr_" + uuid4().hex))
    send("POST", publication + "/withdraw", json={"contribution_id": first})
    restart(crash=True)
    assert send("GET", publication + "/withdraw/" + first) == {"status": "committed"}
    assert send("GET", publication + "/withdraw/second") == {"status": "unknown"}
    payload = {"audience": "home", "entries": [
        {"contribution_id": first, "text": "已失效"}, {"contribution_id": "second", "text": "另一条有效贡献"},
    ]}
    published = send("POST", publication, json=payload)
    assert published["revision"] and send("GET", publication) == published
    assert [item["text"] for item in send("POST", "/read", json={})["entries"]] == ["另一条有效贡献"]
    assert not (context.workspace_root / ".bkyd/agent-memory.sqlite").exists()


@pytest.mark.asyncio
async def test_shared_backend_observes_personal_memory_once(plugin_control_gateway):
    client, _, _ = plugin_control_gateway
    gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    connection = GatewayTransportConnection(gateway_url=str(client.base_url))
    sources = PersonalSources(MemoryEvent)
    first, second = LifetimeScope("workspace-1"), LifetimeScope("workspace-2")
    starts = 0

    def token():
        nonlocal starts
        starts += 1
        return client.headers["X-Local-Token"]

    async def wait_until(expected):
        async with asyncio.timeout(15):
            while True:
                observation = sources.current(gateway_id, connection)
                if observation is not None:
                    view, target = observation
                    assert target.gateway_id == gateway_id and target.connection_id is None
                    if [entry.text for entry in view.entries] == expected:
                        return
                await asyncio.sleep(0.01)

    try:
        sources.bind(gateway_id, connection, token, first)
        sources.bind(gateway_id, connection, token, first)
        sources.bind(gateway_id, connection, token, second)
        assert sources.current(gateway_id, connection) is None
        await wait_until([])
        await first.close()
        response = await asyncio.to_thread(
            client.post, "/api/gateway/agent-memory/writes/" + uuid4().hex,
            headers={"X-Backyard-Target-Gateway-Id": gateway_id},
            json={"action": "create", "audience": "home", "text": "共享个人视图"},
        )
        response.raise_for_status()
        await wait_until(["共享个人视图"])
        assert starts == 1
    finally:
        await first.close()
        await second.close()
    assert sources.current(gateway_id, connection) is None


@pytest.mark.asyncio
async def test_memory_snapshot_expires_before_silent_transport_recovers(plugin_control_gateway, monkeypatch):
    client, context, _ = plugin_control_gateway
    gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    connection = GatewayTransportConnection(gateway_url=str(client.base_url))
    sources = PersonalSources(MemoryEvent)
    owner = LifetimeScope("memory-stall")
    stalled = asyncio.Event()
    resume = asyncio.Event()
    read = httpx.Response.aiter_bytes
    headers = {"X-Backyard-Target-Gateway-Id": gateway_id}
    writes = "/api/gateway/agent-memory/writes/"
    saved = client.post(writes + uuid4().hex, headers=headers, json={
        "action": "create", "audience": "home", "text": "断线前偏好",
    }).raise_for_status().json()["data"]

    async def interrupt(response, *args, **kwargs):
        async for chunk in read(response, *args, **kwargs):
            yield chunk
            # 首份真实快照已交给消费端，截断后续心跳且暂不通知断线。
            if response.url.path == MemoryEvent.path and not stalled.is_set() and sources.current(gateway_id, connection):
                stalled.set()
                await resume.wait()
                raise httpx.ReadTimeout("观察连接中断", request=response.request)

    monkeypatch.setattr(httpx.Response, "aiter_bytes", interrupt)
    try:
        sources.bind(gateway_id, connection, lambda: client.headers["X-Local-Token"], owner)
        async with asyncio.timeout(SOURCE_STALL_SECONDS + 15):
            await stalled.wait()
            start = time.monotonic()
            view, _ = sources.current(gateway_id, connection)
            assert [entry.text for entry in view.entries] == ["断线前偏好"]
            client.post(writes + uuid4().hex, headers=headers, json={
                "action": "delete", "memory_id": saved["memory_id"], "expected_version": saved["version"],
            }).raise_for_status()
            while sources.current(gateway_id, connection) is not None:
                await asyncio.sleep(0.01)
            elapsed = time.monotonic() - start
            assert elapsed <= SOURCE_STALL_SECONDS + 0.5
            resume.set()
            while (restored := sources.current(gateway_id, connection)) is None:
                await asyncio.sleep(0.01)
            assert not restored[0].entries
            (context.artifacts_dir / "memory-stall.json").write_text(json.dumps({
                "valid_seconds": elapsed, "recovery_seconds": time.monotonic() - start - elapsed,
            }), encoding="utf-8")
    finally:
        await owner.close()
