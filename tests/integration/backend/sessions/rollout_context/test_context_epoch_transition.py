"""真实 checkpoint/rewind 与 published source 的同 owner 合同。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import copy_context
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Event

import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import empty_checkpoint

from app.agents.skill_context import (
    WorkspaceSkillsMiddleware,
    install_frozen_skill_catalog,
)
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_uuid_hex
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.compaction import ApplyCompactionCandidateIntent
from app.domain.itemized.epoch.prefix_epoch import (
    EpochReason,
    ProviderProfileChangeRequiresRebuildError,
)
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    contribution_content_hash,
    payload_content_length,
    sha256_jcs,
)
from app.domain.itemized.mutation_intents import (
    MutationIntentOwner,
    RebuildContextEpochIntent,
)
from app.domain.itemized.plans.contributions import ContextContribution, SourceBinding
from app.prompting import PromptSection, internal_message_factory
from app.prompting.validation import parse_root_section
from app.schemas.internal_v2.history_evidence import HistoryEvidenceRequest
from app.services.infrastructure.resource_platform.registry.context_source_reactor import (
    ContextSourceReactor,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceSnapshot,
)
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    ToolProtocolBoundaryConflict,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    message_snapshot,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceControlMutation,
    ContextSourceOwnerKey,
    ContextSourceRebuildState,
    ContextSourceTrackingStatus,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceDescriptor,
    ContextSourceManager,
    SkillCatalogActivationSnapshot,
    SkillCatalogBinding,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    source_delta_id,
)
from app.services.infrastructure.rollout_history.errors import StaleTurnCursorError
from tests.harness.python.run_context import TestRunContext
from tests.support.rollout.compaction_application import (
    generate_compaction_candidate,
)
from tests.support.rollout.context_registry import commit_source_control
from tests.support.rollout.itemized_projection import (
    copy_rollout_snapshot,
)
from tests.support.rollout.request_snapshots import read_retained_request_snapshots

RULES_URI = "backyard://workspace/agent-spec/epoch-test"
SKILL_URI = "backyard://workspace/test/resources/skills/debugging/SKILL.md"
SKILL_FRONTMATTER = "---\nname: debugging\ndescription: 调试规则\n---\n"


@dataclass
class PublishedResourceOwner:
    """注入的来源 owner 只发布 immutable 内存快照，不持有文件路径。"""

    snapshots: dict[str, WorkspaceFileResourceSnapshot] = field(default_factory=dict)
    reads: list[str] = field(default_factory=list)

    def snapshot(self, uri: str) -> WorkspaceFileResourceSnapshot:
        self.reads.append(uri)
        return self.snapshots[uri]

    def publish(self, uri: str, revision: str, content: str, *, available: bool = True) -> None:
        self.snapshots[uri] = WorkspaceFileResourceSnapshot(uri, revision, content, available)


@dataclass
class EpochCase:
    saver: RolloutCheckpointSaver
    owner: ContextSourceOwnerKey
    connection: sqlite3.Connection
    accepted: dict[str, object]
    wire: Callable[[str, str], dict[str, object]]
    activation: Callable[..., dict[str, object]]
    publisher: PublishedResourceOwner
    descriptors: tuple[ContextSourceDescriptor, ...]
    stack: ExitStack
    manager: ContextSourceManager = field(init=False)
    user: HumanMessage = field(init=False)
    first: dict[str, object] = field(init=False)
    config: RunnableConfig = field(init=False)

    def bind_manager(self, *, restore: bool = False) -> None:
        self.manager = ContextSourceManager(owner=self.owner, control_state_port=self.saver)
        for descriptor in self.descriptors:
            # 首次创建追踪来源；冷恢复只重绑 descriptor，沿用权威控制状态。
            self.manager.register(descriptor, tracking_status="untracked" if restore else "tracked")
        reactor = ContextSourceReactor(
            sources=self.publisher, context_sources=self.manager,
            lifetime_scope=LifetimeScope("epoch-source-snapshots"), reactor_id="epoch-source-snapshots",
        )
        WorkspaceSkillsMiddleware(
            catalog=None, context_source_manager=self.manager, context_source_reactor=reactor,
        )

    @contextmanager
    def scope(self) -> Iterator[None]:
        admission = self.saver.execution_admission(
            self.owner.session_id, thread_id=self.owner.thread_id,
            execution_id=str(self.accepted["initial_execution_id"]),
        )
        with (
            session_thread_owner_scope(
                MutationIntentOwner(self.owner.session_id, self.owner.thread_id),
                langgraph_thread_id=self.owner.thread_id,
            ),
            execution_admission_scope(admission, langgraph_thread_id=self.owner.thread_id),
        ):
            yield

    def prepare(
        self, key: str, *, model: str = "epoch-provider", supplier=None,
        request_messages: tuple[BaseMessage, ...] = (), exact_replay: bool = False,
    ) -> dict[str, object]:
        selected = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
        with self.scope():
            return self.saver.prepare_context_for_provider(
                self.owner.session_id, self.owner.thread_id,
                turn_id=str(self.accepted["turn_id"]), execution_id=str(self.accepted["initial_execution_id"]),
                plan_creation_idempotency_key="epoch-create:" + key, seal_idempotency_key="epoch-seal:" + key,
                context_source_manager=self.manager, tool_set_supplier=supplier or (lambda: selected),
                request_messages=request_messages, exact_replay=exact_replay,
                **self.wire(model, "chat_completions"),
                **self.activation(
                    self.saver, plan_creation_idempotency_key="epoch-create:" + key,
                ),
            )

    def checkpoint(self, key: str, *, messages: list[BaseMessage] | None = None, snapshot: bool = False) -> None:
        checkpoint = empty_checkpoint()
        checkpoint["id"] = key
        selected = [self.user] if messages is None else messages
        checkpoint["channel_values"] = {"messages": message_snapshot(selected) if snapshot else selected}
        with self.scope():
            current = self.saver.get_tuple(self.config)
            current_version = (
                current.checkpoint["channel_versions"].get("messages")
                if current is not None else None
            )
            checkpoint["channel_versions"] = {
                "messages": self.saver.get_next_version(current_version, None),
            }
        checkpoint["updated_channels"] = list(checkpoint["channel_values"])
        with self.scope():
            self.config = self.saver.put(
                self.config, checkpoint,
                {"source": "loop", "step": 1},
                checkpoint["channel_versions"],
            )

    async def prepare_compaction(self, key: str, model: BaseChatModel):
        admission = self.saver.execution_admission(
            self.owner.session_id,
            thread_id=self.owner.thread_id,
            execution_id=str(self.accepted["initial_execution_id"]),
        )
        return await generate_compaction_candidate(
            self.saver,
            session_id=self.owner.session_id,
            thread_id=self.owner.thread_id,
            admission=admission,
            model=model,
            candidate_id=f"epoch-{key}",
            task_id=f"epoch-task-{key}",
        )

    def adopt_compaction(self, frozen):
        with self.scope():
            with self.saver._context_reader.open_snapshot(
                self.owner.session_id, self.owner.thread_id, frozen.checkpoint_ns,
            ) as snapshot:
                expected_view = self.saver._storage.checkpoints.active_view_id(snapshot)
            if expected_view is None:
                raise RuntimeError("epoch-test-active-view-missing: 采用前活动 view 不存在")
            applied = self.saver.adopt_candidate(
                self.config,
                ApplyCompactionCandidateIntent(frozen, expected_view),
            )
        self.config = applied.config

    async def compact(self, key: str, model: BaseChatModel) -> None:
        frozen, _result = await self.prepare_compaction(key, model)
        self.adopt_compaction(frozen)

    def rewind(self, checkpoint: str, *, anchor: str | None = None, anchor_mode: str = "inclusive") -> None:
        with self.scope():
            self.config = self.saver.rewind(
                self.config, checkpoint_id=checkpoint, source_anchor=anchor, anchor_mode=anchor_mode,
            )

    def restart(self) -> None:
        self.saver = self.stack.enter_context(RolloutCheckpointSaver(
            self.saver._storage.storage.sessions_dir,
        ))
        self.bind_manager(restore=True)

    def snapshot(self, prepared: dict[str, object]):
        return self.saver.get_context_assembly(
            self.owner.session_id, self.owner.thread_id, assembly_id=str(prepared["assembly_id"]),
        )

    def source_rows(self):
        return self.connection.execute(
            "SELECT source_id, tracking_status, latest_revision, latest_visible_committed_revision, state_revision "
            ", binding_revision, source_kind, name, created_at, updated_at "
            "FROM context_source_control_states ORDER BY source_id"
        ).fetchall()

    def selected_rows(self):
        return tuple(self.connection.execute(query).fetchall() for query in (
            "SELECT * FROM context_assemblies ORDER BY assembly_id",
            "SELECT * FROM context_assembly_contributions ORDER BY assembly_id, contribution_ordinal",
            "SELECT * FROM context_assembly_contributions ORDER BY assembly_id, contribution_ordinal",
            "SELECT * FROM context_assembly_selections ORDER BY assembly_id, plan_ordinal",
            ("SELECT detail.* FROM context_plan_details AS detail "
             "JOIN context_assemblies AS assembly ON assembly.assembly_id = detail.assembly_id "
             "ORDER BY detail.detail_ref"),
        ))

    def checkpoint_versions(self):
        return (
            self.connection.execute(
                "SELECT * FROM checkpoint_context_source_snapshots ORDER BY checkpoint_id"
            ).fetchall(),
            self.connection.execute(
                "SELECT * FROM checkpoint_context_source_entries ORDER BY checkpoint_id, source_id"
            ).fetchall(),
        )

    def dispatch_rows(self):
        return (
            self.connection.execute(
                "SELECT model_call_id, assembly_id, dispatch_state FROM model_calls ORDER BY model_call_id"
            ).fetchall(),
            tuple((key, tuple(item["assembly_id"] for item in queue))
                  for key, queue in sorted(self.saver._pending_sealed_dispatches.items())),
        )

    def pending_rows(self):
        return self.connection.execute(
            "SELECT transition_id, target_view_id, reason, status, consumed_assembly_id "
            "FROM context_epoch_transitions ORDER BY rowid"
        ).fetchall()

    def active_view(self):
        return self.connection.execute(
            "SELECT head_view_id FROM branches WHERE status='active'"
        ).fetchone()[0]

    def advance(self):
        self.publisher.publish(RULES_URI, "rules:2", "基础规则第二版")
        self.publisher.publish(SKILL_URI, "skill:2", SKILL_FRONTMATTER + "v2\n")
        self.manager.observe("workspace:rules", "基础规则第二版", revision="rules:2")
        self.manager.observe("skill:debugging", "v2\n", revision="skill:2")
        return self.prepare("second")

    def load_snapshot(self, *, root_eligible: bool = False) -> SkillCatalogBinding:
        uri = "backyard://workspace/test/resources/skills/one-shot/SKILL.md"
        self.manager.register(ContextSourceDescriptor(
            source_id="skill:one-shot", source_kind="skill", name="one-shot",
            description="仅本次加载", internal_locator="/绝不读取/one-shot/SKILL.md",
            resource_uri=uri,
            root_placement="root_eligible" if root_eligible else "tail_only",
        ))
        binding = SkillCatalogBinding(
            "one-shot", "resource:one-shot", "entry:one-shot", uri,
            "snapshot:1", "仅一次的冻结正文\n",
        )
        self.manager.install_skill_activation_snapshot(
            SkillCatalogActivationSnapshot("catalog:snapshot", {"one-shot": binding})
        )
        assert self.manager.load_skill("one-shot", mode="snapshot").tracked is False
        return binding


@pytest.fixture
def epoch_db(request, session_bundle_factory):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    sessions = context.workspace_root / ".bkyd" / "sessions"
    session = f"ses_{create_uuid_hex()}"
    session_bundle_factory(sessions, session)
    with RolloutCheckpointSaver(sessions) as saver:
        accepted = saver.accept_turn(
            session, thread_id=saver._storage.storage.main_thread_id(session), accepted_ingress_id="epoch-ingress", acceptance_idempotency_key="epoch-acceptance",
            job_id="epoch-job", admission_idempotency_key="epoch-admission",
            payload="真实用户输入", payload_kind="text", root_item_id="item-epoch-ingress",
        )
        with saver._storage.storage._connect(
            saver._storage.storage.main_thread_id(session), "", session_id=session,
        ) as owner_connection:
            database_path = owner_connection.execute("PRAGMA database_list").fetchone()[2]
        connection = sqlite3.connect(database_path)
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield saver, session, connection, accepted
        finally:
            connection.close()


@pytest.fixture
def rebuild_reads(monkeypatch):
    reads: list[ContextSourceRebuildState | None] = []
    load = RolloutCheckpointSaver.load_context_source_rebuild_state

    def observe(saver, owner, **options):
        result = load(saver, owner, **options)
        reads.append(result)
        return result

    monkeypatch.setattr(RolloutCheckpointSaver, "load_context_source_rebuild_state", observe)
    return reads


@pytest.fixture
def rebuild_state_scans(epoch_case, monkeypatch):
    """记录真实重建 reader 的 SQL，不替换查询或返回的来源事实。"""
    scans = []
    storage = epoch_case.saver._storage.storage
    connect = storage._connect

    def observe(statement):
        if ("FROM context_source_control_states" in statement and "LIMIT 0" not in statement
                and sys._getframe(1).f_code.co_name == "read_context_source_rebuild_rows"):
            scans.append(statement)

    def open_connection(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(observe)
        return connection

    monkeypatch.setattr(storage, "_connect", open_connection)
    return scans


@pytest.fixture
def epoch_case(epoch_db, frozen_provider_wire, frozen_provider_activation, request):
    saver, session, connection, accepted = epoch_db
    thread = saver._storage.storage.main_thread_id(session)
    publisher = PublishedResourceOwner()
    publisher.publish(RULES_URI, "rules:1", "基础规则第一版")
    publisher.publish(SKILL_URI, "skill:1", SKILL_FRONTMATTER + "v1\n")
    descriptors = (
        ContextSourceDescriptor(
            source_id="workspace:rules", source_kind="workspace_rules", name="RULES.md",
            description="受信工作区规则", internal_locator="/绝不读取/RULES.md",
            resource_uri=RULES_URI, root_placement="root_eligible",
        ),
        ContextSourceDescriptor(
            source_id="skill:debugging", source_kind="skill", name="debugging",
            description="调试规则", internal_locator="/绝不读取/SKILL.md", resource_uri=SKILL_URI,
        ),
    ) if getattr(request, "param", True) else ()
    with ExitStack() as stack:
        case = EpochCase(saver, ContextSourceOwnerKey(session, thread), connection,
                         accepted, frozen_provider_wire, frozen_provider_activation,
                         publisher, descriptors, stack)
        case.config = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
        case.bind_manager()
        if descriptors:
            case.manager.observe("workspace:rules", "基础规则第一版", revision="rules:1")
            case.manager.observe("skill:debugging", "v1\n", revision="skill:1")
        case.first = case.prepare("first")
        case.user = next(message for message in case.first["messages"] if isinstance(message, HumanMessage))
        assert "item-" + case.user.id == accepted["root_input_item_id"]
        case.checkpoint("checkpoint-first")
        yield case


def test_tracking_contract_survives_provider_retry_and_cold_append(epoch_case):
    case = epoch_case
    case.load_snapshot()
    prepared = case.prepare("tracking-contract", exact_replay=True)
    original = case.snapshot(prepared)
    refs = [ref for frame in original.seal_binding.prefix.state.frames for ref in frame.item_refs]
    assert original.seal_binding.format_version == 5
    assert {ref.source_tracking_at_seal for ref in refs if ref.ref_type == "source_item"} == {"tracked", "untracked"}
    assert any(ref.ref_type == "canonical_item" for ref in refs)
    assert all(ref.source_tracking_at_seal is None for ref in refs if ref.ref_type == "canonical_item")
    sealed_bytes = canonical_json_bytes(original.to_dict())
    rows = case.selected_rows()
    case.restart()
    assert case.prepare("tracking-contract", exact_replay=True)["assembly_id"] == original.assembly_id
    assert case.selected_rows() == rows
    assert canonical_json_bytes(case.snapshot(prepared).to_dict()) == sealed_bytes
    following = case.snapshot(case.prepare("tracking-following"))
    assert following.seal_binding.format_version == 5
    assert following.seal_binding.prefix.state.epoch == original.seal_binding.prefix.state.epoch
    old_frames = original.seal_binding.prefix.state.frames
    assert following.seal_binding.prefix.state.frames[:len(old_frames)] == old_frames
    assert following.seal_binding.prefix.parent.assembly_id == original.assembly_id
    assert canonical_json_bytes(case.snapshot(prepared).to_dict()) == sealed_bytes


@pytest.mark.parametrize("epoch_case", (False, True), indirect=True, ids=("no-sources", "tracked-sources"))
def test_prepare_reuses_empty_rebuild_read_only_within_each_request(
    epoch_case, rebuild_reads, rebuild_state_scans,
):
    case = epoch_case
    before = case.source_rows()
    assert len(before) == len(case.descriptors)
    rebuild_reads.clear()
    prepared = case.prepare("fresh-read:first")
    assert rebuild_reads == [None]
    next_prepared = case.prepare("fresh-read:second")
    assert rebuild_reads == [None, None]
    assert not case.saver._request_only_content
    assert next_prepared["assembly_id"] != prepared["assembly_id"]
    assert case.snapshot(next_prepared).seal_binding.prefix.state.epoch.ordinal == 1
    assert case.source_rows() == before
    assert case.pending_rows() == []
    assert rebuild_state_scans == []


@pytest.mark.asyncio
async def test_warm_projection_reads_only_inherited_and_current_sources(epoch_case, monkeypatch):
    case = epoch_case
    session, thread = case.owner.session_id, case.owner.thread_id
    registry = case.saver._storage.assemblies
    old = tuple(ContextContribution(
        contribution_id=f"old-{i}", source_kind="workspace_rules", source_revision=f"old:{i}",
        body="旧规则", content_hash=contribution_content_hash("prompt", "旧规则"),
        source_binding=SourceBinding(source_ref="workspace:rules"),
    ) for i in range(32))
    registry.register_context_contributions(session, thread, tuple((source, None) for source in old))
    read = registry.list_context_contributions
    loaded = []

    def observe(*args, **kwargs):
        rows = read(*args, **kwargs)
        loaded.append({row.contribution_id for row in rows})
        return rows

    monkeypatch.setattr(registry, "list_context_contributions", observe)
    async with case.saver.execution_connections(session, thread):
        await asyncio.to_thread(case.prepare, "warm-start")
        loaded.clear()
        changed = await asyncio.to_thread(case.advance)
        following = await asyncio.to_thread(case.prepare, "warm-following")
    retired = {source.contribution_id for source in old}
    assert len(loaded) == 2 and all(ids and ids.isdisjoint(retired) for ids in loaded)
    assert retired <= {source.contribution_id for source in read(session, thread)}
    expected = case.snapshot(changed).seal_binding.prefix.state.frames
    case.restart()
    assert case.snapshot(following).seal_binding.prefix.state.frames == expected


def test_prepare_pending_reuses_empty_read_but_default_freeze_reads_again(epoch_case, rebuild_reads):
    case = epoch_case
    case.manager.observe("workspace:rules", "待发送第三版", revision="rules:3")
    before = case.source_rows()
    rebuild_reads.clear()
    pending = case.manager.prepare_pending()
    assert rebuild_reads == [None]
    assert pending is not None and tuple(delta.revision for delta in pending.deltas) == ("rules:3",)
    assert case.manager.prepare_sources() == pending
    assert rebuild_reads == [None, None]
    assert case.source_rows() == before


@pytest.mark.parametrize("with_transition", (False, True))
def test_summary_does_not_read_rebuild_or_apply_sources_or_epoch(
    epoch_case, rebuild_reads, frozen_summary_prepare, with_transition,
):
    case = epoch_case
    if with_transition:
        case.advance()
        case.rewind("checkpoint-first")
    else:
        case.manager.observe("workspace:rules", "待摘要的第二版", revision="rules:2")
    before, pending, view = case.source_rows(), case.pending_rows(), case.active_view()
    items = case.saver._storage.storage.read_items(case.owner.session_id, case.owner.thread_id)
    rebuild_reads.clear()
    result = frozen_summary_prepare(case.saver, case.owner.session_id, case.owner.thread_id,
                                    key="summary-read", items=items)
    assert rebuild_reads == []
    snapshot = case.snapshot(result)
    assert snapshot.selection_policy == "derived_request"
    assert snapshot.seal_binding.source_revisions == ()
    assert snapshot.seal_binding.prefix.consumed_transition is None
    assert case.source_rows() == before
    assert case.pending_rows() == pending
    assert case.active_view() == view
    rebuild_reads.clear()
    following = case.snapshot(case.prepare("summary-following"))
    assert len(rebuild_reads) == 1
    assert (rebuild_reads[0] is not None) is with_transition
    if with_transition:
        assert following.seal_binding.prefix.consumed_transition.transition_id == pending[0][0]
        assert case.pending_rows()[0][3:] == ("consumed", following.assembly_id)
    else:
        assert following.seal_binding.prefix.consumed_transition is None
        assert {row[0]: row[3] for row in case.source_rows()}["workspace:rules"] == "rules:2"


@pytest.mark.asyncio
async def test_cancelled_writer_cannot_move_rewound_head_from_late_callback(epoch_case: EpochCase):
    case = epoch_case
    case.advance()
    saver = case.saver
    accepted = asyncio.get_running_loop().create_future()
    writing, release = Event(), Event()

    def blocked_write():
        writing.set()
        if not release.wait(10):
            raise TimeoutError("旧执行的提交屏障未释放")

    async def checkpoint(parent: RunnableConfig, key: str):
        previous = await saver.aget_tuple(parent)
        value = empty_checkpoint()
        value["id"] = key
        value["channel_values"] = {"messages": message_snapshot([case.user])}
        version = previous.checkpoint["channel_versions"]["messages"]
        value["channel_versions"] = {"messages": saver.get_next_version(version, None)}
        value["updated_channels"] = ["messages"]
        return await saver.aput(parent, value, {"source": "loop"}, value["channel_versions"])

    async def old_execution():
        with case.scope():
            async with saver.execution_connections(case.owner.session_id, case.owner.thread_id):
                queue = saver.active_writes()
                await queue.submit(blocked_write, retained=())
                current = await checkpoint(case.config, "before-cancel")
                accepted.set_result((current, copy_context()))
                await queue.wait_committed(queue.position)

    running = asyncio.create_task(old_execution())
    try:
        done, _ = await asyncio.wait((accepted, running), return_when=asyncio.FIRST_COMPLETED)
        if running in done:
            await running
            pytest.fail("旧执行未等待已接纳的写入")
        parent, old_context = accepted.result()
        running.cancel()
        assert await asyncio.to_thread(writing.wait, 5)
        assert not running.done()
        assert case.connection.execute("SELECT 1 FROM checkpoints WHERE checkpoint_id='before-cancel'").fetchone() is None
    finally:
        release.set()
        await asyncio.gather(running, return_exceptions=True)
    with pytest.raises(asyncio.CancelledError):
        await running
    assert case.connection.execute("SELECT head_checkpoint_id FROM branches WHERE status='active'").fetchone() == ("before-cancel",)

    case.config = parent
    case.rewind("checkpoint-first")
    rebuilt = case.prepare("after-cancel")
    case.checkpoint("after-rewind")
    current = case.active_view(), case.source_rows(), case.pending_rows(), case.checkpoint_versions()
    # 保留旧执行原有的 ContextVar 绑定，模拟新 head 已生效后才抵达的图回调。
    late = asyncio.create_task(checkpoint(parent, "late-old-callback"), context=old_context)
    with pytest.raises(RuntimeError, match="写入窗口已经关闭"):
        await late
    assert (case.active_view(), case.source_rows(), case.pending_rows(), case.checkpoint_versions()) == current
    assert case.connection.execute("SELECT 1 FROM checkpoints WHERE checkpoint_id='late-old-callback'").fetchone() is None
    case.restart()
    with case.scope():
        head = case.saver.get_tuple({"configurable": {"thread_id": case.owner.thread_id, "checkpoint_ns": ""}})
    assert head.checkpoint["id"] == "after-rewind"
    assert case.snapshot(rebuilt).seal_binding.prefix.state.epoch.reason == EpochReason.REWIND


def test_rewind_reconciles_only_from_frozen_control_state(
    epoch_case, rebuild_reads, rebuild_state_scans,
):
    case = epoch_case
    second = case.advance()
    second_bytes = canonical_json_bytes(case.snapshot(second).to_dict())
    old_assembly_count = case.connection.execute("SELECT count(*) FROM context_assemblies").fetchone()
    old_item_count = case.connection.execute("SELECT count(*) FROM item_catalog").fetchone()
    case.rewind("checkpoint-first")
    target_view = case.active_view()
    (pending,) = case.pending_rows()
    assert pending[2:] == ("rewind", "pending", None)
    assert case.connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == old_assembly_count
    assert case.connection.execute("SELECT count(*) FROM item_catalog").fetchone() == old_item_count
    assert all(row[2] == row[3] and row[2].endswith(":1") for row in case.source_rows())
    assert case.snapshot(second).seal_binding.prefix.state.epoch.ordinal == 1
    rebuild_reads.clear()
    rebuild_state_scans.clear()
    rebuilt = case.prepare("rewind")
    assert len(rebuild_state_scans) == 1
    assert len(rebuild_reads) == 1
    assert rebuild_reads[0] is not None
    assert rebuild_reads[0].transition.transition_id == pending[0]
    snapshot = case.snapshot(rebuilt)
    assert snapshot.seal_binding.prefix.state.epoch.reason == EpochReason.REWIND
    assert snapshot.seal_binding.prefix.state.epoch.ordinal == 2
    assert snapshot.seal_binding.prefix.consumed_transition.transition_id == pending[0]
    assert snapshot.seal_binding.prefix.consumed_transition.consumed
    assert case.pending_rows()[0][3:] == ("consumed", snapshot.assembly_id)
    assert case.active_view() == target_view
    assert rebuilt["messages"][0] == SystemMessage(
        content=snapshot.seal_binding.root.content, id="root:" + snapshot.seal_binding.prefix.state.epoch.token,
        response_metadata={"context_source_protocol": 4},
    )
    assert parse_root_section(rebuilt["messages"][0].content, tag="context_sources")["sources"][0]["body"] == "基础规则第二版"
    assert isinstance(rebuilt["messages"][-1], HumanMessage)
    assert parse_root_section(rebuilt["messages"][-1].content, tag="context_sources")["sources"][0]["body"] == "v2\n"
    assert len([message for message in rebuilt["messages"] if isinstance(message, SystemMessage)]) == 1
    assert all(row[2] == row[3] and row[2].endswith(":2") for row in case.source_rows())
    assert case.publisher.reads == [RULES_URI, SKILL_URI]
    (skill_delta,) = tuple(
        delta for delta in case.manager._last_model_call_receipt.deltas
        if delta.source_id == "skill:debugging"
    )
    assert (skill_delta.kind, skill_delta.content) == ("rebuild", "v2\n")
    assert case.manager.prepare_pending() is None
    assert canonical_json_bytes(case.snapshot(second).to_dict()) == second_bytes


@pytest.mark.parametrize("tracking", ("tracked", "untracked"))
@pytest.mark.parametrize(("source_kind", "automatic"), (
    ("workspace_agents", True),
    ("csm_protocol", True),
    ("agent_instructions", True),
    ("runtime_identity", True),
    ("team_coordination_policy", True),
    ("todo-list", True),
    ("skill_catalog_metadata", True),
    ("filesystem-rules", True),
    ("compact-tool-usage", True),
    ("skill", False),
    ("workspace_rules", False),
))
def test_rewind_before_registration_preserves_only_automatic_source_tracking(
    epoch_case: EpochCase, source_kind: str, automatic: bool,
    tracking: ContextSourceTrackingStatus,
) -> None:
    case = epoch_case
    descriptor = ContextSourceDescriptor(
        source_id="late:source", source_kind=source_kind, name="late-source",
        description="目标 checkpoint 之后登记的来源", internal_locator="/绝不读取/late",
        resource_uri="backyard://workspace/test/resources/late", root_placement="root_eligible",
    )
    case.manager.register(descriptor, tracking_status="tracked")
    case.manager.observe(descriptor.source_id, "后来的正文", revision="late:1")
    if tracking == "untracked":
        registered = next(state for state in case.saver.load_context_source_control_states(case.owner)
                          if state.source_id == descriptor.source_id)
        commit_source_control(case.saver, ContextSourceControlMutation(
            operation="untrack", state=replace(registered, tracking_status="untracked"),
        ))
    assert case.connection.execute(
        "SELECT count(*) FROM checkpoint_context_source_entries WHERE checkpoint_id=? AND source_id=?",
        ("checkpoint-first", descriptor.source_id),
    ).fetchone() == (0,)
    before = canonical_json_bytes(case.snapshot(case.first).to_dict())
    case.rewind("checkpoint-first")
    state = next(state for state in case.saver.load_context_source_control_states(case.owner)
                 if state.source_id == descriptor.source_id)
    assert state.tracking_status == (tracking if automatic else "untracked")
    assert state.latest_revision is state.latest_visible_committed_revision is None
    assert state.selection_sequence == state.latest_visible_selection_sequence == 0
    assert canonical_json_bytes(case.snapshot(case.first).to_dict()) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ("rewind", "arewind"))
@pytest.mark.parametrize("restart", (False, True), ids=("resident", "cold"))
@pytest.mark.parametrize("epoch_case", (False,), indirect=True)
async def test_frozen_catalog_can_prepare_after_rewind_before_its_registration(
    epoch_case: EpochCase, restart: bool, entrypoint: str,
) -> None:
    case = epoch_case
    binding = SkillCatalogBinding(
        "catalog-only", "resource:catalog-only", "entry:catalog-only",
        "backyard://workspace/test/skills/catalog-only/SKILL.md", "body:1",
        "目录说明不应激活此正文", description="回退前的目录说明",
    )
    tools = ToolSetSnapshot(selection_revision=sha256_jcs({"skill_load": True}), policy_keys=("skill_catalog",),
        tools=({"type": "function", "function": {"name": "skill_load", "description": "加载 Skill",
                "parameters": {"type": "object", "properties": {}}}},))
    install_frozen_skill_catalog(case.manager, SkillCatalogActivationSnapshot(
        "catalog:1", {binding.name: binding},
    ), include_instructions=True, pending_catalog=None)
    prepared = case.prepare("late-catalog", supplier=lambda: tools)
    original = canonical_json_bytes(case.snapshot(prepared).to_dict())
    assert case.connection.execute(
        "SELECT count(*) FROM checkpoint_context_source_entries WHERE checkpoint_id=? AND source_id=?",
        ("checkpoint-first", "instruction:skill-catalog"),
    ).fetchone() == (0,)

    if entrypoint == "arewind":
        with case.scope():
            case.config = await case.saver.arewind(case.config, checkpoint_id="checkpoint-first")
    else:
        case.rewind("checkpoint-first")
    if restart:
        case.restart()
    current = replace(binding, description="本次冻结的目录说明")
    install_frozen_skill_catalog(case.manager, SkillCatalogActivationSnapshot(
        "catalog:2", {current.name: current},
    ), include_instructions=True, pending_catalog=None)
    rebuilt = case.snapshot(case.prepare("regenerated-catalog", supplier=lambda: tools))
    assert rebuilt.seal_binding is not None
    root = rebuilt.seal_binding.root
    assert rebuilt.seal_binding.prefix.state.epoch.reason == EpochReason.REWIND
    assert root is not None
    (catalog,) = tuple(block for block in parse_source_blocks(
        root.content, expected_version=root.source_protocol,
    ) if block.source_identity == "instruction:skill-catalog")
    assert catalog.source_tracking_at_seal == "tracked"
    assert isinstance(catalog.body, str)
    assert "本次冻结的目录说明" in catalog.body
    assert "回退前的目录说明" not in catalog.body
    assert "目录说明不应激活此正文" not in catalog.body
    assert canonical_json_bytes(case.snapshot(prepared).to_dict()) == original
    assert case.pending_rows()[0][3:] == ("consumed", rebuilt.assembly_id)
    assert case.manager.prepare_pending() is None


def test_rebuild_rejects_state_header_mismatch_without_committing(epoch_case, monkeypatch):
    case = epoch_case
    before = tuple(case.connection.iterdump())
    jsonl = case.saver._storage.storage.jsonl_path(case.owner.session_id, thread_id=case.owner.thread_id)
    before_jsonl = jsonl.read_bytes()
    consume = case.saver.consume_mutation_intent

    def mismatch(intent, connection=None):
        assert isinstance(intent, RebuildContextEpochIntent)
        return consume(replace(intent, state_header_checkpoint_id="checkpoint-mismatched"), connection)

    monkeypatch.setattr(case.saver, "consume_mutation_intent", mismatch)
    with pytest.raises(RuntimeError, match="epoch-rebuild-control-conflict"):
        case.rewind("checkpoint-first")
    assert tuple(case.connection.iterdump()) == before
    assert jsonl.read_bytes() == before_jsonl


@pytest.mark.parametrize("boundary", ("rewind", "compaction"))
@pytest.mark.asyncio
async def test_real_rebuild_intent_uses_boundary_transaction_and_rolls_back_before_retry(
    epoch_case, monkeypatch, boundary, compaction_summary_model,
):
    case = epoch_case
    candidate = None
    if boundary == "compaction":
        candidate, _result = await case.prepare_compaction("typed-compaction", compaction_summary_model)
    before = tuple(case.connection.iterdump())
    jsonl = case.saver._storage.storage.jsonl_path(case.owner.session_id, thread_id=case.owner.thread_id)
    before_jsonl = jsonl.read_bytes()
    before_facades = tuple(
        (owner, facade.consumed_keys) for owner, facade in case.saver._mutation_intent_facades.items()
    )
    receipts = []
    consume = case.saver.consume_mutation_intent
    fail = True

    def observe(intent, connection=None):
        if not isinstance(intent, RebuildContextEpochIntent):
            return consume(intent, connection)
        assert isinstance(connection, sqlite3.Connection) and connection.in_transaction
        assert intent.owner == MutationIntentOwner(case.owner.session_id, case.owner.thread_id)
        assert intent.checkpoint_ns == ""
        assert connection.execute(
            "SELECT history_view_revision, last_control_sequence FROM database_meta"
        ).fetchone() == (intent.view_revision, intent.control_revision)
        assert connection.execute(
            "SELECT view_id, branch_id FROM context_views WHERE view_id=?", (intent.target_view_id,),
        ).fetchone()[0] == intent.target_view_id
        consume(intent, connection)
        receipts.append(intent)
        assert connection.execute(
            "SELECT source_checkpoint_id, target_view_id, reason, status FROM context_epoch_transitions "
            "WHERE target_view_id=?", (intent.target_view_id,),
        ).fetchone() == (
            intent.source_checkpoint_id, intent.target_view_id, boundary, "pending",
        )
        if fail:
            raise RuntimeError("injected typed rebuild boundary failure")

    async def rebuild():
        if boundary == "rewind":
            case.rewind("checkpoint-first")
        else:
            case.adopt_compaction(candidate)

    monkeypatch.setattr(case.saver, "consume_mutation_intent", observe)
    with pytest.raises(RuntimeError, match="injected typed rebuild"):
        await rebuild()
    assert len(receipts) == 1
    assert tuple(case.connection.iterdump()) == before
    assert jsonl.read_bytes() == before_jsonl
    assert tuple(
        (owner, facade.consumed_keys) for owner, facade in case.saver._mutation_intent_facades.items()
    ) == before_facades
    fail = False
    await rebuild()
    assert len(receipts) == 2
    intent = receipts[-1]
    assert case.pending_rows()[0][1:4] == (intent.target_view_id, boundary, "pending")
    case.restart()
    rebuilt = case.snapshot(case.prepare("typed-rebuild:" + boundary))
    assert case.pending_rows()[0][3:] == ("consumed", rebuilt.assembly_id)
    assert rebuilt.seal_binding.prefix.state.epoch.ordinal == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ("rewind", "arewind"))
@pytest.mark.parametrize("target_status", ("missing", "pruned"))
async def test_explicit_rewind_target_refusal_keeps_storage_and_runtime_before_valid_retry(
    epoch_case, monkeypatch, entrypoint, target_status,
):
    case = epoch_case
    case.advance()
    target = "checkpoint-unavailable"
    if target_status == "pruned":
        case.checkpoint(target)
    case.checkpoint("checkpoint-current")
    if target_status == "pruned":
        assert case.connection.execute(
            "UPDATE checkpoints SET status='pruned' WHERE checkpoint_id=?", (target,),
        ).rowcount == 1
        case.connection.commit()
    before = tuple(case.connection.iterdump())
    jsonl = case.saver._storage.storage.jsonl_path(case.owner.session_id, thread_id=case.owner.thread_id)
    before_jsonl = jsonl.read_bytes()
    before_view, before_config = case.active_view(), deepcopy(case.config)
    cache_names = (
        "_context_reconciliations", "_pending_sealed_dispatches",
        "_request_only_content", "_plan_request_content",
    )
    before_caches = tuple(deepcopy(getattr(case.saver, name)) for name in cache_names)
    before_facades = tuple(
        (owner, facade, facade.consumed_keys)
        for owner, facade in case.saver._mutation_intent_facades.items()
    )
    before_receipt = case.manager._last_model_call_receipt
    before_pending = case.manager.prepare_pending()
    before_reads = tuple(case.publisher.reads)
    intents = []
    consume = case.saver.consume_mutation_intent

    def observe(intent, connection=None):
        intents.append(intent)
        return consume(intent, connection)

    monkeypatch.setattr(case.saver, "consume_mutation_intent", observe)
    with case.scope(), pytest.raises(KeyError, match="context-boundary-checkpoint-unavailable") as error:
        if entrypoint == "rewind":
            case.saver.rewind(case.config, checkpoint_id=target)
        else:
            await case.saver.arewind(case.config, checkpoint_id=target)
    assert target in str(error.value)
    assert case.owner.session_id in str(error.value)
    assert case.owner.thread_id in str(error.value)
    assert "checkpoint_ns=''" in str(error.value)
    assert tuple(case.connection.iterdump()) == before
    assert jsonl.read_bytes() == before_jsonl
    assert case.active_view() == before_view
    assert case.config == before_config
    assert tuple(getattr(case.saver, name) for name in cache_names) == before_caches
    assert tuple(
        (owner, facade, facade.consumed_keys)
        for owner, facade in case.saver._mutation_intent_facades.items()
    ) == before_facades
    assert case.manager._last_model_call_receipt == before_receipt
    assert case.manager.prepare_pending() == before_pending
    assert tuple(case.publisher.reads) == before_reads
    assert intents == []
    with case.scope():
        if entrypoint == "rewind":
            case.config = case.saver.rewind(case.config, checkpoint_id="checkpoint-first")
        else:
            case.config = await case.saver.arewind(case.config, checkpoint_id="checkpoint-first")
    assert case.config == {"configurable": {"thread_id": case.owner.thread_id, "checkpoint_ns": ""}}
    assert case.active_view() != before_view
    (intent,) = intents
    assert isinstance(intent, RebuildContextEpochIntent)
    assert intent.owner == MutationIntentOwner(case.owner.session_id, case.owner.thread_id)
    assert (intent.checkpoint_ns, intent.source_checkpoint_id, intent.target_view_id) == (
        "", "checkpoint-first", case.active_view(),
    )
    assert case.connection.execute(
        "SELECT checkpoint_ns, source_checkpoint_id, target_view_id, reason, control_sequence, status "
        "FROM context_epoch_transitions WHERE target_view_id=?", (intent.target_view_id,),
    ).fetchone() == ("", "checkpoint-first", intent.target_view_id, "rewind", intent.control_revision, "pending")
    assert case.connection.execute(
        "SELECT history_view_revision, last_control_sequence FROM database_meta"
    ).fetchone() == (intent.view_revision, intent.control_revision)
    case.restart()
    rebuilt = case.snapshot(case.prepare("valid-rewind-after-refusal"))
    assert rebuilt.seal_binding.prefix.state.epoch.reason == EpochReason.REWIND
    assert rebuilt.seal_binding.prefix.state.epoch.ordinal == 2
    assert case.pending_rows()[0][3:] == ("consumed", rebuilt.assembly_id)


def test_source_failure_keeps_view_pending_versions_and_retry_is_atomic(epoch_case, rebuild_reads):
    case = epoch_case
    second = case.advance()
    old_snapshot = canonical_json_bytes(case.snapshot(second).to_dict())
    case.rewind("checkpoint-first")
    # activation 是 seal 的已提交前置；原子性基线从冻结完成后开始。
    with case.scope():
        case.activation(case.saver, plan_creation_idempotency_key="epoch-create:retry")
    before, pending, view = case.source_rows(), case.pending_rows(), case.active_view()
    selected, dispatch, versions = case.selected_rows(), case.dispatch_rows(), case.checkpoint_versions()
    before_items = case.connection.execute("SELECT item_id, item_sequence, jsonl_offset, jsonl_length FROM item_catalog ORDER BY item_sequence").fetchall()
    before_details = case.connection.execute("SELECT assembly_id, detail_ref FROM context_assemblies ORDER BY rowid").fetchall()
    def detail_payloads():
        return case.connection.execute(
            "SELECT detail_ref,payload FROM context_plan_details ORDER BY detail_ref"
        ).fetchall()

    before_detail_payloads = detail_payloads()
    # prepare 可登记新 unsealed draft；既有 registry 的完整行及 seal 游标不能改变。
    plan_ids = tuple(row[0] for row in case.connection.execute(
        "SELECT plan_id FROM context_plans ORDER BY plan_id"
    ).fetchall())
    placeholders = ",".join("?" for _ in plan_ids)
    contribution_ids = tuple(row[0] for row in case.connection.execute(
        "SELECT contribution_id FROM context_contributions ORDER BY contribution_id"
    ).fetchall())
    contribution_placeholders = ",".join("?" for _ in contribution_ids)
    next_source_ordinal = case.connection.execute(
        "SELECT max(source_ordinal) + 1 FROM context_contributions"
    ).fetchone()[0]
    frozen = case.manager.prepare_pending()
    expected_drafts = {source_delta_id(delta): delta for delta in frozen.deltas}
    state_revisions = {row[0]: row[4] for row in case.source_rows()}
    assert set(expected_drafts) == {
        f"source-update:workspace:rules:rules:2:rebuild:0:{state_revisions['workspace:rules']}",
        f"source-update:skill:debugging:skill:2:rebuild:0:{state_revisions['skill:debugging']}",
    }
    seal_queries = (
        ("SELECT * FROM item_catalog ORDER BY item_sequence", ()),
        ("SELECT * FROM item_projections ORDER BY item_sequence", ()),
        ("SELECT * FROM context_plan_details ORDER BY detail_ref", ()),
        ((f"SELECT * FROM context_contributions WHERE contribution_id IN ({contribution_placeholders}) "
          "ORDER BY assembly_id, contribution_id"), contribution_ids),
        ("SELECT * FROM storage_commits ORDER BY commit_id", ()),
        ("SELECT * FROM database_meta ORDER BY singleton_id", ()),
        ("SELECT * FROM model_calls ORDER BY model_call_id", ()),
        (f"SELECT * FROM context_plans WHERE plan_id IN ({placeholders}) ORDER BY plan_id", plan_ids),
    )
    before_seal_facts = tuple(case.connection.execute(query, params).fetchall() for query, params in seal_queries)
    case.connection.execute(
        "CREATE TRIGGER refuse_restored_source BEFORE UPDATE ON context_source_control_states "
        "WHEN NEW.source_id='skill:debugging' BEGIN SELECT RAISE(ABORT, 'injected source failure'); END"
    )
    case.connection.commit()
    rebuild_reads.clear()
    with pytest.raises(sqlite3.IntegrityError, match="injected source failure"):
        case.prepare("retry", exact_replay=True)
    assert len(rebuild_reads) == 1 and rebuild_reads[0] is not None
    assert case.source_rows() == before
    assert case.pending_rows() == pending
    assert case.active_view() == view
    assert case.connection.execute("SELECT item_id, item_sequence, jsonl_offset, jsonl_length FROM item_catalog ORDER BY item_sequence").fetchall() == before_items
    assert case.connection.execute("SELECT assembly_id, detail_ref FROM context_assemblies ORDER BY rowid").fetchall() == before_details
    assert case.connection.execute("SELECT plan_state, assembly_id FROM context_plans WHERE plan_id LIKE 'plan-prepared:%' ORDER BY rowid DESC LIMIT 1").fetchone() == ("unsealed", None)
    assert case.selected_rows() == selected
    assert case.dispatch_rows() == dispatch
    assert case.checkpoint_versions() == versions
    assert canonical_json_bytes(case.snapshot(second).to_dict()) == old_snapshot
    assert tuple(case.connection.execute(query, params).fetchall() for query, params in seal_queries) == before_seal_facts
    assert detail_payloads() == before_detail_payloads
    new_contributions = case.connection.execute(
        f"SELECT * FROM context_contributions WHERE contribution_id NOT IN ({contribution_placeholders}) "
        "ORDER BY source_ordinal", contribution_ids,
    ).fetchall()
    assert len(new_contributions) == 2
    for ordinal, row in enumerate(new_contributions, next_source_ordinal):
        delta = expected_drafts[row[0]]
        assert row[:14] == (
            row[0], delta.source_kind, delta.revision,
            contribution_content_hash("notice", delta.content),
            payload_content_length("structured_content", delta.content),
            1, "notice", "internal", "public", None, None,
            ordinal, "direct", "immutable",
        )
        assert json.loads(row[14]) == {
            "root_placement": {"workspace:rules": "root_eligible", "skill:debugging": "tail_only"}[delta.source_id],
            "source_binding": SourceBinding(source_ref=delta.source_id).to_dict(),
            "extensions": {},
        }
        assert isinstance(row[15], str) and row[15]
        assert case.connection.execute(
            "SELECT assembly_id FROM context_assembly_contributions WHERE contribution_id=?", (row[0],),
        ).fetchall() == []
    new_plans = case.connection.execute(
        f"SELECT plan_id, plan_state, assembly_id, seal_idempotency_key, seal_hash, seal_input_hash "
        f"FROM context_plans WHERE plan_id NOT IN ({placeholders}) ORDER BY plan_id", plan_ids,
    ).fetchall()
    assert len(new_plans) == 1
    assert new_plans[0][1:] == ("unsealed", None, None, None, None)
    new_registration = case.saver.get_context_plan_registration(
        case.owner.session_id, thread_id=case.owner.thread_id, plan_id=new_plans[0][0],
    )
    assert new_registration.plan_state == "unsealed" and new_registration.assembly_id is None
    case.connection.execute("DROP TRIGGER refuse_restored_source")
    case.connection.commit()
    rebuild_reads.clear()
    rebuilt = case.prepare("retry", exact_replay=True)
    assert len(rebuild_reads) == 1 and rebuild_reads[0] is not None
    snapshot = case.snapshot(rebuilt)
    assert snapshot.seal_binding.prefix.state.epoch.ordinal == 2
    after = case.source_rows()

    def refuse_desired(*_args):
        pytest.fail("sealed attempt retry 不得重新冻结 source/ToolSet")

    case.manager.bind_published_revision_supplier(refuse_desired)
    retry = case.prepare("retry", supplier=refuse_desired, exact_replay=True)
    assert retry["assembly_id"] == rebuilt["assembly_id"]
    assert retry["messages"] == rebuilt["messages"]
    assert case.source_rows() == after
    assert len(case.pending_rows()) == 1
    assert case.pending_rows()[0][3:] == ("consumed", snapshot.assembly_id)


def test_restart_consumes_pending_and_sealed_retry_never_reads_live_snapshot(epoch_case, rebuild_reads, monkeypatch):
    case = epoch_case
    case.advance()
    case.rewind("checkpoint-first")
    pending = case.pending_rows()
    case.restart()
    rebuild_reads.clear()
    rebuilt = case.prepare("restart", exact_replay=True)
    assert len(rebuild_reads) == 1
    assert rebuild_reads[0] is not None
    assert rebuild_reads[0].transition.transition_id == pending[0][0]
    snapshot_bytes = canonical_json_bytes(case.snapshot(rebuilt).to_dict())
    assert case.pending_rows()[0][0] == pending[0][0]
    assert case.pending_rows()[0][3] == "consumed"
    case.restart()

    def refuse_desired(*_args, **_kwargs):
        pytest.fail("重启 sealed retry 必须复用持久 binding 和旧 request bytes")

    case.manager.bind_published_revision_supplier(refuse_desired)
    monkeypatch.setattr(case.saver, "load_context_source_rebuild_state", refuse_desired)
    monkeypatch.setattr(case.manager, "prepare_sources", refuse_desired)
    retry = case.prepare("restart", supplier=refuse_desired, exact_replay=True)
    assert retry["assembly_id"] == rebuilt["assembly_id"]
    assert retry["messages"] == rebuilt["messages"]
    assert canonical_json_bytes(case.snapshot(retry).to_dict()) == snapshot_bytes


def test_unavailable_published_source_retains_committed_rewind_without_dispatch(epoch_case):
    case = epoch_case
    case.advance()
    case.rewind("checkpoint-first")
    before, pending, view = case.source_rows(), case.pending_rows(), case.active_view()
    selected, dispatch, versions = case.selected_rows(), case.dispatch_rows(), case.checkpoint_versions()
    assemblies = case.connection.execute("SELECT assembly_id FROM context_assemblies ORDER BY rowid").fetchall()
    case.publisher.publish(SKILL_URI, "skill:2", SKILL_FRONTMATTER + "v2\n", available=False)
    with pytest.raises(RuntimeError, match="tracked-source-unavailable"):
        case.prepare("unavailable")
    assert case.source_rows() == before
    assert case.pending_rows() == pending
    assert case.active_view() == view
    assert case.connection.execute("SELECT assembly_id FROM context_assemblies ORDER BY rowid").fetchall() == assemblies
    assert case.selected_rows() == selected
    assert case.dispatch_rows() == dispatch
    assert case.checkpoint_versions() == versions


def test_snapshot_activation_after_cutoff_is_not_restored_or_refrozen(epoch_case):
    case = epoch_case
    binding = case.load_snapshot()
    visible = case.prepare("snapshot-after-cutoff")
    assert parse_root_section(visible["messages"][-1].content, tag="context_sources")["sources"][0]["body"] == binding.body
    old_bytes = canonical_json_bytes(case.snapshot(visible).to_dict())
    case.rewind("checkpoint-first")
    rebuilt = case.prepare("without-post-cutoff-snapshot")
    assert all(message.content != binding.body for message in rebuilt["messages"])
    assert all(source.source_id != "skill:one-shot" for source in case.snapshot(rebuilt).seal_binding.source_revisions)
    assert {row[0]: row[1:4] for row in case.source_rows()}["skill:one-shot"] == ("untracked", None, None)
    assert binding.display_uri not in case.publisher.reads
    assert case.manager.prepare_pending() is None
    assert canonical_json_bytes(case.snapshot(visible).to_dict()) == old_bytes


def test_same_checkpoint_earlier_user_anchor_removes_snapshot_after_restart(epoch_case):
    case = epoch_case
    binding = case.load_snapshot()
    visible = case.prepare("snapshot-before-same-checkpoint-cut")
    original = case.snapshot(visible)
    assert parse_root_section(visible["messages"][-1].content, tag="context_sources")["sources"][0]["body"] == binding.body
    (original_ref, original_block), = (
        (ref, block) for frame in original.seal_binding.prefix.state.frames if frame.role == "user" and frame.source_protocol is not None
        for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
        if ref.source_identity == "skill:one-shot"
    )
    assert (original_block.body, original_ref.source_revision) == (
        binding.body, binding.activation_revision,
    )
    old_bytes = canonical_json_bytes(original.to_dict())
    checkpoint_id = "checkpoint-snapshot-later-than-user-anchor"
    case.checkpoint(
        checkpoint_id,
        messages=[case.user, AIMessage(content="snapshot 后的真实回答", id="snapshot-after-user")],
    )
    assert case.connection.execute(
        "SELECT source_assembly_id FROM checkpoint_context_source_snapshots WHERE checkpoint_id=?",
        (checkpoint_id,),
    ).fetchone() == (original.assembly_id,)
    case.rewind(checkpoint_id, anchor=case.user.id)
    (pending,) = case.pending_rows()
    assert pending[2:] == ("rewind", "pending", None)
    root_item = case.accepted["root_input_item_id"]
    assert case.connection.execute(
        "SELECT source_checkpoint_id,canonical_cut_kind,canonical_cut_item_id "
        "FROM context_epoch_transitions WHERE transition_id=?",
        (pending[0],),
    ).fetchone() == (checkpoint_id, "after_canonical", root_item)
    control = json.loads(case.connection.execute(
        "SELECT payload_json FROM control_events WHERE control_kind='rewind' ORDER BY control_sequence DESC LIMIT 1"
    ).fetchone()[0])
    assert control["source_checkpoint_id"] == checkpoint_id
    assert control["source_anchor"] == case.user.id
    assert control["source_item_id"] == root_item
    assert case.connection.execute(
        "SELECT message_id FROM messages WHERE message_sequence=?",
        (control["cutoff_message_sequence"],),
    ).fetchone() == (case.user.id,)
    case.publisher.publish(binding.display_uri, "snapshot:wrong", "不得读取的当前正文", available=False)
    case.publisher.reads.clear()
    case.restart()
    rebuilt = case.prepare("snapshot-excluded-by-same-checkpoint-anchor")
    snapshot = case.snapshot(rebuilt)
    assert all(message.content != binding.body for message in rebuilt["messages"])
    assert all(
        ref.source_identity != "skill:one-shot"
        for frame in snapshot.seal_binding.prefix.state.frames for ref in frame.item_refs
    )
    assert all(source.source_id != "skill:one-shot" for source in snapshot.seal_binding.source_revisions)
    assert snapshot.seal_binding.prefix.state.epoch.reason == EpochReason.REWIND
    assert snapshot.seal_binding.prefix.state.epoch.ordinal == original.seal_binding.prefix.state.epoch.ordinal + 1
    assert case.pending_rows()[0][3:] == ("consumed", snapshot.assembly_id)
    assert {row[0]: row[1] for row in case.source_rows()}["skill:one-shot"] == "untracked"
    assert case.publisher.reads == [RULES_URI, SKILL_URI]
    assert binding.display_uri not in case.publisher.reads
    assert case.manager.prepare_pending() is None
    assert canonical_json_bytes(case.snapshot(visible).to_dict()) == old_bytes


@pytest.mark.parametrize("cut", ("inclusive", "before", "complete"))
def test_promoted_snapshot_root_preserves_activation_frontier_through_actual_rewind(epoch_case, cut):
    case = epoch_case
    binding = case.load_snapshot(root_eligible=True)
    visible = case.prepare("root-snapshot-activation")
    activated = case.snapshot(visible)
    (activation_frame, activation_ref, activation_block), = (
        (frame, ref, block) for frame in activated.seal_binding.prefix.state.frames if frame.role == "user" and frame.source_protocol is not None
        for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
        if ref.source_identity == "skill:one-shot"
    )
    assert (activation_frame.role, activation_block.body, activation_ref.source_revision) == (
        "user", binding.body, binding.activation_revision,
    )
    activation_frontier = case.connection.execute(
        "SELECT ref_id, source_revision, source_cut_position_kind, source_cut_item_id "
        "FROM context_assembly_selections WHERE assembly_id=? AND ref_id=?",
        (activated.assembly_id, activation_ref.ref_id),
    ).fetchone()
    assert activation_frontier == (
        activation_ref.ref_id, binding.activation_revision,
        "after_canonical", case.accepted["root_input_item_id"],
    )
    messages = [case.user, AIMessage(content="source 注入后的真实 canonical 回答", id="snapshot-root-later-answer")]
    case.checkpoint("checkpoint-before-root-promotion", messages=messages)
    tools = ToolSetSnapshot(
        selection_revision=sha256_jcs({"epoch_marker": True}),
        tools=({"type": "function", "function": {
            "name": "epoch_marker", "description": "触发合法工具集边界",
            "parameters": {"type": "object", "properties": {}},
        }},),
    )
    promoted = case.prepare("root-snapshot-promoted", supplier=lambda: tools)
    promoted_snapshot = case.snapshot(promoted)
    assert promoted_snapshot.seal_binding.prefix.state.epoch.reason == EpochReason.TOOLSET_CHANGED
    assert promoted_snapshot.seal_binding.prefix.state.epoch.ordinal == activated.seal_binding.prefix.state.epoch.ordinal + 1
    assert [block["body"] for block in parse_root_section(promoted["messages"][0].content, tag="context_sources")["sources"]
            if block["source_identity"] == "skill:one-shot"] == [binding.body]
    assert all(ref.source_identity != "skill:one-shot"
               for frame in promoted_snapshot.seal_binding.prefix.state.frames if frame.role == "user"
               for ref in frame.item_refs)
    (provenance,) = tuple(
        source for source in promoted_snapshot.seal_binding.root.sources
        if source.source_identity == "skill:one-shot"
    )
    assert provenance.revision == binding.activation_revision
    contribution = next(
        source for source in promoted_snapshot.contributions
        if source.source_binding is not None and source.source_binding.source_ref == "skill:one-shot"
    )
    (root_entry,) = tuple(
        entry for entry in promoted_snapshot.selection
        if entry.included and entry.contribution_id == contribution.contribution_id
    )
    assert root_entry.ref.ref_id != activation_ref.ref_id
    assert case.connection.execute(
        "SELECT source_revision, source_cut_position_kind, source_cut_item_id "
        "FROM context_assembly_selections WHERE assembly_id=? AND ref_id=?",
        (promoted_snapshot.assembly_id, root_entry.ref.ref_id),
    ).fetchone() == activation_frontier[1:]
    immutable = tuple(canonical_json_bytes(value.to_dict()) for value in (activated, promoted_snapshot))
    checkpoint = "checkpoint-promoted-snapshot-root"
    case.checkpoint(checkpoint, messages=messages)
    case.rewind(
        checkpoint, anchor=None if cut == "complete" else case.user.id,
        anchor_mode="before" if cut == "before" else "inclusive",
    )
    (pending,) = case.pending_rows()
    assert case.connection.execute(
        "SELECT canonical_cut_kind, canonical_cut_item_id FROM context_epoch_transitions WHERE transition_id=?",
        (pending[0],),
    ).fetchone() == (
        ("complete", None) if cut == "complete" else
        ("before_canonical" if cut == "before" else "after_canonical", case.accepted["root_input_item_id"])
    )
    case.publisher.publish(binding.display_uri, "snapshot:wrong", "不得读取的当前正文", available=False)
    case.publisher.reads.clear()
    case.restart()
    rebuilt = case.prepare("root-snapshot-rewind:" + cut, supplier=lambda: tools)
    snapshot = case.snapshot(rebuilt)
    sources = {source.source_identity: source.revision for source in snapshot.seal_binding.root.sources}
    assert ("skill:one-shot" in sources) == (cut == "complete")
    if cut == "complete":
        assert sources["skill:one-shot"] == binding.activation_revision
        assert [block["body"] for block in parse_root_section(rebuilt["messages"][0].content, tag="context_sources")["sources"]
                if block["source_identity"] == "skill:one-shot"] == [binding.body]
    else:
        assert all(binding.body not in message.content for message in rebuilt["messages"])
    assert {source.source_id: source.revision for source in snapshot.seal_binding.source_revisions} == {
        "workspace:rules": "rules:1", "skill:debugging": "skill:1",
    }
    assert sources["workspace:rules"] == "rules:1"
    assert any(ref.source_identity == "skill:debugging" for frame in snapshot.seal_binding.prefix.state.frames for ref in frame.item_refs)
    assert snapshot.seal_binding.prefix.state.epoch.reason == EpochReason.REWIND
    assert snapshot.seal_binding.prefix.state.epoch.ordinal == promoted_snapshot.seal_binding.prefix.state.epoch.ordinal + 1
    assert snapshot.seal_binding.prefix.consumed_transition.transition_id == pending[0]
    assert case.pending_rows()[-1][3:] == ("consumed", snapshot.assembly_id)
    assert case.publisher.reads == [RULES_URI, SKILL_URI]
    assert binding.display_uri not in case.publisher.reads
    assert case.manager.prepare_pending() is None
    assert tuple(canonical_json_bytes(case.snapshot(value).to_dict()) for value in (visible, promoted)) == immutable


@pytest.mark.parametrize("boundary", ("rewind", "compaction"))
@pytest.mark.asyncio
async def test_visible_snapshot_is_carried_from_committed_detail_after_restart(
    epoch_case, boundary, compaction_summary_model,
):
    case = epoch_case
    binding = case.load_snapshot()
    visible = case.prepare("snapshot-before-cutoff")
    old_bytes = canonical_json_bytes(case.snapshot(visible).to_dict())
    old_epoch = case.snapshot(visible).seal_binding.prefix.state.epoch.ordinal
    case.checkpoint("checkpoint-snapshot-visible")
    if boundary == "rewind":
        case.rewind("checkpoint-snapshot-visible")
    else:
        await case.compact("snapshot-compacted", compaction_summary_model)
    (pending,) = case.pending_rows()
    assert pending[2:] == (boundary, "pending", None)
    case.publisher.publish(binding.display_uri, "snapshot:wrong", "不得读取的当前正文", available=False)
    case.publisher.reads.clear()
    case.restart()
    rebuilt = case.prepare("carried-snapshot:" + boundary)
    snapshot = case.snapshot(rebuilt)
    assert snapshot.assembly_id != visible["assembly_id"]
    assert snapshot.seal_binding.prefix.state.epoch.reason == EpochReason(boundary)
    assert snapshot.seal_binding.prefix.state.epoch.ordinal == old_epoch + 1
    assert snapshot.seal_binding.prefix.consumed_transition.transition_id == pending[0]
    assert snapshot.seal_binding.prefix.consumed_transition.consumed
    assert case.pending_rows()[0][3:] == ("consumed", snapshot.assembly_id)
    (ref, block), = ((ref, block) for frame in snapshot.seal_binding.prefix.state.frames if frame.role == "user" and frame.source_protocol is not None
                    for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
                    if ref.source_identity == "skill:one-shot")
    assert (block.body, ref.source_revision) == (binding.body, binding.activation_revision)
    assert all(source.source_id != "skill:one-shot" for source in snapshot.seal_binding.source_revisions)
    assert {row[0]: row[1:4] for row in case.source_rows()}["skill:one-shot"] == ("untracked", "snapshot:1", "snapshot:1")
    assert case.publisher.reads == [RULES_URI, SKILL_URI]
    assert case.manager.prepare_pending() is None
    assert canonical_json_bytes(case.snapshot(visible).to_dict()) == old_bytes


def test_rewind_reprojects_only_retained_member_at_original_position(epoch_case):
    case = epoch_case
    binding = case.load_snapshot()
    case.publisher.publish(RULES_URI, "rules:2", "已被替代的规则")
    case.manager.observe("workspace:rules", "已被替代的规则", revision="rules:2")
    prepared = case.prepare("mixed-source-frame")
    grouped = case.snapshot(prepared)
    old = grouped.seal_binding.prefix.state.frames[-1]
    assert {ref.source_identity for ref in old.item_refs} == {"skill:one-shot", "workspace:rules"}
    frozen = canonical_json_bytes(grouped.to_dict())
    answer = AIMessage(content="看到聚合来源后的回答", id="after-source-group")
    case.checkpoint("after-mixed-source", messages=[case.user, answer])
    case.rewind("after-mixed-source", anchor=answer.id)
    case.publisher.publish(RULES_URI, "rules:3", "当前生效的规则")
    case.publisher.publish(binding.display_uri, "wrong", "不应重新读取的内容", available=False)
    case.restart()
    result = case.prepare("mixed-source-rebuild")
    rebuilt = case.snapshot(result)
    frames = rebuilt.seal_binding.prefix.state.frames
    (retained,) = (frame for frame in frames if any(
        ref.source_identity == "skill:one-shot" for ref in frame.item_refs
    ))
    assert retained.item_refs == tuple(ref for ref in old.item_refs if ref.source_identity == "skill:one-shot")
    assert [block.body for block in parse_source_blocks(retained.content)] == [binding.body]
    assert retained.ordinal < next(frame.ordinal for frame in frames if frame.role == "assistant")
    assert all(ref.source_revision != "rules:2" for frame in frames for ref in frame.item_refs)
    assert {source.source_id: source.revision for source in rebuilt.seal_binding.source_revisions} == {
        "workspace:rules": "rules:3", "skill:debugging": "skill:1",
    }
    assert canonical_json_bytes(case.snapshot(prepared).to_dict()) == frozen


@pytest.mark.parametrize("mode", ("inclusive", "before"))
def test_earlier_anchor_retains_only_first_untracked_revision_and_visible_control_baseline(epoch_case, mode):
    case = epoch_case
    first = case.snapshot(case.first)
    (first_frame, first_ref), = tuple(
        (frame, ref) for frame in first.seal_binding.prefix.state.frames for ref in frame.item_refs
        if ref.source_identity == "skill:debugging"
    )
    answer = AIMessage(content=[
        {"type": "reasoning", "reasoning": "第一版来源的思考块"},
        "第一版来源之后的真实 canonical 回答 B",
    ], id="source-revision-answer-b")
    case.checkpoint("checkpoint-between-source-revisions", messages=[case.user, answer])
    second = case.advance()
    second_snapshot = case.snapshot(second)
    (_second_frame, second_ref), = tuple(
        (frame, ref) for frame in second_snapshot.seal_binding.prefix.state.frames for ref in frame.item_refs
        if ref.source_identity == "skill:debugging" and ref.source_revision == "skill:2"
    )
    assert first_ref.source_revision == "skill:1"
    assert first_ref.ref_id != second_ref.ref_id
    (answer_item,) = case.connection.execute(
        "SELECT item_id FROM item_catalog WHERE "
        "json_extract(projection_manifest_json, '$.projection_identity.projection_message_id')=?",
        (answer.id,),
    ).fetchone()
    answer_group = [item for item, in case.connection.execute(
        "SELECT item_id FROM item_catalog WHERE message_group_id=(SELECT message_group_id FROM item_catalog WHERE item_id=?) "
        "ORDER BY item_sequence", (answer_item,),
    )]
    assert len(answer_group) == 2 and answer_group[-1] == answer_item
    assert case.connection.execute(
        "SELECT ref_id, source_revision, source_cut_position_kind, source_cut_item_id "
        "FROM context_assembly_selections WHERE assembly_id=? AND ref_id IN (?, ?) ORDER BY plan_ordinal",
        (second_snapshot.assembly_id, first_ref.ref_id, second_ref.ref_id),
    ).fetchall() == [
        (first_ref.ref_id, "skill:1", "after_canonical", case.accepted["root_input_item_id"]),
        (second_ref.ref_id, "skill:2", "after_canonical", answer_item),
    ]
    assert case.manager.load_skill("debugging", mode="untrack").tracked is False
    checkpoint = "checkpoint-after-both-source-revisions"
    case.checkpoint(checkpoint, messages=[
        case.user, answer, AIMessage(content="第二版来源后的真实 canonical 回答 C", id="source-revision-answer-c"),
    ])
    assert {row[0]: row[1:4] for row in case.source_rows()}["skill:debugging"] == (
        "untracked", "skill:2", "skill:2",
    )
    checkpoint_control = case.connection.execute(
        "SELECT tracking_status, latest_visible_committed_revision, latest_revision "
        "FROM checkpoint_context_source_entries WHERE checkpoint_id=? AND source_id='skill:debugging'",
        (checkpoint,),
    ).fetchone()
    assert checkpoint_control == ("untracked", "skill:2", "skill:2")
    immutable = tuple(canonical_json_bytes(value.to_dict()) for value in (first, second_snapshot))
    case.rewind(checkpoint, anchor=answer.id, anchor_mode=mode)
    (pending,) = case.pending_rows()
    assert case.connection.execute(
        "SELECT canonical_cut_kind,canonical_cut_item_id FROM context_epoch_transitions WHERE transition_id=?",
        (pending[0],),
    ).fetchone() == (("before_canonical", answer_group[0]) if mode == "before" else ("after_canonical", answer_item))
    visible = [item for item, in case.connection.execute(
        "SELECT item_id FROM context_view_items WHERE view_id=? AND visible=1 AND item_id IN (?,?) "
        "ORDER BY logical_item_ordinal", (case.active_view(), *answer_group),
    )]
    assert visible == ([] if mode == "before" else answer_group)
    # registration 按目标 checkpoint 恢复，observed/audit revision 保留；
    # 只有真正被 cut 保留的最后 ref/revision 能成为 visible committed 基准。
    assert {row[0]: row[1:4] for row in case.source_rows()}["skill:debugging"] == (
        "untracked", "skill:2", "skill:1",
    )
    assert case.connection.execute(
        "SELECT tracking_status, latest_visible_committed_revision, latest_revision "
        "FROM checkpoint_context_source_entries WHERE checkpoint_id=? AND source_id='skill:debugging'",
        (checkpoint,),
    ).fetchone() == checkpoint_control
    case.publisher.publish(SKILL_URI, "skill:wrong", "不可读取的当前来源", available=False)
    case.publisher.reads.clear()
    case.restart()
    rebuilt = case.prepare("source-revision-cut-after-restart")
    snapshot = case.snapshot(rebuilt)
    retained = tuple(
        (ref.ref_id, ref.source_revision, frame.content)
        for frame in snapshot.seal_binding.prefix.state.frames for ref in frame.item_refs
        if ref.source_identity == "skill:debugging"
    )
    expected = parse_root_section(first_frame.content, tag="context_sources")
    expected["sources"][0]["source_tracking_at_seal"] = "untracked"
    assert retained == ((first_ref.ref_id, "skill:1", internal_message_factory.render_root_section(PromptSection("context_sources", expected))),)
    assert all(ref.ref_id != second_ref.ref_id for frame in snapshot.seal_binding.prefix.state.frames for ref in frame.item_refs)
    assert {source.source_id: source.revision for source in snapshot.seal_binding.source_revisions} == {
        "workspace:rules": "rules:2",
    }
    assert {row[0]: row[1:4] for row in case.source_rows()}["skill:debugging"] == (
        "untracked", "skill:2", "skill:1",
    )
    assert case.pending_rows()[0][3:] == ("consumed", snapshot.assembly_id)
    assert snapshot.seal_binding.prefix.consumed_transition.transition_id == pending[0]
    assert case.publisher.reads == [RULES_URI]
    assert case.manager.prepare_pending() is None
    assert tuple(canonical_json_bytes(case.snapshot(value).to_dict()) for value in (case.first, second)) == immutable


def test_untrack_before_and_after_checkpoint_changes_actual_rewind_tracking(epoch_case):
    case = epoch_case
    second = case.advance()
    expected_members = tuple(
        (ref.ref_id, ref.source_revision, replace(block, source_tracking_at_seal="untracked"))
        for frame in case.snapshot(second).seal_binding.prefix.state.frames
        if frame.role == "user" and frame.source_protocol is not None
        for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
        if ref.source_identity == "skill:debugging"
    )
    case.checkpoint("checkpoint-tracked")
    binding = SkillCatalogBinding("debugging", "resource:debugging", "entry:debugging", SKILL_URI, "skill:2", "v2\n")
    case.manager.install_skill_activation_snapshot(SkillCatalogActivationSnapshot("catalog:2", {"debugging": binding}))
    assert case.manager.load_skill("debugging", mode="untrack").tracked is False
    case.checkpoint("checkpoint-untracked")
    case.rewind("checkpoint-tracked")
    assert {row[0]: row[1] for row in case.source_rows()}["skill:debugging"] == "tracked"
    restored = case.prepare("tracked-again")
    assert parse_root_section(restored["messages"][-1].content, tag="context_sources")["sources"][0]["body"] == "v2\n"
    case.rewind("checkpoint-untracked")
    assert {row[0]: row[1] for row in case.source_rows()}["skill:debugging"] == "untracked"
    case.publisher.reads.clear()
    frozen = case.prepare("untracked")
    snapshot = case.snapshot(frozen)
    assert tuple((ref.ref_id, ref.source_revision, block)
                 for frame in snapshot.seal_binding.prefix.state.frames
                 if frame.role == "user" and frame.source_protocol is not None
                 for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
                 if ref.source_identity == "skill:debugging") == expected_members
    assert all(source.source_id != "skill:debugging" for source in snapshot.seal_binding.source_revisions)
    assert case.publisher.reads == [RULES_URI]
    assert case.manager.prepare_pending() is None


@pytest.mark.asyncio
async def test_actual_compaction_candidate_defers_epoch_and_rebuilds_frozen_sources(
    epoch_case, rebuild_reads, rebuild_state_scans, compaction_summary_model,
):
    case = epoch_case
    second = case.advance()
    second_bytes = canonical_json_bytes(case.snapshot(second).to_dict())
    before_assemblies = read_retained_request_snapshots(
        case.saver._storage,
        case.owner.session_id, case.owner.thread_id,
    )
    history = case.saver._storage.storage
    session_id, thread_id = case.owner.session_id, case.owner.thread_id
    frozen, _ = await case.prepare_compaction("source-epoch-compaction", compaction_summary_model)
    old_cut = history.published_fork_text_cut(session_id, thread_id)
    before_naming = history.read_bounded_view_text(session_id, thread_id, recent_context=True, cut=old_cut)
    assert before_naming is not None and "summary" not in {field.name for field in before_naming.fields}
    case.adopt_compaction(frozen)
    after_naming = history.read_bounded_view_text(session_id, thread_id, recent_context=True)
    assert after_naming is not None and "summary" in {field.name for field in after_naming.fields}
    assert history.read_bounded_view_text(session_id, thread_id, recent_context=True, cut=old_cut) == before_naming
    (pending,) = case.pending_rows()
    assert pending[2:] == ("compaction", "pending", None)
    after_assemblies = read_retained_request_snapshots(
        case.saver._storage,
        case.owner.session_id, case.owner.thread_id,
    )
    before_main_assemblies = tuple(
        assembly.assembly_id for assembly in before_assemblies
        if assembly.selection_policy == "active_view"
    )
    after_main_assemblies = tuple(
        assembly.assembly_id for assembly in after_assemblies
        if assembly.selection_policy == "active_view"
    )
    assert after_main_assemblies == before_main_assemblies
    new_assemblies = tuple(
        assembly for assembly in after_assemblies
        if assembly.assembly_id not in {existing.assembly_id for existing in before_assemblies}
    )
    assert new_assemblies
    assert all(assembly.selection_policy == "derived_request" for assembly in new_assemblies)
    assert case.snapshot(second).seal_binding.prefix.state.epoch.ordinal == 1
    rebuild_reads.clear()
    rebuild_state_scans.clear()
    rebuilt = case.prepare("source-epoch-compaction")
    assert len(rebuild_state_scans) == 1
    assert len(rebuild_reads) == 1
    assert rebuild_reads[0] is not None
    assert rebuild_reads[0].transition.transition_id == pending[0]
    snapshot = case.snapshot(rebuilt)
    assert snapshot.seal_binding.prefix.state.epoch.reason == EpochReason.COMPACTION
    assert snapshot.seal_binding.prefix.state.epoch.ordinal == 2
    assert snapshot.seal_binding.prefix.consumed_transition.transition_id == pending[0]
    assert parse_root_section(rebuilt["messages"][0].content, tag="context_sources")["sources"][0]["body"] == "基础规则第二版"
    assert parse_root_section(rebuilt["messages"][-1].content, tag="context_sources")["sources"][0]["body"] == "v2\n"
    assert case.pending_rows()[0][3] == "consumed"
    assert canonical_json_bytes(case.snapshot(second).to_dict()) == second_bytes


def test_history_replay_never_replays_csm_or_opens_pending_epoch(epoch_case):
    case = epoch_case
    second = case.advance()
    case.manager.load_skill("debugging", mode="untrack")
    states, snapshots = case.source_rows(), canonical_json_bytes(case.snapshot(second).to_dict())
    with case.scope():
        case.saver.history_replay(case.config, turn_id=str(case.accepted["turn_id"]))
    assert case.source_rows() == states
    assert case.pending_rows() == []
    assert canonical_json_bytes(case.snapshot(second).to_dict()) == snapshots
    assert case.snapshot(second).seal_binding.prefix.state.epoch.ordinal == 1


@pytest.mark.parametrize("boundary", ("rewind", "compaction"))
@pytest.mark.asyncio
async def test_history_replay_preserves_existing_pending_transition(
    epoch_case, boundary, compaction_summary_model,
):
    case = epoch_case
    second = case.advance()
    if boundary == "rewind":
        case.rewind("checkpoint-first")
    else:
        await case.compact("history-compacted", compaction_summary_model)
    pending, states = case.pending_rows(), case.source_rows()
    selected, dispatch = case.selected_rows(), case.dispatch_rows()
    snapshots = tuple(canonical_json_bytes(case.snapshot(prepared).to_dict())
                      for prepared in (case.first, second))
    branches = case.connection.execute("SELECT * FROM branches ORDER BY branch_id").fetchall()
    view = case.active_view()
    assert pending[0][2:] == (boundary, "pending", None)
    with case.scope():
        history_config = case.saver.history_replay(case.config, turn_id=str(case.accepted["turn_id"]))
        history = case.saver.get_tuple(history_config)
        assert history is not None and history.config["configurable"]["history_view_id"] == history_config["configurable"]["history_view_id"]
    assert case.pending_rows() == pending
    assert case.source_rows() == states
    assert case.selected_rows() == selected
    assert case.dispatch_rows() == dispatch
    assert tuple(canonical_json_bytes(case.snapshot(prepared).to_dict())
                 for prepared in (case.first, second)) == snapshots
    assert case.snapshot(second).seal_binding.prefix.state.epoch.ordinal == 1
    assert case.active_view() == view
    assert case.connection.execute("SELECT * FROM branches ORDER BY branch_id").fetchall() == branches
    previous_turn = case.accepted["turn_id"]
    assert case.saver.mark_turn_terminal_status(
        session_id=case.owner.session_id, thread_id=case.owner.thread_id,
        turn_id=str(previous_turn), status="cancelled",
    )
    case.accepted = case.saver.accept_turn(
        case.owner.session_id, thread_id=case.owner.thread_id,
        accepted_ingress_id="history-next:" + boundary,
        acceptance_idempotency_key="history-next:accept:" + boundary,
        job_id="history-next:job:" + boundary,
        admission_idempotency_key="history-next:admit:" + boundary,
        payload="历史展示后的真实新用户轮", root_item_id="item-history-next-" + boundary,
    )
    assert case.accepted["turn_id"] != previous_turn
    key = "history-next:seal:" + boundary
    prepared = case.prepare(key, exact_replay=True)
    rebuilt = case.snapshot(prepared)
    assert rebuilt.turn_id == case.accepted["turn_id"]
    assert rebuilt.execution_id == case.accepted["initial_execution_id"]
    assert rebuilt.seal_binding.prefix.state.epoch.ordinal == 2
    assert rebuilt.seal_binding.prefix.consumed_transition.transition_id == pending[0][0]
    assert case.pending_rows()[0][3:] == ("consumed", rebuilt.assembly_id)
    case.restart()

    def refuse_live_inputs(*_args):
        pytest.fail("历史展示后真实新 Turn 的已封存重试不得再冻结实时输入")

    case.manager.bind_published_revision_supplier(refuse_live_inputs)
    retried = case.prepare(key, supplier=refuse_live_inputs, exact_replay=True)
    assert retried["assembly_id"] == prepared["assembly_id"]
    assert canonical_json_bytes(case.snapshot(retried).to_dict()) == canonical_json_bytes(rebuilt.to_dict())


@pytest.mark.asyncio
async def test_time_evidence_resumes_across_compaction_and_rejects_rewind(epoch_case, compaction_summary_model):
    case = epoch_case
    message = AIMessage(id="evidence-answer", content="可回读的原始答案")
    case.checkpoint("evidence-answer", messages=[case.user, message], snapshot=True)
    request = HistoryEvidenceRequest(mode="time_range", start="2000-01-01T00:00:00Z", end="2100-01-01T00:00:00Z", limit=1)

    def read(cursor=None):
        return case.saver.read_history_evidence(
            case.owner.session_id, case.owner.thread_id, request.model_copy(update={"cursor": cursor}),
        )

    initial = read()
    assert tuple(item.text for item in initial.items) == ("真实用户输入",)
    assert initial.next_cursor and initial.boundary
    await case.compact("time-evidence", compaction_summary_model)
    continued = read(initial.next_cursor)
    assert continued.boundary == initial.boundary
    assert tuple(item.text for item in continued.items) == ("可回读的原始答案",)
    assert continued.complete
    assert tuple(item.text for item in read().items) == ("真实用户输入",)
    case.saver.check_history_evidence_boundary(case.owner.session_id, case.owner.thread_id, initial.boundary)
    case.rewind("checkpoint-first")
    with pytest.raises(StaleTurnCursorError):
        read(initial.next_cursor)
    with pytest.raises(StaleTurnCursorError):
        case.saver.check_history_evidence_boundary(case.owner.session_id, case.owner.thread_id, initial.boundary)


@pytest.mark.parametrize("prune_middle", (False, True))
async def test_turn_rewind_header_tracks_latest_continuous_graph_membership(
    epoch_case, prune_middle, session_bundle_factory, fork_deadlines,
):
    case = epoch_case
    root_id = case.accepted["root_input_item_id"]
    # 同一 Saver 和真实父链写入快照，恢复使用原根 identity。
    case.checkpoint("checkpoint-without-current-root", messages=[], snapshot=True)
    case.checkpoint("checkpoint-with-restored-root", snapshot=True)
    case.checkpoint("checkpoint-after-restored-root", snapshot=True)
    case.checkpoint("checkpoint-shared-restored-root", snapshot=True)
    assert case.connection.execute(
        "SELECT cp.checkpoint_id, cp.parent_checkpoint_id, EXISTS (SELECT 1 FROM context_view_items member "
        "WHERE member.view_id=channel.context_view_id AND member.item_id=? AND member.visible=1) "
        "FROM checkpoints cp JOIN checkpoint_channels channel ON channel.checkpoint_id=cp.checkpoint_id "
        "AND channel.channel_name='messages' JOIN context_views view ON view.view_id=cp.view_id "
        "ORDER BY view.creation_sequence", (root_id,),
    ).fetchall() == [
        ("checkpoint-first", None, 1),
        ("checkpoint-without-current-root", "checkpoint-first", 0),
        ("checkpoint-with-restored-root", "checkpoint-without-current-root", 1),
        ("checkpoint-after-restored-root", "checkpoint-with-restored-root", 1),
        ("checkpoint-shared-restored-root", "checkpoint-after-restored-root", 1),
    ]
    rows = case.connection.execute(
        "SELECT cp.checkpoint_id,refs.block_id,view.control_sequence,"
        "refs.rewind_root_headers_json,refs.rewind_root_headers_control_sequence "
        "FROM checkpoints cp JOIN checkpoint_channels channel USING(checkpoint_id) "
        "JOIN context_views view ON view.view_id=channel.context_view_id "
        "JOIN context_view_item_blocks refs ON refs.view_id=view.view_id "
        "JOIN context_membership_item_ids member ON member.block_id=refs.block_id "
        "WHERE channel.channel_name='messages' AND member.item_id=? ORDER BY view.control_sequence", (root_id,),
    ).fetchall()
    first, restored, after, shared = rows
    assert first[3] is not None and first[4] is None and first[3] != restored[3]
    assert restored[3] is not None and restored[4] is None
    assert after[1] == shared[1] == restored[1]
    # 相同的共享块集保留同一冻结边界，不再为每个新 checkpoint 重建转接引用。
    assert after[3:] == shared[3:] == restored[3:]
    expected = "checkpoint-without-current-root"
    with case.scope():
        if prune_middle:
            plan = case.saver.plan_pruning(
                case.owner.thread_id, retain_checkpoint_ids=("checkpoint-first", expected, "checkpoint-after-restored-root"),
            )
            assert case.saver.execute_pruning(case.owner.thread_id, plan) == ("checkpoint-with-restored-root",)
            expected = "checkpoint-after-restored-root"
        anchor, messages = case.saver.materialize_turn_anchor(
            case.config, turn_id=str(case.accepted["turn_id"]), anchor_mode="before",
        )
    assert anchor.checkpoint_id == "checkpoint-shared-restored-root"
    assert anchor.state_header_checkpoint_id == expected
    assert anchor.prefix.item_id == root_id
    assert messages == []
    if prune_middle:
        return

    # 新显示分支仍收到旧 Graph 的父 checkpoint。前缀只保留新显示链，完整复制保留二者。
    case.rewind("checkpoint-first")
    case.config["configurable"]["checkpoint_id"] = "checkpoint-with-restored-root"
    checkpoint_id = "checkpoint-on-rewound-view"
    case.checkpoint(checkpoint_id, snapshot=True)
    assert case.saver._storage.checkpoints._checkpoint_for_turn_prefix(
        case.connection, "", checkpoint_id, root_id,
    ) == "checkpoint-without-current-root"
    for mode in ("full_rollout_copy", "view_prefix_fork"):
        storage = case.saver._storage.storage
        target_session = f"ses_{create_uuid_hex()}"
        session_bundle_factory(storage.sessions_dir, target_session)
        await copy_rollout_snapshot(
            case.saver, case.owner.session_id, target_session, fork_deadlines=fork_deadlines,
            mode=mode, anchor_item_id=root_id if mode == "view_prefix_fork" else None,
        )
        target_thread = storage.main_thread_id(target_session)
        with storage.read_connection(target_session, target_thread, "") as connection:
            retained_owner = connection.execute(
                "SELECT 1 FROM checkpoints WHERE checkpoint_id='checkpoint-with-restored-root'",
            ).fetchone()
            expected = "checkpoint-without-current-root" if mode == "full_rollout_copy" else checkpoint_id
            assert bool(retained_owner) == (mode == "full_rollout_copy")
            assert case.saver._storage.checkpoints._checkpoint_for_turn_prefix(
                connection, "", checkpoint_id, root_id,
            ) == expected


def test_replay_before_as_new_turn_seals_real_admission_and_reuses_after_restart(epoch_case):
    case = epoch_case
    source_turn = str(case.accepted["turn_id"])
    source_root = str(case.accepted["root_input_item_id"])
    source_execution = str(case.accepted["initial_execution_id"])
    binding = case.load_snapshot()
    visible = case.prepare("replay-before-source-snapshot")
    original = case.snapshot(visible)
    old_snapshots = tuple(canonical_json_bytes(case.snapshot(prepared).to_dict())
                          for prepared in (case.first, visible))
    assert case.manager.load_skill("debugging", mode="untrack").tracked is False
    case.checkpoint("checkpoint-replay-before", messages=[
        case.user, AIMessage(content="重放前的真实回答", id="replay-before-answer"),
    ])
    assert case.connection.execute(
        "SELECT source_assembly_id FROM checkpoint_context_source_snapshots WHERE checkpoint_id=?",
        ("checkpoint-replay-before",),
    ).fetchone() == (original.assembly_id,)
    assert case.saver.mark_turn_terminal_status(
        session_id=case.owner.session_id, thread_id=case.owner.thread_id,
        turn_id=source_turn, status="cancelled",
    )
    (old_root,) = case.saver._storage.storage.read_items(
        case.owner.session_id, case.owner.thread_id, item_ids=(source_root,),
    )
    old_root_bytes = canonical_json_bytes(old_root.to_dict())
    versions = case.checkpoint_versions()
    with case.scope():
        anchor, prefix_messages = case.saver.materialize_turn_anchor(
            case.config, turn_id=source_turn, anchor_mode="before",
        )
        assert anchor.checkpoint_id == "checkpoint-replay-before"
        assert anchor.state_header_checkpoint_id == "checkpoint-first"
        assert prefix_messages == []
        case.config = case.saver.rewind_to_turn(
            case.config, turn_id=source_turn, anchor_mode="before", frozen_anchor=anchor,
        )
    (pending,) = case.pending_rows()
    assert pending[2:] == ("rewind", "pending", None)
    cut = ("before_canonical", source_root)
    assert case.connection.execute(
        "SELECT canonical_cut_kind, canonical_cut_item_id FROM context_epoch_transitions WHERE transition_id=?",
        (pending[0],),
    ).fetchone() == cut
    assert {row[0]: row[1:4] for row in case.source_rows()}["skill:one-shot"] == (
        "untracked", None, None,
    )
    assert {row[0]: row[1] for row in case.source_rows()}["skill:debugging"] == "tracked"
    # 真实 replay port 分配新 Turn/root/admission，旧 identity 只进入 lineage。
    case.accepted = case.saver.replay_as_new_turn(
        case.owner.session_id, thread_id=case.owner.thread_id, source_turn_id=source_turn,
        acceptance_idempotency_key="epoch-replay-before:accept",
    )
    replay = case.accepted
    assert replay["operation"] == "replay_as_new_turn" and replay["replay_of_turn_id"] == source_turn
    assert replay["turn_id"] != source_turn
    assert replay["root_input_item_id"] != source_root
    assert replay["initial_execution_id"] != source_execution
    admission = case.saver.execution_admission(
        case.owner.session_id, thread_id=case.owner.thread_id,
        execution_id=str(replay["initial_execution_id"]),
    )
    assert (admission.session_id, admission.thread_id, admission.execution_origin, admission.turn_id) == (
        case.owner.session_id, case.owner.thread_id, "turn", replay["turn_id"],
    )
    assert case.connection.execute(
        "SELECT root_input_item_id, initial_execution_id, replay_of_turn_id, status "
        "FROM turn_records WHERE turn_id=?", (replay["turn_id"],),
    ).fetchone() == (replay["root_input_item_id"], admission.execution_id, source_turn, "open")
    assert case.connection.execute(
        "SELECT COUNT(*) FROM model_calls WHERE execution_id=?", (admission.execution_id,),
    ).fetchone() == (0,)
    (new_root,) = case.saver._storage.storage.read_items(
        case.owner.session_id, case.owner.thread_id, item_ids=(str(replay["root_input_item_id"]),),
    )
    assert (new_root.payload_kind, new_root.payload) == (old_root.payload_kind, old_root.payload)
    assert (new_root.turn_id, new_root.turn_scope) == (replay["turn_id"], "turn_root")
    assert case.connection.execute(
        "SELECT membership.item_id FROM context_view_items AS membership "
        "JOIN item_catalog AS item ON item.item_id=membership.item_id "
        "WHERE membership.view_id=? AND membership.visible=1 AND item.semantic_kind='user_input'",
        (case.active_view(),),
    ).fetchall() == [(replay["root_input_item_id"],)]
    lineage = [(f"{case.owner.thread_id}:turn:{source_turn}",
                f"{case.owner.thread_id}:turn:{replay['turn_id']}", 1)]
    assert case.connection.execute(
        "SELECT source_ref, target_ref, replay_input FROM item_relations WHERE relation='replay_input'",
    ).fetchall() == lineage
    assert case.connection.execute(
        "SELECT canonical_cut_kind, canonical_cut_item_id FROM context_epoch_transitions WHERE transition_id=?",
        (pending[0],),
    ).fetchone() == cut
    case.publisher.publish(binding.display_uri, "snapshot:wrong", "重放不得读取的旧来源", available=False)
    case.publisher.publish(RULES_URI, "rules:replay", "重放时已发布的基础规则")
    case.publisher.reads.clear()
    key = "replay-before-new-turn"
    prepared = case.prepare(key, exact_replay=True)
    rebuilt = case.snapshot(prepared)
    assert (rebuilt.turn_id, rebuilt.execution_id) == (replay["turn_id"], admission.execution_id)
    assert rebuilt.seal_binding.prefix.state.epoch.reason == EpochReason.REWIND
    assert rebuilt.seal_binding.prefix.state.epoch.ordinal == original.seal_binding.prefix.state.epoch.ordinal + 1
    assert rebuilt.seal_binding.prefix.consumed_transition.transition_id == pending[0]
    assert rebuilt.seal_binding.prefix.consumed_transition.consumed
    assert parse_root_section(rebuilt.seal_binding.root.content, tag="context_sources")["sources"][0]["body"] == "重放时已发布的基础规则"
    selected = {entry.ref.ref_id for entry in rebuilt.selection
                if entry.included and entry.ref.ref_type == "canonical_item"}
    assert replay["root_input_item_id"] in selected and source_root not in selected
    assert all(message.content != binding.body for message in prepared["messages"])
    assert all(ref.source_identity != "skill:one-shot"
               for frame in rebuilt.seal_binding.prefix.state.frames for ref in frame.item_refs)
    assert {source.source_id: source.revision for source in rebuilt.seal_binding.source_revisions} == {
        "workspace:rules": "rules:replay", "skill:debugging": "skill:1",
    }
    consumed, states = case.pending_rows(), case.source_rows()
    assert consumed[0][3:] == ("consumed", rebuilt.assembly_id)
    assert case.publisher.reads == [RULES_URI, SKILL_URI]
    assert case.manager.prepare_pending() is None
    assert case.checkpoint_versions() == versions
    assert tuple(canonical_json_bytes(case.snapshot(value).to_dict()) for value in (case.first, visible)) == old_snapshots
    assert canonical_json_bytes(case.saver._storage.storage.read_items(
        case.owner.session_id, case.owner.thread_id, item_ids=(source_root,),
    )[0].to_dict()) == old_root_bytes
    sealed_bytes = canonical_json_bytes(rebuilt.to_dict())
    assemblies = case.connection.execute("SELECT assembly_id FROM context_assemblies ORDER BY rowid").fetchall()
    case.restart()
    case.publisher.reads.clear()

    def refuse_live_inputs(*_args):
        pytest.fail("真实 replay 新 Turn 的 sealed 重试不得再读取来源或重新编译 ToolSet")

    case.manager.bind_published_revision_supplier(refuse_live_inputs)
    retried = case.prepare(key, supplier=refuse_live_inputs, exact_replay=True)
    assert retried["assembly_id"] == prepared["assembly_id"]
    assert canonical_json_bytes(case.snapshot(retried).to_dict()) == sealed_bytes
    assert case.publisher.reads == []
    assert case.pending_rows() == consumed and case.source_rows() == states
    assert case.checkpoint_versions() == versions
    assert case.connection.execute("SELECT assembly_id FROM context_assemblies ORDER BY rowid").fetchall() == assemblies
    assert case.connection.execute(
        "SELECT source_ref, target_ref, replay_input FROM item_relations WHERE relation='replay_input'",
    ).fetchall() == lineage
    assert case.connection.execute(
        "SELECT root_input_item_id, initial_execution_id, status, replay_of_turn_id "
        "FROM turn_records WHERE turn_id=?", (source_turn,),
    ).fetchone() == (source_root, source_execution, "cancelled", None)


def test_tool_group_cut_rejects_rewind_before_view_control_or_pending_change(epoch_case):
    case = epoch_case
    call = AIMessage(content="", id="epoch-call", tool_calls=[{"name": "read_file", "args": {}, "id": "epoch-tool"}])
    result = ToolMessage(content="完成", id="epoch-result", tool_call_id="epoch-tool", name="read_file")
    case.checkpoint("checkpoint-tools", messages=[case.user, call, result])
    states, pending, view = case.source_rows(), case.pending_rows(), case.active_view()
    branches = case.connection.execute("SELECT branch_id, status FROM branches ORDER BY rowid").fetchall()
    with pytest.raises(ToolProtocolBoundaryConflict, match="tool-protocol-boundary-conflict"):
        case.rewind("checkpoint-tools", anchor=call.id)
    assert case.active_view() == view
    assert case.source_rows() == states
    assert case.pending_rows() == pending
    assert case.connection.execute("SELECT branch_id, status FROM branches ORDER BY rowid").fetchall() == branches


def test_desired_provider_profile_switch_requires_actual_rebuild(epoch_case):
    case = epoch_case
    first_snapshot = canonical_json_bytes(case.snapshot(case.first).to_dict())
    dispatch, applied = case.dispatch_rows(), case.source_rows()
    with pytest.raises(ProviderProfileChangeRequiresRebuildError):
        case.prepare("profile-only", model="desired-provider")
    assert case.pending_rows() == []
    assert case.snapshot(case.first).seal_binding.prefix.state.epoch.ordinal == 1
    assert canonical_json_bytes(case.snapshot(case.first).to_dict()) == first_snapshot
    assert case.dispatch_rows() == dispatch
    assert case.source_rows() == applied
    case.rewind("checkpoint-first")
    rebuilt = case.prepare("profile-rewind", model="desired-provider")
    snapshot = case.snapshot(rebuilt)
    assert snapshot.seal_binding.prefix.state.epoch.reason == EpochReason.REWIND
    assert snapshot.seal_binding.prefix.state.epoch.ordinal == 2
    assert snapshot.seal_binding.prefix.state.provider_profile != case.snapshot(case.first).seal_binding.prefix.state.provider_profile
    desired_wire = case.wire("desired-provider", "chat_completions")
    assert snapshot.provider_version == desired_wire["provider_version"]
    assert snapshot.seal_binding.prefix.state.provider_profile == "chat_completions:" + desired_wire["provider_version"]
    assert canonical_json_bytes(case.snapshot(case.first).to_dict()) == first_snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("source_phase", ["pending", "consumed", "continued"])
async def test_full_copy_preserves_original_versions_transition_and_prefix(
    epoch_case, session_bundle_factory, monkeypatch, source_phase, fork_deadlines,
):
    case = epoch_case
    prepared = [case.first, case.advance()]
    case.rewind("checkpoint-first")
    if source_phase != "pending":
        prepared.append(case.prepare("source-rebuild"))
    if source_phase == "continued":
        prepared.append(case.prepare("source-continued"))
    originals = tuple(case.snapshot(value) for value in prepared)
    original_bytes = tuple(canonical_json_bytes(value.to_dict()) for value in originals)
    source_states, source_pending = case.source_rows(), case.pending_rows()
    source_versions = case.checkpoint_versions()
    source_checkpoint_ids = {row[0] for row in source_versions[0]}
    source_control_payloads = case.connection.execute(
        "SELECT * FROM context_source_control_states ORDER BY source_id"
    ).fetchall()
    # fixture 的原 Turn 尚未 final；full copy 保留原历史状态，目标不能续 dispatch。
    assert case.connection.execute(
        "SELECT final_item_id FROM turn_records WHERE turn_id=?", (case.accepted["turn_id"],),
    ).fetchone() == (None,)
    source_reads = tuple(case.publisher.reads)
    source_jsonl = case.saver._storage.storage.jsonl_path(
        case.owner.session_id, "", thread_id=case.owner.thread_id,
    )
    original_jsonl = source_jsonl.read_bytes()
    target_session = f"ses_{create_uuid_hex()}"
    session_bundle_factory(case.saver._storage.storage.sessions_dir, target_session)
    await copy_rollout_snapshot(
        case.saver, case.owner.session_id, target_session, fork_deadlines=fork_deadlines,
    )
    with RolloutCheckpointSaver(case.saver._storage.storage.sessions_dir) as saver:
        target_thread = saver._storage.storage.main_thread_id(target_session)
        with saver._storage.storage.read_connection(target_session, target_thread, "") as connection:
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
            assert connection.execute("SELECT * FROM context_source_control_states ORDER BY source_id").fetchall() == source_control_payloads
            versions = tuple(connection.execute(query).fetchall() for query in (
                "SELECT * FROM checkpoint_context_source_snapshots ORDER BY checkpoint_id",
                "SELECT * FROM checkpoint_context_source_entries ORDER BY checkpoint_id,source_id",
            ))
            assert [row for row in versions[0] if row[0] in source_checkpoint_ids] == list(source_versions[0])
            assert [row for row in versions[1] if row[0] in source_checkpoint_ids] == list(source_versions[1])
            (target_head,) = connection.execute(
                "SELECT branch.head_checkpoint_id FROM checkpoint_namespace_state AS namespace "
                "JOIN branches AS branch ON branch.branch_id=namespace.active_branch_id "
                "WHERE namespace.checkpoint_ns=''"
            ).fetchone()
            assert target_head not in source_checkpoint_ids
            target_head_headers = tuple(row for row in versions[0] if row[0] == target_head)
            assert len(target_head_headers) == 1
            assert target_head_headers[0][1:6] == ("", target_session, target_thread, 0, None)
            assert all(row[0] != target_head for row in versions[1])
            assert len(versions[0]) == len(source_checkpoint_ids) + 1
            assert connection.execute("SELECT transition_id,target_view_id,source_checkpoint_id,status,consumed_assembly_id FROM context_epoch_transitions").fetchall() == case.connection.execute("SELECT transition_id,target_view_id,source_checkpoint_id,status,consumed_assembly_id FROM context_epoch_transitions").fetchall()
        for original in originals:
            restored = saver.get_context_assembly(target_session, target_thread, assembly_id=original.assembly_id)
            assert canonical_json_bytes(restored.to_dict()) == canonical_json_bytes(original.to_dict())
        with pytest.raises(ValueError, match="turn_not_resumable"):
            saver.dispatch_replay(target_session, thread_id=target_thread, turn_id=case.accepted["turn_id"])
    assert source_jsonl.read_bytes() == original_jsonl
    assert tuple(canonical_json_bytes(case.snapshot(value).to_dict()) for value in prepared) == original_bytes
    assert case.source_rows() == source_states and case.pending_rows() == source_pending
    assert case.checkpoint_versions() == source_versions
    assert tuple(case.publisher.reads) == source_reads
