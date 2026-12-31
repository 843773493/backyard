from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.runtime.network_proxy import ProxyRoutes
from app.services.infrastructure.config import ConfigSnapshot, build_config_snapshot
from app.services.infrastructure.config_service import ConfigService
from configs.inheritance import ConfigGraph
from configs.installer import install_user_configuration
from configs.network import DirectProxy


@pytest.fixture
def resource_http(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> Callable[[Callable[[httpx.Request], httpx.Response]], None]:
    """两类资源客户端共用 HTTPX 编解码，并隔离本地凭据。"""
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "home"))

    def install(handler: Callable[[httpx.Request], httpx.Response]) -> None:
        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
        monkeypatch.setattr("app.services.infrastructure.gateway_plugin_transport.AsyncClient", client)

    return install


@pytest.fixture
def direct_proxy_routes() -> ProxyRoutes:
    """模型单测显式使用直连出口，避免读取宿主机代理配置。"""
    return ProxyRoutes.from_configuration(DirectProxy())


@pytest.fixture
def provider_with_direct_network(direct_proxy_routes: ProxyRoutes):
    """准备已经完成网络解析的 Provider 输入。"""
    return {
        "network": {"proxy": {"mode": "direct"}},
        "proxy_environment": {},
        "proxy_routes": direct_proxy_routes,
    }


@pytest.fixture
def workspace_config_service(tmp_path: Path) -> ConfigService:
    """从正式安装器生成的隔离来源读取 Workspace 配置。"""
    install_user_configuration(config_root=tmp_path, profile="default")
    return ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=tmp_path / "workspace.jsonc",
    )


@pytest.fixture
def workspace_config_snapshots(tmp_path: Path, workspace_config_service: ConfigService):
    """以当前 Workspace 配置和来源图构造可变业务快照。"""
    base = workspace_config_service.get_snapshot()

    def build(
        payload: dict[str, object] | None = None,
        *,
        graph: ConfigGraph | None = None,
    ) -> ConfigSnapshot:
        selected_graph = graph or base.graph
        selected_graph.resolve_scope()
        return build_config_snapshot(
            deepcopy(base.to_dict() if payload is None else payload),
            graph=selected_graph,
            source_paths=tuple(selected_graph.source_locations.values()),
            schema_path=base.schema_path,
        )

    def changed() -> ConfigSnapshot:
        payload = base.to_dict()
        payload["context"]["source_messages"]["grouping"] = "separate"
        return build(payload)

    def service_for_document(document: dict[str, object], name: str) -> ConfigService:
        config_path = tmp_path / name
        config_path.write_text(json.dumps(document), encoding="utf-8")
        return ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    return SimpleNamespace(base=base, build=build, changed=changed, service_for_document=service_for_document)


class _TestSessionLifecycleGuard:
    def __init__(self) -> None:
        self.checked_session_ids: list[str] = []

    def __call__(self, session_id: str) -> None:
        prefix, separator, identity = session_id.partition("_")
        if prefix not in {"ses", "session"} or not separator or not identity:
            raise AssertionError(f"测试传入了无效的伪 Session identity: {session_id!r}")
        self.checked_session_ids.append(session_id)


@pytest.fixture
def session_lifecycle_guard() -> _TestSessionLifecycleGuard:
    """仅为 Job 显式端口单测校验伪 identity；真实 catalog 由集成装具保护。"""
    return _TestSessionLifecycleGuard()
