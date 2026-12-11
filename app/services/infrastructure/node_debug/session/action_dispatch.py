"""Node Debug 调试动作分发链路。

承载 apply_action 这一条产品入口的动作分发：owner 准入后按动作类型委托既有
breakpoint/evaluation/inspector/lifecycle 协作者，并与 start 共用 per-owner
临界区处理 stop。由 NodeDebugService 继承（宿主必须提供 _runtimes、_session_state、
_configuration_registry、_breakpoint_mutations、_evaluation、_inspector、_lifecycle、
_owner_key、_admit_mutation、_reconcile_run_sources、_assert_no_unsettled_claim、
_append_action 与已准入入口 _get_state_admitted），不反向依赖顶层 service.py。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from app.schemas.internal_v2.node_debug import (
    NodeDebugActionRequest,
    NodeDebugBreakpointEdits,
    NodeDebugBreakpointPatchRequest,
    NodeDebugClearBreakpointActionRequest,
    NodeDebugConfigurationDTO,
    NodeDebugControlActionRequest,
    NodeDebugEvaluateActionRequest,
    NodeDebugEvaluateParams,
    NodeDebugSetBreakpointActionRequest,
    NodeDebugStateDTO,
    NodeDebugUpdateBreakpointActionRequest,
)
from app.services.infrastructure.node_debug.breakpoint.breakpoints import (
    portable_breakpoint,
    runtime_breakpoint,
)
from app.services.infrastructure.node_debug.runtime_state import (
    dap_breakpoint_state,
    publish_dap_event,
)

if TYPE_CHECKING:
    from app.schemas.internal_v2.node_debug import NodeDebugBreakpointDTO
    from app.services.infrastructure.node_debug.runtime_state import NodeDebugRuntime
    from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths


class NodeDebugActionDispatchMixin:
    """调试动作分发链路的方法族（由 NodeDebugService 继承）。"""

    _workspace_root: Path
    _file_paths: WorkspaceFilePaths
    _runtimes: dict[tuple[str, str], NodeDebugRuntime]
    _resolve_owner: Callable[[str, str | None], tuple[str, str]]
    _get_state_admitted: Callable[[str, str], Awaitable[NodeDebugStateDTO]]

    async def apply_action(
        self,
        *,
        command: NodeDebugActionRequest,
        actor: Literal["human", "ai", "system"] = "human",
        tool_name: str | None = None,
        tool_call_id: str | None = None,
    ) -> NodeDebugStateDTO:
        # Session 准入本身也可能等待；请求不能在此期间改投新 run／暂停。
        try:
            owner = (
                (command.session_id, command.thread_id) if command.thread_id is not None
                else self._resolve_owner(command.session_id, command.thread_id)
            )
        except KeyError as error:
            raise FileNotFoundError(
                f"调试目标会话不存在或已删除: session_id={command.session_id}"
            ) from error
        runtime = self._runtimes.get(owner)
        pause_generation = (
            runtime.pause_generation
            if runtime is not None and (
                isinstance(command, NodeDebugEvaluateActionRequest)
                or isinstance(command, NodeDebugControlActionRequest)
                and command.action in {"continue", "step_over", "step_into", "step_out"}
            ) else None
        )
        async with (
            self._admit_mutation(command.session_id, command.thread_id) as owner,
            self._owner_lock(owner),
        ):
            if self._runtimes.get(owner) is not runtime:
                raise RuntimeError("Node Debug run 已更换")
            return await self._apply_action_admitted(
                owner, command=command, actor=actor,
                tool_name=tool_name, tool_call_id=tool_call_id,
                _expected_pause_generation=pause_generation,
            )

    async def _apply_action_admitted(
        self,
        owner: tuple[str, str],
        *,
        command: NodeDebugActionRequest,
        actor: Literal["human", "ai", "system"] = "human",
        tool_name: str | None = None,
        tool_call_id: str | None = None,
        _expected_runtime: NodeDebugRuntime | None = None,
        _expected_pause_generation: int | None = None,
    ) -> NodeDebugStateDTO:
        """调用方已持有 Session 准入和 owner 锁；DAP 与工具共用唯一动作链。"""
        session_id, thread_id = owner
        self._session_state.ensure_loaded(session_id, thread_id)
        runtime = self._runtimes.get(owner)
        await self._reconcile_run_sources(owner, runtime)
        if _expected_runtime is not None and runtime is not _expected_runtime:
            raise RuntimeError("Node Debug run 已更换")
        if (_expected_pause_generation is not None and runtime is not None
                and runtime.pause_generation != _expected_pause_generation):
            raise ValueError("Node Debug 暂停代际已失效")
        if runtime is None:
            self._assert_no_unsettled_claim(owner, operation=f"调试动作 {command.action}")
            raise RuntimeError(f"Node 调试会话不存在: session_id={session_id}, thread_id={thread_id}")
        if isinstance(command, (NodeDebugSetBreakpointActionRequest, NodeDebugUpdateBreakpointActionRequest, NodeDebugClearBreakpointActionRequest)):
            await self._patch_runtime_breakpoints(
                runtime, self._breakpoint_action_edits(command), actor=actor,
                tool_name=tool_name, tool_call_id=tool_call_id,
            )
        else:
            await self._control_run(
                runtime, command.action,
                evaluation=command.params if isinstance(command, NodeDebugEvaluateActionRequest) else None,
                actor=actor, tool_name=tool_name, tool_call_id=tool_call_id,
            )
            self._session_state.write_session_manifest(session_id, thread_id)
        return await self._snapshot_state(session_id, thread_id)

    @staticmethod
    def _breakpoint_action_edits(
        command: NodeDebugSetBreakpointActionRequest | NodeDebugUpdateBreakpointActionRequest | NodeDebugClearBreakpointActionRequest,
    ) -> NodeDebugBreakpointEdits:
        if isinstance(command, NodeDebugSetBreakpointActionRequest):
            return NodeDebugBreakpointEdits(add=[command.params])
        if isinstance(command, NodeDebugUpdateBreakpointActionRequest):
            return NodeDebugBreakpointEdits(update=[command.params])
        return NodeDebugBreakpointEdits(remove=[command.params.breakpoint_id])

    async def patch_configuration_breakpoints(
        self, configuration_id: str, patch: NodeDebugBreakpointPatchRequest,
    ) -> NodeDebugConfigurationDTO:
        owner = (None, configuration_id)
        async with self._admit_run(owner), self._owner_lock(owner):
            current = self._configuration_registry.get(configuration_id)
            if current.revision != patch.expected_revision:
                raise RuntimeError("调试方案已被修改；请重新加载后再编辑断点")
            desired = self._breakpoint_mutations.patched(
                [runtime_breakpoint(item) for item in current.breakpoints], patch,
                require_source_version=True,
            )
            normalized = [portable_breakpoint(item) for item in desired]
            if current.breakpoints == normalized:
                return current
            saved = self._configuration_registry.put(current.model_copy(update={
                "breakpoints": normalized, "revision": current.revision + 1,
                "updated_at": datetime.now(UTC),
            }))
            runtime = self._runtimes.get(owner)
            if runtime is not None and not runtime.target_exited:
                try:
                    await self._synchronize_run_breakpoints(runtime, desired)
                except Exception as error:
                    raise RuntimeError(f"方案断点已保存（修订 {saved.revision}），运行同步失败: {error}") from error
            return saved

    async def _patch_runtime_breakpoints(
        self, runtime: NodeDebugRuntime, patch: NodeDebugBreakpointEdits, *,
        actor: Literal["human", "ai", "system"], tool_name: str | None, tool_call_id: str | None,
    ) -> None:
        if runtime.target_exited:
            raise RuntimeError("调试运行已结束，无法编辑运行断点")
        desired = self._breakpoint_mutations.patched(
            list(runtime.breakpoints.values()), patch, require_source_version=False,
        )
        await self._synchronize_run_breakpoints(runtime, desired)
        action = ("set_breakpoint" if patch.add else "update_breakpoint" if patch.update
                  else "clear_breakpoint" if len(patch.remove) == 1 else "clear_all_breakpoints")
        self._append_action(runtime, action, "已编辑运行断点", actor=actor, tool_name=tool_name, tool_call_id=tool_call_id)
        if runtime.session_id is not None and runtime.thread_id is not None:
            self._session_state.write_session_manifest(runtime.session_id, runtime.thread_id)

    async def _synchronize_run_breakpoints(self, runtime: NodeDebugRuntime, desired: list[NodeDebugBreakpointDTO]) -> None:
        before = list(runtime.breakpoints.values())
        try:
            await self._breakpoint_mutations.synchronize(runtime, desired)
        finally:
            self._publish_breakpoint_changes(runtime, before, list(runtime.breakpoints.values()))

    async def _control_run(
        self,
        runtime: NodeDebugRuntime,
        action: Literal["continue", "pause", "step_over", "step_into", "step_out", "evaluate", "stop"],
        *,
        evaluation: NodeDebugEvaluateParams | None = None,
        expected_pause_generation: int | None = None,
        actor: Literal["human", "ai", "system"] = "human",
        tool_name: str | None = None,
        tool_call_id: str | None = None,
    ) -> None:
        """持有 run owner 锁；同一个运行只以原 Inspector 和插件回执结算动作。"""
        if (expected_pause_generation is not None
                and runtime.pause_generation != expected_pause_generation):
            raise ValueError("Node Debug 暂停代际已失效")
        if action == "stop":
            if runtime.status == "exited" and runtime.target_exited and runtime.plugin_runtime is None:
                return
            outcome = await self._lifecycle.stop_runtime(runtime, actor=actor)
            if outcome != "reconcile_required":
                async with runtime.state_lock:
                    runtime.status = "exited"
                    runtime.error_message = None
                    self._append_action(
                        runtime, "stop", "已停止 Node Inspector",
                        actor=actor, tool_name=tool_name, tool_call_id=tool_call_id,
                    )
        elif action == "evaluate":
            if evaluation is None:
                raise ValueError("缺少调试表达式")
            await self._evaluation.evaluate(
                runtime, evaluation, actor=actor, tool_name=tool_name, tool_call_id=tool_call_id,
            )
        else:
            await self._inspector.debugger_command(
                runtime, action, actor=actor, tool_name=tool_name, tool_call_id=tool_call_id,
            )

    def _publish_breakpoint_changes(
        self,
        runtime: NodeDebugRuntime,
        previous: list[NodeDebugBreakpointDTO],
        current: list[NodeDebugBreakpointDTO],
    ) -> None:
        previous_by_id = {item.breakpoint_id: item for item in previous}
        current_by_id = {item.breakpoint_id: item for item in current}
        for breakpoint_id in previous_by_id.keys() - current_by_id.keys():
            publish_dap_event(
                runtime,
                "breakpoint",
                {
                    "reason": "removed",
                    **dap_breakpoint_state(previous_by_id[breakpoint_id]),
                },
            )
        for breakpoint_id, breakpoint in current_by_id.items():
            if previous_by_id.get(breakpoint_id) != breakpoint:
                publish_dap_event(
                    runtime,
                    "breakpoint",
                    {"reason": "changed", **dap_breakpoint_state(breakpoint)},
                )
