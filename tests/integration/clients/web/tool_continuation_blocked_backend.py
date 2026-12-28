"""每个进程只观测一个真实 Turn。仅在回放已实收、首帧尚未发出时切换屏障。"""

import asyncio
import gc
import hashlib
import os
import sys
import time
from collections import defaultdict, deque
from contextvars import ContextVar
from threading import Event
from types import CodeType

# isort: off
from tests.support.e2e_control.media_timing_backend_app import app as backend

from langgraph.prebuilt import ToolNode
from app.agents import llm_logging_middleware
from app.agents.model_call_execution import ModelCallExecution, _accepted_response_items
from app.agents.model_call_graph import create_model_call_agent
from app.agents.tool_invocation_context import ToolInvocationContextMiddleware
from app.core.phase_observer import observe_phase_sync
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id, scoped_tool_call_id
from app.services.infrastructure.provider_usage.capture import observe_async_send
from app.services.infrastructure.rollout_context.checkpoint.active_selection import ActiveSelection
from app.services.orchestration.event_stream.processor import process_agent_event_stream
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from app.testing.model_stream.context import current_model_call_identity
from app.services.infrastructure.llm_request_log_reader import LLMRequestLogReader
from app.services.infrastructure.llm_request_logs.pending import PendingLogs
from app.services.infrastructure.message_stream_store import DisplayQueue, MessageStreamWriter
from app.services.infrastructure.rollout_context.checkpoint import write_queue
from app.services.infrastructure.rollout_context.checkpoint.write_queue import ExecutionWrites
from app.testing.model_stream.transport import ModelStreamHTTPTransport
# isort: on

_mode = os.environ["BACKYARD_BLOCKED_CONSUMER"]
_count = int(os.environ["BACKYARD_BLOCKED_READS"])
_gate = Event()
_gate.set()
_observer_gate = Event()
_observer_gate.set()
_next_commit = Event()
_next_commit.set()
_windows = []
_batches = []
_accepted = deque()
_logs = []
_published = []
_encoded = []
_display = []
_delivered = []
_calls = []
_queue = None
_pending = None
_hash_bytes = []
_collections = []
_marks = defaultdict(dict)
_graph = ContextVar("graph")
_execution = ContextVar("execution")
_prepare = ContextVar("prepare")
_tool_node = ContextVar("tool_node")
_tool_run = ContextVar("tool_run")
_tool_context = ContextVar("tool_context")
_waits = {}
_queue_waits = []

_request = ModelStreamHTTPTransport.handle_async_request
_submit = ExecutionWrites.submit
_finish = ExecutionWrites._finish
_commit = ExecutionWrites._commit
_emit = DisplayQueue.submit
_observe = MessageStreamRuntime._observe_normalized_block
_deliver = MessageStreamWriter.commit
_enqueue = PendingLogs.submit
_publish = LLMRequestLogReader._publish
_encode = llm_logging_middleware.encode_log


async def _receive(self, *args, **kwargs):
    response = await _request(self, *args, **kwargs)
    index = len(_calls)
    _calls.append(time.monotonic())
    # 首次读单列。每两次暖读后统一留出模型等待，让原写入器按自身调度追平。
    if index % 2:
        if _mode == "rollout":
            # C 已实收，才允许 B 的写入完成。
            _next_commit.set()
        if (_mode != "diagnostics" or index == _count) and (_mode != "block_close" or index >= 3):
            _gate.set()
        if index == 5:
            _observer_gate.set()
        target = _queue.position
        await asyncio.wait_for(_queue.wait_committed(target), timeout=15)
    if index == 0 and _mode in ("diagnostics", "block_close"):
        _gate.clear()
        if _mode == "block_close":
            _observer_gate.clear()
    if index % 2 and index < _count and _mode in ("display", "rollout"):
        _gate.clear()
    return response


def _block(gate=_gate, **details):
    start = time.monotonic()
    released = gate.wait(timeout=30)
    _windows.append({"start": start, "end": time.monotonic(), "released": released, **details})
    if not released:
        raise TimeoutError(f"{_mode} 等待下一请求实收超时")


async def _admit(self, *args, **kwargs):
    global _queue
    position = await _submit(self, *args, **kwargs)
    _queue = self
    _accepted.append(time.monotonic())
    return position


def _write(self, batch):
    if _mode == "rollout" and not _gate.is_set():
        _block()
    if _mode == "rollout" and self._committed >= self._dispatch_floor and not _next_commit.wait(timeout=30):
        raise TimeoutError("上一组已提交，派发仍等待本组写入")
    return _commit(self, batch)


def _settled(self, result, count, size, callback):
    _finish(self, result, count, size, callback)
    now = time.monotonic()
    oldest = _accepted[0]
    for _ in range(count):
        _accepted.popleft()
    _batches.append({"at": now, "count": count, "oldestMs": (now - oldest) * 1000})


async def _observe_block(self, event_type, payload):
    if _mode == "block_close" and event_type == "block.completed" and not _observer_gate.is_set():
        await asyncio.to_thread(_block, _observer_gate, phase="afterCommit", block=payload["block_id"])
    await _observe(self, event_type, payload)


async def _show(self, event_type, *args, **kwargs):
    # 同一正文块先阻塞实际发布，放行并取得原回执后再单独暂停它的展示观察。
    if _mode == "block_close" and event_type == "block.completed" and not _gate.is_set():
        await asyncio.to_thread(_block, phase="beforeCommit", block=kwargs["block_id"])
    if _mode == "display" and not _gate.is_set() and self._display and self._display.worker is asyncio.current_task():
        await asyncio.to_thread(_block)
    event = await _deliver(self, event_type, *args, **kwargs)
    if _mode == "block_close" and event["type"] == "block.completed" and not _observer_gate.is_set():
        _windows[-1].update(committed=time.monotonic(), seq=event["event_seq"], call=event["model_call_id"])
    if event["type"] == "tool.completed":
        _delivered.append({"at": time.monotonic(), "seq": event["event_seq"], "call": event["model_call_id"]})
    return event


async def _queue_display(self, *args, **kwargs):
    accepted = await _emit(self, *args, **kwargs)
    # 展示与历史定位共享额度，条数和字节必须取自同一份预算。
    _display.append({"accepted": accepted, "count": self.budget.count, "bytes": self.budget.used})
    return accepted


def _log(self, candidate, limit):
    global _pending
    _pending = self
    _enqueue(self, candidate, limit)
    _logs.append({"calls": sorted(candidate.model_call_ids), "count": self._records, "bytes": self._bytes})


def _publish_log(self, item):
    if _mode == "diagnostics" and not _gate.is_set():
        _block()
    _published.append({"calls": sorted(item.model_call_ids), "limits": self.limits(item.purpose)})
    return _publish(self, item)


def _encode_log(*args):
    start = time.monotonic()
    body = _encode(*args)
    _encoded.append({"bytes": len(body) if body else None, "ms": (time.monotonic() - start) * 1000})
    return body


def _gc(phase, info):
    if phase == "start":
        _collections.append({"generation": info["generation"], "start": time.monotonic()})
    elif _collections:
        _collections[-1]["end"] = time.monotonic()


def _record_hash(_code, _offset, function, value):
    if function is hashlib.sha256:
        _hash_bytes.append(len(value))


# 在本次尝试交回真实 callback_model_call_id 时绑定准备时间。只保留单调时钟与原调用身份。
_graph_node, = (code for code in create_model_call_agent.__code__.co_consts
                if isinstance(code, CodeType) and code.co_name == "amodel_node")
_scope_close, = (code for code in process_agent_event_stream.__code__.co_consts
                 if isinstance(code, CodeType) and code.co_name == "close_model_scope")
_starts = {ModelCallExecution.aexecute.__code__: _execution, ModelCallExecution._aprepare.__code__: _prepare,
           ToolNode._afunc.__code__: _tool_node, ToolNode._arun_one.__code__: _tool_run,
           ToolInvocationContextMiddleware.awrap_tool_call.__code__: _tool_context}


def _enter(code, _offset):
    now = time.monotonic()
    if code in _starts:
        _starts[code].set(now)
    elif code is _graph_node:
        _graph.set({"start": now})
    elif code is _scope_close:
        _marks[sys._getframe(1).f_locals["run_id"]]["scopeClosing"] = now
    elif code is observe_async_send.__code__:
        _marks[current_model_call_identity().model_call_id]["send"] = now
    else:
        _marks[sys._getframe(1).f_locals["callback_id"]]["selectionStart"] = now


def _suspend(code, _offset, _value):
    if code is ExecutionWrites.wait_provider_dispatch.__code__:
        queue = sys._getframe(1).f_locals["self"]
        # A 阻塞期间允许 B 抵达。观察 C 在真实派发门挂起后只放行到 A 的提交位置。
        if not _gate.is_set() and queue._committed < queue._dispatch_floor:
            _next_commit.clear()
            _gate.set()
        return
    _waits.setdefault(id(sys._getframe(1)), time.monotonic())


def _leave(code, _offset, result):
    now = time.monotonic()
    frame = sys._getframe(1)
    if code in (_submit.__code__, _emit.__code__):
        if (start := _waits.pop(id(frame), None)) is not None:
            _queue_waits.append({"queue": code.co_qualname, "start": start, "end": now})
    elif code is ActiveSelection.append.__code__:
        for item in result:
            if item.semantic_kind in ("tool_call", "tool_result"):
                identity = item.projection_identity
                key = scoped_tool_call_id(identity.model_call_id, provider_tool_call_id(identity, item.tool_call_id))
                # 图和实时通知可以先后接纳同一结果的两个载体。只取第一次。
                _marks[key].setdefault(item.semantic_kind, now)
    elif code is _accepted_response_items.__code__:
        _marks[frame.f_locals["model_call_id"]]["adopted"] = now
    elif code is _scope_close:
        _marks[frame.f_locals["run_id"]]["scopeClosed"] = now
    elif code is ModelCallExecution.aexecute.__code__:
        _marks[frame.f_locals["prepared"]["callback_model_call_id"]]["executionDone"] = now
    elif code is _graph_node:
        _marks[_graph.get()["call"]]["graphDone"] = now
    elif code is ToolInvocationContextMiddleware._bind.__code__:
        identity = frame.f_locals["projection_identity"]
        key = scoped_tool_call_id(identity.model_call_id, provider_tool_call_id(identity, frame.f_locals["tool_call_id"]))
        _marks[key].update(toolNode=_tool_node.get(), toolRun=_tool_run.get(), context=_tool_context.get(), bound=now)
    elif code is ModelCallExecution._complete_preparation.__code__:
        _marks[frame.f_locals["callback_id"]]["selectionEnd"] = now
    elif code is ModelCallExecution._aprepare.__code__:
        _graph.get()["call"] = result["callback_model_call_id"]
        _marks[result["callback_model_call_id"]].update(
            graph=_graph.get()["start"], execution=_execution.get(), prepare=_prepare.get(), prepared=now,
        )


gc.callbacks.append(_gc)
_monitor = sys.monitoring
_slot = _monitor.COVERAGE_ID
_monitor.use_tool_id(_slot, "tool-handoff")
_monitor.register_callback(_slot, _monitor.events.PY_START, _enter)
_monitor.register_callback(_slot, _monitor.events.PY_RETURN, _leave)
_monitor.register_callback(_slot, _monitor.events.PY_YIELD, _suspend)
for _code in (*_starts, observe_async_send.__code__):
    _monitor.set_local_events(_slot, _code, _monitor.events.PY_START)
for _code in (_graph_node, _scope_close, ModelCallExecution.aexecute.__code__, ModelCallExecution._aprepare.__code__,
              ModelCallExecution._complete_preparation.__code__):
    _monitor.set_local_events(_slot, _code, _monitor.events.PY_START | _monitor.events.PY_RETURN)
for _code in (_accepted_response_items.__code__, ToolInvocationContextMiddleware._bind.__code__, ActiveSelection.append.__code__):
    _monitor.set_local_events(_slot, _code, _monitor.events.PY_RETURN)
for _code in (_submit.__code__, _emit.__code__):
    _monitor.set_local_events(_slot, _code, _monitor.events.PY_YIELD | _monitor.events.PY_RETURN)
if _mode == "rollout":
    _monitor.set_local_events(_slot, ExecutionWrites.wait_provider_dispatch.__code__, _monitor.events.PY_YIELD)
_monitor.register_callback(_slot, _monitor.events.CALL, _record_hash)
_monitor.set_local_events(_slot, LLMRequestLogReader.append.__code__, _monitor.events.CALL)
ModelStreamHTTPTransport.handle_async_request = _receive
ExecutionWrites.submit = _admit
ExecutionWrites._commit = _write
ExecutionWrites._finish = _settled
MessageStreamRuntime._observe_normalized_block = _observe_block
MessageStreamWriter.commit = _show
DisplayQueue.submit = _queue_display
PendingLogs.submit = _log
LLMRequestLogReader._publish = _publish_log
llm_logging_middleware.encode_log = _encode_log


async def app(scope, receive, send):
    await backend(scope, receive, send)
    if scope["type"] == "lifespan":
        gc.callbacks.remove(_gc)
        observe_phase_sync(_mode, "test.blocked.settled", details={
            "gc": _collections, "hashBytes": _hash_bytes, "marks": _marks, "queueWaits": _queue_waits,
            "windows": _windows, "responses": _calls, "batches": _batches, "display": _display,
            "delivered": _delivered,
            "batchIntervalMs": 1000 * write_queue._BATCH_INTERVAL_SECONDS,
            "logs": _logs, "published": _published, "encoded": _encoded,
            "diagnosticCounts": _pending.counts if _pending else None,
            "remainingRecords": PendingLogs._records, "remainingBytes": PendingLogs._bytes,
        })
