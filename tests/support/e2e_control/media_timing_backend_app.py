"""仅在媒体对照的受控后端测量实际 SDK 编码和资源操作。"""

import sys
import time
from contextvars import ContextVar

from openai._utils._json import openapi_dumps

# isort: off
# 先装配受控后端，再载入资源相关的业务入口。
from tests.support.e2e_control.tool_timing_backend_app import app

from app.agents.providers.provider_http_client import _content
from app.core.model_delta_context import _CURRENT_TOOL_INVOCATION
from app.core.phase_observer import observe_phase_sync
from app.runtime.image_preparation import prepare_image
from app.services.business.workspace_resources.operations import ResourceOperations
from app.services.infrastructure.browser_plugin_client import BrowserPluginClient
from app.services.infrastructure.rollout_context.checkpoint.write_queue import ExecutionWrites
from app.services.infrastructure.resource_platform.sources.resource_navigation import ResourceNavigation
from app.testing.model_stream.context import current_model_call_identity
# isort: on

__all__ = ["app"]

# OpenAI SDK 在 HTTPX 接管之前就编码成了字节。仅统计本场景实际模型请求。
_monitor = sys.monitoring
_slot = _monitor.OPTIMIZER_ID
_monitor.use_tool_id(_slot, "media-request-encoding")
_phases = {
    openapi_dumps.__code__: "test.model.encode",
    _content.__code__: "test.model.encode",
    ResourceOperations._acquire_lease.__code__: "test.media.lease_acquire",
    ResourceOperations._release.__code__: "test.media.lease_release",
    BrowserPluginClient.perform.__code__: "test.media.browser_request",
    ResourceNavigation.input_uri.__code__: "test.media.input_uri",
    prepare_image.__code__: "test.media.prepare_image",
}
_starts = {code: ContextVar(phase, default=None) for code, phase in _phases.items()}


def _start(code, _offset):
    if code is _dispatch:
        queue = sys._getframe(1).f_locals["self"]
        _dispatch_start.set((current_model_call_identity().model_call_id, queue._committed, time.monotonic()))
        return
    if _phases[code] == "test.model.encode":
        body = sys._getframe(1).f_locals["obj" if code is openapi_dumps.__code__ else "body"]
        if not isinstance(body, dict) or "messages" not in body or "model" not in body:
            return
        key = current_model_call_identity().model_call_id
    else:
        tool = _CURRENT_TOOL_INVOCATION.get()
        if tool is None:
            return
        key = f"{tool.model_call_id}:tool-call:{tool.tool_call_id}"
    _starts[code].set((key, time.monotonic()))


# 仅计时进程观察写入窗口。按队列身份汇总，禁止持有帧、队列或待写正文。
_submit = ExecutionWrites.submit.__code__
_close = ExecutionWrites.close.__code__
_dispatch = ExecutionWrites.wait_provider_dispatch.__code__
_dispatch_start = ContextVar("dispatch_start")
_queues = {}
_waits = {}


def _suspended(_code, _offset, _value):
    frame = sys._getframe(1)
    # submit 先取得接纳锁并算出 size，之后仅在容量不足时让出事件循环。
    if "size" in frame.f_locals:
        _waits.setdefault(id(frame), time.monotonic())


def _finish(code, _offset, result):
    end = time.monotonic()
    if code is _submit or code is _close or code is _dispatch:
        frame = sys._getframe(1)
        queue = frame.f_locals["self"]
        stats = _queues.setdefault(id(queue), {
            "peakCount": 0, "peakBytes": 0, "blockedWrites": 0, "blockedMs": 0.0,
        })
        if code is _dispatch:
            # 写入容量反压与前组提交等待分别计量，关停时一次上报，不增加派发中的控制往返。
            call, prior, start = _dispatch_start.get()
            stats.setdefault("dispatches", []).append({
                "modelCallId": call, "start": start, "end": end, "prior": prior,
                "floor": queue._dispatch_floor, "committed": queue._committed,
            })
        elif code is _submit:
            stats["peakCount"] = max(stats["peakCount"], queue.position - queue._committed)
            stats["peakBytes"] = max(stats["peakBytes"], queue._bytes)
            if (start := _waits.pop(id(frame), None)) is not None:
                stats["blockedWrites"] += 1
                stats["blockedMs"] += 1000 * (end - start)
        else:
            del _queues[id(queue)]
            session, thread = queue.owner
            observe_phase_sync(thread, "test.execution.writes", details={
                **stats, "session_id": session, "thread_id": thread,
                "accepted": queue.position, "committed": queue._committed, "remainingBytes": queue._bytes,
                "maxCount": queue._max_count, "maxBytes": queue._max_bytes,
            })
        return
    active = _starts[code].get()
    if active is None:
        return
    _starts[code].set(None)
    key, start = active
    details = {"start": start, "end": end}
    if _phases[code] == "test.model.encode":
        if result is None:
            return
        details["encoder"] = "sdk" if code is openapi_dumps.__code__ else "pydantic_core"
        if code is _content.__code__ and (attempt := sys._getframe(1).f_locals.get("attempt")) is not None:
            details["prefixOffset"] = attempt.offset
        details["requestBytes"] = len(result)
    observe_phase_sync(key, _phases[code], details=details)


_monitor.register_callback(_slot, _monitor.events.PY_START, _start)
_monitor.register_callback(_slot, _monitor.events.PY_RETURN, _finish)
for _code in _phases:
    _monitor.set_local_events(_slot, _code, _monitor.events.PY_START | _monitor.events.PY_RETURN)

_monitor.register_callback(_slot, _monitor.events.PY_YIELD, _suspended)
_monitor.set_local_events(_slot, _submit, _monitor.events.PY_RETURN | _monitor.events.PY_YIELD)
_monitor.set_local_events(_slot, _close, _monitor.events.PY_RETURN)
_monitor.set_local_events(_slot, _dispatch, _monitor.events.PY_START | _monitor.events.PY_RETURN)
