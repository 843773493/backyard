from __future__ import annotations

from typing import Any

import pytest
from langchain_core.messages import HumanMessage

from app.agents.providers.litellm_chat import BackyardLiteLLMChatModel
from app.runtime.provider_model import build_model_from_provider


@pytest.fixture
def anthropic_provider(direct_proxy_routes) -> dict[str, Any]:
    return {
        "id": "anthropic-test",
        "provider_id": "anthropic-test",
        "model_id": "claude-test",
        "endpoint": "https://example.com/anthropic",
        "model": "claude-test",
        "api_key": "test-key",
        "custom_llm_provider": "anthropic",
        "proxy_routes": direct_proxy_routes,
        "api_mode": {
            "protocol": "anthropic_messages",
            "model_info": {
                "supports_reasoning": True,
                "supports_vision": True,
            },
            "supports_reasoning": {
                "thinking_blocks": {
                    "thinking": True,
                    "redacted_thinking": True,
                }
            },
        },
    }


def test_anthropic_messages_mode_uses_litellm_chat_model(
    anthropic_provider: dict[str, Any],
) -> None:
    model = build_model_from_provider(anthropic_provider, {})

    assert isinstance(model, BackyardLiteLLMChatModel)
    assert model.custom_llm_provider == "anthropic"
    assert model.api_base == "https://example.com/anthropic"
    assert model.thinking_blocks_replay is True
    assert model.image_input_replay is True


@pytest.mark.asyncio
async def test_anthropic_messages_stream_passes_native_body_to_transport(
    monkeypatch: pytest.MonkeyPatch,
    anthropic_provider: dict[str, Any],
) -> None:
    captured: dict[str, Any] = {}

    class RawStream:
        received_finish_reason = "stop"
        intermittent_finish_reason = None

        def __init__(self) -> None:
            self._chunks = iter(
                [
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "完成"},
                                "finish_reason": None,
                            }
                        ]
                    },
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {},
                                "finish_reason": "stop",
                            }
                        ]
                    },
                ]
            )

        def __aiter__(self) -> RawStream:
            return self

        async def __anext__(self) -> dict[str, Any]:
            try:
                return next(self._chunks)
            except StopIteration as error:
                raise StopAsyncIteration from error

    async def fake_acompletion_with_retry(
        _self: BackyardLiteLLMChatModel,
        **kwargs: Any,
    ) -> RawStream:
        captured.update(kwargs)
        return RawStream()

    monkeypatch.setattr(
        BackyardLiteLLMChatModel,
        "acompletion_with_retry",
        fake_acompletion_with_retry,
    )
    model = build_model_from_provider(
        anthropic_provider,
        {},
        invocation_purpose="tool_test",
    )

    chunks = [
        chunk
        async for chunk in model._astream(
            [
                HumanMessage(
                    content=[
                        {"type": "text", "text": "请看图"},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/webp;base64,preview"},
                        },
                    ]
                )
            ]
        )
    ]

    assert chunks
    assert captured["custom_llm_provider"] == "anthropic"
    assert captured["_anthropic_request"]["messages"][0]["content"] == [
        {"type": "text", "text": "请看图"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/webp", "data": "preview"},
        },
    ]
