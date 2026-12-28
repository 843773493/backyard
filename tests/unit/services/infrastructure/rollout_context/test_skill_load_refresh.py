"""显式 Skill 刷新、互斥模式和失败原子性；applied 由真实 seal 推进。"""

from dataclasses import replace

import pytest

from app.agents.skill_context import install_frozen_skill_catalog
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.serde.epoch import context_seal_binding_to_dict
from app.prompting.validation import parse_root_section
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceDescriptor,
    SkillCatalogActivationSnapshot,
    SkillCatalogBinding,
    SkillCatalogSnapshotConflict,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.delta import (
    source_content_hash,
)


def _catalog(body: str, *, revision: str | None = None) -> SkillCatalogActivationSnapshot:
    binding = SkillCatalogBinding(
        name="demo", resource_id="demo:activation", entry_identity="demo",
        display_uri="backyard://workspace/test/resources/skills/demo/SKILL.md",
        activation_revision=revision or source_content_hash(body), body=body,
    )
    return SkillCatalogActivationSnapshot("catalog:" + binding.activation_revision, {"demo": binding})


@pytest.fixture
def skill_manager(source_seal_case):
    manager = source_seal_case.manager()
    binding = _catalog("v1\n").entries["demo"]
    manager.register(ContextSourceDescriptor(
        source_id="skill:demo", source_kind="skill", name="demo", description="测试",
        internal_locator=binding.display_uri, resource_uri=binding.display_uri,
    ))
    return manager


def test_frozen_catalog_shares_only_current_rebuild_read(source_seal_case, skill_manager, monkeypatch):
    catalog = _catalog("v1\n")
    skill_manager.load_skill("demo", "tracked", activation_snapshot=catalog)
    saver = source_seal_case.saver
    load = saver.load_context_source_rebuild_state
    reads = []

    def counted(owner, **kwargs):
        reads.append(owner)
        return load(owner, **kwargs)

    monkeypatch.setattr(saver, "load_context_source_rebuild_state", counted)
    rebuild = load(source_seal_case.owner)
    assert rebuild is None
    install_frozen_skill_catalog(
        skill_manager, catalog, include_instructions=True, pending_catalog=catalog, rebuild=rebuild,
    )
    assert reads == []
    for count in (1, 2):
        install_frozen_skill_catalog(skill_manager, catalog, include_instructions=True, pending_catalog=catalog)
        assert reads == [source_seal_case.owner] * count


@pytest.mark.parametrize("first,second", [("tracked", "snapshot"), ("snapshot", "tracked")])
def test_same_visible_revision_changes_mode_without_new_frame(source_seal_case, skill_manager, first, second):
    manager = skill_manager
    frozen = _catalog("v1\n")
    manager.load_skill("demo", first, activation_snapshot=frozen)
    _, binding = source_seal_case.seal(manager)
    before = canonical_json_bytes(context_seal_binding_to_dict(binding))
    controls = source_seal_case.saver.load_context_source_control_states(source_seal_case.owner)
    for _ in range(2):
        receipt = manager.load_skill("demo", second, activation_snapshot=frozen)
        assert (receipt.mode, receipt.tracked, receipt.append_status, receipt.queued) == (
            second, second == "tracked", "already_active", False,
        )
        assert manager.prepare_pending() is None
    stored = source_seal_case.saver.load_context_source_control_states(source_seal_case.owner)[0]
    assert stored.latest_visible_committed_revision == frozen.entries["demo"].activation_revision
    assert stored.state_revision == controls[0].state_revision + 1
    assert canonical_json_bytes(context_seal_binding_to_dict(binding)) == before


@pytest.mark.parametrize("mode", ["snapshot", "tracked"])
def test_explicit_frozen_revision_replaces_automatic_pending(source_seal_case, skill_manager, mode):
    manager = skill_manager
    old = _catalog("v1\n")
    manager.load_skill("demo", "tracked", activation_snapshot=old)
    _, sealed = source_seal_case.seal(manager)
    manager.observe("skill:demo", "automatic-v3\n", revision=source_content_hash("automatic-v3\n")).require_tracked()
    manager.mark_pending_observation("skill:demo", "automatic-v4")
    explicit = _catalog("explicit-v2\n")
    receipt = manager.load_skill("demo", mode, activation_snapshot=explicit)
    pending = manager.prepare_pending()
    assert pending is not None
    assert pending.sources[0].content == "explicit-v2\n"
    assert pending.sources[0].applied_revision == old.entries["demo"].activation_revision
    assert pending.sources[0].tracked == (mode == "tracked")
    assert receipt.revision == explicit.entries["demo"].activation_revision
    assert manager.pending_observation_count() == 0
    if mode == "snapshot":
        assert manager.observe("skill:demo", "ignored-v5", revision=source_content_hash("ignored-v5")).status == "not_tracked"
    _, refreshed = source_seal_case.seal(manager)
    assert refreshed.prefix.state.frames[:len(sealed.prefix.state.frames)] == sealed.prefix.state.frames
    assert refreshed.prefix.state.frames[-1].item_refs[0].source_revision == receipt.revision
    assert "explicit-v2" in refreshed.prefix.state.frames[-1].content
    assert "automatic-v3" not in refreshed.prefix.state.frames[-1].content
    source = parse_root_section(refreshed.prefix.state.frames[-1].content, tag="context_sources")["sources"][0]
    assert (source["operation"], source["representation"], source["body"]) == (
        "replace", "full", explicit.entries["demo"].body,
    )
    assert "base_revision" not in source and "revision" not in source
    assert source["source_tracking_at_seal"] == ("tracked" if mode == "tracked" else "untracked")
    assert refreshed.source_revisions[-1].previous_revision == old.entries["demo"].activation_revision


def test_failed_snapshot_keeps_control_pending_and_published_state(source_seal_case, skill_manager, monkeypatch):
    manager = skill_manager
    manager.load_skill("demo", "tracked", activation_snapshot=_catalog("v1\n"))
    source_seal_case.seal(manager)
    manager.observe("skill:demo", "automatic-v3\n", revision=source_content_hash("automatic-v3\n")).require_tracked()
    manager.mark_pending_observation("skill:demo", "automatic-v4")
    controls = source_seal_case.saver.load_context_source_control_states(source_seal_case.owner)
    pending = manager.prepare_sources()
    published = dict(manager._published_source_revisions)
    persist = source_seal_case.saver.context_source_control_batch

    def refuse(_owner, _source_ids):
        raise RuntimeError("injected activation failure")

    monkeypatch.setattr(source_seal_case.saver, "context_source_control_batch", refuse)
    with pytest.raises(RuntimeError, match="injected activation failure"):
        manager.load_skill("demo", "snapshot", activation_snapshot=_catalog("explicit-v2\n"))
    assert source_seal_case.saver.load_context_source_control_states(source_seal_case.owner) == controls
    assert manager.prepare_sources() == pending
    assert manager.pending_observation_count() == 1
    assert manager._published_source_revisions == published
    monkeypatch.setattr(source_seal_case.saver, "context_source_control_batch", persist)
    receipt = manager.load_skill("demo", "snapshot", activation_snapshot=_catalog("explicit-v2\n"))
    assert receipt.tracked is False
    source_seal_case.seal(manager)


def test_same_revision_different_body_cannot_change_mode(skill_manager):
    manager = skill_manager
    frozen = _catalog("v1\n")
    manager.load_skill("demo", "tracked", activation_snapshot=frozen)
    pending = manager.prepare_sources()
    forged = replace(frozen.entries["demo"], body="forged\n")
    with pytest.raises(SkillCatalogSnapshotConflict, match="同一 Skill revision"):
        manager.load_skill("demo", "snapshot", activation_snapshot=replace(
            frozen, entries={"demo": forged}, sources={forged.display_uri: forged},
        ))
    assert manager.prepare_sources() == pending
    assert manager.source_observation_state("skill:demo")[0] == "tracked"


def test_source_switch_does_not_promote_cancelled_candidate_on_tool_rebase(source_seal_case):
    manager = source_seal_case.manager()
    original = _catalog("sealed-old\n")
    binding = original.entries["demo"]
    manager.register(ContextSourceDescriptor(
        source_id="skill:demo", source_kind="skill", name="demo", description="原来源",
        internal_locator=binding.display_uri, resource_uri=binding.display_uri,
        root_placement="root_eligible",
    ))
    manager.install_skill_activation_snapshot(original)
    manager.load_skill("demo", "tracked")
    source_seal_case.seal(manager)
    manager.observe("skill:demo", "cancelled-auto\n", revision=source_content_hash("cancelled-auto\n")).require_tracked()
    replacement = replace(
        binding, entry_identity="replacement", resource_id="replacement:activation",
        display_uri=binding.display_uri.replace("/demo/", "/replacement/"),
        activation_revision=source_content_hash("new-body\n"), body="new-body\n",
    )
    manager.load_skill("demo", activation_snapshot=SkillCatalogActivationSnapshot("catalog-new", {"demo": replacement}))
    pending = manager.prepare_pending()
    assert pending is not None
    assert {source.descriptor.source_id: source.content for source in pending.sources} == {
        "skill:demo": "sealed-old\n", "skill:replacement": "new-body\n",
    }
    _, sealed = source_seal_case.seal(manager, tool_set=ToolSetSnapshot(
        selection_revision=sha256_jcs({"changed": True}),
        tools=({"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},),
    ))
    assert sealed.prefix.state.epoch.ordinal == 2
    contents = [frame.content for frame in sealed.prefix.state.frames]
    assert all("cancelled-auto" not in content for content in contents if isinstance(content, str))
    assert any("new-body" in content for content in contents if isinstance(content, str))


@pytest.mark.parametrize("rebase", [False, True])
def test_last_explicit_selection_wins_before_seal_and_after_cold_restore(source_seal_case, rebase):
    case = source_seal_case
    manager = case.manager()
    original = _catalog("original-A\n")
    a = original.entries["demo"]
    b = replace(a, entry_identity="alternate", resource_id="alternate:activation",
                display_uri=a.display_uri.replace("/demo/", "/alternate/"),
                activation_revision=source_content_hash("alternate-B\n"), body="alternate-B\n")
    alternate = SkillCatalogActivationSnapshot("catalog:alternate", {"demo": b})
    manager.load_skill("demo", activation_snapshot=original)
    _, first = case.seal(manager)
    before = canonical_json_bytes(context_seal_binding_to_dict(first))
    manager.load_skill("demo", activation_snapshot=alternate)
    manager.load_skill("demo", activation_snapshot=original)
    pending = manager.prepare_pending()
    assert pending is not None and [delta.source_id for delta in pending.deltas] == ["skill:demo"]
    manager = case.manager()
    manager.install_skill_activation_snapshot(original)
    manager.register_skill_catalog(original)
    assert manager.pending_skill_selection_ids() == ("skill:demo",)
    manager.restore_frozen_skill_selections(original)
    tools = ToolSetSnapshot(selection_revision=sha256_jcs({"changed": True}), tools=(
        {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
    )) if rebase else None
    _, selected = case.seal(manager, tool_set=tools)
    frames = selected.prefix.state.frames if rebase else selected.prefix.state.frames[len(first.prefix.state.frames):]
    blocks = [(ref, block) for frame in frames if frame.role == "user" and frame.source_protocol is not None
              for ref, block in zip(frame.item_refs, parse_root_section(frame.content, tag="context_sources")["sources"], strict=True)]
    assert [(block["source_identity"], ref.source_revision, block["body"]) for ref, block in blocks] == [
        ("skill:demo", a.activation_revision, a.body),
    ]
    assert canonical_json_bytes(context_seal_binding_to_dict(first)) == before
    controls = {state.source_id: state for state in case.saver.load_context_source_control_states(case.owner)}
    assert controls["skill:demo"].selection_sequence == controls["skill:demo"].latest_visible_selection_sequence == 3
    assert controls["skill:alternate"].latest_visible_selection_sequence == 0
    # 最新选择已封存时仍压住旧的未封存选择；不能只在 pending 之间比较序号。
    restored = case.manager()
    install_frozen_skill_catalog(restored, original, include_instructions=False, pending_catalog=original)
    assert restored.pending_skill_selection_ids() == ()
    assert restored.prepare_pending() is None


def test_catalog_rebind_keeps_pending_tracked_update_sealable(source_seal_case):
    case = source_seal_case
    manager = case.manager()
    catalog = _catalog("v1\n")
    manager.load_skill("demo", "tracked", activation_snapshot=catalog)
    case.seal(manager)
    manager.observe("skill:demo", "v2\n", revision=source_content_hash("v2\n")).require_tracked()
    manager.register_skill_catalog(replace(catalog, catalog_revision="catalog:metadata-only"))
    _, sealed = case.seal(manager)
    block = parse_root_section(sealed.prefix.state.frames[-1].content, tag="context_sources")["sources"][0]
    assert sealed.prefix.state.frames[-1].item_refs[0].source_revision == source_content_hash("v2\n")
    assert sealed.source_revisions[0].previous_revision == catalog.entries["demo"].activation_revision
    assert block["representation"] == "unified_diff"


@pytest.mark.parametrize("cold", [False, True], ids=["resident", "cold"])
@pytest.mark.parametrize("current", ["same", "updated", "removed"])
def test_pending_selection_uses_original_call_catalog(source_seal_case, cold, current):
    case = source_seal_case
    manager = case.manager()
    original = _catalog("original-call-A\n")
    receipt = manager.load_skill("demo", activation_snapshot=original)
    accepted = case.saver.load_context_source_control_states(case.owner)
    if cold:
        manager = case.manager()
        assert manager.descriptors() == ()
    catalog = original if current == "same" else _catalog("next-call-B\n") if current == "updated" else SkillCatalogActivationSnapshot("empty", {})
    install_frozen_skill_catalog(manager, catalog, include_instructions=False, pending_catalog=original)
    assert manager.frozen_skill_catalog() == catalog
    pending = manager.prepare_pending()
    assert pending is not None
    source, = pending.sources
    assert (source.descriptor.source_id, source.revision, source.content) == (
        "skill:demo", receipt.revision, original.entries["demo"].body,
    )
    controls = case.saver.load_context_source_control_states(case.owner)
    assert len(controls) == len(accepted) == 1
    assert controls[0].latest_revision == accepted[0].latest_revision
    assert controls[0].selection_sequence == accepted[0].selection_sequence
    assert controls[0].latest_visible_committed_revision is None
    _, sealed = case.seal(manager)
    block, = parse_root_section(sealed.prefix.state.frames[-1].content, tag="context_sources")["sources"]
    assert block["body"] == original.entries["demo"].body
    assert sealed.prefix.state.frames[-1].item_refs[0].source_revision == receipt.revision


@pytest.mark.parametrize("wrong_origin", [None, _catalog("another-call\n")], ids=["missing", "wrong-revision"])
def test_pending_selection_rejects_missing_original_even_when_current_matches(source_seal_case, wrong_origin):
    case = source_seal_case
    original = _catalog("original-call\n")
    case.manager().load_skill("demo", activation_snapshot=original)
    manager = case.manager()
    before = case.saver.load_context_source_control_states(case.owner)
    with pytest.raises(SkillCatalogSnapshotConflict, match="skill-selection-unavailable"):
        install_frozen_skill_catalog(manager, original, include_instructions=False, pending_catalog=wrong_origin)
    assert case.saver.load_context_source_control_states(case.owner) == before
    assert manager.prepare_pending() is None
