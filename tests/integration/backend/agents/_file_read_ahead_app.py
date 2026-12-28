"""只在强退测试进程中观察文件 owner 完成的真实读取。"""

import sys

# isort: off
from tests.support.e2e_control.communication_backend_app import app
from app.core.phase_observer import observe_phase_sync
from app.services.infrastructure.resource_platform.sources.resource_navigation import ResourceNavigation
from app.testing.model_stream.context import current_model_call_identity
# isort: on

__all__ = ["app"]


def _read_returned(_code, _offset, data):
    if data == b"unadopted-file-marker":
        observe_phase_sync(current_model_call_identity().model_call_id, "test.file_read.returned")


_monitor = sys.monitoring
_slot = _monitor.PROFILER_ID
_monitor.use_tool_id(_slot, "read-before-crash")
_monitor.register_callback(_slot, _monitor.events.PY_RETURN, _read_returned)
_monitor.set_local_events(_slot, ResourceNavigation._read_bytes.__code__, _monitor.events.PY_RETURN)
