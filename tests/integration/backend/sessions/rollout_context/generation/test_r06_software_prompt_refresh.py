"""软件提示词更新后，旧会话冷重建仍通过原 CSM 增量采用新说明。"""

from __future__ import annotations

import pytest

from app.agents import middleware_assembly
from app.agents.middleware_prompts import FILESYSTEM_SYSTEM_PROMPT
from app.agents.model_call_execution import ModelCallExecution
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    RuntimeCase,
    _complete_job,
    _session,
    runner_case,
    runtime_case,
    runtime_clock,
)

__all__ = ["runner_case", "runtime_case", "runtime_clock"]


@pytest.mark.asyncio
async def test_old_session_adopts_software_prompt_once_after_cold_rebuild(
    runtime_case: RuntimeCase, runtime_clock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = runtime_case
    saver = case.runner.saver
    source_id = "instruction:filesystem-rules"
    old_prompt, separator, _ = FILESYSTEM_SYSTEM_PROMPT.partition("\n\nAttachment images:")
    assert separator
    old_revision = sha256_jcs({"content": old_prompt})
    new_revision = sha256_jcs({"content": FILESYSTEM_SYSTEM_PROMPT})
    observed = []
    execute = ModelCallExecution.aexecute

    async def record_pending(bridge, request):
        # 只观察真实 factory 登记结果，不替换 producer 或手工 observe。
        observed.append(tuple(
            delta for delta in bridge._context_source_manager.read_sources().deltas
            if delta.source_id == source_id
        ))
        return await execute(bridge, request)

    monkeypatch.setattr(ModelCallExecution, "aexecute", record_pending)
    session, thread = await _session(case.runner)
    owner = ContextSourceOwnerKey(session, thread)
    with monkeypatch.context() as old_release:
        old_release.setattr(middleware_assembly, "FILESYSTEM_SYSTEM_PROMPT", old_prompt)
        await _complete_job(case, session, thread, timeout_seconds=20)
    first = case.model_dispatches[-1].snapshot
    first_bytes = canonical_json_bytes(first.to_dict())
    assert b"Attachment images:" not in canonical_json_bytes(case.model_requests[-1])
    assert first.seal_binding is not None and first.seal_binding.root is not None
    assert any(source.source_identity == source_id and source.revision == old_revision
               for source in first.seal_binding.root.sources)

    # 原驻留 owner 真实卸载；新 manager 只能从持久状态恢复已应用 revision。
    runtime_clock[0] = 1800
    await case.tracker.sweep()
    assert case.tracker.snapshot(session, thread).residency == "cold"
    assert case.compiled[0][2].state == "closed"
    await _complete_job(case, session, thread, timeout_seconds=20)
    assert len(case.compiled) == 2 and len(observed) == 2
    delta, = observed[1]
    assert (delta.kind, delta.previous_revision, delta.revision) == (
        "delta", old_revision, new_revision,
    )
    assert "Attachment images:" in delta.content
    second = case.model_dispatches[-1].snapshot
    binding = second.seal_binding
    assert binding is not None and binding.root == first.seal_binding.root
    assert binding.prefix.state.epoch == first.seal_binding.prefix.state.epoch
    updates = [frame for frame in binding.prefix.state.frames if any(
        ref.source_identity == source_id and ref.source_revision == new_revision
        for ref in frame.item_refs
    )]
    update, = updates
    assert update.role == "user" and b"Attachment images:" in canonical_json_bytes(update.content)
    assert any(message["role"] == "user" and b"Attachment images:" in canonical_json_bytes(message)
               for message in case.model_requests[-1]["messages"])
    applied = next(state for state in saver.load_context_source_control_states(owner)
                   if state.source_id == source_id)
    assert applied.latest_visible_committed_revision == new_revision

    runtime_clock[0] = 3600
    await case.tracker.sweep()
    assert case.tracker.snapshot(session, thread).residency == "cold"
    await _complete_job(case, session, thread, timeout_seconds=20)
    assert len(case.compiled) == 3 and observed[-1] == ()
    third = case.model_dispatches[-1].snapshot
    assert third.seal_binding is not None
    assert len([ref for frame in third.seal_binding.prefix.state.frames for ref in frame.item_refs
                if ref.source_identity == source_id and ref.source_revision == new_revision]) == 1
    assert canonical_json_bytes(saver.get_context_assembly(
        session, thread, assembly_id=first.assembly_id,
    ).to_dict()) == first_bytes
