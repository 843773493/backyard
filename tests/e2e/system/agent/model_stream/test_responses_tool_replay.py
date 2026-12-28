"""验证 Responses reasoning、工具调用和最终文本的完整 replay 链路。"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
import pytest

from app.testing.model_stream import StreamScenario, load_scenario
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import (
    patch_main_thread_selection,
    read_llm_request_logs,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.messages import last_assistant_message

FIXTURE_ROOT = Path.cwd() / "tests" / "fixtures" / "model_stream"
SCENARIO_ID = "responses-reasoning-tool"
EXPECTED_FINAL_TEXT = (
    "OpenAI Responses 工具已经返回，我核对了 OpenAI Responses 文件内容，"
    "现在给出 OpenAI Responses 可复查的结论。"
)
EXPECTED_FIRST_EVENTS = [
    "response.created",
    "response.output_item.added",
    "response.reasoning_summary_part.added",
    "response.reasoning_summary_text.delta",
    "response.reasoning_summary_text.delta",
    "response.reasoning_summary_text.delta",
    "response.reasoning_summary_text.delta",
    "response.reasoning_summary_part.done",
    "response.output_item.done",
    "response.output_item.added",
    "response.function_call_arguments.delta",
    "response.function_call_arguments.delta",
    "response.function_call_arguments.delta",
    "response.function_call_arguments.done",
    "response.output_item.done",
    "response.completed",
]
EXPECTED_SECOND_EVENTS = [
    "response.created",
    "response.output_item.added",
    "response.reasoning_summary_part.added",
    "response.reasoning_summary_text.delta",
    "response.reasoning_summary_text.delta",
    "response.reasoning_summary_text.delta",
    "response.reasoning_summary_part.done",
    "response.output_item.done",
    "response.output_item.added",
    "response.content_part.added",
    "response.output_text.delta",
    "response.output_text.delta",
    "response.output_text.delta",
    "response.output_text.done",
    "response.content_part.done",
    "response.output_item.done",
    "response.completed",
]
MODEL_STREAM_CONFIG_NAME = "model_stream_responses.jsonc"


def _validate_recorded_data(scenario: StreamScenario) -> dict[str, object]:
    assert scenario.cassette.metadata["protocol"] == "openai_responses_sse"
    assert len(scenario.cassette.interactions) == 2

    first, second = scenario.cassette.interactions
    assert [frame.event for frame in first.response.frames] == EXPECTED_FIRST_EVENTS
    assert [frame.event for frame in second.response.frames] == EXPECTED_SECOND_EVENTS

    reasoning_item = next(
        frame.payload["item"]
        for frame in first.response.frames
        if frame.event == "response.output_item.done"
        and frame.payload["item"]["type"] == "reasoning"
    )
    assert reasoning_item["type"] == "reasoning"
    assert reasoning_item["summary"][0]["text"] == (
        "OpenAI Responses 先确认待读取的文件，再检查工具返回的证据，"
        "确认内容和当前问题一致后，再发起一次明确的 OpenAI Responses 工具调用。"
    )
    assert reasoning_item["encrypted_content"] == "encrypted-reasoning-tool"

    argument_deltas = [
        frame.payload["delta"]
        for frame in first.response.frames
        if frame.event == "response.function_call_arguments.delta"
    ]
    assert json.loads("".join(argument_deltas)) == {"path": "README.md"}
    function_call_item = next(
        frame.payload["item"]
        for frame in first.response.frames
        if frame.event == "response.output_item.done"
        and frame.payload["item"]["type"] == "function_call"
    )
    assert function_call_item == {
        "id": "fc_reasoning_tool",
        "type": "function_call",
        "status": "completed",
        "call_id": "call_reasoning_tool",
        "name": "read_file",
        "arguments": "{\"path\":\"README.md\"}",
    }

    final_message = next(
        frame.payload["item"]
        for frame in second.response.frames
        if frame.event == "response.output_item.done"
        and frame.payload["item"]["type"] == "message"
    )
    assert final_message["type"] == "message"
    assert final_message["content"][0]["text"] == EXPECTED_FINAL_TEXT
    second_reasoning_item = next(
        frame.payload["item"]
        for frame in second.response.frames
        if frame.event == "response.output_item.done"
        and frame.payload["item"]["type"] == "reasoning"
    )
    assert second_reasoning_item["type"] == "reasoning"
    assert second_reasoning_item["summary"][0]["text"] == (
        "OpenAI Responses 先核对工具结果，确认它和请求目标相符，"
        "再整理一份 OpenAI Responses 最终答复。"
    )
    assert second_reasoning_item["encrypted_content"] == "encrypted-reasoning-tool-2"
    terminal_payload = second.response.frames[-1].payload
    assert terminal_payload["type"] == "response.completed"
    assert terminal_payload["response"]["output"][1]["type"] == "message"

    review: dict[str, object] = {
        "scenario_id": scenario.scenario_id,
        "asset_path": str(scenario.asset_path.relative_to(Path.cwd())),
        "interaction_count": len(scenario.cassette.interactions),
        "cassette": scenario.cassette.raw,
        "checks": {
            "reasoning_summary": True,
            "encrypted_reasoning": True,
            "tool_call_arguments": True,
            "tool_result": True,
            "tool_call_event_sequence": True,
            "final_message": True,
        },
    }
    return review


def _write_review_artifact(review: dict[str, object]) -> Path:
    output_path = (
        TestRunContext.from_test_file(Path(__file__)).artifacts_dir
        / "responses-reasoning-tool-e2e-review.json"
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(review, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return output_path


@pytest.mark.asyncio
async def test_responses_replay_records_reasoning_and_tool_call_loop(
    gateway_client: httpx.AsyncClient,
    responses_tool_run: Callable[[str, str], Awaitable[tuple[str, list[dict]]]],
    received_requests: Callable[[StreamScenario, list[dict]], list[dict]],
) -> None:
    client = gateway_client
    scenario = load_scenario(FIXTURE_ROOT, SCENARIO_ID)
    review = _validate_recorded_data(scenario)

    create_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Responses reasoning tool replay E2E", "agent_id": "default"},
    )
    assert create_response.status_code == 200, create_response.text
    session_id = create_response.json()["data"]["session_id"]

    provider_response = await patch_main_thread_selection(client, session_id, model_plan_id="backup-3")
    assert provider_response.status_code == 200, provider_response.text
    assert provider_response.json()["data"]["model_plan_id"] == "backup-3"

    job_id, events = await responses_tool_run(
        session_id,
        "请先读取当前工作区的 README.md，然后只回复最终结论，"
        "不要补充其它解释。",
    )
    job = await wait_for_job_done(client, job_id)
    assert job["status"] in {"completed", "succeeded"}
    event_types = [event.get("type") for event in events]
    assert event_types[-1] == "stream.completed"
    assert events[-1]["payload"]["terminal_outcome"] == "completed"
    tool_call = next(event["payload"] for event in events if event["type"] == "tool_call.completed")
    tool_start_payload = next(event["payload"] for event in events if event["type"] == "tool.started")
    tool_end_payload = next(event["payload"] for event in events if event["type"] == "tool.completed")
    assert tool_start_payload["tool_name"] == "read_file"
    assert tool_call["arguments_complete"] is True
    assert tool_call["tool_call_id"] == tool_start_payload["tool_call_id"] == tool_end_payload["tool_call_id"]
    assert tool_end_payload["tool_name"] == "read_file"
    assert tool_end_payload["status"] == "completed"
    assert "# 统一测试工作区" in str(tool_end_payload["result"])
    reasoning_stream_texts = [
        event["payload"]["text"]
        for event in events
        if event["type"] == "block.delta"
        and event["payload"]["carrier_type"] == "reasoning"
        and event["payload"]["operation"] == "append"
    ]
    reasoning_stream_text = "".join(reasoning_stream_texts)
    assert (
        "OpenAI Responses 先确认待读取的文件，再检查工具返回的证据，"
        "确认内容和当前问题一致后，再发起一次明确的 OpenAI Responses 工具调用。"
        in reasoning_stream_text
    )
    assert (
        "OpenAI Responses 先核对工具结果，确认它和请求目标相符，"
        "再整理一份 OpenAI Responses 最终答复。"
        in reasoning_stream_text
    )

    messages_response = await client.get(f"/api/v1/sessions/{session_id}/messages")
    assert messages_response.status_code == 200, messages_response.text
    messages = messages_response.json()["data"]["items"]
    assert last_assistant_message(messages) == EXPECTED_FINAL_TEXT

    logs = await read_llm_request_logs(client, session_id)
    assert len(logs) == 2
    assert all(log["job_id"] == job_id for log in logs)
    upstream_attempts = [
        log["upstream"]["attempts"][0]
        for log in logs
    ]
    assert [attempt["call_type"] for attempt in upstream_attempts] == [
        "aresponses",
        "aresponses",
    ]
    assert all(attempt["provider"] == "openai" for attempt in upstream_attempts)
    cassette = scenario.cassette
    for log, attempt, interaction in zip(logs, upstream_attempts, cassette.interactions, strict=True):
        assert attempt["model"] == interaction.request.match["model"]
        assert attempt["api_base"] == interaction.request.url.removesuffix("/responses")
        terminal = interaction.response.frames[-1].payload["response"]
        assert attempt["response"]["usage"] == terminal["usage"]
        assert attempt["response"]["status"] == terminal["status"]
        result = log["response"]["result"][0]
        assert attempt["response"]["id"] == result["response_metadata"]["id"]
        reasoning = result["content"][0]["reasoning_items"][0]
        assert reasoning["encrypted_content"] == terminal["output"][0]["encrypted_content"]
    requests = received_requests(scenario, upstream_attempts)
    outputs = [interaction.response.frames[-1].payload["response"]["output"] for interaction in cassette.interactions]
    assert requests[0]["input"][-1]["role"] == "user"
    assert requests[1]["input"][-1]["type"] == "function_call_output"
    assert "# 统一测试工作区" in str(requests[1]["input"][-1]["output"])
    assert outputs[0][0]["type"] == "reasoning"
    assert outputs[0][1]["type"] == "function_call"
    assert outputs[0][1]["name"] == "read_file"
    assert outputs[0][1]["arguments"] == (
        "{\"path\":\"README.md\"}"
    )
    assert outputs[1][1]["type"] == "message"
    assert outputs[1][1]["content"][0]["text"] == (
        EXPECTED_FINAL_TEXT
    )
    assert outputs[1][0]["type"] == "reasoning"
    assert outputs[1][0]["summary"][0]["text"] == (
        "OpenAI Responses 工具已经返回，我核对了 OpenAI Responses 文件内容，"
        "现在整理一份 OpenAI Responses 可复查的最终答复。"
    )
    assert outputs[1][0]["encrypted_content"] == (
        "encrypted-reasoning-tool-2"
    )
    assert [
        item.get("type", "message") for item in requests[1]["input"]
    ] == cassette.interactions[1].request.match["input_types"]
    replayed_reasoning = next(
        item for item in requests[1]["input"] if item.get("type") == "reasoning"
    )
    first_reasoning = outputs[0][0]
    assert replayed_reasoning["summary"] == first_reasoning["summary"]

    review["observed"] = {
        "session_id": session_id,
        "job_id": job_id,
        "job_status": job["status"],
        "stream_event_types": event_types,
        "stream_reasoning": reasoning_stream_texts,
        "assistant_text": last_assistant_message(messages),
        "tool_call_start": tool_start_payload,
        "tool_call_end": {
            "tool_name": tool_end_payload["tool_name"],
            "status": tool_end_payload["status"],
            "result_preview": str(tool_end_payload["result"])[:120],
        },
        "upstream_tool_result_preview": str(
            requests[1]["input"][-1]["output"]
        )[:120],
        "replayed_summary": replayed_reasoning["summary"],
        "stream_contains_tool_call": (
            "tool.started" in event_types and "tool.completed" in event_types
        ),
        "llm_request_log_count": len(logs),
        "upstream": [
            {
                "call_type": attempt["call_type"],
                "provider": attempt["provider"],
                "model": attempt["model"],
                "api_base": attempt["api_base"],
                "input_last_type": body["input"][-1].get("type", "message"),
                "response_output_types": [
                    item["type"] for item in output
                ],
                "reasoning_summary": output[0]["summary"][0][
                    "text"
                ],
            }
            for attempt, body, output in zip(upstream_attempts, requests, outputs, strict=True)
        ],
    }
    review_path = _write_review_artifact(review)
    print(f"Responses reasoning/tool E2E 数据审查产物: {review_path}")
