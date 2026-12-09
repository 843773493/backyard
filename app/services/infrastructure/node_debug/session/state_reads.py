"""Node Debug 状态读取入口链路。

承载 get_state/get_variables 两条只读入口：冷读取时按持久 claim 核实旧实例、
对账 source、并组装权威快照。由 NodeDebugService 继承（宿主必须提供
_runtimes、_session_state、_configuration_registry、_claim_runtime、
_admit_mutation、_reconcile_run_sources 与快照装配），
不反向依赖顶层 service.py。
"""

from __future__ import annotations

from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.node_debug import (
    NodeDebugActionRecordDTO,
    NodeDebugStateDTO,
    NodeDebugThreadSummaryDTO,
    NodeDebugVariableDTO,
    NodeDebugWorkspaceStateDTO,
)
from app.services.infrastructure.node_debug.session.snapshot import (
    MAX_NODE_DEBUG_ACTIONS,
    build_node_debug_snapshot,
)

_MODEL_RUN_ACTIONS = frozenset({
    "start", "start_failed", "stop", "stop_result_unknown",
    "continue", "pause", "step_over", "step_into", "step_out",
})


class NodeDebugStateReadMixin:
    """状态读取入口链路的方法族（由 NodeDebugService 继承）。"""

    async def get_state(
        self, session_id: str, thread_id: str | None = None
    ) -> NodeDebugStateDTO:
        async with self._admit_mutation(session_id, thread_id) as owner, self._owner_lock(owner):
            return await self._get_state_admitted(*owner)

    async def latest_human_run_action(
        self, session_id: str, thread_id: str,
    ) -> tuple[str, str, str] | None:
        """只读原审计；调用方持 Session 读准入，不对账进程或加载配置。"""
        owner = (session_id, thread_id)
        runtime = self._runtimes.get(owner)
        if runtime is not None:
            async with runtime.state_lock:
                actions = runtime.actions[-MAX_NODE_DEBUG_ACTIONS:]
        elif self._session_store is not None:
            manifest = await run_sync_shielded(self._session_store.read_manifest, *owner)
            actions = manifest.actions[-MAX_NODE_DEBUG_ACTIONS:] if manifest is not None else ()
        else:
            return None
        for entry in reversed(actions):
            if (isinstance(entry, NodeDebugActionRecordDTO)
                    and (entry.session_id, entry.thread_id) == owner
                    and entry.action in _MODEL_RUN_ACTIONS):
                # AI 已控制过该 run 时，不把更早的人工动作当作新情况。
                return (entry.action_id, entry.action, entry.result) if entry.actor == "human" else None
        return None

    async def _get_state_admitted(
        self, session_id: str, thread_id: str
    ) -> NodeDebugStateDTO:
        """读取状态并对账；调用方必须已持有该 Session 准入。"""
        owner = (session_id, thread_id)
        self._session_state.ensure_loaded(session_id, thread_id)
        self._configuration_registry.refresh_new_files(session_id, thread_id)
        runtime = self._runtimes.get(owner)
        await self._reconcile_run_sources(owner, runtime)
        return await self._snapshot_state(session_id, thread_id)

    async def stream_state(self, session_id: str, thread_id: str):
        first = True
        async for _ in self._session_state.changes(session_id, thread_id):
            if first:
                first = False
                yield await self.get_state(session_id, thread_id)
            else:
                yield await self._snapshot_state(session_id, thread_id)

    async def stream_thread_summary(self, session_id: str, thread_id: str):
        previous = None
        async for _ in self._session_state.changes(session_id, thread_id):
            # 只消费当前运行投影，不读源码、堆栈详情、变量或动作历史。
            owner = self._resolve_owner(session_id, thread_id)
            self._session_state.ensure_loaded(*owner)
            registry = self._configuration_registry
            runtime = self._runtimes.get(owner)
            if runtime is None:
                claim = self._claim_runtime.active_claim(*owner)
                if claim is not None:
                    status = "execution_lost" if claim.phase == "execution_lost" else "reconcile_required"
                else:
                    status = "idle"
                summary = NodeDebugThreadSummaryDTO(
                    session_id=session_id, thread_id=thread_id, status=status,
                    configuration_name=registry.active_name(*owner), script_path=registry.selection(*owner).script_path,
                    error_message=claim.reconcile_reason if claim is not None else None,
                )
            else:
                async with runtime.state_lock:
                    frame = runtime.call_stack[0] if runtime.status == "paused" and runtime.call_stack else None
                    summary = NodeDebugThreadSummaryDTO(
                        session_id=session_id, thread_id=thread_id, status=runtime.status,
                        configuration_name=registry.active_name(*owner), script_path=runtime.relative_script_path,
                        paused_path=frame.path if frame is not None else None,
                        paused_line=frame.line if frame is not None else None,
                        run_id=runtime.run_id, error_message=runtime.error_message,
                    )
            if summary != previous:
                previous = summary
                yield summary

    async def _snapshot_state(self, session_id: str, thread_id: str) -> NodeDebugStateDTO:
        owner = session_id, thread_id
        runtime = self._runtimes.get(owner)
        if runtime is None:
            selection = self._configuration_registry.selection(session_id, thread_id)
            claim = self._claim_runtime.active_claim(session_id, thread_id)
            return NodeDebugStateDTO(
                session_id=session_id,
                thread_id=thread_id,
                status=(
                    "execution_lost"
                    if claim is not None and claim.phase == "execution_lost"
                    else "idle"
                ),
                error_message=(
                    claim.reconcile_reason
                    if claim is not None and claim.phase == "execution_lost"
                    else None
                ),
                active_configuration_id=self._configuration_registry.active_id(
                    session_id, thread_id
                ),
                active_configuration_name=self._configuration_registry.active_name(
                    session_id, thread_id
                ),
                configurations=self._configuration_registry.summaries(
                    session_id, thread_id
                ),
                script_path=selection.script_path,
                working_directory=selection.working_directory,
                launch_profile_name=selection.launch_profile_name,
                args=list(selection.args),
                breakpoints=self._configuration_registry.active_breakpoints(*owner),
                actions=[
                    action.model_copy(deep=True)
                    for action in self._session_state.pending_actions(owner)
                ],
                configuration_revision=(
                    self._configuration_registry.active_revision(session_id, thread_id)
                ),
            )
        async with runtime.state_lock:
            return build_node_debug_snapshot(
                runtime,
                self._configuration_registry,
            )

    async def get_variables(
        self,
        *,
        session_id: str,
        thread_id: str | None = None,
        variable_names: list[str] | None = None,
        scope: str = "all",
    ) -> tuple[list[NodeDebugVariableDTO], NodeDebugStateDTO]:
        async with self._admit_mutation(session_id, thread_id) as owner, self._owner_lock(owner):
            state = await self._get_state_admitted(*owner)
            variables = self._variables_from_snapshot(state, scope=scope, variable_names=variable_names)
        return variables, state

    @staticmethod
    def _variables_from_snapshot(
        state: NodeDebugStateDTO | NodeDebugWorkspaceStateDTO,
        *, scope: str, variable_names: list[str] | None = None,
    ) -> list[NodeDebugVariableDTO]:
        if state.status != "paused" or not state.call_stack:
            raise RuntimeError("只有暂停在源码断点时才能检查变量")
        if scope not in {"local", "global", "all"}:
            raise ValueError(f"不支持的变量 scope: {scope}")
        requested = set(variable_names or [])
        result: list[NodeDebugVariableDTO] = []
        for variable in state.call_stack[0].variables:
            if scope != "all" and variable.scope != scope:
                continue
            if requested and variable.name not in requested:
                continue
            result.append(variable.model_copy(deep=True))
        if variable_names:
            found = {variable.name for variable in result}
            missing = [name for name in variable_names if name not in found]
            if missing:
                raise ValueError("当前暂停上下文找不到指定变量: " + ", ".join(missing))
        return result
