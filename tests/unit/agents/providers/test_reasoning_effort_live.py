"""真实 newapi 模型验收：思考强度不需要第二份参数来源，且模型拒绝档位时快速失败。"""

from __future__ import annotations

import os
from typing import Any

import pytest
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    message_chunk_to_message,
)

from app.agents.providers.wire_finalize import chat_wire_params, responses_wire_params
from app.runtime.litellm_runtime import validate_reasoning_effort_supported
from app.runtime.network_proxy import DirectProxy, ProxyRoutes
from app.runtime.provider_model import build_model_from_provider

pytestmark = pytest.mark.skipif(
    os.environ.get("BACKYARD_RUN_LIVE_MODEL_TESTS") != "1"
    or os.environ.get("CCTQ_API_KEY") is None,
    reason="需要 BACKYARD_RUN_LIVE_MODEL_TESTS=1 和 CCTQ_API_KEY",
)

ENDPOINT = "https://newapi.hyf2333.top/v1"


def _provider(protocol: str, model: str) -> dict[str, Any]:
    if protocol == "responses":
        api_mode: dict[str, Any] = {
            "protocol": protocol,
            "model_info": {
                "supports_function_calling": True,
                "supports_reasoning": True,
            },
            "supports_reasoning": {
                "reasoning_items": {"summary": True, "encrypted_content": True},
            },
            "replay_policy": {"encrypted_content": "same_source"},
            "streaming": False,
        }
    else:
        api_mode = {
            "protocol": protocol,
            "model_info": {
                "supports_function_calling": True,
                "supports_reasoning": True,
            },
            "supports_reasoning": {"reasoning_content": True},
        }
    return {
        "provider_id": "newapi-live", "model_id": model, "model": model,
        "endpoint": ENDPOINT, "api_key": os.environ["CCTQ_API_KEY"],
        "custom_llm_provider": "openai", "api_mode": api_mode,
        "proxy_routes": ProxyRoutes.from_configuration(DirectProxy()),
    }


async def _invoke(model: Any, prompt: str) -> AIMessage:
    combined: AIMessageChunk | None = None
    async for chunk in model.astream([HumanMessage(prompt)]):
        if not isinstance(chunk, AIMessageChunk):
            raise TypeError(f"模型流必须返回 AIMessageChunk: {type(chunk).__name__}")
        combined = chunk if combined is None else combined + chunk
    if combined is None:
        raise AssertionError("模型流没有返回 chunk")
    return message_chunk_to_message(combined)


def _text(message: AIMessage) -> str:
    return "".join(
        str(block.get("text", ""))
        for block in message.content if isinstance(block, dict)
    ) if isinstance(message.content, list) else str(message.content)


@pytest.mark.asyncio
async def test_live_deepseek_chat_reasoning_effort_reaches_upstream_and_returns_reasoning() -> None:
    model = build_model_from_provider(
        _provider("chat_completions", "deepseek-v4.1-flash-1017"),
        {"reasoning_effort": "high"}, invocation_purpose="tool_test",
    )
    try:
        # 封存参数与实际发送共用同一份 SDK 语义视图。
        assert chat_wire_params(model)["reasoning_effort"] == "high"
        message = await _invoke(model, "2+2? answer with just the number")
    finally:
        await model.aclose()
    assert "4" in _text(message)
    reasoning = [
        block for block in message.content
        if isinstance(block, dict) and block.get("type") == "reasoning_content"
    ] if isinstance(message.content, list) else []
    assert reasoning and reasoning[0].get("reasoning_content"), "真实请求没有产生思考内容"


@pytest.mark.asyncio
async def test_live_luna_responses_reasoning_effort_and_undeclared_level_rejection() -> None:
    model = build_model_from_provider(
        _provider("responses", "gpt-6-luna"),
        {"reasoning_effort": "high"}, invocation_purpose="tool_test",
    )
    try:
        assert responses_wire_params(model)["reasoning_effort"] == "high"
        message = await _invoke(model, "2+2? answer with just the number")
    finally:
        await model.aclose()
    assert "4" in _text(message)
    with pytest.raises(ValueError, match="minimal"):
        validate_reasoning_effort_supported(
            model="gpt-6-luna", custom_llm_provider="openai",
            parameters={"reasoning_effort": "minimal"},
        )
