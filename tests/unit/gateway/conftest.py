"""Gateway 单元测试通过 fixture 显式装配完整 Backend 合同。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import httpx
import pytest
from boxteam_plugin_sdk.logging_contract import load_runtime_log_contract

from app.core.logging_layout import get_runtime_log_root
from app.gateway.config import GatewayConfig
from app.gateway.control.catalog_search import GatewaySessionCatalogSearchService
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.federation.policy import FederationPolicyStore
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.runtime.consumer_protocol import (
    GatewayRuntimeConsumerApplyResult,
    GatewayRuntimeConsumerStage,
    GatewayRuntimeHealthProof,
)
from app.gateway.runtime.controller import GatewayWorkspaceRuntimeController
from app.gateway.runtime.external_http import GatewayExternalHTTPTransport
from app.gateway.runtime.service_plugins.runtime import GatewayPluginRuntime
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.runtime_proof import GatewayRuntimeConfigConsumers

if TYPE_CHECKING:
    from tests.support.gateway_managed_backends import ManagedBackendGraph


@pytest.fixture
def managed_backend_factory() -> Callable[..., ManagedBackendGraph]:
    from tests.support.gateway_managed_backends import backend_graph

    return backend_graph


@pytest.fixture
def runtime_apply_result_factory():
    def create(rollback: Callable[[], Awaitable[None]]) -> GatewayRuntimeConsumerApplyResult:
        proof = GatewayRuntimeHealthProof("fixture-consumer", "fixture-generation", "healthy", {})
        return GatewayRuntimeConsumerApplyResult(
            stages=(GatewayRuntimeConsumerStage(
                consumer_id=proof.consumer_id, generation=proof.generation,
                prepare=lambda: None, apply=lambda: None, health=lambda: proof,
                promote=lambda: None, rollback=rollback,
            ),),
            proofs=(proof,),
        )
    return create


GATEWAY_ID = "gateway_00000000000040008000000000000001"
WORKSPACE_A = "00000000-0000-4000-8000-000000000001"
WORKSPACE_B = "00000000-0000-4000-8000-000000000002"
WORKSPACE_SHARED = "00000000-0000-4000-8000-000000000003"


@pytest.fixture
def diagnostic_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[GatewayWorkspaceRegistry]:
    monkeypatch.setenv("BOXTEAM_HOME", str(tmp_path / "home"))
    launcher = tmp_path / "explicit-launcher.log"
    launcher.write_text("launcher sharedword\n", encoding="utf-8")
    monkeypatch.setenv("BOXTEAM_SERVICE_LOG_PATH", str(launcher))
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json", gateway_id=GATEWAY_ID)
    for workspace_id, name, port in ((WORKSPACE_A, "A", 41001), (WORKSPACE_B, "B", 41002), (WORKSPACE_SHARED, "C", 41001)):
        registry.upsert(WorkspaceTarget(
            gateway_id=GATEWAY_ID, workspace_id=workspace_id, name=name, root_path=str(tmp_path / name),
            backend_url=f"http://127.0.0.1:{port}", connection_kind="local", managed=True,
        ), activate=False)
    contract, root = load_runtime_log_contract(), get_runtime_log_root()
    for role, port, text in (
        ("backend", 41001, "only-a sharedword 😀needle needle\n"),
        ("backend", 41002, "only-b sharedword\n"),
        ("gateway", None, "only-g sharedword\n"),
    ):
        path = contract.path_for(root, role, port)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    yield registry
    registry.close()


@pytest.fixture
def runtime_config_consumers_factory(tmp_path: Path):
    """热应用测试使用显式 owner；目录同步循环的存活由测试直接控制。"""
    with ExitStack() as resources:
        def create(
            *, config: GatewayConfig,
            read_snapshot: Callable[[], GatewayConfig],
            write_snapshot: Callable[[GatewayConfig], None],
            state_store: GatewayStateStore | None = None,
            federation_policy: FederationPolicyStore | None = None,
        ) -> GatewayRuntimeConfigConsumers:
            if state_store is None:
                state_store = resources.enter_context(GatewayStateStore(path=tmp_path / "runtime-config.sqlite"))
            registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "runtime-registry.json", gateway_id=GATEWAY_ID)
            resources.callback(registry.close)
            catalog = GatewaySessionCatalogSearchService(
                registry=registry, http_client=Mock(spec=httpx.AsyncClient),
                cache_dir=tmp_path / "runtime-catalog", gateway_id=GATEWAY_ID,
                refresh_interval_seconds=config.session_catalog_refresh_interval_seconds,
                max_concurrency=config.session_catalog_max_concurrency,
                request_timeout_seconds=config.session_catalog_request_timeout_seconds,
            )
            catalog._task = Mock(done=Mock(return_value=False))
            return GatewayRuntimeConfigConsumers(
                registry=registry, state_store=state_store,
                external_http=Mock(spec=GatewayExternalHTTPTransport),
                service_plugins=Mock(spec=GatewayPluginRuntime),
                skill_sources=Mock(spec=GatewaySkillSourceOwner),
                catalog=catalog,
                controller=GatewayWorkspaceRuntimeController(
                    registry=registry, project_root=tmp_path, log_dir=tmp_path / "logs",
                    health_request_timeout_seconds=config.gateway_process_health_request_timeout_seconds,
                    health_poll_interval_seconds=config.gateway_process_health_poll_interval_seconds,
                ),
                federation_policy=federation_policy if federation_policy is not None else FederationPolicyStore(initial={}),
                read_snapshot=read_snapshot, write_snapshot=write_snapshot,
            )

        yield create
