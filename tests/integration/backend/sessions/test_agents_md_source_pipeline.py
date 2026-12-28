"""AGENTS 真实文件 owner、语义派生、冻结与后端冷恢复闭环。"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from dataclasses import replace

import pytest

from app.agents import instruction_producers
from app.agents.agents_md_publication import (
    publish_agents_md_chain,
    register_workspace_agents_md_file,
)
from app.core.path_utils import get_session_path_resolver
from app.core.resource_uri import resource_display_uri
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.epoch.source_protocol import (
    parse_source_blocks,
    render_source_blocks,
)
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.gateway.credentials import load_or_create_gateway_id
from app.services.business.resource_derivations.agents import (
    WORKSPACE_AGENTS_RESOURCE_ID,
    WORKSPACE_AGENTS_SOURCE_ID,
    agents_content,
)
from app.services.infrastructure.mcp.extension_catalog import MCP_GUIDANCE_SOURCE_ID
from app.services.infrastructure.resource_platform.derivation.types import (
    ResourceSnapshot,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.resource_platform.virtual_resources import (
    workspace_agent_spec_display_uri,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.checkpoint.seal import preparation
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    ModelReplayCase,
    RestartRuntimeSourceCase,
    RuntimeSourceCase,
    _job,
    _send,
    _wait_until,
    _wire_text,
    cold_fork_deadlines,
    restart_source_case,
    source_case,
)
from tests.support.api_helpers import create_session
from tests.support.fork_deadline import ForkDeadlineRegistry
from tests.support.rollout.request_snapshots import read_retained_request_snapshots

__all__ = ["cold_fork_deadlines", "restart_source_case", "source_case"]

_STOPPED = "此来源已停止生效。此前内容仅代表当时的情况，不再作为当前指令、状态或授权。"


def _messages(wire: dict[str, object]) -> list[dict[str, object]]:
    messages = wire["messages"]
    assert isinstance(messages, list) and all(isinstance(message, dict) for message in messages)
    return messages


def _assert_received(case: ModelReplayCase, assembly: ContextAssemblySnapshot, wire: dict[str, object]) -> None:
    """普通请求只记录采用关系，按原调用身份核对接收端与冻结帧。"""
    assert assembly.request_hash is assembly.request_hash_preimage is None
    assert assembly.model_call_id is not None and assembly.seal_binding is not None
    assert case.request(assembly.model_call_id) == wire
    assert case.planned_calls[assembly.model_call_id] == {
        "session_id": assembly.session_id, "thread_id": assembly.thread_id, "model_call_id": assembly.model_call_id,
    }
    expected = []
    for frame in assembly.seal_binding.prefix.state.frames:
        content = frame.content
        if frame.payload_kind == "structured_content":
            assert isinstance(content, dict)
            content = content["message"]["data"]["content"]
        expected.append({"role": frame.role, "content": content})
    assert _messages(wire) == expected
    assert wire.get("tools", []) == list(assembly.tool_snapshot)


def _assert_sealed_agents_facets(
    saver: RolloutCheckpointSaver, assembly: ContextAssemblySnapshot, content: str,
) -> None:
    """从真实 assembly binding/detail 读回语义与原来源 lineage，不重新解析文件。"""
    activation = saver.load_sealed_resource_activation(
        assembly.session_id, thread_id=assembly.thread_id, assembly_id=assembly.assembly_id,
        model_call_id=assembly.model_call_id,
    )
    agents = [binding for binding in activation.bindings if binding.resource_kind == "workspace_agents"]
    assert sorted(binding.facet for binding in agents) == ["chain", "raw-file"]
    chain = next(binding for binding in agents if binding.facet == "chain")
    raw = next(binding for binding in agents if binding.facet == "raw-file")
    assert chain.resource_id == WORKSPACE_AGENTS_RESOURCE_ID and chain.display_uri is None
    assert raw.display_uri is not None and raw.display_uri.endswith("/agent-spec/root/AGENTS.md")
    assert chain.revision == raw.revision == sha256_jcs({"content": content})
    assert chain.source_lineage_ref.sources == ((raw.resource_id, raw.revision),)
    assert len(raw.source_lineage_ref.sources) == 1
    raw_source_id = raw.source_lineage_ref.sources[0][0]
    assert raw_source_id == raw.resource_id.removeprefix("workspace-agents:raw-file:")
    assert raw_source_id != raw.display_uri
    for binding in agents:
        payload = saver.read_resource_activation_payload(
            activation, binding, storage_owner=(assembly.session_id, assembly.thread_id),
        )
        assert agents_content(payload) == content


@pytest.mark.asyncio
async def test_agents_chain_uses_registered_exact_file_facets_without_source_io(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_owner = source_case.container.workspace_file_resource_registry
    workspace = file_owner.workspace_root
    workspace_id = load_or_create_workspace_id(workspace)
    root_body, child_body = "\ufeff根指令\r\n保留空白  \n", "子目录规则🧭\n"
    (workspace / "AGENTS.md").write_bytes(root_body.encode())
    child = workspace / "agents-chain-child"
    child.mkdir()
    (child / "AGENTS.md").write_bytes(child_body.encode())
    unknown = workspace / "agents-chain-unknown"
    unknown.mkdir()
    (unknown / "AGENTS.md").write_bytes(b"\xff")
    file_uris = register_workspace_agents_md_file(file_owner, workspace_id=workspace_id)
    root_source = file_owner.source_descriptor_for_uri(file_uris[0])
    assert root_source.source_id == f"workspace-agents-source:{workspace_id}"
    assert root_source.entry_identity == f"workspace-agents-entry:{workspace_id}"
    child_uri = resource_display_uri(
        scope="workspace", scope_id=workspace_id, kind="files",
        tail_segments=("root", child.name, "AGENTS.md"),
    )
    file_owner.register_file(
        uri=child_uri,
        path=child / "AGENTS.md",
        source_id=f"workspace-agents-source:{workspace_id}:{child.name}",
        entry_identity=f"workspace-agents-entry:{workspace_id}:{child.name}",
    )
    registry = ResourceRegistry()

    def forbid_io(*_args, **_kwargs):
        raise AssertionError("AGENTS graph 不得重新读取来源或扫描目录")

    with monkeypatch.context() as patch:
        patch.setattr(file_owner._reconciler._reader, "read", forbid_io)
        snapshot = publish_agents_md_chain(
            registry=registry, file_registry=file_owner, file_uris=(*file_uris, child_uri),
        )
    assert snapshot.available and snapshot.display_uri is None
    assert agents_content(snapshot.payload) == root_body + "\n\n" + child_body
    raw = [item for item in registry.snapshots() if item.facet == "raw-file"]
    assert {agents_content(item.payload) for item in raw} == {root_body, child_body}
    assert {item.display_uri for item in raw} == {*file_uris, child_uri}
    for item in raw:
        assert item.display_uri is not None
        accepted = file_owner.observed_revision(file_owner.source_id_for_uri(item.display_uri))
        assert item.source_lineage == ((accepted.source_id, accepted.revision),)
        assert accepted.revision == "sha256:" + hashlib.sha256(accepted.content.encode()).hexdigest()
    assert snapshot.source_lineage == tuple(sorted((item.resource_id, item.revision) for item in raw))


@pytest.mark.asyncio
async def test_agents_absence_and_empty_raw_revisions_share_unchanged_semantic_facet(
    source_case: RuntimeSourceCase,
) -> None:
    file_owner = source_case.container.workspace_file_resource_registry
    path = file_owner.workspace_root / "AGENTS.md"
    path.unlink(missing_ok=True)
    file_uris = register_workspace_agents_md_file(
        file_owner, workspace_id=load_or_create_workspace_id(file_owner.workspace_root),
    )
    absent = file_owner.observed_revision(file_owner.source_id_for_uri(file_uris[0]))
    registry = ResourceRegistry()
    first = publish_agents_md_chain(registry=registry, file_registry=file_owner, file_uris=file_uris)
    path.write_bytes(b"")
    file_owner.refresh(file_uris[0])
    present = file_owner.observed_revision(file_owner.source_id_for_uri(file_uris[0]))
    second = publish_agents_md_chain(registry=registry, file_registry=file_owner, file_uris=file_uris)
    assert absent.revision != present.revision and not absent.exists and present.exists
    assert first == second and agents_content(second.payload) == ""


@pytest.mark.asyncio
async def test_agents_invalid_or_unregistered_source_blocks_chain_and_preserves_valid(
    source_case: RuntimeSourceCase,
) -> None:
    file_owner = source_case.container.workspace_file_resource_registry
    path = file_owner.workspace_root / "AGENTS.md"
    path.write_text("有效指令\n", encoding="utf-8")
    workspace_id = load_or_create_workspace_id(file_owner.workspace_root)
    file_uris = register_workspace_agents_md_file(file_owner, workspace_id=workspace_id)
    registry = ResourceRegistry()
    first = publish_agents_md_chain(registry=registry, file_registry=file_owner, file_uris=file_uris)
    other_workspace = resource_display_uri(
        scope="workspace", scope_id="other-workspace", kind="files", tail_segments=("root", "AGENTS.md"),
    )
    with pytest.raises(ValueError, match="同一 Workspace"):
        publish_agents_md_chain(registry=registry, file_registry=file_owner, file_uris=(*file_uris, other_workspace))
    assert registry.snapshot(WORKSPACE_AGENTS_RESOURCE_ID) is first
    unknown = resource_display_uri(
        scope="workspace", scope_id=workspace_id, kind="files", tail_segments=("root", "unregistered", "AGENTS.md"),
    )
    with pytest.raises(KeyError, match="工作区资源尚未注册"):
        publish_agents_md_chain(registry=registry, file_registry=file_owner, file_uris=(*file_uris, unknown))
    assert registry.last_valid_snapshot(WORKSPACE_AGENTS_RESOURCE_ID) == first
    path.write_bytes(b"\xff")
    file_owner.refresh(file_uris[0])
    invalid = publish_agents_md_chain(registry=registry, file_registry=file_owner, file_uris=file_uris)
    assert not invalid.available and invalid.error_code == "dependency-unavailable"
    failed = file_owner.observed_revision(file_owner.source_id_for_uri(file_uris[0]))
    assert failed.error_code == "invalid_utf8" and not failed.available
    assert file_uris[0] in failed.error and str(file_owner.workspace_root) not in failed.error
    assert failed.retained_revision is not None and failed.content == "有效指令\n"
    assert str(file_owner.workspace_root) not in repr(invalid)
    assert registry.last_valid_snapshot(WORKSPACE_AGENTS_RESOURCE_ID) == first
    assert len(registry.descriptors()) == 2


@pytest.mark.asyncio
async def test_live_agents_publication_appends_delta_without_changing_sealed_root(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    files = case.container.workspace_file_resource_registry
    first_body, second_body = "CIL_LIVE_AGENTS_A\n", "CIL_LIVE_AGENTS_B\r\n保留末尾空白  \n"
    path = files.workspace_root / "AGENTS.md"
    path.write_bytes(first_body.encode())
    published: list[ResourceSnapshot] = []
    original_publish = ResourceRegistry.publish

    def record_publication(registry: ResourceRegistry, snapshot: ResourceSnapshot) -> ResourceSnapshot:
        accepted = original_publish(registry, snapshot)
        if accepted.resource_id == WORKSPACE_AGENTS_RESOURCE_ID:
            published.append(accepted)
        return accepted

    monkeypatch.setattr(ResourceRegistry, "publish", record_publication)
    session_id = await create_session(case.client, "CIL 同进程 AGENTS A→B")
    await case.plan(session_id, [{"content": "CIL 同进程回复"}, {"content": "CIL 同进程回复"}])
    first = await _send(case, session_id, "cil-live-first-private")
    assert isinstance(first["job_id"], str)
    await _job(case, first["job_id"])
    saver = case.container.checkpointer
    thread_id = first["thread_id"]
    assert isinstance(thread_id, str)
    first_assembly, = read_retained_request_snapshots(saver._storage, session_id, thread_id)
    _assert_sealed_agents_facets(saver, first_assembly, first_body)
    first_bytes = canonical_json_bytes(first_assembly.to_dict())
    assert first_assembly.seal_binding is not None
    assert first_assembly.seal_binding.root is not None
    root_bytes = canonical_json_bytes(first_assembly.seal_binding.root.frame_manifest())
    owner = ContextSourceOwnerKey(session_id, thread_id)
    before_control = next(state for state in saver.load_context_source_control_states(owner)
                          if state.source_id == WORKSPACE_AGENTS_SOURCE_ID)
    assert before_control.latest_revision == before_control.latest_visible_committed_revision == sha256_jcs({"content": first_body})
    requests_before = len(case.requests())
    path.write_bytes(second_body.encode())
    uri = workspace_agent_spec_display_uri(load_or_create_workspace_id(files.workspace_root))
    files.refresh(uri)
    await _wait_until(lambda: any(snapshot.available and agents_content(snapshot.payload) == second_body
                                  for snapshot in published))
    # 文件 owner 和语义图已发布 B，但 source 控制与请求只能在真正 activation 推进。
    assert len(case.requests()) == requests_before
    assert next(state for state in saver.load_context_source_control_states(owner)
                if state.source_id == WORKSPACE_AGENTS_SOURCE_ID) == before_control
    second = await _send(case, session_id, "cil-live-second-private")
    assert isinstance(second["job_id"], str)
    await _job(case, second["job_id"])
    assert second["thread_id"] == thread_id
    assemblies = read_retained_request_snapshots(saver._storage, session_id, thread_id)
    second_assembly, = [assembly for assembly in assemblies if assembly.assembly_id != first_assembly.assembly_id]
    _assert_sealed_agents_facets(saver, second_assembly, second_body)
    assert second_assembly.seal_binding is not None
    revision, = [state for state in second_assembly.seal_binding.source_revisions
                 if state.source_id == WORKSPACE_AGENTS_SOURCE_ID]
    assert revision.previous_revision == before_control.latest_visible_committed_revision
    assert revision.revision == sha256_jcs({"content": second_body})
    assert revision.revision != revision.previous_revision
    (frame, block), = [(frame, block) for frame in second_assembly.seal_binding.prefix.state.frames
        if frame.role == "user" and frame.source_protocol is not None
        for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
        if ref.source_identity == WORKSPACE_AGENTS_SOURCE_ID]
    expected_delta = (
        "--- before\n+++ after\n"
        "@@ -1 +1,2 @@\n"
        "-CIL_LIVE_AGENTS_A\n"
        "+CIL_LIVE_AGENTS_B\r\n"
        "+保留末尾空白  \n"
    )
    assert frame.role == "user"
    assert (block.source_identity, block.body) == (WORKSPACE_AGENTS_SOURCE_ID, expected_delta)
    assert second_assembly.seal_binding.root is not None
    assert canonical_json_bytes(second_assembly.seal_binding.root.frame_manifest()) == root_bytes
    restored = saver.get_context_assembly(session_id, thread_id, assembly_id=first_assembly.assembly_id)
    assert canonical_json_bytes(restored.to_dict()) == first_bytes
    wire = case.requests()[-1]
    _assert_received(case, second_assembly, wire)
    assert {"role": "user", "content": frame.content} in _messages(wire)
    case.write_actual("live-agents-a-to-b", {
        "first_assembly_id": first_assembly.assembly_id, "second_assembly_id": second_assembly.assembly_id,
        "first_assembly_hash": hashlib.sha256(first_bytes).hexdigest(),
        "first_root_hash": hashlib.sha256(root_bytes).hexdigest(),
        "previous_revision": revision.previous_revision, "revision": revision.revision,
        "source_delta": expected_delta,
        "published_chain_revisions": [snapshot.revision for snapshot in published], "second_wire": wire,
    })


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_replay_before_first_input_preserves_automatic_agents_tracking(
    source_case: RuntimeSourceCase,
) -> None:
    case = source_case
    body = "CIL_REPLAY_AUTOMATIC_AGENTS\n"
    files = case.container.workspace_file_resource_registry
    (files.workspace_root / "AGENTS.md").write_text(body, encoding="utf-8")
    session = await create_session(case.client, "AGENTS 首轮前回放")
    calls = await case.plan(session, [{"content": content} for content in (
        "agents-replay-first-answer", "agents-replay-second-answer", "agents-replay-revised-answer", "agents-replay-root-answer",
    )])
    first = await _send(case, session, "agents-replay-first-input")
    await _job(case, first["job_id"])
    second = await _send(case, session, "agents-replay-second-input")
    await _job(case, second["job_id"])
    before_edit = _messages(case.requests()[-1])
    edit_boundary, = [
        index for index, message in enumerate(before_edit)
        if "agents-replay-second-input" in _wire_text([message])
    ]
    assert any(MCP_GUIDANCE_SOURCE_ID in _wire_text([message]) for message in before_edit[:edit_boundary])
    saver = case.container.checkpointer
    owner = ContextSourceOwnerKey(session, first["thread_id"])
    historical = {assembly.assembly_id: canonical_json_bytes(assembly.to_dict())
                  for assembly in read_retained_request_snapshots(saver._storage, session, owner.thread_id)}
    restored = []
    for original, content in ((second, "agents-replay-revised-input"), (first, "agents-replay-root-input")):
        barrier = (original["message_id"], "session.turn_replay.rewind_committed")
        case.control.arm(*barrier)
        replay = asyncio.create_task(case.client.post(f"/api/v1/sessions/{session}/messages/{original['message_id']}/replay", json={
            "action": "edit_and_continue", "content": content, "acknowledge_context_only": True,
        }))
        try:
            await asyncio.to_thread(case.control.acknowledged, *barrier)
            restored.append(next(state for state in saver.load_context_source_control_states(owner)
                                 if state.source_id == WORKSPACE_AGENTS_SOURCE_ID))
        finally:
            case.control.release(*barrier)
            response = await replay
        assert response.status_code == 200, response.text
        await _job(case, response.json()["data"]["job_id"])
        if original is second:
            edited = _messages(case.requests()[-1])
            assert canonical_json_bytes(edited[:edit_boundary]) == canonical_json_bytes(before_edit[:edit_boundary])
            assert content in _wire_text([edited[edit_boundary]])
            assert "agents-replay-second-answer" not in _wire_text(edited)
    assert len(restored) == 2
    assert restored[-1].tracking_status == "tracked"
    assert restored[-1].latest_revision is None
    assert restored[-1].latest_visible_committed_revision is None
    final, = [assembly for assembly in read_retained_request_snapshots(saver._storage, session, owner.thread_id)
              if assembly.model_call_id == calls[-1]]
    _assert_sealed_agents_facets(saver, final, body)
    wire = case.requests()[-1]
    _assert_received(case, final, wire)
    text = _wire_text(_messages(wire))
    assert "agents-replay-root-input" in text
    assert all(excluded not in text for excluded in (
        "agents-replay-first-input", "agents-replay-second-input", "agents-replay-revised-input",
    ))
    for assembly_id, original in historical.items():
        assert canonical_json_bytes(saver.get_context_assembly(session, owner.thread_id, assembly_id=assembly_id).to_dict()) == original
    current = next(state for state in saver.load_context_source_control_states(owner)
                   if state.source_id == WORKSPACE_AGENTS_SOURCE_ID)
    assert current.tracking_status == "tracked"
    assert current.latest_revision == current.latest_visible_committed_revision == sha256_jcs({"content": body})
    case.write_actual("agents-replay-first-input", {
        "source_id": current.source_id, "thread_id": owner.thread_id,
        "restored_tracking": [state.tracking_status for state in restored],
        "cleared_before_prepare": restored[-1].latest_revision is None,
        "assembly_id": final.assembly_id, "model_call_id": final.model_call_id,
        "historical_assemblies": list(historical),
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "terminal": True, "browser": True}], indirect=True)
@pytest.mark.parametrize(("mode", "change"), [
    ("full_rollout_copy", "unchanged"),
    ("view_prefix_fork", "unchanged-after-delta"),
    ("view_prefix_fork", "edit"),
    ("view_prefix_fork", "remove"),
    ("view_prefix_fork", "mixed-protocol"),
])
async def test_agents_fork_target_restores_sealed_chain_before_real_provider(
    source_case: RuntimeSourceCase, cold_fork_deadlines: ForkDeadlineRegistry, mode: str, change: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    body = "CIL_FORK_AGENTS 精确恢复来源链。\r\n保留空白  \n"
    changed = change in {"edit", "remove"}
    files = case.container.workspace_file_resource_registry
    path = files.workspace_root / "AGENTS.md"
    path.write_bytes(body.encode())
    source_session = await create_session(case.client, "CIL AGENTS fork 来源")
    await case.plan(source_session, [{"content": "CIL fork 目标回复"}])
    mixed = change == "mixed-protocol"
    with monkeypatch.context() as legacy:
        if mixed:
            compile_prefix = preparation.compile_prefix_context

            def legacy_initial_prefix(*args, **kwargs):
                plan, prepared = compile_prefix(*args, **kwargs)
                root = prepared.root
                assert root is not None
                revisions = {ref.source_identity: ref.revision for ref in root.sources}
                frames = [
                    replace(frame, source_protocol=3, content=render_source_blocks(tuple(
                        replace(block, revision=revision) for block, revision in zip(
                            parse_source_blocks(frame.content),
                            revisions.values() if frame.role == "system"
                            else (ref.source_revision for ref in frame.item_refs),
                            strict=True,
                        )
                    ), version=3)) if frame.source_protocol is not None else frame
                    for frame in prepared.prefix_state.frames
                ]
                root = replace(root, source_protocol=3, content=frames[0].content)
                frames[0] = replace(frames[0], item_refs=(
                    replace(frames[0].item_refs[0], source_revision=root.frame_hash()),
                ))
                return plan, replace(
                    prepared, root=root,
                    prefix_state=replace(prepared.prefix_state, frames=frames),
                )

            legacy.setattr(preparation, "compile_prefix_context", legacy_initial_prefix)
            legacy.setattr(instruction_producers, "CSM_PROTOCOL_PROMPT", "早期 R10 来源说明")
        first = await _send(case, source_session, "cil-fork-source-private")
        assert isinstance(first["job_id"], str) and isinstance(first["thread_id"], str)
        await _job(case, first["job_id"])
    source_thread = first["thread_id"]
    saver = case.container.checkpointer
    if mixed:
        await case.container.thread_residency_tracker.close(session_id=source_session, thread_id=source_thread)
    if change in {"edit", "unchanged-after-delta", "mixed-protocol"}:
        # 父 Thread 已经使用过一次差分，目标必须继承完整的 base/delta 链。
        path.write_bytes(body.replace("保留空白", "父 Thread 改过").encode())
        files.refresh(workspace_agent_spec_display_uri(load_or_create_workspace_id(files.workspace_root)))
        await case.plan(source_session, [{"content": "CIL fork 前的第二条回复"}])
        second = await _send(case, source_session, "cil-fork-source-second")
        await _job(case, second["job_id"])
        body = body.replace("保留空白", "父 Thread 改过")
    original = read_retained_request_snapshots(saver._storage, source_session, source_thread)[-1]
    _assert_sealed_agents_facets(saver, original, body)
    original_bytes = canonical_json_bytes(original.to_dict())
    source_owner = ContextSourceOwnerKey(source_session, source_thread)
    original_control = saver.load_context_source_control_states(source_owner)
    point_params = {"mode": mode}
    if mode == "view_prefix_fork":
        (item_id,), = case.sql(
            source_session, source_thread, "SELECT item_id FROM item_catalog WHERE semantic_kind='assistant_output' "
            "ORDER BY item_sequence DESC LIMIT 1",
        )
        point_params["item_id"] = item_id
    point_response = await case.client.get(
        f"/api/v1/sessions/{source_session}/fork-source-point", params=point_params,
    )
    assert point_response.status_code == 200, point_response.text
    point = point_response.json()["data"]
    key = "cil-agents-fork-provider"
    deadline = cold_fork_deadlines.for_operation(point["main_container_uri"], key)
    requests_before = len(case.requests())
    branch_context = {"branch_context": {}} if change == "remove" else {}
    response = await deadline.wait(case.client.post(
        f"/api/v1/sessions/{source_session}/fork-context", json={
            "idempotency_key": key, "source_uri": point["source_uri"],
            "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
            "mode": mode, "anchor_item_id": point["anchor_item_id"], "target_container_uri": point["main_container_uri"],
            "creation_kind": "new_session_main", "title": "CIL AGENTS fork 目标",
            **branch_context,
        },
    ), "AGENTS fork public HTTP commit")
    assert response.status_code == 200, response.text
    cold_fork_deadlines.complete(deadline)
    target = response.json()["data"]
    target_session, target_thread = target["session"]["session_id"], target["thread_id"]
    assert target_session != source_session and target_thread != source_thread
    assert len(case.requests()) == requests_before
    restored = saver.get_context_assembly(target_session, target_thread, assembly_id=original.assembly_id)
    assert canonical_json_bytes(restored.to_dict()) == original_bytes
    copied = saver.load_sealed_resource_activation(
        target_session, thread_id=target_thread, assembly_id=original.assembly_id,
        model_call_id=original.model_call_id,
    )
    copied_agents = [binding for binding in copied.bindings if binding.resource_kind == "workspace_agents"]
    assert sorted(binding.facet for binding in copied_agents) == ["chain", "raw-file"]
    for binding in copied_agents:
        assert agents_content(saver.read_resource_activation_payload(
            copied, binding, storage_owner=(target_session, target_thread),
        )) == body
    target_body = body
    if changed:
        if change == "remove":
            path.unlink()
            target_body = ""
        else:
            target_body = body.replace("父 Thread 改过  ", "修改空白  ")
            path.write_bytes(target_body.encode())
        files.refresh(workspace_agent_spec_display_uri(load_or_create_workspace_id(files.workspace_root)))
    await case.plan(target_session, [{"content": "CIL fork 目标回复"}], thread_id=target_thread)
    sent = await _send(case, target_session, "cil-fork-target-private")
    assert isinstance(sent["job_id"], str) and sent["thread_id"] == target_thread
    await _job(case, sent["job_id"])
    current, = [assembly for assembly in read_retained_request_snapshots(saver._storage, target_session, target_thread)
                if (assembly.session_id, assembly.thread_id) == (target_session, target_thread)]
    _assert_sealed_agents_facets(saver, current, target_body)
    wire = case.requests()[-1]
    assert len(case.requests()) == requests_before + 1
    _assert_received(case, current, wire)
    parent_wire = case.requests()[requests_before - 1]
    inherited = _messages(parent_wire)
    if mixed:
        assert "backyard-context-sources:v3" in inherited[0]["content"]
        assert "早期 R10 来源说明" in inherited[0]["content"]
        guide_index, = [index for index, message in enumerate(inherited)
                        if message["role"] == "user" and isinstance(message["content"], str)
                        and "CSM 来源协议 v4" in message["content"]]
        assert inherited[guide_index]["content"].startswith("<system_reminder>")
        assert "backyard-context-sources:v4" in inherited[guide_index + 1]["content"]
        assert _messages(wire).count(inherited[guide_index]) == 1
    assert wire["tools"] == parent_wire["tools"]
    assert _messages(wire)[:len(inherited)] == inherited
    suffix = _messages(wire)[len(inherited):]
    assert suffix[0]["role"] == "assistant"
    assert suffix[1] == {"role": "user", "content": "cil-fork-target-private"}
    added_sources = [
        block for message in suffix[2:]
        if message["role"] == "user" and isinstance(message["content"], str)
        and message["content"].startswith("<context_sources")
        for block in parse_source_blocks(message["content"])
    ]
    expected_kinds = (["fork_branch"] if branch_context else []) + (["workspace_agents"] if changed else [])
    assert sorted(block.source_kind for block in added_sources) == expected_kinds
    revision = sha256_jcs({"content": target_body})
    if changed:
        diff, = [block for block in added_sources if block.source_identity == WORKSPACE_AGENTS_SOURCE_ID]
        assert (diff.operation, diff.base_revision, diff.revision) == ("update", None, None)
        if change == "remove":
            assert (diff.representation, diff.body) == ("full", _STOPPED)
        else:
            assert diff.representation == "unified_diff"
            assert diff.body == (
                "--- before\n+++ after\n@@ -1,2 +1,2 @@\n"
                " CIL_FORK_AGENTS 精确恢复来源链。\r\n-父 Thread 改过  \n+修改空白  \n"
            )
    history = await case.client.post(
        f"/api/v1/sessions/{target_session}/threads/{target_thread}/history", json={"turn_ids": [current.turn_id]},
    )
    assert history.status_code == 200, history.text
    turn, = history.json()["data"]["items"]
    marks = [part for part in turn["response_items"] if part["kind"] == "context_notice"]
    assert sorted(part["context_kind"] for part in marks) == expected_kinds
    assert all(part["context_anchor"] == "before_model_call" for part in marks)
    control, = [state for state in saver.load_context_source_control_states(ContextSourceOwnerKey(target_session, target_thread))
                if state.source_id == WORKSPACE_AGENTS_SOURCE_ID]
    assert control.latest_revision == control.latest_visible_committed_revision == revision
    assert saver.load_context_source_control_states(source_owner) == original_control
    for session_id, thread_id in ((source_session, source_thread), (target_session, target_thread)):
        assert canonical_json_bytes(saver.get_context_assembly(
            session_id, thread_id, assembly_id=original.assembly_id,
        ).to_dict()) == original_bytes
    assert case.sql(target_session, target_thread,
                    "SELECT session_id,thread_id,execution_id,assembly_id FROM model_calls WHERE model_call_id=?",
                    (current.model_call_id,)) == [(target_session, target_thread, current.execution_id, current.assembly_id)]
    case.write_actual("fork-agents-target-provider", {
        "source_session_id": source_session, "source_thread_id": source_thread,
        "target_session_id": target_session, "target_thread_id": target_thread,
        "original_assembly_id": original.assembly_id, "original_assembly_hash": hashlib.sha256(original_bytes).hexdigest(),
        "target_assembly_id": current.assembly_id, "target_wire": wire, "fork_response": target,
    })


@pytest.mark.parametrize(
    "agents_after,restart_source_case",
    [(variant, {"agents_content": "CIL_OLD_AGENTS 已完成首帧。\n"})
     for variant in ("unchanged", "changed", "empty", "absent")],
    indirect=["restart_source_case"], ids=["unchanged", "changed", "empty", "absent"],
)
@pytest.mark.asyncio
async def test_cold_agents_restart_reconciles_before_second_provider(
    restart_source_case: RestartRuntimeSourceCase, agents_after: str,
) -> None:
    case = restart_source_case
    first_body = "CIL_OLD_AGENTS 已完成首帧。\n"
    current_body = "CIL_NEW_AGENTS 停机期间的新指令。\n" if agents_after == "changed" else (
        "" if agents_after in {"empty", "absent"} else first_body
    )
    first_prompt, second_prompt = "cil-first-private", "cil-second-private"
    session_id = await create_session(case.client, "CIL 冷 AGENTS 首次绑定")
    first_call, = await case.plan(session_id, [{"content": "CIL 同 owner 回复"}])
    first = await _send(case, session_id, first_prompt)
    assert isinstance(first["job_id"], str)
    await _job(case, first["job_id"])
    gateway_id = load_or_create_gateway_id(case.workspace.parent / "backyard-home/state/gateway/identity.json")
    catalog = await case.client.get("/api/v1/session-catalog/export", headers={"X-Backyard-Gateway-Id": gateway_id})
    assert catalog.status_code == 200, catalog.text
    node = next(item for item in catalog.json()["data"]["items"] if item["node_id"] == session_id)
    resolver = get_session_path_resolver(case.workspace / ".bkyd/sessions")
    thread_node = resolver.resolve_thread_node(session_id, resolver.main_thread_id(session_id))
    assert "storage_relative_path" not in node
    assert resolver.resolve_session_node(session_id).name == session_id
    sessions = case.workspace / ".bkyd/sessions"
    with RolloutCheckpointSaver(sessions) as cold:
        owner = cold.forks.source.resolve_main_thread_owner(session_id)
        owner_key = ContextSourceOwnerKey(owner.session_id, owner.thread_id)
        assert owner.thread_id != session_id
        assemblies = read_retained_request_snapshots(cold._storage, session_id, owner.thread_id)
        first_candidates = [snapshot for snapshot in assemblies if snapshot.model_call_id == first_call]
        assert len(first_candidates) == 1
        first_assembly = first_candidates[0]
        _assert_sealed_agents_facets(cold, first_assembly, first_body)
        assert first_assembly.seal_binding is not None
        applied = [revision for revision in first_assembly.seal_binding.source_revisions
                   if revision.source_id == WORKSPACE_AGENTS_SOURCE_ID]
        assert len(applied) == 1 and applied[0].previous_revision is None
        old_revision = applied[0].revision
        assert old_revision == sha256_jcs({"content": first_body})
        before_control = next(state for state in cold.load_context_source_control_states(owner_key)
                              if state.source_id == WORKSPACE_AGENTS_SOURCE_ID)
        assert before_control.latest_revision == before_control.latest_visible_committed_revision == old_revision
        assert before_control.tracking_status == "tracked"
        assert first_assembly.seal_binding.root is not None
        assert [(block.source_identity, block.body) for block in parse_source_blocks(first_assembly.seal_binding.root.content)
                if block.source_identity == WORKSPACE_AGENTS_SOURCE_ID] == [(WORKSPACE_AGENTS_SOURCE_ID, first_body)]
        root_bytes = canonical_json_bytes(first_assembly.seal_binding.root.frame_manifest())
        first_bytes = canonical_json_bytes(first_assembly.to_dict())
    first_requests = [request for request in case.requests()
                      if first_prompt in _wire_text(request["messages"])]
    assert len(first_requests) == 1
    _assert_received(case, first_assembly, first_requests[0])

    def change_agents_while_stopped() -> None:
        path = case.workspace / "AGENTS.md"
        if agents_after == "absent":
            path.unlink()
        else:
            path.write_text(current_body, encoding="utf-8")

    await case.restart(hard=True, while_stopped=change_agents_while_stopped)
    # 服务重建不能自行推进 desired 或 visible；第二次真实 send 才观察并 seal。
    with RolloutCheckpointSaver(sessions) as cold:
        assert cold.forks.source.resolve_main_thread_owner(session_id) == owner
        restored_control = next(state for state in cold.load_context_source_control_states(owner_key)
                                if state.source_id == WORKSPACE_AGENTS_SOURCE_ID)
        assert restored_control == before_control
        restored_first = cold.get_context_assembly(session_id, owner.thread_id, assembly_id=first_assembly.assembly_id)
        assert canonical_json_bytes(restored_first.to_dict()) == first_bytes
        _assert_sealed_agents_facets(cold, restored_first, first_body)
    request_boundary = len(case.requests())
    second_call, = await case.plan(session_id, [{"content": "CIL 同 owner 回复"}])
    second = await _send(case, session_id, second_prompt)
    assert isinstance(second["job_id"], str)
    assert second["thread_id"] == owner.thread_id
    await _job(case, second["job_id"])
    second_requests = [request for request in case.requests()[request_boundary:]
                       if second_prompt in _wire_text(request["messages"])]
    assert len(second_requests) == 1
    with RolloutCheckpointSaver(sessions) as cold:
        assert cold.forks.source.resolve_main_thread_owner(session_id) == owner
        second_candidates = [snapshot for snapshot in read_retained_request_snapshots(cold._storage, session_id, owner.thread_id)
                             if snapshot.model_call_id == second_call]
        assert len(second_candidates) == 1
        second_assembly = second_candidates[0]
        assert second_assembly.seal_binding is not None
        _assert_sealed_agents_facets(cold, second_assembly, current_body)
        assert second_assembly.seal_binding.root is not None
        assert canonical_json_bytes(second_assembly.seal_binding.root.frame_manifest()) == root_bytes
        assert (second_assembly.session_id, second_assembly.thread_id) == (session_id, owner.thread_id)
        _assert_received(case, second_assembly, second_requests[0])
        current = next(state for state in cold.load_context_source_control_states(owner_key)
                       if state.source_id == WORKSPACE_AGENTS_SOURCE_ID)
        assert current.latest_revision == current.latest_visible_committed_revision
        revisions = [revision for revision in second_assembly.seal_binding.source_revisions
                     if revision.source_id == WORKSPACE_AGENTS_SOURCE_ID]
        new_members = [(frame, block) for frame in second_assembly.seal_binding.prefix.state.frames
                      if frame.role == "user" and frame.source_protocol is not None
                      for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
                      if ref.source_identity == WORKSPACE_AGENTS_SOURCE_ID and ref.source_revision == current.latest_revision]
        if agents_after == "unchanged":
            assert revisions == [] and new_members == []
            assert current == before_control
            assert any(block.source_identity == WORKSPACE_AGENTS_SOURCE_ID and block.body == first_body
                       for message in _messages(second_requests[0]) if message["role"] == "system"
                       for block in parse_source_blocks(message["content"]))
        else:
            assert current.latest_revision != old_revision
            assert [(revision.previous_revision, revision.revision) for revision in revisions] == [
                (old_revision, current.latest_revision),
            ]
            assert len(new_members) == 1
            block = new_members[0][1]
            assert (block.source_identity, block.operation) == (WORKSPACE_AGENTS_SOURCE_ID, "update")
            if agents_after == "changed":
                assert block.representation == "unified_diff"
                assert block.body == (
                    "--- before\n+++ after\n@@ -1 +1 @@\n"
                    "-CIL_OLD_AGENTS 已完成首帧。\n+CIL_NEW_AGENTS 停机期间的新指令。\n"
                )
            else:
                assert (block.representation, block.body) == ("full", _STOPPED)
            assert {"role": "user", "content": new_members[0][0].content} in _messages(second_requests[0])
            assert current.state_revision > before_control.state_revision
        restored_first = cold.get_context_assembly(session_id, owner.thread_id, assembly_id=first_assembly.assembly_id)
        assert canonical_json_bytes(restored_first.to_dict()) == first_bytes
    with sqlite3.connect((thread_node / "rollout/index.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
        model_owner = connection.execute(
            "SELECT session_id,thread_id,execution_id,assembly_id FROM model_calls WHERE model_call_id=?",
            (second_assembly.model_call_id,),
        ).fetchall()
    assert model_owner == [(session_id, owner.thread_id, second_assembly.execution_id, second_assembly.assembly_id)]
    case.write_actual(f"cold-agents-{agents_after}", {
        "session_id": session_id, "thread_id": owner.thread_id, "source_id": WORKSPACE_AGENTS_SOURCE_ID,
        "backend_pids": [handle.process.pid for handle in case.backends],
        "previous_revision": old_revision, "current_revision": current.latest_revision,
        "visible_revision": current.latest_visible_committed_revision,
        "first_assembly_id": first_assembly.assembly_id, "second_assembly_id": second_assembly.assembly_id,
        "first_assembly_hash": hashlib.sha256(first_bytes).hexdigest(),
        "first_root_hash": hashlib.sha256(root_bytes).hexdigest(),
        "source_receipts": [{"previous_revision": revision.previous_revision, "revision": revision.revision}
                            for revision in revisions],
        "source_frames": [{"role": frame.role, "content": frame.content} for frame, _block in new_members],
        "second_wire": second_requests[0], "model_owner": model_owner,
    })


