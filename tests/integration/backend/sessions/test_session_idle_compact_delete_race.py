from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from backyard_plugin_sdk.http import get_request_id
from fastapi import FastAPI

from app.agents.manual_compaction_checkpoint import ManualCompactionSnapshot
from app.api.deps import (
    get_context_compaction_service,
    get_job_service,
    get_session_service,
    verify_local_token,
)
from app.api.sessions import router as sessions_router
from app.core.job_event_bus import JobEventBus
from app.core.workspace_identity import bind_workspace_id
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.session import SessionDTO
from app.schemas.internal_v2.session_navigation.operations import (
    NavigationMutationEnqueueRequest,
)
from app.services.business.context_compaction_service import ContextCompactionService
from app.services.business.job.service import JobService, JobState
from app.services.business.session_navigation.operations_service import (
    local_navigation_scope,
)
from app.services.business.session_navigation.service import SessionCatalogService
from app.services.business.session_service import SessionService
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.orchestration.execution_queue import ExecutionQueueService
from tests.harness.python.run_context import TestRunContext
from tests.support.session_navigation.catalog_intents import create_catalog_intent
from tests.unit.core.catalog_workspace_helper import (
    CatalogWorkspaceContext,
    build_catalog_workspace,
)


class _ImmediateJobExecutor:
    async def run(self, job: JobState) -> str:
        del job
        return "done"


class _RecordingCheckpointAdapter:
    def __init__(self, workspace: CatalogWorkspaceContext) -> None:
        self.workspace = workspace
        self.load_calls = 0

    async def load_snapshot(self, owner: MutationIntentOwner) -> ManualCompactionSnapshot | None:
        assert self.workspace.resolver.main_thread_id(owner.session_id) == owner.thread_id
        self.load_calls += 1
        return None

class _CompactorProbe:
    def __init__(self) -> None:
        self.source_calls = 0
        self.request_calls = 0

    def source_item_ids(self, owner: MutationIntentOwner) -> tuple[str, ...]:
        del owner
        self.source_calls += 1
        raise AssertionError("空 checkpoint 不应读取压缩范围")

    async def request(self, owner: MutationIntentOwner, *, agent_id: str,
                      model_plan: dict[str, object], item_ids: tuple[str, ...], manual: bool) -> None:
        del owner, agent_id, model_plan, item_ids, manual
        self.request_calls += 1
        raise AssertionError("空 checkpoint 不应登记后台压缩")


@dataclass(slots=True)
class _Harness:
    workspace: CatalogWorkspaceContext
    client: httpx.AsyncClient
    session_service: SessionService
    job_service: JobService
    catalog_service: SessionCatalogService
    checkpoint_adapter: _RecordingCheckpointAdapter
    compactor: _CompactorProbe


@pytest.fixture
async def harness() -> AsyncIterator[_Harness]:
    run_context = TestRunContext.from_test_file(Path(__file__))
    if run_context.workspace_root.exists():
        shutil.rmtree(run_context.workspace_root)
    workspace = build_catalog_workspace(run_context.output_root)
    bind_workspace_id(workspace.workspace_root, workspace.workspace_id)
    session_service = SessionService(
        config_service=ConfigService(),
        trace_event_store=TraceEventStore(sessions_dir=workspace.sessions_root),
        workspace_id=workspace.workspace_id,
        path_resolver=workspace.resolver,
        creation_service=workspace.creation_service,

    )
    job_service = JobService(
        job_event_bus=JobEventBus(),
        job_executor=_ImmediateJobExecutor(),
        session_lifecycle_guard=session_service.assert_session_active,
        execution_queue_service=ExecutionQueueService(
            sessions_dir=workspace.sessions_root,
            owner=RolloutCheckpointSaver(sessions_dir=workspace.sessions_root),
            input_reader=lambda _: pytest.fail("空队列不应读取消息正文"),
        ),
    )
    catalog_service = SessionCatalogService(
        session_service=session_service,
        job_service=job_service,
    )
    checkpoint_adapter = _RecordingCheckpointAdapter(workspace)
    compactor = _CompactorProbe()
    compaction_service = ContextCompactionService(
        checkpoint_adapter=checkpoint_adapter,
        job_service=job_service,
        session_service=session_service,
        summarization_compactor=compactor,
    )

    api = FastAPI()
    api.include_router(sessions_router, prefix="/api/v1")
    api.dependency_overrides[verify_local_token] = lambda: "test-local-token"
    api.dependency_overrides[get_request_id] = lambda: "test-request-id"
    api.dependency_overrides[get_session_service] = lambda: session_service
    api.dependency_overrides[get_job_service] = lambda: job_service
    api.dependency_overrides[get_context_compaction_service] = lambda: (
        compaction_service
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://session-idle-delete-race.test",
        timeout=10,
    ) as client:
        try:
            yield _Harness(
                workspace=workspace,
                client=client,
                session_service=session_service,
                job_service=job_service,
                catalog_service=catalog_service,
                checkpoint_adapter=checkpoint_adapter,
                compactor=compactor,
            )
        finally:
            workspace.close()


@pytest.mark.asyncio
async def test_active_compaction_and_missing_session_keep_their_api_contracts(
    harness: _Harness,
) -> None:
    session_id = await harness.workspace.create_session(
        "可压缩会话",
        current_model_plan_id="default",
    )

    compact = await harness.client.post(f"/api/v1/sessions/{session_id}/compact")
    missing = await harness.client.post(
        "/api/v1/sessions/ses_00000000000070008000000000000000/compact"
    )

    assert compact.status_code == 200, compact.text
    assert compact.json()["data"]["status"] == "skipped"
    assert missing.status_code == 404, missing.text
    assert harness.checkpoint_adapter.load_calls == 1
    assert harness.compactor.source_calls == harness.compactor.request_calls == 0


@pytest.mark.asyncio
async def test_compaction_during_real_delete_returns_conflict_before_checkpoint_reads(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = await harness.workspace.create_session(
        "删除排空中的会话",
        current_model_plan_id="default",
    )
    drain_started = asyncio.Event()
    continue_drain = asyncio.Event()
    session_get_calls = 0
    original_get = harness.session_service.get

    async def record_session_get(current_session_id: str) -> SessionDTO:
        nonlocal session_get_calls
        session_get_calls += 1
        return await original_get(current_session_id)

    async def hold_delete_drain(current_session_id: str) -> None:
        assert current_session_id == session_id
        assert harness.workspace.node(session_id).state == "deleting"
        drain_started.set()
        await continue_drain.wait()

    monkeypatch.setattr(harness.session_service, "get", record_session_get)
    harness.workspace.delete_service.set_session_drain_callback(hold_delete_drain)
    catalog = harness.catalog_service
    scope = local_navigation_scope(catalog.workspace_id)
    intent = create_catalog_intent(
        catalog,
        "delete_session",
        target_node_id=session_id,
    )
    await catalog.operations.start()
    try:
        await catalog.operations.enqueue(
            NavigationMutationEnqueueRequest(intents=[intent]),
            scope,
        )
        await asyncio.wait_for(drain_started.wait(), timeout=3)
        assert (session_id, None) in harness.job_service._closed_scopes

        compact = await harness.client.post(
            f"/api/v1/sessions/{session_id}/compact"
        )

        assert compact.status_code == 409, compact.text
        assert compact.json()["detail"]["code"] == "session_deletion_pending"
        assert session_get_calls == 0
        assert harness.checkpoint_adapter.load_calls == 0
        assert harness.compactor.source_calls == harness.compactor.request_calls == 0
        continue_drain.set()
        receipt = await catalog.operations.await_terminal(
            intent.client_operation_id,
            scope,
        )
        assert receipt.state == "committed", receipt.error_detail
        for _ in range(300):
            try:
                harness.workspace.node(session_id)
            except KeyError:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("删除 operation committed 后未完成物理 settlement")
    finally:
        continue_drain.set()
        await catalog.operations.stop()
    with pytest.raises(KeyError):
        harness.workspace.node(session_id)
