"""压缩策略目录业务入口的快照、预览和换代合同。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from threading import RLock
from types import SimpleNamespace

import httpx
import pytest

from app.runtime.network_proxy import ProxyRoutes
from app.runtime.provider_model import compaction_endpoint
from app.schemas.internal_v2.compaction_policy import (
    CompactionCatalogAdoptRequest,
)
from app.services.business.compaction_policy_catalog_service import (
    CompactionCatalogSourceUnavailableError,
    CompactionPolicyCatalogService,
)
from app.services.infrastructure.compaction_policy import (
    CatalogConflictError,
    CompactionPolicyOwner,
    EndpointIdentity,
    TrustedCatalogSource,
)


def _model(*, model_id: str = "summary") -> dict[str, object]:
    return {
        "provider_id": "provider-a",
        "model_id": model_id,
        "model": "summary-model",
        "endpoint": "https://models.example.test/v1",
        "custom_llm_provider": "openai",
        "api_mode": {
            "protocol": "responses",
            "streaming": False,
            "model_info": {"context_window": 100_000},
            "supports_reasoning": {},
        },
        "request_options": {"parameters": {"max_output_tokens": 32_768}},
    }


def _catalog(endpoint: EndpointIdentity) -> dict[str, object]:
    return {
        "format_version": 1,
        "policy_contract_version": "context-compaction-v1",
        "revision": "catalog-2026-11",
        "defaults": {
            "prepare_fraction": 0.80,
            "apply_fraction": 0.90,
            "output_reservation_tokens": 16_384,
        },
        "entries": [{
            "entry_id": "verified-summary",
            "match": endpoint.model_dump(mode="json"),
            "policy": {
                "prepare_fraction": 0.72,
                "apply_fraction": 0.88,
                "output_reservation_tokens": 32_768,
            },
        }],
    }


class _Config:
    def __init__(self, models: list[dict[str, object]], apply: float | None) -> None:
        self.publication_lock = RLock()
        self.models = models
        self.apply = apply
        self.snapshot = object()
        self.resolved_snapshots: list[object] = []

    def get_active_snapshot(self) -> object:
        return self.snapshot

    @contextmanager
    def use_snapshot(self, snapshot: object) -> Iterator[None]:
        assert snapshot is self.snapshot
        yield

    def list_llm_models(self) -> list[dict[str, object]]:
        return self.models

    def get_compaction_apply_override(self) -> float | None:
        return self.apply

    async def resolve_workspace_proxy_routes(
        self,
        *,
        snapshot: object,
    ) -> ProxyRoutes:
        self.resolved_snapshots.append(snapshot)
        return ProxyRoutes(())


class _EventStore:
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    def append_config_event(self, **event: object) -> None:
        self.events.append(event)


@pytest.fixture
def catalog_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


@pytest.fixture
def endpoint_model() -> tuple[dict[str, object], EndpointIdentity]:
    model = _model()
    endpoint = compaction_endpoint(model, invocation_purpose="compaction")
    assert endpoint is not None
    return model, endpoint


def _service(
    owner: CompactionPolicyOwner,
    config: _Config,
    events: _EventStore,
    handler,
) -> CompactionPolicyCatalogService:
    @asynccontextmanager
    async def client_factory(_routes: ProxyRoutes) -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            headers={"Authorization": "Bearer must-not-leak"},
            cookies={"private": "must-not-leak"},
        ) as client:
            yield client

    return CompactionPolicyCatalogService(
        owner=owner,
        config_service=config,  # type: ignore[arg-type]
        workspace_activity_service=SimpleNamespace(store=events),  # type: ignore[arg-type]
        client_factory=client_factory,
    )


def test_status_deduplicates_endpoint_identity_and_reports_offline_source(
    catalog_workspace: Path,
    endpoint_model: tuple[dict[str, object], EndpointIdentity],
) -> None:
    model, _ = endpoint_model
    config = _Config([model, dict(model)], 0.93)
    events = _EventStore()
    with CompactionPolicyOwner(catalog_workspace) as owner:
        service = _service(
            owner,
            config,
            events,
            lambda _: pytest.fail("读取离线状态不得访问网络"),
        )
        status = service.status()

    assert status.remote_available is False
    assert status.trusted_source_ids == []
    assert status.state.source == "builtin"
    assert status.explicit_apply_fraction == 0.93
    assert status.verifiable_endpoint_count == 1
    assert events.events == []


async def test_fetch_preview_adopt_restore_uses_current_snapshot_and_exact_event(
    catalog_workspace: Path,
    endpoint_model: tuple[dict[str, object], EndpointIdentity],
) -> None:
    model, endpoint = endpoint_model
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "GET"
        assert request.url == httpx.URL(
            "https://catalog.example.test/compaction-policy.json"
        )
        assert "authorization" not in request.headers
        assert "cookie" not in request.headers
        assert request.content == b""
        return httpx.Response(200, json=_catalog(endpoint))

    config = _Config([model, dict(model)], 0.93)
    events = _EventStore()
    source = TrustedCatalogSource(
        source_id="official",
        url="https://catalog.example.test/compaction-policy.json",
    )
    with CompactionPolicyOwner(
        catalog_workspace,
        trusted_sources=(source,),
    ) as owner:
        service = _service(owner, config, events, respond)
        fetched = await service.fetch("official")
        preview = service.preview(fetched.preview_id)
        assert len(preview.matches) == 1
        assert preview.matches[0].provider_id == "provider-a"
        assert preview.matches[0].model_id == "summary"
        assert preview.matches[0].protocol == "responses"
        assert preview.matches[0].prepare_fraction == 0.72
        assert preview.matches[0].catalog_apply_fraction == 0.88
        assert preview.matches[0].effective_apply_fraction == 0.93
        assert preview.matches[0].output_reservation_tokens == 32_768

        adopted = service.adopt(CompactionCatalogAdoptRequest(
            preview_id=preview.preview_id,
            expected_revision=preview.revision,
            expected_content_hash=preview.content_hash,
            expected_match_hash=preview.match_hash,
        ))
        repeated = service.adopt(CompactionCatalogAdoptRequest(
            preview_id=preview.preview_id,
            expected_revision=preview.revision,
            expected_content_hash=preview.content_hash,
            expected_match_hash=preview.match_hash,
        ))
        restored = service.restore_builtin()
        repeated_restore = service.restore_builtin()

    assert len(requests) == 1
    assert config.resolved_snapshots == [config.snapshot]
    assert adopted.changed is True
    assert adopted.status.state.source == "catalog"
    assert repeated.changed is False
    assert restored.changed is True
    assert restored.status.state.source == "builtin"
    assert repeated_restore.changed is False
    assert events.events == [
        {
            "event_id": "config:compaction-policy-catalog:1",
            "config_domain": "workspace",
            "candidate_id": None,
            "attempt_id": None,
            "apply_id": None,
            "idempotency_key": None,
            "commit_revision": None,
            "active_revision": None,
            "pending_revision": None,
            "source": "compaction-policy-catalog",
            "result": "unchanged",
            "activation_scope": "next_job",
            "changed_paths": ("/context/compaction",),
        },
        {
            "event_id": "config:compaction-policy-catalog:2",
            "config_domain": "workspace",
            "candidate_id": None,
            "attempt_id": None,
            "apply_id": None,
            "idempotency_key": None,
            "commit_revision": None,
            "active_revision": None,
            "pending_revision": None,
            "source": "compaction-policy-catalog",
            "result": "unchanged",
            "activation_scope": "next_job",
            "changed_paths": ("/context/compaction",),
        },
    ]


async def test_adopt_rejects_preview_after_explicit_apply_changes(
    catalog_workspace: Path,
    endpoint_model: tuple[dict[str, object], EndpointIdentity],
) -> None:
    model, endpoint = endpoint_model
    config = _Config([model], 0.91)
    events = _EventStore()
    source = TrustedCatalogSource(
        source_id="official",
        url="https://catalog.example.test/compaction-policy.json",
    )
    with CompactionPolicyOwner(
        catalog_workspace,
        trusted_sources=(source,),
    ) as owner:
        service = _service(
            owner,
            config,
            events,
            lambda _: httpx.Response(200, json=_catalog(endpoint)),
        )
        fetched = await service.fetch("official")
        preview = service.preview(fetched.preview_id)
        config.apply = 0.94

        with pytest.raises(CatalogConflictError, match="失效"):
            service.adopt(CompactionCatalogAdoptRequest(
                preview_id=preview.preview_id,
                expected_revision=preview.revision,
                expected_content_hash=preview.content_hash,
                expected_match_hash=preview.match_hash,
            ))

    assert events.events == []


async def test_fetch_requires_configured_trusted_source(
    catalog_workspace: Path,
    endpoint_model: tuple[dict[str, object], EndpointIdentity],
) -> None:
    model, _ = endpoint_model
    events = _EventStore()
    with CompactionPolicyOwner(catalog_workspace) as owner:
        service = _service(
            owner,
            _Config([model], None),
            events,
            lambda _: pytest.fail("未配置来源不得访问网络"),
        )
        with pytest.raises(CompactionCatalogSourceUnavailableError, match="未配置受信"):
            await service.fetch("official")
