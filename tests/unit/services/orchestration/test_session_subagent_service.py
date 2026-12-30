from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.job_context import (
    reset_current_model_plan_binding,
    set_current_model_plan_binding,
)
from app.core.path_utils import get_session_path_resolver
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_catalog_store import (
    SessionCatalogStore,
)
from app.core.session_creation import SessionCreationService
from app.core.session_lifecycle_gate import NavigationTopologyGate
from app.core.workspace_identity import load_or_create_workspace_id
from app.schemas.internal_v2.session import SessionDTO
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_identity,
    session_resource_uri,
)
from app.services.mapping.itemized.thread_seed import frozen_thread_seed
from app.services.orchestration.delegated_result_delivery import read_delegation_tree
from app.services.orchestration.initial_execution_binding_worker import (
    InitialExecutionBindingTarget,
    InitialExecutionBindingWorker,
    InitialExecutionBindOutcome,
)
from app.services.orchestration.owner_thread_creation_factory import (
    OwnerThreadCreationFactory,
)
from app.services.orchestration.session_subagent_service import (
    SessionSubagentAccepted,
    SessionSubagentService,
    SessionSubagentUnavailableError,
)
from tests.support.graph_binding import TEST_THREAD_GRAPH_BINDING


@pytest.fixture
def agent_plans() -> dict[str, str]:
    return {"default": "default-current", "reviewer": "review"}


@pytest.fixture(autouse=True)
def frozen_parent_plan():
    token = set_current_model_plan_binding({"model_plan_id": "parent-frozen-plan"})
    try:
        yield
    finally:
        reset_current_model_plan_binding(token)


def _resolve_plan(plans: dict[str, str], agent_id: str) -> str:
    if agent_id not in plans:
        raise ValueError(f"Agent 不存在: {agent_id}")
    return plans[agent_id]


@pytest.fixture
def workspace_id(tmp_path: Path) -> str:
    return load_or_create_workspace_id(tmp_path)


@pytest.fixture
def sessions_root(tmp_path: Path) -> Path:
    return tmp_path / ".bkyd" / "sessions"


@pytest.fixture
def session_catalog_store(
    tmp_path: Path,
    sessions_root: Path,
) -> SessionCatalogStore:
    store = SessionCatalogStore(
        tmp_path / ".bkyd" / "navigation" / "session-catalog.sqlite",
        sessions_root,
    )
    yield store
    store.close()


@pytest.fixture
async def parent_session(
    session_catalog_store: SessionCatalogStore,
    sessions_root: Path,
    workspace_id: str,
) -> SessionDTO:
    creation = SessionCreationService(
        store=session_catalog_store,
        sessions_root=sessions_root,
        workspace_id=workspace_id,
        gate=NavigationTopologyGate(sessions_root),
    )
    record = await creation.prepare(
        idempotency_key="owner-key",
        title="父会话",
        purpose="normal",
        parent_node_id=None,
        graph_binding=TEST_THREAD_GRAPH_BINDING,
        session_metadata={
            "kind": "normal",
            "delegation": None,
            "current_agent_id": "default",
            "current_model_plan_id": "default",
            "context_source_session_id": None,
        },
    )
    created_session = await creation.publish_prepared(record)
    created_at = datetime.now(UTC)
    return SessionDTO(
        session_id=created_session.session_id,
        thread_id=record.main_thread_id,
        workspace_id=workspace_id,
        resource_identity=session_resource_identity(
            workspace_id, created_session.session_id
        ),
        uri=session_resource_uri(workspace_id, created_session.session_id),
        scope="workspace",
        title="父会话",
        created_at=created_at,
        updated_at=created_at,
    )


@pytest.fixture
def owner_thread_creation_factory(sessions_root: Path, workspace_id: str) -> OwnerThreadCreationFactory:
    resolver = get_session_path_resolver(sessions_root, workspace_id=workspace_id)
    assert isinstance(resolver, SessionCatalogPathResolver)
    return OwnerThreadCreationFactory(
        sessions_root=sessions_root,
        workspace_id=workspace_id,
        path_resolver=resolver,
    )


class _RecordingBinder:
    def __call__(
        self, target: InitialExecutionBindingTarget
    ) -> InitialExecutionBindOutcome:
        return InitialExecutionBindOutcome(
            execution_binding_id=target.execution_binding_id, job_id=target.job_id
        )


async def _bind_initial_execution_for_test(
    owner_thread_creation_factory: OwnerThreadCreationFactory, session_id: str, thread_id: str,
) -> None:
    with owner_thread_creation_factory.for_owner_session(session_id) as thread_owner:
        intent = thread_owner.control_store.find_initial_execution_intent_by_thread_id(thread_id)
        if intent is None:
            raise AssertionError(f"缺少初始执行 intent: {thread_id}")
        worker = InitialExecutionBindingWorker(
            store=thread_owner.control_store,
            claim_owner="test-binder",
            binder=_RecordingBinder(),
        )
        worker.start()
        try:
            worker.bind_one(intent)
        finally:
            worker.stop()


class _TestRecovery:
    @contextmanager
    def writing(self, _session_id: str, _thread_id: str):
        yield

    def changed(self, _session_id: str, _thread_id: str) -> None:
        pass


@pytest.fixture
def jobs() -> Mock:
    async def prepare(_session_id, operation, **_options):
        return await operation()

    return Mock(run_session_preparation=AsyncMock(side_effect=prepare))


@pytest.fixture
def validate_model_plan() -> AsyncMock:
    """委派前的模型方案预检：默认放行，由用例注入不可用结论。"""
    return AsyncMock(return_value=None)


@pytest.fixture
def session_subagent_service(
    agent_plans: dict[str, str],
    workspace_id: str,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    jobs: Mock,
    validate_model_plan: AsyncMock,
) -> SessionSubagentService:
    return SessionSubagentService(
        workspace_id=workspace_id,
        context_forks=Mock(),
        resolve_default_model_plan=lambda agent_id: _resolve_plan(agent_plans, agent_id),
        thread_creation_factory=owner_thread_creation_factory,
        jobs=jobs,
        initial_execution_binder=_RecordingBinder(),
        recover_thread=lambda session_id, thread_id: _bind_initial_execution_for_test(
            owner_thread_creation_factory, session_id, thread_id
        ),
        recovery=_TestRecovery(),
        validate_model_plan=validate_model_plan,
    )


async def _delegate_from_parent_session(
    session_subagent_service: SessionSubagentService,
    parent_session: SessionDTO,
    *,
    parent_tool_call_id: str = "call_task",
    description: str = "检查认证模块，并把结论发回父会话。",
    title: str | None = "认证审查员",
    trusted_context: dict[str, object] | None = None,
    agent_id: str | None = None,
) -> SessionSubagentAccepted:
    return await session_subagent_service.delegate(
        parent_session_id=parent_session.session_id,
        parent_thread_id=parent_session.thread_id,
        parent_agent_id="default",
        parent_job_id="job_parent",
        parent_tool_call_id=parent_tool_call_id,
        description=description,
        subagent_type="general-purpose",
        title=title,
        trusted_context=trusted_context,
        agent_id=agent_id,
    )


@pytest.mark.asyncio
async def test_delegate_creates_durable_child_thread_with_bound_intent(
    parent_session: SessionDTO,
    session_subagent_service: SessionSubagentService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    session_catalog_store: SessionCatalogStore,
    sessions_root: Path,
) -> None:
    parent_rollout = get_session_path_resolver(sessions_root).resolve_thread_node(
        parent_session.session_id, parent_session.thread_id,
    ) / "rollout"
    assert not parent_rollout.exists()
    # 默认empty不得检查或读取父历史；错误的父rollout类型不能阻止独立委派。
    parent_rollout.write_bytes(b"parent-rollout-must-not-be-opened")
    gateway_token = set_current_gateway_id("gateway_9c65b6f74b8dc349e3f5b7c61da3e622")
    request_token = set_current_request_id("request-frozen-creation")
    try:
        accepted = await _delegate_from_parent_session(
            session_subagent_service, parent_session
        )
    finally:
        reset_current_request_id(request_token)
        reset_current_gateway_id(gateway_token)

    assert accepted.owner_session_id == parent_session.session_id
    assert accepted.child_thread_id.startswith("thr_")
    assert accepted.delegation_id.startswith("del_")
    assert accepted.admission_idempotency_key == accepted.delegation_id
    assert accepted.admission_state == "bound"
    assert accepted.execution_binding_id.startswith("tbind_")
    assert accepted.frozen_job_id.startswith("job_")
    session_subagent_service._context_forks.create_task_child.assert_not_called()
    assert parent_rollout.read_bytes() == b"parent-rollout-must-not-be-opened"

    # 唯一可见性：workspace catalog 节点数不变（没有第二个 Session）。
    node_count = int(
        session_catalog_store.connection.execute(
            "SELECT COUNT(*) FROM nodes"
        ).fetchone()[0]
    )
    assert node_count == 1

    # 普通委派发布 child row 和 bound intent。
    with owner_thread_creation_factory.for_owner_session(
        parent_session.session_id
    ) as thread_owner:
        control = thread_owner.control_store
        rows = control.list_child_thread_rows()
        assert [row.thread_id for row in rows] == [accepted.child_thread_id]
        selection = control.get_thread_selection(accepted.child_thread_id)
        assert (selection.agent_id, selection.model_plan_id) == ("default", "parent-frozen-plan")
        assert not control.list_team_memberships()
        assert (rows[0].delegation_id, rows[0].subagent_type, rows[0].title) == (
            accepted.delegation_id, "general-purpose", "认证审查员",
        )
        intent = control.get_initial_execution_intent(accepted.admission_idempotency_key)
        assert intent.state == "bound"
        assert intent.execution_binding_id == accepted.execution_binding_id
        assert intent.job_id == accepted.frozen_job_id
        saver = Mock()
        saver.runtime_execution_outcome.return_value = "completed"
        saver.composer_queue_receipt.return_value = None
        roots = {parent_session.thread_id}
        pending, = read_delegation_tree(control, saver, parent_session.session_id, roots)
        assert pending["parent_thread_id"] == parent_session.thread_id and pending["thread_id"] == accepted.child_thread_id
        assert pending["admission_state"] == "bound" and pending["execution_outcome"] == "completed"
        assert pending["delivery_state"] == "pending"
        for disposition, expected in [("queued", "queued"), ("withdrawn", "not_delivered"), ("applied", "delivered")]:
            saver.composer_queue_receipt.return_value = Mock(disposition=disposition)
            row, = read_delegation_tree(control, saver, parent_session.session_id, roots)
            assert row["delivery_state"] == expected
        assert not read_delegation_tree(control, saver, parent_session.session_id, {"thr_unrelated"})
        record = control.get_thread_creation_record(accepted.delegation_id)
        assert record.request_intent_json is None
        assert json.loads(record.task_seed)["context"]["mode"] == "empty"
        assert (
            json.loads(record.task_seed)["gateway_id"]
            == "gateway_9c65b6f74b8dc349e3f5b7c61da3e622"
        )
        assert json.loads(record.task_seed)["request_id"] == "request-frozen-creation"
        frozen = frozen_thread_seed(record)
        assert frozen.gateway_id == "gateway_9c65b6f74b8dc349e3f5b7c61da3e622"
        assert frozen.request_id == "request-frozen-creation"
        assert "gateway_9c65b6f74b8dc349e3f5b7c61da3e622" not in frozen.message.content
        assert "request-frozen-creation" not in frozen.message.content
        # child thread 只有一条初始 intent。
        assert len(control.list_initial_execution_intents()) == 1


@pytest.mark.asyncio
async def test_delegation_tree_tracks_explicit_report_at_its_actual_parent(
    parent_session: SessionDTO, session_subagent_service: SessionSubagentService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
) -> None:
    child = await _delegate_from_parent_session(session_subagent_service, parent_session)
    grandchild = await _delegate_from_parent_session(
        session_subagent_service, parent_session.model_copy(update={"thread_id": child.child_thread_id}),
        parent_tool_call_id="call_nested",
    )
    with owner_thread_creation_factory.for_owner_session(parent_session.session_id) as owner:
        control = Mock(wraps=owner.control_store)
        control.get_communication_outbox.return_value = Mock(communication_id="explicit")
        inbox = Mock(target_thread_id=child.child_thread_id, state="target_accepted",
                     terminal_outcome=None, admission_id="report")
        control.get_communication_inbox.return_value = inbox
        saver = Mock()
        saver.runtime_execution_outcome.return_value = "completed"
        saver.composer_queue_receipt.side_effect = lambda _, target, op: (
            Mock(disposition="opened") if target == parent_session.thread_id else
            Mock(disposition="pending_steering") if op == "report" else None
        )
        first, nested = read_delegation_tree(control, saver, parent_session.session_id, {parent_session.thread_id})
        assert first["depth"] == 1 and first["delivery_state"] == "delivered"
        assert nested["depth"] == 2 and nested["parent_thread_id"] == child.child_thread_id
        assert nested["thread_id"] == grandchild.child_thread_id and nested["delivery_state"] == "queued"
        control.get_communication_inbox.assert_called_once_with("explicit")
        saver.composer_queue_receipt.return_value = None
        saver.composer_queue_receipt.side_effect = None
        inbox.terminal_outcome = "withdrawn"
        branch, = read_delegation_tree(control, saver, parent_session.session_id, {child.child_thread_id})
        assert branch["depth"] == 1 and branch["delivery_state"] == "not_delivered"


@pytest.mark.asyncio
async def test_delegate_same_tool_call_retry_converges(
    parent_session: SessionDTO,
    session_subagent_service: SessionSubagentService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    session_catalog_store: SessionCatalogStore,
) -> None:
    first = await _delegate_from_parent_session(
        session_subagent_service, parent_session, title=None,
    )
    _, fork_title, _ = owner_thread_creation_factory.branch_labels(
        parent_session.session_id, parent_session.thread_id, operation_key="user-fork",
    )
    assert fork_title == "父会话-2"
    session_catalog_store.rename_node(parent_session.session_id, "改名后的父会话")
    again = await _delegate_from_parent_session(
        session_subagent_service, parent_session, title=None,
    )

    assert again == first
    _, preview_title, _ = owner_thread_creation_factory.branch_labels(parent_session.session_id, parent_session.thread_id)
    assert preview_title == "改名后的父会话-3"
    with owner_thread_creation_factory.for_owner_session(
        parent_session.session_id
    ) as thread_owner:
        record = thread_owner.control_store.get_thread_creation_record(first.delegation_id)
        (child,) = thread_owner.control_store.list_child_thread_rows()
        assert child.title == "父会话-1"
    assert json.loads(record.task_seed)["request_id"] is None
    assert frozen_thread_seed(record).request_id is None


@pytest.mark.asyncio
async def test_delegate_gateway_identity_is_part_of_creation_preimage(
    parent_session: SessionDTO,
    session_subagent_service: SessionSubagentService,
) -> None:
    gateway_token = set_current_gateway_id("gateway_8c772bdb36628078d9ec54d581cc8e77")
    try:
        first = await _delegate_from_parent_session(
            session_subagent_service, parent_session
        )
        assert (
            await _delegate_from_parent_session(
                session_subagent_service, parent_session
            )
            == first
        )
        changed_token = set_current_gateway_id(
            "gateway_b168e092f12bbc103a1bb5632f45a37c"
        )
        try:
            with pytest.raises(RuntimeError, match="冲突"):
                await _delegate_from_parent_session(
                    session_subagent_service, parent_session
                )
        finally:
            reset_current_gateway_id(changed_token)
    finally:
        reset_current_gateway_id(gateway_token)


@pytest.mark.asyncio
async def test_delegate_request_identity_is_part_of_creation_preimage(
    parent_session: SessionDTO,
    session_subagent_service: SessionSubagentService,
) -> None:
    request_token = set_current_request_id("request-original")
    try:
        first = await _delegate_from_parent_session(
            session_subagent_service, parent_session
        )
        assert (
            await _delegate_from_parent_session(
                session_subagent_service, parent_session
            )
            == first
        )
        changed_token = set_current_request_id("request-changed")
        try:
            with pytest.raises(RuntimeError, match="冲突"):
                await _delegate_from_parent_session(
                    session_subagent_service, parent_session
                )
        finally:
            reset_current_request_id(changed_token)
    finally:
        reset_current_request_id(request_token)


@pytest.mark.asyncio
@pytest.mark.parametrize("identity_field", ["gateway_id", "request_id"])
@pytest.mark.parametrize(
    "identity_override", [{}, {"value": ""}, {"value": " "}, {"value": 42}]
)
async def test_frozen_child_seed_rejects_missing_or_invalid_request_identity(
    parent_session: SessionDTO,
    session_subagent_service: SessionSubagentService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    identity_field: str,
    identity_override: dict[str, object],
) -> None:
    accepted = await _delegate_from_parent_session(
        session_subagent_service, parent_session
    )
    with owner_thread_creation_factory.for_owner_session(
        parent_session.session_id
    ) as thread_owner:
        record = thread_owner.control_store.get_thread_creation_record(accepted.delegation_id)
    task_seed = json.loads(record.task_seed)
    task_seed.pop(identity_field)
    if identity_override:
        task_seed[identity_field] = identity_override["value"]
    with pytest.raises(ValueError, match=identity_field):
        frozen_thread_seed(replace(record, task_seed=json.dumps(task_seed)))


@pytest.mark.asyncio
async def test_delegate_same_identity_different_preimage_conflicts(
    parent_session: SessionDTO,
    session_subagent_service: SessionSubagentService,
) -> None:
    await _delegate_from_parent_session(session_subagent_service, parent_session)
    with pytest.raises(RuntimeError, match="冲突"):
        await _delegate_from_parent_session(
            session_subagent_service,
            parent_session,
            description="同 tool call 不同 preimage 的委派内容。",
        )


@pytest.mark.asyncio
async def test_delegate_different_tool_call_creates_sibling_thread(
    parent_session: SessionDTO,
    session_subagent_service: SessionSubagentService,
) -> None:
    first = await _delegate_from_parent_session(
        session_subagent_service, parent_session, parent_tool_call_id="call_task_1"
    )
    second = await _delegate_from_parent_session(
        session_subagent_service, parent_session, parent_tool_call_id="call_task_2"
    )

    assert first.child_thread_id != second.child_thread_id
    assert first.delegation_id != second.delegation_id


@pytest.mark.asyncio
async def test_delegate_binding_failure_preserves_published_pending_intent(
    agent_plans: dict[str, str],
    parent_session: SessionDTO,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    jobs: Mock,
    validate_model_plan: AsyncMock,
) -> None:
    async def fail_binding(_session_id: str, _thread_id: str) -> None:
        raise RuntimeError("真实绑定失败")

    service = SessionSubagentService(
        workspace_id=parent_session.workspace_id,
        context_forks=Mock(),
        resolve_default_model_plan=lambda agent_id: _resolve_plan(agent_plans, agent_id),
        thread_creation_factory=owner_thread_creation_factory,
        jobs=jobs,
        initial_execution_binder=_RecordingBinder(),
        recover_thread=fail_binding,
        recovery=_TestRecovery(),
        validate_model_plan=validate_model_plan,
    )
    with pytest.raises(RuntimeError, match="真实绑定失败"):
        await _delegate_from_parent_session(service, parent_session)
    with owner_thread_creation_factory.for_owner_session(
        parent_session.session_id
    ) as thread_owner:
        control = thread_owner.control_store
        assert len(control.list_child_thread_rows()) == 1
        assert control.list_initial_execution_intents()[0].state == "pending"


@pytest.mark.asyncio
async def test_delegate_rejects_unknown_subagent_type_before_creation(
    parent_session: SessionDTO,
    session_subagent_service: SessionSubagentService,
    session_catalog_store: SessionCatalogStore,
) -> None:
    with pytest.raises(ValueError, match="当前仅支持 general-purpose"):
        await session_subagent_service.delegate(
            parent_session_id=parent_session.session_id,
            parent_thread_id=parent_session.thread_id,
            parent_agent_id="default",
            parent_job_id="job_parent",
            parent_tool_call_id="call_task",
            description="做事",
            subagent_type="unknown",
        )
    node_count = int(
        session_catalog_store.connection.execute(
            "SELECT COUNT(*) FROM nodes"
        ).fetchone()[0]
    )
    assert node_count == 1


@pytest.mark.asyncio
async def test_delegate_explicit_agent_reuses_first_default_and_rejects_changed_input(
    parent_session: SessionDTO,
    session_subagent_service: SessionSubagentService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    agent_plans: dict[str, str],
) -> None:
    first = await _delegate_from_parent_session(
        session_subagent_service, parent_session, agent_id="reviewer",
    )
    agent_plans.pop("reviewer")
    assert await _delegate_from_parent_session(
        session_subagent_service, parent_session, agent_id="reviewer",
    ) == first
    with pytest.raises(RuntimeError, match="请求意图冲突"):
        await _delegate_from_parent_session(session_subagent_service, parent_session, agent_id="default")
    with pytest.raises(ValueError, match="Agent 不存在"):
        await _delegate_from_parent_session(
            session_subagent_service, parent_session, parent_tool_call_id="another-call", agent_id="reviewer",
        )
    with owner_thread_creation_factory.for_owner_session(parent_session.session_id) as thread_owner:
        control = thread_owner.control_store
        assert [row.thread_id for row in control.list_child_thread_rows()] == [first.child_thread_id]
        selected = control.get_thread_selection(first.child_thread_id)
        assert (selected.agent_id, selected.model_plan_id) == ("reviewer", "review")


@pytest.mark.asyncio
async def test_delegate_rejects_agent_whose_model_plan_is_unavailable_before_side_effects(
    parent_session: SessionDTO,
    session_subagent_service: SessionSubagentService,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    validate_model_plan: AsyncMock,
) -> None:
    """显式切换 Agent 前先按执行期同一段判定预检；不可用即拒绝派发、不回退父方案。"""
    validate_model_plan.side_effect = ValueError(
        "Agent reviewer 的模型方案 review 当前不可用: 环境变量 TEST_REPLAY_API_KEY 未设置"
    )
    with pytest.raises(ValueError, match="当前不可用"):
        await _delegate_from_parent_session(session_subagent_service, parent_session, agent_id="reviewer")
    validate_model_plan.assert_awaited_once_with("reviewer", "review")
    with owner_thread_creation_factory.for_owner_session(parent_session.session_id) as thread_owner:
        control = thread_owner.control_store
        assert list(control.list_child_thread_rows()) == []
        assert list(control.list_initial_execution_intents()) == []


@pytest.mark.asyncio
async def test_delegate_without_real_binder_fails_closed_before_side_effects(
    agent_plans: dict[str, str],
    parent_session: SessionDTO,
    owner_thread_creation_factory: OwnerThreadCreationFactory,
    session_catalog_store: SessionCatalogStore,
    jobs: Mock,
    validate_model_plan: AsyncMock,
) -> None:
    """生产未装配真实 binder 时必须在任何持久化副作用前 fail closed。

    OpenSpec 主 spec 第 244 行：缺少 binder 时 MUST 可观测地 fail-closed
    报告 ``unavailable``，MUST NOT 静默停留 pending、MUST NOT 返回虚假
    accepted。此处断言：抛出的异常携带确定性 delegation identity，且没有
    创建任何 thread_catalog child row / admission intent。
    """
    service = SessionSubagentService(
        workspace_id=parent_session.workspace_id,
        context_forks=Mock(),
        resolve_default_model_plan=lambda agent_id: _resolve_plan(agent_plans, agent_id),
        thread_creation_factory=owner_thread_creation_factory,
        jobs=jobs,
        initial_execution_binder=None,
        recover_thread=lambda session_id, thread_id: _bind_initial_execution_for_test(
            owner_thread_creation_factory, session_id, thread_id
        ),
        recovery=_TestRecovery(),
        validate_model_plan=validate_model_plan,
    )

    with pytest.raises(SessionSubagentUnavailableError) as raised:
        await _delegate_from_parent_session(service, parent_session)

    error = raised.value
    assert error.delegation_id.startswith("del_")
    assert error.parent_session_id == parent_session.session_id
    assert error.subagent_type == "general-purpose"
    assert "unavailable" in str(error)

    # 无持久化副作用：不创建 child row，也不写 admission intent。
    node_count = int(
        session_catalog_store.connection.execute(
            "SELECT COUNT(*) FROM nodes"
        ).fetchone()[0]
    )
    assert node_count == 1
    with owner_thread_creation_factory.for_owner_session(
        parent_session.session_id
    ) as thread_owner:
        control = thread_owner.control_store
        assert control.list_child_thread_rows() == ()
        assert control.list_initial_execution_intents() == ()
