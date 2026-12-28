"""通过 hyf_newapi 的 DeepSeek Flash 验证原始推理内容与 LiteLLM 的流式投影。"""

from __future__ import annotations

from contextlib import aclosing

import pytest
import pytest_asyncio
from langchain_core.messages import AIMessageChunk, message_chunk_to_message

from app.runtime.provider_model import build_model_from_provider
from app.services.mapping.itemized.content_blocks import reasoning_content_rows

pytestmark = [
    pytest.mark.upstream("model", live_only=True),
    pytest.mark.asyncio(loop_scope="module"),
]

_PROMPT = "请心算 137 × 249 - 86，只回复十进制整数。"


@pytest_asyncio.fixture(scope="module")
async def live_reasoning_model(live_newapi_config):
    provider, overrides = await live_newapi_config("default")
    model = build_model_from_provider(provider, overrides, invocation_purpose="tool_test")
    async with aclosing(model):
        yield model


@pytest_asyncio.fixture(scope="module")
async def live_reasoning_stream_chunks(live_reasoning_model) -> list[AIMessageChunk]:
    """三项流式检查共享一次真实响应，不重复请求。"""
    return [chunk async for chunk in live_reasoning_model.astream([{"role": "user", "content": _PROMPT}])]


def _reasoning_text(content: object) -> str:
    return "".join(row.reasoning_text or "" for row in reasoning_content_rows(content))


async def test_astream_exposes_reasoning_content(live_reasoning_stream_chunks):
    """Chat 协议原生块在消息的 content 中，历史投影也应能读到同一份正文。"""
    chunks = live_reasoning_stream_chunks
    direct = "".join(
        block["reasoning_content"]
        for chunk in chunks if isinstance(chunk.content, list)
        for block in chunk.content if isinstance(block, dict) and block.get("type") == "reasoning_content"
    )
    assert direct.strip(), "DeepSeek 流没有保留 Chat Completions 的 reasoning_content"
    assert "".join(_reasoning_text(chunk.content) for chunk in chunks) == direct


async def test_raw_openai_client_exposes_reasoning(live_newapi_config):
    """用相同配置直接验证上游是否返回推理和正文。"""
    from openai import AsyncOpenAI

    provider, _ = await live_newapi_config("default")
    async with AsyncOpenAI(api_key=provider["api_key"], base_url=provider["endpoint"]) as client:
        stream = await client.chat.completions.create(
            model=provider["model"], messages=[{"role": "user", "content": _PROMPT}], stream=True,
        )
        reasoning_parts = []
        content_parts = []
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if getattr(delta, "reasoning_content", None):
                reasoning_parts.append(delta.reasoning_content)
            if delta.content:
                content_parts.append(delta.content)
    assert len("".join(reasoning_parts).strip()) > 10, "原始客户端收到的推理内容过短"
    assert "".join(content_parts).strip(), "原始客户端没有收到正文"


async def test_ainvoke_shows_reasoning_in_metadata(live_reasoning_model):
    """有用量时核对推理计数，始终核对消息本身。"""
    result = await live_reasoning_model.ainvoke([{"role": "user", "content": _PROMPT}])
    assert _reasoning_text(result.content).strip() or result.text.strip()
    metadata = result.response_metadata
    if metadata.get("custom_llm_provider") is not None:
        assert metadata["custom_llm_provider"] == "openai"
    usage = metadata.get("token_usage") or {}
    reasoning_tokens = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
    if reasoning_tokens is not None:
        assert reasoning_tokens > 0


async def test_new_session_reasoning_only_scenario(live_reasoning_stream_chunks):
    """单独合并思考片段，即使没有普通正文也能读到输出。"""
    reasoning = [chunk for chunk in live_reasoning_stream_chunks if _reasoning_text(chunk.content)]
    assert reasoning
    assert _reasoning_text(message_chunk_to_message(sum(reasoning[1:], reasoning[0])).content).strip()


async def test_stream_merge_preserves_reasoning(live_reasoning_stream_chunks):
    """合并消息不能丢失、重复或重排推理正文。"""
    first, *rest = live_reasoning_stream_chunks
    message = message_chunk_to_message(sum(rest, first))
    expected = "".join(_reasoning_text(chunk.content) for chunk in live_reasoning_stream_chunks)
    assert expected.strip()
    assert _reasoning_text(message.content) == expected
