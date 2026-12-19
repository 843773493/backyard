"""真实 Runner 的搜索结果、旧目录回收和独立分支。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

from app.schemas.internal_v2.common import JobStatus
from app.schemas.internal_v2.message import MessageReplayRequest
from app.schemas.internal_v2.session import SessionForkRequest
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.testing.model_stream.assets import chat_completion_frames
from tests.integration.backend.sessions import test_thread_runtime_runner as runner

runner_case = runner.runner_case
runtime_case = runner.runtime_case
runner_gateway_context = runner.runner_gateway_context
runner_compaction_gateway_context = runner.runner_compaction_gateway_context
gateway_skill_publication = runner.gateway_skill_publication


def _reply(content: str, *, tool: str | None = None, arguments: dict[str, object] | None = None):
    delta = {"role": "assistant", "content": content} if tool is None else {
        "role": "assistant", "tool_calls": [{"index": 0, "id": "definition-" + tool, "type": "function",
        "function": {"name": tool, "arguments": json.dumps(arguments or {})}}],
    }
    frames = chat_completion_frames(
        response_id="definition-response", model="runtime-model", deltas=[delta],
        finish_reason="stop" if tool is None else "tool_calls",
    )
    chunks: list[dict[str, object]] = []
    for frame in frames:
        if frame.kind == "data":
            assert isinstance(frame.payload, dict)
            chunks.append(frame.payload)
    tokens = 90000 if tool == "compact_conversation" else 100
    chunks[-1]["usage"] = {"prompt_tokens": tokens - 1, "completion_tokens": 1, "total_tokens": tokens}
    return chunks


async def test_search_history_releases_old_catalog_and_can_fork_after_compaction(
    runtime_case, runner_compaction_gateway_context, gateway_skill_publication, fork_deadlines,
):
    case = runtime_case
    session, thread = await runner._session(case.runner)
    phase = "history"
    searched = False
    compressed = False
    target = "list_debug_configurations"

    def reply(payload):
        nonlocal searched, compressed
        if case.model_dispatches[-1].snapshot.selection_policy == "derived_request":
            return _reply("摘要：此前已发现调试工具并完成历史记录。")
        if phase == "discover" and not searched:
            searched = True
            return _reply("", tool="search_tools", arguments={"tool_ids": [target]})
        if phase == "compact" and not compressed:
            compressed = True
            return _reply("", tool="compact_conversation")
        return _reply("历史记录。" * 1000 if phase != "successor" else "恢复后继续。")

    case.response_chunks = reply
    for _ in range(2):
        await runner._complete_job(case, session, thread, timeout_seconds=25)
    phase = "discover"
    discovery_admission = await runner._complete_job(case, session, thread, timeout_seconds=35)
    assert not any(source.source_kind == "extension_tool_definition"
                   for source in case.model_dispatches[-1].snapshot.contributions)
    result, = [message for message in case.model_requests[-1]["messages"]
               if message.get("role") == "tool" and message.get("tool_call_id") == "definition-search_tools"]
    entry, = json.loads(result["content"])["results"]
    assert entry["tool_id"] == target and entry["schema_state"] == "inline_complete"
    old_activation = entry["provenance"]["activation_snapshot_id"]
    phase = "history"
    for _ in range(2):
        await runner._complete_job(case, session, thread, timeout_seconds=25)
    phase = "compact"
    await runner._complete_job(case, session, thread, timeout_seconds=40)
    # 压缩工具的回执表示已受理，后台写完摘要后由下一请求采用。
    storage = case.runner.saver._storage.storage
    async with asyncio.timeout(30):
        while True:
            with storage.read_connection(session, thread) as connection:
                candidate = connection.execute(
                    "SELECT result_detail_ref,discarded_reason FROM context_compaction_candidates "
                    "WHERE apply_on_next_request=1",
                ).fetchone()
            if candidate is not None:
                assert candidate[1] is None, candidate
                if candidate[0] is not None:
                    break
            await asyncio.sleep(0.05)
    phase = "successor"
    await runner._complete_job(case, session, thread, timeout_seconds=25)
    snapshot = case.model_dispatches[-1].snapshot
    assert snapshot.seal_binding.prefix.state.epoch.reason.value == "compaction"
    assert not any(source.source_kind == "extension_tool_definition" for source in snapshot.contributions)
    assert not any(message.get("role") == "tool" and message.get("tool_call_id") == "definition-search_tools"
                   for message in case.model_requests[-1]["messages"])
    with storage.read_connection(session, thread) as connection:
        definition_counts = connection.execute(
            "SELECT count(*),count(DISTINCT binding.detail_ref),count(DISTINCT detail.source_revision) "
            "FROM resource_activation_bindings binding JOIN context_plan_details detail USING(detail_ref) "
            "WHERE binding.facet='definition'",
        ).fetchone()
        assert definition_counts[0] > definition_counts[1] == definition_counts[2] > 0
    with RolloutCheckpointSaver(case.runner.workspace / ".boxteam/sessions") as cold:
        assert cold.get_context_assembly(session, thread, assembly_id=snapshot.assembly_id).to_dict() == snapshot.to_dict()
        now = datetime.now(UTC)
        cold.retire_settled_request_replays(session, thread, now=now)
        cold.retire_settled_resource_activations(session, thread)
        cold.gc_context_plan_details(session, thread, expired_before=now, checkpoint_ns=None)
        cold.load_sealed_resource_activation(
            session, thread_id=thread, assembly_id=snapshot.assembly_id,
            plan_hash=snapshot.plan_hash, request_hash=snapshot.request_hash,
        )
        with cold._storage.storage.read_connection(session, thread) as connection:
            assert connection.execute(
                "SELECT 1 FROM resource_activation_assembly_bindings WHERE activation_snapshot_id=?",
                (old_activation,),
            ).fetchone() is None
            assert connection.execute(
                "SELECT payload_retired FROM resource_activation_snapshots WHERE activation_snapshot_id=?",
                (old_activation,),
            ).fetchone() == (1,)
            assert connection.execute(
                "SELECT 1 FROM context_plan_details WHERE assembly_id=? AND payload IS NOT NULL",
                (old_activation,),
            ).fetchone() is None
            assert connection.execute(
                "SELECT 1 FROM resource_activation_bindings WHERE activation_snapshot_id=?", (old_activation,),
            ).fetchone() is None
            assert connection.execute(
                "SELECT count(DISTINCT binding.detail_ref) FROM resource_activation_bindings binding "
                "JOIN context_plan_details detail USING(detail_ref) "
                "WHERE binding.facet='definition' AND detail.payload IS NOT NULL",
            ).fetchone() == (definition_counts[1],)
            search_result, search_model_call = connection.execute(
                "SELECT item.item_id,json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
                "FROM tool_calls call "
                "JOIN messages result ON result.message_sequence=call.result_message_sequence "
                "JOIN item_catalog item USING(jsonl_offset,jsonl_length) "
                "WHERE call.tool_name='search_tools' AND call.tool_call_id=?",
                ("definition-search_tools",),
            ).fetchone()
    # 源历史可能尚未经过本次维护。即使旧关联还在，Fork 也只复制工具结果。
    with storage.write_connection(session, thread) as connection:
        assert connection.execute(
            "UPDATE context_assemblies SET activation_snapshot_id=? WHERE model_call_id=?",
            (old_activation, search_model_call),
        ).rowcount == 1
        storage._commit_connection(connection)
    forks = case.runner.container.session_context_fork_service
    assert discovery_admission.turn_id is not None
    point = await forks.source_point(
        session_id=session, thread_id=thread, item_id=search_result, quick=True,
    )
    request = SessionForkRequest(
        idempotency_key="discovered-definition-fork", source_uri=point.source_uri,
        source_view_id=point.source_view_id, source_view_revision=point.source_view_revision,
        anchor_item_id=point.anchor_item_id, creation_kind="new_session_main",
        target_container_uri=point.main_container_uri,
    )
    deadline = fork_deadlines.for_operation(
        target=f"{case.runner.container.workspace_service.workspace_id}/{request.target_container_uri}",
        operation_key=request.idempotency_key,
    )
    forked = await deadline.wait(forks.fork(request), "SessionContextForkService.fork")
    fork_deadlines.complete(deadline)
    target_session = forked.session.session_id
    assert target_session != session
    with storage.read_connection(target_session, forked.thread_id) as connection:
        assert connection.execute(
            "SELECT result_message_sequence FROM tool_calls WHERE tool_name='search_tools'",
        ).fetchone()[0] is not None
        assert connection.execute(
            "SELECT 1 FROM resource_activation_snapshots WHERE activation_snapshot_id=?",
            (old_activation,),
        ).fetchone() is None
    await runner._complete_job(case, target_session, forked.thread_id, timeout_seconds=35)
    assert not any(source.source_kind == "extension_tool_definition"
                   for source in case.model_dispatches[-1].snapshot.contributions)
    assert case.model_dispatches[-1].snapshot.thread_id == forked.thread_id
    # 从正式编辑入口回退到发现之前，后来的搜索结果应从活动历史消失。
    replayed = await case.runner.container.session_turn_replay_service.replay_turn(
        session, discovery_admission.turn_id,
        MessageReplayRequest(
            action="edit_and_continue", content="从此处重新继续。", acknowledge_context_only=True,
        ),
    )

    async def wait_replay():
        while True:
            job = await case.runner.container.job_service.get(replayed.job_id)
            if job.status in {JobStatus.completed, JobStatus.failed, JobStatus.cancelled}:
                assert job.status == JobStatus.completed, job.error_message
                return
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_replay(), 35)
    rewound = case.model_dispatches[-1].snapshot
    assert rewound.thread_id == thread
    assert rewound.seal_binding.prefix.state.epoch.reason.value == "rewind"
    assert not any(message.get("role") == "tool" and message.get("tool_call_id") == "definition-search_tools"
                   for message in case.model_requests[-1]["messages"])
