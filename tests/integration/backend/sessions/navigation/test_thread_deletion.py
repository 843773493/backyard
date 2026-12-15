"""真实目录、团队和 Workspace HTTP 入口的子 Thread 删除。"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from pathlib import Path

import httpx
import pytest

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
)
from app.container import AppContainer, WorkspaceContainerRegistry
from app.core.identifier import create_prefixed_id
from app.core.mounted_workspaces import MountedWorkspace, MountedWorkspaceRegistry
from app.core.path_utils import workspace_context
from app.core.session_control_store import SessionControlStore
from app.schemas.internal_v2.session import SessionCreateRequest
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
        await sessions.thread_deletion.close()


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
    target_files = streams._process_paths(session, target_stream.turn_stream_id)
    sibling_files = streams._process_paths(session, sibling_stream.turn_stream_id)
    assert any(path.is_file() for path in target_files)
    assert any(path.is_file() for path in sibling_files)
    descendant = await sessions.create(SessionCreateRequest(title="导航后代", folder_id=session))
    descendant_path = resolver.resolve_session_node(descendant.session_id)
    async def delay_model(_input):
        return 60

    monkeypatch.setattr(jobs, "_model_retry_delay", delay_model)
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
    deletion = sessions.thread_deletion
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
    hidden = await read_receipt(main, refused["operation_id"], headers={"X-BoxTeam-Navigation-Actor": "user:peer"})
    assert hidden.status_code == 200 and hidden.json()["data"] is None
    unknown = await read_receipt(main, create_prefixed_id("op"))
    assert unknown.status_code == 200 and unknown.json()["data"] is None
    accepted = await submit(child, request)
    assert accepted["state"] == "deleting" and accepted["committed_revision"] == selection.thread_catalog_revision + 1
    await asyncio.wait_for(started.wait(), 5)
    assert path.is_dir()
    assert (await client.get(route)).json()["data"]["thread_delete_operation"] == accepted
    assert (await submit(child, request)) == accepted
    conflict = await client.put(f"/api/v1/sessions/{session}/threads/{sibling}/deletion", json=request)
    assert conflict.status_code == 409
    assert [item.thread_id for item in (await sessions.list_child_threads(session)).items] == [sibling]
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
    resumed = type(deletion)(sessions, deletion._factory, original_cleanup, deletion._participants,
                             deletion._queue_revision, deletion._covering_delete)
    sessions.bind_thread_deletion(resumed)
    await resumed.recover()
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

    monkeypatch.setattr(jobs, "_model_retry_delay", None)
    monkeypatch.setattr(jobs._job_executor, "run", run_sibling)
    with workspace_context(container.workspace_id, container.workspace_root, session_catalog=container.session_catalog):
        try:
            await jobs.dispatch_composer_input(session, sibling)
            await asyncio.wait_for(sibling_ran.wait(), 5)
        finally:
            await jobs.shutdown()


async def test_delete_settles_team_only_after_all_participants_pass(deletion_case, monkeypatch):
    container, client, session, child, sibling = deletion_case
    sessions = container.session_service
    main = await sessions.resolve_main_thread(session)
    team = container.team_service
    requester = {"requester_session_id": session, "requester_thread_id": main}
    board = await team.create_team(**requester, name="删除资格测试")
    membership = {"session_id": session, "team_id": board.team_id, "child_thread_id": child}
    await team.change_membership(**membership, join=True)
    await team.change_membership(**{**membership, "child_thread_id": sibling}, join=True)
    await team.change_membership(**{**membership, "child_thread_id": sibling}, join=False)
    assert sessions.path_resolver.resolve_thread_node(session, sibling).is_dir()

    selection = await sessions.thread_selection(session, child)
    operation = {
        "operation_id": create_prefixed_id("op"),
        "expected_session_node_revision": selection.session_node_revision,
        "expected_thread_catalog_revision": selection.thread_catalog_revision,
    }
    route = f"/api/v1/sessions/{session}/threads/{child}/deletion"

    async def submit(**changes):
        response = await client.put(route, json={**operation, **changes})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    assignment = {**requester, "team_id": board.team_id, "assignee_thread_id": child, "title": "只登记",
                  "description": "不立即派发", "phase": "test", "cycle": 1, "depends_on_task_ids": [],
                  "start_assignee": False}
    work = await team.assign_task(**assignment)
    assert work.dispatched_job_id is None
    rejected = await submit()
    assert rejected["state"] == "rejected" and work.task.task_id in rejected["error_detail"]
    assert (await sessions.thread_selection(session, child)).thread_catalog_revision == selection.thread_catalog_revision
    await team.update_task(**requester, team_id=board.team_id, task_id=work.task.task_id, status="completed", summary="结清")
    assert await submit() == rejected

    deletion = sessions.thread_deletion
    participants = deletion._participants

    def blocked(_control, session_id, thread_id, _operation_id):
        assert (session_id, thread_id) == (session, child)
        raise ValueError("另一个业务绑定仍有工作")

    monkeypatch.setattr(deletion, "_participants", (*participants, blocked))
    failed = await submit(operation_id=create_prefixed_id("op"))
    assert failed["state"] == "rejected" and failed["error_detail"] == "另一个业务绑定仍有工作"
    current = await team.get_board(**requester, team_id=board.team_id)
    assert any(member.thread_id == child for member in current.members)
    assert sessions.path_resolver.resolve_thread_node(session, child).is_dir()

    monkeypatch.setattr(deletion, "_participants", participants)
    store = team._store
    commit = store.commit
    waiting_to_register = asyncio.Event()
    resume_registration = asyncio.Event()

    async def delayed_registration(board, event, *, wakeup=None):
        if event.type == "task.assigned":
            waiting_to_register.set()
            await resume_registration.wait()
        return await commit(board, event, wakeup=wakeup)

    # 登记方已读取旧团队资格，真正提交时必须服从删除的目标准入。
    monkeypatch.setattr(store, "commit", delayed_registration)
    async with asyncio.timeout(5):
        delayed = asyncio.create_task(team.assign_task(**{**assignment, "start_assignee": True}))
        try:
            await waiting_to_register.wait()
            accepted = await submit(operation_id=create_prefixed_id("op"))
        finally:
            resume_registration.set()
        with pytest.raises(SessionArchiveConflictError, match="Thread 已删除"):
            await delayed
    assert accepted["state"] == "deleting"
    with pytest.raises(PermissionError, match="Thread 不是团队成员"):
        await team.assign_task(**assignment)
    current = await team.get_board(**requester, team_id=board.team_id)
    assert all(member.thread_id != child for member in current.members)
    assert any(task.task_id == work.task.task_id and task.status == "completed" for task in current.tasks)
    assert any(event.type == "member.left" and event.payload.get("thread_id") == child for event in current.recent_events)


@pytest.mark.parametrize("notification", ["directory", "receipt", "team"])
async def test_notification_failure_does_not_interrupt_committed_deletion(
    deletion_case, monkeypatch, caplog, notification,
):
    container, client, session, child, sibling = deletion_case
    sessions = container.session_service
    child_path = sessions.path_resolver.resolve_thread_node(session, child)
    operation = create_prefixed_id("op")
    reason = f"模拟 {notification} 通知失败"
    if notification == "directory":
        def fail_directory(_path):
            raise OSError(reason)

        monkeypatch.setattr(SessionControlStore, "notify_thread_directory_change", staticmethod(fail_directory))
    elif notification == "receipt":
        notify = SessionControlStore.notify_change

        def fail_receipt(path, *, thread_id=None, topic=None):
            if thread_id == child and topic is None:
                raise OSError(reason)
            notify(path, thread_id=thread_id, topic=topic)

        monkeypatch.setattr(SessionControlStore, "notify_change", staticmethod(fail_receipt))
    else:
        main = await sessions.resolve_main_thread(session)
        requester = {"requester_session_id": session, "requester_thread_id": main}
        team = container.team_service
        board = await team.create_team(**requester, name="通知失败资格测试")
        await team.change_membership(session_id=session, team_id=board.team_id, child_thread_id=child, join=True)
        factory = container.thread_initial_execution_service._factory

        def fail_team(_record):
            raise OSError(reason)

        monkeypatch.setattr(factory, "_collaboration_publication", fail_team)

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
    assert [item.thread_id for item in (await sessions.list_child_threads(session)).items] == [sibling]
    if notification == "team":
        current = await team.get_board(**requester, team_id=board.team_id)
        assert all(member.thread_id != child for member in current.members)
        assert any(event.payload.get("delete_operation_id") == operation for event in current.recent_events)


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
    deletion = sessions.thread_deletion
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
        return 60

    async with WorkspaceLifespan(container):
        monkeypatch.setattr(container.job_service, "_model_retry_delay", delay_model)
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

        monkeypatch.setattr(sessions.thread_deletion, "_cleanup", pause_child)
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
        monkeypatch.setattr(resumed.job_service, "_model_retry_delay", None)
        async with WorkspaceLifespan(resumed):
            await asyncio.wait_for(removed_child.wait(), 8)
            if parent_committed:
                assert not directory.exists() and not sibling_started.is_set()
            else:
                identity = (client.headers["X-BoxTeam-Gateway-Id"], client.headers["X-BoxTeam-Navigation-Actor"], deletion)
                async with asyncio.timeout(5):
                    while True:
                        recovered = await resumed.session_service.thread_deletion.read(session, child, identity)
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
    prepare = container.message_service.create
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

    monkeypatch.setattr(container.message_service, "create", hold_target_prepare)
    monkeypatch.setattr(jobs, "drain_preparations", observe_job_drain)
    # 只换模型执行边界，保留真实 Composer、SQLite 队列及派发。
    monkeypatch.setattr(jobs, "_model_retry_delay", None)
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
        assert (await client.get(sibling_stream, params={"thread_id": sibling})).raise_for_status().json()["data"]["thread_id"] == sibling
        assert not sibling_observation.done() and store._subscriptions.get(sibling_writer.turn_stream_id)
    finally:
        requests = (finite, transcript, observation, sibling_observation)
        for pending in requests:
            if not pending.done():
                pending.cancel()
        await asyncio.gather(*requests, return_exceptions=True)
