"""固定 Chat SSE 经真实消息入口续跑，核对第二次实收请求和已提交工具结果。"""

from collections.abc import Mapping

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from app.services.mapping.itemized.canonical_langchain import project_canonical_items
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _composer_job,
    _send,
    _wire_text,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414
)
from tests.support.api_helpers import create_session

_INVALID = ("broken", "write_todos", '{"todos":broken}')
_READ = ("read", "read_file", '{"path":"README.md"}')


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize(("batch", "expected"), [
    pytest.param([_INVALID], {}, id="invalid-only"),
    pytest.param([_INVALID, _READ], {"read": "统一测试工作区"}, id="mixed"),
    # LangChain 流式解析会补齐右括号，原参数校验仍须拒绝这个已声明调用。
    pytest.param([("partial", "write_todos", '{"todos":[]')], {"partial": "JSON"}, id="partial"),
    pytest.param([("first", "write_todos", '{"todos":[]}'), ("second", "write_todos", '{"todos":[]}')],
                 {"first": "parallel", "second": "parallel"}, id="parallel-todos"),
])
async def test_validation_reaches_next_request_without_orphan_results(
    source_case: RuntimeSourceCase, batch: list[tuple[str, str, str]], expected: dict[str, str],
) -> None:
    case = source_case
    session = await create_session(case.client, "工具参数校验续跑")
    thread = await case.container.session_service.resolve_main_thread(session)
    calls = [
        {"index": index, "id": call_id, "type": "function", "function": {"name": name, "arguments": raw}}
        for index, (call_id, name, raw) in enumerate(batch)
    ]
    first, second = await case.plan(session, [{"tool_calls": calls}, {"content": "已收到纠错信息。"}], thread_id=thread)
    await _composer_job(case, await _send(case, session, "检查工具参数并读取可用结果"))
    assert case.call_count(session, thread) == 2
    invoked = [event["operation_id"] for event in case.control.events if event["phase"] == "agent.tool.before_invoke"]
    assert invoked == ([f"{first}:tool-call:read"] if _READ in batch else [])

    wire = case.request(second)["messages"]
    assert isinstance(wire, list)
    assert [call["id"] for message in wire for call in message.get("tool_calls", [])] == list(expected)
    replies = [message for message in wire if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in replies] == list(expected)
    for reply in replies:
        assert expected[reply["tool_call_id"]] in _wire_text(reply["content"])

    saver = case.container.checkpointer
    items = saver.read_canonical_items(session, thread)
    restored = project_canonical_items(items, include_runtime_notices=True)
    invalid = [call for message in restored if isinstance(message, AIMessage) for call in message.invalid_tool_calls]
    notices = [message for message in restored if message.response_metadata.get("structured_prompt_kind") == "tool_call_validation"]
    if _INVALID in batch:
        assert [(call["id"], call["name"], call["args"]) for call in invalid] == [_INVALID]
        notice, = notices
        assert "broken" in notice.text and "write_todos" in notice.text and "JSON" in notice.text
        assert sum(notice.text in _wire_text(message["content"]) for message in wire if message["role"] == "user") == 1
    else:
        assert not invalid and not notices
    assert [call["id"] for message in restored if isinstance(message, AIMessage) for call in message.tool_calls] == list(expected)
    assert [(m.tool_call_id, m.status) for m in restored if isinstance(m, ToolMessage)] == [
        (key, "success" if key == "read" else "error") for key in expected
    ]
    # 执行结果和请求投影都必须归属原声明，不能仅靠投影去重掩盖孤立回执。
    committed = {}
    for item in items:
        if item.semantic_kind != "tool_result":
            continue
        assert item.status == "completed" and isinstance(item.payload, Mapping)
        assert item.projection_identity is not None and item.projection_identity.model_call_id == first
        key = item.payload["tool_call_id"].removeprefix(f"{first}:tool-call:")
        assert key in expected
        assert item.payload["tool_outcome"] == ("success" if key == "read" else "failure")
        if item.projection_identity.projection_message_id is None:
            assert key not in committed
            committed[key] = item.item_id
    assert committed == {key: saver.committed_tool_result_id(session, thread, first, key) for key in expected}
