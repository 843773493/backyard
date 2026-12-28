"""真实启动恢复取得已提交的失联终态后，在展示镜像之前强退。"""

import os

# isort: off
# 先绑定测试控制端口和回放，再加载后端容器。
from tests.support.e2e_control.communication_backend_app import app

from app import container
from app.core.phase_observer import observe_phase
from app.domain.itemized.execution_admission import ExecutionAdmission, ExecutionTerminalResult
from app.services.infrastructure.message_stream_store import MessageStreamStore
# isort: on


class _ExitBeforeMirror(MessageStreamStore):
    async def mirror_terminal_result(
        self, turn_stream_id: str, admission: ExecutionAdmission, terminal: ExecutionTerminalResult,
        *, display_gap: bool = False,
    ):
        if terminal.outcome == "execution_lost":
            await observe_phase(admission.job_id, "test.recovery.before_mirror", details={
                "stream": turn_stream_id, "execution": admission.execution_id, "commit": terminal.commit_id,
            })
            os._exit(68)
        return await super().mirror_terminal_result(turn_stream_id, admission, terminal, display_gap=display_gap)


container.MessageStreamStore = _ExitBeforeMirror
__all__ = ["app"]
