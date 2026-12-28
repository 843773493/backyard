"""真实 admission、seal 与冷恢复的上下文边界。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from statistics import median

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint

from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_uuid_hex
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.epoch.prefix_epoch import EpochReason
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import InternalExecutionIntent
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ItemProvenanceRelation,
    ProjectionPartRef,
)
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import CanonicalItemRecord
from app.prompting.factory import PromptSection, internal_message_factory
from app.services.business.runtime_reminder import (
    submit_execution_interruption_reminder,
)
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    ToolProtocolBoundary,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    message_snapshot,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.checkpoint.seal import preparation
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceDescriptor,
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.storage.catalog import item_recovery
from app.services.infrastructure.rollout_context.storage.catalog.context_notices import (
    context_notice_metadata,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ROLLOUT_SCHEMA_VERSION,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.rollout.itemized_projection import (
    copy_rollout_snapshot,
)


@dataclass
class AdmissionCase:
    saver: RolloutCheckpointSaver
    session: str
    thread: str
    sessions: Path
    wire: Callable[..., dict[str, object]]
    activation: Callable[..., dict[str, object]]

    @contextmanager
    def scope(self, admission):
        with (
            session_thread_owner_scope(MutationIntentOwner(self.session, self.thread), langgraph_thread_id=self.thread),
            execution_admission_scope(admission, langgraph_thread_id=self.thread),
        ):
            yield

    def internal(self, key):
        intent = InternalExecutionIntent(message_id=f"msg-{key}", execution_id=f"execution-{key}",
                                         admission_idempotency_key=f"admission-{key}")
        notice = internal_message_factory.build(
            kind="generated_session_result", control=f"私有提示 {key}",
            sections=(PromptSection("control_context", {"source": key}),
                      PromptSection("generated_session_result", f"私有结果 {key}")),
            display_content=f"任务 {key} 已完成。",
        )
        message = HumanMessage(content=notice.content, id=intent.message_id, response_metadata={
            "message_id": intent.message_id, "created_at": "2026-10-16T00:00:00+00:00",
            "message_metadata": notice.metadata,
        })
        return self.saver.admit_internal_execution(self.session, thread_id=self.thread, job_id=f"job-{key}",
                                                   intent=intent, message=message), intent

    def user(self, key):
        accepted = self.saver.accept_turn(self.session, thread_id=self.saver._storage.storage.main_thread_id(self.session), accepted_ingress_id=f"ingress-{key}",
            acceptance_idempotency_key=f"acceptance-{key}", job_id=f"job-{key}",
            admission_idempotency_key=f"admission-{key}", payload="真正的用户输入")
        return accepted, self.saver.execution_admission(self.session, thread_id=self.thread,
                                                       execution_id=accepted["initial_execution_id"])

    def prepare(self, admission, key, *, manager=None, register_call=True, request_messages=()) -> ContextAssemblySnapshot:
        with self.scope(admission):
            prepared = self.saver.prepare_context_for_provider(
                self.session, self.thread, turn_id=admission.turn_id, execution_id=admission.execution_id,
                plan_creation_idempotency_key=key, seal_idempotency_key="seal:" + key,
                request_messages=request_messages,
                context_source_manager=manager if manager is not None else ContextSourceManager(
                    owner=ContextSourceOwnerKey(self.session, self.thread), control_state_port=self.saver),
                tool_set_supplier=lambda: ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()),
                **self.wire("notice-fixture", "chat_completions"),
                **self.activation(self.saver, plan_creation_idempotency_key=key),
            )
            snapshot = prepared["snapshot"]
            if not register_call:
                return snapshot
            with self.saver._storage.storage.read_connection(self.session, self.thread, "") as connection:
                attempt = connection.execute("SELECT COALESCE(MAX(attempt),0)+1 FROM model_calls WHERE execution_id=?",
                                             (admission.execution_id,)).fetchone()[0]
            self.saver.register_model_call(self.session, thread_id=self.thread, execution_id=admission.execution_id,
                model_call_id=snapshot.model_call_id, attempt=attempt, provider="notice-fixture", assembly_id=snapshot.assembly_id)
            return snapshot

    def output(self, admission, key):
        item = CanonicalItemRecord.create(
            item_sequence=1, item_id=f"item-private-{key}", semantic_kind="assistant_output", payload_kind="text",
            turn_id=admission.turn_id, turn_scope="turn_member" if admission.turn_id else None,
            status="completed", payload=f"私有输出 {key}", wire_role="assistant",
            producer_ref={"producer_kind": "provider", "producer_id": key, "invocation_id": admission.execution_id},
            projection_identity=ItemProjectionIdentity(projection_message_id=f"private-{key}"),
        )
        with self.scope(admission):
            self.saver.append_items(self.session, (item,), thread_id=self.thread)
        return item.item_id

    def metadata(self, accepted):
        with self.saver._storage.storage.read_connection(self.session, self.thread, "") as connection:
            return json.loads(connection.execute("SELECT metadata_json FROM storage_commits WHERE commit_id=?",
                                                (accepted["commit_id"],)).fetchone()[0])

    def rows(self):
        with self.saver._storage.storage.read_connection(self.session, self.thread, "") as connection:
            return connection.execute("SELECT reason,source_checkpoint_id,control_sequence,canonical_cut_kind,"
                "notice_consumption_acceptance_id,notice_selection_hash,status,consumed_assembly_id "
                "FROM context_epoch_transitions ORDER BY rowid").fetchall()

    def restart(self):
        self.saver = RolloutCheckpointSaver(self.sessions)


@pytest.fixture
def admission_case(request, session_bundle_factory, frozen_provider_wire, frozen_provider_activation):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    sessions = context.workspace_root / ".bkyd" / "sessions"
    session = f"ses_{create_uuid_hex()}"
    session_bundle_factory(sessions, session)
    saver = RolloutCheckpointSaver(sessions)
    return AdmissionCase(saver, session, saver._storage.storage.main_thread_id(session), sessions,
                      frozen_provider_wire, frozen_provider_activation)


def test_internal_context_marker_has_execution_boundary_without_turn_root(admission_case):
    case = admission_case
    admission, _intent = case.internal("marker-boundary")
    manager = ContextSourceManager(owner=ContextSourceOwnerKey(case.session, case.thread), control_state_port=case.saver)
    manager.register(ContextSourceDescriptor(source_id="instruction:internal-marker", source_kind="agent_instructions",
        name="内部执行指引", description="内部执行指引", internal_locator="instruction-producer://internal-marker",
        root_placement="root_eligible"), tracking_status="tracked")
    manager.observe("instruction:internal-marker", "内部执行当时的冻结规则", revision="internal:1")
    snapshot = case.prepare(admission, "internal-marker-prepare", manager=manager)
    case.saver.update_model_call_outcome(case.session, thread_id=case.thread,
        model_call_id=snapshot.model_call_id, outcome="unknown", dispatch_state="dispatched")
    with case.saver._storage.storage.read_connection(case.session, case.thread, "") as connection:
        rows = context_notice_metadata(connection, snapshot.active_view_id, turn_ids=[],
            execution_ids=[admission.execution_id])
    assert [(row.source_id, row.kind) for row in rows] == [
        ("instruction:internal-marker", "agent_instructions"),
        ("msg-marker-boundary", "generated_session_result"),
    ]
    assert all(row.turn_id is None and row.anchor == "before_model_call" for row in rows)
    assert rows[0].anchor_ordinal is not None and rows[0].anchor_ordinal == rows[1].anchor_ordinal
    assert rows[0].item_id is None and rows[1].item_id is not None


@pytest.fixture(params=["turn", "internal"])
def fenced_checkpoint(admission_case, request):
    case = admission_case
    if request.param == "turn":
        _accepted, admission = case.user("fence-reader")
        stored_admission, root = case.saver._storage.executions.accepted_user_input(
            admission.session_id, thread_id=admission.thread_id, job_id=admission.job_id,
        )
        assert stored_admission == admission
    else:
        admission, intent = case.internal("fence-reader")
        root, = case.saver._storage.storage.read_items(case.session, case.thread, item_ids=(intent.notice_item_id,))
    codec = case.saver._storage.storage._codec()
    message = codec.from_dict(codec.project_message((root,)))
    config = {"configurable": {"thread_id": case.thread, "checkpoint_ns": ""}}
    checkpoint = empty_checkpoint()
    checkpoint["id"] = "fence-reader-checkpoint"
    checkpoint["channel_values"] = {"messages": [message]}
    checkpoint["channel_versions"] = {"messages": "1"}
    checkpoint["updated_channels"] = ["messages"]
    with case.scope(admission):
        case.saver.put(config, checkpoint, {"source": "loop", "step": 1}, checkpoint["channel_versions"])
    return case, admission, config, message


def test_latest_checkpoint_checks_each_admission_once_per_read(fenced_checkpoint, monkeypatch):
    case, admission, config, message = fenced_checkpoint
    expected = {admission.execution_id: 1}
    for index in range(8):
        if index % 2:
            _accepted, future = case.user(f"future-{index}")
        else:
            future, _intent = case.internal(f"future-{index}")
        expected[future.execution_id] = 1
    executions = case.saver._storage.executions
    cursor = executions.execution_admission_cursor
    calls = []

    def observe(admission, **kwargs):
        calls.append(admission.execution_id)
        return cursor(admission, **kwargs)

    monkeypatch.setattr(executions, "execution_admission_cursor", observe)
    canonical = case.saver._storage.storage.jsonl_path(case.session, thread_id=case.thread)
    original_bytes = canonical.read_bytes()
    for _ in range(2):
        calls.clear()
        with case.scope(admission):
            restored = case.saver.get_tuple(config)
        assert [(item.id, item.content) for item in restored.checkpoint["channel_values"]["messages"]] == [(message.id, message.content)]
        assert Counter(calls) == expected
    assert canonical.read_bytes() == original_bytes


@pytest.mark.parametrize("corrupt_current", [False, True])
def test_latest_checkpoint_rechecks_current_and_future_admission_after_success(fenced_checkpoint, corrupt_current):
    case, admission, config, _message = fenced_checkpoint
    future, _intent = case.internal("future-corruption")
    with case.scope(admission):
        assert case.saver.get_tuple(config) is not None
    with sqlite3.connect(case.saver._storage.storage.index_path(case.session, thread_id=case.thread)) as connection:
        with connection:
            connection.execute(
                "UPDATE executions SET admission_payload_hash=? WHERE execution_id=?",
                ("sha256:jcs:v1:" + "0" * 64, admission.execution_id if corrupt_current else future.execution_id),
            )
        original_database = tuple(connection.iterdump())
        canonical = case.saver._storage.storage.jsonl_path(case.session, thread_id=case.thread)
        original_bytes = canonical.read_bytes()
        error = ("任务执行 admission preimage 与 acceptance 不一致"
                 if corrupt_current and admission.execution_origin == "turn"
                 else "internal admission hash 与冻结 request 不一致")
        with case.scope(admission), pytest.raises(RuntimeError, match=error):
            case.saver.get_tuple(config)
        assert tuple(connection.iterdump()) == original_database
        assert canonical.read_bytes() == original_bytes


def _wire_ids(snapshot):
    return tuple(frame.item_refs[0].ref_id for frame in snapshot.seal_binding.prefix.state.frames
                 if frame.item_refs[0].ref_type == "canonical_item")


@pytest.mark.asyncio
async def test_committed_prefix_crosses_turns_without_reading_prior_items(admission_case, monkeypatch):
    case = admission_case
    owner = case.session, case.thread
    expected = []
    previous = None
    for index in range(4):
        accepted, user = case.user(f"prefix-{index}")
        expected.append(accepted["root_input_item_id"])
        async with case.saver.execution_connections(*owner):
            queue = case.saver.active_writes()
            assert queue.selection.previous is None and not queue.selection.known_items_by_id
            if previous is not None:
                assert queue.predecessor is not None and queue.predecessor.snapshot is previous
            with monkeypatch.context() as observe:
                if previous is not None:
                    def unexpected(*args, **kwargs):
                        pytest.fail("已派发的未改写前缀不应重新物化")

                    observe.setattr(preparation, "_validate_provider_tool_boundary", unexpected)
                    observe.setattr("app.services.infrastructure.rollout_context.checkpoint.seal.assembly.validate_selected_tools", unexpected)
                    observe.setattr(case.saver._storage.checkpoints, "committed_context_items", unexpected)
                    observe.setattr(case.saver._storage.assemblies, "_read_context_assembly_connection", unexpected)
                current = await asyncio.to_thread(case.prepare, user, f"cross-turn-{index}")
            assert _wire_ids(current) == tuple(expected)
            if previous is not None:
                assert current.selection.local_index.extends(previous.selection.local_index)
            case.saver.update_model_call_outcome(case.session, thread_id=case.thread, model_call_id=current.model_call_id,
                outcome="completed", dispatch_state="completed", provider_received=True)
            previous = current
        expected.append(case.output(user, f"final-{index}"))
    case.restart()
    restored = case.saver.get_context_assembly(*owner, assembly_id=previous.assembly_id)
    assert tuple(restored.selection) == tuple(previous.selection)
    assert _wire_ids(restored) == tuple(expected[:-1])


@pytest.mark.asyncio
async def test_cross_turn_prefix_requires_unchanged_bytes_and_successful_execution(admission_case, monkeypatch):
    case = admission_case
    owner = case.session, case.thread
    _, user = case.user("prefix-owner")
    async with case.saver.execution_connections(*owner):
        first = await asyncio.to_thread(case.prepare, user, "prefix-owner")
        case.saver.update_model_call_outcome(case.session, thread_id=case.thread, model_call_id=first.model_call_id,
            outcome="completed", dispatch_state="completed", provider_received=True)

    storage = case.saver._storage.storage
    path = storage.jsonl_path(case.session, thread_id=case.thread)
    # 外部同尺寸覆写，之后又有合法追加。重新读取同样内容，验证没有用缓存遮住改写。
    before = path.stat()
    path.write_bytes(path.read_bytes())
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
    _, user = case.user("after-rewrite")
    restored = []
    read = case.saver._storage.assemblies._read_context_assembly_connection

    def observe(*args, **kwargs):
        restored.append(kwargs["assembly_id"])
        return read(*args, **kwargs)

    monkeypatch.setattr(case.saver._storage.assemblies, "_read_context_assembly_connection", observe)
    with pytest.raises(asyncio.CancelledError):
        async with case.saver.execution_connections(*owner):
            assert case.saver.active_writes().predecessor is not None
            second = await asyncio.to_thread(case.prepare, user, "after-rewrite")
            assert first.assembly_id in restored
            case.saver.update_model_call_outcome(case.session, thread_id=case.thread, model_call_id=second.model_call_id,
                outcome="completed", dispatch_state="completed", provider_received=True)
            raise asyncio.CancelledError
    async with case.saver.execution_connections(*owner):
        assert case.saver.active_writes().predecessor is None


@pytest.mark.asyncio
async def test_irregular_turn_selection_shares_frozen_ranges_after_restart(admission_case, monkeypatch):
    case = admission_case
    owner = case.session, case.thread
    expected, snapshots = [], []
    for index in range(20):
        if index == 15:
            case.restart()
            storage = case.saver._storage.storage
            available = storage.read_available_items
            cold_ids = set(_wire_ids(snapshots[-1]))

            def observe(*args, cold_ids=cold_ids, available=available, **kwargs):
                assert cold_ids.isdisjoint(kwargs["item_ids"]), "冷恢复已验证的旧正文不应再次申请"
                return available(*args, **kwargs)

            monkeypatch.setattr(storage, "read_available_items", observe)
        accepted, user = case.user(f"irregular-{index}")
        expected.append(accepted["root_input_item_id"])
        async with case.saver.execution_connections(*owner):
            current = await asyncio.to_thread(case.prepare, user, f"irregular-{index}")
            assert _wire_ids(current) == tuple(expected)
            snapshots.append(current)
            call = current.model_call_id
            case.saver.update_model_call_outcome(case.session, thread_id=case.thread, model_call_id=call,
                outcome="completed", dispatch_state="completed", provider_received=True)
        # 每轮跳过不同数量的流式影子，并交替改变连续入选的长度。
        parts = tuple(ProjectionPartRef(f"part-{i}", i, "text") for i in range(1 + index % 3))
        identities = [ItemProjectionIdentity(model_call_id=call, block_id=f"{call}:block:part-{i}", block_index=i)
                      for i in range(len(parts))]
        identities.append(ItemProjectionIdentity(model_call_id=call, projection_message_id=f"final-{index}",
                                                content_part_refs=parts))
        records = tuple(CanonicalItemRecord.create(
            item_sequence=1, item_id=f"item-{index}-{i}", semantic_kind="assistant_output", payload_kind="text",
            turn_id=user.turn_id, turn_scope="turn_member", status="completed", payload="正文", wire_role="assistant",
            producer_ref={"producer_kind": "provider", "producer_id": call, "invocation_id": user.execution_id},
            projection_identity=identity,
        ) for i, identity in enumerate(identities))
        with case.scope(user):
            case.saver.append_items(case.session, records, thread_id=case.thread)
        expected.append(records[-1].item_id)
        if index % 2:
            expected.append(case.output(user, f"additional-{index}"))

    case.restart()
    with case.saver._storage.storage.read_connection(*owner) as db:
        roots, directories = db.execute("SELECT COUNT(*),COUNT(DISTINCT directory) FROM context_range_roots").fetchone()
        segments, = db.execute("SELECT COUNT(*) FROM context_range_segments").fetchone()
        logical, = db.execute("SELECT COUNT(*) FROM context_assembly_all_ranges").fetchone()
        private, = db.execute("SELECT COUNT(*) FROM context_assembly_ranges").fetchone()
        assert roots >= 8 and directories == 1
        assert segments + private < logical
        plan = db.execute(
            "EXPLAIN QUERY PLAN SELECT plan_ordinal,ref_id FROM context_assembly_selections WHERE assembly_id=?",
            (snapshots[-1].assembly_id,),
        ).fetchall()
        assert not any("MATERIALIZE context_assembly_all_ranges" in row[-1] for row in plan)
        assert any("context_range_lookup" in row[-1] and "context_start" in row[-1] for row in plan)
    for snapshot in snapshots:
        restored = case.saver.get_context_assembly(*owner, assembly_id=snapshot.assembly_id)
        assert tuple(restored.selection) == tuple(snapshot.selection)
        assert _wire_ids(restored) == _wire_ids(snapshot)


def test_acceptance_replay_does_not_select_unsealed_private_output(admission_case, monkeypatch):
    case = admission_case
    internal, intent = case.internal("old")
    output_id = case.output(internal, "old")
    first, admission = case.user("first")
    frozen = case.metadata(first)
    assert frozen == {"accepted_ingress_id": "ingress-first", "turn_id": admission.turn_id}
    late_output = case.output(internal, "late")
    _late_admission, late_intent = case.internal("late")
    storage = case.saver._storage.storage
    canonical = storage.jsonl_path(case.session, thread_id=case.thread)
    with storage.read_connection(case.session, case.thread, "") as connection:
        private_ranges = connection.execute(
            "SELECT jsonl_offset, jsonl_offset+jsonl_length FROM item_catalog WHERE item_id IN (?,?)",
            (output_id, late_output),
        ).fetchall()
    assert len(private_ranges) == 2
    reads = []
    open_path = Path.open

    def observe_open(path, mode="r", *args, **kwargs):
        stream = open_path(path, mode, *args, **kwargs)
        if path == canonical and mode == "rb":
            read = stream.read

            def observe_read(size=-1):
                start = stream.tell()
                data = read(size)
                reads.append((start, start + len(data)))
                return data

            stream.read = observe_read
        return stream

    monkeypatch.setattr(Path, "open", observe_open)
    replay, repeated_admission = case.user("first")
    assert replay["idempotent"] and repeated_admission == admission
    assert case.metadata(replay) == frozen
    sealed = case.prepare(admission, "first-user-with-late-admission")
    assert {intent.notice_item_id, output_id, late_output, late_intent.notice_item_id}.isdisjoint(_wire_ids(sealed))
    assert first["root_input_item_id"] in _wire_ids(sealed)
    assert sealed.seal_binding.notice_acceptance is None
    assert case.metadata(first) == frozen
    assert case.rows() == []
    case.restart()
    with case.scope(admission), case.saver._storage.storage.read_connection(case.session, case.thread, "") as connection:
        view_id = connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchone()[0]
        restored = case.saver._storage.checkpoints._messages_for_view(
            case.session, case.thread, "", view_id, connection=connection, execution_fenced=True,
        )
    assert all(message.id not in {intent.message_id, late_intent.message_id, "private-old", "private-late"} for message in restored)
    assert reads
    assert not [(start, end) for start, end in reads
                if any(start < private_end and private_start < end for private_start, private_end in private_ranges)]


@pytest.mark.parametrize("additional_items", [0, 64])
@pytest.mark.parametrize("scenario", ["next-turn", "tool-loop", "touched-old-pair", "removed-carrier"])
def test_next_user_extends_a_dispatched_prefix_in_the_same_epoch(
    admission_case, monkeypatch, request, additional_items: int, scenario: str,
):
    case = admission_case
    internal, _intent = case.internal("prior")
    before = case.prepare(internal, "prior-first")
    case.saver.update_model_call_outcome(case.session, thread_id=case.thread,
        model_call_id=before.model_call_id, outcome="completed", dispatch_state="completed", provider_received=True)
    output_id = case.output(internal, "prior")
    for index in range(additional_items):
        case.output(internal, f"prior-{index}")
    prior_seal = case.prepare(internal, "prior-result")
    case.saver.update_model_call_outcome(case.session, thread_id=case.thread,
        model_call_id=prior_seal.model_call_id, outcome="completed", dispatch_state="completed", provider_received=True)
    assert output_id in _wire_ids(prior_seal)
    old_sealed_bytes = canonical_json_bytes(prior_seal.to_dict())
    abandoned, _ = case.internal("abandoned")
    unsent = case.prepare(abandoned, "prior-unsent", register_call=False)
    abandoned_item, = set(_wire_ids(unsent)) - set(_wire_ids(prior_seal))
    case.saver._storage.assemblies.close_unsent_assembly(unsent)
    earlier, reminder_owner = case.user("interrupted")
    submit_execution_interruption_reminder(
        checkpointer=case.saver, session_id=case.session, thread_id=case.thread,
        active_tool_name=None, event_identity="warm-prefix", execution_id=reminder_owner.execution_id,
    )
    reminder_id = "item-checkpoint:interrupt:warm-prefix"
    accepted, user = case.user("user")
    messages = ()
    predecessor = prior_seal
    tool_loop = scenario != "next-turn"
    if tool_loop:
        emitting = case.prepare(user, "user-before-tool")
        case.saver.update_model_call_outcome(case.session, thread_id=case.thread,
            model_call_id=emitting.model_call_id, outcome="completed", dispatch_state="completed", provider_received=True)
        earlier_pair = (
            AIMessage(content="", id="earlier-assistant", response_metadata={"model_call_id": emitting.model_call_id},
                      tool_calls=[{"name": "read_file", "args": {"path": "AGENTS.md"}, "id": "earlier-read"}]),
            ToolMessage(content="首次工具结果", id="earlier-tool", tool_call_id="earlier-read", name="read_file"),
        )
        root_message = HumanMessage(
            content="真正的用户输入", id=accepted["root_input_item_id"].removeprefix("item-"),
        )

        def put_messages(key, messages, config):
            checkpoint = empty_checkpoint()
            checkpoint["id"] = key
            checkpoint["updated_channels"] = ["messages"]
            checkpoint["channel_values"] = {"messages": message_snapshot(list(messages))}
            checkpoint["channel_versions"] = {"messages": key}
            with case.scope(user):
                return case.saver.put(config, checkpoint, {"source": "loop"}, checkpoint["channel_versions"])

        config = put_messages("tool-prefix", (root_message, *earlier_pair),
                              {"configurable": {"thread_id": case.thread, "checkpoint_ns": ""}})
        predecessor = case.prepare(user, "user-with-tool", request_messages=earlier_pair)
        case.saver.update_model_call_outcome(case.session, thread_id=case.thread,
            model_call_id=predecessor.model_call_id, outcome="completed", dispatch_state="completed", provider_received=True)
        emitting_id = emitting.model_call_id if scenario == "touched-old-pair" else predecessor.model_call_id
        messages = (
            AIMessage(content="", id="warm-assistant", response_metadata={"model_call_id": emitting_id}, tool_calls=[
                {"name": "read_file", "args": {"path": "README.md"}, "id": "warm-read"},
            ]),
            ToolMessage(content="本次工具结果", id="warm-tool", tool_call_id="warm-read", name="read_file"),
        )
        with case.scope(user):
            case.saver.ensure_request_items(case.session, case.thread, turn_id=user.turn_id,
                                           execution_id=user.execution_id, messages=messages)
        retained_pair = earlier_pair[:1] if scenario == "removed-carrier" else earlier_pair
        put_messages("tool-successor", (root_message, *retained_pair, *messages), config)
        with case.saver._storage.storage.read_connection(case.session, case.thread, "") as connection:
            assert connection.execute(
                "SELECT branch.last_context_rewrite_sequence=view.control_sequence FROM checkpoints checkpoint "
                "JOIN branches branch USING(branch_id) JOIN context_views view USING(view_id) "
                "WHERE checkpoint.checkpoint_id='tool-successor'",
            ).fetchone() == (int(scenario == "removed-carrier"),)
    case.restart()
    checkpoints = case.saver._storage.checkpoints
    assemblies = case.saver._storage.assemblies
    prefix_ids = frozenset(_wire_ids(predecessor))
    body_reads = []
    read_catalog_body = item_recovery.read_catalog_body

    def observe_body(raw, **fields):
        body_reads.append((fields["item_id"], len(raw)))
        return read_catalog_body(raw, **fields)

    samples = []
    preflight_samples = []
    preflight_query_plans = {}
    bounded_selections = []
    append_only = scenario in {"next-turn", "tool-loop"}
    with case.scope(user), monkeypatch.context() as measure:
        measure.setattr(item_recovery, "read_catalog_body", observe_body)
        case.saver.ensure_request_items(
            case.session, case.thread, turn_id=user.turn_id, execution_id=user.execution_id, messages=(),
        )
        with case.saver._storage.storage.open_read_snapshot(case.session, case.thread, "") as read:
            connection = read.connection
            statement = None
            instructions = 0
            notice_instructions = 0
            selection_instructions = 0
            selection_start = 0
            statements = {}
            select_context = checkpoints.execution_context_selection

            def observe_selection(*args, **kwargs):
                nonlocal selection_instructions, selection_start
                before = instructions
                result = select_context(*args, **kwargs)
                selection_instructions = instructions - before
                if kwargs.get("sealed_prefix") is not None:
                    selection_start = before
                    bounded_selections.append(result[0])
                return result

            measure.setattr(checkpoints, "execution_context_selection", observe_selection)

            def start_statement(sql):
                nonlocal statement
                statement = sql
                if sql.startswith("WITH possible AS ("):
                    statements["notice_candidates"] = sql
                elif sql.startswith("SELECT assembly.assembly_id FROM context_assemblies assembly"):
                    statements["predecessor_eligibility"] = sql
                elif sql.startswith("SELECT item_id, context_ordinal FROM context_view_items"):
                    statements["canonical_selection"] = sql
                elif sql.startswith("WITH selected(sequence) AS (VALUES"):
                    statements["tool_closure"] = sql

            def count_instruction():
                nonlocal instructions, notice_instructions
                instructions += 1
                if statement is statements.get("notice_candidates"):
                    notice_instructions += 1
                return 0

            for _ in range(20):
                body_reads.clear()
                instructions = notice_instructions = 0
                connection.set_trace_callback(start_statement)
                connection.set_progress_handler(count_instruction, 1)
                started = time.perf_counter_ns()
                try:
                    selected_predecessor = assemblies._latest_context_assembly_id_connection(
                        connection, case.session, case.thread, checkpoint_ns="",
                    )
                    predecessor_instructions = instructions
                    selected = checkpoints.committed_context_items(read, predecessor=predecessor)
                    before_closure = instructions
                    sequences = checkpoints.selected_context_message_sequences(read, items=selected)
                    ToolProtocolBoundary(connection, sequences).validate(len(sequences))
                finally:
                    connection.set_trace_callback(None)
                    connection.set_progress_handler(None, 0)
                assert selected_predecessor == predecessor.assembly_id
                if tool_loop:
                    assert [item.semantic_kind for item in selected[-2:]] == ["tool_call", "tool_result"]
                else:
                    assert [item.item_id for item in selected[-2:]] == [reminder_id, accepted["root_input_item_id"]]
                samples.append({
                    "milliseconds": (time.perf_counter_ns() - started) / 1_000_000,
                    "predecessor_vm_steps": predecessor_instructions,
                    "selection_vm_steps": selection_instructions,
                    "materialization_vm_steps": before_closure - predecessor_instructions - selection_instructions,
                    "closure_vm_steps": instructions - before_closure,
                    "notice_vm_steps": notice_instructions,
                    "old_prefix_jsonl_bytes": sum(length for item_id, length in body_reads if item_id in prefix_ids),
                })
            plans = {name: connection.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
                     for name, sql in statements.items()}
            offsets = dict(connection.execute("SELECT item_id,jsonl_offset FROM item_catalog"))
            ranges = [(item_id, offsets[item_id], offsets[item_id] + length) for item_id, length in body_reads]
        check_preflight = case.saver._provider_preflight_closed

        def observe_preflight(snapshot, admission, assembly_id):
            nonlocal instructions, selection_instructions, selection_start
            sql = []
            instructions = selection_instructions = selection_start = 0
            body_reads.clear()
            connection = snapshot.connection
            connection.set_trace_callback(sql.append)
            connection.set_progress_handler(count_instruction, 1)
            started = time.perf_counter_ns()
            try:
                closed = check_preflight(snapshot, admission, assembly_id)
            finally:
                connection.set_trace_callback(None)
                connection.set_progress_handler(None, 0)
            preflight_samples.append({
                "closed": closed, "vm_steps": instructions,
                "prefix_guard_vm_steps": selection_start or instructions,
                "selection_vm_steps": selection_instructions,
                "suffix_check_vm_steps": instructions - selection_start - selection_instructions if selection_start else 0,
                "milliseconds": (time.perf_counter_ns() - started) / 1_000_000,
                "jsonl_reads": tuple(body_reads),
                "jsonl_ranges": [(item_id, offsets[item_id], offsets[item_id] + length) for item_id, length in body_reads],
            })
            for statement in sql:
                if "refs.block_ordinal>=" in statement or "WITH changed(sequence)" in statement:
                    preflight_query_plans[statement] = connection.execute("EXPLAIN QUERY PLAN " + statement).fetchall()
            return closed

        measure.setattr(case.saver, "_provider_preflight_closed", observe_preflight)
        for _ in range(20):
            assert case.saver.prepare_model_call_boundary(
                case.session, case.thread, turn_id=user.turn_id, execution_id=user.execution_id,
                messages=messages, validated_predecessors={}, load_predecessor=False,
            ) == (None, None if append_only else predecessor)
        assert {sample["closed"] for sample in preflight_samples} == {append_only}
        if append_only:
            new_items = ("item-warm-assistant", "item-warm-tool") if tool_loop else (
                earlier["root_input_item_id"], reminder_id, accepted["root_input_item_id"],
            )
            assert bounded_selections == [new_items] * 20
            assert all({item_id for item_id, _ in sample["jsonl_reads"]} <= set(new_items)
                       for sample in preflight_samples), preflight_samples[-1]
    elapsed = sorted(sample["milliseconds"] for sample in samples)
    provider_closure_samples = []
    provider_closure_plans = []
    provider_projections = []
    probe_ns = 0
    validate_boundary = preparation._validate_provider_tool_boundary
    project_context = preparation._project_prepared_context

    def observe_provider_closure(owner, snapshot, items, **binding):
        nonlocal probe_ns
        validate_boundary(owner, snapshot, items, **binding)
        probe_started = time.perf_counter_ns()
        connection = snapshot.connection
        statements = []
        instructions = 0

        def count_instruction():
            nonlocal instructions
            instructions += 1
            return 0

        for _ in range(20):
            statements.clear()
            body_reads.clear()
            instructions = 0
            connection.set_trace_callback(statements.append)
            connection.set_progress_handler(count_instruction, 1)
            started = time.perf_counter_ns()
            try:
                validate_boundary(owner, snapshot, items, **binding)
            finally:
                connection.set_trace_callback(None)
                connection.set_progress_handler(None, 0)
            provider_closure_samples.append({
                "milliseconds": (time.perf_counter_ns() - started) / 1_000_000,
                "vm_steps": instructions,
                "old_prefix_jsonl_bytes": sum(length for item_id, length in body_reads if item_id in prefix_ids),
            })
        provider_closure_plans.extend((sql, connection.execute("EXPLAIN QUERY PLAN " + sql).fetchall())
                                      for sql in statements)
        probe_ns = time.perf_counter_ns() - probe_started

    def observe_provider_projection(*args, **kwargs):
        projection_started = time.perf_counter_ns()
        result = project_context(*args, **kwargs)
        provider_projections.append(((time.perf_counter_ns() - projection_started) / 1_000_000, result.wire_request))
        return result

    appended_sequences = []
    select_appended = case.saver._storage.storage.appended_tool_message_sequences

    def observe_appended(connection, **selection):
        sequences = select_appended(connection, **selection)
        appended_sequences[:] = sequences if sequences is not None else []
        return sequences

    started = time.perf_counter_ns()
    with monkeypatch.context() as observe:
        observe.setattr(item_recovery, "read_catalog_body", observe_body)
        observe.setattr(preparation, "_validate_provider_tool_boundary", observe_provider_closure)
        observe.setattr(preparation, "_project_prepared_context", observe_provider_projection)
        observe.setattr(case.saver._storage.storage, "appended_tool_message_sequences", observe_appended)
        sealed = case.prepare(user, "user-first", request_messages=messages)
    prepare_ms = (time.perf_counter_ns() - started - probe_ns) / 1_000_000
    if tool_loop:
        with case.saver._storage.storage.read_connection(case.session, case.thread, "") as connection:
            message_ids = dict(connection.execute("SELECT message_sequence, message_id FROM messages"))
        earlier_messages = ["earlier-assistant", "earlier-tool"] if scenario == "touched-old-pair" else []
        assert [message_ids[sequence] for sequence in appended_sequences] == earlier_messages + ["warm-assistant", "warm-tool"]
        assert any(sql.startswith("WITH selected(sequence) AS (VALUES") for sql, _ in provider_closure_plans)
        assert all(0 < sample["vm_steps"] < 750 for sample in provider_closure_samples), (provider_closure_samples[-1], provider_closure_plans)
        assert all(sample["old_prefix_jsonl_bytes"] == 0 for sample in provider_closure_samples)
    (provider_projection_ms, wire_request), = provider_projections
    assert sealed.request_hash_preimage is None and wire_request["messages"]
    started = time.perf_counter_ns()
    wire_bytes = canonical_json_bytes(wire_request)
    encode_ms = (time.perf_counter_ns() - started) / 1_000_000
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    context.performance_dir.mkdir(parents=True, exist_ok=True)
    (context.performance_dir / f"warm-prefix-{scenario}-{additional_items}.json").write_text(
        json.dumps({
            "additional_items": additional_items,
            "prefix_items": len(prefix_ids),
            "applied_predecessor_assembly_id": predecessor.assembly_id,
            "unregistered_assembly_id": unsent.assembly_id,
            "sealed_model_call_id": sealed.model_call_id,
            "p50_ms": median(elapsed), "p95_ms": elapsed[18], "max_ms": elapsed[-1],
            "query_plans": plans,
            "last_sample_jsonl_ranges": ranges,
            "early_provider_preflight_samples": preflight_samples,
            "early_provider_preflight_query_plans": preflight_query_plans,
            "prepare_and_seal_ms": prepare_ms,
            "provider_closure_samples": provider_closure_samples,
            "provider_closure_query_plans": provider_closure_plans,
            "provider_request_materialization_ms": provider_projection_ms,
            "full_request_encode_ms": encode_ms,
            "encoded_request_bytes": len(wire_bytes),
            "samples": samples,
        }, indent=2), encoding="utf-8",
    )
    assert all(0 < sample["notice_vm_steps"] < 1000 for sample in samples)
    assert max(sample["predecessor_vm_steps"] for sample in samples) < 400
    prior = predecessor.seal_binding.prefix.state
    current = sealed.seal_binding.prefix.state
    assert current.epoch == prior.epoch
    assert current.frames[:len(prior.frames)] == prior.frames
    assert abandoned_item not in _wire_ids(sealed)
    assert _wire_ids(sealed).count(reminder_id) == 1
    assert _wire_ids(sealed).count(accepted["root_input_item_id"]) == 1
    assert case.rows() == []
    assert canonical_json_bytes(case.saver.get_context_assembly(
        case.session, case.thread, assembly_id=prior_seal.assembly_id,
    ).to_dict()) == old_sealed_bytes


def test_seal_failure_then_unknown_restart_retains_acceptance_owner(admission_case):
    case = admission_case
    internal, _intent = case.internal("recover")
    case.prepare(internal, "recover-internal")
    accepted, user = case.user("recover-user")
    frozen = case.metadata(accepted)
    with sqlite3.connect(case.saver._storage.storage.index_path(case.session, thread_id=case.thread)) as connection:
        connection.execute("CREATE TRIGGER refuse_seal BEFORE INSERT ON context_assemblies BEGIN SELECT RAISE(ABORT,'seal-rejected'); END")
    with pytest.raises(sqlite3.IntegrityError, match="seal-rejected"):
        case.prepare(user, "recover-user-failed")
    assert case.rows() == []
    assert case.saver.runtime_execution_outcome(case.session, case.thread, user.execution_id) == "unknown"
    case.restart()
    assert case.user("recover-user")[0]["idempotent"]
    assert case.metadata(accepted) == frozen
    with sqlite3.connect(case.saver._storage.storage.index_path(case.session, thread_id=case.thread)) as connection:
        connection.execute("DROP TRIGGER refuse_seal")
    sealed = case.prepare(user, "recover-user-retry")
    assert accepted["root_input_item_id"] in _wire_ids(sealed)
    assert case.rows() == []
    with case.saver._storage.storage.read_connection(case.session, case.thread, "") as connection:
        assert connection.execute("SELECT COUNT(*) FROM context_assemblies WHERE execution_id=?", (user.execution_id,)).fetchone() == (1,)


def test_real_rewind_consumes_only_its_source_transition(admission_case):
    case = admission_case
    internal, _intent = case.internal("source")
    case.prepare(internal, "source-internal")
    accepted, user = case.user("source-user")
    checkpoint = empty_checkpoint()
    checkpoint["id"] = "checkpoint-source-boundary"
    checkpoint["channel_values"] = {"messages": [HumanMessage(content="真正的用户输入", id=accepted["root_input_item_id"].removeprefix("item-"))]}
    checkpoint["channel_versions"] = {key: checkpoint["id"] for key in checkpoint["channel_values"]}
    with case.scope(user):
        config = case.saver.put({"configurable": {"thread_id": case.thread, "checkpoint_ns": ""}}, checkpoint,
            {"source": "loop", "step": 1}, checkpoint["channel_versions"])
        case.saver.rewind(config, checkpoint_id=checkpoint["id"])
    sealed = case.prepare(user, "source-user-first")
    assert sealed.seal_binding.prefix.state.epoch.reason == EpochReason.REWIND
    rows = case.rows()
    assert len(rows) == 1
    assert rows[0][0] == "rewind" and rows[0][1] == checkpoint["id"] and rows[0][2] > 0
    assert rows[0][4:6] == (None, None) and rows[0][-1] == sealed.assembly_id
    assert case.saver.load_context_source_rebuild_state(ContextSourceOwnerKey(case.session, case.thread)) is None


def test_v17_database_is_rejected_without_rewrite(admission_case):
    case = admission_case
    case.user("schema")
    path = case.saver._storage.storage.index_path(case.session, thread_id=case.thread)
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE database_meta SET schema_version=17")
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    case.restart()
    with pytest.raises(RuntimeError, match=rf"schema-incompatible.*current=17, target={ROLLOUT_SCHEMA_VERSION}"):
        case.saver.execution_admission_for_job(case.session, thread_id=case.thread, job_id="job-schema")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_three_typed_carriers_include_only_the_final_projection(admission_case):
    case = admission_case
    internal, _intent = case.internal("carriers")
    initial = case.prepare(internal, "carriers-first")
    call_id = initial.model_call_id
    checkpoint_message_id = "checkpoint-shadow"
    identities = (
        ("stream", ItemProjectionIdentity(model_call_id=call_id, block_id=f"{call_id}:block:part-0", block_index=0), ()),
        ("checkpoint", ItemProjectionIdentity(model_call_id=call_id, projection_message_id=checkpoint_message_id), ()),
        ("final", ItemProjectionIdentity(model_call_id=call_id, projection_message_id="carrier-final",
            content_part_refs=(ProjectionPartRef("part-0", 0, "text"),)),
         (ItemProvenanceRelation(relation="replaces", target_kind="projection_message", target_id=checkpoint_message_id,
                                 target_model_call_id=call_id),)),
    )
    carriers = tuple(CanonicalItemRecord.create(
        item_sequence=1, item_id=f"item-carrier-{kind}", semantic_kind="assistant_output", payload_kind="text",
        status="completed", payload="相同的私有正文", wire_role="assistant",
        producer_ref={"producer_kind": "provider", "producer_id": call_id, "invocation_id": internal.execution_id},
        projection_identity=identity, provenance_relations=relations,
    ) for kind, identity, relations in identities)
    with case.scope(internal):
        case.saver.append_items(case.session, carriers, thread_id=case.thread)
    independent = case.output(internal, "independent")
    internal_seal = case.prepare(internal, "carriers-output")
    assert set(_wire_ids(internal_seal)) & {item.item_id for item in carriers} == {"item-carrier-final"}
    assert independent in _wire_ids(internal_seal)
    assert case.saver.execution_output(case.session, case.thread, internal.execution_id)[0] == "相同的私有正文\n私有输出 independent"


def test_interrupted_resume_keeps_original_task_root(admission_case):
    case = admission_case
    internal, _intent = case.internal("resume")
    case.prepare(internal, "resume-internal")
    accepted, user = case.user("resume-user")
    frozen = case.metadata(accepted)
    with case.scope(user):
        case.activation(case.saver, plan_creation_idempotency_key="resume-original-preparation")
    case.saver.converge_execution(case.session, thread_id=case.thread, turn_id=user.turn_id,
        execution_id=user.execution_id, outcome="interrupted", turn_status="interrupted")
    case.restart()
    resumed = case.saver.resume_turn(case.session, thread_id=case.thread, job_id="job-resumed", turn_id=user.turn_id)
    resumed_admission = case.saver.execution_admission(case.session, thread_id=case.thread, execution_id=resumed["execution_id"])
    sealed = case.prepare(resumed_admission, "resume-user-seal")
    assert _wire_ids(sealed).count(accepted["root_input_item_id"]) == 1
    assert case.metadata(accepted) == frozen
    assert case.rows() == []


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_terminal_owner_before_seal_cannot_seal_next_task(admission_case, outcome):
    case = admission_case
    internal, _intent = case.internal("terminal")
    case.prepare(internal, "terminal-internal")
    _abandoned, user = case.user("abandoned")
    case.saver.converge_execution(case.session, thread_id=case.thread, turn_id=user.turn_id,
        execution_id=user.execution_id, outcome=outcome, turn_status=outcome)
    case.restart()
    with pytest.raises((RuntimeError, ValueError)):
        case.prepare(user, "terminal-refused")
    assert case.rows() == []
    next_acceptance, next_admission = case.user("new-owner")
    sealed = case.prepare(next_admission, "new-owner-seal")
    assert next_acceptance["root_input_item_id"] in _wire_ids(sealed)
    assert case.rows() == []


@pytest.mark.asyncio
async def test_fork_keeps_frozen_assembly_and_targets_its_own_next_task(
    admission_case, session_bundle_factory, fork_deadlines,
):
    case = admission_case
    internal, _intent = case.internal("fork")
    case.prepare(internal, "fork-internal")
    accepted, user = case.user("fork-user")
    sealed = case.prepare(user, "fork-user-first")
    checkpoint = empty_checkpoint()
    checkpoint["id"] = "checkpoint-after-first-request"
    checkpoint["channel_values"] = {"messages": [
        HumanMessage(content="真正的用户输入", id=accepted["root_input_item_id"].removeprefix("item-")),
        AIMessage(content="公开回答", id="fork-public-answer", response_metadata={"model_call_id": sealed.model_call_id}),
    ]}
    checkpoint["channel_versions"] = {"messages": checkpoint["id"]}
    with case.scope(user):
        case.saver.put({"configurable": {"thread_id": case.thread, "checkpoint_ns": ""}}, checkpoint,
                       {"source": "loop", "step": 1}, checkpoint["channel_versions"])
    target_session = f"ses_{create_uuid_hex()}"
    session_bundle_factory(case.sessions, target_session)
    await copy_rollout_snapshot(
        case.saver, case.session, target_session, fork_deadlines=fork_deadlines,
    )
    target_saver = RolloutCheckpointSaver(case.sessions)
    target_thread = target_saver._storage.storage.main_thread_id(target_session)
    copied = target_saver.get_context_assembly(target_session, target_thread, assembly_id=sealed.assembly_id)
    assert canonical_json_bytes(copied.to_dict()) == canonical_json_bytes(sealed.to_dict())
    target = AdmissionCase(target_saver, target_session, target_thread, case.sessions, case.wire, case.activation)
    target_accepted, target_user = target.user("fork-target")
    target_sealed = target.prepare(target_user, "fork-target-first")
    assert target_accepted["root_input_item_id"] in _wire_ids(target_sealed)
    assert target_sealed.seal_binding.notice_acceptance is None
