from __future__ import annotations

from pathlib import Path

from app.core.path_utils import safe_join
from app.schemas.internal_v2.node_debug import (
    NodeDebugBreakpointDTO,
    NodeDebugBreakpointPatchRequest,
    NodeDebugSetBreakpointParams,
)
from app.services.infrastructure.node_debug.breakpoint.breakpoint_expressions import (
    inspector_breakpoint_condition,
)
from app.services.infrastructure.node_debug.breakpoint.breakpoints import (
    portable_breakpoint,
)
from app.services.infrastructure.node_debug.configuration.configuration_factory import (
    NodeDebugConfigurationFactory,
)
from app.services.infrastructure.node_debug.runtime_state import (
    NodeDebugCommandSender,
    NodeDebugRuntime,
)


class NodeDebugBreakpointMutations:
    """编辑权威断点并将其投影到适用的 Inspector 运行。"""

    def __init__(
        self,
        *,
        configuration_factory: NodeDebugConfigurationFactory,
        command: NodeDebugCommandSender,
    ) -> None:
        self._configuration_factory = configuration_factory
        self._command = command

    def patched(
        self,
        breakpoints: list[NodeDebugBreakpointDTO],
        patch: NodeDebugBreakpointPatchRequest,
        *,
        require_source_version: bool,
    ) -> list[NodeDebugBreakpointDTO]:
        by_id = {item.breakpoint_id: item for item in breakpoints}
        affected = [*patch.remove, *(item.breakpoint_id for item in patch.update)]
        if len(set(affected)) != len(affected):
            raise ValueError("同一断点不能重复编辑")
        if missing := set(affected).difference(by_id):
            raise ValueError(f"源码断点不存在: {', '.join(sorted(missing))}")
        for key in patch.remove:
            del by_id[key]
        anchors = list(patch.add)
        targets: list[NodeDebugBreakpointDTO] = []
        for edit in patch.update:
            current = by_id[edit.breakpoint_id]
            fields = edit.model_dump(exclude_unset=True, exclude={"breakpoint_id"})
            candidate = {**current.model_dump(include=set(NodeDebugSetBreakpointParams.model_fields)), **fields}
            params = NodeDebugSetBreakpointParams.model_validate(candidate)
            if not set(fields).difference({"enabled"}):
                by_id[edit.breakpoint_id] = current.model_copy(update=fields)
            else:
                anchors.append(params)
                targets.append(current)
        if require_source_version and anchors and patch.source_digest is None:
            raise ValueError("设置或编辑源码断点必须提供所见源码版本")
        anchored = self._configuration_factory.create_breakpoints(anchors, source_digest=patch.source_digest)
        by_id.update((item.breakpoint_id, item) for item in anchored[:len(patch.add)])
        for previous, replacement in zip(targets, anchored[len(patch.add):], strict=True):
            by_id[previous.breakpoint_id] = replacement.model_copy(update={
                "breakpoint_id": previous.breakpoint_id, "created_at": previous.created_at,
            })
        locations = set()
        for item in by_id.values():
            location = (item.path, item.line, item.column)
            if location in locations:
                raise ValueError(f"源码断点已存在: {item.path}:{item.line}:{item.column}")
            locations.add(location)
        return list(by_id.values())

    async def synchronize(
        self,
        runtime: NodeDebugRuntime,
        desired: list[NodeDebugBreakpointDTO],
    ) -> None:
        """运行只投影已提交方案；运行验证与重新定位不反写启动选项。"""
        desired_by_id = {}
        for point in desired:
            if (point.relocation_status == "current" and point.path in runtime.loaded_source_digests
                    and runtime.loaded_source_digests[point.path] != point.source_digest):
                point = point.model_copy(update={
                    "relocation_status": "pending_update",
                    "relocation_message": "运行加载的源码已变化；重启进程后应用新断点",
                })
            desired_by_id[point.breakpoint_id] = point
        for key, previous in list(runtime.breakpoints.items()):
            point = desired_by_id.get(key)
            if point is not None and portable_breakpoint(previous) == portable_breakpoint(point):
                continue
            inspector_id = runtime.inspector_breakpoint_ids.get(key)
            if inspector_id and runtime.inspector.socket is not None:
                await self._command(runtime, "Debugger.removeBreakpoint", {"breakpointId": inspector_id})
            async with runtime.state_lock:
                runtime.inspector_breakpoint_ids.pop(key, None)
                runtime.breakpoints.pop(key, None)
        for point in desired_by_id.values():
            if point.breakpoint_id in runtime.breakpoints:
                continue
            if (point.enabled and point.relocation_status == "current"
                    and runtime.status in {"running", "paused"} and runtime.inspector.socket is not None):
                await self.install_breakpoint(runtime, point)
            else:
                async with runtime.state_lock:
                    runtime.breakpoints[point.breakpoint_id] = point

    async def install_breakpoint(
        self,
        runtime: NodeDebugRuntime,
        breakpoint: NodeDebugBreakpointDTO,
        *,
        script_path: Path | None = None,
    ) -> None:
        target_path = script_path or safe_join(runtime.workspace_root, breakpoint.path)
        condition = inspector_breakpoint_condition(
            breakpoint_id=breakpoint.breakpoint_id,
            condition=breakpoint.condition,
            hit_condition=breakpoint.hit_condition,
            log_message=breakpoint.log_message,
        )
        result = await self._command(
            runtime,
            "Debugger.setBreakpointByUrl",
            {
                "url": target_path.as_uri(),
                "lineNumber": breakpoint.line - 1,
                "columnNumber": breakpoint.column - 1,
                **({"condition": condition} if condition else {}),
            },
        )
        inspector_id = result.get("breakpointId")
        locations = result.get("locations")
        actual_line = None
        if isinstance(locations, list) and locations:
            location = locations[0]
            if isinstance(location, dict) and isinstance(
                location.get("lineNumber"), int
            ):
                actual_line = int(location["lineNumber"]) + 1
        if not isinstance(inspector_id, str):
            raise TypeError("Node Inspector 设置断点响应缺少 breakpointId")
        async with runtime.state_lock:
            runtime.inspector_breakpoint_ids[breakpoint.breakpoint_id] = inspector_id
            runtime.breakpoints[breakpoint.breakpoint_id] = breakpoint.model_copy(
                update={
                    "verified": actual_line is not None,
                    "actual_line": actual_line,
                    "relocation_status": "current",
                    "relocation_message": None,
                }
            )
