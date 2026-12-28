"""同一 Thread 复用真实图时，逐执行核验静默周期读取及首次检查。"""

from contextlib import closing
from unittest.mock import Mock

import pytest

from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _composer_job,
    _send,
    _tool_reply,
    _wait_until,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414
)
from tests.support.api_helpers import create_session


@pytest.mark.parametrize("source_case", [{"idle_compaction": "next_activity"}], indirect=True)
async def test_each_execution_checks_idle_period_once_before_tool_loop(source_case: RuntimeSourceCase, monkeypatch):
    case = source_case
    session = await create_session(case.client, "静默检查归属")
    thread = await case.container.session_service.resolve_main_thread(session)
    store = case.container.workspace_activity_service.store
    periods = store.thread_idle_periods
    lookup = Mock(wraps=periods.for_execution)
    consume = Mock(wraps=periods.check_first_request)
    monkeypatch.setattr(periods, "for_execution", lookup)
    monkeypatch.setattr(periods, "check_first_request", consume)
    calls = await case.plan(session, [
        reply
        for turn in range(2)
        for reply in (
            *(_tool_reply("read_file", {"path": "README.md"}, f"read-{turn}-{i}") for i in range(3)),
            {"content": f"第 {turn + 1} 次完成"},
        )
    ], thread_id=thread)

    def has_period():
        with closing(store.connection()) as connection:
            return connection.execute(
                "SELECT 1 FROM thread_idle_periods WHERE session_id=? AND thread_id=? AND entered_by IS NULL",
                (session, thread),
            ).fetchone() is not None

    executions = []
    for turn in range(2):
        job = await _composer_job(case, await _send(case, session, f"第 {turn + 1} 次读取"))
        execution = case.container.checkpointer.execution_admission_for_job(session, thread_id=thread, job_id=job["job_id"])
        executions.append(execution.execution_id)
        await _wait_until(has_period)
    reads = [entry.args for entry in lookup.call_args_list]
    checks = [entry.args[1] for entry in consume.call_args_list]
    actual = [event["operation_id"] for event in case.control.events if event["phase"] == "model.request_received"]
    case.write_actual("idle-reads", {"requests": actual, "executions": executions, "reads": reads, "checks": checks})
    assert actual == calls
    assert len(set(executions)) == 2
    assert reads == [(session, thread, execution_id) for execution_id in executions]
    assert checks == [executions[1]]
