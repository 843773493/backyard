"""记忆服务、原请求客户端与真实分库交接。仅替换 HTTP 对端和 Thread 准入。"""

import asyncio
import json
import threading
from contextlib import asynccontextmanager, closing, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.core.execution_admission_context import execution_admission_scope
from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.core.identifier import create_prefixed_id
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.agent_memory import HistoryMemory, MemorySource
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.protocol.gateway_http import (
    DISPATCH_STAGE_HEADER,
    GATEWAY_READ_DEADLINE_HEADER,
    GATEWAY_REGISTRATION_ID_HEADER,
    MEMORY_WORKSPACE_HEADER,
    TARGET_GATEWAY_ID_HEADER,
)
from app.schemas.internal_v2.agent_memory import (
    HistoryMemoryPublication,
    HistoryMemoryWithdrawal,
    MemoryMutation,
    MemoryRead,
    MemoryRoute,
    MemoryTarget,
)
from app.services.business.agent_memory_receiver import MemoryReceiver
from app.services.business.agent_memory_service import AgentMemoryService
from app.services.infrastructure.agent_memory.store import (
    AgentMemoryStore,
    MemoryWriteConflict,
)
from app.services.infrastructure.gateway_session_context_client import (
    GatewayMemoryError,
    GatewaySessionContextClient,
    MemoryOperation,
)


@pytest.fixture
def execution():
    session, thread = create_prefixed_id("ses"), create_prefixed_id("thr")
    admission = ExecutionAdmission(session, thread, "exec", "job", "identity", "internal", None)
    gateway = create_prefixed_id("gateway")
    gateway_token = set_current_gateway_id(gateway)
    request_token = set_current_request_id("memory-delivery")
    try:
        with (session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
              execution_admission_scope(admission, langgraph_thread_id=thread)):
            yield gateway, session, thread
    finally:
        reset_current_request_id(request_token)
        reset_current_gateway_id(gateway_token)


@pytest.fixture
async def delivery(tmp_path, execution, monkeypatch):
    gateway, session, thread = execution
    workspace = str(uuid4())
    selected = MemoryTarget(gateway_id=create_prefixed_id("gateway"), connection_id="original")
    route = MemoryRoute(target=selected, entry_gateway_id=gateway, registration_id=uuid4().hex)
    with (closing(AgentMemoryStore.workspace(tmp_path, workspace)) as project,
          closing(AgentMemoryStore.personal(tmp_path, selected.gateway_id)) as personal):
        client = GatewaySessionContextClient(workspace_id=workspace, local_token_supplier=lambda: "test")
        case = SimpleNamespace(
            workspace=workspace, project=project, personal=personal, receiver=MemoryReceiver(personal),
            target=selected, route=route, selected=route, calls=[], admitted=False, actor=f"{gateway}/{workspace}", thread=(session, thread),
            options={"agent_id": "agent", "operation_id": "write", "target": None,
                     "payload": MemoryMutation(action="create", audience="home", text="个人偏好")},
            client=client,
        )

        async def handle(request):
            assert not case.admitted, "跨端请求不应占用 Session 写准入"
            case.calls.append(request)
            request_id = request.headers["X-Request-ID"]
            if request.url.path.endswith("/default"):
                data = {"route": case.selected.model_dump(mode="json") if case.selected else None}
            elif request.url.path.endswith("/route"):
                assert json.loads(request.content) == selected.model_dump(mode="json")
                data = case.route.model_dump(mode="json")
            else:
                if "agent-memory" in request.url.path:
                    assert request.headers[MEMORY_WORKSPACE_HEADER] == workspace
                    assert request.headers[GATEWAY_REGISTRATION_ID_HEADER] == route.registration_id
                    assert request.headers[TARGET_GATEWAY_ID_HEADER] == selected.gateway_id
                    assert request.headers["X-Backyard-Gateway-Connection-Id"] == "original"
                data = await case.handle(request)
                if isinstance(data, httpx.Response):
                    return data
            return httpx.Response(200, headers={"X-Request-ID": request_id}, json={"data": data, "request_id": request_id})

        monkeypatch.setattr(client.requests.client, "_transport", httpx.MockTransport(handle))
        @asynccontextmanager
        async def admit(session_id, thread_id):
            assert (session_id, thread_id) == case.thread
            case.admitted = True
            try:
                yield
            finally:
                case.admitted = False

        sessions = SimpleNamespace(session_write_admission=admit,
                                   thread_selection=AsyncMock(return_value=SimpleNamespace(agent_id="agent")))
        case.service = AgentMemoryService(
            store=project, workspace_id=workspace, sessions=sessions, history=None, derived=None, turn_history=None,
            transport=client, require_tool=AsyncMock(), notify_history_changed=None,
        )
        try:
            yield case
        finally:
            await client.aclose()


async def test_default_write_rechecks_frozen_source_and_reads_use_original_library(delivery):
    case = delivery
    service = case.service
    frozen = await service.prepare_write(**case.options)
    assert frozen[1] == case.route
    case.selected = None
    assert await service.prepare_write(**case.options) == frozen
    with pytest.raises(ValueError, match="已变更或停用"):
        await service.manage(*case.thread, **case.options)
    assert case.personal.read_view().entries == ()
    create_local = {
        **case.options, "operation_id": "local", "payload": MemoryMutation(action="create", text="项目约定"),
    }
    local = await service.manage(*case.thread, **create_local)
    assert local["target"]["workspace_id"] == case.workspace
    assert (await service.reconcile_write("local")) == local
    case.personal.create("个人偏好")

    async def read(request):
        assert request.method == "POST" and request.url.path.endswith("/read")
        return await case.receiver.read(json.loads(request.content)["memory_id"])

    case.handle = read
    assert len((await service.read_target(None, None))["entries"]) == 1
    case.selected = case.route
    view = await service.read_target(None, None)
    entries = {item["text"]: item for item in view["entries"]}
    assert entries["项目约定"]["target"] == local["target"]
    original = entries["个人偏好"]
    assert original["target"] == case.target.model_dump(mode="json")
    case.selected = case.route.model_copy(update={"registration_id": uuid4().hex})
    assert await service.read_target(original["memory_id"], case.target) == original
    with pytest.raises(ValueError, match="原记忆库"):
        await service.read_target(original["memory_id"], None)
    with pytest.raises(MemoryWriteConflict):
        await service.manage(*case.thread, **{**case.options, "target": case.target})


@pytest.mark.parametrize("response_identity", ["different", "memory-delivery"])
async def test_post_commit_false_rejection_and_source_switch_never_replay(delivery, response_identity):
    case = delivery
    service = case.service
    verified = False

    async def reply(request):
        if request.method == "POST":
            await case.receiver.accept_write(case.actor, "write", MemoryMutation.model_validate_json(request.content))
            assert GATEWAY_READ_DEADLINE_HEADER not in request.headers
            return httpx.Response(401, headers={"X-Request-ID": response_identity}, json={
                "request_id": response_identity, "detail": {"owner": "agent_memory", "reason": "conflict"},
            })
        assert GATEWAY_READ_DEADLINE_HEADER in request.headers
        return await case.receiver.write_receipt(case.actor, "write") if verified else {"status": "unknown"}

    case.handle = reply
    result = await service.manage(*case.thread, **case.options)
    reason = "invalid_receipt" if response_identity == "different" else "http_error"
    assert result == {"status": "unknown", "operation_id": "write", "target": case.target.model_dump(mode="json"),
                      "reason": reason, "stage": "http_response", "request_id": "memory-delivery"}
    assert len(case.personal.read_view().entries) == 1
    case.selected = case.route.model_copy(update={"registration_id": uuid4().hex})
    verified = True
    receipt = await service.reconcile_write("write")
    assert receipt["status"] == "committed" and receipt["target"] == result["target"] and "text" not in receipt
    assert await service.manage(*case.thread, **case.options) == receipt
    assert [req.method for req in case.calls if "/writes/" in req.url.path] == ["POST", "GET", "GET", "GET"]


async def test_expired_memory_request_cannot_send_and_lost_reply_cannot_renew_budget(delivery):
    case = delivery
    with pytest.raises(GatewayMemoryError, match="before_send"):
        await case.client.memory_request(case.route, MemoryOperation.READ, MemoryRead(), deadline=asyncio.get_running_loop().time())
    assert not case.calls

    async def block(request):
        await case.receiver.accept_write(case.actor, "write", MemoryMutation.model_validate_json(request.content))
        await asyncio.Event().wait()

    case.handle = block
    case.client.memory_deadline = lambda: asyncio.get_running_loop().time() + 0.3
    result = await case.service.manage(*case.thread, **case.options)
    assert result["status"] == "unknown" and result["reason"] == "deadline_exceeded"
    assert len(case.personal.read_view().entries) == 1
    assert [req.method for req in case.calls if "/writes/" in req.url.path] == ["POST"]


@pytest.mark.parametrize("invalidation", ["deleted", "retired"])
async def test_history_ambiguous_denial_validated_and_withdrawal_reconciled(delivery, invalidation):
    case = delivery
    service = case.service
    source = MemorySource(create_prefixed_id("gateway"), str(uuid4()), *case.thread)
    route = source.gateway_id, source.workspace_id, "private-route"
    entry = HistoryMemory(source, route[2], "private-boundary", "独立来源")
    state = "unverified"
    published = False

    async def reply(request):
        path = request.url.path
        if path.endswith("/validate"):
            if state == "valid":
                return {"valid": True}
            owner = {"owner": "history_evidence", "code": "source_invalidated"}
            request_id = "unrelated" if state == "unverified" else request.headers["X-Request-ID"]
            headers = {"X-Request-ID": request_id}
            if state in {"forwarded", "different_route", "retired"}:
                owner = {"owner": "gateway_registry", "code": "connection_retired", "gateway_id": source.gateway_id,
                         "connection_id": "other" if state == "different_route" else entry.connection_id}
                if state != "forwarded":
                    headers[DISPATCH_STAGE_HEADER] = "before_send"
            return httpx.Response(404, headers=headers, json={"request_id": request_id, "detail": owner})
        if request.method == "GET":
            if "/withdraw/" in path:
                assert await case.receiver.withdrawal_receipt(case.actor, "remote", path.split("/")[-1])
                return {"status": "committed"}
            revision = await case.receiver.receive_publication_revision(case.actor, "remote") if published else None
            return {"revision": revision}
        if path.endswith("/withdraw"):
            withdrawal = HistoryMemoryWithdrawal.model_validate_json(request.content)
            await case.receiver.receive_withdrawal(case.actor, "remote", withdrawal.contribution_id)
            raise httpx.ReadError("撤回已提交但回执丢失")
        assert all(value.encode() not in request.content for value in (*source.scope, entry.boundary, entry.connection_id))
        publication = HistoryMemoryPublication.model_validate_json(request.content)
        await case.receiver.receive_publication(case.actor, "remote", publication)
        raise httpx.ReadError("发布已提交但回执丢失")

    case.handle = reply
    case.project.publish_history("local", workspace_id=case.workspace, entries=(entry,))
    with pytest.raises(GatewayMemoryError):
        await service.publish_history(*case.thread, action_id="remote", audience="home", entries=(entry,), route=case.route, handoff=nullcontext())
    with pytest.raises(WorkspaceSessionContextAccessError, match="尚未确认"):
        await service.history_publication_revision("remote", route=case.route)
    published = True
    assert await service.history_publication_revision("remote", route=case.route)
    for state in ("unverified", "forwarded", "different_route"):
        with pytest.raises(WorkspaceSessionContextAccessError):
            await service._recheck_route(route, session_id=None)
        assert not case.project.read_view().entries and case.personal.read_view().entries
    state = "valid"
    assert await service._recheck_route(route, session_id=None)
    assert case.project.read_view().entries and case.personal.read_view().entries
    state = invalidation
    with pytest.raises(GatewayMemoryError):
        await service._recheck_route(route, session_id=None)
    assert not case.project.read_view().entries and not case.personal.read_view().entries
    assert not await service._recheck_route(route, session_id=None)
    assert not case.project.forwarded_history_routes(case.workspace)
    assert [req.method for req in case.calls if "/withdraw" in req.url.path] == ["POST", "GET"]


async def test_history_observer_cancellation_after_withdrawal_registration(delivery, monkeypatch):
    case = delivery
    source = MemorySource(create_prefixed_id("gateway"), str(uuid4()), *case.thread)
    route = source.gateway_id, source.workspace_id, "original-history"
    entry = HistoryMemory(source, route[2], "boundary", "已撤回的约定")
    case.project.begin_delivery("remote", "identity", case.route, origin_workspace_id=case.workspace, sources=(entry,))
    registered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    begin = case.project.begin_forwarded_withdrawal

    def register(action, origin):
        result = begin(action, origin)
        loop.call_soon_threadsafe(registered.set)
        assert release.wait(5)
        return result

    async def reply(request):
        if request.url.path.endswith("/validate"):
            identity = request.headers["X-Request-ID"]
            return httpx.Response(404, headers={"X-Request-ID": identity}, json={
                "request_id": identity, "detail": {"owner": "history_evidence", "code": "source_invalidated"},
            })
        assert request.url.path.endswith("/withdraw")
        withdrawal = HistoryMemoryWithdrawal.model_validate_json(request.content)
        await case.receiver.receive_withdrawal(case.actor, "remote", withdrawal.contribution_id)
        return {"status": "committed"}

    case.handle = reply
    monkeypatch.setattr(case.project, "begin_forwarded_withdrawal", register)
    reconcile = asyncio.create_task(case.service._recheck_route(route, session_id=None))
    try:
        await asyncio.wait_for(registered.wait(), 5)
        reconcile.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await reconcile
    assert not case.project.forwarded_history_routes(case.workspace)
    assert not await case.service._recheck_route(route, session_id=None)
    assert [req.method for req in case.calls if "/withdraw" in req.url.path] == ["POST"]


@pytest.mark.parametrize("action", ["update", "delete"])
async def test_pending_personal_edit_suppresses_only_old_versions_even_after_restart(delivery, tmp_path, action):
    case = delivery
    original = case.personal.create("原版本")
    independent = case.personal.create("保留项")
    old_view = case.personal.published_view
    options = {
        **case.options, "target": case.target, "operation_id": action,
        "payload": MemoryMutation(action=action, memory_id=original.memory_id, expected_version=original.version,
                                  text="新版" if action == "update" else None),
    }
    resolved = False

    async def reply(request):
        if request.method == "GET":
            return await case.receiver.write_receipt(case.actor, action) if resolved else {"status": "unknown"}
        assert case.project.filter_personal_view(old_view, case.target).entries == (independent,)
        await case.receiver.accept_write(case.actor, action, MemoryMutation.model_validate_json(request.content))
        raise httpx.ReadError("提交后丢失回执")

    case.handle = reply
    assert case.project.filter_personal_view(old_view, case.target) is old_view
    assert (await case.service.manage(*case.thread, **options))["status"] == "unknown"
    new_view = case.personal.published_view
    assert case.project.filter_personal_view(new_view, case.target) == new_view
    assert case.project.filter_personal_view(old_view, case.target).entries == (independent,)
    alternate = case.target.model_copy(update={"connection_id": "same-gateway"})
    different = MemoryTarget(gateway_id=create_prefixed_id("gateway"))
    with closing(AgentMemoryStore.workspace(tmp_path, case.workspace)) as reopened:
        assert reopened.filter_personal_view(old_view, alternate).entries == (independent,)
        assert reopened.filter_personal_view(old_view, different) == old_view
        assert reopened.filter_personal_view(new_view, alternate) == new_view
    resolved = True
    receipt = await case.service.reconcile_write(action)
    assert receipt["status"] == "committed" and receipt["version"] == original.version + 1
    assert case.project.filter_personal_view(old_view, case.target).entries == (independent,)
    assert case.project.filter_personal_view(new_view, case.target) == new_view
    assert [req.method for req in case.calls if "/writes/" in req.url.path] == ["POST", "GET", "GET"]


async def test_owner_rejection_releases_only_the_rejected_edit(delivery):
    case = delivery
    entry = case.personal.create("有效条目")
    view = case.personal.published_view

    async def reject(request):
        assert not case.project.filter_personal_view(view, case.target).entries
        request_id = request.headers["X-Request-ID"]
        return httpx.Response(409, headers={"X-Request-ID": request_id}, json={
            "request_id": request_id, "detail": {"owner": "agent_memory", "reason": "conflict"},
        })

    case.handle = reject
    options = {**case.options, "target": case.target,
               "payload": MemoryMutation(action="delete", memory_id=entry.memory_id, expected_version=entry.version)}
    with pytest.raises(GatewayMemoryError, match="conflict"):
        await case.service.manage(*case.thread, **options)
    assert case.project.filter_personal_view(view, case.target) == view
    assert [req.method for req in case.calls if "/writes/" in req.url.path] == ["POST"]


async def test_memory_contract_rejects_wrong_target_and_input_before_send(delivery):
    case = delivery
    other = case.route.model_copy(update={"entry_gateway_id": create_prefixed_id("gateway")})
    with pytest.raises(GatewayMemoryError, match="before_send"):
        await case.client.memory_request(other, MemoryOperation.READ, MemoryRead())
    with pytest.raises(TypeError, match="合同"):
        await case.client.memory_request(case.route, "read", MemoryRead())
    with pytest.raises(ValueError, match="输入类型"):
        await case.client.memory_request(case.route, MemoryOperation.WRITE_RECEIPT, case.options["payload"], operation_id="write")
    for invalid in (None, "../other", "x?query", "x/y"):
        with pytest.raises(ValueError, match="operation_id"):
            await case.client.memory_request(case.route, MemoryOperation.WRITE, case.options["payload"], operation_id=invalid)
    assert not case.calls


async def test_default_personal_memory_rejects_wrong_owner_and_project(delivery):
    case = delivery
    case.selected = case.route.model_copy(update={"entry_gateway_id": create_prefixed_id("gateway")})
    with pytest.raises(GatewayMemoryError, match="invalid_route"):
        await case.client.default_memory_route()
    case.selected = case.route.model_copy(update={"target": case.target.model_copy(update={"workspace_id": str(uuid4())})})
    with pytest.raises(GatewayMemoryError, match="invalid_receipt"):
        await case.client.default_memory_route()
    assert [request.url.path for request in case.calls] == ["/api/gateway/agent-memory/default"] * 2
