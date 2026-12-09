from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from boxteam_plugin_sdk.http import get_request_id
from fastapi import FastAPI
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage
from langgraph.checkpoint.base import empty_checkpoint

from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
    compute_capability_profile_hash,
)
from app.agents.manual_compaction_checkpoint import (
    ManualCompactionCheckpointAdapter,
    ManualCompactionSnapshot,
)
from app.api.deps import (
    get_context_compaction_service,
    get_goal_service,
    get_persistent_task_runtime,
    get_session_service,
    verify_local_token,
)
from app.api.sessions import router as sessions_router
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_prefixed_id
from app.core.job_event_bus import JobEventBus
from app.core.path_utils import SessionCatalogComponents
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.session_thread_context import session_thread_owner_scope
from app.core.workspace_identity import bind_workspace_id
from app.domain.background_work import BackgroundTaskHandle, BackgroundTaskStep
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.runtime.context_compaction import AgentSummarizationCompactor
from app.schemas.internal_v2.goal import GoalStatus, SessionGoalDTO
from app.schemas.internal_v2.node_debug import (
    NodeDebugConfigurationCreateRequest,
    NodeDebugConfigurationUpdateRequest,
    NodeDebugDebuggerContributionDTO,
)
from app.services.business.context_compaction_service import ContextCompactionService
from app.services.business.job.service import JobService, JobState
from app.services.business.message_service import MessageService
from app.services.business.persistent_tasks.goal import GoalProgressSample
from app.services.business.session_goal_service import SessionGoalService
from app.services.business.session_service import SessionService
from app.services.infrastructure.background_work_store import BackgroundWorkStore
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.node_debug.process.launch_orchestrator import (
    NodeDebugLaunchRequest,
)
from app.services.infrastructure.node_debug.service import NodeDebugService
from app.services.infrastructure.node_debug.session.session_admission import (
    NodeDebugSessionAdmission,
)
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)
from app.services.infrastructure.persistent_tasks.store import PersistentTaskStore
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.rollout_context.activation.body import (
    ResourceActivationBodyStore,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from app.services.orchestration.background_work.compaction import CompactionTaskHandler
from app.services.orchestration.background_work.registry import BackgroundTaskRegistry
from app.services.orchestration.execution_queue import ExecutionQueueService
from app.services.orchestration.owner_thread_creation_factory import (
    OwnerThreadCreationFactory,
)
from app.services.orchestration.persistent_tasks.goal import sample_goal_progress
from app.services.orchestration.resource_activation import ResourceActivationCoordinator
from app.services.orchestration.thread_residency import ThreadResidencyTracker
from tests.harness.python.run_context import TestRunContext
from tests.support.node_debug_dependencies import (
    node_debug_binding_snapshot,
    node_debug_file_paths,
)
from tests.support.rollout.fixture_output import commit_fixture_output
from tests.support.workspaces import prepare_test_workspace
from tests.unit.core.catalog_workspace_helper import (
    CatalogWorkspaceContext,
    build_catalog_workspace,
)


class _InstantJobExecutor:
    async def run(self, job: JobState) -> str:
        return "done"


class _RecordingCheckpointAdapter:
    def __init__(self, workspace: CatalogWorkspaceContext) -> None:
        self.workspace = workspace
        self.snapshot: ManualCompactionSnapshot | None = None
        self.load_calls = 0

    async def load_snapshot(self, owner: MutationIntentOwner) -> ManualCompactionSnapshot:
        assert self.workspace.resolver.main_thread_id(owner.session_id) == owner.thread_id
        self.load_calls += 1
        messages = [HumanMessage(content="旧消息"), HumanMessage(content="新消息")]
        self.snapshot = ManualCompactionSnapshot(
            owner=owner,
            raw_messages=list(messages),
        )
        return self.snapshot


class _CompactorProbe:
    def __init__(self) -> None:
        self.source_calls: list[MutationIntentOwner] = []
        self.request_calls: list[tuple[MutationIntentOwner, str, str, tuple[str, ...], bool]] = []

    def source_item_ids(self, owner: MutationIntentOwner) -> tuple[str, ...]:
        self.source_calls.append(owner)
        return ("item-old-history",)

    async def request(self, owner: MutationIntentOwner, *, agent_id: str,
                      model_plan: dict[str, object], item_ids: tuple[str, ...], manual: bool) -> SimpleNamespace:
        self.request_calls.append((owner, agent_id, model_plan["model_plan_id"], item_ids, manual))
        return SimpleNamespace(task_id="short-write-compaction")


class _StartBarrier:
    def __init__(
        self,
        entered: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        self.entered = entered
        self.release = release
        self.calls = 0

    async def launch(self, request: NodeDebugLaunchRequest) -> SimpleNamespace:
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return SimpleNamespace(owner=request.owner)


class _RuntimeProbe:
    def __init__(self, session_service: SessionService) -> None:
        self._sessions = session_service
        self.probe_sample_admission = True
        self.calls: list[str] = []
        self.items: list[SimpleNamespace] = []
        self.jobs = SimpleNamespace(list=self.list_jobs)

    async def list_jobs(self, *, session_id):
        return self.items

    async def _assert_admission_released(self, session_id: str) -> None:
        async def acquire() -> None:
            async with self._sessions.session_write_admission(session_id):
                pass

        await asyncio.wait_for(acquire(), timeout=2)

    async def sample_active_progress(self, session_id: str) -> tuple[GoalProgressSample, ...]:
        if self.probe_sample_admission:
            await self._assert_admission_released(session_id)
        self.calls.append("sample")
        return await sample_goal_progress(self, session_id)

    async def request_goal(self, session_id: str, *, objective: SessionGoalDTO | None = None) -> None:
        await self._assert_admission_released(session_id)
        self.calls.append("apply" if objective is not None else "ensure")


@dataclass(slots=True)
class _Harness:
    workspace: CatalogWorkspaceContext
    api: FastAPI
    client: httpx.AsyncClient
    session_service: SessionService
    job_service: JobService
    goal_service: SessionGoalService
    runtime: _RuntimeProbe
    compaction_service: ContextCompactionService
    checkpoint_adapter: _RecordingCheckpointAdapter
    compactor: _CompactorProbe


@pytest.fixture
async def harness(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Harness]:
    run_context = TestRunContext.from_test_file(Path(__file__))
    prepare_test_workspace(
        workspace_root=run_context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(),
    )
    workspace = build_catalog_workspace(run_context.output_root)
    bind_workspace_id(workspace.workspace_root, workspace.workspace_id)
    config = ConfigService()
    session_service = SessionService(
        config_service=config,
        trace_event_store=TraceEventStore(sessions_dir=workspace.sessions_root),
        workspace_id=workspace.workspace_id,
        path_resolver=workspace.resolver,
        creation_service=workspace.creation_service,

    )
    saver = RolloutCheckpointSaver(sessions_dir=workspace.sessions_root)
    messages = MessageService(
        main_thread_resolver=workspace.resolver.main_thread_id,
        checkpointer=saver,
        workspace_root=workspace.workspace_root,
    )
    job_service = JobService(
        job_event_bus=JobEventBus(),
        job_executor=_InstantJobExecutor(),
        session_lifecycle_guard=session_service.assert_session_active,
        input_owner=messages,
        terminal_status_writer=saver,
        execution_queue_service=ExecutionQueueService(
            sessions_dir=workspace.sessions_root,
            owner=saver,
            input_reader=lambda ref: messages.accepted_job_message(ref),
        ),
    )
    session_service.bind_job_service(job_service)
    task_state = WorkspaceStateStore(workspace_root=workspace.workspace_root)
    goal_service = SessionGoalService(
        store=PersistentTaskStore(task_state, workspace_id=workspace.workspace_id, paths=workspace.resolver),
        session_service=session_service,
        job_event_bus=JobEventBus(),
    )
    runtime = _RuntimeProbe(session_service)
    runtime.goals = goal_service

    async def sample_probe(_runtime, session_id):
        assert _runtime is runtime
        return await runtime.sample_active_progress(session_id)

    monkeypatch.setattr("app.services.orchestration.persistent_tasks.goal_control.sample_goal_progress", sample_probe)
    checkpoint_adapter = _RecordingCheckpointAdapter(workspace)
    compactor = _CompactorProbe()
    compaction_service = ContextCompactionService(
        checkpoint_adapter=checkpoint_adapter,
        job_service=job_service,
        session_service=session_service,
        config_service=config,
        summarization_compactor=compactor,
    )

    api = FastAPI()
    api.include_router(sessions_router, prefix="/api/v1")
    api.dependency_overrides[verify_local_token] = lambda: "test-local-token"
    api.dependency_overrides[get_request_id] = lambda: "test-request-id"
    api.dependency_overrides[get_session_service] = lambda: session_service
    api.dependency_overrides[get_goal_service] = lambda: goal_service
    api.dependency_overrides[get_persistent_task_runtime] = lambda: runtime
    api.dependency_overrides[get_context_compaction_service] = lambda: (
        compaction_service
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://session-short-write.test",
        timeout=10,
    ) as client:
        try:
            yield _Harness(
                workspace=workspace,
                api=api,
                client=client,
                session_service=session_service,
                job_service=job_service,
                goal_service=goal_service,
                runtime=runtime,
                compaction_service=compaction_service,
                checkpoint_adapter=checkpoint_adapter,
                compactor=compactor,
            )
        finally:
            task_state.close()
            workspace.close()


@pytest.fixture
async def readonly_compaction(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[ConfigService, RolloutCheckpointSaver, BackgroundTaskRegistry]]:
    document = {
        "config_version": 6,
        "extends": "builtin:workspace",
        "settings": {"workspace": {
            "llm": {
                "providers": {
                    "primary": {"config_ref": "#/profiles/selected"},
                    "backup_1": {"config_ref": "#/profiles/unavailable"},
                },
                "model_plans": {"default": {
                    "fallbacks": [{"provider_id": "backup_1", "model_id": "default"}],
                }},
            },
        }},
        "profiles": {
            "selected": {"extends": "builtin:workspace#/profiles/provider.primary", "settings": {
                "model_options": {
                    "api_key": "secret:sec_11111111111111111111111111111111",
                    "api_mode": {"model_info": {"max_input_tokens": 1000}},
                },
            }},
            "unavailable": {"extends": "builtin:workspace#/profiles/provider.backup_1", "settings": {
                "model_options": {"api_key": "${BOXTEAM_TEST_COMPACTION_UNRESOLVED_KEY}"},
            }},
        },
    }
    source = harness.workspace.workspace_root / ".boxteam/workspace.jsonc"
    source.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.delenv("BOXTEAM_TEST_COMPACTION_UNRESOLVED_KEY", raising=False)

    async def reject_credentials(*_args, **_kwargs):
        pytest.fail("手动压缩只读检查不得解析所选模型或fallback凭据")

    def reject_model(*_args, **_kwargs):
        pytest.fail("手动压缩只读检查不得构造模型或Agent Graph")

    monkeypatch.setattr(ConfigService, "prepare_llm_credentials", reject_credentials)
    monkeypatch.setattr("app.runtime.provider_model.build_model_from_provider", reject_model)
    monkeypatch.setattr("app.runtime.agent_runtime.prepare_agent_model", reject_model)
    config = ConfigService(config_dir=Path.cwd() / "configs", workspace_root=harness.workspace.workspace_root)
    with RolloutCheckpointSaver(harness.workspace.sessions_root) as saver:
        trace = TraceEventStore(sessions_dir=harness.workspace.sessions_root)
        handler = CompactionTaskHandler(
            saver=saver, config=config, trace_sink=trace,
            workspace_id=harness.workspace.workspace_id, workspace_root=harness.workspace.workspace_root,
            session_catalog=SessionCatalogComponents(harness.workspace.sessions_root, harness.workspace.resolver,
                                                    harness.workspace.creation_service),
            activation=ResourceActivationCoordinator(registry=ResourceRegistry(), saver=saver,
                body_store=ResourceActivationBodyStore(saver._storage, saver._detail_store)),
            registry=lambda: registry,
        )
        # 本组只验真实登记边界；暂停执行步骤，避免将摘要生成混入只读入口验收。
        barrier = asyncio.Event()

        async def pause_generation(_handle: BackgroundTaskHandle) -> BackgroundTaskStep:
            await barrier.wait()
            raise AssertionError("登记验收不应执行摘要生成")

        monkeypatch.setattr(handler, "step", pause_generation)
        registry = BackgroundTaskRegistry(
            store=BackgroundWorkStore(sessions_dir=harness.workspace.sessions_root),
            residency_tracker=ThreadResidencyTracker(), handlers=(handler,),
        )
        service = ContextCompactionService(
            checkpoint_adapter=ManualCompactionCheckpointAdapter(checkpointer=saver),
            job_service=harness.job_service,
            session_service=harness.session_service,
            summarization_compactor=AgentSummarizationCompactor(
                config_service=config, saver=saver, registry=registry, sessions=harness.session_service),
        )
        harness.api.dependency_overrides[get_context_compaction_service] = lambda: service
        try:
            yield config, saver, registry
        finally:
            await registry.stop()
            await trace.close()
            await config.close()


@pytest.mark.parametrize("target", ["skipped", "scheduled", "child"])
async def test_compact_http_uses_readonly_configuration_and_only_schedules(
    harness: _Harness, readonly_compaction, frozen_provider_prepare, target: str,
) -> None:
    """真实HTTP路由、配置、规划与checkpoint只登记请求，不生成或应用摘要。"""
    config, saver, registry = readonly_compaction
    runtime = config.get_agent_runtime_config("default")
    assert len(runtime["models"]) == 2
    assert runtime["models"][0]["api_mode"]["model_info"]["max_input_tokens"] == 1000
    session_id = await harness.workspace.create_session("只读手动压缩")
    main_thread = harness.workspace.resolver.main_thread_id(session_id)
    thread_id = main_thread
    if target == "child":
        profile = {**DEEP_AGENT_CAPABILITY_PROFILE, "thread_role": "child"}
        factory = OwnerThreadCreationFactory(
            sessions_root=harness.workspace.sessions_root, workspace_id=harness.workspace.workspace_id,
            path_resolver=harness.workspace.resolver,
        )
        with factory.for_owner_session(session_id) as creation:
            child = await creation.create(
                idempotency_key="readonly-compaction-child", session_id=session_id, thread_id=None,
                delegation_id=None, initial_state="idle", artifact_manifest={}, session_metadata={
                    "graph_binding": {**asdict(DEEP_AGENT_GRAPH_BINDING),
                        "capability_profile_hash": compute_capability_profile_hash(capability_profile=profile)},
                    "capability_profile": profile, "task_seed": None, "task_reference": None,
                },
            )
        thread_id = child.child_thread_id
        assert thread_id != main_thread
    completed_history = target != "skipped"
    # 仅准备已有历史；压缩请求本身必须经过下面的真实HTTP入口。
    for seeded_thread in dict.fromkeys((main_thread, thread_id)):
        seeded_owner = MutationIntentOwner(session_id, seeded_thread)
        user = HumanMessage(id=f"preview-user-{seeded_thread}", content="保留原始历史与约束。" * 100)
        accepted = saver.accept_turn(
            session_id, thread_id=seeded_thread, accepted_ingress_id=user.id,
            acceptance_idempotency_key=f"preview-acceptance-{seeded_thread}", job_id=f"preview-job-{seeded_thread}",
            admission_idempotency_key=f"preview-admission-{seeded_thread}", payload=user.content,
            root_item_id=f"item-{user.id}",
        )
        admission = saver.execution_admission(
            session_id, thread_id=seeded_thread, execution_id=str(accepted["initial_execution_id"]),
        )
        user = saver.accepted_user_message(
            session_id, thread_id=seeded_thread, job_id=admission.job_id, message_id=user.id,
        )[1]
        messages: list[AnyMessage] = [user]
        with (
            session_thread_owner_scope(seeded_owner, langgraph_thread_id=seeded_thread),
            execution_admission_scope(admission, langgraph_thread_id=seeded_thread),
        ):
            if completed_history and seeded_thread == thread_id:
                snapshot = frozen_provider_prepare(saver, key=f"preview-history-{seeded_thread}")
                messages.append(AIMessage(
                    id=f"preview-answer-{seeded_thread}", content="历史回答已完成。",
                    response_metadata={"model_call_id": snapshot.model_call_id, "phase": "final_answer"},
                ))
                commit_fixture_output(saver, messages=messages)
            checkpoint = empty_checkpoint()
            checkpoint["channel_values"] = {"messages": messages}
            checkpoint["channel_versions"] = {"messages": "1"}
            checkpoint["updated_channels"] = ["messages"]
            saver.put(build_checkpoint_config(seeded_thread), checkpoint,
                      {"source": "preview-history-fixture", "step": 1, "writes": {}}, {"messages": "1"})
        if completed_history and seeded_thread == thread_id:
            # 最新输入保留在摘要范围外；前一闭合问答才是可压缩历史。
            tail_id = f"preview-tail-{seeded_thread}"
            tail = saver.accept_turn(
                session_id, thread_id=seeded_thread, accepted_ingress_id=tail_id,
                acceptance_idempotency_key=f"accept-{tail_id}", job_id=f"job-{tail_id}",
                admission_idempotency_key=f"admit-{tail_id}", payload="最新问题不可被摘要覆盖。",
                root_item_id=f"item-{tail_id}",
            )
            tail_admission = saver.execution_admission(
                session_id, thread_id=seeded_thread, execution_id=str(tail["initial_execution_id"]),
            )
            messages.append(saver.accepted_user_message(
                session_id, thread_id=seeded_thread, job_id=tail_admission.job_id, message_id=tail_id)[1])
            with (session_thread_owner_scope(seeded_owner, langgraph_thread_id=seeded_thread),
                  execution_admission_scope(tail_admission, langgraph_thread_id=seeded_thread)):
                checkpoint = empty_checkpoint()
                checkpoint["channel_values"] = {"messages": messages}
                checkpoint["channel_versions"] = {"messages": "2"}
                checkpoint["updated_channels"] = ["messages"]
                saver.put(build_checkpoint_config(seeded_thread), checkpoint,
                          {"source": "preview-tail-fixture", "step": 2, "writes": {}}, {"messages": "2"})
    owner = MutationIntentOwner(session_id, thread_id)
    before_items = saver.read_canonical_items(session_id, thread_id)
    adapter = ManualCompactionCheckpointAdapter(checkpointer=saver)
    before = await adapter.load_snapshot(owner)
    assert before is not None
    with session_thread_owner_scope(owner, langgraph_thread_id=thread_id):
        checkpoint_before = saver.get_tuple(build_checkpoint_config(thread_id))
    main_owner = MutationIntentOwner(session_id, main_thread)
    main_before = await adapter.load_snapshot(main_owner)
    main_items = saver.read_canonical_items(session_id, main_thread)

    response = await harness.client.post(
        f"/api/v1/sessions/{session_id}/compact",
        params={"thread_id": thread_id} if target == "child" else {},
    )

    assert response.status_code == 200, response.text
    assert response.json()["request_id"] == "test-request-id"
    data = response.json()["data"]
    expected_count = 3 if completed_history else 1
    assert data["session_id"] == session_id
    assert data["status"] == ("scheduled" if completed_history else "skipped")
    assert {field: data[field] for field in (
        "before_message_count", "effective_message_count_before", "effective_message_count_after",
        "summarized_message_count", "retained_message_count",
    )} == {
        "before_message_count": expected_count,
        "effective_message_count_before": expected_count,
        "effective_message_count_after": expected_count,
        "summarized_message_count": 0,
        "retained_message_count": expected_count,
    }
    after = await adapter.load_snapshot(owner)
    assert after is not None
    assert after.raw_messages == before.raw_messages
    assert saver.read_canonical_items(session_id, thread_id) == before_items
    assert not any(item.semantic_kind == "compaction_summary" for item in before_items)
    with session_thread_owner_scope(owner, langgraph_thread_id=thread_id):
        assert saver.get_tuple(build_checkpoint_config(thread_id)) == checkpoint_before
    handles = registry.list_handles(session_id)
    with saver._storage.storage.read_connection(session_id, thread_id) as connection:
        candidates = connection.execute(
            "SELECT candidate_id,task_id,apply_on_next_request,result_detail_ref,applied_view_id "
            "FROM context_compaction_candidates").fetchall()
    if completed_history:
        assert len(handles) == 1
        handle = handles[0]
        assert (handle.session_id, handle.thread_id, handle.task_id) == (session_id, thread_id, data["task_id"])
        assert handle.status in {"pending", "running"}
        assert candidates == [(handle.task_id, handle.task_id, 1, None, None)]
        frozen = saver._storage.compactions.read(session_id, thread_id, handle.task_id)
        assert (frozen.session_id, frozen.thread_id) == (session_id, thread_id)
        assert tuple(ref.ref_id for ref in frozen.refs) == tuple(item.item_id for item in before_items[:-1])
    else:
        assert handles == [] and candidates == []
    if target == "child":
        assert await adapter.load_snapshot(main_owner) == main_before
        assert saver.read_canonical_items(session_id, main_thread) == main_items
    # 原harness探针不参与这条路径，不能用它们的固定cutoff冒充真实规划。
    assert harness.compactor.source_calls == harness.compactor.request_calls == []
    assert harness.checkpoint_adapter.load_calls == 0


async def test_compact_http_rejects_foreign_and_invalid_thread_before_checkpoint_access(
    harness: _Harness, readonly_compaction, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = await harness.workspace.create_session("目标会话")
    other_session = await harness.workspace.create_session("外来会话")
    foreign_thread = harness.workspace.resolver.main_thread_id(other_session)

    async def reject_checkpoint(*_args, **_kwargs):
        pytest.fail("非法Thread必须在任何checkpoint读取或写入前被拒绝")

    monkeypatch.setattr(ManualCompactionCheckpointAdapter, "load_snapshot", reject_checkpoint)
    def reject_source(*_args, **_kwargs):
        pytest.fail("非法Thread不得读取或登记压缩候选")

    monkeypatch.setattr(AgentSummarizationCompactor, "source_item_ids", reject_source)
    monkeypatch.setattr(AgentSummarizationCompactor, "request", reject_checkpoint)
    foreign = await harness.client.post(
        f"/api/v1/sessions/{session_id}/compact", params={"thread_id": foreign_thread},
    )
    invalid = await harness.client.post(
        f"/api/v1/sessions/{session_id}/compact", params={"thread_id": "../invalid-thread"},
    )
    assert foreign.status_code == 404, foreign.text
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()["detail"][0]["loc"] == ["query", "thread_id"]


@pytest.mark.asyncio
async def test_active_short_write_endpoints_keep_their_contracts(
    harness: _Harness,
) -> None:
    session_id = await harness.workspace.create_session(
        "原始标题",
    )
    thread_id = harness.workspace.resolver.main_thread_id(session_id)
    path = f"/api/v1/sessions/{session_id}/threads/{thread_id}/selection"
    initial_node = harness.workspace.node(session_id)

    update = await harness.client.patch(
        path, json={"expected_revision": 1, "agent_id": "coder", "model_plan_id": "default"},
    )
    assert update.status_code == 200, update.text
    assert update.json()["data"] == {
        "session_id": session_id, "thread_id": thread_id, "agent_id": "coder",
        "model_plan_id": "default", "revision": 2,
    }
    assert harness.workspace.node(session_id) == initial_node
    assert (await harness.client.get(path)).json()["data"] == update.json()["data"]

    compact = await harness.client.post(f"/api/v1/sessions/{session_id}/compact")
    assert compact.status_code == 200, compact.text
    assert compact.json()["data"]["status"] == "scheduled"
    assert harness.checkpoint_adapter.load_calls == 1
    owner = MutationIntentOwner(session_id, harness.workspace.resolver.main_thread_id(session_id))
    assert harness.compactor.source_calls == [owner]
    assert harness.compactor.request_calls == [(
        owner, "coder", "default", ("item-old-history",), True,
    )]
    assert compact.json()["data"]["task_id"] == "short-write-compaction"

    created = await harness.client.put(
        f"/api/v1/sessions/{session_id}/goal",
        json={"objective": "完成第一目标", "operation_id": "create-goal", "expected_control_revision": 0},
    )
    assert created.status_code == 200, created.text
    assert created.json()["data"]["goal"]["objective"] == "完成第一目标"

    updated = await harness.client.put(
        f"/api/v1/sessions/{session_id}/goal",
        json={"objective": "完成更新后的目标", "operation_id": "edit-goal", "expected_control_revision": 1},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["goal"]["objective"] == "完成更新后的目标"

    cleared = await harness.client.request("DELETE", f"/api/v1/sessions/{session_id}/goal",
        json={"operation_id": "clear-goal", "expected_control_revision": 2})
    assert cleared.status_code == 200, cleared.text
    main = harness.workspace.resolver.main_thread_id(session_id)
    assert created.json()["data"]["thread_id"] == updated.json()["data"]["thread_id"] == main
    assert cleared.json()["data"] == {"session_id": session_id, "thread_id": main, "operation_id": "clear-goal",
        "status": "applied", "control_revision": 3, "sync_version": 3, "goal": None}
    assert await harness.goal_service.get(session_id) is None
    assert harness.runtime.calls == ["ensure", "apply", "ensure", "sample"]


@pytest.mark.parametrize("action", ["pause", "replace", "clear"])
async def test_stale_goal_control_request_cannot_freeze_current_job_time(harness: _Harness, action):
    from datetime import UTC, datetime, timedelta

    session_id = await harness.workspace.create_session("CAS 前只读采样")
    goal = await harness.goal_service.set(session_id, objective="继续累计当前目标用时")
    await harness.goal_service.account_job(session_id, job_id="job-running", tokens=5, elapsed_seconds=3)
    from app.schemas.internal_v2.task_usage import TaskExecutionReferenceDTO
    harness.goal_service._store.bind_execution(goal.goal_id, "job-running", TaskExecutionReferenceDTO(
        session_id=session_id, thread_id=goal.thread_id, execution_id="execution-running",
        started_at=datetime.now(UTC) - timedelta(seconds=10), control_revision=goal.control_revision), datetime.now(UTC))
    harness.runtime.items = [SimpleNamespace(job_id="job-running", status=SimpleNamespace(value="running"),
        created_at=datetime.now(UTC) - timedelta(seconds=10))]

    if action == "clear":
        response = await harness.client.request("DELETE", f"/api/v1/sessions/{session_id}/goal",
            json={"operation_id": f"stale-{action}", "expected_control_revision": 0})
    else:
        response = await harness.client.put(f"/api/v1/sessions/{session_id}/goal", json={
            "operation_id": f"stale-{action}", "expected_control_revision": 0,
            **({"status": "paused"} if action == "pause" else {"objective": "不得覆盖", "replace": True}),
        })

    assert response.status_code == 409, response.text
    unchanged = await harness.goal_service.get(session_id)
    assert unchanged.goal_id == goal.goal_id and unchanged.status == GoalStatus.active
    assert unchanged.time_used_seconds == 3
    assert not unchanged.accounted_jobs["job-running"].time_closed
    accounted = await harness.goal_service.account_job(session_id, job_id="job-running", tokens=8, elapsed_seconds=20)
    assert accounted.time_used_seconds == 20 and accounted.tokens_used == 8
    assert (await harness.goal_service.get_operation(session_id, f"stale-{action}")).status == "unknown"


@pytest.mark.asyncio
async def test_thread_selection_update_keeps_not_found_for_missing_and_folder_nodes(
    harness: _Harness,
) -> None:
    folder_id = harness.workspace.create_folder("仅供目录使用")
    missing_session_id = "ses_00000000000070008000000000000000"
    thread_id = create_prefixed_id("thr")

    missing = await harness.client.patch(
        f"/api/v1/sessions/{missing_session_id}/threads/{thread_id}/selection",
        json={"expected_revision": 1, "agent_id": "coder"},
    )
    folder = await harness.client.patch(
        f"/api/v1/sessions/{folder_id}/threads/{thread_id}/selection",
        json={"expected_revision": 1, "agent_id": "coder"},
    )

    assert missing.status_code == 404, missing.text
    assert folder.status_code == 404, folder.text
    assert harness.workspace.node(folder_id).name == "仅供目录使用"


@pytest.mark.asyncio
async def test_thread_selection_update_rejects_title_payload(
    harness: _Harness,
) -> None:
    session_id = await harness.workspace.create_session("保持原名")
    thread_id = harness.workspace.resolver.main_thread_id(session_id)

    response = await harness.client.patch(
        f"/api/v1/sessions/{session_id}/threads/{thread_id}/selection",
        json={"expected_revision": 1, "agent_id": "coder", "title": "不得经同步接口改名"},
    )

    assert response.status_code == 422, response.text
    assert harness.workspace.node(session_id).name == "保持原名"


@pytest.mark.asyncio
async def test_admitted_thread_selection_update_finishes_before_delete_drain(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = await harness.workspace.create_session(
        "删除前标题",
    )
    thread_id = harness.workspace.resolver.main_thread_id(session_id)
    path = f"/api/v1/sessions/{session_id}/threads/{thread_id}/selection"
    write_admitted = asyncio.Event()
    continue_write = asyncio.Event()
    preparation_drain_started = asyncio.Event()
    drain_snapshot: tuple[str, int] | None = None
    original_admission = harness.job_service.thread_input_admission
    original_drain = harness.job_service.drain_preparations

    @asynccontextmanager
    async def pause_after_admission(current_session_id: str, current_thread_id: str):
        async with original_admission(current_session_id, current_thread_id):
            assert (current_session_id, current_thread_id) == (session_id, thread_id)
            write_admitted.set()
            await continue_write.wait()
            yield

    async def observe_preparation_drain(session_ids):
        assert session_ids == [session_id]
        preparation_drain_started.set()
        await original_drain(session_ids)

    monkeypatch.setattr(harness.job_service, "thread_input_admission", pause_after_admission)
    monkeypatch.setattr(harness.job_service, "drain_preparations", observe_preparation_drain)

    async def fail_drain(current_session_id: str) -> None:
        nonlocal drain_snapshot
        assert current_session_id == session_id
        node = harness.workspace.node(session_id)
        assert node.state == "deleting"
        selection = await harness.session_service.thread_selection(session_id, thread_id)
        drain_snapshot = (selection.agent_id, selection.revision)
        raise RuntimeError("injected drain failure")

    harness.workspace.delete_service.set_session_drain_callback(fail_drain)
    update_task = asyncio.create_task(
        harness.client.patch(path, json={"expected_revision": 1, "agent_id": "coder"})
    )
    delete_task: asyncio.Task[object] | None = None
    try:
        await asyncio.wait_for(write_admitted.wait(), timeout=3)
        delete_task = asyncio.create_task(
            harness.job_service.run_session_control_operation(
                session_id,
                lambda: harness.workspace.resolver.delete_subtree(idempotency_key=f"short-write-delete-{session_id}", root_node_id=session_id),
                deadline=asyncio.get_running_loop().time() + 30,
            )
        )
        await asyncio.wait_for(preparation_drain_started.wait(), timeout=3)
        assert harness.workspace.node(session_id).state == "active"
        assert not update_task.done()
        late_update = await asyncio.wait_for(
            harness.client.patch(path, json={"expected_revision": 1, "agent_id": "coder"}),
            timeout=3,
        )
        assert late_update.status_code == 409, late_update.text
        assert late_update.json()["detail"]["code"] == "session_deletion_pending"
        continue_write.set()

        update = await asyncio.wait_for(update_task, timeout=3)
        assert update.status_code == 200, update.text
        assert update.json()["data"]["agent_id"] == "coder"
        with pytest.raises(RuntimeError, match="injected drain failure"):
            await asyncio.wait_for(delete_task, timeout=3)

        assert drain_snapshot == ("coder", 2)
        assert harness.workspace.node(session_id).name == "删除前标题"
        assert harness.workspace.node(session_id).state == "deleting"
        assert harness.workspace.session_dir(session_id).is_dir()
    finally:
        continue_write.set()
        pending = [
            task
            for task in (update_task, delete_task)
            if task is not None
        ]
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_deleting_session_rejects_all_new_short_write_endpoints(
    harness: _Harness,
) -> None:
    session_id = await harness.workspace.create_session(
        "保持原状",
        current_model_plan_id="default",
    )

    async def fail_drain(current_session_id: str) -> None:
        assert current_session_id == session_id
        assert harness.workspace.node(session_id).state == "deleting"
        raise RuntimeError("injected drain failure")

    harness.workspace.delete_service.set_session_drain_callback(fail_drain)
    with pytest.raises(RuntimeError, match="injected drain failure"):
        await harness.job_service.run_session_control_operation(
            session_id,
            lambda: harness.workspace.resolver.delete_subtree(idempotency_key=f"short-write-delete-{session_id}", root_node_id=session_id),
            deadline=asyncio.get_running_loop().time() + 30,
        )
    harness.runtime.probe_sample_admission = False

    update = await harness.client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"agent_id": "coder"},
    )
    compact = await harness.client.post(f"/api/v1/sessions/{session_id}/compact")
    goal_set = await harness.client.put(
        f"/api/v1/sessions/{session_id}/goal",
        json={"objective": "不得创建", "operation_id": "deleted-set", "expected_control_revision": 0},
    )
    goal_clear = await harness.client.request("DELETE", f"/api/v1/sessions/{session_id}/goal",
        json={"operation_id": "deleted-clear", "expected_control_revision": 0})

    responses = [update, compact, goal_set, goal_clear]
    assert [response.status_code for response in responses] == [409, 409, 409, 409]
    assert all(
        response.json()["detail"]["code"] == "session_deletion_pending"
        for response in responses
    )
    assert harness.workspace.node(session_id).name == "保持原状"
    assert (await harness.session_service.get(session_id)).title == "保持原状"
    assert await harness.goal_service.get(session_id) is None
    assert harness.checkpoint_adapter.load_calls == 0
    assert harness.compactor.source_calls == harness.compactor.request_calls == []
    assert harness.workspace.node(session_id).state == "deleting"
    assert harness.workspace.session_dir(session_id).is_dir()


@pytest.fixture
def node_debug(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> NodeDebugService:
    # 调试服务读取显式配置入口；空工作区不再隐式回退到用户配置。
    (harness.workspace.workspace_root / ".boxteam/workspace.jsonc").write_text(
        json.dumps({"config_version": 6, "extends": "builtin:workspace", "settings": {}}), encoding="utf-8",
    )
    service = NodeDebugService(
        workspace_root=harness.workspace.workspace_root,
        file_paths=node_debug_file_paths(harness.workspace.workspace_root),
        config_service=ConfigService(workspace_root=harness.workspace.workspace_root),
        session_store=NodeDebugSessionStore(harness.workspace.resolver),
        session_admission=NodeDebugSessionAdmission(
            session_service=harness.session_service,
            path_resolver=harness.workspace.resolver,
        ),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )
    # 本组验证 Session 准入／删除竞争；插件发现是明确替身，不访问开发 Gateway。
    contribution = NodeDebugDebuggerContributionDTO(
        **node_debug_binding_snapshot().model_dump(), label="Node Inspector", configuration_schema={},
    )
    monkeypatch.setattr(service, "resolve_node_debugger_binding", AsyncMock(return_value=contribution))
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["get_state", "get_variables"])
@pytest.mark.parametrize("blocked_stage", ["claim", "source"])
async def test_node_debug_state_read_finishes_before_delete_drain(
    harness: _Harness,
    node_debug: NodeDebugService,
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
    blocked_stage: str,
) -> None:
    session_id = await harness.workspace.create_session(
        "状态读取等待删除 drain", current_model_plan_id="default"
    )
    thread_id = harness.workspace.resolver.main_thread_id(session_id)
    session_path = harness.workspace.session_dir(session_id)
    harness.workspace.resolver.bind_session_drain_callback(node_debug.drain_session)
    read_entered = asyncio.Event()
    release_read = asyncio.Event()
    drain_attempted = asyncio.Event()

    if blocked_stage == "claim":
        original_reconcile_claim = node_debug._lifecycle.reconcile_persisted_claim
        pause_claim_once = True

        async def pause_claim(owner: tuple[str, str], *, retry_lost: bool = False):
            nonlocal pause_claim_once
            if pause_claim_once:
                pause_claim_once = False
                read_entered.set()
                await release_read.wait()
            return await original_reconcile_claim(owner, retry_lost=retry_lost)

        monkeypatch.setattr(
            node_debug._lifecycle, "reconcile_persisted_claim", pause_claim
        )
    else:
        original_reconcile_sources = node_debug._reconcile_run_sources
        pause_source_once = True

        async def pause_source(owner: tuple[str, str], runtime: object) -> None:
            nonlocal pause_source_once
            if pause_source_once:
                pause_source_once = False
                read_entered.set()
                await release_read.wait()
            await original_reconcile_sources(owner, runtime)

        monkeypatch.setattr(node_debug, "_reconcile_run_sources", pause_source)

    delete_gate = harness.workspace.delete_service._session_gate
    original_exclusive = delete_gate.exclusive

    @asynccontextmanager
    async def observe_drain_gate(current_session_id: str) -> AsyncIterator[None]:
        if current_session_id == session_id:
            drain_attempted.set()
        async with original_exclusive(current_session_id):
            yield

    monkeypatch.setattr(delete_gate, "exclusive", observe_drain_gate)
    read_task = asyncio.create_task(
        node_debug.get_state(session_id, thread_id)
        if reader == "get_state"
        else node_debug.get_variables(session_id=session_id, thread_id=thread_id)
    )
    delete_task = asyncio.create_task(
        harness.workspace.delete_service.delete(
            idempotency_key=f"node-debug-{reader}-{blocked_stage}-read-delete",
            root_node_id=session_id,
        )
    )
    try:
        await asyncio.wait_for(read_entered.wait(), timeout=3)
        await asyncio.wait_for(drain_attempted.wait(), timeout=3)
        assert harness.workspace.node(session_id).state == "deleting"
        assert session_path.is_dir()
        assert not read_task.done()
        assert not delete_task.done()

        release_read.set()
        if reader == "get_state":
            state = await asyncio.wait_for(read_task, timeout=3)
            assert state.status == "idle"
        else:
            with pytest.raises(RuntimeError, match="只有暂停在源码断点"):
                await asyncio.wait_for(read_task, timeout=3)
        await asyncio.wait_for(delete_task, timeout=3)
        assert not session_path.exists()
    finally:
        release_read.set()
        for task in (read_task, delete_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(read_task, delete_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cross_session_configuration_copy_releases_source_gate_after_snapshot(
    harness: _Harness,
    node_debug: NodeDebugService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_session_id = await harness.workspace.create_session(
        "复制来源", current_model_plan_id="default"
    )
    target_session_id = await harness.workspace.create_session(
        "复制目标", current_model_plan_id="default"
    )
    source_thread_id = harness.workspace.resolver.main_thread_id(source_session_id)
    target_thread_id = harness.workspace.resolver.main_thread_id(target_session_id)
    (harness.workspace.workspace_root / "main.mjs").write_text(
        "console.log('copy');\n", encoding="utf-8"
    )
    source_state = await node_debug.create_configuration(
        NodeDebugConfigurationCreateRequest(
            session_id=source_session_id,
            thread_id=source_thread_id,
            name="来源原名",
            script_path="main.mjs",
        )
    )
    configuration_id = source_state.active_configuration_id
    assert configuration_id is not None

    original_admission = harness.session_service.session_write_admission
    source_snapshot_ready = asyncio.Event()
    resume_copy = asyncio.Event()
    active_sessions: set[str] = set()
    admitted_sessions: list[str] = []
    max_active_sessions = 0
    paused_source_once = False

    @asynccontextmanager
    async def track_session_gate(
        current_session_id: str, *, new_operation: bool = False, thread_id: str | None = None,
    ) -> AsyncIterator[None]:
        nonlocal max_active_sessions, paused_source_once
        async with original_admission(current_session_id, new_operation=new_operation, thread_id=thread_id):
            active_sessions.add(current_session_id)
            admitted_sessions.append(current_session_id)
            max_active_sessions = max(max_active_sessions, len(active_sessions))
            try:
                yield
            finally:
                active_sessions.remove(current_session_id)
        if current_session_id == source_session_id and not paused_source_once:
            paused_source_once = True
            source_snapshot_ready.set()
            await resume_copy.wait()

    monkeypatch.setattr(
        harness.session_service,
        "session_write_admission",
        track_session_gate,
    )
    copy_task = asyncio.create_task(
        node_debug.copy_configuration(
            source_session_id=source_session_id,
            target_session_id=target_session_id,
            configuration_id=configuration_id,
            source_thread_id=source_thread_id,
            target_thread_id=target_thread_id,
        )
    )
    try:
        await asyncio.wait_for(source_snapshot_ready.wait(), timeout=3)
        updated = await node_debug.update_configuration(
            configuration_id,
            NodeDebugConfigurationUpdateRequest(
                session_id=source_session_id,
                thread_id=source_thread_id,
                name="来源新名",
                script_path="main.mjs",
            ),
        )
        assert updated.configurations[0].name == "来源新名"

        resume_copy.set()
        copied = await asyncio.wait_for(copy_task, timeout=3)
        assert copied.name == "来源原名"
        assert max_active_sessions == 1
        assert admitted_sessions == [
            source_session_id,
            source_session_id,
            target_session_id,
        ]
        assert active_sessions == set()

        same_session_copy = await node_debug.copy_configuration(
            source_session_id=source_session_id,
            target_session_id=source_session_id,
            configuration_id=configuration_id,
            source_thread_id=source_thread_id,
            target_thread_id=source_thread_id,
            name="同会话副本",
        )
        assert same_session_copy.name == "同会话副本"
        assert admitted_sessions == [
            source_session_id,
            source_session_id,
            target_session_id,
            source_session_id,
        ]
        assert max_active_sessions == 1
    finally:
        resume_copy.set()
        if not copy_task.done():
            copy_task.cancel()
        await asyncio.gather(copy_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_admitted_node_debug_start_finishes_before_delete_drain(
    harness: _Harness,
    node_debug: NodeDebugService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = await harness.workspace.create_session(
        "等待调试启动完成", current_model_plan_id="default"
    )
    thread_id = harness.workspace.resolver.main_thread_id(session_id)
    launch_entered = asyncio.Event()
    release_start = asyncio.Event()
    drain_attempted = asyncio.Event()
    launch = _StartBarrier(launch_entered, release_start)
    monkeypatch.setattr(node_debug, "_create_launch_orchestrator", lambda: launch)
    harness.workspace.resolver.bind_session_drain_callback(node_debug.drain_session)

    delete_gate = harness.workspace.delete_service._session_gate
    original_exclusive = delete_gate.exclusive

    @asynccontextmanager
    async def observe_drain_gate(current_session_id: str) -> AsyncIterator[None]:
        if current_session_id == session_id:
            drain_attempted.set()
        async with original_exclusive(current_session_id):
            yield

    monkeypatch.setattr(delete_gate, "exclusive", observe_drain_gate)
    start_task = asyncio.create_task(
        node_debug.start(
            session_id=session_id,
            thread_id=thread_id,
            path="main.mjs",
            args=[],
            breakpoints=[],
            gateway_id="gateway_test",
            request_id="request_admitted_start",
        )
    )
    delete_task: asyncio.Task[object] | None = None
    try:
        await asyncio.wait_for(launch_entered.wait(), timeout=3)
        delete_task = asyncio.create_task(
            harness.workspace.delete_service.delete(
                idempotency_key="node-debug-admitted-start-delete",
                root_node_id=session_id,
            )
        )
        await asyncio.wait_for(drain_attempted.wait(), timeout=3)

        assert harness.workspace.node(session_id).state == "deleting"
        assert not start_task.done()
        assert not delete_task.done()

        release_start.set()
        await asyncio.wait_for(start_task, timeout=3)
        await asyncio.wait_for(delete_task, timeout=3)
        assert launch.calls == 1
    finally:
        release_start.set()
        pending = [start_task]
        if delete_task is not None:
            pending.append(delete_task)
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_node_debug_start_after_drain_cannot_spawn_before_session_rename(
    harness: _Harness,
    node_debug: NodeDebugService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = await harness.workspace.create_session(
        "排空后的调试启动", current_model_plan_id="default"
    )
    thread_id = harness.workspace.resolver.main_thread_id(session_id)
    drain_finished = asyncio.Event()
    release_rename = asyncio.Event()
    admission_attempted = asyncio.Event()
    launch_entered = asyncio.Event()
    launch = _StartBarrier(launch_entered, asyncio.Event())
    monkeypatch.setattr(node_debug, "_create_launch_orchestrator", lambda: launch)

    async def pause_after_owner_drain(current_session_id: str) -> None:
        await node_debug.drain_session(current_session_id)
        drain_finished.set()
        await release_rename.wait()

    harness.workspace.resolver.bind_session_drain_callback(pause_after_owner_drain)
    original_admission = harness.session_service.session_write_admission

    @asynccontextmanager
    async def observe_start_admission(
        current_session_id: str, *, new_operation: bool = False, thread_id: str | None = None,
    ) -> AsyncIterator[None]:
        if current_session_id == session_id:
            admission_attempted.set()
        async with original_admission(current_session_id, new_operation=new_operation, thread_id=thread_id):
            yield

    monkeypatch.setattr(
        harness.session_service,
        "session_write_admission",
        observe_start_admission,
    )
    delete_task = asyncio.create_task(
        harness.workspace.delete_service.delete(
            idempotency_key="node-debug-late-start-delete",
            root_node_id=session_id,
        )
    )
    start_task: asyncio.Task[object] | None = None
    try:
        await asyncio.wait_for(drain_finished.wait(), timeout=3)
        assert harness.workspace.node(session_id).state == "deleting"
        assert harness.workspace.session_dir(session_id).is_dir()

        start_task = asyncio.create_task(
            node_debug.start(
                session_id=session_id,
                thread_id=thread_id,
                path="main.mjs",
                args=[],
                breakpoints=[],
                gateway_id="gateway_test",
                request_id="request_after_drain",
            )
        )
        await asyncio.wait_for(admission_attempted.wait(), timeout=3)
        assert not start_task.done()
        assert launch.calls == 0

        release_rename.set()
        await asyncio.wait_for(delete_task, timeout=3)
        with pytest.raises((FileNotFoundError, SessionDeletionPendingError)) as error:
            await asyncio.wait_for(start_task, timeout=3)
        assert "不存在或已删除" in str(
            error.value
        ) or "session_deletion_pending" in str(error.value)
        assert launch.calls == 0
    finally:
        release_rename.set()
        pending = [delete_task]
        if start_task is not None:
            pending.append(start_task)
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
