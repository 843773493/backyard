"""Fork 只恢复会话上下文，工作区调试配置保持原有身份和归属。"""

from __future__ import annotations

import httpx
from fastapi import FastAPI

from app.api import sessions
from app.container import AppContainer
from app.core.execution_identity import get_current_gateway_id
from app.core.trace_middleware import TraceMiddleware
from app.schemas.internal_v2.node_debug import NodeDebugConfigurationDraftRequest
from app.schemas.internal_v2.session import SessionCreateRequest
from tests.integration.backend.sessions.fork_execution_source import (
    fork_execution_message,
)
from tests.integration.backend.sessions.test_rollout_fork_modes import (
    _fork_request,
    _main_thread_node,
    _production_fork_context,
    fork_gateway_request_context,
    production_fork_container,
)

__all__ = ["fork_execution_message", "fork_gateway_request_context", "production_fork_container"]


async def test_public_fork_preserves_shared_debug_configuration(
    production_fork_container: AppContainer, fork_execution_message,
) -> None:
    container = production_fork_container
    context = _production_fork_context(container)
    source = await container.session_service.create(SessionCreateRequest(title="调试工作区中的会话"))
    await fork_execution_message(container, source.session_id, content="生成可恢复来源")
    (container.workspace_root / "app.mjs").write_text("console.log('debug-fork');\n")
    service = container.node_debug_service
    configuration = service.create_workspace_configuration(NodeDebugConfigurationDraftRequest(
        name="共享方案", script_path="app.mjs", breakpoints=[{"path": "app.mjs", "line": 1}],
    ))
    request = await _fork_request(context, source.session_id, creation_kind="new_session_main", mode="full_rollout_copy")
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.include_router(sessions.router, prefix="/api/v1")
    app.dependency_overrides[sessions.verify_local_token] = lambda: "test-local-token"
    app.dependency_overrides[sessions.get_session_context_fork_service] = lambda: container.session_context_fork_service
    headers = {"X-Backyard-Gateway-Id": get_current_gateway_id()}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://workspace", headers=headers) as client:
        response = await client.post(f"/api/v1/sessions/{source.session_id}/fork-context", json=request.model_dump(mode="json"))
    assert response.status_code == 200, response.text
    result = response.json()["data"]
    target_session = result["session"]["session_id"]
    assert target_session != source.session_id
    assert context.saver._storage.storage.read_items(target_session, result["thread_id"])
    assert not (_main_thread_node(context, target_session) / "debug/node").exists()
    assert service.list_workspace_configurations() == [configuration]
