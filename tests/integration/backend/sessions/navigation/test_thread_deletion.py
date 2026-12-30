"""真实目录、团队和 Workspace HTTP 入口的子 Thread 删除。"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from contextlib import asynccontextmanager
from contextvars import copy_context
from dataclasses import asdict
from pathlib import Path

import httpx
import pytest
from langgraph.checkpoint.base import empty_checkpoint

from app.abstractions.execution_queue import QueuedModelWait
from app.abstractions.state_conflict import SessionArchiveConflictError
from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
)
from app.container import AppContainer, WorkspaceContainerRegistry
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_prefixed_id
from app.core.mounted_workspaces import MountedWorkspace, MountedWorkspaceRegistry
from app.core.path_utils import workspace_context
from app.core.session_control_store import SessionControlStore
from app.core.session_control_thread_catalog import activity
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.business.resource_derivations.team import team_guidance_content
from app.services.business.thread_deletion import ThreadDeletionService
from app.services.orchestration.message_stream.activities import (
    ActivityHandlerRegistry,
    ActivityRuntime,
)
from app.workspace_lifecycle import WorkspaceLifespan
from tests.integration.backend.sessions.navigation.test_public_errors import (
    navigation_api as navigation_api,  # noqa: PLC0414
)
from tests.integration.backend.sessions.navigation.test_public_errors import (
    startup_container as startup_container,  # noqa: PLC0414
)
from tests.support.legacy_message_stream import seed_legacy_stream

pytestmark = pytest.mark.usefixtures("bundled_workspace_team")


async def _listed_child_thread_ids(client: httpx.AsyncClient, session_id: str) -> list[str]:
    response = await client.get(f"/api/v1/sessions/{session_id}/child-threads")
    assert response.status_code == 200, response.text
    return [item["thread_id"] for item in response.json()["data"]["items"]]


@pytest.fixture
async def deletion_case(navigation_api: tuple[AppContainer, httpx.AsyncClient, str]):
    container, client, _ = navigation_api
    sessions = container.session_service
    session = await sessions.create(SessionCreateRequest(title="子 Thread 删除验证"))
    session_id = session.session_id
    factory = container.thread_initial_execution_service._factory
    with factory.for_owner_session(session_id) as owner:
        children = [await owner.create(
            idempotency_key=f"delete-case-{index}", session_id=session_id, thread_id=None,
            delegation_id=None, initial_state="idle", session_metadata={
                "graph_binding": asdict(DEEP_AGENT_GRAPH_BINDING),
                "capability_profile": dict(DEEP_AGENT_CAPABILITY_PROFILE),
                "task_seed": None, "task_reference": None,
            }, artifact_manifest={"notes/plan.md": "保留范围验证"},
        ) for index in range(2)]
    try:
        yield container, client, session_id, children[0].child_thread_id, children[1].child_thread_id
    finally:
        await container.thread_deletion.close()


async def test_waiting_for_source_read_does_not_block_unrelated_session_creation(deletion_case, monkeypatch):
    container, client, session, child, _ = deletion_case
    sessions = container.session_service
    selection = await sessions.thread_selection(session, child)
    entered = asyncio.Event()
    deletion = container.thread_deletion
    admit_delete = deletion._admit_delete

    @asynccontextmanager
    async def observe_admission(session_id):
        entered.set()
        async with admit_delete(session_id):
            yield

    monkeypatch.setattr(deletion, "_admit_delete", observe_admission)
    async with asyncio.TaskGroup() as requests, sessions.session_read_admission(session):
        delete = requests.create_task(client.put(f"/api/v1/sessions/{session}/threads/{child}/deletion", json={
            "operation_id": create_prefixed_id("op"),
            "expected_session_node_revision": selection.session_node_revision,
            "expected_thread_catalog_revision": selection.thread_catalog_revision,
        }))
        await asyncio.wait_for(entered.wait(), 5)
        assert not delete.done()
        other = await asyncio.wait_for(client.post("/api/v1/sessions", json={"title": "另一个会话仍可创建"}), 5)
        assert other.raise_for_status().json()["data"]["session_id"] != session
        assert not delete.done()
        assert sessions.path_resolver.resolve_thread_node(session, child).is_dir()
    result = delete.result().raise_for_status().json()["data"]
    assert result["state"] == "deleting"


async def test_exact_delete_recovers_and_replays_original_receipt(deletion_case, monkeypatch):
    container, client, session, child, sibling = deletion_case
    sessions = container.session_service
    jobs = container.job_service
    resolver = sessions.path_resolver
    path = resolver.resolve_thread_node(session, child)
    sibling_path = resolver.resolve_thread_node(session, sibling)
    main = await sessions.resolve_main_thread(session)
    main_path = resolver.resolve_thread_node(session, main)
    streams = container.message_stream_store
    target_turn, sibling_turn = (create_prefixed_id("turn") for _ in range(2))
    target_stream = await streams.open(session_id=session, thread_id=child, turn_id=target_turn)
    sibling_stream = await streams.open(session_id=session, thread_id=sibling, turn_id=sibling_turn)
    target_notice = f"activity:{target_stream.turn_stream_id}:failure"
    sibling_notice = f"activity:{sibling_stream.turn_stream_id}:failure"
    notice_scope = {"notice_ids": [target_notice, sibling_notice]}
    notice_path = f"/api/v1/sessions/{session}/threads"
    for thread, stream, notice in ((child, target_stream, target_notice), (sibling, sibling_stream, sibling_notice)):
        activity = ActivityRuntime(stream, ActivityHandlerRegistry())
        await activity.started(activity_id="failure", kind="resource.operation")
        await activity.failed(activity_id="failure", kind="resource.operation", summary="验证确认的 Thread 归属")
        response = await client.put(f"{notice_path}/{thread}/status-notices/acknowledged", json=notice_scope)
        assert response.raise_for_status().json()["data"]["acknowledged_ids"] == [notice]
    # 旧流有物理过程文件，验证部分删除失败时的重入。
    for writer in (target_stream, sibling_stream):
        await seed_legacy_stream(streams, writer.turn_stream_id)
    target_files = streams._process_paths(session, target_stream.turn_stream_id)
    sibling_files = streams._process_paths(session, sibling_stream.turn_stream_id)
    assert any(path.is_file() for path in target_files)
    assert any(path.is_file() for path in sibling_files)
    descendant = await sessions.create(SessionCreateRequest(title="导航后代", folder_id=session))
    descendant_path = resolver.resolve_session_node(descendant.session_id)
    async def delay_model(_input):
        return QueuedModelWait(60)

    monkeypatch.setattr(jobs, "_model_queue_wait", delay_model)
    submissions = {}
    for thread_id in (child, sibling, child):
        accepted_input = (await client.post(f"/api/v1/sessions/{session}/threads/{thread_id}/messages", json={
            "operation_id": create_prefixed_id("op"),
            "message": {"role": "user", "content": "尚未装载为 Job"},
            "run": {},
        })).raise_for_status().json()["data"]
        assert accepted_input["disposition"] == "queued" and accepted_input["job_id"] is None
        submissions[thread_id] = accepted_input["operation_id"]
    queue_route = f"/api/v1/sessions/{session}/pending-requests"

    async def pending(thread_id=None):
        response = await client.get(queue_route, params={"thread_id": thread_id} if thread_id else None)
        return response.raise_for_status().json()["data"]

    old_queue = await pending()
    old_sibling = await pending(sibling)
    child_queue = await pending(child)
    assert child_queue["thread_revision"] > old_sibling["thread_revision"]
    selection = await sessions.thread_selection(session, child)
    request = {
        "operation_id": create_prefixed_id("op"),
        "expected_session_node_revision": selection.session_node_revision,
        "expected_thread_catalog_revision": selection.thread_catalog_revision,
    }
    deletion = container.thread_deletion
    original_cleanup = deletion._cleanup
    started = asyncio.Event()
    release = asyncio.Event()

    async def stalled_cleanup(session_id: str, thread_id: str) -> None:
        assert (session_id, thread_id) == (session, child)
        started.set()
        await release.wait()
        await original_cleanup(session_id, thread_id)

    async def submit(thread: str, payload: dict):
        response = await client.put(f"/api/v1/sessions/{session}/threads/{thread}/deletion", json=payload)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    async def read_receipt(thread: str, operation_id: str, **kwargs):
        return await client.get(f"/api/v1/sessions/{session}/threads/{thread}/deletion",
                                params={"operation_id": operation_id}, **kwargs)

    monkeypatch.setattr(deletion, "_cleanup", stalled_cleanup)
    route = f"/api/v1/sessions/{session}/threads/{child}/selection"
    refused = await submit(main, {**request, "operation_id": create_prefixed_id("op")})
    assert refused["error_code"] == "main_thread"
    replayed = await read_receipt(main, refused["operation_id"])
    assert replayed.status_code == 200
    assert replayed.json()["data"] == refused
    assert (await read_receipt(child, refused["operation_id"])).status_code == 409
    hidden = await read_receipt(main, refused["operation_id"], headers={"X-Backyard-Navigation-Actor": "user:peer"})
    assert hidden.status_code == 200 and hidden.json()["data"] is None
    unknown = await read_receipt(main, create_prefixed_id("op"))
    assert unknown.status_code == 200 and unknown.json()["data"] is None
    accepted = await submit(child, request)
    assert accepted["state"] == "deleting" and accepted["committed_revision"] == selection.thread_catalog_revision + 1
    await asyncio.wait_for(started.wait(), 5)
    assert path.is_dir()
    assert (await client.get(route)).json()["data"]["thread_delete_operation"] == accepted
    assert (await submit(child, request)) == accepted
    overlap = await submit(child, {**request, "operation_id": create_prefixed_id("op")})
    assert overlap["state"] == "rejected" and overlap["error_code"] == "thread_deletion_in_progress"
    assert overlap["committed_revision"] is None
    assert (await read_receipt(child, overlap["operation_id"])).json()["data"] == overlap
    conflict = await client.put(f"/api/v1/sessions/{session}/threads/{sibling}/deletion", json=request)
    assert conflict.status_code == 409
    assert (await _listed_child_thread_ids(client, session)) == [sibling]
    new_queue = await pending()
    assert new_queue["snapshot_version"] == old_queue["snapshot_version"] + 1
    assert {entry["thread_id"] for entry in new_queue["requests"]} == {sibling}
    assert await pending(sibling) == old_sibling
    assert (await client.get(queue_route, params={"thread_id": child})).status_code == 409

    await deletion.close()
    # 重新装配删除 owner，只从同一 SQLite 回执恢复。
    remove_process_files = streams._remove_process_files

    def remove_then_report_failure(session_id: str, stream_id: str):
        released, errors = remove_process_files(session_id, stream_id)
        assert stream_id == target_stream.turn_stream_id and not errors
        return released, [OSError("模拟消息流目录同步失败")]

    monkeypatch.setattr(streams, "_remove_process_files", remove_then_report_failure)
    resumed = ThreadDeletionService(
        sessions.path_resolver, deletion._open_control, original_cleanup, deletion._queue_revision, deletion._covering_delete,
    )
    container.thread_deletion = resumed
    await resumed.recover_thread(session, child)
    async with asyncio.timeout(8):
        while True:
            pending = (await read_receipt(child, request["operation_id"])).json()["data"]
            if pending["error_code"] == "cleanup_failed":
                break
            await asyncio.sleep(0.02)
    assert pending["state"] == "deleting"
    target_input = container.message_service.composer_receipt(session, child, submissions[child])
    assert target_input is not None and target_input.disposition == "withdrawn"
    sibling_input = container.message_service.composer_receipt(session, sibling, submissions[sibling])
    assert sibling_input is not None and sibling_input.disposition == "queued"
    activities = streams._stream_index(session)
    unfinished = activities.stream(target_stream.turn_stream_id)
    assert unfinished is not None and unfinished.expired
    assert path.is_dir()

    monkeypatch.setattr(streams, "_remove_process_files", remove_process_files)
    assert (await submit(child, request)) == pending
    async with asyncio.timeout(8):
        while True:
            response = await client.get(route)
            assert response.status_code == 200, response.text
            completed = response.json()["data"]["thread_delete_operation"]
            if completed["state"] == "completed":
                break
            await asyncio.sleep(0.02)
    assert completed["error_detail"] is None, completed
    assert completed["operation_id"] == request["operation_id"]
    assert completed["committed_revision"] == accepted["committed_revision"]
    assert completed["receipt_revision"] > accepted["receipt_revision"]
    assert (await submit(child, request)) == completed
    assert (await read_receipt(child, request["operation_id"])).json()["data"] == completed
    assert all(not path.exists() for path in target_files)
    assert any(path.is_file() for path in sibling_files)
    assert activities.stream(target_stream.turn_stream_id) is None
    assert activities.stream(sibling_stream.turn_stream_id) is not None
    assert streams._read_index(session) == {sibling: {sibling_turn: sibling_stream.turn_stream_id}}
    assert not path.exists() and sibling_path.is_dir() and main_path.is_dir()
    removed = await client.post(f"{notice_path}/{child}/status-notices/state", json=notice_scope)
    assert removed.status_code == 409
    remaining = await client.post(f"{notice_path}/{sibling}/status-notices/state", json=notice_scope)
    assert remaining.raise_for_status().json()["data"]["acknowledged_ids"] == [sibling_notice]
    assert descendant_path.is_dir() and resolver.get_node(descendant.session_id).parent_node_id == session
    sibling_ran = asyncio.Event()

    async def run_sibling(job):
        assert job.thread_id == sibling
        sibling_ran.set()
        return "继续执行原兄弟队列"

    monkeypatch.setattr(jobs, "_model_queue_wait", None)
    monkeypatch.setattr(jobs._job_executor, "run", run_sibling)
    with workspace_context(container.workspace_id, container.workspace_root, session_catalog=container.session_catalog):
        try:
            await jobs.dispatch_composer_input(session, sibling)
            await asyncio.wait_for(sibling_ran.wait(), 5)
        finally:
            await jobs.shutdown()


@pytest.fixture
async def running_team(deletion_case, bundled_workspace_team):
    bundled_workspace_team(Path(os.environ["BACKYARD_HOME"]))
    container = deletion_case[0]
    transition = container.team_lifecycle.start(lambda: None)
    assert transition is not None
    try:
        await transition
        assert container.team_lifecycle.ready is not None, container.team_plugin_status()
        yield container.team_plugin.fanout
    finally:
        await container.team_lifecycle.stop()


async def test_shared_fork_delete_confirms_and_drains_descendant_before_source(deletion_case, monkeypatch, running_team):
    container, client, session, source, dependent = deletion_case
    sessions = container.session_service
    resolver = sessions.path_resolver
    paths = {thread: resolver.resolve_thread_node(session, thread) for thread in (source, dependent)}
    main = await sessions.resolve_main_thread(session)
    main_path = resolver.resolve_thread_node(session, main)
    deletion = container.thread_deletion
    team = container.team_service
    fanout = running_team
    requester = {"requester_session_id": session, "requester_thread_id": main}
    try:
        board = await team.create_team(**requester, name="引用树团队")
        assignments = {}
        for thread_id in (source, dependent):
            await team.change_membership(session_id=session, team_id=board.team_id, child_thread_id=thread_id, join=True)
            assigned = await team.assign_task(
                **requester, team_id=board.team_id, assignee_thread_id=thread_id, title="引用树任务",
                description="删除后按原回执结算", phase="test", cycle=1, depends_on_task_ids=[], start_assignee=False,
            )
            assignments[thread_id] = assigned.task.task_id
    finally:
        await fanout.stop()

    # 只给此装具接入已发布引用边。冻结前缀的实际存储和读取由 Rollout 场景验证。
    with deletion._open_control(session, False) as control:
        control.connection.execute(
            "UPDATE thread_creation_records SET fork_completion_json=? WHERE child_thread_id=?",
            (json.dumps({"shared_prefix": {"source_thread_id": source, "has_dependencies": True}}), dependent),
        )
    selection = await sessions.thread_selection(session, source)
    revisions = {
        "expected_session_node_revision": selection.session_node_revision,
        "expected_thread_catalog_revision": selection.thread_catalog_revision,
    }

    def route(thread_id):
        return f"/api/v1/sessions/{session}/threads/{thread_id}/deletion"

    async def delete(thread, **arguments):
        return (await client.put(route(thread), json={
            **revisions, "operation_id": create_prefixed_id("op"), **arguments,
        })).raise_for_status().json()["data"]

    async def read(thread, operation):
        return (await client.get(route(thread), params={
            "operation_id": operation,
        })).raise_for_status().json()["data"]

    preview = await delete(source)
    assert preview["state"] == "confirmation_required"
    assert [(node["thread_id"], node["parent_thread_id"]) for node in preview["impact_tree"]] == [
        (source, None), (dependent, source),
    ]
    assert await read(source, preview["operation_id"]) == preview
    assert all(path.is_dir() for path in paths.values())
    assert set(await _listed_child_thread_ids(client, session)) == {source, dependent}

    cleanup = deletion._cleanup
    child_started, release_child, root_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    attempted = []
    released = []
    request_thread = threading.get_ident()
    attachments = container.attachment_blob_store
    release_references = attachments.release_thread_references

    def release_in_worker(session_id, thread_id):
        assert threading.get_ident() != request_thread
        release_references(session_id, thread_id)
        released.append(thread_id)

    monkeypatch.setattr(attachments, "release_thread_references", release_in_worker)

    async def fail_first_root(session_id, thread_id):
        attempted.append(thread_id)
        if thread_id == dependent:
            child_started.set()
            await release_child.wait()
        else:
            assert not paths[dependent].exists()
            root_started.set()
            raise OSError("验证冻结范围恢复")
        await cleanup(session_id, thread_id)

    monkeypatch.setattr(deletion, "_cleanup", fail_first_root)
    confirmed = await delete(source, preview_operation_id=preview["operation_id"])
    assert confirmed["state"] == "deleting"
    assert (await _listed_child_thread_ids(client, session)) == []
    try:
        await asyncio.wait_for(child_started.wait(), 8)
        assert all(path.is_dir() for path in paths.values())
        overlap = await delete(dependent)
        assert overlap["error_code"] == "thread_deletion_in_progress"
    finally:
        release_child.set()
    await asyncio.wait_for(root_started.wait(), 8)
    with deletion._open_control(session, True) as control:
        assert activity.current_activity(control, source, settling=True) is None
        with pytest.raises(KeyError, match="已删除"):
            activity.current_activity(control, dependent, settling=True)
    async with asyncio.timeout(8):
        while (await read(source, confirmed["operation_id"]))["error_code"] != "cleanup_failed":
            await asyncio.sleep(0.02)
    assert attempted == [dependent, source]

    await deletion.close()
    resumed = ThreadDeletionService(
        sessions.path_resolver, deletion._open_control, cleanup, deletion._queue_revision, deletion._covering_delete,
    )
    container.thread_deletion = resumed
    await resumed.recover_thread(session, source)
    async with asyncio.timeout(8):
        while (await read(source, confirmed["operation_id"]))["state"] != "completed":
            await asyncio.sleep(0.02)
    assert all(not path.exists() for path in paths.values()) and main_path.is_dir()
    assert released == [dependent, source]
    await fanout.start()
    try:
        async with asyncio.timeout(8):
            while True:
                settled = await team.get_board(**requester, team_id=board.team_id)
                if {member.thread_id for member in settled.members} == {main}:
                    break
                await asyncio.sleep(0.02)
        assert {task.task_id: task.status for task in settled.tasks} == {
            task_id: "cancelled" for task_id in assignments.values()
        }
        assert {
            event.payload["thread_id"]: (event.payload["delete_operation_id"], event.payload["cancelled_task_ids"])
            for event in settled.recent_events if event.type == "member.left"
        } == {thread_id: (confirmed["operation_id"], [task_id]) for thread_id, task_id in assignments.items()}
    finally:
        await fanout.stop()


async def test_source_delete_settles_unpublished_shared_fork(deletion_case, monkeypatch):
    container, client, session, source, sibling = deletion_case
    sessions = container.session_service
    deletion = container.thread_deletion
    source_path = sessions.path_resolver.resolve_thread_node(session, source)

    def prepare(control, key, parent, mode):
        return control.create_or_get_thread_creation_record(
            idempotency_key=key, initial_state="idle", preimage_hash=key, purpose="fork",
            graph_binding=json.dumps(asdict(DEEP_AGENT_GRAPH_BINDING), sort_keys=True, separators=(",", ":")),
            capability_profile=json.dumps(dict(DEEP_AGENT_CAPABILITY_PROFILE), sort_keys=True, separators=(",", ":")),
            request_intent_json=json.dumps({
                "source_session_id": session, "source_thread_id": parent, "storage_mode": mode,
            }, sort_keys=True, separators=(",", ":")),
        )

    cleanup = deletion._cleanup
    closing_source, release = asyncio.Event(), asyncio.Event()

    async def wait_before_cleanup(session_id, thread_id):
        closing_source.set()
        await release.wait()
        await cleanup(session_id, thread_id)

    monkeypatch.setattr(deletion, "_cleanup", wait_before_cleanup)
    with deletion._open_control(session, False) as control:
        fork = prepare(control, "delete-shared-source", source, "shared_prefix")
    selection = await sessions.thread_selection(session, source)
    route = f"/api/v1/sessions/{session}/threads/{source}/deletion"
    operation_id = create_prefixed_id("op")
    response = await client.put(route, json={
        "operation_id": operation_id,
        "expected_session_node_revision": selection.session_node_revision,
        "expected_thread_catalog_revision": selection.thread_catalog_revision,
    })
    assert response.raise_for_status().json()["data"]["state"] == "deleting"
    try:
        await asyncio.wait_for(closing_source.wait(), 8)
        # 启动恢复先于删除 worker 重启。原目录删除决定该操作的结算归属。
        assert deletion.recovery_state(session, source) == "deleting"
        with deletion._open_control(session, False) as control:
            assert control.get_thread_creation_record(fork.thread_creation_idempotency_key) == fork
            other = prepare(control, "delete-shared-unrelated", sibling, "shared_prefix")
            detached = prepare(control, "delete-shared-detached", source, "detached")
    finally:
        release.set()

    async with asyncio.timeout(8):
        while True:
            receipt = (await client.get(route, params={
                "operation_id": operation_id,
            })).raise_for_status().json()["data"]
            if receipt["state"] == "completed":
                break
            await asyncio.sleep(0.02)
    assert not source_path.exists()
    with deletion._open_control(session, False) as control:
        aborted = prepare(control, "delete-shared-source", source, "shared_prefix")
        assert aborted.child_thread_id == fork.child_thread_id
        assert (aborted.state, aborted.abort_reason) == ("aborted", "thread_deleted")
        assert deletion.recovery_state(session, aborted.child_thread_id) == "aborted"
        assert control.get_thread_creation_record(other.thread_creation_idempotency_key) == other
        assert control.get_thread_creation_record(detached.thread_creation_idempotency_key) == detached
        with pytest.raises(RuntimeError, match="thread_deleted"):
            prepare(control, "delete-shared-too-late", source, "shared_prefix")
        with pytest.raises(KeyError):
            control.get_thread_creation_record("delete-shared-too-late")


@pytest.mark.parametrize("recover", [False, True], ids=["live", "recover-without-notification"])
async def test_delete_completes_before_team_settles_original_member(deletion_case, monkeypatch, recover, running_team):
    container, client, session, child, sibling = deletion_case
    sessions = container.session_service
    main = await sessions.resolve_main_thread(session)
    team = container.team_service
    fanout = running_team
    try:
        requester = {"requester_session_id": session, "requester_thread_id": main}
        board = await team.create_team(**requester, name="删除资格测试")
        await team.change_membership(session_id=session, team_id=board.team_id, child_thread_id=child, join=True)
        await team.change_membership(session_id=session, team_id=board.team_id, child_thread_id=sibling, join=True)
        assignment = {
            **requester, "team_id": board.team_id, "assignee_thread_id": child, "title": "未结工作",
            "description": "等待原负责人", "phase": "test", "cycle": 1, "depends_on_task_ids": [],
            "start_assignee": False,
        }
        work = await team.assign_task(**assignment)
        sibling_work = await team.assign_task(**{**assignment, "assignee_thread_id": sibling})
        selection = await sessions.thread_selection(session, child)
        operation_id = create_prefixed_id("op")
        route = f"/api/v1/sessions/{session}/threads/{child}/deletion"
        deletion = container.thread_deletion
        if recover:
            await fanout.stop()
        else:
            store = team._store
            commit = store.commit
            waiting_to_register = asyncio.Event()
            resume_registration = asyncio.Event()

            async def delay_assignment(board, event, *, wakeup=None):
                if event.type == "task.assigned":
                    waiting_to_register.set()
                    await resume_registration.wait()
                return await commit(board, event, wakeup=wakeup)

            monkeypatch.setattr(store, "commit", delay_assignment)
            pending = asyncio.create_task(team.assign_task(**{**assignment, "start_assignee": True}))
            await asyncio.wait_for(waiting_to_register.wait(), 5)

        # 团队 owner 的 holder 被占用时，删除仍须提交并完成物理收尾。
        async with fanout._holder.lock_for(session):
            try:
                with monkeypatch.context() as listeners:
                    if recover:
                        # 模拟进程在目录提交后丢失内存通知。恢复只依赖 SQLite 中的原操作。
                        listeners.setattr(deletion, "_commit_listeners", [])
                    accepted = (await client.put(route, json={
                        "operation_id": operation_id, "expected_session_node_revision": selection.session_node_revision,
                        "expected_thread_catalog_revision": selection.thread_catalog_revision,
                    })).raise_for_status().json()["data"]
                assert accepted["state"] == "deleting"
                async with asyncio.timeout(8):
                    while True:
                        receipt = (await client.get(route, params={"operation_id": operation_id})).raise_for_status().json()["data"]
                        assert receipt["error_code"] is None
                        if receipt["state"] == "completed":
                            break
                        await asyncio.sleep(0.02)
                current = await team.get_board(**requester, team_id=board.team_id)
                assert any(member.thread_id == child for member in current.members)
                assert (await _listed_child_thread_ids(client, session)) == [sibling]
            finally:
                if not recover:
                    resume_registration.set()
                    with pytest.raises(SessionArchiveConflictError, match="Thread 已删除"):
                        await pending

        if recover:
            await fanout.start()
        async with asyncio.timeout(8):
            while True:
                current = await team.get_board(**requester, team_id=board.team_id)
                if all(member.thread_id != child for member in current.members):
                    break
                await asyncio.sleep(0.02)
        assert {member.thread_id for member in current.members} == {main, sibling}
        assert {task.task_id: task.status for task in current.tasks} == {
            work.task.task_id: "cancelled", sibling_work.task.task_id: "in_progress",
        }
        await fanout.reconcile(session)
        task_source, = (snapshot for snapshot in fanout.capture_sources(session, main).snapshots if snapshot.facet == "tasks")
        projected_board, = json.loads(team_guidance_content(task_source.payload))["tasks"]
        assert projected_board["version"] == current.version
        assert {task["task_id"]: task["status"] for task in projected_board["tasks"]} == {
            work.task.task_id: "cancelled", sibling_work.task.task_id: "in_progress",
        }
        assert [event.payload for event in current.recent_events if event.type == "member.left"] == [{
            "thread_id": child, "delete_operation_id": operation_id, "cancelled_task_ids": [work.task.task_id],
        }]
        assert (await client.get(route, params={"operation_id": operation_id})).raise_for_status().json()["data"] == receipt
    finally:
        await fanout.stop()


@pytest.mark.parametrize("notification", ["directory", "receipt"])
async def test_notification_failure_does_not_interrupt_committed_deletion(
    deletion_case, monkeypatch, caplog, notification,
):
    container, client, session, child, sibling = deletion_case
    sessions = container.session_service
    child_path = sessions.path_resolver.resolve_thread_node(session, child)
    operation = create_prefixed_id("op")
    reason = f"模拟 {notification} 通知失败"
    if notification == "directory":
        def fail_directory(_path, *, affected):
            assert affected == (child,)
            raise OSError(reason)

        monkeypatch.setattr(SessionControlStore, "notify_thread_directory_change", staticmethod(fail_directory))
    else:
        notify = SessionControlStore.notify_change

        def fail_receipt(path, *, thread_id=None, topic=None, affected=None):
            if thread_id == child and topic is None:
                raise OSError(reason)
            notify(path, thread_id=thread_id, topic=topic, affected=affected)

        monkeypatch.setattr(SessionControlStore, "notify_change", staticmethod(fail_receipt))

    selection = await sessions.thread_selection(session, child)
    route = f"/api/v1/sessions/{session}/threads/{child}/deletion"
    response = (await client.put(route, json={
        "operation_id": operation, "expected_session_node_revision": selection.session_node_revision,
        "expected_thread_catalog_revision": selection.thread_catalog_revision,
    })).raise_for_status()
    assert response.json()["data"]["state"] == "deleting"
    async with asyncio.timeout(8):
        while True:
            receipt = (await client.get(route, params={"operation_id": operation})).raise_for_status().json()["data"]
            assert receipt["error_code"] is None
            if receipt["state"] == "completed":
                break
            await asyncio.sleep(0.02)
    assert reason in caplog.text and operation in caplog.text
    assert not child_path.exists()
    assert (await _listed_child_thread_ids(client, session)) == [sibling]


@pytest.mark.parametrize("child_first, fail_parent", [(True, False), (False, False), (True, True)],
                         ids=["child-first", "parent-first", "parent-repair"])
async def test_parent_and_child_delete_follow_committed_order(deletion_case, monkeypatch, child_first, fail_parent):
    container, client, session, child, _ = deletion_case
    sessions = container.session_service
    resolver = sessions.path_resolver
    source = resolver.resolve_session_node(session)
    selection = await sessions.thread_selection(session, child)
    child_operation = {
        "operation_id": create_prefixed_id("op"),
        "expected_session_node_revision": selection.session_node_revision,
        "expected_thread_catalog_revision": selection.thread_catalog_revision,
    }
    parent_operation = create_prefixed_id("op")
    route = f"/api/v1/sessions/{session}/threads/{child}/deletion"
    absent_path = f"/api/v1/sessions/{session}/threads/{create_prefixed_id('thr')}/deletion"
    unknown = await client.get(absent_path, params={"operation_id": child_operation["operation_id"]})
    assert unknown.raise_for_status().json()["data"] is None
    deletion = container.thread_deletion
    original_cleanup = deletion._cleanup
    original_drain = deletion.drain_for_session_delete
    child_draining = asyncio.Event()
    parent_draining = asyncio.Event()
    proceed = asyncio.Event()

    async def pause_child(session_id, thread_id):
        assert child_first and (session_id, thread_id) == (session, child)
        child_draining.set()
        await proceed.wait()
        await original_cleanup(session_id, thread_id)

    async def observe_parent(session_id):
        assert session_id == session
        parent_draining.set()
        if not child_first or fail_parent:
            await proceed.wait()
        if fail_parent:
            raise PermissionError("测试注入父会话收尾失败")
        await original_drain(session_id)

    monkeypatch.setattr(deletion, "_cleanup", pause_child)
    resolver.bind_thread_deletion_drain(observe_parent)
    try:
        if child_first:
            accepted = await client.put(route, json=child_operation)
            assert accepted.status_code == 200 and accepted.json()["data"]["state"] == "deleting", accepted.text
            await asyncio.wait_for(child_draining.wait(), 5)
        parent = await client.post("/api/v1/session-catalog/operations:enqueue", json={"intents": [{
            "client_operation_id": parent_operation, "client_sequence": 2, "kind": "delete_session",
            "target_node_id": session, "base_catalog_revision": resolver.revision,
        }]})
        assert parent.status_code == 202, parent.text
        await asyncio.wait_for(parent_draining.wait(), 5)
        assert source.is_dir()
        replay = await client.put(route, json=child_operation)
        assert replay.status_code == 200, replay.text
        data = replay.json()["data"]
        assert data["state"] == "parent_deletion" and data["parent_operation_id"] == parent_operation
        assert data["parent_settlement"] == "pending"
        proceed.set()
        if fail_parent:
            async with asyncio.timeout(8):
                while True:
                    response = await client.get(route, params={"operation_id": child_operation["operation_id"]})
                    failed = response.raise_for_status().json()["data"]
                    if failed["parent_settlement"] == "repair_required":
                        break
                    await asyncio.sleep(0.02)
            assert failed["parent_receipt_revision"] > data["parent_receipt_revision"]
            assert failed["error_code"] == "delete_settlement_repair_required"
            assert "PermissionError" in failed["error_detail"]
            assert source.is_dir()
            resolver.bind_thread_deletion_drain(original_drain)
            await container.session_catalog_service.recover_pending_subtree_deletes()
        async with asyncio.timeout(8):
            while True:
                response = await client.get("/api/v1/session-catalog/operations", params={"operation_id": parent_operation})
                assert response.status_code == 200, response.text
                parent_receipt = response.json()["data"]["items"][0]
                assert parent_receipt["settlement"] != "repair_required", parent_receipt
                if parent_receipt["settlement"] == "settled":
                    break
                await asyncio.sleep(0.02)
        assert not source.exists()
        replay = await client.put(route, json=child_operation)
        settled = replay.raise_for_status().json()["data"]
        assert settled["state"] == "parent_deletion" and settled["parent_operation_id"] == parent_operation
        assert settled["parent_settlement"] == parent_receipt["settlement"] == "settled"
        assert settled["parent_receipt_revision"] == parent_receipt["receipt_revision"] > data["parent_receipt_revision"]
    finally:
        proceed.set()
        resolver.bind_thread_deletion_drain(original_drain)


@pytest.mark.parametrize("parent_committed", [False, True], ids=["independent", "parent-resumes"])
async def test_startup_settles_persisted_input_before_removing_child_history(deletion_case, monkeypatch, parent_committed):
    container, client, session, child, sibling = deletion_case
    sessions = container.session_service
    resolver = sessions.path_resolver
    directory = resolver.resolve_session_node(session)
    child_directory = resolver.resolve_thread_node(session, child)
    root = f"/api/v1/sessions/{session}/threads"
    submissions = {}

    async def delay_model(_input):
        return QueuedModelWait(60)

    async with WorkspaceLifespan(container):
        monkeypatch.setattr(container.job_service, "_model_queue_wait", delay_model)
        for thread_id in (child, sibling):
            operation_id = create_prefixed_id("op")
            receipt = (await client.post(f"{root}/{thread_id}/messages", json={
                "operation_id": operation_id, "message": {"role": "user", "content": "等待派发"}, "run": {},
            })).raise_for_status().json()["data"]
            assert receipt["disposition"] == "queued" and receipt["job_id"] is None
            submissions[thread_id] = operation_id

        never_finish = asyncio.Event()
        child_cleanup_started = asyncio.Event()
        parent_cleanup_started = asyncio.Event()

        async def pause_child(_session, _thread):
            child_cleanup_started.set()
            await never_finish.wait()

        async def pause_parent(_session):
            parent_cleanup_started.set()
            await never_finish.wait()

        monkeypatch.setattr(container.thread_deletion, "_cleanup", pause_child)
        selection = await sessions.thread_selection(session, child)
        deletion = create_prefixed_id("op")
        accepted = (await client.put(f"{root}/{child}/deletion", json={
            "operation_id": deletion, "expected_session_node_revision": selection.session_node_revision,
            "expected_thread_catalog_revision": selection.thread_catalog_revision,
        })).raise_for_status().json()["data"]
        assert accepted["state"] == "deleting"
        await asyncio.wait_for(child_cleanup_started.wait(), 5)
        if parent_committed:
            monkeypatch.setattr(resolver._delete_service, "_drain_thread_deletions", pause_parent)
            parent_operation = create_prefixed_id("op")
            (await client.post("/api/v1/session-catalog/operations:enqueue", json={"intents": [{
                "client_operation_id": parent_operation, "client_sequence": 2, "kind": "delete_session",
                "target_node_id": session, "base_catalog_revision": resolver.revision,
            }]})).raise_for_status()
            await asyncio.wait_for(parent_cleanup_started.wait(), 5)
            assert resolver.get_node(session).state == "deleting"
    assert child_directory.is_dir()
    original = container.message_service.composer_receipt(session, child, submissions[child])
    assert original is not None and original.disposition == "queued"

    mounts = MountedWorkspaceRegistry([MountedWorkspace(container.workspace_id, container.workspace_root)])
    drained_parent = asyncio.Event()
    removed_child = asyncio.Event()
    sibling_started = asyncio.Event()
    with WorkspaceContainerRegistry(mounted_workspaces=mounts, project_root=Path.cwd()) as registry:
        resumed = registry.get(container.workspace_id)
        finish_history = resumed.checkpointer.delete_thread_history
        drain = resumed.job_service.drain_preparations

        async def observe_preparations(session_ids=None, *, thread_id=None):
            await drain(session_ids, thread_id=thread_id)
            if session_ids == [session] and thread_id is None:
                drained_parent.set()

        async def finish_child_history(session_id, thread_id):
            assert (session_id, thread_id) == (session, child)
            if parent_committed:
                assert drained_parent.is_set()
            settled = resumed.message_service.composer_receipt(session, child, submissions[child])
            assert settled is not None and settled.disposition == "withdrawn"
            await finish_history(session_id, thread_id)
            removed_child.set()

        async def run_sibling(job):
            assert not parent_committed and (job.session_id, job.thread_id) == (session, sibling)
            sibling_started.set()
            return "兄弟 Thread 原队列已派发"

        monkeypatch.setattr(resumed.job_service, "drain_preparations", observe_preparations)
        monkeypatch.setattr(resumed.checkpointer, "delete_thread_history", finish_child_history)
        monkeypatch.setattr(resumed.job_service._job_executor, "run", run_sibling)
        monkeypatch.setattr(resumed.job_service, "_model_queue_wait", None)
        async with WorkspaceLifespan(resumed):
            await asyncio.wait_for(removed_child.wait(), 8)
            if parent_committed:
                assert not directory.exists() and not sibling_started.is_set()
            else:
                identity = (client.headers["X-Backyard-Gateway-Id"], client.headers["X-Backyard-Navigation-Actor"], deletion)
                async with asyncio.timeout(5):
                    while True:
                        recovered = await resumed.thread_deletion.read(session, child, identity)
                        assert recovered is not None and recovered.error_code is None
                        if recovered.state == "completed":
                            break
                        await asyncio.sleep(0.02)
                assert not child_directory.exists()
                with workspace_context(resumed.workspace_id, resumed.workspace_root, session_catalog=resumed.session_catalog):
                    await resumed.job_service.dispatch_composer_input(session, sibling)
                    await asyncio.wait_for(sibling_started.wait(), 5)


async def test_thread_delete_drains_composer_preparation_while_sibling_executes(deletion_case, monkeypatch):
    container, client, session, child, sibling = deletion_case
    jobs = container.job_service
    sessions = container.session_service
    child_path = sessions.path_resolver.resolve_thread_node(session, child)
    selection = await sessions.thread_selection(session, child)
    root = f"/api/v1/sessions/{session}/threads"
    child_input = {"message": {"role": "user", "content": "目标的待准备消息"}, "run": {},
                   "operation_id": create_prefixed_id("op")}
    deletion = {"operation_id": create_prefixed_id("op"),
                "expected_session_node_revision": selection.session_node_revision,
                "expected_thread_catalog_revision": selection.thread_catalog_revision}
    preparing = asyncio.Event()
    draining = asyncio.Event()
    allow_prepare = asyncio.Event()
    sibling_started = asyncio.Event()
    prepare = container.message_service.prepare_user_input
    drain = jobs.drain_preparations

    async def hold_target_prepare(session_id, message, *, thread_id):
        if (session_id, thread_id) == (session, child):
            preparing.set()
            await allow_prepare.wait()
        return await prepare(session_id, message, thread_id=thread_id)

    async def observe_job_drain(session_ids=None, *, thread_id=None):
        if session_ids == [session] and thread_id == child:
            draining.set()
        return await drain(session_ids, thread_id=thread_id)

    async def run_sibling(job):
        assert (job.session_id, job.thread_id) == (session, sibling)
        sibling_started.set()
        return "已完成兄弟 Thread 的执行"

    monkeypatch.setattr(container.message_service, "prepare_user_input", hold_target_prepare)
    monkeypatch.setattr(jobs, "drain_preparations", observe_job_drain)
    # 只换模型执行边界，保留真实 Composer、SQLite 队列及派发。
    monkeypatch.setattr(jobs, "_model_queue_wait", None)
    monkeypatch.setattr(jobs._job_executor, "run", run_sibling)
    submit = asyncio.create_task(client.post(f"{root}/{child}/messages", json=child_input))
    try:
        await asyncio.wait_for(preparing.wait(), 5)
        accepted = await client.put(f"{root}/{child}/deletion", json=deletion)
        assert accepted.status_code == 200 and accepted.json()["data"]["state"] == "deleting", accepted.text
        await asyncio.wait_for(draining.wait(), 5)
        assert not submit.done() and child_path.is_dir()
        sibling_submission = await asyncio.wait_for(client.post(f"{root}/{sibling}/messages", json={
            **child_input, "operation_id": create_prefixed_id("op"),
            "message": {"role": "user", "content": "兄弟 Thread 仍可执行"},
        }), 5)
        assert sibling_submission.status_code == 200, sibling_submission.text
        await asyncio.wait_for(sibling_started.wait(), 5)
        assert child_path.is_dir()
        assert sibling_submission.json()["data"]["thread_id"] == sibling
        allow_prepare.set()
        refused = await asyncio.wait_for(submit, 5)
        assert refused.status_code == 409 and "thread_delet" in refused.text, refused.text
        async with asyncio.timeout(8):
            while True:
                receipt = (await client.get(f"{root}/{child}/deletion", params={
                    "operation_id": deletion["operation_id"],
                })).raise_for_status().json()["data"]
                assert receipt["error_code"] is None, receipt
                if receipt["state"] == "completed":
                    break
                await asyncio.sleep(0.02)
        assert not child_path.exists()
    finally:
        allow_prepare.set()
        await asyncio.gather(submit, return_exceptions=True)
        await jobs.shutdown()


@pytest.mark.parametrize("paused", [False, True])
async def test_thread_delete_drains_checkpoint_and_rejects_late_graph_write(deletion_case, monkeypatch, paused):
    container, client, session, child, sibling = deletion_case
    jobs, saver = container.job_service, container.checkpointer
    sessions = container.session_service
    child_path = sessions.path_resolver.resolve_thread_node(session, child)
    root = f"/api/v1/sessions/{session}/threads/{child}"
    owner = MutationIntentOwner(session, child)
    config = build_checkpoint_config(child)
    checkpoint = empty_checkpoint()
    blocked, release = threading.Event(), threading.Event()
    cancelled = asyncio.Event()
    inherited = asyncio.get_running_loop().create_future()
    starts = []

    def hold_writer():
        blocked.set()
        assert release.wait(15)

    async def run_graph(job):
        starts.append(job.message)
        assert (job.session_id, job.thread_id) == (session, child)
        admission = saver.execution_admission_for_job(session, thread_id=child, job_id=job.job_id)
        assert admission.turn_id == job.execution_binding.turn_id
        with (session_thread_owner_scope(owner, langgraph_thread_id=child),
              execution_admission_scope(admission, langgraph_thread_id=child)):
            async with saver.execution_connections(session, child):
                await saver.active_writes().submit(hold_writer, retained=())
                saved = await saver.aput(config, checkpoint, {"source": "input"}, {})
                inherited.set_result((copy_context(), saved, admission.execution_id))
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()

    # 在删除原历史的最后边界，独立读取先前已接纳、取消时仍排队的 checkpoint。
    remove_history = saver.delete_thread_history

    async def check_before_removal(session_id, thread_id):
        assert (session_id, thread_id) == (session, child)
        with session_thread_owner_scope(owner, langgraph_thread_id=child):
            assert saver.get_tuple(config).checkpoint["id"] == checkpoint["id"]
            assert saver.runtime_execution_outcome(session, child, execution_id) == "cancelled"
        await remove_history(session_id, thread_id)

    monkeypatch.setattr(jobs, "_model_queue_wait", None)
    monkeypatch.setattr(jobs._job_executor, "run", run_graph)
    monkeypatch.setattr(saver, "delete_thread_history", check_before_removal)
    try:
        (await client.post(f"{root}/messages", json={
            "operation_id": create_prefixed_id("op"),
            "message": {"role": "user", "content": "删除时仍有未提交的检查点"}, "run": {},
        })).raise_for_status()
        context, saved, execution_id = await asyncio.wait_for(inherited, 5)
        assert await asyncio.to_thread(blocked.wait, 5)
        if paused:
            with workspace_context(container.workspace_id, container.workspace_root, session_catalog=container.session_catalog):
                pause = await jobs.control_thread_advancement(session, child, action="pause")
            assert pause.advancement_paused and pause.execution_id
            queued = (await client.post(f"{root}/messages", json={
                "operation_id": create_prefixed_id("op"),
                "message": {"role": "user", "content": "删除不能让这条输入继续执行"}, "run": {},
            })).raise_for_status().json()["data"]
            assert queued["disposition"] == "queued"
        selection = await sessions.thread_selection(session, child)
        operation = create_prefixed_id("op")
        receipt = (await client.put(f"{root}/deletion", json={
            "operation_id": operation, "expected_session_node_revision": selection.session_node_revision,
            "expected_thread_catalog_revision": selection.thread_catalog_revision,
        })).raise_for_status().json()["data"]
        assert receipt["state"] == "deleting"
        await asyncio.wait_for(cancelled.wait(), 5)
        assert child_path.is_dir()
        with container.thread_deletion._open_control(session, True) as control, pytest.raises(KeyError, match="已删除"):
            activity.current_activity(control, child)
        release.set()
        async with asyncio.timeout(8):
            while True:
                receipt = (await client.get(f"{root}/deletion", params={"operation_id": operation})).raise_for_status().json()["data"]
                assert receipt["error_code"] is None, receipt
                if receipt["state"] == "completed":
                    break
                await asyncio.sleep(0.02)
        assert not child_path.exists() and not jobs.advancement_paused(session, child)
        assert starts == ["删除时仍有未提交的检查点"]
        with container.thread_deletion._open_control(session, True) as control, pytest.raises(KeyError, match="已删除"):
            activity.current_activity(control, child, settling=True)
        # 模拟原执行内派生的异步回调，保留旧窗口和执行身份，直到删除完成才提交。
        async with saver.execution_connections(session, sibling):
            with pytest.raises(RuntimeError, match="写入窗口已经关闭"):
                await asyncio.create_task(saver.aput(saved, empty_checkpoint(), {"source": "loop"}, {}), context=context)
            assert saver.active_writes().position == 0
        assert not child_path.exists() and await _listed_child_thread_ids(client, session) == [sibling]
    finally:
        release.set()
        with workspace_context(container.workspace_id, container.workspace_root, session_catalog=container.session_catalog):
            await jobs.shutdown()


async def test_thread_delete_closes_observers_and_waits_for_finite_read(deletion_case, monkeypatch):
    container, client, session, child, sibling = deletion_case
    store = container.message_stream_store
    sessions = container.session_service
    selection = await sessions.thread_selection(session, child)
    child_path = sessions.path_resolver.resolve_thread_node(session, child)
    turn, sibling_turn = (create_prefixed_id("turn") for _ in range(2))
    target_stream = await store.open(session_id=session, thread_id=child, turn_id=turn)
    sibling_writer = await store.open(session_id=session, thread_id=sibling, turn_id=sibling_turn)
    base = f"/api/v1/sessions/{session}"
    log_route = f"{base}/llm-request-logs"
    log_owner = container.llm_request_log_reader
    records = {}
    for thread_id in (child, sibling):
        log_owner.append(session, thread_id, "agent", "deletion-check",
                         json.dumps({"session_id": session, "timestamp": 1000,
                                     "request": {"thread": thread_id}, "response": {}}).encode(),
                         logged_at=1000, model_call_ids={"deletion-check"}, message_ids=set())
        lookup = f"{base}/threads/{thread_id}/llm-request-logs/by-model-call/deletion-check"
        match = (await client.get(lookup)).raise_for_status().json()["data"]
        records[thread_id] = match["reference"]["file_name"]
    stream = f"{base}/turns/{turn}/message-stream"
    target = {"thread_id": child}
    sibling_stream = f"{base}/turns/{sibling_turn}/message-stream/snapshot"
    operation = create_prefixed_id("op")
    deletion = {"operation_id": operation, "expected_session_node_revision": selection.session_node_revision,
                "expected_thread_catalog_revision": selection.thread_catalog_revision}
    deletion_url = f"{base}/threads/{child}/deletion"
    finite_started = asyncio.Event()
    finish_finite = asyncio.Event()
    read = store.get_state

    async def hold_finite(stream_id):
        if stream_id == target_stream.turn_stream_id:
            finite_started.set()
            await finish_finite.wait()
        return await read(stream_id)

    monkeypatch.setattr(store, "get_state", hold_finite)
    finite = asyncio.create_task(client.get(f"{stream}/snapshot", params=target))
    transcript = asyncio.create_task(client.get(f"{base}/threads/{child}/transcript/events"))
    observation = asyncio.create_task(client.get(stream, params=target))
    sibling_observation = asyncio.create_task(client.get(f"{base}/threads/{sibling}/transcript/events"))
    try:
        await asyncio.wait_for(finite_started.wait(), 5)
        async with asyncio.timeout(5):
            while (len(store._subscriptions.get(target_stream.turn_stream_id, ())) != 2
                   or not store._subscriptions.get(sibling_writer.turn_stream_id)):
                await asyncio.sleep(0.01)
        accepted = (await client.put(deletion_url, json=deletion)).raise_for_status().json()["data"]
        assert accepted["state"] == "deleting"
        for subscribed in (transcript, observation):
            assert (await asyncio.wait_for(subscribed, 5)).status_code == 200
        assert not finite.done() and child_path.is_dir()
        assert (await client.get(f"{stream}/events", params=target)).status_code == 409
        assert (await client.get(f"{base}/threads/{child}/transcript/events")).status_code == 409
        sibling_read = (await client.get(sibling_stream, params={"thread_id": sibling})).raise_for_status().json()
        assert sibling_read["data"]["thread_id"] == sibling
        finish_finite.set()
        assert (await asyncio.wait_for(finite, 5)).status_code == 200
        async with asyncio.timeout(8):
            while True:
                receipt = (await client.get(deletion_url, params={"operation_id": operation})).raise_for_status().json()["data"]
                assert receipt["error_code"] is None, receipt
                if receipt["state"] == "completed":
                    break
                await asyncio.sleep(0.02)
        assert not child_path.exists()
        assert (await client.get(f"{log_route}/{records[child]}")).status_code == 404
        assert (await client.get(f"{log_route}/{records[sibling]}")).raise_for_status().json()["data"]["request"]["thread"] == sibling
        summaries = (await client.get(log_route)).raise_for_status().json()["data"]
        assert [row["file_name"] for row in summaries["items"]] == [records[sibling]]
        assert (await client.get(sibling_stream, params={"thread_id": sibling})).raise_for_status().json()["data"]["thread_id"] == sibling
        assert not sibling_observation.done() and store._subscriptions.get(sibling_writer.turn_stream_id)
    finally:
        requests = (finite, transcript, observation, sibling_observation)
        for pending in requests:
            if not pending.done():
                pending.cancel()
        await asyncio.gather(*requests, return_exceptions=True)
