"""资源被操作占用时仍可从真实消息切点 Fork，重试不触及运行实例。"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app import main
from app.abstractions.workspace_resources import ResourceKind
from app.container import AppContainer
from app.schemas.internal_v2.session import SessionCreateRequest
from app.core.resource_uri import resource_display_uri
from tests.integration.backend.sessions.fork_execution_source import (
    fork_execution_message as fork_execution_message,  # noqa: PLC0414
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
async def test_public_fork_keeps_uri_without_acquiring_runtime_lock(
    production_fork_container: AppContainer,
    live_resource_transport_factory, fork_execution_message, inprocess_model_replay,
    kind: ResourceKind,
) -> None:
    context = _production_fork_context(production_fork_container)
    source = await production_fork_container.session_service.create(SessionCreateRequest(title="资源 URI 切点"))
    external = live_resource_transport_factory(production_fork_container, kind)
    owner, resource = await _create_fork_live_resource(production_fork_container, kind, source.session_id)
    rid = str(resource["resource_id"])
    gateway = "gateway_6c8b2f9317a5a2c6c4569958b1e23d84"
    uri = resource_display_uri(
        scope="workspace", scope_id=source.workspace_id, kind=kind, gateway_authority=gateway,
        tail_segments=(rid,) if kind == "terminal" else (rid, "tabs", resource["active_page_id"]),
    )
    await fork_execution_message(production_fork_container, source.session_id, content=uri, gateway_id=gateway)
    _, controller = inprocess_model_replay
    calls = controller.transport.call_count
    base = f"/api/v1/sessions/{source.session_id}"
    async with main.lifespan(main.app) as _main_lifespan_state, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://workspace",
        headers={"X-Local-Token": "local-dev-token", "X-Backyard-Workspace-Id": source.workspace_id,
                 "X-Backyard-Gateway-Id": gateway,
                 "X-Request-ID": "fork-live-deadline"},
    ) as client:
        await _main_lifespan_state["after_http_startup"]()
        before = owner._store.path.read_bytes()
        async with owner._resource_lock(rid), asyncio.timeout(25):
            point = await client.get(base + "/fork-source-point", params={"mode": "full_rollout_copy"})
            assert point.status_code == 200, point.text
            assert "live_resources" not in point.json()["data"]
            request = await _fork_request(context, source.session_id, creation_kind="new_session_main", mode="full_rollout_copy")
            targets = set()
            for _ in range(2):
                response = await client.post(base + "/fork-context", json=request.model_dump(mode="json"))
                assert response.status_code == 200, response.text
                assert response.headers["X-Request-ID"] == response.json()["request_id"] == "fork-live-deadline"
                result = response.json()["data"]
                assert not result["resources"]
                targets.add((result["session"]["session_id"], result["thread_id"]))
            (sid, tid), = targets
            history = await client.get(f"/api/v1/sessions/{sid}/messages", params={"thread_id": tid})
            assert history.status_code == 200, history.text
            assert [item["content"] for item in history.json()["data"]["items"] if item["role"] == "user"].count(uri) == 1
        assert owner._store.path.read_bytes() == before
        assert not owner._leases.leases_for_resource(rid)
        assert external.creates == 1 and external.revisions == []
        assert controller.transport.call_count == calls
