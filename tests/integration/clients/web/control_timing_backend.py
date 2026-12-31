"""控制测试进程内观察真实持久提交、取消广播、暂停门和终态。仅延迟指定的 I/O 或操作。"""

import os
import time
from contextvars import ContextVar
from urllib.parse import parse_qs

# isort: off
from tests.support.e2e_control.backend_app import app
from app.agents.tool_node_adapter import AgentToolNode
from app.core.execution_pause import ExecutionPause
from app.core.model_delta_context import _CURRENT_TOOL_INVOCATION
from app.core.phase_observer import observe_phase, observe_phase_sync
from app.core.turn_execution_scope import CancellationSignal
from app.services.business.job import service
from app.services.business.job.control_service import JobControlService
from app.services.business.job.lifecycle import TERMINAL_JOB_STATUSES
from app.services.business.message_service import MessageService
from app.services.business.session_interrupt_service import SessionInterruptService
from app.services.infrastructure.llm_request_log_reader import LLMRequestLogReader
from app.services.infrastructure.message_stream_store import MessageStreamStore
from app.services.infrastructure.resource_platform.sources.resource_navigation import ResourceNavigation
from app.services.infrastructure.rollout_context.checkpoint.write_queue import ExecutionWrites
from app.services.orchestration.execution_queue import ExecutionQueueService
# isort: on

__all__ = ["app"]

_scenario = os.environ["BACKYARD_STEERING_SCENARIO"]
_request = ContextVar("control_request", default=None)


def _now():
    # 和同机 Chromium performance.timeOrigin + performance.now() 共用 Unix 毫秒。
    return time.time_ns() / 1e6


class _Receive:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (_scenario.endswith("-rollout") and scope["type"] == "http"
                and scope["method"] == "GET" and scope["path"] == "/api/v1/jobs/control"):
            query = parse_qs(scope["query_string"].decode())
            if "test_pressure" in query:
                await _fill(query["thread_id"][0], query["test_pressure"][0])
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/api/v1/jobs/control":
            return await self.app(scope, receive, send)
        token = _request.set({"received": _now()})
        try:
            await self.app(scope, receive, send)
        finally:
            _request.reset(token)


app.add_middleware(_Receive)
_interrupt = MessageService.request_turn_execution_interrupt
_pause = ExecutionQueueService.pause
_bind = JobControlService._bind_pause
_broadcast = CancellationSignal._broadcast
_transition = service.transition_job_status
_clock = ExecutionPause._update_clock
_waiting = {}


def _request_interrupt(self, request):
    timing = _request.get()
    if timing is None:
        return _interrupt(self, request)
    timing.update(storeStart=_now(), operation=request.interrupt_request_id.removeprefix("intr_"),
                  execution=request.admission.execution_id)
    result = _interrupt(self, request)
    if not isinstance(result, str) and result.interrupt_request_id == request.interrupt_request_id:
        timing["committed"] = _now()
        if _scenario == "control-crash":
            timing.update(reminder=result.reminder, event=result.response_metadata["checkpoint_event_id"])
            _crash_targets.add(request.admission.execution_id)
    return result


async def _request_pause(self, *args, **kwargs):
    timing = _request.get()
    if timing is None:
        return await _pause(self, *args, **kwargs)
    timing.update(storeStart=_now(), operation=kwargs["operation_id"], execution=kwargs["execution_id"])
    result = await _pause(self, *args, **kwargs)
    if result is not None:
        timing["committed"] = _now()
    return result


def _cancel(self, reason, hooks):
    _broadcast(self, reason, hooks)
    timing = _request.get()
    if self._parent is None and self.is_cancelled and timing and "committed" in timing and "effective" not in timing:
        timing["effective"] = _now()
        observe_phase_sync(timing["operation"], "control.cancelled", details=timing)


def _bind_gate(self, pause, job):
    _bind(self, pause, job)
    timing = _request.get()
    if timing and "committed" in timing and job and job.execution_pause.requested:
        timing["effective"] = _now()
        observe_phase_sync(timing["operation"], "control.gated", details=timing)
        if job.execution_pause.state == "paused":
            observe_phase_sync(job.job_id, "control.quiet", details={"ms": timing["effective"]})
        else:
            _waiting[job.execution_pause] = job.job_id


def _pause_clock(self):
    _clock(self)
    if self.state == "paused" and self in _waiting:
        observe_phase_sync(_waiting.pop(self), "control.quiet", details={"ms": _now()})


def _status(job, target, **kwargs):
    changed = _transition(job, target, **kwargs)
    if changed and target in TERMINAL_JOB_STATUSES:
        observe_phase_sync(job.job_id, "control.terminal", details={"ms": _now(), "status": target.value})
    return changed


MessageService.request_turn_execution_interrupt = _request_interrupt
ExecutionQueueService.pause = _request_pause
JobControlService._bind_pause = _bind_gate
ExecutionPause._update_clock = _pause_clock
CancellationSignal._broadcast = _cancel
service.transition_job_status = _status

_input = ResourceNavigation.input_uri
_run = AgentToolNode._invoke_one


def _read(self, value):
    tool = _CURRENT_TOOL_INVOCATION.get()
    if tool and tool.tool_call_id.startswith(("control-", "warm-")):
        observe_phase_sync(tool.tool_call_id, "control.read", details={"model": tool.model_call_id})
    return _input(self, value)


async def _run_tool(self, call, *args, **kwargs):
    result = await _run(self, call, *args, **kwargs)
    if call["id"].startswith(("control-", "warm-")):
        await observe_phase(call["id"], "control.return")
    return result


ResourceNavigation.input_uri = _read
AgentToolNode._invoke_one = _run_tool

if _scenario.endswith("-stream"):
    _commit = MessageStreamStore._commit_locked

    async def _commit_event(self, stream_id, kind, payload, **kwargs):
        if kind == "block.delta":
            await observe_phase(kwargs.get("model_call_id") or payload["model_call_id"], "control.stream")
        return await _commit(self, stream_id, kind, payload, **kwargs)

    MessageStreamStore._commit_locked = _commit_event

if _scenario.endswith("-diagnostics"):
    _publish = LLMRequestLogReader._publish

    def _publish_log(self, item):
        for call in item.model_call_ids:
            observe_phase_sync(call, "control.diagnostic")
        return _publish(self, item)

    LLMRequestLogReader._publish = _publish_log

    _changes = JobControlService.changes

    async def _slow_observer(self, *args, **kwargs):
        async for frame in _changes(self, *args, **kwargs):
            yield frame
            if getattr(frame, "state", None) == "running":
                await observe_phase(frame.thread_id, "control.subscription", details={"job": frame.job_id})

    JobControlService.changes = _slow_observer


if _scenario.endswith("-rollout"):
    _windows = {}
    _open = ExecutionWrites.__init__

    def _register(self, saver, session_id, thread_id, **kwargs):
        _open(self, saver, session_id, thread_id, **kwargs)
        _windows[thread_id] = self

    ExecutionWrites.__init__ = _register

    async def _fill(thread, key):
        # 向原窗口提交测试回调，首项在实际写线程等待。使用默认容量，不复制或改写业务记录。
        queue = _windows.pop(thread)
        await queue.flush()
        executed = 0

        def count(*, writer_connection):
            nonlocal executed
            assert writer_connection.in_transaction
            executed += 1

        def drained():
            observe_phase_sync(key, "control.drained", details={"count": executed})

        def wait():
            depth = queue.position - queue._committed
            observe_phase_sync(key, "control.full", details={"count": depth, "capacity": queue._max_count})

        for index in range(queue._max_count):
            await queue.submit(count, retained=key, metadata_only=True, before_transaction=wait if index == 0 else None,
                               on_committed=drained if index == queue._max_count - 1 else None)


if _scenario == "control-natural":
    _select = service.JobService.bind_thread_interrupt

    async def _selected(self, session_id, thread_id, operation_id, **kwargs):
        binding = await _select(self, session_id, thread_id, operation_id, **kwargs)
        await observe_phase(binding.execution_id, "control.selected", details={"operation": operation_id})
        return binding

    service.JobService.bind_thread_interrupt = _selected


if _scenario == "control-crash":
    # 只拦本进程实际受理的请求，新进程按原 owner 正常补投影。
    _crash_targets = set()
    _project = MessageStreamStore._project_interrupt_locked
    _remind = SessionInterruptService._append_interrupt_reminder

    # 两个写入点都停在原 owner 入口。驱动核对取消广播、持久身份和两个屏障后才放行强退。
    async def _crash_before_projection(self, stream_id, request):
        if request.admission.execution_id not in _crash_targets:
            return await _project(self, stream_id, request)
        await observe_phase(request.admission.execution_id, "control.before_projection")
        os._exit(97)

    def _block_reminder(self, *, execution_id, **kwargs):
        if execution_id not in _crash_targets:
            return _remind(self, execution_id=execution_id, **kwargs)
        observe_phase_sync(execution_id, "control.before_reminder")
        raise RuntimeError("强退测试不得放行原提醒写入")

    MessageStreamStore._project_interrupt_locked = _crash_before_projection
    SessionInterruptService._append_interrupt_reminder = _block_reminder
