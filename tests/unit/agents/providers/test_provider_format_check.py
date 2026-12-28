from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk

from app.agents.providers._format_check import (
    ALL_CHECKS,
    check_chunks,
    check_chunks_are_aimessage_chunks,
    check_content_blocks_are_standard,
    check_final_content_preserves_provider_content,
    check_history_messages_accepted,
    check_no_private_stream_markers,
    check_stream_merges_without_private_marker_noise,
    check_tool_call_arguments_complete,
    check_tool_call_chunks_have_required_fields,
)
from app.agents.providers.litellm_chat import BackyardLiteLLMChatModel
from app.runtime.network_proxy import ProxyRoutes


def _chunk(
    content: object = "",
    *,
    additional_kwargs: dict[str, object] | None = None,
    tool_call_chunks: list[dict] | None = None,
) -> ChatGenerationChunk:
    return ChatGenerationChunk(
        message=AIMessageChunk(
            content=content,
            additional_kwargs=additional_kwargs or {},
            tool_call_chunks=tool_call_chunks or [],
        )
    )


@pytest.fixture
def litellm_chat_provider() -> BackyardLiteLLMChatModel:
    return BackyardLiteLLMChatModel(
        model="openai/fixture-chat",
        api_key="test-key",
        api_base="https://example.com/v1",
        proxy_routes=ProxyRoutes(()),
    )


def test_chunks_must_be_aimessage_chunks_passes():
    assert check_chunks_are_aimessage_chunks([_chunk("hi")]).passed


def test_chunks_must_be_aimessage_chunks_fails_on_raw_object():
    class FakeChunk:
        pass

    item = check_chunks_are_aimessage_chunks([FakeChunk()])  # type: ignore[list-item]

    assert not item.passed
    assert "0" in item.detail


def test_private_stream_markers_are_rejected():
    item = check_no_private_stream_markers(
        [_chunk("hi", additional_kwargs={"kind": "reasoning", "phase": "delta"})]
    )

    assert not item.passed
    assert "kind/phase" in item.name


def test_standard_reasoning_and_text_blocks_pass():
    chunks = [
        _chunk([{"type": "reasoning", "reasoning": "思考"}]),
        _chunk([{"type": "text", "text": "回答"}]),
    ]

    assert check_content_blocks_are_standard(chunks).passed


def test_direct_responses_reasoning_item_passes():
    chunks = [
        _chunk(
            [
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "status": "completed",
                    "content": [
                        {"type": "reasoning_text", "text": "思考"}
                    ],
                    "summary": [],
                    "encrypted_content": "sealed",
                },
                {"type": "text", "text": "回答"},
            ]
        )
    ]

    assert check_content_blocks_are_standard(chunks).passed


def test_invalid_content_block_fails():
    item = check_content_blocks_are_standard(
        [_chunk([{"type": "unsupported", "text": "思考"}])]
    )

    assert not item.passed
    assert "unsupported" in item.detail


def test_chunk_merge_has_no_private_marker_noise():
    chunks = [
        _chunk([{"type": "reasoning", "reasoning": "A"}]),
        _chunk([{"type": "reasoning", "reasoning": "B"}]),
        _chunk([{"type": "text", "text": "C"}]),
    ]

    assert check_stream_merges_without_private_marker_noise(chunks).passed


@pytest.mark.parametrize("text", ["重复正文", "正文"])
def test_final_content_keeps_equal_text_parts_separated_by_reasoning(text: str) -> None:
    chunks = [
        _chunk([{"type": "text", "text": text, "id": "part_first", "index": 0}]),
        _chunk([{"type": "reasoning_content", "reasoning_content": "中间分析", "id": "part_reasoning", "index": 1}]),
        _chunk([{"type": "text", "text": text, "id": "part_last", "index": 2}]),
    ]
    assert check_final_content_preserves_provider_content(chunks).passed


def test_final_content_reports_invalid_carrier_instead_of_aborting_checks() -> None:
    chunks = [_chunk([{"type": "reasoning_content", "reasoning_content": 12}])]
    result = check_final_content_preserves_provider_content(chunks)
    assert not result.passed
    assert "最终内容规范化失败" in result.detail
    assert "reasoning_content" in result.detail
    assert any(not result.passed for result in check_chunks(chunks))


@pytest.mark.parametrize("block_type", ["thinking", "redacted_thinking"])
@pytest.mark.parametrize("lose_identity", [False, True])
def test_final_content_checks_native_thinking_identity(
    monkeypatch: pytest.MonkeyPatch, block_type: str, lose_identity: bool,
) -> None:
    from app.agents.providers import _format_check

    block = {
        "type": block_type, "id": "part_runtime", "index": 0,
        "extras": {"provider_part_id": "native-thinking-identity"},
        **({"thinking": "分析"} if block_type == "thinking" else {"data": "sealed"}),
    }
    if lose_identity:
        # 故意模拟旧清理器丢失原生身份，检查器必须拒绝而不能自证通过。
        monkeypatch.setattr(_format_check, "canonicalize_ai_message", lambda message: AIMessage(content=[{
            key: value for key, value in block.items() if key not in {"id", "index", "extras"}
        }]))
    result = check_final_content_preserves_provider_content([_chunk([block])])
    assert result.passed is not lose_identity
    if lose_identity:
        assert "原生 thinking block 身份/顺序" in result.detail


def test_chunk_merge_rejects_private_marker_noise():
    chunks = [
        _chunk("A", additional_kwargs={"kind": "reasoning"}),
        _chunk("B", additional_kwargs={"kind": "reasoning"}),
    ]

    item = check_stream_merges_without_private_marker_noise(chunks)

    assert not item.passed
    assert "additional_kwargs" in item.detail


def test_tool_call_chunks_with_valid_fields_passes():
    chunks = [
        _chunk(
            "",
            tool_call_chunks=[{"name": "ls", "args": "{}", "id": "call_1"}],
        )
    ]

    assert check_tool_call_chunks_have_required_fields(chunks).passed


def test_tool_call_chunks_without_any_field_fails():
    item = check_tool_call_chunks_have_required_fields(
        [_chunk("", tool_call_chunks=[{"index": 0}])]
    )

    assert not item.passed
    assert "name" in item.remediation


@pytest.mark.parametrize("arguments", ["", '{"path":', "[]", "null", '{"path":"README.md"}{"path":"README.md"}'])
def test_completed_stream_rejects_missing_or_incomplete_tool_arguments(arguments: str) -> None:
    assert not check_tool_call_arguments_complete([
        _chunk(tool_call_chunks=[{"name": "probe", "args": arguments, "id": "call_one", "index": 0}]),
    ]).passed


def test_completed_stream_accepts_arguments_finished_in_a_later_chunk() -> None:
    assert check_tool_call_arguments_complete([
        _chunk(tool_call_chunks=[{"name": "probe", "args": "", "id": "call_one", "index": 0}]),
        _chunk(tool_call_chunks=[{"args": '{"path":"README.md"}', "id": "call_one", "index": 0}]),
    ]).passed


def test_check_chunks_runs_all_checks():
    chunks = [
        _chunk([{"type": "reasoning", "reasoning": "x"}]),
        _chunk([{"type": "text", "text": "y"}]),
    ]
    items = check_chunks(chunks)

    assert len(items) == len(ALL_CHECKS)
    for item in items:
        assert item.passed, f"{item.name}: {item.detail}"


def test_history_roundtrip_with_reasoning_blocks_passes(
    litellm_chat_provider: BackyardLiteLLMChatModel,
):
    messages = [
        AIMessage(
            content=[
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "summary": [{"type": "summary_text", "text": "历史推理"}],
                },
                {"type": "output_text", "text": "历史回答"},
            ],
            response_metadata={"model_provider": "openai"},
        )
    ]

    item = check_history_messages_accepted(litellm_chat_provider, messages)

    assert item.passed, item.detail


def test_history_roundtrip_missing_converter_fails_with_clear_message():
    class NoConverter:
        pass

    item = check_history_messages_accepted(NoConverter(), [AIMessage(content="x")])

    assert not item.passed
    assert "_convert_messages_to_dicts" in item.name or "_convert_messages_to_dicts" in item.remediation


def test_history_roundtrip_rejects_unconverted_content_blocks():
    class BadConverter:
        def _convert_messages_to_dicts(self, messages):
            return [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "reasoning", "reasoning": "不能直传"},
                    ],
                }
            ]

    item = check_history_messages_accepted(BadConverter(), [AIMessage(content="x")])

    assert not item.passed
    assert "reasoning" in item.detail


def test_litellm_self_check_passes(
    litellm_chat_provider: BackyardLiteLLMChatModel,
):
    result = litellm_chat_provider.self_check()

    assert result.all_passed, result.report()


@pytest.mark.asyncio
async def test_litellm_fixture_stream_uses_standard_blocks(
    litellm_chat_provider: BackyardLiteLLMChatModel,
):
    chunks = []
    async for chunk in litellm_chat_provider.build_stream("mixed_reasoning_text"):
        chunks.append(chunk)

    assert chunks[0].message.additional_kwargs == {}
    reasoning = chunks[0].message.content[0]
    answer = chunks[-1].message.content[0]
    assert reasoning["type"] == "reasoning_content"
    assert reasoning["reasoning_content"] == "思考"
    assert reasoning["id"].startswith("part_")
    assert reasoning["index"] == 0
    assert answer["type"] == "text"
    assert answer["text"] == "回答"
    assert answer["id"].startswith("part_")
    assert answer["index"] == 1
