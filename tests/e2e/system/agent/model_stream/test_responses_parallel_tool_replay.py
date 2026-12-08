"""验证 Responses 交错双工具调用的完整 replay 链路。"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.testing.model_stream import load_scenario
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import (
    patch_main_thread_selection,
    read_llm_request_logs,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.messages import last_assistant_message

FIXTURE_ROOT = Path.cwd() / "tests" / "fixtures" / "model_stream"
SCENARIO_ID = "responses-reasoning-parallel-tool"
MODEL_STREAM_CONFIG_NAME = "model_stream_responses_parallel_tool.jsonc"
EXPECTED_TOOL_RESULTS = {
    "README.md": "# 统一测试工作区",
    "test.md": "# test.md",
}


def _load_parallel_cassette_review() -> dict[str, object]:
    scenario = load_scenario(FIXTURE_ROOT, SCENARIO_ID)
    assert scenario.cassette.metadata["protocol"] == "openai_responses_sse"
    assert len(scenario.cassette.interactions) == 2
    first, second = scenario.cassette.interactions

    first_events = [frame.event for frame in first.response.frames]
    assert first_events[6:12] == [
        "response.output_item.added",
        "response.output_item.added",
        "response.function_call_arguments.delta",
        "response.function_call_arguments.delta",
        "response.function_call_arguments.delta",
        "response.function_call_arguments.delta",
    ]
    assert [
        first.response.frames[index].payload["item_id"]
        for index in (8, 9, 10, 11)
    ] == [
        "fc_parallel_one",
        "fc_parallel_two",
        "fc_parallel_one",
        "fc_parallel_two",
    ]
    assert first.response.frames[-1].event == "response.completed"
    assert second.response.frames[-1].event == "response.completed"

    first_output = first.response.frames[-1].payload["response"]["output"]
    assert [item["type"] for item in first_output] == [
        "reasoning",
        "function_call",
        "function_call",
    ]
    assert {
        item["call_id"]: item["arguments"]
        for item in first_output
        if item["type"] == "function_call"
    } == {
        "call_parallel_one": '{"path":"README.md"}',
        "call_parallel_two": '{"path":"test.md"}',
    }
    assert second.response.frames[12].payload["item"]["type"] == "message"
    return {
        "scenario_id": scenario.scenario_id,
        "asset_path": str(scenario.asset_path.relative_to(Path.cwd())),
        "cassette": scenario.cassette.raw,
        "checks": {
            "interleaved_argument_deltas": True,
            "two_function_calls": True,
            "two_function_call_outputs": True,
            "final_message": True,
        },
    }


def _write_review_artifact(review: dict[str, object]) -> Path:
    output_path = (
        TestRunContext.from_test_file(Path(__file__)).artifacts_dir
        / "responses-reasoning-parallel-tool-e2e-review.json"
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(review, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return output_path


@pytest.mark.asyncio
async def test_responses_replay_runs_interleaved_parallel_tool_loop(
    gateway_client: httpx.AsyncClient,
) -> None:
    client = gateway_client
    review = _load_parallel_cassette_review()

    create_response = await client.post(
        "/api/v1/sessions",
        json={
            "title": "Responses interleaved parallel tool replay E2E",
            "agent_id": "default",
        },
    )
    assert create_response.status_code == 200, create_response.text
    session_id = create_response.json()["data"]["session_id"]

    provider_response = await patch_main_thread_selection(client, session_id, model_plan_id="backup-3")
    assert provider_response.status_code == 200, provider_response.text
    assert provider_response.json()["data"]["model_plan_id"] == "backup-3"

    message_response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {
                "content": (
                    "请并行读取当前工作区的 README.md 和 test.md，"
                    "两个工具都完成后只回复两个工具都已完成，不要补充其它解释。"
                )
            },
            "run": {"mode": "single_agent", "agent_id": "default"},
        }),
    )
    assert message_response.status_code == 200, message_response.text
    accepted = message_response.json()["data"]
    job_id, turn_id = accepted["job_id"], accepted["turn_id"]
    job = await wait_for_job_done(client, job_id)
    assert job["status"] in {"completed", "succeeded"}
    stream_response = await client.get(
        f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream/events",
    )
    assert stream_response.status_code == 200, stream_response.text
    events = stream_response.json()["data"]
    event_types = [event["type"] for event in events]
    assert event_types[-1] == "stream.completed"
    starts = [event for event in events if event["type"] == "tool.started"]
    ends = [event for event in events if event["type"] == "tool.completed"]
    assert len(starts) == len(ends) == 2
    assert {event["tool_attempt_id"] for event in starts} == {event["tool_attempt_id"] for event in ends}
    assert all(event["payload"]["tool_name"] == "read_file" for event in starts + ends)
    assert all(event["payload"]["status"] == "completed" for event in ends)
    assert max(event["event_seq"] for event in starts) < min(event["event_seq"] for event in ends)

    reasoning_text = "".join(
        event["payload"]["text"]
        for event in events
        if event["type"] == "block.delta"
        and event["payload"]["carrier_type"] == "reasoning"
        and event["payload"]["operation"] == "append"
    )
    assert reasoning_text == "先并行读取两个文件，再根据结果作答。两个文件都已读取，正在汇总结果。"

    messages_response = await client.get(f"/api/v1/sessions/{session_id}/messages")
    assert messages_response.status_code == 200, messages_response.text
    messages = messages_response.json()["data"]["items"]
    assert last_assistant_message(messages) == "两个工具都已完成，文件内容已核对。"

    logs = await read_llm_request_logs(client, session_id)
    assert len(logs) == 2
    attempts = [log["upstream"]["attempts"][0] for log in logs]
    assert all(attempt["call_type"] == "aresponses" for attempt in attempts)
    first_response_output = attempts[0]["response"]["output"]
    assert [item["type"] for item in first_response_output] == [
        "reasoning",
        "function_call",
        "function_call",
    ]
    second_request_input = attempts[1]["request"]["input"]
    assert [item.get("type", "message") for item in second_request_input] == [
        "message",
        "message",
        "message",
        "reasoning",
        "function_call",
        "function_call",
        "function_call_output",
        "function_call_output",
    ]
    tool_outputs = {
        item["call_id"]: item["output"]
        for item in second_request_input
        if item.get("type") == "function_call_output"
    }
    paths = {
        item["call_id"]: json.loads(item["arguments"])["path"]
        for item in first_response_output
        if item["type"] == "function_call"
    }
    assert paths == {"call_parallel_one": "README.md", "call_parallel_two": "test.md"}
    assert tool_outputs.keys() == paths.keys()
    for call_id, path in paths.items():
        assert EXPECTED_TOOL_RESULTS[path] in str(tool_outputs[call_id])
    replayed_reasoning = next(item for item in second_request_input if item.get("type") == "reasoning")
    assert replayed_reasoning["summary"] == first_response_output[0]["summary"]
    assert attempts[1]["response"]["output"][0]["type"] == "reasoning"
    assert attempts[1]["response"]["output"][1]["type"] == "message"

    review["observed"] = {
        "session_id": session_id,
        "job_id": job_id,
        "job_status": job["status"],
        "trace_event_types": event_types,
        "tool_paths": sorted(paths.values()),
        "trace_reasoning": reasoning_text,
        "assistant_text": last_assistant_message(messages),
        "upstream_tool_output_call_ids": sorted(tool_outputs),
    }
    review_path = _write_review_artifact(review)
    print(f"Responses 交错双工具 E2E 数据审查产物: {review_path}")
