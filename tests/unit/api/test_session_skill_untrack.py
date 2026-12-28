"""POST /sessions/{session_id}/threads/{thread_id}/skills/untrack 测试。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.deps import get_session_skill_untrack_service
from app.api.sessions import router, untrack_session_skill
from app.core.trace_middleware import TraceMiddleware
from app.core.workspace_identity import load_or_create_workspace_id
from app.schemas.internal_v2.session import (
    SessionCreateRequest,
    SessionSkillUntrackRequest,
    SessionSkillUntrackResultDTO,
)
from app.services.business.session_service import SessionService
from app.services.business.session_skill_untrack import (
    SessionSkillUntrackService,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceDescriptor,
    ContextSourceManager,
    SkillCatalogActivationSnapshot,
    SkillCatalogBinding,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.delta import (
    source_content_hash,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from tests.unit.core.catalog_workspace_helper import build_catalog_workspace
from tests.unit.services.infrastructure.rollout_context.conftest import SourceSealCase

SKILL_NAME = "debugging"
SKILL_CONTENT = "v1\n"


@pytest.mark.parametrize("uri", [
    None,
    "backyard://workspace/ws-dangling/resources/skills/debugging/SKILL.md",
    "backyard://gateway/gateway-missing/resources/skills/debugging/references/%E4%B8%AD%20note.md",
])
def test_untrack_response_preserves_nullable_and_dangling_uri_bytes(uri: str | None) -> None:
    result = SessionSkillUntrackResultDTO(
        session_id="ses_019bef80066f7038ae8e88ccb2e5e2ea", thread_id="thr_00000000400070008000000000000002",
        name=SKILL_NAME, mode="untrack", status="loaded", display_uri=uri,
    )
    assert result.model_dump(mode="json")["display_uri"] == uri


@pytest.mark.parametrize("uri", ["/private/skills/debugging/SKILL.md", r"C:\private\skills\SKILL.md", r"\\host\share\SKILL.md"])
def test_untrack_api_rejects_internal_path_response_with_request_identity(uri: str) -> None:
    class InvalidReceiptService:
        async def untrack(self, *, session_id: str, thread_id: str, name: str) -> SessionSkillUntrackResultDTO:
            return SessionSkillUntrackResultDTO(
                session_id=session_id, thread_id=thread_id, name=name, mode="untrack", status="loaded",
                display_uri=uri,
            )

    application = FastAPI()
    application.add_middleware(TraceMiddleware)
    application.include_router(router, prefix="/api/v1")
    application.dependency_overrides[get_session_skill_untrack_service] = InvalidReceiptService
    with TestClient(application, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/sessions/ses_019bef80066f7038ae8e88ccb2e5e2ea/threads/thr_00000000400070008000000000000002/skills/untrack",
            json={"name": SKILL_NAME},
            headers={"X-Local-Token": "local-dev-token", "X-Request-ID": "req-untrack-invalid-output"},
        )
    assert response.status_code == 500, response.text
    assert response.json()["request_id"] == response.headers["X-Request-ID"] == "req-untrack-invalid-output"
    message = response.json()["message"]
    assert "error=ValidationError" in message and "['display_uri']" in message
    assert response.json()["data"] is None
    assert uri not in response.text and "SKILL.md" not in response.text and "input_value" not in response.text


@pytest.fixture()
def workspace(tmp_path: Path):
    ws = build_catalog_workspace(tmp_path, workspace_id=load_or_create_workspace_id(tmp_path / "workspace"))
    yield ws
    ws.close()


@pytest.fixture()
def sessions_root(workspace) -> Path:
    return workspace.sessions_root


@pytest.fixture()
def session_service(sessions_root: Path, workspace, saver: RolloutCheckpointSaver) -> SessionService:
    return SessionService(
        config_service=ConfigService(),
        trace_event_store=TraceEventStore(sessions_dir=sessions_root),
        workspace_id=workspace.workspace_id,
        path_resolver=workspace.resolver,
        creation_service=workspace.creation_service,

    )


@pytest.fixture()
def saver(sessions_root: Path) -> RolloutCheckpointSaver:
    return RolloutCheckpointSaver(sessions_root)


@pytest.fixture()
def session_skill_untrack_service(
    saver: RolloutCheckpointSaver,
    session_service: SessionService,
) -> SessionSkillUntrackService:
    return SessionSkillUntrackService(
        checkpointer=saver,
        session_service=session_service,
    )


def _descriptor() -> ContextSourceDescriptor:
    # internal_locator 指向不存在的文件：证明 untrack 不读取 source。
    return ContextSourceDescriptor(
        source_id="skill:debugging",
        source_kind="skill",
        name=SKILL_NAME,
        description="调试工作流",
        internal_locator="/.bkyd/skills/debugging/SKILL.md",
    )


def _snapshot() -> SkillCatalogActivationSnapshot:
    return SkillCatalogActivationSnapshot(
        catalog_revision="sha256:test-catalog",
        entries={
            SKILL_NAME: SkillCatalogBinding(
                name=SKILL_NAME,
                resource_id="skill-entry:test:debugging:activation",
                entry_identity="skill-entry:test:debugging",
                display_uri="backyard://workspace/test/resources/skills/debugging/SKILL.md",
                activation_revision=source_content_hash(SKILL_CONTENT),
                body=SKILL_CONTENT,
            )
        },
    )


@pytest.fixture
async def tracked_skill_session(
    session_service: SessionService,
    saver: RolloutCheckpointSaver,
    frozen_provider_wire: Callable[[str, str], dict[str, object]],
    frozen_provider_activation: Callable[..., dict[str, object]],
) -> tuple[str, ContextSourceOwnerKey]:
    session = await session_service.create(
        SessionCreateRequest(title="untrack 测试")
    )
    owner = ContextSourceOwnerKey(
        session_id=session.session_id,
        thread_id=session_service.path_resolver.main_thread_id(session.session_id),
    )
    manager = ContextSourceManager(owner=owner, control_state_port=saver)
    manager.register(_descriptor())
    manager.install_skill_activation_snapshot(_snapshot())
    manager.load_skill(SKILL_NAME, mode="tracked")
    batch = manager.prepare_pending()
    assert batch is not None
    accepted = saver.accept_turn(
        owner.session_id, thread_id=owner.thread_id,
        accepted_ingress_id="skill-api-ingress",
        acceptance_idempotency_key="skill-api-accept",
        job_id="skill-api-job",
        admission_idempotency_key="skill-api-admission",
        payload="API untrack 前真实 seal",
    )
    SourceSealCase(saver, owner, accepted, frozen_provider_wire, frozen_provider_activation).seal(manager)
    return session.session_id, owner


async def test_untrack_success_persists_frozen_state_without_reading_source(
    session_skill_untrack_service: SessionSkillUntrackService,
    saver: RolloutCheckpointSaver,
    tracked_skill_session: tuple[str, ContextSourceOwnerKey],
) -> None:
    session_id, owner = tracked_skill_session

    result = await session_skill_untrack_service.untrack(
        session_id=session_id,
        thread_id=owner.thread_id,
        name=SKILL_NAME,
    )

    assert result.session_id == session_id
    assert result.thread_id == owner.thread_id
    assert result.status == "loaded"
    assert result.tracked is False
    assert result.queued is False
    assert result.error is None
    # 恢复 registration 不携带 descriptor：display_uri 返回 None，不伪造 URI。
    assert result.display_uri is None
    assert result.revision is not None
    (stored,) = saver.load_context_source_control_states(owner)
    assert stored.tracking_status == "untracked"


async def test_untrack_not_tracked_is_deterministic_and_zero_state_change(
    session_skill_untrack_service: SessionSkillUntrackService,
    saver: RolloutCheckpointSaver,
    tracked_skill_session: tuple[str, ContextSourceOwnerKey],
) -> None:
    session_id, owner = tracked_skill_session
    first = await session_skill_untrack_service.untrack(
        session_id=session_id, thread_id=owner.thread_id, name=SKILL_NAME
    )
    assert first.status == "loaded"
    (tracked_state,) = saver.load_context_source_control_states(owner)
    revision_before = tracked_state.state_revision

    second = await session_skill_untrack_service.untrack(
        session_id=session_id, thread_id=owner.thread_id, name=SKILL_NAME
    )

    assert second.status == "not_tracked"
    assert second.tracked is False
    assert second.error is None
    (stored_after,) = saver.load_context_source_control_states(owner)
    assert stored_after.state_revision == revision_before


async def test_untrack_api_handler_maps_unknown_thread_to_404(
    session_skill_untrack_service: SessionSkillUntrackService,
    tracked_skill_session: tuple[str, ContextSourceOwnerKey],
) -> None:
    session_id, _owner = tracked_skill_session

    with pytest.raises(HTTPException) as raised:
        await untrack_session_skill(
            session_id,
            "thr_019c5facabc37e5c89a5c9584ed39862",
            SessionSkillUntrackRequest(name=SKILL_NAME),
            _="local",
            request_id="req_untrack",
            skill_untrack_service=session_skill_untrack_service,
        )

    assert raised.value.status_code == 404


def test_untrack_api_http_envelope_auth_and_success(
    saver: RolloutCheckpointSaver,
    session_skill_untrack_service: SessionSkillUntrackService,
    tracked_skill_session: tuple[str, ContextSourceOwnerKey],
) -> None:
    session_id, owner = tracked_skill_session
    (before,) = saver.load_context_source_control_states(owner)
    url = (
        f"/api/v1/sessions/{session_id}/threads/{owner.thread_id}/skills/untrack"
    )
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_session_skill_untrack_service] = lambda: session_skill_untrack_service
    try:
        with TestClient(app) as client:
            unauthorized = client.post(url, json={"name": SKILL_NAME})
            assert unauthorized.status_code == 401
            (after_unauthorized,) = saver.load_context_source_control_states(owner)
            assert after_unauthorized.state_revision == before.state_revision

            authorized = client.post(
                url,
                json={"name": SKILL_NAME},
                headers={"X-Local-Token": "local-dev-token"},
            )
    finally:
        app.dependency_overrides.clear()

    assert authorized.status_code == 200
    body = authorized.json()
    assert body["code"] == 0
    assert body["request_id"] == authorized.headers["X-Request-ID"]
    data = body["data"]
    assert data["status"] == "loaded"
    assert data["tracked"] is False
    assert data["mode"] == "untrack"
    assert data["error"] is None
    (after,) = saver.load_context_source_control_states(owner)
    assert after.tracking_status == "untracked"
