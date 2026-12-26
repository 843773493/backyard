from __future__ import annotations

from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.abstractions.job_event_bus import JobEventBusProtocol
from app.abstractions.job_executor import JobRuntimeStateProtocol
from app.abstractions.job_step_executor import JobStepExecutor
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.execution_pause import bind_execution_pause
from app.core.job_event_bus import EventType
from app.schemas.internal_v2.common import JobStatus
from app.services.business.job.lifecycle import transition_job_status
from app.services.infrastructure.client_actions import ClientActions


class JobExecutionService:
    def __init__(
        self,
        *,
        agent_execution_service: JobStepExecutor,
        job_event_bus: JobEventBusProtocol,
        client_actions: ClientActions | None = None,
    ) -> None:
        self._agent_execution_service = agent_execution_service
        self._client_actions = client_actions or ClientActions()
        self._bus = job_event_bus

    async def run(self, job: JobRuntimeStateProtocol) -> str:
        transition_job_status(job, JobStatus.running)

        # job 由创建方以独立执行根（``contextvars.Context()``）启动，不继承请求级
        # 上下文；这里显式把注入的真实 gateway_id 绑定到本执行根，供 gateway scope
        # 的 skill catalog 推导 scope_id。缺失时保持未绑定，由消费方 fail-closed。
        gateway_token = set_current_gateway_id(getattr(job, "gateway_id", None))
        # 同一执行根显式绑定创建请求的权威 request_id；job 由空 Context 启动，
        # 不继承请求级上下文，因此必须随 job 携带，MUST NOT 在此补造第二个 ID。
        request_id_token = set_current_request_id(getattr(job, "request_id", None))

        with bind_execution_pause(job.execution_pause), self._client_actions.execution(
            job.session_id, job.thread_id, job.message_id, job.job_id,
        ):
            try:
                result = await self._agent_execution_service.run_step(
                    job.session_id,
                    job.message,
                    thread_id=job.thread_id,
                    agent_id=job.agent_id,
                    job_id=job.job_id,
                    message_id=job.message_id,
                    execution_binding=job.execution_binding,
                    resume_checkpoint_id=job.resume_checkpoint_id,
                    attachments=job.attachments,
                    message_created_at=job.message_created_at,
                    message_metadata=job.message_metadata,
                    progress_reporter=getattr(job, "progress_reporter", None),
                    protected_operations_settled=job.protected_operations_settled,
                )
            finally:
                reset_current_gateway_id(gateway_token)
                reset_current_request_id(request_id_token)

        result_text = result if isinstance(result, str) else str(result)

        transition_job_status(job, JobStatus.completed)
        job.progress = 100

        await self._bus.publish(
            job_id=job.job_id,
            event_type=EventType.JOB_COMPLETED,
            payload={"session_id": job.session_id, "result": result_text},
            agent_id="job_service",
        )
        return result_text
