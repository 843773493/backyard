"""Workbench DAP 请求到现有 NodeDebug owner 的协议映射。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import TracebackType
from typing import TYPE_CHECKING, Literal, Self

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.schemas.internal_v2.node_debug import (
    NodeDebugControlActionRequest,
    NodeDebugEvaluateActionRequest,
    NodeDebugEvaluateParams,
    NodeDebugSetBreakpointParams,
)
from app.services.infrastructure.node_debug.runtime_state import (
    DebugDelivery,
    dap_breakpoint_state,
    dap_stopped_body,
)

if TYPE_CHECKING:
    from app.services.infrastructure.node_debug.runtime_state import NodeDebugRuntime
    from app.services.infrastructure.node_debug.service import NodeDebugService


class NodeDebugDAPUnavailable(PermissionError):
    """请求身份与当前可订阅的调试 owner 不匹配。"""


class NodeDebugDAPSession:
    def __init__(self, service: NodeDebugService, runtime: NodeDebugRuntime) -> None:
        self._service = service
        self._runtime = runtime
        self._owner = runtime.owner
        self._sequence = 1
        self._frames: dict[int, tuple[str, int]] = {}
        self._scopes: dict[int, tuple[str, int, int]] = {}
        self._reference = 1
        self._request_pause_generation = runtime.pause_generation
        self._delivery = DebugDelivery()
        self._attached = False
        self._configured = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, _type: type[BaseException] | None, _error: BaseException | None,
                 _traceback: TracebackType | None) -> None:
        self._runtime.dap_subscribers.discard(self._delivery)
        self._delivery.close(discard=True)

    @property
    def overloaded(self) -> bool:
        return self._delivery.closed.is_set()

    async def wait_overloaded(self) -> None:
        await self._delivery.closed.wait()

    async def events(self) -> AsyncIterator[dict[str, object]]:
        while True:
            dropped, event = await self._delivery.read()
            if dropped:
                yield self.event("output", {"category": "console", "output": f"[调试输出缺口：省略 {dropped} 条]\n"})
            if event is None:
                if self.overloaded:
                    return
                continue
            name, body = event.get("event"), event.get("body")
            if isinstance(name, str) and isinstance(body, dict):
                yield self.event(name, body)

    async def dispatch(self, message: object) -> dict[str, object]:
        if not isinstance(message, dict) or message.get("type") != "request":
            raise ValueError("DAP 输入必须是 request 对象")
        request_seq = message.get("seq")
        command = message.get("command")
        arguments = message.get("arguments", {})
        if type(request_seq) is not int or not isinstance(command, str) or not isinstance(arguments, dict):
            raise ValueError("DAP request 缺少有效 seq、command 或 arguments")
        success = True
        body: dict[str, object] = {}
        error_message: str | None = None
        try:
            async with (
                (self._service._admit_mutation(*self._owner) if self._owner[0] is not None
                 else self._service._admit_run(self._owner)),
                self._service._owner_lock(self._owner),
            ):
                if self._service._runtimes.get(self._owner) is not self._runtime:
                    raise RuntimeError("Node Debug run 已更换")
                if self._request_pause_generation != self._runtime.pause_generation:
                    self._frames.clear()
                    self._scopes.clear()
                self._request_pause_generation = self._runtime.pause_generation
                body = await self._dispatch(command, arguments)
        except (KeyError, TypeError, ValueError, RuntimeError) as error:
            success = False
            error_message = str(error)
        response: dict[str, object] = {
            "seq": self._next_seq(), "type": "response", "request_seq": request_seq,
            "command": command, "success": success,
        }
        if success:
            response["body"] = body
        else:
            response["message"] = error_message or "DAP 请求失败"
            response["body"] = {"error": {"id": 1, "format": error_message or "DAP 请求失败"}}
        return response

    async def _dispatch(
        self, command: str, args: dict[str, object],
    ) -> dict[str, object]:
        python = self._runtime.debugger_binding is not None and self._runtime.debugger_binding.type == "debugpy"
        if command == "initialize":
            return {
                "supportsConfigurationDoneRequest": True,
                "supportsConditionalBreakpoints": not python,
                "supportsHitConditionalBreakpoints": not python,
                "supportsLogPoints": not python,
                "supportsEvaluateForHovers": True,
                "supportsTerminateRequest": True,
                "supportTerminateDebuggee": True,
            }
        if command == "attach":
            if self._attached:
                raise ValueError("DAP 已附加到原调试运行")
            if not self._runtime.configuration_done:
                raise ValueError("当前调试运行尚未就绪，不能附加")
            self._attached = True
            return {}
        if command == "configurationDone":
            if self._configured:
                return {}
            if not self._attached:
                raise ValueError("DAP 必须先附加")
            # 同一事件循环内先放入当前快照，再登记实时订阅；快照不广播。
            if self._runtime.status == "paused":
                self._delivery.offer(
                    {"event": "stopped", "body": dap_stopped_body(self._runtime)}, 256,
                )
            elif self._runtime.target_exited:
                if self._runtime.target_exit_code is not None:
                    self._delivery.offer(
                        {"event": "exited", "body": {"exitCode": self._runtime.target_exit_code}}, 128,
                    )
                self._delivery.offer({"event": "terminated", "body": {}}, 128)
            self._runtime.dap_subscribers.add(self._delivery)
            self._configured = True
            return {"backyardBreakpoints": [dap_breakpoint_state(point) for point in self._runtime.breakpoints.values()]}
        if not self._attached:
            if command == "disconnect" and args.get("terminateDebuggee") is not True:
                return {}
            raise ValueError("DAP 必须先附加")
        if command == "source":
            raise ValueError("当前调试器不提供 sourceReference；请通过源码资源 URI 读取文件")
        if command == "threads":
            return {"threads": [{"id": 1, "name": "Python" if python else "Node.js"}]}
        if command == "stackTrace":
            frame_ids = {binding[0]: frame_id for frame_id, binding in self._frames.items()}
            frames = []
            for frame in self._runtime.call_stack:
                frame_id = frame_ids.get(frame.call_frame_id)
                if frame_id is None:
                    frame_id = self._next_reference()
                self._frames[frame_id] = (frame.call_frame_id, self._runtime.pause_generation)
                item: dict[str, object] = {
                    "id": frame_id, "name": frame.function_name, "line": frame.line,
                    "column": frame.column,
                }
                if frame.url.startswith("backyard://"):
                    # 原生调用栈从 URI 派生源码名；函数名只属于栈帧。
                    item["source"] = {"path": frame.url, "sourceReference": 0}
                frames.append(item)
            return {"stackFrames": frames, "totalFrames": len(frames)}
        if command == "scopes":
            frame_id = self._int(args, "frameId")
            frame_binding = self._frames.get(frame_id)
            if frame_binding is None or frame_binding[1] != self._runtime.pause_generation:
                raise ValueError("DAP frameId 已失效")
            call_frame_id = frame_binding[0]
            frame = next((item for item in self._runtime.call_stack if item.call_frame_id == call_frame_id), None)
            if frame is None:
                raise ValueError("DAP frameId 已不属于当前暂停")
            scopes = []
            scope_ids = {binding[0]: scope_id for scope_id, binding in self._scopes.items()
                         if binding[1] == frame_id}
            for name in frame.scope_names:
                scope_id = scope_ids.get(name)
                if scope_id is None:
                    scope_id = self._next_reference()
                self._scopes[scope_id] = (name, frame_id, self._runtime.pause_generation)
                scopes.append({"name": name.title(),
                               "presentationHint": "global" if name == "global" else "local",
                               "variablesReference": scope_id, "expensive": name == "global"})
            return {"scopes": scopes}
        if command == "variables":
            reference = self._int(args, "variablesReference")
            scope = self._scopes.get(reference)
            if (scope is None or scope[1] not in self._frames
                    or scope[2] != self._runtime.pause_generation):
                raise ValueError("DAP variablesReference 已失效")
            frame_binding = self._frames.get(scope[1])
            if frame_binding is None or frame_binding[1] != self._runtime.pause_generation:
                raise ValueError("DAP variablesReference 不属于当前调用帧")
            variables = await self._service._inspector.variables_for_frame(
                self._runtime, frame_binding[0], scope[0],
            )
            return {"variables": [
                {"name": item.name, "value": item.value, "type": item.type or "", "variablesReference": 0}
                for item in variables
            ]}
        if command == "setBreakpoints":
            return self._project_breakpoints(args)
        if command == "setExceptionBreakpoints":
            filters = args.get("filters", [])
            if not isinstance(filters, list):
                raise TypeError("DAP exception filters 必须是数组")
            if filters:
                raise ValueError("当前 Node Debug 插件不支持异常断点过滤器")
            return {}
        if command in {"continue", "next", "stepIn", "stepOut", "pause"}:
            if not self._configured:
                raise ValueError("DAP 附加尚未完成")
            action_by_command: dict[str, Literal[
                "continue", "pause", "step_over", "step_into", "step_out",
            ]] = {
                "continue": "continue", "next": "step_over", "stepIn": "step_into",
                "stepOut": "step_out", "pause": "pause",
            }
            generation = self._int(args, "backyardPauseGeneration") if command != "pause" else None
            if self._owner[0] is None:
                await self._service._reconcile_run_sources(self._owner, self._runtime)
                await self._service._control_run(
                    self._runtime, action_by_command[command], expected_pause_generation=generation,
                )
            else:
                await self._service._apply_action_admitted(self._owner, command=NodeDebugControlActionRequest(
                    session_id=self._owner[0], thread_id=self._owner[1], action=action_by_command[command],
                ), _expected_runtime=self._runtime, _expected_pause_generation=generation)
            if command in {"continue", "next", "stepIn", "stepOut"}:
                self._frames.clear()
                self._scopes.clear()
            return {"allThreadsContinued": True} if command != "pause" else {}
        if command == "evaluate":
            if not self._configured:
                raise ValueError("DAP 附加尚未完成")
            frame_id = args.get("frameId")
            if frame_id is not None and type(frame_id) is not int:
                raise ValueError("DAP evaluate frameId 必须是整数")
            frame_binding = self._frames.get(frame_id) if type(frame_id) is int else None
            if frame_id is not None and (frame_binding is None
                    or frame_binding[1] != self._runtime.pause_generation):
                raise ValueError("DAP evaluate frameId 已失效")
            call_frame_id = frame_binding[0] if frame_binding is not None else None
            expression = args.get("expression")
            if not isinstance(expression, str) or not expression:
                raise ValueError("DAP evaluate 缺少 expression")
            evaluation = NodeDebugEvaluateParams(expression=expression, call_frame_id=call_frame_id)
            generation = self._int(args, "backyardPauseGeneration")
            if self._owner[0] is None:
                await self._service._reconcile_run_sources(self._owner, self._runtime)
                await self._service._control_run(
                    self._runtime, "evaluate", evaluation=evaluation, expected_pause_generation=generation,
                )
                result = self._runtime.last_evaluation
            else:
                state = await self._service._apply_action_admitted(self._owner, command=NodeDebugEvaluateActionRequest(
                    action="evaluate", session_id=self._owner[0], thread_id=self._owner[1], params=evaluation,
                ), _expected_runtime=self._runtime, _expected_pause_generation=generation)
                result = state.last_evaluation
            if result is None:
                raise RuntimeError("Node Debug owner 没有返回 evaluate 结果")
            if result.error:
                raise RuntimeError(result.error)
            return {"result": result.value or "undefined", "variablesReference": 0,
                    "type": result.type or ""}
        if command in {"disconnect", "terminate"}:
            if command == "terminate" or args.get("terminateDebuggee") is True:
                # 已准入的停止必须由 run owner 结算。关闭 UI 或原生 disconnect 超时
                # 不能取消原停止，也不能提前释放 owner 锁或重新发起操作。
                stopping = asyncio.create_task(self._stop_admitted())
                try:
                    await asyncio.shield(stopping)
                except asyncio.CancelledError:
                    async def settle() -> None:
                        await stopping

                    await run_cleanup_shielded(settle)
                    raise
            return {}
        raise ValueError(f"当前 Node Debug DAP 不支持请求: {command}")

    async def _stop_admitted(self) -> None:
        if self._owner[0] is None:
            await self._service._control_run(self._runtime, "stop")
            state = self._runtime
        else:
            state = await self._service._apply_action_admitted(self._owner, command=NodeDebugControlActionRequest(
                session_id=self._owner[0], thread_id=self._owner[1], action="stop",
            ), _expected_runtime=self._runtime)
        if state.status != "exited":
            raise RuntimeError(state.error_message or "尚未核实调试目标退出，不能报告终止成功")

    def _project_breakpoints(self, args: dict[str, object]) -> dict[str, object]:
        path, requested = self._source_breakpoints(args)
        if not requested:
            return {"breakpoints": []}
        by_line = {item.line: item for item in self._runtime.breakpoints.values() if item.path == path}
        result = []
        for request in requested:
            saved = by_line.get(request.line)
            result.append({
                "verified": saved is not None and saved.verified,
                "line": (saved.actual_line or saved.line) if saved is not None else request.line,
            })
        return {"breakpoints": result}

    def _source_breakpoints(self, args: dict[str, object]) -> tuple[str, list[NodeDebugSetBreakpointParams]]:
        source = args.get("source")
        raw_path = source.get("path") if isinstance(source, dict) else None
        if not isinstance(raw_path, str) or not raw_path.startswith("backyard://"):
            raise ValueError("DAP source.path 必须是目标 files 资源 URI")
        target, _ = self._service._file_paths.resolve(raw_path, allow_external=False)
        try:
            path = target.relative_to(self._runtime.workspace_root).as_posix()
        except ValueError as error:
            raise ValueError("DAP 断点当前只支持目标 Workspace 内的源码") from error
        raw_breakpoints = args.get("breakpoints", [])
        if not isinstance(raw_breakpoints, list):
            raise TypeError("DAP breakpoints 必须是数组")
        requested: list[NodeDebugSetBreakpointParams] = []
        for raw in raw_breakpoints:
            if not isinstance(raw, dict) or type(raw.get("line")) is not int:
                raise ValueError("DAP breakpoint 缺少整数 line")
            column = raw.get("column", 1)
            condition = raw.get("condition")
            hit_condition = raw.get("hitCondition")
            log_message = raw.get("logMessage")
            if type(column) is not int:
                raise TypeError("DAP breakpoint column 必须是整数")
            if condition is not None and not isinstance(condition, str):
                raise TypeError("DAP breakpoint condition 必须是字符串")
            if hit_condition is not None:
                if not isinstance(hit_condition, str) or not hit_condition.isdecimal():
                    raise ValueError("当前 Node Debug 仅支持正整数 hitCondition")
                hit_condition = int(hit_condition)
            if log_message is not None and not isinstance(log_message, str):
                raise TypeError("DAP breakpoint logMessage 必须是字符串")
            requested.append(NodeDebugSetBreakpointParams(
                path=path, line=raw["line"], column=column, condition=condition,
                hit_condition=hit_condition, log_message=log_message,
            ))

        return path, requested

    def _next_seq(self) -> int:
        value = self._sequence
        self._sequence += 1
        return value

    def event(self, name: str, body: dict[str, object]) -> dict[str, object]:
        return {"seq": self._next_seq(), "type": "event", "event": name, "body": body}

    def _next_reference(self) -> int:
        value = self._reference
        self._reference += 1
        return value

    @staticmethod
    def _int(value: dict[str, object], name: str) -> int:
        result = value.get(name)
        if type(result) is not int:
            raise ValueError(f"DAP {name} 必须是整数")
        return result
