"""压缩策略目录 HTTP 适配层的路径、信封和错误映射。"""

from __future__ import annotations

import httpx
import pytest
from backyard_plugin_sdk.http import get_request_id
from fastapi import FastAPI
from pydantic import ValidationError

from app.api.compaction_policy import router
from app.api.deps import get_compaction_policy_catalog_service, verify_local_token
from app.schemas.internal_v2.compaction_policy import (
    CompactionCatalogAdoptRequest,
    CompactionCatalogFetchDTO,
    CompactionCatalogFetchRequest,
    CompactionCatalogMutationDTO,
    CompactionCatalogPreviewDTO,
    CompactionCatalogPreviewRequest,
    CompactionCatalogStateDTO,
    CompactionCatalogStatusDTO,
)
from app.services.business.compaction_policy_catalog_service import (
    CompactionCatalogRemoteError,
    CompactionCatalogSourceUnavailableError,
)
from app.services.infrastructure.compaction_policy import CatalogConflictError

DIGEST = "a" * 64


def _status() -> CompactionCatalogStatusDTO:
    return CompactionCatalogStatusDTO(
        state=CompactionCatalogStateDTO(
            generation=0,
            source="builtin",
            source_id="builtin",
            revision="builtin-v1",
            content_hash=DIGEST,
        ),
        trusted_source_ids=["official"],
        remote_available=True,
        explicit_apply_fraction=0.91,
        verifiable_endpoint_count=1,
    )


class _Service:
    fetch_error: Exception | None = None
    preview_error: Exception | None = None
    adopt_error: Exception | None = None

    def status(self) -> CompactionCatalogStatusDTO:
        return _status()

    async def fetch(self, source_id: str) -> CompactionCatalogFetchDTO:
        if self.fetch_error:
            raise self.fetch_error
        return CompactionCatalogFetchDTO(
            preview_id=DIGEST,
            source_id=source_id,
            revision="catalog-v1",
            content_hash=DIGEST,
            fetched_at="2026-11-30T00:00:00Z",
        )

    def preview(self, preview_id: str) -> CompactionCatalogPreviewDTO:
        if self.preview_error:
            raise self.preview_error
        return CompactionCatalogPreviewDTO(
            preview_id=preview_id,
            source_id="official",
            revision="catalog-v1",
            content_hash=DIGEST,
            match_hash=DIGEST,
            matches=[],
            fetched_at="2026-11-30T00:00:00Z",
        )

    def adopt(
        self,
        _request: CompactionCatalogAdoptRequest,
    ) -> CompactionCatalogMutationDTO:
        if self.adopt_error:
            raise self.adopt_error
        return CompactionCatalogMutationDTO(status=_status(), changed=True)

    def restore_builtin(self) -> CompactionCatalogMutationDTO:
        return CompactionCatalogMutationDTO(status=_status(), changed=False)


@pytest.fixture
def service() -> _Service:
    return _Service()


@pytest.fixture
async def client(service: _Service):
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[verify_local_token] = lambda: "test-token"
    app.dependency_overrides[get_request_id] = lambda: "req-catalog"
    app.dependency_overrides[get_compaction_policy_catalog_service] = lambda: service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as value:
        yield value


async def test_catalog_routes_return_exact_envelopes_and_paths(
    client: httpx.AsyncClient,
) -> None:
    status = await client.get("/api/v1/config/compaction/catalog")
    fetched = await client.post(
        "/api/v1/config/compaction/catalog/fetch",
        json={"source_id": "official"},
    )
    preview = await client.post(
        "/api/v1/config/compaction/catalog/preview",
        json={"preview_id": DIGEST},
    )
    adopted = await client.post(
        "/api/v1/config/compaction/catalog/adopt",
        json={
            "preview_id": DIGEST,
            "expected_revision": "catalog-v1",
            "expected_content_hash": DIGEST,
            "expected_match_hash": DIGEST,
        },
    )
    restored = await client.post(
        "/api/v1/config/compaction/catalog/restore",
    )

    assert [response.status_code for response in (
        status, fetched, preview, adopted, restored,
    )] == [200, 200, 200, 200, 200]
    assert all(
        response.json()["request_id"] == "req-catalog"
        for response in (status, fetched, preview, adopted, restored)
    )
    assert fetched.json()["data"]["source_id"] == "official"
    assert adopted.json()["data"]["changed"] is True
    assert restored.json()["data"]["changed"] is False


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        (CompactionCatalogSourceUnavailableError("未配置"), 400),
        (KeyError("来源不受信"), 404),
        (CatalogConflictError("revision 冲突"), 409),
        (CompactionCatalogRemoteError("远端格式无效"), 502),
    ],
)
async def test_fetch_errors_are_mapped_without_false_success(
    client: httpx.AsyncClient,
    service: _Service,
    error: Exception,
    status_code: int,
) -> None:
    service.fetch_error = error
    response = await client.post(
        "/api/v1/config/compaction/catalog/fetch",
        json={"source_id": "official"},
    )
    assert response.status_code == status_code


async def test_preview_and_adopt_conflicts_return_409(
    client: httpx.AsyncClient,
    service: _Service,
) -> None:
    service.preview_error = CatalogConflictError("preview 失效")
    preview = await client.post(
        "/api/v1/config/compaction/catalog/preview",
        json={"preview_id": DIGEST},
    )
    service.adopt_error = CatalogConflictError("adopt 失效")
    adopt = await client.post(
        "/api/v1/config/compaction/catalog/adopt",
        json={
            "preview_id": DIGEST,
            "expected_revision": "catalog-v1",
            "expected_content_hash": DIGEST,
            "expected_match_hash": DIGEST,
        },
    )
    assert preview.status_code == 409
    assert adopt.status_code == 409


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (CompactionCatalogFetchRequest, {
            "source_id": "official",
            "url": "https://untrusted.example.test/catalog.json",
        }),
        (CompactionCatalogPreviewRequest, {
            "preview_id": DIGEST,
            "endpoints": [{"provider_id": "secret"}],
        }),
        (CompactionCatalogAdoptRequest, {
            "preview_id": DIGEST,
            "expected_revision": "catalog-v1",
            "expected_content_hash": DIGEST,
            "expected_match_hash": DIGEST,
            "apply_fraction": 0.99,
        }),
    ],
)
def test_requests_reject_network_target_endpoint_and_fraction(
    model,
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(payload)


async def test_request_validation_is_422(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post(
        "/api/v1/config/compaction/catalog/fetch",
        json={
            "source_id": "official",
            "url": "https://untrusted.example.test/catalog.json",
        },
    )
    assert response.status_code == 422
