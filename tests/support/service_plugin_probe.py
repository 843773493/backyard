"""真实 Gateway 插件探针、安装测试 HTTP 来源与进程装具。"""


from __future__ import annotations

import hashlib
import io
import json
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import commentjson
import httpx
import pytest
from websockets.sync.client import ClientConnection

from tests.harness.python.run_context import TestRunContext
from tests.support.http_server import running_http_server
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workspaces import (
    clear_test_provider_api_keys,
    install_test_workspace_config,
)

PYTHON_PLUGIN = '''
import asyncio, json, os, sys
import local_module
sys.path.insert(0, os.environ['BACKYARD_PROJECT_ROOT'])
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn
from backyard_plugin_sdk.logging import configure_application_logging
from app.core.trace_middleware import TraceMiddleware
from backyard_plugin_sdk.commands import plugin_command_router
configure_application_logging(service='lifecycle-probe')
identity = json.loads(os.environ['BACKYARD_PLUGIN_INSTANCE'])
assert all(set(service) == {'service_id', 'service_type', 'protocol'} for service in identity['services'])
mode = sys.argv[1] if len(sys.argv) > 1 else ''
async def shutdown(): server.should_exit = True
app = FastAPI()
app.add_middleware(TraceMiddleware)
@app.middleware('http')
async def controlled_fault(request, call_next):
    if request.headers.get('X-Local-Token') != os.environ['BACKYARD_RUNTIME_CONTROL_TOKEN']:
        return JSONResponse({'detail': 'invalid token'}, status_code=403)
    if request.url.path == '/internal/plugin/status' and mode in ('bad-ready', 'bad-capabilities'):
        return JSONResponse({**identity, 'status': 'ready', 'process_id': os.getpid(),
            'plugin_id': 'wrong-plugin' if mode == 'bad-ready' else identity['plugin_id'],
            'capabilities': ['status', 'shutdown'], 'log_sink': json.loads(os.environ['BACKYARD_RUNTIME_LOG_SINK'])})
    if request.url.path == '/internal/plugin/shutdown' and mode == 'bad-shutdown':
        return JSONResponse({'accepted': True, 'process_id': os.getpid(), 'instance_id': 'wrong-instance'})
    return await call_next(request)
app.include_router(plugin_command_router({}, shutdown=shutdown))
@app.get('/services/echo/{resource:path}')
async def echo(request: Request, resource: str):
    if resource == 'failure': return JSONResponse({'detail': 'probe failure'}, status_code=500)
    return {'pid': os.getpid(), 'instance_id': identity['instance_id'],
            'version': identity['package_version'], 'cwd': os.getcwd(),
            'request_id': request.headers.get('X-Request-ID')}
@app.post('/services/echo/crash')
async def crash(): os._exit(17)
server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=int(os.environ['BACKYARD_PLUGIN_PORT']), log_config=None))
asyncio.run(server.serve())
'''

NODE_PLUGIN = '''
import http from 'node:http';
const { createPluginRuntimeManagement } = await import('@backyard/plugin-sdk/runtime');
const { createRuntimeLogger } = await import('@backyard/plugin-sdk/logging');
const logger = createRuntimeLogger('lifecycle-probe');
const readJson = async request => { let body=''; for await(const chunk of request) body+=chunk; return body ? JSON.parse(body) : {}; };
const management = createPluginRuntimeManagement({ service:'lifecycle-probe', logger, readJson,
  shutdown: () => new Promise((resolve,reject) => server.close(error => error ? reject(error) : resolve())) });
const identity = management.identity;
if (identity.services.some(service => Object.keys(service).sort().join(',') !== 'protocol,service_id,service_type')) {
  throw new Error('运行服务描述不得包含展示声明');
}
const server = http.createServer(async(req,res) => {
  try {
    if(await management.handleRequest(req,res,new URL(req.url,'http://localhost').pathname)) return;
    if(req.headers['x-local-token']!==management.token){res.writeHead(403);res.end();return;}
    res.writeHead(200,{'Content-Type':'application/json'});
    res.end(JSON.stringify({pid:process.pid,instance_id:identity.instance_id,
      version:identity.package_version,request_id:req.headers['x-request-id']}));
  } catch(error) { logger.error('probe request failed',error); res.writeHead(error.statusCode ?? 500);res.end('{}'); }
});
server.listen(management.port,'127.0.0.1');
'''


@pytest.fixture
def plugin_gateway(request: pytest.FixtureRequest, integration_workspace_root_path: str, unused_tcp_port: int
) -> Iterator[tuple[httpx.Client, TestRunContext]]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace = Path(integration_workspace_root_path)
    config_path = install_test_workspace_config(workspace_root=workspace,
        config_path=Path("configs/tests/workspace/default.jsonc"), schema_path=Path("configs/workspace_schema.jsonc"))
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    clear_test_provider_api_keys(config)
    config_path.write_text(json.dumps(config), encoding="utf-8")
    home = context.backyard_home_for_node(request.node.nodeid)
    gateway = start_gateway_process(workspace_root=workspace, default_backend_url=None,
        port=unused_tcp_port,
        backyard_home=home, artifacts_dir=context.artifacts_dir)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
            timeout=30, trust_env=False) as client:
            yield client, context
    finally:
        close_gateway_process(gateway)


@pytest.fixture
def plugin_source(request: pytest.FixtureRequest) -> Iterator[dict]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    manifest = {"manifest_version": 1, "package_id": "source.proof", "version": "1.0.0",
        "name": "自有来源安装探针", "extension_contract_version": 1,
        "plugins": [{"id": "declaration", "name": "声明探针", "instance_scope": "gateway",
            "requires": [{"extension_point": "configuration", "version": 1}],
            "contributes": {"configuration": {"type": "object", "properties": {}}}}]}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("plugin.jsonc", json.dumps(manifest))
    content = archive.getvalue()
    state = {"calls": [], "download_started": threading.Event(), "release_download": threading.Event(),
        "content": content, "manifest": manifest, "protocol_version": 1}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            state["calls"].append({"path": parsed.path, "query": parse_qs(parsed.query)})
            if parsed.path == "/catalog":
                body = json.dumps({"protocol_version": state["protocol_version"], "source_id": "proof",
                    "catalog_revision": "catalog-v1", "items": [*state.get("extra_artifacts", []), state["artifact"]],
                    "next_cursor": None}).encode()
            elif parsed.path == "/plugin.zip":
                state["download_started"].set()
                assert state["release_download"].wait(state.get("download_wait_seconds", 20)), "测试未释放下载响应"
                body = state["content"]
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if parsed.path == "/catalog" else "application/zip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base_url = f"http://127.0.0.1:{server.server_port}"
    state["base_url"] = base_url
    state["artifact"] = {"package_id": manifest["package_id"], "package_version": manifest["version"],
        "target": None, "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
        "url": base_url + "/plugin.zip", "filename": "plugin.zip"}
    (context.artifacts_dir / "source-plugin.zip").write_bytes(content)
    with running_http_server(server):
        try:
            yield state
        finally:
            state["release_download"].set()


def probe_dependency_wheel() -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("plugin_dependency/__init__.py", "VALUE = 'locked-dependency-ready'\n")
        archive.writestr("plugin_dependency-1.0.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: plugin-dependency\nVersion: 1.0.0\n\n")
        archive.writestr("plugin_dependency-1.0.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr("plugin_dependency-1.0.0.dist-info/RECORD", "")
    return output.getvalue()


def probe_python_lock(dependency_version: str = "1.0.0") -> str:
    lines = [
        "version = 1",
        "revision = 3",
        f'requires-python = "=={sys.version_info.major}.{sys.version_info.minor}.*"',
        "",
        "[[package]]",
        'name = "plugin-dependency"',
        f'version = "{dependency_version}"',
        'source = { registry = "https://example.invalid/simple" }',
        "",
        "[[package]]",
        'name = "plugin-dependency-fixture"',
        'version = "1.0.0"',
        'source = { virtual = "." }',
        "",
        "[package.metadata]",
        f'requires-dist = [{{ name = "plugin-dependency", specifier = "=={dependency_version}" }}]',
    ]
    return "\n".join(lines) + "\n"


def wait_for_terminal_plugin(
    client: httpx.Client,
    *,
    gateway_id: str,
    workspace_id: str,
    state: str,
    timeout_seconds: float = 90,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        response = client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id})
        response.raise_for_status()
        payload = response.json()["data"]
        if not isinstance(payload, dict):
            raise TypeError("插件状态缺少 data 对象")
        last = next((item for item in payload.get("plugins", [])
            if item.get("binding", {}).get("plugin_id") == "terminal"
            and item.get("binding", {}).get("workspace_id") == workspace_id), None)
        if last is not None and last.get("state") == state:
            return last
        time.sleep(0.2)
    raise TimeoutError(f"Terminal 插件状态未收敛: expected={state}, last={last}")


def receive_terminal_output(socket, marker: str, *, timeout_seconds: float = 15) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    observed: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        message = json.loads(socket.recv(timeout=max(0.1, deadline - time.monotonic())))
        observed.append(message)
        if message.get("type") == "output" and marker in str(message.get("data", "")):
            return message
    raise TimeoutError(f"Terminal 没有输出命令标记 {marker!r}: {observed}")


def receive_plugin_socket_message(socket: ClientConnection, expected: str, timeout: float = 20) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        message = socket.recv(timeout=max(0.1, deadline - time.monotonic()))
        if isinstance(message, bytes):
            continue
        value = json.loads(message)
        if value.get("type") == expected:
            return value
    raise TimeoutError(f"插件 WebSocket 未收到 {expected}")
