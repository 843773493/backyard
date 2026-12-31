"""真实 Skill 文件发布 → 冻结工具调用 → 模式切换 → seal 与冷读。"""

import asyncio
import json
from contextlib import nullcontext

import pytest
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.agents.instruction_producers import build_toolset_policy_keys
from app.agents.tool_identity import tool_definition_name
from app.agents.tools.skill_loading import SKILL_LOAD_TOOL, create_skill_load_tool
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.resource_activation import ResourceActivationPolicySnapshot
from app.prompting.validation import parse_root_section
from app.services.infrastructure.rollout_context.activation.body import (
    BODY_UNAVAILABLE_CODE,
    MissingActivationBody,
    ResourceActivationBodyStore,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.skill_catalog import (
    skill_catalog_from_activation,
)
from tests.integration.backend.sessions.rollout_context.test_skill_catalog_shadow_binding import (
    WORKSPACE_BODY,
    _write_shared_skill,
)
from tests.integration.backend.sessions.rollout_context.test_skill_catalog_shadow_binding import (
    skill_catalog_owner as skill_catalog_owner,  # noqa: PLC0414 - 真实来源 owner
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)


@pytest.fixture
def seal_skill_context(skill_catalog_owner, frozen_provider_wire, frozen_provider_activation):
    saver, session, thread, accepted, registry, _files, _manager = skill_catalog_owner
    admission = saver.execution_admission(session, thread_id=thread, execution_id=accepted["initial_execution_id"])
    policy = ResourceActivationPolicySnapshot(default_boundary="turn", boundaries={"skill": "model_call"})

    def seal(key, manager, *, tools=()):
        tool_set = ToolSetSnapshot(
            selection_revision=sha256_jcs(tools), tools=tools,
            policy_keys=build_toolset_policy_keys(tuple(tool_definition_name(tool) for tool in tools)),
        )
        with (
            session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
            execution_admission_scope(admission, langgraph_thread_id=thread),
        ):
            return saver.prepare_context_for_provider(
                session, thread, turn_id=admission.turn_id, execution_id=admission.execution_id,
                plan_creation_idempotency_key=key, seal_idempotency_key="seal:" + key,
                context_source_manager=manager, tool_set_supplier=lambda: tool_set,
                **frozen_provider_wire("skill-refresh", "chat_completions"),
                **frozen_provider_activation(saver, plan_creation_idempotency_key=key, registry=registry, policy=policy),
            )["snapshot"]

    return seal


async def test_skill_body_edit_refreshes_frozen_binding_without_resending_catalog(
    skill_catalog_owner, seal_skill_context, monkeypatch,
):
    saver, session, thread, _accepted, registry, files, manager = skill_catalog_owner
    skill_root = files.workspace_root / ".bkyd" / "skills"
    catalog_id = "skill-entry:workspace:catalog:catalog"
    tools = (convert_to_openai_tool(SKILL_LOAD_TOOL),)

    async def publish(description: str, body: str) -> None:
        previous = registry.snapshot(catalog_id).revision
        _write_shared_skill(skill_root, description, body)
        async with asyncio.timeout(5):
            while registry.snapshot(catalog_id).revision == previous:
                await asyncio.sleep(0.01)

    await publish("目录保持不变", WORKSPACE_BODY)
    first = seal_skill_context("skill-prompt-before-body-edit", manager, tools=tools)
    frames = first.seal_binding.prefix.state.frames
    catalog_source, = [
        block for block in parse_source_blocks(first.seal_binding.root.content)
        if block.source_identity == "instruction:skill-catalog"
    ]
    assert "目录保持不变" in catalog_source.body
    original_catalog = manager.frozen_skill_catalog()

    await publish("目录保持不变", "只有正文更新\n")
    refreshed = seal_skill_context("skill-prompt-after-body-edit", manager, tools=tools)
    assert refreshed.seal_binding.prefix.state.frames == frames
    assert refreshed.seal_binding.root == first.seal_binding.root
    catalog = manager.frozen_skill_catalog()
    assert catalog.catalog_revision != original_catalog.catalog_revision
    assert catalog.entries["shared"].body == "只有正文更新\n"

    await publish("技能目录新描述", "只有正文更新\n")
    manager = ContextSourceManager(owner=ContextSourceOwnerKey(session, thread), control_state_port=saver)
    original = ResourceActivationBodyStore._read_version

    def missing_catalog(self, connection, scope, checkpoint_ns, source_id, version):
        if source_id == "instruction:skill-catalog":
            raise MissingActivationBody(BODY_UNAVAILABLE_CODE, "缺少原目录")
        return original(self, connection, scope, checkpoint_ns, source_id, version)

    key = "skill-prompt-after-description-edit"
    with monkeypatch.context() as fault:
        fault.setattr(ResourceActivationBodyStore, "_read_version", missing_catalog)
        with pytest.raises(MissingActivationBody, match="缺少原目录"):
            seal_skill_context(key, manager, tools=tools)
    assert refreshed.seal_binding.prefix.state.frames == frames
    changed = seal_skill_context(key, manager, tools=tools)
    assert changed.seal_binding.prefix.state.frames[:-1] == frames
    update, = parse_source_blocks(changed.seal_binding.prefix.state.frames[-1].content)
    assert update.source_identity == "instruction:skill-catalog"
    assert update.operation == "update" and "技能目录新描述" in update.body
    assert "@@" in update.body and "目录保持不变" in update.body


async def test_real_skill_refresh_and_modes_share_sealed_body(skill_catalog_owner, seal_skill_context, monkeypatch):
    saver, session, thread, _accepted, registry, files, manager = skill_catalog_owner
    owner = ContextSourceOwnerKey(session, thread)

    def seal(key):
        return seal_skill_context(key, manager)

    seal("initial-catalog")
    frozen = manager.frozen_skill_catalog()
    tool = create_skill_load_tool(
        manager, control_admission=lambda _name, _mode: nullcontext(),
        activation_snapshot_resolver=lambda _name: frozen,
    )
    first = json.loads(await tool.ainvoke({"name": "shared", "mode": "tracked"}))
    assert first["status"] == "loaded" and first["tracked"] is True
    before = seal("tracked-body")
    old_bytes = canonical_json_bytes(before.to_dict())
    first_frames = before.seal_binding.prefix.state.frames
    same = json.loads(await tool.ainvoke({"name": "shared"}))
    assert (same["tracked"], same["append_status"], same["revision"]) == (False, "already_active", first["revision"])
    assert manager.prepare_pending() is None
    assert seal("snapshot-same").seal_binding.prefix.state.frames == first_frames

    catalog_id = "skill-entry:workspace:catalog:catalog"
    old_catalog = registry.snapshot(catalog_id).revision
    _write_shared_skill(files.workspace_root / ".bkyd" / "skills", "显式刷新来源", WORKSPACE_BODY)
    async with asyncio.timeout(5):
        while registry.snapshot(catalog_id).revision == old_catalog:
            await asyncio.sleep(0.01)
    catalog_seal = seal("new-catalog")
    original = saver.load_sealed_resource_activation(
        session, thread_id=thread, assembly_id=catalog_seal.assembly_id, model_call_id=catalog_seal.model_call_id,
    )
    frozen = manager.frozen_skill_catalog()
    refreshed = json.loads(await tool.ainvoke({"name": "shared"}))
    assert refreshed["status"] == "loaded" and refreshed["tracked"] is False
    assert refreshed["revision"] == frozen.entries["shared"].activation_revision != first["revision"]
    original_reads = []
    read_payload = saver.read_resource_activation_payload

    def observe_read(snapshot, binding, **kwargs):
        if snapshot.activation_snapshot_id == original.activation_snapshot_id and binding.resource_kind == "skill":
            original_reads.append((binding.facet, binding.display_uri))
        return read_payload(snapshot, binding, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(saver, "read_resource_activation_payload", observe_read)
        updated = seal("refreshed-body")
    assert len(frozen.sources) >= 2
    # 暖封存复用相同的精确载荷，冷恢复只定位原贡献的两份 facet。
    assert original_reads == []
    restored = skill_catalog_from_activation(
        original, lambda snapshot, binding: observe_read(snapshot, binding, storage_owner=(session, thread)),
        skill_uri=frozen.entries["shared"].display_uri,
    )
    assert restored.entries == frozen.entries and len(restored.sources) == 1
    assert [facet for facet, _ in original_reads] == ["catalog", "metadata", "activation"]
    assert {uri for _, uri in original_reads[1:]} == {frozen.entries["shared"].display_uri}
    frames = updated.seal_binding.prefix.state.frames
    assert frames[:len(first_frames)] == first_frames
    new_source = "skill:" + frozen.entries["shared"].entry_identity
    (new_frame, new_ref, new_block), = [(frame, ref, block) for frame in frames if frame.role == "user" and frame.source_protocol is not None
        for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
        if ref.source_identity == new_source]
    assert new_block.body == WORKSPACE_BODY
    switched, = [block for block in parse_root_section(new_frame.content, tag="context_sources")["sources"] if block["source_identity"] == new_source]
    assert (switched["source_identity"], new_ref.source_revision, switched["operation"]) == (
        new_source, refreshed["revision"], "replace",
    )
    previous = next(ref for frame in first_frames for ref in frame.item_refs if ref.source_identity is not None
                    and ref.source_identity.startswith("skill:"))
    assert switched["replaces"] == [previous.source_identity]
    assert new_ref.source_tracking_at_seal == "untracked"
    enabled = json.loads(await tool.ainvoke({"name": "shared", "mode": "tracked"}))
    assert enabled["tracked"] is True and enabled["append_status"] == "already_active"
    assert manager.prepare_pending() is None
    controls = {state.source_id: state for state in saver.load_context_source_control_states(owner)}
    assert controls[new_source].tracking_status == "tracked"
    assert controls[new_source].latest_visible_committed_revision == refreshed["revision"]
    assert canonical_json_bytes(before.to_dict()) == old_bytes
    assert json.loads(await tool.ainvoke({"name": "shared", "mode": "untrack"}))["tracked"] is False
    old_catalog = registry.snapshot(catalog_id).revision
    (files.workspace_root / ".bkyd" / "skills" / "shared" / "SKILL.md").unlink()
    async with asyncio.timeout(5):
        while registry.snapshot(catalog_id).revision == old_catalog:
            await asyncio.sleep(0.01)
    gateway_catalog = seal("gateway-catalog-again")
    frozen = manager.frozen_skill_catalog()
    reselected = json.loads(await tool.ainvoke({"name": "shared"}))
    assert reselected["revision"] == first["revision"]
    assert reselected["queued"] is True and reselected["append_status"] == "appended"
    gateway_source = previous.source_identity
    assert isinstance(gateway_source, str)
    pending = {state.source_id: state for state in saver.load_context_source_control_states(owner)}[gateway_source]
    assert pending.selection_sequence > pending.latest_visible_selection_sequence
    # 接受后丢弃驻留 CSM；下一次 preparation 必须从原 owner 控制行和冻结版本恢复。
    manager = ContextSourceManager(owner=owner, control_state_port=saver)
    returned = seal("gateway-body-again")
    returned_block = parse_root_section(returned.seal_binding.prefix.state.frames[-1].content, tag="context_sources")["sources"][0]
    assert (returned_block["source_identity"], returned_block["operation"]) == (
        gateway_source, "replace",
    )
    assert returned_block["replaces"] == [new_source]
    assert returned.seal_binding.prefix.state.frames[-1].item_refs[0].source_revision == first["revision"]
    assert returned.seal_binding.prefix.state.frames[:-1] == gateway_catalog.seal_binding.prefix.state.frames
    selected = {state.source_id: state for state in saver.load_context_source_control_states(owner)}[gateway_source]
    assert selected.selection_sequence == selected.latest_visible_selection_sequence == pending.selection_sequence
    tool = create_skill_load_tool(manager, control_admission=lambda _name, _mode: nullcontext(),
                                  activation_snapshot_resolver=lambda _name: frozen)
    assert json.loads(await tool.ainvoke({"name": "shared"}))["append_status"] == "already_active"
    assert manager.prepare_pending() is None
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        for sealed in (before, updated, returned):
            restored = cold.get_context_assembly(session, thread, assembly_id=sealed.assembly_id)
            assert canonical_json_bytes(restored.to_dict()) == canonical_json_bytes(sealed.to_dict())
            assert restored.request_hash == sealed.request_hash
            projected = cold.project_context_plan_for_dispatch(
                session, thread, restored.as_sealed_plan(), target_format="chat_completions",
            )
            if sealed is updated:
                content = projected.messages[-1].content
                assert isinstance(content, str)
                assert parse_root_section(content, tag="context_sources")["sources"][0]["replaces"] == switched["replaces"]
        assert cold.load_context_source_control_states(owner) == saver.load_context_source_control_states(owner)
