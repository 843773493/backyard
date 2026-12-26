"""单 Item 的内容类型与只读投影，不从展示摘要补造完整正文。"""

from dataclasses import replace

import pytest

from app.domain.itemized.identity.item_projection import ItemSourceManifest
from app.domain.itemized.records import CanonicalItemRecord
from app.services.mapping.itemized.history_turns.item_content import item_contents
from app.services.mapping.itemized.history_turns.projection import visible_input


@pytest.fixture
def item():
    def create(payload, *, kind="assistant_output", payload_kind="text", **fields):
        producer_ref = fields.pop("producer_ref", {
            "producer_kind": "provider", "producer_id": "model", "invocation_id": "call",
        })
        return CanonicalItemRecord.create(
            item_sequence=1, item_id="item-model:block:0", semantic_kind=kind,
            payload_kind=payload_kind, status="completed", payload=payload,
            producer_ref=producer_ref,
            **fields,
        )
    return create


@pytest.mark.parametrize(("text", "language", "expected"), [
    ("## 说明\n内容😀", "markdown", "## 说明\n内容😀"),
    ('{"answer":42}', "json", '{"answer":42}'),
    ('{"未完成', "markdown", '{"未完成'),
    ("```python\nprint(42)\n```", "python", "print(42)"),
])
def test_content_keeps_markdown_or_identifies_complete_source(item, text, language, expected):
    content, = item_contents(item(text))
    assert (content.language, content.content, content.encoding) == (language, expected, "utf-8")


def test_open_tool_result_uses_provided_full_output_and_arguments_stay_json(item):
    result = item({"tool_call_id": "call", "result_id": "result", "execution_confirmed": True, "content": "截断摘要"}, kind="tool_result", payload_kind="tool_result")
    content, = item_contents(result, tool_output='{"完整":true}')
    assert content.language == "json" and content.content == '{"完整":true}'
    call = item({"tool_calls": [{"id": "call", "name": "read_file", "args": {"path": "a.py"}}]}, kind="tool_call", payload_kind="tool_call")
    content, = item_contents(call)
    assert content.language == "json" and '"read_file"' in content.content


def test_raw_reply_preserves_fences_and_whitespace(item):
    text = "\n```python\nprint(42)\n```\n"
    content, = item_contents(item(text), preserve_text=True)
    assert (content.language, content.content, content.encoding) == ("plaintext", text, "utf-8")


def test_inline_media_preserves_bytes_instead_of_rendering_base64_as_text(item):
    image = item([{"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}}], payload_kind="structured_content")
    content, = item_contents(image)
    assert (content.content, content.mime_type, content.encoding) == ("aGVsbG8=", "image/png", "base64")


def test_read_file_result_exposes_text_and_image_as_separate_content_parts(item):
    result = item({"tool_call_id": "call", "result_id": "result", "execution_confirmed": True, "content": [
        {"type": "text", "text": "已读取图像：diagram.png"},
        {"type": "image", "base64": "aGVsbG8=", "mime_type": "image/webp"},
    ]}, kind="tool_result", payload_kind="tool_result")
    text, image = item_contents(result)
    assert (text.name, text.content) == ("result", "已读取图像：diagram.png")
    assert (image.content, image.mime_type, image.encoding) == ("aGVsbG8=", "image/webp", "base64")


def test_attachment_uses_its_canonical_reference_and_unknown_structure_stays_json(item):
    uri = "backyard://gateway_1/workspace/workspace_1/resources/session/session_1/attachments/image/content"
    attachment = item({"ref": uri, "length": 12, "hash": "hash"}, kind="attachment", payload_kind="attachment_ref")
    content, = item_contents(attachment)
    assert content.uri == uri and content.content is None
    content, = item_contents(item({"unknown": 42}, payload_kind="structured_content"))
    assert content.language == "json" and '"unknown": 42' in content.content


def test_user_skill_has_its_own_read_only_document_alongside_attachments(item):
    uri = "backyard://gateway_1/workspace/workspace_1/resources/attachments/att_1/original/content"
    frozen = "## 已冻结的版本\n\n```sh\necho hello\n```\n"
    message = item({
        "content": [
            {"type": "text", "text": "正文"},
            {"type": "text", "text": frozen, "metadata": {
                "origin": "generated", "kind": "message_skill",
                "id": "skill-entry:workspace:demo", "name": "demo", "revision": "original",
            }},
        ],
        "attachments": [{"file_id": uri, "name": "attachment.txt"}],
    }, kind="user_input", payload_kind="structured_content")

    body, attachment, skill = item_contents(message)
    assert body.content == "正文"
    assert (attachment.name, attachment.uri) == ("attachment.txt", uri)
    assert (skill.name, skill.language, skill.content) == ("$demo", "plaintext", frozen)
    raw, _ = item_contents(message, preserve_text=True)
    assert raw.content == "正文" + frozen


def test_protected_item_is_not_exposed_by_content_open(item):
    protected = replace(item("hidden"), source_manifest=ItemSourceManifest(
        source_revision="revision", visibility="public", protection="protected",
   ))
    with pytest.raises(ValueError, match="受保护"):
        item_contents(protected)


@pytest.mark.parametrize("input_value", [
    "纯文本任务输入",
    {
        "prompt": "<system_reminder>\n子任务结果正文\n</system_reminder>",
        "display_part": {"kind": "generated_session_result", "text": "委派任务已结束，正在处理返回结果。",
                         "provenance": {}},
    },
])
def test_task_input_opens_the_prompt_the_model_received(item, input_value):
    payload = {"trigger": "follow_up", "source_id": "subagent:del:result", "input": input_value}
    content, = item_contents(item(
        payload, kind="task_input", payload_kind="structured_content",
        turn_id="turn-1", turn_scope="turn_root", wire_role="user",
        producer_ref={"producer_kind": "runtime", "producer_id": "task", "invocation_id": "task-1"},
    ))
    expected = input_value if isinstance(input_value, str) else input_value["prompt"]
    assert (content.name, content.encoding, content.content) == ("task", "utf-8", expected)


@pytest.mark.parametrize(("trigger", "source_id", "field"), [
    ("goal", "goal:123:state", "goal_id"),
    ("persistent_task", "persistent-task:123", "task_id"),
    ("follow_up", "terminal:123:completion", "terminal_id"),
])
def test_outline_task_links_without_disclosing_internal_prompt(item, trigger, source_id, field):
    root = item({"trigger": trigger, "source_id": source_id, "input": "内部指令"},
                kind="task_input", payload_kind="structured_content", turn_id="turn-1", turn_scope="turn_root", wire_role="user",
                producer_ref={"producer_kind": "runtime", "producer_id": "task", "invocation_id": "task-1"})
    summary, text = visible_input(root, {})
    assert (summary.source, getattr(summary, field)) == (trigger, "123")
    assert summary.preview == text == ""


def test_outline_communication_requires_complete_address(item):
    root = item({"trigger": "communication", "source_id": "sender", "input": "内部通信提示"},
                kind="task_input", payload_kind="structured_content", turn_id="turn-1", turn_scope="turn_root", wire_role="user",
                producer_ref={"producer_kind": "runtime", "producer_id": "task", "invocation_id": "task-1"})
    address = {"gateway_id": "gw", "workspace_id": "ws", "session_id": "s", "thread_id": "t"}
    summary, text = visible_input(root, {"source_address": address})
    assert summary.source == "communication" and not text
    assert all(getattr(summary, f"source_{key}") == value for key, value in address.items())
    del address["workspace_id"]
    incomplete, _ = visible_input(root, {"source_address": address})
    assert incomplete.source_thread_id is None


def test_outline_result_uses_only_display_text_and_original_address(item):
    visible = "摘要😀" * 100
    origin = {"source_session_id": "s", "source_thread_id": "thread", "source_turn_id": "turn"}
    root = item({"trigger": "follow_up", "source_id": "subagent:del:result", "input": {
        "prompt": "内部指令", "display_part": {
            "kind": "generated_session_result", "text": visible, "provenance": origin,
        },
    }}, kind="task_input", payload_kind="structured_content", turn_id="turn-1", turn_scope="turn_root", wire_role="user",
        producer_ref={"producer_kind": "runtime", "producer_id": "task", "invocation_id": "task-1"})
    summary, text = visible_input(root, {})
    assert summary.source == "result" and summary.truncated
    assert summary.preview == visible[:200] and text == visible
    assert summary.model_dump(include=set(origin)) == origin


def test_outline_channel_is_distinct_from_local_user(item):
    root = item("消息", kind="user_input", turn_id="turn-1", turn_scope="turn_root",
                producer_ref={"producer_kind": "user", "producer_id": "user", "invocation_id": "msg-1"})
    assert visible_input(root, {})[0].source == "user"
    summary, text = visible_input(root, {"channel_source": {
        "gateway_id": "gateway", "account_id": "account", "sender_name": "张三",
    }})
    assert (summary.source, summary.source_name, summary.channel_account_id, text) == ("channel", "张三", "account", "消息")


def test_runtime_notice_opens_the_prompt_the_model_received(item):
    """协作 steer 以 runtime_notice 落盘；点开看到的就是模型收到的提示词。"""
    prompt = "<system_reminder>\n团队协调者补充说明\n</system_reminder>"
    notice = item(prompt, kind="runtime_notice", payload_kind="text",
                  turn_id="turn-1", turn_scope="turn_member", wire_role="user",
                  producer_ref={"producer_kind": "runtime", "producer_id": "steer", "invocation_id": "exec-1"})
    content, = item_contents(notice)
    assert (content.name, content.encoding, content.content) == ("context", "utf-8", prompt)
