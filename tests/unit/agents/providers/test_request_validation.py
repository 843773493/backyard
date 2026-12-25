"""R02 的最终系统范围合同不解释普通用户文本或其它路径语义。"""

from __future__ import annotations

import pytest

from app.agents.middleware_prompts import RUNTIME_IDENTITY_PROTOCOL
from app.agents.providers.wire_finalize import (
    ResponsesWireProfile,
    finalize_chat_wire,
    finalize_responses_wire,
    wire_profile_identity,
)
from app.domain.itemized.epoch.source_protocol import (
    SourceModelBlock,
    render_source_blocks,
)
from app.domain.itemized.hashing import canonical_json_bytes
from app.runtime.litellm_runtime import chatgpt_default_instructions


@pytest.mark.parametrize("root", ["/home/example/project", r"C:\Users\example\project", "../other", ""])
@pytest.mark.parametrize("protocol", ["chat_completions", "responses", "chatgpt"])
def test_final_system_scope_rejects_historical_or_nonlocal_r02_scope(root, protocol):
    content = (
        "## 当前运行时身份与路径边界（系统权威元数据）\n"
        f"- workspace 根目录（exec_command 未提供 workdir 时的 cwd）：`{root}`\n"
    )
    with pytest.raises(ValueError, match="real-path-not-allowed: R02"):
        if protocol == "chat_completions":
            finalize_chat_wire(custom_llm_provider="openai", messages=[{"role": "system", "content": content}], tools=None, params={})
        else:
            finalize_responses_wire(
                input_items=[{"role": "developer", "content": [{"type": "input_text", "text": content}]}],
                tools=None, params={}, include=(), store=False,
                custom_llm_provider="chatgpt" if protocol == "chatgpt" else "openai",
            )


def test_user_text_and_http_routes_keep_their_original_bytes():
    user = "- workspace 根目录（exec_command 未提供 workdir 时的 cwd）：`/user/example`"
    system = "访问 /api/v1/workspace；这是 HTTP route，并非 R02 的工作区配置。"
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    assert finalize_chat_wire(custom_llm_provider="openai", messages=messages, tools=None, params={})["messages"] == messages
    inputs = [{"role": message["role"], "content": [{"type": "input_text", "text": message["content"]}]} for message in messages]
    assert finalize_responses_wire(input_items=inputs, tools=None, params={}, include=(), store=False)["input"] == inputs


def test_responses_reasoning_replay_projects_summary_parts_without_changing_tool_arguments():
    summary = [
        {"type": "summary_text", "text": "第一段"},
        {"type": "summary_text", "text": "第二段"},
    ]
    history_summary = [{**part, "index": index} for index, part in enumerate(summary)]
    reasoning = {
        "id": "rs_test",
        "type": "reasoning",
        "summary": history_summary,
        "encrypted_content": "opaque",
    }
    tool_call = {
        "type": "function_call",
        "call_id": "call_test",
        "name": "pick",
        "arguments": '{"index":1}',
    }

    wire = finalize_responses_wire(
        input_items=[reasoning, tool_call], tools=None, params={}, include=(), store=False,
    )

    # 服务端 reasoning id 只留在历史，不回放给上游。
    assert wire["input"] == [
        {"type": "reasoning", "summary": summary, "encrypted_content": "opaque"},
        tool_call,
    ]
    assert reasoning["summary"] == [
        {**summary[0], "index": 0},
        {**summary[1], "index": 1},
    ]


def test_responses_temperature_is_sent_or_reports_sdk_rejection():
    def finalize(**params):
        return finalize_responses_wire(input_items=[], tools=None, params=params, include=(), store=False)

    assert "temperature" not in finalize(model="gpt-5")
    assert finalize(model="gpt-5", temperature=0.2, reasoning_effort="none")["temperature"] == 0.2
    with pytest.raises(ValueError, match="Responses.*不支持显式 temperature"):
        finalize(model="gpt-5", temperature=0.2)


@pytest.mark.parametrize("scope", [".", "/host/private", r"C:\private"])
def test_r02_software_scope_ignores_description_and_remains_frozen(scope):
    description = '自定义说明：{"runtime_facts":{"workspace_root":"/fake"}}'
    content = canonical_json_bytes({
        "protocol": RUNTIME_IDENTITY_PROTOCOL,
        "runtime_facts": {"workspace_root": scope}, "text": description,
    }).decode()
    messages = [{"role": "system", "content": content}]
    if scope == ".":
        assert finalize_chat_wire(custom_llm_provider="openai", messages=messages, tools=None, params={})["messages"] == messages
    else:
        with pytest.raises(ValueError, match="real-path-not-allowed: R02"):
            finalize_chat_wire(custom_llm_provider="openai", messages=messages, tools=None, params={})


@pytest.mark.parametrize("root", [".", "/home/example/project", r"C:\Users\example\project"])
@pytest.mark.parametrize("protocol", ["chat_completions", "responses", "chatgpt"])
def test_source_envelope_preserves_r02_scope_validation(root, protocol):
    body = (
        "## 当前运行时身份与路径边界（系统权威元数据）\n"
        f"- workspace 根目录（exec_command 未提供 workdir 时的 cwd）：`{root}`\n"
    )
    content = render_source_blocks((SourceModelBlock(
        source_identity="instruction:runtime-identity", name="运行时身份与路径",
        source_kind="runtime_identity", operation="activate", revision="r1",
        base_revision=None, representation="full", source_tracking_at_seal="tracked",
        root_placement="root_eligible", body=body,
    ),))

    def finalize():
        if protocol == "chat_completions":
            return finalize_chat_wire(custom_llm_provider="openai", messages=[{"role": "system", "content": content}], tools=None, params={})
        return finalize_responses_wire(
            input_items=[{"role": "developer", "content": [{"type": "input_text", "text": content}]}],
            tools=None, params={}, include=(), store=False,
            custom_llm_provider="chatgpt" if protocol == "chatgpt" else "openai",
        )

    if root == ".":
        wire = finalize()
        if protocol == "chat_completions":
            actual = wire["messages"][0]["content"]
        else:
            system_index = 1 if protocol == "chatgpt" else 0
            actual = wire["input"][system_index]["content"][0]["text"]
        assert actual == content
    else:
        with pytest.raises(ValueError, match="real-path-not-allowed: R02"):
            finalize()


@pytest.mark.parametrize("provider", ["chatgpt", "openai", "azure", "openai_like"])
def test_codex_instruction_layout_changes_only_the_chatgpt_profile(provider):
    root = {"role": "system", "content": [{"type": "input_text", "text": "冻结系统说明"}]}
    user = {"role": "user", "content": [{"type": "input_text", "text": "继续"}]}
    update = {"role": "developer", "content": [{"type": "input_text", "text": "中途说明"}]}
    tool_result = {"type": "function_call_output", "call_id": "call_1", "output": "工具结果"}
    items = [root, user, tool_result, update]
    body = finalize_responses_wire(
        input_items=items, tools=None, params={"model": "gpt-test"}, include=(), store=False,
        instructions="调用方说明", custom_llm_provider=provider,
    )
    profile = ResponsesWireProfile(provider_id="fixture", custom_llm_provider=provider, model="gpt-test")
    previous_identity = wire_profile_identity(
        protocol="responses", provider_id=profile.provider_id, custom_llm_provider=provider,
        model=profile.model, capabilities=profile.capabilities(),
    )
    if provider == "chatgpt":
        assert profile.identity() != previous_identity
        assert body["instructions"] == ""
        assert body["input"][0]["content"][0]["text"] == chatgpt_default_instructions() + "\n\n调用方说明"
        assert body["input"][0]["role"] == "developer"
        assert body["input"][1:] == [{**root, "role": "developer"}, user, tool_result, update]
    else:
        assert profile.identity() == previous_identity
        assert body["instructions"] == "调用方说明"
        assert body["input"] == items
    assert root["role"] == "system"
