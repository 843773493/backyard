"""旧的运行资源附加选择必须在创建目标之前拒绝。"""

from __future__ import annotations

import httpx
import pytest

from app import main
from app.abstractions.workspace_resources import ResourceKind
from app.container import AppContainer
from app.schemas.internal_v2.session import SessionDTO
from tests.integration.backend.sessions.fork_execution_source import (
    fork_execution_message as fork_execution_message,  # noqa: PLC0414
)
from tests.integration.backend.sessions.fork_execution_source import (
    fork_execution_source as fork_execution_source,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_rollout_fork_modes import (
    _create_fork_live_resource,
    _fork_request,
    _production_fork_context,
)
from tests.integration.backend.sessions.test_rollout_fork_modes import (
    fork_gateway_request_context as fork_gateway_request_context,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_rollout_fork_modes import (
    live_resource_transport_factory as live_resource_transport_factory,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_rollout_fork_modes import (
    production_fork_container as production_fork_container,  # noqa: PLC0414
)


@pytest.mark.parametrize("kind", ["terminal", "browser"])
async def test_public_fork_rejects_live_resource_choice_before_publication(
    production_fork_container: AppContainer, fork_execution_source: SessionDTO,
    live_resource_transport_factory, kind: ResourceKind,
) -> None:
    context = _production_fork_context(production_fork_container)
    source = fork_execution_source
    external = live_resource_transport_factory(production_fork_container, kind)
    owner, resource = await _create_fork_live_resource(production_fork_container, kind, source.session_id)
    request = await _fork_request(context, source.session_id, creation_kind="new_session_main", mode="full_rollout_copy")
    key = context.forks._creation_key(request.idempotency_key)
    catalog = context.sessions.path_resolver.catalog_store
    payload = request.model_dump(mode="json")
    payload["resources"] = [{"action": "reuse_reference", "owner_reference": {
        "kind": kind, "resource_id": resource["resource_id"], "workspace_id": source.workspace_id,
        "expected_revision": resource["owner_revision"],
    }}]
    async with main.lifespan(main.app) as state, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://workspace",
        headers={"X-Local-Token": "local-dev-token", "X-Backyard-Workspace-Id": source.workspace_id,
                 "X-Backyard-Gateway-Id": "gateway_6c8b2f9317a5a2c6c4569958b1e23d84"},
    ) as client:
        await state["after_http_startup"]()
        before = owner._store.path.read_bytes()
        response = await client.post(f"/api/v1/sessions/{source.session_id}/fork-context", json=payload)
        assert response.status_code == 422, response.text
        assert {issue["type"] for issue in response.json()["detail"]} == {"missing", "extra_forbidden"}
        assert "resource_uri" in response.text and resource["resource_id"] not in response.text
        with pytest.raises(KeyError):
            catalog.get_creation_record(key)
        assert owner._store.path.read_bytes() == before
        assert external.creates == 1 and external.revisions == []
