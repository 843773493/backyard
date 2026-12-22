"""真实 Skill 批量选择在封存与冷恢复后保持正文、顺序和版本。"""

import asyncio
import json
from contextlib import nullcontext

import pytest

from app.agents.tools.skill_loading import create_skill_load_tool
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.resource_activation import ResourceActivationPolicySnapshot
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from tests.integration.backend.sessions.rollout_context.test_skill_catalog_shadow_binding import (
    skill_catalog_owner as skill_catalog_owner,  # noqa: PLC0414 - 真实文件发布与冻结
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)


@pytest.mark.parametrize("source_count", [1, 8])
@pytest.mark.parametrize("cold", [False, True], ids=["resident", "cold"])
async def test_prepare_preserves_skill_selection_across_seal_and_restart(
    skill_catalog_owner, frozen_provider_wire, frozen_provider_activation,
    source_count, cold,
):
    saver, session, thread, accepted, registry, files, manager = skill_catalog_owner
    names = [f"batch-{index:02d}" for index in range(source_count)]
    for name in names:
        source = files.workspace_root / ".bkyd/skills" / name / "SKILL.md"
        source.parent.mkdir(parents=True)
        source.write_text(f"---\nname: {name}\ndescription: 批量选择\n---\n冻结正文 {name}\n", encoding="utf-8")
    async with asyncio.timeout(10):
        while len(registry.snapshot("skill-entry:workspace:catalog:catalog").payload["entries"]) != source_count + 1:
            await asyncio.sleep(0.01)
    owner = ContextSourceOwnerKey(session, thread)
    admission = saver.execution_admission(session, thread_id=thread, execution_id=accepted["initial_execution_id"])
    tools = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
    policy = ResourceActivationPolicySnapshot(default_boundary="turn", boundaries={"skill": "model_call"})

    def prepare(key):
        with (
            session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
            execution_admission_scope(admission, langgraph_thread_id=thread),
        ):
            return saver.prepare_context_for_provider(
                session, thread, turn_id=admission.turn_id, execution_id=admission.execution_id,
                plan_creation_idempotency_key=key, seal_idempotency_key="seal:" + key,
                context_source_manager=manager, tool_set_supplier=lambda: tools,
                **frozen_provider_wire("skill-batch", "chat_completions"),
                **frozen_provider_activation(saver, plan_creation_idempotency_key=key, registry=registry, policy=policy),
            )["snapshot"]

    prepare("skill-batch-initial")
    frozen = manager.frozen_skill_catalog()
    tool = create_skill_load_tool(manager, control_admission=lambda _name, _mode: nullcontext(),
        activation_snapshot_resolver=lambda _name: frozen)
    for name in names:
        receipt = json.loads(await tool.ainvoke({"name": name}))
        assert receipt["status"] == "loaded" and receipt["queued"] and not receipt["tracked"]
    before = saver.load_context_source_control_states(owner)
    selected_ids = {"skill:" + frozen.entries[name].entry_identity for name in names}
    assert {state.source_id for state in before if state.selection_sequence > state.latest_visible_selection_sequence} == selected_ids
    if cold:
        manager = ContextSourceManager(owner=owner, control_state_port=saver)
    selected = prepare("skill-batch-selected")
    unchanged = prepare("skill-batch-unchanged")
    blocks = [(ref, block) for frame in selected.seal_binding.prefix.state.frames
              if frame.role == "user" and frame.source_protocol is not None
              for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
              if block.source_identity in selected_ids]
    assert [(block.source_identity, ref.source_revision, block.body) for ref, block in blocks] == [
        ("skill:" + frozen.entries[name].entry_identity, frozen.entries[name].activation_revision, frozen.entries[name].body)
        for name in names
    ]
    assert unchanged.seal_binding.prefix.state.frames == selected.seal_binding.prefix.state.frames
    after = {state.source_id: state for state in saver.load_context_source_control_states(owner)}
    for state in before:
        if state.source_id in selected_ids:
            assert after[state.source_id].selection_sequence == after[state.source_id].latest_visible_selection_sequence == state.selection_sequence
            assert after[state.source_id].latest_visible_committed_revision == state.latest_revision
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as reader:
        for snapshot in (selected, unchanged):
            assert canonical_json_bytes(reader.get_context_assembly(
                session, thread, assembly_id=snapshot.assembly_id,
            ).to_dict()) == canonical_json_bytes(snapshot.to_dict())
