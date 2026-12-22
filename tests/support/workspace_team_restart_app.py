"""真实候选 Backend 就绪后、提交前的单请求故障入口。"""

from functools import partial

import app.gateway.lifespan as gateway_lifespan
from app.gateway.runtime import local_workspace
from app.gateway.runtime.controller import GatewayWorkspaceRuntimeController
from app.gateway.runtime.workspace_process import start_local_backend_process
from tests.support.e2e_control.gateway_app import (
    app as app,  # noqa: PLC0414 - ASGI 入口保留产品 app。
)


class TeamRestartFaultController(GatewayWorkspaceRuntimeController):
    async def _resolve_pending_restart(self, target, *, candidate_ref, health_proof, request_id):
        if request_id == "team-fail-before-config-commit":
            # 候选已经返回实际健康证明，随后恢复、记录和重试仍由原 controller 完成。
            assert health_proof.candidate_id
            raise OSError("测试中断候选配置提交")
        await super()._resolve_pending_restart(
            target, candidate_ref=candidate_ref, health_proof=health_proof, request_id=request_id,
        )


gateway_lifespan.GatewayWorkspaceRuntimeController = TeamRestartFaultController
local_workspace.start_local_backend_process = partial(
    start_local_backend_process, asgi_app="tests.support.workspace_team_restart_backend:app",
)
