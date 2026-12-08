"""真实 Gateway 的 HTTP 流和 WebSocket 插件探针。"""

from __future__ import annotations

import hashlib
import json
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import commentjson
import httpx
from websockets.sync.client import ClientConnection, connect

from app.schemas.gateway.service_plugin import PluginSlotStatusDTO
from tests.harness.python.run_context import TestRunContext
from tests.support.plugin_package import install_plugin, native_plugin_target

OBSERVATION_BASE = "/api/gateway/service-plugins/stream.probe/streams/services/events/observations"


@contextmanager
def plugin_realtime_socket(client: httpx.Client) -> Iterator[ClientConnection]:
    url = str(client.base_url).replace("http:", "ws:").rstrip("/") + "/api/gateway/realtime"
    with connect(url, open_timeout=10, close_timeout=3) as socket:
        socket.send(json.dumps({"type": "auth", "token": client.headers["X-Local-Token"]}))
        assert json.loads(socket.recv(timeout=5))["type"] == "ready"
        yield socket


def subscribe_plugin_observation(socket: ClientConnection, identity: int, suffix: str,
                                 headers: dict[str, str] | None = None) -> None:
    socket.send(json.dumps({"type": "subscribe", "subscription_id": identity,
        "path": OBSERVATION_BASE + suffix, "headers": headers or {}}))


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


STREAM_PLUGIN_SOURCE = '''
import gzip, json, os, sys
sys.path.insert(0, os.environ['BOXTEAM_PROJECT_ROOT'])
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import Response, StreamingResponse
import asyncio, uvicorn
from boxteam_plugin_sdk.logging import configure_application_logging
from boxteam_plugin_sdk.commands import plugin_command_router
from app.protocol.event_stream import EVENT_HEARTBEAT_INTERVAL_SECONDS, stream_events_with_heartbeat
configure_application_logging(service='stream-probe')
identity = json.loads(os.environ['BOXTEAM_PLUGIN_INSTANCE'])
app = FastAPI()
stream_state = {'active': False, 'sent': 0, 'cancelled': 0}
observation_revision = 0
observation_changed = asyncio.Event()
observation_count = 0
observation_padding = ''
@app.middleware('http')
async def token(request, call_next):
    if request.headers.get('X-Local-Token') != os.environ['BOXTEAM_RUNTIME_CONTROL_TOKEN']:
        from fastapi.responses import Response
        return Response(status_code=403)
    return await call_next(request)
@app.get('/services/events/stream/state')
async def stream_status():
    return {**stream_state, 'observations': observation_count}
@app.post('/services/events/stream/advance')
async def advance(padded: bool = False):
    global observation_revision, observation_changed, observation_padding
    observation_padding = 'x' * 57344 if padded else ''
    observation_revision += 1
    observation_changed.set()
    observation_changed = asyncio.Event()
    return {'revision': observation_revision}
@app.get('/services/events/observations/state/events')
@app.get('/services/events/observations/probe/events')
async def observations(request: Request):
    global observation_count
    mode = request.query_params.get('mode')
    if mode == 'unavailable':
        return Response('observation temporarily unavailable', status_code=503, headers={
            'Retry-After': '1', 'X-Local-Token': 'must-not-leak', 'Set-Cookie': 'must-not-leak'})
    revision, changed = observation_revision, observation_changed
    def frame(event, revision):
        data = {'instance_id': identity['instance_id'], 'revision': revision,
                'actor': request.headers.get('X-BoxTeam-Observation-Actor')}
        if observation_padding:
            data['padding'] = observation_padding
        return (json.dumps({'type': 'event', 'event': event, 'data': data}) + '\\n').encode()
    async def data():
        global observation_count
        pending = changed
        observation_count += 1
        try:
            if mode == 'oversize':
                yield b'{"type":"event","event":"snapshot","data":"' + b'x' * 32768
                await asyncio.sleep(0.05)
                yield b'x' * 32768
                return
            if mode == 'hold':
                await pending.wait()
            yield frame('snapshot', revision)
            while True:
                await pending.wait()
                current, pending = observation_revision, observation_changed
                yield frame('changed', current)
        finally:
            observation_count -= 1
    return StreamingResponse(stream_events_with_heartbeat(data(),
        heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True),
        media_type='application/x-ndjson')
async def shutdown(): server.should_exit = True
app.include_router(plugin_command_router({}, shutdown=shutdown))
@app.get('/services/events/stream')
async def events(request: Request):
    async def data():
        yield ('data: '+json.dumps({'instance_id':identity['instance_id'],
            'request_id':request.headers.get('X-Request-ID')})+'\\n\\n').encode()
        await asyncio.Event().wait()
    return StreamingResponse(data(), media_type='text/event-stream')
@app.post('/services/events/compressed')
async def compressed(request: Request):
    body = await request.body()
    if request.headers.get('content-encoding') == 'gzip': body = gzip.decompress(body)
    return Response(gzip.compress(body), media_type='application/octet-stream', headers={
        'content-encoding':'gzip', 'X-Local-Token':request.headers.get('X-Local-Token',''),
        'X-BoxTeam-Federation-Token':'must-not-leak', 'X-BoxTeam-Target-Gateway-Id':'must-not-leak',
        'Set-Cookie':'must-not-leak'})
@app.websocket('/services/socket/echo')
async def socket(websocket: WebSocket):
    if websocket.headers.get('X-Local-Token') != os.environ['BOXTEAM_RUNTIME_CONTROL_TOKEN']:
        await websocket.close(code=1008); return
    await websocket.accept()
    await websocket.send_json({'instance_id':identity['instance_id'],
        'request_id':websocket.headers.get('X-Request-ID'),
        'query':websocket.url.query})
    while True:
        message=await websocket.receive()
        if message['type']=='websocket.disconnect': return
        if message.get('text') == '__slow_receiver__':
            await websocket.send_text('__paused__')
            await asyncio.sleep(0.6)
            await websocket.send_text('__resumed__')
        elif message.get('text') == '__stream_forever__':
            stream_state['active'] = True
            async def produce():
                payload = b'bounded-cancel-stream:' + b'x' * (256 * 1024 - 22)
                while True:
                    await websocket.send_bytes(payload)
                    stream_state['sent'] += 1
            producer = asyncio.create_task(produce())
            try:
                disconnected = await websocket.receive()
                assert disconnected['type'] == 'websocket.disconnect'
            finally:
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)
                stream_state['active'] = False
                stream_state['cancelled'] += 1
            return
        elif message.get('text') is not None: await websocket.send_text(message['text'])
        else: await websocket.send_bytes(message['bytes'])
server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=int(os.environ['BOXTEAM_PLUGIN_PORT']),
    log_config=None,timeout_graceful_shutdown=1))
server.run()
'''


def install_stream_plugin(client: httpx.Client, context: TestRunContext) -> PluginSlotStatusDTO:
    gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    manifest = {"manifest_version": 1, "package_id": "stream.probe", "version": "1.0.0",
        "target": native_plugin_target("python"),
        "name": "流协议探针", "extension_contract_version": 1, "plugins": [{
            "id": "streams", "name": "服务流", "instance_scope": "gateway", "runtime": "python",
            "entrypoint": ["server.py"], "management_protocol_version": 1,
            "requires": [{"extension_point": "services", "version": 1}],
            "contributes": {"services": [
                {"service_id": "events", "service_type": "terminal", "protocol": "http",
                    "observations": [{"id": "state"}, {"id": "probe", "query": ["mode"]}]},
                {"service_id": "socket", "service_type": "terminal", "protocol": "websocket"}]}}]}
    archive_path: Path = context.artifacts_dir / "stream-probe.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps(manifest))
        archive.writestr("server.py", STREAM_PLUGIN_SOURCE)
    install_plugin(
        lambda path, payload: client.post(path, json=payload),
        gateway_id=gateway_id,
        path=str(archive_path),
        expected_digest=hashlib.sha256(archive_path.read_bytes()).hexdigest(),
    )
    source_path = "/api/gateway/config/sources/gateway_mutable_override"
    source = client.get(source_path).raise_for_status().json()["data"]
    document = commentjson.loads(source["jsonc"])
    document.setdefault("settings", {}).setdefault("gateway", {}).setdefault("plugins", {})["runtime"] = {"entries": [{"package_id": "stream.probe",
        "plugin_id": "streams", "package_version": "1.0.0", "enabled": True}]}
    client.put(source_path, json={"gateway_id": gateway_id, "source_key": "gateway_mutable_override",
        "jsonc": json.dumps(document), "base_file_digest": source["file_digest"],
        "base_layer_revision": source["layer_revision"], "base_layer_digest": source["layer_digest"],
        "expected_active_revision": source["active_revision"], "expected_active_digest": source["active_digest"],
        "idempotency_key": "enable-stream-probe"}).raise_for_status()
    slot = PluginSlotStatusDTO.model_validate(client.post("/api/gateway/service-plugins/status",
        json={"gateway_id": gateway_id}).raise_for_status().json()["data"]["plugins"][0])
    assert slot.state == "ready" and slot.instance is not None, slot
    return slot
