"""设置保存和文件监听都经 Workspace 生命周期发布，核对在途及下一 Job 的实际模型请求。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from functools import partial
from hashlib import sha256
from itertools import pairwise
from threading import Event
from time import perf_counter
from uuid import uuid4

import httpx
import pytest

from app import main
from app.agents import agent_factory
from app.agents.model_call_execution import ModelCallExecution
from app.core.mounted_workspaces import MountedWorkspace
from app.core.workspace_identity import load_or_create_workspace_id
from app.runtime.context_compaction import AgentSummarizationCompactor
from app.services.infrastructure.config.source_document import parse_source_text
from configs.runtime import read_jsonc_object
from tests.integration.backend.config.test_provider_source_edits import _request
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _composer_job,
    _job,
    _send,
    _tool_reply,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 — 工作区和模型回放按本文件隔离。
)
from tests.support.api_helpers import create_session
from tests.support.model_stream.workspace import prepare_source_workspace
from tests.support.ports import integration_ports_for_file

SOURCE = "workspace_root_mutable_override"


async def _publish(case: RuntimeSourceCase, entry: str, step: str):
    config = case.container.config_service
    previous = config.get_active_snapshot()
    path = case.workspace / ".bkyd/workspace.jsonc"
    url = f"/api/v1/config/sources/{SOURCE}"
    if entry == "settings":
        document = (await case.client.get(url)).raise_for_status().json()["data"]
        payload = parse_source_text(document["jsonc"])
    else:
        payload = read_jsonc_object(path)
    workspace = payload["settings"]["workspace"]
    if step == "history":
        workspace["session_history"] = {"loading": {"initial": {"turns": 4}}}
    elif step == "logging":
        workspace["logging"]["llm_requests"]["retention"]["max_records"] = 7
    elif step == "interrupt":
        workspace.setdefault("runtime", {}).setdefault("session_stop", {})["interrupt"] = {
            "pending_messages": "discard", "goal": "pause", "terminal": "release",
        }
    elif step == "model":
        primary = workspace["llm"]["model_plans"]["default"]["primary"]
        if entry == "settings":
            primary["request_options"] = {"parameters": {"top_p": 0.22}}
            stale = _request(document, payload, "late-model")
            checked = (await case.client.post(url + "/preflight", json=stale)).raise_for_status().json()["data"]
            assert checked["changed_paths"]
        primary["request_options"] = {"parameters": {"top_p": 0.73}}
        workspace.setdefault("ui", {})["auto_summarize"] = False
        context = workspace.setdefault("context", {})
        context["compaction"] = {"apply_fraction": 0.86}
        context["source_messages"] = {"grouping": "separate"}
    else:
        assert step == "same"

    # 同值也必须有新文件摘要，防止在 watcher 尚未处理时误判复用成功。
    if entry == "settings":
        edit = _request(document, payload, f"hot-reload-{step}")
        edit["jsonc"] = f"// {step}\n" + edit["jsonc"]
        preview = (await case.client.post(url + "/preflight", json=edit)).raise_for_status().json()["data"]
        assert bool(preview["changed_paths"]) == (step != "same")
        saved = (await case.client.put(url, json=edit)).raise_for_status().json()["data"]
        assert saved["edit"]["source_saved"] and saved["edit"]["state"] == "active", saved["edit"]
    else:
        path.write_text(f"// {step}\n" + json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    digest = sha256(path.read_bytes()).hexdigest()
    assert next(s.layer_digest for s in previous.source_details if s.source_key == SOURCE) != digest
    async with asyncio.timeout(30):
        while True:
            status = (await case.client.get("/api/v1/config/reload-status")).raise_for_status().json()["data"]
            assert status["healthy"] and not status["restart_required"], status
            active = config.get_active_snapshot()
            if any(s.source_key == SOURCE and s.layer_digest == digest for s in active.source_details):
                break
            await asyncio.sleep(0.05)
    assert status["revision"] == active.revision
    if entry == "settings" and step == "model":
        # 先预检的旧方案迟到，不能改变已经提交的新来源、活动快照或事件序列。
        events = [event.event_id for event in config.list_config_events()]
        late = await case.client.put(url, json=stale)
        assert late.status_code == 409, late.text
        assert sha256(path.read_bytes()).hexdigest() == digest
        assert config.get_active_snapshot().revision == active.revision
        assert [event.event_id for event in config.list_config_events()] == events
    assert previous.network_revision == active.network_revision
    assert (previous.revision == active.revision) == (step == "same")
    return active


@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "request_log_records": 6}], indirect=True)
@pytest.mark.parametrize("entry", ["watcher", "settings"])
async def test_model_change_during_tool_keeps_job_binding_and_rebuilds_only_for_next_job(
    source_case: RuntimeSourceCase, entry: str, monkeypatch: pytest.MonkeyPatch, execution_projections,
) -> None:
    case = source_case
    config = case.container.config_service
    session = await create_session(case.client, "模型与配置热重载")
    thread = await case.container.session_service.resolve_main_thread(session)
    tracker = case.container.agent_execution_service._residency_tracker
    resolve = AgentSummarizationCompactor.resolve_policy
    grouping = config.get_source_message_grouping
    policies = []
    groups = []

    def observe_policy(*args, **kwargs):
        result = resolve(*args, **kwargs)
        policies.append((result[0].apply_fraction, result[1]))
        return result

    def observe_grouping():
        value = grouping()
        groups.append(value)
        return value

    monkeypatch.setattr(AgentSummarizationCompactor, "resolve_policy", observe_policy)
    monkeypatch.setattr(config, "get_source_message_grouping", observe_grouping)
    revisions = [config.get_active_snapshot().revision]
    requests = []
    for step in ("baseline", "history", "logging"):
        if step != "baseline":
            active = await _publish(case, entry, step)
            revisions.append(active.revision)
        call, = await case.plan(session, [{"content": f"{step} 已完成"}])
        await _composer_job(case, await _send(case, session, step))
        requests.append(case.request(call))
    assert config.get_active_snapshot().history_loading.initial_turns == 4
    assert config.get_llm_request_log_limits(None)[0] == 7

    same = await _publish(case, entry, "same")
    revisions.append(same.revision)
    first, continuation = await case.plan(session, [
        _tool_reply("read_file", {"path": "README.md"}, "hot-read"),
        {"content": "原 Job 读取完成。"},
    ])
    barrier = (f"{first}:tool-call:hot-read", "agent.tool.before_invoke")
    case.control.arm(*barrier)
    try:
        job_a = await _send(case, session, "读取 README。")
        await asyncio.to_thread(case.control.acknowledged, *barrier, 30)
        generation = tracker.snapshot(session, thread).generation
        params = {"session_id": session, "thread_id": thread}
        control = "/api/v1/jobs/control"
        paused = (await case.client.post(control, params=params, json={
            "action": "pause", "operation_id": uuid4().hex,
        })).raise_for_status().json()["data"]
        assert paused["advancement_paused"] and paused["execution_id"]
        after = await _publish(case, entry, "model")
        revisions.append(after.revision)
        assert tracker.snapshot(session, thread).generation == generation
    finally:
        case.control.release(*barrier)
    async with asyncio.timeout(20):
        while True:
            snapshot = (await case.client.get(control, params=params)).raise_for_status().json()["data"]
            if snapshot["state"] == "paused":
                break
            await asyncio.sleep(0.05)
    assert snapshot["pause_id"] == paused["pause_id"]
    assert snapshot["execution_id"] == paused["execution_id"]
    assert case.call_count(session, thread) == len(requests) + 1
    resumed = (await case.client.post(control, params=params, json={
        "action": "resume", "expected_execution_id": paused["execution_id"], "expected_pause_id": paused["pause_id"],
    })).raise_for_status().json()["data"]
    assert not resumed["advancement_paused"]
    await _composer_job(case, job_a)
    active = next(reversed(execution_projections))
    assert execution_projections[active] == [False, True]
    assert (cache := active()) is None or cache.retained_bytes == 0
    requests.extend([case.request(first), case.request(continuation)])
    assert requests[-1]["messages"][-1]["tool_call_id"] == "hot-read"
    assert all("top_p" not in request for request in requests)
    assert all(request["model"] == "e2e-stub-model" for request in requests)
    assert tracker.snapshot(session, thread).generation == generation

    next_call, = await case.plan(session, [{"content": "新 Job 已完成。"}])
    job_b = await _send(case, session, "按新配置继续。")
    await _composer_job(case, job_b)
    successor = next(reversed(execution_projections))
    assert successor is not active and execution_projections[successor] == [False]
    assert job_b["job_id"] != job_a["job_id"]
    requests.append(case.request(next_call))
    assert requests[-1]["top_p"] == 0.73
    assert tracker.snapshot(session, thread).generation == generation + 1
    assert case.call_count(session, thread) == len(requests) == 6
    builds = [event for event in case.control.events
              if event["phase"] == "thread.runtime.built" and event["operation_id"] == thread]
    assert len(builds) == 2
    assert policies == [(0.9, True)] * 5 + [(0.86, False)]
    assert groups == ["aggregate"] * 4 + ["separate"] * 2
    for before, current in pairwise(requests):
        prefix = before["messages"]
        assert current["messages"][:len(prefix)] == prefix
    case.write_actual("job-config-reload", {
        "entry": entry, "revisions": revisions, "builds": builds, "policies": policies,
        "groups": groups, "paused": snapshot, "resumed": resumed, "job_a": job_a["job_id"], "job_b": job_b["job_id"],
    })


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("entry", ["watcher", "settings"])
async def test_rejected_and_restart_candidates_never_change_requests(
    source_case: RuntimeSourceCase, entry: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    config = case.container.config_service
    session = await create_session(case.client, "不可发布的候选")
    thread = await case.container.session_service.resolve_main_thread(session)
    path = case.workspace / ".bkyd/workspace.jsonc"
    url = f"/api/v1/config/sources/{SOURCE}"
    original = path.read_bytes()
    previous = config.get_active_snapshot()
    calls = await case.plan(session, [{"content": step} for step in ("基线", "拒绝后", "待重启后")])
    await _composer_job(case, await _send(case, session, "基线"))
    document = (await case.client.get(url)).raise_for_status().json()["data"]
    payload = parse_source_text(document["jsonc"])
    workspace = payload["settings"]["workspace"]
    workspace["llm"]["model_plans"]["default"]["primary"]["request_options"] = {"parameters": {"top_p": 0.31}}
    supervision = workspace.setdefault("mcp", {}).setdefault("supervision", {})
    results = []
    if entry == "settings":
        # 确认监听在保存已写文件、尚未完成候选时到达，核对排队后的真实处理结果。
        arrived, finished = Event(), asyncio.Event()
        build = config._snapshot_store._candidate_builder
        watch = config._reload_from_watcher

        def wait_for_watcher():
            assert arrived.wait(20), "保存后未收到文件监听事件"
            return build()

        async def observe_watcher(**kwargs):
            arrived.set()
            await watch(**kwargs)
            finished.set()

        monkeypatch.setattr(config._snapshot_store, "_candidate_builder", wait_for_watcher)
        monkeypatch.setattr(config, "_reload_from_watcher", observe_watcher)
    for step, seconds in (("invalid", -1), ("restart", 1801)):
        supervision["sealed_call_timeout_seconds"] = seconds
        edit = _request(document, payload, f"candidate-{step}")
        if entry == "settings":
            preview = await case.client.post(url + "/preflight", json=edit)
            saved = await case.client.put(url, json=edit)
            if step == "invalid":
                assert preview.status_code == saved.status_code == 422, (preview.text, saved.text)
                assert "sealed_call_timeout_seconds" in preview.text and "sealed_call_timeout_seconds" in saved.text
                assert path.read_bytes() == original
            else:
                assert preview.raise_for_status().json()["data"]["changed_paths"]
                receipt = saved.raise_for_status().json()["data"]["edit"]
                assert receipt["source_saved"] and receipt["state"] == "pending_restart"
                await asyncio.wait_for(finished.wait(), 30)
                replay = (await case.client.put(url, json=edit)).raise_for_status().json()["data"]["edit"]
                assert replay["candidate_id"] == receipt["candidate_id"]
        else:
            path.write_text(edit["jsonc"], encoding="utf-8")

        async with asyncio.timeout(30):
            while True:
                status = (await case.client.get("/api/v1/config/reload-status")).raise_for_status().json()["data"]
                if step == "invalid" and entry == "settings":
                    assert status["healthy"]
                    break
                if (status["reason"] == "invalid_config" if step == "invalid" else status["state"] == "pending_restart"):
                    assert status["reason"] == ("invalid_config" if step == "invalid" else "restart_required")
                    assert not status["healthy"] and status["last_error"]
                    assert status["restart_required"] == (step == "restart")
                    if step == "invalid":
                        assert "ConfigNodeValidationError" in status["last_error"]
                        assert "minimum" in status["last_error"]
                    break
                await asyncio.sleep(0.05)
        results.append(status)
        assert status["revision"] == config.get_active_snapshot().revision == previous.revision
        await _composer_job(case, await _send(case, session, step))
    requests = [case.request(call) for call in calls]
    assert all("top_p" not in request for request in requests)
    assert all(request["model"] == "e2e-stub-model" for request in requests)
    for first, second in pairwise(requests):
        assert second["messages"][:len(first["messages"])] == first["messages"]
    assert case.call_count(session, thread) == 3
    assert sum(e["phase"] == "thread.runtime.built" and e["operation_id"] == thread for e in case.control.events) == 1
    events = config.list_config_events()
    assert [event.result for event in events] == ["restart_required"], events
    assert events[0].candidate_id == results[-1]["candidate_id"]
    if entry == "settings":
        assert events[0].candidate_id == receipt["candidate_id"]
    case.write_actual("candidate-status", {"entry": entry, "results": results})


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("entry", ["watcher", "settings"])
async def test_interrupt_retry_after_policy_change_keeps_the_first_decision(
    source_case: RuntimeSourceCase, entry: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "重试打断不扩大清理范围")
    thread = await case.container.session_service.resolve_main_thread(session)
    control = "/api/v1/jobs/control"
    params = {"session_id": session, "thread_id": thread}
    operation = {"action": "interrupt", "operation_id": uuid4().hex}
    jobs = case.container.job_service
    bind = jobs.bind_thread_interrupt
    decisions = []

    async def observe_binding(*args, **kwargs):
        result = await bind(*args, **kwargs)
        decisions.append(result)
        return result

    monkeypatch.setattr(jobs, "bind_thread_interrupt", observe_binding)
    first, second, third = await case.plan(session, [{"content": step} for step in ("被打断", "下一轮", "排队")])
    phase = "model.response_ready"
    case.control.arm(first, phase)
    try:
        initial = await _send(case, session, "打断当前任务")
        await asyncio.to_thread(case.control.acknowledged, first, phase, 20)
        stopping = asyncio.create_task(case.client.post(control, params=params, json=operation))
        async with asyncio.timeout(20):
            while True:
                state = (await case.client.get(f"/api/v1/jobs/{initial['job_id']}")).raise_for_status().json()["data"]
                if state["status"] in {"cancelling", "cancelled"}:
                    break
                await asyncio.sleep(0.05)
    finally:
        case.control.release(first, phase)
    receipt = (await stopping).raise_for_status().json()["data"]["interrupt_receipt"]
    await _job(case, initial["job_id"], "cancelled")
    assert receipt["execution_id"] and receipt["operation_id"] == operation["operation_id"]
    await _publish(case, entry, "interrupt")
    policy = case.container.config_service.get_session_stop_policy("interrupt")
    assert (policy.pending_messages, policy.goal, policy.terminal) == ("discard", "pause", "release")

    case.control.arm(second, phase)
    try:
        successor = await _send(case, session, "新一轮")
        await asyncio.to_thread(case.control.acknowledged, second, phase, 20)
        queued = await _send(case, session, "新一轮之后的排队消息")
        assert queued["disposition"] == "queued"
        retried = (await case.client.post(control, params=params, json=operation)).raise_for_status().json()["data"]
        assert retried["interrupt_receipt"] == receipt
        assert retried["execution_id"] != receipt["execution_id"] and retried["job_id"] == successor["job_id"]
        original, retry = decisions
        assert original == retry and retry.execution_id == receipt["execution_id"]
        assert (retry.policy.pending_messages, retry.policy.goal, retry.policy.terminal) == ("continue", "keep", "keep")
    finally:
        case.control.release(second, phase)
    await _composer_job(case, successor)
    await _composer_job(case, queued)
    assert "新一轮之后的排队消息" in json.dumps(case.request(third)["messages"], ensure_ascii=False)
    assert case.call_count(session, thread) == 3
    case.write_actual("interrupt-retry", {
        "entry": entry, "original": original.model_dump(), "retry": retry.model_dump(), "new_policy": policy.model_dump(),
        "successor": successor["job_id"], "queued": queued["message_id"],
    })


@pytest.mark.usefixtures("perf_loop")
async def test_delayed_watcher_candidate_does_not_block_peer_or_publish_stale_model(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    context = replace(case.context, workspace_root=case.workspace / "peer")
    peer_root = prepare_source_workspace(context, integration_ports_for_file(context.test_file).port(10), fresh_identity=True)
    peer_id = load_or_create_workspace_id(peer_root)
    lifecycle = main.app.state.workspace_lifespan
    await lifecycle.mount_workspace(MountedWorkspace(peer_id, peer_root))
    assert lifecycle.registry.get(case.container.workspace_id) is case.container
    peer_container = lifecycle.registry.get(peer_id)
    config = case.container.config_service
    store = config._snapshot_store
    original = config.get_active_snapshot()
    peer_revision = peer_container.config_service.get_active_snapshot().revision
    path = case.workspace / ".bkyd/workspace.jsonc"
    payload = read_jsonc_object(path)
    primary = payload["settings"]["workspace"]["llm"]["model_plans"]["default"]["primary"]
    entered, release = Event(), Event()
    build = store._candidate_builder
    timings = []

    def delayed_build():
        started = perf_counter()
        candidate = build()
        timings.append({"revision": candidate.revision, "build_ms": (perf_counter() - started) * 1000})
        if candidate.revision != original.revision and not entered.is_set():
            entered.set()
            assert release.wait(45), "候选准备期间普通请求未能完成"
        return candidate

    def write_model(top_p: float) -> None:
        primary["request_options"] = {"parameters": {"top_p": top_p}}
        path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url=case.client.base_url,
        headers={**dict(case.client.headers), "x-backyard-workspace-id": peer_id},
    ) as client:
        peer = replace(case, client=client, workspace=peer_root, container=peer_container)
        # 同一回放接收端在 source_case 收尾时统一核验两个工作区的实际请求。
        peer.planned_calls = case.planned_calls
        a = await create_session(case.client, "延迟配置")
        b = await create_session(peer.client, "独立工作区")
        thread_a = await case.container.session_service.resolve_main_thread(a)
        thread_b = await peer.container.session_service.resolve_main_thread(b)
        calls_a = await case.plan(a, [{"content": step} for step in ("基线", "构建中", "新版本")])
        calls_b = await peer.plan(b, [{"content": step} for step in ("基线", "构建中", "发布后")])
        await _composer_job(case, await _send(case, a, "基线"))
        await _composer_job(peer, await _send(peer, b, "基线"))
        monkeypatch.setattr(store, "_candidate_builder", delayed_build)
        try:
            write_model(0.22)
            assert await asyncio.to_thread(entered.wait, 30)
            started = perf_counter()
            await _composer_job(peer, await _send(peer, b, "独立工作区继续对话"))
            await _composer_job(case, await _send(case, a, "仍使用已发布版本"))
            blocked_jobs_ms = (perf_counter() - started) * 1000
            assert config.get_active_snapshot().revision == original.revision
            assert "top_p" not in case.request(calls_a[1])
            assert "top_p" not in case.request(calls_b[1])
            write_model(0.83)
        finally:
            release.set()
        newest = sha256(path.read_bytes()).hexdigest()
        async with asyncio.timeout(30):
            while not any(s.source_key == SOURCE and s.layer_digest == newest
                          for s in config.get_active_snapshot().source_details):
                await asyncio.sleep(0.05)
        events = config.list_config_events()
        # 已准备工作区资源后发布失败，原 journal 必须保留恢复责任。
        assert [event.result for event in events] == ["recovery_required", "applied"], events
        assert not events[0].applied_paths and events[0].commit_revision is None
        database = case.container.workspace_activity_service.store
        active = database.get_active_config_snapshot("workspace")
        assert active.candidate_id == events[1].candidate_id != events[0].candidate_id
        assert active.active_revision == events[1].active_revision == events[1].commit_revision
        assert active.effective_digest == config.get_active_snapshot().revision
        assert events[0].active_revision < events[0].pending_revision < events[1].pending_revision < active.active_revision
        for event, state in zip(events, ("recovery_required", "active"), strict=True):
            candidate = database.get_pending_config_candidate(config_domain="workspace", candidate_id=event.candidate_id)
            assert candidate.pending_revision == event.pending_revision and candidate.state == state
        assert "配置文件在解析后发生变化" in events[0].error
        assert peer_container.config_service.get_active_snapshot().revision == peer_revision
        assert not peer_container.config_service.list_config_events()
        started = perf_counter()
        await _composer_job(case, await _send(case, a, "采用最终版本"))
        first_job_ms = (perf_counter() - started) * 1000
        await _composer_job(peer, await _send(peer, b, "发布后仍独立"))
        assert case.request(calls_a[2])["top_p"] == 0.83
        assert all("top_p" not in case.request(call) for call in calls_b)
        assert case.call_count(a, thread_a) == case.call_count(b, thread_b) == 3
        builds = [event["operation_id"] for event in case.control.events if event["phase"] == "thread.runtime.built"]
        assert builds.count(thread_a) == 2 and builds.count(thread_b) == 1
        case.write_actual("delayed-candidate", {
            "timings": timings, "jobs_during_build_ms": blocked_jobs_ms, "first_job_ms": first_job_ms,
            "builds": builds, "events": [event.result for event in events], "error": events[0].error,
            "active": config.get_active_snapshot().revision, "peer": peer_revision,
        })


async def test_exact_tool_continuation_reads_committed_checkpoint_after_watcher_change(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "工具后精确封存")
    thread = await case.container.session_service.resolve_main_thread(session)
    first, following = await case.plan(session, [
        _tool_reply("read_file", {"path": "README.md"}, "exact-read"), {"content": "读取完成。"},
    ])
    monkeypatch.setattr(agent_factory, "ModelCallExecution", partial(ModelCallExecution, exact_replay=True))
    frozen = ModelCallExecution._frozen_preparation
    checkpoints = []

    def observe_committed(bridge, context):
        # 在精确准备首次读取旧封存身份之前，用独立连接核实上一轮的真实提交。
        queue = case.container.checkpointer.active_writes()
        assert queue is not None and queue.owner == (session, thread)
        if queue.selection.previous is not None:
            assert queue.selection.previous.model_call_id == first
            checkpoint = queue.graph.head.checkpoint["id"]
            assert case.sql(session, thread, "SELECT head_checkpoint_id FROM branches WHERE status='active'") == [(checkpoint,)]
            results = case.sql(session, thread,
                "SELECT tool_call_id FROM item_catalog WHERE execution_id=? AND semantic_kind='tool_result'",
                (context.admission.execution_id,))
            assert sorted(results) == sorted([(f"{first}:tool-call:exact-read",), ("exact-read",)])
            checkpoints.append(checkpoint)
        return frozen(bridge, context)

    monkeypatch.setattr(ModelCallExecution, "_frozen_preparation", observe_committed)
    barrier = (f"{first}:tool-call:exact-read", "agent.tool.before_invoke")
    case.control.arm(*barrier)
    try:
        accepted = await _send(case, session, "读取 README。")
        await asyncio.to_thread(case.control.acknowledged, *barrier, 30)
        await _publish(case, "watcher", "model")
    finally:
        case.control.release(*barrier)
    await _composer_job(case, accepted)
    assert len(checkpoints) == 1
    request = case.request(following)
    assert "top_p" not in request and "top_p" not in case.request(first)
    assert request["messages"][-1]["tool_call_id"] == "exact-read"
    assert case.call_count(session, thread) == 2
    case.write_actual("exact-continuation", {"checkpoint": checkpoints[0], "calls": [first, following]})
