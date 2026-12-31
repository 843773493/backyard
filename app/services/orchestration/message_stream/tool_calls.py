"""实时 tool-call registry 与 tool result transition owner。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from backyard_plugin_sdk.tool_ui import ToolCallUi
from langchain_core.messages import ToolCall, ToolMessage

from app.abstractions.turn_terminal_status import (
    ToolResultCompletion,
    ToolResultContent,
    tool_result_content_text,
)
from app.agents.tool_result_text import model_tool_message, tool_output_status
from app.core.identifier import create_prefixed_id
from app.core.model_delta_context import ToolNonExecutionReason
from app.core.tool_activity import result_ui
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ToolExecutionEvidence,
)
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.schemas.internal_v2.mcp import McpInvocationReceipt
from app.services.orchestration.event_stream.contracts import CanonicalItemObserverError


@dataclass(slots=True)
class ToolCallbackBinding:
    tool_call_id: str
    model_call_id: str
    started_at: str
    ui: ToolCallUi | None = None


@dataclass(frozen=True, slots=True)
class ActiveToolExecution:
    tool_call_id: str
    tool_name: str
    evidence: ToolExecutionEvidence | None = None
    ui: ToolCallUi | None = None
    program_calls: list[dict] | None = None


@dataclass(frozen=True, slots=True)
class PendingToolCompletion:
    event_id: str
    model_call_id: str | None
    tool_execution_id: str
    tool_call_id: str
    tool_invocation_id: str
    tool_name: str
    payload: Mapping[str, object]


class MessageStreamToolCallsMixin:
    _tool_call_names_by_id: dict[str, str]

    async def adopt_tool(self, model_call_id: str, call: ToolCall) -> None:
        """协议已确认的调用先交原写入队列，副作用仍由工具入口等待必要提交。"""
        async with self._stream_state_lock:
            if self._canonical_item_sink is None or model_call_id in self._completed_model_call_ids:
                raise RuntimeError("工具声明缺少可用的模型写入边界")
            key = self._tool_call_ids_by_provider_key[model_call_id, call["id"]]
            arguments, complete = self._read_tool_call_arguments(key)
            if not complete or self._tool_call_names_by_id[key] != call["name"] or arguments != call["args"]:
                raise RuntimeError(f"工具项确认与原声明不符: {key}")
            accumulator = self._canonical_block_accumulators[model_call_id]
            accumulator.accept({"block_id": key, "block_index": self._tool_call_indexes_by_id[key],
                                "carrier_type": "tool_call", "args": arguments, "arguments_complete": True})
            items = accumulator.finalize(first_item_sequence=1, confirmed_call=key)
            await self._canonical_item_sink(items)
            await self._publish_adopted_call(model_call_id, call["id"])

    async def _publish_adopted_call(self, model_call_id: str, tool_call_id: str) -> None:
        """参数可解析不代表采用。只沿原声明追加采用事实，不重发参数。"""
        raw = provider_tool_call_id(ItemProjectionIdentity(model_call_id=model_call_id), tool_call_id)
        call_id = self._tool_call_ids_by_provider_key[(model_call_id, raw)]
        if call_id in self._adopted_calls:
            return
        self._adopted_calls.add(call_id)
        if self.writer is None:
            return
        invocation = self._tool_invocation_id_for(call_id)
        await self.writer.emit(
            "tool_call.delta",
            {"tool_call_id": call_id, "tool_name": self._tool_call_names_by_id[call_id],
             "tool_invocation_id": invocation, "adopted": True},
            model_call_id=model_call_id, tool_call_id=call_id, tool_invocation_id=invocation,
        )

    async def complete_tool_without_execution(
        self, message: ToolMessage, *, model_call_id: str, reason: ToolNonExecutionReason,
    ) -> None:
        """原调用已在执行前结算，不再等候不会发生的 SDK 回调。"""
        call_id = self.claim_tool_call_id(model_call_id, message.tool_call_id)
        attempt_id = f"{call_id}:approval" if reason == "user_approval" else f"{call_id}:{reason}"
        tool_name = self._tool_call_names_by_id[call_id]
        # 策略拒绝和等待超时没有真实启动，不登记虚构的在途 attempt。
        await self._close_declaration(call_id, tool_name, reason)
        successful = tool_output_status(message) == "success"
        await self.complete_tool(
            tool_execution_id=attempt_id, tool_call_id=call_id, tool_name=tool_name,
            status="succeeded" if successful else "failed", result=message.content,
            artifact=message.artifact, outcome="success" if successful else "provider_error",
            completion_reason=reason, error=None if successful else tool_result_content_text(message.content),
        )

    def release_tool_callback(self, run_id: str) -> None:
        """工具事件入口已消费最后一条回调，下一次请求可以释放该批索引。"""
        self._tool_call_bindings_by_callback_run_id.pop(run_id, None)

    def _forget_closed_calls(self) -> None:
        # ToolMessage 可能先于 on_tool_end 交付。只清理结果和事件双方都已结清的调用。
        referenced = {
            future.result().tool_call_id for future in self._tool_call_bindings_by_callback_run_id.values()
            if future.done() and not future.cancelled() and future.exception() is None
        }
        referenced.update(active.tool_call_id for active in self._active_tool_executions.values())
        retained = []
        for call_id in self._tool_call_order:
            # 上次模型已封存。结果先到、回调仍排队时只需保留关联身份。
            if call_id in self._completed_tool_result_call_ids:
                self._tool_call_arguments.pop(call_id, None)
            if call_id in referenced or call_id not in self._completed_tool_call_ids or (
                call_id in self._claimed_tool_call_ids and call_id not in self._completed_tool_result_call_ids
            ):
                retained.append(call_id)
                continue
            source = self._tool_call_model_call_ids.pop(call_id)
            index = self._tool_call_indexes_by_id.pop(call_id)
            self._tool_call_ids_by_index.pop((source, index))
            provider_id = self._provider_tool_call_ids_by_id.pop(call_id, None)
            if provider_id is not None:
                self._tool_call_ids_by_provider_key.pop((source, provider_id))
            self._tool_call_names_by_id.pop(call_id, None)
            self._tool_call_arguments.pop(call_id, None)
            self._tool_call_arguments_complete.pop(call_id, None)
            self._tool_invocation_ids_by_call_id.pop(call_id, None)
            self._resuming_tool_executions.pop(call_id, None)
            self._claimed_tool_call_ids.discard(call_id)
            self._adopted_calls.discard(call_id)
            self._completed_tool_call_ids.discard(call_id)
            self._completed_tool_result_call_ids.discard(call_id)
            attempt = self._completed_tool_result_execution_by_call_id.pop(call_id, None)
            if attempt is not None:
                self._completed_tool_execution_ids.discard(attempt)
        self._tool_call_order = retained

    def _tool_call_binding(self, callback_run_id: str) -> asyncio.Future[ToolCallbackBinding]:
        binding = self._tool_call_bindings_by_callback_run_id.get(callback_run_id)
        if binding is None:
            binding = asyncio.get_running_loop().create_future()
            self._tool_call_bindings_by_callback_run_id[callback_run_id] = binding
        return binding

    async def tool_binding_for_callback(self, callback_run_id: str) -> ToolCallbackBinding:
        """事件先到也只等待真实 callback 的身份交接，不按名称或参数猜调用。"""
        # callback 和事件各消费一次；交接保留至本次 step 结束，失败回报不能
        # 在事件已取走身份后重新创建一个无人消费的 Future。
        return await asyncio.shield(self._tool_call_binding(callback_run_id))

    def register_tool_start(
        self, model_call_id: str, tool_call_id: str, callback_run_id: str, ui: ToolCallUi | None = None,
    ) -> None:
        """源端 callback 冻结开始观察，并复用原身份交接，不另存计时表。"""
        started_at = datetime.now(UTC).isoformat()
        call_id = self.claim_tool_call_id(model_call_id, tool_call_id)
        binding = self._tool_call_binding(callback_run_id)
        if binding.done():
            raise RuntimeError(f"工具开始回调重复绑定: {callback_run_id}")
        binding.set_result(ToolCallbackBinding(call_id, model_call_id, started_at, ui))

    async def bind_tool_ui(self, model_call_id: str, tool_call_id: str, ui: ToolCallUi | None) -> None:
        """目标解析之后只补原 attempt 的展示值，下一份正常快照自然交付。"""
        if ui is None:
            return
        provider_id = provider_tool_call_id(ItemProjectionIdentity(model_call_id=model_call_id), tool_call_id)
        call_id = self._tool_call_ids_by_provider_key.get((model_call_id, provider_id))
        for future in self._tool_call_bindings_by_callback_run_id.values():
            if future.done() and not future.cancelled() and future.exception() is None:
                callback = future.result()
                if callback.tool_call_id == call_id:
                    callback.ui = ui
        for execution_id, active in self._active_tool_executions.items():
            if active.tool_call_id == call_id:
                self._active_tool_executions[execution_id] = replace(active, ui=ui)
                if self.writer is not None:
                    await self.writer.bind_tool_ui(execution_id, ui)
                return

    def observe_tool_completion(self, callback_run_id: str) -> None:
        """inline callback 在流通知发布前记录结束；内部嵌套工具没有独立绑定。"""
        binding = self._tool_call_bindings_by_callback_run_id.get(callback_run_id)
        if binding is None:
            return
        call_id = binding.result().tool_call_id
        execution_id = self.resumed_tool_execution_id(call_id, callback_run_id)
        active = self._active_tool_executions.get(execution_id)
        if active is not None and active.evidence is not None and active.evidence.execution_completed_at is None:
            self._active_tool_executions[execution_id] = replace(active, evidence=replace(
                active.evidence, execution_completed_at=datetime.now(UTC).isoformat(),
            ))

    def reject_tool_start(self, callback_run_id: str, error: BaseException) -> None:
        binding = self._tool_call_binding(callback_run_id)
        if not binding.done():
            if isinstance(error, asyncio.CancelledError):
                binding.cancel()
            else:
                binding.set_exception(error)

    async def wait_tool_start(
        self, model_call_id: str, tool_call_id: str, callback_run_id: str,
    ) -> None:
        """真实 callback 绑定原调用，工具体只在该 attempt 登记后执行。"""
        binding = await self.tool_binding_for_callback(callback_run_id)
        call_id = self._tool_call_ids_by_provider_key.get((model_call_id, provider_tool_call_id(
            ItemProjectionIdentity(model_call_id=model_call_id), tool_call_id,
        )))
        if call_id is None or binding.tool_call_id != call_id:
            raise RuntimeError(f"工具开始回调与原调用不一致: {callback_run_id}")
        expected_attempt = self.resumed_tool_execution_id(call_id, callback_run_id)
        completed_attempt = self._completed_tool_result_execution_by_call_id.get(call_id)
        if completed_attempt == expected_attempt:
            return
        actual_attempt, _tool_name = await self._require_tool_attempt(call_id)
        if actual_attempt != expected_attempt:
            raise RuntimeError(
                f"工具开始回调与原 attempt 不一致: {call_id} "
                f"expected={expected_attempt} actual={actual_attempt}"
            )

    async def bind_program_calls(self, model_call_id: str, parent_call_id: str, calls: list[dict]) -> None:
        attempt = await self._program_attempt(model_call_id, parent_call_id)
        active = self._active_tool_executions[attempt]
        if active.program_calls is not None:
            raise RuntimeError("编排明细已交接")
        self._active_tool_executions[attempt] = replace(active, program_calls=calls)

    async def interrupted_program(self, model_call_id: str, parent_call_id: str) -> list[dict] | None:
        if self.writer is None:
            return None
        return await self.writer.interrupted_program(await self._program_attempt(model_call_id, parent_call_id))

    async def record_tool_subcall(
        self, model_call_id: str, parent_call_id: str, sequence: int, operation_id: str,
        tool_name: str, target: str | None, status: str,
        settings_key: str | None = None, settings_ack: str | None = None, ui: ToolCallUi | None = None,
    ) -> None:
        if self.writer is None:
            return
        if tool_name == "apply_settings" and target is None and status == "submitting" and settings_key:
            attempt, name = await self._call_attempt(model_call_id, parent_call_id)
            if name not in {"run_code", "apply_settings"}:
                raise RuntimeError("设置回执与原工具不匹配")
            if name == "apply_settings":
                status = "running"
        else:
            attempt = await self._program_attempt(model_call_id, parent_call_id)
        if status != "bound":
            await self.writer.record_subcall(attempt, sequence, operation_id, tool_name, target, status,
                                             settings_key, settings_ack)
        if status == "submitting" or self.activities is None or self._active_tool_executions[attempt].tool_name != "run_code":
            return
        detail = {"attempt": attempt, "sequence": sequence, "tool_name": tool_name[:256], "state": status}
        if ui:
            detail["ui"] = ui.model_dump(mode="json", exclude_none=True)
        if status == "bound":
            detail["state"] = "running"
            await self.activities.updated(activity_id=operation_id, kind="program.call", detail=detail)
        elif status == "running":
            await self.activities.started(activity_id=operation_id, kind="program.call", scope_ref=attempt, detail=detail)
        elif status == "succeeded":
            await self.activities.completed(activity_id=operation_id, kind="program.call", detail=detail)
        else:
            outcome = {"unknown": "outcome_unknown", "cancelled": "user_interrupt"}.get(status, "provider_error")
            await self.activities.failed(activity_id=operation_id, kind="program.call", outcome=outcome, detail=detail)

    async def _call_attempt(self, model_call_id: str, parent_call_id: str) -> tuple[str, str]:
        raw = provider_tool_call_id(ItemProjectionIdentity(model_call_id=model_call_id), parent_call_id)
        call_id = self._tool_call_ids_by_provider_key[(model_call_id, raw)]
        return await self._require_tool_attempt(call_id)

    async def _program_attempt(self, model_call_id: str, parent_call_id: str) -> str:
        attempt, name = await self._call_attempt(model_call_id, parent_call_id)
        if name != "run_code":
            raise RuntimeError("子操作必须归属真实的 run_code attempt")
        return attempt

    async def _close_declaration(self, tool_call_id: str, tool_name: str, reason: str) -> None:
        model_call_id = self._tool_call_model_call_ids[tool_call_id]
        tool_invocation_id = self._tool_invocation_id_for(tool_call_id)
        if tool_call_id not in self._completed_tool_call_ids:
            if self.writer is not None:
                await self.writer.emit(
                    "tool_call.completed",
                    {
                        "tool_call_id": tool_call_id,
                        "tool_invocation_id": tool_invocation_id,
                        "tool_name": tool_name,
                        "status": "completed",
                        "completion_reason": reason,
                        "arguments_complete": self._tool_call_arguments_complete.get(
                            tool_call_id,
                            False,
                        ),
                    },
                    model_call_id=model_call_id,
                    tool_call_id=tool_call_id,
                    tool_invocation_id=tool_invocation_id,
                )
            self._completed_tool_call_ids.add(tool_call_id)

    async def start_tool(
        self,
        *,
        tool_execution_id: str,
        tool_call_id: str,
        tool_name: str,
        started_at: str | None = None,
        ui: ToolCallUi | None = None,
    ) -> None:
        if tool_execution_id in self._completed_tool_execution_ids:
            return
        previous = self._active_tool_executions.get(tool_execution_id)
        if previous is not None:
            if (previous.tool_call_id, previous.tool_name) != (tool_call_id, tool_name):
                raise RuntimeError("恢复 tool attempt 与原 call/name 不一致")
            return
        tool_call_id = self._resolve_tool_call_id(tool_call_id)
        if tool_call_id not in self._tool_call_model_call_ids:
            self._tool_call_model_call_ids[tool_call_id] = self.current_model_call_id
        model_call_id = self._tool_call_model_call_ids[tool_call_id]
        tool_invocation_id = self._tool_invocation_id_for(tool_call_id)
        evidence = None
        try:
            await self._close_declaration(tool_call_id, tool_name, "tool_started")
            if self.writer is not None:
                event = await self.writer.emit(
                    "tool.started",
                    {
                        "tool_execution_id": tool_execution_id,
                        "tool_call_id": tool_call_id,
                        "tool_invocation_id": tool_invocation_id,
                        "tool_attempt_id": tool_execution_id,
                        "tool_name": tool_name,
                        "started_at": started_at,
                        **({"ui": ui.model_dump(mode="json", exclude_none=True)} if ui else {}),
                    },
                    model_call_id=model_call_id,
                    tool_execution_id=tool_execution_id,
                    tool_call_id=tool_call_id,
                    tool_invocation_id=tool_invocation_id,
                    tool_attempt_id=tool_execution_id,
                )
                evidence = ToolExecutionEvidence(
                    session_id=event["session_id"], thread_id=event["thread_id"],
                    turn_stream_id=event["turn_stream_id"],
                    tool_invocation_id=tool_invocation_id, tool_attempt_id=tool_execution_id,
                    tool_execution_id=tool_execution_id,
                    started_seq=event["event_seq"], started_at=started_at,
                ) if started_at is not None and event is not None else None
        except BaseException as error:
            pending = self._pending_tool_starts.get(tool_call_id)
            if pending is not None and not pending.done():
                if isinstance(error, asyncio.CancelledError):
                    pending.cancel()
                else:
                    pending.set_exception(error)
            raise
        callback = self._tool_call_bindings_by_callback_run_id.get(tool_execution_id)
        if callback is not None and callback.done() and not callback.cancelled() and callback.exception() is None:
            latest_ui = callback.result().ui
            if latest_ui is not None and latest_ui != ui:
                ui = latest_ui
                if self.writer is not None:
                    await self.writer.bind_tool_ui(tool_execution_id, ui)
        self._active_tool_executions[tool_execution_id] = ActiveToolExecution(tool_call_id, tool_name, evidence, ui)
        pending = self._pending_tool_starts.pop(tool_call_id, None)
        if pending is not None:
            pending.set_result((tool_execution_id, tool_name))

    async def fail_tool_invocation(
        self, model_call_id: str, tool_call_id: str, *, error: str, artifact: object = None,
    ) -> None:
        """只闭合已经开始的原 attempt，再允许工具异常进入 scheduler。"""
        provider_id = provider_tool_call_id(
            ItemProjectionIdentity(model_call_id=model_call_id), tool_call_id,
        )
        call_id = self._tool_call_ids_by_provider_key.get((model_call_id, provider_id))
        if call_id is None or call_id in self._completed_tool_result_call_ids:
            return
        attempts = [
            (execution_id, execution.tool_name)
            for execution_id, execution in self._active_tool_executions.items()
            if execution.tool_call_id == call_id
        ]
        if len(attempts) > 1:
            raise RuntimeError(f"工具调用绑定了多个 active attempt: {call_id}")
        # callback 拒绝发生在工具体之前；没有 active attempt 就保留原异常，
        # 不能新建一个永远不会由 on_tool_start 兑现的等待。
        if not attempts:
            return
        execution_id, tool_name = attempts[0]
        message = model_tool_message(ToolMessage(
            content=error, status="error", name=tool_name, tool_call_id=tool_call_id,
            artifact=artifact, response_metadata={"error_code": "tool_outcome_unknown"},
        ))
        await self.complete_tool(
            tool_execution_id=execution_id, tool_call_id=call_id, tool_name=tool_name,
            status="failed", result=message.content, error=error, artifact=artifact,
            outcome="outcome_unknown", completion_reason="execution_error",
        )

    async def _require_tool_attempt(self, call_id: str) -> tuple[str, str]:
        """只认实际 on_tool_start；request 消息 ID 不能充当 attempt。"""
        attempts = [
            (execution_id, execution.tool_name)
            for execution_id, execution in self._active_tool_executions.items()
            if execution.tool_call_id == call_id
        ]
        if len(attempts) > 1:
            raise RuntimeError(f"工具调用绑定了多个 active attempt: {call_id}")
        if attempts:
            execution_id, tool_name = attempts[0]
        else:
            # on_tool_start 经事件流到达；只等待本调用的真实 attempt，不伪造 ID。
            pending = self._pending_tool_starts.get(call_id)
            if pending is None:
                pending = asyncio.get_running_loop().create_future()
                self._pending_tool_starts[call_id] = pending
            execution_id, tool_name = await asyncio.shield(pending)
        return execution_id, tool_name

    def claim_tool_call_id(self, model_call_id: str, tool_call_id: str) -> str:
        """只用 ToolNode 冻结的 emitting ModelCall/provider call 认领。"""
        provider_id = provider_tool_call_id(
            ItemProjectionIdentity(model_call_id=model_call_id), tool_call_id,
        )
        call_id = self._tool_call_ids_by_provider_key.get((model_call_id, provider_id))
        if call_id is None:
            raise RuntimeError(f"工具开始回调缺少原 emitting ModelCall/ToolCall: {model_call_id}/{tool_call_id}")
        if call_id in self._claimed_tool_call_ids:
            raise RuntimeError(f"工具调用已经认领: {call_id}")
        self._claimed_tool_call_ids.add(call_id)
        return call_id

    def pending_tool_calls(self) -> tuple[tuple[str, str, bool], ...]:
        """返回已经收到但尚未进入 Agent 工具执行器的调用。"""
        pending: list[tuple[str, str, bool]] = []
        for tool_call_id in self._tool_call_order:
            if (
                tool_call_id in self._claimed_tool_call_ids
                or tool_call_id in self._completed_tool_call_ids
            ):
                continue
            pending.append(
                (
                    tool_call_id,
                    self._tool_call_names_by_id.get(tool_call_id, ""),
                    self._tool_call_arguments_complete.get(tool_call_id, False),
                )
            )
        return tuple(pending)

    def unsettled_tool_calls_for_model(self, model_call_id: str) -> set[str]:
        """冷恢复只取原模型尚未提交结果的 provider calls。"""
        return {
            self._provider_tool_call_ids_by_id[call_id] for call_id in self._tool_call_order
            if self._tool_call_model_call_ids[call_id] == model_call_id and call_id not in self._completed_tool_result_call_ids
            and (call_id not in self._completed_tool_call_ids or call_id in self._claimed_tool_call_ids
                 or call_id in self._resuming_tool_executions)
        }

    async def reject_invalid_tool_call(self, model_call_id: str, tool_call_id: str, error: str) -> None:
        """只有参数片段，没有可执行的声明。关闭对应展示块，不创建 attempt 或工具结果。"""
        call_id = self._tool_call_ids_by_provider_key.get((model_call_id, tool_call_id))
        if call_id is None:
            raise RuntimeError(f"无效工具参数缺少原模型调用: {model_call_id}/{tool_call_id}")
        if call_id in self._claimed_tool_call_ids or call_id in self._completed_tool_call_ids:
            raise RuntimeError(f"无效工具调用已被认领或结算: {call_id}")
        await self._fail_pending_call(call_id, completion_reason="invalid_tool_call", error=error)

    async def fail_pending_tool_calls(
        self,
        *,
        completion_reason: str,
        error: str,
    ) -> None:
        """在分派丢失时闭合工具调用，避免 snapshot 永远停在 accumulating。"""
        for tool_call_id, _, _ in self.pending_tool_calls():
            await self._fail_pending_call(tool_call_id, completion_reason=completion_reason, error=error)

    async def _fail_pending_call(self, tool_call_id: str, *, completion_reason: str, error: str) -> None:
        tool_name = self._tool_call_names_by_id.get(tool_call_id, "")
        arguments_complete = self._tool_call_arguments_complete.get(tool_call_id, False)
        if tool_call_id not in self._tool_call_model_call_ids:
            raise RuntimeError(
                "pending tool call 缺少 emitting model-call 归属: "
                f"tool_call_id={tool_call_id}"
            )
        model_call_id = self._tool_call_model_call_ids[tool_call_id]
        tool_invocation_id = self._tool_invocation_id_for(tool_call_id)
        if self.writer is not None:
            await self.writer.emit(
                "tool_call.completed",
                {
                    "tool_call_id": tool_call_id,
                    "tool_invocation_id": tool_invocation_id,
                    "tool_name": tool_name,
                    "status": "incomplete",
                    "completion_reason": completion_reason,
                    "arguments_complete": arguments_complete,
                    "error": error,
                },
                model_call_id=model_call_id,
                tool_call_id=tool_call_id,
                tool_invocation_id=tool_invocation_id,
            )
        self._completed_tool_call_ids.add(tool_call_id)

    async def fail_active_tool_executions(
        self,
        *,
        completion_reason: str,
        error: str,
    ) -> None:
        attempts = {key: (value.tool_call_id, value.tool_name)
                    for key, value in self._active_tool_executions.items()}
        for tool_execution_id, pending in self._pending_tool_completions.items():
            attempts.setdefault(
                tool_execution_id,
                (pending.tool_call_id, pending.tool_name),
            )
        for tool_execution_id, (tool_call_id, tool_name) in tuple(attempts.items()):
            await self.complete_tool(
                tool_execution_id=tool_execution_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                status="failed",
                result=model_tool_message(ToolMessage(
                    content=error, name=tool_name, tool_call_id=tool_call_id, status="error",
                    response_metadata={"error_code": "tool_outcome_unknown"},
                )).content,
                error=error,
                outcome="outcome_unknown",
                completion_reason=completion_reason,
            )

    async def complete_tool(
        self,
        *,
        tool_execution_id: str,
        tool_call_id: str,
        tool_name: str,
        status: str,
        result: ToolResultContent,
        artifact: object = None,
        error: str | None = None,
        outcome: str | None = None,
        completion_reason: str | None = None,
    ) -> None:
        tool_call_id = self._resolve_tool_call_id(tool_call_id)
        async with self._tool_completion_lock:
            # on_tool_end 与下一次 model call 中的 ToolMessage 可能并发到达。
            # completion 的幂等键是实际 tool attempt（当前由
            # tool_execution_id 承载）；同一逻辑 call 绑定不同 attempt 必须报
            # 冲突，不能把后到的结果静默覆盖到已有 canonical item。
            if tool_execution_id in self._completed_tool_execution_ids:
                return
            pending = self._pending_tool_completions.get(tool_execution_id)
            if pending is not None:
                if (
                    pending.tool_call_id != tool_call_id
                    or pending.tool_name != tool_name
                ):
                    raise RuntimeError(
                        "待提交的 tool completion 与重入 attempt 身份不一致: "
                        f"tool_execution_id={tool_execution_id}"
                    )
                await self._commit_pending_tool_completion(pending)
                return
            if tool_call_id in self._completed_tool_result_call_ids:
                previous_execution_id = self._completed_tool_result_execution_by_call_id.get(
                    tool_call_id
                )
                if previous_execution_id == tool_execution_id:
                    return
                raise RuntimeError(
                    "同一 tool_call_id 绑定了多个已完成 tool attempt: "
                    f"tool_call_id={tool_call_id} "
                    f"previous={previous_execution_id} current={tool_execution_id}"
                )
            normalized_status = "completed" if status == "succeeded" else status
            unknown_receipt = McpInvocationReceipt.from_artifact(artifact)
            if unknown_receipt is not None and normalized_status != "failed":
                raise ValueError("MCP 结果未知回执不能登记为成功")
            normalized_outcome = "outcome_unknown" if unknown_receipt is not None else outcome or (
                "success" if normalized_status == "completed" else "provider_error"
            )
            if normalized_outcome == "unknown":
                normalized_outcome = "outcome_unknown"
            if normalized_outcome == "outcome_unknown":
                normalized_status = "completed"
            if tool_call_id in self._tool_call_model_call_ids:
                model_call_id = self._tool_call_model_call_ids[tool_call_id]
            else:
                model_call_id = self.current_model_call_id
                self._tool_call_model_call_ids[tool_call_id] = model_call_id
            tool_invocation_id = self._tool_invocation_id_for(tool_call_id)
            payload: dict[str, object] = {
                "tool_execution_id": tool_execution_id,
                "tool_call_id": tool_call_id,
                "tool_invocation_id": tool_invocation_id,
                "tool_attempt_id": tool_execution_id,
                "tool_name": tool_name,
                "status": normalized_status,
                "outcome": normalized_outcome,
                "completion_reason": (
                    completion_reason
                    or (
                        "tool_completed"
                        if normalized_outcome == "success"
                        else "provider_failed"
                    )
                ),
                "result": tool_result_content_text(result),
            }
            if error is not None:
                payload["error"] = error
            evidence = self._freeze_tool_execution(
                tool_execution_id, normalized_status, normalized_outcome,
            )
            active = self._active_tool_executions.get(tool_execution_id)
            ui = result_ui(
                active.ui, active.program_calls,
                result=result if normalized_outcome not in {"outcome_unknown", "cancelled", "user_interrupt"} else None,
                failed=normalized_outcome != "success" or normalized_status != "completed" or error is not None,
            ) if active is not None else None
            if ui:
                payload["ui"] = ui.model_dump(mode="json", exclude_none=True)
            if evidence is not None:
                payload["started_at"] = evidence.started_at
                payload["execution_completed_at"] = evidence.execution_completed_at
            observer_error: Exception | None = None
            if self._canonical_item_sink is not None:
                result_outcome = (
                    "unknown"
                    if normalized_outcome == "outcome_unknown"
                    else "success"
                    if normalized_outcome == "success"
                    else "cancelled"
                    if normalized_outcome in {"cancelled", "user_interrupt"}
                    else "failure"
                    if normalized_status == "failed" or error is not None
                    else "unknown"
                )
                if self._tool_result_sink is None:
                    raise RuntimeError("工具终态缺少 Saver-owned tool_result_sink")
                completion = ToolResultCompletion(
                    model_call_id=model_call_id, tool_call_id=tool_call_id,
                    tool_invocation_id=tool_invocation_id, tool_attempt_id=tool_execution_id,
                    tool_name=tool_name,
                    content=result, artifact=artifact, tool_outcome=result_outcome,
                    program_calls=active.program_calls if active is not None else None, ui=ui,
                    tool_execution=evidence,
                )
                try:
                    item = await self._tool_result_sink(completion)
                except CanonicalItemObserverError as observer_failure:
                    if result_outcome == "unknown":
                        # 没有收到 owner 的真实结果，不可用未知正文伪造已完成镜像。
                        raise
                    if observer_failure.committed_item_ids != (completion.item_id,):
                        raise
                    # 已提交结果只更新既有运行镜像，失败清理不得再生成同 ID 的结果。
                    observer_error = observer_failure.observer_error
                else:
                    evidence = item.tool_execution
                    if evidence is not None:
                        payload["execution_completed_at"] = evidence.execution_completed_at
                    if result_outcome == "unknown":
                        # canonical 是唯一正文来源；收尾不得把先提交的成功/失败改成未知。
                        persisted = item.payload
                        persisted_outcome = persisted["tool_outcome"]
                        if persisted.get("tool_ui"):
                            payload["ui"] = persisted["tool_ui"]
                        payload["result"] = tool_result_content_text(persisted["content"])
                        payload["outcome"] = (
                            "outcome_unknown" if persisted_outcome == "unknown"
                            else "success" if persisted_outcome == "success"
                            else "cancelled" if persisted_outcome == "cancelled"
                            else "provider_error"
                        )
                        if persisted_outcome != "unknown":
                            payload["status"] = "failed" if persisted_outcome == "failure" else "completed"
                            payload.pop("error", None)
                            payload["completion_reason"] = (
                                "user_interrupt" if persisted_outcome == "cancelled" else "tool_completed"
                            )
            # 完成镜像必须晚于 canonical 提交；重试时保留原事件身份和正文，
            # 避免把同一 canonical 结果按清理错误再次写入。
            pending = self._pending_tool_completion(
                model_call_id=model_call_id,
                tool_execution_id=tool_execution_id,
                tool_call_id=tool_call_id,
                tool_invocation_id=str(payload["tool_invocation_id"]),
                tool_name=tool_name,
                payload=payload,
            )
            await self._commit_pending_tool_completion(pending)
            if observer_error is not None:
                raise observer_error

    def _freeze_tool_execution(
        self, execution_id: str, status: str, outcome: str,
    ) -> ToolExecutionEvidence | None:
        """在持久化前冻结真实完成观察；重入保留第一次观察，不用重试时间补写。"""
        active = self._active_tool_executions.get(execution_id)
        if active is None or active.evidence is None:
            return None
        evidence = active.evidence
        if outcome in {"outcome_unknown", "execution_lost"}:
            return replace(evidence, status=status, outcome=outcome, execution_completed_at=None)
        return replace(evidence, status=status, outcome=outcome)

    def _pending_tool_completion(
        self,
        *,
        model_call_id: str | None,
        tool_execution_id: str,
        tool_call_id: str,
        tool_invocation_id: str,
        tool_name: str,
        payload: Mapping[str, object],
    ) -> PendingToolCompletion:
        pending = PendingToolCompletion(
            event_id=create_prefixed_id("evt"),
            model_call_id=model_call_id,
            tool_execution_id=tool_execution_id,
            tool_call_id=tool_call_id,
            tool_invocation_id=tool_invocation_id,
            tool_name=tool_name,
            payload=dict(payload),
        )
        self._pending_tool_completions[tool_execution_id] = pending
        return pending

    async def _commit_pending_tool_completion(
        self,
        pending: PendingToolCompletion,
    ) -> None:
        if self.writer is not None:
            await self.writer.emit(
                "tool.completed",
                pending.payload,
                model_call_id=pending.model_call_id,
                tool_execution_id=pending.tool_execution_id,
                tool_call_id=pending.tool_call_id,
                tool_invocation_id=pending.tool_invocation_id,
                tool_attempt_id=pending.tool_execution_id,
                event_id=pending.event_id,
            )
        self._pending_tool_completions.pop(pending.tool_execution_id, None)
        self._active_tool_executions.pop(pending.tool_execution_id, None)
        self._completed_tool_execution_ids.add(pending.tool_execution_id)
        self._completed_tool_result_call_ids.add(pending.tool_call_id)
        self._completed_tool_result_execution_by_call_id[pending.tool_call_id] = (
            pending.tool_execution_id
        )

    async def complete_tool_from_message(
        self, message: ToolMessage, *, model_call_id: str,
    ) -> None:
        """请求 preparation 前把真实结果提交到原 attempt 的唯一终态端口。"""
        # 请求携带历史 ToolMessage；只认它实际 emitting model-call 的调用，
        # 不能用同名 provider raw ID 把旧结果写到当前 model-call 的 execution。
        raw_call_id = provider_tool_call_id(
            ItemProjectionIdentity(model_call_id=model_call_id), message.tool_call_id,
        )
        tool_call_id = self._tool_call_ids_by_provider_key.get((model_call_id, raw_call_id))
        if tool_call_id is None:
            return
        if tool_call_id in self._completed_tool_result_call_ids:
            return
        execution_id, tool_name = await self._require_tool_attempt(tool_call_id)
        result = tool_result_content_text(message.content)
        status = "succeeded" if tool_output_status(message) == "success" else "failed"
        await self.complete_tool(
            tool_execution_id=execution_id, tool_call_id=tool_call_id, tool_name=tool_name,
            status=status, result=message.content, artifact=message.artifact,
            outcome="outcome_unknown" if message.response_metadata.get("error_code") == "tool_outcome_unknown" else None,
            error=result if status == "failed" else None,
        )
