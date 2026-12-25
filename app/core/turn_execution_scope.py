from __future__ import annotations

import asyncio
import inspect
import json
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from backyard_plugin_sdk.lifecycle import LifetimeHandle, LifetimeScope

from app.core.failures import failure_detail
from app.core.phase_observer import observe_phase
from app.core.shielded_cleanup import run_sync_shielded

if TYPE_CHECKING:
    from app.domain.itemized.execution_admission import ExecutionAdmission
    from app.domain.itemized.records import CanonicalItemRecord


class ScopeCancelledError(RuntimeError):
    """运行时操作收到结构化取消请求。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"运行时 scope 已取消: reason={reason}")


class ScopeDeadlineExceededError(ScopeCancelledError):
    """局部操作超时；不会自动升级为 Turn 级用户中断。"""


_CURRENT_TURN_SCOPE: ContextVar[TurnExecutionScope | None] = ContextVar(
    "backyard_current_turn_execution_scope",
    default=None,
)


def set_current_turn_execution_scope(scope: TurnExecutionScope | None) -> Token[TurnExecutionScope | None]:
    return _CURRENT_TURN_SCOPE.set(scope)


def reset_current_turn_execution_scope(token: Token[TurnExecutionScope | None]) -> None:
    _CURRENT_TURN_SCOPE.reset(token)


def get_current_turn_execution_scope() -> TurnExecutionScope | None:
    return _CURRENT_TURN_SCOPE.get()


CancellationHook = Callable[[str], Awaitable[None] | None]
CleanupHook = Callable[[], Awaitable[None] | None]


class CancellationSignal:
    """只负责取消通知、原因和 hook 的窄职责信号。"""

    def __init__(
        self,
        parent: CancellationSignal | None = None,
        *,
        lifetime_scope: LifetimeScope,
    ) -> None:
        self._lifetime_scope = lifetime_scope
        self._cancelled = False
        self._reason: str | None = None
        self._event = asyncio.Event()
        self._hooks: dict[int, CancellationHook] = {}
        self._next_hook_id = 0
        self._parent = parent
        self._parent_hook_id: int | None = None
        if parent is not None:
            if parent.is_cancelled:
                self._cancelled = True
                self._reason = parent.reason or "parent_cancelled"
                self._event.set()
            else:
                self._parent_hook_id = parent.add_hook(self._cascade_from_parent)

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    @property
    def reason(self) -> str | None:
        return self._reason

    def add_hook(self, hook: CancellationHook) -> int:
        if self._lifetime_scope.state != "open":
            raise RuntimeError("已关闭的 CancellationSignal 不能注册 hook")
        hook_id = self._next_hook_id
        self._next_hook_id += 1
        self._hooks[hook_id] = hook
        if self._cancelled:
            result = hook(self._reason or "cancelled")
            if inspect.isawaitable(result):
                self._lifetime_scope.start_task(lambda: result, label="late-cancel-hook")
        return hook_id

    def remove_hook(self, hook_id: int) -> None:
        self._hooks.pop(hook_id, None)

    def detach_parent(self) -> None:
        """关闭 child 时解除父取消信号引用，避免已关闭 child 被继续调用。"""
        if self._parent is not None and self._parent_hook_id is not None:
            self._parent.remove_hook(self._parent_hook_id)
            self._parent_hook_id = None

    async def cancel(self, reason: str) -> bool:
        if self._cancelled:
            return False
        if not reason:
            raise ValueError("CancellationSignal.cancel 缺少取消原因")
        self._cancelled = True
        self._reason = reason
        self._event.set()
        errors: list[Exception] = []
        for hook in tuple(self._hooks.values()):
            try:
                result = hook(reason)
                if inspect.isawaitable(result):
                    await result
            except Exception as error:  # noqa: BLE001
                errors.append(error)
        if errors:
            raise ExceptionGroup("取消 hook 执行失败", errors)
        return True

    def raise_if_cancelled(self) -> None:
        if self._cancelled:
            raise ScopeCancelledError(self._reason or "cancelled")

    async def wait(self) -> str:
        """等待取消通知；这里只暴露取消广播，不承载其它控制语义。"""
        await self._event.wait()
        return self._reason or "cancelled"

    async def _cascade_from_parent(self, reason: str) -> None:
        await self.cancel(reason)


MODEL_CALL_ENDED_FOR_STEERING_EVENT = "backyard_model_call_ended_for_steering"


@dataclass(slots=True)
class ModelResponseBoundary:
    """本次模型响应结算与整批准入的短期交接，不保存输入或恢复状态。"""

    model_call_id: str
    started: bool = False
    decision: asyncio.Future[tuple[CanonicalItemRecord, ...] | None] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future(),
    )
    settled: asyncio.Future[None] = field(default_factory=lambda: asyncio.get_running_loop().create_future())


@dataclass(slots=True, eq=False)
class TurnExecutionScope:
    """单个 Turn 的进程内执行边界，不是持久化恢复权威。"""

    turn_stream_id: str
    deadline: float | None = None
    parent: TurnExecutionScope | None = None
    admission: ExecutionAdmission | None = None
    control_inbox: AgentControlInbox | None = field(default=None, init=False)
    # 唤醒提示。候选及替换资格由 Thread 持久输入 owner 决定。
    steering_input_available: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    model_response_boundary: ModelResponseBoundary | None = field(default=None, init=False)
    cancellation_signal: CancellationSignal = field(init=False)
    _lifetime_scope: LifetimeScope = field(init=False)
    _abort_hooks: dict[int, CancellationHook] = field(default_factory=dict, init=False)
    _next_abort_hook_id: int = field(default=0, init=False)
    _active_operation: TurnExecutionScope | None = field(default=None, init=False)
    _deadline_handle: asyncio.TimerHandle | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self._lifetime_scope = LifetimeScope(
            f"turn:{self.turn_stream_id}",
            parent=self.parent._lifetime_scope if self.parent is not None else None,
        )
        parent_signal = self.parent.cancellation_signal if self.parent else None
        self.cancellation_signal = CancellationSignal(
            parent_signal, lifetime_scope=self._lifetime_scope,
        )
        self.cancellation_signal.add_hook(self._run_abort_hooks)
        self._lifetime_scope.register(self._release_process_state, label="turn-state")
        if self.deadline is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self._deadline_handle = loop.call_later(
                    max(0.0, self.deadline - time.monotonic()),
                    self._schedule_deadline_cancel,
                )
    @property
    def is_closed(self) -> bool:
        return self._lifetime_scope.is_closed

    @property
    def lifetime_scope(self) -> LifetimeScope:
        """暴露唯一通用释放 owner；不携带 Turn 业务状态。"""
        return self._lifetime_scope

    def child(
        self,
        name: str,
        *,
        deadline: float | None = None,
        timeout_seconds: float | None = None,
    ) -> TurnExecutionScope:
        if not name:
            raise ValueError("TurnExecutionScope.child 缺少 name")
        if deadline is not None and timeout_seconds is not None:
            raise ValueError("child 不能同时指定 deadline 和 timeout_seconds")
        if timeout_seconds is not None:
            if timeout_seconds <= 0:
                raise ValueError("child timeout_seconds 必须大于 0")
            deadline = time.monotonic() + timeout_seconds
        if self._lifetime_scope.state != "open":
            raise RuntimeError("已关闭的 TurnExecutionScope 不能创建 child scope")
        child_scope = TurnExecutionScope(
            turn_stream_id=f"{self.turn_stream_id}:{name}",
            deadline=deadline,
            parent=self,
        )
        return child_scope

    @property
    def effective_scope(self) -> TurnExecutionScope:
        return self._active_operation or self

    @property
    def effective_cancellation_signal(self) -> CancellationSignal:
        return self.effective_scope.cancellation_signal

    def set_active_operation(self, scope: TurnExecutionScope) -> None:
        if scope.parent is not self and scope is not self:
            raise RuntimeError("active operation 必须属于当前 TurnExecutionScope")
        self._active_operation = scope

    def clear_active_operation(self, scope: TurnExecutionScope | None = None) -> None:
        if scope is None or self._active_operation is scope:
            self._active_operation = None

    def register_abort(self, hook: CancellationHook) -> int:
        if self._lifetime_scope.state != "open":
            raise RuntimeError("已关闭的 TurnExecutionScope 不能注册 abort hook")
        hook_id = self._next_abort_hook_id
        self._next_abort_hook_id += 1
        self._abort_hooks[hook_id] = hook
        if self.cancellation_signal.is_cancelled:
            result = hook(self.cancellation_signal.reason or "cancelled")
            if inspect.isawaitable(result):
                self._lifetime_scope.start_task(lambda: result, label="late-abort-hook")
        return hook_id

    def remove_abort(self, hook_id: int) -> None:
        self._abort_hooks.pop(hook_id, None)

    def register_cleanup(self, hook: CleanupHook) -> LifetimeHandle:
        """登记 Turn 清理回调，返回可撤销句柄（OpenSpec 3.9）。

        现有调用方只登记不撤销，返回值从 resource_id 变为
        :class:`LifetimeHandle`；需要提前撤销时调用 ``handle.revoke()``。
        """
        return self._lifetime_scope.register(hook, label="turn-cleanup")

    async def cancel(self, reason: str) -> bool:
        return await self.cancellation_signal.cancel(reason)

    @property
    def deadline_expired(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    async def enforce_deadline(self) -> bool:
        """只取消当前局部 scope，不把局部超时升级为整个 Turn 中断。"""
        if not self.deadline_expired:
            return False
        await self.cancel("scope_deadline_exceeded")
        return True

    def raise_if_cancelled(self) -> None:
        self.effective_cancellation_signal.raise_if_cancelled()
        if self.effective_scope.deadline_expired:
            raise ScopeDeadlineExceededError("scope_deadline_exceeded")

    async def _run_abort_hooks(self, reason: str) -> None:
        errors: list[Exception] = []
        for hook in tuple(self._abort_hooks.values()):
            try:
                result = hook(reason)
                if inspect.isawaitable(result):
                    await result
            except Exception as error:  # noqa: BLE001
                errors.append(error)
        if errors:
            raise ExceptionGroup("scope abort hook 执行失败", errors)

    def _schedule_deadline_cancel(self) -> None:
        if self._lifetime_scope.state == "open" and not self.cancellation_signal.is_cancelled:
            self._lifetime_scope.start_task(
                lambda: self.cancel("scope_deadline_exceeded"), label="deadline-cancel",
            )

    async def close(self) -> None:
        await self._lifetime_scope.close()

    def _release_process_state(self) -> None:
        """父 scope 直接关闭子 lifetime 时也走同一释放登记。"""
        self.cancellation_signal.detach_parent()
        if self._deadline_handle is not None:
            self._deadline_handle.cancel()
            self._deadline_handle = None
        self._abort_hooks.clear()
        self._active_operation = None


class TurnExecutionScopeRegistry:
    """按 turn_stream_id 隔离活动 Turn 的内存注册表。"""

    def __init__(self) -> None:
        self._scopes: dict[str, TurnExecutionScope] = {}

    def create(self, turn_stream_id: str, *, admission: ExecutionAdmission | None = None) -> TurnExecutionScope:
        if turn_stream_id in self._scopes:
            raise RuntimeError(f"Turn 已存在执行 scope: turn_stream_id={turn_stream_id}")
        scope = TurnExecutionScope(turn_stream_id=turn_stream_id, admission=admission)
        self._scopes[turn_stream_id] = scope
        return scope

    def get(self, turn_stream_id: str) -> TurnExecutionScope | None:
        return self._scopes.get(turn_stream_id)

    def register_inbox(self, turn_stream_id: str, inbox: AgentControlInbox) -> None:
        scope = self._scopes[turn_stream_id]
        if scope.control_inbox is not None:
            raise RuntimeError(f"Turn 已存在 AgentControlInbox: turn_stream_id={turn_stream_id}")
        scope.control_inbox = inbox

    def execution_scope(self, session_id: str, thread_id: str, execution_id: str) -> TurnExecutionScope | None:
        """沿原活动 scope 定位精确执行，不维护第二套 execution 注册索引。"""
        return next((scope for scope in self._scopes.values() if scope.admission is not None
                     and (scope.admission.session_id, scope.admission.thread_id, scope.admission.execution_id)
                     == (session_id, thread_id, execution_id)), None)

    def get_inbox(self, turn_stream_id: str) -> AgentControlInbox | None:
        scope = self._scopes.get(turn_stream_id)
        return None if scope is None else scope.control_inbox

    async def cancel(self, turn_stream_id: str, reason: str) -> bool:
        scope = self._scopes.get(turn_stream_id)
        if scope is None:
            return False
        return await scope.cancel(reason)

    async def close(self, turn_stream_id: str) -> None:
        scope = self._scopes.get(turn_stream_id)
        if scope is None:
            return
        await scope.close()
        if scope.control_inbox is not None:
            await scope.control_inbox.close()
        # 清理失败或观察者取消时保留原登记；并发关闭的迟到等待者不得删除新一代。
        if self._scopes.get(turn_stream_id) is scope:
            del self._scopes[turn_stream_id]

    def active_ids(self) -> tuple[str, ...]:
        return tuple(self._scopes)


@dataclass(frozen=True, slots=True)
class AgentControlCommand:
    command_id: str
    kind: str
    turn_stream_id: str
    idempotency_key: str
    payload: dict[str, object]
    control_seq: int
    status: str = "accepted"


class AgentControlInbox:
    """Turn 内带序号、幂等和结果状态的控制命令队列。"""

    _KINDS = frozenset(
        {
            "interrupt",
            "approval.result",
            "resume",
            "resource.operation.result",
        }
    )

    def __init__(
        self,
        turn_stream_id: str,
        *,
        session_id: str | None = None,
        state_path: Path | None = None,
    ) -> None:
        self.turn_stream_id = turn_stream_id
        self.session_id = session_id
        self._state_path = state_path
        self._next_seq = 0
        self._commands: dict[str, AgentControlCommand] = {}
        self._pending: asyncio.Queue[AgentControlCommand] = asyncio.Queue()
        self.control_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._closed = False
        self._discarded = False

    @classmethod
    async def open(
        cls, turn_stream_id: str, *, session_id: str | None = None, state_path: Path | None = None,
    ) -> AgentControlInbox:
        inbox = cls(turn_stream_id, session_id=session_id, state_path=state_path)
        await run_sync_shielded(inbox._load)
        return inbox

    @property
    def is_closed(self) -> bool:
        return self._closed

    async def accept(
        self,
        *,
        command_id: str,
        kind: str,
        idempotency_key: str,
        payload: dict[str, object] | None = None,
    ) -> AgentControlCommand:
        async with self._write_lock:
            self._require_open()
            if not command_id or not idempotency_key:
                raise ValueError("控制命令必须包含 command_id 和 idempotency_key")
            if kind not in self._KINDS:
                raise ValueError(f"未知 Agent 控制命令: kind={kind}")
            existing = next(
                (
                    command
                    for command in self._commands.values()
                    if command.idempotency_key == idempotency_key
                ),
                None,
            )
            if existing is not None:
                return existing
            command = AgentControlCommand(
                command_id=command_id,
                kind=kind,
                turn_stream_id=self.turn_stream_id,
                idempotency_key=idempotency_key,
                payload=dict(payload or {}),
                control_seq=self._next_seq + 1,
            )
            # 控制日志落盘后才发布内存；写入失败仍可按原幂等键重试。
            await self._commit(command, enqueue=True)
            return command

    async def next(self) -> AgentControlCommand:
        return await self._pending.get()

    async def mark(self, command_id: str, status: str) -> AgentControlCommand:
        async with self._write_lock:
            self._require_open()
            if status not in {"accepted", "consumed", "rejected"}:
                raise ValueError(f"未知控制命令状态: status={status}")
            command = self._commands.get(command_id)
            if command is None:
                raise KeyError(f"控制命令不存在: command_id={command_id}")
            if command.status != "accepted" and command.status != status:
                raise RuntimeError(f"控制命令终态不可改写: command_id={command_id} {command.status}->{status}")
            updated = AgentControlCommand(
                command_id=command.command_id,
                kind=command.kind,
                turn_stream_id=command.turn_stream_id,
                idempotency_key=command.idempotency_key,
                payload=dict(command.payload),
                control_seq=command.control_seq,
                status=status,
            )
            await self._commit(updated, enqueue=False)
            return updated

    def get(self, command_id: str) -> AgentControlCommand | None:
        return self._commands.get(command_id)

    def snapshot(self) -> list[AgentControlCommand]:
        return sorted(self._commands.values(), key=lambda command: command.control_seq)

    async def _commit(self, command: AgentControlCommand, *, enqueue: bool) -> None:
        committed = False

        def persist() -> None:
            nonlocal committed
            self._persist(command)
            committed = True

        try:
            await run_sync_shielded(persist)
        finally:
            # 取消仍须发布已持久提交的原意图；队列只由事件循环修改。
            if committed:
                self._commands[command.command_id] = command
                self._next_seq = max(self._next_seq, command.control_seq)
                if enqueue:
                    self._pending.put_nowait(command)

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError(f"Turn 控制 inbox 已关闭: turn_stream_id={self.turn_stream_id}")

    async def close(self) -> None:
        async with self.control_lock, self._write_lock:
            self._closed = True
            if self._discarded:
                return
            discarded = False

            def discard() -> None:
                nonlocal discarded
                self._discard_state()
                discarded = True

            try:
                await run_sync_shielded(discard)
            finally:
                if discarded:
                    self._discarded = True

    def _discard_state(self) -> None:
        """Turn 收敛后确定性删除控制状态文件；无持久状态时为空操作。"""
        if self._state_path is None:
            return
        self._state_path.unlink(missing_ok=True)

    def _state_failure(self, error: TypeError | RuntimeError, *, reason: str) -> TypeError | RuntimeError:
        """控制文件和非法字段只留诊断，公开失败仍保留具体拒绝原因。"""
        error.add_note(
            f"Turn 控制状态: path={self._state_path}, session_id={self.session_id}, "
            f"turn_stream_id={self.turn_stream_id}"
        )
        return type(error)(failure_detail(
            error, stage="turn-control-load", label=f"{reason}; artifact=turn_control_state",
        ))

    def _load(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            error = TypeError("AgentControlInbox 状态文件必须是对象")
            raise self._state_failure(error, reason=str(error)) from error
        # 会话归属校验：状态文件按会话节点存放，文件自述的 session_id 必须与
        # 请求写入的归属一致，防止跨会话复用同一 turn_stream_id 的状态。
        persisted_session_id = raw.get("session_id")
        if persisted_session_id is not None and persisted_session_id != self.session_id:
            error = RuntimeError(
                "AgentControlInbox 状态文件的 session_id 不匹配: "
                f"path={self._state_path}, persisted={persisted_session_id}, "
                f"expected={self.session_id}"
            )
            raise self._state_failure(error, reason="AgentControlInbox 状态文件的 session_id 不匹配") from error
        for value in raw.get("commands", []):
            if not isinstance(value, dict):
                error = TypeError("AgentControlInbox 状态文件包含无效命令")
                raise self._state_failure(error, reason=str(error)) from error
            try:
                command = AgentControlCommand(**value)
            except TypeError as error:
                raise self._state_failure(error, reason="AgentControlInbox 控制命令字段无效") from error
            if command.turn_stream_id != self.turn_stream_id:
                error = RuntimeError("AgentControlInbox 状态文件的 turn_stream_id 不匹配")
                raise self._state_failure(error, reason=str(error)) from error
            if command.kind not in self._KINDS:
                raise RuntimeError("AgentControlInbox 包含当前不支持的持久控制命令；原件保持不变")
            self._commands[command.command_id] = command
            self._next_seq = max(self._next_seq, command.control_seq)

    def _persist(self, candidate: AgentControlCommand) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._state_path.with_suffix(".tmp")
        commands = {**self._commands, candidate.command_id: candidate}
        payload = {
            "turn_stream_id": self.turn_stream_id,
            "session_id": self.session_id,
            "commands": [
                {
                    "command_id": command.command_id,
                    "kind": command.kind,
                    "turn_stream_id": command.turn_stream_id,
                    "idempotency_key": command.idempotency_key,
                    "payload": command.payload,
                    "control_seq": command.control_seq,
                    "status": command.status,
                }
                for command in sorted(commands.values(), key=lambda command: command.control_seq)
            ],
        }
        with temp_path.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(self._state_path)


class MessageStreamCommitter(Protocol):
    async def get_event(self, event_id: str) -> dict[str, object] | None: ...

    async def commit(
        self,
        event_type: str,
        payload: Mapping[str, object],
        *,
        event_id: str | None = None,
    ) -> dict[str, object]: ...


@dataclass(slots=True)
class TurnControlCoordinator:
    """将 interrupt 的持久事实和 CancellationSignal 连接成唯一路径。"""

    scope: TurnExecutionScope
    inbox: AgentControlInbox
    writer: MessageStreamCommitter

    async def submit_interrupt(
        self,
        *,
        command_id: str,
        idempotency_key: str,
        reason: str = "user_requested",
        source: Mapping[str, object] | None = None,
        on_accepted: Callable[[], None] | None = None,
        admission: AbstractAsyncContextManager[None] | None = None,
    ) -> dict[str, object]:
        # 直接提交与 AgentLoop 消费同一条命令，必须串行核对最新状态。
        async with self.inbox.control_lock:
            if self.inbox.is_closed:
                return {
                    "type": "interrupt.rejected", "status": "rejected",
                    "command_id": command_id, "reason": "turn_not_active",
                }
            async with admission if admission is not None else nullcontext():
                payload = {"reason": reason, **({"source": dict(source)} if source is not None else {})}
                command = await self.inbox.accept(
                    command_id=command_id,
                    kind="interrupt",
                    idempotency_key=idempotency_key,
                    payload=payload,
                )
                if command.status != "accepted":
                    return {"status": command.status, "command_id": command.command_id}
                stopped = self.scope.is_closed or self.scope.cancellation_signal.is_cancelled
                if stopped and await self.writer.get_event(command.command_id) is None:
                    await self.inbox.mark(command.command_id, "rejected")
                    return {
                        "type": "interrupt.rejected", "status": "rejected",
                        "command_id": command.command_id, "reason": "turn_not_active",
                    }
                event = await self.writer.commit(
                    "interrupt.requested",
                    {"interrupt_request_id": command.command_id, **payload},
                    event_id=command.command_id,
                )
            if event["type"] == "interrupt.rejected":
                await self.inbox.mark(command.command_id, "rejected")
                return {**event, "command_id": command.command_id}
            if stopped:
                # 原中断已提交并完成取消，只补控制日志终态，不重放 owner 副作用。
                await self.inbox.mark(command.command_id, "consumed")
                return {**event, "command_id": command.command_id}
            if source is not None:
                await observe_phase(command.command_id, "communication.interrupt.accepted", details=source)
            # 接受事实已提交；发布或 hook 失败也必须完成取消，并保留原始异常。
            try:
                if on_accepted is not None:
                    on_accepted()
            finally:
                try:
                    await self.scope.cancel(reason)
                finally:
                    await self.inbox.mark(command.command_id, "consumed")
            return {**event, "command_id": command.command_id}


@dataclass(slots=True)
class AgentLoopControlCoordinator:
    """AgentLoop 唯一控制消费点；迟到控制只能被拒绝，不能复活 Turn。"""

    scope: TurnExecutionScope
    inbox: AgentControlInbox
    writer: MessageStreamCommitter | None
    command_handlers: Mapping[str, Callable[[AgentControlCommand], Awaitable[dict[str, object]]]] = field(default_factory=dict)

    async def process(self, command: AgentControlCommand) -> dict[str, object]:
        if command.kind == "interrupt" and self.writer is not None:
            source = command.payload.get("source")
            return await TurnControlCoordinator(
                scope=self.scope,
                inbox=self.inbox,
                writer=self.writer,
            ).submit_interrupt(
                command_id=command.command_id,
                idempotency_key=command.idempotency_key,
                reason=str(command.payload.get("reason") or "user_requested"),
                source=source if isinstance(source, Mapping) else None,
            )
        current = self.inbox.get(command.command_id)
        if current is None:
            raise RuntimeError("Agent 控制命令未登记到原 inbox")
        if current.status != "accepted":
            return {"status": current.status, "command_id": current.command_id}
        if self.scope.is_closed or self.scope.cancellation_signal.is_cancelled:
            await self.inbox.mark(command.command_id, "rejected")
            return {
                "status": "rejected", "command_id": command.command_id,
                "reason": "turn_not_active",
            }
        handler = self.command_handlers.get(command.kind)
        if handler is not None:
            result = await handler(command)
            status = result.get("status")
            if status not in {"consumed", "rejected"}:
                raise RuntimeError("Agent 控制 handler 必须交付明确消费终态")
            terminal = self.inbox.get(command.command_id)
            if terminal is None:
                raise RuntimeError("Agent 控制 handler 丢失了原命令")
            if terminal.status != status:
                await self.inbox.mark(command.command_id, str(status))
            return {**result, "command_id": command.command_id}
        # 这些命令必须由明确的业务 handler 消费；没有 handler 时宁可拒绝，
        # 不能假设审批/资源结果已经安全生效。
        await self.inbox.mark(command.command_id, "rejected")
        return {
            "status": "rejected",
            "command_id": command.command_id,
            "reason": "no_agent_loop_handler",
        }

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            next_command = asyncio.create_task(self.inbox.next())
            stop_waiter = asyncio.create_task(stop_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {next_command, stop_waiter},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(next_command, stop_waiter, return_exceptions=True)
                if stop_waiter in done:
                    return
                command = next_command.result()
                await self.process(command)
            finally:
                for task in (next_command, stop_waiter):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(
                    next_command,
                    stop_waiter,
                    return_exceptions=True,
                )
