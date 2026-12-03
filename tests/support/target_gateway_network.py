"""双 Gateway 与 Backend 装具；SSH 执行和隧道采用本机替身。"""


from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.workspace_identity import (
    load_or_create_workspace_id,
    workspace_identity_path,
)
from app.gateway import federation, remote_gateway
from app.gateway.federation import RemoteGatewayConnection
from app.gateway.lifespan import lifespan
from app.gateway.proxy_upstream import TARGET_GATEWAY_ID_HEADER
from app.gateway.runtime.workspace import WorkspaceRuntime
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


class HttpObservation(TypedDict):
    method: str
    path: str
    request_id: str | None
    sender_gateway_id: str | None
    target_gateway_id: str | None
    workspace_id: str | None
    status: int
    response_request_id: str | None
    server_port: int | None


class ObservedHttp:
    """仅旁路记录真实 socket 入站头与响应；不改请求、响应或生产路由。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.path = Path(os.environ["BOXTEAM_TEST_TARGET_HTTP_LOG"])

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def observe(message: Message) -> None:
            if scope["type"] == "http" and message["type"] == "http.response.start":
                incoming = Headers(scope=scope)
                outgoing = Headers(raw=message["headers"])
                server = scope.get("server")
                observation: HttpObservation = {
                    "method": scope["method"], "path": scope["path"],
                    "request_id": incoming.get("X-Request-ID"),
                    "sender_gateway_id": incoming.get("X-BoxTeam-Gateway-Id"),
                    "target_gateway_id": incoming.get(TARGET_GATEWAY_ID_HEADER),
                    "workspace_id": incoming.get("X-BoxTeam-Workspace-Id"),
                    "status": message["status"],
                    "response_request_id": outgoing.get("X-Request-ID"),
                    "server_port": server[1] if server is not None else None,
                }
                with self.path.open("a", encoding="utf-8") as output:
                    output.write(json.dumps(observation, ensure_ascii=False) + "\n")
            await send(message)

        await self.app(scope, receive, observe)


def _loopback_pairing_command(*, remote_command: str, **_connection: object) -> list[str]:
    """保留原配对凭据 CLI 与解析，仅把 SSH 的远程执行换成隔离 HOME 本机执行。"""
    words = shlex.split(remote_command)
    connection_id = words[words.index("--connection-id") + 1]
    peer_gateway_id = words[words.index("--peer-gateway-id") + 1]
    set_home_and_exec = (
        "import os, sys\n"
        "os.environ['BOXTEAM_HOME'] = sys.argv[1]\n"
        "os.environ.pop('BOXTEAM_GATEWAY_ROOT', None)\n"
        "os.execv(sys.argv[2], sys.argv[2:])\n"
    )
    return [
        sys.executable, "-c", set_home_and_exec, os.environ["BOXTEAM_TEST_TARGET_REMOTE_HOME"],
        sys.executable, "-m", "app.gateway.federation_pairing",
        "--connection-id", connection_id, "--peer-gateway-id", peer_gateway_id, "--json",
    ]


async def _loopback_gateway_tunnel(
    *, connection: RemoteGatewayConnection, **_options: object,
) -> WorkspaceRuntime:
    return WorkspaceRuntime(service_urls={
        "workspace_api": f"http://127.0.0.1:{connection.remote_gateway_port}",
    })


@asynccontextmanager
async def _loopback_lifespan(application: FastAPI) -> AsyncIterator[dict[str, Callable[[], Awaitable[None]] | None]]:
    with patch.object(federation, "build_ssh_command", _loopback_pairing_command), patch.object(
        remote_gateway, "start_remote_gateway_tunnel", _loopback_gateway_tunnel,
    ):
        async with lifespan(application) as state:
            yield state


def create_gateway_app() -> ASGIApp:
    from app.gateway.main import app

    advertised_version = os.environ.get("BOXTEAM_TEST_TARGET_FEDERATION_PROTOCOL_VERSION")
    if advertised_version is not None:
        from app.gateway.routes import federation as federation_routes

        # 仅改变目标进程正式发现端点声明的版本；响应与 DTO 仍由原生产路由生成。
        federation_routes.FEDERATION_PROTOCOL_VERSION = int(advertised_version)
    if "BOXTEAM_TEST_TARGET_REMOTE_HOME" in os.environ:
        app.router.lifespan_context = _loopback_lifespan
    return ObservedHttp(app)


def create_backend_app() -> ASGIApp:
    from app.main import app

    return ObservedHttp(app)


@dataclass(frozen=True)
class TargetGatewayNetwork:
    context: TestRunContext
    clients: tuple[httpx.Client, httpx.Client]
    workspace_id: str
    gateway_ids: tuple[str, str]
    native_routes: tuple[str, str]
    observation_paths: dict[str, Path]
    workspace_roots: tuple[Path, Path]
    gateway_config_paths: tuple[Path, Path]
    gateway_homes: tuple[Path, Path]
    stop_gateway: Callable[[int], None]
    restart_gateway: Callable[[int, int | None, dict[str, str]], httpx.Client]
    handoff_gateway: Callable[[dict[str, str]], httpx.Client]
    finish_gateway_handoff: Callable[[], None]
    gateway_history: list[dict[str, object]]


@pytest.fixture
def target_gateway_network(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
) -> Iterator[TargetGatewayNetwork]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    target_gateway_port = integration_ports_for_file(context.test_file).port
    workspace_a = Path(integration_workspace_root_path)
    assert workspace_a == context.workspace_root
    workspace_b = prepare_default_test_workspace(
        workspace_root=context.output_root / "peer/workspace",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
    )
    install_test_workspace_config(
        workspace_root=workspace_b, config_path=workspace_a / ".boxteam/workspace.jsonc",
        schema_path=workspace_a / ".boxteam/workspace_schema.jsonc",
    )
    workspace_id = load_or_create_workspace_id(workspace_a)
    # 显式克隆 UUID，两个原生 Gateway 各有独立目录与 catalog，不共享运行进程。
    shutil.copyfile(workspace_identity_path(workspace_a), workspace_identity_path(workspace_b))
    runtime = context.runtime_root_for_node(request.node.nodeid)
    runtime.mkdir(parents=True, exist_ok=True)
    homes = (runtime / "gateway-a-home", runtime / "gateway-b-home")
    observations = {role: context.artifacts_dir / role / "http.jsonl" for role in (
        "gateway-a", "gateway-b", "backend-a", "backend-b",
    )}
    for path in observations.values():
        path.parent.mkdir(parents=True, exist_ok=True)
    private_key = runtime / "pairing-key"
    shutil.copyfile(Path.cwd() / "asset/gateway_ssh/boxteam_gateway_e2e_ed25519", private_key)
    private_key.chmod(0o600)
    with ExitStack() as cleanup:
        service_ports = tuple(target_gateway_port(key) for key in (0, 1, 20, 21, 22, 2))
        backends = []
        for index, (workspace, offset, home) in enumerate(zip((workspace_a, workspace_b), (0, 20), homes, strict=True)):
            role = "backend-a" if index == 0 else "backend-b"
            backend = start_backend_process(
                workspace_root=str(workspace), port=target_gateway_port(offset), log_name=role,
                boxteam_home=home, artifacts_dir=observations[role].parent,
                asgi_app=f"{__name__}:create_backend_app", env_unset=("BOXTEAM_GATEWAY_ROOT",),
                env_overrides={
                    "BOXTEAM_GATEWAY_URL": f"http://127.0.0.1:{target_gateway_port(offset + 1)}",
                    "BOXTEAM_TEST_TARGET_HTTP_LOG": str(observations[role]),
                },
            )
            cleanup.callback(close_backend_process, backend)
            assert backend.workspace_id == workspace_id
            backends.append(backend)
        clients: dict[int, httpx.Client] = {}
        gateway_ids: dict[int, str] = {}
        routes: dict[int, str] = {}
        gateways: list[GatewayProcess | None] = [None, None]
        previous_gateway: GatewayProcess | None = None
        gateway_ports = [target_gateway_port(1), target_gateway_port(21)]
        stderr_offsets: dict[int, int] = {}
        gateway_history: list[dict[str, object]] = []

        def close_gateway(index: int, gateway: GatewayProcess) -> None:
            nonlocal previous_gateway
            close_gateway_process(gateway)
            role = "gateway-b" if index else "gateway-a"
            with (observations[role].parent / "gateway.stderr.log").open("rb") as output:
                output.seek(stderr_offsets.pop(gateway.process.pid))
                process_log = output.read().decode("utf-8", errors="replace")
            # 同 PID 保留完整 traceback，分别核对监听排空与 ASGI 清理阶段。
            records = [record for record in re.split(r"(?m)(?=^\d{4}-\d{2}-\d{2}T)", process_log)
                       if f"pid={gateway.process.pid} " in record.partition("\n")[0]]
            draining_start = next((index for index, record in enumerate(records) if " Shutting down" in record.partition("\n")[0]), len(records))
            shutdown_start = next((index for index, record in enumerate(records) if " Waiting for application shutdown." in record.partition("\n")[0]), len(records))
            shutdown_log = "\n".join(records[shutdown_start:])
            draining_errors = [record for record in records[draining_start:shutdown_start] if "[ERROR]" in record.partition("\n")[0] or record.startswith("ERROR:")]
            # B 已迁端口时，旧 A 在监听排空期间仍可能重拨原 B；其它错误不能略过。
            expected_draining_errors = [record for record in draining_errors
                                       if index == 0 and gateway_ports[1] == target_gateway_port(22)
                                       and "logger=app.gateway.federation.channel_owner 联邦 spoke channel 无法连接:" in record.partition("\n")[0]
                                       and re.fullmatch(rf"ConnectionRefusedError: .*Connect call failed \('127\.0\.0\.1', {target_gateway_port(21)}\)", record.rstrip().splitlines()[-1])]
            gateway_history.append({
                "action": "stopped", "index": index, "port": gateway.port,
                "pid": gateway.process.pid, "returncode": gateway.process.returncode,
                "application_shutdown_complete": "Application shutdown complete." in shutdown_log,
                "listener_draining_errors": draining_errors,
                "expected_offline_draining_errors": expected_draining_errors,
                "unexpected_draining_errors": [record for record in draining_errors if record not in expected_draining_errors],
                "shutdown_errors": [line for line in shutdown_log.splitlines() if "[ERROR]" in line or line.startswith("ERROR:")],
            })
            if gateways[index] is gateway:
                gateways[index] = None
            if previous_gateway is gateway:
                previous_gateway = None

        def stop_gateway(index: int) -> None:
            gateway = gateways[index]
            if gateway is not None:
                close_gateway(index, gateway)

        def finish_gateway_handoff() -> None:
            assert previous_gateway is not None
            close_gateway(0, previous_gateway)

        def close_gateways(index: int) -> None:
            if index == 0 and previous_gateway is not None:
                finish_gateway_handoff()
            stop_gateway(index)

        for index in (1, 0):
            cleanup.callback(close_gateways, index)

        def start_gateway(
            index: int, port: int | None, extra_env: dict[str, str],
        ) -> httpx.Client:
            if port is not None:
                assert port in service_ports
                gateway_ports[index] = port
            role = "gateway-b" if index else "gateway-a"
            stderr_path = observations[role].parent / "gateway.stderr.log"
            stderr_offset = stderr_path.stat().st_size if stderr_path.exists() else 0
            environment = {"BOXTEAM_TEST_TARGET_HTTP_LOG": str(observations[role])}
            if index == 0:
                environment["BOXTEAM_TEST_TARGET_REMOTE_HOME"] = str(homes[1])
            environment.update(extra_env)
            gateway_history.append({
                "action": "starting", "index": index, "port": gateway_ports[index],
                "advertised_protocol_version": int(environment.get("BOXTEAM_TEST_TARGET_FEDERATION_PROTOCOL_VERSION", "2")),
                "candidate_startup": "BOXTEAM_CONFIG_CANDIDATE_REF" in environment,
            })
            gateway = start_gateway_process(
                workspace_root=(workspace_a, workspace_b)[index],
                default_backend_url=f"http://127.0.0.1:{backends[index].port}", port=gateway_ports[index],
                boxteam_home=homes[index], artifacts_dir=observations[role].parent,
                asgi_app=f"{__name__}:create_gateway_app", extra_env=environment,
            )
            gateways[index] = gateway
            stderr_offsets[gateway.process.pid] = stderr_offset
            gateway_history.append({
                "action": "started", "index": index, "port": gateway.port,
                "pid": gateway.process.pid,
                "advertised_protocol_version": int(environment.get("BOXTEAM_TEST_TARGET_FEDERATION_PROTOCOL_VERSION", "2")),
                "candidate_startup": "BOXTEAM_CONFIG_CANDIDATE_REF" in environment,
            })
            client = cleanup.enter_context(httpx.Client(
                base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
                timeout=25, trust_env=False,
            ))
            health = client.get("/api/gateway/health")
            assert health.status_code == 200, health.text
            gateway_id = health.json()["data"]["gateway_id"]
            if index in gateway_ids:
                assert gateway_id == gateway_ids[index]
            gateway_ids[index] = gateway_id
            return client

        def restart_gateway(
            index: int, port: int | None, extra_env: dict[str, str],
        ) -> httpx.Client:
            stop_gateway(index)
            return start_gateway(index, port, extra_env)

        def handoff_gateway(extra_env: dict[str, str]) -> httpx.Client:
            nonlocal previous_gateway
            assert previous_gateway is None and gateways[0] is not None
            previous_gateway = gateways[0]
            candidate_port = target_gateway_port(2) if previous_gateway.port == target_gateway_port(1) else target_gateway_port(1)
            return start_gateway(0, candidate_port, extra_env)

        # 先启动远端，A 的产品注册随后通过真实 HTTP 发现它。
        for index in (1, 0):
            client = restart_gateway(index, None, {})
            registered = client.get("/api/gateway/workspaces")
            assert registered.status_code == 200, registered.text
            native, = registered.json()["data"]["items"]
            assert native["workspace_id"] == workspace_id
            assert native["gateway_id"] == gateway_ids[index]
            assert "backend_workspace_id" not in native
            routes[index] = native["workspace_id"]
            clients[index] = client
        assert gateway_ids[0] != gateway_ids[1]
        assert backends[0].process.pid != backends[1].process.pid
        (context.artifacts_dir / "topology.json").write_text(json.dumps({
            "workspace_id": workspace_id, "gateway_ids": gateway_ids, "native_routes": routes,
            "ports": service_ports, "backend_pids": [backend.process.pid for backend in backends],
            "private_key": str(private_key), "transport_boundary": "SSH 执行改为原 pairing CLI 本机执行，隧道改为 loopback URL",
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        yield TargetGatewayNetwork(
            context, (clients[0], clients[1]), workspace_id,
            (gateway_ids[0], gateway_ids[1]), (routes[0], routes[1]), observations,
            (workspace_a, workspace_b),
            (homes[0] / "config/gateway.jsonc", homes[1] / "config/gateway.jsonc"),
            homes, stop_gateway, restart_gateway, handoff_gateway,
            finish_gateway_handoff, gateway_history,
        )


def read_http_observations(path: Path, request_id: str) -> list[HttpObservation]:
    return [record for line in path.read_text(encoding="utf-8").splitlines()
            if (record := cast(HttpObservation, json.loads(line)))["request_id"] == request_id]
