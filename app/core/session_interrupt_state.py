from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import ClassVar, Final

from app.core.path_utils import get_workspace_id

_UNSET: Final = object()


@dataclass(slots=True)
class JobInterrupt:
    """原 Job 与其运行任务共享的已接受中断。"""

    request_id: str | None = None
    reminder_persisted: bool = False
    persist_reminder: Callable[[], Awaitable[None]] | None = None


current_job_interrupt: ContextVar[JobInterrupt | None] = ContextVar("current_job_interrupt", default=None)


@dataclass
class InterruptibleState:
    """某个 SessionThread 当前可打断的执行状态。"""

    phase: str | None = None
    tool_name: str | None = None
    current_text: str = ""
    active_tools_by_run_id: dict[str, str] = field(default_factory=dict)
    _pending_text_parts: list[str] = field(default_factory=list, repr=False)

    @property
    def active_tool_names(self) -> tuple[str, ...]:
        """按启动顺序返回仍在执行的工具名。"""
        return tuple(self.active_tools_by_run_id.values())

    def is_default(self) -> bool:
        """是否与 ``SessionInterruptState.get`` 对无记录会话返回的默认态等价。

        全默认态与「无该 session」语义完全相同，因此不必占用进程级表的键。
        """
        return (
            self.phase is None
            and self.tool_name is None
            and self.current_text == ""
            and not self._pending_text_parts
            and not self.active_tools_by_run_id
        )

    def materialize_current_text(self) -> None:
        if self._pending_text_parts:
            self.current_text += "".join(self._pending_text_parts)
            self._pending_text_parts.clear()


class SessionInterruptState:
    """按受控 workspace UUID、Session 和 Thread 维护跨 task 可打断状态。"""

    _states: ClassVar[dict[tuple[str, str, str], InterruptibleState]] = {}

    @classmethod
    def _store(cls, session_id: str, thread_id: str, state: InterruptibleState) -> None:
        """写入或回收：全默认态等价于无记录，直接释放键避免长驻无界增长。"""
        if state.is_default():
            cls._states.pop((get_workspace_id(), session_id, thread_id), None)
        else:
            cls._states[(get_workspace_id(), session_id, thread_id)] = state

    @classmethod
    def _get_for_update(cls, session_id: str, thread_id: str) -> InterruptibleState:
        state = cls._states.get((get_workspace_id(), session_id, thread_id))
        return state if state is not None else InterruptibleState()

    @classmethod
    def get(cls, session_id: str, *, thread_id: str) -> InterruptibleState:
        state = cls._get_for_update(session_id, thread_id)
        state.materialize_current_text()
        return state

    @classmethod
    def append_text(cls, session_id: str, *, thread_id: str, text: str) -> None:
        """暂存流式正文片段，在中断读取时一次拼成完整文本。"""
        if not text:
            return
        state = cls._get_for_update(session_id, thread_id)
        state._pending_text_parts.append(text)
        cls._store(session_id, thread_id, state)

    @classmethod
    def set(
        cls,
        session_id: str,
        *,
        thread_id: str,
        phase: str | None | object = _UNSET,
        tool_name: str | None | object = _UNSET,
        current_text: str | None | object = _UNSET,
        clear_active_tools: bool = False,
    ) -> None:
        state = cls._get_for_update(session_id, thread_id)
        changes_activity = phase is not _UNSET or tool_name is not _UNSET
        if state.active_tools_by_run_id and changes_activity and not clear_active_tools:
            raise RuntimeError(
                f"存在并发活动工具时不能直接覆盖执行阶段: session_id={session_id} "
                f"run_ids={list(state.active_tools_by_run_id)}"
            )
        if clear_active_tools:
            state.active_tools_by_run_id.clear()
        if phase is not _UNSET:
            state.phase = phase
        if tool_name is not _UNSET:
            state.tool_name = tool_name
        if current_text is not _UNSET:
            state.current_text = "" if current_text is None else current_text
            state._pending_text_parts.clear()
        cls._store(session_id, thread_id, state)

    @classmethod
    def start_tool(cls, session_id: str, *, thread_id: str, run_id: str, tool_name: str) -> InterruptibleState:
        """登记一个活动工具；同一 run_id 不允许指向不同工具。"""
        if not run_id:
            raise ValueError("登记活动工具时 run_id 不能为空")
        if not tool_name:
            raise ValueError("登记活动工具时 tool_name 不能为空")

        state = cls.get(session_id, thread_id=thread_id)
        existing_tool_name = state.active_tools_by_run_id.get(run_id)
        if existing_tool_name is not None and existing_tool_name != tool_name:
            raise RuntimeError(
                f"活动工具 run_id 冲突: session_id={session_id} run_id={run_id} "
                f"existing={existing_tool_name} incoming={tool_name}"
            )
        state.active_tools_by_run_id[run_id] = tool_name
        state.phase = "tool"
        state.tool_name = cls._summarize_active_tools(state)
        cls._store(session_id, thread_id, state)
        state.materialize_current_text()
        return state

    @classmethod
    def end_tool(cls, session_id: str, *, thread_id: str, run_id: str) -> InterruptibleState:
        """移除已结束工具；其他并发工具仍保持可打断状态。"""
        state = cls._states.get((get_workspace_id(), session_id, thread_id))
        if state is None or run_id not in state.active_tools_by_run_id:
            raise RuntimeError(
                f"结束了未登记的活动工具: session_id={session_id} run_id={run_id}"
            )

        del state.active_tools_by_run_id[run_id]
        state.tool_name = cls._summarize_active_tools(state)
        state.phase = "tool" if state.active_tools_by_run_id else None
        cls._store(session_id, thread_id, state)
        state.materialize_current_text()
        return state

    @staticmethod
    def _summarize_active_tools(state: InterruptibleState) -> str | None:
        names = state.active_tool_names
        if not names:
            return None
        return "、".join(names)

    @classmethod
    def clear(cls, session_id: str, *, thread_id: str) -> None:
        cls._states.pop((get_workspace_id(), session_id, thread_id), None)
