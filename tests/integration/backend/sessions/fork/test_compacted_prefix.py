"""验证空完成、真实压缩及公开 Fork 的历史选择、续聊与引用释放。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_prefixed_id
from app.core.session_thread_context import session_thread_owner_scope
from app.core.text_diff import apply_source_unified_diff
from app.domain.itemized.compaction import ApplyCompactionCandidateIntent
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.business.resource_derivations.agents import WORKSPACE_AGENTS_SOURCE_ID
from app.services.business.runtime_reminder import submit_runtime_reminder
from app.services.infrastructure.rollout_context.activation.body import (
    MissingActivationBody,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    resource_body_detail_id,
)
from tests.integration.backend.sessions.fork.test_task_context import (
    _send_thread,
)
from tests.integration.backend.sessions.fork.test_task_context import (
    deadlines as deadlines,  # noqa: PLC0414 - 保留正式60秒fork监督器
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _job,
    _send,
    _wire_text,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    completed_empty_seed_source as completed_empty_seed_source,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 复用真实服务及model_stream
)
from tests.support.api_helpers import create_session
from tests.support.fork_deadline import ForkDeadlineRegistry


def _retire_request(case: RuntimeSourceCase, session: str, thread: str, call: str) -> None:
    saver = case.container.checkpointer
    saver.retire_settled_request_replays(session, thread, now=datetime.now(UTC))
    saver.retire_settled_resource_activations(session, thread)
    saver.gc_context_plan_details(session, thread, expired_before=datetime.max.replace(tzinfo=UTC))
    (assembly,), = case.sql(session, thread, "SELECT assembly_id FROM model_calls WHERE model_call_id=?", (call,))
    with pytest.raises(KeyError, match="context-request-expired"):
        saver.get_context_assembly(session, thread, assembly_id=assembly)


async def _fork_retired_point(case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, session: str, point, key: str, *, shared: bool, new_session: bool = False):
    body = {
        "idempotency_key": key, "mode": "view_prefix_fork", "source_uri": point["source_uri"],
        "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
        "anchor_item_id": point["anchor_item_id"], "target_container_uri": point["child_container_uri"],
    }
    if new_session:
        body.update(creation_kind="new_session_main", target_container_uri=point["main_container_uri"])
    if not shared:
        body["relationship"] = "detached"
    deadline = deadlines.for_operation(target=body["target_container_uri"], operation_key=key)
    response = await deadline.wait(case.client.post(
        f"/api/v1/sessions/{session}/fork-context", json=body,
    ), "从原请求已退役的切点发布分支")
    deadline.complete()
    assert response.status_code == 200, response.text
    result = response.json()["data"]
    assert result["anchor_item_id"] == point["anchor_item_id"]
    assert bool(case.container.checkpointer._storage.storage.fork_history_segments(result["session"]["session_id"], result["thread_id"])) == shared
    return result


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_retired_completed_empty_root_continues_without_later_output(
    source_case: RuntimeSourceCase, completed_empty_seed_source, deadlines: ForkDeadlineRegistry,
) -> None:
    """空完成沿既有 Saver 装具提交，后续输入、退役、两种分支与续聊走产品入口。"""
    case = source_case
    session, thread = completed_empty_seed_source
    (turn, root, original_call), = case.sql(session, thread,
        "SELECT turn.turn_id,turn.root_input_item_id,assembly.model_call_id FROM turn_records turn "
        "JOIN context_assemblies assembly USING(turn_id) WHERE turn.status='completed_empty'")
    point = (await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
        "thread_id": thread, "mode": "last_completed_turn_fork",
    })).raise_for_status().json()["data"]
    assert point["anchor_item_id"] == root
    await case.plan(session, [{"content": "empty-outside-answer"}], thread_id=thread)
    sent = await _send_thread(case, session, thread, "empty-outside-question")
    await _job(case, sent["job_id"])
    _retire_request(case, session, thread, original_call)
    shared = await _fork_retired_point(case, deadlines, session, point, "empty-root-shared", shared=True)
    # 冷共享分支尚无本地执行，按继承的任务根再次取点，空完成仍须有原来的结算证据。
    inherited = (await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
        "thread_id": shared["thread_id"], "item_id": root, "quick": True,
    })).raise_for_status().json()["data"]
    assert inherited["anchor_item_id"] == root
    results = {"empty-root-shared": shared}
    for key, source in (("empty-root-detached", point), ("empty-root-refork", inherited)):
        results[key] = await _fork_retired_point(case, deadlines, session, source, key, shared=False)
    for key, result in results.items():
        child = result["thread_id"]
        history = await case.client.post(f"/api/v1/sessions/{session}/threads/{child}/history", json={"turn_ids": [turn]})
        item, = history.raise_for_status().json()["data"]["items"]
        assert item["turn_id"] == turn and item["status"] == "completed" and not item["final_response"]
        assert item["last_model_request"]["model_call_id"] == original_call
        call, = await case.plan(session, [{"content": "empty-continued-answer"}], thread_id=child)
        sent = await _send_thread(case, session, child, "empty-continued-question")
        await _job(case, sent["job_id"])
        messages = case.request(call)["messages"]
        assert not any(message["role"] == "assistant" for message in messages)
        wire = _wire_text(messages)
        assert wire.count("H5 合法无输出冻结任务") == 1 and "empty-continued-question" in wire
        assert "empty-outside-" not in wire
        case.write_actual(key, {"fork": result, "history": item, "call": call})


@pytest.mark.parametrize("source_case", [{
    "managed_gateway": True, "terminal": True, "browser": True, "request_log_records": 2,
}], indirect=True)
async def test_compacted_prefix_keeps_effective_and_display_orders(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "真实摘要前缀")
    # 默认保留六条近期消息及稳定前缀；六轮确保中段含完整长回答，摘要确实缩短正文。
    history_count = 6
    history = [{"content": f"compact-prefix-answer-{index}:" + "已经完成的详细工作记录。" * 120}
               for index in range(history_count)]
    warm_calls = await case.plan(session, history, usage={"prompt_tokens": 89999, "completion_tokens": 1, "total_tokens": 90000})
    saver = case.container.checkpointer
    reminder_text = "compact-prefix-retained-reminder"
    unapplied_text = "compact-prefix-unapplied-at-cut"
    late_text = "compact-prefix-after-cut"

    def publish(job_id: str, text: str) -> str:
        admission = saver.execution_admission_for_job(session, thread_id=thread, job_id=job_id)
        submit_runtime_reminder(checkpointer=saver, session_id=session, thread_id=thread,
            reminder=text, response_metadata={"source": "job_timeout"}, checkpoint_source="job_timeout",
            event_identity=text, execution_id=admission.execution_id)
        return f"item-checkpoint:job_timeout:{text}"

    agents_path = case.workspace / "AGENTS.md"
    versions = [f"# AGENTS\n\ncompact-prefix-rule-{version}\n" for version in "ABCD"]
    for index in range(history_count):
        if index in (0, 1, history_count - 1):
            agents_path.write_text(versions[min(index, 2)], encoding="utf-8")
        accepted = await _send(case, session, f"compact-prefix-question-{index}")
        thread = (await _job(case, accepted["job_id"]))["thread_id"]
        if index == 1:
            point_b = await _final_point(case, session, thread, accepted["message_id"])
            log = f"/api/v1/sessions/{session}/threads/{thread}/llm-request-logs/by-model-call"
            assert (await case.client.get(f"{log}/{warm_calls[1]}")).status_code == 200
        if index == history_count - 2:
            reminder_id = publish(accepted["job_id"], reminder_text)
    assert case.sql(session, thread, "SELECT item_id FROM item_catalog WHERE semantic_kind='compaction_summary'") == []
    updates = (warm_calls[0], warm_calls[1], warm_calls[-1])
    assert [_agents_blocks(case.request(call))[-1].representation for call in updates] == [
        "full", "unified_diff", "unified_diff",
    ]
    for index in (1, 2):
        delta = _agents_blocks(case.request(updates[index]))[-1]
        assert apply_source_unified_diff(versions[index - 1], delta.body) == versions[index]
    warm_wire = _wire_text(case.request(warm_calls[-1])["messages"])
    tail_question = f"compact-prefix-question-{history_count - 1}"
    previous_answer = f"compact-prefix-answer-{history_count - 2}"
    assert warm_wire.count(reminder_text) == 1
    assert warm_wire.index(previous_answer) < warm_wire.index(reminder_text) < warm_wire.index(tail_question)
    warm_assembly, = case.sql(session, thread, "SELECT assembly_id FROM model_calls WHERE model_call_id=?", (warm_calls[-1],))[0]
    warm_snapshot = saver.get_context_assembly(session, thread, assembly_id=warm_assembly)
    summary_text = "compact-prefix-summary: 已完成中段工作，继续处理保留的近期记录。"
    summary_call, final_call = await case.plan(session, [
        {"content": summary_text}, {"content": "compact-prefix-final-answer"},
    ])
    compact = await case.client.post(f"/api/v1/sessions/{session}/compact")
    assert compact.status_code == 200 and compact.json()["data"]["status"] == "scheduled", compact.text

    # 等后台生成的候选可用，再验证下一次真实请求采用摘要。
    async with asyncio.timeout(45):
        while not case.sql(session, thread, "SELECT 1 FROM context_compaction_candidates WHERE result_detail_ref IS NOT NULL"):
            await asyncio.sleep(0.05)
    candidate_query = "SELECT manifest_json,result_detail_ref FROM context_compaction_candidates WHERE result_detail_ref IS NOT NULL"
    candidate, = case.sql(session, thread, candidate_query)
    assert reminder_id not in {ref["ref_id"] for ref in json.loads(candidate[0])["refs"]}
    case.write_actual("covered-source-cut", json.loads(candidate[0]))
    phase = "model.response_ready"
    case.control.arm(final_call, phase)
    try:
        accepted = await _send(case, session, "compact-prefix-current-question")
        await asyncio.to_thread(case.control.acknowledged, final_call, phase, 20)
        unapplied_id = publish(accepted["job_id"], unapplied_text)
    finally:
        case.control.release(final_call, phase)
    await _job(case, accepted["job_id"])
    summaries = case.sql(session, thread, "SELECT item_id FROM item_catalog WHERE semantic_kind='compaction_summary'")
    assert len(summaries) == 1
    summary_id, = summaries[0]
    candidate_wire = _wire_text(case.request(summary_call)["messages"])
    final_wire = _wire_text(case.request(final_call)["messages"])
    assert summary_text not in candidate_wire and final_wire.count(summary_text) == 1
    assert "compact-prefix-current-question" in final_wire
    assert final_wire.count(reminder_text) == 1
    assert final_wire.index(reminder_text) < final_wire.index(tail_question)
    case.write_actual("adopt-source-cut", case.request(final_call))
    baseline, retained = _agents_blocks(case.request(final_call))
    assert (baseline.representation, baseline.body) == ("full", versions[1])
    assert retained == _agents_blocks(case.request(warm_calls[-1]))[-1]
    assert final_wire.index(tail_question) < final_wire.index("compact-prefix-rule-C") < final_wire.index("compact-prefix-answer-5")
    assert unapplied_text not in final_wire
    assert case.sql(session, thread, candidate_query) == [candidate]
    assert saver.get_context_assembly(session, thread, assembly_id=warm_assembly) == warm_snapshot
    late_id = publish(accepted["job_id"], late_text)
    agents_path.write_text(versions[3], encoding="utf-8")
    outside_call, = await case.plan(session, [{"content": "compact-prefix-outside-answer"}])
    outside = await _send(case, session, "compact-prefix-outside-question")
    await _job(case, outside["job_id"])
    outside_wire = _wire_text(case.request(outside_call)["messages"])
    baseline_again, retained_again, change = _agents_blocks(case.request(outside_call))
    assert (baseline_again, retained_again) == (baseline, retained)
    assert apply_source_unified_diff(versions[2], change.body) == versions[3]
    assert outside_wire.count(unapplied_text) == outside_wire.count(late_text) == 1
    source_items = case.container.checkpointer._storage.storage.read_items(session, thread)
    summary, = (item for item in source_items if item.item_id == summary_id)
    assert summary_text in summary.summary_text == summary.payload["summary"]
    markers = {item.item_id: marker for item in source_items for marker in (
        *(f"compact-prefix-{kind}-{index}" for index in range(history_count) for kind in ("question", "answer")),
        "compact-prefix-current-question", "compact-prefix-final-answer",
    ) if marker in _wire_text(item.payload)}
    markers[summary_id] = summary_text
    # 标记只校验样本覆盖；前缀成员资格和顺序由 view 决定，不能按正文猜身份。
    assert len(set(markers.values())) == 2 * history_count + 3
    assert (await case.client.get(f"{log}/{warm_calls[1]}")).status_code == 404
    assert (await case.client.get(f"{log}/{outside_call}")).status_code == 200
    point = await _final_point(case, session, thread, accepted["message_id"], quick=False)
    final_id = point["anchor_item_id"]
    members = case.sql(session, thread,
        "SELECT member.item_id,member.logical_item_ordinal,member.context_ordinal,item.item_sequence "
        "FROM context_view_items member JOIN item_catalog item USING(item_id) "
        "WHERE member.view_id=? AND member.visible=1 AND member.context_selected=1 ORDER BY member.context_ordinal",
        (point["source_view_id"],))
    summary_member, = [row for row in members if row[0] == summary_id]
    # 摘要后仍有物理上更早的尾部正文，按append顺序截断会得到不同结果。
    assert any(row[2] > summary_member[2] and row[3] < summary_member[3] for row in members)
    assert [row[0] for row in members] != [row[0] for row in sorted(members, key=lambda row: row[3])]
    evidence = []
    for anchor_id, explicit_view in ((summary_id, False), (final_id, True)):
        for anchor_mode in ("inclusive", "before"):
            key = f"compacted-prefix-{anchor_id}-{anchor_mode}"
            body = {
                "idempotency_key": key, "mode": "view_prefix_fork", "source_uri": point["source_uri"],
                # 下面直接核对物化副本的恢复及展示顺序。
                "relationship": "detached",
                "target_container_uri": point["child_container_uri"],
                "anchor_item_id": anchor_id, "anchor_mode": anchor_mode,
            }
            if explicit_view:
                body["source_view_id"] = point["source_view_id"]
                body["source_view_revision"] = point["source_view_revision"]
            deadline = deadlines.for_operation(target=point["child_container_uri"], operation_key=key)
            response = await deadline.wait(case.client.post(
                f"/api/v1/sessions/{session}/fork-context", json=body,
            ), "发布真实摘要前缀")
            assert response.status_code == 200, response.text
            deadline.complete()
            result = response.json()["data"]
            anchor, = [row for row in members if row[0] == anchor_id]
            selected = [row for row in members if row[0] not in {unapplied_id, late_id}
                        and (row[2] < anchor[2] or (row[2] == anchor[2] and anchor_mode == "inclusive"))]
            target = result["thread_id"]
            selected_query = (
                "SELECT member.item_id,member.logical_item_ordinal,member.context_ordinal FROM checkpoint_namespace_state namespace "
                "JOIN branches branch ON branch.branch_id=namespace.active_branch_id "
                "JOIN context_view_items member ON member.view_id=branch.head_view_id "
                "WHERE namespace.checkpoint_ns='' AND member.visible=1 AND member.context_selected=1 "
            )
            context_ids = case.sql(session, target, selected_query + "ORDER BY member.context_ordinal")
            display_ids = case.sql(session, target, selected_query + "ORDER BY member.logical_item_ordinal")
            assert [row[0] for row in context_ids] == [row[0] for row in selected]
            assert [row[0] for row in display_ids] == [row[0] for row in sorted(selected, key=lambda row: row[1])]
            assert case.call_count(session, target) == 0
            call, = await case.plan(session, [{"content": "compacted-child-answer"}], thread_id=target)
            sent = await _send_thread(case, session, target, "compacted-child-question")
            await _job(case, sent["job_id"])
            wire = _wire_text(case.request(call)["messages"])
            selected_ids = {row[0] for row in selected}
            assert wire.count(summary_text) == int(summary_id in selected_ids)
            if summary_id in selected_ids:
                copied = saver.read_canonical_items(session, target, item_ids=[summary_id])
                assert {item.item_id for item in copied} == {summary_id}
                assert next(item for item in copied if item.item_id == summary_id).summary_text == summary.summary_text
            for marker in set(markers.values()):
                included = any(item_id in selected_ids for item_id, value in markers.items() if value == marker)
                assert (marker in wire) == included, (anchor_id, anchor_mode, marker)
            positions = [wire.index(markers[row[0]]) for row in selected if row[0] in markers]
            assert positions == sorted(positions)
            assert (reminder_id in selected_ids) == (anchor_id == final_id)
            assert {unapplied_id, late_id}.isdisjoint(selected_ids)
            assert wire.count(reminder_text) == int(anchor_id == final_id)
            if anchor_id == final_id:
                assert wire.index(reminder_text) < wire.index(tail_question)
            assert unapplied_text not in wire and late_text not in wire
            assert "compacted-child-question" in wire
            evidence.append({"result": result, "selected": selected, "context": context_ids, "display": display_ids, "call": call})
    case.write_actual("compacted-prefix", {"source_point": point, "source_members": members, "forks": evidence})


    # 即使原请求、日志及无引用的详情都已退役，仍须准确还原截至 B 的应用。
    _retire_request(case, session, thread, warm_calls[1])

    def applied_positions(owner, model_call):
        return case.sql(session, owner,
            "SELECT s.ref_id,s.source_cut_item_id FROM model_calls m "
            "JOIN context_assembly_explicit_selections s USING(assembly_id) "
            "JOIN context_assembly_contributions c USING(assembly_id,contribution_id) "
            "WHERE m.model_call_id=? AND c.source_kind='workspace_agents' AND s.included=1 ORDER BY s.plan_ordinal",
            (model_call,))

    positions = applied_positions(thread, warm_calls[1])
    assert len(positions) == 2 and positions[0][1] != positions[1][1]

    async def continue_from(point, key, *, shared, changed):
        agents_path.write_text(versions[3 if changed else 1], encoding="utf-8")
        result = await _fork_retired_point(case, deadlines, session, point, key, shared=shared)
        target = result["thread_id"]
        call, = await case.plan(session, [{"content": f"{key}-answer"}], thread_id=target)
        sent = await _send_thread(case, session, target, f"{key}-question")
        await _job(case, sent["job_id"])
        request = case.request(call)
        case.write_actual(key, {"fork": result, "request": request})
        wire = _wire_text(request["messages"])
        assert "compact-prefix-answer-1" in wire and "compact-prefix-question-2" not in wire
        assert "compact-prefix-rule-C" not in wire and summary_text not in wire
        blocks = _agents_blocks(request)
        if changed:
            assert blocks[-1].representation == "unified_diff"
            assert apply_source_unified_diff(versions[1], blocks[-1].body) == versions[3]
            blocks = blocks[:-1]
        assert blocks == _agents_blocks(case.request(warm_calls[1]))
        assert wire.index("compact-prefix-question-1") < wire.index("compact-prefix-rule-B") < wire.index("compact-prefix-answer-1")
        assert applied_positions(target, call)[:2] == positions
        return target, sent["message_id"]

    child, ingress = await continue_from(point_b, "pre-compaction-shared-b", shared=True, changed=False)
    detached, _ = await continue_from(point_b, "pre-compaction-detached-d", shared=False, changed=True)
    child_point = await _final_point(case, session, child, ingress)
    successor, _ = await continue_from(child_point, "successor-of-shared-b", shared=True, changed=True)
    resolver = case.container.session_service.path_resolver
    paths = resolver.resolve_thread_nodes(session, [child, successor, detached])
    main_refs = resolver.retained_shared_fork_segments(session, thread)
    child_refs = resolver.retained_shared_fork_segments(session, child)
    assert [segment.view_id for segment in main_refs] == [point_b["source_view_id"]]
    assert [segment.view_id for segment in child_refs] == [child_point["source_view_id"]]

    # 真实删除先隐藏共享后代，收尾期间来源仍须保留两级引用。
    route = f"/api/v1/sessions/{session}/threads/{child}"
    headers = {"X-Backyard-Navigation-Actor": "user:fork-test"}
    selection = (await case.client.get(route + "/selection")).raise_for_status().json()["data"]
    request = {
        "operation_id": create_prefixed_id("op"),
        "expected_session_node_revision": selection["session_node_revision"],
        "expected_thread_catalog_revision": selection["thread_catalog_revision"],
    }
    preview = (await case.client.put(route + "/deletion", headers=headers, json=request)).raise_for_status().json()["data"]
    assert preview["state"] == "confirmation_required"
    assert [(row["thread_id"], row["parent_thread_id"]) for row in preview["impact_tree"]] == [
        (child, None), (successor, child),
    ]
    cleanup = case.container.thread_deletion._cleanup
    draining, release = asyncio.Event(), asyncio.Event()

    async def hold_successor(session_id, thread_id):
        if thread_id == successor:
            draining.set()
            await release.wait()
        await cleanup(session_id, thread_id)

    monkeypatch.setattr(case.container.thread_deletion, "_cleanup", hold_successor)
    confirmation = {**request, "operation_id": create_prefixed_id("op"), "preview_operation_id": preview["operation_id"]}
    try:
        response = await case.client.put(route + "/deletion", headers=headers, json=confirmation)
        assert response.raise_for_status().json()["data"]["state"] == "deleting", response.text
        await asyncio.wait_for(draining.wait(), timeout=10)
        saver.gc_context_plan_details(session, thread, expired_before=datetime.max.replace(tzinfo=UTC))
        assert resolver.retained_shared_fork_segments(session, thread) == main_refs
        assert resolver.retained_shared_fork_segments(session, child) == child_refs
    finally:
        release.set()
    async with asyncio.timeout(15):
        while True:
            status = await case.client.get(route + "/deletion", headers=headers, params={"operation_id": confirmation["operation_id"]})
            receipt = status.raise_for_status().json()["data"]
            if receipt["state"] != "deleting" or receipt["error_code"]:
                break
            await asyncio.sleep(0.05)
    assert receipt["state"] == "completed", receipt
    assert not paths[child].exists() and not paths[successor].exists() and paths[detached].is_dir()
    assert resolver.retained_shared_fork_segments(session, thread) == ()
    assert resolver.retained_shared_fork_segments(session, child) == ()
    saver.gc_context_plan_details(session, thread, expired_before=datetime.max.replace(tzinfo=UTC))
    call, = await case.plan(session, [{"content": "detached-survivor-answer"}], thread_id=detached)
    sent = await _send_thread(case, session, detached, "detached-survivor-question")
    await _job(case, sent["job_id"])
    survivor = case.request(call)
    wire = _wire_text(survivor["messages"])
    assert "compact-prefix-answer-1" in wire and "pre-compaction-detached-d-answer" in wire
    assert "compact-prefix-rule-C" not in wire and summary_text not in wire
    baseline, original, change = _agents_blocks(survivor)
    assert [baseline, original] == _agents_blocks(case.request(warm_calls[1]))
    assert apply_source_unified_diff(versions[1], change.body) == versions[3]
    assert applied_positions(detached, call)[:2] == positions
    case.write_actual("shared-prefix-release", {"preview": preview, "receipt": receipt, "survivor": survivor})

    # 引用分支本身不物化。独立副本必须带齐摘要输出，离开原 Session 仍能再次复制。
    storage = saver._storage.storage
    shared = await _fork_retired_point(case, deadlines, session, point, "compacted-shared", shared=True)
    shared_root = storage.root(session, thread_id=shared["thread_id"])
    assert not shared_root.exists()

    async def copy_at_final(owner, source, key):
        response = await case.client.get(f"/api/v1/sessions/{owner}/fork-source-point", params={
            "thread_id": source, "item_id": final_id, "quick": True,
        })
        assert response.status_code == 200, response.text
        return await _fork_retired_point(
            case, deadlines, owner, response.json()["data"], key, shared=False, new_session=True,
        )

    independent = await copy_at_final(session, shared["thread_id"], "compacted-independent")
    assert not shared_root.exists()
    destination = independent["session"]["session_id"]
    assert destination != session
    original_root = storage.root

    def isolated_root(session_id, *args, **kwargs):
        assert session_id != session, "独立摘要仍回读原 Session"
        return original_root(session_id, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "root", isolated_root)
        nested = await copy_at_final(destination, independent["thread_id"], "compacted-independent-again")
        assert nested["session"]["session_id"] not in {session, destination}
        for copy in (independent, nested):
            owner, target = copy["session"]["session_id"], copy["thread_id"]
            items = storage.read_items(owner, target, item_ids=[summary_id])
            assert len(items) == 1
            assert next(item for item in items if item.item_id == summary_id).summary_text == summary.summary_text


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_retired_late_agents_activation_stays_after_original_input(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry,
) -> None:
    case = source_case
    path = case.workspace / "AGENTS.md"
    session = await create_session(case.client, "首轮没有项目指令")
    calls = await case.plan(session, [{"content": f"晚到指令回答{i}"} for i in range(4)])
    for i, content in enumerate(("", "晚到指令甲", "晚到指令乙", "不应带入的指令")):
        path.write_text(content, encoding="utf-8")
        sent = await _send(case, session, f"晚到指令问题{i}")
        thread = (await _job(case, sent["job_id"]))["thread_id"]
        if i == 2:
            point = await _final_point(case, session, thread, sent["message_id"])
    original = _agents_blocks(case.request(calls[2]))
    assert len(original) == 2 and original[0].body == "晚到指令甲"
    assert apply_source_unified_diff(original[0].body, original[1].body) == "晚到指令乙"
    _retire_request(case, session, thread, calls[2])
    path.write_text("当前指令丁", encoding="utf-8")
    child = (await _fork_retired_point(case, deadlines, session, point, "late-agents", shared=True))["thread_id"]
    call, = await case.plan(session, [{"content": "续聊回答"}], thread_id=child)
    sent = await _send_thread(case, session, child, "续聊问题")
    await _job(case, sent["job_id"])
    actual = case.request(call)
    blocks = _agents_blocks(actual)
    assert blocks[:-1] == original
    assert apply_source_unified_diff("晚到指令乙", blocks[-1].body) == "当前指令丁"
    wire = _wire_text(actual["messages"])
    assert "不应带入的指令" not in wire
    assert wire.index("晚到指令问题1") < wire.index("晚到指令甲") < wire.index("晚到指令回答1")
    assert wire.index("晚到指令问题2") < wire.index("晚到指令乙") < wire.index("晚到指令回答2")


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("current", ["回退规则D", "回退规则B", ""], ids=["changed", "unchanged", "removed"])
async def test_edit_turn_preserves_only_agents_changes_before_replay(source_case: RuntimeSourceCase, current: str) -> None:
    case = source_case
    session = await create_session(case.client, "从历史输入前恢复指令")
    path = case.workspace / "AGENTS.md"
    calls = await case.plan(session, [{"content": f"回退回答{i}"} for i in range(5)])
    for version in "ABC":
        _write_catalog(case.workspace, version)
        path.write_text(f"回退规则{version}", encoding="utf-8")
        sent = await _send(case, session, f"回退问题{version}")
        thread = (await _job(case, sent["job_id"]))["thread_id"]
    original = _agents_blocks(case.request(calls[1]))
    assert len(original) == 2 and original[0].body == "回退规则A"
    assert apply_source_unified_diff(original[0].body, original[1].body) == "回退规则B"
    _retire_request(case, session, thread, calls[1])
    _write_catalog(case.workspace, "D")
    path.write_text(current, encoding="utf-8")
    response = await case.client.post(
        f"/api/v1/sessions/{session}/messages/{sent['message_id']}/replay",
        json={"action": "edit_and_continue", "content": "编辑后问题", "acknowledge_context_only": True},
    )
    accepted = response.raise_for_status().json()["data"]
    await _job(case, accepted["job_id"])
    edited = case.request(calls[3])
    case.write_actual("edit-source-cut", edited)
    assert _catalog_history(edited) == "ABD"
    wire = _wire_text(edited["messages"])
    assert "回退规则C" not in wire and "回退问题C" not in wire
    assert "回退回答1" in wire and "编辑后问题" in wire
    blocks = _agents_blocks(edited)
    if current == "回退规则B":
        assert blocks == original
    else:
        assert blocks[:-1] == original
        if current:
            assert apply_source_unified_diff("回退规则B", blocks[-1].body) == current
        else:
            assert "已停止生效" in blocks[-1].body
    (turn_id,), = case.sql(session, thread, "SELECT turn_id FROM turn_acceptances WHERE accepted_ingress_id=?",
                           (accepted["message_id"],))
    response = await case.client.post(f"/api/v1/sessions/{session}/turns/{turn_id}/replay",
        json={"action": "regenerate", "acknowledge_context_only": True})
    await _job(case, response.raise_for_status().json()["data"]["job_id"])
    assert _agents_blocks(case.request(calls[4])) == blocks
    assert _catalog_history(case.request(calls[4])) == "ABD"


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("active", [True, False], ids=["changed", "inactive"])
async def test_compaction_checks_baseline_before_commit_and_preserves_tail(
    source_case: RuntimeSourceCase, active: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "摘要采用时的来源边界")
    rules = case.workspace / "AGENTS.md"
    calls = await case.plan(session, [{"content": f"记录{i}" + "已有工作记录。" * 160} for i in range(6)])
    for index in range(6):
        if index in (0, 1, 5):
            _write_catalog(case.workspace, "ABC"[min(index, 2)])
            rules.write_text(("规则A", "规则B", "规则C" if active else "")[min(index, 2)], encoding="utf-8")
        sent = await _send(case, session, f"历史问题{index}")
        thread = (await _job(case, sent["job_id"]))["thread_id"]
    tail = _agents_blocks(case.request(calls[-1]))[-1]
    _, final = await case.plan(session, [{"content": "已整理旧记录。"}, {"content": "下一轮回答"}])
    response = await case.client.post(f"/api/v1/sessions/{session}/compact")
    assert response.raise_for_status().json()["data"]["status"] == "scheduled"
    saver = case.container.checkpointer
    async with asyncio.timeout(45):
        while (ready := saver._storage.compactions.latest_ready(session, thread)) is None:
            await asyncio.sleep(0.05)

    def state():
        return tuple(case.sql(session, thread, query) for query in (
            "SELECT head_view_id,head_checkpoint_id FROM branches WHERE status='active'",
            "SELECT source_id,latest_visible_committed_revision,state_revision FROM context_source_control_states ORDER BY source_id",
            "SELECT applied_view_id,applied_summary_item_id FROM context_compaction_candidates",
            "SELECT transition_id,status FROM context_epoch_transitions",
        ))

    before = state()
    (view_id, checkpoint_id), = before[0]
    intent = ApplyCompactionCandidateIntent(ready.frozen, view_id)
    config = build_checkpoint_config(thread, checkpoint_id=checkpoint_id)
    admission = saver.execution_admission_for_job(session, thread_id=thread, job_id=sent["job_id"])
    with session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread), execution_admission_scope(
        admission, langgraph_thread_id=thread,
    ):
        if active:
            details = saver._storage.assemblies
            original = details.get_context_plan_detail
            blocked = resource_body_detail_id("", sha256_jcs({"content": "规则B"}))

            def missing_baseline(*args, detail_ref, **kwargs):
                if detail_ref.detail_id == blocked:
                    assert kwargs["connection"].in_transaction
                    raise KeyError(blocked)
                return original(*args, detail_ref=detail_ref, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(details, "get_context_plan_detail", missing_baseline)
                with pytest.raises(MissingActivationBody):
                    saver.adopt_candidate(config, intent)
            assert state() == before
        saver.adopt_candidate(config, intent)
    # 旧候选已合法提交，首次重建时才发布 D，不绕过生成任务的来源版本约束。
    if active:
        rules.write_text("规则D", encoding="utf-8")
    _write_catalog(case.workspace, "D")
    sent = await _send(case, session, "采用摘要后继续")
    await _job(case, sent["job_id"])
    request = case.request(final)
    case.write_actual("adopt-rebuild", request)
    assert _catalog_history(request) == "BCD"
    wire = _wire_text(request["messages"])
    assert wire.count("已整理旧记录。") == 1
    assert sum(message["role"] == "system" for message in request["messages"]) == 1
    blocks = _agents_blocks(request)
    if active:
        base, update, change = blocks
        assert base.body == "规则B" and update == tail
        assert apply_source_unified_diff("规则C", change.body) == "规则D"
        assert wire.index("历史问题5") < wire.index("规则C") < wire.index("记录5") < wire.index("规则D")
    else:
        assert blocks == [tail] and "已停止生效" in tail.body
        assert "规则B" not in wire and "规则A" not in wire


def _write_catalog(workspace: Path, version: str) -> None:
    skill = workspace / ".bkyd/skills/cut-probe/SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(f"---\nname: cut-probe\ndescription: 目录切点{version}\n---\n测试内容\n", encoding="utf-8")


def _catalog_history(request):
    versions = []
    for block in _agents_blocks(request, "instruction:skill-catalog"):
        if not versions:
            assert block.representation == "full"
            current = block.body
        else:
            assert block.representation == "unified_diff"
            current = apply_source_unified_diff(current, block.body)
        line, = [line for line in current.splitlines() if "目录切点" in line]
        versions.append(line.split("目录切点")[1][0])
    return "".join(versions)


def _agents_blocks(request, source_id=WORKSPACE_AGENTS_SOURCE_ID):
    return [block for message in request["messages"]
            if isinstance(message["content"], str) and message["content"].startswith("<context_sources")
            for block in parse_source_blocks(message["content"], expected_version=4)
            if block.source_identity == source_id]


async def _final_point(case: RuntimeSourceCase, session: str, thread: str, ingress: str, *, quick: bool = True):
    (anchor,), = case.sql(
        session, thread,
        "SELECT turn.final_item_id FROM turn_acceptances acceptance JOIN turn_records turn USING(turn_id) "
        "WHERE acceptance.accepted_ingress_id=?", (ingress,),
    )
    response = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
        "thread_id": thread, "item_id": anchor, "quick": quick,
    })
    assert response.status_code == 200, response.text
    point = response.json()["data"]
    assert point["anchor_item_id"] == anchor
    return point
