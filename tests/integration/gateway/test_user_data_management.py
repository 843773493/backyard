"""两台未注册工作区的独立 Gateway，经真实 HTTP 和本机配对装具管理用户文件。"""

import asyncio
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest

from app.core.path_utils import get_gateway_root
from app.gateway.registry import GatewayWorkspaceRegistry
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    InstructionEvent,
)
from tests.harness.python.run_context import TestRunContext
from tests.integration.gateway.test_memory_observation import _next
from tests.integration.gateway.test_user_data_import import (
    MEMORY,
    PREFIX,
    _select,
    _skill,
)
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.target_gateway_network import create_gateway_app


def create_unregistered_gateway():
    # 正常冷启动强制登记默认工作区。只在本装具组装空的原 registry，其余生命周期和 owner 不变。
    gateway = create_gateway_app()
    release = asyncio.Event()

    async def empty_registry(config, *, state_store, **kwargs):
        return GatewayWorkspaceRegistry(storage_path=get_gateway_root() / "workspaces.json", state_store=state_store)

    async def run(scope, receive, send):
        if scope["type"] == "lifespan":
            with patch("app.gateway.lifespan.create_registry", empty_registry):
                await gateway(scope, receive, send)
            return
        identity = dict(scope["headers"]).get(b"x-request-id")
        if identity == b"release-file-receipt":
            release.set()

        async def forward(message):
            if identity == b"delay-file-receipt" and scope["method"] == "POST" and scope["path"] == "/api/gateway/user-data/owned-files" and message["type"] == "http.response.start":
                await asyncio.wait_for(release.wait(), timeout=12)
            await send(message)

        await gateway(scope, receive, forward)

    return run


@pytest.fixture
def gateways_without_workspaces(request):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    runtime = context.runtime_root_for_node(request.node.nodeid)
    ports = integration_ports_for_file(context.test_file)
    with ExitStack() as resources:
        clients = {}
        for name in ("b", "a"):
            root = runtime / name / "empty"
            root.mkdir(parents=True)
            port = ports.port(name)
            evidence = context.artifacts_dir / name
            gateway = start_gateway_process(
                workspace_root=root, default_backend_url=None, port=port, bootstrap_workspace=False,
                backyard_home=runtime / name / "home", artifacts_dir=evidence,
                asgi_app=__name__ + ":create_unregistered_gateway",
                extra_env={"BACKYARD_TEST_TARGET_HTTP_LOG": str(evidence / "http.jsonl"),
                           "BACKYARD_TEST_TARGET_LOOPBACK_SSH": "1"},
            )
            resources.callback(close_gateway_process, gateway)
            clients[name] = resources.enter_context(httpx.Client(
                base_url=f"http://127.0.0.1:{port}", headers=LOCAL_TOKEN_HEADERS, trust_env=False, timeout=25,
            ))
            assert clients[name].get("/api/gateway/workspaces").raise_for_status().json()["data"]["items"] == []
        key = runtime / "test-key"
        shutil.copyfile(Path.cwd() / "asset/gateway_ssh/backyard_gateway_e2e_ed25519", key)
        key.chmod(0o600)
        clients["a"].post("/api/gateway/remote-gateways", json={
            "name": "无工作区的持有端", "host": "127.0.0.1", "port": 22, "username": "user-data-files",
            "private_key_path": str(key), "remote_gateway_port": ports.port("b"),
        }).raise_for_status()
        paired = clients["a"].get("/api/gateway/management/gateways").raise_for_status().json()["data"]
        target = clients["b"].get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
        peer, = [item for item in paired["items"] if item["gateway_id"] == target]
        selection = {"gateway_id": target, "connection_id": peer["gateway_connection_id"]}
        _select(clients["a"], {"shared_source": selection})
        yield clients["a"], clients["b"], selection, runtime


def test_file_save_publishes_to_another_consumer_without_starting_workspace(gateways_without_workspaces):
    client, peer, selection, runtime = gateways_without_workspaces
    target = selection["gateway_id"]
    headers = {"X-Backyard-Target-Gateway-Id": target}
    native = runtime / "b/home"
    skill = _skill(native, "demo", "原始内容")
    peer.post(MEMORY + "/writes/" + uuid4().hex, headers=headers, json={
        "action": "create", "audience": "home", "text": "个人记忆",
    }).raise_for_status()

    def files(kind):
        data = client.get(PREFIX + "/files", params={"kind": kind}).raise_for_status().json()["data"]
        assert data["target_gateway_id"] == target
        return data["files"]

    def save(kind, file, text, request_id=None):
        assert file["writable"]
        result = client.post(PREFIX + "/files", headers={"X-Request-ID": request_id or str(uuid4())}, json={
            "operation_id": uuid4().hex, "kind": kind, "name": file["name"], "revision": file["revision"], "text": text,
        }).raise_for_status().json()["data"]
        assert result["state"] == "committed"

    memory, = files("memory")
    assert memory["text"] == "个人记忆" and not memory["writable"]
    demo, = [file for file in files("skills") if file["name"] == "demo"]
    save("skills", demo, demo["text"].replace("原始内容", "新版内容"))
    assert "新版内容" in skill.read_text(encoding="utf-8")
    with peer.stream("GET", InstructionEvent.path, headers=headers) as stream:
        lines = stream.raise_for_status().iter_lines()
        assert _next(lines, "snapshot", InstructionEvent).view.content is None
        instruction, = files("instructions")
        assert instruction["text"] is None
        save("instructions", instruction, "远端管理后可见")
        update = _next(lines, "snapshot", InstructionEvent)
        assert update.target.gateway_id == target and update.view.content == "远端管理后可见"
        # 以 B 的真实观察确认落盘，暂扣其 HTTP 回执，A 切回本机后才放行。
        current, = files("instructions")
        with ThreadPoolExecutor(max_workers=1) as pool:
            delayed = pool.submit(save, "instructions", current, "原目标收到迟到回执", "delay-file-receipt")
            try:
                assert _next(lines, "snapshot", InstructionEvent).view.content == "原目标收到迟到回执"
                assert not delayed.done()
                _select(client, {})
            finally:
                peer.get("/api/gateway/health", headers={"X-Request-ID": "release-file-receipt"}).raise_for_status()
            delayed.result(timeout=15)
    assert not (runtime / "a/home/AGENTS.md").exists()
    assert (native / "AGENTS.md").read_text(encoding="utf-8") == "原目标收到迟到回执"
    for endpoint in (client, peer):
        assert endpoint.get("/api/gateway/workspaces").raise_for_status().json()["data"]["items"] == []
    for name in ("a", "b"):
        assert not (runtime / name / "empty/.bkyd").exists()
