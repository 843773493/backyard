from __future__ import annotations

import pytest

from app.core.execution_pause import current_execution_pause
from app.core.job_event_bus import EventType
from app.domain.itemized.execution_admission import (
    ExecutionBinding,
    InternalExecutionIntent,
    TurnExecutionIdentity,
)
from app.schemas.internal_v2.common import JobStatus
from app.services.business.job.runtime_state import JobRuntimeState
from app.services.orchestration.job_execution_service import JobExecutionService


class _AgentExecutionPort:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def run_execution(
        self,
        session_id: str,
        message: str,
        **kwargs: object,
    ) -> str:
        self.execution_pause = current_execution_pause()
        self.calls.append({"session_id": session_id, "message": message, **kwargs})
        return "已执行"


class _JobEventBus:
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    async def publish(self, **event: object) -> None:
        self.events.append(event)


@pytest.fixture
def execution_service() -> tuple[JobExecutionService, _AgentExecutionPort]:
    execution_port = _AgentExecutionPort()
    service = JobExecutionService(
        agent_execution_service=execution_port,  # type: ignore[arg-type]
        job_event_bus=_JobEventBus(),  # type: ignore[arg-type]
    )
    return service, execution_port


@pytest.mark.parametrize(
    "execution_binding",
    [
        TurnExecutionIdentity(
            job_id="job_runtime",
            turn_id="turn_runtime",
            admission_idempotency_key="adm_runtime",
        ),
        InternalExecutionIntent(
            message_id="msg_runtime",
            execution_id="intr_runtime",
            admission_idempotency_key="adm_internal_runtime",
        ),
    ],
)
@pytest.mark.parametrize("resume_checkpoint_id", [None, "original-checkpoint"])
@pytest.mark.asyncio
async def test_run_forwards_full_execution_binding_and_message_identity(
    execution_service: tuple[JobExecutionService, _AgentExecutionPort],
    execution_binding: ExecutionBinding,
    resume_checkpoint_id: str | None,
) -> None:
    service, execution_port = execution_service
    job = JobRuntimeState(
        job_id="job_runtime",
        session_id="ses_runtime",
        thread_id="thr_runtime",
        message="原始消息",
        agent_id="agent_runtime",
        message_id="msg_runtime",
        message_created_at="2026-10-04T00:00:00+00:00",
        execution_binding=execution_binding,
        message_metadata={"source": "ingress"},
        resume_checkpoint_id=resume_checkpoint_id,
    )

    result = await service.run(job)

    assert result == "已执行"
    assert execution_port.execution_pause is job.execution_pause
    assert current_execution_pause() is None
    assert service._bus.events[-1] == {
        "job_id": "job_runtime", "event_type": EventType.JOB_COMPLETED,
        "payload": {"session_id": "ses_runtime", "result": "已执行"},
        "agent_id": "job_service",
    }
    assert job.status == JobStatus.completed
    assert execution_port.calls == [
        {
            "session_id": "ses_runtime",
            "message": "原始消息",
            "thread_id": "thr_runtime",
            "agent_id": "agent_runtime",
            "job_id": "job_runtime",
            "message_id": "msg_runtime",
            "execution_binding": execution_binding,
            "resume_checkpoint_id": resume_checkpoint_id,
            "attachments": [],
            "message_created_at": "2026-10-04T00:00:00+00:00",
            "message_metadata": {"source": "ingress"},
            "progress_reporter": None,
            "protected_operations_settled": job.protected_operations_settled,
        }
    ]
