"""版本化目录的无凭据获取、冻结预览、CAS 采用与恢复。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from app.services.infrastructure.compaction_policy import (
    CatalogConflictError,
    CatalogFetchError,
    CompactionPolicyOwner,
    EndpointIdentity,
    TrustedCatalogSource,
)


def _catalog(endpoint: EndpointIdentity, *, revision: str = "remote-1", prepare: float = 0.70):
    return {
        "format_version": 1,
        "policy_contract_version": "context-compaction-v1",
        "revision": revision,
        "defaults": {
            "prepare_fraction": 0.80,
            "apply_fraction": 0.90,
            "output_reservation_tokens": 16_384,
        },
        "entries": [{
            "entry_id": "verified-endpoint",
            "match": endpoint.model_dump(mode="json"),
            "policy": {
                "prepare_fraction": prepare,
                "apply_fraction": 0.88,
                "output_reservation_tokens": 32_768,
            },
        }],
    }


def _source() -> TrustedCatalogSource:
    return TrustedCatalogSource(
        source_id="official",
        url="https://catalog.example.test/compaction-policy.json",
    )


async def _client(handler: Callable[[httpx.Request], httpx.Response]):
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer must-not-leak"},
        cookies={"private": "must-not-leak"},
    )


async def test_offline_default_never_fetches_and_unknown_source_fails_explicitly(
    policy_workspace: Path,
) -> None:
    with CompactionPolicyOwner(policy_workspace) as owner:
        assert owner.trusted_catalog_available is False
        assert owner.trusted_source_ids == ()
        assert owner.catalog_state().source == "builtin"
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: pytest.fail("离线 owner 不得自动请求网络")
            )
        ) as client:
            with pytest.raises(ValueError, match="未配置受信"):
                await owner.fetch_catalog("missing", client=client)


async def test_fetch_preview_adopt_restore_and_restart(
    policy_workspace: Path,
    endpoint: EndpointIdentity,
) -> None:
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert "authorization" not in request.headers
        assert "cookie" not in request.headers
        assert request.content == b""
        return httpx.Response(200, json=_catalog(endpoint))

    with CompactionPolicyOwner(
        policy_workspace,
        trusted_sources=(_source(),),
    ) as owner:
        async with await _client(respond) as client:
            fetched = await owner.fetch_catalog("official", client=client)
        assert len(requests) == 1
        preview = owner.preview_catalog(
            fetched.preview_id,
            endpoints=(endpoint,),
            explicit_apply=0.92,
        )
        assert preview.revision == "remote-1"
        assert len(preview.matches) == 1
        assert preview.matches[0].effective_apply_fraction == 0.92
        adopted = owner.adopt_catalog(
            fetched.preview_id,
            expected_revision=fetched.revision,
            expected_content_hash=fetched.content_hash,
            expected_match_hash=preview.match_hash,
        )
        assert adopted.source == "catalog"
        resolved = owner.resolve(
            foreground=endpoint,
            summarizer=endpoint,
            explicit_apply=0.92,
            output_hard_limit_tokens=65_536,
        )
        assert resolved.source.source == "catalog"
        assert resolved.source.entry_id == "verified-endpoint"
        assert resolved.policy.prepare_fraction == 0.70
        assert resolved.policy.apply_fraction == 0.92
        assert resolved.output_for("chunk").reservation_tokens == 32_768
    with CompactionPolicyOwner(
        policy_workspace,
        trusted_sources=(_source(),),
    ) as reopened:
        assert reopened.catalog_state().revision == "remote-1"
        persisted = reopened.resolve(
            foreground=endpoint,
            summarizer=endpoint,
            explicit_apply=None,
            output_hard_limit_tokens=65_536,
        )
        assert persisted.policy.apply_fraction == 0.88
        restored = reopened.restore_builtin()
        assert restored.source == "builtin"
        assert restored.generation == 2
        builtin = reopened.resolve(
            foreground=endpoint,
            summarizer=endpoint,
            explicit_apply=0.92,
            output_hard_limit_tokens=65_536,
        )
        assert builtin.source.source == "builtin"
        assert builtin.policy.prepare_fraction == 0.80
        assert builtin.policy.apply_fraction == 0.92
        assert persisted.source.source == "catalog"


async def test_same_revision_content_conflict_keeps_previous_preview(
    policy_workspace: Path,
    endpoint: EndpointIdentity,
) -> None:
    payloads = iter((
        _catalog(endpoint, revision="fixed", prepare=0.70),
        _catalog(endpoint, revision="fixed", prepare=0.68),
    ))
    with CompactionPolicyOwner(
        policy_workspace,
        trusted_sources=(_source(),),
    ) as owner:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=next(payloads))
            )
        ) as client:
            first = await owner.fetch_catalog("official", client=client)
            with pytest.raises(CatalogConflictError, match="不同内容"):
                await owner.fetch_catalog("official", client=client)
        preview = owner.preview_catalog(
            first.preview_id,
            endpoints=(endpoint,),
            explicit_apply=None,
        )
        assert preview.matches[0].prepare_fraction == 0.70


async def test_failed_refresh_and_stale_cas_never_replace_adopted_catalog(
    policy_workspace: Path,
    endpoint: EndpointIdentity,
) -> None:
    with CompactionPolicyOwner(
        policy_workspace,
        trusted_sources=(_source(),),
    ) as owner:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=_catalog(endpoint))
            )
        ) as client:
            fetched = await owner.fetch_catalog("official", client=client)
        preview = owner.preview_catalog(
            fetched.preview_id,
            endpoints=(endpoint,),
            explicit_apply=None,
        )
        with pytest.raises(CatalogConflictError):
            owner.adopt_catalog(
                fetched.preview_id,
                expected_revision="stale",
                expected_content_hash=fetched.content_hash,
                expected_match_hash=preview.match_hash,
            )
        owner.adopt_catalog(
            fetched.preview_id,
            expected_revision=fetched.revision,
            expected_content_hash=fetched.content_hash,
            expected_match_hash=preview.match_hash,
        )
        before = owner.catalog_state()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(503, text="provider secret in body")
            )
        ) as client:
            with pytest.raises(CatalogFetchError, match="HTTP 200"):
                await owner.fetch_catalog("official", client=client)
        assert owner.catalog_state() == before


async def test_catalog_matches_verified_endpoint_not_same_name_proxy(
    policy_workspace: Path,
    endpoint: EndpointIdentity,
) -> None:
    proxy = EndpointIdentity.from_api_base(
        provider_id=endpoint.provider_id,
        model_id=endpoint.model_id,
        protocol=endpoint.protocol,
        api_base="https://proxy.example.test/v1",
        capability_generation=endpoint.capability_generation,
        prompt_contract_version=endpoint.prompt_contract_version,
        deployment_id=endpoint.deployment_id,
    )
    with CompactionPolicyOwner(
        policy_workspace,
        trusted_sources=(_source(),),
    ) as owner:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=_catalog(endpoint))
            )
        ) as client:
            fetched = await owner.fetch_catalog("official", client=client)
        preview = owner.preview_catalog(
            fetched.preview_id,
            endpoints=(proxy,),
            explicit_apply=None,
        )
        assert preview.matches == ()
        owner.adopt_catalog(
            fetched.preview_id,
            expected_revision=fetched.revision,
            expected_content_hash=fetched.content_hash,
            expected_match_hash=preview.match_hash,
        )
        resolved = owner.resolve(
            foreground=proxy,
            summarizer=proxy,
            explicit_apply=None,
            output_hard_limit_tokens=65_536,
        )
        assert resolved.source.source == "builtin"
        assert resolved.policy.prepare_fraction == 0.80


@pytest.mark.parametrize(
    "url",
    [
        "http://catalog.example.test/policy.json",
        "https://user:password@catalog.example.test/policy.json",
        "https://catalog.example.test/policy.json?token=secret",
        "https://catalog.example.test/policy.json#fragment",
    ],
)
def test_trusted_catalog_source_requires_credential_free_https(url: str) -> None:
    with pytest.raises(ValidationError):
        TrustedCatalogSource(source_id="bad", url=url)


async def test_catalog_schema_rejects_extra_behavior_fields(
    policy_workspace: Path,
    endpoint: EndpointIdentity,
) -> None:
    invalid = _catalog(endpoint)
    invalid["request_parameters"] = {"max_output_tokens": 65_536}
    with CompactionPolicyOwner(
        policy_workspace,
        trusted_sources=(_source(),),
    ) as owner:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=invalid)
            )
        ) as client:
            with pytest.raises(ValidationError):
                await owner.fetch_catalog("official", client=client)
