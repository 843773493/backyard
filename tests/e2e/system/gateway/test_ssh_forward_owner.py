"""用真实 Gateway 和 OpenSSH 核实强杀、换代和端口归属。"""

from __future__ import annotations

import asyncio
import json
import os
import select
import socket
import sys
import time
from pathlib import Path

import commentjson
import httpx
import psutil
import pytest
from backyard_plugin_sdk.logging_contract import load_runtime_log_contract

from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.runtime.process_logs import ProcessLogStore
from tests.harness.python.run_context import TestRunContext
from tests.support.communication.federation import open_communication_triad
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.ports import e2e_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import ensure_local_port_available


@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux pidfd 核实原 SSH 实例退出")
@pytest.mark.asyncio
async def test_gateway_owner_kill_releases_ssh_forward_and_restores_rule(request: pytest.FixtureRequest) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = e2e_ports_for_file(Path(request.node.path))
    listen, disabled_port = ports.port("forward"), ports.port("disabled-forward")
    async with open_communication_triad(
        context, prepare_communication_workspace, same_backend_routes=True, ports=ports,
    ) as nodes:
        entry, target = nodes["a"], nodes["b"]
        assert entry.gateway is not None and entry.gateway_home is not None and target.gateway is not None
        rules_path = "/api/gateway/port-forwards"
        live_url = f"http://127.0.0.1:{listen}/api/gateway/health"
        original = entry.gateway

        async def create_rule(port: int, *, enabled: bool) -> tuple[dict, str]:
            response = (await entry.client.post(rules_path, json={
                "listener": {"host_id": "local", "port": port},
                "destination": {"host_id": "rgw_c3_b", "port": target.gateway.port},
                "enabled": enabled,
            })).raise_for_status().json()
            rule = next(item for item in response["data"]["items"] if item["listener"]["port"] == port)
            return rule, response["request_id"]

        async def assert_forwarded() -> str:
            async with httpx.AsyncClient(headers=LOCAL_TOKEN_HEADERS, trust_env=False, timeout=5) as client:
                response = (await client.get(live_url)).raise_for_status().json()
            assert response["data"]["gateway_id"] == target.gateway_id
            return response["request_id"]

        rule, create_request = await create_rule(listen, enabled=True)
        disabled, _ = await create_rule(disabled_port, enabled=False)
        assert rule["status"] == "active" and disabled["status"] == "stopped"
        first_read = await assert_forwarded()
        forward_id = rule["forward_id"]
        store = ProcessLogStore(load_runtime_log_contract().root_for(entry.gateway_home))
        log = store.path_for("ssh-port-forward", f"{forward_id}-listen")
        record = log.with_name(log.name + ".owner.json")
        previous = json.loads(record.read_text())
        assert previous["phase"] == "stream"
        (ssh,) = [child for child in psutil.Process(original.process.pid).children(recursive=True)
                  if child.name() == "ssh" and f"127.0.0.1:{listen}:127.0.0.1:{target.gateway.port}" in child.cmdline()]
        exit_fd = os.pidfd_open(ssh.pid)
        target_process = target.gateway.process
        killed_at = time.monotonic()
        try:
            # 只杀 Gateway 本身，测试装具不替产品终止 SSH 子进程。
            original.process.kill()
            await asyncio.to_thread(original.process.wait, 5)
            readable, _, _ = await asyncio.to_thread(select.select, [exit_fd], [], [], 5)
            assert readable == [exit_fd]
        finally:
            os.close(exit_fd)
            if original.process.returncode == -9:
                await asyncio.to_thread(close_gateway_process, original, force=True)
        ensure_local_port_available(listen, service_name="已退出的 SSH 监听")
        rebound_ms = (time.monotonic() - killed_at) * 1000
        assert target_process.poll() is None

        tunnel_ports = ports.port_range("ssh-tunnels-a", count=10)
        async def start_generation(port: int, label: str, **environment: str):
            return await asyncio.to_thread(
                start_gateway_process, workspace_root=entry.workspace, port=port,
                default_backend_url=f"http://127.0.0.1:{entry.backend.port}",
                backyard_home=entry.gateway_home, artifacts_dir=context.artifacts_dir / label,
                ssh_tunnel_port_range=(tunnel_ports[0], tunnel_ports[-1]),
                extra_env={"BACKYARD_GATEWAY_SSH_KNOWN_HOSTS_FILE": str(context.artifacts_dir / "c3-ssh/known_hosts"),
                           **environment},
            )

        restarted = await start_generation(original.port, "restarted-gateway")
        candidate = None
        try:
            response = (await entry.client.get(rules_path)).raise_for_status().json()
            states = {item["forward_id"]: item["status"] for item in response["data"]["items"]}
            assert states == {forward_id: "active", disabled["forward_id"]: "stopped"}
            restored = json.loads(record.read_text())
            assert restored["owner_id"] != previous["owner_id"]
            second_read = await assert_forwarded()

            config_path = entry.gateway_home / "config/gateway.jsonc"
            config = commentjson.loads(config_path.read_text(encoding="utf-8"))
            runtime = config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("runtime", {})
            runtime.setdefault("gateway", {}).setdefault("process", {}).setdefault("health", {})["poll_interval_seconds"] = 0.75
            config_path.write_text(json.dumps(config), encoding="utf-8")
            async with asyncio.timeout(30):
                while True:
                    status = (await entry.client.get("/api/gateway/config/reload-status")).raise_for_status().json()["data"]
                    if status["state"] == "pending_restart" and status["candidate_ref"]:
                        break
                    await asyncio.sleep(0.1)
            state = GatewayStateStore(path=entry.gateway_home / "state/gateway/gateway.sqlite", allow_shared_processes=True)
            try:
                intent = state.get_gateway_restart_intent(candidate_ref=status["candidate_ref"])
            finally:
                state.close()
            assert intent is not None
            candidate_port = ports.port("handoff-candidate")
            environment = {
                "BACKYARD_CONFIG_CANDIDATE_REF": intent.candidate_ref,
                "BACKYARD_CONFIG_GENERATION": intent.target_generation,
                "BACKYARD_CONFIG_FENCING_TOKEN": intent.fencing_token,
            }
            with pytest.raises(RuntimeError, match="测试进程提前退出"):
                await start_generation(candidate_port, "failed-candidate", **{
                    **environment, "BACKYARD_CONFIG_GENERATION": f"stale-{intent.target_generation}",
                })
            assert restored == json.loads(record.read_text())
            await assert_forwarded()

            candidate = await start_generation(candidate_port, "handoff-candidate", **environment)
            assert restored == json.loads(record.read_text())
            await assert_forwarded()
            # 候选健康后，旧连接仍可能有已受理的规则修改。候选必须读最终版本。
            (await entry.client.delete(f"{rules_path}/{disabled['forward_id']}")).raise_for_status()
            updated_disabled, _ = await create_rule(disabled_port, enabled=False)
            await asyncio.to_thread(close_gateway_process, restarted)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{candidate_port}",
                                         headers=LOCAL_TOKEN_HEADERS, trust_env=False, timeout=15) as next_client:
                handoff = (await next_client.get(rules_path)).raise_for_status().json()
                assert {item["forward_id"]: item["status"] for item in handoff["data"]["items"]} == {
                    forward_id: "active", updated_disabled["forward_id"]: "stopped",
                }
            handoff_read = await assert_forwarded()
            new_writer = json.loads(record.read_text())
            assert new_writer["owner_id"] != restored["owner_id"]
        finally:
            if candidate is not None:
                await asyncio.to_thread(close_gateway_process, candidate)
            await asyncio.to_thread(close_gateway_process, restarted)
        ensure_local_port_available(listen, service_name="正常关闭的 SSH 监听")
        assert not record.exists()

        with socket.create_server(("127.0.0.1", listen)) as unrelated_listener:
            occupied = await start_generation(original.port, "occupied-port-gateway")
            try:
                snapshot = (await entry.client.get(rules_path)).raise_for_status().json()
                rules = {item["forward_id"]: item for item in snapshot["data"]["items"]}
                assert rules[forward_id]["status"] == "error"
                assert "监听端口已被占用" in rules[forward_id]["error"]
                assert rules[updated_disabled["forward_id"]]["status"] == "stopped"
                with socket.create_connection(("127.0.0.1", listen), timeout=3), unrelated_listener.accept()[0]:
                    pass
            finally:
                await asyncio.to_thread(close_gateway_process, occupied)
        (context.artifacts_dir / "ssh-owner-recovery.json").write_text(json.dumps({
            "gateway_pid": original.process.pid, "ssh_pid": ssh.pid, "new_gateway_pid": restarted.process.pid,
            "unrelated_gateway_pid": target_process.pid, "port": listen, "rebound_ms": rebound_ms,
            "rule_id": forward_id, "old_log_owner": previous["owner_id"], "new_log_owner": restored["owner_id"],
            "handoff_gateway_pid": candidate.process.pid, "handoff_log_owner": new_writer["owner_id"],
            "request_ids": [create_request, first_read, response["request_id"], second_read,
                            handoff["request_id"], handoff_read, snapshot["request_id"]],
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
