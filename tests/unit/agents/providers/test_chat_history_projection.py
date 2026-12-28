"""BackyardLiteLLMChatModel 单元测试。

重点验证：
- `_convert_messages_to_dicts` 把 AIMessage.content 中的结构化 reasoning 块
  从 Chat Completions 正文中剥离；启用 capability 时提升为 reasoning_content。
- 不带 reasoning 块的 AIMessage 行为不变。
"""
from __future__ import annotations

import pytest
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    message_chunk_to_message,
)

from app.agents.providers.chat_history_projection import normalize_chat_history_content
from app.agents.providers.litellm_chat import BackyardLiteLLMChatModel, _StreamPartState
from app.runtime.network_proxy import ProxyRoutes


@pytest.fixture
def model() -> BackyardLiteLLMChatModel:
    """构造一个不发起任何网络调用的 LiteLLM 包装实例。"""
    return BackyardLiteLLMChatModel(
        model="openai/fixture-chat",
        api_key="test-key",
        api_base="https://provider.invalid/v1",
        proxy_routes=ProxyRoutes(()),
    )


@pytest.fixture
def reasoning_replay_model() -> BackyardLiteLLMChatModel:
    """构造启用 Chat Completions reasoning_content 回放的模型。"""
    return BackyardLiteLLMChatModel(
        model="openai/fixture-chat",
        api_key="test-key",
        api_base="https://provider.invalid/v1",
        reasoning_content_replay=True,
        proxy_routes=ProxyRoutes(()),
    )


def test_convert_messages_to_dicts_passthrough_when_no_reasoning_blocks(
    model: BackyardLiteLLMChatModel,
):
    messages = [
        SystemMessage(content="你是助手"),
        HumanMessage(content="hi"),
        AIMessage(content="hello"),
    ]
    dicts = model._convert_messages_to_dicts(messages)
    # role 必须是 OpenAI 标准（user/assistant/system/tool），不是 LangChain
    # 风格（human/ai），这样下游（包括 LangGraph 历史回环）直接拿到合规 dict。
    assert dicts[0] == {"role": "system", "content": "你是助手"}
    assert dicts[1] == {"role": "user", "content": "hi"}
    assert dicts[2] == {"role": "assistant", "content": "hello"}


def test_convert_messages_to_dicts_strips_responses_api_reasoning_block(
    model: BackyardLiteLLMChatModel,
):
    """Responses reasoning 摘要投影为可见摘要，原始 reasoning 块不进入正文。"""
    ai = AIMessage(
        content=[
            {
                "type": "reasoning",
                "id": "rs_abc",
                "summary": [{"type": "summary_text", "text": "思考片段1"}],
            },
            {"type": "text", "text": "最终回答"},
        ]
    )
    dicts = model._convert_messages_to_dicts([ai])
    assert len(dicts) == 1
    content = dicts[0]["content"]
    # content 仍然是 list 形式（用于下游其它组件识别），但 reasoning 块被移除
    assert isinstance(content, list)
    assert not any(b.get("type") == "reasoning" for b in content)
    texts = [b["text"] for b in content if b.get("type") == "text"]
    assert texts == ["思考片段1", "最终回答"]


def test_convert_messages_to_dicts_strips_multiple_reasoning_summaries(
    model: BackyardLiteLLMChatModel,
):
    """多个 summary 项合并为一份摘要，排在最终回答之前。"""
    ai = AIMessage(
        content=[
            {
                "type": "reasoning",
                "summary": [
                    {"type": "summary_text", "text": "片段A"},
                    {"type": "summary_text", "text": "片段B"},
                ],
            },
            {"type": "text", "text": "回答"},
        ]
    )
    dicts = model._convert_messages_to_dicts([ai])
    content = dicts[0]["content"]
    texts = [b["text"] for b in content if b.get("type") == "text"]
    assert texts == ["片段A片段B", "回答"]


def test_convert_messages_to_dicts_replays_reasoning_content_when_enabled(
    reasoning_replay_model: BackyardLiteLLMChatModel,
):
    ai = AIMessage(
        content=[
            {"type": "reasoning", "reasoning": "先分析问题。"},
            {"type": "text", "text": "最终回答"},
        ]
    )

    message = reasoning_replay_model._convert_messages_to_dicts([ai])[0]

    assert message == {
        "role": "assistant",
        "content": [{"type": "text", "text": "最终回答"}],
        "reasoning_content": "先分析问题。",
    }


def test_convert_messages_to_dicts_replays_reasoning_summary_when_enabled(
    reasoning_replay_model: BackyardLiteLLMChatModel,
):
    ai = AIMessage(
        content=[
            {
                "type": "reasoning",
                "summary": [
                    {"type": "summary_text", "text": "片段A"},
                    {"type": "summary_text", "text": "片段B"},
                ],
            },
            {"type": "text", "text": "回答"},
        ]
    )

    message = reasoning_replay_model._convert_messages_to_dicts([ai])[0]

    assert message["reasoning_content"] == "片段A片段B"


def test_convert_messages_to_dicts_returns_empty_content_when_only_reasoning(
    model: BackyardLiteLLMChatModel,
):
    """只有 reasoning 摘要时，纯文本模型仍收到摘要正文。"""
    ai = AIMessage(
        content=[
            {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "只有思考"}],
            },
        ]
    )
    dicts = model._convert_messages_to_dicts([ai])
    content = dicts[0]["content"]
    assert content == [{"type": "text", "text": "只有思考"}]


def test_normalize_history_content_returns_original_when_not_list():
    """非 list 类型的 content 应原样返回。"""
    assert normalize_chat_history_content("plain string") == "plain string"
    assert normalize_chat_history_content(None) is None
    assert normalize_chat_history_content(42) == 42


def test_normalize_history_content_returns_original_for_standard_text_blocks():
    """标准 text 块不需要转换时应原样返回（保持原引用）。"""
    original = [
        {"type": "text", "text": "a"},
    ]
    result = normalize_chat_history_content(original)
    assert result is original


def test_normalize_history_content_normalizes_output_text_without_reasoning():
    """output_text 不应透传给 Chat Completions 历史消息。"""
    original = [
        {"type": "text", "text": "a"},
        {"type": "output_text", "text": "b"},
    ]
    result = normalize_chat_history_content(original)
    assert result == [
        {"type": "text", "text": "a"},
        {"type": "text", "text": "b"},
    ]


def test_normalize_history_content_drops_repeated_reasoning_block_type():
    """流式合并产生重复 type 时，内部 reasoning 仍不得发送给上游。"""
    result = normalize_chat_history_content(
        [
            {"type": "reasoningreasoningreasoning", "summary": []},
            {"type": "text", "text": "最终回答"},
        ]
    )

    assert result == [{"type": "text", "text": "最终回答"}]


def test_stream_parses_reasoning_content_from_delta(
    model: BackyardLiteLLMChatModel,
):
    """流式响应中 delta.reasoning_content 应解析为同名 carrier。"""

    chunks = model._convert_stream_response_chunk(
        {
            "choices": [
                {
                    "delta": {
                        "reasoning_content": "这是思考过程",
                    }
                }
            ]
        },
        first_chunk_yielded=False,
        part_state=_StreamPartState(),
    )

    assert len(chunks) == 1
    assert chunks[0].message.additional_kwargs == {}
    block = chunks[0].message.content[0]
    assert block["type"] == "reasoning_content"
    assert block["reasoning_content"] == "这是思考过程"
    assert block["id"].startswith("part_")
    assert block["index"] == 0


def test_stream_parses_reasoning_content_from_model_extra(
    model: BackyardLiteLLMChatModel,
):
    """流式响应中 delta.model_extra.reasoning_content 应解析为 carrier。"""

    chunks = model._convert_stream_response_chunk(
        {
            "choices": [
                {
                    "delta": {
                        "model_extra": {
                            "reasoning_content": "通过 model_extra 的思考",
                        },
                    }
                }
            ]
        },
        first_chunk_yielded=False,
        part_state=_StreamPartState(),
    )

    assert len(chunks) == 1
    assert chunks[0].message.additional_kwargs == {}
    block = chunks[0].message.content[0]
    assert block["type"] == "reasoning_content"
    assert block["reasoning_content"] == "通过 model_extra 的思考"
    assert block["id"].startswith("part_")
    assert block["index"] == 0


def test_stream_deduplicates_reasoning_content_and_thinking_aliases(
    model: BackyardLiteLLMChatModel,
):
    """同一思考增量的 Chat Completions 两种 carrier 只能形成一个 part。"""
    part_state = _StreamPartState()
    blocks: list[dict[str, object]] = []
    for delta in (
        {"reasoning_content": "片段A"},
        {
            "thinking_blocks": [
                {
                    "type": "thinking",
                    "thinking": "片段A",
                    "signature": "duplicate-alias",
                }
            ]
        },
        {"reasoning_content": "片段B"},
        {
            "thinking_blocks": [
                {
                    "type": "thinking",
                    "thinking": "片段B",
                    "signature": "duplicate-alias",
                }
            ]
        },
    ):
        for chunk in model._delta_to_message_chunks(
            delta,
            part_state=part_state,
        ):
            content = chunk.content
            if isinstance(content, list):
                blocks.extend(
                    block for block in content if isinstance(block, dict)
                )

    assert [block["type"] for block in blocks] == [
        "reasoning_content",
        "reasoning_content",
    ]
    assert [block["reasoning_content"] for block in blocks] == ["片段A", "片段B"]
    assert blocks[0]["id"] == blocks[1]["id"]


def test_stream_keeps_distinct_reasoning_content_and_thinking_blocks(
    model: BackyardLiteLLMChatModel,
):
    """正文不同的两个思考 carrier 仍然是两个有序 part。"""
    part_state = _StreamPartState()
    chunks = model._delta_to_message_chunks(
        {
            "reasoning_content": "内部推理",
            "thinking_blocks": [
                {
                    "type": "thinking",
                    "thinking": "带签名的独立思考",
                    "signature": "signature",
                }
            ],
        },
        part_state=part_state,
    )

    assert len(chunks) == 2
    assert [chunk.content[0]["type"] for chunk in chunks] == [
        "reasoning_content",
        "thinking",
    ]
    assert chunks[0].content[0]["id"] != chunks[1].content[0]["id"]


def test_stream_parses_litellm_thinking_blocks_and_reasoning_items(
    model: BackyardLiteLLMChatModel,
):
    chunks = model._convert_stream_response_chunk(
        {
            "choices": [
                {
                    "delta": {
                        "thinking_blocks": [
                            {
                                "type": "thinking",
                                "thinking": "流式思考",
                                "signature": "sig-stream",
                            }
                        ],
                        "reasoning_items": [
                            {
                                "type": "reasoning",
                                "id": "rs-stream",
                                "encrypted_content": "enc-stream",
                                "summary": [],
                            }
                        ],
                    }
                }
            ]
        },
        first_chunk_yielded=False,
        part_state=_StreamPartState(),
    )

    assert len(chunks) == 2
    thinking = chunks[0].message.content[0]
    item = chunks[1].message.content[0]
    assert thinking["type"] == "thinking"
    assert thinking["thinking"] == "流式思考"
    assert thinking["signature"] == "sig-stream"
    assert thinking["id"].startswith("part_")
    assert thinking["index"] == 0
    assert item["type"] == "reasoning_items"
    assert item["reasoning_items"] == [
        {
            "type": "reasoning",
            "id": "rs-stream",
            "encrypted_content": "enc-stream",
            "summary": [],
        }
    ]
    assert item["id"].startswith("part_")
    assert item["index"] == 1


def test_reasoning_item_without_provider_id_gets_stable_local_key(
    model: BackyardLiteLLMChatModel,
):
    part_state = _StreamPartState()
    first = model._delta_to_message_chunks(
        {
            "reasoning_items": [{"type": "reasoning", "summary": [{"text": "A"}]}]
        },
        part_state=part_state,
    )[0].content[0]
    second = model._delta_to_message_chunks(
        {
            "reasoning_items": [{"type": "reasoning", "summary": [{"text": "B"}]}]
        },
        part_state=part_state,
    )[0].content[0]

    assert first["reasoning_items"][0]["id"] == second["reasoning_items"][0]["id"]
    assert first["reasoning_items"][0]["id"] == "reasoning-item:0"


def test_parsed_tool_arguments_are_stable_across_restart(model: BackyardLiteLLMChatModel):
    # 热调用沿用模型给出的顺序，冷读时工具对象已随 canonical 记录排序。
    warm = {"path": "记录.json", "content": {"z": ["二", "一"], "a": True}}
    cold = {"content": {"a": True, "z": ["二", "一"]}, "path": "记录.json"}
    for arguments in (warm, cold):
        assistant = AIMessage(content="", tool_calls=[{"name": "write_file", "args": arguments, "id": "write-1"}])
        message, = model._convert_messages_to_dicts([assistant])
        assert message["tool_calls"][0]["function"]["arguments"] == (
            '{"content": {"a": true, "z": ["二", "一"]}, "path": "记录.json"}'
        )


def test_wire_tool_arguments_keep_original_string(model: BackyardLiteLLMChatModel):
    raw = '{ "path": "记录.json", "content": { "z": 1, "a": 2 } }'
    tool = {"id": "write-1", "type": "function", "function": {"name": "write_file", "arguments": raw}}
    message, = model._convert_messages_to_dicts([{"role": "assistant", "content": "", "tool_calls": [tool]}])
    assert message["tool_calls"][0]["function"]["arguments"] == raw


def test_split_tool_arguments_merge_into_one_structured_call(
    model: BackyardLiteLLMChatModel,
):
    part_state = _StreamPartState()
    first = model._delta_to_message_chunks(
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call-split",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"file_path":',
                    },
                }
            ]
        },
        part_state=part_state,
    )[0]
    second = model._delta_to_message_chunks(
        {
            "tool_calls": [
                {
                    "index": 0,
                    "function": {"arguments": '"src/main.py"}'},
                }
            ]
        },
        part_state=part_state,
    )[0]

    message = message_chunk_to_message(first + second)

    assert isinstance(message, AIMessage)
    assert message.tool_calls == [
        {
            "name": "read_file",
            "args": {"file_path": "src/main.py"},
            "id": "call-split",
            "type": "tool_call",
        }
    ]


def test_streamed_plain_text_chunks_concatenate_without_injected_newlines(
    model: BackyardLiteLLMChatModel,
):
    part_state = _StreamPartState()
    first = model._delta_to_message_chunks(
        {"content": "AG"}, part_state=part_state
    )[0]
    second = model._delta_to_message_chunks(
        {"content": "ENT_END"}, part_state=part_state
    )[0]

    message = message_chunk_to_message(first + second)

    assert len(message.content) == 1
    assert message.content[0]["text"] == "AGENT_END"
    assert message.content[0]["id"].startswith("part_")
    assert message.content[0]["index"] == 0


def test_reasoning_deltas_merge_as_adjacent_carrier_blocks(
    model: BackyardLiteLLMChatModel,
):
    part_state = _StreamPartState()
    first = model._delta_to_message_chunks(
        {"reasoning_content": "先分析"},
        part_state=part_state,
    )[0]
    second = model._delta_to_message_chunks(
        {"reasoning_content": "再决定"},
        part_state=part_state,
    )[0]

    message = message_chunk_to_message(first + second)
    assert len(message.content) == 1
    assert message.content[0]["type"] == "reasoning_content"
    assert message.content[0]["reasoning_content"] == "先分析再决定"
    assert message.content[0]["id"].startswith("part_")
    assert message.content[0]["index"] == 0


def test_reasoning_text_and_post_tool_reasoning_use_distinct_parts(
    model: BackyardLiteLLMChatModel,
):
    part_state = _StreamPartState()
    reasoning = model._delta_to_message_chunks(
        {"reasoning_content": "分析"},
        part_state=part_state,
    )[0]
    text = model._delta_to_message_chunks(
        {"content": "先说明"},
        part_state=part_state,
    )[0]
    model._delta_to_message_chunks(
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_1",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ]
        },
        part_state=part_state,
    )
    after_tool = model._delta_to_message_chunks(
        {"reasoning_content": "工具后分析"},
        part_state=part_state,
    )[0]

    blocks = [reasoning.content[0], text.content[0], after_tool.content[0]]
    assert [block["type"] for block in blocks] == [
        "reasoning_content",
        "text",
        "reasoning_content",
    ]
    assert [block.get("reasoning_content") for block in blocks] == [
        "分析",
        None,
        "工具后分析",
    ]


def test_concurrent_model_streams_do_not_share_part_state(
    model: BackyardLiteLLMChatModel,
):
    first_stream = _StreamPartState()
    second_stream = _StreamPartState()

    first = model._delta_to_message_chunks(
        {"content": "A"},
        part_state=first_stream,
    )[0].content[0]
    second = model._delta_to_message_chunks(
        {"content": "B"},
        part_state=second_stream,
    )[0].content[0]

    assert first["index"] == second["index"] == 0
    assert first["id"] != second["id"]


def test_stream_usage_maps_litellm_cached_tokens_to_langchain_metadata(
    model: BackyardLiteLLMChatModel,
):
    chunks = model._convert_stream_response_chunk(
        {
            "choices": [{"delta": {}}],
            "usage": {
                "prompt_tokens": 3477,
                "completion_tokens": 84,
                "total_tokens": 3561,
                "prompt_tokens_details": {"cached_tokens": 3456},
            },
        },
        first_chunk_yielded=True,
        part_state=_StreamPartState(),
    )

    assert len(chunks) == 1
    assert chunks[0].message.usage_metadata == {
        "input_tokens": 3477,
        "output_tokens": 84,
        "total_tokens": 3561,
        "input_token_details": {"cache_read": 3456},
    }


def test_stream_usage_accepts_provider_cache_hit_fallback_field(
    model: BackyardLiteLLMChatModel,
):
    chunks = model._convert_stream_response_chunk(
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "total_tokens": 105,
                "prompt_cache_hit_tokens": 80,
            },
        },
        first_chunk_yielded=True,
        part_state=_StreamPartState(),
    )

    assert chunks[0].message.usage_metadata == {
        "input_tokens": 100,
        "output_tokens": 5,
        "total_tokens": 105,
        "input_token_details": {"cache_read": 80},
    }


def test_split_malformed_arguments_become_invalid_structured_call(
    model: BackyardLiteLLMChatModel,
):
    part_state = _StreamPartState()
    first = model._delta_to_message_chunks(
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call-broken-split",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"file_path":',
                    },
                }
            ]
        },
        part_state=part_state,
    )[0]
    second = model._delta_to_message_chunks(
        {
            "tool_calls": [
                {
                    "index": 0,
                    "function": {"arguments": "broken}"},
                }
            ]
        },
        part_state=part_state,
    )[0]

    message = message_chunk_to_message(first + second)

    assert isinstance(message, AIMessage)
    assert message.tool_calls == []
    assert message.invalid_tool_calls[0]["id"] == "call-broken-split"
    assert message.invalid_tool_calls[0]["name"] == "read_file"


def test_malformed_tool_call_and_error_result_remain_paired_in_model_history(
    model: BackyardLiteLLMChatModel,
):
    raw_tool_call = {
        "id": "call-invalid-history",
        "type": "function",
        "function": {
            "name": "read_file",
            "arguments": '{"file_path": broken}',
        },
    }
    assistant = AIMessage(
        content="",
        additional_kwargs={"tool_calls": [raw_tool_call]},
    )
    error = ToolMessage(
        content="参数不是合法 JSON，请修正后重试。",
        name="read_file",
        tool_call_id="call-invalid-history",
        status="error",
    )

    history = model._convert_messages_to_dicts([assistant, error])

    assert history == [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [raw_tool_call],
        },
        {
            "role": "tool",
            "content": "参数不是合法 JSON，请修正后重试。",
            "tool_call_id": "call-invalid-history",
            "name": "read_file",
        },
    ]
