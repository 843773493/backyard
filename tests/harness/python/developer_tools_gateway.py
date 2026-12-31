"""把正式开发工具插件服务挂到测试 Gateway 的 HTTP/WS 路由。"""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Self
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import commentjson
import httpx
import uvicorn
from fastapi import FastAPI

from app.core.gateway_credentials import get_gateway_local_token
from app.core.trace_middleware import TraceMiddleware
from app.core.workspace_identity import load_or_create_workspace_id
from app.gateway.credentials import load_or_create_gateway_id
from app.gateway.plugins.workspaces import WorkspacePluginBindings
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.routes.provider_usage import router as provider_usage_router
from app.gateway.runtime.process_logs import ProcessLogStore
from app.gateway.runtime.service_plugins.runtime import (
    GatewayPluginRuntime,
    plugin_runtime_lifespan,
)
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.secrets.vault import SecretVault
from app.gateway.server.developer_tools_proxy_policy import (
    DEVELOPER_TOOLS_PROXY_POLICIES,
)
from app.gateway.server.service_plugin_proxy import register_service_plugin_proxy
from app.gateway.server.service_plugins import router as service_plugins_router
from app.schemas.gateway.service_plugin import (
    PluginBinding,
    RestartPluginRequest,
    WorkspacePluginActivityRequest,
)
from app.schemas.gateway.service_plugin_workspace import WorkspacePluginSnapshot
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.resource_platform.observation.source_update_policy import (
    SourceUpdatePolicy,
)
from configs.plugin_parameters import PluginParameters, plugin_parameters
from tests.support.developer_tools import (
    DEVELOPER_TOOLS_PACKAGE_ID,
    DEVELOPER_TOOLS_PLUGIN_IDS,
    prepare_developer_tools_configuration,
    seed_developer_tools_package,
)
from tests.support.processes.workspace import ensure_local_port_available


@dataclass(frozen=True, slots=True)
class DeveloperToolPluginConfigSnapshot:
    """从真实 ConfigService 读出的绑定；Gateway owner 只消费该快照。"""

    workspace_id: str
    revision: str
    bindings: tuple[PluginBinding, ...]
    referenced_bindings: tuple[PluginBinding, ...]
    parameters: PluginParameters


class ConfigSnapshotReader(Protocol):
    def __call__(self, workspace_root: Path, /) -> DeveloperToolPluginConfigSnapshot: ...


@dataclass(frozen=True, slots=True)
class DeveloperToolsGatewayContext:
    workspace_root: Path
    artifacts_dir: Path
    backyard_home: Path


@dataclass(slots=True)
class DeveloperToolsGatewayComponents:
    gateway_id: str
    workspace_id: str
    registry: GatewayWorkspaceRegistry
    runtime: GatewayPluginRuntime
    read_config_snapshot: ConfigSnapshotReader


class InProcessWorkspacePluginBindings(WorkspacePluginBindings):
    """保留正式 Gateway 交接与启动检查，直接读取测试进程中的 Workspace 配置。"""

    def __init__(self, components: DeveloperToolsGatewayComponents, workspace_root: Path, backend_generation: str) -> None:
        super().__init__(components.registry, components.runtime)
        self.read_config_snapshot = components.read_config_snapshot
        self.workspace_root = workspace_root
        self.backend_generation = backend_generation
        self.backend_id = uuid4().hex

    async def read(self, target: WorkspaceTarget, *, startup_generation: str | None = None) -> WorkspacePluginSnapshot:
        if startup_generation is not None and startup_generation != self.backend_generation:
            raise ValueError("测试 Workspace 插件交接来自已失效 Backend generation")
        snapshot = self.read_config_snapshot(self.workspace_root)
        if snapshot.workspace_id != target.workspace_id:
            raise ValueError("ConfigService 快照 Workspace 身份与 Gateway Registry 不一致")
        return WorkspacePluginSnapshot(
            activity=WorkspacePluginActivityRequest(activity_revision=1, active=True),
            workspace_id=target.workspace_id,
            backend_id=self.backend_id,
            backend_generation=self.backend_generation,
            revision=snapshot.revision,
            bindings=list(snapshot.bindings),
            referenced_bindings=list(snapshot.referenced_bindings),
            parameters=snapshot.parameters,
        )


@dataclass(slots=True)
class PluginServiceEndpoint:
    gateway_url: str
    gateway_id: str
    workspace_id: str
    workspace_headers: dict[str, str]
    instance: dict[str, object]
    binding: PluginBinding

    def http_service_url(self, path: str = "") -> str:
        instance_id = str(self.instance["instance_id"])
        plugin_id = self.binding.plugin_id
        query = urlencode({"package_version": self.binding.package_version, "workspace_id": self.workspace_id})
        return (
            f"{self.gateway_url}/api/gateway/service-plugins/{self.binding.package_id}/{plugin_id}"
            f"/instances/{instance_id}/services/http{path}?{query}"
        )

    @property
    def websocket_url(self) -> str:
        instance_id = str(self.instance["instance_id"])
        plugin_id = self.binding.plugin_id
        service_name = "terminal" if plugin_id == "terminal" else "browser"
        query = urlencode({"package_version": self.binding.package_version, "workspace_id": self.workspace_id})
        return (
            f"ws://127.0.0.1:{urlsplit(self.gateway_url).port}/api/gateway/service-plugins/"
            f"{self.binding.package_id}/{plugin_id}/instances/{instance_id}/services/socket/{service_name}?{query}"
        )


@dataclass(slots=True)
class DeveloperToolsGateway(PluginServiceEndpoint):
    client: httpx.AsyncClient
    context: DeveloperToolsGatewayContext
    logs_dir: Path
    environment: dict[str, str]
    runtime: GatewayPluginRuntime
    revision: str

    @property
    def process_health_url(self) -> str:
        base_url = self.runtime.slots[self.runtime.key(self.binding)].base_url
        assert base_url is not None, "开发工具插件尚未启动"
        return f"{base_url}/health"

    @property
    def process_log_path(self) -> Path:
        return ProcessLogStore(self.logs_dir).path_for("service-plugin", str(self.instance["instance_id"]))

    async def restart(self) -> None:
        """经原 Gateway 插件 owner 重启精确绑定。"""

        slot = self.runtime.slots[self.runtime.key(self.binding)]
        if slot.process is not None and slot.process.process.poll() is not None:
            await asyncio.wait_for(slot.stopped.wait(), timeout=5)
        failed = slot.state == "failed"
        restart = RestartPluginRequest(
            gateway_id=self.runtime.gateway_id, workspace_id=self.workspace_id,
            package_id=self.binding.package_id, plugin_id=self.binding.plugin_id,
            package_version=self.binding.package_version, revision=self.revision,
            expected_instance_id=None if failed else str(self.instance["instance_id"]),
            expected_attempt_id=slot.attempt_id if failed else None, operation_id=uuid4().hex,
        )
        await self.runtime.apply_binding(self.binding, revision=self.revision, restart=restart,
            parameters=slot.parameters)
        slot = self.runtime.slots[(self.binding.package_id, self.binding.plugin_id, self.workspace_id)]
        if slot.receipt is None or slot.state != "ready":
            raise RuntimeError(f"开发工具插件重启未 ready: {slot.error}")
        self.instance = slot.receipt.model_dump(mode="json", exclude={"log_sink"})


class PluginServiceHttpClient:
    """将测试请求发到 Gateway 已授权的插件 HTTP 服务路由。"""

    def __init__(self, gateway: DeveloperToolsGateway) -> None:
        self.gateway = gateway

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        service_url = httpx.URL(self.gateway.http_service_url(path))
        query = service_url.params.merge(kwargs.pop("params", None))
        headers = dict(self.gateway.workspace_headers)
        headers.update(kwargs.pop("headers", {}))
        return await self.gateway.client.request(
            method, service_url.path, params=query, headers=headers, **kwargs,
        )

    async def get(self, path: str, **kwargs: object) -> httpx.Response:
        return await self.request("GET", path, **kwargs)

    async def post(self, path: str, **kwargs: object) -> httpx.Response:
        return await self.request("POST", path, **kwargs)


def _read_config_service_snapshot(workspace_root: Path) -> DeveloperToolPluginConfigSnapshot:
    workspace_id = load_or_create_workspace_id(workspace_root)
    service = ConfigService(workspace_root=workspace_root)
    active, referenced = service.get_workspace_plugin_binding_snapshot()
    return DeveloperToolPluginConfigSnapshot(
        workspace_id=workspace_id,
        revision=service.get_revision(),
        bindings=tuple(active),
        referenced_bindings=tuple(referenced),
        parameters=plugin_parameters(service.get_snapshot().to_dict()),
    )


def _debug_plugin_snapshot(workspace_id: str, package_version: str) -> DeveloperToolPluginConfigSnapshot:
    return DeveloperToolPluginConfigSnapshot(
        workspace_id=workspace_id,
        revision="debug-plugin-test",
        bindings=(PluginBinding(
            package_id=DEVELOPER_TOOLS_PACKAGE_ID,
            package_version=package_version,
            plugin_id="debugging",
            workspace_id=workspace_id,
            enabled=True,
        ),),
        referenced_bindings=(),
        parameters={},
    )


@asynccontextmanager
async def install_developer_tools_gateway_components(
    *,
    app: FastAPI,
    registry: GatewayWorkspaceRegistry,
    gateway_id: str,
    backyard_home: Path,
    workspace_root: Callable[[str], Path],
    artifacts_dir: Path,
    workspace_id: str | None = None,
    prepared_package_root: Path,
    read_config_snapshot: ConfigSnapshotReader = _read_config_service_snapshot,
) -> AsyncIterator[DeveloperToolsGatewayComponents]:
    """将真实开发工具插件 owner 与 Gateway 服务路由装入调用方现有 app。"""

    node_bin = shutil.which("node")
    if node_bin is None:
        raise RuntimeError("开发工具插件 Gateway 组件测试需要 PATH 中存在 node")
    node_environment = {key: os.environ.get(key) for key in ("BACKYARD_NODE_BIN",)}
    runtime_config = commentjson.loads((Path.cwd() / "configs/gateway_inline.jsonc").read_text(encoding="utf-8"))["settings"]["gateway"]
    runtime_config["logging"]["runtime"] = {"level": "WARNING", "pretty": False}
    try:
        os.environ["BACKYARD_NODE_BIN"] = node_bin
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        seed_developer_tools_package(prepared_package_root, backyard_home)
        register_service_plugin_proxy(app, DEVELOPER_TOOLS_PROXY_POLICIES)
        app.include_router(service_plugins_router)
        if not any(middleware.cls is TraceMiddleware for middleware in app.user_middleware):
            app.add_middleware(TraceMiddleware)
        app.state.registry = registry
        async with GatewaySkillSourceOwner(
            gateway_id=gateway_id, skills_root=backyard_home / "skills", update_policy=SourceUpdatePolicy(mode="manual"),
        ).lifespan() as skill_sources, plugin_runtime_lifespan(
            secret_vault=SecretVault(backyard_home / "state/gateway/credentials/secrets", gateway_id=gateway_id),
            home=backyard_home, gateway_id=gateway_id, skill_sources=skill_sources,
            payload=lambda: runtime_config,
            revision=lambda: "service-plugin-test", preserve=lambda: "none",
            workspace_root=workspace_root,
        ) as runtime:
            app.state.service_plugins = runtime
            workspace_ids = {target.workspace_id for target in registry.targets()}
            if workspace_id is None:
                if len(workspace_ids) != 1:
                    raise ValueError("开发工具插件 Gateway 组件需要明确唯一 Workspace")
                workspace_id = next(iter(workspace_ids))
            elif workspace_id not in workspace_ids:
                raise ValueError(f"开发工具插件 Gateway Registry 未登记 Workspace: {workspace_id}")
            components = DeveloperToolsGatewayComponents(
                gateway_id=gateway_id,
                workspace_id=workspace_id,
                registry=registry,
                runtime=runtime,
                read_config_snapshot=read_config_snapshot,
            )
            yield components
    finally:
        _restore_environment(node_environment)


@asynccontextmanager
async def developer_tools_gateway_for_workspace(
    workspace_root: Path,
    artifacts_dir: Path,
    gateway_port: int,
    backyard_home: Path,
    *,
    prepared_package_root: Path,
    read_config_snapshot: ConfigSnapshotReader | None = None,
    plugin_id: str,
    companion_plugin_ids: tuple[str, ...] = (),
) -> AsyncIterator[DeveloperToolsGateway]:
    """启动只负责插件代理的测试 Gateway，不创建或启动 Workspace Backend。

    Terminal/Browser 装具由真实 ConfigService 读取预置绑定；Debug 装具使用明确的
    Workspace 测试快照，因为产品绑定不得写入 mutable override。产品 CAS 写入口
    由 Gateway lifecycle 集成测试单独覆盖。
    """

    ensure_local_port_available(gateway_port, service_name="开发工具插件测试 Gateway")
    workspace_root = workspace_root.resolve(strict=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    backyard_home.mkdir(parents=True, exist_ok=True)
    project_root = Path.cwd().resolve()
    gateway_root = backyard_home / "state" / "gateway"
    gateway_id = load_or_create_gateway_id(gateway_root / "identity.json")
    workspace_id = load_or_create_workspace_id(workspace_root)
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    plugin_ids = frozenset((plugin_id, *companion_plugin_ids))
    if not plugin_ids <= DEVELOPER_TOOLS_PLUGIN_IDS:
        raise ValueError(f"测试 Gateway 仅支持这些插件：{sorted(DEVELOPER_TOOLS_PLUGIN_IDS)}")
    package_version = prepared_package_root.name
    backend_generation = uuid4().hex
    prepare_developer_tools_configuration(workspace_root, gateway_url, plugin_ids=plugin_ids,
        package_version=package_version)

    # get_gateway_root() 和插件子进程都必须看见这个隔离 Home。
    env_values = {
        "BACKYARD_HOME": str(backyard_home.resolve()),
        "BACKYARD_GATEWAY_URL": gateway_url,
        "BACKYARD_GATEWAY_ID": gateway_id,
        "BACKYARD_BACKEND_GENERATION": backend_generation,
        "BACKYARD_NODE_BIN": shutil.which("node") or "",
        "BACKYARD_PROJECT_ROOT": str(project_root),
    }
    if not env_values["BACKYARD_NODE_BIN"]:
        raise RuntimeError("开发工具插件测试需要 PATH 中存在 node")
    previous_environment = {key: os.environ.get(key) for key in (*env_values, "BACKYARD_GATEWAY_ROOT")}
    with ExitStack() as environment_cleanup:
        environment_cleanup.callback(_restore_environment, previous_environment)
        os.environ.update(env_values)
        os.environ.pop("BACKYARD_GATEWAY_ROOT", None)
        token_path = gateway_root / "credentials" / "local-token"
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text("local-dev-token\n", encoding="utf-8")
        token_path.chmod(0o600)
        token = get_gateway_local_token()
        # 同进程 Workspace 没有子进程句柄，依原装具分配的工作区与启动代次核验写入者。
        expected_workspace = workspace_id

        class InProcessRegistry(GatewayWorkspaceRegistry):
            def require_backend_writer(self, workspace_id: str, generation: str) -> None:
                if (workspace_id, generation) != (expected_workspace, backend_generation):
                    raise PermissionError("计量交接不属于当前测试工作区或 Backend 代次")

        registry = InProcessRegistry(
            storage_path=gateway_root / "developer-tools-test-registry.json",
            gateway_id=gateway_id,
        )
        registry.upsert(
            WorkspaceTarget(
                gateway_id=gateway_id,
                workspace_id=workspace_id,
                name="Developer tools test workspace",
                root_path=str(workspace_root),
                backend_url="http://127.0.0.1:1",
                connection_kind="local",
                owner="manual",
                managed=False,
                removable=False,
            ),
            activate=False,
        )
        app = FastAPI()
        app.include_router(provider_usage_router)
        async with AsyncExitStack() as resources:
            resources.callback(registry.close)
            server = uvicorn.Server(uvicorn.Config(
                app,
                host="127.0.0.1",
                port=gateway_port,
                log_level="warning",
                access_log=False,
                log_config=None,
                lifespan="off",
            ))
            server_task: asyncio.Task[None] | None = None

            async def stop_server() -> None:
                if server_task is not None:
                    server.should_exit = True
                    await asyncio.wait_for(server_task, timeout=10)

            snapshot_reader = read_config_snapshot or _read_config_service_snapshot
            if plugin_ids == frozenset({"debugging"}) and read_config_snapshot is None:
                snapshot_reader = lambda _root: _debug_plugin_snapshot(workspace_id, package_version)

            async with install_developer_tools_gateway_components(
                app=app,
                registry=registry,
                gateway_id=gateway_id,
                backyard_home=backyard_home,
                workspace_root=lambda _workspace_id: workspace_root,
                artifacts_dir=artifacts_dir,
                prepared_package_root=prepared_package_root,
                workspace_id=workspace_id,
                read_config_snapshot=snapshot_reader,
            ) as components:
                bindings = InProcessWorkspacePluginBindings(components, workspace_root, backend_generation)
                app.state.workspace_plugin_bindings = bindings
                startup = await bindings.refresh_startup(workspace_id, backend_generation)
                if startup.state != "ready":
                    raise RuntimeError(f"开发工具插件交接未就绪: {startup.error}")
                key = (DEVELOPER_TOOLS_PACKAGE_ID, plugin_id, workspace_id)
                slot = components.runtime.slots[key]
                if slot.receipt is None or slot.state != "ready":
                    raise RuntimeError(f"{plugin_id} 插件未 ready: {slot.error}")
                instance = slot.receipt.model_dump(mode="json", exclude={"log_sink"})
                instance_id = slot.receipt.instance_id
                client = httpx.AsyncClient(
                    base_url=gateway_url,
                    headers={"X-Local-Token": token},
                    timeout=30,
                    trust_env=False,
                )
                resources.push_async_callback(client.aclose)
                context = DeveloperToolsGatewayContext(workspace_root, artifacts_dir, backyard_home)
                owner_name = f"workspace-{plugin_id}"
                handle = DeveloperToolsGateway(
                    gateway_url=gateway_url,
                    gateway_id=gateway_id,
                    workspace_id=workspace_id,
                    workspace_headers={
                        "X-Local-Token": token,
                        "X-Backyard-Workspace-Id": workspace_id,
                        "X-Backyard-Resource-Owner": owner_name,
                    },
                    instance=instance,
                    client=client,
                    context=context,
                    logs_dir=backyard_home / "state" / "logs",
                    environment={**env_values, "BACKYARD_GATEWAY_LOCAL_TOKEN": token},
                    runtime=components.runtime,
                    binding=slot.binding,
                    revision=slot.revision,
                )
                server_task = asyncio.create_task(server.serve())
                resources.push_async_callback(stop_server)
                async with asyncio.timeout(10):
                    while not server.started:
                        if server_task.done():
                            await server_task
                        await asyncio.sleep(0.01)
                # 安装代理 router 后 Gateway app 在内存中已可用；yield 前确认真实 TCP listener。
                if plugin_id != "debugging":
                    async with httpx.AsyncClient(
                        base_url=gateway_url,
                        headers={"X-Local-Token": token},
                        params={"package_version": slot.binding.package_version, "workspace_id": workspace_id},
                        timeout=5,
                        trust_env=False,
                    ) as probe:
                        response = await probe.get(
                            f"/api/gateway/service-plugins/{slot.binding.package_id}/{plugin_id}"
                            f"/instances/{instance_id}/services/http/api/{'terminals' if plugin_id == 'terminal' else 'browsers'}",
                            headers={
                                "X-Backyard-Workspace-Id": workspace_id,
                                "X-Backyard-Resource-Owner": owner_name,
                            },
                        )
                        response.raise_for_status()
                yield handle


def _restore_environment(previous: dict[str, str | None]) -> None:
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
