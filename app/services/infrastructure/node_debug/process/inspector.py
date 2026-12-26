from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlparse
from urllib.request import url2pathname

from app.core.failures import failure_detail, report_failure
from app.schemas.internal_v2.node_debug import (
    NodeDebugAction,
    NodeDebugStackFrameDTO,
    NodeDebugVariableDTO,
)
from app.services.infrastructure.node_debug.runtime_state import (
    NodeDebugActionAppender,
    NodeDebugRuntime,
    NodeDebugStopSnapshotClearer,
    dap_breakpoint_state,
    dap_stopped_body,
    publish_dap_event,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths


class NodeDebugCommandError(RuntimeError):
    """公开命令失败事实，失效上下文分类供同一 Inspector 消费。"""

    def __init__(
        self, message: str, *,
        reason: Literal["context_missing", "object_missing", "command_rejected"],
    ) -> None:
        super().__init__(message)
        self.reason = reason


class NodeDebugInspector:
    """集中管理 Node Inspector 命令、事件和暂停变量读取。"""

    def __init__(
        self,
        *,
        workspace_root: Path,
        file_paths: WorkspaceFilePaths,
        append_action: NodeDebugActionAppender,
        clear_stop_snapshot: NodeDebugStopSnapshotClearer,
    ) -> None:
        self._workspace_root = workspace_root
        self._file_paths = file_paths
        self._append_action = append_action
        self._clear_stop_snapshot = clear_stop_snapshot

    async def connect(self, runtime: NodeDebugRuntime) -> None:
        if runtime.plugin_runtime is None:
            raise RuntimeError("Node Debug 插件运行通道尚未建立")
        runtime.inspector.socket = runtime.plugin_runtime
        runtime.inspector.receiver_task = asyncio.create_task(
            self.receive_messages(runtime)
        )

    async def debugger_command(
        self,
        runtime: NodeDebugRuntime,
        action: NodeDebugAction,
        *,
        actor: Literal["human", "ai", "system"],
        tool_name: str | None,
        tool_call_id: str | None,
    ) -> None:
        if runtime.inspector.socket is None or runtime.status not in {"running", "paused"}:
            raise RuntimeError("Node 调试进程当前不可控制")
        method_by_action = {
            "continue": "Debugger.resume",
            "pause": "Debugger.pause",
            "step_over": "Debugger.stepOver",
            "step_into": "Debugger.stepInto",
            "step_out": "Debugger.stepOut",
        }
        method = method_by_action.get(action)
        if method is None:
            raise ValueError(f"不支持的 Node 调试动作: {action}")
        if action in {"continue", "step_over", "step_into", "step_out"}:
            async with runtime.state_lock:
                runtime.pause_generation += 1
                runtime.status = "running"
                self.clear_paused_snapshot(runtime)
        await self.command(runtime, method)
        await self.wait_for_execution_state(runtime)
        await self.wait_for_frame_variables(runtime)
        message = {
            "continue": "已继续执行",
            "pause": "已请求暂停",
            "step_over": "已执行一步单步跳过",
            "step_into": "已执行一步单步进入",
            "step_out": "已执行一步单步跳出",
        }[action]
        async with runtime.state_lock:
            self._append_action(
                runtime,
                action,
                message,
                actor=actor,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
            )

    async def command(
        self,
        runtime: NodeDebugRuntime,
        method: str,
        params: dict[str, object] | None = None,
    ) -> dict[str, object]:
        transport = runtime.inspector.socket
        if transport is None:
            raise RuntimeError("Node Inspector WebSocket 尚未连接")
        async with runtime.inspector.command_lock:
            command_id = runtime.inspector.next_command_id
            runtime.inspector.next_command_id += 1
            future: asyncio.Future[dict[str, object]] = (
                asyncio.get_running_loop().create_future()
            )
            runtime.inspector.pending_commands[command_id] = future
            try:
                await transport.send(
                    json.dumps(
                        {"id": command_id, "method": method, "params": params or {}},
                        ensure_ascii=False,
                    )
                )
                try:
                    response = await asyncio.wait_for(
                        future,
                        timeout=runtime.command_timeout_seconds,
                    )
                except TimeoutError as error:
                    # asyncio 超时异常是空消息的 OSError，直接外泄只会让上层拿到无语义
                    # 的 500。必须换成带方法名与超时值的可诊断错误。
                    raise RuntimeError(
                        f"Node Inspector 命令 {method} 超时（{runtime.command_timeout_seconds:g} 秒）"
                        f"；会话 {runtime.session_id}/{runtime.thread_id} 期间未收到响应"
                    ) from error
            finally:
                runtime.inspector.pending_commands.pop(command_id, None)
        error = response.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "Node Inspector 命令失败")
            # 先分类远端的失效语义，再发布公开事实；不让消费者解析诊断正文。
            reason: Literal["context_missing", "object_missing", "command_rejected"] = (
                "context_missing" if "Cannot find context with specified id" in message
                else "object_missing" if "Could not find object with given id" in message
                else "command_rejected"
            )
            original = RuntimeError(message)
            detail = failure_detail(
                original, stage="node-debug-command",
                label=(
                    f"Node Inspector 命令失败: session_id={runtime.session_id}, "
                    f"thread_id={runtime.thread_id}, method={method}"
                ),
            )
            if type(code := error.get("code")) is int:
                detail += f", code={code}"
            raise NodeDebugCommandError(detail, reason=reason) from original
        result = response.get("result", {})
        if not isinstance(result, dict):
            result_error = TypeError(f"Node Inspector 响应 result 不是对象: {result!r}")
            raise TypeError(failure_detail(
                result_error, stage="node-debug-result",
                label=(
                    f"Node Inspector 响应无效: session_id={runtime.session_id}, "
                    f"thread_id={runtime.thread_id}, method={method}"
                ),
            )) from result_error
        return cast(dict[str, object], result)

    async def receive_messages(self, runtime: NodeDebugRuntime) -> None:
        transport = runtime.inspector.socket
        if transport is None:
            return
        receive_error: RuntimeError | None = None
        try:
            async for payload in transport.messages():
                command_id = payload.get("id")
                if isinstance(command_id, int):
                    future = runtime.inspector.pending_commands.get(command_id)
                    if future is not None and not future.done():
                        future.set_result(cast(dict[str, object], payload))
                    continue
                method = payload.get("method")
                params = payload.get("params")
                if isinstance(method, str) and isinstance(params, dict):
                    await self._handle_event(runtime, method, params)
        except Exception as error:  # noqa: BLE001 - 接收故障必须结算状态及所有等待命令
            # 传输异常与无效帧可能含原生位置；公开状态只记录目标和结构化原因。
            message = (
                "读取 Node Inspector 事件失败: "
                f"session_id={runtime.session_id}, thread_id={runtime.thread_id}, "
                f"error_type={type(error).__name__}"
            )
            if isinstance(error, OSError):
                message += f", errno={error.errno}, winerror={getattr(error, 'winerror', None)}"
            elif isinstance(error, json.JSONDecodeError):
                message += f", line={error.lineno}, column={error.colno}, position={error.pos}"
            message = report_failure(error, detail=message)
            receive_error = RuntimeError(message)
            receive_error.__cause__ = error
            receive_error.__suppress_context__ = True
            if not runtime.closing:
                async with runtime.state_lock:
                    runtime.status = "failed"
                    runtime.error_message = (
                        runtime.logpoint_error_message
                        or message
                    )
                    self._clear_stop_snapshot(runtime)
                    runtime.inspector.execution_changed.set()
        finally:
            error = receive_error or RuntimeError("Node Inspector WebSocket 已关闭")
            for future in tuple(runtime.inspector.pending_commands.values()):
                if not future.done():
                    future.set_exception(error)

    async def _handle_event(
        self,
        runtime: NodeDebugRuntime,
        method: str,
        params: dict[str, object],
    ) -> None:
        if method == "Debugger.scriptParsed":
            script_id = params.get("scriptId")
            url = params.get("url")
            if isinstance(script_id, str) and isinstance(url, str) and url:
                runtime.inspector.script_urls[script_id] = url
        elif method == "Debugger.paused":
            call_frames = params.get("callFrames")
            frames = await asyncio.to_thread(self._parse_call_frames, runtime, call_frames)
            hit_breakpoints = params.get("hitBreakpoints")
            async with runtime.state_lock:
                runtime.pause_generation += 1
                runtime.status = "paused"
                runtime.inspector.execution_changed.set()
                runtime.paused_reason = self._string_or_none(params.get("reason"))
                runtime.paused_breakpoint_ids = (
                    {
                        breakpoint_id
                        for breakpoint_id in hit_breakpoints
                        if isinstance(breakpoint_id, str)
                    }
                    if isinstance(hit_breakpoints, list)
                    else set()
                )
                runtime.error_message = runtime.logpoint_error_message
                runtime.inspector.scope_object_ids = self._scope_object_ids(call_frames)
                runtime.call_stack = frames
                if frames:
                    frame = frames[0]
                    runtime.last_stopped_frame = frame.model_copy(deep=True)
                    for breakpoint_id, breakpoint in runtime.breakpoints.items():
                        if (runtime.inspector_breakpoint_ids.get(breakpoint_id) in runtime.paused_breakpoint_ids
                                and breakpoint.enabled and breakpoint.relocation_status == "current"
                                and not breakpoint.verified):
                            bound = breakpoint.model_copy(update={"verified": True, "actual_line": frame.line})
                            runtime.breakpoints[breakpoint_id] = bound
                            if runtime.configuration_done:
                                publish_dap_event(runtime, "breakpoint", {"reason": "changed", **dap_breakpoint_state(bound)})
            if frames:
                runtime.inspector.variable_hydration_task = asyncio.create_task(
                    self._hydrate_frame_variables_safe(runtime, frames[0]),
                )
            if runtime.configuration_done and runtime.status == "paused":
                publish_dap_event(runtime, "stopped", dap_stopped_body(runtime))
        elif method == "Debugger.resumed":
            async with runtime.state_lock:
                runtime.pause_generation += 1
                runtime.status = (
                    "exited" if runtime.plugin_runtime is not None
                    and runtime.plugin_runtime.exit_code is not None else "running"
                )
                runtime.error_message = runtime.logpoint_error_message
                self.clear_paused_snapshot(runtime)
            publish_dap_event(runtime, "continued", {
                "threadId": 1, "allThreadsContinued": True,
            })
        elif method == "Runtime.consoleAPICalled":
            args = params.get("args")
            text = " ".join(
                value for item in args if (value := self.remote_value(item)) is not None
            ) if isinstance(args, list) else ""
            if text:
                publish_dap_event(runtime, "output", {"category": "console", "output": text + "\n"})

    async def _hydrate_frame_variables_safe(
        self,
        runtime: NodeDebugRuntime,
        frame: NodeDebugStackFrameDTO,
    ) -> None:
        try:
            await self._hydrate_frame_variables(runtime, frame)
        except Exception as error:  # noqa: BLE001 - 变量读取故障必须暴露在调试状态
            if isinstance(error, NodeDebugCommandError) and error.reason == "context_missing":
                return
            message = failure_detail(
                error,
                stage="node-debug-variables",
                label=(
                    f"读取局部变量失败: session_id={runtime.session_id}, "
                    f"thread_id={runtime.thread_id}"
                ),
                include_reason=False,
            )
            async with runtime.state_lock:
                if (
                    runtime.status == "paused"
                    and runtime.call_stack
                    and runtime.call_stack[0].call_frame_id == frame.call_frame_id
                ):
                    runtime.error_message = message

    async def _hydrate_frame_variables(
        self,
        runtime: NodeDebugRuntime,
        frame: NodeDebugStackFrameDTO,
    ) -> None:
        object_ids = runtime.inspector.scope_object_ids.get(frame.call_frame_id, {})
        variables: list[NodeDebugVariableDTO] = []
        variables_by_scope: dict[str, list[NodeDebugVariableDTO]] = {}
        expired_object_count = 0
        for scope, scope_object_ids in object_ids.items():
            for object_id in scope_object_ids[:3]:
                try:
                    result = await self.command(
                        runtime,
                        "Runtime.getProperties",
                        {
                            "objectId": object_id,
                            "ownProperties": True,
                            "accessorPropertiesOnly": False,
                        },
                    )
                except NodeDebugCommandError as error:
                    if error.reason != "object_missing":
                        raise
                    expired_object_count += 1
                    continue
                properties = result.get("result")
                if not isinstance(properties, list):
                    continue
                for property_value in properties:
                    if not isinstance(property_value, dict):
                        continue
                    name = property_value.get("name")
                    if not isinstance(name, str):
                        continue
                    remote_value = property_value.get("value")
                    variable = NodeDebugVariableDTO(
                            name=name,
                            value=self.remote_value(remote_value) or "undefined",
                            type=self.remote_type(remote_value),
                            object_id=self.remote_object_id(remote_value),
                            scope="global" if scope == "global" else "local",
                        )
                    variables.append(variable)
                    variables_by_scope.setdefault(scope, []).append(variable)
        async with runtime.state_lock:
            if runtime.status != "paused" or not runtime.call_stack:
                return
            frame_index = next((index for index, item in enumerate(runtime.call_stack)
                                if item.call_frame_id == frame.call_frame_id), None)
            if frame_index is None:
                return
            runtime.call_stack[frame_index] = frame.model_copy(update={"variables": variables})
            runtime.inspector.variables_by_scope[frame.call_frame_id] = variables_by_scope
            if variables:
                runtime.error_message = runtime.logpoint_error_message
                if expired_object_count:
                    self._append_action(
                        runtime,
                        "variable_scope_skipped",
                        f"已跳过 {expired_object_count} 个失效的 Inspector 变量对象；其余变量已返回",
                        actor="system",
                        result="error",
                    )
            elif expired_object_count:
                runtime.error_message = (
                    "读取局部变量失败：暂停期间 Inspector 变量对象已经失效"
                )

    async def wait_for_execution_state(self, runtime: NodeDebugRuntime) -> None:
        # debugpy 的配置回执先于 stopOnEntry。握手必须消费该暂停，不能将它交给用户。
        initial = (runtime.status == "starting" and runtime.debugger_binding is not None
                   and runtime.debugger_binding.type == "debugpy")
        timeout = runtime.command_timeout_seconds if initial else 2
        try:
            async with asyncio.timeout(timeout):
                while runtime.status in {"running", "starting"}:
                    runtime.inspector.execution_changed.clear()
                    await runtime.inspector.execution_changed.wait()
        except TimeoutError as error:
            if initial:
                raise RuntimeError(f"等待 Python debugpy 入口暂停超时（{timeout:g} 秒）") from error
            # 继续执行的脚本可以长时间运行，保留当前真实状态。


    async def variables_for_frame(
        self, runtime: NodeDebugRuntime, call_frame_id: str, scope: str,
    ) -> list[NodeDebugVariableDTO]:
        async with runtime.state_lock:
            if runtime.status != "paused":
                raise RuntimeError("DAP 变量引用已失效：线程当前未暂停")
            frame = next((item for item in runtime.call_stack
                          if item.call_frame_id == call_frame_id), None)
            if frame is None:
                raise RuntimeError("DAP 变量引用已失效：调用帧不属于当前暂停")
            values = runtime.inspector.variables_by_scope.get(call_frame_id)
        if values is None:
            await self._hydrate_frame_variables(runtime, frame)
            values = runtime.inspector.variables_by_scope.get(call_frame_id, {})
        return [item.model_copy(deep=True) for item in values.get(scope, [])]

    async def wait_for_frame_variables(self, runtime: NodeDebugRuntime) -> None:
        for _ in range(100):
            task = runtime.inspector.variable_hydration_task
            if task is not None:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(task),
                        timeout=runtime.command_timeout_seconds,
                    )
                except TimeoutError as error:
                    # 同上：变量读取超时不得外泄无语义的空 OSError。
                    raise RuntimeError(
                        f"Node Inspector 读取局部变量超时（{runtime.command_timeout_seconds:g} 秒）"
                    ) from error
                return
            async with runtime.state_lock:
                if runtime.status != "paused":
                    return
            await asyncio.sleep(0.01)

    def clear_paused_snapshot(self, runtime: NodeDebugRuntime) -> None:
        runtime.paused_reason = None
        runtime.paused_breakpoint_ids.clear()
        runtime.call_stack.clear()
        runtime.inspector.scope_object_ids.clear()
        runtime.inspector.variables_by_scope.clear()
        # 求值结果跟随当前暂停上下文，继续执行后不再属于当前快照。
        runtime.last_evaluation = None

    def _parse_call_frames(
        self,
        runtime: NodeDebugRuntime,
        value: object,
    ) -> list[NodeDebugStackFrameDTO]:
        if not isinstance(value, list):
            return []
        frames: list[NodeDebugStackFrameDTO] = []
        for raw_frame in value:
            if not isinstance(raw_frame, dict):
                continue
            location = raw_frame.get("location")
            if not isinstance(location, dict):
                continue
            raw_url = raw_frame.get("url")
            url = raw_url if isinstance(raw_url, str) else ""
            line = location.get("lineNumber")
            column = location.get("columnNumber")
            call_frame_id = raw_frame.get("callFrameId")
            if not isinstance(call_frame_id, str) or not isinstance(line, int):
                continue
            if not url:
                script_id = location.get("scriptId")
                if isinstance(script_id, str):
                    url = runtime.inspector.script_urls.get(script_id, "")
            source_path = self._source_path(url)
            frames.append(
                NodeDebugStackFrameDTO(
                    call_frame_id=call_frame_id,
                    function_name=str(raw_frame.get("functionName") or "<anonymous>"),
                    url=self._file_paths.reference(source_path) if source_path is not None else url,
                    path=(
                        source_path.relative_to(self._workspace_root).as_posix()
                        if source_path is not None and source_path.is_relative_to(self._workspace_root)
                        else None
                    ),
                    line=line + 1,
                    column=(column if isinstance(column, int) else 0) + 1,
                    scope_names=self._scope_names(raw_frame.get("scopeChain")),
                )
            )
        return frames

    @staticmethod
    def _scope_object_ids(value: object) -> dict[str, dict[str, list[str]]]:
        if not isinstance(value, list):
            return {}
        result: dict[str, dict[str, list[str]]] = {}
        for raw_frame in value:
            if not isinstance(raw_frame, dict):
                continue
            call_frame_id = raw_frame.get("callFrameId")
            scope_chain = raw_frame.get("scopeChain")
            if not isinstance(call_frame_id, str) or not isinstance(scope_chain, list):
                continue
            object_ids: dict[str, list[str]] = {}
            for scope in scope_chain:
                if not isinstance(scope, dict):
                    continue
                scope_object = scope.get("object")
                if not isinstance(scope_object, dict):
                    continue
                object_id = scope_object.get("objectId")
                if isinstance(object_id, str):
                    scope_type = scope.get("type")
                    if isinstance(scope_type, str):
                        object_ids.setdefault(scope_type, []).append(object_id)
            result[call_frame_id] = object_ids
        return result

    @staticmethod
    def _scope_names(value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        known = {"local", "closure", "block", "script", "module", "global"}
        return [scope["type"] for scope in value
                if isinstance(scope, dict) and isinstance(scope.get("type"), str)
                and scope["type"] in known]

    @staticmethod
    def _string_or_none(value: object) -> str | None:
        return value if isinstance(value, str) else None

    @staticmethod
    def _source_path(url: str) -> Path | None:
        # sourceURL 也可直接携带目标机原生路径；原生百分号不是 URL 编码。
        native_path = Path(url)
        if native_path.is_absolute():
            return native_path.resolve()
        parsed = urlparse(url)
        if parsed.scheme != "file":
            return None
        # CDP 的 file URL 在调试目标机解释；盘符、UNC 与百分号解码交给原生标准库。
        authority = parsed.netloc
        if authority not in {"", "localhost"} and os.name != "nt":
            raise ValueError("Node Inspector file URL 的主机不属于当前调试目标")
        prefix = "//" + authority if authority not in {"", "localhost"} else ""
        native = url2pathname(prefix + parsed.path)
        path = Path(native)
        if not path.is_absolute():
            raise ValueError("Node Inspector 源码 file URL 必须指向目标机绝对路径")
        return path.resolve()

    @staticmethod
    def remote_value(value: object) -> str | None:
        if not isinstance(value, dict):
            return None
        if "value" in value:
            return json.dumps(value["value"], ensure_ascii=False)
        for key in ("unserializableValue", "description"):
            candidate = value.get(key)
            if isinstance(candidate, str):
                return candidate
        return None

    @staticmethod
    def remote_type(value: object) -> str | None:
        if not isinstance(value, dict):
            return None
        candidate = value.get("type")
        return candidate if isinstance(candidate, str) else None

    @staticmethod
    def remote_description(value: object) -> str | None:
        if not isinstance(value, dict):
            return None
        candidate = value.get("description")
        return candidate if isinstance(candidate, str) else None

    @staticmethod
    def remote_object_id(value: object) -> str | None:
        if not isinstance(value, dict):
            return None
        candidate = value.get("objectId")
        return candidate if isinstance(candidate, str) else None

    @classmethod
    def exception_message(cls, value: dict[str, object]) -> str:
        details = value.get("exception")
        if description := cls.remote_description(details):
            return description
        if exception_value := cls.remote_value(details):
            return exception_value
        text = value.get("text")
        return text if isinstance(text, str) and text else "表达式求值失败"
