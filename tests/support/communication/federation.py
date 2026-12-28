"""独立 Gateway 与真实 localhost SSH -L 的进程装具，支持共享唯一 Backend。"""

from __future__ import annotations

import asyncio
import getpass
import json
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

import commentjson
import httpx
import psutil

from app.core.path_utils import get_session_path_resolver
from app.core.workspace_identity import (
    workspace_identity_path,
)
from app.gateway.federation.ports import principal_ref_for_gateway
from app.gateway.runtime.process_lifecycle import ManagedProcess
from tests.harness.python.run_context import TestRunContext
from tests.support.api_waiters import wait_for_workspace_ready
from tests.support.catalog_session_bundle import seed_catalog_session_bundle
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.gateway_config import prepare_test_home
from tests.support.ports import TestFilePorts, integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
)
from tests.support.processes.gateway_ssh import (
    GatewaySshTarget,
    build_remote_pair_command,
    wait_for_ssh_ready,
)
from tests.support.processes.scope import register_test_process, unregister_test_process
from tests.support.processes.workspace import (
    BackendProcess,
    close_backend_process,
    start_backend_process,
    terminate_process,
)


@dataclass
class CommunicationNode:
    workspace: Path
    client: httpx.AsyncClient
    gateway_id: str
    workspace_id: str
    backend: BackendProcess
    backend_start: Callable[[], BackendProcess]
    gateway_home: Path | None = None
    gateway: GatewayProcess | None = None
    gateway_start: Callable[[], GatewayProcess] | None = None

    def restart_backend(self, operation: str = "restart") -> dict[str, object]:
        """pytest 只终止本 node 持有的进程树；重启复用原 mount/composition 与端口。"""
        if operation not in {"restart", "kill", "start"}:
            raise ValueError(f"未知 owned backend 操作: {operation}")
        previous = self.backend
        if operation in {"restart", "kill"}:
            if previous.process.poll() is not None:
                raise RuntimeError("owned backend 已停止，拒绝重复 kill")
            terminate_process(previous.process, force=True)
            close_backend_process(previous)
        if operation in {"restart", "start"}:
            if previous.process.poll() is None:
                raise RuntimeError("owned backend 仍运行，拒绝重复 start")
            self.backend = self.backend_start()
        return {"before_pid": previous.process.pid, "after_pid": self.backend.process.pid if operation != "kill" else None, "port": self.backend.port}

    def close_backend(self) -> None:
        close_backend_process(self.backend)

    def interrupt_tunnel_to(self, peer: CommunicationNode) -> None:
        """仅中断本装具入口到指定目标的唯一 SSH 转发，保留两端服务。"""
        assert self.gateway and peer.gateway
        assert self.gateway.process.poll() is None and peer.gateway.process.poll() is None
        destination = f":127.0.0.1:{peer.gateway.port}"
        tunnel, = (child for child in psutil.Process(self.gateway.process.pid).children(recursive=True)
                   if child.name() in {"ssh", "ssh.exe"} and any(arg.endswith(destination) for arg in child.cmdline()))
        tunnel.kill()

    @property
    def gateway_root(self) -> Path:
        home = self.gateway_home or self.workspace.parent / "backyard-home"
        return home / "state/gateway"

    def channels(self) -> list[tuple[str, str]]:
        database = self.gateway_root / "federation/control.sqlite"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            return connection.execute("SELECT peer_gateway_id,direction FROM federation_channel_registry").fetchall()

    async def session_node(self, session_id: str) -> Path:
        response = await self.client.get("/api/v1/session-catalog/export")
        assert response.status_code == 200, response.text
        assert any(item["node_id"] == session_id for item in response.json()["data"]["items"])
        return get_session_path_resolver(self.workspace / ".bkyd/sessions").resolve_session_node(session_id)


def _close_ssh(owner: ManagedProcess) -> None:
    owner.close(timeout_seconds=10)
    unregister_test_process(owner)


@asynccontextmanager
async def open_local_ssh(
    context: TestRunContext, ports: TestFilePorts,
    on_sshd_started: Callable[[subprocess.Popen[str], Path], None] | None = None,
) -> AsyncIterator[GatewaySshTarget]:
    root = context.project_root
    sshd = shutil.which("sshd")
    if sshd is None:
        raise RuntimeError("C3 真实 localhost SSH harness 缺少 sshd")
    ssh_root = context.artifacts_dir / "c3-ssh"
    ssh_root.mkdir(mode=0o700, parents=True)
    private_key = ssh_root / "private_key"
    known_hosts = ssh_root / "known_hosts"
    config = ssh_root / "sshd_config"
    async with AsyncExitStack() as resources:
        resources.callback(private_key.unlink, missing_ok=True)
        # 每次只接受当前测试生成的密钥，不向宿主安装公钥。
        await asyncio.to_thread(
            subprocess.run, ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(private_key)],
            check=True, timeout=10, stdin=subprocess.DEVNULL,
        )
        private_key.chmod(0o600)
        public_key = private_key.with_suffix(".pub")
        known_hosts.write_text(f"[127.0.0.1]:{ports.port(60)} " + public_key.read_text())
        config.write_text("\n".join([
            f"Port {ports.port(60)}", "ListenAddress 127.0.0.1", f'HostKey "{private_key.as_posix()}"',
            f'AuthorizedKeysFile "{public_key.as_posix()}"', f'PidFile "{(ssh_root / "sshd.pid").as_posix()}"',
            "PasswordAuthentication no", "KbdInteractiveAuthentication no", "PubkeyAuthentication yes",
            *([] if sys.platform == "win32" else ["StrictModes no"]),
            "AllowTcpForwarding yes", "LogLevel VERBOSE", "",
        ]))
        # Windows OpenSSH 的子会话向继承的同步 stderr 连续写入时会阻塞握手。
        log = resources.enter_context((ssh_root / "startup.log").open("w"))
        process = await asyncio.to_thread(
            subprocess.Popen, [sshd, "-D", "-E", str(ssh_root / "sshd.log"), "-f", str(config)],
            stdout=log, stderr=log, text=True, start_new_session=True,
        )
        ssh_owner = ManagedProcess(process=process, log_file=log)
        register_test_process(ssh_owner, lambda: _close_ssh(ssh_owner))
        resources.push_async_callback(asyncio.to_thread, _close_ssh, ssh_owner)
        if on_sshd_started is not None:
            on_sshd_started(process, config)
        username = getpass.getuser()
        target = GatewaySshTarget(
            "communication-localhost", "windows" if sys.platform == "win32" else "macos" if sys.platform == "darwin" else "linux",
            "127.0.0.1", ports.port(60), username, private_key, known_hosts, str(root), str(root / ".venv"),
        )
        await asyncio.to_thread(wait_for_ssh_ready, target)
        yield target


@asynccontextmanager
async def open_communication_triad(
    context: TestRunContext,
    prepare_workspace: Callable[[TestRunContext, int, int], Path],
    *,
    browser_plugin_nodes: tuple[str, ...] = (),
    prepared_developer_tools_package: Path | None = None,
    install_workspace_bundled: Callable[[Path], None] | None = None,
    shared_session_ids: tuple[str, ...] = (),
    ports: TestFilePorts | None = None,
    node_port_offsets: tuple[int, int, int] = (0, 20, 40),
    backend_asgi_app: str = "app.main:app",
    backend_environment: dict[str, str] | None = None,
    gateway_environment: dict[str, str] | None = None,
    gateway_asgi_apps: dict[str, str] | None = None,
    gateway_runtime_root: Path | None = None,
    on_sshd_started: Callable[[subprocess.Popen[str], Path], None] | None = None,
    same_backend_routes: bool = False,
    entry_nodes: tuple[str, ...] = ("a",),
    grant_reverse_access: bool = True,
    alternate_target: str | None = None,
) -> AsyncIterator[dict[str, CommunicationNode]]:
    ports = ports or integration_ports_for_file(context.test_file)
    layout = tuple(zip(("a", "b", "c"), node_port_offsets, strict=True))
    if same_backend_routes:
        layout = layout[:2]
    if not entry_nodes or not set(entry_nodes) < {name for name, _ in layout}:
        raise ValueError("联邦装具必须明确入口节点并保留至少一个目标节点")
    targets = tuple(item for item in layout if item[0] not in entry_nodes)
    entries = tuple(item for item in layout if item[0] in entry_nodes)
    routes = tuple((peer, offset, "rgw_c3_" + peer) for peer, offset in targets)
    if alternate_target is not None:
        peer, offset = next(item for item in targets if item[0] == alternate_target)
        routes += ((peer, offset, "rgw_c3_alternate_" + peer),)
    unknown_browser_nodes = set(browser_plugin_nodes) - {name for name, _ in layout}
    if unknown_browser_nodes:
        raise ValueError(f"Browser 插件节点不属于本次 Gateway 拓扑: {sorted(unknown_browser_nodes)}")
    if browser_plugin_nodes and prepared_developer_tools_package is None:
        raise ValueError("Federation Browser 场景必须传入预备开发工具包")
    backend_layout = layout[:1] if same_backend_routes else layout
    service_offsets = {60}
    service_offsets.update(offset for _, offset in backend_layout)
    service_offsets.update(offset + 1 for _, offset in layout)
    tunnels = {name: ports.port_range("ssh-tunnels-" + name, count=10) for name, _ in entries}
    async with AsyncExitStack() as resources:
        # 启动并行节点前持续占住服务端口，避免出站连接提前占用尚未监听的端口。
        # 复用公共计划；pytest 在所有服务退出后统一归还端口。
        for offset in sorted(service_offsets):
            ports.port(offset)
        ssh = await resources.enter_async_context(open_local_ssh(context, ports, on_sshd_started))
        username, private_key, known_hosts = ssh.username, ssh.private_key, ssh.known_hosts_path
        workspaces = {}
        backend_ports = {}
        gateway_nodes = {}
        gateway_starters = {}
        backends = {}
        backend_starters = {}
        nodes = {}
        gateway_homes = {name: (gateway_runtime_root or context.workspace_root) / name / "backyard-home" for name, _ in layout}

        for name, offset in backend_layout:
            node_context = replace(context, workspace_root=context.workspace_root / name / "workspace")
            workspace = prepare_workspace(node_context, ports.port(10), ports.port(offset + 1))
            # 模板身份不能被三个独立工作区共享；由 Gateway 启动时创建各自 UUID。
            workspace_identity_path(workspace).unlink()
            for session_id in shared_session_ids:
                seed_catalog_session_bundle(workspace / ".bkyd/sessions", session_id,
                    title="显式歧义测试资源")
            reset_gateway_persistent_state(workspace_root=workspace, backyard_home=gateway_homes[name])
            workspaces[name], backend_ports[name] = workspace, ports.port(offset)
        if same_backend_routes:
            workspaces["b"], backend_ports["b"] = workspaces["a"], backend_ports["a"]
            reset_gateway_persistent_state(workspace_root=workspaces["b"], backyard_home=gateway_homes["b"])
        if install_workspace_bundled is not None:
            for home in gateway_homes.values():
                await asyncio.to_thread(install_workspace_bundled, home)
        # 首次安装会解析共用 JSONC；先串行物化各 Home，再并行启动节点。
        gateway_configs = {name: prepare_test_home(home) for name, home in gateway_homes.items()}

        async def start_backend_node(name: str, offset: int) -> None:
            workspace = workspaces[name]
            backend_port = backend_ports[name]
            gateway_url = f"http://127.0.0.1:{ports.port(offset + 1)}"
            environment = (backend_environment or {}) | {"BACKYARD_GATEWAY_URL": gateway_url}

            def start_owned_backend() -> BackendProcess:
                try:
                    return start_backend_process(
                        workspace_root=str(workspace), port=backend_port,
                        log_name="c3-backend", env_overrides=environment,
                        asgi_app=backend_asgi_app,
                        refresh_user_configuration=False,
                        backyard_home=gateway_homes[name],
                        artifacts_dir=context.artifacts_dir / ("backend-" + name),
                    )
                except BaseException as startup_error:
                    startup_error.add_note(f"owned backend 节点: {name}")
                    raise
            backends[name] = await asyncio.to_thread(start_owned_backend)
            backend_starters[name] = start_owned_backend

            def close_owned_backend() -> None:
                close_backend_process(nodes[name].backend if name in nodes else backends[name])
            resources.push_async_callback(asyncio.to_thread, close_owned_backend)

        async def start_gateway_node(name: str, offset: int) -> None:
            workspace = workspaces[name]
            installation = None
            if name in browser_plugin_nodes:
                installation = await asyncio.to_thread(
                    seed_developer_tools_package,
                    prepared_developer_tools_package,
                    gateway_homes[name],
                )
            if name in entry_nodes:
                config_path = gateway_configs[name]
                payload = commentjson.loads(config_path.read_text())
                settings = payload.setdefault("settings", {}).setdefault("gateway", {})
                settings["workspaces"] = [{
                    "kind": "remote_gateway", "connection_id": connection_id, "name": "C3 " + connection_id,
                    "host": "127.0.0.1", "port": ports.port(60), "username": username, "private_key_path": str(private_key),
                    "remote_gateway_port": ports.port(peer_offset + 1), "activate": False,
                    "remote_pair_command": build_remote_pair_command(ssh),
                } for peer, peer_offset, connection_id in routes]
                if grant_reverse_access:
                    # 协作装具显式允许测试节点中继；准入验收使用真实默认拒绝。
                    policy = settings.setdefault("permissions", {}).setdefault("federation", {})
                    policy.setdefault("rules", []).extend({"capability": "transit", "effect": "allow",
                        "principal_ref": principal_ref_for_gateway(gateway_nodes[peer][2])} for peer, _ in targets)
                config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            gateway_starters[name] = partial(
                start_gateway_process, workspace_root=workspace, port=ports.port(offset + 1),
                default_backend_url=f"http://127.0.0.1:{backend_ports[name]}",
                ssh_tunnel_port_range=(tunnels[name][0], tunnels[name][-1]) if name in entry_nodes else None,
                extra_env=(gateway_environment or {}) | {"BACKYARD_GATEWAY_SSH_KNOWN_HOSTS_FILE": str(known_hosts)},
                backyard_home=gateway_homes[name],
                artifacts_dir=context.artifacts_dir / ("gateway-" + name),
                asgi_app=(gateway_asgi_apps or {}).get(name, "app.gateway.main:app"),
            )
            gateway = await asyncio.to_thread(gateway_starters[name])

            def close_owned_gateway() -> None:
                close_gateway_process(nodes[name].gateway if name in nodes else gateway)

            resources.push_async_callback(asyncio.to_thread, close_owned_gateway)
            client = await resources.enter_async_context(httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS, timeout=90))
            health = await client.get("/api/gateway/health")
            assert health.status_code == 200, health.text
            gateway_nodes[name] = (gateway, client, health.json()["data"]["gateway_id"], installation)

        # 入口只依赖直接目标；支持 A→B/C 和 A/C→B，不引入递归拓扑构建器。
        for group in (targets, entries):
            results = await asyncio.gather(
                *(start_gateway_node(name, offset) for name, offset in group),
                return_exceptions=True,
            )
            errors = [result for result in results if isinstance(result, BaseException)]
            if errors:
                raise BaseExceptionGroup("联邦 Gateway 启动失败", errors)

        # Backend 初始化 MCP 时已通过所属 Gateway 访问网络；先让 Gateway 监听，再启动 Backend。
        results = await asyncio.gather(
            *(start_backend_node(name, offset) for name, offset in backend_layout),
            return_exceptions=True,
        )
        # 所有启动线程归还句柄后才退出资源栈，避免部分失败时漏回收并行节点。
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            raise BaseExceptionGroup("联邦 Backend 启动失败", errors)
        if same_backend_routes:
            backends["b"] = backends["a"]
            backend_starters["b"] = backend_starters["a"]

        for name, _ in layout:
            gateway, client, gateway_id, installation = gateway_nodes[name]
            workspace_id = backends[name].workspace_id
            if installation is not None:
                # 装具在 Gateway 之外启动 Backend，且空绑定启动不会自行通知插件交接。
                refresh = await client.post(
                    f"/api/internal/service-plugins/workspaces/{workspace_id}/refresh",
                    json={"bindings": []},
                )
                refresh.raise_for_status()
                await enable_developer_tools_plugins(
                    client, gateway_id=gateway_id, workspace_id=workspace_id,
                    package_version=installation.name, plugin_ids=("browser",),
                )
            nodes[name] = CommunicationNode(workspaces[name], client, gateway_id, workspace_id,
                backends[name], backend_starters[name], gateway_homes[name], gateway, gateway_starters[name])

        expected_counts = {name: len(routes) if name in entry_nodes else
                           len(entries) * sum(peer == name for peer, _, _ in routes) for name, _ in layout}
        async with asyncio.timeout(20):
            while any(len(nodes[name].channels()) != count for name, count in expected_counts.items()):
                await asyncio.sleep(0.05)
        for name, _ in entries:
            assert sorted(nodes[name].channels()) == sorted((nodes[peer].gateway_id, "outbound") for peer, _, _ in routes)
            if grant_reverse_access:
                client = nodes[name].client
                async with asyncio.timeout(10):
                    while True:
                        directory = (await client.get("/api/gateway/management/gateways")).raise_for_status().json()["data"]
                        connections = [item for item in directory["items"] if item["connection_kind"] == "remote_gateway"]
                        if len(connections) == len(routes) and all(item["reverse_access_revision"] for item in connections):
                            break
                        await asyncio.sleep(0.05)
                for item in connections:
                    (await client.put(f"/api/gateway/remote-gateways/{item['gateway_connection_id']}/reverse-access", json={
                        "expected_revision": item["reverse_access_revision"], "allowed": True,
                    })).raise_for_status()
        for name, _ in targets:
            assert sorted(nodes[name].channels()) == sorted((nodes[entry].gateway_id, "inbound")
                for entry, _ in entries for peer, _, _ in routes if peer == name)
        assert len({node.workspace_id for node in nodes.values()}) == (1 if same_backend_routes else 3)
        assert len({id(node.backend.process) for node in nodes.values()}) == (1 if same_backend_routes else 3)
        # 联邦通道就绪时，各 Gateway 可能仍在结算本地工作区启动。
        async with asyncio.TaskGroup() as startup:
            for node in nodes.values():
                startup.create_task(wait_for_workspace_ready(node.client, node.workspace_id))
        yield nodes
