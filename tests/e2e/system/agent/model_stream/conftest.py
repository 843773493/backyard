from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
import pytest

from app.testing.model_stream import StreamScenario
from configs.runtime import read_jsonc_object
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.model_stream.config import gateway_client
from tests.support.ports import TestFilePorts
from tests.support.trace import read_trace_events_until

__all__ = ["gateway_client"]


@pytest.fixture(scope="module")
def e2e_backend_composition(
    e2e_service_ports: TestFilePorts, e2e_workspace_config_path: str,
) -> tuple[str, dict[str, str]]:
    # 留出第三条额度，意外多发一轮时不能被默认的单条保留策略掩盖。
    path = Path(e2e_workspace_config_path)
    config = read_jsonc_object(path)
    config["settings"]["workspace"]["logging"] = {"llm_requests": {"retention": {"max_records": 3}}}
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return "app.main:app", {
        "BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{e2e_service_ports.port(1)}",
        "BACKYARD_TEST_MODEL_STREAM_RECEIVER": "1",
    }


@pytest.fixture
def received_requests(request: pytest.FixtureRequest) -> Callable[[StreamScenario, list[dict]], list[dict]]:
    root = TestRunContext.from_test_file(request.path).run_root / "artifacts" / "model-stream"

    def read(scenario: StreamScenario, attempts: list[dict]) -> list[dict]:
        bodies = []
        for attempt, interaction in zip(attempts, scenario.cassette.interactions, strict=True):
            call_id = attempt["model_call_id"]
            record = json.loads((root / f"{call_id}.json").read_bytes())
            assert record["identity"]["model_call_id"] == call_id
            assert record["scenario_id"] == scenario.scenario_id
            assert record["interaction_index"] == interaction.index
            assert "request" not in attempt
            assert not {"choices", "output"} & attempt["response"].keys()
            bodies.append(record["request"])
        return bodies

    return read


@pytest.fixture
def responses_tool_run(
    gateway_client: httpx.AsyncClient, is_debug: bool,
) -> Callable[[str, str], Awaitable[tuple[str, list[dict]]]]:
    """先订阅再发送。完整回放超过内存重播窗口，结束后不能从零补读。"""
    async def run(session_id: str, prompt: str) -> tuple[str, list[dict]]:
        base = f"/api/v1/sessions/{session_id}"
        main = await gateway_client.get(f"{base}/main-thread")
        thread = main.raise_for_status().json()["data"]["thread_id"]
        async with asyncio.timeout(100000 if is_debug else 60), gateway_client.stream(
            "GET", f"{base}/threads/{thread}/transcript/events", timeout=None,
        ) as stream:
            lines = stream.raise_for_status().aiter_lines()
            initial = json.loads(await anext(lines))
            assert initial["event"] == "transcript.history_version"
            assert not initial["data"].get("active_turn_stream_id")
            response = await gateway_client.post(f"{base}/messages", json=with_message_run_operation_id({
                "message": {"content": prompt},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            accepted = response.raise_for_status().json()["data"]
            events = []
            async for line in lines:
                frame = json.loads(line)
                if frame["type"] == "heartbeat":
                    continue
                assert frame["type"] == "event"
                if frame["event"] in {"transcript.history_version", "transcript.context_notices"}:
                    continue
                event = frame["data"]
                assert event["turn_id"] == accepted["turn_id"]
                assert event["type"] == frame["event"] and event["event_seq"] == len(events) + 1
                events.append(event)
                if event["type"] == "stream.completed":
                    return accepted["job_id"], events
            raise AssertionError("Thread 正文流在 stream.completed 前关闭")

    return run


@pytest.fixture
def chat_tool_run(
    gateway_client: httpx.AsyncClient, is_debug: bool,
) -> Callable[[str], Awaitable[tuple[str, list[dict]]]]:
    async def run(session_id: str) -> tuple[str, list[dict]]:
        async with gateway_client.stream(
            "GET", f"/api/v1/sessions/{session_id}/traces/stream", timeout=None,
        ) as stream:
            assert stream.status_code == 200, await stream.aread()
            response = await gateway_client.post(
                f"/api/v1/sessions/{session_id}/messages",
                json=with_message_run_operation_id({
                    "message": {"content": "请先读取当前工作区的 README.md，然后只回复工具调用完成，不要补充其它解释。"},
                    "run": {"mode": "single_agent", "agent_id": "default"},
                }),
            )
            assert response.status_code == 200, response.text
            job_id = response.json()["data"]["job_id"]
            events = await read_trace_events_until(
                stream, lambda event: event["type"] == "agent_end", 100000 if is_debug else 60,
            )
            assert events and events[-1]["type"] == "agent_end", "Trace 流在 agent_end 前关闭"
            return job_id, events

    return run


@pytest.fixture(scope="module")
def e2e_model_stream_config_path(request: pytest.FixtureRequest) -> str:
    config_name = getattr(request.module, "MODEL_STREAM_CONFIG_NAME", None)
    if not isinstance(config_name, str) or not config_name:
        raise RuntimeError(
            "model stream E2E 模块必须声明非空 MODEL_STREAM_CONFIG_NAME: "
            f"{request.module.__name__}"
        )
    return str(
        Path.cwd()
        / "configs"
        / "tests"
        / "model_stream"
        / config_name
    )
