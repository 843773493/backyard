"""消息流的模型完成、重试、中断与最终状态收口。"""

from __future__ import annotations

from app.domain.itemized.enums import CanonicalItemStatus, SemanticKind
from app.domain.itemized.records import CanonicalItemRecord


class MessageStreamFinalizationMixin:
    async def finish_model(
        self,
        *,
        completion_reason: str = "upstream_completed",
        partial: bool = False,
        accepted_items: tuple[CanonicalItemRecord, ...] | None = None,
    ) -> None:
        async with self._stream_state_lock:
            await self._finish_model(
                completion_reason=completion_reason,
                partial=partial,
                accepted_items=accepted_items,
            )

    async def _finish_model(
        self,
        *,
        completion_reason: str = "upstream_completed",
        partial: bool = False,
        accepted_items: tuple[CanonicalItemRecord, ...] | None = None,
    ) -> None:
        model_call_id = self.current_model_call_id
        if model_call_id is not None:
            self._completed_model_call_ids.add(model_call_id)
        for block_id in tuple(self._active_block_ids):
            block_model_call_id = self._block_model_call_ids.get(block_id)
            if (
                model_call_id is not None
                and block_model_call_id is not None
                and block_model_call_id != model_call_id
            ):
                continue
            await self._close_block(
                block_id,
                completion_reason=completion_reason,
                partial=partial,
                model_call_id=block_model_call_id or model_call_id,
            )
        accumulator = (
            self._canonical_block_accumulators.pop(model_call_id, None)
            if model_call_id is not None
            else self._canonical_block_accumulator
        )
        if accepted_items is not None:
            # Graph 采用的完整消息直接成为 canonical group，checkpoint 复用其 locator。
            if self._canonical_item_sink is None:
                raise RuntimeError("模型响应结算缺少 canonical 写入端口")
            if accepted_items:
                blocks = tuple((owner, key, *self._block_metadata[key]) for key in self._active_block_order
                               if (owner := self._block_model_call_ids.get(key)) and owner == model_call_id)
                await self._canonical_item_sink(accepted_items, blocks=blocks)
                if model_call_id is not None and self.writer is not None:
                    for item in accepted_items:
                        if item.semantic_kind == SemanticKind.TOOL_CALL and item.tool_call_id:
                            await self._publish_adopted_call(model_call_id, item.tool_call_id)
        elif accumulator is not None and self._canonical_item_sink is not None:
            # 参数片段只在 Runtime 累计；封存时一次交给原 canonical draft。
            for call_id in self._tool_call_order:
                if call_id not in self._adopted_calls and self._tool_call_model_call_ids.get(call_id) == model_call_id:
                    arguments, arguments_complete = self._read_tool_call_arguments(call_id)
                    accumulator.accept({
                        "block_id": call_id,
                        "block_index": self._tool_call_indexes_by_id[call_id],
                        "carrier_type": "tool_call",
                        "args": arguments if arguments_complete else self._tool_call_arguments[call_id].getvalue(),
                        "arguments_complete": arguments_complete,
                    })
            status = (
                CanonicalItemStatus.PARTIAL.value
                if partial
                else CanonicalItemStatus.FAILED.value
                if completion_reason == "provider_failed"
                else CanonicalItemStatus.COMPLETED.value
            )
            items = accumulator.finalize(first_item_sequence=1, status=status)
            if items:
                # Provider 失败时，有工具的响应整组只写历史，避免拆开重放。
                # 引导截断的 partial Item 也照常写历史，其上下文归属由原模型调用的终态结算。
                context_selected = completion_reason != "provider_failed" or all(
                    item.semantic_kind != SemanticKind.TOOL_CALL for item in items
                )
                await self._canonical_item_sink(items, context_selected=context_selected)
        if model_call_id is not None:
            # 这是 canonical storage 的不可变 terminal 边界。之后即使 provider
            # callback 迟到，也只能进入消息流/trace，不能再创建同一 item_id。
            self._sealed_canonical_model_call_ids.add(model_call_id)
        # on_chat_model_end 已经封存当前 accumulator；下一次 model start
        # 可能仍先调用一次 finish_model 来完成旧调用的控制事件。清空引用
        # 使该次生命周期收尾幂等，避免同一 block identity 被重新生成并与
        # immutable item catalog 发生 payload/created_at 冲突。
        if accumulator is self._canonical_block_accumulator:
            self._canonical_block_accumulator = None
        retained_block_order: list[str] = []
        for block_id in self._active_block_order:
            block_model_call_id = self._block_model_call_ids.get(block_id)
            if (
                model_call_id is not None
                and block_model_call_id is not None
                and block_model_call_id != model_call_id
            ):
                retained_block_order.append(block_id)
                continue
            self._active_block_ids.pop(block_id, None)
            self._closing_blocks.discard(block_id)
            self._block_metadata.pop(block_id, None)
            self._block_local_seq.pop(block_id, None)
            self._block_model_call_ids.pop(block_id, None)
        self._active_block_order = retained_block_order

    async def complete_model(self, *, outcome: str, reason: str | None = None) -> None:
        async with self._stream_state_lock:
            await self._complete_model(outcome=outcome, reason=reason)

    async def _complete_model(self, *, outcome: str, reason: str | None = None) -> None:
        if self.current_model_call_id is None:
            return
        # provider delta hook 与 LangChain on_chat_model_end 可能短暂乱序；
        # model.completed 是最后的 model-call 收敛边界，必须在写入它之前
        # 再次关闭迟到 delta 创建的 block，才能允许 stream.completed 原子
        # 校验通过，同时保留这些 delta 的 UI/trace 事实。
        await self._finish_model()
        payload: dict[str, object] = {
            "model_call_id": self.current_model_call_id,
            "attempt": self.current_attempt,
            "outcome": outcome,
        }
        if reason is not None:
            payload["reason"] = reason
        if self.writer is not None:
            await self.writer.emit(
                "model.completed",
                payload,
                model_call_id=self.current_model_call_id,
            )
        if self._model_call_outcome_sink is not None:
            normalized_outcome = (
                "completed"
                if outcome in {"accepted", "completed", "success"}
                else "cancelled"
                if outcome in {"cancelled", "user_interrupt"}
                else "interrupted"
                if outcome in {"interrupted", "timeout"}
                else "failed"
            )
            await self._model_call_outcome_sink(
                self.current_model_call_id,
                normalized_outcome,
            )
        self._model_completed = True

    async def retrying(self, reason: str) -> None:
        if self.current_model_call_id is None:
            return
        if self.writer is not None:
            await self.writer.emit(
                "model.retrying",
                {
                    "model_call_id": self.current_model_call_id,
                    "attempt": self.current_attempt,
                    "reason": reason,
                },
                model_call_id=self.current_model_call_id,
            )

    async def fail_model(
        self,
        *,
        code: str,
        message: str,
        outcome: str = "upstream_error",
        retryable: bool = True,
    ) -> None:
        async with self._stream_state_lock:
            await self._settle_incomplete_model_call(
                code=code,
                message=message,
                outcome=outcome,
                retryable=retryable,
            )

    async def _settle_incomplete_model_call(
        self,
        *,
        code: str,
        message: str,
        outcome: str = "upstream_error",
        retryable: bool = True,
        completion_reason: str | None = None,
        exclude_output: bool = False,
    ) -> None:
        if self.current_model_call_id is None or self._model_completed:
            return
        await self._finish_model(
            completion_reason=completion_reason or (
                "user_interrupt" if outcome == "user_interrupt" else "provider_failed"
            ),
            partial=outcome in {"user_interrupt", "interrupted"},
        )
        if self.writer is not None:
            await self.writer.emit(
                "model.failed",
                {
                    "model_call_id": self.current_model_call_id,
                    "attempt": self.current_attempt,
                    "outcome": outcome,
                    "error_code": code,
                    "message": message,
                    "retryable": retryable,
                    **({"completion_reason": completion_reason} if completion_reason is not None else {}),
                },
                model_call_id=self.current_model_call_id,
            )
        if outcome == "upstream_error":
            await self._close_unexecuted_tool_calls(
                completion_reason="provider_failed", model_call_id=self.current_model_call_id,
            )
        if self._model_call_outcome_sink is not None:
            await self._model_call_outcome_sink(
                self.current_model_call_id,
                "cancelled" if outcome == "user_interrupt" else "interrupted" if outcome == "interrupted" else "failed",
                **({"exclude_output": True} if exclude_output else {}),
            )
        self._model_completed = True

    async def finalize_replaced_model_call(
        self, model_call_id: str, *, reason: str, accepted_items: tuple[CanonicalItemRecord, ...] | None = None,
    ) -> None:
        """把已收到的正文和未完成工具参数封存为 partial 历史，再结算原调用。"""
        async with self._stream_state_lock:
            if model_call_id != self.current_model_call_id or self._model_completed:
                raise RuntimeError("请求替换缺少匹配的活动模型调用")
            if not accepted_items and any(self._tool_call_model_call_ids[execution.tool_call_id] == model_call_id
                   for execution in self._active_tool_executions.values()):
                raise RuntimeError("已准入工具批次须完整收尾")
            message = {"steer": "用户引导已替换原模型请求", "source_changed": "上下文来源已变化，正在重新准备请求"}[reason]
            await self._close_unexecuted_tool_calls(completion_reason=reason, model_call_id=model_call_id)
            if accepted_items:
                await self._finish_model(completion_reason=reason, partial=True, accepted_items=accepted_items)
            await self._settle_incomplete_model_call(
                code=reason, message=message, outcome="interrupted", retryable=False, completion_reason=reason,
                exclude_output=reason == "steer" and not accepted_items,
            )

    async def finalize_interruption_facts(self) -> None:
        async with self._stream_state_lock:
            await self._finalize_interruption_facts()

    async def _finalize_interruption_facts(self) -> None:
        """在线性化的 interrupt.requested 后闭合所有已知运行时事实。"""
        if self._interruption_facts_finalized:
            return
        await self._finish_model(
            completion_reason="user_interrupt",
            partial=True,
        )
        await self._close_unexecuted_tool_calls(completion_reason="user_interrupt")
        for tool_execution_id, execution in tuple(
            self._active_tool_executions.items()
        ):
            await self.complete_tool(
                tool_execution_id=tool_execution_id,
                tool_call_id=execution.tool_call_id,
                tool_name=execution.tool_name,
                status="completed",
                outcome="unknown",
                result="",
                error="用户中断时工具结果无法确认",
            )
        await self._settle_incomplete_model_call(
            code="user_interrupt",
            message="用户请求中断当前模型调用",
            outcome="user_interrupt",
            retryable=False,
        )
        self._interruption_facts_finalized = True

    async def _close_unexecuted_tool_calls(self, *, completion_reason: str, model_call_id: str | None = None) -> None:
        for tool_call_id in tuple(self._tool_call_ids_by_index.values()):
            if tool_call_id in self._completed_tool_call_ids or (
                completion_reason == "steer" and tool_call_id in self._adopted_calls
            ):
                continue
            if model_call_id is not None and self._tool_call_model_call_ids.get(tool_call_id) != model_call_id:
                continue
            if tool_call_id not in self._tool_call_model_call_ids:
                raise RuntimeError(
                    "待中断 tool call 缺少 emitting model-call 归属: "
                    f"tool_call_id={tool_call_id}"
                )
            emitting_model_call_id = self._tool_call_model_call_ids[tool_call_id]
            tool_invocation_id = self._tool_invocation_id_for(tool_call_id)
            arguments_complete = self._tool_call_arguments_complete.get(
                tool_call_id,
                False,
            )
            if self.writer is not None:
                await self.writer.emit(
                    "tool_call.completed",
                    {
                        "tool_call_id": tool_call_id,
                        "tool_invocation_id": tool_invocation_id,
                        "tool_name": self._tool_call_names_by_id.get(tool_call_id, ""),
                        "status": "cancelled" if arguments_complete else "incomplete",
                        "completion_reason": completion_reason,
                        "arguments_complete": arguments_complete,
                    },
                    model_call_id=emitting_model_call_id,
                    tool_call_id=tool_call_id,
                    tool_invocation_id=tool_invocation_id,
                )
            self._completed_tool_call_ids.add(tool_call_id)
