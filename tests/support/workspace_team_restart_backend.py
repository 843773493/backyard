"""通过显式测试宿主中断已提交停用的队列结算。"""

import os
from pathlib import Path

from app.core.phase_observer import observe_phase
from app.domain.itemized.execution_queue import ExecutionQueueRecord
from app.services.business.job.service import JobService
from app.services.orchestration.execution_queue import ExecutionQueueService
from tests.support.e2e_control.backend_app import (
    app as app,  # noqa: PLC0414 - ASGI 入口保留产品 app。
)

marker = Path(os.environ["BACKYARD_TEAM_DISABLE_FAULT"])
withdraw_job = JobService.withdraw_collaboration_job
claim = ExecutionQueueService.claim


async def withdraw_then_fail(self, record, *, reason="withdrawn", message=None, authorize=None):
    withdrawn = await withdraw_job(self, record, reason=reason, message=message, authorize=authorize)
    if withdrawn and reason == "workspace_team_disabled" and marker.is_file():
        marker.unlink()
        raise OSError("测试中断团队停用结算")
    return withdrawn


JobService.withdraw_collaboration_job = withdraw_then_fail


async def gate_team_claim(self, record, *, completed_execution_id=None):
    if isinstance(record, ExecutionQueueRecord) and record.input.dispatch_prerequisite is not None:
        await observe_phase(record.cursor.admission.job_id, "team.queue.before_claim")
    return await claim(self, record, completed_execution_id=completed_execution_id)


ExecutionQueueService.claim = gate_team_claim
