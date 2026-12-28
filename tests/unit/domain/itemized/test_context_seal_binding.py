"""来源/工具/epoch 统一封存的持久值合同。"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.epoch.prefix_epoch import (
    AppendedItemRef,
    EpochReason,
    PendingPrefixEpochTransition,
    ProviderProfileItemFrame,
    append_items,
    initial_epoch_state,
    open_rebuild_epoch,
    seal_assembly,
)
from app.domain.itemized.epoch.root_compilation import (
    RootCandidateSource,
    compile_root_item,
)
from app.domain.itemized.epoch.seal_binding import (
    AppliedSourceRevision,
    ContextSealBinding,
)
from app.domain.itemized.epoch.source_protocol import (
    SourceModelBlock,
    render_source_blocks,
)
from app.domain.itemized.epoch.tool_set import (
    ToolSetSnapshot,
)
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hash.request_hash import (
    context_request_hash,
    context_request_hash_preimage,
)
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.identity.refs import ToolSetRef
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.selection import ContextSelectionEntry
from app.domain.itemized.serde.epoch import (
    context_seal_binding_from_dict,
    context_seal_binding_to_dict,
)


@pytest.fixture(scope="module")
def tool_set() -> ToolSetSnapshot:
    return ToolSetSnapshot(
        selection_revision=sha256_jcs({"read_file": True}),
        tools=({
            "type": "function",
            "function": {
                "name": "read_file", "description": "读文件",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            },
        },),
        policy_keys=("filesystem_rules",),
    )


@pytest.fixture(scope="module")
def binding(tool_set: ToolSetSnapshot) -> ContextSealBinding:
    ref = tool_set.bind(session_id="session", thread_id="thread", plan_id="plan")
    state = initial_epoch_state(
        provider_profile="openai-chat:v1",
        tool_compatibility_key=tool_set.compatibility_key(ref),
    )
    root = compile_root_item(state, (RootCandidateSource(
        source_identity="instruction:R01", source_kind="agent_instructions",
        name="Agent 说明", revision=sha256_jcs("说明"), content="本地编码助手",
        source_ordinal=0, root_placement="root_eligible", included_reason="initial",
    ),))
    frame = ProviderProfileItemFrame(
        1, state.provider_profile, "system", "text", root.content,
        (AppendedItemRef("source_item", "root:1", "root:1", root.frame_hash(), "tracked"),),
    )
    state = append_items(
        state, (frame,), desired_provider_profile=state.provider_profile,
        desired_tool_compatibility_key=state.tool_compatibility_key,
    )
    return ContextSealBinding(
        prefix=seal_assembly(state, assembly_id="assembly"), root=root,
        tool_set_snapshot_id=tool_set.snapshot_id,
        applied_toolset_revision=tool_set.revision,
        selection_revision=tool_set.selection_revision, previous_assembly_id=None,
        source_revisions=(AppliedSourceRevision("instruction:R01", root.sources[0].revision, "decision:1"),),
    )


def test_unchanged_root_reuses_digest_and_tracking_without_persisting_derived_fields(binding, monkeypatch):
    from app.domain.itemized.epoch import root_compilation

    expected = sha256_jcs(binding.root.frame_manifest())
    with monkeypatch.context() as patch:
        def unexpected_read(*args, **kwargs):
            pytest.fail("续跑不应重新解析或摘要同一份 root")

        patch.setattr(root_compilation, "sha256_jcs", unexpected_read)
        patch.setattr(root_compilation, "parse_source_blocks", unexpected_read)
        reused = replace(binding)
        assert reused.root.frame_hash() == expected
        assert reused.root.source_tracking == ("tracked",)
        encoded = context_seal_binding_to_dict(reused)
    assert "_frame_hash" not in encoded["root"] and "source_tracking" not in encoded["root"]
    restored = context_seal_binding_from_dict(encoded)
    assert restored.root.source_tracking == reused.root.source_tracking
    assert restored.root.frame_hash() == expected
    assert replace(restored.root, provider_profile="other").frame_hash() != expected


def test_sealed_binding_preserves_root_and_prefix_after_json_restart(binding):
    restored = context_seal_binding_from_dict(json.loads(json.dumps(
        context_seal_binding_to_dict(binding), ensure_ascii=False,
    )))
    assert restored == binding
    assert restored.prefix.state.epoch_applied
    assert restored.root.sources[0].source_identity == "instruction:R01"
    assert restored.prefix.prefix_hash == binding.prefix.prefix_hash


@pytest.fixture
def historical_binding_payload():
    return json.loads((Path.cwd() / "tests/fixtures/itemized/seal_binding_v1_vectors.json").read_text())


def test_historical_seal_reencodes_without_rewriting_bytes(historical_binding_payload):
    raw = historical_binding_payload["sealed_binding"]
    before = canonical_json_bytes(raw)
    assert hashlib.sha256(before).hexdigest() == historical_binding_payload["canonical_sha256"]
    restored = context_seal_binding_from_dict(raw)
    assert restored.format_version == 1
    refs = [frame.item_refs[0] for frame in restored.prefix.state.frames]
    assert {ref.source_tracking_at_seal for ref in refs if ref.ref_type == "source_item"} == {"tracked", "untracked"}
    assert all(ref.source_tracking_at_seal is None for ref in refs if ref.ref_type == "canonical_item")
    assert any(ref.ref_type == "canonical_item" for ref in refs)
    assert canonical_json_bytes(context_seal_binding_to_dict(restored)) == before


@pytest.mark.parametrize("version", [2, 3])
def test_historical_single_reference_versions_keep_their_original_encoding(historical_binding_payload, version):
    raw = deepcopy(historical_binding_payload["sealed_binding"])
    raw["format_version"] = version
    prefix = raw["prefix"]
    refs = [frame["item_ref"] for frame in prefix["state"]["frames"]]
    refs.extend(prefix["state"]["appended_refs"])
    refs.extend(prefix["appended_refs"])
    for ref in refs:
        tracking = ref.pop("tracking_state")
        ref["source_tracking_at_seal"] = (
            None if ref["ref_type"] == "canonical_item" else "tracked" if tracking == "tracked" else "untracked"
        )
    before = canonical_json_bytes(raw)
    restored = context_seal_binding_from_dict(raw)
    assert restored.format_version == version
    assert all(len(frame.item_refs) == 1 for frame in restored.prefix.state.frames)
    assert canonical_json_bytes(context_seal_binding_to_dict(restored)) == before


def test_grouped_seal_keeps_order_and_independent_tracking(binding):
    members = (
        AppendedItemRef("source_item", "source-a", "tail:a", "v1", "tracked"),
        AppendedItemRef("source_item", "source-b", "tail:b", "v2", "untracked"),
    )
    blocks = []
    for ref in members:
        assert ref.source_identity is not None and ref.source_revision is not None
        assert ref.source_tracking_at_seal is not None
        blocks.append(SourceModelBlock(
            source_identity=ref.source_identity, name=ref.ref_id, source_kind="external", operation="activate",
            revision=ref.source_revision, base_revision=None, representation="full",
            source_tracking_at_seal=ref.source_tracking_at_seal, root_placement="tail_only", body=ref.ref_id,
        ))
    content = render_source_blocks(tuple(blocks))
    state = binding.prefix.state
    frame = ProviderProfileItemFrame(2, state.provider_profile, "user", "text", content, members, source_protocol=4)
    state = append_items(state, (frame,), desired_provider_profile=state.provider_profile,
                         desired_tool_compatibility_key=state.tool_compatibility_key)
    grouped = replace(binding, prefix=seal_assembly(state, assembly_id="grouped"), previous_assembly_id=binding.prefix.assembly_id)
    restored = context_seal_binding_from_dict(json.loads(json.dumps(context_seal_binding_to_dict(grouped))))
    assert restored.prefix.state.frames[-1].item_refs == members
    assert restored.prefix.appended_refs == members
    assert restored.prefix.state.appended_refs == ()
    assert restored.prefix.prefix_hash == grouped.prefix.prefix_hash
    with pytest.raises(ItemSchemaError, match="旧封存版本"):
        replace(grouped, format_version=3)


@pytest.mark.parametrize("role,protocol,members", [
    ("user", 2, ()),
    ("user", 2, (AppendedItemRef("canonical_item", "a"), AppendedItemRef("canonical_item", "b"))),
    ("system", 2, (AppendedItemRef("source_item", "a", "a", "v1", "tracked"), AppendedItemRef("source_item", "b", "b", "v1", "untracked"))),
    ("user", None, (AppendedItemRef("source_item", "a", "a", "v1", "tracked"), AppendedItemRef("source_item", "b", "b", "v1", "untracked"))),
    ("user", 2, (AppendedItemRef("source_item", "a", "a", "v1", "tracked"), AppendedItemRef("source_item", "a", "a", "v1", "tracked"))),
])
def test_invalid_group_cannot_be_sealed(role, protocol, members):
    with pytest.raises(ItemSchemaError):
        ProviderProfileItemFrame(1, "chat_completions:test", role, "text", "正文", members, source_protocol=protocol)


def test_new_seal_distinguishes_source_tracking_from_canonical(binding):
    state = binding.prefix.state
    state = append_items(
        state,
        (
            ProviderProfileItemFrame(2, state.provider_profile, "user", "text", "用户输入", (AppendedItemRef("canonical_item", "user:2"),)),
            ProviderProfileItemFrame(3, state.provider_profile, "user", "text", "一次快照", (AppendedItemRef("source_item", "snapshot:1", "skill:once", "v1", "untracked"),)),
        ),
        desired_provider_profile=state.provider_profile,
        desired_tool_compatibility_key=state.tool_compatibility_key,
    )
    updated = replace(binding, prefix=seal_assembly(state, assembly_id="new-version"), previous_assembly_id=binding.prefix.assembly_id)
    assert state.source_frames == (state.frames[0], state.frames[2])
    assert updated.prefix.state.source_frames is state.source_frames
    assert replace(state, frames=(state.frames[1],)).source_frames == ()
    raw = json.loads(json.dumps(context_seal_binding_to_dict(updated)))
    assert raw["format_version"] == 5
    assert [frame["item_refs"][0]["source_tracking_at_seal"] for frame in raw["prefix"]["state"]["frames"]] == ["tracked", None, "untracked"]
    assert b'"tracking_state"' not in canonical_json_bytes(raw)
    restored = context_seal_binding_from_dict(raw)
    assert restored == updated
    assert restored.prefix.state.source_frames == state.source_frames


@pytest.mark.parametrize("version", [None, 1, 6, True, "2", 2.0])
def test_seal_codec_rejects_unknown_explicit_versions(binding, version):
    raw = context_seal_binding_to_dict(binding)
    raw["format_version"] = version
    with pytest.raises(ItemSchemaError, match="format_version"):
        context_seal_binding_from_dict(raw)


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("location", ["frame", "state_refs", "appended_refs"])
def test_seal_codec_rejects_mixed_reference_versions(binding, historical_binding_payload, historical, location):
    raw = deepcopy(historical_binding_payload["sealed_binding"]) if historical else json.loads(json.dumps(context_seal_binding_to_dict(binding)))
    prefix = raw["prefix"]
    ref = prefix["state"]["frames"][0]["item_ref"] if historical else prefix["state"]["frames"][0]["item_refs"][0]
    if location == "state_refs":
        ref = deepcopy(ref)
        prefix["state"]["appended_refs"] = [ref]
    elif location == "appended_refs":
        ref = prefix["appended_refs"][0]
    ref["source_tracking_at_seal" if historical else "tracking_state"] = "tracked"
    with pytest.raises(ItemSchemaError, match="字段"):
        context_seal_binding_from_dict(raw)


@pytest.mark.parametrize("tracking", [None, "untracked", "invalid"])
def test_historical_codec_rejects_invalid_tracking(historical_binding_payload, tracking):
    raw = deepcopy(historical_binding_payload["sealed_binding"])
    raw["prefix"]["state"]["frames"][0]["item_ref"]["tracking_state"] = tracking
    with pytest.raises(ItemSchemaError, match="tracking_state"):
        context_seal_binding_from_dict(raw)


def test_historical_canonical_reference_cannot_become_tracked(historical_binding_payload):
    raw = deepcopy(historical_binding_payload["sealed_binding"])
    ref = next(frame["item_ref"] for frame in raw["prefix"]["state"]["frames"] if frame["item_ref"]["ref_type"] == "canonical_item")
    ref["tracking_state"] = "tracked"
    with pytest.raises(ItemSchemaError, match="tracking_state"):
        context_seal_binding_from_dict(raw)


def test_new_reference_fields_without_version_are_rejected(binding):
    raw = context_seal_binding_to_dict(binding)
    del raw["format_version"]
    with pytest.raises(ItemSchemaError, match="字段"):
        context_seal_binding_from_dict(raw)


@pytest.mark.parametrize("field", ["root", "selection_revision", "previous_assembly_id"])
def test_missing_control_field_is_rejected_without_defaults(binding, field):
    raw = context_seal_binding_to_dict(binding)
    del raw[field]
    with pytest.raises(ItemSchemaError, match="字段"):
        context_seal_binding_from_dict(raw)


def test_restored_prefix_cannot_claim_changed_wire_bytes(binding):
    raw = context_seal_binding_to_dict(binding)
    raw["prefix"]["state"]["frames"][0]["content"] = "伪造说明"
    with pytest.raises(ItemSchemaError, match="摘要"):
        context_seal_binding_from_dict(raw)


def test_root_cannot_bind_another_epoch(binding):
    with pytest.raises(ItemSchemaError, match="root"):
        replace(binding, root=replace(binding.root, provider_profile="other-provider"))


def test_tool_snapshot_is_copied_and_owner_independent(tool_set):
    one = tool_set.bind(session_id="session", thread_id="thread", plan_id="plan-1")
    two = tool_set.bind(session_id="session", thread_id="child", plan_id="plan-2")
    assert one.ref_id == two.ref_id
    assert tool_set.compatibility_key(one) == tool_set.compatibility_key(two)
    changed_selection = ToolSetSnapshot(
        selection_revision=sha256_jcs({"hidden_tool": False}),
        tools=tool_set.tools, policy_keys=tool_set.policy_keys,
    )
    assert changed_selection.selection_revision != tool_set.selection_revision
    assert changed_selection.revision == tool_set.revision
    tool_set.tools[0]["function"]["description"] = "外部修改"
    assert tool_set.tools[0]["function"]["description"] == "读文件"


def test_published_tools_share_only_frozen_definitions_across_plans_and_seals(tool_set, snapshot):
    first = tool_set.bind(session_id="session", thread_id="thread", plan_id="first")
    second = tool_set.bind(session_id="other", thread_id="child", plan_id="second")
    bound = first.bind_assembly("assembly")
    assert (second.session_id, second.thread_id, second.plan_id, second.assembly_id) == (
        "other", "child", "second", None,
    )
    shared = first.snapshot_tools()
    assert shared is second.snapshot_tools() is bound.snapshot_tools()
    with pytest.raises(TypeError):
        shared[0]["function"]["parameters"]["required"].append("改写")
    assert first.content_hash == sha256_jcs(first.manifest_preimage())
    assert first.content_length == len(canonical_json_bytes(first.manifest_preimage()))
    # 即便外部替换的正文等长，也不能沿用已验证的摘要。
    modified = bound.tools
    modified[0]["function"]["description"] = "改文件"
    with pytest.raises(ItemSchemaError, match="manifest content_hash"):
        replace(bound, tools=modified).bind_assembly("another").validate_manifest()
    raw = snapshot.to_dict()
    for tools in (
        raw["tool_snapshot"], raw["tool_set_refs"][0]["tools"],
        raw["selection"][0]["ref"]["tools"],
    ):
        tools[0]["function"]["description"] = "改文件"
    with pytest.raises(ItemSchemaError, match="manifest content_hash"):
        ContextAssemblySnapshot.from_dict(raw)


def test_foreign_snapshot_tools_require_same_jcs_even_when_python_values_compare_equal(snapshot):
    ref = snapshot.tool_set_refs[0]
    tools = ref.tools
    tools[0]["function"]["strict"] = True
    changed = ToolSetRef.from_tool_snapshot(
        snapshot_id=ref.ref_id, session_id=ref.session_id,
        thread_id=ref.thread_id, plan_id=ref.plan_id,
        source_revision=ref.source_revision, tools=tools, tool_policy=ref.tool_policy,
        assembly_id=ref.assembly_id,
    )
    entry = replace(
        snapshot.selection[0], ref=changed, content_hash=changed.content_hash,
        content_length=changed.content_length,
    )
    tools[0]["function"]["strict"] = 1
    assert tools == changed.tools
    with pytest.raises(ItemSchemaError, match="tool_snapshot.*ToolSet"):
        replace(snapshot, tool_snapshot=tools, tool_set_refs=(changed,), selection=(entry,), seal_binding=None)


def test_warm_seals_only_hash_new_frames_and_isolate_sibling_branches(binding, monkeypatch):
    parent = binding.prefix.state
    read = []
    frame_bytes = ProviderProfileItemFrame.frame_bytes

    def record(frame):
        read.append(frame.ordinal)
        return frame_bytes(frame)

    monkeypatch.setattr(ProviderProfileItemFrame, "frame_bytes", record)
    for branch in ("甲", "乙"):
        state = parent
        for ordinal in (2, 3):
            frame = ProviderProfileItemFrame(
                ordinal, state.provider_profile, "user", "text", branch,
                (AppendedItemRef("canonical_item", f"{branch}-{ordinal}"),),
            )
            state = append_items(
                state, (frame,), desired_provider_profile=state.provider_profile,
                desired_tool_compatibility_key=state.tool_compatibility_key,
            )
        read.clear()
        sealed = seal_assembly(state, assembly_id=branch)
        replace(binding, prefix=sealed, previous_assembly_id=binding.prefix.assembly_id)
        assert read == [2, 3]
        assert sealed.prefix_hash == state.prefix_hash
        assert seal_assembly(deepcopy(sealed.state), assembly_id="again").prefix_hash == sealed.prefix_hash
        read.clear()
        assert replace(sealed).verified_digest().prefix_hash == sealed.prefix_hash
        assert read == [1, 2, 3]


def test_same_epoch_reuses_root_and_extends_parent_bytes(binding):
    state = append_items(
        binding.prefix.state,
        (ProviderProfileItemFrame(
            2, binding.prefix.state.provider_profile, "user", "text", "继续",
            (AppendedItemRef("canonical_item", "user-1"),),
        ),),
        desired_provider_profile=binding.prefix.state.provider_profile,
        desired_tool_compatibility_key=binding.prefix.state.tool_compatibility_key,
    )
    assert state.source_frames is binding.prefix.state.source_frames
    next_binding = replace(
        binding, prefix=seal_assembly(state, assembly_id="assembly-2"),
        previous_assembly_id="assembly", source_revisions=(),
    )
    restored = context_seal_binding_from_dict(context_seal_binding_to_dict(next_binding))
    assert restored.prefix.parent.assembly_id == "assembly"
    assert restored.root == binding.root
    assert restored.prefix.prefix_byte_length > binding.prefix.prefix_byte_length

    prefix = next_binding.prefix
    changed = replace(state.frames[-1], content="篡改")
    branch = replace(state, frames=(*state.frames[:-1], changed))
    assert seal_assembly(branch, assembly_id="branch").prefix_hash != prefix.prefix_hash
    assert seal_assembly(state, assembly_id="assembly-2") == prefix
    damaged = replace(prefix.state, frames=branch.frames)
    with pytest.raises(ItemSchemaError, match="摘要"):
        replace(next_binding, prefix=replace(prefix, state=damaged))
    parent = replace(prefix.parent, prefix_hash=prefix.prefix_hash)
    with pytest.raises(ItemSchemaError, match="父前缀 hash"):
        replace(next_binding, prefix=replace(prefix, parent=parent))
    raw = context_seal_binding_to_dict(next_binding)
    raw["prefix"]["parent"]["prefix_hash"] = prefix.prefix_hash
    with pytest.raises(ItemSchemaError, match="父前缀 hash"):
        context_seal_binding_from_dict(raw)


@pytest.mark.parametrize("reason", [EpochReason.COMPACTION, EpochReason.REWIND])
def test_rebuild_transition_is_applied_only_by_first_successful_seal(binding, reason):
    transition = PendingPrefixEpochTransition("transition:1", reason)
    state = open_rebuild_epoch(
        binding.prefix.state, reason=reason, transition=transition,
        provider_profile=binding.prefix.state.provider_profile,
        tool_compatibility_key=binding.prefix.state.tool_compatibility_key,
    )
    assert not state.epoch_applied and not transition.consumed
    next_binding = replace(
        binding, prefix=seal_assembly(state, assembly_id="assembly-rebuild", transition=transition),
        root=None, previous_assembly_id="assembly", source_revisions=(),
    )
    restored = context_seal_binding_from_dict(context_seal_binding_to_dict(next_binding))
    assert restored.prefix.state.epoch.ordinal == 2
    assert restored.prefix.consumed_transition.consumed
    assert not transition.consumed


@pytest.fixture(scope="module")
def snapshot(binding, tool_set):
    tool_ref = tool_set.bind(session_id="session", thread_id="thread", plan_id="plan")
    entry = ContextSelectionEntry(
        assembly_id="assembly", plan_ordinal=0, ref=replace(tool_ref, assembly_id="assembly"),
        selection_kind="tool_set", included=True,
        source_revision=tool_ref.source_revision,
        content_hash=tool_ref.content_hash, content_length=tool_ref.content_length,
    )
    plan = ContextRequestPlan(
        session_id="session", thread_id="thread", plan_id="plan", refs=(),
        tool_set_refs=(tool_ref,), tool_snapshot=tool_set.tools,
    ).seal_for_assembly("assembly", selection=(entry,))
    return ContextAssemblySnapshot(
        assembly_id="assembly", session_id="session", thread_id="thread",
        turn_id=None, execution_id="execution", plan_id="plan", plan_hash=plan.plan_hash(),
        request_hash=context_request_hash(plan, "provider", target_format="chat_completions"),
        history_view_revision=0, source_overlay_epoch=0, refs=(), contributions=(),
        tool_snapshot=tool_set.tools, compiler_version=plan.compiler_version, provider_version="provider",
        sealed=True, tool_set_refs=plan.tool_set_refs, selection=plan.selection,
        target_format="chat_completions", seal_binding=binding,
    )


def test_ordinary_dispatch_reuses_verified_tools_and_checks_independent_payload(snapshot, tool_set, monkeypatch):
    ref = tool_set.bind(session_id="session", thread_id="thread", plan_id="plan").bind_assembly("assembly")
    ordinary = replace(
        snapshot, plan_hash=None, request_hash=None, model_call_id="model-call",
        tool_set_refs=(ref,), selection=(replace(snapshot.selection[0], ref=ref),),
        tool_snapshot=ref.snapshot_tools(),
    )
    plan = ordinary.as_sealed_plan()

    def unexpected(*args):
        pytest.fail("同一派发不应经可变 getter 复制工具，也不应重新展开清单")

    with monkeypatch.context() as patch:
        patch.setattr("app.domain.itemized.identity.refs.copy_json_value", unexpected)
        patch.setattr("app.domain.itemized.plans.request.copy_json_value", unexpected)
        patch.setattr(ToolSetRef, "_manifest_preimage", unexpected)
        tool_set.compatibility_key(ref)
        assert ref == ref.bind_assembly("assembly")
        assert plan == ordinary.as_sealed_plan()
        assert ordinary.matches_sealed_plan(plan)
        changed = plan.with_same_tool_snapshot(history_view_revision=1)
        assert plan != changed
        assert not ordinary.matches_sealed_plan(changed)
        assert not ordinary.matches_sealed_plan(plan.with_same_tool_snapshot(plan_creation_idempotency_key="other"))
        dispatch = SealedContextDispatchRef.from_snapshot(
            ordinary, checkpoint_ns="", attempt_key=ordinary.plan_id,
            callback_model_call_id="bcded901-dd04-497f-9427-c78d5c79fb36",
        )
        rebound = ordinary.with_history_view("active", 1)
        dispatch.validate_snapshot(rebound)
        assert rebound.selection is ordinary.selection
        assert rebound.selected_contributions is ordinary.selected_contributions
        assert rebound.with_history_view("active", 1) is rebound
        assert ordinary.history_view_revision == 0
        for invalid in (-1, True, 1.0):
            with pytest.raises(ItemSchemaError, match="history_view_revision"):
                ordinary.with_history_view("active", invalid)
        with pytest.raises(ItemSchemaError, match="active_view_id"):
            ordinary.with_history_view("", 0)
        with pytest.raises(ItemSchemaError, match="精确封存"):
            snapshot.with_history_view("active", 1)

    # 持久化只读共享已冻结的子树，公开 JSON 仍可单独编辑。
    with monkeypatch.context() as patch:
        patch.setattr("app.domain.itemized.identity.refs.copy_json_value", unexpected)
        persisted = ordinary.adoption_manifest(frozenset(), frame_index=None)["selection"][0]
    exported = ordinary.selection[0].to_dict()
    assert persisted == exported
    assert persisted["ref"]["tools"][0] is ref.snapshot_tools()[0]
    with pytest.raises(TypeError):
        persisted["ref"]["tools"][0]["function"]["description"] = "修改快照"
    exported["ref"]["tools"][0]["function"]["description"] = "修改副本"
    assert persisted != exported

    raw = dispatch.to_dict()
    assert SealedContextDispatchRef.from_dict(raw) == dispatch
    raw["tool_set_refs"][0]["tools"][0]["function"]["description"] = "改文件"
    with pytest.raises(ItemSchemaError, match="manifest content_hash"):
        SealedContextDispatchRef.from_dict(raw)
    raw = dispatch.to_dict()
    raw["tool_set_refs"][0]["source_revision"] = sha256_jcs("另一个来源")
    with pytest.raises(ValueError, match="reference hash"):
        SealedContextDispatchRef.from_dict(raw)


def test_snapshot_serializes_the_same_applied_binding(snapshot, binding):
    restored = ContextAssemblySnapshot.from_dict(json.loads(json.dumps(snapshot.to_dict())))
    assert restored.seal_binding == binding
    restored.validate_hashes()
    with pytest.raises(ItemSchemaError, match="applied binding"):
        replace(snapshot, seal_binding=replace(
            binding, applied_toolset_revision=sha256_jcs("different"),
        ))


def test_snapshot_rejects_tool_snapshot_without_matching_manifest(snapshot):
    with pytest.raises(ItemSchemaError, match="tool_snapshot.*ToolSet"):
        replace(snapshot, tool_snapshot=())
    raw = snapshot.to_dict()
    raw["tool_snapshot"] = []
    with pytest.raises(ItemSchemaError, match="tool_snapshot.*ToolSet"):
        ContextAssemblySnapshot.from_dict(raw)


def test_validate_hashes_recomputes_plan_once_per_call(snapshot, monkeypatch):
    original = ContextRequestPlan.plan_hash
    plans = []

    def recompute(plan):
        plans.append(plan)
        return original(plan)

    monkeypatch.setattr(ContextRequestPlan, "plan_hash", recompute)
    snapshot.validate_hashes()
    assert len(plans) == 1
    snapshot.validate_hashes()
    assert len(plans) == 2
    assert plans[0] is not plans[1]
    assert all(plan.assembly_id == snapshot.assembly_id for plan in plans)


@pytest.mark.parametrize("damaged_hash", ["plan_hash", "request_hash"])
def test_validate_hashes_rejects_declared_hash_damage(snapshot, damaged_hash):
    forged = sha256_jcs({"forged": damaged_hash})
    if damaged_hash == "plan_hash":
        # 同时伪造与声明 plan_hash 一致的 request，仍须先拒绝真实 plan 不匹配。
        preimage = context_request_hash_preimage(
            snapshot.as_sealed_plan(), snapshot.provider_version,
            projector_id=snapshot.projector_id,
            projector_version=snapshot.projector_version,
            target_format=snapshot.target_format,
            wire_request=snapshot.request_hash_preimage,
        )
        preimage["plan_hash"] = forged
        damaged = replace(snapshot, plan_hash=forged, request_hash=sha256_jcs(preimage))
    else:
        damaged = replace(snapshot, request_hash=forged)
    with pytest.raises(ItemSchemaError, match=f"context assembly {damaged_hash}"):
        damaged.validate_hashes()


def test_wire_request_is_isolated_from_input_getter_and_serialization(snapshot):
    messages = [{"role": "user", "content": "原始正文"}]
    wire = {"model": "fixture-model", "messages": messages}
    snapshot = replace(
        snapshot,
        request_hash_preimage=wire,
        request_hash=context_request_hash(
            snapshot.as_sealed_plan(), snapshot.provider_version,
            projector_id=snapshot.projector_id,
            projector_version=snapshot.projector_version,
            target_format=snapshot.target_format,
            wire_request=wire,
        ),
    )
    snapshot.validate_hashes()
    expected = snapshot.request_hash_preimage
    messages[0]["content"] = "构造后被篡改的正文"
    snapshot.request_hash_preimage["messages"][0]["content"] = "getter 副本"
    snapshot.to_dict()["request_hash_preimage"]["messages"][0]["content"] = "序列化副本"
    assert snapshot.request_hash_preimage == expected
    snapshot.validate_hashes()
    object.__setattr__(snapshot, "request_hash_preimage", wire)
    with pytest.raises(ItemSchemaError, match="context assembly request_hash"):
        snapshot.validate_hashes()


def test_snapshot_tool_snapshot_is_isolated_from_input_getter_and_serialization(
    snapshot, tool_set,
):
    tools = tool_set.tools
    snapshot = replace(snapshot, tool_snapshot=tools)
    expected_tools = tool_set.tools
    expected_manifest = snapshot.to_dict()
    expected_hashes = snapshot.plan_hash, snapshot.request_hash
    snapshot.validate_hashes()

    for copied_tools in (tools, snapshot.tool_snapshot, snapshot.to_dict()["tool_snapshot"]):
        parameters = copied_tools[0]["function"]["parameters"]
        parameters["properties"]["path"]["type"] = "number"
        parameters["required"].append("副本新增字段")
        assert snapshot.tool_snapshot == expected_tools
        plan = snapshot.as_sealed_plan()
        assert plan.tool_snapshot == expected_tools
        assert plan.plan_hash() == expected_hashes[0]
        assert snapshot.to_dict() == expected_manifest
        assert (snapshot.plan_hash, snapshot.request_hash) == expected_hashes
        snapshot.validate_hashes()


@pytest.fixture(scope="module")
def tampered_binding(binding):
    """保持 ToolSet identity，却共同改写 root/prefix 并重算帧摘要。"""
    changed_key = sha256_jcs({"forged_toolset": "same id and revision"})
    raw = context_seal_binding_to_dict(binding)
    raw["prefix"]["state"]["tool_compatibility_key"] = changed_key
    raw["root"]["tool_compatibility_key"] = changed_key
    root = replace(binding.root, tool_compatibility_key=changed_key)
    raw["prefix"]["state"]["frames"][0]["item_refs"][0]["source_revision"] = root.frame_hash()
    # compatibility key 不进入 frame bytes；重算 root provenance 足以通过
    # binding 自身校验，assembly 必须用真正的 ToolSet manifest 拒绝它。
    return context_seal_binding_from_dict(raw)


def test_snapshot_rejects_cross_binding_tamper(snapshot, tampered_binding):
    assert tampered_binding.applied_toolset_revision == snapshot.seal_binding.applied_toolset_revision
    assert tampered_binding.tool_set_snapshot_id == snapshot.seal_binding.tool_set_snapshot_id
    with pytest.raises(ItemSchemaError, match="compatibility key.*ToolSet"):
        replace(snapshot, seal_binding=tampered_binding)
    raw = snapshot.to_dict()
    raw["seal_binding"] = context_seal_binding_to_dict(tampered_binding)
    with pytest.raises(ItemSchemaError, match="compatibility key.*ToolSet"):
        ContextAssemblySnapshot.from_dict(raw)


def test_validate_hashes_rechecks_toolset_cross_binding(snapshot, tampered_binding):
    # 独立模拟构造后内存篡改，避免仅以构造器拒绝冒充 seal 的最终校验。
    damaged = replace(snapshot)
    object.__setattr__(damaged, "seal_binding", tampered_binding)
    with pytest.raises(ItemSchemaError, match="compatibility key.*ToolSet"):
        damaged.validate_hashes()


@pytest.fixture(params=["protected", "redacted"])
def protected_snapshot(snapshot, request):
    """访问分类不改变内部 ToolSet 正文、精确 hash 或封存 binding。"""
    ref = replace(snapshot.tool_set_refs[0], protection=request.param)
    entry = replace(snapshot.selection[0], ref=ref, protection=request.param)
    plan = ContextRequestPlan(
        session_id=snapshot.session_id, thread_id=snapshot.thread_id,
        plan_id=snapshot.plan_id, refs=(),
        tool_set_refs=(replace(ref, assembly_id=None),),
        tool_snapshot=snapshot.tool_snapshot,
    ).seal_for_assembly(snapshot.assembly_id, selection=(entry,))
    return replace(
        snapshot, tool_set_refs=plan.tool_set_refs, selection=plan.selection,
        plan_hash=plan.plan_hash(),
        request_hash=context_request_hash(
            plan, snapshot.provider_version, target_format=snapshot.target_format,
        ),
    )


def test_sensitive_toolset_roundtrip_preserves_exact_internal_manifest(protected_snapshot):
    raw = protected_snapshot.to_dict()
    assert raw["tool_snapshot"]
    assert raw["tool_set_refs"][0]["tool_policy"] == {
        "enabled_policy_keys": ["filesystem_rules"], "wire_tool_order": ["read_file"],
    }
    assert raw["tool_set_refs"][0]["tools"] == list(protected_snapshot.tool_set_refs[0].tools)
    restored = ContextAssemblySnapshot.from_dict(json.loads(json.dumps(raw)))
    assert restored.seal_binding == protected_snapshot.seal_binding
    restored.validate_hashes()




@pytest.mark.parametrize("changed_field", ["tool_policy", "tools"])
def test_changed_manifest_cannot_keep_toolset_identity_and_applied_binding(snapshot, changed_field):
    original = snapshot.tool_set_refs[0]
    tools = original.tools
    policy = original.tool_policy
    if changed_field == "tool_policy":
        policy = {"enabled_policy_keys": []}
    else:
        tools = ({
            "type": "function",
            "function": {"name": "read_file", "description": "不同的读文件合同"},
        },)
    changed = ToolSetRef.from_tool_snapshot(
        snapshot_id=original.ref_id, session_id=original.session_id,
        thread_id=original.thread_id, plan_id=original.plan_id,
        source_revision=original.source_revision, tools=tools,
        tool_policy=policy, assembly_id=original.assembly_id,
    )
    changed.validate_manifest()
    assert changed.ref_id == original.ref_id
    assert changed.source_revision == original.source_revision
    assert changed.content_hash != original.content_hash
    entry = replace(
        snapshot.selection[0], ref=changed, content_hash=changed.content_hash,
        content_length=changed.content_length,
    )
    plan = ContextRequestPlan(
        session_id=snapshot.session_id, thread_id=snapshot.thread_id,
        plan_id=snapshot.plan_id, refs=(),
        tool_set_refs=(replace(changed, assembly_id=None),), tool_snapshot=tools,
    ).seal_for_assembly(snapshot.assembly_id, selection=(entry,))
    request_hash = context_request_hash(
        plan, snapshot.provider_version, target_format=snapshot.target_format,
    )
    with pytest.raises(ItemSchemaError, match="compatibility key.*ToolSet"):
        replace(
            snapshot, tool_snapshot=tools, tool_set_refs=plan.tool_set_refs,
            selection=plan.selection, plan_hash=plan.plan_hash(),
            request_hash=request_hash,
        )
    raw = snapshot.to_dict()
    raw.update(
        tool_snapshot=list(tools), tool_set_refs=[changed.to_dict()],
        selection=[entry.to_dict()], plan_hash=plan.plan_hash(), request_hash=request_hash,
    )
    with pytest.raises(ItemSchemaError, match="compatibility key.*ToolSet"):
        ContextAssemblySnapshot.from_dict(raw)
