"""唯一通道发送工具；模型只能选择当前 Thread 的绑定，不能指定执行 owner。"""
from __future__ import annotations

import asyncio
import json

import httpx
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from app.agents.custom_tools import CustomToolFactoryContext
from app.core.execution_admission_context import require_current_execution_admission
from app.core.model_delta_context import get_current_model_delta_sink
from app.domain.tool_ids import SEND_CHANNEL_MESSAGE_TOOL_ID
from app.schemas.gateway.channels import (
    ChannelMessageSendRequest,
    ChannelReplyTarget,
    ChannelThreadContextDTO,
)


class SendChannelMessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, description="本次发送的进展、问题或结论。")
    target: ChannelReplyTarget | None = Field(default=None,
        description="从当前通道上下文复制完整 chat 与 binding_revision；多绑定且无来源时必须选择。")


def create_send_channel_message_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def send_channel_message(text: str, target: ChannelReplyTarget | None = None) -> str:
        binding = context.invocation_context.thread_binding
        client = context.gateway_channel_client
        if binding is None or client is None:
            raise RuntimeError("通道发送缺少受信 Thread 或 Gateway client")
        admission = require_current_execution_admission(langgraph_thread_id=binding.thread_id)
        sink = get_current_model_delta_sink()
        request = ChannelMessageSendRequest(
            owner=client.owner(binding.session_id, binding.thread_id),
            source_operation_id=admission.admission_idempotency_key,
            operation_id=context.invocation_context.require_operation_id("channel-send"),
            recovery=sink.is_resumed_tool_call(context.invocation_context.require_model_call_id(),
                context.invocation_context.require_tool_call_id()) if sink else False,
            text=text, target=target,
            timeout_ms=max(1, int(min(context.invocation_context.tool_timeout_seconds or 30,
                client.connection.resolve_timeout_seconds()) * 1000)),
        )
        try:
            result = await client.send(request)
            return result.model_dump_json(exclude_none=True)
        except asyncio.CancelledError as error:
            # 原工具超时中间件消费同一受信请求，输出 unknown 而不是可重试通用错误。
            raise asyncio.CancelledError(request) from error
        except (httpx.HTTPError, ValueError) as error:
            rejected = isinstance(error, httpx.HTTPStatusError) and 400 <= error.response.status_code < 500
            projection = None
            if rejected and error.response.status_code == 409:
                detail = error.response.json().get("detail")
                if isinstance(detail, dict) and "context" in detail:
                    projection = ChannelThreadContextDTO.model_validate(detail["context"])
                    if projection.owner != request.owner:
                        raise ValueError("通道拒绝回执的 owner 不匹配") from error
            # 恢复调用缺少确定回执时，当前拒绝不能证明崩溃前没有发送。
            failed = rejected and not request.recovery
            return json.dumps({
                "context": projection.model_dump(mode="json") if projection else None,
                "operation_id": request.operation_id, "status": "failed" if failed else "unknown",
                "target": target.model_dump(mode="json") if target else None,
                "failure": {"code": "channel_send_rejected" if failed else "channel_send_unknown",
                    "message": "发送请求被拒绝，请刷新当前通道绑定" if failed else "未取得确定回执，不要自动重发",
                    "retryable": False},
            }, ensure_ascii=False)

    return StructuredTool.from_function(coroutine=send_channel_message, name=SEND_CHANNEL_MESSAGE_TOOL_ID,
        description="向当前 Thread 已绑定的一个外部聊天发送进展或主动通知；等待平台回执，sent 不表示已读。"
                    "默认本次来源聊天；无来源时仅单绑定可默认，多绑定须显式 target。unknown 不重试，partial 不整段重发。",
        args_schema=SendChannelMessageInput)
