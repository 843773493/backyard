from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Event
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import CheckpointTuple, empty_checkpoint
from langgraph.types import StateSnapshot

from app.abstractions.tool_selection import ToolSelectionSnapshot
from app.abstractions.turn_terminal_status import (
    ToolResultCompletion,
    ToolResultRecovery,
)
from app.agents.checkpoint_recovery import CheckpointRecoveryRejectedError
from app.agents.execution_checkpoint import AcceptedExecutionInput
from app.agents.graph_binding import DEEP_AGENT_GRAPH_BINDING
from app.agents.policy import ToolPolicyResolver
from app.agents.skill_catalog import (
    build_workspace_skill_catalog,
    start_workspace_skill_catalog_publication,
)
from app.agents.tools.testing import create_test_tool
from app.core.execution_admission_context import require_current_execution_admission
from app.core.model_delta_context import (
    AgentRunLifecycleCallbackHandler,
    AgentToolExecutionCallbackHandler,
    get_current_model_delta_sink,
    model_tool_invocation_scope,
)
from app.core.path_utils import get_session_catalog_components, workspace_context
from app.core.resource_uri import thread_resource_uri
from app.core.session_interrupt_state import JobInterrupt, current_job_interrupt
from app.core.turn_execution_scope import ScopeCancelledError
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    TurnExecutionIdentity,
)
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.resource_activation import FrozenResourceBody
from app.schemas.gateway.secrets import ResolvedSecret
from app.schemas.internal_v2.communication import ThreadMessageToolReceipt
from app.services.business.communication.addresses import GlobalThreadAddress
from app.services.business.resource_derivations.agents import (
    WORKSPACE_AGENTS_RESOURCE_ID,
)
from app.services.infrastructure.config.snapshot import build_config_snapshot
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.events.event_channel_service import EventChannelService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.mcp.catalog_owner import (
    McpCatalogOwner,
    McpCatalogPublication,
)
from app.services.infrastructure.mcp.catalog_publication import (
    McpCatalogResourcePublisher,
)
from app.services.infrastructure.mcp.extension_catalog import (
    MCP_TOOL_CATALOG_RESOURCE_ID,
    build_extension_catalog_binding,
)
from app.services.infrastructure.mcp.tool_guidance import extension_tool_guidance
from app.services.infrastructure.resource_platform.derivation.types import (
    ResourceSnapshot,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)
from app.services.orchestration.agent_execution_service import (
    AgentExecutionService,
)
from app.services.orchestration.communication.reply_obligation import (
    session_reply_obligation,
)
from app.services.orchestration.delegated_result_delivery import (
    delegated_report_obligation,
)
from app.services.orchestration.event_stream.contracts import (
    AgentEventStreamResult,
    SuccessfulToolCall,
)
from app.services.orchestration.event_stream.identity import (
    STREAM_JOB_ID_METADATA_KEY,
    STREAM_SESSION_ID_METADATA_KEY,
)
from app.services.orchestration.resource_activation import ResourceActivationCoordinator
from app.services.orchestration.thread_residency import ThreadResidencyTracker
from tests.harness.python.run_context import TestRunContext
from tests.support.communication.probe import (
    SOURCE_SESSION,
    SOURCE_THREAD,
    WORKSPACE_ID,
)
from tests.support.mcp.session_doubles import (
    FakeMcpSessionFactory,
    drain_pending_relists,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)

pytestmark = pytest.mark.usefixtures("workspace_scope")

_SKILL_CATALOG_RESOURCE_ID = "skill-entry:workspace:catalog:catalog"


@pytest.fixture
def workspace_scope(request: pytest.FixtureRequest) -> Iterator[tuple[str, Path]]:
    """为执行装配提供真实工作区身份与隔离的默认模板。"""
    context = TestRunContext.from_test_file(Path(request.node.path))
    root = context.runtime_root_for_node(request.node.nodeid) / "workspace"
    prepare_default_test_workspace(
        workspace_root=root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
    )
    install_test_workspace_config(
        workspace_root=root,
        config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    workspace_id = load_or_create_workspace_id(root)
    with workspace_context(workspace_id, root):
        yield workspace_id, root


@pytest.fixture
def stream_agent() -> MagicMock:
    """普通事件流终结时显式返回无审批中断的图状态。"""
    agent = MagicMock()
    agent.aget_state = AsyncMock(return_value=StateSnapshot(
        values={}, next=(), config={}, metadata=None, created_at=None,
        parent_config=None, tasks=(), interrupts=(),
    ))
    return agent


class _AcceptedUserInputStore:
    """按真实 owner/job/message 身份提供已接受输入和 admission。"""

    def __init__(self) -> None:
        self._messages: dict[tuple[str, str, str, str], HumanMessage] = {}
        self._bindings: dict[tuple[str, str, str], TurnExecutionIdentity] = {}

    def accept(
        self,
        *,
        session_id: str,
        thread_id: str,
        job_id: str,
        message_id: str,
        message: str,
        message_created_at: str,
        message_metadata: dict[str, object] | None,
        execution_binding: TurnExecutionIdentity,
    ) -> None:
        if execution_binding.job_id != job_id:
            raise ValueError("已接受输入的 execution binding 与 Job 不一致")
        owner_job = (session_id, thread_id, job_id)
        key = (*owner_job, message_id)
        if owner_job in self._bindings or key in self._messages:
            raise ValueError(f"重复登记已接受输入: {owner_job}/{message_id}")
        self._bindings[owner_job] = execution_binding
        self._messages[key] = HumanMessage(
            id=message_id,
            content=message,
            response_metadata={
                "message_id": message_id,
                "created_at": message_created_at,
                "updated_at": message_created_at,
                "message_metadata": dict(message_metadata or {}),
            },
        )

    def read_user_message(
        self,
        session_id: str,
        *,
        thread_id: str,
        job_id: str,
        message_id: str,
        checkpoint_ns: str = "",
    ) -> tuple[ExecutionAdmission, HumanMessage]:
        if checkpoint_ns:
            raise KeyError(f"测试已接受输入没有该 checkpoint namespace: {checkpoint_ns}")
        key = (session_id, thread_id, job_id, message_id)
        try:
            message = self._messages[key]
        except KeyError as error:
            raise KeyError(f"没有精确匹配的已接受用户输入: {key}") from error
        if message.id != message_id:
            raise ValueError(f"已接受用户输入 message identity 不一致: {key}")
        return self.read_admission(session_id, thread_id=thread_id, job_id=job_id, checkpoint_ns=checkpoint_ns), message.model_copy(deep=True)

    def read_admission(
        self,
        session_id: str,
        *,
        thread_id: str,
        job_id: str,
        checkpoint_ns: str = "",
    ) -> ExecutionAdmission:
        if checkpoint_ns:
            raise KeyError(f"测试 admission 没有该 checkpoint namespace: {checkpoint_ns}")
        key = (session_id, thread_id, job_id)
        try:
            binding = self._bindings[key]
        except KeyError as error:
            raise KeyError(f"没有精确匹配的已接受 execution binding: {key}") from error
        return ExecutionAdmission(
            session_id=session_id,
            thread_id=thread_id,
            execution_id="execution_test",
            job_id=job_id,
            admission_idempotency_key=binding.admission_idempotency_key,
            execution_origin="turn",
            turn_id=binding.turn_id,
        )


class _ActivationBodyStore:
    """只接受测试真实发布的 catalog、空 AGENTS chain 正文和精确 owner 引用。"""

    _EXPECTED: ClassVar[dict[str, tuple[int, object]]] = {
        MCP_TOOL_CATALOG_RESOURCE_ID: (0, {"content": extension_tool_guidance((), {})}),
        _SKILL_CATALOG_RESOURCE_ID: (1, {"entries": []}),
        WORKSPACE_AGENTS_RESOURCE_ID: (2, {"content": ""}),
    }

    def __init__(self, *, workspace_id: str) -> None:
        self._expected = {
            **self._EXPECTED,
            f"workspace-agents:raw-file:workspace-agents-source:{workspace_id}": (
                3, {"content": ""},
            ),
        }
        self.written: list[tuple[str, int, object, DetailRef]] = []

    def write_resource_bodies(
        self,
        *,
        owner_session_id: str,
        owner_thread_id: str,
        payloads: Sequence[FrozenResourceBody],
        checkpoint_ns: str,
    ) -> tuple[tuple[DetailRef, str, int], ...]:
        expected = sorted(self._expected.items(), key=lambda item: item[1][0])
        assert [item.value for item in payloads] == [payload for _resource, (_ordinal, payload) in expected]
        if not all((owner_session_id, owner_thread_id)):
            raise AssertionError("activation body 缺少完整 session/thread owner")
        if checkpoint_ns != "":
            raise AssertionError(f"activation body checkpoint namespace 不匹配: {checkpoint_ns!r}")
        bodies = []
        for resource_id, (activation_ordinal, payload) in expected:
            detail_id = f"resource-body-{activation_ordinal}-{resource_id.replace(':', '-') }"
            reference = DetailRef(
                owner_session_id, owner_thread_id, "test-resource-bodies", detail_id,
            )
            self.written.append((resource_id, activation_ordinal, payload, reference))
            bodies.append((reference, sha256_jcs(payload), len(canonical_json_bytes(payload))))
        return tuple(bodies)


@pytest.fixture
def agent_execution_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    workspace_scope: tuple[str, Path],
    extension_catalog_policy_resolver,
    stream_writer,
):
    """创建一组共用的 mock 依赖。"""
    config_service = MagicMock()
    workspace_id, workspace_root = workspace_scope
    config_service.get_snapshot.return_value = ConfigService(
        config_dir=Path.cwd() / "configs", workspace_root=workspace_root,
    ).get_snapshot()
    config_service.get_revision.return_value = config_service.get_snapshot.return_value.revision
    config_service.get_bundled_skill_groups.return_value = ()
    config_service.use_snapshot.side_effect = lambda _snapshot: nullcontext()
    config_service.prepare_llm_credentials = AsyncMock(return_value={})
    config_service.use_llm_credentials.side_effect = lambda _credentials, *, environment: nullcontext()
    config_service.resolve_agent_id.return_value = "test_agent"
    config_service.validate_agent_id.side_effect = lambda agent_id: (
        "test_agent" if agent_id is None else agent_id
    )
    config_service.get_agent_runtime_config.return_value = {
        "models": [
            {
                "custom_llm_provider": "openai",
                "provider_id": "test-service",
                "model_id": "primary",
                "model": "primary",
                "api_key": "k",
                "endpoint": "e",
                "request_options": {"parameters": {"temperature": 0.7, "top_p": 1.0, "max_output_tokens": 1024}},
            },
            {
                "custom_llm_provider": "openai",
                "provider_id": "test-service",
                "model_id": "fallback",
                "model": "fallback",
                "api_key": "k",
                "endpoint": "e",
                "request_options": {"parameters": {"temperature": 0.7, "top_p": 1.0, "max_output_tokens": 1024}},
            },
        ],
        "temperature": 0.7,
        "top_p": 1.0,
        "max_output_tokens": 1024,
        "system_prompt": "test",
        "runtime_identity_description": "",
        "require_delegated_report": False,
    }
    config_service.freeze_model_plan_binding.side_effect = lambda _agent, plan: {
        **config_service.get_agent_runtime_config.return_value,
        "model_plan_id": plan, "model_plan_name": "测试方案", "config_revision": "fixture-revision",
    }
    config_service.get_agent_behavior.side_effect = lambda _agent: config_service.get_agent_runtime_config.return_value
    config_service.expand_llm_model.side_effect = lambda model: model
    config_service.enabled_custom_tool_names.return_value = frozenset()
    config_service.resolve_agent_tool_policy.return_value.enabled_names = frozenset(
        {"test_tool_2"}
    )

    registry = MagicMock()
    msg_bus = MagicMock()
    job_event_bus = MagicMock()
    job_event_bus.publish = AsyncMock()
    tool_selection_store = MagicMock()
    tool_selection_store.snapshot.side_effect = lambda agent_id: ToolSelectionSnapshot(
        agent_id, {}, {},
    )

    dependency_provider = MagicMock()
    dependency_provider.get_message_service.return_value = MagicMock()
    dependency_provider.get_session_service.return_value = MagicMock()
    dependency_provider.get_runtime_source_dispatcher.return_value = MagicMock()
    accepted_inputs = _AcceptedUserInputStore()
    # 此处只测编排，Saver 端口和 checkpoint 业务写入由显式 fake 替代。
    # 生产依赖始终包含 checkpointer，不能用 None 隐式关闭整个 v2 生命周期。
    saver = MagicMock(
        spec=[
            "append_items",
            "transcript_item_anchors",
            "commit_tool_result",
            "register_model_call",
            "consume_pending_sealed_dispatch",
            "update_model_call_outcome",
            "execution_for_turn",
            "execution_admission_for_job",
            "preparation_connections",
            "execution_connections",
            "flush_writes",
            "active_writes",
            "aget_tuple",
            "execution_queue_record",
            "execution_model_plan_binding",
            "execution_admission",
            "internal_execution_interrupt",
            "read_canonical_items",
            "converge_execution",
            "mark_execution_lost",
            "accepted_user_message",
            "context_owner_namespace",
            "frozen_resource_activation_for_admission",
            "frozen_resource_activation_for_model_call",
            "save_resource_activation_snapshot",
            "register_execution_source",
        ]
    )
    saver.transcript_item_anchors.return_value = {}
    saver.flush_writes = AsyncMock()
    saver.active_writes.return_value = None
    saver.accepted_user_message.side_effect = accepted_inputs.read_user_message
    saver.execution_admission_for_job.side_effect = accepted_inputs.read_admission
    def read_execution_admission(session_id, *, thread_id, execution_id, checkpoint_ns=""):
        admissions = [accepted_inputs.read_admission(session_id, thread_id=thread_id, job_id=job_id,
            checkpoint_ns=checkpoint_ns) for stored_session, stored_thread, job_id in accepted_inputs._bindings
            if (stored_session, stored_thread) == (session_id, thread_id)]
        admission, = [candidate for candidate in admissions if candidate.execution_id == execution_id]
        return admission
    saver.execution_queue_record.return_value.input.model_plan_id = "default"
    saver.execution_queue_record.return_value.input.reasoning_effort = None
    saver.execution_queue_record.return_value.claim_generation = 1
    saver.execution_model_plan_binding.side_effect = lambda _admission, *, checkpoint_ns, freeze=None: (
        freeze() if freeze is not None else config_service.freeze_model_plan_binding("test_agent", "default")
    )
    saver.execution_admission.side_effect = read_execution_admission
    saver.internal_execution_interrupt.return_value = None
    saver.context_owner_namespace.side_effect = lambda checkpoint_ns: checkpoint_ns
    saver.frozen_resource_activation_for_admission.return_value = None
    saver.frozen_resource_activation_for_model_call.return_value = None
    saver.save_resource_activation_snapshot = AsyncMock()
    def prepare_thread_resources(_session_id, _thread_id, gateway_id, scope):
        mcp_owner = dependency_provider.get_mcp_catalog_owner()
        resource_registry = ResourceRegistry(
            publication_lock=mcp_owner.publication_lock,
            capture_validator=mcp_owner.validate_resource_capture,
        )
        publisher = McpCatalogResourcePublisher(registry=resource_registry, policy_resolver=extension_catalog_policy_resolver)
        publisher.publish(McpCatalogPublication(
            binding_ref=build_extension_catalog_binding(
                catalog_revision=sha256_jcs([]), generation=1, targets=(),
            ),
            descriptors=(), tools={}, definitions={}, status="available",
        ))
        skill_catalog_payload = {"entries": []}
        resource_registry.publish(ResourceSnapshot(
            resource_id=_SKILL_CATALOG_RESOURCE_ID,
            resource_kind="skill",
            facet="catalog",
            display_uri=None,
            revision=sha256_jcs(skill_catalog_payload),
            payload=skill_catalog_payload,
            source_lineage=(("skill-source:workspace:catalog", "sha256:fixture-empty"),),
            generation=0,
        ))
        activation = ResourceActivationCoordinator(
            registry=resource_registry, saver=saver, body_store=activation_body_store,
        )
        skills = build_workspace_skill_catalog(
            workspace_root, registry=resource_registry, file_registry=workspace_file_resource_registry,
            gateway_id=gateway_id, bundled_skill_groups=config_service.get_bundled_skill_groups(),
        )
        return resource_registry, activation, skills, partial(
            start_workspace_skill_catalog_publication, skills, registry=resource_registry,
            file_registry=workspace_file_resource_registry, lifetime_scope=scope,
        )

    saver.consume_pending_sealed_dispatch.return_value = {
        "assembly_id": "assembly_test",
        "execution_id": "execution_test",
    }
    default_prepared = saver.consume_pending_sealed_dispatch.return_value

    def consume_prepared(session_id, thread_id, *, execution_id, model_call_id, checkpoint_ns):
        prepared = saver.consume_pending_sealed_dispatch.return_value
        if prepared is not default_prepared:
            return prepared
        admission = require_current_execution_admission(langgraph_thread_id=thread_id)
        return {**prepared, "dispatch_ref": MagicMock(
            spec=SealedContextDispatchRef, session_id=session_id, thread_id=thread_id,
            execution_id=execution_id, turn_id=admission.turn_id,
            assembly_id=prepared["assembly_id"], callback_model_call_id=model_call_id,
        )}

    saver.consume_pending_sealed_dispatch.side_effect = consume_prepared

    saver.execution_for_turn.return_value = "execution_test"
    saver.register_execution_source.return_value = None

    def commit_tool_result(
        *, session_id: str, thread_id: str, job_id: str,
        completion: ToolResultCompletion, recovery: ToolResultRecovery | None = None, checkpoint_ns: str = "",
    ) -> CanonicalItemRecord | None:
        if checkpoint_ns:
            raise ValueError(f"测试工具终态不接受 checkpoint namespace: {checkpoint_ns!r}")
        if recovery and completion.tool_outcome != "unknown":
            raise ValueError("测试冷恢复只接受未知工具终态")
        admission = accepted_inputs.read_admission(
            session_id, thread_id=thread_id, job_id=job_id, checkpoint_ns=checkpoint_ns,
        )
        item = CanonicalItemRecord.create(
            item_sequence=1,
            item_id=completion.item_id,
            semantic_kind="tool_result",
            payload_kind="tool_result",
            status="completed",
            producer_ref={
                "producer_kind": "tool",
                "producer_id": completion.tool_attempt_id,
                "invocation_id": completion.model_call_id,
            },
            payload={
                "tool_call_id": completion.tool_call_id,
                "tool_invocation_id": completion.tool_invocation_id,
                "tool_attempt_id": completion.tool_attempt_id,
                "result_id": completion.tool_attempt_id,
                "name": completion.tool_name,
                "content": completion.content,
                "tool_outcome": completion.tool_outcome,
                "execution_confirmed": completion.tool_outcome != "unknown",
            },
            projection_identity=ItemProjectionIdentity(model_call_id=completion.model_call_id),
            turn_id=admission.turn_id,
            turn_scope="turn_member" if admission.turn_id is not None else None,
            message_group_id=f"message-{completion.tool_attempt_id}",
            wire_role="tool",
        )
        return item

    saver.commit_tool_result.side_effect = commit_tool_result

    def finalize_original(*, checkpointer, thread_id, message_id, on_finalize):
        # 此夹具只检查编排；原组持久化和冷读在真实 Saver 集成测试中验收。
        assert checkpointer is saver
        assert message_id
        on_finalize(AIMessage(id=message_id, content="已提交的原输出"))

    def consume_input(**kwargs):
        admission, message = saver.accepted_user_message(
            kwargs["session_id"], thread_id=kwargs["thread_id"], job_id=kwargs["job_id"], message_id=kwargs["message_id"],
        )
        record = saver.execution_queue_record.return_value
        record.cursor.admission = admission
        kwargs["on_queued"](record)
        return AcceptedExecutionInput(admission, message, checkpointed=True)

    monkeypatch.setattr("app.services.orchestration.execution.runner.checkpoint_accepted_execution_input", consume_input)
    monkeypatch.setattr(
        "app.services.orchestration.execution.runner.finalize_assistant_checkpoint",
        finalize_original,
    )
    dependency_provider.get_checkpointer.return_value = saver
    workspace_id, workspace_root = workspace_scope
    activation_body_store = _ActivationBodyStore(workspace_id=workspace_id)
    workspace_file_resource_registry = WorkspaceFileResourceRegistry(
        workspace_root=workspace_root,
        watch_service=WorkspaceFileWatchService(workspace_root=workspace_root),
    )

    message_stream_writer = stream_writer(turn_stream_id="strm_test")
    message_stream_writer.close_from_execution = AsyncMock()
    message_stream_store = MagicMock()
    message_stream_store.open = AsyncMock(return_value=message_stream_writer)
    message_stream_store.get_state = AsyncMock(
        return_value={"stream_status": "open", "interrupt_state": None}
    )

    return {
        "residency_tracker": ThreadResidencyTracker(),
        "prepare_thread_resources": prepare_thread_resources,
        "config_service": config_service,
        "registry": registry,
        "msg_bus": msg_bus,
        "job_event_bus": job_event_bus,
        "tool_selection_store": tool_selection_store,
        "dependency_provider": dependency_provider,
        "accepted_user_inputs": accepted_inputs,
        "message_stream_store": message_stream_store,
        "workspace_root": workspace_root,
        "workspace_file_resource_registry": workspace_file_resource_registry,
        "workspace_id": workspace_id,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing", [None, "register_model_call", "mark_execution_lost"]
)
async def test_execution_requires_v2_owner_before_opening_stream(agent_execution_dependencies, missing):
    provider = agent_execution_dependencies["dependency_provider"]
    if missing is None:
        provider.get_checkpointer.return_value = None
    else:
        setattr(provider.get_checkpointer.return_value, missing, None)
    service = _build_agent_execution_service(agent_execution_dependencies)
    with pytest.raises((TypeError, RuntimeError), match="checkpointer|缺少可调用端口"):
        await service.run_execution(
            session_id="ses_missing",
            message="用户输入",
            agent_id="test_agent",
            job_id="turn_missing",
            execution_binding=_user_execution_binding("turn_missing"),
            message_id="msg_missing",
            message_created_at="2026-07-20T00:00:00+00:00",
            thread_id="thr_test",
        )
    agent_execution_dependencies["message_stream_store"].open.assert_not_awaited()
    agent_execution_dependencies["job_event_bus"].publish.assert_not_awaited()


def create_chunk(
    content="",
    tool_calls=None,
    *,
    part_id: str | None = None,
    index: int | None = None,
):
    """创建模拟的 chunk 对象。"""
    if isinstance(content, str) and content:
        if part_id is None or index is None:
            raise ValueError("模拟文本 chunk 必须显式提供 part_id/index")
        content = [{"type": "text", "text": content, "id": part_id, "index": index}]
    chunk = MagicMock()
    chunk.content = content
    chunk.message = None
    chunk.tool_calls = tool_calls or []
    chunk.tool_call_chunks = [
        {
            "index": index,
            "id": tool_call["id"],
            "name": tool_call["name"],
            "args": tool_call.get("args", {}),
        }
        for index, tool_call in enumerate(tool_calls or [])
    ]
    chunk.additional_kwargs = {}
    chunk.usage_metadata = None
    chunk.id = "test-id"
    return chunk


def stream_metadata(
    *,
    session_id: str = "test",
    job_id: str = "job_test",
) -> dict[str, str]:
    """构造通过事件归属校验的 LangChain 测试 metadata。"""
    return {
        STREAM_SESSION_ID_METADATA_KEY: session_id,
        STREAM_JOB_ID_METADATA_KEY: job_id,
    }


def _user_execution_binding(job_id: str) -> TurnExecutionIdentity:
    return TurnExecutionIdentity(
        job_id=job_id,
        turn_id=f"turn_{job_id}",
        admission_idempotency_key=f"adm_{job_id}",
    )


async def _run_accepted_execution(service, agent_execution_dependencies, **execution_args):
    """先登记真实 owner/job/message 输入，再从正式 Execution 入口执行。"""
    execution_binding = execution_args["execution_binding"]
    if not isinstance(execution_binding, TurnExecutionIdentity):
        raise TypeError("测试 helper 只接受已登记的用户执行身份")
    agent_execution_dependencies["accepted_user_inputs"].accept(
        session_id=execution_args["session_id"],
        thread_id=execution_args["thread_id"],
        job_id=execution_args["job_id"],
        message_id=execution_args["message_id"],
        message=execution_args["message"],
        message_created_at=execution_args["message_created_at"],
        message_metadata=execution_args.get("message_metadata"),
        execution_binding=execution_binding,
    )
    return await service.run_execution(**execution_args)


def _build_agent_execution_service(dependencies):
    """用当前测试夹具构造 AgentExecutionService。"""
    config_service = dependencies["config_service"]
    return AgentExecutionService(
        residency_tracker=dependencies["residency_tracker"],
        prepare_thread_resources=dependencies["prepare_thread_resources"],
        committed_item_observer=dependencies["dependency_provider"].get_mcp_catalog_owner().execution_handles.acknowledge_tool_results,
        completion_obligation=lambda agent_id, metadata: (
            delegated_report_obligation(metadata, lambda: config_service.get_agent_behavior(agent_id))
            or session_reply_obligation(metadata)
        ),
        config_service=config_service,
        background_task_registry=dependencies["registry"],
        background_mailbox=dependencies["msg_bus"],
        job_event_bus=dependencies["job_event_bus"],
        dependency_provider=dependencies["dependency_provider"],
        tool_selection_store=dependencies["tool_selection_store"],
        message_stream_store=dependencies["message_stream_store"],
        workspace_id=dependencies["workspace_id"],
        workspace_root=dependencies["workspace_root"],
        workspace_file_resource_registry=dependencies["workspace_file_resource_registry"],
        session_catalog=get_session_catalog_components(
            dependencies["workspace_root"] / ".bkyd" / "sessions",
            workspace_id=dependencies["workspace_id"],
        ),
        control_inbox_state_path=lambda _session_id, turn_stream_id: (
            dependencies["workspace_root"] / "control" / f"{turn_stream_id}.json"
        ),
    )


@pytest.mark.asyncio
async def test_run_execution_pins_snapshot_through_async_tool_stage(
    agent_execution_dependencies,
    monkeypatch: pytest.MonkeyPatch,
):
    service = _build_agent_execution_service(agent_execution_dependencies)
    base = agent_execution_dependencies["config_service"].get_snapshot.return_value
    payload = base.to_dict()
    payload["context"]["source_messages"]["grouping"] = "separate"
    snapshot = build_config_snapshot(payload, source_paths=base.source_paths, graph=base.graph)
    monkeypatch.setattr(type(snapshot), "to_dict", lambda _: pytest.fail("执行和资源激活不得重新解析整份配置"))
    active_snapshot: ContextVar[object | None] = ContextVar(
        "test_config_snapshot", default=None
    )
    agent_execution_dependencies["config_service"].get_snapshot.return_value = snapshot

    @contextmanager
    def use_snapshot(candidate):
        token = active_snapshot.set(candidate)
        try:
            yield
        finally:
            active_snapshot.reset(token)

    agent_execution_dependencies["config_service"].use_snapshot.side_effect = use_snapshot

    built_agent = object()

    def fake_build_agent(**kwargs):
        assert active_snapshot.get() is snapshot
        assert kwargs["config_service"] is agent_execution_dependencies["config_service"]
        assert kwargs["workspace_root"] == agent_execution_dependencies["workspace_root"]
        return built_agent

    async def fake_process_events(**kwargs):
        assert active_snapshot.get() is snapshot
        assert kwargs["agent"] is built_agent
        assert kwargs["workspace_root"] == agent_execution_dependencies["workspace_root"]
        await asyncio.sleep(0)
        # 模拟模型返回后进入异步工具阶段，snapshot 仍必须固定。
        assert active_snapshot.get() is snapshot
        return AgentEventStreamResult(
            final_message_id="test-original-message",
            final_text="ok",
            latest_model_content_blocks=({"type": "text", "text": "ok"},),
            last_tool_result_text="",
        )

    with (
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            side_effect=fake_build_agent,
        ) as build_agent,
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            side_effect=fake_process_events,
        ) as process_events,
    ):
        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="ses_test",
            message="test",
            agent_id="test_agent",
            job_id="job_test",
            execution_binding=_user_execution_binding("job_test"),
            message_id="msg_test",
            message_created_at="2026-07-19T00:00:00+00:00",
            thread_id="thr_test",
        )
    build_agent.assert_called_once()
    process_events.assert_awaited_once()

    assert result == "ok"
    assert active_snapshot.get() is None


def _communication_receipt(*, kind="result", reply_to=None) -> ThreadMessageToolReceipt:
    parent = GlobalThreadAddress("gw-question", WORKSPACE_ID, SOURCE_SESSION, SOURCE_THREAD)
    return ThreadMessageToolReceipt(
        communication_id="comm_report", source=parent, target=parent,
        payload_hash="sha256:fixture", admission_id="admission_report",
        accepted_at="2026-07-16T00:00:00Z", kind=kind,
        reply_required=kind == "question", reply_to_communication_id=reply_to,
    )


def test_delegated_report_requires_successful_parent_directed_system_message():
    obligation = delegated_report_obligation(
        {"internal": True, "source": "session_subagent_delegation",
         "parent_session_id": SOURCE_SESSION, "parent_thread_id": SOURCE_THREAD},
        lambda: {"require_delegated_report": True},
    )
    assert obligation is not None
    assert not obligation.accepts(SuccessfulToolCall("send_message_to_thread", {"target_thread_id": SOURCE_THREAD}))
    assert not obligation.accepts(SuccessfulToolCall(
        "send_message_to_thread", {}, _communication_receipt(kind="progress"),
    ))
    receipt = _communication_receipt()
    assert obligation.accepts(SuccessfulToolCall(
        "send_message_to_thread", {"target_thread_uri": thread_resource_uri(WORKSPACE_ID, SOURCE_SESSION, SOURCE_THREAD)}, receipt,
    ))
    assert not obligation.accepts(SuccessfulToolCall(
        "send_message_to_thread", {"target_thread_id": SOURCE_THREAD},
        receipt.model_copy(update={"target": GlobalThreadAddress("other", WORKSPACE_ID, SOURCE_SESSION, SOURCE_THREAD)}),
    ))


def test_session_question_reply_requires_matching_communication_id():
    obligation = session_reply_obligation({
        "source": "send_message_to_thread",
        "kind": "question",
        "reply_required": True,
        "communication_id": "comm_question",
        "source_address": {"gateway_id": "gw-question", "workspace_id": WORKSPACE_ID,
                           "session_id": SOURCE_SESSION, "thread_id": SOURCE_THREAD},
    })
    assert obligation is not None
    assert obligation.accepts(SuccessfulToolCall(
        "send_message_to_thread", {}, _communication_receipt(kind="reply", reply_to="comm_question"),
    ))
    assert not obligation.accepts(SuccessfulToolCall(
        "send_message_to_thread", {}, _communication_receipt(kind="reply", reply_to="comm_other"),
    ))


@pytest.mark.asyncio
async def test_delegated_report_is_not_enforced_by_default(agent_execution_dependencies):
    service = _build_agent_execution_service(agent_execution_dependencies)
    stream_result = AgentEventStreamResult(
            final_message_id="test-original-message",
        final_text="普通文本结果",
        latest_model_content_blocks=(),
        last_tool_result_text="",
    )

    with (
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            new=AsyncMock(return_value=stream_result),
        ) as process,
    ):
        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="ses_child",
            message="委派任务",
            agent_id="test_agent",
            job_id="job_child",
            execution_binding=_user_execution_binding("job_child"),
            message_id="msg_child",
            message_created_at="2026-07-16T00:00:00+00:00",
            message_metadata={
                "internal": True, "source": "session_subagent_delegation", "parent_session_id": SOURCE_SESSION,
                "parent_thread_id": "thr_parent",
            },
            thread_id="thr_test",
        )

    assert result == "普通文本结果"
    process.assert_awaited_once()


@pytest.mark.asyncio
async def test_delegated_first_turn_fails_after_two_missing_tool_reports(
    agent_execution_dependencies,
):
    agent_execution_dependencies["config_service"].get_agent_runtime_config.return_value[
        "require_delegated_report"
    ] = True
    service = _build_agent_execution_service(agent_execution_dependencies)
    stream_results = [
        AgentEventStreamResult(
            final_message_id="test-original-message",
            final_text=f"普通文本 {index}",
            latest_model_content_blocks=(),
            last_tool_result_text="",
        )
        for index in range(3)
    ]

    with (  # noqa: SIM117 - 保持异常断言的作用域清晰。
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            new=AsyncMock(side_effect=stream_results),
        ) as process,
    ):
        with pytest.raises(RuntimeError, match="没有通过 send_message_to_thread"):
            await _run_accepted_execution(service, agent_execution_dependencies,
                session_id="ses_child",
                message="委派任务",
                agent_id="test_agent",
                job_id="job_child",
                execution_binding=_user_execution_binding("job_child"),
                message_id="msg_child",
                message_created_at="2026-07-16T00:00:00+00:00",
                message_metadata={
                    "internal": True, "source": "session_subagent_delegation", "parent_session_id": SOURCE_SESSION,
                    "parent_thread_id": "thr_parent",
                },
                thread_id="thr_test",
            )

    assert process.await_count == 3
    assert process.await_args_list[0].kwargs["config"]["recursion_limit"] == 9999


@pytest.mark.asyncio
async def test_delegated_progress_only_cannot_replace_final_result(
    agent_execution_dependencies,
):
    agent_execution_dependencies["config_service"].get_agent_runtime_config.return_value[
        "require_delegated_report"
    ] = True
    service = _build_agent_execution_service(agent_execution_dependencies)
    progress_call = SuccessfulToolCall(
        "send_message_to_thread",
        {
            "target_thread_id": "thr_parent",
            "kind": "progress",
        },
        _communication_receipt(kind="progress"),
    )
    stream_results = [
        AgentEventStreamResult(
            final_message_id="test-original-message",
            final_text=f"普通结论 {index}",
            latest_model_content_blocks=(),
            last_tool_result_text="accepted",
            successful_tool_calls=(progress_call,),
        )
        for index in range(3)
    ]

    with (  # noqa: SIM117 - 保持异常断言的作用域清晰。
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            new=AsyncMock(side_effect=stream_results),
        ),
    ):
        with pytest.raises(RuntimeError, match="没有通过 send_message_to_thread"):
            await _run_accepted_execution(service, agent_execution_dependencies,
                session_id="ses_child",
                message="委派任务",
                agent_id="test_agent",
                job_id="job_child",
                execution_binding=_user_execution_binding("job_child"),
                message_id="msg_child",
                message_created_at="2026-07-16T00:00:00+00:00",
                message_metadata={
                    "internal": True, "source": "session_subagent_delegation", "parent_session_id": SOURCE_SESSION,
                    "parent_thread_id": "thr_parent",
                },
                thread_id="thr_test",
            )


@pytest.mark.asyncio
async def test_cross_session_question_retries_until_correlated_tool_reply(
    agent_execution_dependencies,
):
    service = _build_agent_execution_service(agent_execution_dependencies)
    input_messages: list[object] = []
    stream_results = [
        AgentEventStreamResult(
            final_message_id="test-original-message",
            final_text="普通回答",
            latest_model_content_blocks=(),
            last_tool_result_text="",
        ),
        AgentEventStreamResult(
            final_message_id="test-original-message",
            final_text="已通过会话工具回复",
            latest_model_content_blocks=(),
            last_tool_result_text="accepted",
            successful_tool_calls=(
                SuccessfulToolCall(
                    "send_message_to_thread",
                    {
                        "target_thread_id": SOURCE_THREAD,
                        "kind": "reply",
                        "reply_to_communication_id": "comm_question",
                    },
                    _communication_receipt(kind="reply", reply_to="comm_question"),
                ),
            ),
        ),
    ]

    async def process_side_effect(*, input_payload, **_kwargs):
        input_messages.append(input_payload["messages"])
        return stream_results.pop(0)

    with (
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            side_effect=process_side_effect,
        ),
    ):
        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="ses_answerer",
            message="跨会话问题",
            agent_id="test_agent",
            job_id="job_answer",
            execution_binding=_user_execution_binding("job_answer"),
            message_id="msg_question",
            message_created_at="2026-07-16T00:00:00+00:00",
            message_metadata={
                "source": "send_message_to_thread",
                "kind": "question",
                "reply_required": True,
                "source_address": {"gateway_id": "gw-question", "workspace_id": WORKSPACE_ID, "session_id": SOURCE_SESSION, "thread_id": SOURCE_THREAD},
                "communication_id": "comm_question",
            },
            thread_id="thr_test",
        )

    assert result == "已通过会话工具回复"
    assert len(input_messages) == 2
    assert input_messages == [[], []]
    retry = agent_execution_dependencies["dependency_provider"].get_checkpointer.return_value.register_execution_source.call_args.kwargs["message"]
    assert retry.metadata["source"] == "session_question_reply_retry"


@pytest.mark.asyncio
async def test_primary_success_no_fallback(stream_agent, agent_execution_dependencies):
    """测试：主模型成功时，不使用 fallback。"""
    deps = agent_execution_dependencies
    deps["tool_selection_store"].snapshot.side_effect = lambda agent_id: ToolSelectionSnapshot(
        agent_id, {"apply_patch": False, "test_tool_2": False}, {},
    )
    service = _build_agent_execution_service(deps)

    with patch(
        "app.services.orchestration.agent_execution_service.assemble_agent"
    ) as mock_build:

        async def mock_events(*args, **kwargs):
            yield {
                "event": "on_chat_model_stream",
                "name": "BackyardLiteLLMChatModel",
                "data": {
                    "chunk": create_chunk(
                        "主模型成功",
                        part_id="part_primary",
                        index=0,
                    )
                },
                "metadata": stream_metadata(),
            }

            yield {
                "event": "on_chat_model_end", "name": "ChatOpenAI",
                "data": {"output": AIMessage(id="test-original-message", content="")},
                "metadata": stream_metadata(),
            }

        mock_agent = stream_agent
        mock_agent.astream_events = mock_events
        mock_build.return_value = mock_agent

        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="test",
            message="test",
            agent_id="test_agent",
            job_id="job_test",
            execution_binding=_user_execution_binding("job_test"),
            message_id="msg_test",
            message_created_at="2026-07-14T00:00:00+00:00",
            thread_id="thr_test",
        )

        assert result == "主模型成功"
        assert mock_build.call_count == 1
        assert mock_build.call_args.kwargs["execution_overrides"] == {
            "apply_patch": False,
            "test_tool_2": False,
        }


@pytest.mark.asyncio
async def test_reasoning_stream_not_mixed_into_final_text(stream_agent, agent_execution_dependencies):
    """reasoning 流只参与最终聚合，不应污染正式回复或旧实时事件。"""
    deps = agent_execution_dependencies
    deps["config_service"].get_agent_runtime_config.return_value = {
        "models": [
            {
                "custom_llm_provider": "openai",
                "provider_id": "test-service",
                "model_id": "primary",
                "model": "primary",
                "api_key": "k",
                "endpoint": "e",
            },
        ],
        "temperature": 0.7,
        "top_p": 1.0,
        "max_output_tokens": 1024,
        "system_prompt": "test",
        "runtime_identity_description": "",
    }
    service = _build_agent_execution_service(deps)

    with patch(
        "app.services.orchestration.agent_execution_service.assemble_agent"
    ) as mock_build:

        async def mock_events(*args, **kwargs):
            yield {
                "event": "on_chat_model_stream",
                "name": "ChatOpenAI",
                "data": {
                    "chunk": create_chunk(
                        [
                            {
                                "type": "reasoning",
                                "reasoning": "先判断用户只要 OK。",
                                "id": "part_reasoning",
                                "index": 0,
                            }
                        ],
                    )
                },
                "metadata": stream_metadata(),
            }
            yield {
                "event": "on_chat_model_stream",
                "name": "ChatOpenAI",
                "data": {
                    "chunk": create_chunk(
                        [
                            {
                                "type": "text",
                                "text": "OK",
                                "id": "part_answer",
                                "index": 1,
                            }
                        ]
                    )
                },
                "metadata": stream_metadata(),
            }

            yield {
                "event": "on_chat_model_end", "name": "ChatOpenAI",
                "data": {"output": AIMessage(id="test-original-message", content="")},
                "metadata": stream_metadata(),
            }

        mock_agent = stream_agent
        mock_agent.astream_events = mock_events
        mock_build.return_value = mock_agent

        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="test",
            message="test",
            agent_id="test_agent",
            job_id="job_test",
            execution_binding=_user_execution_binding("job_test"),
            message_id="msg_test",
            message_created_at="2026-07-14T00:00:00+00:00",
            thread_id="thr_test",
        )

    assert result == "OK"
    assert not [
        call
        for call in deps["job_event_bus"].publish.call_args_list
        if call.kwargs.get("event_type") == "text_delta"
    ]


@pytest.mark.asyncio
async def test_model_event_stream_does_not_recreate_legacy_text_events(
    stream_agent,
    agent_execution_dependencies,
):
    """模型事件流不应重新创建消息流已经替代的旧文本事件。"""
    deps = agent_execution_dependencies
    service = _build_agent_execution_service(deps)

    with patch(
        "app.services.orchestration.agent_execution_service.assemble_agent"
    ) as mock_build:

        async def mock_events(*args, **kwargs):
            yield {
                "event": "on_chat_model_stream",
                "name": "ChatOpenAI",
                "data": {
                    "chunk": create_chunk(
                        "第一段\n\n",
                        part_id="part_markdown",
                        index=0,
                    )
                },
                "metadata": stream_metadata(),
            }
            yield {
                "event": "on_chat_model_stream",
                "name": "ChatOpenAI",
                "data": {
                    "chunk": create_chunk(
                        "第二段",
                        part_id="part_markdown",
                        index=0,
                    )
                },
                "metadata": stream_metadata(),
            }

            yield {
                "event": "on_chat_model_end", "name": "ChatOpenAI",
                "data": {"output": AIMessage(id="test-original-message", content="")},
                "metadata": stream_metadata(),
            }

        mock_agent = stream_agent
        mock_agent.astream_events = mock_events
        mock_build.return_value = mock_agent

        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="test",
            message="test",
            agent_id="test_agent",
            job_id="job_test",
            execution_binding=_user_execution_binding("job_test"),
            message_id="msg_test",
            message_created_at="2026-07-14T00:00:00+00:00",
            thread_id="thr_test",
        )

    assert result == "第一段\n\n第二段"
    assert not [
        call
        for call in deps["job_event_bus"].publish.call_args_list
        if call.kwargs.get("event_type") in {"text_start", "text_delta", "text_end"}
    ]


@pytest.mark.asyncio
async def test_reasoning_only_response_retries_with_system_reminder(stream_agent, agent_execution_dependencies):
    """reasoning-only 空响应应继续请求模型产生工具调用或最终正文。"""
    deps = agent_execution_dependencies
    deps["config_service"].get_agent_runtime_config.return_value = {
        "models": [
            {
                "custom_llm_provider": "openai",
                "provider_id": "test-service",
                "model_id": "primary",
                "model": "primary",
                "api_key": "k",
                "endpoint": "e",
            },
        ],
        "temperature": 0.7,
        "top_p": 1.0,
        "max_output_tokens": 1024,
        "system_prompt": "test",
        "runtime_identity_description": "",
    }
    service = _build_agent_execution_service(deps)

    input_messages: list[object] = []

    with patch(
        "app.services.orchestration.agent_execution_service.assemble_agent"
    ) as mock_build:

        async def mock_events(input_payload, *args, **kwargs):
            input_messages.append(input_payload["messages"])
            if len(input_messages) == 1:
                yield {
                    "event": "on_chat_model_stream",
                    "name": "ChatOpenAI",
                    "data": {
                        "chunk": create_chunk(
                            [
                                {
                                    "type": "reasoning",
                                    "reasoning": "我应该继续。",
                                    "id": "part_retry_reasoning",
                                    "index": 0,
                                }
                            ],
                        )
                    },
                    "metadata": stream_metadata(),
                }
                return
            assert input_payload["messages"] == []
            reminder = deps["dependency_provider"].get_checkpointer.return_value.register_execution_source.call_args.kwargs["message"]
            assert "<system_reminder>" in reminder.content
            yield {
                "event": "on_chat_model_stream",
                "name": "ChatOpenAI",
                "data": {
                    "chunk": create_chunk(
                        [
                            {
                                "type": "text",
                                "text": "OK",
                                "id": "part_retry_answer",
                                "index": 0,
                            }
                        ]
                    )
                },
                "metadata": stream_metadata(),
            }

            yield {
                "event": "on_chat_model_end", "name": "ChatOpenAI",
                "data": {"output": AIMessage(id="test-original-message", content="")},
                "metadata": stream_metadata(),
            }

        mock_agent = stream_agent
        mock_agent.astream_events = mock_events
        mock_build.return_value = mock_agent

        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="test",
            message="test",
            agent_id="test_agent",
            job_id="job_test",
            execution_binding=_user_execution_binding("job_test"),
            message_id="msg_test",
            message_created_at="2026-07-14T00:00:00+00:00",
            thread_id="thr_test",
        )

    assert result == "OK"
    assert len(input_messages) == 2
    assert input_messages == [[], []]
    retry = agent_execution_dependencies["dependency_provider"].get_checkpointer.return_value.register_execution_source.call_args.kwargs["message"]
    assert retry.metadata["source"] == "empty_response_retry"


@pytest.mark.asyncio
async def test_requested_custom_tool_missing_result_retries_with_system_reminder(
    agent_execution_dependencies,
):
    """点名工具按静态策略和持久禁用项筛选，缺少真实调用结果时重试。"""
    deps = agent_execution_dependencies
    deps["config_service"].get_agent_runtime_config.return_value = {
        "models": [
            {
                "custom_llm_provider": "openai",
                "provider_id": "test-service",
                "model_id": "primary",
                "model": "primary",
                "api_key": "k",
                "endpoint": "e",
            },
        ],
        "temperature": 0.7,
        "top_p": 1.0,
        "max_output_tokens": 1024,
        "system_prompt": "test",
        "runtime_identity_description": "",
    }
    config = deps["config_service"]
    config._last_enabled_custom = None
    config._mcp_tool_names = None
    config.enabled_custom_tool_names.side_effect = lambda agent: ConfigService.enabled_custom_tool_names(config, agent)
    config.get_agent_tool_config.return_value = {
        "denylist": [],
        "custom": [
            {
                "name": "test_tool_2",
                "factory": "app.agents.tools.testing:create_test_tool_2",
            },
            {"name": "web_search", "factory": "example.tools:create_web_search"},
            {"tool_id": "read_context"},
            {"name": "start_debugging", "factory": "example.debug:create_tool"},
            {"name": "muted_tool", "factory": "example.tools:create_tool"},
        ],
    }
    deps["config_service"].get_tool_policy_resolver.return_value = ToolPolicyResolver(
        policy_defaults={"execution_enabled": False},
        policy_rules={"by_group": {
            group: {"execution_enabled": True}
            for group in ("extension:testing", "extension:tools", "agent-collaboration", "mcp:tui-mcp")
        }},
        restrictions={},
    )
    deps["tool_selection_store"].snapshot.side_effect = lambda agent_id: ToolSelectionSnapshot(
        agent_id, {"muted_tool": False, "start_debugging": True}, {"web_search": False},
    )
    service = _build_agent_execution_service(deps)

    input_messages: list[object] = []
    stream_results = [
        AgentEventStreamResult(
            final_message_id="test-original-message",
            final_text="根据 AG",
            latest_model_content_blocks=(
                {
                    "type": "text",
                    "text": "根据 AG",
                    "id": "part_first",
                    "index": 0,
                },
            ),
            last_tool_result_text="",
            completed_custom_tool_names=(),
        ),
        AgentEventStreamResult(
            final_message_id="test-original-message",
            final_text="4568",
            latest_model_content_blocks=(
                {
                    "type": "text",
                    "text": "4568",
                    "id": "part_second",
                    "index": 0,
                },
            ),
            last_tool_result_text="4568",
            completed_custom_tool_names=("test_tool_2", "web_search", "read_context"),
        ),
    ]

    with (
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent"
        ) as mock_build,
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream"
        ) as mock_process,
    ):
        mock_build.return_value = MagicMock()

        async def process_side_effect(*, input_payload, **kwargs):
            input_messages.append(input_payload["messages"])
            return stream_results.pop(0)

        mock_process.side_effect = process_side_effect

        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="test",
            message="请调用 test_tool_2、web_search、read_context、start_debugging、muted_tool 和 mcp_tool",
            agent_id="test_agent",
            job_id="job_test",
            execution_binding=_user_execution_binding("job_test"),
            message_id="msg_test",
            message_created_at="2026-07-14T00:00:00+00:00",
            thread_id="thr_test",
        )

    assert result == "4568"
    assert len(input_messages) == 2
    assert input_messages == [[], []]
    retry = agent_execution_dependencies["dependency_provider"].get_checkpointer.return_value.register_execution_source.call_args.kwargs["message"]
    assert retry.metadata["source"] == "missing_custom_tool_retry"
    assert retry.metadata["missing_tools"] == ["read_context", "test_tool_2", "web_search"]
    assert "search_tools 的 tool_ids" in retry.content and "完整定义" in retry.content
    assert '"arguments": {}' not in retry.content


@pytest.mark.asyncio
async def test_standard_content_blocks_stream_split_reasoning_and_text(
    stream_agent,
    agent_execution_dependencies,
):
    """标准 content blocks 流应拆分为 reasoning/text 两种事件。"""
    deps = agent_execution_dependencies
    deps["config_service"].get_agent_runtime_config.return_value = {
        "models": [
            {
                "custom_llm_provider": "openai",
                "provider_id": "test-service",
                "model_id": "primary",
                "model": "primary",
                "api_key": "k",
                "endpoint": "e",
            },
        ],
        "temperature": 0.7,
        "top_p": 1.0,
        "max_output_tokens": 1024,
        "system_prompt": "test",
        "runtime_identity_description": "",
    }
    service = _build_agent_execution_service(deps)

    content_blocks = [
        {
            "type": "reasoning",
            "reasoning": "先判断用户只要 OK。",
            "id": "part_reasoning",
            "index": 0,
        },
        {"type": "text", "text": "OK", "id": "part_answer", "index": 1},
    ]

    with patch(
        "app.services.orchestration.agent_execution_service.assemble_agent"
    ) as mock_build:

        async def mock_events(*args, **kwargs):
            yield {
                "event": "on_chat_model_stream",
                "name": "ChatOpenAI",
                "data": {"chunk": create_chunk(content_blocks)},
                "metadata": stream_metadata(),
            }

            yield {
                "event": "on_chat_model_end", "name": "ChatOpenAI",
                "data": {"output": AIMessage(id="test-original-message", content="")},
                "metadata": stream_metadata(),
            }

        mock_agent = stream_agent
        mock_agent.astream_events = mock_events
        mock_build.return_value = mock_agent

        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="test",
            message="test",
            agent_id="test_agent",
            job_id="job_test",
            execution_binding=_user_execution_binding("job_test"),
            message_id="msg_test",
            message_created_at="2026-07-14T00:00:00+00:00",
            thread_id="thr_test",
        )

    assert result == "OK"
    assert not [
        call
        for call in deps["job_event_bus"].publish.call_args_list
        if call.kwargs.get("event_type") == "text_delta"
    ]


@pytest.mark.asyncio
async def test_tool_events_use_tool_start_input_and_tool_message_content(
    stream_agent,
    agent_execution_dependencies,
):
    """工具卡片应使用 on_tool_start 的完整参数和 ToolMessage.content。"""
    deps = agent_execution_dependencies
    deps["config_service"].get_agent_runtime_config.return_value = {
        "models": [
            {
                "custom_llm_provider": "openai",
                "provider_id": "test-service",
                "model_id": "primary",
                "model": "primary",
                "api_key": "k",
                "endpoint": "e",
            },
        ],
        "temperature": 0.7,
        "top_p": 1.0,
        "max_output_tokens": 1024,
        "system_prompt": "test",
        "runtime_identity_description": "",
    }
    service = _build_agent_execution_service(deps)
    tool_arguments = {"code": "print('LC_BLOCK_OK_2')"}

    with patch(
        "app.services.orchestration.agent_execution_service.assemble_agent"
    ) as mock_build:

        async def mock_events(*args, **kwargs):
            delta_sink = get_current_model_delta_sink()
            if delta_sink is None:
                raise AssertionError("测试模型流缺少消息 delta sink")
            event_metadata = {
                **stream_metadata(),
                "ls_model_name": "primary",
            }
            model_run_id = "model_run_with_tool"
            yield {
                "event": "on_chat_model_start",
                "name": "ChatOpenAI",
                "run_id": model_run_id,
                "data": {"input": []},
                "metadata": event_metadata,
            }
            tool_call = {
                "id": "call_1",
                "name": "python_exec",
                "args": dict(tool_arguments),
                "type": "tool_call",
            }
            tool_chunk = create_chunk("", tool_calls=[tool_call])
            await delta_sink.accept_message_chunk(
                tool_chunk, model_call_id=model_run_id,
            )
            yield {
                "event": "on_chat_model_stream",
                "name": "ChatOpenAI",
                "run_id": model_run_id,
                "data": {"chunk": tool_chunk},
                "metadata": event_metadata,
            }
            yield {
                "event": "on_chat_model_end",
                "name": "ChatOpenAI",
                "run_id": model_run_id,
                "data": {"output": AIMessage(content="", tool_calls=[tool_call])},
                "metadata": event_metadata,
            }
            await delta_sink.prepare_tool_execution(model_run_id)
            lifecycle_callback = AgentRunLifecycleCallbackHandler(delta_sink)
            with model_tool_invocation_scope(model_run_id, "call_1"):
                AgentToolExecutionCallbackHandler(delta_sink).on_tool_start(
                    run_id="run_python_exec", tool_call_id="call_1",
                )
                tool_callback = asyncio.create_task(
                    lifecycle_callback.on_tool_start(
                        run_id="run_python_exec",
                        tool_call_id="call_1",
                    )
                )
            yield {
                "event": "on_tool_start",
                "run_id": "run_python_exec",
                "name": "python_exec",
                "data": {"input": dict(tool_arguments)},
                "metadata": stream_metadata(),
            }
            await tool_callback
            AgentToolExecutionCallbackHandler(delta_sink).on_tool_end(run_id="run_python_exec")
            yield {
                "event": "on_tool_end",
                "run_id": "run_python_exec",
                "name": "python_exec",
                "data": {
                    "output": ToolMessage(
                        content='{"stdout":"LC_BLOCK_OK_2\\n"}',
                        tool_call_id="call_1",
                        name="python_exec",
                    )
                },
                "metadata": stream_metadata(),
            }
            final_model_run_id = "model_run_after_tool"
            yield {
                "event": "on_chat_model_start",
                "name": "ChatOpenAI",
                "run_id": final_model_run_id,
                "data": {"input": []},
                "metadata": event_metadata,
            }
            final_chunk = create_chunk(
                "完成",
                part_id="part_after_tool",
                index=0,
            )
            await delta_sink.accept_message_chunk(
                final_chunk, model_call_id=final_model_run_id,
            )
            yield {
                "event": "on_chat_model_stream",
                "name": "ChatOpenAI",
                "run_id": final_model_run_id,
                "data": {"chunk": final_chunk},
                "metadata": event_metadata,
            }
            yield {
                "event": "on_chat_model_end",
                "name": "ChatOpenAI",
                "run_id": final_model_run_id,
                "data": {"output": AIMessage(id="test-original-message", content="完成")},
                "metadata": event_metadata,
            }

        mock_agent = stream_agent
        mock_agent.astream_events = mock_events
        mock_agent.get_graph = None
        mock_build.return_value = mock_agent

        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="test",
            message="test",
            agent_id="test_agent",
            job_id="job_test",
            execution_binding=_user_execution_binding("job_test"),
            message_id="msg_test",
            message_created_at="2026-07-14T00:00:00+00:00",
            thread_id="thr_test",
        )

    assert result == "完成"
    tool_start_payloads = [
        call.kwargs["payload"]
        for call in deps["job_event_bus"].publish.call_args_list
        if call.kwargs.get("event_type") == "tool_call_start"
    ]
    tool_end_payloads = [
        call.kwargs["payload"]
        for call in deps["job_event_bus"].publish.call_args_list
        if call.kwargs.get("event_type") == "tool_call_end"
    ]
    assert tool_start_payloads == [
        {
            "part_id": "run_python_exec",
            "execution_id": "run_python_exec",
            "tool_name": "python_exec",
            "args": {"code": "print('LC_BLOCK_OK_2')"},
            "agent_id": "test_agent",
        }
    ]
    assert tool_end_payloads == [
        {
            "part_id": "run_python_exec",
            "execution_id": "run_python_exec",
            "tool_call_id": "call_1",
            "tool_name": "python_exec",
            "result": '{"status":"success","result":{"stdout":"LC_BLOCK_OK_2\\n"}}',
            "status": "success",
            "failed": False,
            "agent_id": "test_agent",
        }
    ]
    tool_publish_sequence = [
        (call.kwargs["event_type"], call.kwargs["payload"]["execution_id"])
        for call in deps["job_event_bus"].publish.call_args_list
        if call.kwargs.get("event_type") in {"tool_call_start", "tool_call_end"}
    ]
    assert tool_publish_sequence == [
        ("tool_call_start", "run_python_exec"),
        ("tool_call_end", "run_python_exec"),
    ]
    assert "ToolMessage" not in tool_end_payloads[0]["result"]
    assert "content=" not in tool_end_payloads[0]["result"]


@pytest.mark.asyncio
async def test_execution_builds_single_agent_runtime_without_model_override(
    stream_agent,
    agent_execution_dependencies,
):
    """成功 fake Agent 流验证单次 runtime 构建且不传模型覆盖参数。"""
    deps = agent_execution_dependencies
    service = _build_agent_execution_service(deps)

    with patch(  # noqa: SIM117 - 两个运行时入口必须共享同一个 mock。
        "app.services.orchestration.agent_execution_service.assemble_agent"
    ) as mock_build:
        with patch("app.runtime.agent_runtime.assemble_agent", mock_build):

            def create_mock_agent(*args, **kwargs):
                mock_agent = stream_agent

                async def mock_events(*args, **kwargs):
                    yield {
                        "event": "on_chat_model_stream",
                        "name": "ChatOpenAI",
                        "data": {
                            "chunk": create_chunk(
                                "Agent 流成功",
                                part_id="part_agent_success",
                                index=0,
                            )
                        },
                        "metadata": stream_metadata(),
                    }

                    yield {
                        "event": "on_chat_model_end", "name": "ChatOpenAI",
                        "data": {"output": AIMessage(id="test-original-message", content="")},
                        "metadata": stream_metadata(),
                    }

                mock_agent.astream_events = mock_events

                return mock_agent

            mock_build.side_effect = create_mock_agent

            result = await _run_accepted_execution(service, agent_execution_dependencies,
                session_id="test",
                message="test",
                agent_id="test_agent",
                job_id="job_test",
                execution_binding=_user_execution_binding("job_test"),
                message_id="msg_test",
                message_created_at="2026-07-14T00:00:00+00:00",
                thread_id="thr_test",
            )

            assert result == "Agent 流成功"
            assert mock_build.call_count == 1
            assert "override_model" not in mock_build.call_args.kwargs


@pytest.mark.asyncio
async def test_resume_rejects_moved_checkpoint_before_running_tools(agent_execution_dependencies):
    deps = agent_execution_dependencies
    saver = deps["dependency_provider"].get_checkpointer.return_value
    saver.aget_tuple = AsyncMock(return_value=CheckpointTuple(config={}, checkpoint=empty_checkpoint(), metadata={}))
    with pytest.raises(CheckpointRecoveryRejectedError, match="已不是当前执行头"):
        await _run_accepted_execution(
            _build_agent_execution_service(deps), deps,
            session_id="test", thread_id="thr_test", agent_id="test_agent", message="仅恢复原工具",
            job_id="job_test", execution_binding=_user_execution_binding("job_test"),
            message_id="msg_test", message_created_at="2026-07-14T00:00:00+00:00",
            resume_checkpoint_id="stale-checkpoint",
        )
    assert "checkpoint_id" not in saver.aget_tuple.await_args.args[0]["configurable"]
    saver.execution_connections.assert_not_called()


@pytest.mark.asyncio
async def test_agent_runtime_build_exception_propagates(agent_execution_dependencies):
    """Agent runtime 构建阶段异常会传播给调用方。"""
    deps = agent_execution_dependencies
    service = _build_agent_execution_service(deps)

    with patch(
        "app.services.orchestration.agent_execution_service.assemble_agent"
    ) as mock_build:
        mock_build.side_effect = Exception("Agent runtime 构建失败")

        with pytest.raises(Exception, match="Agent runtime 构建失败"):
            await _run_accepted_execution(service, agent_execution_dependencies,
                session_id="test",
                message="test",
                agent_id="test_agent",
                job_id="job_test",
                execution_binding=_user_execution_binding("job_test"),
                message_id="msg_test",
                message_created_at="2026-07-14T00:00:00+00:00",
                thread_id="thr_test",
            )


@pytest.mark.asyncio
async def test_successful_agent_stream_publishes_agent_start_once(stream_agent, agent_execution_dependencies):
    """成功 fake Agent 流只发布一次 agent_start。"""
    deps = agent_execution_dependencies
    service = _build_agent_execution_service(deps)

    with patch(  # noqa: SIM117 - 两个运行时入口必须共享同一个 mock。
        "app.services.orchestration.agent_execution_service.assemble_agent"
    ) as mock_build:
        with patch("app.runtime.agent_runtime.assemble_agent", mock_build):

            def create_mock_agent(*args, **kwargs):
                mock_agent = stream_agent

                async def mock_events(*args, **kwargs):
                    yield {
                        "event": "on_chat_model_stream",
                        "name": "ChatOpenAI",
                        "data": {
                            "chunk": create_chunk(
                                "Agent 流成功",
                                part_id="part_agent_success",
                                index=0,
                            )
                        },
                        "metadata": stream_metadata(),
                    }

                    yield {
                        "event": "on_chat_model_end", "name": "ChatOpenAI",
                        "data": {"output": AIMessage(id="test-original-message", content="")},
                        "metadata": stream_metadata(),
                    }

                mock_agent.astream_events = mock_events

                return mock_agent

            mock_build.side_effect = create_mock_agent

            await _run_accepted_execution(service, agent_execution_dependencies,
                session_id="test",
                message="test",
                agent_id="test_agent",
                job_id="job_test",
                execution_binding=_user_execution_binding("job_test"),
                message_id="msg_test",
                message_created_at="2026-07-14T00:00:00+00:00",
                thread_id="thr_test",
            )

    publish_calls = [
        c
        for c in deps["job_event_bus"].publish.call_args_list
        if c.kwargs.get("event_type") == "agent_start"
    ]
    assert len(publish_calls) == 1


@pytest.mark.asyncio
async def test_agent_loop_retry_keeps_model_attempt_boundaries(
    agent_execution_dependencies,
):
    service = _build_agent_execution_service(agent_execution_dependencies)
    stream_results = [
        AgentEventStreamResult(
            final_message_id="test-original-message",
            final_text="",
            latest_model_content_blocks=(),
            last_tool_result_text="",
        ),
        AgentEventStreamResult(
            final_message_id="test-original-message",
            final_text="最终答案",
            latest_model_content_blocks=(),
            last_tool_result_text="",
        ),
    ]
    attempt = 0

    async def process_with_retry(*, message_stream_runtime, **_kwargs):
        nonlocal attempt
        attempt += 1
        model_call_id = f"model_{attempt}"
        await message_stream_runtime.start_model(model_call_id, "primary")
        await message_stream_runtime.accept_message_chunk(
            create_chunk(
                "中间内容" if attempt == 1 else "最终答案",
                part_id=f"part_{attempt}",
                index=0,
            )
        )
        await message_stream_runtime.finish_model()
        return stream_results.pop(0)

    with (
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            side_effect=process_with_retry,
        ),
    ):
        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="ses_retry",
            message="重试",
            agent_id="test_agent",
            job_id="job_retry",
            execution_binding=_user_execution_binding("job_retry"),
            message_id="msg_retry",
            message_created_at="2026-07-20T00:00:00+00:00",
            thread_id="thr_test",
        )

    assert result == "最终答案"
    committed_types = [
        call.args[0]
        for call in agent_execution_dependencies[
            "message_stream_store"
        ].open.return_value.emit.await_args_list
    ]
    assert committed_types.count("model.started") == 2
    assert committed_types.count("model.completed") == 2
    assert committed_types.count("model.retrying") == 1
    agent_execution_dependencies[
        "message_stream_store"
    ].open.return_value.close_from_execution.assert_awaited_once()
    completed_outcomes = [
        call.args[1]["outcome"]
        for call in agent_execution_dependencies[
            "message_stream_store"
        ].open.return_value.emit.await_args_list
        if call.args[0] == "model.completed"
    ]
    assert completed_outcomes == ["validation_failed", "accepted"]


@pytest.mark.asyncio
async def test_committed_success_wins_when_interrupt_arrives_before_stream_mirror(
    agent_execution_dependencies,
):
    service = _build_agent_execution_service(agent_execution_dependencies)
    writer = agent_execution_dependencies["message_stream_store"].open.return_value
    agent_execution_dependencies["message_stream_store"].get_state.return_value = {
        "stream_status": "interrupting",
        "interrupt_state": {
            "request_id": "intr_race",
            "status": "requested",
        },
    }

    async def process_success(*, message_stream_runtime, **_kwargs):
        await message_stream_runtime.start_model("model_race", "primary")
        await message_stream_runtime.finish_model()
        return AgentEventStreamResult(
            final_message_id="test-original-message",
            final_text="竞态结果",
            latest_model_content_blocks=(),
            last_tool_result_text="",
        )

    with (
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            side_effect=process_success,
        ),
    ):
        result = await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="ses_race",
            message="竞态",
            agent_id="test_agent",
            job_id="job_race",
            execution_binding=_user_execution_binding("job_race"),
            message_id="msg_race",
            message_created_at="2026-07-20T00:00:00+00:00",
            thread_id="thr_test",
        )

    assert result == "竞态结果"
    writer.close_from_execution.assert_awaited_once()
    saver = agent_execution_dependencies["dependency_provider"].get_checkpointer.return_value
    assert saver.converge_execution.call_args.kwargs["outcome"] in {"completed", "completed_empty"}
    assert "failure" not in saver.converge_execution.call_args.kwargs
    saver.mark_execution_lost.assert_not_called()


@pytest.mark.asyncio
async def test_cancelled_without_user_interrupt_persists_checkpoint_and_closes_as_execution_lost(
    agent_execution_dependencies,
):
    service = _build_agent_execution_service(agent_execution_dependencies)

    async def process_cancelled(**_kwargs):
        raise asyncio.CancelledError()

    with (  # noqa: SIM117 - 取消异常需要单独断言原始 CancelledError。
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            side_effect=process_cancelled,
        ),
        patch(
            "app.services.orchestration.execution.failures.submit_execution_interruption_reminder",
        ) as persist_checkpoint,
    ):
        with pytest.raises(asyncio.CancelledError):
            await _run_accepted_execution(service, agent_execution_dependencies,
                session_id="ses_cancelled",
                message="取消",
                agent_id="test_agent",
                job_id="job_cancelled",
                execution_binding=_user_execution_binding("job_cancelled"),
                message_id="msg_cancelled",
                message_created_at="2026-07-20T00:00:00+00:00",
                thread_id="thr_test",
            )

    persist_checkpoint.assert_called_once()
    assert persist_checkpoint.call_args.kwargs["checkpoint_source"] == "execution_lost"
    writer = agent_execution_dependencies["message_stream_store"].open.return_value
    _assert_terminal_failure(agent_execution_dependencies, writer, code="execution_lost", message="AgentLoop 因内部取消而结束，未收到用户中断请求")


@pytest.mark.asyncio
async def test_scope_job_timeout_cancelled_error_keeps_job_timeout_code(
    agent_execution_dependencies,
):
    service = _build_agent_execution_service(agent_execution_dependencies)

    async def process_job_timeout(**_kwargs):
        raise asyncio.CancelledError("运行时 scope 已取消: reason=job_timeout")

    with (
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            side_effect=process_job_timeout,
        ),
        patch(
            "app.services.orchestration.execution.failures.submit_execution_interruption_reminder",
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="ses_scope_job_timeout",
            message="总超时",
            agent_id="test_agent",
            job_id="job_scope_job_timeout",
            execution_binding=_user_execution_binding("job_scope_job_timeout"),
            message_id="msg_scope_job_timeout",
            message_created_at="2026-07-20T00:00:00+00:00",
            thread_id="thr_test",
        )

    writer = agent_execution_dependencies["message_stream_store"].open.return_value
    _assert_terminal_failure(
        agent_execution_dependencies, writer,
        code="job_timeout", message="Job 因长时间没有真实进展而停止",
    )


@pytest.mark.asyncio
async def test_scope_deadline_failure_persists_checkpoint_without_user_interrupt(
    agent_execution_dependencies,
):
    service = _build_agent_execution_service(agent_execution_dependencies)

    async def process_scope_deadline(**_kwargs):
        raise ScopeCancelledError("scope_deadline_exceeded")

    with (
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            side_effect=process_scope_deadline,
        ),
        patch(
            "app.services.orchestration.execution.failures.submit_execution_interruption_reminder",
        ) as persist_checkpoint,
        pytest.raises(ScopeCancelledError, match="scope_deadline_exceeded"),
    ):
        await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="ses_scope_deadline",
            message="在预算内完成",
            agent_id="test_agent",
            job_id="job_scope_deadline",
            execution_binding=_user_execution_binding("job_scope_deadline"),
            message_id="msg_scope_deadline",
            message_created_at="2026-07-20T00:00:00+00:00",
            thread_id="thr_test",
        )

    persist_checkpoint.assert_called_once()
    assert persist_checkpoint.call_args.kwargs["checkpoint_source"] == (
        "scope_deadline_exceeded"
    )
    writer = agent_execution_dependencies["message_stream_store"].open.return_value
    _assert_terminal_failure(agent_execution_dependencies, writer, code="scope_deadline_exceeded", message="运行时 scope 已取消: reason=scope_deadline_exceeded", after_interrupt_requested=False)


@pytest.mark.asyncio
async def test_cancelled_with_complete_tool_call_closes_as_dispatch_timeout(
    agent_execution_dependencies,
):
    service = _build_agent_execution_service(agent_execution_dependencies)
    zero_argument_tool = create_test_tool()
    assert zero_argument_tool.args == {}

    async def process_cancelled(**kwargs):
        runtime = kwargs["message_stream_runtime"]
        await runtime.start_model("model_dispatch_timeout", "backup_3")
        await runtime.accept_message_chunk(
            create_chunk(
                tool_calls=[
                    {
                        "id": "call_dispatch_timeout",
                        "name": zero_argument_tool.name,
                        "args": "{}",
                    }
                ]
            )
        )
        raise asyncio.CancelledError()

    with (
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            side_effect=process_cancelled,
        ),
        patch(
            "app.services.orchestration.execution.failures.submit_execution_interruption_reminder",
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="ses_dispatch_timeout_cancelled",
            message="分派超时",
            agent_id="test_agent",
            job_id="job_dispatch_timeout_cancelled",
            execution_binding=_user_execution_binding("job_dispatch_timeout_cancelled"),
            message_id="msg_dispatch_timeout_cancelled",
            message_created_at="2026-07-20T00:00:00+00:00",
            thread_id="thr_test",
        )

    writer = agent_execution_dependencies["message_stream_store"].open.return_value
    _assert_terminal_failure(agent_execution_dependencies, writer, code="tool_dispatch_timeout", message="模型工具调用参数已完整，但工具执行分派在取消前没有启动: "
            "tool_calls=['model_dispatch_timeout:tool-call:call_dispatch_timeout']")


@pytest.mark.asyncio
async def test_job_timeout_cancel_closes_stream_as_timed_out(
    agent_execution_dependencies,
):
    service = _build_agent_execution_service(agent_execution_dependencies)

    async def process_timed_out(**_kwargs):
        raise asyncio.CancelledError("job_timeout")

    with (
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            side_effect=process_timed_out,
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await _run_accepted_execution(service, agent_execution_dependencies,
            session_id="ses_job_timeout_stream",
            message="总超时",
            agent_id="test_agent",
            job_id="job_timeout_stream",
            execution_binding=_user_execution_binding("job_timeout_stream"),
            message_id="msg_timeout_stream",
            message_created_at="2026-07-20T00:00:00+00:00",
            thread_id="thr_test",
        )

    writer = agent_execution_dependencies["message_stream_store"].open.return_value
    _assert_terminal_failure(
        agent_execution_dependencies, writer,
        code="job_timeout", message="Job 因长时间没有真实进展而停止",
    )


@pytest.mark.asyncio
async def test_checkpoint_failure_after_open_settles_stream_before_dispatch(agent_execution_dependencies, monkeypatch):
    from app.services.orchestration.execution import runner

    deps = agent_execution_dependencies
    consume = runner.checkpoint_accepted_execution_input
    opened = Event()
    stream = deps["message_stream_store"].open

    async def open_stream(**kwargs):
        opened.set()
        return stream.return_value

    def fail_checkpoint(**kwargs):
        consume(**kwargs)
        assert opened.wait(5)
        raise RuntimeError("输入检查点提交失败")

    stream.side_effect = open_stream
    monkeypatch.setattr(runner, "checkpoint_accepted_execution_input", fail_checkpoint)
    with (
        patch("app.services.orchestration.agent_execution_service.assemble_agent") as assemble,
        pytest.raises(RuntimeError, match="输入检查点提交失败"),
    ):
        await _run_accepted_execution(
            _build_agent_execution_service(deps), deps,
            session_id="test", thread_id="thr_test", agent_id="test_agent", message="测试",
            job_id="job_test", execution_binding=_user_execution_binding("job_test"),
            message_id="msg_test", message_created_at="2026-07-14T00:00:00+00:00",
        )
    assemble.assert_not_called()
    _assert_terminal_failure(deps, stream.return_value, code="execution_error", message="输入检查点提交失败")


@pytest.mark.asyncio
async def test_interrupt_accepted_before_scope_registration_prevents_first_dispatch(agent_execution_dependencies):
    service = _build_agent_execution_service(agent_execution_dependencies)
    token = current_job_interrupt.set(JobInterrupt("intr_before_scope", reminder_persisted=True))
    try:
        with (
            patch("app.services.orchestration.agent_execution_service.assemble_agent") as assemble,
            patch("app.services.orchestration.execution.retry.process_agent_event_stream") as dispatch,
            pytest.raises(asyncio.CancelledError),
        ):
            await _run_accepted_execution(service, agent_execution_dependencies,
                session_id="ses_early_interrupt", message="打断", agent_id="test_agent",
                job_id="job_early_interrupt", execution_binding=_user_execution_binding("job_early_interrupt"),
                message_id="msg_early_interrupt", message_created_at="2026-07-20T00:00:00+00:00", thread_id="thr_test",
            )
        assemble.assert_not_called()
        dispatch.assert_not_called()
        agent_execution_dependencies["message_stream_store"].open.return_value.close_from_execution.assert_not_awaited()
    finally:
        current_job_interrupt.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.CancelledError(), RuntimeError("工具停止后抛出异常")])
async def test_cancelled_after_user_interrupt_leaves_terminal_to_job(
    agent_execution_dependencies, error,
):
    service = _build_agent_execution_service(agent_execution_dependencies)
    interrupt = JobInterrupt()

    async def process_user_cancelled(**_kwargs):
        interrupt.request_id = "intr_user_cancelled"
        interrupt.reminder_persisted = True
        raise error

    token = current_job_interrupt.set(interrupt)
    try:
        with (
            patch(
                "app.services.orchestration.agent_execution_service.assemble_agent",
                return_value=MagicMock(),
            ),
            patch(
                "app.services.orchestration.execution.retry.process_agent_event_stream",
                side_effect=process_user_cancelled,
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await _run_accepted_execution(service, agent_execution_dependencies,
                session_id="ses_user_cancelled",
                message="用户打断",
                agent_id="test_agent",
                job_id="job_user_cancelled",
                execution_binding=_user_execution_binding("job_user_cancelled"),
                message_id="msg_user_cancelled",
                message_created_at="2026-07-20T00:00:00+00:00",
                thread_id="thr_test",
            )
    finally:
        current_job_interrupt.reset(token)

    writer = agent_execution_dependencies["message_stream_store"].open.return_value
    writer.close_from_execution.assert_not_awaited()
    saver = agent_execution_dependencies["dependency_provider"].get_checkpointer.return_value
    saver.converge_execution.assert_not_called()


@pytest.mark.asyncio
async def test_agent_exception_persists_stream_failure_before_rethrow(
    agent_execution_dependencies, caplog,
):
    service = _build_agent_execution_service(agent_execution_dependencies)
    original_error = RuntimeError("上游异常")

    async def process_failed(**_kwargs):
        raise original_error

    with (  # noqa: SIM117 - 异常路径需要单独断言原始执行异常。
        patch(
            "app.services.orchestration.agent_execution_service.assemble_agent",
            return_value=MagicMock(),
        ),
        patch(
            "app.services.orchestration.execution.retry.process_agent_event_stream",
            side_effect=process_failed,
        ),
    ):
        with pytest.raises(RuntimeError, match="上游异常") as raised:
            await _run_accepted_execution(service, agent_execution_dependencies,
                session_id="ses_execution_error",
                message="异常",
                agent_id="test_agent",
                job_id="job_execution_error",
                execution_binding=_user_execution_binding("job_execution_error"),
                message_id="msg_execution_error",
                message_created_at="2026-07-20T00:00:00+00:00",
                thread_id="thr_test",
            )

    assert raised.value is original_error
    (failure_record,) = [
        record
        for record in caplog.records
        if record.name == "app.services.orchestration.execution.runner"
        and record.getMessage().startswith("上游异常\n")
    ]
    assert (failure_record.session_id, failure_record.thread_id, failure_record.job_id,
            failure_record.turn_id, failure_record.execution_id) == (
        "ses_execution_error", "thr_test", "job_execution_error",
        "turn_job_execution_error", "execution_test",
    )
    assert failure_record.exc_info is None
    assert "RuntimeError" in failure_record.getMessage()
    assert "process_failed" in failure_record.getMessage()

    writer = agent_execution_dependencies["message_stream_store"].open.return_value
    _assert_terminal_failure(agent_execution_dependencies, writer, code="execution_error", message="上游异常", after_interrupt_requested=False)


@pytest.mark.asyncio
async def test_runtime_generation_uses_the_execution_graph_selector(
    agent_execution_dependencies,
):
    """代 key 与编译使用同一执行 selector。"""
    dependencies = agent_execution_dependencies
    service = _build_agent_execution_service(dependencies)
    builder = MagicMock(return_value=object())
    original_graph = replace(DEEP_AGENT_GRAPH_BINDING, graph_revision=DEEP_AGENT_GRAPH_BINDING.graph_revision - 1)
    try:
        with patch("app.agents.graph_binding.GRAPH_FACTORY_REGISTRY.resolve", return_value=builder) as resolve:
            lease = await service._acquire_execution_agent(
                admission=ExecutionAdmission(
                    session_id="ses_frozen_graph", thread_id="thr_test",
                    execution_id="exec_frozen_graph", job_id="job_frozen_graph",
                    admission_idempotency_key="adm_frozen_graph",
                    execution_origin="turn", turn_id="turn_frozen_graph",
                ),
                agent_id="test_agent", execution_overrides={},
                model_visibility_overrides={}, model_plan=agent_execution_dependencies["config_service"].freeze_model_plan_binding("test_agent", "default"),
                graph_binding=original_graph,
            )
            async with lease:
                assert lease.runtime.agent is builder.return_value
                assert dependencies["residency_tracker"]._states[("ses_frozen_graph", "thr_test")].runtime.generation_key[0] == original_graph.selector_fields()
            resolve.assert_called_once_with(original_graph)
            builder.assert_called_once()
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_generation_reactor_release_is_isolated_per_thread(agent_execution_dependencies):
    """跨会话 runtime 持有各自订阅；一个 thread 卸载不影响其它 active lease。"""
    service = _build_agent_execution_service(agent_execution_dependencies)
    tracker = agent_execution_dependencies["residency_tracker"]
    reactors: dict[str, AsyncMock] = {}

    def fake_build(*, session_id, reactor_lifetime_scope, **kwargs):
        close = AsyncMock()
        reactors[session_id] = close
        reactor_lifetime_scope.register(close, label="reactor")
        return object()

    async def acquire(session_id: str, job_id: str):
        return await service._acquire_execution_agent(
            admission=ExecutionAdmission(
                session_id=session_id,
                thread_id="thr_test",
                execution_id=f"exec_{job_id}",
                job_id=job_id,
                admission_idempotency_key=f"adm_{job_id}",
                execution_origin="turn",
                turn_id=f"turn_{job_id}",
            ),
            agent_id="test_agent",
            execution_overrides={},
            model_visibility_overrides={},
            model_plan=agent_execution_dependencies["config_service"].freeze_model_plan_binding("test_agent", "default"),
        )

    with patch(
        "app.services.orchestration.agent_execution_service.assemble_agent",
        side_effect=fake_build,
    ):
        first, active = await asyncio.gather(
            acquire("ses_a", "job_a"), acquire("ses_b", "job_b")
        )
        async with first, active:
            first_value = first.runtime
            first.release()
            again = await acquire("ses_a", "job_a2")
            async with again:
                assert again.runtime is first_value
                assert set(reactors) == {"ses_a", "ses_b"}
                reactors["ses_a"].assert_not_awaited()
                again.release()
                state = tracker._states[("ses_a", "thr_test")]
                await tracker._start_runtime_unload(state, state.runtime)
                reactors["ses_a"].assert_awaited_once()
                reactors["ses_b"].assert_not_awaited()
                rebuilt = await acquire("ses_a", "job_a3")
                async with rebuilt:
                    assert rebuilt.generation == max(first.generation, active.generation) + 1
                    assert rebuilt.runtime is not first_value
                    rebuilt.release()
                    active.release()
                    await service.shutdown()
                    reactors["ses_b"].assert_awaited_once()


@pytest.mark.asyncio
async def test_mcp_catalog_change_updates_resident_registry_without_rebuilding_runtime(agent_execution_dependencies, extension_catalog_policy_resolver):
    factory = FakeMcpSessionFactory(initial_tools={"mini": []})
    owner = McpCatalogOwner(
        leases=ExternalResourceLeaseLedger(),
        raw_config={"servers": {"mini": {"enabled": True, "transport": "streamable_http", "url": "https://mini.example/mcp"}}},
        workspace_root=agent_execution_dependencies["workspace_root"],
        event_service=EventChannelService(), session_factory=factory,
    )
    await owner.start()
    agent_execution_dependencies["dependency_provider"].get_mcp_catalog_owner.return_value = owner
    service = _build_agent_execution_service(agent_execution_dependencies)
    registries = []

    def build(*, resource_registry, reactor_lifetime_scope, **_kwargs):
        registries.append(resource_registry)
        publisher = McpCatalogResourcePublisher(registry=resource_registry, policy_resolver=extension_catalog_policy_resolver)
        reactor_lifetime_scope.register(owner.subscribe_publication(publisher.publish), label="MCP publication")
        return object()

    async def acquire(job_id: str, mcp_enabled: bool | None = None):
        return await service._acquire_execution_agent(
            admission=ExecutionAdmission(
                session_id="ses_mcp_resident", thread_id="thr_test",
                execution_id=f"exec_{job_id}", job_id=job_id,
                admission_idempotency_key=f"adm_{job_id}", execution_origin="turn", turn_id=f"turn_{job_id}",
            ),
            agent_id="test_agent",
            execution_overrides={} if mcp_enabled is None else {"mcp__mini__echo": mcp_enabled},
            model_visibility_overrides={} if mcp_enabled is None else {"mcp__mini__echo": mcp_enabled},
            model_plan=agent_execution_dependencies["config_service"].freeze_model_plan_binding("test_agent", "default"),
        )

    try:
        with patch("app.services.orchestration.agent_execution_service.assemble_agent", side_effect=build) as builder:
            first = await acquire("job_empty")
            async with first:
                original = first.runtime
                original_generation = first.generation
            empty = registries[0].snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
            assert not empty.members
            factory.sessions["mini"].tool_names = ["echo"]
            factory.notify_callbacks["mini"]()
            await drain_pending_relists(owner)
            updated = registries[0].snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
            assert updated.members[0].member_id == "mcp__mini__echo"
            assert updated.revision != empty.revision
            second = await acquire("job_added", True)
            async with second:
                assert second.runtime is original
                assert second.generation == original_generation
            factory.sessions["mini"].tool_names = []
            factory.notify_callbacks["mini"]()
            await drain_pending_relists(owner)
            third = await acquire("job_removed", False)
            async with third:
                assert third.runtime is original
                assert not registries[0].snapshot(MCP_TOOL_CATALOG_RESOURCE_ID).members
            assert builder.call_count == 1
    finally:
        await service.shutdown()
        await owner.shutdown()


@pytest.mark.asyncio
async def test_environment_key_rotation_during_build_cannot_mislabel_resident_model(
    agent_execution_dependencies, workspace_config_service, monkeypatch,
):
    config = agent_execution_dependencies["config_service"]
    plan = config.freeze_model_plan_binding("test_agent", "default")
    plan["models"][0]["api_key"] = "${TEST_RUNTIME_KEY}"
    config.use_llm_credentials.side_effect = workspace_config_service.use_llm_credentials
    service = _build_agent_execution_service(agent_execution_dependencies)
    monkeypatch.setenv("TEST_RUNTIME_KEY", "first")

    def build(*, model_plan, **_kwargs):
        # 生成驻留键之后、编译线程实际展开凭据之前发生轮换。
        monkeypatch.setenv("TEST_RUNTIME_KEY", "second")
        return workspace_config_service.expand_llm_model(model_plan["models"][0])["api_key"]

    async def acquire(job_id):
        return await service._acquire_execution_agent(
            admission=ExecutionAdmission(
                session_id="ses_environment", thread_id="thr_test", execution_id=f"exec_{job_id}",
                job_id=job_id, admission_idempotency_key=f"adm_{job_id}", execution_origin="turn", turn_id=f"turn_{job_id}",
            ),
            agent_id="test_agent", execution_overrides={}, model_visibility_overrides={}, model_plan=plan,
        )

    try:
        with patch("app.services.orchestration.agent_execution_service.assemble_agent", side_effect=build) as builder:
            async with await acquire("first") as first:
                assert first.runtime.agent == "first"
            async with await acquire("second") as second:
                assert second.generation > first.generation and second.runtime.agent == "second"
                current = second.runtime
            async with await acquire("same") as same:
                assert same.runtime is current
            assert builder.call_count == 2
            assert plan["models"][0]["api_key"] == "${TEST_RUNTIME_KEY}"
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_named_secret_rotation_rebuilds_resident_model_on_next_turn(agent_execution_dependencies):
    dependencies = agent_execution_dependencies
    config = dependencies["config_service"]
    secret_id = "sec_00000000000040008000000000000001"
    config.get_agent_runtime_config.return_value["models"][0]["api_key"] = "secret:" + secret_id
    resolved_new_revision = asyncio.Event()
    prepared = ContextVar("prepared-test-key", default=None)
    revision = 1
    deleted = False

    async def resolve_credentials(models):
        assert models == config.get_agent_runtime_config.return_value["models"]
        if deleted:
            raise KeyError(secret_id)
        if revision == 2:
            resolved_new_revision.set()
        return {secret_id: ResolvedSecret(revision=revision, value="before" if revision == 1 else "after")}

    config.prepare_llm_credentials = AsyncMock(side_effect=resolve_credentials)

    @contextmanager
    def use_credentials(values, *, environment):
        token = prepared.set(values)
        try:
            yield
        finally:
            prepared.reset(token)

    config.use_llm_credentials.side_effect = use_credentials
    released = []

    def build(*, reactor_lifetime_scope, **_kwargs):
        value = prepared.get()[secret_id].value.get_secret_value()
        close = AsyncMock()
        released.append(close)
        reactor_lifetime_scope.register(close, label="compiled model")
        return value

    service = _build_agent_execution_service(dependencies)

    async def acquire(job_id):
        return await service._acquire_execution_agent(admission=ExecutionAdmission(
            session_id="ses_named_secret", thread_id="thr_test", execution_id=f"exec_{job_id}", job_id=job_id,
            admission_idempotency_key=f"adm_{job_id}", execution_origin="turn", turn_id=f"turn_{job_id}"),
            agent_id="test_agent", execution_overrides={}, model_visibility_overrides={},
            model_plan=config.freeze_model_plan_binding("test_agent", "default"))

    try:
        with patch("app.services.orchestration.agent_execution_service.assemble_agent", side_effect=build) as builder:
            async with await acquire("first") as first:
                original = first.runtime
                assert original.agent == "before"
                async with await acquire("second") as second:
                    assert second.runtime is original
                revision = 2
                third_task = asyncio.create_task(acquire("third"))
                try:
                    async with asyncio.timeout(5):
                        await resolved_new_revision.wait()
                    # 换代等待真实 lease 排空；不能关闭仍在使用的旧模型。
                    assert not third_task.done()
                    assert first.runtime.agent == "before"
                    released[0].assert_not_awaited()
                finally:
                    first.release()
                    third = await third_task
            async with third:
                assert third.runtime is not original
                assert third.runtime.agent == "after"
                assert third.generation > first.generation
            released[0].assert_awaited_once()
            assert builder.call_count == 2
            deleted = True
            with pytest.raises(KeyError, match=secret_id):
                await acquire("deleted")
            assert builder.call_count == 2
            assert config.prepare_llm_credentials.await_count == 4
    finally:
        await service.shutdown()


def _assert_terminal_failure(dependencies, writer, *, code, message, after_interrupt_requested=False):
    """失败必须先交给原 Saver；消息流只镜像该 owner 的精确准入。"""
    saver = dependencies["dependency_provider"].get_checkpointer.return_value
    terminal = saver.converge_execution if code == "execution_error" else saver.mark_execution_lost
    terminal.assert_called_once()
    failure = terminal.call_args.kwargs["failure"]
    assert failure["code"] == code and failure["message"] == message
    if code == "execution_error":
        assert terminal.call_args.kwargs["outcome"] == "failed"
    else:
        assert terminal.call_args.kwargs["reason"] == code
    assert terminal.call_args.kwargs.get("after_interrupt_requested", False) is after_interrupt_requested
    saver.execution_admission.assert_not_called()
    writer.close_from_execution.assert_awaited_once()
    owner, admission = writer.close_from_execution.await_args.args
    assert owner is saver
    assert (admission.session_id, admission.thread_id, admission.execution_id) == (
        terminal.call_args.args[0], terminal.call_args.kwargs["thread_id"],
        terminal.call_args.kwargs["execution_id"],
    )
