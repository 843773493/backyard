"""委派结果回报必须携带失败原因，父线程不能只看到空结果。"""

from __future__ import annotations

from app.domain.itemized.execution_admission import ExecutionTerminalResult
from app.services.orchestration.thread_initial_execution_service import (
    ThreadInitialExecutionService,
)


class _SaverProbe:
    def __init__(self, terminal: ExecutionTerminalResult | Exception | None) -> None:
        self.terminal = terminal
        self.admission_requests: list[tuple[str, str, str]] = []

    def execution_admission_for_job(self, session_id: str, *, thread_id: str, job_id: str) -> object:
        self.admission_requests.append((session_id, thread_id, job_id))
        return object()

    def execution_terminal_result(self, admission: object) -> ExecutionTerminalResult | None:
        if isinstance(self.terminal, Exception):
            raise self.terminal
        return self.terminal


def _service(saver: _SaverProbe) -> ThreadInitialExecutionService:
    return ThreadInitialExecutionService(
        factory=object(), sessions=object(), saver=saver, jobs=object(), dispatcher=object(),
    )


def test_terminal_failure_projects_code_and_message():
    saver = _SaverProbe(ExecutionTerminalResult(
        commit_id=1, outcome="failed",
        failure={"code": "model-plan-unavailable", "message": "当前选择的模型配置不可用: provider_id=primary"},
    ))

    failure = _service(saver)._terminal_failure("ses_1", "thr_1", "job_1")

    assert failure == {
        "code": "model-plan-unavailable",
        "message": "当前选择的模型配置不可用: provider_id=primary",
    }
    assert saver.admission_requests == [("ses_1", "thr_1", "job_1")]


def test_terminal_failure_is_absent_for_successful_execution():
    saver = _SaverProbe(ExecutionTerminalResult(commit_id=1, outcome="completed"))

    assert _service(saver)._terminal_failure("ses_1", "thr_1", "job_1") is None


def test_terminal_failure_tolerates_missing_admission():
    saver = _SaverProbe(KeyError("runtime execution admission 不存在: tbind_1"))

    assert _service(saver)._terminal_failure("ses_1", "thr_1", "job_1") is None
