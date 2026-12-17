"""真实 Thread graph 卸载后的非空 HTTP 历史冷读与新执行再准入。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace

import httpx
import pytest

from app.agents.checkpoint_recovery import checkpoint_graph_recovery
from app.agents.graph_binding import DEEP_AGENT_GRAPH_BINDING
from app.core.checkpoint_config import build_checkpoint_config
from app.core.path_utils import workspace_context
from app.core.session_control_store import SessionControlStore
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    RuntimeCase,
    _child,
    _complete_job,
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    runner_case as runner_case,  # noqa: PLC0414 - fixture 使用当前测试文件的独立工作区
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    runtime_case as runtime_case,  # noqa: PLC0414 - 复用真实 Runner/compiler
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    runtime_clock as runtime_clock,  # noqa: PLC0414 - 复用单调 fake clock
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    thread_message_history_client as thread_message_history_client,  # noqa: PLC0414 - 复用真实 HTTP 入口
)
from tests.support.rollout.execution import _session
from tests.support.rollout.request_snapshots import read_retained_request_snapshots


def _durable_snapshot(
    case: RuntimeCase, session_id: str, thread_ids: tuple[str, ...],
) -> dict[str, tuple[str, ...] | bytes]:
    """比较逻辑 SQLite 内容与原始 JSONL，排除 WAL 布局差异。"""
    storage = case.runner.saver._storage.storage
    session_node = case.runner.container.session_service.path_resolver.resolve_session_node(session_id)
    control_path = session_node / "session-control.sqlite"
    with closing(sqlite3.connect(f"{control_path.as_uri()}?mode=ro", uri=True)) as connection:
        facts: dict[str, tuple[str, ...] | bytes] = {
            "session-control.sqlite": tuple(connection.iterdump()),
        }
    for thread_id in thread_ids:
        with storage.read_connection(session_id, thread_id) as connection:
            facts[f"{thread_id}/index.sqlite"] = tuple(connection.iterdump())
        facts[f"{thread_id}/rollout.jsonl"] = storage.jsonl_path(
            session_id, thread_id=thread_id,
        ).read_bytes()
    return facts


@pytest.mark.asyncio
async def test_real_cold_nonempty_http_history_preserves_graph_binding_until_readmission(
    runtime_case: RuntimeCase, runtime_clock: list[float],
    thread_message_history_client: httpx.AsyncClient,
) -> None:
    """30 分钟卸载后冷读不建图、不写事实，下一真实执行只重建目标 Thread。"""
    case = runtime_case
    container = case.runner.container
    session_id, main = await _session(case.runner)
    earlier = replace(DEEP_AGENT_GRAPH_BINDING, graph_revision=DEEP_AGENT_GRAPH_BINDING.graph_revision - 1)
    child = await _child(case, session_id, creation_key="cold-history-child", graph_binding=earlier)
    sibling = await _child(case, session_id, creation_key="cold-history-sibling")
    threads = (main, child, sibling)
    control_path = container.session_service.path_resolver.resolve_session_node(session_id) / "session-control.sqlite"
    with closing(SessionControlStore(control_path, read_only=True)) as control:
        bindings = {thread: control.get_thread_graph_binding(thread) for thread in threads}
    assert bindings[child].as_tuple() == earlier.selector_fields()
    assert case.compiled == []

    admissions = [
        await _complete_job(case, session_id, thread, timeout_seconds=25)
        for thread in threads
    ]
    assert [pair for pair, _graph, _scope in case.compiled] == [
        (session_id, thread) for thread in threads
    ]
    assert len({id(graph) for _pair, graph, _scope in case.compiled}) == 3
    assert case.bindings == [DEEP_AGENT_GRAPH_BINDING] * 3
    saver = case.runner.saver
    child_admission = admissions[1]
    with session_thread_owner_scope(MutationIntentOwner(session_id, child), langgraph_thread_id=child):
        latest = await saver.aget_tuple(build_checkpoint_config(child))
    graph_binding, shape = checkpoint_graph_recovery(latest, child_admission)
    assert graph_binding == DEEP_AGENT_GRAPH_BINDING
    assert shape.startswith("sha256:")
    control_states = {
        thread: saver.load_context_source_control_states(ContextSourceOwnerKey(session_id, thread))
        for thread in threads
    }
    assemblies = {
        thread: read_retained_request_snapshots(saver._storage, session_id, thread)
        for thread in threads
    }
    sealed_bytes = {}
    for thread in threads:
        assert control_states[thread]
        assert all(state.tracking_status == "tracked" for state in control_states[thread])
        assert assemblies[thread]
        sealed = [assembly for assembly in assemblies[thread] if assembly.seal_binding is not None]
        assert sealed
        assert all(assembly.tool_set_refs for assembly in sealed)
        sealed_bytes[thread] = {
            assembly.assembly_id: assembly.to_dict() for assembly in sealed
        }
    first_compiled = tuple(case.compiled)
    generations = {thread: case.tracker.snapshot(session_id, thread).generation for thread in threads}
    requests_before = len(case.model_requests)
    resident_pages = {}
    with workspace_context(container.workspace_id, case.runner.workspace, session_catalog=container.session_catalog):
        for thread, admission in zip(threads, admissions, strict=True):
            endpoint = f"/api/v1/sessions/{session_id}/threads/{thread}/history"
            pages = []
            for payload in ({}, {
                "turn_ids": [admission.turn_id],
                "include": ["user", "assistant_text", "final_response"],
            }):
                response = await thread_message_history_client.post(endpoint, json=payload)
                assert response.status_code == 200, response.text
                pages.append(response.json()["data"])
            resident_pages[thread] = pages

    runtime_clock[0] = 1799
    durable_before_unload = _durable_snapshot(case, session_id, threads)
    await case.tracker.sweep()
    assert all(case.tracker.snapshot(session_id, thread).residency == "resident" for thread in threads)
    assert all(scope.state == "open" for _pair, _graph, scope in first_compiled)
    runtime_clock[0] = 1800
    await case.tracker.sweep()
    assert all(case.tracker.snapshot(session_id, thread).residency == "cold" for thread in threads)
    assert all(scope.state == "closed" for _pair, _graph, scope in first_compiled)
    assert _durable_snapshot(case, session_id, threads) == durable_before_unload
    cold_snapshots = {thread: case.tracker.snapshot(session_id, thread) for thread in threads}
    durable_before = _durable_snapshot(case, session_id, threads)

    with workspace_context(container.workspace_id, case.runner.workspace, session_catalog=container.session_catalog):
        for thread, admission in zip(threads, admissions, strict=True):
            endpoint = f"/api/v1/sessions/{session_id}/threads/{thread}/history"
            summary_response = await thread_message_history_client.post(endpoint, json={})
            assert summary_response.status_code == 200, summary_response.text
            summary_page = summary_response.json()["data"]
            assert summary_page == resident_pages[thread][0]
            assert summary_page["thread_id"] == thread
            summary, = summary_page["summaries"]
            assert (summary["session_id"], summary["turn_id"], summary["job_id"]) == (
                session_id, admission.turn_id, admission.job_id,
            )
            assert summary["items_view"] == "summary"
            assert summary["status"] == "completed"
            assert summary["response_preview"] == "真实编译图回复"
            assert summary["user_messages"][0]["preview"] == "真实准入输入"

            detail_response = await thread_message_history_client.post(endpoint, json={
                "turn_ids": [admission.turn_id],
                "include": ["user", "assistant_text", "final_response"],
            })
            assert detail_response.status_code == 200, detail_response.text
            detail_page = detail_response.json()["data"]
            assert detail_page == resident_pages[thread][1]
            assert detail_page["thread_id"] == thread
            detail, = detail_page["items"]
            assert (detail["session_id"], detail["turn_id"], detail["job_id"]) == (
                session_id, admission.turn_id, admission.job_id,
            )
            assert detail["items_view"] == "full"
            assert detail["status"] == "completed"
            assert detail["final_response"] == "真实编译图回复"
            assert detail["assistant_text"]
            assert detail["user_messages"][0]["content"] == "真实准入输入"

    assert len(case.compiled) == len(case.build_scopes) == 3
    assert len(case.model_requests) == requests_before
    assert case.model_admissions == admissions
    assert all(scope.state == "closed" for _pair, _graph, scope in first_compiled)
    for thread in threads:
        assert case.tracker.snapshot(session_id, thread) == cold_snapshots[thread]
    assert _durable_snapshot(case, session_id, threads) == durable_before
    for thread in threads:
        assert saver.load_context_source_control_states(ContextSourceOwnerKey(session_id, thread)) == control_states[thread]
        restored = read_retained_request_snapshots(saver._storage, session_id, thread)
        restored_sealed = {
            assembly.assembly_id: assembly.to_dict()
            for assembly in restored if assembly.seal_binding is not None
        }
        assert restored_sealed == sealed_bytes[thread]

    resumed = await _complete_job(case, session_id, child, timeout_seconds=25)
    assert resumed.execution_id != admissions[1].execution_id
    assert resumed.turn_id != admissions[1].turn_id
    assert len(case.compiled) == 4
    assert case.compiled[-1][0] == (session_id, child)
    assert case.compiled[-1][1] is not first_compiled[1][1]
    assert case.compiled[-1][2].state == "open"
    assert case.bindings[-1] == DEEP_AGENT_GRAPH_BINDING
    assert case.tracker.snapshot(session_id, child).generation > generations[child]
    assert all(case.tracker.snapshot(session_id, thread).residency == "cold" for thread in (main, sibling))
    for thread in threads:
        assert saver.load_context_source_control_states(ContextSourceOwnerKey(session_id, thread)) == control_states[thread]
        restored = read_retained_request_snapshots(saver._storage, session_id, thread)
        restored_sealed = {
            assembly.assembly_id: assembly.to_dict()
            for assembly in restored if assembly.seal_binding is not None
        }
        assert all(
            restored_sealed[assembly_id] == assembly
            for assembly_id, assembly in sealed_bytes[thread].items()
        )
        if thread != child:
            assert restored_sealed == sealed_bytes[thread]

    main_generation = case.tracker.snapshot(session_id, main).generation
    resumed_main = await _complete_job(case, session_id, main, timeout_seconds=25)
    assert resumed_main.execution_id != admissions[0].execution_id
    assert resumed_main.turn_id != admissions[0].turn_id
    assert len(case.compiled) == 5
    assert case.compiled[-1][0] == (session_id, main)
    assert case.compiled[-1][1] is not first_compiled[0][1]
    assert case.compiled[-1][2].state == "open"
    assert case.bindings[-1] == DEEP_AGENT_GRAPH_BINDING
    assert case.tracker.snapshot(session_id, main).generation > main_generation
    assert case.tracker.snapshot(session_id, sibling).residency == "cold"
    for thread in (main, child, sibling):
        assert saver.load_context_source_control_states(ContextSourceOwnerKey(session_id, thread)) == control_states[thread]
        restored = read_retained_request_snapshots(saver._storage, session_id, thread)
        restored_sealed = {
            assembly.assembly_id: assembly.to_dict()
            for assembly in restored if assembly.seal_binding is not None
        }
        assert all(
            restored_sealed[assembly_id] == assembly
            for assembly_id, assembly in sealed_bytes[thread].items()
        )
        if thread == sibling:
            assert restored_sealed == sealed_bytes[thread]

    generation = case.tracker.snapshot(session_id, child).generation
    subsequent = await _complete_job(case, session_id, child, timeout_seconds=25)
    assert subsequent.turn_id != resumed.turn_id
    assert len(case.compiled) == 5
    assert case.tracker.snapshot(session_id, child).generation == generation
    assert case.compiled[3][0] == (session_id, child)
    assert case.compiled[3][2].state == "open"
    with closing(SessionControlStore(control_path, read_only=True)) as control:
        assert {thread: control.get_thread_graph_binding(thread) for thread in threads} == bindings
