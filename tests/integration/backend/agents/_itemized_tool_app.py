"""只在强退测试进程中观察真实文件读取及工具结果交接。"""

import sys

# isort: off
from tests.support.e2e_control.communication_backend_app import app
from app.core.phase_observer import observe_phase, observe_phase_sync
from app.services.orchestration.execution import runner
from tests.support.e2e_control.tool_observations import ObservedCanonicalItemSink
from app.services.infrastructure.resource_platform.sources.resource_navigation import ResourceNavigation
from app.core.model_delta_context import current_model_tool_invocation
# isort: on

__all__ = ["app"]


class _BeforeHandoff(ObservedCanonicalItemSink):
    async def complete_tool_result(self, completion):
        await observe_phase(completion.tool_call_id, "test.tool_result.before_handoff")
        return await super().complete_tool_result(completion)


runner.CanonicalItemSink = _BeforeHandoff


def _read_returned(_code, _offset, data):
    if data == b"not-delivered-marker":
        observe_phase_sync(current_model_tool_invocation().model_call_id, "test.file_read.returned")


_monitor = sys.monitoring
_slot = _monitor.PROFILER_ID
_monitor.use_tool_id(_slot, "read-before-crash")
_monitor.register_callback(_slot, _monitor.events.PY_RETURN, _read_returned)
_monitor.set_local_events(_slot, ResourceNavigation._read_bytes.__code__, _monitor.events.PY_RETURN)
