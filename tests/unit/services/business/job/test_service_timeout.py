from __future__ import annotations

import asyncio
from collections.abc import Mapping

import pytest

from app.core.execution_pause import ExecutionPause, bind_execution_pause
from app.core.identifier import create_prefixed_id
from app.core.job_event_bus import EventType
from app.domain.itemized.execution_admission import (
    InternalExecutionIntent,
    TurnExecutionIdentity,
)
from app.prompting import internal_message_factory
from app.runtime import native_command
from app.schemas.internal_v2.common import ControlAction, JobStatus
from app.schemas.internal_v2.job import JobControlRequest
from app.services.business.job.service import JobState
from tests.support.job_thread_fixture import job_fixture_thread_id
from tests.unit.services.business.job.ports import enqueue_job


def _binding(job_id: str, message_id: str, metadata: dict[str, object]):
    if metadata.get("internal") is True:
        return InternalExecutionIntent(
            message_id=message_id, execution_id=create_prefixed_id("exe"),
            admission_idempotency_key=create_prefixed_id("adm"),
        )
    return TurnExecutionIdentity(
        job_id=job_id, turn_id=create_prefixed_id("turn"),
        admission_idempotency_key=create_prefixed_id("adm"),
    )


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    async def publish(self, **event: object) -> None:
        self.events.append(event)


class _NeverFinishExecutor:
    async def run(self, _job: object) -> str:
        await asyncio.Future()
        raise AssertionError("不可达")


class _CancellationResistantExecutor:
    async def run(self, _job: object) -> str:
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            # 模拟 provider/工具在第一次取消后仍卡在自己的清理等待中。
            await asyncio.Future()
        raise AssertionError("不可达")


class _BlockingExecutor:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.runtime_state: object | None = None

    async def run(self, state: object) -> str:
        self.runtime_state = state
        self.started.set()
        await asyncio.Future()
        raise AssertionError("不可达")


class _AgentStartThenNeverFinishExecutor:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def run(self, state: object) -> str:
        reporter = getattr(state, "progress_reporter", None)
        if not callable(reporter):
            raise TypeError("Job runtime state 未提供 progress_reporter")
        reporter("agent_start")
        self.started.set()
        await asyncio.Future()
        raise AssertionError("不可达")


class _AgentLoopReadyThenNeverFinishExecutor:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancel_reason: str | None = None

    async def run(self, state: object) -> str:
        reporter = getattr(state, "progress_reporter", None)
        if not callable(reporter):
            raise TypeError("Job runtime state 未提供 progress_reporter")
        reporter("agent_start")
        reporter("agent_loop_ready")
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError as error:
            self.cancel_reason = str(error)
            raise
        raise AssertionError("不可达")


class _ShortMessageExecutor:
    def __init__(self, final_reply: str) -> None:
        self.calls = 0
        self.final_reply = final_reply

    async def run(self, state: object) -> str:
        reporter = getattr(state, "progress_reporter", None)
        if not callable(reporter):
            raise TypeError("Job runtime state 未提供 progress_reporter")
        self.calls += 1
        reporter("agent_start")
        reporter("agent_loop_ready")
        reporter("model")
        return "第一轮完成" if self.calls == 1 else self.final_reply


class _CodedFailure(RuntimeError):
    code = "agent_event_timeout"


class _CodedFailureExecutor:
    async def run(self, _state: object) -> str:
        raise _CodedFailure("等待首个模型/工具事件超时")


class _ProgressThenNeverFinishExecutor:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancel_reason: str | None = None

    async def run(self, state: object) -> str:
        reporter = getattr(state, "progress_reporter", None)
        if not callable(reporter):
            raise TypeError("Job runtime state 未提供 progress_reporter")
        reporter("tool:apply_patch")
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError as error:
            self.cancel_reason = str(error)
            raise
        raise AssertionError("不可达")


class _ProgressingExecutor:
    """持续报告可观察进展；空闲预算应按最后一次真实进展重新计时。"""

    def __init__(self, *, interval: float = 0.01, duration: float = 0.3) -> None:
        self.interval = interval
        self.duration = duration

    async def run(self, state: object) -> str:
        reporter = getattr(state, "progress_reporter", None)
        if not callable(reporter):
            raise TypeError("Job runtime state 未提供 progress_reporter")
        reporter("agent_start")
        reporter("agent_loop_ready")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.duration
        while loop.time() < deadline:
            reporter("model")
            await asyncio.sleep(self.interval)
        return "progressing-ok"


class _LifecycleOnlyExecutor:
    """只重复生命周期通知，不产生可观察的模型或工具事件。"""

    def __init__(self) -> None:
        self.reports = 0
        self.cancel_reason: str | None = None

    async def run(self, state: object) -> str:
        reporter = getattr(state, "progress_reporter", None)
        if not callable(reporter):
            raise TypeError("Job runtime state 未提供 progress_reporter")
        try:
            while True:
                reporter("agent_start")
                reporter("agent_loop_ready")
                self.reports += 2
                await asyncio.sleep(0.01)
        except asyncio.CancelledError as error:
            self.cancel_reason = str(error)
            raise
        raise AssertionError("不可达")


class _ModelFinalizationExecutor:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, state: object) -> str:
        reporter = getattr(state, "progress_reporter", None)
        if not callable(reporter):
            raise TypeError("Job runtime state 未提供 progress_reporter")
        reporter("agent_start")
        reporter("agent_loop_ready")
        reporter("model")
        self.started.set()
        await self.release.wait()
        return "final-response-after-grace"


class _ToolFinalizationExecutor:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, state: object) -> str:
        reporter = getattr(state, "progress_reporter", None)
        if not callable(reporter):
            raise TypeError("Job runtime state 未提供 progress_reporter")
        reporter("agent_start")
        reporter("agent_loop_ready")
        reporter("tool:runPlaywrightCode")
        self.started.set()
        await self.release.wait()
        return "browser-result-and-final-response"


class _StaleStepFinalizationExecutor:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, state: object) -> str:
        reporter = getattr(state, "progress_reporter", None)
        if not callable(reporter):
            raise TypeError("Job runtime state 未提供 progress_reporter")
        reporter("agent_start")
        reporter("agent_loop_ready")
        self.started.set()
        await self.release.wait()
        return "final-response-after-stale-step"


class _RecordingTurnStatusWriter:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def mark_job_terminal_status(
        self,
        *,
        session_id: str,
        thread_id: str,
        job_id: str,
        status: str,
        interrupt_request_id: str | None = None,
        failure: Mapping[str, object] | None = None,
    ) -> bool:
        self.calls.append(
            {
                "session_id": session_id,
                "thread_id": thread_id,
                "job_id": job_id,
                "status": status,
                "failure": failure,
            }
        )
        return True


@pytest.mark.asyncio
async def test_job_timeout_marks_job_terminal_and_releases_session(job_service_factory,
    session_lifecycle_guard,
) -> None:
    bus = _RecordingBus()
    writer = _RecordingTurnStatusWriter()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=_NeverFinishExecutor(),
        job_idle_timeout_seconds=0.01,
        terminal_status_writer=writer,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_job_timeout"
    job = JobState(
        job_id="job_timeout",
        session_id=session_id,
        message="不会完成",
        message_id="msg_timeout",
        message_created_at="2026-08-31T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_timeout", "msg_timeout", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    assert job.task is not None
    await job.task

    assert job.status == JobStatus.timed_out
    assert job.error_message is not None
    assert "没有真实进展" in job.error_message
    assert service._thread_current_job.get((session_id, job_fixture_thread_id(session_id))) is None
    failed_events = [
        event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED
    ]
    assert len(failed_events) == 1
    assert failed_events[0]["payload"] == {
        "session_id": session_id,
        "error": job.error_message,
        "code": "job_timeout",
        "timeout_seconds": 0.01,
    }
    assert writer.calls == [
        {
            "session_id": session_id,
            "thread_id": job.thread_id,
            "job_id": job.job_id,
            "status": "timed_out",
            "failure": {"code": "job_timeout", "message": "Job 连续 0.01 秒没有真实进展，已停止"},
        }
    ]


@pytest.mark.asyncio
async def test_job_timeout_provider_is_read_for_each_new_job(job_service_factory,
    session_lifecycle_guard,
) -> None:
    configured_timeout = [0.01]
    bus = _RecordingBus()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=_NeverFinishExecutor(),
        job_idle_timeout_seconds=10.0,
        job_idle_timeout_seconds_provider=lambda: configured_timeout[0],
        execution_cancel_timeout_seconds=0.01,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    job = JobState(
        job_id="job_dynamic_timeout",
        session_id="session_dynamic_timeout",
        message="读取最新 timeout",
        message_id="msg_dynamic_timeout",
        message_created_at="2026-08-31T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id("session_dynamic_timeout"),
        execution_binding=_binding("job_dynamic_timeout", "msg_dynamic_timeout", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(job.session_id, thread_id=job.thread_id) is not None
    await job.task

    assert job.status == JobStatus.timed_out
    timeout_events = [
        event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED
    ]
    assert timeout_events
    payload = timeout_events[-1]["payload"]
    assert isinstance(payload, dict)
    assert payload["timeout_seconds"] == 0.01


@pytest.mark.asyncio
async def test_job_timeout_does_not_wait_for_uncooperative_executor(job_service_factory,
    session_lifecycle_guard,
) -> None:
    service = job_service_factory(
        job_event_bus=_RecordingBus(),
        job_executor=_CancellationResistantExecutor(),
        job_idle_timeout_seconds=0.01,
        execution_cancel_timeout_seconds=0.01,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    job = JobState(
        job_id="job_uncooperative_timeout",
        session_id="session_uncooperative_timeout",
        message="超时后执行器不配合取消",
        message_id="msg_uncooperative_timeout",
        message_created_at="2026-08-31T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id("session_uncooperative_timeout"),
        execution_binding=_binding("job_uncooperative_timeout", "msg_uncooperative_timeout", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(job.session_id, thread_id=job.thread_id) is not None
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=0.2)

    assert job.status == JobStatus.timed_out
    assert service._thread_current_job.get(job.session_id) is None


@pytest.mark.asyncio
async def test_job_startup_timeout_closes_job_without_agent_start(job_service_factory,
    session_lifecycle_guard,
) -> None:
    bus = _RecordingBus()
    writer = _RecordingTurnStatusWriter()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=_NeverFinishExecutor(),
        job_idle_timeout_seconds=1.0,
        job_startup_timeout_seconds=0.01,
        terminal_status_writer=writer,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_job_startup_timeout"
    job = JobState(
        job_id="job_startup_timeout",
        session_id=session_id,
        message="启动后不产生 agent_start",
        message_id="msg_startup_timeout",
        message_created_at="2026-08-31T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_startup_timeout", "msg_startup_timeout", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    assert job.task is not None
    await job.task

    assert job.status == JobStatus.timed_out
    assert job.error_message is not None
    assert "启动超过等待 AgentLoop 的上限" in job.error_message
    failed_event = next(
        event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED
    )
    assert failed_event["payload"]["code"] == "job_startup_timeout"
    assert writer.calls == [
        {
            "session_id": session_id,
            "thread_id": job.thread_id,
            "job_id": job.job_id,
            "status": "timed_out",
            "failure": {"code": "job_startup_timeout", "message": "Job 启动超过 0.01 秒，未进入 AgentLoop"},
        }
    ]


@pytest.mark.asyncio
async def test_agent_start_does_not_mask_first_model_or_tool_startup_timeout(job_service_factory,
    session_lifecycle_guard,
) -> None:
    bus = _RecordingBus()
    executor = _AgentStartThenNeverFinishExecutor()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=executor,
        job_idle_timeout_seconds=1.0,
        job_startup_timeout_seconds=0.01,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_agent_start_without_progress"
    job = JobState(
        job_id="job_agent_start_without_progress",
        session_id=session_id,
        message="只报告 agent_start 后不再推进",
        message_id="msg_agent_start_without_progress",
        message_created_at="2026-09-01T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_agent_start_without_progress", "msg_agent_start_without_progress", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    await asyncio.wait_for(executor.started.wait(), timeout=0.1)
    assert job.task is not None
    await job.task

    assert job.status == JobStatus.timed_out
    failed_event = next(
        event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED
    )
    assert failed_event["payload"]["code"] == "job_startup_timeout"


@pytest.mark.asyncio
async def test_job_failure_event_preserves_executor_error_code(job_service_factory,
    session_lifecycle_guard,
) -> None:
    bus = _RecordingBus()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=_CodedFailureExecutor(),
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_coded_job_failure"
    job = JobState(
        job_id="job_coded_failure",
        session_id=session_id,
        message="首事件超时",
        message_id="msg_coded_failure",
        message_created_at="2026-09-01T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_coded_failure", "msg_coded_failure", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    assert job.task is not None
    await job.task

    failed_event = next(
        event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED
    )
    assert failed_event["payload"] == {
        "session_id": session_id,
        "error": "等待首个模型/工具事件超时",
        "code": "agent_event_timeout",
    }


@pytest.mark.asyncio
async def test_agent_loop_ready_uses_event_watchdog_not_startup_watchdog(job_service_factory,
    session_lifecycle_guard,
) -> None:
    bus = _RecordingBus()
    executor = _AgentLoopReadyThenNeverFinishExecutor()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=executor,
        job_idle_timeout_seconds=0.02,
        job_startup_timeout_seconds=0.01,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_agent_loop_ready"
    job = JobState(
        job_id="job_agent_loop_ready",
        session_id=session_id,
        message="runtime 已就绪但模型不推进",
        message_id="msg_agent_loop_ready",
        message_created_at="2026-09-01T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_agent_loop_ready", "msg_agent_loop_ready", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    await asyncio.wait_for(executor.started.wait(), timeout=0.1)
    assert job.task is not None
    await job.task

    assert executor.cancel_reason == "job_timeout"
    assert job.status == JobStatus.timed_out
    timeout_event = next(
        event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED
    )
    assert timeout_event["payload"]["code"] == "job_timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("final_reply", ["最后一轮完成", ""])
async def test_two_short_messages_start_and_converge_after_previous_turn(job_service_factory,
    session_lifecycle_guard, final_reply: str,
) -> None:
    bus = _RecordingBus()
    executor = _ShortMessageExecutor(final_reply)
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=executor,
        job_idle_timeout_seconds=0.2,
        job_startup_timeout_seconds=0.02,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_two_short_messages"
    thread_id = job_fixture_thread_id(session_id)
    settlements = []
    service.bind_thread_settlement(
        wake_continuations=lambda *_target: False,
        publish=lambda *settlement: settlements.append(settlement),
        composer_prediction_enabled=lambda _agent: True,
    )

    jobs: list[JobState] = []
    for index in range(2):
        job = JobState(
            job_id=f"job_short_message_{index}",
            session_id=session_id,
            message=f"短消息 {index}",
            message_id=f"msg_short_message_{index}",
            message_created_at="2026-09-01T00:00:00+00:00",
            agent_id="default",
            status=JobStatus.queued,
            thread_id=thread_id,
            execution_binding=_binding(f"job_short_message_{index}", f"msg_short_message_{index}", {}),
        )
        jobs.append(job)
        service._jobs[job.job_id] = job
        enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=thread_id) is not None
    for job in jobs:
        assert job.task is not None
        await job.task

    assert executor.calls == 2
    assert [(await service.get(job.job_id)).status for job in jobs] == [JobStatus.completed, JobStatus.completed]
    assert service._thread_current_job.get((session_id, thread_id)) is None
    last = jobs[-1]
    assert isinstance(last.execution_binding, TurnExecutionIdentity)
    assert settlements == [(session_id, thread_id, last.job_id, last.execution_binding.turn_id if final_reply else None)]


@pytest.mark.asyncio
async def test_running_job_exposes_progress_and_current_step_before_executor_event(job_service_factory,
    session_lifecycle_guard,
) -> None:
    bus = _RecordingBus()
    executor = _BlockingExecutor()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=executor,
        job_idle_timeout_seconds=2.0,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_job_progress"
    job = JobState(
        job_id="job_progress",
        session_id=session_id,
        message="等待首个模型事件",
        message_id="msg_progress",
        message_created_at="2026-08-31T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_progress", "msg_progress", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")
    queued_updated_at = job.updated_at

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    await asyncio.wait_for(executor.started.wait(), timeout=0.1)

    observed = await service.get(job.job_id)
    assert observed.status == JobStatus.running
    assert observed.progress == 1
    assert observed.current_step == "agent_execution"
    assert observed.updated_at > queued_updated_at

    await asyncio.sleep(1.05)
    refreshed = await service.get(job.job_id)
    assert refreshed.updated_at > observed.updated_at

    assert job.task is not None
    await job.task
    assert job.status == JobStatus.timed_out


@pytest.mark.asyncio
async def test_tool_progress_refreshes_job_and_timeout_has_distinct_cancel_reason(job_service_factory,
    session_lifecycle_guard,
) -> None:
    bus = _RecordingBus()
    executor = _ProgressThenNeverFinishExecutor()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=executor,
        job_idle_timeout_seconds=0.02,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_job_tool_progress"
    job = JobState(
        job_id="job_tool_progress",
        session_id=session_id,
        message="执行工具后等待",
        message_id="msg_tool_progress",
        message_created_at="2026-08-31T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_tool_progress", "msg_tool_progress", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    await asyncio.wait_for(executor.started.wait(), timeout=0.1)
    assert job.progress >= 2
    assert job.current_step == "tool:apply_patch"

    assert job.task is not None
    await job.task

    assert executor.cancel_reason == "job_timeout"
    assert job.status == JobStatus.timed_out
    assert job.current_step is None
    assert job.progress < 100
    timeout_event = next(
        event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED
    )
    assert timeout_event["payload"]["code"] == "job_timeout"


@pytest.mark.asyncio
async def test_real_progress_resets_idle_timeout(job_service_factory,
    session_lifecycle_guard,
) -> None:
    bus = _RecordingBus()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=_ProgressingExecutor(duration=0.3),
        job_idle_timeout_seconds=0.1,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_progressing_job"
    job = JobState(
        job_id="job_progressing",
        session_id=session_id,
        message="持续产生真实进展",
        message_id="msg_progressing",
        message_created_at="2026-09-01T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_progressing", "msg_progressing", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=2.0)

    assert (await service.get(job.job_id)).status == JobStatus.completed
    assert not [
        event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED
    ]


@pytest.mark.asyncio
async def test_lifecycle_notifications_do_not_reset_idle_timeout(job_service_factory,
    session_lifecycle_guard,
) -> None:
    bus = _RecordingBus()
    executor = _LifecycleOnlyExecutor()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=executor,
        job_idle_timeout_seconds=0.05,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_lifecycle_only_job"
    job = JobState(
        job_id="job_lifecycle_only",
        session_id=session_id,
        message="空转的生命周期通知",
        message_id="msg_lifecycle_only",
        message_created_at="2026-09-01T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_lifecycle_only", "msg_lifecycle_only", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=2.0)

    assert executor.reports >= 4
    assert executor.cancel_reason == "job_timeout"
    assert job.status == JobStatus.timed_out


@pytest.mark.asyncio
async def test_idle_timeout_wait_extends_after_real_progress() -> None:
    pause = ExecutionPause()
    waiter = asyncio.create_task(
        pause.sleep_until(lambda: pause.last_progress + 0.05)
    )
    try:
        await asyncio.sleep(0.03)
        assert not waiter.done()
        pause.record_progress()
        await asyncio.sleep(0.03)
        assert not waiter.done(), "真实进展必须按新的起点重新计时"
        await asyncio.wait_for(waiter, timeout=1.0)
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.asyncio
async def test_idle_timeout_wait_ignores_paused_time() -> None:
    pause = ExecutionPause()
    pause.request()
    waiter = asyncio.create_task(
        pause.sleep_until(lambda: pause.last_progress + 0.05)
    )
    try:
        await asyncio.sleep(0.1)
        assert not waiter.done(), "暂停期间不得消耗空闲预算"
        pause.resume()
        await asyncio.wait_for(waiter, timeout=1.0)
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("observe_wait", [False, True])
async def test_native_command_only_reports_the_original_wait_budget_when_requested(
    tmp_path, monkeypatch, observe_wait,
) -> None:
    pause = ExecutionPause()
    started = asyncio.Event()
    finish = asyncio.Event()
    reports: list[float] = []

    async def guard(*args, wait_seconds: float, **kwargs):
        assert reports == ([wait_seconds] if observe_wait else [])
        started.set()
        await finish.wait()
        return native_command.NativeCommandResult(0, b"done", b"")

    def register(wait_seconds: float):
        reports.append(wait_seconds)
        return pause.bounded_operation(wait_seconds)

    monkeypatch.setattr(native_command, "_run_guard", guard)
    with bind_execution_pause(pause):
        operation = asyncio.create_task(native_command.run_native_command(
            ["fixture"], workspace=tmp_path, stdin=b"", timeout_seconds=1,
            observe_wait=register if observe_wait else None,
        ))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert (pause.latest_operation_deadline is not None) == observe_wait
        finish.set()
        assert (await operation).stdout == b"done"
        assert pause.latest_operation_deadline is None
    finally:
        finish.set()
        await asyncio.gather(operation, return_exceptions=True)


@pytest.mark.asyncio
async def test_pause_preserves_remaining_finalization_grace(
    job_service_factory, session_lifecycle_guard, boundary_executor,
) -> None:
    bus = _RecordingBus()
    service = job_service_factory(
        job_event_bus=bus, job_executor=boundary_executor,
        job_idle_timeout_seconds=0.02, job_finalization_grace_seconds=0.1,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_paused_finalization_grace"
    thread_id = job_fixture_thread_id(session_id)
    dispatch = await service.start_job(
        session_id, "暂停收尾窗口", thread_id=thread_id,
        message_id="msg_paused_finalization", message_created_at="2026-11-21T00:00:00+00:00",
        message_metadata={"backyard_model_plan_id": "default"},
    )
    job = service._jobs[dispatch.job_id]
    await boundary_executor.started.wait()
    boundary_executor.runtimes[0].progress_reporter("model")
    original_task = job.task
    try:
        for _ in range(200):
            if job.current_step == "model_finalizing":
                break
            await asyncio.sleep(0.001)
        assert job.current_step == "model_finalizing"
        paused = await service.control(job.job_id, JobControlRequest(action=ControlAction.pause))
        boundary_executor.finish_first.set()
        await boundary_executor.first_finished.wait()
        assert job.execution_pause.state == "paused"
        await asyncio.sleep(0.15)
        assert not original_task.done()
        assert not boundary_executor.continued.is_set()
        await service.control(job.job_id, JobControlRequest(action=ControlAction.resume, expected_pause_id=paused.pause_id))
        boundary_executor.finish_job.set()
        await original_task
        assert job.status == JobStatus.completed
        assert not [event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED]
    finally:
        if not original_task.done():
            await service.control(job.job_id, JobControlRequest(action=ControlAction.cancel))
            await service.settle_jobs([job.job_id])


@pytest.mark.asyncio
async def test_model_finalization_grace_preserves_response_after_idle_timeout(job_service_factory,
    session_lifecycle_guard,
) -> None:
    bus = _RecordingBus()
    executor = _ModelFinalizationExecutor()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=executor,
        job_idle_timeout_seconds=0.02,
        job_finalization_grace_seconds=0.1,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_model_finalization_grace"
    job = JobState(
        job_id="job_model_finalization_grace",
        session_id=session_id,
        message="工具已完成，等待最终回复",
        message_id="msg_model_finalization_grace",
        message_created_at="2026-09-01T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_model_finalization_grace", "msg_model_finalization_grace", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    await asyncio.wait_for(executor.started.wait(), timeout=0.1)
    await asyncio.sleep(0.03)
    executor.release.set()

    assert job.task is not None
    await job.task

    assert (await service.get(job.job_id)).status == JobStatus.completed
    assert not [
        event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("start_during_grace", [False, True])
async def test_tool_finalization_grace_preserves_result_after_idle_timeout(job_service_factory,
    session_lifecycle_guard, start_during_grace,
) -> None:
    bus = _RecordingBus()
    executor = _ToolFinalizationExecutor()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=executor,
        job_idle_timeout_seconds=0.02,
        job_finalization_grace_seconds=0.1,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_tool_finalization_grace"
    job = JobState(
        job_id="job_tool_finalization_grace",
        session_id=session_id,
        message="浏览器工具已开始，等待结果",
        message_id="msg_tool_finalization_grace",
        message_created_at="2026-09-01T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_tool_finalization_grace", "msg_tool_finalization_grace", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    await asyncio.wait_for(executor.started.wait(), timeout=0.1)
    assert job.task is not None
    async with asyncio.timeout(2):
        while job.current_step != "tool_finalizing":
            await asyncio.sleep(0.005)
        if start_during_grace:
            # 调度器已给旧进展进入收尾，随后监督器才登记工具。
            with job.execution_pause.bounded_operation(1):
                await asyncio.sleep(0.15)
                assert job.status == JobStatus.running
                assert job.current_step == "tool:runPlaywrightCode"
                executor.release.set()
                await job.task
        else:
            executor.release.set()
            await job.task

    assert (await service.get(job.job_id)).status == JobStatus.completed
    assert job.current_step is None
    assert not [
        event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED
    ]


@pytest.mark.asyncio
async def test_finalization_grace_does_not_require_fresh_step_projection(job_service_factory,
    session_lifecycle_guard,
) -> None:
    bus = _RecordingBus()
    executor = _StaleStepFinalizationExecutor()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=executor,
        job_idle_timeout_seconds=0.02,
        job_finalization_grace_seconds=0.1,
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_stale_step_finalization"
    job = JobState(
        job_id="job_stale_step_finalization",
        session_id=session_id,
        message="步骤投影滞后但执行仍在收尾",
        message_id="msg_stale_step_finalization",
        message_created_at="2026-09-01T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_stale_step_finalization", "msg_stale_step_finalization", {}),
    )
    service._jobs[job.job_id] = job
    enqueue_job(service, job, "after_execution")

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    await asyncio.wait_for(executor.started.wait(), timeout=0.1)
    await asyncio.sleep(0.03)
    executor.release.set()

    assert job.task is not None
    await job.task

    assert (await service.get(job.job_id)).status == JobStatus.completed
    assert not [
        event for event in bus.events if event.get("event_type") == EventType.JOB_FAILED
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_status", [JobStatus.failed, JobStatus.timed_out])
async def test_failed_job_preserves_independent_terminal_notification(job_service_factory,
    monkeypatch: pytest.MonkeyPatch,
    session_lifecycle_guard,
    failure_status: JobStatus,
) -> None:
    bus = _RecordingBus()
    service = job_service_factory(
        job_event_bus=bus,
        job_executor=_NeverFinishExecutor(),
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_failed_terminal_followup"
    parent = JobState(
        job_id="job_parent_failed",
        session_id=session_id,
        message="browser readPage failed",
        message_id="msg_parent_failed",
        message_created_at="2026-09-01T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.queued,
        queue_dispatch_policy="after_execution",
        queue_dispatch_boundary="idle",
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_parent_failed", "msg_parent_failed", {}),
    )
    internal_message = internal_message_factory.build(
        kind="terminal_execution_completed",
        control="读取终端最终输出。",
        metadata={"terminal_id": "term_completed"},
    )
    followup = JobState(
        job_id="job_terminal_followup",
        session_id=session_id,
        message=internal_message.content,
        message_id="msg_terminal_followup",
        message_created_at="2026-09-01T00:00:01+00:00",
        agent_id="default",
        status=JobStatus.queued,
        message_metadata=internal_message.metadata,
        queue_dispatch_policy="after_execution",
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_terminal_followup", "msg_terminal_followup", internal_message.metadata),
    )
    user_job = JobState(
        job_id="job_user_retry",
        session_id=session_id,
        message="retry",
        message_id="msg_user_retry",
        message_created_at="2026-09-01T00:00:02+00:00",
        agent_id="default",
        status=JobStatus.queued,
        queue_dispatch_policy="after_execution",
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_user_retry", "msg_user_retry", {}),
    )
    service._jobs.update(
        {
            parent.job_id: parent,
            followup.job_id: followup,
            user_job.job_id: user_job,
        }
    )
    enqueue_job(service, parent, "after_execution")
    started: list[str] = []

    def start_job_task(job: JobState) -> None:
        started.append(job.job_id)
        job.task = None

    monkeypatch.setattr(service, "_start_job_task", start_job_task)
    assert await service._dispatch_next_queued_execution(session_id, thread_id=parent.thread_id)
    assert started == [parent.job_id]
    started.clear()
    parent.status = failure_status
    enqueue_job(service, user_job, "after_execution")
    enqueue_job(service, followup, "after_execution")

    await service._dispatch_after_execution(parent)

    assert followup.status == JobStatus.queued
    assert service._pending_queue.queued_job_ids(session_id) == (followup.job_id,)
    assert started == [user_job.job_id]
    assert service._thread_current_job[(session_id, job_fixture_thread_id(session_id))] == user_job.job_id
    assert not [
        event
        for event in bus.events
        if event.get("job_id") == followup.job_id
        and event.get("event_type") == EventType.JOB_FAILED
    ]


@pytest.mark.asyncio
async def test_pending_dispatch_after_failure_starts_terminal_notification(job_service_factory,
    monkeypatch: pytest.MonkeyPatch,
    session_lifecycle_guard,
) -> None:
    service = job_service_factory(
        job_event_bus=_RecordingBus(),
        job_executor=_NeverFinishExecutor(),
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_failed_followup_race"
    parent = JobState(
        job_id="job_failed_race_parent",
        session_id=session_id,
        message="failed",
        message_id="msg_failed_race_parent",
        message_created_at="2026-09-01T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.failed,
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_failed_race_parent", "msg_failed_race_parent", {}),
    )
    internal_message = internal_message_factory.build(
        kind="terminal_execution_completed",
        control="读取终端最终输出。",
        metadata={"terminal_id": "term_completed"},
    )
    followup = JobState(
        job_id="job_failed_race_followup",
        session_id=session_id,
        message=internal_message.content,
        message_id="msg_failed_race_followup",
        message_created_at="2026-09-01T00:00:01+00:00",
        agent_id="default",
        status=JobStatus.queued,
        message_metadata=internal_message.metadata,
        queue_dispatch_policy="after_execution",
        thread_id=job_fixture_thread_id(session_id),
        execution_binding=_binding("job_failed_race_followup", "msg_failed_race_followup", internal_message.metadata),
    )
    service._jobs.update({parent.job_id: parent, followup.job_id: followup})
    service._thread_current_job[(session_id, job_fixture_thread_id(session_id))] = parent.job_id
    enqueue_job(service, followup, "after_execution")
    started: list[str] = []
    monkeypatch.setattr(
        service,
        "_start_job_task",
        lambda job: started.append(job.job_id),
    )

    assert await service._dispatch_next_queued_execution(session_id, thread_id=job_fixture_thread_id(session_id)) is not None
    assert followup.status == JobStatus.running
    assert started == [followup.job_id]
    assert service._pending_queue.queued_job_ids(session_id) == ()
