"""在工具节点输出交给 Saver 后、后继 checkpoint 接纳前暂停真实图。"""

from langchain_core.messages import ToolMessage

# isort: off
# 先绑定测试控制端口和回放，再加载后端装配。
from tests.support.e2e_control.communication_backend_app import app

from app.core.phase_observer import observe_phase
from app.services.infrastructure import rollout_checkpoint_runtime as runtime
# isort: on


class _ObserveToolCheckpoint(runtime.RolloutCheckpointSaver):
    async def aput(self, config, checkpoint, metadata, new_versions):
        queue = self.active_writes()
        if queue is not None and (head := queue.graph.head) is not None and any(
            isinstance(message, ToolMessage)
            for _, channel, value in head.pending_writes if channel == "messages"
            for message in (value if isinstance(value, list) else [value])
        ):
            # 只推迟后继提交，不催写前一批或改写 pending 槽位。
            await observe_phase(queue.owner[1], "test.tool_checkpoint.before_accept", details={
                "parent": head.checkpoint["id"],
            })
        return await super().aput(config, checkpoint, metadata, new_versions)


runtime.RolloutCheckpointSaver = _ObserveToolCheckpoint
__all__ = ["app"]
