from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from app.core.identifier import create_prefixed_id
from app.schemas.internal_v2.node_debug import (
    DebugProfileDefaults,
    ExtensionCatalogBindingAuditDTO,
    NodeDebugActionRecordDTO,
    NodeDebugBindingSnapshotDTO,
    NodeDebugBreakpointDTO,
    NodeDebugEvaluationDTO,
    NodeDebugRunClaim,
    NodeDebugRunReferenceDTO,
    NodeDebugStackFrameDTO,
    NodeDebugStatus,
    NodeDebugVariableDTO,
    NodeDebugWorkspaceActionRecordDTO,
)


class DebugDelivery:
    def __init__(self, *, max_items: int = 64, max_bytes: int = 2 * 1024 * 1024) -> None:
        self.max_items = max_items
        self.max_bytes = max_bytes
        self._pending: deque[tuple[dict[str, object], int]] = deque()
        self._bytes = 0
        self._dropped = 0
        self._available = asyncio.Event()
        self._space = asyncio.Event()
        self.closed = asyncio.Event()

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    @property
    def pending_bytes(self) -> int:
        return self._bytes

    def offer(self, message: dict[str, object], size: int, *, output: bool = False) -> bool:
        if self.closed.is_set():
            return False
        # 输出让出至少一个控制帧的容量。控制已积压则明确结束当前消费者。
        items = self.max_items // 2 if output else self.max_items
        budget = self.max_bytes // 2 if output else self.max_bytes
        if len(self._pending) >= items or self._bytes + size > budget:
            if output:
                self._dropped += 1
                self._available.set()
                return True
            self.close(discard=True)
            return False
        self._pending.append((message, size))
        self._bytes += size
        self._available.set()
        return True

    async def send_control(self, message: dict[str, object], size: int) -> bool:
        """Inspector 控制突发可等待本地消费者腾出容量，慢 DAP 仍独立结清。"""
        if size > self.max_bytes:
            return False
        async with asyncio.timeout(5):
            while not self.closed.is_set() and (
                len(self._pending) >= self.max_items or self._bytes + size > self.max_bytes
            ):
                self._space.clear()
                await self._space.wait()
        return self.offer(message, size)

    async def read(self) -> tuple[int, dict[str, object] | None]:
        await self._available.wait()
        dropped, self._dropped = self._dropped, 0
        message = None
        if self._pending:
            message, size = self._pending.popleft()
            self._bytes -= size
            self._space.set()
        if not self._pending and not self.closed.is_set():
            self._available.clear()
        return dropped, message

    def close(self, *, discard: bool = False) -> None:
        self.closed.set()
        if discard:
            self._pending.clear()
            self._bytes = self._dropped = 0
        self._available.set()
        self._space.set()


#: 仍在推进、尚未进入可核实终态的运行时状态。启动/停止/冲突断言共用同一定义。
ACTIVE_NODE_DEBUG_RUNTIME_STATUSES: frozenset[NodeDebugStatus] = frozenset(
    {"starting", "running", "paused", "stopping", "reconcile_required", "execution_lost"}
)
#: 进程可控制的活体状态（不含停止中与待核实）。
LIVE_NODE_DEBUG_RUNTIME_STATUSES: frozenset[NodeDebugStatus] = frozenset(
    {"starting", "running", "paused"}
)
@dataclass(slots=True)
class NodeDebugInspectorState:
    """单个调试运行时的 Inspector 连接、命令和暂停上下文。"""

    socket: NodeDebugInspectorTransport | None = None
    script_urls: dict[str, str] = field(default_factory=dict)
    scope_object_ids: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    next_command_id: int = 1
    pending_commands: dict[int, asyncio.Future[dict[str, object]]] = field(
        default_factory=dict
    )
    command_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    receiver_task: asyncio.Task[None] | None = None
    variable_hydration_task: asyncio.Task[None] | None = None
    execution_changed: asyncio.Event = field(default_factory=asyncio.Event)
    variables_by_scope: dict[str, dict[str, list[NodeDebugVariableDTO]]] = field(default_factory=dict)


@dataclass(slots=True)
class NodeDebugRuntime:
    """Node Debug 各基础设施模块共享的唯一运行时状态。"""

    session_id: str | None
    thread_id: str | None
    configuration_id: str | None
    workspace_root: Path
    script_path: Path
    relative_script_path: str
    run_id: str = field(default_factory=lambda: create_prefixed_id("op"))
    debugger_binding: NodeDebugBindingSnapshotDTO | None = None
    args: list[str] = field(default_factory=list)
    working_directory: Path | None = None
    launch_profile_name: str | None = None
    profile_defaults: DebugProfileDefaults = frozenset()
    command_timeout_seconds: float = 10.0
    plugin_runtime: NodeDebugPluginRuntimeProtocol | None = None
    target_pid: int | None = None
    target_exit_code: int | None = None
    # 信号退出可能没有退出码；只由原插件的退出事件或状态回执确认。
    target_exited: bool = False
    status: NodeDebugStatus = "starting"
    #: 本次启动唯一的 process instance 身份；旧 generation 的回调不得写新实例。
    process_instance_id: str | None = None
    paused_reason: str | None = None
    paused_breakpoint_ids: set[str] = field(default_factory=set)
    error_message: str | None = None
    call_stack: list[NodeDebugStackFrameDTO] = field(default_factory=list)
    last_stopped_frame: NodeDebugStackFrameDTO | None = None
    inspector: NodeDebugInspectorState = field(default_factory=NodeDebugInspectorState)
    breakpoints: dict[str, NodeDebugBreakpointDTO] = field(default_factory=dict)
    inspector_breakpoint_ids: dict[str, str] = field(default_factory=dict)
    output: list[str] = field(default_factory=list)
    logpoint_error_message: str | None = None
    last_evaluation: NodeDebugEvaluationDTO | None = None
    evaluations: list[NodeDebugEvaluationDTO] = field(default_factory=list)
    actions: list[NodeDebugActionRecordDTO | NodeDebugWorkspaceActionRecordDTO] = field(default_factory=list)
    state_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    process_task: asyncio.Task[None] | None = None
    loaded_source_digests: dict[str, str | None] = field(default_factory=dict)
    requires_restart: bool = False
    source_changed_paths: set[str] = field(default_factory=set)
    closing: bool = False
    dap_subscribers: set[DebugDelivery] = field(default_factory=set)
    pause_generation: int = 0
    configuration_done: bool = False
    on_changed: Callable[[], None] | None = None

    @property
    def owner(self) -> tuple[str, str] | tuple[None, str]:
        if self.session_id is None and self.thread_id is None and self.configuration_id is not None:
            return (None, self.configuration_id)
        if self.session_id is None or self.thread_id is None:
            raise RuntimeError("调试运行缺少完整的 Thread 归属")
        return (self.session_id, self.thread_id)


def run_reference(runtime: NodeDebugRuntime) -> NodeDebugRunReferenceDTO:
    if runtime.debugger_binding is None:
        raise RuntimeError("在册调试运行没有冻结插件绑定")
    return NodeDebugRunReferenceDTO(
        run_id=runtime.run_id, configuration_id=runtime.configuration_id,
        session_id=runtime.session_id, thread_id=runtime.thread_id,
        debugger_binding=runtime.debugger_binding, script_path=runtime.relative_script_path,
        status=runtime.status,
        pause_generation=runtime.pause_generation if runtime.status == "paused" else None,
        error_message=runtime.error_message,
    )


def dap_breakpoint_state(point: NodeDebugBreakpointDTO) -> dict[str, object]:
    return {"backyardBreakpointId": point.breakpoint_id,
            "breakpoint": {"verified": point.verified, "line": point.actual_line or point.line,
                           "message": point.relocation_message}}


def dap_stopped_body(runtime: NodeDebugRuntime) -> dict[str, object]:
    if runtime.paused_breakpoint_ids:
        reason = "breakpoint"
    elif runtime.paused_reason == "exception":
        reason = "exception"
    else:
        reason = "step"
    return {
        "reason": reason,
        "threadId": 1,
        "allThreadsStopped": True,
        "backyardPauseGeneration": runtime.pause_generation,
    }


def publish_dap_event(runtime: NodeDebugRuntime, event: str, body: dict[str, object]) -> None:
    if runtime.on_changed is not None:
        runtime.on_changed()
    if not runtime.dap_subscribers:
        return
    message = {"event": event, "body": body}
    size = len(json.dumps(message, ensure_ascii=False).encode("utf-8"))
    for subscriber in tuple(runtime.dap_subscribers):
        subscriber.offer(message, size, output=event == "output")


def confirm_target_exit(runtime: NodeDebugRuntime, exit_code: int | None) -> None:
    """退出事件与停止回执共用确认点，关闭观察任务前只发布一次终态。"""
    runtime.target_exit_code = exit_code
    if not runtime.target_exited:
        runtime.target_exited = True
        if exit_code is not None:
            publish_dap_event(runtime, "exited", {"exitCode": exit_code})
        publish_dap_event(runtime, "terminated", {})


class NodeDebugCommandSender(Protocol):
    async def __call__(
        self,
        runtime: NodeDebugRuntime,
        method: str,
        params: dict[str, object] | None = None,
    ) -> dict[str, object]: ...


class NodeDebugInspectorTransport(Protocol):
    async def send(self, raw: str) -> None: ...
    def messages(self) -> AsyncIterator[dict[str, object]]: ...
    async def close(self) -> None: ...


class NodeDebugPluginRuntimeProtocol(NodeDebugInspectorTransport, Protocol):
    exit_code: int | None
    pid: int | None
    process_instance_id: str | None

    async def launch(self, payload: dict[str, object]) -> dict[str, object]: ...
    async def stop(self) -> dict[str, object]: ...
    async def status(self) -> dict[str, object]: ...
    def events(self) -> AsyncIterator[dict[str, object]]: ...
    async def close(self) -> None: ...


class NodeDebugActionAppender(Protocol):
    def __call__(
        self,
        runtime: NodeDebugRuntime,
        action: str,
        message: str,
        *,
        actor: Literal["human", "ai", "system"] = "human",
        tool_name: str | None = None,
        tool_call_id: str | None = None,
        extension_catalog_binding: ExtensionCatalogBindingAuditDTO | None = None,
        result: Literal["success", "error"] = "success",
    ) -> None: ...


class NodeDebugPendingActionAppender(Protocol):
    def __call__(
        self,
        session_id: str,
        thread_id: str,
        action: str,
        message: str,
        *,
        actor: Literal["human", "ai", "system"],
        tool_name: str | None = None,
        tool_call_id: str | None = None,
        extension_catalog_binding: ExtensionCatalogBindingAuditDTO | None = None,
        result: Literal["success", "error"] = "success",
    ) -> None: ...


class NodeDebugStopSnapshotClearer(Protocol):
    def __call__(self, runtime: NodeDebugRuntime) -> None: ...


class NodeDebugLaunchClaimReader(Protocol):
    def __call__(
        self, owner: tuple[str, str] | tuple[None, str]
    ) -> NodeDebugRunClaim | None: ...


class NodeDebugLaunchClaimWriter(Protocol):
    async def __call__(self, claim: NodeDebugRunClaim) -> None: ...


class NodeDebugClaimPhaseMarker(Protocol):
    async def __call__(
        self,
        runtime: NodeDebugRuntime,
        phase: Literal["stopping", "execution_lost", "settled"],
        reason: str | None = None,
    ) -> None: ...


class NodeDebugProcessLeaseSettler(Protocol):
    async def __call__(
        self,
        *,
        owner: tuple[str, str] | tuple[None, str],
        process_instance_id: str,
    ) -> None: ...


class NodeDebugSessionManifestWriter(Protocol):
    def __call__(self, session_id: str, thread_id: str) -> None: ...


__all__ = [
    "ACTIVE_NODE_DEBUG_RUNTIME_STATUSES",
    "LIVE_NODE_DEBUG_RUNTIME_STATUSES",
    "NodeDebugActionAppender",
    "NodeDebugClaimPhaseMarker",
    "NodeDebugCommandSender",
    "NodeDebugInspectorState",
    "NodeDebugLaunchClaimReader",
    "NodeDebugLaunchClaimWriter",
    "NodeDebugPendingActionAppender",
    "NodeDebugProcessLeaseSettler",
    "NodeDebugRuntime",
    "NodeDebugSessionManifestWriter",
    "NodeDebugStopSnapshotClearer",
]
