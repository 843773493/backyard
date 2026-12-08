from __future__ import annotations

from collections.abc import Iterable
from contextlib import nullcontext

from app.core.failures import failure_detail
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.node_debug import (
    NodeDebugBreakpointDTO,
    NodeDebugConfigurationDTO,
)
from app.services.infrastructure.node_debug.breakpoint.breakpoints import (
    BreakpointSource,
    runtime_breakpoint,
)
from app.services.infrastructure.node_debug.runtime_state import (
    LIVE_NODE_DEBUG_RUNTIME_STATUSES,
    NodeDebugActionAppender,
    NodeDebugCommandSender,
    NodeDebugRuntime,
    dap_breakpoint_state,
    publish_dap_event,
)
from app.services.infrastructure.node_debug.session.session_state import (
    NodeDebugSessionState,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths


class NodeDebugSourceReconciliation:
    """按磁盘源码摘要对账运行时断点与源码变更状态。"""

    def __init__(
        self,
        *,
        file_paths: WorkspaceFilePaths,
        session_state: NodeDebugSessionState,
        command: NodeDebugCommandSender,
        append_action: NodeDebugActionAppender,
    ) -> None:
        self._file_paths = file_paths
        self._session_state = session_state
        self._command = command
        self._append_action = append_action

    def observe_sources(
        self,
        breakpoints: list[NodeDebugBreakpointDTO],
        loaded_paths: Iterable[str],
    ) -> tuple[list[NodeDebugBreakpointDTO], dict[str, str | None]]:
        # 同文件一次读盘、一次摘要；按文件处理，正文不跨文件或跨请求驻留。
        indices_by_path: dict[str, list[int]] = {}
        for index, breakpoint in enumerate(breakpoints):
            indices_by_path.setdefault(breakpoint.path, []).append(index)
        for path in loaded_paths:
            indices_by_path.setdefault(path, [])
        reconciled = list(breakpoints)
        digests: dict[str, str | None] = {}
        for path, indices in indices_by_path.items():
            source, uri = self._file_paths.resolve(path, allow_external=False)
            observed = BreakpointSource(source, uri=uri)
            digests[path] = observed.digest
            for index in indices:
                reconciled[index] = observed.reconcile(breakpoints[index])
            del observed
        return reconciled, digests

    async def reconcile(
        self,
        session_id: str | None,
        thread_id: str | None,
        runtime: NodeDebugRuntime | None,
        configuration: NodeDebugConfigurationDTO | None,
    ) -> list[NodeDebugBreakpointDTO]:
        """一次读取同时核对配置锚点与运行投影；两者不能互相回写。"""
        defined = [runtime_breakpoint(item) for item in configuration.breakpoints] if configuration else []
        if runtime is None and not defined:
            return []
        async with runtime.state_lock if runtime is not None else nullcontext():
            breakpoints = list(runtime.breakpoints.values()) if runtime is not None else []
            observed, digests = await run_sync_shielded(
                self.observe_sources, [*defined, *breakpoints],
                tuple(runtime.loaded_source_digests) if runtime is not None else (),
            )
        observed_definitions, reconciled = observed[:len(defined)], observed[len(defined):]
        if runtime is None:
            if session_id is not None and thread_id is not None:
                for before, after in zip(defined, observed_definitions, strict=True):
                    if before != after:
                        self._session_state.append_pending_action(
                            session_id, thread_id, "breakpoint_reconciled",
                            after.relocation_message or f"断点状态已更新: {after.path}:{after.line}",
                            actor="system",
                        )
            return observed_definitions

        changed = False
        relocation_messages: list[str] = []
        invalidated_inspector_ids: list[tuple[str, str]] = []
        for breakpoint, next_breakpoint in zip(breakpoints, reconciled, strict=True):
            if next_breakpoint != breakpoint:
                changed = True
                relocation_messages.append(
                    next_breakpoint.relocation_message
                    or f"断点状态已更新: {next_breakpoint.path}:{next_breakpoint.line}"
                )
            if next_breakpoint.relocation_status != "current":
                inspector_id = runtime.inspector_breakpoint_ids.get(
                    breakpoint.breakpoint_id
                )
                if inspector_id is not None:
                    invalidated_inspector_ids.append(
                        (breakpoint.breakpoint_id, inspector_id)
                    )

        newly_changed_paths: set[str] = set()
        active = runtime.status in LIVE_NODE_DEBUG_RUNTIME_STATUSES
        changed_paths = set()
        for path, loaded_digest in runtime.loaded_source_digests.items():
            if digests[path] != loaded_digest:
                changed_paths.add(path)
        if active and changed_paths:
            newly_changed_paths = changed_paths - runtime.source_changed_paths
            runtime.requires_restart = True
            runtime.source_changed_paths.update(changed_paths)
            if newly_changed_paths:
                self._append_action(
                    runtime,
                    "source_changed",
                    "磁盘源码已变化，相关断点已失效；如需运行新源码可重启调试: "
                    + "、".join(sorted(newly_changed_paths)),
                    actor="system",
                )
        if changed:
            async with runtime.state_lock:
                runtime.breakpoints = {
                    breakpoint.breakpoint_id: breakpoint
                    for breakpoint in reconciled
                }
                for breakpoint_id, _inspector_id in invalidated_inspector_ids:
                    runtime.inspector_breakpoint_ids.pop(breakpoint_id, None)
            for before, after in zip(breakpoints, reconciled, strict=True):
                if before != after:
                    publish_dap_event(runtime, "breakpoint", {"reason": "changed", **dap_breakpoint_state(after)})
            for message in relocation_messages:
                self._append_action(
                    runtime,
                    "breakpoint_reconciled",
                    message,
                    actor="system",
                )
        if invalidated_inspector_ids and runtime.inspector.socket is not None:
            for breakpoint_id, inspector_id in invalidated_inspector_ids:
                try:
                    await self._command(
                        runtime,
                        "Debugger.removeBreakpoint",
                        {"breakpointId": inspector_id},
                    )
                except Exception as error:  # noqa: BLE001 - 失效标记不能阻断调试
                    self._append_action(
                        runtime,
                        "breakpoint_invalidation_failed",
                        failure_detail(
                            error, stage="node-debug-breakpoint-invalidation",
                            label=(
                                f"清理失效 Inspector 断点失败: session_id={session_id}, "
                                f"thread_id={thread_id}, breakpoint_id={breakpoint_id}"
                            ),
                            include_reason=False,
                        ),
                        actor="system",
                        result="error",
                    )
        if (changed or newly_changed_paths) and session_id is not None and thread_id is not None:
            self._session_state.write_session_manifest(session_id, thread_id)
        return observed_definitions
