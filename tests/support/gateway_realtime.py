"""通过 Gateway 的实际 WebSocket 订阅业务事件，并确认已消费的帧。"""

import json
from collections.abc import Iterator
from contextlib import contextmanager

import httpx
from websockets.sync.client import ClientConnection, connect


@contextmanager
def gateway_realtime_socket(client: httpx.Client) -> Iterator[ClientConnection]:
    url = str(client.base_url).replace("http:", "ws:").rstrip("/") + "/api/gateway/realtime"
    with connect(url, open_timeout=10, close_timeout=3) as socket:
        socket.send(json.dumps({"type": "auth", "token": client.headers["X-Local-Token"]}))
        assert json.loads(socket.recv(timeout=5))["type"] == "ready"
        yield socket


def receive_observation(socket: ClientConnection) -> dict:
    while True:
        raw = socket.recv(timeout=10)
        assert isinstance(raw, str)
        frame = json.loads(raw)
        if frame["type"] in {"event", "heartbeat"}:
            socket.send(json.dumps({"type": "ack", "subscription_id": frame["subscription_id"],
                "consumed_bytes": len(raw.encode())}))
        if frame["type"] != "heartbeat":
            return frame
