"""GET /sessions/{session_id}/child-threads API 适配层单元测试。

沿用 tests/unit/api 既有规范：优先直接调用公开处理函数断言错误映射，
并用进程内 TestClient 验证一次真实 HTTP 封套契约；
不启动真实 Workspace 后端进程，文件系统使用 pytest 临时目录。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from shutil import rmtree

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
    compute_capability_profile_hash,
)
from app.api.deps import (
    get_session_service,
    get_thread_residency_tracker,
    get_tool_approval_service,
)
from app.api.sessions import list_session_child_threads, router
from app.core import session_control_store
from app.core.path_utils import SessionCatalogComponents, workspace_context
from app.core.trace_middleware import TraceMiddleware
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.execution_admission import (
    InternalExecutionIntent,
    TurnExecutionIdentity,
    TurnExecutionInterrupt,
)
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.business.session_service import SessionService
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.mapping.itemized.thread_seed import frozen_thread_seed
from app.services.orchestration.execution_step.approval import ToolApprovalService
from app.services.orchestration.owner_thread_creation_factory import (
    OwnerThreadCreationFactory,
)
from app.services.orchestration.thread_residency import ThreadResidencyTracker
from tests.unit.core.catalog_workspace_helper import build_catalog_workspace

SUBAGENT_TYPE = "general-purpose"


@pytest.fixture()
def catalog_workspace_context(tmp_path: Path):
    with build_catalog_workspace(tmp_path, workspace_id=load_or_create_workspace_id(tmp_path / "workspace")) as context:
        components = SessionCatalogComponents(context.sessions_root, context.resolver, context.creation_service)
        with workspace_context(context.workspace_id, context.workspace_root, session_catalog=components):
            yield context


@pytest.fixture()
def session_service(catalog_workspace_context) -> SessionService:
    return SessionService(
        config_service=ConfigService(),
        trace_event_store=TraceEventStore(
            sessions_dir=catalog_workspace_context.sessions_root
        ),
        workspace_id=catalog_workspace_context.workspace_id,
        path_resolver=catalog_workspace_context.resolver,
        creation_service=catalog_workspace_context.creation_service,
    )


@pytest.fixture
def approvals() -> ToolApprovalService:
    return ToolApprovalService()


@pytest.fixture
def thread_residency_tracker() -> ThreadResidencyTracker:
    return ThreadResidencyTracker()


@pytest.fixture
def checkpoint_saver(catalog_workspace_context) -> RolloutCheckpointSaver:
    return RolloutCheckpointSaver(catalog_workspace_context.sessions_root)


@pytest.fixture
def owner_thread_creation_factory(
    catalog_workspace_context,
) -> OwnerThreadCreationFactory:
    owner_factory = OwnerThreadCreationFactory(
        sessions_root=catalog_workspace_context.sessions_root,
        workspace_id=catalog_workspace_context.workspace_id,
        path_resolver=catalog_workspace_context.resolver,
    )
    return owner_factory


async def _seed_child_thread(
    session_service: SessionService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    checkpoint_saver: RolloutCheckpointSaver,
    parent_session_id: str,
    parent_thread_id: str,
    *,
    key: str,
    delegation_id: str,
    admit_execution: bool = True,
) -> tuple[str, Path]:
    """经真实 child owner 发布 locator，再提交未 bound 的内部 admission。"""
    capability_profile = dict(DEEP_AGENT_CAPABILITY_PROFILE)
    capability_profile["thread_role"] = "child"
    graph_binding = {
        "graph_id": DEEP_AGENT_GRAPH_BINDING.graph_id,
        "graph_revision": DEEP_AGENT_GRAPH_BINDING.graph_revision,
        "graph_schema_hash": DEEP_AGENT_GRAPH_BINDING.graph_schema_hash,
        "capability_profile_hash": compute_capability_profile_hash(
            capability_profile=capability_profile
        ),
    }
    task_reference = {
        "parent_session_id": parent_session_id,
        "parent_thread_id": parent_thread_id,
        "delegation_id": delegation_id,
    }
    with owner_thread_creation_factory.for_owner_session(parent_session_id) as owner:
        created = await owner.create(
            idempotency_key=key,
            session_id=parent_session_id,
            thread_id=None,
            delegation_id=delegation_id,
            initial_state="running",
            session_metadata={
                "graph_binding": graph_binding,
                "capability_profile": capability_profile,
                "task_seed": {
                    "description": "分析",
                    "display_title": "分析 child",
                    "subagent_type": SUBAGENT_TYPE,
                    "gateway_id": None,
                    "request_id": None,
                },
                "task_reference": task_reference,
            },
            artifact_manifest={},
        )
        record = owner.control_store.get_thread_creation_record(key)
        frozen = frozen_thread_seed(record)
        intent = owner.control_store.get_initial_execution_intent(key)
        owner.control_store.validate_initial_execution_readiness(intent)
        assert created.execution_binding_id == intent.execution_binding_id
        assert created.frozen_job_id == intent.job_id
        binding = InternalExecutionIntent(
            message_id=f"seed-{intent.execution_binding_id}",
            execution_id=intent.execution_binding_id,
            admission_idempotency_key=intent.admission_idempotency_key,
            input_reference_json=json.dumps(
                frozen.reference,
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
        if admit_execution:
            checkpoint_saver.admit_internal_execution(
                parent_session_id,
                thread_id=created.child_thread_id,
                job_id=created.frozen_job_id,
                intent=binding,
                message=None,
            )
        assert owner.control_store.get_initial_execution_intent(key).state == "pending"
        final_dir = session_service.path_resolver.resolve_thread_node(
            parent_session_id, created.child_thread_id
        )
        assert final_dir.is_dir()
        return created.child_thread_id, final_dir


async def _seed_parent_with_child_thread(
    session_service: SessionService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    checkpoint_saver: RolloutCheckpointSaver,
    *,
    admit_execution: bool = True,
) -> tuple[str, str, Path]:
    parent_session = await session_service.create(SessionCreateRequest(title="父会话"))
    parent_thread_id = await session_service.resolve_main_thread(
        parent_session.session_id
    )
    thread_id, final_dir = await _seed_child_thread(
        session_service,
        owner_thread_creation_factory,
        checkpoint_saver,
        parent_session.session_id,
        parent_thread_id,
        key="child-api-published",
        delegation_id="del_" + "b" * 32,
        admit_execution=admit_execution,
    )
    return parent_session.session_id, thread_id, final_dir


async def test_child_thread_directory_does_not_take_a_sqlite_write_lock(
    session_service: SessionService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    thread_residency_tracker: ThreadResidencyTracker,
    approvals: ToolApprovalService,
    checkpoint_saver: RolloutCheckpointSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id, thread_id, _ = await _seed_parent_with_child_thread(
        session_service, owner_thread_creation_factory, checkpoint_saver,
    )
    monkeypatch.setattr(session_control_store, "SQLITE_BUSY_TIMEOUT_MS", 50)
    database = session_service.path_resolver.resolve_session_control_path(session_id)
    with sqlite3.connect(database) as writer:
        writer.execute("BEGIN IMMEDIATE")
        response = await list_session_child_threads(
            session_id, _="local", request_id="req_child_threads_with_writer",
            session_service=session_service, residency_tracker=thread_residency_tracker, approvals=approvals,
        )
        assert response.data is not None
        assert [item.thread_id for item in response.data.items] == [thread_id]


async def test_child_threads_api_returns_thread_payload(
    session_service: SessionService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    thread_residency_tracker: ThreadResidencyTracker,
    approvals: ToolApprovalService,
    checkpoint_saver: RolloutCheckpointSaver,
) -> None:
    parent_session_id, thread_id, _final_dir = await _seed_parent_with_child_thread(
        session_service, owner_thread_creation_factory, checkpoint_saver
    )

    response = await list_session_child_threads(
        parent_session_id,
        _="local",
        request_id="req_child_threads",
        session_service=session_service,
        residency_tracker=thread_residency_tracker,
        approvals=approvals,
    )

    assert response.data is not None
    assert response.request_id == "req_child_threads"
    data = response.data
    assert data.parent_session_id == parent_session_id
    assert data.total == 1
    assert "teams" not in data.model_dump()
    assert len(data.items) == 1
    item = data.items[0]
    assert item.thread_id == thread_id
    assert item.title == "分析 child"
    assert item.subagent_type == SUBAGENT_TYPE
    assert item.activity.status == "pending"
    assert item.report_execution_id is not None
    assert item.report_status is None
    assert item.created_at is not None
    assert item.runtime is not None
    assert item.runtime.residency == "cold"
    assert item.runtime.blockers == []


async def test_child_threads_api_maps_missing_parent_to_404(
    session_service: SessionService,
    thread_residency_tracker: ThreadResidencyTracker,
    approvals: ToolApprovalService,
    checkpoint_saver: RolloutCheckpointSaver,
) -> None:
    with pytest.raises(HTTPException) as raised:
        await list_session_child_threads(
            "ses_019000000000700080000000000000ff",
            _="local",
            request_id="req_child_threads",
            session_service=session_service,
            residency_tracker=thread_residency_tracker,
            approvals=approvals,
        )

    assert raised.value.status_code == 404
    assert "ses_019000000000700080000000000000ff" in str(raised.value.detail)


def test_child_threads_api_http_envelope_and_auth(
    session_service: SessionService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    thread_residency_tracker: ThreadResidencyTracker,
    approvals: ToolApprovalService,
    checkpoint_saver: RolloutCheckpointSaver,
) -> None:
    parent_session_id, thread_id, _final_dir = asyncio.run(
        _seed_parent_with_child_thread(
            session_service, owner_thread_creation_factory, checkpoint_saver
        )
    )
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_session_service] = lambda: session_service
    app.dependency_overrides[get_thread_residency_tracker] = lambda: (
        thread_residency_tracker
    )
    app.dependency_overrides[get_tool_approval_service] = lambda: approvals
    try:
        with TestClient(app) as client:
            unauthorized = client.get(
                f"/api/v1/sessions/{parent_session_id}/child-threads"
            )
            assert unauthorized.status_code == 401

            authorized = client.get(
                f"/api/v1/sessions/{parent_session_id}/child-threads",
                headers={"X-Local-Token": "local-dev-token"},
            )
    finally:
        app.dependency_overrides.clear()

    assert authorized.status_code == 200
    assert authorized.headers["X-Request-ID"]
    body = authorized.json()
    assert body["code"] == 0
    assert body["request_id"] == authorized.headers["X-Request-ID"]
    data = body["data"]
    assert data["parent_session_id"] == parent_session_id
    assert data["total"] == 1
    assert "teams" not in data
    assert data["items"][0]["thread_id"] == thread_id
    assert {"role", "collaboration_state"}.isdisjoint(data["items"][0])
    assert data["items"][0]["activity"]["status"] == "pending"
    assert data["items"][0]["report_execution_id"]
    assert data["items"][0]["report_status"] is None
    assert data["items"][0]["runtime"]["residency"] == "cold"
    assert "session_id" not in data["items"][0]


def test_child_thread_missing_directory_http_keeps_identity_without_native_path(
    session_service: SessionService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    thread_residency_tracker: ThreadResidencyTracker,
    approvals: ToolApprovalService,
    checkpoint_saver: RolloutCheckpointSaver,
) -> None:
    session_id, thread_id, directory = asyncio.run(
        _seed_parent_with_child_thread(
            session_service, owner_thread_creation_factory, checkpoint_saver
        )
    )
    rmtree(directory)
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_session_service] = lambda: session_service
    app.dependency_overrides[get_thread_residency_tracker] = lambda: (
        thread_residency_tracker
    )
    app.dependency_overrides[get_tool_approval_service] = lambda: approvals
    with TestClient(app) as client:
        response = client.get(
            f"/api/v1/sessions/{session_id}/child-threads",
            headers={
                "X-Local-Token": "local-dev-token",
                "X-Request-ID": "missing-child-native-path",
            },
        )
    assert response.status_code == 409
    assert "冻结 locator 缺失或不是普通目录" in response.json()["detail"]
    assert session_id in response.text and thread_id in response.text
    assert str(directory) not in response.text
    assert str(session_service._path_resolver.sessions_root) not in response.text
    assert response.headers["X-Request-ID"] == "missing-child-native-path"
    assert not directory.exists()


@pytest.mark.asyncio
async def test_child_threads_api_missing_published_locator_fails_closed(
    session_service: SessionService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    thread_residency_tracker: ThreadResidencyTracker,
    approvals: ToolApprovalService,
    checkpoint_saver: RolloutCheckpointSaver,
) -> None:
    parent_session_id, _thread_id, final_dir = await _seed_parent_with_child_thread(
        session_service, owner_thread_creation_factory, checkpoint_saver
    )
    rmtree(final_dir)

    with pytest.raises(HTTPException) as raised:
        await list_session_child_threads(
            parent_session_id,
            _="local",
            request_id="req_child_threads_missing_locator",
            session_service=session_service,
            residency_tracker=thread_residency_tracker,
            approvals=approvals,
        )

    assert raised.value.status_code == 409
    assert "冻结 locator 缺失或不是普通目录" in str(raised.value.detail)
    assert parent_session_id in str(raised.value.detail)
    assert _thread_id in str(raised.value.detail)
    assert str(final_dir) not in str(raised.value.detail)
    assert str(session_service._path_resolver.sessions_root) not in str(
        raised.value.detail
    )


@pytest.mark.asyncio
async def test_child_threads_pending_read_does_not_materialize_rollout(
    session_service: SessionService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    thread_residency_tracker: ThreadResidencyTracker,
    approvals: ToolApprovalService,
    checkpoint_saver: RolloutCheckpointSaver,
) -> None:
    parent_id, thread_id, final_dir = await _seed_parent_with_child_thread(
        session_service,
        owner_thread_creation_factory,
        checkpoint_saver,
        admit_execution=False,
    )
    assert final_dir.is_dir()
    rollout_root = checkpoint_saver._storage.storage.root(
        parent_id, thread_id=thread_id
    )
    assert not rollout_root.exists()

    response = await list_session_child_threads(
        parent_id,
        _="local",
        request_id="req_cold_child_no_rollout",
        session_service=session_service,
        residency_tracker=thread_residency_tracker,
        approvals=approvals,
    )
    assert len(response.data.items) == 1
    item = response.data.items[0]
    assert item.thread_id == thread_id
    assert item.activity.status == "pending"
    assert item.report_execution_id is not None
    assert item.report_status is None
    assert item.runtime.residency == "cold"
    assert not rollout_root.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_read", [False, True])
async def test_child_thread_report_read_blocks_real_delete_until_response_is_complete(
    cancel_read: bool,
    catalog_workspace_context,
    session_service: SessionService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    thread_residency_tracker: ThreadResidencyTracker,
    approvals: ToolApprovalService,
    checkpoint_saver: RolloutCheckpointSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_id, thread_id, final_dir = await _seed_parent_with_child_thread(
        session_service, owner_thread_creation_factory, checkpoint_saver
    )
    with owner_thread_creation_factory.for_owner_session(parent_id) as thread_owner:
        control = thread_owner.control_store
        intent = control.claim_initial_execution_intent(
            "child-api-published",
            claim_owner="report-race",
            claim_generation=1,
        )
        control.mark_initial_execution_bound(
            intent.admission_idempotency_key,
            execution_binding_id=intent.execution_binding_id,
            job_id=intent.job_id,
            claim_owner="report-race",
            claim_generation=1,
        )
    main_thread_id = await session_service.resolve_main_thread(parent_id)
    delete_attempted, delete_admitted = asyncio.Event(), asyncio.Event()
    original_exclusive = catalog_workspace_context.delete_service._session_gate.exclusive

    @asynccontextmanager
    async def observe_delete_admission(session_id):
        delete_attempted.set()
        async with original_exclusive(session_id):
            delete_admitted.set()
            yield

    from app.services.business import session_service as directory_owner

    original_outcome = directory_owner.read_directory_states
    report_reads = []
    report_started = asyncio.Event()
    resume_report = threading.Event()
    loop = asyncio.get_running_loop()

    def read_report(connection, children):
        assert not delete_admitted.is_set()
        assert final_dir.is_dir()
        report_reads.append((parent_id, children))
        loop.call_soon_threadsafe(report_started.set)
        if not resume_report.wait(timeout=3):
            raise TimeoutError("测试报告读取屏障未释放")
        assert not delete_admitted.is_set()
        assert final_dir.is_dir()
        return original_outcome(connection, children)

    monkeypatch.setattr(
        catalog_workspace_context.delete_service._session_gate,
        "exclusive",
        observe_delete_admission,
    )
    monkeypatch.setattr(directory_owner, "read_directory_states", read_report)
    query = asyncio.create_task(
        list_session_child_threads(
            parent_id,
            _="local",
            request_id="req_child_delete_race",
            session_service=session_service,
            residency_tracker=thread_residency_tracker,
            approvals=approvals,
        )
    )
    delete = None
    try:
        await asyncio.wait_for(report_started.wait(), timeout=3)
        delete = asyncio.create_task(
            catalog_workspace_context.delete_service.delete(
                idempotency_key="child-report-delete-race",
                root_node_id=parent_id,
            )
        )
        await asyncio.wait_for(delete_attempted.wait(), timeout=3)
        assert not delete_admitted.is_set()
        assert catalog_workspace_context.node(parent_id).state == "deleting"
        if cancel_read:
            query.cancel()
        # 磁盘读取未结束时事件循环仍可前进；取消不能提前放行删除。
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(query), timeout=0.05)
        assert not delete_admitted.is_set()
        resume_report.set()
        if cancel_read:
            with pytest.raises(asyncio.CancelledError):
                await query
        else:
            response = await asyncio.wait_for(query, timeout=3)
            assert response.data.items[0].admission_state == "bound"
        assert report_reads == [(parent_id, {thread_id: intent.execution_binding_id, main_thread_id: None})]
        await asyncio.wait_for(delete, timeout=3)
        assert delete_admitted.is_set()
        assert not final_dir.exists()
        with pytest.raises(KeyError):
            catalog_workspace_context.node(parent_id)
    finally:
        resume_report.set()
        for task in (query, delete):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (query, delete) if task is not None),
            return_exceptions=True,
        )


async def test_directory_batch_reads_only_requested_indexes_and_tracks_main_pause(
    session_service: SessionService, owner_thread_creation_factory: OwnerThreadCreationFactory,
    thread_residency_tracker: ThreadResidencyTracker, checkpoint_saver: RolloutCheckpointSaver,
    approvals: ToolApprovalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import aclosing

    from app.core.identifier import create_prefixed_id

    session, child, _ = await _seed_parent_with_child_thread(
        session_service, owner_thread_creation_factory, checkpoint_saver, admit_execution=False,
    )
    main = await session_service.resolve_main_thread(session)
    missing = create_prefixed_id("thr")
    touched = []
    storage = checkpoint_saver._storage.storage
    original = storage._connect

    def read(thread_id, *args, **kwargs):
        touched.append(thread_id)
        return original(thread_id, *args, **kwargs)

    monkeypatch.setattr(storage, "_connect", read)

    async def directory(**options):
        response = await list_session_child_threads(
            session, _="local", request_id="directory", session_service=session_service,
            residency_tracker=thread_residency_tracker, approvals=approvals, **options,
        )
        return response.data

    async with aclosing(session_service.session_control_changes(session, directory="child_threads")) as stream:
        initial = await anext(stream)
        baseline = await directory()
        assert (baseline.generation, baseline.revision) == (initial.generation, initial.revision)
        assert baseline.main_activity.status == "idle" and baseline.total == 1
        assert touched == []
        touched.clear()
        delta = await directory(thread_id=[child, missing, child])
        assert delta.items == baseline.items and delta.removed_thread_ids == [missing]
        assert delta.main_activity is None and touched == []
        with pytest.raises(HTTPException) as error:
            await directory(report_thread_id=missing)
        assert error.value.status_code == 404
        pause = checkpoint_saver.pause_execution_queue(session, main, execution_id=None)
        changed = await asyncio.wait_for(anext(stream), 1)
        assert changed.resource_ids == [main] and changed.previous_revision == initial.revision
        touched.clear()
        paused = await directory(thread_id=changed.resource_ids)
        assert paused.main_activity.status == "paused" and paused.main_activity.paused
        assert paused.items == [] and paused.removed_thread_ids == [] and touched == []
        checkpoint_saver.resume_execution_queue(session, main, pause_id=pause.pause_id)
        resumed = await asyncio.wait_for(anext(stream), 1)
        assert resumed.resource_ids == [main] and resumed.previous_revision == changed.revision
        assert (await directory(thread_id=[main])).main_activity.status == "idle"


async def test_directory_cold_read_keeps_cancel_failure_and_interrupt_distinct(
    session_service: SessionService, catalog_workspace_context, checkpoint_saver: RolloutCheckpointSaver,
    thread_residency_tracker: ThreadResidencyTracker, approvals: ToolApprovalService,
) -> None:
    session = await session_service.create(SessionCreateRequest(title="重开后定位最新本地终态"))
    for status, interrupt, expected in (
        ("cancelled", None, "cancelled"), ("failed", None, "failed"), ("cancelled", "interrupt-user", "interrupted"),
    ):
        binding = TurnExecutionIdentity(f"job-{expected}", f"turn-{expected}", f"admission-{expected}")
        accepted = checkpoint_saver.accept_turn(
            session.session_id, thread_id=session.thread_id, turn_id=binding.turn_id,
            accepted_ingress_id=f"ingress-{expected}", acceptance_idempotency_key=f"accept-{expected}",
            root_item_id=f"item-ingress-{expected}",
            job_id=binding.job_id, admission_idempotency_key=binding.admission_idempotency_key, payload="测试当前轮次",
            queue_input=ExecutionQueueInput(
                execution_binding=binding, message_id=f"ingress-{expected}", agent_id="default", model_plan_id="default",
                queue_dispatch_policy="after_execution", gateway_id=None, request_id=None, created_at="2026-10-01T00:00:00Z",
            ),
        )
        if interrupt is not None:
            claim = checkpoint_saver.claim_execution_queue(
                session.session_id, session.thread_id, job_id=binding.job_id, claim_owner="directory", previous_generation=0,
            )
            checkpoint_saver.request_turn_execution_interrupt(TurnExecutionInterrupt(
                claim.cursor.admission, interrupt, "user_requested", "已打断", {"checkpoint_event_id": interrupt},
            ))
        assert checkpoint_saver.mark_job_terminal_status(
            session_id=session.session_id, thread_id=session.thread_id, job_id=f"job-{expected}",
            status=status, interrupt_request_id=interrupt,
        )
        response = await list_session_child_threads(
            session.session_id, _="local", request_id="cold-directory", session_service=session_service,
            residency_tracker=thread_residency_tracker, approvals=approvals,
        )
        assert response.data.main_activity.status == expected
        assert response.data.main_activity.execution_id == accepted["initial_execution_id"]
        assert response.data.total == 0


async def test_archived_thread_is_removed_from_batch_but_still_has_exact_report(
    session_service: SessionService, owner_thread_creation_factory: OwnerThreadCreationFactory,
    thread_residency_tracker: ThreadResidencyTracker, checkpoint_saver: RolloutCheckpointSaver,
    approvals: ToolApprovalService,
) -> None:
    from contextlib import aclosing

    from app.core.identifier import create_prefixed_id
    from app.schemas.internal_v2.session import ThreadArchiveRequest

    session, child, _ = await _seed_parent_with_child_thread(
        session_service, owner_thread_creation_factory, checkpoint_saver, admit_execution=False,
    )

    async def stop(session_id, thread_id):
        assert (session_id, thread_id) == (session, child)

    async def reject_fork(*_):
        pytest.fail("未创建 Fork")

    session_service.bind_archive_stop(stop, reject_fork)

    async def read(**options):
        return await session_service.list_child_threads(
            session,
            read_residency=thread_residency_tracker.snapshots, waiting_for_user=approvals.waiting_for_user, **options,
        )

    async with aclosing(session_service.session_control_changes(session, directory="child_threads")) as stream:
        await anext(stream)
        for archived in (True, False):
            selection = await session_service.thread_selection(session, child)
            await session_service.set_thread_archived(session, child, ThreadArchiveRequest(
                archived=archived, operation_id=create_prefixed_id("op"),
                expected_session_node_revision=selection.session_node_revision,
                expected_thread_catalog_revision=selection.thread_catalog_revision,
            ), gateway_id=create_prefixed_id("gateway"), navigation_actor="user:archive-directory")
            async with asyncio.timeout(5):
                while True:
                    changed = await anext(stream)
                    assert changed.resource_ids == [child]
                    delta = await read(thread_ids=changed.resource_ids)
                    if bool(delta.removed_thread_ids) == archived:
                        break
            assert delta.items == (await read()).items
            assert delta.removed_thread_ids == ([child] if archived else [])
            report = await read(report_thread_id=child)
            assert report.main_activity is None and report.items[0].thread_id == child
    await session_service.close_thread_archives()
