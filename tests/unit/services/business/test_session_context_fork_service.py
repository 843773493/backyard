from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.resource_uri import thread_resource_uri
from app.schemas.internal_v2.session import (
    SessionDTO,
    SessionForkCreationKind,
    SessionForkRequest,
    SessionForkResultDTO,
)
from app.schemas.internal_v2.session_fork_transfer import (
    SessionForkTransferRequest,
    SessionForkTransferResultDTO,
)
from app.services.business.session_context_fork_service import SessionContextForkService
from app.services.business.session_service import SessionService
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_identity,
    session_resource_uri,
    workspace_session_inventory_uri,
)
from app.services.infrastructure.rollout_context.checkpoint.fork_owner import (
    CheckpointForkOwner,
)
from app.services.infrastructure.rollout_context.checkpoint.fork_source import (
    RolloutForkResult,
)

SOURCE_WORKSPACE_ID = "11111111-1111-4111-8111-111111111111"
TARGET_WORKSPACE_ID = "22222222-2222-4222-8222-222222222222"
SOURCE_SESSION_ID = "ses_00000000400070008000000000000001"
SOURCE_THREAD_ID = "thr_00000000400070008000000000000002"
TARGET_SESSION_ID = "ses_00000000400070008000000000000003"
TARGET_THREAD_ID = "thr_00000000400070008000000000000004"
OTHER_SESSION_ID = "ses_00000000400070008000000000000005"
TARGET_CONTAINER_THREAD_ID = "thr_00000000400070008000000000000006"
OTHER_THREAD_ID = "thr_00000000400070008000000000000007"
SOURCE_MAIN_THREAD_ID = "thr_00000000400070008000000000000008"


class _ForkTransport:
    def __init__(self) -> None:
        self.calls: list[SessionForkTransferRequest] = []
        self.reply = SessionForkTransferResultDTO()
        self.error: WorkspaceSessionContextAccessError | None = None

    async def fork_transfer(self, request: SessionForkTransferRequest) -> SessionForkTransferResultDTO:
        self.calls.append(request)
        if self.error is not None:
            raise self.error
        return self.reply


@dataclass
class _ForkBoundary:
    service: SessionContextForkService
    sessions: Mock
    transport: _ForkTransport
    main_owner: AsyncMock
    child_owner: AsyncMock


@pytest.fixture
def fork_boundary(monkeypatch: pytest.MonkeyPatch) -> Iterator[_ForkBoundary]:
    sessions = Mock(spec=SessionService, workspace_id=SOURCE_WORKSPACE_ID)
    sessions.resolve_main_thread = AsyncMock(side_effect=AssertionError("精确来源 Thread 不得解析 main"))
    transport = _ForkTransport()
    service = SessionContextForkService(
        session_service=sessions, checkpointer=Mock(), thread_creation_factory=Mock(),
        goal_service=Mock(), resource_owners={},
        transport=transport,
    )
    main_owner = AsyncMock(side_effect=AssertionError("远端目标不得调用本地创建 owner"))
    child_owner = AsyncMock(side_effect=AssertionError("远端目标不得调用本地创建 owner"))
    monkeypatch.setattr(service, "_fork_main", main_owner)
    monkeypatch.setattr(service, "_fork_child", child_owner)
    token = set_current_gateway_id("gateway_ce27c875d842690955440795c9de8a35")
    try:
        yield _ForkBoundary(service, sessions, transport, main_owner, child_owner)
    finally:
        reset_current_gateway_id(token)


@pytest.fixture(scope="module")
def fork_request() -> SessionForkRequest:
    return SessionForkRequest(
        idempotency_key="exact-remote-child",
        source_uri=thread_resource_uri(
            SOURCE_WORKSPACE_ID, SOURCE_SESSION_ID, SOURCE_THREAD_ID, gateway_authority="gateway_source",
        ),
        target_container_uri=session_resource_uri(
            TARGET_WORKSPACE_ID, TARGET_SESSION_ID, gateway_authority="gateway_target",
        ),
        creation_kind="new_child_thread", mode="full_rollout_copy",
        source_view_id="view-frozen-child", source_view_revision=7,
    )


@pytest.fixture(scope="module")
def fork_result(fork_request: SessionForkRequest) -> SessionForkResultDTO:
    now = datetime.now(UTC)
    return SessionForkResultDTO(
        title="远端目标",
        target_gateway_id="gateway_target",
        session=SessionDTO(
            session_id=TARGET_SESSION_ID, workspace_id=TARGET_WORKSPACE_ID,
            resource_identity=session_resource_identity(TARGET_WORKSPACE_ID, TARGET_SESSION_ID),
            uri=session_resource_uri(TARGET_WORKSPACE_ID, TARGET_SESSION_ID),
            scope="workspace", title="远端目标", created_at=now, updated_at=now,
        ),
        thread_id=TARGET_THREAD_ID,
        thread_uri=thread_resource_uri(
            TARGET_WORKSPACE_ID, TARGET_SESSION_ID, TARGET_THREAD_ID, gateway_authority="gateway_target",
        ),
        creation_kind=fork_request.creation_kind, source_uri=fork_request.source_uri,
        source_view_id=fork_request.source_view_id, source_view_revision=fork_request.source_view_revision,
        mode=fork_request.mode,
    )


@pytest.fixture
def source_intent(fork_request: SessionForkRequest) -> dict[str, object]:
    return {
        "request": fork_request.model_dump(mode="json"),
        "source_uri": fork_request.source_uri, "source_session_id": SOURCE_SESSION_ID,
        "source_thread_id": SOURCE_THREAD_ID, "source_gateway_id": "gateway_source",
        "source_point": asdict(RolloutForkResult(source_checkpoint_id="checkpoint-frozen",
            source_view_id=fork_request.source_view_id, source_view_revision=fork_request.source_view_revision)),
        "display_title": "冻结来源",
        "source_agent_id": "default", "goal_snapshot": None,
        "source_owner_instance_id": "ephemeral-source-instance", "source_target_creation_preimage_hash": None,
        "source_storage_domain_id": SOURCE_WORKSPACE_ID,
    }


@pytest.mark.parametrize("shared_owner", [False, True])
async def test_remote_intent_consumes_runtime_owner_facts_before_creation(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, source_intent: dict[str, object],
    shared_owner: bool,
) -> None:
    target_domain = SOURCE_WORKSPACE_ID if shared_owner else TARGET_WORKSPACE_ID
    fork_boundary.sessions.workspace_id = target_domain
    fork_request = fork_request.model_copy(update={
        "target_container_uri": session_resource_uri(target_domain, TARGET_SESSION_ID, gateway_authority="gateway_ce27c875d842690955440795c9de8a35"),
    })
    source_intent["request"] = fork_request.model_dump(mode="json")
    owner = fork_boundary.service._checkpointer.forks
    owner.instance_id = "ephemeral-source-instance" if shared_owner else "ephemeral-target-instance"
    owner.verify_source_domain = partial(CheckpointForkOwner.verify_source_domain, owner)
    fork_boundary.transport.reply = SessionForkTransferResultDTO(intent=source_intent)
    intent = await fork_boundary.service._new_intent(fork_request, SOURCE_SESSION_ID, SOURCE_THREAD_ID)
    assert intent["source_remote"] is True and intent["source_point"] == source_intent["source_point"]
    assert "source_owner_instance_id" not in intent and "source_target_creation_preimage_hash" not in intent
    assert "source_storage_domain_id" not in intent
    assert intent["capture_decision"] == {
        "source_storage_domain_id": SOURCE_WORKSPACE_ID, "target_storage_domain_id": target_domain,
        "capture_owner": "local" if shared_owner else "source_export",
    }
    assert intent["request"] == fork_request.model_dump(mode="json")
    assert source_intent["source_owner_instance_id"] == "ephemeral-source-instance"
    fork_boundary.main_owner.assert_not_awaited()
    fork_boundary.child_owner.assert_not_awaited()


@pytest.mark.parametrize("instance", [None, "", []])
async def test_remote_intent_rejects_missing_actual_owner_handshake(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, source_intent: dict[str, object], instance: object,
) -> None:
    if instance is None:
        del source_intent["source_owner_instance_id"]
    else:
        source_intent["source_owner_instance_id"] = instance
    fork_boundary.transport.reply = SessionForkTransferResultDTO(intent=source_intent)
    with pytest.raises(RuntimeError, match="fork_response_protocol_invalid"):
        await fork_boundary.service._new_intent(fork_request, SOURCE_SESSION_ID, SOURCE_THREAD_ID)
    fork_boundary.main_owner.assert_not_awaited()
    fork_boundary.child_owner.assert_not_awaited()


async def test_same_domain_different_owner_stops_before_durable_capture_decision(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, source_intent: dict[str, object],
) -> None:
    request = fork_request.model_copy(update={
        "source_uri": thread_resource_uri(SOURCE_WORKSPACE_ID, SOURCE_SESSION_ID, SOURCE_THREAD_ID,
                                           gateway_authority="gateway_source"),
        "target_container_uri": workspace_session_inventory_uri(SOURCE_WORKSPACE_ID, gateway_authority="gateway_ce27c875d842690955440795c9de8a35"),
        "creation_kind": "new_session_main",
    })
    reply = {**source_intent, "request": request.model_dump(mode="json"), "source_uri": request.source_uri,
             "source_gateway_id": "gateway_source"}
    fork_boundary.transport.reply = SessionForkTransferResultDTO(intent=reply)
    owner = fork_boundary.service._checkpointer.forks
    owner.instance_id = "different-target-instance"
    owner.verify_source_domain = partial(CheckpointForkOwner.verify_source_domain, owner)
    owner.afork = AsyncMock()
    with pytest.raises(ValueError, match="fork_owner_overlap"):
        await fork_boundary.service._new_intent(request, SOURCE_SESSION_ID, SOURCE_THREAD_ID)
    owner.afork.assert_not_awaited()
    fork_boundary.sessions.prepare_context_fork.assert_not_called()
    assert [call.action for call in fork_boundary.transport.calls] == ["intent"]


async def test_shared_materialization_consumes_durable_decision_without_transport(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, source_intent: dict[str, object],
) -> None:
    intent = {name: value for name, value in source_intent.items()
              if name not in {"source_owner_instance_id", "source_storage_domain_id", "source_target_creation_preimage_hash"}}
    intent.update(source_remote=True, target_gateway_id="gateway_ce27c875d842690955440795c9de8a35")
    owner = fork_boundary.service._checkpointer.forks
    owner.require_creation_capture_decision.return_value = (SOURCE_WORKSPACE_ID, SOURCE_WORKSPACE_ID, True)
    owner.materialized_resource_choices.return_value = []
    expected = RolloutForkResult(**intent["source_point"])
    owner.afork = AsyncMock(return_value=expected)
    catalog = Mock()
    catalog.get_fork_source_capture.return_value = None
    fork_boundary.sessions.path_resolver = SimpleNamespace(catalog_store=catalog)
    creation = SimpleNamespace(session_creation_idempotency_key="frozen-key")
    fork_boundary.service._transport = None
    result = await fork_boundary.service._materialize(fork_request, intent, TARGET_SESSION_ID, creation=creation)
    assert result == expected
    assert fork_boundary.transport.calls == []
    assert owner.afork.await_args.kwargs["source_transport"] is None
    assert owner.afork.await_args.kwargs["source_owner_instance_id"] is None
    assert owner.afork.await_args.kwargs["transfer_request"] is None
    owner.require_creation_capture_decision.assert_called_once_with(creation, target_session_id=TARGET_SESSION_ID, intent=intent)


@pytest.mark.parametrize(
    ("creation_kind", "target_kind"),
    [("new_session_main", "inventory"), ("new_child_thread", "session"), ("new_child_thread", "thread")],
)
async def test_remote_fork_preserves_exact_source_and_published_target(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
    creation_kind: SessionForkCreationKind, target_kind: str,
) -> None:
    target_uri = fork_request.target_container_uri
    if target_kind == "inventory":
        target_uri = workspace_session_inventory_uri(TARGET_WORKSPACE_ID, gateway_authority="gateway_target")
    elif target_kind == "thread":
        target_uri = thread_resource_uri(
            TARGET_WORKSPACE_ID, TARGET_SESSION_ID, TARGET_CONTAINER_THREAD_ID, gateway_authority="gateway_target",
        )
    request = fork_request.model_copy(update={"creation_kind": creation_kind, "target_container_uri": target_uri})
    published = fork_result.model_copy(update={"creation_kind": creation_kind})
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=published)

    result = await fork_boundary.service.fork(request)

    assert result is published
    assert result.session.uri == session_resource_uri(TARGET_WORKSPACE_ID, TARGET_SESSION_ID)
    assert len(fork_boundary.transport.calls) == 1
    forwarded = fork_boundary.transport.calls[0]
    assert forwarded.action == "create" and forwarded.source_gateway_id == "gateway_ce27c875d842690955440795c9de8a35"
    assert forwarded.request == request
    assert forwarded.fork_target.uri == target_uri and forwarded.fork_target.fork_role == "target"
    assert result.thread_uri != target_uri and result.thread_id != TARGET_CONTAINER_THREAD_ID
    fork_boundary.sessions.resolve_main_thread.assert_not_awaited()
    fork_boundary.main_owner.assert_not_awaited()
    fork_boundary.child_owner.assert_not_awaited()


async def test_remote_fork_rejects_self_consistent_child_of_another_session(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
) -> None:
    wrong_session = fork_result.session.model_copy(update={
        "session_id": OTHER_SESSION_ID,
        "resource_identity": session_resource_identity(TARGET_WORKSPACE_ID, OTHER_SESSION_ID),
        "uri": session_resource_uri(TARGET_WORKSPACE_ID, OTHER_SESSION_ID),
    })
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=fork_result.model_copy(update={
        "session": wrong_session,
        "thread_uri": thread_resource_uri(
            TARGET_WORKSPACE_ID, OTHER_SESSION_ID, TARGET_THREAD_ID, gateway_authority="gateway_target",
        ),
    }))

    with pytest.raises(RuntimeError, match="child 不属于固定目标 Session"):
        await fork_boundary.service.fork(fork_request)


async def test_remote_fork_accepts_session_uri_qualified_with_target_gateway(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
) -> None:
    published = fork_result.model_copy(update={
        "session": fork_result.session.model_copy(update={
            "uri": session_resource_uri(TARGET_WORKSPACE_ID, TARGET_SESSION_ID, gateway_authority="gateway_target"),
        }),
    })
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=published)

    assert await fork_boundary.service.fork(fork_request) is published
    assert len(fork_boundary.transport.calls) == 1
    fork_boundary.main_owner.assert_not_awaited()
    fork_boundary.child_owner.assert_not_awaited()


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("uri", session_resource_uri(TARGET_WORKSPACE_ID, TARGET_SESSION_ID, gateway_authority="gateway_other"), "Session URI"),
        ("uri", session_resource_uri(SOURCE_WORKSPACE_ID, TARGET_SESSION_ID), "Session URI"),
        ("uri", session_resource_uri(TARGET_WORKSPACE_ID, OTHER_SESSION_ID), "Session URI"),
        ("resource_identity", session_resource_identity(SOURCE_WORKSPACE_ID, TARGET_SESSION_ID), "Session resource_identity"),
        ("resource_identity", session_resource_identity(TARGET_WORKSPACE_ID, OTHER_SESSION_ID), "Session resource_identity"),
    ],
    ids=["uri-gateway", "uri-workspace", "uri-session", "identity-workspace", "identity-session"],
)
async def test_remote_fork_rejects_changed_nested_session_identity(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
    field: str, value: str, error: str,
) -> None:
    published = fork_result.model_copy(update={
        "session": fork_result.session.model_copy(update={field: value}),
    })
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=published)

    with pytest.raises(RuntimeError, match=error):
        await fork_boundary.service.fork(fork_request)
    assert len(fork_boundary.transport.calls) == 1
    fork_boundary.main_owner.assert_not_awaited()
    fork_boundary.child_owner.assert_not_awaited()


@pytest.mark.parametrize("gateway_id", ["gateway_other", "gateway_ce27c875d842690955440795c9de8a35"])
async def test_remote_fork_rejects_changed_target_gateway(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
    gateway_id: str,
) -> None:
    fork_boundary.transport.reply = SessionForkTransferResultDTO(
        result=fork_result.model_copy(update={"target_gateway_id": gateway_id}),
    )
    with pytest.raises(RuntimeError, match="Gateway 身份与固定目标不一致"):
        await fork_boundary.service.fork(fork_request)
    assert len(fork_boundary.transport.calls) == 1
    fork_boundary.main_owner.assert_not_awaited()
    fork_boundary.child_owner.assert_not_awaited()


@pytest.mark.parametrize(
    "thread_uri",
    [
        thread_resource_uri(TARGET_WORKSPACE_ID, TARGET_SESSION_ID, TARGET_THREAD_ID, gateway_authority="gateway_other"),
        thread_resource_uri(SOURCE_WORKSPACE_ID, TARGET_SESSION_ID, TARGET_THREAD_ID, gateway_authority="gateway_target"),
        thread_resource_uri(TARGET_WORKSPACE_ID, OTHER_SESSION_ID, TARGET_THREAD_ID, gateway_authority="gateway_target"),
        thread_resource_uri(TARGET_WORKSPACE_ID, TARGET_SESSION_ID, OTHER_THREAD_ID, gateway_authority="gateway_target"),
        thread_resource_uri(TARGET_WORKSPACE_ID, TARGET_SESSION_ID, TARGET_THREAD_ID),
        thread_resource_uri(TARGET_WORKSPACE_ID, TARGET_SESSION_ID, TARGET_THREAD_ID, gateway_authority="gateway_target").replace(TARGET_THREAD_ID, "%74" + TARGET_THREAD_ID[1:]),
        thread_resource_uri(TARGET_WORKSPACE_ID, TARGET_SESSION_ID, TARGET_THREAD_ID, gateway_authority="gateway_target") + "?view=1",
        thread_resource_uri(TARGET_WORKSPACE_ID, TARGET_SESSION_ID, TARGET_THREAD_ID, gateway_authority="gateway_target") + "#frame",
        thread_resource_uri(TARGET_WORKSPACE_ID, TARGET_SESSION_ID, TARGET_THREAD_ID, gateway_authority="gateway_target") + "/extra",
    ],
    ids=["gateway", "workspace", "session", "thread", "unqualified", "percent-encoded", "query", "fragment", "extra-path"],
)
async def test_remote_fork_rejects_target_thread_uri_inconsistent_with_published_identity(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
    thread_uri: str,
) -> None:
    fork_boundary.transport.reply = SessionForkTransferResultDTO(
        result=fork_result.model_copy(update={"thread_uri": thread_uri}),
    )
    with pytest.raises(RuntimeError, match="Thread URI 与固定目标身份不一致"):
        await fork_boundary.service.fork(fork_request)
    assert len(fork_boundary.transport.calls) == 1
    fork_boundary.main_owner.assert_not_awaited()
    fork_boundary.child_owner.assert_not_awaited()


async def test_remote_fork_rejects_changed_creation_kind(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
) -> None:
    fork_boundary.transport.reply = SessionForkTransferResultDTO(
        result=fork_result.model_copy(update={"creation_kind": "new_session_main"}),
    )
    with pytest.raises(RuntimeError, match="创建意图与固定请求不一致"):
        await fork_boundary.service.fork(fork_request)


@pytest.mark.parametrize(
    ("changed", "error"),
    [
        ({"source_view_id": "view-other"}, "来源 view/revision"),
        ({"source_view_revision": -1}, "来源 view/revision"),
        ({"anchor_item_id": "item-other"}, "来源 anchor"),
        ({"mode": "last_completed_turn_fork"}, "mode 与固定请求"),
    ],
    ids=["view", "negative_revision", "anchor", "mode"],
)
async def test_remote_fork_rejects_a_different_published_source_point(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
    changed: dict[str, object], error: str,
) -> None:
    request = SessionForkRequest.model_validate({
        **fork_request.model_dump(mode="json"), "mode": "view_prefix_fork", "anchor_item_id": "item-selected",
    })
    published = SessionForkResultDTO.model_validate({
        **fork_result.model_dump(mode="json"), "mode": request.mode, "anchor_item_id": request.anchor_item_id,
        **changed,
    })
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=published)

    with pytest.raises(RuntimeError, match=error):
        await fork_boundary.service.fork(request)
    assert len(fork_boundary.transport.calls) == 1
    fork_boundary.main_owner.assert_not_awaited()
    fork_boundary.child_owner.assert_not_awaited()


@pytest.mark.parametrize("mode", ["view_prefix_fork", "full_rollout_copy", "last_completed_turn_fork"])
async def test_remote_fork_revision_is_observation_only_for_prefix(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO, mode: str,
) -> None:
    request = SessionForkRequest.model_validate({
        **fork_request.model_dump(mode="json"), "mode": mode,
        "anchor_item_id": "item-selected" if mode == "view_prefix_fork" else None,
    })
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=fork_result.model_copy(update={
        "mode": mode, "anchor_item_id": request.anchor_item_id, "source_view_revision": 8,
    }))
    if mode == "view_prefix_fork":
        result = await fork_boundary.service.fork(request)
        assert result.source_view_revision == 8
        assert fork_boundary.transport.calls[0].request.source_view_revision == 7
    else:
        with pytest.raises(RuntimeError, match="来源 view/revision"):
            await fork_boundary.service.fork(request)
    fork_boundary.main_owner.assert_not_awaited()
    fork_boundary.child_owner.assert_not_awaited()


@pytest.mark.parametrize(
    "source_uri",
    [
        thread_resource_uri(SOURCE_WORKSPACE_ID, SOURCE_SESSION_ID, SOURCE_THREAD_ID, gateway_authority="gateway_other"),
        thread_resource_uri(TARGET_WORKSPACE_ID, SOURCE_SESSION_ID, SOURCE_THREAD_ID, gateway_authority="gateway_source"),
        thread_resource_uri(SOURCE_WORKSPACE_ID, OTHER_SESSION_ID, SOURCE_THREAD_ID, gateway_authority="gateway_source"),
        thread_resource_uri(SOURCE_WORKSPACE_ID, SOURCE_SESSION_ID, OTHER_THREAD_ID, gateway_authority="gateway_source"),
        session_resource_uri(SOURCE_WORKSPACE_ID, SOURCE_SESSION_ID, gateway_authority="gateway_source"),
        thread_resource_uri(SOURCE_WORKSPACE_ID, SOURCE_SESSION_ID, SOURCE_THREAD_ID),
    ],
    ids=["gateway", "workspace", "session", "thread", "session-only", "unqualified"],
)
async def test_remote_fork_rejects_a_different_published_source_owner(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
    source_uri: str,
) -> None:
    published = SessionForkResultDTO.model_validate({**fork_result.model_dump(mode="json"), "source_uri": source_uri})
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=published)

    with pytest.raises(RuntimeError, match="来源 URI 与固定请求不一致"):
        await fork_boundary.service.fork(fork_request)


@pytest.mark.parametrize(
    "changed", [{"source_uri": "backyard://invalid"}, {"thread_id": "invalid%thread"}],
    ids=["source-uri", "target-thread"],
)
async def test_remote_fork_classifies_malformed_response_identity_as_protocol_failure(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
    changed: dict[str, object],
) -> None:
    # 故意绕过 wire DTO 校验，继续核验损坏的进程内 transport 不得伪报成功。
    published = fork_result.model_copy(update=changed)
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=published)

    with pytest.raises(RuntimeError, match="fork_response_protocol_invalid") as caught:
        await fork_boundary.service.fork(fork_request)
    assert isinstance(caught.value.__cause__, ValueError)
    assert not isinstance(caught.value, WorkspaceSessionContextAccessError)
    fork_boundary.main_owner.assert_not_awaited()
    fork_boundary.child_owner.assert_not_awaited()


async def test_remote_fork_keeps_invalid_target_container_as_input_failure(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest,
) -> None:
    request = SessionForkRequest.model_validate({
        **fork_request.model_dump(mode="json"),
        "target_container_uri": workspace_session_inventory_uri(TARGET_WORKSPACE_ID, gateway_authority="gateway_target"),
    })

    with pytest.raises(ValueError, match="Session/Thread URI 必须精确"):
        await fork_boundary.service.fork(request)
    assert fork_boundary.transport.calls == []


async def test_remote_session_source_accepts_source_owner_main_thread(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
) -> None:
    request = SessionForkRequest.model_validate({
        **fork_request.model_dump(mode="json"),
        "source_uri": session_resource_uri(SOURCE_WORKSPACE_ID, SOURCE_SESSION_ID, gateway_authority="gateway_source"),
    })
    published = SessionForkResultDTO.model_validate({
        **fork_result.model_dump(mode="json"),
        "source_uri": thread_resource_uri(
            SOURCE_WORKSPACE_ID, SOURCE_SESSION_ID, SOURCE_MAIN_THREAD_ID, gateway_authority="gateway_source",
        ),
    })
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=published)

    result = await fork_boundary.service.fork(request)
    assert result is published
    assert result.source_uri == thread_resource_uri(
        SOURCE_WORKSPACE_ID, SOURCE_SESSION_ID, SOURCE_MAIN_THREAD_ID, gateway_authority="gateway_source",
    )
    assert fork_boundary.transport.calls[0].request.source_uri == request.source_uri
    fork_boundary.sessions.resolve_main_thread.assert_not_awaited()


@pytest.mark.parametrize("resolved_anchor", [None, "item-safe-completion"])
async def test_remote_fork_preserves_source_owner_default_context_anchor(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
    resolved_anchor: str | None,
) -> None:
    request = SessionForkRequest.model_validate({**fork_request.model_dump(mode="json"), "mode": "last_completed_turn_fork"})
    published = SessionForkResultDTO.model_validate({
        **fork_result.model_dump(mode="json"), "mode": request.mode, "anchor_item_id": resolved_anchor,
    })
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=published)

    assert await fork_boundary.service.fork(request) is published


@pytest.mark.parametrize("mode", ["last_completed_turn_fork", "full_rollout_copy"])
async def test_remote_fork_rejects_changed_explicit_or_full_copy_anchor(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
    mode: str,
) -> None:
    request = SessionForkRequest.model_validate({
        **fork_request.model_dump(mode="json"), "mode": mode,
        "anchor_item_id": "item-selected" if mode == "last_completed_turn_fork" else None,
    })
    published = SessionForkResultDTO.model_validate({
        **fork_result.model_dump(mode="json"), "mode": request.mode, "anchor_item_id": "item-other",
    })
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=published)

    with pytest.raises(RuntimeError, match="来源 anchor 与固定请求不一致"):
        await fork_boundary.service.fork(request)


@pytest.mark.parametrize("missing_result", [False, True])
async def test_remote_fork_requires_publication_in_fixed_workspace(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
    missing_result: bool,
) -> None:
    wrong_workspace = fork_result.session.model_copy(update={"workspace_id": SOURCE_WORKSPACE_ID})
    fork_boundary.transport.reply = SessionForkTransferResultDTO(
        result=None if missing_result else fork_result.model_copy(update={"session": wrong_workspace}),
    )
    with pytest.raises(RuntimeError, match="固定目标 Workspace 的真实发布结果"):
        await fork_boundary.service.fork(fork_request)


async def test_remote_fork_rejects_thread_uri_that_disagrees_with_published_identity(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest, fork_result: SessionForkResultDTO,
) -> None:
    fork_boundary.transport.reply = SessionForkTransferResultDTO(result=fork_result.model_copy(update={
        "thread_uri": thread_resource_uri(
            TARGET_WORKSPACE_ID, TARGET_SESSION_ID, SOURCE_THREAD_ID, gateway_authority="gateway_target",
        ),
    }))
    with pytest.raises(RuntimeError, match="Thread URI 与固定目标身份不一致"):
        await fork_boundary.service.fork(fork_request)


async def test_remote_fork_exposes_unreachable_target_without_local_creation(
    fork_boundary: _ForkBoundary, fork_request: SessionForkRequest,
) -> None:
    failure = WorkspaceSessionContextAccessError("federation-channel-closed: 固定目标不可达")
    fork_boundary.transport.error = failure
    with pytest.raises(WorkspaceSessionContextAccessError) as error:
        await fork_boundary.service.fork(fork_request)
    assert error.value is failure
    assert len(fork_boundary.transport.calls) == 1
    fork_boundary.main_owner.assert_not_awaited()
    fork_boundary.child_owner.assert_not_awaited()


@pytest.mark.parametrize("short_first", [True, False])
async def test_exact_source_point_shares_only_same_actor_and_revision(fork_boundary, monkeypatch, short_first):
    import asyncio

    from backyard_plugin_sdk.request_context import (
        get_current_request_id,
        reset_current_request_id,
        set_current_request_id,
    )

    from app.core.execution_identity import (
        reset_current_navigation_actor,
        set_current_navigation_actor,
    )

    service = fork_boundary.service
    blocked, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def read(*args):
        calls.append(get_current_request_id())
        blocked.set()
        await release.wait()
        return "point"

    monkeypatch.setattr(service, "_read_source_point", read)

    async def request(identity, revision=7, actor="alice"):
        auth = set_current_navigation_actor(actor)
        token = set_current_request_id(identity)
        try:
            point = await service.source_point(session_id=SOURCE_SESSION_ID, thread_id=SOURCE_THREAD_ID, quick=True,
                                               upper_bound_item_id="item-a", source_view_id="view", source_view_revision=revision)
            return point, get_current_request_id()
        finally:
            reset_current_request_id(token)
            reset_current_navigation_actor(auth)

    async with asyncio.timeout(5):
        first = asyncio.create_task(request("short" if short_first else "long"))
        await blocked.wait()
        second = asyncio.create_task(request("long" if short_first else "short"))
        await asyncio.sleep(0)
        short, long = (first, second) if short_first else (second, first)
        short.cancel()
        with pytest.raises(asyncio.CancelledError):
            await short
        assert len(calls) == 1
        others = [asyncio.create_task(request(name, revision, actor)) for name, revision, actor in (
            ("version", 8, "alice"), ("permission", 7, "bob"), ("unknown-a", None, "alice"), ("unknown-b", None, "alice"),
        )]
        await asyncio.sleep(0)
        release.set()
        assert await long == ("point", "long")
        assert len(await asyncio.gather(*others)) == 4
        assert len(calls) == 5
        assert not service._source_waiters and not service._source_reads
        release.clear()
        blocked.clear()
        last = asyncio.create_task(request("last"))
        await blocked.wait()
        last.cancel()
        with pytest.raises(asyncio.CancelledError):
            await last
        assert not service._source_waiters and not service._source_reads
        release.set()
        assert await request("next") == ("point", "next")


async def test_recover_thread_reports_prepared_main_fork_abort(fork_boundary, monkeypatch):
    service = fork_boundary.service
    record = SimpleNamespace(state="preparing")
    catalog = service._session_service.path_resolver.catalog_store
    catalog.find_context_fork_creation.return_value = record
    service._recovery = Mock()
    monkeypatch.setattr(service, "_recover_prepared_fork", AsyncMock(return_value=False))

    result = await service.recover_thread(SOURCE_SESSION_ID, SOURCE_MAIN_THREAD_ID)

    assert result is False
    service._recovery.changed.assert_called_once_with(SOURCE_SESSION_ID, SOURCE_MAIN_THREAD_ID)
