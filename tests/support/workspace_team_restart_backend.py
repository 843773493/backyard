"""通过显式测试宿主中断已提交停用的队列结算。"""

import os
from pathlib import Path

from app.services.business.job.service import JobService
from tests.support.e2e_control.backend_app import (
    app as app,  # noqa: PLC0414 - ASGI 入口保留产品 app。
)

marker = Path(os.environ["BOXTEAM_TEAM_DISABLE_FAULT"])
withdraw_job = JobService.withdraw_collaboration_job


async def withdraw_then_fail(self, record, *, reason="withdrawn", message=None, authorize=None):
    withdrawn = await withdraw_job(self, record, reason=reason, message=message, authorize=authorize)
    if withdrawn and reason == "workspace_team_disabled" and marker.is_file():
        marker.unlink()
        raise OSError("测试中断团队停用结算")
    return withdrawn


JobService.withdraw_collaboration_job = withdraw_then_fail
