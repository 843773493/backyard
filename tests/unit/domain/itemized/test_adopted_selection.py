"""普通采用复用历史引用，展开后的条目与逐项封存一致。"""

from dataclasses import replace

import pytest

from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import contribution_content_hash
from app.domain.itemized.history_pages import HistoryPages
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.selection import (
    AdoptedSelection,
    ContextSelectionEntry,
    LocalRefIndex,
    explicit_entries,
)


def test_plan_binds_shared_refs_without_expanding_history(
    golden_plan: ContextRequestPlan, monkeypatch: pytest.MonkeyPatch,
) -> None:
    history, tools = golden_plan.selection
    expanded = []
    validate = ContextSelectionEntry.__post_init__

    def observe(entry: ContextSelectionEntry) -> None:
        expanded.append(entry.plan_ordinal)
        validate(entry)

    monkeypatch.setattr(ContextSelectionEntry, "__post_init__", observe)
    selection = AdoptedSelection(history.assembly_id, golden_plan.refs, (tools,))
    plan = replace(golden_plan, selection=selection)
    assert plan.selection is selection
    assert explicit_entries(selection) == (tools,)
    assert len(selection) == 2 and selection[-1] is tools
    assert expanded == []
    assert selection[0] == history
    assert expanded == [0]
    assert selection == golden_plan.selection
    assert golden_plan.selection == selection
    assert plan.to_dict() == golden_plan.to_dict()
    assert plan.plan_hash() == golden_plan.plan_hash()

    with pytest.raises(ItemSchemaError, match="引用顺序"):
        replace(plan, refs=(*plan.refs,))
    with pytest.raises(ItemSchemaError, match="assembly"):
        replace(plan, assembly_id="other")


@pytest.fixture
def source_entry(golden_plan: ContextRequestPlan) -> ContextSelectionEntry:
    ref = ContextRef.request_only_ref(
        "policy", session_id=golden_plan.session_id, thread_id=golden_plan.thread_id,
        plan_id=golden_plan.plan_id, source_revision="revision", source_ref="policy",
        content_length=3, content_hash_value=contribution_content_hash("prompt", "x"),
    )
    assembly = golden_plan.selection[0].assembly_id
    return ContextSelectionEntry(
        assembly_id=assembly, plan_ordinal=1, ref=ref, selection_kind="request_only",
        source_revision=ref.source_revision, content_hash=ref.content_hash,
        content_length=ref.content_length, visibility=ref.visibility, protection=ref.protection,
        detail_ref=DetailRef(ref.session_id, ref.thread_id, assembly, "policy-detail"),
    )


def test_explicit_source_and_tools_keep_plan_positions(
    golden_plan: ContextRequestPlan, source_entry: ContextSelectionEntry,
) -> None:
    history, tool = golden_plan.selection
    tool = replace(tool, plan_ordinal=2)
    assert isinstance(source_entry.ref, ContextRef)
    refs = (*golden_plan.refs, source_entry.ref)
    selection = AdoptedSelection(history.assembly_id, refs, (source_entry, tool))
    assert selection[1] is source_entry and selection[-1] is tool
    assert selection[::-1] == (tool, source_entry, history)
    assert selection[::2] == (history, tool)
    with pytest.raises(IndexError):
        selection[3]

    with pytest.raises(ItemSchemaError, match="来源位置"):
        AdoptedSelection(history.assembly_id, refs, (tool,))
    copied = replace(source_entry, ref=replace(source_entry.ref))
    with pytest.raises(ItemSchemaError, match="来源位置"):
        AdoptedSelection(history.assembly_id, refs, (copied, tool))
    with pytest.raises(ItemSchemaError, match="工具集位置"):
        AdoptedSelection(history.assembly_id, refs, (source_entry, replace(tool, plan_ordinal=3)))
    with pytest.raises(ItemSchemaError, match="assembly"):
        AdoptedSelection("other", refs, (source_entry, tool))


def test_unavailable_history_requires_explicit_omission(golden_plan: ContextRequestPlan) -> None:
    history = golden_plan.selection[0]
    unavailable = replace(golden_plan.refs[0], availability="forbidden")
    with pytest.raises(ItemSchemaError, match="省略"):
        AdoptedSelection(history.assembly_id, (unavailable,), ())


def test_local_index_keeps_source_slots_and_checks_replaced_history(
    golden_plan: ContextRequestPlan, source_entry: ContextSelectionEntry,
) -> None:
    original, = golden_plan.refs
    other = replace(original, ref_id="another-item")
    owner = golden_plan.session_id, golden_plan.thread_id
    history = LocalRefIndex(*owner, (original,), ())
    index = LocalRefIndex(*owner, history.canonical, ((1, source_entry.ref),), history, (other,))
    assert index.extends(history)
    assert index.refs == (original, source_entry.ref, other)
    assert dict(index.positions) == {original.ref_id: original.item_sequence, other.ref_id: other.item_sequence}
    with pytest.raises(TypeError):
        index.positions[original.ref_id] = 999
    assert history.refs == (original,)
    copied = LocalRefIndex(*owner, (*history.canonical,), (), history, (other,))
    assert copied.canonical == index.canonical
    assert not copied.follows_input(history) and not copied.extends(history)
    with pytest.raises(ItemSchemaError, match="前驱"):
        copied.select((other,), history)
    with pytest.raises(ItemSchemaError, match="重复"):
        LocalRefIndex(*owner, history.canonical, (), history, (original,))
    assert not LocalRefIndex(*owner, (other, original), (), history).extends(history)
    changed = replace(original, item_sequence=original.item_sequence + 1)
    assert not LocalRefIndex(*owner, (changed,), (), history).extends(history)
    with pytest.raises(ItemSchemaError, match="重复"):
        LocalRefIndex(*owner, (original, original), (), history)
    with pytest.raises(ItemSchemaError, match="owner"):
        LocalRefIndex(*owner, (replace(original, thread_id="foreign"),), (), history)
    with pytest.raises(ItemSchemaError, match="来源位置"):
        LocalRefIndex(*owner, (original,), ((2, source_entry.ref),), history)


def test_local_index_cannot_authorize_changed_plan_or_assembly(golden_plan: ContextRequestPlan) -> None:
    history, tools = golden_plan.selection
    index = LocalRefIndex(golden_plan.session_id, golden_plan.thread_id, golden_plan.refs, ())
    selection = AdoptedSelection(history.assembly_id, index.refs, (tools,), index)
    bound = replace(golden_plan, refs=index.refs, local_index=index, selection=selection)
    assert bound.to_dict() == golden_plan.to_dict()
    assert bound == golden_plan
    assert bound.plan_hash() == golden_plan.plan_hash()
    with pytest.raises(ItemSchemaError, match="source-mismatch"):
        replace(bound, thread_id="foreign")
    with pytest.raises(ItemSchemaError, match="引用顺序"):
        replace(selection, refs=(*index.refs,))
    with pytest.raises(ItemSchemaError, match="重复"):
        replace(selection, explicit=(tools, replace(tools, plan_ordinal=2)))
    unsealed = replace(
        bound, selection=(), assembly_id=None, tool_set_refs=(), plan_state="unsealed",
    )
    assert replace(unsealed, refs=()).local_index is None
    with pytest.raises(ItemSchemaError, match="source-mismatch"):
        replace(unsealed, refs=(replace(index.refs[0], session_id="foreign"),))


def test_parallel_results_keep_input_order_separate_from_request_order(golden_plan: ContextRequestPlan) -> None:
    first, = golden_plan.refs
    second = replace(first, ref_id="other-result")
    third = replace(first, ref_id="next-call")
    owner = golden_plan.session_id, golden_plan.thread_id
    initial = LocalRefIndex(*owner, (second, first), ())
    sent = initial.select((first, second), None)
    assert sent.canonical == (first, second)
    assert sent.input_order == (second, first)
    follow = LocalRefIndex(*owner, sent.input_order, (), sent, (third,))
    assert follow.follows_input(sent)
    assert not follow.extends(sent)
    next_request = follow.select((third,), sent)
    assert next_request.extends(sent)
    assert next_request.canonical == (first, second, third)
    assert next_request.input_order == (second, first, third)
    assert not LocalRefIndex(*owner, (first, second, third), (), sent).follows_input(sent)


def test_local_index_shares_only_full_pages_across_siblings(golden_plan, source_entry) -> None:
    first, = golden_plan.refs
    owner = golden_plan.session_id, golden_plan.thread_id
    refs = tuple(replace(first, ref_id=f"item-{i}", item_sequence=i + 1) for i in range(132))
    with pytest.raises(TypeError, match="不可变"):
        HistoryPages(refs[:129], list(refs[129:]))
    original = LocalRefIndex(*owner, refs[:129], ())
    left = LocalRefIndex(*owner, original.canonical, ((65, source_entry.ref),), original, refs[129:131])
    right = LocalRefIndex(*owner, original.canonical, (), original, refs[131:])
    assert isinstance(original.canonical, HistoryPages)
    for branch in (left, right):
        for i in (0, 1):
            assert branch.canonical._pages[i] is original.canonical._pages[i]
        assert branch.canonical._pages[2] is not original.canonical._pages[2]
    assert original.refs == refs[:129]
    assert left.refs == (*refs[:65], source_entry.ref, *refs[65:131])
    assert left.refs[66:62:-1] == (refs[65], source_entry.ref, refs[64], refs[63])
    assert right.refs == (*refs[:129], refs[131])
    assert refs[129].ref_id not in right.positions and refs[131].ref_id not in left.positions
    with pytest.raises(ItemSchemaError, match="重复"):
        LocalRefIndex(*owner, left.canonical, (), left, (refs[64],))
