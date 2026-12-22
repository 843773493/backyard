from __future__ import annotations

from dataclasses import replace

import pytest
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    ToolMessage,
    message_to_dict,
    messages_from_dict,
)
from langchain_core.outputs import ChatGenerationChunk
from pydantic import ValidationError

from app.agents.providers.message_content_schema import validate_content_blocks
from app.agents.providers.output_normalization import build_ai_message_content
from app.agents.providers.response_normalization import canonicalize_ai_message
from app.domain.itemized.identity.model_source import ModelSource
from app.services.mapping.itemized.provider_history import (
    reasoning_projection_rows,
    visible_text,
)
from app.services.mapping.itemized.provider_request import (
    project_ai_message_content,
    project_tool_message_content,
    project_user_message_content,
)


def _content() -> list[dict[str, object]]:
    return build_ai_message_content(
        "最终回答",
        reasoning_content="兼容推理",
        thinking_blocks=[
            {"type": "thinking", "thinking": "结构化推理"},
            {"type": "redacted_thinking", "data": "sealed"},
        ],
        reasoning_items=[
            {
                "type": "reasoning",
                "id": "rs-1",
                "status": "completed",
                "encrypted_content": "encrypted",
                "summary": [{"type": "summary_text", "text": "安全摘要"}],
            }
        ],
    )


def test_builder_writes_ordered_carrier_blocks_without_project_wrapper():
    content = build_ai_message_content(
        "回答",
        reasoning_content="先分析",
        reasoning_items=[
            {
                "type": "reasoning",
                "id": "rs-1",
                "status": "completed",
                "summary": [{"type": "summary_text", "text": "摘要"}],
            }
        ],
    )

    assert content == [
        {
            "type": "reasoning_content",
            "reasoning_content": "先分析",
        },
        {
            "type": "reasoning_items",
            "reasoning_items": [
                {
                    "type": "reasoning",
                    "id": "rs-1",
                    "status": "completed",
                    "summary": [{"type": "summary_text", "text": "摘要"}],
                }
            ],
        },
        {"type": "text", "text": "回答"},
    ]
    assert all(block.get("type") != "litellm_payload" for block in content)


def test_content_schema_preserves_carrier_order_and_unknown_provider_fields():
    content = [
        {"type": "text", "text": "先说明"},
        {"type": "reasoning_content", "reasoning_content": "再分析"},
        {
            "type": "reasoning_items",
            "reasoning_items": [
                {
                    "type": "reasoning",
                    "provider_extension": {"trace_group": "group-1"},
                }
            ],
        },
    ]

    validated = validate_content_blocks(content)

    assert validated == content
    assert validated is not content
    assert validated[2]["reasoning_items"][0]["provider_extension"] is not content[2]["reasoning_items"][0]["provider_extension"]


def test_content_schema_rejects_top_level_reasoning_carrier_fields():
    with pytest.raises((TypeError, ValueError, ValidationError)):
        validate_content_blocks(
            [{"type": "text", "text": "正文", "reasoning_content": "越界"}]
        )


def test_builder_copies_litellm_reasoning_item_without_field_allowlist():
    provider_item = {
        "type": "reasoning",
        "id": "rs-raw",
        "status": "completed",
        "content": [
            {"type": "reasoning_text", "text": "先读取配置。"},
        ],
        "summary": [
            {"type": "summary_text", "text": "已确定检查顺序。"},
        ],
        "encrypted_content": "sealed",
        "provider_extension": {"trace_group": "reasoning-1"},
    }

    content = build_ai_message_content(
        "完成",
        reasoning_items=[provider_item],
    )

    assert content[0]["type"] == "reasoning_items"
    assert content[0]["reasoning_items"][0] == provider_item
    assert content[0]["reasoning_items"][0] is not provider_item
    assert (
        content[0]["reasoning_items"][0]["provider_extension"]
        is not provider_item["provider_extension"]
    )

    provider_item["provider_extension"]["trace_group"] = "changed-after-copy"
    assert (
        content[0]["reasoning_items"][0]["provider_extension"]["trace_group"]
        == "reasoning-1"
    )


def test_canonicalizer_keeps_ordered_carrier_content_before_persistence():
    message = AIMessage(
        content=[
            {
                "type": "reasoning_items",
                "reasoning_items": [
                    {
                        "type": "reasoning",
                        "content": [{"type": "reasoning_text", "text": "先分析"}],
                    }
                ],
            },
            {"type": "text", "text": "最终回答"},
        ]
    )

    canonical = canonicalize_ai_message(message, source_provider="backup_1")

    assert canonical.content == [
        {
            "type": "reasoning_items",
            "reasoning_items": [
                {
                    "type": "reasoning",
                    "content": [{"type": "reasoning_text", "text": "先分析"}],
                }
            ],
        },
        {"type": "text", "text": "最终回答"},
    ]


@pytest.mark.parametrize("block", [
    {"type": "text", "text": "相同正文"},
    {"type": "thinking", "thinking": "相同推理", "signature": "同一签名"},
    {"type": "redacted_thinking", "data": "同一密文"},
    {"type": "reasoning_content", "reasoning_content": "相同推理"},
])
def test_canonicalizer_preserves_independent_equal_blocks(block: dict[str, object]) -> None:
    middle: dict[str, object] = {"type": "text", "text": "中间内容"} if block["type"] != "text" else {
        "type": "reasoning_content", "reasoning_content": "中间推理",
    }
    content: list[str | dict[str, object]] = [block, middle, dict(block)]
    message = AIMessage(content=content)
    canonical = canonicalize_ai_message(message)
    assert canonical.content == content
    assert message.content == content
    assert canonical.content[0] is not message.content[0]


@pytest.mark.parametrize("provider_id", [None, "reasoning-1"])
def test_canonicalizer_merges_reasoning_items_only_by_provider_identity(provider_id: str | None) -> None:
    item: dict[str, object] = {"type": "reasoning", "summary": [{"type": "summary_text", "text": "同文摘要"}]}
    if provider_id is not None:
        item["id"] = provider_id
    content: list[str | dict[str, object]] = [{"type": "reasoning_items", "reasoning_items": [item]} for _ in range(2)]
    canonical = canonicalize_ai_message(AIMessage(content=content))
    assert canonical.content == [{"type": "reasoning_items", "reasoning_items": [item] if provider_id else [item, item]}]


def test_build_content_does_not_duplicate_carrier_already_present_in_content():
    content = build_ai_message_content(
        [
            {"type": "text", "text": "正文前"},
            {"type": "reasoning_content", "reasoning_content": "已在正文序列"},
            {"type": "text", "text": "正文后"},
        ],
        reasoning_content="独立字段重复值",
    )

    assert [block["type"] for block in content] == [
        "text",
        "reasoning_content",
        "text",
    ]
    assert content[1]["reasoning_content"] == "已在正文序列"


@pytest.fixture
def model_source() -> ModelSource:
    return ModelSource(gateway_id="gateway-a", workspace_id="workspace-a", provider_id="backup_4",
                       model_id="main", protocol="responses", endpoint="https://example.com/v1",
                       model="test-model", authentication="env:MODEL_KEY")


def test_projection_keeps_encrypted_reasoning_only_for_same_model_source(model_source: ModelSource):
    content = build_ai_message_content(
        "最终回答",
        reasoning_items=[
            {
                "type": "reasoning",
                "id": "rs-1",
                "status": "completed",
                "encrypted_content": "encrypted",
                "summary": [{"type": "summary_text", "text": "安全摘要"}],
            }
        ],
    )
    original = repr(content)

    same = project_ai_message_content(
        content,
        target_source=model_source,
        target_capabilities={"reasoning_items", "encrypted_reasoning_replay"},
        response_metadata={"model_source": model_source.to_dict()},
    )
    assert same["content"] == [{"type": "text", "text": "最终回答"}]
    assert same["reasoning_items"] == [
        {
            "type": "reasoning",
            "encrypted_content": "encrypted",
            "summary": [{"type": "summary_text", "text": "安全摘要"}],
        }
    ]

    other = project_ai_message_content(
        content,
        target_source=replace(model_source, provider_id="backup_2"),
        target_capabilities={"reasoning_items", "reasoning_summary"},
        response_metadata={"model_source": model_source.to_dict()},
    )
    assert other["reasoning_items"] == [
        {
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "安全摘要"}],
        }
    ]
    assert repr(content) == original


def test_projection_removes_stream_runtime_fields_from_visible_blocks():
    projection = project_ai_message_content(
        [
            {
                "type": "text",
                "text": "回答",
                "id": "part_text",
                "index": 1,
                "extras": {"provider_part_id": "text-1"},
            }
        ],
        target_source=None,
        target_capabilities=set(),
    )

    assert projection["content"] == [{"type": "text", "text": "回答"}]


def test_reasoning_projection_contains_summary_and_encrypted_metadata_only():
    rows = reasoning_projection_rows(_content())
    assert [row["kind"] for row in rows] == ["reasoning"]
    assert rows[0]["content_block_index"] == 0
    assert rows[0]["carrier_type"] == (
        "reasoning_content+thinking+redacted_thinking+reasoning_items"
    )
    assert rows[0]["summary_text"] == "安全摘要"
    assert rows[0]["encrypted_length"] == len("sealed") + len("encrypted")
    assert "encrypted_content" not in rows[0]


def test_stream_runtime_fields_are_removed_and_provider_item_is_restored():
    message = AIMessage(
        content=[
            {
                "type": "reasoning",
                "reasoning": "先分析",
                "id": "part_abc",
                "index": 0,
                "extras": {
                    "provider_part_id": "rs-1",
                    "response_item": {
                        "type": "reasoning",
                        "id": "rs-1",
                        "status": "completed",
                        "encrypted_content": "encrypted",
                    },
                },
            },
            {"type": "text", "text": "完成", "id": "part_def", "index": 1},
        ],
    )

    canonical = canonicalize_ai_message(message, source_provider="backup_4")
    assert canonical.content == [
        {
            "type": "reasoning_items",
            "reasoning_items": [
                {
                    "type": "reasoning",
                    "id": "rs-1",
                    "status": "completed",
                    "encrypted_content": "encrypted",
                }
            ],
        },
        {"type": "text", "text": "完成"},
    ]
    assert "reasoning_content" not in canonical.additional_kwargs
    assert "thinking_blocks" not in canonical.additional_kwargs
    assert canonical.response_metadata["content_part_refs"] == [
        {"id": "part_abc", "index": 0, "type": "reasoning"},
        {"id": "part_def", "index": 1, "type": "text"},
    ]
    assert canonicalize_ai_message(canonical) == canonical
    assert message.response_metadata == {}


def test_direct_thinking_blocks_are_preserved_once():
    message = AIMessage(
        content=[
            {"type": "thinking", "thinking": "结构化分析"},
            {"type": "redacted_thinking", "data": "sealed"},
            {"type": "text", "text": "完成"},
        ]
    )

    canonical = canonicalize_ai_message(message, source_provider="anthropic-test")

    assert canonical.content == message.content


def test_stream_thinking_block_stays_a_direct_litellm_block():
    message = AIMessage(
        content=[
            {
                "type": "thinking",
                "thinking": "流式思考",
                "signature": "sig-stream",
            }
        ]
    )

    canonical = canonicalize_ai_message(message, source_provider="anthropic-test")

    assert canonical.content == [
        {
            "type": "thinking",
            "thinking": "流式思考",
            "signature": "sig-stream",
        }
    ]


@pytest.mark.parametrize("block_type", ["thinking", "redacted_thinking"])
def test_stream_finalization_preserves_native_thinking_identity(block_type: str, direct_proxy_routes) -> None:
    from langchain_core.messages import message_chunk_to_message

    from app.agents.providers.litellm_chat import BackyardLiteLLMChatModel
    from app.agents.providers.litellm_stream_types import _StreamPartState

    original = {
        "type": block_type, "id": "native-thinking-identity",
        "provider_extension": {"trace_group": "native-source"},
        **({"thinking": "原始推理", "signature": "original-signature"} if block_type == "thinking" else {"data": "sealed-native-data"}),
    }
    model = BackyardLiteLLMChatModel(model="openai/test-model", api_key="test-key", proxy_routes=direct_proxy_routes)
    chunk, = model._delta_to_message_chunks({"thinking_blocks": [original]}, part_state=_StreamPartState())
    message = message_chunk_to_message(chunk)
    assert isinstance(message, AIMessage)
    canonical = canonicalize_ai_message(message)
    assert canonical.content == [original]
    assert canonical.content[0] is not original
    assert original["id"] == "native-thinking-identity"


def test_checkpoint_roundtrip_preserves_direct_content_and_tool_contract():
    assistant = AIMessage(
        content=_content(),
        tool_calls=[{"name": "inspect_fixture", "args": {"turn": 1}, "id": "call-1"}],
    )
    tool = ToolMessage(content="ok", tool_call_id="call-1")

    restored = messages_from_dict(
        [message_to_dict(assistant), message_to_dict(tool)]
    )
    assert restored[0].content == assistant.content
    assert restored[0].tool_calls == assistant.tool_calls
    assert restored[1].tool_call_id == "call-1"


def test_visible_text_ignores_reasoning_and_encrypted_content():
    assert visible_text(_content()) == "最终回答"


def test_user_projection_strips_canonical_metadata_and_keeps_source_immutable():
    content = [
        {"type": "text", "text": "请查看"},
        {
            "type": "text",
            "text": "<attachment path='a.png'>",
            "metadata": {
                "origin": "generated",
                "kind": "attachment_manifest",
                "file_id": "a.png",
            },
        },
        {
            "type": "image_url",
            "image_url": {"url": "data:image/webp;base64,preview"},
            "metadata": {"origin": "generated", "kind": "attachment_preview"},
        },
    ]

    projected = project_user_message_content(
        content,
        target_format="chat_completions",
        image_input=True,
    )

    assert projected["content"] == [
        {"type": "text", "text": "请查看"},
        {"type": "text", "text": "<attachment path='a.png'>"},
        {
            "type": "image_url",
            "image_url": {"url": "data:image/webp;base64,preview"},
        },
    ]
    assert "metadata" not in projected["content"][0]
    assert "metadata" not in projected["content"][1]
    assert "metadata" not in projected["content"][2]
    assert content[2]["metadata"]["kind"] == "attachment_preview"


def test_user_projection_supports_responses_and_reports_unsupported_image():
    content = [
        {"type": "text", "text": "看图"},
        {
            "type": "image_url",
            "image_url": {"url": "data:image/webp;base64,preview"},
        },
    ]

    responses = project_user_message_content(
        content,
        target_format="responses",
        image_input=True,
    )
    text_only = project_user_message_content(
        content,
        target_format="chat_completions",
        image_input=False,
    )

    assert responses["content"][0] == {"type": "input_text", "text": "看图"}
    assert responses["content"][1] == {
        "type": "input_image",
        "image_url": "data:image/webp;base64,preview",
    }
    assert text_only["content"] == [{"type": "text", "text": "看图"}]
    assert text_only["diagnostics"][0]["status"] == "not_sent"


def test_user_projection_reports_unknown_block_without_json_dumping_it():
    projected = project_user_message_content(
        [
            {"type": "text", "text": "保留路径"},
            {"type": "vendor_document", "payload": {"pages": 80}},
        ],
        target_format="chat_completions",
        image_input=True,
    )

    assert projected["content"] == [{"type": "text", "text": "保留路径"}]
    assert projected["diagnostics"] == [
        {
            "block_index": 1,
            "block_type": "vendor_document",
            "status": "projection_failed",
            "detail": "目标 provider 未定义用户 block 类型: vendor_document",
        }
    ]


def test_user_projection_does_not_emit_anthropic_native_image_source_block():
    projected = project_user_message_content(
        [
            {"type": "text", "text": "看图"},
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/webp",
                    "data": "preview",
                },
            },
        ],
        target_format="chat_completions",
        image_input=True,
    )

    assert projected["content"] == [{"type": "text", "text": "看图"}]
    assert projected["diagnostics"] == [
        {
            "block_index": 1,
            "block_type": "image",
            "status": "projection_failed",
            "detail": (
                "应用层不接受 provider 原生 image/source block；"
                "canonical 用户图片必须使用 image_url 形状"
            ),
        }
    ]


def test_tool_projection_keeps_image_when_provider_supports_vision():
    content = [
        {"type": "text", "text": "读取完成"},
        {"type": "image", "base64": "eA==", "mime_type": "image/png"},
    ]

    projected = project_tool_message_content(
        content,
        image_input=True,
        path="verification.png",
    )

    assert projected["content"] == content
    assert projected["diagnostics"] == []


def test_tool_projection_replaces_image_with_text_placeholder():
    content = [
        {"type": "text", "text": "读取完成"},
        {"type": "image", "base64": "eA==", "mime_type": "image/png"},
    ]

    projected = project_tool_message_content(
        content,
        image_input=False,
        path="verification.png",
    )

    assert projected["content"][0] == {"type": "text", "text": "读取完成"}
    assert projected["content"][1]["type"] == "text"
    assert "1 个图片媒体" in projected["content"][1]["text"]
    assert "verification.png" in projected["content"][1]["text"]
    assert projected["diagnostics"] == [
        {
            "block_index": 1,
            "block_type": "image",
            "status": "not_sent",
            "detail": "目标 provider 未声明 image_input 能力",
        }
    ]
    assert content[1]["base64"] == "eA=="


def test_tool_projection_returns_string_content_unchanged():
    projected = project_tool_message_content(
        "纯文本结果",
        image_input=False,
    )

    assert projected["content"] == "纯文本结果"
    assert projected["diagnostics"] == []


def test_tool_projection_keeps_non_mapping_entries():
    content = [
        "裸字符串",
        {"type": "image", "base64": "eA==", "mime_type": "image/png"},
    ]

    projected = project_tool_message_content(content, image_input=False)

    assert projected["content"][0] == "裸字符串"
    assert projected["content"][1]["type"] == "text"


def test_streaming_invoke_canonicalizes_langchain_cache_merge(monkeypatch, direct_proxy_routes):
    from app.agents.providers.litellm_chat import BackyardLiteLLMChatModel

    model = BackyardLiteLLMChatModel(
        model="openai/test-model",
        api_key="test-key",
        api_base="https://example.com/v1",
        provider_id="backup_1",
        streaming=True,
        invocation_purpose="tool_test",
        proxy_routes=direct_proxy_routes,
    )

    def fake_stream(self, messages, stop=None, run_manager=None, **kwargs):
        del messages, stop, run_manager, kwargs
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content=[
                    {
                        "type": "reasoning_content",
                        "reasoning_content": "先分析",
                    }
                ]
            )
        )
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=[{"type": "text", "text": "完成"}])
        )

    monkeypatch.setattr(BackyardLiteLLMChatModel, "_stream", fake_stream)
    response = model.invoke("开始")

    assert response.content == [
        {"type": "reasoning_content", "reasoning_content": "先分析"},
        {"type": "text", "text": "完成"},
    ]
