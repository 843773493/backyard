"""跨会话问题按已受理问题的通信身份要求定向回复。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict

from app.services.business.communication.addresses import GlobalThreadAddress
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_uri,
)
from app.services.orchestration.event_stream.contracts import SuccessfulToolCall
from app.services.orchestration.execution_step.ports import CompletionObligation


def session_question_reply_instruction(source: GlobalThreadAddress, communication_id: str) -> str:
    target_uri = session_resource_uri(source.workspace_id, source.session_id, gateway_authority=source.gateway_id)
    return (
        "请用 send_message_to_session 回复该问题，普通最终文本不会送达提问方。"
        f"设置 target_session_id={target_uri}、kind=reply、"
        f"reply_to_communication_id={communication_id}，将回复正文放在 content。"
        "收到投递成功的回执后再结束本轮。"
    )


def session_reply_obligation(metadata: Mapping[str, object]) -> CompletionObligation | None:
    if (
        metadata.get("source") != "send_message_to_session"
        or metadata.get("kind") != "question"
        or metadata.get("reply_required") is not True
    ):
        return None
    source_address = metadata.get("source_address")
    communication_id = metadata.get("communication_id")
    if not isinstance(source_address, dict) or not isinstance(communication_id, str):
        raise RuntimeError("跨会话问题缺少可信回复路由元数据")  # noqa: TRY004 - 保留原执行错误类型。
    source = GlobalThreadAddress(**source_address)
    instruction = session_question_reply_instruction(source, communication_id)

    def accepts(call: SuccessfulToolCall) -> bool:
        # 成功的 reply 已由通信账本检查原反向地址。
        return (
            call.tool_name == "send_message_to_session"
            and call.tool_args.get("kind") == "reply"
            and call.tool_args.get("reply_to_communication_id") == communication_id
        )

    return CompletionObligation(
        kind="session_question_reply_retry", accepts=accepts,
        reminder=lambda attempt: f"这是第 {attempt} 次通信恢复。" + instruction,
        retry_status="跨会话问题未通过会话工具回复，继续请求真实工具调用",
        failure=("Agent 收到跨会话问题后返回了普通文本，但没有通过 send_message_to_session 定向回复。"
                 f" source={source} communication_id={communication_id}"),
        metadata={"source_address": asdict(source), "communication_id": communication_id},
    )
