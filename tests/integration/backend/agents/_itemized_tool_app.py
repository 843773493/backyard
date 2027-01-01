"""只在强退测试进程中观察真实文件读取及工具结果交接。"""

import sys
from datetime import datetime, timedelta

# isort: off
from tests.support.e2e_control.communication_backend_app import app
from app.core.phase_observer import observe_phase, observe_phase_sync
from app.services.orchestration.execution import runner
from tests.support.e2e_control.tool_observations import ObservedCanonicalItemSink
from app.services.infrastructure.resource_platform.sources.resource_navigation import ResourceNavigation
from app.core.model_delta_context import current_model_tool_invocation
from app.services.infrastructure.rollout_context.checkpoint.message_codec import LangChainMessageCodec
from app.services.infrastructure.rollout_history import paging
# isort: on

__all__ = ["app"]


# 只在隔离后端压小轮廓页，模拟完整响应先创建、后提交时的独立时钟。
_result_times: dict[str, datetime] = {}
_original_items = LangChainMessageCodec.items_for_message


def _interleaved_items(self, message, **kwargs):
    model = kwargs.get("model_call_id") or self.model_call_id(message)
    if model in _result_times and getattr(message, "tool_calls", None) and not kwargs.get("canonical_items"):
        kwargs["timestamp"] = (_result_times[model] - timedelta(microseconds=8325)).isoformat()
    return _original_items(self, message, **kwargs)


LangChainMessageCodec.items_for_message = _interleaved_items


class _BeforeHandoff(ObservedCanonicalItemSink):
    async def complete_tool_result(self, completion):
        await observe_phase(completion.tool_call_id, "test.tool_result.before_handoff")
        item = await super().complete_tool_result(completion)
        if completion.tool_call_id.endswith(":tool-call:call-1-first") and item.payload.get("name") == "exec_command":
            paging._ACTIVITY_OUTLINE_ITEM_LIMIT = 2
            _result_times[completion.model_call_id] = datetime.fromisoformat(item.created_at)
        return item


runner.CanonicalItemSink = _BeforeHandoff


def _read_returned(_code, _offset, data):
    if data == b"not-delivered-marker":
        observe_phase_sync(current_model_tool_invocation().model_call_id, "test.file_read.returned")


_monitor = sys.monitoring
_slot = _monitor.PROFILER_ID
_monitor.use_tool_id(_slot, "read-before-crash")
_monitor.register_callback(_slot, _monitor.events.PY_RETURN, _read_returned)
_monitor.set_local_events(_slot, ResourceNavigation._read_bytes.__code__, _monitor.events.PY_RETURN)
