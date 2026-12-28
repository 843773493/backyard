"""从真实管理目录和工作区代理验证 SSH、RPC、目标停机及入口冷启动恢复。"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from pathlib import Path

import psutil
import pytest

from app.gateway.credentials import FederationCredentialStore
from tests.harness.python.run_context import TestRunContext
from tests.support.communication.federation import open_communication_triad
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.ports import e2e_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process


def create_peer_app():
    from starlette.responses import JSONResponse

    from app.gateway.main import app

    # 仅测试进程可以单独中断真实 RPC。统计入站握手，不替代鉴权或业务响应。
    handshakes = 0
    discovery_count = 0
    discovery = asyncio.Event()
    discovery.set()

    async def observe(scope, receive, send):
        nonlocal handshakes, discovery_count
        if scope["type"] == "http":
            path = scope["path"]
            if path == "/api/gateway/federation/manifest":
                discovery_count += 1
                await discovery.wait()
            if path in {"/__test/pause", "/__test/count", "/__test/resume"}:
                if path == "/__test/pause":
                    discovery.clear()
                elif path == "/__test/resume":
                    discovery.set()
                await JSONResponse(discovery_count)(scope, receive, send)
                return
        if scope["type"] == "websocket" and scope["path"] == "/api/gateway/federation/channel":
            handshakes += 1
        if scope["type"] == "http" and scope["path"] in {"/__test/close-rpc", "/__test/handshakes"}:
            if scope["path"] == "/__test/close-rpc":
                await app.state.federation_rpc_service.close_channels()
            await JSONResponse(handshakes)(scope, receive, send)
            return
        await app(scope, receive, send)

    return observe


@pytest.mark.skipif(sys.platform != "linux", reason="使用 Linux 的 OpenSSH、进程信号和 PID 退出核验")
@pytest.mark.asyncio
async def test_connection_recovery(request: pytest.FixtureRequest) -> None:
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = e2e_ports_for_file(run.test_file)
    evidence = []
    async with open_communication_triad(
        run, prepare_communication_workspace, ports=ports, alternate_target="b",
        gateway_asgi_apps={key: "tests.e2e.system.gateway.test_connection_recovery:create_peer_app" for key in ("b", "c")},
    ) as nodes:
        a, b, c = (nodes[key] for key in "abc")
        assert a.gateway and b.gateway and c.gateway
        first, second, other = "rgw_c3_b", "rgw_c3_alternate_b", "rgw_c3_c"
        store = FederationCredentialStore(storage_path=a.gateway_root / "credentials/federation.json")
        original = store.get(first)

        async def directory():
            response = (await a.client.get("/api/gateway/management/gateways")).raise_for_status()
            snapshot = response.json()["data"]
            return {item["gateway_connection_id"]: item for item in snapshot["items"]}

        async def ready(*keys: str):
            async with asyncio.timeout(65):
                while True:
                    items = await directory()
                    if all(items[key]["status"] == "connected" for key in keys):
                        return items
                    await asyncio.sleep(0.1)

        async def read(node, key=None):
            response = await a.client.get("/api/v1/workspace", headers={
                "X-Backyard-Target-Gateway-Id": node.gateway_id, "X-Backyard-Workspace-Id": node.workspace_id,
                **({"X-Backyard-Gateway-Connection-Id": key} if key else {}),
            })
            assert response.status_code == 200, response.text
            assert response.json()["data"]["workspace_id"] == node.workspace_id
            evidence.append({"target": key or "local", "request_id": response.headers["X-Request-ID"]})

        def tunnels():
            return {p.pid: p for p in psutil.Process(a.gateway.process.pid).children(recursive=True)
                    if p.name() == "ssh" and any(arg.endswith(f":127.0.0.1:{b.gateway.port}") for arg in p.cmdline())}

        initial = await ready(first, second, other)
        processes = tunnels()
        assert len(processes) == 2
        count = (await b.client.get("/__test/handshakes")).raise_for_status().json()
        await b.client.post("/__test/close-rpc")
        async with asyncio.timeout(30):
            while (await b.client.get("/__test/handshakes")).raise_for_status().json() < count + 2:
                await asyncio.sleep(0.1)
        await ready(first, second)
        assert (await b.client.get("/__test/handshakes")).json() == count + 2
        assert tunnels().keys() == processes.keys()
        await read(b, first)

        failed, survivor = processes.values()
        failed.kill()
        async with asyncio.timeout(30):
            while failed.is_running() or len(tunnels()) != 2:
                await asyncio.sleep(0.1)
        restored = await ready(first, second)
        changed, = [key for key in (first, second) if initial[key]["generation"] != restored[key]["generation"]]
        assert survivor.pid in tunnels()
        assert (await b.client.get("/__test/handshakes")).json() == count + 3
        await read(b, second if changed == first else first)
        await read(b, changed)
        evidence.append({"ssh_before": sorted(processes), "ssh_after": sorted(tunnels()),
                         "changed": changed, "handshakes": count + 3})

        await asyncio.to_thread(close_gateway_process, b.gateway)
        try:
            await read(a)
            await read(c, other)
            restarted = await asyncio.to_thread(
                start_gateway_process, workspace_root=b.workspace, port=b.gateway.port, backyard_home=b.gateway_home,
                default_backend_url=f"http://127.0.0.1:{b.backend.port}", artifacts_dir=run.artifacts_dir / "b-restarted",
            )
            try:
                await ready(first, second)
                await read(b, first)
                await asyncio.to_thread(close_gateway_process, a.gateway)
                tunnel_ports = ports.port_range("ssh-tunnels-a", count=10)
                os.kill(restarted.process.pid, signal.SIGSTOP)
                cold = None
                try:
                    cold = await asyncio.to_thread(
                        start_gateway_process, workspace_root=a.workspace, port=a.gateway.port, backyard_home=a.gateway_home,
                        default_backend_url=f"http://127.0.0.1:{a.backend.port}", artifacts_dir=run.artifacts_dir / "a-cold",
                        ssh_tunnel_port_range=(tunnel_ports[0], tunnel_ports[-1]),
                        extra_env={"BACKYARD_GATEWAY_SSH_KNOWN_HOSTS_FILE": str(run.artifacts_dir / "c3-ssh/known_hosts")},
                    )
                    blocked = await ready(other)
                    assert blocked[first]["status"] in ("connecting", "reconnecting", "offline")
                    await read(a)
                    await read(c, other)
                    evidence.append({"cold_blocked": blocked[first]["status"], "healthy": blocked[other]["status"]})
                    # B 仍暂停时，C 两个重连入口应合并一个物理核实，响应保留各自请求身份。
                    baseline = (await c.client.post("/__test/pause")).raise_for_status().json()
                    async with asyncio.TaskGroup() as group:
                        by_connection = group.create_task(a.client.post(
                            f"/api/gateway/remote-gateways/{other}/reconnect",
                            headers={"X-Request-ID": "req_connection"},
                        ))
                        by_workspace = group.create_task(a.client.post(
                            f"/api/gateway/workspaces/{c.workspace_id}/reconnect", headers={
                                "X-Backyard-Target-Gateway-Id": c.gateway_id,
                                "X-Backyard-Gateway-Connection-Id": other, "X-Request-ID": "req_workspace",
                            },
                        ))
                        try:
                            async with asyncio.timeout(5):
                                while (await c.client.get("/__test/count")).raise_for_status().json() == baseline:
                                    await asyncio.sleep(0.05)
                            await read(a)
                        finally:
                            await c.client.post("/__test/resume")
                    for task, identity in ((by_connection, "req_connection"), (by_workspace, "req_workspace")):
                        result = task.result().raise_for_status()
                        assert result.headers["X-Request-ID"] == result.json()["request_id"] == identity
                        assert "directory_cursor" in result.json()["data"]
                        evidence.append({"manual": identity})
                    assert (await c.client.get("/__test/count")).json() == baseline + 1
                except BaseException:
                    if cold is not None:
                        await asyncio.to_thread(close_gateway_process, cold)
                    raise
                finally:
                    if restarted.process.poll() is None:
                        os.kill(restarted.process.pid, signal.SIGCONT)
                try:
                    await ready(first, second, other)
                    await read(b, second)
                    assert store.get(first) == original
                    # 对端已签发而入口没收到回执。原令牌尚未过期，恢复应取回同一份签发。
                    baseline = (await c.client.get("/__test/count")).raise_for_status().json()
                    peer_store = FederationCredentialStore(storage_path=c.gateway_root / "credentials/federation.json")
                    peer_key = f"{other}:{a.gateway_id}"
                    assert peer_store.get(peer_key).token == store.get(other).token
                    rotated = peer_store.issue(connection_id=peer_key, peer_gateway_id=a.gateway_id,
                                               issued_via_ssh_pairing=True)
                    reconnect = f"/api/gateway/remote-gateways/{other}/reconnect"
                    result = await a.client.post(reconnect, timeout=55)
                    assert result.status_code == 200, result.text
                    assert store.get(other).token == rotated.token == peer_store.get(peer_key).token
                    assert (await c.client.get("/__test/count")).json() == baseline + 2
                    assert store.get(first) == original
                    await ready(first, second, other)
                    await read(c, other)
                    evidence.append({"recovered_unexpired_credential": result.headers["X-Request-ID"]})
                finally:
                    await asyncio.to_thread(close_gateway_process, cold)
            finally:
                await asyncio.to_thread(close_gateway_process, restarted)
        finally:
            (run.artifacts_dir / "recovery.json").write_text(json.dumps(evidence, indent=2))
