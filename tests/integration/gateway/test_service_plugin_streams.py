"""真实 Gateway 精确服务流：帧保真、断流、旧实例及空闲 SSE 退役。"""

from __future__ import annotations

import concurrent.futures
import gzip
import hashlib
import json
import time

import pytest
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from app.protocol.realtime import REALTIME_MAX_SUBSCRIPTIONS
from app.schemas.gateway.service_plugin import PluginSlotStatusDTO
from tests.support.gateway_realtime import gateway_realtime_socket, receive_observation
from tests.support.service_plugin_stream_probe import (
    OBSERVATION_BASE,
    install_stream_plugin,
    subscribe_plugin_observation,
)


def test_declared_observation_uses_one_stream_and_releases_retired_instance(
    plugin_control_gateway,
) -> None:
    client, context, _ = plugin_control_gateway
    slot = install_stream_plugin(client, context)
    assert slot.instance is not None
    instance_id = slot.instance.instance_id
    forbidden = {
        "/state/snapshot": 404, "/missing/events": 404, "/state/events?package_version=1.0.0": 422,
        "/state/events?binding=legacy": 422, "/state/events?mode=undeclared": 422,
        "/probe/events?mode=" + "x" * 513: 422,
    }
    for suffix, status in forbidden.items():
        response = client.get(OBSERVATION_BASE + suffix)
        assert response.status_code == status, response.text
    assert client.post(OBSERVATION_BASE + "/state/events").status_code == 404
    mismatched = client.get(OBSERVATION_BASE + "/state/events",
        headers={"X-Backyard-Workspace-Id": "b9963253-ccac-4fcd-81fb-5d4dca670f4d"})
    assert mismatched.status_code == 422, mismatched.text
    unavailable = client.get(OBSERVATION_BASE + "/probe/events?mode=unavailable",
        headers={"X-Request-ID": "observation-retry-original"})
    assert unavailable.status_code == 503 and unavailable.text == "observation temporarily unavailable"
    assert unavailable.headers["Retry-After"] == "1"
    assert unavailable.headers["X-Request-ID"] == "observation-retry-original"
    assert not {"x-local-token", "set-cookie"} & set(unavailable.headers)
    instance_path = f"/api/gateway/service-plugins/stream.probe/streams/instances/{instance_id}/services/events"
    with gateway_realtime_socket(client) as observer, gateway_realtime_socket(client) as sibling:
        subscribe_plugin_observation(observer, 1, "/probe/events?mode=hold")
        assert receive_observation(observer)["status"] == 200
        subscribe_plugin_observation(sibling, 1, "/state/events")
        assert receive_observation(sibling)["status"] == 200
        assert receive_observation(sibling)["event"] == "snapshot"
        client.post(instance_path + "/stream/advance?package_version=1.0.0").raise_for_status()
        initial = receive_observation(observer)
        concurrent = receive_observation(observer)
        assert (initial["event"], initial["data"]["revision"]) == ("snapshot", 0)
        assert (concurrent["event"], concurrent["data"]["revision"]) == ("changed", 1)
        assert receive_observation(sibling)["data"]["revision"] == 1

        subscribe_plugin_observation(observer, 2, "/probe/events?mode=oversize")
        assert receive_observation(observer)["status"] == 200
        oversized = receive_observation(observer)
        assert (oversized["type"], oversized["subscription_id"], oversized["status"]) == ("error", 2, 422)
        assert "JSON 行超出字节预算" in json.dumps(oversized, ensure_ascii=False)
        client.post(instance_path + "/stream/advance?package_version=1.0.0").raise_for_status()
        assert receive_observation(observer)["data"]["revision"] == 2
        assert receive_observation(sibling)["data"]["revision"] == 2

        subscribe_plugin_observation(sibling, 2, "/probe/events?mode=hold")
        assert receive_observation(sibling)["status"] == 200
        replacement = PluginSlotStatusDTO.model_validate(client.post("/api/gateway/service-plugins/restart", json={
            "gateway_id": slot.gateway_id, "package_id": "stream.probe", "package_version": "1.0.0",
            "plugin_id": "streams", "revision": slot.revision, "expected_instance_id": instance_id,
            "operation_id": "stream-observation-restart",
        }).raise_for_status().json()["data"])
        assert replacement.instance is not None and replacement.instance.instance_id != instance_id
        assert receive_observation(observer)["status"] == 503
        retired = [receive_observation(sibling), receive_observation(sibling)]
        assert {frame["subscription_id"] for frame in retired} == {1, 2}
        assert all(frame["type"] == "error" and frame["status"] == 503 for frame in retired)
        subscribe_plugin_observation(sibling, 3, "/state/events")
        assert receive_observation(sibling)["status"] == 200
        baseline = receive_observation(sibling)
        assert baseline["data"]["instance_id"] == replacement.instance.instance_id
        assert baseline["data"]["revision"] == 0

    current = instance_path.replace(instance_id, replacement.instance.instance_id)
    with gateway_realtime_socket(client) as saturated:
        for identity in range(1, REALTIME_MAX_SUBSCRIPTIONS + 1):
            subscribe_plugin_observation(saturated, identity, "/state/events")
            try:
                headers = receive_observation(saturated)
            except TimeoutError:
                raise AssertionError(f"第 {identity} 个订阅未在期限内返回响应头") from None
            assert headers["status"] == 200, (identity, headers)
            try:
                snapshot = receive_observation(saturated)
            except TimeoutError:
                raise AssertionError(f"第 {identity} 个订阅未在期限内返回快照") from None
            assert snapshot["event"] == "snapshot", (identity, snapshot)
        overflow = REALTIME_MAX_SUBSCRIPTIONS + 1
        subscribe_plugin_observation(saturated, overflow, "/state/events")
        rejected = receive_observation(saturated)
        assert (rejected["subscription_id"], rejected["status"]) == (overflow, 429)
        saturated.send(json.dumps({"type": "unsubscribe", "subscription_id": 1}))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            active = client.get(current + "/stream/state?package_version=1.0.0").raise_for_status().json()["observations"]
            if active == REALTIME_MAX_SUBSCRIPTIONS - 1:
                break
            time.sleep(0.02)
        assert active == REALTIME_MAX_SUBSCRIPTIONS - 1
        subscribe_plugin_observation(saturated, overflow + 1, "/state/events")
        assert receive_observation(saturated)["status"] == 200
        assert receive_observation(saturated)["event"] == "snapshot"

    (context.artifacts_dir / "plugin-observation.json").write_text(
        json.dumps({"initial": initial, "concurrent_update": concurrent, "oversized": oversized,
                    "retired": retired, "replacement": baseline, "admission": rejected}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def test_service_streams_remain_bound_and_retire_with_original_instance(
    plugin_control_gateway,
) -> None:
    client, context, _ = plugin_control_gateway
    slot = install_stream_plugin(client, context)
    assert slot.instance is not None
    gateway_id = slot.gateway_id
    instance_id = slot.instance.instance_id
    base = f"/api/gateway/service-plugins/stream.probe/streams/instances/{instance_id}/services"
    payload = '压缩正文🙂'.encode()
    compressed = client.post(base + '/events/compressed?package_version=1.0.0', content=gzip.compress(payload),
        headers={'Content-Encoding': 'gzip', 'X-Request-ID': 'plugin-compression-original'}).raise_for_status()
    assert compressed.content == payload
    assert compressed.headers['X-Request-ID'] == 'plugin-compression-original'
    assert not {'x-local-token', 'x-backyard-federation-token', 'x-backyard-target-gateway-id',
        'set-cookie', 'content-encoding'} & set(compressed.headers)
    socket_url = str(client.base_url).replace("http:", "ws:").rstrip("/") + base + "/socket/echo?package_version=1.0.0&marker=original"
    evidence: dict[str, object] = {"original_instance": instance_id}
    socket_headers = {"X-Local-Token": client.headers["X-Local-Token"]}
    with connect(socket_url, additional_headers={**socket_headers, "X-Request-ID": "plugin-socket-original"},
        open_timeout=10, close_timeout=3) as socket:
        receipt = json.loads(socket.recv(timeout=5))
        evidence["websocket"] = receipt
        assert receipt["request_id"] == "plugin-socket-original"
        assert receipt["instance_id"] == instance_id
        assert receipt["query"] == "marker=original", "管理字段和凭据不能成为业务查询"
        for message in ("第一帧🙂", b"\x00\xff\x03", "第三帧"):
            socket.send(message)
            assert socket.recv(timeout=5) == message
        # 让插件端暂停读取，再经 Gateway 发送有限的大帧；send 返回不代表远端已消费，
        # 只有随后逐帧收回完整正文才算协议验收。读取端刻意限速，检查顺序和背压下的数据完整性。
        socket.send("__slow_receiver__")
        assert socket.recv(timeout=5) == "__paused__"
        frame_size = 512 * 1024
        frames = [bytes([index]) * 4 + bytes([index + 32]) * (frame_size - 4)
                  for index in range(16)]
        for frame in frames:
            socket.send(frame)
        assert socket.recv(timeout=10) == "__resumed__"
        frame_hashes = []
        for expected in frames:
            time.sleep(0.04)
            actual = socket.recv(timeout=15)
            assert isinstance(actual, bytes)
            assert actual == expected
            frame_hashes.append(hashlib.sha256(actual).hexdigest())
        evidence["slow_consumer"] = {
            "frame_count": len(frames), "frame_bytes": frame_size,
            "total_bytes": len(frames) * frame_size, "server_read_pause_ms": 600,
            "client_frame_read_delay_ms": 40,
            "ordered_sha256": frame_hashes,
        }

        # 取消一个持续上游发送的连接；等插件确认发送协程因断开退出，再验证同实例兄弟连接。
        cancel_url = socket_url.replace("marker=original", "marker=cancel")
        with connect(cancel_url, additional_headers={**socket_headers, "X-Request-ID": "plugin-socket-cancel"},
            open_timeout=10, close_timeout=3, max_size=1024 * 1024) as cancelling:
            cancel_receipt = json.loads(cancelling.recv(timeout=5))
            assert cancel_receipt["instance_id"] == instance_id
            cancelling.send("__stream_forever__")
            first_cancel_frame = cancelling.recv(timeout=10)
            assert isinstance(first_cancel_frame, bytes) and len(first_cancel_frame) == 256 * 1024
            cancelling.close(code=1000, reason="slow consumer cancellation")
        stream_status: dict[str, object] = {"active": True, "sent": 0, "cancelled": 0}
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            stream_status = client.get(base + "/events/stream/state?package_version=1.0.0").raise_for_status().json()
            if stream_status["cancelled"] == 1 and not stream_status["active"]:
                break
            time.sleep(0.05)
        assert stream_status["cancelled"] == 1 and not stream_status["active"], stream_status
        sibling_url = socket_url.replace("marker=original", "marker=sibling")
        with connect(sibling_url, additional_headers={**socket_headers, "X-Request-ID": "plugin-socket-sibling"},
            open_timeout=10, close_timeout=3) as sibling:
            sibling_receipt = json.loads(sibling.recv(timeout=5))
            assert sibling_receipt["instance_id"] == instance_id
            sibling.send("取消后兄弟连接仍可用")
            assert sibling.recv(timeout=5) == "取消后兄弟连接仍可用"
        evidence["cancelled_stream"] = {
            "plugin_cancel_count": stream_status["cancelled"],
            "producer_frames_sent": stream_status["sent"],
            "sibling_instance_id": sibling_receipt["instance_id"],
            "sibling_echo": "取消后兄弟连接仍可用",
        }
        # HTTP 不得借同名 WebSocket 服务访问未声明传输。
        assert client.get(base + "/socket/echo?package_version=1.0.0").status_code == 409
        with client.stream("GET", base + "/events/stream?package_version=1.0.0",
            headers={"X-Request-ID": "plugin-sse-original"}, timeout=15) as response:
            response.raise_for_status()
            lines = response.iter_lines()
            event = json.loads(next(lines).removeprefix("data: "))
            assert event == {"instance_id": instance_id, "request_id": "plugin-sse-original"}
            assert next(lines) == ""

            def restart() -> PluginSlotStatusDTO:
                return PluginSlotStatusDTO.model_validate(client.post("/api/gateway/service-plugins/restart", json={"gateway_id": gateway_id,
                    "package_id": "stream.probe", "package_version": "1.0.0", "plugin_id": "streams",
                    "revision": slot.revision, "expected_instance_id": instance_id,
                    "operation_id": "stream-sse-restart"}).raise_for_status().json()["data"])

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(restart)
                with pytest.raises(ConnectionClosed):
                    socket.recv(timeout=8)
                # 空闲 SSE 的上游没有新帧；退役必须唤醒原读取，不能等后续数据。
                with pytest.raises(StopIteration):
                    next(lines)
                replacement = pending.result(timeout=25)
            assert replacement.state == "ready" and replacement.instance is not None, replacement
            assert replacement.instance.instance_id != instance_id
            evidence["replacement_instance"] = replacement.instance.instance_id
    with pytest.raises(InvalidStatus) as old:
        connect(socket_url, additional_headers=socket_headers, open_timeout=5)
    assert old.value.response.status_code == 409
    current_url = socket_url.replace(instance_id, replacement.instance.instance_id)
    with connect(current_url, additional_headers=socket_headers, open_timeout=5) as socket:
        assert json.loads(socket.recv(timeout=5))["instance_id"] == replacement.instance.instance_id
        socket.send("新连接只用新实例")
        assert socket.recv(timeout=5) == "新连接只用新实例"
    (context.artifacts_dir / "service-streams.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
