"""只在恢复样本中暂停原后台消费者，放行后仍由生产实现处理。"""

import os

# isort: off
from tests.support.e2e_control.tool_timing_backend_app import app

from app import workspace_lifecycle
from app.core.phase_observer import observe_phase
from app.runtime.context_compaction import AgentSummarizationCompactor
from app.services.infrastructure.message_stream_store import DisplayQueue

__all__ = ["app"]

_sample = os.environ["BACKYARD_RESTART_SAMPLE"]
_recovery = workspace_lifecycle._request_log_recovery
_display = DisplayQueue._run
_compaction = AgentSummarizationCompactor._observe_stable_items
_idle = workspace_lifecycle.WorkspaceLifespan._run_idle_compaction


def _request_log_recovery(container):
    recover = _recovery(container)

    async def paused():
        await observe_phase(_sample, "restart.diagnostics")
        await recover()

    return paused


async def _deliver(queue):
    await observe_phase(_sample, "restart.display")
    await _display(queue)


async def _idle_compaction(lifespan):
    await observe_phase(_sample, "restart.idle_compaction")
    await _idle(lifespan)


async def _observe(compactor, owner, scope, generation):
    await observe_phase(_sample, "restart.compaction")
    await _compaction(compactor, owner, scope, generation)


workspace_lifecycle._request_log_recovery = _request_log_recovery
workspace_lifecycle.WorkspaceLifespan._run_idle_compaction = _idle_compaction
DisplayQueue._run = _deliver
AgentSummarizationCompactor._observe_stable_items = _observe
