"""目标增量按实际协议依赖隔离；只保留已采用的冻结值。"""

import json
from dataclasses import replace

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError

from app.agents.providers.wire_finalize import ChatWireProfile, ResponsesWireProfile
from app.domain.itemized.identity.model_source import ModelSource
from app.services.infrastructure.rollout_context.provider import target_projection
from app.services.infrastructure.rollout_context.provider.target_projection import (
    ProjectionPrefix,
    TargetProjections,
)


@pytest.fixture
def chat():
    return ChatWireProfile("a", "openai", "model", image_input_replay=True)


@pytest.fixture
def responses():
    source = ModelSource("gateway", "workspace", "b", "model", "responses", "https://example.test", "model", "token")
    return ResponsesWireProfile("b", "openai", "model", model_source=source, reasoning_items_encrypted_replay=True)


@pytest.fixture
def prefix():
    def project(profile, text="正文", *, previous=None):
        offset = previous.frame_count if previous else 0
        return ProjectionPrefix.extend(
            profile, previous, frame_count=offset + 1, selection_count=offset + 1,
            messages=[HumanMessage(content=[{"type": "text", "text": text}])],
            inputs=[{"role": "user", "content": [{"type": "text", "text": text}]}],
            sources=[], tools=[{"name": "read_file", "parameters": {"type": "object"}}],
            losses=(), omitted=set(),
        )
    return project


def test_target_includes_protocol_and_replay_dependencies_but_excludes_request_options(chat, responses, prefix):
    targets = TargetProjections()
    first, second = prefix(chat), prefix(responses)
    targets.publish(first)
    targets.publish(second)
    assert targets.lookup(replace(chat, streaming=False)) is first
    assert targets.lookup(replace(chat, image_input_replay=False)) is None
    assert targets.lookup(replace(responses, store=True, include=("reasoning.encrypted_content",))) is second
    assert targets.lookup(replace(responses, model_source=replace(responses.model_source, gateway_id="other"))) is None
    assert targets.lookup(replace(responses, reasoning_items_encrypted_replay=False)) is None
    assert targets.lookup(replace(responses, custom_llm_provider="chatgpt")) is None


def test_adoption_moves_only_selected_target_and_preserves_immutable_prefix(chat, responses, prefix):
    targets = TargetProjections()
    first = prefix(chat)
    targets.publish(first)
    targets.publish(prefix(responses))
    appended = prefix(chat, "新增", previous=targets.lookup(chat))
    assert targets.lookup(chat) is first
    assert appended.inputs[0] is first.inputs[0]
    assert appended.tools is first.tools
    assert appended.messages[0] is first.messages[0]
    assert isinstance(first.messages[0], HumanMessage)
    assert first.messages[0] == HumanMessage(content=[{"type": "text", "text": "正文"}])
    with pytest.raises(ValidationError, match="frozen_instance"):
        appended.messages[0].content = "篡改"
    with pytest.raises(ValidationError, match="frozen_instance"):
        del appended.messages[0].content
    with pytest.raises(TypeError, match="不可修改"):
        vars(appended.messages[0])["content"] = "篡改"
    with pytest.raises(TypeError, match="不可修改"):
        appended.messages[0].content[0]["text"] = "篡改"
    view = appended.messages[0].model_copy()
    view.content = "本次调用独有"
    separate = appended.messages[0].model_copy(deep=True, update={"id": "current"})
    separate.content[0]["text"] = "深拷贝可独立编辑"
    assert separate.id == "current"
    assert first.messages[0].content[0]["text"] == "正文"
    with pytest.raises(TypeError, match="不可修改"):
        appended.inputs[0]["content"][0]["text"] = "篡改"
    with pytest.raises(TypeError, match="不可修改"):
        appended.tools[0]["parameters"].clear()
    targets.publish(appended)
    targets.publish(prefix(replace(chat, audio_input_replay=True)))
    assert targets.lookup(chat) is appended
    assert targets.lookup(responses) is None
    assert len(targets) == 2
    targets.clear()
    assert targets.retained_bytes == len(targets) == 0


def test_projection_preserves_explicit_fields_without_sharing_mutable_sets(chat):
    message = AIMessage(id="original", content="正文", response_metadata={})
    projected = ProjectionPrefix.extend(
        chat, None, frame_count=1, selection_count=1, messages=[message],
        inputs=[{"role": "assistant", "content": "正文"}], sources=[], tools=[], losses=(), omitted=set(),
    ).messages[0]
    expected = message.model_dump(exclude_unset=True)
    message.name = "原消息后续修改"
    projected.model_fields_set.clear()
    assert projected.model_dump(exclude_unset=True) == expected
    for deep in (False, True):
        editable = projected.model_copy(deep=deep, update={"name": "新名称"})
        assert editable.model_dump(exclude_unset=True) == {**expected, "name": "新名称"}
        assert projected.model_dump(exclude_unset=True) == expected


def test_projection_shares_only_equal_immutable_metadata_within_batch(chat):
    messages = [
        AIMessage(content="", response_metadata={"model_call_id": str(i), "model_source": source})
        for i, source in enumerate([{"model": "a"}, {"model": "a"}, {"model": "b"}])
    ]
    first, second, third = ProjectionPrefix.extend(
        chat, None, frame_count=3, selection_count=3, messages=messages,
        inputs=[], sources=[], tools=[], losses=(), omitted=set(),
    ).messages
    assert first.__pydantic_fields_set__ is second.__pydantic_fields_set__
    with pytest.raises(TypeError, match="不可修改"):
        first.__pydantic_fields_set__.clear()
    with pytest.raises(TypeError):
        first.__pydantic_fields_set__.__init__(frozenset())
    assert second.model_fields_set == messages[1].model_fields_set
    assert first.response_metadata["model_source"] is second.response_metadata["model_source"]
    messages[0].response_metadata["model_source"]["model"] = "edited"
    assert first.response_metadata == {"model_call_id": "0", "model_source": {"model": "a"}}
    assert third.response_metadata["model_source"]["model"] == "b"
    with pytest.raises(TypeError, match="不可修改"):
        first.additional_kwargs["x"] = True
    assert second.additional_kwargs == {}


def test_combined_limit_charges_referenced_image_and_evicts_idle_target(chat, responses, prefix, monkeypatch):
    targets = TargetProjections()
    first, second = prefix(chat, "a" * 65536), prefix(responses, "b" * 65536)
    assert first.size >= 65536
    monkeypatch.setattr(target_projection, "PROJECTION_BYTE_LIMIT", first.size + second.size - 1)
    targets.publish(first)
    targets.publish(second)
    assert targets.lookup(chat) is None
    assert targets.lookup(responses) is second
    assert targets.retained_bytes == second.size
    targets.publish(prefix(chat, "c" * (first.size + second.size)))
    assert targets.retained_bytes == len(targets) == 0


def test_sdk_rewrites_do_not_reach_other_attempts():
    from app.agents.sealed_assembly_dispatch import _sdk_request
    from app.domain.itemized.hashing import freeze_item_value

    wire = freeze_item_value({
        "input": [
            {"type": "reasoning", "encrypted_content": "secret", "summary": [{"text": "original"}]},
            {"type": "function_call_output", "output": [{"type": "input_image", "image_url": "data:image/png;base64,AQ=="}]},
        ],
        "tools": [{"parameters": {"type": "object"}}],
        "messages": [{"role": "assistant", "tool_calls": [{"function": {"arguments": "{}"}}]}],
    })
    first, second = _sdk_request(wire), _sdk_request(wire)
    first["input"][0]["encrypted_content"] = "rewritten"
    first["input"][0]["summary"][0]["text"] = "rewritten"
    first["tools"][0]["parameters"].clear()
    first["messages"][0]["tool_calls"][0]["function"].clear()
    assert second == wire == _sdk_request(wire)
    assert first["input"][1]["output"] is wire["input"][1]["output"]


@pytest.fixture
def encoding():
    def begin(targets, end, *, adapter=("messages", "model", "v1"), is_current=lambda: True):
        attempt = targets.begin_encoding(adapter, end, is_current=is_current)
        assert attempt is not None
        return attempt

    return begin


def test_failed_encoding_catches_up_from_last_complete_cut(chat, encoding):
    from pydantic_core import to_json

    targets = TargetProjections()

    def adopt(end):
        previous = targets.lookup(chat)
        start = previous.frame_count if previous else 0
        # 一帧可生成多个协议元素。业务位置、选集位置和数组长度互不代替。
        delta = [{"frame": index, "part": part} for index in range(start + 1, end + 1) for part in range(index % 2 + 1)]
        adopted = ProjectionPrefix.extend(
            chat, previous, frame_count=end, selection_count=end + 2, messages=[], inputs=delta, sources=[],
            tools=[], losses=(), omitted=set(),
        )
        targets.publish(adopted)
        return adopted.inputs, encoding(targets, len(adopted.inputs))

    first, cold = adopt(100)
    assert cold.offset == 0
    initial = to_json(first)[1:-1]
    assert cold.publish(initial)
    cold.close()
    before = targets.encoded_bytes
    partial, failed = adopt(104)
    assert len(partial) == 156 and failed.offset == 150
    assert targets.lookup(chat).frame_count == 104
    with pytest.raises(ValueError, match="编码增量"):
        failed.publish(b"")
    failed.close()
    assert targets.encoded_bytes == before
    history, resumed = adopt(108)
    assert resumed.offset == 150 and resumed.blocks[0] is initial
    tail = history[resumed.offset:]
    assert {item["frame"] for item in tail} == set(range(101, 109))
    suffix = to_json(tail)[1:-1]
    assert b"[" + b",".join((*resumed.blocks, suffix)) + b"]" == to_json(history)
    assert resumed.publish(suffix)
    retry = encoding(targets, len(history))
    assert retry.offset == len(history) and retry.blocks == (initial, suffix)
    assert retry.publish(b"")
    retry.close()
    assert retry.blocks == ()


def test_attempt_is_invalidated_by_retry_cancellation_or_replacement(chat, responses, prefix, encoding):
    targets = TargetProjections()
    first = prefix(chat)
    targets.publish(first)
    prior = encoding(targets, 1)
    current = encoding(targets, 1)
    assert not prior.publish(b'"late"')
    assert current.publish(b'"first"')
    assert not current.publish(b'"duplicate"')
    cancelled = encoding(targets, 1)
    borrowed = cancelled.borrow_blocks()
    cancelled.close()
    assert not cancelled.publish(b"")
    assert borrowed == (b'"first"',)
    with pytest.raises(RuntimeError, match="已结束"):
        cancelled.borrow_blocks()
    with pytest.raises(RuntimeError, match="已结束"):
        _ = cancelled.offset
    stale = encoding(targets, 1)
    targets.publish(prefix(responses))
    assert not stale.publish(b"")
    other = encoding(targets, 1, adapter=("input", "v1"))
    assert other.offset == 0 and other.publish(b'"other"')
    targets.publish(prefix(chat, "新增", previous=first))
    active = True
    resumed = encoding(targets, 2, is_current=lambda: active)
    assert resumed.offset == 1 and resumed.blocks == (b'"first"',)
    active = False
    assert not resumed.publish(b'"cancelled"')
    upgraded = encoding(targets, 2, adapter=("messages", "model", "v2"))
    assert upgraded.offset == 0 and upgraded.blocks == ()
    assert upgraded.publish(b'"first","second"')
    targets.publish(prefix(chat, "等长"))
    rebuilt = encoding(targets, 1, adapter=("messages", "model", "v2"))
    assert not rebuilt.blocks and rebuilt.offset == 0
    targets.clear()
    assert not rebuilt.publish(b'"late"')
    assert targets.retained_bytes == targets.encoded_bytes == 0


def test_budget_counts_blocks_and_index_and_keeps_active_business_projection(chat, responses, prefix, encoding, monkeypatch):
    targets = TargetProjections()
    first, second = prefix(chat), prefix(responses)
    targets.publish(first)
    targets.publish(second)
    block = b'"' + b"x" * 65536 + b'"'
    monkeypatch.setattr(target_projection, "PROJECTION_BYTE_LIMIT", first.size + second.size + len(block))
    assert encoding(targets, 1).publish(block)
    assert targets.lookup(chat) is None and targets.lookup(responses) is second
    assert targets.encoded_bytes > len(block)
    assert targets.retained_bytes == second.size + targets.encoded_bytes <= target_projection.PROJECTION_BYTE_LIMIT
    appended = prefix(responses, "新增", previous=second)
    monkeypatch.setattr(target_projection, "PROJECTION_BYTE_LIMIT", appended.size + targets.encoded_bytes)
    targets.publish(appended)
    full = encoding(targets, 2)
    assert full.offset == 1 and not full.publish(b'"extra"')
    assert targets.retained_bytes == target_projection.PROJECTION_BYTE_LIMIT
    assert encoding(targets, 2).blocks == (block,)
    latest = prefix(responses, "更新", previous=appended)
    targets.publish(latest)
    assert targets.encoded_bytes == 0 and targets.lookup(responses) is latest
    assert not encoding(targets, 3).publish(b'"' + block * 2 + b'"')
    assert targets.retained_bytes == latest.size


def test_large_shared_text_and_encoded_history_fit_one_budget(chat, prefix, encoding):
    targets = TargetProjections()
    text = " here" * 1_000_000
    first = prefix(chat, text)
    assert first.messages[0].content[0]["text"] is first.inputs[0]["content"][0]["text"]
    targets.publish(first)
    block = b'"' + text.encode() + b'"'
    assert encoding(targets, 1).publish(block)
    assert 2 * len(text) < targets.retained_bytes < target_projection.PROJECTION_BYTE_LIMIT
    for end in range(2, 42):
        targets.publish(prefix(chat, str(end), previous=targets.lookup(chat)))
        attempt = encoding(targets, end)
        assert attempt.offset == end - 1 and attempt.blocks[0] is block
        assert attempt.publish(str(end).encode())
        attempt.close()
        assert targets.retained_bytes <= target_projection.PROJECTION_BYTE_LIMIT
    targets.clear()
    assert targets.retained_bytes == 0


def test_empty_append_at_limit_keeps_history_and_encoding(responses, prefix, encoding, monkeypatch):
    targets = TargetProjections()
    first = prefix(responses)
    targets.publish(first)
    assert encoding(targets, 1).publish(b'"first"')
    limit = targets.retained_bytes
    monkeypatch.setattr(target_projection, "PROJECTION_BYTE_LIMIT", limit)
    for _ in range(20):
        current = ProjectionPrefix.extend(
            responses, targets.lookup(responses), frame_count=1, selection_count=1, messages=[], inputs=[],
            sources=[], tools=[], losses=(), omitted=set(),
        )
        targets.publish(current)
        assert current.history.items is first.history.items
        assert current.inputs is first.history.items and current.sources is first.sources
        assert targets.retained_bytes == limit
        assert encoding(targets, 1).offset == 1


def test_frozen_history_checks_only_new_scope_and_media(monkeypatch):
    from app.agents import provider_capabilities
    from app.agents.providers import request_validation, wire_finalize

    original = wire_finalize.ProjectedHistory([
        {"role": "system", "content": "旧说明"},
        {"type": "function_call_output", "output": [{"type": "input_image"}]},
    ], None)
    assert original.sent == {"text_input", "image_input"}
    validate = request_validation._validate_runtime_workspace_scope
    detect = provider_capabilities._add_content_capabilities

    def validate_new(content):
        assert content != "旧说明"
        return validate(content)

    def detect_new(content, required):
        assert content is not original.items[1]["output"]
        return detect(content, required)

    monkeypatch.setattr(request_validation, "_validate_runtime_workspace_scope", validate_new)
    monkeypatch.setattr(provider_capabilities, "_add_content_capabilities", detect_new)
    new = wire_finalize.ProjectedHistory([{"role": "user", "content": [{"type": "input_audio"}]}], original)
    assert new.sent == {"text_input", "image_input", "audio_input"}
    result = wire_finalize.finalize_chat_wire(messages=new, tools=None, params={}, custom_llm_provider="openai")
    assert result["messages"] is new.items
    invalid = "- workspace 根目录（exec_command 未提供 workdir 时的 cwd）：`/host`"
    with pytest.raises(ValueError, match="real-path-not-allowed"):
        wire_finalize.ProjectedHistory([{"role": "developer", "content": invalid}], new)
    with pytest.raises(ValueError, match="real-path-not-allowed"):
        wire_finalize.finalize_chat_wire(
            messages=new, tools=None, params={"instructions": invalid}, custom_llm_provider="openai",
        )


def test_first_reasoning_rewrite_splits_only_the_affected_inputs(responses):
    from app.agents.providers.wire_finalize import project_responses_items
    from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
        retained_bytes,
    )

    def append(item, previous=None):
        count = 1 if previous is None else previous.frame_count + 1
        return ProjectionPrefix.extend(
            responses, previous, frame_count=count, selection_count=count, messages=[], inputs=[item],
            sources=[], tools=[], losses=(), omitted=set(),
        )

    clean = {"type": "reasoning", "summary": [{"type": "summary_text", "text": "正文"}], "encrypted_content": "密文"}
    first = append(clean)
    assert first.inputs is first.history.items
    reordered = {"summary": [{"text": "变化", "type": "summary_text"}], "type": "reasoning"}
    second = append(reordered, first)
    assert second.inputs is not second.history.items
    assert second.inputs[0] is second.history.items[0] is first.inputs[0]
    assert list(second.history.items[1]) == ["type", "summary"]
    assert list(second.history.items[1]["summary"][0]) == ["type", "text"]
    assert list(second.inputs[1]) == ["summary", "type"]
    third = append(clean, second)
    assert third.inputs[2] is third.history.items[2]
    assert third.size >= retained_bytes(third)
    cold = project_responses_items([clean, reordered, clean], custom_llm_provider="openai")
    assert json.dumps(third.history.items) == json.dumps(cold)
    with pytest.raises(TypeError, match="不可修改"):
        third.inputs[0]["summary"][0]["text"] = "后续改写"


@pytest.mark.parametrize("provider", ["openai", "chatgpt"])
def test_responses_reuses_only_finalized_elements_and_refreshes_instructions(responses, provider, monkeypatch):
    from app.agents.providers import wire_finalize
    from app.domain.itemized.hashing import continues_frozen_history
    from app.runtime import litellm_runtime

    profile = replace(responses, custom_llm_provider=provider)
    source = [
        {"role": "system", "content": "指令"},
        {"type": "reasoning", "id": "rs_1", "encrypted_content": "私有",
         "summary": [{"type": "summary_text", "text": "摘要", "index": 1}]},
        {"role": "user", "content": "问题"},
    ]
    tail = [{"role": "user", "content": "追加"}]

    def extend(items, previous=None):
        end = len(items) + (previous.frame_count if previous else 0)
        return ProjectionPrefix.extend(
            profile, previous, frame_count=end, selection_count=end, messages=[], inputs=items,
            sources=[], tools=[], losses=(), omitted=set(),
        )

    def finalize(items):
        return wire_finalize.finalize_responses_wire(
            input_items=items, tools=None, params={"extra_body": {"parallel_tool_calls": False}},
            include=(), store=False, custom_llm_provider=provider,
        )

    monkeypatch.setattr(litellm_runtime, "chatgpt_default_instructions", lambda: "首次")
    first = extend(source)
    original = finalize(first.history)
    assert original == finalize(source)
    assert first.inputs == source
    assert first.inputs is not first.history.items
    assert first.history.items[-1] is first.inputs[-1]
    assert "id" not in first.history.items[1] and "index" not in first.history.items[1]["summary"][0]
    source[1]["summary"][0]["text"] = "外部变更"
    updated = extend(tail, first)
    assert continues_frozen_history(original["input"], finalize(updated.history)["input"])
    monkeypatch.setattr(litellm_runtime, "chatgpt_default_instructions", lambda: "更新")
    assert all(previous is current for previous, current in zip(first.history.items, updated.history.items, strict=False))
    with monkeypatch.context() as guard:
        def repeated(_body):
            raise AssertionError("已完成的转换不应在参数组装阶段再次执行")

        guard.setattr(wire_finalize, "project_responses_items", repeated)
        result = finalize(updated.history)
    assert result == finalize(updated.inputs)
    assert result["parallel_tool_calls"] is False
    assert updated.inputs[1]["summary"][0]["text"] == "摘要"
    if provider == "chatgpt":
        assert not continues_frozen_history(original["input"], result["input"])
        assert original["input"][0]["content"][0]["text"] == "首次"
        assert result["input"][0]["content"][0]["text"] == "更新"
        assert result["input"][1]["role"] == "developer"
        monkeypatch.setattr(
            litellm_runtime, "chatgpt_default_instructions",
            lambda: "- workspace 根目录（exec_command 未提供 workdir 时的 cwd）：`/host`",
        )
        with pytest.raises(ValueError, match="real-path-not-allowed"):
            finalize(updated.history)
    else:
        assert result["input"][0]["role"] == "system"


@pytest.mark.parametrize("count", [100, 1000, 10000])
@pytest.mark.parametrize("field", ["input", "messages"])
def test_input_estimate_measures_only_two_new_items_and_current_options(chat, responses, field, count, monkeypatch):
    from app.agents.providers import request_budget, wire_finalize
    from app.domain.itemized.hashing import freeze_item_value, prepend_frozen_history

    profile = responses if field == "input" else chat
    definitions = [] if count == 100 else [{"type": "function", "name": "读文件", "parameters": {"type": "object"}}]

    def extend(items, previous=None):
        end = (previous.frame_count if previous else 0) + len(items)
        return ProjectionPrefix.extend(
            profile, previous, frame_count=end, selection_count=end, messages=[], inputs=items,
            sources=[], tools=definitions, losses=(), omitted=set(),
        )

    def finalize(prefix, text):
        data = wire_finalize.finalize_provider_wire(
            messages=[], tools=prefix.tools, chat_messages=prefix.history if field == "messages" else None,
            native_request={"input": prefix.history, "tools": prefix.tools} if field == "input" else None,
            profile=profile, params={},
        )
        if field == "input":
            data[field] = prepend_frozen_history({"role": "developer", "content": text}, prefix.history.items)
        data["output_config"] = {"format": {"type": text}}
        return freeze_item_value(data)

    first = extend([{"role": "user", "content": str(n)} for n in range(count - 1)] + [
        {"role": "user", "content": [{"type": "input_image", "image_url": "旧图"}]},
    ])
    original = finalize(first, "原值")
    first, before = first.estimate(original, None)
    assert before == request_budget.estimate_wire_input(original)
    updated = extend([{"role": "user", "content": "新正文\n"}, {"type": "input_audio"}], first)
    wire = finalize(updated, "新值" * 13)
    expected = request_budget.estimate_wire_input(wire)
    observed = []
    render = request_budget._render_visible_input

    def tracked(body):
        assert not body.get("tools")
        observed.extend(body.get("input", body.get("messages", ())))
        return render(body)

    with monkeypatch.context() as guard:
        guard.setattr(request_budget, "_render_visible_input", tracked)
        measured, actual = updated.estimate(wire, first)
    assert actual == expected
    assert actual.unknown_parts == ("input_audio", "input_image")
    assert observed == [*wire[field][-2:], *wire[field][:int(field == "input")]]
    assert measured.estimate({**wire, "tools": list(definitions)}, first)[1] is None
    assert measured.estimate({**wire, field: list(wire[field])}, first)[1] is None
    assert updated.estimate(wire, None)[1] == expected
