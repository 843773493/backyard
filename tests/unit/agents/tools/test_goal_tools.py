import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
)
from app.agents.tools.persistent_tasks import create_manage_task_tool
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.schemas.internal_v2.task_usage import TaskJobAccountingDTO
from app.services.business.session_goal_service import SessionGoalService


class _Sessions:
    async def get(self, session_id):
        return session_id

    async def resolve_main_thread(self, session_id):
        # 生产实现取自 catalog 冻结的 main_thread_id，绝不用 session_id 冒充
        # thread_id；替身必须返回可区分的固定 thread 身份，否则「误用
        # session_id」的变异无法被断言杀掉。
        return MAIN_THREAD_ID


class _Store:
    goal = None

    def goal_read(self, session_id):
        return self.goal

    def goal_write(self, goal, *, expected_control_revision=None, operation=None, retiring_goal=None):
        if expected_control_revision is not None and expected_control_revision != self.goal_control_revision(goal.session_id):
            from app.abstractions.state_conflict import ClientStateConflictError
            raise ClientStateConflictError("Goal 控制版本冲突")
        self.goal = goal
        self.control_revision = goal.control_revision
        self.sync_version = goal.sync_version

    def goal_control_revision(self, session_id):
        return getattr(self, "control_revision", 0)

    def goal_sync_version(self, session_id):
        return getattr(self, "sync_version", 0)

    def goal_operation(self, session_id, operation_id, request_hash=None):
        return None

    def goal_clear_versioned(self, session_id, expected_control_revision, operation=None, settled_goal=None):
        existed = self.goal is not None
        if expected_control_revision != self.goal_control_revision(session_id):
            from app.abstractions.state_conflict import ClientStateConflictError
            raise ClientStateConflictError("Goal 控制版本冲突")
        self.goal = None
        self.control_revision = expected_control_revision + int(existed)
        self.sync_version = self.goal_sync_version(session_id) + int(existed)
        return existed, self.control_revision, self.sync_version

    def goal_list(self):
        return [] if self.goal is None else [self.goal]


class _Bus:
    async def publish(self, **event):
        return event


@pytest.fixture
def main_task_tool(monkeypatch: pytest.MonkeyPatch):
    store = _Store()
    goal_service = SessionGoalService(store=store, session_service=_Sessions(), job_event_bus=_Bus())
    invocation = ToolInvocationContext(thread_binding=ThreadRuntimeBinding("sess_1", MAIN_THREAD_ID))

    def goal_visible_in_request(_runtime, session_id, thread_id, *, model_call_id):
        assert (session_id, thread_id, model_call_id) == ("sess_1", MAIN_THREAD_ID, "mc_goal")
        return store.goal.goal_id, store.goal.control_revision

    # 此处只验证工具绑定和权威状态提交；真实请求的封存归属由集成用例核对。
    monkeypatch.setattr("app.agents.tools.persistent_tasks.require_goal_revision_for_model_call", goal_visible_in_request)
    tool = create_manage_task_tool(
        service=SimpleNamespace(runtime=SimpleNamespace(goals=goal_service)),
        invocation_context=invocation,
    )
    token = invocation.set_tool_call_id("call_goal", projection_identity=ItemProjectionIdentity(model_call_id="mc_goal"))
    try:
        yield store, tool
    finally:
        invocation.reset_tool_call_id(token)


async def test_goal_actions_and_usage_share_one_tool(main_task_tool):
    store, tool = main_task_tool
    created = await tool.ainvoke({"kind": "goal", "action": "create", "goal": {"objective": "完成目标"}})
    assert created["status"] == "active" and created["thread_id"] == MAIN_THREAD_ID
    assert (await tool.ainvoke({"kind": "goal", "action": "pause"}))["status"] == "paused"
    with pytest.raises(ValidationError) as invalid:
        await tool.ainvoke({"kind": "goal", "action": "active"})
    assert invalid.value.errors()[0]["loc"] == ("action",)

    store.goal = store.goal.model_copy(update={
        "accounted_jobs": {f"job-{index}": TaskJobAccountingDTO(tokens=7, elapsed_seconds=11) for index in range(2000)},
        "tokens_used": 14000, "time_used_seconds": 22000,
        "last_accounted_job_id": "job-1999", "last_continued_job_id": "job-1998",
    })
    for action in ("get", "complete"):
        result = await tool.ainvoke({"kind": "goal", "action": action})
        assert result["goal_id"] == created["goal_id"]
        assert result["tokens_used"] == 14000 and result["time_used_seconds"] == 22000
        assert not {"accounted_jobs", "last_accounted_job_id", "last_continued_job_id"} & result.keys()
        assert len(json.dumps(result)) < 1500
    assert len(store.goal.accounted_jobs) == 2000


@pytest.mark.parametrize("action", ["get", "create", "complete", "delete"])
async def test_child_goal_actions_reject_before_operation_binding(action):
    store = _Store()
    goal_service = SessionGoalService(store=store, session_service=_Sessions(), job_event_bus=_Bus())
    tool = create_manage_task_tool(
        service=SimpleNamespace(runtime=SimpleNamespace(goals=goal_service)),
        invocation_context=ToolInvocationContext(thread_binding=ThreadRuntimeBinding("sess_1", CHILD_THREAD_ID)),
    )
    result = await tool.ainvoke({
        "type": "tool_call", "id": "caller", "name": "manage_task", "args": {"kind": "goal", "action": action},
    })
    assert result.status == "error" and "child thread" in result.content
    assert store.goal is None


MAIN_THREAD_ID = "thr_019fca64740070008000000000000001"
CHILD_THREAD_ID = "thr_019fca64740070008000000000000002"
