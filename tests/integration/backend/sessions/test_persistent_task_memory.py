"""真实任务及记忆账本，替换 Gateway 传输、模型计算和无关的 Thread 依赖。"""

import asyncio
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from backyard_plugin_sdk.request_context import (
    get_current_request_id,
    reset_current_request_id,
    set_current_request_id,
)
from pydantic import ValidationError

from app.abstractions.session_context import (
    HistorySourceInvalidatedError,
    WorkspaceSessionContextAccessError,
)
from app.core.execution_identity import (
    get_current_gateway_id,
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.identifier import create_prefixed_id
from app.core.resource_uri import thread_resource_uri
from app.schemas.internal_v2.agent_memory import MemoryRoute, MemoryTarget
from app.schemas.internal_v2.history_evidence import (
    HistoryEvidenceItem,
    HistoryEvidencePage,
    HistorySourceDirectoryPage,
)
from app.schemas.internal_v2.persistent_task import (
    PersistentTaskConfigurationDTO,
    PersistentTaskControlRequest,
    PersistentTaskCreateRequest,
    PersistentTaskUpdateRequest,
)
from app.services.business.agent_memory_service import AgentMemoryService
from app.services.business.persistent_task_service import PersistentTaskService
from app.services.infrastructure.agent_memory.store import AgentMemoryStore
from app.services.infrastructure.gateway_session_context_client import (
    GatewaySessionContextClient,
    MemoryOperation,
)
from app.services.infrastructure.persistent_tasks.events import TaskObservation
from app.services.infrastructure.persistent_tasks.store import PersistentTaskStore
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from app.services.orchestration.persistent_tasks.history import (
    HistoryBatchResult,
    check_history,
)
from app.services.orchestration.persistent_tasks.runtime import PersistentTaskRuntime

ORIGIN = "gateway_" + "a" * 32
PERSONAL = MemoryTarget(gateway_id="gateway_" + "b" * 32, connection_id="selected")
OTHER = MemoryTarget(gateway_id="gateway_" + "c" * 32, connection_id="explicit")
DEFAULT_ROUTE = MemoryRoute(target=PERSONAL, entry_gateway_id=ORIGIN, registration_id="d" * 32)
EXPLICIT_ROUTE = MemoryRoute(target=OTHER, entry_gateway_id=ORIGIN, registration_id="e" * 32)


@pytest_asyncio.fixture
async def case(empty_workspace_scope):
    workspace, root = empty_workspace_scope
    now = datetime(2026, 12, 26, tzinfo=UTC)
    uri = thread_resource_uri(workspace, create_prefixed_id("ses"), create_prefixed_id("thr"), gateway_authority=ORIGIN)
    judge = thread_resource_uri(workspace, create_prefixed_id("ses"), create_prefixed_id("thr"), gateway_authority=ORIGIN)
    sessions = Mock(workspace_id=workspace, resolve_thread=AsyncMock(), thread_selection=AsyncMock())
    for admission in (sessions.session_read_admission, sessions.session_write_admission, sessions.persistent_task_admission):
        admission.side_effect = lambda *args, **kwargs: nullcontext()
    transport = Mock(spec=GatewaySessionContextClient)
    transport.memory_deadline.return_value = 100.0
    transport.default_memory_route.return_value = DEFAULT_ROUTE
    transport.resolve_memory_route.return_value = EXPLICIT_ROUTE
    transport.memory_request.return_value = {"revision": "saved"}
    transport.list_history_sources.return_value = HistorySourceDirectoryPage(
        catalog_revision=1, thread_uris=(uri,), next_cursor=None,
    )
    transport.read_history_evidence.return_value = HistoryEvidencePage(
        input_id="page", boundary="frozen", complete=True,
        items=(HistoryEvidenceItem(item_id="item", version="1", created_at=now, role="user", text="用中文"),),
    )
    configuration = PersistentTaskConfigurationDTO.model_validate({
        "name": "记忆", "trigger": {"type_id": "builtin.interval", "version": "1", "interval_seconds": 60},
        "condition": {"type_id": "builtin.model", "version": "1", "model": {
            "thread_uri": judge, "instruction": "提炼偏好",
            "history": {"range": "current_week", "targets": [{"gateway_id": ORIGIN, "workspace_id": workspace}]},
        }},
        "context": {"type_id": "builtin.literal", "version": "1", "content": "记忆"},
        "action": {"type_id": "builtin.history_memory", "version": "1", "target_uri": uri, "memory_audience": "home"},
    })
    with WorkspaceStateStore(workspace_root=root) as state, closing(AgentMemoryStore.workspace(root, workspace)) as ledger:
        store = PersistentTaskStore(state, workspace_id=workspace)
        memory = AgentMemoryService(store=ledger, workspace_id=workspace, sessions=sessions, transport=transport,
            history=Mock(), derived=Mock(), require_tool=AsyncMock(), turn_history=Mock(), notify_history_changed=Mock())
        runtime = PersistentTaskRuntime(
            store=store, derived=Mock(), dispatcher=Mock(), sessions=sessions, events=TaskObservation(Mock(), workspace), clock=lambda: now,
            workspace_root=root, saver=Mock(), job_events=AsyncMock(), goals=Mock(list_existing=Mock(return_value=[])),
            jobs=Mock(advancement_paused=Mock(return_value=False), pending_thread_settlements=Mock(return_value={})),
            messages=Mock(), trace=Mock(), history_transport=transport, memory=memory, mailbox=Mock(),
        )
        service = PersistentTaskService(runtime=runtime, sessions=sessions, history=Mock())
        await runtime.start(scheduling_open=lambda: False)
        try:
            yield SimpleNamespace(service=service, runtime=runtime, store=store, ledger=ledger,
                                  transport=transport, configuration=configuration, now=now)
        finally:
            await runtime.stop()


async def _schedule(case, explicit=False):
    configuration = case.configuration
    if explicit:
        configuration = configuration.model_copy(update={"action": configuration.action.model_copy(update={"memory_target": OTHER})})
    gateway_token = set_current_gateway_id(ORIGIN)
    token = set_current_request_id("definition")
    try:
        task = await case.service.create(PersistentTaskCreateRequest(idempotency_key="create", configuration=configuration))
    finally:
        reset_current_request_id(token)
        reset_current_gateway_id(gateway_token)
    [(task_id, run_id)] = case.store.schedule_due(task.next_run_at)
    return case.store.run(task_id, run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [
    None, EXPLICIT_ROUTE, DEFAULT_ROUTE.model_copy(update={"registration_id": "f" * 32}),
    DEFAULT_ROUTE.model_copy(update={"target": PERSONAL.model_copy(update={"connection_id": "other"})}),
])
async def test_default_target_requires_reconfirmation_before_scheduled_run(case, replacement):
    run = await _schedule(case)
    frozen = case.store.configuration(run)
    assert frozen.action.memory_default and frozen.action.memory_target == PERSONAL
    assert "workspace_id" not in frozen.action.memory_target.model_dump()
    assert frozen.action.route == DEFAULT_ROUTE
    assert "registration_id" not in frozen.model_dump()["action"]
    assert "registration_id" not in case.service.get(run.task_id).model_dump_json()
    forged = frozen.model_dump(mode="json")
    forged["action"]["registration_id"] = "a" * 32
    with pytest.raises(ValidationError, match="registration_id"):
        PersistentTaskConfigurationDTO.model_validate(forged)
    case.transport.default_memory_route.return_value = replacement
    await case.runtime._process_run(run)
    failed = case.store.run(run.task_id, run.run_id)
    assert failed.phase == "failed" and "重新确认" in failed.error
    case.transport.list_history_sources.assert_not_awaited()
    case.transport.memory_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_edit_cannot_silently_convert_default_into_explicit_authorization(case):
    run = await _schedule(case)
    frozen = case.store.configuration(run)
    case.transport.default_memory_route.return_value = EXPLICIT_ROUTE
    token = set_current_gateway_id(ORIGIN)
    try:
        with pytest.raises(ValueError, match="重新确认"):
            await case.service.update(run.task_id, PersistentTaskUpdateRequest(
                expected_revision=run.task_revision, configuration=frozen.model_copy(update={"name": "改名"}),
            ))
    finally:
        reset_current_gateway_id(token)
    conflicting = frozen.model_dump(mode="json")
    conflicting["action"]["memory_target"]["workspace_id"] = case.store.workspace_id
    with pytest.raises(ValidationError, match="受众"):
        PersistentTaskConfigurationDTO.model_validate(conflicting)


async def _evaluate(batch_key, previous, evidence):
    return HistoryBatchResult(batch_key=batch_key, summary="使用中文").model_dump_json()


async def _prepare_delivery(case, *, explicit=False):
    run = await _schedule(case, explicit)
    if explicit:
        case.transport.default_memory_route.return_value = None
    await case.runtime._process_run(run)
    run = case.store.run(run.task_id, run.run_id)
    assert run.phase == "checking"
    history = case.store.configuration(run).condition.model.history
    assert await check_history(case.store, case.transport, run, history, _evaluate) is None
    decision = await check_history(case.store, case.transport, run, history, _evaluate)
    return case.store.finish_check(run, decision, case.now)


@pytest.mark.asyncio
async def test_default_changed_before_first_handoff_disallows_both_targets(case):
    run = await _prepare_delivery(case)
    case.transport.default_memory_route.return_value = EXPLICIT_ROUTE
    await case.runtime._process_run(run)
    failed = case.store.run(run.task_id, run.run_id)
    assert failed.phase == "failed" and "重新确认" in failed.error
    case.transport.memory_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_authorization_ignores_default_switch(case):
    run = await _prepare_delivery(case, explicit=True)
    await case.runtime._process_run(run)
    assert case.store.run(run.task_id, run.run_id).phase == "delivered"
    case.transport.default_memory_route.assert_not_awaited()
    route, operation, publication = case.transport.memory_request.await_args.args
    assert route == EXPLICIT_ROUTE and operation == MemoryOperation.PUBLISH
    assert case.transport.memory_request.await_args.kwargs["operation_id"] == run.run_id
    assert [entry.text for entry in publication.entries] == ["使用中文"]


@pytest.mark.asyncio
async def test_replaced_explicit_registration_cannot_receive_frozen_publication(case):
    run = await _prepare_delivery(case, explicit=True)
    case.transport.resolve_memory_route.return_value = EXPLICIT_ROUTE.model_copy(update={"registration_id": "f" * 32})
    await case.runtime._process_run(run)
    failed = case.store.run(run.task_id, run.run_id)
    assert failed.phase == "failed" and "重新确认" in failed.error
    case.transport.memory_request.assert_not_awaited()
    assert case.ledger.handed_off_target(run.run_id, origin_workspace_id=case.store.workspace_id) is None


@pytest.mark.asyncio
async def test_project_default_is_local_and_has_no_personal_dependency(case):
    action = case.configuration.action.model_copy(update={"memory_audience": "workspace"})
    case.configuration = case.configuration.model_copy(update={"action": action})
    run = await _prepare_delivery(case)
    frozen = case.store.configuration(run).action
    assert not frozen.memory_default
    assert frozen.memory_target == MemoryTarget(gateway_id=ORIGIN, workspace_id=case.store.workspace_id)
    await case.runtime._process_run(run)
    settled = case.store.run(run.task_id, run.run_id)
    assert settled.delivery.source_revision == case.ledger.history_publication_revision(run.run_id)
    case.transport.default_memory_route.assert_not_awaited()
    case.transport.resolve_memory_route.assert_not_awaited()
    case.transport.memory_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_frozen_but_unsent_rechecks_source_before_handoff(case):
    run = await _prepare_delivery(case)
    case.ledger.write_route(run.run_id, "original", DEFAULT_ROUTE, origin_workspace_id=case.store.workspace_id)
    case.transport.validate_history_evidence_boundary.side_effect = HistorySourceInvalidatedError("已撤销")
    await case.runtime._process_run(run)
    assert case.store.run(run.task_id, run.run_id).phase == "checking"
    [source] = case.store.history_sources(run.run_id)
    assert source.invalidated and source.summary is None
    case.transport.memory_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_lost_receipt_keeps_original_target_and_does_not_republish(case):
    run = await _prepare_delivery(case)
    arrivals = []

    async def deliver(route, operation, payload=None, *, operation_id, deadline=None):
        assert get_current_gateway_id() == ORIGIN and get_current_request_id() == run.request_id
        assert route == DEFAULT_ROUTE and operation_id == run.run_id
        assert operation == (MemoryOperation.PUBLICATION_RECEIPT if arrivals else MemoryOperation.PUBLISH)
        arrivals.append(payload)
        if payload is not None:
            raise WorkspaceSessionContextAccessError("代理故障", status_code=401)
        return {"revision": None if len(arrivals) == 2 else "confirmed"}

    case.transport.memory_request.side_effect = deliver
    case.transport.validate_history_evidence_boundary.reset_mock()
    for _ in range(2):
        await case.runtime._process_run(run)
        run = case.store.run(run.task_id, run.run_id)
        assert run.phase == "delivering" and run.error
        case.transport.default_memory_route.return_value = EXPLICIT_ROUTE
        await case.runtime.stop()
        await case.runtime.start(scheduling_open=lambda: False)
    await case.runtime._process_run(run)
    settled = case.store.run(run.task_id, run.run_id)
    assert settled.delivery.source_revision == "confirmed"
    assert [payload is not None for payload in arrivals] == [True, False, False]
    case.transport.validate_history_evidence_boundary.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["list_history_sources", "read_history_evidence", "validate_history_evidence_boundary"])
async def test_unowned_404_does_not_advance_or_invalidate_history(case, stage):
    run = await _schedule(case)
    transport = case.transport
    method = getattr(transport, stage)
    method.side_effect = WorkspaceSessionContextAccessError("代理 404", status_code=404)
    await case.runtime._process_run(run)
    run = case.store.run(run.task_id, run.run_id)
    scope = case.store.configuration(run).condition.model.history
    if stage == "list_history_sources":
        assert run.phase == "checking" and run.error and case.store.history_directory_pending(run.run_id)
        assert not case.store.history_directory_gaps(run.run_id)
        method.side_effect = None
        await check_history(case.store, transport, run, scope, _evaluate)
    else:
        with pytest.raises(WorkspaceSessionContextAccessError):
            await check_history(case.store, transport, run, scope, _evaluate)
        assert case.store.history_source_pending(run.run_id).accepted_pages == 0
        method.side_effect = None
    await check_history(case.store, transport, run, scope, _evaluate)
    [source] = case.store.history_sources(run.run_id)
    assert not source.invalidated and source.summary == "使用中文"


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["source", "route", "handoff", "receipt"])
async def test_pause_can_commit_while_remote_memory_is_waiting(case, boundary):
    run = await _prepare_delivery(case)
    waiting, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def barrier(*args, **kwargs):
        assert not case.runtime.locks.lock_for(run.task_id).locked()
        waiting.set()
        await release.wait()
        return DEFAULT_ROUTE

    async def deliver(route, operation, payload=None, *, operation_id, deadline=None):
        assert operation_id == run.run_id and route == DEFAULT_ROUTE
        calls.append(operation)
        if boundary == "receipt" and operation == MemoryOperation.PUBLISH:
            raise WorkspaceSessionContextAccessError("提交后断线")
        await barrier()
        return {"revision": "saved"}

    if boundary == "source":
        case.transport.validate_history_evidence_boundary.side_effect = barrier
    elif boundary == "route":
        case.transport.default_memory_route.side_effect = barrier
    case.transport.memory_request.side_effect = deliver
    if boundary == "receipt":
        await case.runtime._process_run(run)
        run = case.store.run(run.task_id, run.run_id)
        assert run.phase == "delivering"
        await case.runtime.stop()
        await case.runtime.start(scheduling_open=lambda: False)
    worker = asyncio.create_task(case.runtime._process_run(run))
    try:
        async with asyncio.timeout(5):
            await waiting.wait()
            await case.service.control(run.task_id, PersistentTaskControlRequest(
                action="pause", expected_revision=run.task_revision,
            ))
    finally:
        release.set()
        await worker
    assert case.service.get(run.task_id).lifecycle == "paused"
    settled = case.store.run(run.task_id, run.run_id)
    if boundary in ("source", "route"):
        assert settled.phase == "suppressed" and not calls
        assert case.ledger.handed_off_target(run.run_id, origin_workspace_id=case.store.workspace_id) is None
    else:
        assert settled.phase == "delivered" and settled.delivery.source_revision == "saved"
        assert calls == ([MemoryOperation.PUBLISH, MemoryOperation.PUBLICATION_RECEIPT]
                         if boundary == "receipt" else [MemoryOperation.PUBLISH])
