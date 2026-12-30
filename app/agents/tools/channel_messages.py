"""唯一通道发送工具；模型只能选择当前 Thread 的绑定，不能指定执行 owner。"""
from __future__ import annotations

import asyncio
import json

import httpx
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from app.agents.channel_context import current_channels
from app.agents.custom_tools import CustomToolFactoryContext
from app.core.execution_admission_context import require_current_execution_admission
from app.core.model_delta_context import get_current_model_delta_sink
from app.domain.tool_ids import SEND_CHANNEL_MESSAGE_TOOL_ID
from app.schemas.gateway.channels import (
    ChannelMessageSendRequest,
    ChannelReplyTarget,
)
from app.services.infrastructure.gateway_channel_client import ChannelSendRejected


class SendChannelMessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, description="本次发送的进展、问题或结论。")
    target: str | None = Field(default=None, min_length=1, max_length=64,
        description="当前通道绑定列表中的短引用。多个来源聊天或无来源且多绑定时必须选择。")


def create_send_channel_message_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def send_channel_message(text: str, target: str | None = None) -> str:
        binding = context.invocation_context.thread_binding
        client = context.gateway_channel_client
        if binding is None or client is None:
            raise RuntimeError("通道发送缺少受信 Thread 或 Gateway client")
        admission = require_current_execution_admission(langgraph_thread_id=binding.thread_id)
        sink = get_current_model_delta_sink()
        owner = client.owner(binding.session_id, binding.thread_id)
        channels = current_channels.get()
        if channels is None or channels.projection.owner != owner:
            raise RuntimeError("通道发送缺少当前 Thread 的绑定视图")
        bindings = channels.projection.bindings
        operation = context.invocation_context.require_operation_id("channel-send")
        call = context.invocation_context.require_model_call_id()
        recovery = sink.is_resumed_tool_call(call, context.invocation_context.require_tool_call_id()) if sink else False
        selected = None
        if target is not None and not recovery:
            matches = [entry for entry in bindings if entry.reference == target]
            if len(matches) != 1:
                return json.dumps({"operation_id": operation, "status": "failed",
                    "failure": {"code": "invalid_target", "message": "请选择当前 Thread 的有效绑定短引用"}}, ensure_ascii=False)
            selected = ChannelReplyTarget(chat=matches[0].chat, binding_revision=matches[0].revision)
        request = ChannelMessageSendRequest(
            owner=owner, source_operation_id=admission.admission_idempotency_key,
            operation_id=operation, recovery=recovery,
            steering_operation_ids=await asyncio.to_thread(channels.steering_operations, call),
            unique_binding_revision=bindings[0].revision if len(bindings) == 1 else None,
            text=text, target=selected,
            timeout_ms=client.send_timeout_ms(context.invocation_context.tool_timeout_seconds),
        )
        try:
            result = await client.send(request)
            return json.dumps({"target": result.binding.reference, "delivery": result.delivery.model_dump(
                mode="json", exclude_none=True, include={
                    "operation_id", "status", "sent_segments", "total_segments", "platform_message_ids", "failure",
                },
            )}, ensure_ascii=False)
        except asyncio.CancelledError as error:
            # 原工具超时中间件消费同一受信请求，输出 unknown 而不是可重试通用错误。
            raise asyncio.CancelledError(request) from error
        except (httpx.HTTPError, TimeoutError, ValueError) as error:
            projection = error.context if isinstance(error, ChannelSendRejected) else None
            # 恢复调用缺少确定回执时，当前拒绝不能证明崩溃前没有发送。
            failed = projection is not None and not request.recovery
            return json.dumps({
                "bindings": [entry.reference for entry in projection.bindings] if projection else None,
                "operation_id": request.operation_id, "status": "failed" if failed else "unknown",
                "target": target,
                "failure": {"code": "channel_send_rejected" if failed else "channel_send_unknown",
                    "message": "发送请求被拒绝，请刷新当前通道绑定" if failed else "未取得确定回执，不要自动重发",
                    "retryable": False},
            }, ensure_ascii=False)

    return StructuredTool.from_function(coroutine=send_channel_message, name=SEND_CHANNEL_MESSAGE_TOOL_ID,
        description="向当前 Thread 已绑定的一个外部聊天发送进展或主动通知；等待平台回执，sent 不表示已读。"
                    "默认本次同一来源聊天；无来源时仅单绑定可默认，其他情况指定 target 短引用。unknown 不重试，partial 不整段重发。",
        args_schema=SendChannelMessageInput)
