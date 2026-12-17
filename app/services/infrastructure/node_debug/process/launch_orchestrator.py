from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from app.core.failures import failure_detail
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.node_debug import (
    NodeDebugActionRecordDTO,
    NodeDebugBindingSnapshotDTO,
    NodeDebugBreakpointDTO,
    NodeDebugBreakpointRequest,
    NodeDebugConfigurationDTO,
    NodeDebugWorkspaceActionRecordDTO,
)
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection
from app.services.infrastructure.node_debug.breakpoint.breakpoint_mutations import (
    NodeDebugBreakpointMutations,
)
from app.services.infrastructure.node_debug.breakpoint.breakpoints import (
    runtime_breakpoint,
)
from app.services.infrastructure.node_debug.configuration.configuration_factory import (
    NodeDebugConfigurationFactory,
)
from app.services.infrastructure.node_debug.configuration.runtime_config import (
    NodeDebugRuntimeConfig,
)
from app.services.infrastructure.node_debug.process.inspector import NodeDebugInspector
from app.services.infrastructure.node_debug.process.launch_claim import (
    claim_with_target_pid,
    new_launch_claim,
)
from app.services.infrastructure.node_debug.process.plugin_runtime import (
    NodeDebugPluginRuntime,
)
from app.services.infrastructure.node_debug.process.process_lifecycle import (
    NodeDebugProcessLifecycle,
)
from app.services.infrastructure.node_debug.runtime_state import (
    NodeDebugActionAppender,
    NodeDebugLaunchClaimWriter,
    NodeDebugRuntime,
)
from app.services.infrastructure.node_debug.session.session_state import (
    NodeDebugSessionState,
)
from app.services.infrastructure.node_debug.session.thread_owner import (
    NodeDebugRunOwner,
)


@dataclass(frozen=True, slots=True)
class NodeDebugLaunchRequest:
    owner: NodeDebugRunOwner
    path: str
    args: list[str]
    breakpoints: list[NodeDebugBreakpointRequest]
    configuration_id: str | None
    launch_profile_name: str | None
    working_directory: str | None
    actor: Literal["human", "ai", "system"]
    tool_name: str | None
    tool_call_id: str | None
    debugger_binding: NodeDebugBindingSnapshotDTO | None = None
    request_id: str | None = None
    expected_revision: int | None = None
    restart_breakpoints: list[NodeDebugBreakpointDTO] | None = None
    replace_run_id: str | None = None


class NodeDebugLaunchConfigReader(Protocol):
    def __call__(self) -> NodeDebugRuntimeConfig: ...


class NodeDebugLaunchProcessMonitor(Protocol):
    async def __call__(self, runtime: NodeDebugRuntime) -> None: ...


class NodeDebugLaunchTerminalErrorMessage(Protocol):
    def __call__(
        self, runtime: NodeDebugRuntime, return_code: int
    ) -> str | None: ...


class NodeDebugLaunchHandshakeTimeoutMessage(Protocol):
    def __call__(
        self, timeout_seconds: float
    ) -> str: ...


class NodeDebugLaunchSessionLoader(Protocol):
    def __call__(self, session_id: str, thread_id: str) -> None: ...


class NodeDebugLaunchConfigurationReader(Protocol):
    def __call__(
        self,
        configuration_id: str,
    ) -> NodeDebugConfigurationDTO: ...


class NodeDebugLaunchStatePersister(Protocol):
    def __call__(self, session_id: str, thread_id: str) -> None: ...


class NodeDebugLaunchClaimMarker(Protocol):
    async def __call__(self, runtime: NodeDebugRuntime) -> None: ...


class NodeDebugPausedBreakpointChecker(Protocol):
    def __call__(self, runtime: NodeDebugRuntime) -> bool: ...


@dataclass(slots=True)
class NodeDebugLaunchContext:
    workspace_root: Path
    workspace_id: str | None
    gateway_connection: GatewayTransportConnection
    configuration_factory: NodeDebugConfigurationFactory
    breakpoint_mutations: NodeDebugBreakpointMutations
    inspector: NodeDebugInspector
    lifecycle: NodeDebugProcessLifecycle
    runtimes: MutableMapping[NodeDebugRunOwner, NodeDebugRuntime]
    session_state: NodeDebugSessionState
    observe_sources: Callable[[list[NodeDebugBreakpointDTO], Iterable[str]], tuple[list[NodeDebugBreakpointDTO], dict[str, str | None]]]
    run_change_listener: Callable[[NodeDebugRuntime], Callable[[], None]]
    runtimes_lock: asyncio.Lock
    max_actions: int
    load_session: NodeDebugLaunchSessionLoader
    read_configuration: NodeDebugLaunchConfigurationReader
    read_runtime_config: NodeDebugLaunchConfigReader
    persist_state: NodeDebugLaunchStatePersister
    write_claim: NodeDebugLaunchClaimWriter
    mark_claim_running: NodeDebugLaunchClaimMarker
    append_action: NodeDebugActionAppender
    is_paused_at_breakpoint: NodeDebugPausedBreakpointChecker
    monitor_process: NodeDebugLaunchProcessMonitor
    terminal_error_message: NodeDebugLaunchTerminalErrorMessage


class NodeDebugLaunchOrchestrator:
    """按单一顺序编排 Node 调试启动：配置、claim、spawn、握手和持久化。"""

    def __init__(self, context: NodeDebugLaunchContext) -> None:
        self._context = context

    async def launch(self, request: NodeDebugLaunchRequest) -> NodeDebugRuntime:
        context = self._context
        session_id, key = request.owner
        thread_id = key if session_id is not None else None
        if session_id is not None:
            context.load_session(session_id, key)
        await context.lifecycle.assert_claim_recoverable(request.owner)
        previous = context.runtimes.get(request.owner)
        selected_configuration_id = request.configuration_id
        selected_configuration = (
            context.read_configuration(selected_configuration_id)
            if selected_configuration_id is not None else None
        )
        if selected_configuration is not None:
            if selected_configuration.revision != request.expected_revision:
                raise RuntimeError("调试方案已被修改；请重新加载后再启动")
            if request.replace_run_id is not None:
                if (previous is None or previous.run_id != request.replace_run_id
                        or previous.target_exited):
                    raise RuntimeError("待重启的调试运行已结清或更换")
            elif previous is not None and not previous.target_exited:
                if (previous.configuration_done and previous.status in {"running", "paused"}
                        and previous.debugger_binding == request.debugger_binding):
                    return previous
                raise RuntimeError(f"已有调试运行尚未结清: configuration_id={selected_configuration_id}, run_id={previous.run_id}")

        def persist_thread_state() -> None:
            if session_id is not None:
                context.persist_state(session_id, key)

        path = selected_configuration.script_path if selected_configuration is not None else request.path
        if not path:
            raise ValueError("调试启动缺少目标文件")

        runtime_config = context.read_runtime_config()
        if not runtime_config.enabled:
            raise RuntimeError("源码调试能力未启用: runtime.debug.enabled=false")
        profile_name, profile = runtime_config.resolve_profile(
            selected_configuration.launch_profile_name if selected_configuration is not None else request.launch_profile_name
        )
        if profile.adapter != "node_inspector":
            raise RuntimeError(
                f"当前版本不支持调试 adapter: {profile.adapter}; 仅支持 node_inspector"
            )
        if profile.runtime != "node":
            raise RuntimeError(
                f"Node Inspector profile 的 runtime 必须是 node: {profile.runtime!r}"
            )
        working_directory = selected_configuration.working_directory if selected_configuration is not None else request.working_directory
        resolved_working_directory = context.configuration_factory.resolve_working_directory(
            working_directory or profile.working_directory
        )
        script_path, relative_path = context.configuration_factory.resolve_script_path(
            path
        )
        normalized_args = context.configuration_factory.normalize_args(
            (selected_configuration.args if selected_configuration is not None else request.args) or profile.args
        )
        node_bin = runtime_config.node.executable.strip() or "node"

        thread_owner = (session_id, key) if session_id is not None else None
        if selected_configuration is not None:
            points = [runtime_breakpoint(item) for item in selected_configuration.breakpoints]
        elif request.restart_breakpoints is not None:
            points = request.restart_breakpoints
        else:
            points = context.configuration_factory.create_breakpoints(request.breakpoints)
        points_by_location = {(point.path, point.line, point.column): point for point in points}
        requested_breakpoints, source_digests = await run_sync_shielded(
            context.observe_sources, list(points_by_location.values()), (relative_path,),
        )
        pending_actions = context.session_state.pending_actions(thread_owner) if thread_owner is not None else []
        async with context.runtimes_lock:
            previous = context.runtimes.get(request.owner)
            previous_actions: list[NodeDebugActionRecordDTO | NodeDebugWorkspaceActionRecordDTO] = []
            if previous is not None:
                async with previous.state_lock:
                    previous_actions = [
                        action.model_copy(deep=True)
                        for action in previous.actions[-context.max_actions :]
                    ]
            if previous is not None:
                previous_outcome = await context.lifecycle.stop_runtime(previous)
                if previous_outcome == "reconcile_required":
                    raise RuntimeError(
                        "旧调试实例无法核实终态，已保持 reconcile_required；"
                        "核实并结清前拒绝启动新实例: "
                        f"session_id={session_id}, thread_id={thread_id}"
                    )
            runtime = NodeDebugRuntime(
                session_id=session_id,
                thread_id=thread_id,
                configuration_id=selected_configuration_id,
                debugger_binding=request.debugger_binding,
                workspace_root=context.workspace_root,
                script_path=script_path,
                relative_script_path=relative_path,
                args=list(normalized_args),
                working_directory=resolved_working_directory,
                launch_profile_name=profile_name,
                command_timeout_seconds=runtime_config.command_timeout_seconds,
            )
            runtime.breakpoints = {point.breakpoint_id: point for point in requested_breakpoints}
            source_actions = previous_actions if previous is not None else pending_actions
            runtime.actions.extend(action.model_copy(deep=True) for action in source_actions)
            del runtime.actions[:-context.max_actions]
            context.runtimes[request.owner] = runtime
            runtime.on_changed = context.run_change_listener(runtime)
            if thread_owner is not None:
                context.session_state.consume_pending_actions(thread_owner)
            runtime.loaded_source_digests = source_digests
            persist_thread_state()

        debugger_binding = runtime.debugger_binding
        if debugger_binding is None:
            raise RuntimeError("调试运行必须绑定当前 Gateway Workspace 的 ready Debug 插件")
        claim = new_launch_claim(
            session_id=session_id,
            thread_id=thread_id,
            run_id=runtime.run_id,
            configuration_id=selected_configuration_id,
            debugger_binding=debugger_binding,
            script_path=relative_path,
            args=normalized_args,
            node_executable=node_bin,
            working_directory=(
                resolved_working_directory.relative_to(context.workspace_root).as_posix()
                if resolved_working_directory != context.workspace_root
                else ""
            ),
            launch_profile_name=profile_name,
            breakpoints=list(runtime.breakpoints.values()),
        )
        runtime.process_instance_id = claim.process_instance_id
        try:
            async with runtime.state_lock:
                await context.write_claim(claim)
                if runtime.closing:
                    raise RuntimeError(
                        "并发的停止请求已接管该调试运行时，取消 spawn: "
                        f"session_id={session_id}, thread_id={thread_id}"
                    )
            if runtime.debugger_binding is None or context.workspace_id is None:
                raise RuntimeError("调试运行必须绑定当前 Gateway Workspace 的 ready Debug 插件")
            plugin_runtime = await NodeDebugPluginRuntime.connect(
                binding=runtime.debugger_binding,
                workspace_id=context.workspace_id,
                connection=context.gateway_connection,
                request_id=request.request_id,
                run_id=runtime.run_id,
            )
            runtime.plugin_runtime = plugin_runtime
            plugin_result = await plugin_runtime.launch({
                "node_executable": node_bin,
                "inspector_host": runtime_config.node.inspector_host,
                "inspector_port": runtime_config.node.inspector_port,
                "script_path": str(script_path),
                "working_directory": str(resolved_working_directory),
                "args": normalized_args,
                "process_instance_id": claim.process_instance_id,
            })
            pid = plugin_result["pid"]
            if type(pid) is not int:
                raise TypeError("Debug 插件 launch 回执 PID 无效")
            runtime.target_pid = pid
            runtime.process_instance_id = claim.process_instance_id
            claim = claim_with_target_pid(claim, pid=pid)
            await context.write_claim(claim)
            runtime.process_task = asyncio.create_task(context.monitor_process(runtime))
            await context.inspector.connect(runtime)
            await context.inspector.command(runtime, "Runtime.enable")
            await context.inspector.command(runtime, "Debugger.enable")
            await context.inspector.command(
                runtime,
                "NodeRuntime.notifyWhenWaitingForDisconnect",
                {"enabled": True},
            )
            for breakpoint in runtime.breakpoints.values():
                if breakpoint.enabled and breakpoint.relocation_status == "current":
                    await context.breakpoint_mutations.install_breakpoint(runtime, breakpoint)
            async with runtime.state_lock:
                runtime.status = "starting"
            await context.inspector.command(runtime, "Runtime.runIfWaitingForDebugger")
            await context.inspector.wait_for_execution_state(runtime)
            resume_initial_pause = False
            async with runtime.state_lock:
                if (runtime.status == "paused"
                        and not context.is_paused_at_breakpoint(runtime)):
                    runtime.status = "running"
                    context.inspector.clear_paused_snapshot(runtime)
                    runtime.last_stopped_frame = None
                    resume_initial_pause = True
            if resume_initial_pause:
                await context.inspector.command(runtime, "Debugger.resume")
                await context.inspector.wait_for_execution_state(runtime)
            await context.inspector.wait_for_frame_variables(runtime)
            return_code = runtime.target_exit_code
            if return_code is not None and return_code != 0:
                # Debug 插件已确认目标进程退出；输出由同一控制通道保存。
                raise RuntimeError(
                    context.terminal_error_message(runtime, return_code)
                    or f"Node 调试进程在握手期间退出，退出码: {return_code}"
                )
            if not runtime.target_exited:
                await context.mark_claim_running(runtime)
            async with runtime.state_lock:
                if return_code is None and runtime.status not in {
                    "exited",
                    "failed",
                    "paused",
                }:
                    runtime.status = "running"
                runtime.error_message = runtime.logpoint_error_message
                runtime.configuration_done = True
                context.append_action(
                    runtime,
                    "start",
                    "已启动 Node Inspector",
                    actor=request.actor,
                    tool_name=request.tool_name,
                    tool_call_id=request.tool_call_id,
                )
            runtime.on_changed()
            persist_thread_state()
        except Exception as error:
            if isinstance(error, OSError):
                # 原生位置留在诊断及 cause；状态、动作和 manifest 共用同一公开事实。
                message = failure_detail(
                    error, stage="node-debug-launch",
                    label=(
                        "启动 Node Inspector 失败: "
                        f"session_id={session_id}, thread_id={thread_id}"
                    ),
                )
            else:
                message = f"启动 Node Inspector 失败: {error}"
            async with runtime.state_lock:
                runtime.status = "failed"
                runtime.error_message = message
                context.append_action(
                    runtime,
                    "start_failed",
                    message,
                    actor=request.actor,
                    tool_name=request.tool_name,
                    tool_call_id=request.tool_call_id,
                    result="error",
                )
            persist_thread_state()
            await context.lifecycle.stop_runtime(runtime, clear_error=False)
            raise RuntimeError(message) from error
        return runtime



__all__ = [
    "NodeDebugLaunchContext",
    "NodeDebugLaunchOrchestrator",
    "NodeDebugLaunchRequest",
]
