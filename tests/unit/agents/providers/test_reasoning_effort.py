"""统一思考强度：语义校验与 LiteLLM 线格式映射。"""

from __future__ import annotations

import pytest

from app.agents.providers.request_parameters import (
    merge_request_parameters,
    validate_semantic_parameters,
)
from app.runtime.litellm_runtime import (
    anthropic_request_body,
    mapped_chat_parameters,
    validate_reasoning_effort_supported,
)


def test_reasoning_effort_rejects_unknown_value_and_conflicting_protocol_keys():
    with pytest.raises(ValueError, match="reasoning_effort"):
        validate_semantic_parameters({"reasoning_effort": "turbo"})
    with pytest.raises(ValueError, match="协议专属思考参数"):
        validate_semantic_parameters({"reasoning_effort": "high", "reasoning": {"effort": "high"}})
    validate_semantic_parameters({"reasoning": {"effort": "high"}})


def test_agent_and_call_layers_override_model_effort():
    merged = merge_request_parameters(
        {"reasoning_effort": "low"},
        {"reasoning_effort": "medium"},
        {"reasoning_effort": "high"},
        protocol="chat_completions",
    )
    assert merged == {"reasoning_effort": "high"}


def test_deepseek_chat_maps_effort_to_thinking_in_wire_parameters():
    mapped = mapped_chat_parameters(
        model="deepseek-v4.1-flash", custom_llm_provider="deepseek",
        parameters={"reasoning_effort": "xhigh", "temperature": 0.2},
    )
    assert mapped["thinking"] == {"type": "enabled"}
    assert mapped["reasoning_effort"] == "xhigh"
    assert mapped["temperature"] == 0.2


def test_anthropic_custom_model_requires_declared_capability_before_mapping():
    payload = {"model": "DeepSeek-V4.1-Flash", "messages": [{"role": "user", "content": "hi"}],
               "reasoning_effort": "high"}
    with pytest.raises(Exception, match="reasoning_effort"):
        anthropic_request_body(payload)
    body = anthropic_request_body(payload, allow_reasoning_params=True)
    assert body["thinking"]["type"] == "enabled"
    assert "reasoning_effort" not in body


def test_catalog_model_rejects_undeclared_effort_with_allowed_levels():
    with pytest.raises(ValueError, match="minimal.*可用档位"):
        validate_reasoning_effort_supported(
            model="gpt-6-luna", custom_llm_provider="openai",
            parameters={"reasoning_effort": "minimal"},
        )
    validate_reasoning_effort_supported(
        model="gpt-6-luna", custom_llm_provider="openai",
        parameters={"reasoning_effort": "max"},
    )
    # 目录未描述的自定义模型不预先收窄，交由上游判断。
    validate_reasoning_effort_supported(
        model="custom-vendor-model", custom_llm_provider="openai",
        parameters={"reasoning_effort": "minimal"},
    )
