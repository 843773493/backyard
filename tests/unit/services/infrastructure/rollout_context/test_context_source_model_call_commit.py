"""CSM 只读准备、真实 assembly seal 与 receipt 确认的原子合同。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.item_projection import ItemSourceManifest
from app.domain.itemized.mutation_intents import (
    ApplySourceLifecycleDecision,
    ContextMutationIntent,
)
from app.services.infrastructure.rollout_context.checkpoint.durable import (
    source_activation,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.checkpoint.seal import preparation
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    CommittedContextSourceBatch,
    ContextSourceDescriptor,
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.delta import (
    source_content_hash,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.source_observation import (
    SourceObservation,
    build_source_lifecycle_decision,
)
from tests.support.rollout.skill_catalog import load_fixture_skill


def _descriptor(source_id: str, name: str) -> ContextSourceDescriptor:
    return ContextSourceDescriptor(
        source_id=source_id, source_kind="skill", name=name,
        description=name + " 工作流",
        internal_locator="/.bkyd/skills/" + name + "/SKILL.md",
    )


def _activate(manager: ContextSourceManager, source_id: str, name: str, content: str) -> None:
    manager.register(_descriptor(source_id, name))
    load_fixture_skill(manager, name, content)


def _source_owner_snapshot(saver, owner):
    control = saver.load_context_source_control_states(owner)
    items = tuple(saver._storage.storage.read_items(owner.session_id, owner.thread_id))
    with closing(
        saver._storage.storage._connect(owner.thread_id, session_id=owner.session_id),
    ) as connection:
        commits = tuple(
            tuple(row) for row in connection.execute(
                "SELECT * FROM storage_commits ORDER BY commit_id",
            )
        )
    return control, items, commits


def test_prepare_pending_is_readonly_and_sealed_receipt_is_idempotent(source_seal_case):
    events = []
    manager = source_seal_case.manager(lifecycle_event_sink=events.append)
    _activate(manager, "src_a", "a", "alpha")
    before = source_seal_case.saver.load_context_source_control_states(source_seal_case.owner)
    batch = manager.prepare_pending()
    assert batch is not None
    assert manager.prepare_pending() == batch
    assert source_seal_case.saver.load_context_source_control_states(source_seal_case.owner) == before
    assert before[0].latest_visible_committed_revision is None
    assert events == []

    receipt, binding = source_seal_case.seal(manager)
    assert isinstance(receipt, CommittedContextSourceBatch)
    assert receipt.deltas == batch.deltas
    assert receipt.assembly_id == binding.prefix.assembly_id
    assert [event.kind for event in events] == ["committed"]
    assert manager.prepare_pending() is None
    assert manager.acknowledge_sealed_pending(batch, binding) == receipt
    assert [event.kind for event in events] == ["committed"]


def test_seal_rejects_changed_source_cut_before_publish(source_seal_case):
    case = source_seal_case
    manager = case.manager()
    _activate(manager, "src_a", "a", "冻结正文")
    before = case.saver.load_context_source_control_states(case.owner)
    pending = manager.prepare_pending()
    with closing(case.saver._storage.storage._connect(case.owner.thread_id, session_id=case.owner.session_id)) as connection:
        # 位置格式合法，但它已经不再指向本次采用时核准的输入前沿。
        connection.execute(
            "CREATE TRIGGER move_source_cut AFTER INSERT ON context_assembly_selection_uses "
            "WHEN NEW.source_cut_position_kind='after_canonical' BEGIN "
            "UPDATE context_assembly_selection_uses SET source_cut_item_id='other-item' "
            "WHERE seal_sequence=NEW.seal_sequence AND plan_ordinal=NEW.plan_ordinal; END"
        )
        with pytest.raises(RuntimeError, match="context assembly selection manifest"):
            case.seal(manager)
        assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (0,)
    assert case.saver.load_context_source_control_states(case.owner) == before
    assert manager.prepare_pending() == pending


def test_failed_real_seal_never_advances_memory_applied_or_events(source_seal_case):
    events = []
    manager = source_seal_case.manager(lifecycle_event_sink=events.append)
    _activate(manager, "src_a", "a", "alpha")
    batch = manager.prepare_pending()
    owner, saver = source_seal_case.owner, source_seal_case.saver
    before = saver.load_context_source_control_states(owner)
    with closing(saver._storage.storage._connect(owner.thread_id, session_id=owner.session_id)) as connection:
        connection.execute(
            "CREATE TRIGGER refuse_source_seal BEFORE INSERT ON context_assemblies "
            "BEGIN SELECT RAISE(ABORT, 'injected assembly failure'); END"
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError, match="injected assembly failure"):
            source_seal_case.seal(manager)
        assert events == []
        assert manager.prepare_pending() == batch
        assert saver.load_context_source_control_states(owner) == before
        assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (0,)
        connection.execute("DROP TRIGGER refuse_source_seal")
        connection.commit()

    receipt, _ = source_seal_case.seal(manager)
    assert receipt.deltas == batch.deltas
    assert [event.kind for event in events] == ["committed"]
    (stored,) = saver.load_context_source_control_states(owner)
    assert stored.latest_visible_committed_revision == stored.latest_revision


def test_activation_is_applied_by_one_seal_without_source_mutation_intent(source_seal_case, monkeypatch):
    consume = source_seal_case.saver.consume_mutation_intent

    def refuse_source_intent(
        intent: ContextMutationIntent, connection: sqlite3.Connection | None = None,
    ) -> None:
        if isinstance(intent, ApplySourceLifecycleDecision):
            pytest.fail("model-call 来源只能由 seal 原子应用，不能再提交 source intent")
        consume(intent, connection)

    monkeypatch.setattr(source_seal_case.saver, "consume_mutation_intent", refuse_source_intent)
    manager = source_seal_case.manager()
    _activate(manager, "src_a", "a", "alpha")
    batch = manager.prepare_pending()
    assert batch.deltas[0].kind == "activation"
    _, binding = source_seal_case.seal(manager)
    (applied,) = binding.source_revisions
    assert applied.source_id == "src_a"
    assert applied.revision == batch.deltas[0].revision
    assert applied.previous_revision is None


@pytest.mark.parametrize("conflict", ["first", "later", "before_corruption"])
def test_skill_seal_rejects_superseded_selection_and_rolls_back_batch(
    source_seal_case, monkeypatch, conflict,
):
    case = source_seal_case
    events = []
    manager = case.manager(lifecycle_event_sink=events.append)
    for suffix in ("a", "b", "c", "z"):
        _activate(manager, "src_" + suffix, suffix, "冻结正文 " + suffix)
    before = case.saver.load_context_source_control_states(case.owner)
    pending = manager.prepare_pending()
    apply_sources = source_activation.ContextSourceActivationMixin._apply_sealed_context_sources
    injected = False

    def supersede(context_store, connection, snapshot, *, previous, deferred_observations):
        nonlocal injected
        injected = True
        target = "b" if conflict == "later" else "a"
        # 保持 Python strip 的 Unicode 空白语义；同名较晚选择必须取代旧 pending。
        connection.execute(
            "UPDATE context_source_control_states SET name=?,selection_sequence=2 "
            "WHERE session_id=? AND thread_id=? AND source_id='src_c'",
            ("\u2003" + target + "\u2003", case.owner.session_id, case.owner.thread_id),
        )
        if conflict == "before_corruption":
            connection.execute(
                "UPDATE context_source_control_states SET name='' "
                "WHERE session_id=? AND thread_id=? AND source_id='src_z'",
                (case.owner.session_id, case.owner.thread_id),
            )
        return apply_sources(context_store, connection, snapshot, previous=previous, deferred_observations=deferred_observations)

    monkeypatch.setattr(source_activation.ContextSourceActivationMixin, "_apply_sealed_context_sources", supersede)
    with pytest.raises(ItemSchemaError, match="skill-selection-conflict: 待封存来源已被同名新选择取代"):
        case.seal(manager)
    assert injected
    assert case.saver.load_context_source_control_states(case.owner) == before
    assert manager.prepare_pending() == pending and events == []
    with closing(case.saver._storage.storage._connect(case.owner.thread_id, session_id=case.owner.session_id)) as connection:
        assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (0,)


def test_seal_requires_the_selected_revision_not_only_source_identity(source_seal_case, monkeypatch):
    case = source_seal_case
    manager = case.manager()
    manager.register(ContextSourceDescriptor(
        source_id="instruction:versioned", source_kind="agent_instructions", name="版本化来源",
        description="选集版本校验", internal_locator="runtime:versioned", root_placement="root_eligible",
    ), tracking_status="tracked")
    manager.observe("instruction:versioned", "初始正文", revision="version:1")
    case.seal(manager)
    manager.observe("instruction:versioned", "待封存正文", revision="version:2")
    before = case.saver.load_context_source_control_states(case.owner)
    pending = manager.prepare_pending()
    apply_sources = source_activation.ContextSourceActivationMixin._apply_sealed_context_sources

    def unselected_revision(context_store, connection, snapshot, *, previous, deferred_observations):
        # control 与回执自洽，但前缀只含 version:1/2；不能用身份相同冒充版本已选中。
        connection.execute(
            "UPDATE context_source_control_states SET latest_revision='version:unselected' "
            "WHERE session_id=? AND thread_id=? AND source_id='instruction:versioned'",
            (case.owner.session_id, case.owner.thread_id),
        )
        binding = replace(snapshot.seal_binding, source_revisions=tuple(
            replace(source, revision="version:unselected") if source.source_id == "instruction:versioned" else source
            for source in snapshot.seal_binding.source_revisions
        ))
        return apply_sources(context_store, connection, replace(snapshot, seal_binding=binding), previous=previous, deferred_observations=deferred_observations)

    monkeypatch.setattr(source_activation.ContextSourceActivationMixin, "_apply_sealed_context_sources", unselected_revision)
    with pytest.raises(ItemSchemaError, match="applied source 没有真实 selected frame"):
        case.seal(manager)
    assert case.saver.load_context_source_control_states(case.owner) == before
    assert manager.prepare_pending() == pending
    with closing(case.saver._storage.storage._connect(case.owner.thread_id, session_id=case.owner.session_id)) as connection:
        assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (1,)


@pytest.mark.parametrize(
    "root_placement,policy_key",
    [("root_eligible", "filesystem_rules"), ("tail_only", None)],
)
def test_real_lifecycle_preserves_descriptor_root_policy(source_seal_case, root_placement, policy_key):
    manager = source_seal_case.manager()
    manager.register(
        ContextSourceDescriptor(
            source_id="instruction:R06", source_kind="filesystem_rules",
            name="Filesystem 规则", description="文件访问规则",
            internal_locator="instruction-producer://R06",
            root_placement=root_placement, policy_key=policy_key,
        ), tracking_status="tracked",
    )
    manager.observe("instruction:R06", "遵守工作区路径规则", revision=source_content_hash("遵守工作区路径规则"))
    selected = ToolSetSnapshot(
        selection_revision=sha256_jcs({"read_file": True}),
        tools=({"name": "read_file", "parameters": {"type": "object"}},),
        policy_keys=("filesystem_rules",),
    )
    _, binding = source_seal_case.seal(manager, tool_set=selected)
    if root_placement == "root_eligible":
        assert binding.root is not None
        assert [source.source_identity for source in binding.root.sources] == ["instruction:R06"]
    else:
        assert any(ref.source_identity == "instruction:R06" for frame in binding.prefix.state.frames for ref in frame.item_refs)


def test_first_observation_preserves_semantic_revision_through_prepare_and_seal(source_seal_case):
    manager = source_seal_case.manager()
    manager.register(
        ContextSourceDescriptor(
            source_id="instruction:R01", source_kind="agent_instructions", name="Agent 说明",
            description="Agent 说明", internal_locator="instruction-producer://R01",
            root_placement="root_eligible",
        ), tracking_status="tracked",
    )
    assert manager.observe("instruction:R01", "第一版说明", revision="agent-config-revision:7").status == "accepted"
    batch = manager.prepare_pending()
    assert batch.deltas[0].revision == "agent-config-revision:7"
    assert batch.deltas[0].content_hash != batch.deltas[0].revision
    assert batch.deltas[0].observation_provenance == ("agent-config-revision:7",)
    (stored,) = source_seal_case.saver.load_context_source_control_states(source_seal_case.owner)
    assert stored.latest_revision == "agent-config-revision:7"
    assert stored.latest_visible_committed_revision is None
    _, binding = source_seal_case.seal(manager)
    assert binding.source_revisions[0].revision == "agent-config-revision:7"
    assert manager.observe("instruction:R01", "第二版说明", revision="agent-config-revision:8").status == "accepted"
    second = manager.prepare_pending().deltas[0]
    assert second.revision == "agent-config-revision:8"
    assert second.previous_revision == "agent-config-revision:7"
    assert second.observation_provenance == ("agent-config-revision:8",)


@pytest.mark.parametrize("decision_kind", ["base", "delta", "rebuild"])
@pytest.mark.parametrize("sealed", [False, True], ids=["pending", "sealed"])
def test_ordinary_lifecycle_intent_keeps_visible_revision_until_real_seal(
    source_seal_case, tmp_path, decision_kind, sealed,
):
    manager = source_seal_case.manager()
    _activate(manager, "src_a", "a", "已封存正文")
    if sealed:
        source_seal_case.seal(manager)
    saver, owner = source_seal_case.saver, source_seal_case.owner
    (before_state,) = saver.load_context_source_control_states(owner)
    prior_visible_revision = before_state.latest_visible_committed_revision
    assert prior_visible_revision == (before_state.latest_revision if sealed else None)
    assert before_state.selection_sequence > 0
    assert before_state.latest_visible_selection_sequence == (
        before_state.selection_sequence if sealed else 0
    )

    prior_items = saver._storage.storage.read_items(owner.session_id, owner.thread_id)
    prior_last_sequence = max(
        (item.item_sequence for item in prior_items), default=0,
    )
    content = f"{decision_kind} 生命周期 intent 正文"
    observation = SourceObservation(
        owner=owner,
        source_id="src_a",
        source_kind="skill",
        name="a",
        revision=f"ordinary-{decision_kind}-revision",
        requested_mode="tracked",
        from_revision=(
            before_state.latest_revision if decision_kind == "delta" else None
        ),
        content=content,
    )
    decision = build_source_lifecycle_decision(
        observation, decision_kind=decision_kind,
    )
    assert decision.revision is not None

    saver.consume_mutation_intent(decision)
    (after_state,) = saver.load_context_source_control_states(owner)
    assert after_state.latest_visible_committed_revision == prior_visible_revision
    assert after_state.selection_sequence == before_state.selection_sequence
    assert after_state.latest_visible_selection_sequence == before_state.latest_visible_selection_sequence
    assert after_state.latest_revision == decision.revision
    assert after_state.tracking_status == "tracked"
    assert after_state.state_revision == before_state.state_revision + 1

    (item,) = saver._storage.storage.read_items(
        owner.session_id, owner.thread_id, item_ids=(decision.item_id,),
    )
    assert item.payload == content
    assert item.source_manifest == ItemSourceManifest(
        decision.revision, "internal", "public",
    )
    assert item.item_sequence == prior_last_sequence + 1
    assert item.source_revision == decision.revision and "content_hash" not in item.to_dict()

    saver.consume_mutation_intent(decision)
    (replayed_state,) = saver.load_context_source_control_states(owner)
    (replayed_item,) = saver._storage.storage.read_items(
        owner.session_id, owner.thread_id, item_ids=(decision.item_id,),
    )
    assert replayed_state == after_state
    assert replayed_item == item

    restored_saver = RolloutCheckpointSaver(
        tmp_path / ".bkyd" / "sessions",
    )
    (restored_state,) = restored_saver.load_context_source_control_states(owner)
    (restored_item,) = restored_saver._storage.storage.read_items(
        owner.session_id, owner.thread_id, item_ids=(decision.item_id,),
    )
    assert restored_state == after_state
    assert restored_item == item


@pytest.mark.parametrize(
    "decision_kind", ["base", "delta", "rebuild", "observe_pending"],
)
def test_owner_rejects_source_decision_without_canonical_item(
    source_seal_case, decision_kind,
):
    saver, owner = source_seal_case.saver, source_seal_case.owner
    observation = SourceObservation(
        owner=owner,
        source_id=f"missing-item:{decision_kind}",
        source_kind="skill",
        name=f"missing-item-{decision_kind}",
        revision=f"revision-{decision_kind}",
        requested_mode="tracked",
        from_revision="previous-revision" if decision_kind == "delta" else None,
        content="冻结来源正文",
    )
    decision = build_source_lifecycle_decision(
        observation,
        decision_kind=decision_kind,
        pending_only=(decision_kind == "observe_pending"),
    )
    before = _source_owner_snapshot(saver, owner)
    with pytest.raises(ValueError, match="必须携带对应 CanonicalItemRecord"):
        saver.apply_source_lifecycle_decision(decision, None)
    assert _source_owner_snapshot(saver, owner) == before


@pytest.mark.parametrize(
    "decision_kind,requested_mode,tracking_status",
    [("track", "tracked", "tracked"), ("untrack", "untrack", "untracked")],
)
def test_control_decision_keeps_itemless_contract_at_owner(
    source_seal_case, decision_kind, requested_mode, tracking_status,
):
    saver, owner = source_seal_case.saver, source_seal_case.owner
    source_observation = SourceObservation(
        owner=owner, source_id="control-source", source_kind="skill",
        name="control-source", revision="source-revision",
        requested_mode="tracked", content="source item",
    )
    source_decision = build_source_lifecycle_decision(
        source_observation, decision_kind="base",
    )
    saver.consume_mutation_intent(source_decision)
    (item,) = saver._storage.storage.read_items(
        owner.session_id, owner.thread_id, item_ids=(source_decision.item_id,),
    )

    observation = SourceObservation(
        owner=owner, source_id=f"{decision_kind}-source", source_kind="skill",
        name=f"{decision_kind}-source", revision="control-revision",
        requested_mode=requested_mode, content=None,
    )
    decision = build_source_lifecycle_decision(
        observation, decision_kind=decision_kind,
    )
    before = _source_owner_snapshot(saver, owner)
    assert saver.apply_source_lifecycle_decision(decision, None) == ()
    after_control, after_items, after_commits = _source_owner_snapshot(saver, owner)
    assert after_items == before[1]
    assert after_commits == before[2]
    (control_state,) = tuple(
        state for state in after_control if state.source_id == decision.source_id
    )
    assert control_state.tracking_status == tracking_status

    before_invalid_item = _source_owner_snapshot(saver, owner)
    with pytest.raises(ValueError, match="不得携带.*CanonicalItemRecord"):
        saver.apply_source_lifecycle_decision(decision, item)
    assert _source_owner_snapshot(saver, owner) == before_invalid_item


@pytest.mark.parametrize("revision", ["", 7])
def test_invalid_observation_revision_is_rejected_without_hash_fallback(revision):
    manager = ContextSourceManager()
    manager.register(_descriptor("src_a", "a"), tracking_status="tracked")
    with pytest.raises(ValueError, match="revision 必须由来源 owner 提供非空字符串"):
        manager.observe("src_a", "beta", revision=revision)


def test_frozen_batch_keeps_source_arriving_after_seal_pending(source_seal_case, monkeypatch):
    events = []
    manager = source_seal_case.manager(lifecycle_event_sink=events.append)
    _activate(manager, "src_a", "a", "alpha")
    original_batch = manager.prepare_pending()
    original = preparation._adopt_request

    def seal_then_activate(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        _activate(manager, "src_b", "b", "beta")
        return snapshot

    monkeypatch.setattr(preparation, "_adopt_request", seal_then_activate)
    receipt, _ = source_seal_case.seal(manager)
    assert receipt.deltas == original_batch.deltas
    assert [event.source_id for event in events] == ["src_a"]
    pending = manager.prepare_pending()
    assert [delta.source_id for delta in pending.deltas] == ["src_b"]
    stored = {state.source_id: state for state in source_seal_case.saver.load_context_source_control_states(source_seal_case.owner)}
    assert stored["src_a"].latest_visible_committed_revision == stored["src_a"].latest_revision
    assert stored["src_b"].latest_visible_committed_revision is None

    monkeypatch.setattr(preparation, "_adopt_request", original)
    source_seal_case.seal(manager)
    assert [event.source_id for event in events] == ["src_a", "src_b"]
    assert manager.prepare_pending() is None


def test_omitted_deactivation_stays_pending_until_selected(source_seal_case):
    case = source_seal_case
    events = []
    manager = case.manager(lifecycle_event_sink=events.append)
    source_id = "instruction:withdrawn"
    manager.register(ContextSourceDescriptor(
        source_id=source_id, source_kind="agent_instructions", name="可撤回指令",
        description="失效回执校验", internal_locator="runtime:withdrawn",
        inactive_revision="version:off",
    ), tracking_status="tracked")
    manager.observe(source_id, "生效正文", revision="version:on")
    _, previous = case.seal(manager)
    manager.observe(source_id, "", revision="version:off")
    batch = manager.prepare_pending()
    before = case.saver.load_context_source_control_states(case.owner)
    observed = tuple(events)
    # 旧回执、只选中其他来源的回执，都不能确认这条待发的停用说明。
    for binding in (previous, replace(previous, source_revisions=())):
        with pytest.raises(RuntimeError, match="context-source-seal-receipt-conflict"):
            manager.acknowledge_sealed_pending(batch, binding)
        assert manager.prepare_pending() == batch
        assert case.saver.load_context_source_control_states(case.owner) == before
        assert tuple(events) == observed
    receipt, binding = case.seal(manager)
    assert receipt.deltas == batch.deltas
    assert manager.acknowledge_sealed_pending(batch, binding) == receipt
    manager.observe(source_id, "", revision="version:off")
    assert manager.prepare_pending() is None
    assert [event.revision for event in events if event.kind == "committed"] == ["version:on", "version:off"]


def test_acknowledgment_rejects_drifted_batch_without_memory_or_event_advance(source_seal_case):
    events = []
    manager = source_seal_case.manager(lifecycle_event_sink=events.append)
    _activate(manager, "src_a", "a", "alpha")
    batch = manager.prepare_pending()
    # 另一真实 CSM 使用同一 durable desired 封存，当前待确认 CSM 尚未推进内存。
    sealing_manager = source_seal_case.manager()
    _activate(sealing_manager, "src_a", "a", "alpha")
    _, binding = source_seal_case.seal(sealing_manager)
    assert events == []
    changed = replace(batch.deltas[0], revision="semantic-revision:drifted")
    with pytest.raises(ValueError, match="冻结 delta 与完整 source snapshot 不一致"):
        replace(batch, deltas=(changed,))
    drifted = replace(
        batch, deltas=(changed,),
        sources=(replace(batch.sources[0], revision=changed.revision),),
    )
    with pytest.raises(RuntimeError, match="seal-receipt-conflict"):
        manager.acknowledge_sealed_pending(drifted, binding)
    assert events == []
    assert manager.prepare_pending() == batch
    receipt = manager.acknowledge_sealed_pending(batch, binding)
    assert receipt.deltas == batch.deltas
    assert [event.kind for event in events] == ["committed"]


def test_pure_memory_acknowledgment_reuses_real_seal_receipt(source_seal_case):
    events = []
    manager = ContextSourceManager(lifecycle_event_sink=events.append)
    _activate(manager, "src_a", "a", "alpha")
    batch = manager.prepare_pending()
    sealing_manager = source_seal_case.manager()
    _activate(sealing_manager, "src_a", "a", "alpha")
    _, binding = source_seal_case.seal(sealing_manager)
    first = manager.acknowledge_sealed_pending(batch, binding)
    assert manager.acknowledge_sealed_pending(batch, binding) == first
    assert manager.prepare_pending() is None
    assert len(events) == 1


def test_acknowledgment_reads_real_port_without_writing_or_consuming_intent(source_seal_case, monkeypatch):
    manager = source_seal_case.manager()
    _activate(manager, "src_a", "a", "alpha")
    batch = manager.prepare_pending()
    sealing_manager = source_seal_case.manager()
    _activate(sealing_manager, "src_a", "a", "alpha")
    _, binding = source_seal_case.seal(sealing_manager)
    before = source_seal_case.saver.load_context_source_control_states(source_seal_case.owner)

    def refuse_write(*args, **kwargs):
        raise AssertionError("receipt 确认不得调用 source control writer")

    monkeypatch.setattr(source_seal_case.saver, "context_source_control_batch", refuse_write)
    monkeypatch.setattr(source_seal_case.saver, "consume_mutation_intent", refuse_write)
    receipt = manager.acknowledge_sealed_pending(batch, binding)
    assert receipt.deltas == batch.deltas
    assert source_seal_case.saver.load_context_source_control_states(source_seal_case.owner) == before


@pytest.mark.parametrize("received", ["unregistered", False, True, None],
                         ids=["unregistered", "unsent", "received", "unknown"])
def test_only_confirmed_unsent_closure_restores_predecessor_source(source_seal_case, received):
    case = source_seal_case
    saver, owner = case.saver, case.owner
    manager = case.manager()
    descriptor = ContextSourceDescriptor(
        source_id="instruction:delivery", source_kind="agent_instructions", name="应用回执",
        description="核验失败请求的来源切点", internal_locator="instruction-producer://delivery",
    )
    manager.register(descriptor, tracking_status="tracked")
    for attempt, revision in enumerate(("A", "B"), start=1):
        manager.observe(descriptor.source_id, revision, revision=revision)
        batch = manager.prepare_pending()
        assert batch is not None
        receipt, binding = case.seal(manager)
        snapshot = saver.get_context_assembly(owner.session_id, owner.thread_id, assembly_id=receipt.assembly_id)
        if attempt == 2 and received == "unregistered":
            saver.close_unsent_assembly(snapshot)
            break
        saver.register_model_call(
            owner.session_id, thread_id=owner.thread_id, execution_id=snapshot.execution_id,
            model_call_id=snapshot.model_call_id, attempt=attempt, provider="source-contract",
            assembly_id=snapshot.assembly_id, dispatch_state="dispatched",
        )
        saver.update_model_call_outcome(
            owner.session_id, thread_id=owner.thread_id, model_call_id=snapshot.model_call_id,
            outcome="completed" if attempt == 1 else "failed",
            dispatch_state="completed" if attempt == 1 else "failed",
            provider_received=True if attempt == 1 else received,
        )

    stored, = saver.load_context_source_control_states(owner)
    baseline = "A" if received in (False, "unregistered") else "B"
    assert stored.latest_visible_committed_revision == baseline
    assert stored.latest_revision == "B"
    if received is None:
        return
    manager.refresh_control_states()
    manager.restore_committed_baseline(descriptor.source_id, lambda revision: revision)
    manager.observe(descriptor.source_id, "C", revision="C")
    # B 的落库回执晚于 C 的观察，不得把已关闭的 B 重新设为基准，也不能吞掉 C。
    before = saver.load_context_source_control_states(owner)
    assert manager.confirm_adoption(batch, binding) == receipt
    assert saver.load_context_source_control_states(owner) == before
    delta, = manager.prepare_sources().deltas
    assert delta.previous_revision == baseline
    assert f"-{baseline}" in delta.content and "+C" in delta.content
    _, binding = case.seal(manager)
    assert binding.previous_assembly_id == (snapshot.seal_binding.previous_assembly_id if baseline == "A"
                                            else snapshot.assembly_id)
