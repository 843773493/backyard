from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from app.abstractions.internal_message import PreparedInternalMessage
from app.core.job_context import (
    reset_current_model_plan_binding,
    set_current_model_plan_binding,
)
from app.core.session_control_store.collaboration_fanout import (
    CollaborationFanoutRecord,
)
from app.schemas.internal_v2.job import JobDispatchSnapshotDTO
from app.schemas.internal_v2.message import MessageRunAccepted
from app.schemas.internal_v2.team import TeamBoardDTO
from plugins.team.service import TeamCoordinationService
from plugins.team.tools import create_assign_team_task_tool, create_team_member_tool

pytestmark = pytest.mark.unit


class BoardStore:
    def __init__(self):
        self.boards = {}
        self.events = []
        self.commits = []

    @contextmanager
    def control(self, session_id, *, read_only=False):
        assert session_id == "ses_owner"
        yield self

    def collaboration_fanout_for_event(self, event_id):
        for index, event in enumerate(self.events, 1):
            if event.event_id == event_id:
                _, wakeup = self.commits[index - 1]
                frozen = event.model_dump(mode="json")
                frozen["payload"]["archive_boundary"] = [0, 0]
                return SimpleNamespace(ledger_revision=index, event_json=json.dumps(frozen),
                                       matches_wakeup=lambda candidate, frozen_wakeup=wakeup: candidate == frozen_wakeup)
        return None

    def team_member_revision(self, team_id, child_thread_id):
        for member in self.list_team_memberships():
            if (member["team_id"], member["child_thread_id"]) == (team_id, child_thread_id):
                return member["registered_revision"]
        raise PermissionError(child_thread_id)

    def list_team_memberships(self, *, include_instructions=False):
        members = {}
        for revision, event in enumerate(self.events, 1):
            if event.type == "member.joined":
                child = event.payload["thread_id"]
                members[child] = {"delegation_id": None, "child_thread_id": child, "team_id": event.team_id,
                                  "registered_revision": revision, "registered_at": event.created_at,
                                  "role": event.payload.get("role", "member"),
                                  "work_mode": event.payload.get("work_mode", "write"),
                                  "instructions": event.payload.get("instructions", "")}
            elif event.type == "member.left":
                members.pop(event.payload["thread_id"])
        return list(members.values())

    def collaboration_assignment_revision(self, team_id, task_id):
        return next(index for index, event in enumerate(self.events, start=1)
                    if event.team_id == team_id and event.type == "task.assigned" and event.payload["task_id"] == task_id)

    def collaboration_assignment_has_membership(self, team_id, task_id, thread_id):
        revision = self.collaboration_assignment_revision(team_id, task_id)
        return any(member["team_id"] == team_id and member["child_thread_id"] == thread_id
                   and member["registered_revision"] <= revision for member in self.list_team_memberships())

    def read_transaction(self):
        return nullcontext()

    async def commit(self, board, event, *, wakeup=None):
        board = board.model_copy(update={"members": [], "recent_events": []})
        self.boards[(board.session_id, board.team_id)] = board
        self.events.append(event)
        self.commits.append((board, wakeup))
        return len(self.commits)

    def get(self, session_id, team_id):
        return self.boards[(session_id, team_id)]

    def list(self, session_id):
        return [board for (owner, _key), board in self.boards.items() if owner == session_id]

    def recent_events(self, session_id, team_id, *, limit=20, membership_only=False):
        return [event for event in self.events if (event.session_id, event.team_id) == (session_id, team_id)
                and (not membership_only or event.type in {"member.joined", "member.left"})][-limit:]

    def latest_task_event(self, session_id, team_id, task_id):
        return next((event for event in reversed(self.events)
                     if (event.session_id, event.team_id, event.payload.get("task_id")) == (session_id, team_id, task_id)), None)


class Factory:
    def __init__(self):
        self.created = {}

    @contextmanager
    def for_owner_session(self, session_id, *, read_only=False):
        assert session_id == "ses_owner"
        yield self

    async def create(self, *, idempotency_key, **kwargs):
        assert kwargs["initial_state"] == "idle" and kwargs["delegation_id"] is None
        assert kwargs["session_metadata"]["task_seed"] is None
        return self.created.setdefault(idempotency_key, SimpleNamespace(child_thread_id=f"thr_child_{len(self.created) + 1}"))

    def validate_owner_thread(self, session_id, thread_id):
        assert session_id == "ses_owner"
        assert thread_id == "thr_main" or any(row.child_thread_id == thread_id for row in self.created.values())


class Jobs:
    async def run_session_preparation(self, _session_id, operation, **_options):
        return await operation()


class Sessions:
    async def get(self, session_id):
        assert session_id == "ses_owner"
        return SimpleNamespace(thread_id="thr_main")


class Fanout:
    def __init__(self, store):
        self.store = store
        self.calls = []
        self.finalizer = None

    def require_ready(self):
        pass

    async def dispatch(self, session_id, revision):
        board, wakeup = self.store.commits[revision - 1]
        if wakeup is None:
            return None
        self.calls.append((session_id, wakeup["target_thread_id"], PreparedInternalMessage(wakeup["content"], wakeup["metadata"]),
                           wakeup["source_id"], wakeup["idempotency_key"]))
        if wakeup["metadata"]["source"] == "team_task_update":
            # 结论投递进入后台队列，只有直接派发使用 Turn 回执收尾。
            return None
        job_id = f"notice_{len(self.calls)}"
        record = CollaborationFanoutRecord(revision, session_id, "hash", json.dumps({"boards": [board.model_dump(mode="json")]}),
                                           "lease", json.dumps(wakeup), None, "pending", (), "{}", "", "")
        await self.finalizer(record, dispatch_receipt(wakeup["target_thread_id"], job_id))
        return job_id


def dispatch_receipt(thread_id, job_id):
    return MessageRunAccepted(
        message_id="dispatch-message", job_id=job_id, turn_id=f"turn-{job_id}",
        status="queued", thread_id=thread_id,
        dispatch=JobDispatchSnapshotDTO(
            session_id="ses_owner", thread_id=thread_id, job_id=job_id, job_status="queued",
            queued_jobs_ahead=0, queued_job_count=1, pending_job_count=1,
        ),
    )


@pytest.fixture
def team_case():
    store = BoardStore()
    factory = Factory()
    fanout = Fanout(store)
    service = TeamCoordinationService(store=store, session_service=Sessions(), fanout=fanout,
                                      thread_creation_factory=factory,
        saver=None, jobs=Jobs(), controls=None)
    fanout.finalizer = service.finalize_wakeup
    return SimpleNamespace(service=service, store=store, factory=factory, fanout=fanout)


async def create_reviewer(case):
    board = await case.service.create_team(requester_session_id="ses_owner", requester_thread_id="thr_main", name="交付循环")
    token = set_current_model_plan_binding({"model_plan_id": "test-plan"})
    try:
        member = await case.service.create_member(requester_session_id="ses_owner", requester_thread_id="thr_main",
                                                  requester_agent_id="default", requester_job_id="job_parent", requester_tool_call_id=f"call_member_{board.team_id}",
                                                  team_id=board.team_id, role="reviewer", startup_prompt="确认审查职责并等待任务。",
                                                  instructions="只读审查，不修改文件。", work_mode="read_only")
    finally:
        reset_current_model_plan_binding(token)
    return board, member


@pytest.mark.asyncio
async def test_member_projection_and_task_notifications_use_same_session_exact_threads(team_case):
    board, accepted = await create_reviewer(team_case)
    member = accepted.member
    assert member.thread_id == "thr_child_1"
    assert member.status == "active"
    assert accepted.child_admission_state == "bound"
    assert accepted.child_delegation_id is None
    assert team_case.fanout.calls[0][:2] == ("ses_owner", member.thread_id)
    assert team_case.fanout.calls[0][2].metadata["source"] == "team_member_startup"
    assert member.role == "reviewer" and member.work_mode == "read_only"
    stored = team_case.store.get("ses_owner", board.team_id)
    assert stored.members == []
    task = await team_case.service.assign_task(requester_session_id="ses_owner", requester_thread_id="thr_main",
                                                team_id=board.team_id, assignee_thread_id=member.thread_id, title="审查",
                                                description="检查实现并报告。", phase="review", cycle=1,
                                                depends_on_task_ids=[], start_assignee=True)
    assert team_case.fanout.calls[1][:2] == ("ses_owner", member.thread_id)
    assert task.task.assigned_job_id == task.dispatched_job_id == "notice_2"
    updated = await team_case.service.update_task(requester_session_id="ses_owner", requester_thread_id=member.thread_id,
                                                  team_id=board.team_id, task_id=task.task.task_id, status="completed", summary="审查通过")
    assert updated.task.status == "completed"
    assert team_case.fanout.calls[2][:2] == ("ses_owner", "thr_main")
    notice = team_case.fanout.calls[2][2]
    assert updated.task.task_id in notice.content
    assert f'"minimum_board_version": {updated.board.version}' in notice.content
    assert "审查通过" not in notice.content
    assert updated.task.summary == "审查通过"
    assert not hasattr(team_case.service, "attach_session")


@pytest.mark.asyncio
async def test_only_main_coordinator_can_create_or_assign_and_dependencies_must_complete(team_case):
    with pytest.raises(PermissionError, match="main thread"):
        await team_case.service.create_team(requester_session_id="ses_owner", requester_thread_id="thr_child", name="非法团队")
    board, member = await create_reviewer(team_case)
    with pytest.raises(PermissionError, match="协调者"):
        await team_case.service.create_member(requester_session_id="ses_owner", requester_thread_id=member.member.thread_id,
                                              requester_agent_id="default", requester_job_id="job_member", requester_tool_call_id="call_other",
                                              team_id=board.team_id, role="tester", startup_prompt="测试", instructions="", work_mode="read_only")
    with pytest.raises(ValueError, match="依赖任务不存在"):
        await team_case.service.assign_task(requester_session_id="ses_owner", requester_thread_id="thr_main",
                                             team_id=board.team_id, assignee_thread_id=member.member.thread_id, title="检查", description="测试",
                                             phase="test", cycle=1, depends_on_task_ids=["missing"], start_assignee=True)


@pytest.mark.asyncio
async def test_restart_projection_uses_sqlite_readiness_and_never_json_activation(team_case):
    board, member = await create_reviewer(team_case)
    fresh = TeamCoordinationService(store=team_case.store, session_service=Sessions(), fanout=team_case.fanout,
                                    thread_creation_factory=team_case.factory,
        saver=None, jobs=Jobs(), controls=None)
    restored: TeamBoardDTO = await fresh.get_board(requester_session_id="ses_owner", requester_thread_id=member.member.thread_id, team_id=board.team_id)
    assert [item.thread_id for item in restored.members] == ["thr_main", member.member.thread_id]
    await team_case.store.commit(board, team_case.store.events[-1].model_copy(update={"type": "member.left"}))
    with pytest.raises(PermissionError):
        await fresh.get_board(requester_session_id="ses_owner", requester_thread_id=member.member.thread_id, team_id=board.team_id)


@pytest.mark.asyncio
async def test_list_teams_reads_member_ledger_once_and_filters_other_teams(
    team_case,
    monkeypatch,
):
    first_board, first_member = await create_reviewer(team_case)
    await create_reviewer(team_case)
    list_members = team_case.store.list_team_memberships
    list_member_calls = 0

    def count_member_reads(*, include_instructions=False):
        nonlocal list_member_calls
        list_member_calls += 1
        return list_members(include_instructions=include_instructions)

    monkeypatch.setattr(team_case.store, "list_team_memberships", count_member_reads)

    listed = await team_case.service.list_teams(
        requester_session_id="ses_owner",
        requester_thread_id=first_member.member.thread_id,
    )

    assert [board.team_id for board in listed.items] == [first_board.team_id]
    assert [member.thread_id for member in listed.items[0].members] == [
        "thr_main",
        first_member.member.thread_id,
    ]
    assert list_member_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("user_update", [False, True])
async def test_original_dispatch_recovery_clears_only_its_failure_after_long_event_history(team_case, monkeypatch, user_update):
    case = team_case
    board, member = await create_reviewer(case)

    async def failed_dispatch(_session_id, _revision):
        raise OSError("原调度尚未绑定")

    monkeypatch.setattr(case.fanout, "dispatch", failed_dispatch)
    with pytest.raises(RuntimeError, match="目标线程调度失败"):
        await case.service.assign_task(requester_session_id="ses_owner", requester_thread_id="thr_main",
            team_id=board.team_id, assignee_thread_id=member.member.thread_id, title="恢复任务", description="原始任务",
            phase="test", cycle=1, depends_on_task_ids=[], start_assignee=True)
    failed = case.store.get("ses_owner", board.team_id)
    task = failed.tasks[0]
    assert task.status == "failed" and task.assigned_job_id is None
    await case.service._boards.set_task_dispatch_failure(session_id="ses_owner", team_id=board.team_id,
        task_id=task.task_id, actor_thread_id="thr_main", error="同一调度第二次失败")
    if user_update:
        current = case.store.get("ses_owner", board.team_id)
        changed = task.model_copy(update={"status": "failed", "summary": "用户已确认任务失败", "error": "用户原因"})
        await case.store.commit(current.model_copy(update={"version": current.version + 1, "tasks": [changed]}),
            case.store.events[-1].model_copy(update={"type": "task.updated",
                "payload": {"task_id": task.task_id, "status": "failed", "summary": changed.summary}}))
        await case.service._boards.set_task_dispatch_failure(session_id="ses_owner", team_id=board.team_id,
            task_id=task.task_id, actor_thread_id="thr_main", error="迟到的调度失败")
        assert case.store.get("ses_owner", board.team_id).tasks[0] == changed
    # 无关任务事件超过展示页，不能抹掉原任务的恢复因果。
    for index in range(25):
        current = case.store.get("ses_owner", board.team_id)
        await case.store.commit(current.model_copy(update={"version": current.version + 1}),
            case.store.events[-1].model_copy(update={"type": "task.updated", "payload": {"task_id": f"other-{index}"}}))
    original, wakeup = next((item, wakeup) for item, wakeup in case.store.commits if wakeup is not None and wakeup["metadata"]["source"] == "team_task_assignment")
    record = CollaborationFanoutRecord(3, "ses_owner", "hash", json.dumps({"boards": [original.model_dump(mode="json")]}),
        "lease", json.dumps(wakeup), None, "pending", (), "{}", "", "")
    fresh = TeamCoordinationService(store=case.store, session_service=Sessions(), fanout=case.fanout,
        thread_creation_factory=case.factory,
        saver=None, jobs=Jobs(), controls=None)
    receipt = dispatch_receipt(member.member.thread_id, "original-job")
    await fresh.finalize_wakeup(record, receipt)
    restored = case.store.get("ses_owner", board.team_id).tasks[0]
    assert restored.assigned_job_id == "original-job"
    assert (restored.status, restored.summary, restored.error) == (
        ("failed", "用户已确认任务失败", "用户原因") if user_update else ("in_progress", None, None)
    )
    version = case.store.get("ses_owner", board.team_id).version
    await fresh.finalize_wakeup(record, receipt)
    assert case.store.get("ses_owner", board.team_id).version == version
    with pytest.raises(RuntimeError, match="其它 Job"):
        await fresh.finalize_wakeup(record, receipt.model_copy(update={"turn_id": "replacement-turn"}))


@pytest.mark.asyncio
async def test_tool_batch_keeps_item_identity_and_does_not_echo_boards(team_case, monkeypatch):
    board = await team_case.service.create_team(requester_session_id="ses_owner", requester_thread_id="thr_main", name="批量")
    admission = SimpleNamespace(session_id="ses_owner", thread_id="thr_main", job_id="job", execution_id="execution")
    monkeypatch.setattr("plugins.team.tools.require_current_execution_admission", lambda: admission)
    monkeypatch.setattr("plugins.team.service.current_execution_admission", lambda: admission)
    monkeypatch.setattr("plugins.team.tools.get_current_job_id", lambda: "job")
    context = SimpleNamespace(team_service=team_case.service, agent_id="default",
        invocation_context=SimpleNamespace(thread_binding=admission, require_operation_id=lambda name: name))
    make = create_team_member_tool(context)
    token = set_current_model_plan_binding({"model_plan_id": "test-plan"})
    try:
        created = await make.ainvoke({"team_id": board.team_id, "role": "a", "startup_prompt": "确认职责",
            "additional_members": [{"role": "b", "startup_prompt": "确认职责"}]})
    finally:
        reset_current_model_plan_binding(token)
    a, b = [item["child_thread_id"] for item in created["results"]]
    assert a != b and "board" not in json.dumps(created)
    assign = create_assign_team_task_tool(context)
    common = {"title": "审查", "description": "核对结果", "phase": "review", "start_assignee": False}
    args = {**common, "team_id": board.team_id, "assignee_thread_id": a, "additional_tasks": [
        {**common, "assignee_thread_id": b, "depends_on_task_ids": ["missing"]},
        {**common, "assignee_thread_id": b},
    ]}
    result = await assign.ainvoke(args)
    first, rejected, last = result["results"]
    assert rejected["status"] == "rejected" and rejected["index"] == 1
    assert first["status"] == last["status"] == "accepted"
    assert first["task"]["task_id"] != last["task"]["task_id"]
    assert "board" not in json.dumps(result) and "description" not in json.dumps(result)
    count = len(team_case.store.events)
    replay = await assign.ainvoke(args)
    assert replay["results"][0]["task"] == first["task"] and len(team_case.store.events) == count
    changed = await assign.ainvoke({**args, "title": "另一个任务"})
    assert changed["results"][0]["status"] == "rejected" and len(team_case.store.events) == count

    original = team_case.service.assign_task

    async def uncertain(**kwargs):
        if kwargs["requester_tool_call_id"].endswith(":1"):
            raise ValueError("未取得回执")
        return await original(**kwargs)

    monkeypatch.setattr(team_case.service, "assign_task", uncertain)
    partial = await assign.ainvoke(args)
    assert [row["status"] for row in partial["results"]] == ["accepted", "unconfirmed", "not_attempted"]
    assert "未取得回执" in partial["results"][1]["error"]
