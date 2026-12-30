"""工具结束事件的执行状态判定：显式失败不能被当成成功。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessageChunk, ToolMessage

from app.agents.tool_result_text import (
    ProgramReport,
    ToolFailure,
    model_tool_message,
    tool_output_status,
    tool_result,
)
from app.services.orchestration.event_stream.tool_events import (
    activity_result_detail,
)
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime


@pytest.mark.parametrize("value", [{"status": "failed"}, {"status": "error", "ok": False},
                                   {"state": "unknown"}, [], None, {}, "Error: 文件原文"])
def test_success_is_independent_of_business_fields(value):
    message = ToolMessage(content=value if isinstance(value, str) else json.dumps(value), name="lookup", tool_call_id="id")
    assert tool_output_status(message) == "success"
    assert json.loads(model_tool_message(message).content) == {"status": "success", "result": value}


def test_owner_failure_and_activity_share_conclusion():
    message = ToolMessage(content='{"ok": false}', artifact=ToolFailure("DEBUG_TOOL_FAILED", "适配器已退出"),
                          name="invoke_extension_tool", tool_call_id="id")
    assert tool_output_status(message) == "error"
    result = tool_result(message)
    assert result["result"] == {"ok": False}
    assert result["error"]["code"] == "DEBUG_TOOL_FAILED"
    detail = activity_result_detail(message.content, tool_name="start_debugging", agent_id="default", failed=True)
    assert detail["phase"] == "failed"


@pytest.mark.parametrize(("effect", "state", "status", "code"), [
    ("partial", "published", "partial", "write_failed"),
    ("unknown", "published", "partial", "tool_outcome_unknown"),
    ("unknown", "unknown", "error", "tool_outcome_unknown"),
    ("not_executed", "not_attempted", "error", "write_failed"),
])
def test_file_owner_evidence(effect, state, status, code):
    receipt = {"effect": effect, "code": "write_failed", "files": [{"state": state, "path": "target"}]}
    result = tool_result(ToolMessage(content=json.dumps(receipt), tool_call_id="id", name="apply_patch", status="error"))
    assert result["status"] == status and result["error"]["code"] == code
    assert result["result"] == receipt


@pytest.mark.parametrize(("statuses", "raised", "expected"), [
    ([], False, "success"), ([], True, "error"), (["error"], False, "error"),
    (["success"], True, "partial"), (["partial"], False, "partial"),
    (["error", "success"], False, "partial"), (["success", "success"], False, "success"),
])
def test_program_result_uses_ordered_evidence_even_when_clipped(statuses, raised, expected):
    calls = [{"sequence": i, "operation_id": f"op-{i}", "status": status,
              **({"error": {"code": "tool_outcome_unknown", "message": "未核实"}} if status == "error" else {})}
             for i, status in enumerate(statuses)]
    message = ToolMessage(content="正文已裁剪", tool_call_id="parent", name="run_code", artifact={
        "tool_output": {"read_path": "source"}, "original_tool_artifact": ProgramReport(calls[::-1], "脚本中断" if raised else None),
    })
    projected = model_tool_message(message)
    value = json.loads(projected.content)
    assert value["status"] == expected and "calls" not in value
    assert value["result"] == "正文已裁剪" and projected.artifact == {"tool_output": {"read_path": "source"}}
    if "error" in statuses:
        assert value["error"]["code"] == "tool_outcome_unknown" and "op-0" in value["error"]["message"]


@pytest.fixture
async def tool_status_runtime():
    writer = SimpleNamespace(emit=AsyncMock(), turn_stream_id="stream_declared_failure")
    sink = AsyncMock()
    runtime = MessageStreamRuntime(writer, canonical_item_sink=AsyncMock(), tool_result_sink=sink)
    await runtime.start_model("model_declared_failure", "primary")
    await runtime.accept_message_chunk(AIMessageChunk(content="", tool_call_chunks=[{
        "index": 0, "id": "call_failure", "name": "apply_patch", "args": "{}",
    }]))
    await runtime.finish_model()
    call_id = runtime.claim_tool_call_id("model_declared_failure", "call_failure")
    await runtime.start_tool(tool_execution_id="attempt_failure", tool_call_id=call_id, tool_name="apply_patch")
    return runtime, sink


@pytest.mark.parametrize("content", ['{"status":"error","code":"capability_denied"}', '{"ok":false}'])
async def test_request_first_completion_preserves_declared_failure(tool_status_runtime, content):
    runtime, sink = tool_status_runtime
    await runtime.complete_tool_from_message(
        ToolMessage(content=content, tool_call_id="call_failure", name="apply_patch", status="error"),
        model_call_id="model_declared_failure",
    )
    completion, = sink.await_args.args
    assert completion.tool_outcome == "failure"
    assert completion.content == content
    assert completion.tool_call_id == "model_declared_failure:tool-call:call_failure"


def test_program_model_returns_only_selection_even_for_one_hundred_calls():
    calls = [{"sequence": i, "operation_id": f"op-{i}", "status": "success", "result": {"private": i}}
             for i in range(100)]
    for selected in (100, {"calls": ["用户定义"]}):
        message = ToolMessage(content=json.dumps(selected), tool_call_id="parent", name="run_code",
                              artifact=ProgramReport(calls))
        assert json.loads(model_tool_message(message).content) == {"status": "success", "result": selected}
    calls[23].update(status="error", error={"code": "tool_outcome_unknown", "message": "核查原操作"})
    projected = json.loads(model_tool_message(message).content)
    assert projected["status"] == "partial"
    assert projected["error"]["affected"] == [{
        "sequence": 23, "operation_id": "op-23", "error": calls[23]["error"],
    }]
    assert projected["error"]["succeeded"] == 99 and "calls" not in projected
