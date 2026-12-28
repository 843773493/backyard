"""会话上下文压缩端到端测试。"""
from __future__ import annotations

import asyncio
import json
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from app.core.path_utils import catalog_provider_scope
from app.core.session_catalog_components import build_session_catalog_components
from app.core.workspace_identity import read_workspace_id
from app.domain.itemized.hashing import sha256_jcs
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import (
    read_llm_request_logs,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.model_stream.config import (
    gateway_client as gateway_client,  # noqa: PLC0414
)
from tests.support.model_stream.config import (
    live_workspace_config as live_workspace_config,  # noqa: PLC0414
)
from tests.support.model_stream.live_requests import (
    live_composition,
    read_live_requests,
)
from tests.support.sealed_request_audit import assert_provider_wire


@pytest.fixture(scope="module")
def live_artifacts(request: pytest.FixtureRequest) -> Path:
    return TestRunContext.from_test_file(request.path).run_root / "artifacts"


@pytest.fixture(scope="module")
def e2e_backend_composition(live_artifacts: Path) -> tuple[str, dict[str, str]]:
    return live_composition(live_artifacts)


def _sent_messages(saver: RolloutCheckpointSaver, artifacts: Path, log: dict) -> list[dict]:
    attempts = log["upstream"]["attempts"]
    assert not log["upstream"].get("__backyard_truncated__")
    assert all("request" not in attempt for attempt in attempts)
    successful, = [attempt for attempt in attempts if attempt["error"] is None]
    assert successful == attempts[-1] and successful["response"] is not None
    ref = successful["sealed_dispatch"]
    call = ref["callback_model_call_id"]
    assert {message["response_metadata"]["model_call_id"] for message in log["response"]["result"]} == {call}
    assert ref["session_id"] == log["session_id"] and ref["thread_id"] == log["request"]["thread_id"]
    snapshot = saver.get_context_assembly(
        ref["session_id"], ref["thread_id"], assembly_id=ref["assembly_id"], checkpoint_ns=ref["checkpoint_ns"],
    )
    wire = assert_provider_wire(successful, saver, snapshot, artifacts=artifacts, replay=None)
    assert all(not capture["has_prompt_cache_key"] for capture in read_live_requests(artifacts, call))
    return wire["messages"]


async def _send_message(
    client: httpx.AsyncClient,
    session_id: str,
    content: str,
) -> str:
    response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": content},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }),
    )
    assert response.status_code == 200
    job_id = response.json()["data"]["job_id"]
    job = await wait_for_job_done(client, job_id, max_attempts=90)
    assert job["status"] in {"completed", "succeeded"}
    return job_id


async def _job_llm_log(client: httpx.AsyncClient, session_id: str, job_id: str) -> dict:
    logs = await read_llm_request_logs(client, session_id)
    matching = [log for log in logs if log["job_id"] == job_id]
    assert matching
    return matching[-1]


async def _ready_summary(client: httpx.AsyncClient, compact: dict) -> dict:
    session, thread, task = compact["session_id"], compact["thread_id"], compact["task_id"]
    assert task
    async with (
        asyncio.timeout(180),
        client.stream("GET", f"/api/v1/sessions/{session}/threads/{thread}/compaction/events") as stream,
    ):
        assert stream.status_code == 200, await stream.aread()
        async for line in stream.aiter_lines():
            event = json.loads(line)
            if event.get("event") != "compaction_status":
                continue
            status = event["data"]
            assert (status["session_id"], status["thread_id"], status["task_id"]) == (session, thread, task)
            assert status["status"] != "failed", status["error"]
            if status["status"] == "ready":
                break
        else:
            pytest.fail("压缩候选就绪前状态流已结束")

    # 候选由独立派生执行生成。备用 Provider 失败也会单独留痕，只有成功请求可作为摘要证据。
    logs = await read_llm_request_logs(client, session)
    summary, = [
        row for row in logs
        if row["request"]["purpose"] == "compaction"
        and row["request"]["derived_reference"]["task_id"] == task
        and row["response"]["error"] is None
    ]
    request = summary["request"]
    assert (request["session_id"], request["thread_id"], request["turn_id"]) == (session, thread, None)
    dispatch = summary["upstream"]["attempts"][-1]["sealed_dispatch"]
    assert dispatch["execution_id"] == request["execution_id"]
    assert dispatch["attempt_key"] == f"{request['derived_reference']['plan_id']}:{dispatch['callback_model_call_id']}"
    return summary


def _cache_read_tokens(log: dict) -> int:
    results = log.get("response", {}).get("result", [])
    assert results, "LLM 日志缺少响应消息"
    usage = results[-1].get("usage_metadata")
    assert isinstance(usage, dict), "LLM 响应缺少 usage_metadata"
    details = usage.get("input_token_details") or {}
    assert isinstance(details, dict), "input_token_details 类型无效"
    value = details.get("cache_read", 0)
    assert isinstance(value, int) and value >= 0
    return value


def _message_content_text(message: dict) -> str:
    content = message.get("content", "")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise TypeError(f"模型日志消息 content 类型无效: {type(content).__name__}")
    texts: list[str] = []
    for block in content:
        if isinstance(block, str):
            texts.append(block)
        elif isinstance(block, dict) and isinstance(block.get("text"), str):
            texts.append(block["text"])
    return "\n".join(texts)


def _assert_compaction_history(
    first: list[dict], second: list[dict], last: list[dict], summary: list[dict],
    third: list[dict], fourth: list[dict], *, materials: list[str],
    stable_material: str, second_material: str, summary_text: str, retained_answer: str,
) -> None:
    # 摘要模型收到旧前缀和尾部摘要指令。留给主对话的最后一轮不在本次覆盖范围内。
    root = first[:-1]
    assert root and stable_material in _message_content_text(first[-1])
    assert second_material in _message_content_text(second[-1])
    assert sha256_jcs(first) == sha256_jcs(second[:len(first)])
    assert sha256_jcs(second) == sha256_jcs(last[:len(second)])
    assert sha256_jcs(summary[:-1]) == sha256_jcs(last[:-1])
    assert [_message_content_text(item) for item in summary[len(second):-1] if item["role"] == "user"] == materials[:-1]
    assert summary[-1]["role"] == "user" and "<system_reminder>" in _message_content_text(summary[-1])
    assert _message_content_text(last[-1]) == materials[-1]

    # 实际采用后旧材料由摘要替换，根前缀、未覆盖的末轮和两个新增输入都必须完整保留。
    assert sha256_jcs(third[:len(root)]) == sha256_jcs(root)
    replacement, retained, *answer, current = third[len(root):]
    assert summary_text and summary_text in _message_content_text(replacement)
    assert replacement["role"] == "user" and retained == last[-1]
    assert answer and all(item["role"] == "assistant" for item in answer)
    assert "".join(map(_message_content_text, answer)) == retained_answer
    assert current["role"] == "user" and _message_content_text(current) == "压缩后继续对话，只回复 CACHE-THIRD，不要调用工具。"
    assert sha256_jcs(fourth[:len(third)]) == sha256_jcs(third)
    assert fourth[-1]["role"] == "user" and _message_content_text(fourth[-1]) == "继续压缩后的对话，只回复 CACHE-FOURTH，不要调用工具。"


@pytest.mark.asyncio
@pytest.mark.upstream("model", live_only=True)
async def test_workspace_agents_change_flows_through_context_source_items(
    gateway_client: httpx.AsyncClient,
    e2e_workspace_root_path: str,
):
    client = gateway_client
    # D3-B 合同：AGENTS 不再进入 system prompt；首帧与 delta 均为 CSM 上下文 item。
    workspace_root = Path(e2e_workspace_root_path)
    agents_path = workspace_root / "AGENTS.md"
    initial_content = "# E2E AGENTS\n\n始终遵循 agents-cache-version-one。\n"
    changed_content = "# E2E AGENTS\n\n始终遵循 agents-cache-version-two。\n"
    agents_path.write_text(initial_content, encoding="utf-8")

    create_response = await client.post(
        "/api/v1/sessions",
        json={"title": "AGENTS Context Source E2E"},
    )
    assert create_response.status_code == 200
    session_id = create_response.json()["data"]["session_id"]

    first_job_id = await _send_message(
        client,
        session_id,
        "请只回复 FIRST_OK，不要调用工具。",
    )
    first_request = (await _job_llm_log(client, session_id, first_job_id))["request"]
    first_system = first_request["system_message"]
    assert first_system is not None
    assert "agents-cache-version-one" not in _message_content_text(first_system)
    first_messages_text = "\n".join(
        _message_content_text(message) for message in first_request["messages"]
    )
    assert "agents-cache-version-one" in first_messages_text

    agents_path.write_text(changed_content, encoding="utf-8")
    second_job_id = await _send_message(
        client,
        session_id,
        "请只回复 SECOND_OK，不要调用工具。",
    )
    second_request = (await _job_llm_log(client, session_id, second_job_id))["request"]
    second_messages_text = "\n".join(
        _message_content_text(message) for message in second_request["messages"]
    )
    assert "工作区 AGENTS.md 指令来源已按 delta 注入" in second_messages_text
    assert "+始终遵循 agents-cache-version-two。" in second_messages_text


@pytest.mark.asyncio
@pytest.mark.upstream("model", live_only=True)
async def test_cache_preserving_compaction_keeps_and_grows_upstream_cache_hit(
    live_artifacts: Path,
    e2e_workspace_root_path: str,
    gateway_client: httpx.AsyncClient,
):
    client = gateway_client
    create_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Cache Preserving Compact E2E"},
    )
    assert create_response.status_code == 200
    session_id = create_response.json()["data"]["session_id"]

    stable_material = "\n".join(
        f"缓存稳定资料-{index:04d}：该行必须保持原样。" for index in range(260)
    )
    first_job_id = await _send_message(
        client,
        session_id,
        f"记住以下稳定资料，只回复 CACHE-FIRST，不要调用工具。\n{stable_material}",
    )
    first_log = await _job_llm_log(client, session_id, first_job_id)

    second_material = "，".join(f"第二轮-{index:04d}" for index in range(180))
    second_job_id = await _send_message(
        client,
        session_id,
        f"继续记住这些内容，只回复 CACHE-SECOND，不要调用工具：{second_material}",
    )
    second_log = await _job_llm_log(client, session_id, second_job_id)
    second_cached_tokens = _cache_read_tokens(second_log)

    materials = [
        f"保留第 {index} 份维护约束，后续仍要检查它。只回复 ACK-{index}，不要调用工具或主动压缩。\n"
        + f"压缩历史资料-{index:02d}。" * 90
        for index in range(8)
    ]
    for material in materials:
        last_job_id = await _send_message(client, session_id, material)
    last_log = await _job_llm_log(client, session_id, last_job_id)
    compact_response = await client.post(
        f"/api/v1/sessions/{session_id}/compact",
        timeout=120,
    )
    assert compact_response.status_code == 200
    compact_result = compact_response.json()["data"]
    assert compact_result["status"] == "scheduled"
    assert compact_result["strategy"] is None
    assert compact_result["effective_message_count_after"] == (
        compact_result["effective_message_count_before"]
    )
    assert compact_result["summarized_message_count"] == 0

    assert (compact_result["session_id"], compact_result["thread_id"]) == (session_id, second_log["request"]["thread_id"])
    summary_log = await _ready_summary(client, compact_result)
    third_job_id = await _send_message(
        client,
        session_id,
        "压缩后继续对话，只回复 CACHE-THIRD，不要调用工具。",
    )
    third_log, = [row for row in await read_llm_request_logs(client, session_id) if row["job_id"] == third_job_id]
    assert third_log["request"]["purpose"] == "agent"
    assert third_log["request"]["thread_id"] == compact_result["thread_id"]
    assert summary_log["job_id"] != third_job_id
    assert summary_log["request"]["execution_id"] != third_log["request"]["execution_id"]
    summary_cached_tokens = _cache_read_tokens(summary_log)
    third_cached_tokens = _cache_read_tokens(third_log)

    fourth_job_id = await _send_message(
        client,
        session_id,
        "继续压缩后的对话，只回复 CACHE-FOURTH，不要调用工具。",
    )
    fourth_log = await _job_llm_log(client, session_id, fourth_job_id)
    fourth_cached_tokens = _cache_read_tokens(fourth_log)

    workspace = Path(e2e_workspace_root_path)
    sessions = workspace / ".bkyd/sessions"
    with (
        closing(build_session_catalog_components(sessions, read_workspace_id(workspace), read_only=True)) as catalog,
        catalog_provider_scope(catalog),
        RolloutCheckpointSaver(sessions) as saver,
    ):
        first, second, last, summary, third, fourth = (
            _sent_messages(saver, live_artifacts, log)
            for log in (first_log, second_log, last_log, summary_log, third_log, fourth_log)
        )

    _assert_compaction_history(
        first, second, last, summary, third, fourth, materials=materials,
        stable_material=stable_material, second_material=second_material,
        summary_text=_message_content_text(summary_log["response"]["result"][-1]),
        retained_answer=_message_content_text(last_log["response"]["result"][-1]),
    )
    assert second_cached_tokens > 0
    assert summary_cached_tokens >= second_cached_tokens, {
        "second_cached_tokens": second_cached_tokens,
        "summary_cached_tokens": summary_cached_tokens,
    }
    assert third_cached_tokens >= second_cached_tokens, {
        "second_cached_tokens": second_cached_tokens,
        "first_post_compaction_cached_tokens": third_cached_tokens,
    }
    assert fourth_cached_tokens > second_cached_tokens, {
        "second_cached_tokens": second_cached_tokens,
        "first_post_compaction_cached_tokens": third_cached_tokens,
        "next_post_compaction_cached_tokens": fourth_cached_tokens,
    }
