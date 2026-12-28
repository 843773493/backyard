"""仅在同次模型响应与原 ToolNode 之间交接可丢弃的工作区读取。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from langchain_core.messages import ToolCall
from langchain_core.tools import StructuredTool
from pydantic import Field

from app.agents.tool_identity import tool_definition_name
from app.core.execution_pause import current_execution_pause

if TYPE_CHECKING:
    from backyard_plugin_sdk.lifecycle import LifetimeHandle
    from langgraph.prebuilt.tool_node import ToolCallRequest

    from app.agents.providers.litellm_stream_types import _ResponsesToolCall
    from app.core.turn_execution_scope import TurnExecutionScope
    from app.schemas.internal_v2.resource_navigation import ResourceNavigationResultDTO


@dataclass(slots=True)
class PreparedRead:
    result: ResourceNavigationResultDTO | None
    version: tuple[int, ...]
    deadline: float
    permitted: Callable[[], bool]


class WorkspaceReadTool(StructuredTool):
    """由文件 owner 显式提供提前读取能力，不信任工具名或只读标记。"""

    prepare_read: Callable[..., Awaitable[PreparedRead | None]] = Field(exclude=True, repr=False)


@dataclass(slots=True)
class _Read:
    index: int
    arguments: dict[str, object]
    task: asyncio.Task[PreparedRead | None]


_current_attempt: ContextVar[_ReadAttempt | None] = ContextVar("file_read_attempt", default=None)
current_file_read: ContextVar[asyncio.Task[PreparedRead | None] | None] = ContextVar("file_read", default=None)


def confirmed_function(index: int, calls: dict[int, _ResponsesToolCall]) -> None:
    if (attempt := _current_attempt.get()) is not None:
        attempt.offer(index, calls)


class _ReadAttempt:
    def __init__(self, owner: FileReadAhead, scope: TurnExecutionScope, model_call_id: str,
                 tools: Sequence[dict[str, object]]) -> None:
        self.owner, self.scope, self.model_call_id = owner, scope, model_call_id
        self.tools = tools
        self.reads: dict[str, _Read] = {}
        self.closed = False
        self.reusable = False
        self.abort: int | None = None
        self.cleanup: LifetimeHandle

    def offer(self, index: int, calls: dict[int, _ResponsesToolCall]) -> None:
        tool = self.owner.tool
        if self.closed or calls[index].name != tool.name or not self.owner.permitted():
            return
        # 不等容量，也不让一个响应无限占用默认 I/O 线程和未交付正文。
        if len(self.reads) >= 4 or (pause := current_execution_pause()) and pause.requested:
            return
        # 即使其它项只有 added，也已无法证明读取与同批写入独立。
        if any(call.name != tool.name for call in calls.values()):
            return
        call_id, arguments = calls[index].call_id, calls[index].parsed
        assert arguments is not None
        if call_id in self.reads:
            raise RuntimeError(f"Responses function_call 重复 call_id: {call_id}")
        self.scope.raise_if_cancelled()
        if not self.reads:
            if not any(tool_definition_name(item) == tool.name for item in self.tools):
                return
            self.abort = self.scope.register_abort(lambda _: self.discard())
        timeout = self.owner.timeout
        deadline = time.monotonic() + timeout if timeout is not None else None
        task = asyncio.create_task(tool.prepare_read(tool, arguments, deadline, self.owner.permitted))
        self.reads[call_id] = _Read(index, arguments, task)

    def accept(self, calls: Sequence[ToolCall]) -> None:
        self.closed = True
        if not self.reads:
            return
        # 仅已知彼此独立的本地读取可以复用。混合组沿原 ToolNode 调度。
        seen = set()
        for call in calls:
            call_id = call["id"]
            if call_id in self.reads:
                read = self.reads[call_id]
                if call_id in seen or call["name"] != self.owner.tool.name or call["args"] != read.arguments:
                    raise RuntimeError(f"Responses function_call 最终声明冲突: output_index={read.index}")
                seen.add(call_id)
        if seen != self.reads.keys():
            raise RuntimeError("Responses 采用时缺少已确认的文件调用")
        self.reusable = all(call["name"] == self.owner.tool.name for call in calls)

    async def discard(self) -> None:
        self.closed = True
        if self.owner.pending.get(self.model_call_id) is self:
            del self.owner.pending[self.model_call_id]
        if self.abort is not None:
            self.scope.remove_abort(self.abort)
            self.abort = None
        tasks = [read.task for read in self.reads.values()]
        self.reads.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class FileReadAhead:
    """与同一张图的读取入口、调用身份中间件共用，恢复和 Fork 不继承。"""

    def __init__(self, tool: WorkspaceReadTool, permitted: Callable[[], bool], timeout: float | None) -> None:
        self.tool, self.permitted, self.timeout = tool, permitted, timeout
        self.pending: dict[str, _ReadAttempt] = {}

    @asynccontextmanager
    async def attempt(self, scope: TurnExecutionScope, model_call_id: str,
                      tools: Sequence[dict[str, object]]) -> AsyncIterator[_ReadAttempt]:
        attempt = _ReadAttempt(self, scope, model_call_id, tools)
        token = _current_attempt.set(attempt)
        try:
            yield attempt
            if attempt.reads and attempt.reusable and self.permitted():
                scope.raise_if_cancelled()
                attempt.cleanup = scope.register_cleanup(attempt.discard)
                self.pending[model_call_id] = attempt
        finally:
            _current_attempt.reset(token)
            attempt.closed = True
            attempt.tools = ()
            if self.pending.get(model_call_id) is not attempt:
                await attempt.discard()

    @asynccontextmanager
    async def invocation(self, request: ToolCallRequest, model_call_id: str) -> AsyncIterator[None]:
        attempt = self.pending.get(model_call_id)
        call = request.tool_call
        if attempt is None or not call["id"] or (read := attempt.reads.pop(call["id"], None)) is None:
            yield
            return
        last = not attempt.reads
        token = current_file_read.set(read.task if self.permitted() else None)
        try:
            if (not isinstance(request.tool, WorkspaceReadTool) or request.tool.coroutine is not self.tool.coroutine
                    or call["args"] != read.arguments):
                raise RuntimeError("已确认的文件调用与 ToolNode 绑定或参数冲突")
            yield
        finally:
            current_file_read.reset(token)
            if not read.task.done():
                read.task.cancel()
                await asyncio.gather(read.task, return_exceptions=True)
            elif not read.task.cancelled():
                # 被权限检查拒绝时不会进入文件工具，仍要结清未采用的异常。
                read.task.exception()
            if last:
                await attempt.cleanup.revoke()
