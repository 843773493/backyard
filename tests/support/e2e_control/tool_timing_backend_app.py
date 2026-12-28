"""只在本次受控 ASGI 进程观察实际业务函数，不改变工具注册、调度和返回。"""

import json
import sys
import time
from types import CodeType

# isort: off
# 先绑定测试控制端口，再导入生产工具。
from tests.support.e2e_control.backend_app import app

from app.agents.providers.litellm_chat import BackyardLiteLLMChatModel
from app.agents.tools.browser import create_screenshot_page_tool
from app.agents.tools.settings import SettingsSession
from app.agents.workspace_filesystem_tools import configure_workspace_filesystem_tools
from app.core.execution_admission_context import require_current_execution_admission
from app.core.model_delta_context import _CURRENT_TOOL_INVOCATION
from app.core.phase_observer import observe_phase_sync
from app.testing.model_stream.context import current_model_call_identity
# isort: on

__all__ = ["app"]

# PY_START 与 PY_RETURN 不把 await 的挂起/恢复误记为业务函数多次执行。
_monitor = sys.monitoring
_slot = _monitor.PROFILER_ID
_monitor.use_tool_id(_slot, "tool-continuation")
_starts: dict[str, float] = {}


def _operation() -> str:
    current = _CURRENT_TOOL_INVOCATION.get()
    if current is None:
        raise RuntimeError("工具计时缺少原调用身份")
    return f"{current.model_call_id}:tool-call:{current.tool_call_id}"


def _start(_code, _offset):
    key = _operation()
    if key in _starts:
        raise RuntimeError(f"重复进入工具: {key}")
    _starts[key] = time.monotonic()


def _finish(code, _offset, result):
    end = time.monotonic()
    if code is _convert:
        # 固定 Chat 回放的 finish_reason 已确认完整参数。此时尚未进入后续回调和流收尾。
        if result and (result[-1].generation_info or {}).get("finish_reason") == "tool_calls":
            observe_phase_sync(current_model_call_identity().model_call_id, "test.model.tool_response",
                               details={"ready": end})
        return
    key = _operation()
    admission = require_current_execution_admission()
    # PY_RETURN 是业务函数把原始结果交给框架的边界，早于后续投影、提交和通知。
    details = {
        "start": _starts.pop(key), "end": end, "function": code.co_qualname,
        "session_id": admission.session_id, "thread_id": admission.thread_id,
        "job_id": admission.job_id, "execution_id": admission.execution_id,
    }
    if code is _screenshot:
        details["screenshot_uri"] = json.loads(result)["screenshot_uri"]
    observe_phase_sync(key, "test.tool.business", details=details)


_monitor.register_callback(_slot, _monitor.events.PY_START, _start)
_monitor.register_callback(_slot, _monitor.events.PY_RETURN, _finish)
_convert = BackyardLiteLLMChatModel._convert_stream_response_chunk.__code__
_monitor.set_local_events(_slot, _convert, _monitor.events.PY_RETURN)
_read_file, = (code for code in configure_workspace_filesystem_tools.__code__.co_consts
               if isinstance(code, CodeType) and code.co_name == "async_read_file")
_screenshot, = (code for code in create_screenshot_page_tool.__code__.co_consts
                if isinstance(code, CodeType) and code.co_name == "screenshot_page")
for _code in (SettingsSession.run.__code__, _read_file, _screenshot):
    _monitor.set_local_events(_slot, _code, _monitor.events.PY_START | _monitor.events.PY_RETURN)
