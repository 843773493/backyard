"""Node Debug 工具动作记录链路。

承载 record_tool_action 这一条产品入口：把 Agent 工具调用结果映射为调试
动作时间线（同 tool_call_id 就地更新，否则按 source action 归并或追加），并
对 runtime 与 pending 两种承载分别落库。由 NodeDebugService 继承（宿主必须
提供 _runtimes、_session_state、_owner_key、_admit_mutation），
不反向依赖顶层 service.py。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from itertools import chain
from typing import Literal

from backyard_plugin_sdk.request_context import get_current_request_id

from app.schemas.internal_v2.node_debug import (
    ExtensionCatalogBindingAuditDTO,
    NodeDebugActionRequest,
    NodeDebugBreakpointEdits,
    NodeDebugClearBreakpointActionRequest,
    NodeDebugEvaluateActionRequest,
    NodeDebugRunReferenceDTO,
    NodeDebugSetBreakpointActionRequest,
    NodeDebugStateDTO,
    NodeDebugUpdateBreakpointActionRequest,
    NodeDebugVariableDTO,
    NodeDebugWorkspaceStateDTO,
)
from app.services.infrastructure.node_debug.runtime_state import (
    NodeDebugRuntime,
    run_reference,
)
from app.services.infrastructure.node_debug.session.snapshot import (
    build_node_debug_snapshot,
    build_workspace_debug_snapshot,
)
from app.services.infrastructure.node_debug.session.thread_owner import (
    NodeDebugOwner,
    NodeDebugRunOwner,
)

_TOOL_ACTION_SOURCES: dict[str, frozenset[str]] = {
    "start_debugging": frozenset({"start", "start_failed"}),
    "stop_debugging": frozenset({"stop"}),
    "restart_debugging": frozenset({"start", "start_failed"}),
    "continue_execution": frozenset({"continue"}),
    "pause_execution": frozenset({"pause"}),
    "step_over": frozenset({"step_over"}),
    "step_into": frozenset({"step_into"}),
    "step_out": frozenset({"step_out"}),
    "add_breakpoint": frozenset({"set_breakpoint"}),
    "add_logpoint": frozenset({"set_breakpoint"}),
    "remove_breakpoint": frozenset({"clear_breakpoint"}),
    "clear_all_breakpoints": frozenset({"clear_all_breakpoints"}),
    "evaluate_expression": frozenset({"evaluate"}),
}


class NodeDebugToolActionMixin:
    """工具动作记录链路的方法族（由 NodeDebugService 继承）。"""

    async def start_workspace_debug_for_agent(
        self, caller: NodeDebugOwner, gateway_id: str, configuration_id: str, revision: int, *,
        tool_call_id: str,
    ) -> NodeDebugWorkspaceStateDTO:
        request_id = get_current_request_id()
        if not request_id:
            raise RuntimeError("Node Debug 启动缺少当前 request_id")
        async with self._admit_mutation(*caller) as admitted:
            reference = await self.start_configuration_run(
                configuration_id, gateway_id=gateway_id, request_id=request_id,
                expected_revision=revision, actor="ai", tool_name="start_debugging", tool_call_id=tool_call_id,
            )
            key = (None, configuration_id)
            async with self._owner_lock(key):
                runtime = self._runtimes[key]
                if runtime.run_id != reference.run_id:
                    raise RuntimeError("启动的调试运行已更换")
                self._agent_run_selections[admitted] = (key, reference)
                self._session_state.notify(*admitted)
                return build_workspace_debug_snapshot(runtime, self._configuration_registry)

    async def restart_selected_debug_run(
        self, caller: NodeDebugOwner, gateway_id: str, *, tool_call_id: str,
    ) -> NodeDebugStateDTO | NodeDebugWorkspaceStateDTO:
        async with self._selected_debug_run(caller, gateway_id) as (runtime, seen):
            owner = runtime.owner
            revision = (
                self.get_workspace_configuration(owner[1]).revision if owner[0] is None else None
            )
        if owner[0] is not None:
            state = await self.restart(
                caller[0], thread_id=caller[1], gateway_id=gateway_id, expected_run_id=seen.run_id,
                actor="ai", tool_name="restart_debugging", tool_call_id=tool_call_id,
            )
            self._agent_run_selections.pop(caller, None)
            self._session_state.notify(*caller)
            return state
        request_id = get_current_request_id()
        if not request_id or revision is None:
            raise RuntimeError("Node Debug 重启缺少 request_id 或方案修订")
        async with self._admit_mutation(*caller):
            reference = await self.start_configuration_run(
                owner[1], gateway_id=gateway_id, request_id=request_id, expected_revision=revision,
                replace_run_id=seen.run_id, actor="ai", tool_name="restart_debugging", tool_call_id=tool_call_id,
            )
            async with self._owner_lock(owner):
                restarted = self._runtimes[owner]
                if restarted.run_id != reference.run_id:
                    raise RuntimeError("重启的调试运行已更换")
                self._agent_run_selections[caller] = (owner, reference)
                self._session_state.notify(*caller)
                return build_workspace_debug_snapshot(restarted, self._configuration_registry)

    async def list_debug_runs(self, caller: NodeDebugOwner, gateway_id: str) -> list[NodeDebugRunReferenceDTO]:
        """只发现当前 Thread 和同一 Backend 的工作区运行；不读取其它 Thread。"""
        async with self._admit_mutation(*caller):
            return self.list_attachable_runs(gateway_id, thread_owner=caller)

    def list_attachable_runs(
        self, gateway_id: str, *, thread_owner: NodeDebugOwner | None = None, limit: int | None = 32,
    ) -> list[NodeDebugRunReferenceDTO]:
        """列出现有活实例；不以配置数发起逐条恢复，也不枚举其它 Thread。"""
        result: list[NodeDebugRunReferenceDTO] = []
        candidates = chain((self._runtimes.get(thread_owner) if thread_owner else None,), (
            runtime for owner, runtime in self._runtimes.items() if owner[0] is None
        ))
        for runtime in candidates:
            if (runtime is not None and runtime.configuration_done and not runtime.target_exited
                    and runtime.status in {"paused", "running"} and runtime.debugger_binding is not None
                    and runtime.debugger_binding.gateway_id == gateway_id):
                result.append(run_reference(runtime))
                if len(result) == limit:
                    break
        return result

    async def select_debug_run(
        self, caller: NodeDebugOwner, gateway_id: str, run_reference_id: str | None,
    ) -> NodeDebugRunReferenceDTO | None:
        if run_reference_id is None:
            self._agent_run_selections.pop(caller, None)
            self._session_state.notify(*caller)
            return None
        runs = await self.list_debug_runs(caller, gateway_id)
        reference = next((item for item in runs if item.run_id == run_reference_id), None)
        if reference is None:
            raise ValueError("调试运行引用不存在、已失效或不在当前权限范围")
        owner: NodeDebugRunOwner
        if reference.configuration_id is not None:
            owner = (None, reference.configuration_id)
        else:
            owner = caller
        self._agent_run_selections[caller] = (owner, reference)
        self._session_state.notify(*caller)
        return reference

    def has_debug_run_selection(self, caller: NodeDebugOwner) -> bool:
        return caller in self._agent_run_selections

    @asynccontextmanager
    async def _selected_debug_run(
        self, caller: NodeDebugOwner, gateway_id: str, *, for_control: bool = False,
    ) -> AsyncIterator[tuple[NodeDebugRuntime, NodeDebugRunReferenceDTO]]:
        selected = self._agent_run_selections.get(caller)
        if selected is None:
            raise ValueError("Agent 尚未选择调试运行")
        owner, seen = selected
        async with self._admit_mutation(*caller), self._owner_lock(owner):
            runtime = self._runtimes.get(owner)
            if (self._agent_run_selections.get(caller) is not selected or runtime is None
                    or runtime.run_id != seen.run_id or seen.debugger_binding.gateway_id != gateway_id
                    or runtime.debugger_binding != seen.debugger_binding):
                raise RuntimeError("所选调试运行已失效或授权已撤销；请重新选择或解除附加")
            controllable = not runtime.target_exited and runtime.status in {"running", "paused"}
            if for_control and not controllable:
                raise RuntimeError(f"所选调试运行不能再控制（{runtime.status}）；请用 list_breakpoints 检查状态")
            if controllable:
                await self._reconcile_run_sources(owner, runtime)
            yield runtime, seen
            if self._agent_run_selections.get(caller) is selected:
                self._agent_run_selections[caller] = (owner, run_reference(runtime))

    def _selected_snapshot(self, runtime: NodeDebugRuntime) -> NodeDebugStateDTO | NodeDebugWorkspaceStateDTO:
        if runtime.session_id is None:
            return build_workspace_debug_snapshot(runtime, self._configuration_registry)
        return build_node_debug_snapshot(runtime)

    async def read_selected_debug_state(
        self, caller: NodeDebugOwner, gateway_id: str, *,
        tool_name: str | None = None, tool_call_id: str | None = None,
    ) -> NodeDebugStateDTO | NodeDebugWorkspaceStateDTO:
        async with self._selected_debug_run(caller, gateway_id) as (runtime, _):
            if tool_name is not None:
                self._append_action(
                    runtime, tool_name, "Agent 检查调试运行", actor="ai",
                    tool_name=tool_name, tool_call_id=tool_call_id,
                )
            return self._selected_snapshot(runtime)

    async def read_selected_debug_variables(
        self, caller: NodeDebugOwner, gateway_id: str, *, scope: str, variable_names: list[str] | None,
        tool_name: str, tool_call_id: str, extension_catalog_binding: ExtensionCatalogBindingAuditDTO | None,
    ) -> tuple[list[NodeDebugVariableDTO], NodeDebugStateDTO | NodeDebugWorkspaceStateDTO]:
        async with self._selected_debug_run(caller, gateway_id) as (runtime, _):
            state = self._selected_snapshot(runtime)
            result: Literal["success", "error"] = "success"
            message = "Agent 检查暂停位置的变量"
            try:
                variables = self._variables_from_snapshot(state, scope=scope, variable_names=variable_names)
            except (RuntimeError, ValueError) as error:
                result, message = "error", str(error)
                raise
            finally:
                self._append_action(
                    runtime, tool_name, message, actor="ai", tool_name=tool_name,
                    tool_call_id=tool_call_id, extension_catalog_binding=extension_catalog_binding, result=result,
                )
                owner = runtime.owner
                if owner[0] is not None:
                    self._session_state.write_session_manifest(*owner)
            return variables, state

    async def act_on_selected_debug_run(
        self, caller: NodeDebugOwner, gateway_id: str, command: NodeDebugActionRequest | Literal["clear_all", "remove_by_location"],
        *, tool_name: str, tool_call_id: str, breakpoint_location: tuple[str, int] | None = None,
    ) -> NodeDebugStateDTO | NodeDebugWorkspaceStateDTO:
        async with self._selected_debug_run(caller, gateway_id, for_control=True) as (runtime, seen):
            owner = runtime.owner
            if isinstance(command, (
                str, NodeDebugSetBreakpointActionRequest, NodeDebugUpdateBreakpointActionRequest, NodeDebugClearBreakpointActionRequest,
            )):
                if command == "clear_all":
                    patch = NodeDebugBreakpointEdits(remove=list(runtime.breakpoints))
                elif command == "remove_by_location":
                    point = next((item for item in runtime.breakpoints.values() if (item.path, item.line) == breakpoint_location), None)
                    if point is None:
                        raise ValueError(f"源码断点不存在: {breakpoint_location}")
                    patch = NodeDebugBreakpointEdits(remove=[point.breakpoint_id])
                else:
                    patch = self._breakpoint_action_edits(command)
                await self._patch_runtime_breakpoints(
                    runtime, patch, actor="ai", tool_name=tool_name, tool_call_id=tool_call_id,
                )
            else:
                needs_pause = command.action in {"step_over", "step_into", "step_out", "continue", "evaluate"}
                if needs_pause and seen.pause_generation is None:
                    raise ValueError("所选运行没有已观察的暂停；请先检查当前状态")
                await self._control_run(
                    runtime, command.action,
                    evaluation=command.params if isinstance(command, NodeDebugEvaluateActionRequest) else None,
                    expected_pause_generation=seen.pause_generation if needs_pause else None,
                    actor="ai", tool_name=tool_name, tool_call_id=tool_call_id,
                )
                if owner[0] is not None:
                    self._session_state.write_session_manifest(*owner)
            return self._selected_snapshot(runtime)

    async def record_tool_action(
        self,
        *,
        session_id: str,
        tool_name: str,
        tool_call_id: str,
        result: Literal["success", "error"],
        message: str,
        thread_id: str | None = None,
        extension_catalog_binding: ExtensionCatalogBindingAuditDTO | None = None,
    ) -> None:
        async with self._admit_mutation(session_id, thread_id) as admitted_owner, self._owner_lock(admitted_owner):
            session_id, thread_id = admitted_owner
            owner = self._owner_key(session_id, thread_id)
            self._session_state.ensure_loaded(session_id, thread_id)
            runtime = self._runtimes.get(owner)
            if runtime is None:
                pending = self._session_state.pending_actions(owner)
                existing_index = next(
                    (
                        index
                        for index in range(len(pending) - 1, -1, -1)
                        if pending[index].tool_name == tool_name
                        and pending[index].tool_call_id == tool_call_id
                    ),
                    None,
                )
                if existing_index is not None:
                    self._session_state.replace_pending_action(
                        owner,
                        existing_index,
                        pending[existing_index].model_copy(
                            update={
                                "message": message,
                                "result": result,
                                "actor": "ai",
                                "extension_catalog_binding": extension_catalog_binding,
                            }
                        ),
                    )
                else:
                    self._session_state.append_pending_action(
                        session_id,
                        thread_id,
                        tool_name,
                        message,
                        actor="ai",
                        tool_name=tool_name,
                        tool_call_id=tool_call_id,
                        extension_catalog_binding=extension_catalog_binding,
                        result=result,
                    )
                self._session_state.write_session_manifest(session_id, thread_id)
                return
            async with runtime.state_lock:
                existing_index = next(
                    (
                        index
                        for index in range(len(runtime.actions) - 1, -1, -1)
                        if runtime.actions[index].tool_name == tool_name
                        and runtime.actions[index].tool_call_id == tool_call_id
                    ),
                    None,
                )
                if existing_index is not None:
                    existing = runtime.actions[existing_index]
                    runtime.actions[existing_index] = existing.model_copy(
                        update={
                            "message": message,
                            "result": result,
                            "actor": "ai",
                            "extension_catalog_binding": extension_catalog_binding,
                        }
                    )
                else:
                    latest = runtime.actions[-1] if runtime.actions else None
                    source_actions = _TOOL_ACTION_SOURCES.get(tool_name, frozenset())
                    if (
                        latest is not None
                        and latest.tool_name is None
                        and latest.action in source_actions
                    ):
                        runtime.actions[-1] = latest.model_copy(
                            update={
                                "message": message,
                                "actor": "ai",
                                "tool_name": tool_name,
                                "tool_call_id": tool_call_id,
                                "extension_catalog_binding": extension_catalog_binding,
                                "result": result,
                            }
                        )
                    else:
                        self._append_action(
                            runtime,
                            tool_name,
                            message,
                            actor="ai",
                            tool_name=tool_name,
                            tool_call_id=tool_call_id,
                            extension_catalog_binding=extension_catalog_binding,
                            result=result,
                        )
            self._session_state.write_session_manifest(session_id, thread_id)
