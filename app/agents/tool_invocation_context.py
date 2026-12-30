from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from math import isfinite
from typing import TYPE_CHECKING
from uuid import UUID

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from app.agents.builtin_tool_registry import builtin_tool_ids
from app.agents.file_read_ahead import FileReadAhead
from app.agents.tool_output_middleware import executed_tool_identity
from app.agents.tool_result_text import tool_output_status
from app.core.execution_pause import current_execution_pause, execution_pause_boundary
from app.core.failures import failure_detail
from app.core.identifier import uuid7_datetime_from_hex, validate_thread_id
from app.core.model_delta_context import (
    get_current_model_delta_sink,
    model_tool_invocation_scope,
)
from app.core.phase_observer import observe_phase
from app.core.turn_execution_scope import (
    ScopeCancelledError,
    get_current_turn_execution_scope,
    reset_current_turn_execution_scope,
    set_current_turn_execution_scope,
)
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import (
    matches_tool_call_id,
    provider_tool_call_id,
    software_tool_operation_id,
)
from app.schemas.gateway.channels import ChannelMessageSendRequest
from app.schemas.internal_v2.text_mutation import (
    TextMutationReceiptDTO,
)
from app.services.infrastructure.mcp.extension_catalog import (
    ExtensionCatalogBindingRef,
)
from app.services.infrastructure.mcp.invocation import (
    mcp_cancelled_receipt,
)
from app.services.infrastructure.plugin_hooks import WorkspacePluginHooks
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    current_execution_writes,
    flush_execution_writes,
)

if TYPE_CHECKING:
    from app.services.infrastructure.config.assisted_settings_receipts import (
        SettingsOperation,
    )


@dataclass(frozen=True, slots=True)
class ProgrammaticSubcall:
    model_call_id: str
    parent_call_id: str
    sequence: int
    operation_id: str
    tool_name: str
    target: str | None

    async def record(
        self, status: str, *, settings_key: str | None = None, settings_ack: str | None = None,
    ) -> None:
        if sink := get_current_model_delta_sink():
            await sink.record_tool_subcall(
                self.model_call_id, self.parent_call_id, self.sequence, self.operation_id, self.tool_name,
                self.target, status, settings_key, settings_ack,
            )


# 仅宿主在进入子调用时设置。Provider 配对、冻结目录和图回调仍然归属父调用。
_SUBCALL = contextvars.ContextVar[ProgrammaticSubcall | None]("programmatic_subcall", default=None)


def programmatic_parent_call_id() -> str | None:
    child = _SUBCALL.get()
    return child.parent_call_id if child else None


async def bind_settings_operation(operation: SettingsOperation) -> None:
    if child := _SUBCALL.get():
        await child.record("submitting", settings_key=operation.model_dump_json(exclude_none=True))


def tool_requires_commit(tool: BaseTool | None) -> bool:
    # 只信任本机实际注册的只读实现，未知目标和 MCP 都先提交原调用与依赖。
    return tool is None or (tool.metadata or {}).get("backyard_read_only") is not True


@asynccontextmanager
async def tool_execution_boundary(tool: BaseTool | None) -> AsyncIterator[None]:
    if tool_requires_commit(tool):
        await flush_execution_writes()
    async with execution_pause_boundary():
        if queue := current_execution_writes():
            queue.check()
        if scope := get_current_turn_execution_scope():
            scope.raise_if_cancelled()
        yield


@dataclass(frozen=True, slots=True)
class ThreadRuntimeBinding:
    """Agent 运行时绑定的精确 SessionThread 归属。

    归属只能由 Agent 后端在装配时提供，模型参数和工具 schema 都不携带它。
    调试等按 SessionThread 隔离的扩展工具通过该绑定把 canonical owner 传给服务层，
    不再接受逻辑 main 或 Session ID 作为 thread_id。
    """

    session_id: str
    thread_id: str

    def __post_init__(self) -> None:
        if not self.session_id.strip():
            raise ValueError("ThreadRuntimeBinding.session_id 不能为空")
        validate_thread_id(self.thread_id)


@dataclass(frozen=True, slots=True)
class _ToolInvocationBinding:
    """ToolNode 的 Provider 原始调用 ID；ModelCall 归属独立保存在 projection_identity。"""

    tool_call_id: str
    projection_identity: ItemProjectionIdentity | None


class ToolInvocationContext:
    """由 Agent 后端注入的单次工具调用上下文，不属于模型参数。"""

    def __init__(
        self,
        *,
        tool_timeout_seconds: float | None = None,
        thread_binding: ThreadRuntimeBinding | None = None,
    ) -> None:
        self._invocation: contextvars.ContextVar[_ToolInvocationBinding | None] = (
            contextvars.ContextVar("agent_tool_invocation", default=None)
        )
        self._extension_catalog_binding: contextvars.ContextVar[
            ExtensionCatalogBindingRef | None
        ] = contextvars.ContextVar("extension_catalog_binding", default=None)
        self._programmatic_dispatch: contextvars.ContextVar[
            Callable[[list[tuple[str, dict[str, object]]]], Awaitable[list[dict[str, object]]]] | None
        ] = contextvars.ContextVar("programmatic_dispatch", default=None)
        self.confirmation_required_tool_names: frozenset[str] = frozenset()
        self.programmatic_read_slots = asyncio.Semaphore(10)
        self._dispatch_condition = asyncio.Condition()
        self._dispatch_readers = 0
        self._dispatch_writer = False
        self._dispatch_waiting_writers = 0
        if tool_timeout_seconds is not None and (
            not isfinite(tool_timeout_seconds) or tool_timeout_seconds <= 0
        ):
            raise ValueError("tool_timeout_seconds 必须是有限正数")
        self.tool_timeout_seconds = tool_timeout_seconds
        #: 受信线程归属；为 None 时调用方（如直接构造 factory 的后端测试）
        #: 必须自行给出显式归属，不允许业务工具再退回裸 session_id。
        self.thread_binding = thread_binding

    def observe_wait(self, timeout_seconds: float) -> AbstractContextManager[None]:
        """登记本次调用的有限等待，离开作用域时归还给 Job 空闲计时。"""
        pause = current_execution_pause()
        return nullcontext() if pause is None else pause.bounded_operation(timeout_seconds)

    def set_tool_call_id(
        self,
        tool_call_id: str,
        *,
        projection_identity: ItemProjectionIdentity | None = None,
    ) -> contextvars.Token[_ToolInvocationBinding | None]:
        if not tool_call_id:
            raise ValueError("tool_call_id 不能为空")
        return self._invocation.set(
            _ToolInvocationBinding(tool_call_id, projection_identity)
        )

    def reset_tool_call_id(
        self,
        token: contextvars.Token[_ToolInvocationBinding | None],
    ) -> None:
        self._invocation.reset(token)

    def require_tool_call_id(self) -> str:
        """返回 Provider 原始调用 ID，不拼接 canonical carrier 的 ModelCall scope。"""
        invocation = self._invocation.get()
        if invocation is None:
            raise RuntimeError("当前工具执行上下文缺少 tool_call_id")
        return invocation.tool_call_id

    def require_model_call_id(self) -> str:
        """返回 emitting ModelCall 的稳定身份，不从工具调用 ID 反推。"""
        invocation = self._invocation.get()
        identity = invocation.projection_identity if invocation is not None else None
        if identity is None or identity.model_call_id is None:
            raise RuntimeError(
                "当前工具执行上下文缺少 emitting assistant 的 model_call_id"
            )
        return identity.model_call_id

    @property
    def programmatic_parent_call_id(self) -> str | None:
        return programmatic_parent_call_id()

    def require_catalog_call_id(self) -> str:
        return self.programmatic_parent_call_id or self.require_tool_call_id()

    def require_operation_created_at(self) -> datetime:
        """沿原 emitting model-call 的 UUIDv7 时刻恢复，重试不延长窗口。"""
        identity = UUID(self.require_model_call_id())
        if identity.version != 7:
            raise ValueError("通信 operation 必须来自受信 UUIDv7 model call")
        return uuid7_datetime_from_hex(identity.hex)

    def require_operation_id(self, operation: str) -> str:
        """软件操作身份来自已持久化的 emitting model call，不进入模型 schema。"""
        invocation = self._invocation.get()
        model_call_id = self.require_model_call_id()
        if invocation is None or self.thread_binding is None:
            raise RuntimeError("通信工具缺少精确 thread invocation binding")
        call_id = provider_tool_call_id(
            invocation.projection_identity, invocation.tool_call_id
        )
        return software_tool_operation_id(
            operation,
            self.thread_binding.session_id,
            self.thread_binding.thread_id,
            model_call_id,
            call_id,
        )

    def set_extension_catalog_binding(
        self,
        binding: ExtensionCatalogBindingRef,
    ) -> contextvars.Token[ExtensionCatalogBindingRef | None]:
        return self._extension_catalog_binding.set(binding)

    def reset_extension_catalog_binding(
        self,
        token: contextvars.Token[ExtensionCatalogBindingRef | None],
    ) -> None:
        self._extension_catalog_binding.reset(token)

    def current_extension_catalog_binding(
        self,
    ) -> ExtensionCatalogBindingRef | None:
        return self._extension_catalog_binding.get()

    def bind_programmatic_dispatch(
        self,
        dispatch: Callable[[list[tuple[str, dict[str, object]]]], Awaitable[list[dict[str, object]]]],
    ) -> contextvars.Token[Callable[[list[tuple[str, dict[str, object]]]], Awaitable[list[dict[str, object]]]] | None]:
        return self._programmatic_dispatch.set(dispatch)

    def reset_programmatic_dispatch(
        self,
        token: contextvars.Token[Callable[[list[tuple[str, dict[str, object]]]], Awaitable[list[dict[str, object]]]] | None],
    ) -> None:
        self._programmatic_dispatch.reset(token)

    async def dispatch_programmatic_calls(
        self, calls: Sequence[tuple[str, dict[str, object]]],
    ) -> list[dict[str, object]]:
        """经当前 AgentToolNode 的中间件继续执行子调用。"""
        dispatch = self._programmatic_dispatch.get()
        if dispatch is None:
            raise RuntimeError("run_code 子调用缺少当前执行的公共派发入口")
        return await dispatch(list(calls))

    def current_projection_identity(self) -> ItemProjectionIdentity | None:
        invocation = self._invocation.get()
        return invocation.projection_identity if invocation is not None else None

    @asynccontextmanager
    async def dispatch_boundary(self, *, read_only: bool) -> AsyncIterator[None]:
        """让只读调用并发运行，并在写入与读取之间建立同一执行门。"""
        condition = self._dispatch_condition
        if read_only:
            async with condition:
                while self._dispatch_writer or self._dispatch_waiting_writers:
                    await condition.wait()
                self._dispatch_readers += 1
            try:
                yield
            finally:
                async with condition:
                    self._dispatch_readers -= 1
                    condition.notify_all()
            return

        async with condition:
            self._dispatch_waiting_writers += 1
            try:
                while self._dispatch_writer or self._dispatch_readers:
                    await condition.wait()
                self._dispatch_writer = True
            finally:
                self._dispatch_waiting_writers -= 1
                condition.notify_all()
        try:
            yield
        finally:
            async with condition:
                self._dispatch_writer = False
                condition.notify_all()


class ToolInvocationContextMiddleware(AgentMiddleware):
    """在统一执行层注入调用身份，业务工具通过闭包读取。"""

    def __init__(self, context: ToolInvocationContext, hooks: WorkspacePluginHooks | None = None,
                 *, read_ahead: FileReadAhead | None = None) -> None:
        self._read_ahead = read_ahead
        self._hooks = hooks
        self._context = context

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[object]],
    ) -> ToolMessage | Command[object]:
        if self._hooks is not None and self._hooks.observes_tool(executed_tool_identity(request)[0]):
            raise RuntimeError("工作区插件工具检查需要异步执行")
        token = self._bind(request)
        try:
            return handler(request)
        finally:
            self._context.reset_tool_call_id(token)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[
            [ToolCallRequest],
            Awaitable[ToolMessage | Command[object]],
        ],
    ) -> ToolMessage | Command[object]:
        child = programmatic_parent_call_id() is not None
        token = self._bind(request)
        parent_scope = get_current_turn_execution_scope()
        tool_scope = (
            parent_scope.child(
                f"tool-{request.tool_call.get('id')}",
                timeout_seconds=self._context.tool_timeout_seconds,
            )
            if parent_scope is not None
            else None
        )
        scope_token = (
            set_current_turn_execution_scope(tool_scope)
            if tool_scope is not None
            else None
        )
        next_programmatic_sequence = 0

        async def invoke_tool() -> ToolMessage | Command[object]:
            if parent_scope is not None:
                parent_scope.cancellation_signal.raise_if_cancelled()
            thread = self._context.thread_binding
            if self._hooks is None or thread is None:
                return await execute()
            name, call_id = executed_tool_identity(request)
            if not self._hooks.observes_tool(name):
                return await execute()
            sink = get_current_model_delta_sink()
            operation = self._context.require_operation_id("plugin_hook") if sink is not None else call_id
            status = "failed"
            try:
                denial = await self._hooks.check_tool(thread.session_id, thread.thread_id, operation, name)
                if denial is not None:
                    status = "denied"
                    message = ToolMessage(content=denial, name=request.tool_call["name"], tool_call_id=call_id, status="error")
                    if sink is not None and not child:
                        await sink.complete_tool_without_execution(
                            message, model_call_id=self._context.require_model_call_id(), reason="plugin_denied",
                        )
                    return message
                result = await execute()
                if not isinstance(result, ToolMessage) or tool_output_status(result) != "error":
                    status = "completed"
                return result
            except (asyncio.CancelledError, ScopeCancelledError):
                status = "cancelled"
                raise
            finally:
                self._hooks.notify("tool.finished", thread.session_id, thread.thread_id, operation,
                                   tool_id=name, status=status)

        async def dispatch_handler() -> ToolMessage | Command[object]:
            # 准备和审批的收尾可屏蔽任务取消。局部超时仍由本工具处理。
            if parent_scope is not None:
                parent_scope.cancellation_signal.raise_if_cancelled()
            if self._read_ahead is not None and self._read_ahead.pending:
                async with self._read_ahead.invocation(request, self._context.require_model_call_id()):
                    return await handler(request)
            return await handler(request)

        async def dispatch() -> ToolMessage | Command[object]:
            if (request.tool_call.get("name") == "run_code"
                    or request.tool is not None
                    and (request.tool.metadata or {}).get("backyard_independent_operation") is True):
                return await dispatch_handler()
            async with self._context.dispatch_boundary(read_only=not tool_requires_commit(request.tool)):
                return await dispatch_handler()

        async def dispatch_programmatic(
            calls: list[tuple[str, dict[str, object]]],
        ) -> list[dict[str, object]]:
            nonlocal next_programmatic_sequence
            if request.tool_call.get("name") != "run_code":
                raise RuntimeError("程序化派发只能由 run_code 父调用发起")
            if not calls:
                return []

            start = next_programmatic_sequence
            end = start + len(calls)
            if end > 100:
                raise ValueError("单次 run_code 最多派发 100 个子调用")
            if not start:
                await flush_execution_writes()
            next_programmatic_sequence = end
            parent_id = self._context.require_tool_call_id()
            parent_operation_id = self._context.require_operation_id("run_code")
            model_call_id = self._context.require_model_call_id()
            binding = self._context.thread_binding
            if binding is None:
                raise RuntimeError("run_code 子调用缺少 Thread 归属")
            prepared: list[tuple[str, dict[str, object], str, str, int]] = []
            for offset, (name, arguments) in enumerate(calls):
                sequence = start + offset
                child_id = "ptc_" + hashlib.sha256(
                    f"{parent_operation_id}:{sequence}".encode()
                ).hexdigest()[:32]
                operation_id = software_tool_operation_id(
                    "programmatic_subcall", binding.session_id, binding.thread_id,
                    model_call_id, child_id,
                )
                prepared.append((name, arguments, child_id, operation_id, sequence))

            tool_by_name = {tool.name: tool for tool in request.runtime.tools}
            builtins = frozenset(builtin_tool_ids())

            async def invoke_one(
                item: tuple[str, dict[str, object], str, str, int],
            ) -> dict[str, object]:
                name, arguments, child_id, operation_id, sequence = item
                tool = tool_by_name.get(name)
                target_name = name
                if name == "invoke_extension_tool":
                    requested_target = arguments.get("tool_name")
                    if isinstance(requested_target, str):
                        target_name = requested_target.strip()
                recursive = name == "run_code" or target_name == "run_code" or (
                    name == "invoke_extension_tool" and target_name == name
                )
                if recursive or {name, target_name} & self._context.confirmation_required_tool_names:
                    reason = (
                        "run_code 不允许递归调用"
                        if recursive
                        else "该子调用需要显式人工确认；当前编排无法安全暂停并续接程序，未执行"
                    )
                    return {
                        "operation_id": operation_id,
                        "sequence": sequence,
                        "tool_name": name,
                        "status": "not_started",
                        "error": reason,
                    }
                if tool is None:
                    known_builtin = name in builtins
                    return {
                        "operation_id": operation_id,
                        "sequence": sequence,
                        "tool_name": name,
                        "status": "not_started" if known_builtin else "unknown",
                        "error": "工具当前不可用（可能已禁用）" if known_builtin else "未知工具，未执行",
                    }
                child_call = {"name": name, "args": arguments, "id": child_id, "type": "tool_call"}
                child_request = replace(
                    request,
                    tool_call=child_call,
                    tool=tool,
                    runtime=replace(request.runtime, tool_call_id=child_id),
                )
                result = await self.awrap_tool_call(child_request, handler)
                if not isinstance(result, ToolMessage):
                    raise TypeError("程序化子调用不得直接修改 Graph 状态")
                if isinstance(result.artifact, Mapping) and result.artifact.get("non_execution_reason"):
                    return {
                        "operation_id": operation_id,
                        "sequence": sequence,
                        "tool_name": name,
                        "status": "not_started",
                        "error": str(result.content)[:512],
                    }
                content: object = result.content
                if isinstance(content, list):
                    # 媒体仅按引用或类型传给程序，避免将原始字节回灌脚本或错误摘要。
                    content = [
                        {"type": block.get("type"), "omitted": True}
                        if isinstance(block, Mapping) and block.get("type") not in {"text", "output_text"}
                        else block for block in content
                    ]
                if isinstance(content, str):
                    try:
                        content = json.loads(content)
                    except json.JSONDecodeError:
                        pass
                failed = tool_output_status(result) == "error" or (
                    isinstance(content, Mapping) and content.get("state") in ("failed", "rejected", "denied", "conflict")
                )
                unknown = isinstance(content, Mapping) and (
                    content.get("state") == "unknown" or content.get("code") == "tool_execution_timeout"
                )
                entry: dict[str, object] = {
                    "operation_id": operation_id,
                    "sequence": sequence,
                    "tool_name": name,
                    "status": "unknown" if unknown else "error" if failed else "succeeded",
                    "result": content,
                }
                if failed:
                    entry["error"] = str(content)[:512]
                if target_name == "apply_settings" and isinstance(content, Mapping):
                    entry["receipt"] = {key: content[key] for key in (
                        "operation_id", "state", "saved", "restart_required",
                    ) if key in content}
                artifact = result.artifact
                output_reference = artifact.get("tool_output") if isinstance(artifact, Mapping) else None
                if isinstance(output_reference, Mapping):
                    entry["result_ref"] = {
                        key: output_reference[key]
                        for key in ("read_path", "byte_count", "content_sha256", "truncated")
                        if key in output_reference
                    }
                return entry

            async def execute_one(item: tuple[str, dict[str, object], str, str, int]) -> dict[str, object]:
                name, arguments, _, operation_id, sequence = item
                requested = arguments.get("tool_name") if name == "invoke_extension_tool" else None
                target = requested.strip() if isinstance(requested, str) else None
                child = ProgrammaticSubcall(model_call_id, parent_id, sequence, operation_id, name, target)
                token = _SUBCALL.set(child)
                try:
                    await child.record("running")
                    await observe_phase(
                        operation_id, "programmatic.before_dispatch",
                        details={"session_id": binding.session_id, "thread_id": binding.thread_id,
                                 "sequence": sequence, "tool_name": name, "target": target},
                    )
                    entry = await invoke_one(item)
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling() or (tool_scope and tool_scope.cancellation_signal.is_cancelled):
                        await run_cleanup_shielded(lambda: child.record("cancelled"))
                        raise
                    entry = {"operation_id": operation_id, "sequence": sequence, "tool_name": name, "status": "cancelled"}
                except ScopeCancelledError:
                    await run_cleanup_shielded(lambda: child.record("cancelled"))
                    raise
                finally:
                    _SUBCALL.reset(token)
                receipt = entry.get("receipt")
                ack = json.dumps(receipt, ensure_ascii=False) if isinstance(receipt, dict) and receipt.get("operation_id") else None
                await child.record(str(entry["status"]), settings_ack=ack)
                if target:
                    entry["target"] = target
                return entry

            def can_parallel(item: tuple[str, dict[str, object], str, str, int]) -> bool:
                tool = tool_by_name.get(item[0])
                return (
                    tool is not None
                    and (tool.metadata or {}).get("backyard_read_only") is True
                    and (tool.metadata or {}).get("backyard_parallel_safe") is True
                    and item[0] not in self._context.confirmation_required_tool_names
                )

            async def execute_read(item: tuple[str, dict[str, object], str, str, int]) -> dict[str, object]:
                async with self._context.programmatic_read_slots:
                    return await execute_one(item)

            results: list[dict[str, object]] = []
            index = 0
            while index < len(prepared):
                if not can_parallel(prepared[index]):
                    results.append(await execute_one(prepared[index]))
                    index += 1
                    continue
                stop = index + 1
                while stop < len(prepared) and can_parallel(prepared[stop]):
                    stop += 1
                group = prepared[index:stop]
                if len(group) == 1:
                    results.append(await execute_read(group[0]))
                else:
                    async with asyncio.TaskGroup() as tasks:
                        readers = [tasks.create_task(execute_read(item)) for item in group]
                    results.extend(reader.result() for reader in readers)
                index = stop
            return results

        async def execute() -> ToolMessage | Command[object]:
            delta_sink = None if child else get_current_model_delta_sink()
            if delta_sink is not None:
                await delta_sink.prepare_tool_execution(
                    self._context.require_model_call_id()
                )
            try:
                if delta_sink is None:
                    return await dispatch_with_programmatic_scope()
                model_call_id = self._context.require_model_call_id()
                tool_call_id = self._context.require_tool_call_id()
                with model_tool_invocation_scope(model_call_id, tool_call_id):
                    await observe_phase(f"{model_call_id}:tool-call:{tool_call_id}", "agent.tool.before_invoke")
                    return await dispatch_with_programmatic_scope()
            except asyncio.CancelledError as error:
                mcp_receipt = mcp_cancelled_receipt(error)
                if delta_sink is not None and mcp_receipt is not None:
                    async def commit_mcp_cancellation() -> None:
                        await delta_sink.fail_tool_invocation(
                            self._context.require_model_call_id(), self._context.require_tool_call_id(),
                            error=mcp_receipt.model_dump_json(), artifact=mcp_receipt.as_artifact(),
                        )

                    await run_cleanup_shielded(commit_mcp_cancellation)
                channel_receipt = _channel_cancelled_result(error)
                if delta_sink is not None and channel_receipt is not None:
                    async def commit_channel_cancellation() -> None:
                        await delta_sink.fail_tool_invocation(
                            self._context.require_model_call_id(), self._context.require_tool_call_id(),
                            error=channel_receipt)
                    await run_cleanup_shielded(commit_channel_cancellation)
                if (
                    delta_sink is not None
                    and len(error.args) == 1
                    and isinstance(error.args[0], TextMutationReceiptDTO)
                ):
                    receipt = error.args[0]

                    async def commit_file_cancellation() -> None:
                        await delta_sink.fail_tool_invocation(
                            self._context.require_model_call_id(),
                            self._context.require_tool_call_id(),
                            error=receipt.model_dump_json(exclude_none=True),
                        )

                    await run_cleanup_shielded(commit_file_cancellation)
                raise
            except (TimeoutError, ScopeCancelledError):
                raise
            except Exception as error:
                # 原工具异常只能在同一调用的 canonical 失败结果提交后交给
                # LangGraph，避免 task error 先落盘而 ToolResult 仍未提交。
                if delta_sink is not None:
                    await delta_sink.fail_tool_invocation(
                        self._context.require_model_call_id(),
                        self._context.require_tool_call_id(),
                        error=failure_detail(
                            error, stage="tool-execution",
                            label=f"工具执行失败: tool={request.tool_call['name']}, call_id={self._context.require_tool_call_id()}",
                        ),
                    )
                raise

        async def dispatch_with_programmatic_scope() -> ToolMessage | Command[object]:
            if request.tool_call.get("name") != "run_code":
                return await dispatch()
            token = self._context.bind_programmatic_dispatch(dispatch_programmatic)
            try:
                return await dispatch()
            finally:
                self._context.reset_programmatic_dispatch(token)

        task = asyncio.create_task(invoke_tool())
        abort_hook_id = (
            tool_scope.register_abort(lambda _reason: _cancel_task(task))
            if tool_scope is not None
            else None
        )
        try:
            if self._context.tool_timeout_seconds is None:
                return await task
            try:
                with self._context.observe_wait(self._context.tool_timeout_seconds):
                    return await asyncio.wait_for(task, self._context.tool_timeout_seconds)
            except TimeoutError as error:
                if tool_scope is not None:
                    await tool_scope.cancel("scope_deadline_exceeded")
                return _timeout_tool_message(
                    request,
                    error,
                    timeout_ms=int(self._context.tool_timeout_seconds * 1000),
                )
        except TimeoutError as error:
            # 终端/浏览器客户端的传输超时可能发生在工具自己的局部等待之外。
            # 这类异常没有对应的 on_tool_end 时，LangGraph 会直接结束 AgentLoop，
            # 前端只能看到笼统的 execution_error。转换成带 tool_call_id 的失败
            # ToolMessage，模型可以先核实下游状态，且不会把整轮误报为用户中断。
            return _timeout_tool_message(request, error)
        except asyncio.CancelledError:
            if tool_scope is not None:
                tool_scope.raise_if_cancelled()
            raise
        finally:
            if tool_scope is not None and abort_hook_id is not None:
                tool_scope.remove_abort(abort_hook_id)
            if scope_token is not None:
                reset_current_turn_execution_scope(scope_token)
            if tool_scope is not None:
                await tool_scope.close()
            self._context.reset_tool_call_id(token)

    def _bind(
        self,
        request: ToolCallRequest,
    ) -> contextvars.Token[_ToolInvocationBinding | None]:
        tool_call_id = request.tool_call.get("id")
        if not isinstance(tool_call_id, str) or not tool_call_id:
            tool_name = request.tool_call.get("name")
            raise RuntimeError(
                "工具调用缺少 tool_call_id，无法建立后端调用上下文: "
                f"tool_name={tool_name!r}"
            )
        # ToolNode 的本次 request 来自 state 最后一个 AI carrier；只核该
        # carrier 的实际调用，不搜索历史消息或最新的 durable model-call。
        execution_state = request.state
        execution_messages = (
            execution_state.get("messages", ())
            if isinstance(execution_state, Mapping)
            else ()
        )
        assistant_carrier = next(
            (
                message
                for message in reversed(execution_messages)
                if isinstance(message, AIMessage)
            ),
            None,
        )
        projection_identity = None
        if assistant_carrier is not None:
            model_call_id = LangChainMessageCodec().model_call_id(assistant_carrier)
            if model_call_id is not None:
                candidate_projection_identity = ItemProjectionIdentity(
                    projection_message_id=assistant_carrier.id,
                    model_call_id=model_call_id,
                )
                tool_call_name = request.tool_call.get("name")
                if any(
                    assistant_tool_call.get("name") == tool_call_name
                    and isinstance(assistant_tool_call.get("id"), str)
                    and matches_tool_call_id(
                        candidate_projection_identity,
                        assistant_tool_call["id"],
                        tool_call_id,
                    )
                    for assistant_tool_call in assistant_carrier.tool_calls
                ):
                    projection_identity = candidate_projection_identity
        if projection_identity is None:
            projection_identity = self._context.current_projection_identity()
        return self._context.set_tool_call_id(
            tool_call_id,
            projection_identity=projection_identity,
        )


async def _cancel_task(task: asyncio.Task[object]) -> None:
    if not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _channel_cancelled_result(error: BaseException | None) -> str | None:
    if not (isinstance(error, asyncio.CancelledError) and len(error.args) == 1
            and isinstance(error.args[0], ChannelMessageSendRequest)):
        return None
    original = error.args[0]
    return json.dumps({"status": "unknown", "operation_id": original.operation_id,
        "target": original.target.model_dump(mode="json") if original.target else None,
        "failure": {"code": "channel_send_interrupted", "message": "发送结果未确认，不要自动重发", "retryable": False},
    }, ensure_ascii=False)


def _timeout_tool_message(
    request: ToolCallRequest,
    error: TimeoutError,
    *,
    timeout_ms: int | None = None,
) -> ToolMessage:
    """把工具下游超时投影成可配对、可恢复的工具结果。"""
    tool_call_id = request.tool_call.get("id")
    if not isinstance(tool_call_id, str) or not tool_call_id:
        raise RuntimeError("工具超时缺少 tool_call_id") from error
    tool_name = request.tool_call.get("name") or "unknown_tool"
    cause = error.__cause__
    mcp_receipt = mcp_cancelled_receipt(cause)
    if mcp_receipt is not None:
        return ToolMessage(
            content=mcp_receipt.model_dump_json(), artifact=mcp_receipt.as_artifact(),
            name=tool_name, tool_call_id=tool_call_id, status="error",
        )
    if (
        isinstance(cause, asyncio.CancelledError)
        and len(cause.args) == 1
        and isinstance(cause.args[0], TextMutationReceiptDTO)
    ):
        # 复用取消时已提交的原回执，不能把未知写入投影成可重试的通用超时。
        return ToolMessage(
            content=cause.args[0].model_dump_json(exclude_none=True),
            name=tool_name,
            tool_call_id=tool_call_id,
            status="error",
        )
    channel_receipt = _channel_cancelled_result(cause)
    if channel_receipt is not None:
        return ToolMessage(content=channel_receipt, name=tool_name, tool_call_id=tool_call_id, status="error")
    timeout_label = "工具执行超过局部超时" if timeout_ms is not None else "工具执行超时"
    payload: dict[str, object] = {
        "status": "error",
        "code": "tool_execution_timeout",
        "error": failure_detail(
            error, stage="tool-timeout",
            label=(
                f"{timeout_label}: tool={tool_name}, call_id={tool_call_id}；下游操作结果未确认。"
                "先查询实际状态。仅在确认原操作未生效或重试不会重复产生副作用时重试；"
                "无法确认且重复调用可能产生副作用时，报告结果未知并停止重试。"
            ),
        ),
        "retryable": True,
        "recovery": "check_tool_state_before_retry",
    }
    if timeout_ms is not None and timeout_ms > 0:
        payload["timeoutMs"] = timeout_ms
    return ToolMessage(
        content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        name=tool_name,
        tool_call_id=tool_call_id,
        status="error",
    )


__all__ = [
    "ThreadRuntimeBinding",
    "ToolInvocationContext",
    "ToolInvocationContextMiddleware",
]
