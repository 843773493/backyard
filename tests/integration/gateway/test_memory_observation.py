"""真实双 Gateway 的个人资源订阅；配对和隧道使用既有本机回环装具。"""

import json
import time
from uuid import uuid4

import commentjson
import pytest

from app.gateway.credentials import FederationCredentialStore
from app.services.infrastructure.agent_memory.observation import MemoryEvent
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    SOURCE_HEARTBEAT_SECONDS,
    SOURCE_STALL_SECONDS,
    InstructionEvent,
)
from tests.integration.gateway.test_gateway_config_source_network import _edit_request
from tests.support import target_gateway_network as network_support
from tests.support.gateway_realtime import gateway_realtime_socket, receive_observation
from tests.support.target_gateway_network import TargetGatewayNetwork

_PATH = "/api/gateway/agent-memory"


def _select(client, source=None, *, enabled=True, resource="memory"):
    path = "/api/gateway/config/sources/gateway_mutable_override"
    current = client.get(path).raise_for_status().json()["data"]
    payload = commentjson.loads(current["jsonc"])
    payload["settings"]["gateway"]["user_data"] = {"shared_source": source or {"gateway_id": None}, resource: {"enabled": enabled}}
    saved = client.put(path, json=_edit_request(current, json.dumps(payload), uuid4().hex))
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["edit"]["state"] == "active"


def _write(client, gateway, text):
    client.post(_PATH + "/writes/" + uuid4().hex, headers={"X-Backyard-Target-Gateway-Id": gateway},
                json={"action": "create", "audience": "home", "text": text}).raise_for_status()


def _next(lines, kind, event_type=MemoryEvent):
    for _ in range(5):
        event = event_type.from_line(next(lines).encode())
        if event.kind == kind:
            return event
        assert event.kind in {"heartbeat", "unavailable"}
    raise AssertionError(f"未收到 {kind}")


def _pair(network: TargetGatewayNetwork):
    consumer = network.clients[0]
    remote = network.gateway_ids[1]
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
    paired = consumer.post("/api/gateway/remote-gateways", json={
        "name": "个人数据来源", "host": "127.0.0.1", "port": 22, "username": "memory",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    })
    item, = [row for row in paired.raise_for_status().json()["data"]["items"] if row["gateway_id"] == remote]
    connection = item["remote_gateways"][0]["gateway_connection_id"]
    return {"gateway_id": remote, "connection_id": connection}


def create_silent_memory_peer():
    """仅截断第一条记忆订阅在完整快照之后的数据，保留 HTTP 连接。"""
    app = network_support.create_gateway_app()
    first = True

    async def serve(scope, receive, send):
        nonlocal first
        if scope["type"] != "http" or scope["path"] != MemoryEvent.path or not first:
            return await app(scope, receive, send)
        first = False
        delivered = False

        async def silence(message):
            nonlocal delivered
            if message["type"] == "http.response.body" and message.get("body"):
                if delivered:
                    return
                delivered = True
            await send(message)

        return await app(scope, receive, silence)

    return serve


@pytest.fixture
def silent_memory_network(monkeypatch, request) -> TargetGatewayNetwork:
    launch = network_support.start_gateway_process

    def start(**kwargs):
        if "BACKYARD_TEST_TARGET_LOOPBACK_SSH" not in kwargs["extra_env"]:
            kwargs["asgi_app"] = __name__ + ":create_silent_memory_peer"
        return launch(**kwargs)

    monkeypatch.setattr(network_support, "start_gateway_process", start)
    return request.getfixturevalue("target_gateway_network")


def test_remote_silence_does_not_renew_downstream_memory(silent_memory_network):
    network = silent_memory_network
    consumer, source = network.clients
    local, remote = network.gateway_ids
    selection = _pair(network)
    _write(source, remote, "首份偏好")
    _select(consumer, selection)
    headers = {"X-Backyard-Target-Gateway-Id": local}
    with consumer.stream("GET", MemoryEvent.path, headers=headers) as first:
        lines = first.raise_for_status().iter_lines()
        initial = _next(lines, "snapshot")
        start = time.monotonic()
        assert initial.target.gateway_id == remote
        assert [item.text for item in initial.view.entries] == ["首份偏好"]
        _write(source, remote, "静默期间追加")
        # 等待另一条真实资源流的保活，确认连接仍活跃且时间已跨过心跳间隔。
        with consumer.stream("GET", InstructionEvent.path, headers=headers) as other:
            instructions = other.raise_for_status().iter_lines()
            assert _next(instructions, "snapshot", InstructionEvent).target.gateway_id == remote
            _next(instructions, "heartbeat", InstructionEvent)
            with consumer.stream("GET", MemoryEvent.path, headers=headers) as late:
                late_lines = late.raise_for_status().iter_lines()
                late_snapshot = _next(late_lines, "snapshot")
                assert late_snapshot.view == initial.view
                assert late_snapshot.valid_for_seconds < SOURCE_STALL_SECONDS - SOURCE_HEARTBEAT_SECONDS / 2
                assert MemoryEvent.from_line(next(lines).encode()).kind == "unavailable"
                expired = time.monotonic() - start
                assert SOURCE_STALL_SECONDS - 0.5 <= expired <= SOURCE_STALL_SECONDS + 0.5
                assert MemoryEvent.from_line(next(late_lines).encode()).kind == "unavailable"
                restored = _next(lines, "snapshot")
                assert {item.text for item in restored.view.entries} == {"首份偏好", "静默期间追加"}
                assert restored.sequence > initial.sequence
                recovery = time.monotonic() - start - expired
                assert _next(late_lines, "snapshot").view == restored.view
                assert _next(instructions, "heartbeat", InstructionEvent).target.gateway_id == remote
    (network.context.artifacts_dir / "remote-memory-stall.json").write_text(json.dumps({
        "valid_seconds": expired, "late_valid_seconds": late_snapshot.valid_for_seconds,
        "recovery_seconds": recovery,
    }), encoding="utf-8")


def test_shared_native_memory_stream_tracks_authority(target_gateway_network: TargetGatewayNetwork):
    network = target_gateway_network
    consumer, source = network.clients
    local, remote = network.gateway_ids
    selection = _pair(network)
    connection = selection["connection_id"]
    _write(consumer, local, "仅本机")
    _write(source, remote, "仅来源")
    _select(source, enabled=False)
    headers = {"X-Backyard-Target-Gateway-Id": local}
    path = _PATH + "/events"
    assert consumer.get(path, headers={"X-Backyard-Target-Gateway-Id": remote}).status_code == 403
    with consumer.stream("GET", path, headers=headers) as first:
        lines = first.raise_for_status().iter_lines()
        baseline = _next(lines, "snapshot")
        assert baseline.target.gateway_id == local and baseline.view.entries[0].text == "仅本机"
        with consumer.stream("GET", path, headers=headers) as second:
            other = second.raise_for_status().iter_lines()
            assert _next(other, "snapshot") == baseline
            _select(consumer, selection)
            selected = _next(lines, "snapshot")
            assert selected.target.gateway_id == remote and selected.target.connection_id == connection
            assert selected.generation != baseline.generation and selected.sequence > baseline.sequence
            assert [entry.text for entry in selected.view.entries] == ["仅来源"]
            assert _next(other, "snapshot").view == selected.view
            beat = _next(lines, "heartbeat")
            assert beat.sequence == selected.sequence and 0 < beat.valid_for_seconds <= SOURCE_STALL_SECONDS
            requests = [json.loads(row) for row in network.observation_paths["gateway-b"].read_text().splitlines()]
            assert len([row for row in requests if row["path"] == path and row["sender_gateway_id"] == local]) == 1
        start = time.monotonic()
        _write(source, remote, "增量到达")
        updated = _next(lines, "snapshot")
        elapsed = time.monotonic() - start
        assert updated.sequence > selected.sequence and len(updated.view.entries) == 2
        assert consumer.get("/api/gateway/config/user-data/status").json()["data"]["memory"]["state"] == "ready"
        _select(consumer, selection, enabled=False)
        stopped = _next(lines, "unavailable")
        assert stopped.sequence > updated.sequence
        _select(consumer, selection)
        restored = _next(lines, "snapshot")
        assert restored.view == updated.view and restored.generation != updated.generation
        credentials = FederationCredentialStore(
            storage_path=network.gateway_homes[1] / "state/gateway/credentials/federation.json",
        )
        inbound, = [item for item in credentials.list_valid() if item.peer_gateway_id == local]
        credentials.remove(inbound.connection_id)
        _write(source, remote, "撤权后不得披露")
        revoked = _next(lines, "unavailable")
        assert revoked.sequence > restored.sequence
        _select(consumer)
        back = _next(lines, "snapshot")
        assert back.view == baseline.view and back.generation != baseline.generation and back.sequence > revoked.sequence
        (network.context.artifacts_dir / "memory-observation.json").write_text(json.dumps({
            "push_seconds": elapsed, "stall_seconds": SOURCE_STALL_SECONDS,
            "sequences": [frame.sequence for frame in (baseline, selected, updated, stopped, restored, revoked, back)],
        }))


def test_user_instructions_share_native_source_and_revoke(target_gateway_network: TargetGatewayNetwork):
    network = target_gateway_network
    consumer, source = network.clients
    local, remote = network.gateway_ids
    selection = _pair(network)
    local_file, remote_file = (home / "AGENTS.md" for home in network.gateway_homes)
    path = InstructionEvent.path
    headers = {"X-Backyard-Target-Gateway-Id": local}
    assert consumer.get(path, headers={"X-Backyard-Target-Gateway-Id": remote}).status_code == 403
    assert consumer.get(path, headers={**headers, "X-Backyard-Workspace-Id": "wrong"}).status_code == 400
    # 来源侧停用自身消费不应改变原生文件，也不能把第三端的内容转发给入口。
    remote_file.write_text("远端原件", encoding="utf-8")
    _select(source, enabled=False, resource="instructions")
    with consumer.stream("GET", path, headers=headers) as first:
        lines = first.raise_for_status().iter_lines()
        baseline = _next(lines, "snapshot", InstructionEvent)
        assert baseline.target.gateway_id == local and baseline.view.content is None
        local_file.write_text("本机原件", encoding="utf-8")
        assert _next(lines, "snapshot", InstructionEvent).view.content == "本机原件"
        _select(consumer, selection, resource="instructions")
        selected = _next(lines, "snapshot", InstructionEvent)
        assert selected.target.model_dump() == selection and selected.view.content == "远端原件"
        with consumer.stream("GET", path, headers=headers) as second:
            other = second.raise_for_status().iter_lines()
            assert _next(other, "snapshot", InstructionEvent).view == selected.view
            start = time.monotonic()
            remote_file.write_text("修订后原件", encoding="utf-8")
            edited = _next(lines, "snapshot", InstructionEvent)
            assert edited.view.content == "修订后原件" and edited.generation == selected.generation
            assert _next(other, "snapshot", InstructionEvent).view == edited.view
            elapsed = time.monotonic() - start
            requests = [json.loads(row) for row in network.observation_paths["gateway-b"].read_text().splitlines()]
            assert len([row for row in requests if row["path"] == path and row["sender_gateway_id"] == local]) == 1
        remote_file.unlink()
        assert _next(lines, "snapshot", InstructionEvent).view.content is None
        _select(consumer, selection, resource="instructions", enabled=False)
        stopped = _next(lines, "unavailable", InstructionEvent)
        assert stopped.target is None and stopped.view is None
        _select(consumer, selection, resource="instructions")
        restored = _next(lines, "snapshot", InstructionEvent)
        assert restored.generation != selected.generation and restored.view.content is None
        credentials = FederationCredentialStore(
            storage_path=network.gateway_homes[1] / "state/gateway/credentials/federation.json",
        )
        inbound, = [item for item in credentials.list_valid() if item.peer_gateway_id == local]
        credentials.remove(inbound.connection_id)
        remote_file.write_text("撤权后不得披露", encoding="utf-8")
        revoked = _next(lines, "unavailable", InstructionEvent)
        assert revoked.sequence > restored.sequence and revoked.view is None
        _select(consumer, resource="instructions")
        back = _next(lines, "snapshot", InstructionEvent)
        assert back.target.gateway_id == local and back.view.content == "本机原件"
        (network.context.artifacts_dir / "instructions-observation.json").write_text(json.dumps({
            "push_seconds": elapsed, "stall_seconds": SOURCE_STALL_SECONDS,
            "sequences": [frame.sequence for frame in (baseline, selected, edited, stopped, restored, revoked, back)],
        }))


def test_user_data_status_stream_follows_selected_resource_without_configuration_write(
    target_gateway_network: TargetGatewayNetwork,
):
    network = target_gateway_network
    consumer, source = network.clients
    local, remote = network.gateway_ids
    selection = _pair(network)
    endpoint = "/api/gateway/config/user-data/events"
    with gateway_realtime_socket(consumer) as settings:
        settings.send(json.dumps({"type": "subscribe", "subscription_id": 1, "path": endpoint,
                                  "headers": {"X-Backyard-Target-Gateway-Id": local}}))
        assert receive_observation(settings)["status"] == 200

        def expect_instructions(gateway, state):
            for _ in range(12):
                frame = receive_observation(settings)
                assert frame["event"] == "snapshot"
                data = frame["data"]
                assert data["directory"]["local_gateway_id"] == local
                if data["source"]["gateway_id"] == gateway and data["instructions"]["state"] == state:
                    return data["instructions"]
            raise AssertionError(f"用户指令状态没有收敛至 {gateway}/{state}")

        assert expect_instructions(None, "ready")["readable"]
        _select(consumer, selection, resource="instructions")
        assert expect_instructions(remote, "ready")["readable"]
        before = network.gateway_config_paths[0].read_bytes()
        remote_file = network.gateway_homes[1] / "AGENTS.md"
        remote_file.write_bytes(b"\xff")
        unavailable = expect_instructions(remote, "unavailable")
        assert not unavailable["readable"] and unavailable["reason"]
        remote_file.write_text("仅 B 原件", encoding="utf-8")
        assert expect_instructions(remote, "ready")["readable"]
        assert network.gateway_config_paths[0].read_bytes() == before
        _select(consumer, resource="instructions")
        assert expect_instructions(None, "ready")["readable"]

    # 查看 B 的设置时，返回 B 的来源结论，不能误发 A 的目录或附带连接秘密。
    with gateway_realtime_socket(consumer) as settings:
        settings.send(json.dumps({"type": "subscribe", "subscription_id": 2,
                                  "path": endpoint + "?gateway_connection_id=" + selection["connection_id"],
                                  "headers": {"X-Backyard-Target-Gateway-Id": remote}}))
        assert receive_observation(settings)["status"] == 200
        data = receive_observation(settings)["data"]
        assert data["directory"]["local_gateway_id"] == remote
        assert all(item["private_key_path"] is None and item["host"] is None for item in data["directory"]["items"])
        _select(source, resource="instructions", enabled=False)
        assert receive_observation(settings)["data"]["instructions"]["state"] == "disabled"
