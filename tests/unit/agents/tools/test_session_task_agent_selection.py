"""task 工具的 Agent 选择契约：默认继承，显式切换前预检模型方案。"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from langchain_core.tools import ToolException

from app.abstractions.session_subagent import SessionSubagentAccepted
from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
)
from app.agents.tools.session_subagent import create_session_subagent_tool
from app.core.execution_admission_context import execution_admission_scope
from app.core.job_context import reset_current_job_id, set_current_job_id
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from tests.support.communication.probe import SOURCE_SESSION, SOURCE_THREAD

PARENT_SESSION = SOURCE_SESSION
PARENT_THREAD = SOURCE_THREAD


@pytest.fixture(autouse=True)
def parent_admission():
    admission = ExecutionAdmission(
        session_id=PARENT_SESSION, thread_id=PARENT_THREAD, execution_id="exec_parent",
        job_id="job_parent", admission_idempotency_key="admission_parent",
        execution_origin="internal", turn_id=None,
    )
    with (
        session_thread_owner_scope(
            MutationIntentOwner(admission.session_id, admission.thread_id),
            langgraph_thread_id=admission.thread_id,
        ),
        execution_admission_scope(admission, langgraph_thread_id=admission.thread_id),
    ):
        yield


class _DelegateProbe:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, object]] = []

    async def delegate(self, **kwargs: object) -> SessionSubagentAccepted:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return SessionSubagentAccepted(
            owner_session_id=PARENT_SESSION,
            child_thread_id="thr_" + "a" * 32,
            child_thread_uri=f"backyard://workspace/workspace/resources/session/{PARENT_SESSION}/threads/thr_" + "a" * 32,
            delegation_id="del_" + "b" * 32,
            admission_idempotency_key="del_" + "b" * 32,
            admission_state="pending",
            execution_binding_id="tbind_" + "c" * 32,
            frozen_job_id="job_" + "d" * 32,
        )


@pytest.fixture
def invocation() -> Iterator[ToolInvocationContext]:
    context = ToolInvocationContext(
        thread_binding=ThreadRuntimeBinding(PARENT_SESSION, PARENT_THREAD),
    )
    token = context.set_tool_call_id("call_task")
    try:
        yield context
    finally:
        context.reset_tool_call_id(token)


def _task(invocation, service: _DelegateProbe, agent_ids: dict[str, object] | None = None):
    return create_session_subagent_tool(
        parent_session_id=PARENT_SESSION,
        parent_agent_id="default",
        session_subagent_service=service,
        invocation_context=invocation,
        agents=agent_ids,
    )


async def test_task_turns_unavailable_target_model_plan_into_recoverable_error(invocation):
    """目标 Agent 方案不可用是可归因失败：交回模型换 Agent，而不是打死整轮。"""
    probe = _DelegateProbe(ValueError(
        "Agent reviewer 的模型方案 review 当前不可用: 环境变量 OPENCODE_ZEN_API_KEY 未设置"
    ))
    tool = _task(invocation, probe)
    job_token = set_current_job_id("job_parent")
    try:
        with pytest.raises(ToolException, match="当前不可用"):
            await tool.ainvoke({"description": "只读审查认证模块", "agent_id": "reviewer"})
    finally:
        reset_current_job_id(job_token)
    assert probe.calls[0]["agent_id"] == "reviewer"


async def test_task_keeps_fail_closed_error_for_missing_binder(invocation):
    """基础设施未装配属于真实故障，不得被折算成可重试的工具错误。"""
    probe = _DelegateProbe(RuntimeError("委派 child thread unavailable：生产未装配真实 thread binder"))
    tool = _task(invocation, probe)
    job_token = set_current_job_id("job_parent")
    try:
        with pytest.raises(RuntimeError, match="未装配真实 thread binder"):
            await tool.ainvoke({"description": "独立检查代码"})
    finally:
        reset_current_job_id(job_token)


def test_task_description_states_agent_inheritance_and_model_plan_switch(invocation):
    tool = _task(invocation, _DelegateProbe(), {"default": {
        "name": "Workspace Assistant", "description": "通用助手",
    }})
    assert "省略 agent_id 时继承当前执行的 Agent 与模型方案" in tool.description
    assert "显式切换 Agent 会同时切换其模型方案" in tool.description
    assert "可选 Agent：default: Workspace Assistant 通用助手" in tool.description
