"""真实 HTTP 与后端硬重启验证前缀冻结及原创建 owner 恢复。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import traceback
from collections.abc import Iterator
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.core.path_utils import get_session_path_resolver
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.text_diff import apply_source_unified_diff
from app.protocol.gateway_http import GATEWAY_ID_HEADER
from app.services.business.session_context_fork_service import SessionContextForkService
from app.services.infrastructure.rollout_context.assembly.content_store import (
    read_snapshot_manifest,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.fork.source_capture import (
    capture_directory,
    read_captured_snapshot,
)
from tests.integration.backend.sessions.fork.test_compacted_prefix import (
    _agents_blocks,
    _catalog_history,
    _write_catalog,
)
from tests.integration.backend.sessions.fork.test_prefix_integrity import (
    _fork_exact_tool,
    _wire_tool_exchange,
)
from tests.integration.backend.sessions.fork.test_task_context import _send_thread
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RestartRuntimeSourceCase,
    _job,
    _send,
    _tool_reply,
    _wire_text,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    restart_source_case as restart_source_case,  # noqa: PLC0414 - 复用真实进程及model_stream
)
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.communication.federation import CommunicationNode
from tests.support.fork_deadline import ForkDeadlineRegistry


@pytest.fixture
def fork_deadlines(restart_source_case: RestartRuntimeSourceCase) -> Iterator[ForkDeadlineRegistry]:
    registry = ForkDeadlineRegistry(restart_source_case.artifacts_dir)
    try:
        yield registry
    finally:
        registry.close()


def _read(database: Path, query: str, params: tuple = ()) -> list[tuple]:
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        return connection.execute(query, params).fetchall()


def _sql(case: RestartRuntimeSourceCase | CommunicationNode, session: str, thread: str, query: str, params: tuple = ()) -> list[tuple]:
    resolver = get_session_path_resolver(case.workspace / ".bkyd/sessions")
    return _read(resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite", query, params)


def _record(case: RestartRuntimeSourceCase, session: str, key: str, child: bool) -> dict[str, object]:
    resolver = get_session_path_resolver(case.workspace / ".bkyd/sessions")
    if not child:
        return asdict(resolver.catalog_store.get_creation_record(key))
    database = resolver.resolve_session_node(session) / CONTROL_DATABASE_NAME
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return dict(connection.execute(
            "SELECT * FROM thread_creation_records WHERE thread_creation_idempotency_key=?", (key,),
        ).fetchone())


@pytest.mark.parametrize("child,phase,anchor_mode", [
    (True, "copy.source.before_captured_cas", "inclusive"),
    (False, "fork.target_committed", "inclusive"),
    (False, "copy.target.published", "before"),
])
async def test_public_prefix_hard_restart_reuses_capture_after_source_advances(
    restart_source_case: RestartRuntimeSourceCase, fork_deadlines: ForkDeadlineRegistry,
    child: bool, phase: str, anchor_mode: str,
) -> None:
    case = restart_source_case
    aborts_on_restart = phase == "fork.target_committed"
    session = await create_session(case.client, "公开前缀硬重启")
    await case.plan(session, [{"content": "restart-prefix-frozen-answer"}, {"content": "restart-prefix-later-answer"}])
    accepted = await _send(case, session, "restart-prefix-frozen-question")
    thread = (await _job(case, accepted["job_id"]))["thread_id"]
    item_id, = _sql(case, session, thread,
        "SELECT member.item_id FROM checkpoint_namespace_state namespace JOIN branches branch "
        "ON branch.branch_id=namespace.active_branch_id JOIN context_view_items member ON member.view_id=branch.head_view_id "
        "JOIN item_catalog item USING(item_id) WHERE namespace.checkpoint_ns='' AND member.visible=1 "
        "AND member.context_selected=1 AND item.semantic_kind='assistant_output' ORDER BY member.context_ordinal LIMIT 1")[0]
    point_response = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
        "thread_id": thread, "item_id": item_id, "anchor_mode": anchor_mode,
    })
    assert point_response.status_code == 200, point_response.text
    point = point_response.json()["data"]
    key = "public-prefix-restart-" + ("child" if child else "main")
    creation_key = SessionContextForkService._creation_key(key)
    request = {
        "idempotency_key": key, "mode": "view_prefix_fork", "source_uri": point["source_uri"],
        "source_view_revision": point["source_view_revision"], "anchor_item_id": item_id, "anchor_mode": anchor_mode,
        "creation_kind": "new_child_thread" if child else "new_session_main",
        "relationship": "detached",
        "target_container_uri": point["child_container_uri"] if child else point["main_container_uri"],
        "branch_context": {"instructions": "只梳理来源进度。"} if child else {},
    }
    tasks_path = "/api/v1/persistent-tasks"
    source_task = None
    if not child and not aborts_on_restart:
        created = await case.client.post(tasks_path, json={
            "idempotency_key": key + "-source-task", "enabled": False,
            "configuration": {
                "name": "重启恢复分支任务",
                "trigger": {"type_id": "builtin.execution_end", "version": "1", "timezone": "UTC",
                            "source_uri": point["source_uri"]},
                "condition": {"type_id": "builtin.always", "version": "1"},
                "context": {"type_id": "builtin.literal", "version": "1", "mode": "event", "content": "重启后恢复原任务配置"},
                "action": {"type_id": "builtin.runtime_source", "version": "1",
                           "delivery_mode": "context_only",
                           "target_uri": point["source_uri"]},
            },
        })
        assert created.status_code == 200, created.text
        source_task = created.json()["data"]
        request["persistent_task_ids"] = [source_task["task_id"]]
    case.control.arm(creation_key, phase)
    deadline = fork_deadlines.for_operation(target=request["target_container_uri"], operation_key=key)
    fork_path = f"/api/v1/sessions/{session}/fork-context"
    # 这里用真实 Backend HTTP 验证崩溃恢复。Fork 路由需要入口身份，聊天仍是直连。
    fork_headers = {GATEWAY_ID_HEADER: "gateway_6c8b2f9317a5a2c6c4569958b1e23d84"}
    operation = asyncio.create_task(case.client.post(fork_path, json=request, headers=fork_headers))
    reached = asyncio.create_task(asyncio.to_thread(case.control.acknowledged, creation_key, phase))
    try:
        done, _ = await deadline.wait(asyncio.wait((operation, reached), return_when=asyncio.FIRST_COMPLETED),
                                      "公开前缀中断边界")
        if operation in done:
            early = await operation
            pytest.fail(f"Fork 到达中断边界前已返回 {early.status_code}: {early.text}")
        await deadline.wait(reached, "确认公开前缀中断边界")
        original = _record(case, session, creation_key, child)
        assert original["state"] == ("preparing" if child or aborts_on_restart else "published")
        assert json.loads(original["request_intent_json"])["source_point"] is None
        target_session = session if child else original["session_id"]
        target_thread = original["child_thread_id"] if child else original["main_thread_id"]
        resolver = get_session_path_resolver(case.workspace / ".bkyd/sessions")
        capture = resolver.catalog_store.get_fork_source_capture(creation_key=creation_key)
        expected_capture_state = "preparing" if child else "source_captured" if aborts_on_restart else "materialized"
        assert capture.state == expected_capture_state
        if child:
            snapshot, marker_hash = read_captured_snapshot(resolver.sessions_root, capture)
            frozen = snapshot.source_point
        else:
            # 本地直写只保留回执。目标 Session 发布前不产生独立来源制品。
            frozen, marker_hash = capture.captured_point, capture.marker_sha256
            assert marker_hash is None
            assert not capture_directory(resolver.sessions_root, capture).exists()
        assert (frozen.source_view_id, frozen.source_view_revision, frozen.anchor_item_id) == (
            point["source_view_id"], point["source_view_revision"], item_id,
        )
        visible = await case.client.get(f"/api/v1/sessions/{session}/child-threads")
        assert visible.status_code == 200 and visible.json()["data"]["items"] == [], visible.text
        if aborts_on_restart:
            staging = resolver.sessions_root / ".staging" / target_session
            original_record = resolver.catalog_store.get_creation_record(creation_key)
            final_path = resolver.catalog_store.resolve_session_locator(original_record.storage_relative_locator)
            rollout = staging / "threads" / target_thread / "rollout"
            assert (rollout / "index.sqlite").is_file() and (rollout / "rollout.jsonl").is_file()
            assert not list(rollout.parent.glob(".fork-*.rollout"))
            with pytest.raises(KeyError):
                resolver.catalog_store.get_node(target_session)
            await deadline.wait(case.restart(hard=True, while_stopped=lambda: case.control.release(creation_key, phase)),
                                "硬重启回收未发布本地分支")
            interrupted, = await asyncio.gather(operation, return_exceptions=True)
            assert isinstance(interrupted, httpx.TransportError), interrupted
            # 工作区就绪只保证已登记恢复；独立 Thread 在原期限内异步结清。
            async def wait_for_settlement() -> str:
                while (state := resolver.catalog_store.get_creation_record(creation_key).state) == "preparing":
                    await asyncio.sleep(0.05)
                return state

            assert await deadline.wait(wait_for_settlement(), "等待目标创建回执结清") == "aborted"
            assert resolver.catalog_store.get_fork_source_capture(creation_key=creation_key).state == "aborted"
            assert not staging.exists() and not final_path.exists()
            assert not (case.workspace / ".bkyd/orphaned/session-creation" / target_session).exists()
            refused = await deadline.wait(case.client.post(fork_path, json=request, headers=fork_headers), "检查原回执已中止")
            assert "已中止" in refused.text
            retry = await deadline.wait(case.client.post(
                fork_path, json={**request, "idempotency_key": key + "-new"}, headers=fork_headers,
            ), "重新发起分支")
            assert retry.status_code == 200, retry.text
            assert retry.json()["data"]["session"]["session_id"] != target_session
            assert retry.json()["data"]["anchor_item_id"] == item_id
            deadline.complete()
            return
        # 保持 fork 屏障，让来源通过正常执行形成更新候选。
        later = await deadline.wait(_send(case, session, "restart-prefix-later-question"), "冻结后来源追加")
        await deadline.wait(_job(case, later["job_id"]), "来源后继执行完成")
        latest_response = await deadline.wait(case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
            "thread_id": thread, "item_id": item_id,
        }), "核对后继候选")
        case.write_actual(f"prefix-{key}-latest-response", {
            "status": latest_response.status_code, "response": latest_response.json(),
            "frozen_point": frozen.model_dump(),
        })
        assert latest_response.status_code == 200, latest_response.text
        latest = latest_response.json()["data"]
        assert latest["source_view_id"] != frozen.source_view_id
        assert latest["source_view_revision"] > frozen.source_view_revision
        case.write_actual(f"prefix-{key}-before-kill", {
            "phase": phase, "record": original, "capture": asdict(capture),
            "frozen_point": frozen.model_dump(), "marker_hash": marker_hash, "latest": latest,
        })
        await deadline.wait(case.restart(hard=True, while_stopped=lambda: case.control.release(creation_key, phase)), "后端硬重启与原 owner 恢复")
        interrupted, = await asyncio.gather(operation, return_exceptions=True)
        assert isinstance(interrupted, httpx.TransportError), interrupted
        if source_task is not None:
            listing = await case.client.get(tasks_path, params={"session_id": target_session})
            assert listing.status_code == 200, listing.text
            copied, = listing.json()["data"]["items"]
            assert copied["task_id"] != source_task["task_id"] and copied["lifecycle"] == "paused"
            assert copied["configuration"]["action"]["target_uri"].endswith(f"/threads/{target_thread}")
        response = await deadline.wait(case.client.post(fork_path, json=request, headers=fork_headers), "冷重试原请求")
        assert response.status_code == 200, response.text
        deadline.complete()
    except Exception:
        # 未完成 fork 的 watchdog 会终止运行组，先保存可能被 fixture 清理遮住的原异常。
        case.write_actual(f"prefix-{key}-failure", {"traceback": traceback.format_exc()})
        raise
    finally:
        case.control.release(creation_key, phase)
        if not operation.done():
            operation.cancel()
        await asyncio.gather(operation, reached, return_exceptions=True)

    result = response.json()["data"]
    assert result["session"]["session_id"] == target_session and result["thread_id"] == target_thread
    assert result["title"] == point["title"] == "公开前缀硬重启-1"
    assert (result["source_view_id"], result["source_view_revision"], result["anchor_item_id"]) == (
        frozen.source_view_id, frozen.source_view_revision, frozen.anchor_item_id,
    )
    recovered = _record(case, session, creation_key, child)
    assert recovered["state"] == "published"
    immutable = set(original) - {"state", "record_updated_at", "fork_completion_json"}
    assert {name: recovered[name] for name in immutable} == {name: original[name] for name in immutable}
    restored = resolver.catalog_store.get_fork_source_capture(creation_key=creation_key)
    assert restored.state == "materialized"
    assert (restored.snapshot_id, restored.snapshot_relative_locator, restored.preimage_hash, restored.marker_sha256) == (
        capture.snapshot_id, capture.snapshot_relative_locator, capture.preimage_hash, marker_hash,
    )
    assert (restored.captured_point.source_view_id, restored.captured_point.source_view_revision, restored.captured_point.anchor_item_id) == (
        frozen.source_view_id, frozen.source_view_revision, frozen.anchor_item_id,
    )
    assert _sql(case, target_session, target_thread,
        "SELECT materialization_id,fork_id,source_session_id,source_thread_id,target_session_id,target_thread_id,"
        "source_view_id,fork_mode,relationship,status,source_snapshot_sha256 FROM fork_materializations") == [
            (restored.materialization_id, restored.fork_id, session, thread, target_session, target_thread,
             frozen.source_view_id, "view_prefix_fork", "detached", "committed", restored.snapshot_sha256),
        ]
    if child:
        assert json.loads(recovered["fork_completion_json"]) == {
            "fork_id": restored.fork_id, "materialization_id": restored.materialization_id,
            "source_snapshot_sha256": restored.snapshot_sha256,
            "target_session_id": target_session, "target_thread_id": target_thread,
        }
    comparison = "<=" if anchor_mode == "inclusive" else "<"
    expected = _sql(case, session, thread,
        "SELECT item_id FROM context_view_items WHERE view_id=? AND visible=1 AND context_selected=1 "
        f"AND context_ordinal{comparison}(SELECT context_ordinal FROM context_view_items WHERE view_id=? AND item_id=?) "
        "ORDER BY context_ordinal", (frozen.source_view_id, frozen.source_view_id, item_id))
    actual = _sql(case, target_session, target_thread,
        "SELECT member.item_id FROM checkpoint_namespace_state namespace JOIN branches branch "
        "ON branch.branch_id=namespace.active_branch_id JOIN context_view_items member ON member.view_id=branch.head_view_id "
        "WHERE namespace.checkpoint_ns='' AND member.visible=1 AND member.context_selected=1 ORDER BY member.context_ordinal")
    assert actual == expected
    assert case.call_count(target_session, target_thread) == 0
    assert _sql(case, target_session, target_thread,
        "SELECT execution_id FROM executions WHERE session_id=? AND thread_id=?", (target_session, target_thread)) == []
    # 第二次启动及重试仍复用同一个发布结果，不能恢复导入的历史执行。
    retry_deadline = fork_deadlines.for_operation(target=request["target_container_uri"], operation_key=key + "-second-restart")
    await retry_deadline.wait(case.restart(hard=False), "第二次后端重启")
    repeated = await retry_deadline.wait(case.client.post(fork_path, json=request, headers=fork_headers), "二次冷重试")
    assert repeated.status_code == 200 and repeated.json()["data"] == result, repeated.text
    next_point = await retry_deadline.wait(case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
        "thread_id": thread, "item_id": item_id, "anchor_mode": anchor_mode,
    }), "冷重试未重复占号")
    assert next_point.status_code == 200 and next_point.json()["data"]["title"] == "公开前缀硬重启-2", next_point.text
    retry_deadline.complete()
    assert _record(case, session, creation_key, child) == recovered
    child_call, = await case.plan(target_session, [{"content": "restart-prefix-target-answer"}], thread_id=target_thread)
    sent = await case.client.post(f"/api/v1/sessions/{target_session}/threads/{target_thread}/messages", json=with_message_run_operation_id({
        "message": {"content": "restart-prefix-target-question"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert sent.status_code == 200, sent.text
    await _job(case, sent.json()["data"]["job_id"])
    wire = _wire_text(case.request(child_call)["messages"])
    assert "restart-prefix-frozen-question" in wire
    assert ("restart-prefix-frozen-answer" in wire) == (anchor_mode == "inclusive")
    assert "restart-prefix-later" not in wire
    assert wire.count("继承的对话、工具结果和以前的分支说明仅供参考") == 1
    assert ("只梳理来源进度。" in wire) is child
    assert case.call_count(target_session, target_thread) == 1
    case.write_actual(f"prefix-{key}-after-restart", {
        "record": recovered, "capture": asdict(restored), "result": result,
        "expected": expected, "actual": actual, "target_call": child_call,
        "backend_pids": [backend.process.pid for backend in case.backends],
    })


async def _retired_tool_cuts(
    case: RestartRuntimeSourceCase | CommunicationNode, session: str, thread: str,
    tool: str, reply: str, later: str,
) -> dict[str, tuple[str, str]]:
    route = f"/api/v1/sessions/{session}/threads/{thread}/llm-request-logs/by-model-call"
    for call in (tool, reply):
        assert (await case.client.get(f"{route}/{call}")).status_code == 404
    assert (await case.client.get(f"{route}/{later}")).status_code == 200

    sessions = case.workspace / ".bkyd/sessions"
    with RolloutCheckpointSaver(sessions) as saver:
        saver.retire_settled_request_replays(session, thread, now=datetime.now(UTC))
        saver.retire_settled_resource_activations(session, thread)
        saver.gc_context_plan_details(session, thread, expired_before=datetime.max.replace(tzinfo=UTC))
        rows = _sql(case, session, thread,
            "SELECT assembly_id,model_call_id,snapshot_json,plan_hash,request_hash FROM context_assemblies")
        assert {row[1] for row in rows} == {tool, reply, later}
        for assembly, call, raw, plan_hash, request_hash in rows:
            assert plan_hash is None and request_hash is None and "_replay" not in read_snapshot_manifest(raw)
            if call != later:
                with pytest.raises(KeyError, match="context-request-expired"):
                    saver.get_context_assembly(session, thread, assembly_id=assembly)

    anchors = _sql(case, session, thread,
        "SELECT item.semantic_kind,item.item_id,branch.head_view_id FROM checkpoint_namespace_state namespace "
        "JOIN branches branch ON branch.branch_id=namespace.active_branch_id "
        "JOIN context_view_items member ON member.view_id=branch.head_view_id JOIN item_catalog item USING(item_id) "
        "WHERE namespace.checkpoint_ns='' AND member.visible=1 AND member.context_selected=1 "
        "AND item.semantic_kind IN ('tool_call','tool_result') ORDER BY member.context_ordinal")
    # 流和检查点可各自记录同一结果，按当前视图选首次出现的切点。
    cuts = {}
    for kind, anchor, view in anchors:
        cuts.setdefault(kind, (anchor, view))
    assert list(cuts) == ["tool_call", "tool_result"]
    return cuts


@pytest.mark.parametrize("restart_source_case", [{"managed_gateway": True}], indirect=True)
async def test_cold_tool_prefix_uses_retired_source_cut(
    restart_source_case: RestartRuntimeSourceCase, fork_deadlines: ForkDeadlineRegistry,
) -> None:
    case = restart_source_case
    session = await create_session(case.client, "退役工具切点")
    agents = case.workspace / "AGENTS.md"
    b, c, d = (f"# AGENTS\n\nretired-source-{v}\n" for v in "BCD")
    _write_catalog(case.workspace, "B")
    agents.write_text(b, encoding="utf-8")
    (case.workspace / "evidence.txt").write_text("retired-tool-evidence", encoding="utf-8")
    tool, reply = await case.plan(session, [
        _tool_reply("read_file", {"path": "evidence.txt"}, "retired-read"),
        {"content": "outside-tool-cut"},
    ])
    accepted = await _send(case, session, "retired-tool-question")
    thread = (await _job(case, accepted["job_id"]))["thread_id"]
    assert "retired-tool-evidence" in _wire_text(case.request(reply)["messages"])
    _write_catalog(case.workspace, "C")
    agents.write_text(c, encoding="utf-8")
    later, = await case.plan(session, [{"content": "outside-later-answer"}])
    await _job(case, (await _send(case, session, "outside-later-question"))["job_id"])
    assert apply_source_unified_diff(b, _agents_blocks(case.request(later))[-1].body) == c
    cuts = await _retired_tool_cuts(case, session, thread, tool, reply, later)
    sessions = case.workspace / ".bkyd/sessions"
    targets = {}
    for kind, (anchor, view) in cuts.items():
        for detached in (False, True):
            key = f"retired-{kind}-{detached}"
            target = await _fork_exact_tool(case, fork_deadlines, session, thread, view, anchor, key,
                                            independent_copy=detached)
            targets[target] = kind, detached
    assert len(targets) == 4

    def change_source() -> None:
        _write_catalog(case.workspace, "D")
        agents.write_text(d, encoding="utf-8")

    await case.restart(hard=True, while_stopped=change_source)
    resumed, = await case.plan(session, [{"content": "cold-main-answer"}])
    await _job(case, (await _send(case, session, "cold-main-question"))["job_id"])
    main = case.request(resumed)
    prior = case.request(later)["messages"]
    assert main["messages"][:len(prior)] == prior
    assert _catalog_history(main) == "BCD"
    baseline, first_delta, next_delta = _agents_blocks(main)
    assert baseline.body == b and apply_source_unified_diff(b, first_delta.body) == c
    assert apply_source_unified_diff(c, next_delta.body) == d

    for target, (kind, detached) in targets.items():
        with RolloutCheckpointSaver(sessions) as cold:
            assert bool(cold._storage.storage.fork_history_segments(session, target)) != detached
            if detached:
                assert not _sql(case, session, target, "SELECT 1 FROM context_assemblies WHERE replay_retired_at IS NULL")
            else:
                assert not cold._storage.storage.root(session, thread_id=target).exists()
        history = await case.client.post(f"/api/v1/sessions/{session}/threads/{target}/history",
                                         json={"turn_ids": [accepted["turn_id"]]})
        assert history.status_code == 200, history.text
        inherited, = history.json()["data"]["items"]
        assert inherited["status"] == "truncated" and not inherited["final_response"]
        call, = await case.plan(session, [{"content": "cold-answer"}], thread_id=target)
        await _job(case, (await _send_thread(case, session, target, "cold-question"))["job_id"])
        request = case.request(call)
        assert _catalog_history(request) == "BD"
        baseline, update = _agents_blocks(request)
        assert (baseline.representation, baseline.body) == ("full", b)
        assert update.representation == "unified_diff" and apply_source_unified_diff(b, update.body) == d
        messages, calls, replies = _wire_tool_exchange(request)
        wire = _wire_text(messages)
        assert "retired-tool-question" in wire and "outside-" not in wire and "retired-source-C" not in wire
        assert calls == ["retired-read"]
        (_, result_id, result), = replies
        assert result_id == "retired-read"
        if kind == "tool_call":
            assert result == "分支截点尚无结果"
        else:
            assert "retired-tool-evidence" in result
