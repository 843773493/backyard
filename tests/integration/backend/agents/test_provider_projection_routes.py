"""工作区消息经真实模型路由、LiteLLM 与 HTTP，对照同一冻结材料的独立冷投影。"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from functools import partial
from time import monotonic

import pytest
from PIL import Image

from app.agents.model_retry_policy import ModelCooldowns
from app.domain.itemized.serialization import normalize_wire_request
from app.runtime.litellm_runtime import litellm
from app.services.infrastructure import config_service
from app.services.infrastructure.rollout_context.checkpoint.owner.context_owner import (
    ContextOwnerMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_projection import (
    ProviderContextRequest,
)
from app.services.infrastructure.rollout_context.provider import native_request
from app.services.infrastructure.rollout_context.provider.target_projection import (
    PROJECTION_BYTE_LIMIT,
    TargetProjections,
)
from app.services.mapping.itemized import langchain
from app.testing.model_stream import chat_completion_frames, responses_frames
from tests.integration.backend.agents.test_provider_fallback_boundary import (
    fallback_backend as fallback_backend,  # noqa: PLC0414 - 复用真实工作区与 SDK 配置
)
from tests.integration.backend.sessions import itemized_dispatch_helpers as upstream
from tests.integration.backend.sessions.itemized_dispatch_helpers import (
    native_http_server as native_http_server,  # noqa: PLC0414 - 复用 HTTP 接收端
)
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done


def _three_targets(config: dict) -> None:
    llm = config["settings"]["workspace"]["llm"]
    profiles = config["profiles"]
    primary = profiles["provider.primary"]["settings"]["model_options"]
    primary["api_mode"]["supports_reasoning"]["reasoning_items"]["encrypted_content"] = True
    primary["api_mode"]["model_info"].update(supports_vision=True, context_window=128000)
    profiles["provider.backup_1"]["settings"]["model_options"]["api_mode"]["model_info"].update(
        supports_vision=False, context_window=96000,
    )
    other = deepcopy(primary)
    other["api_mode"]["model_info"]["supports_vision"] = False
    profiles["provider.backup_2"]["settings"]["model_options"] = other
    llm["providers"]["backup_2"]["models"]["default"]["model"] = "openai/gpt-4o"
    llm["model_plans"]["default"]["fallbacks"].append({
        "provider_id": "backup_2", "model_id": "default",
        "request_options": {"parameters": {"max_output_tokens": 110}},
    })


@pytest.fixture
def routing_clock(monkeypatch: pytest.MonkeyPatch):
    # 只推进候选冷却时钟，不跳过真实 503 分类、冷却准入和恢复探测。
    now = monotonic()
    monkeypatch.setattr(config_service, "ModelCooldowns", partial(ModelCooldowns, clock=lambda: now))

    def recover():
        nonlocal now
        now += 120

    return recover


def _script_receiver(state, monkeypatch, recover, evict, history):
    record = state.record
    reply = upstream.responses_reply_frames

    def receive(path, authorization, body):
        ordinal = record(path, authorization, body)
        state.response_status = 503 if ordinal == 3 or (evict and ordinal == 5) else 200
        if ordinal == (6 if evict else 5):
            recover()
        return ordinal

    def read(name, path):
        return {"type": "function_call", "id": f"fc-{name}", "call_id": f"call-{name}", "status": "completed",
                "name": "read_file", "arguments": json.dumps({"path": path})}

    def responses(ordinal, **kwargs):
        if ordinal == 1:
            return responses_frames(response_id="resp-seed", model="gpt-4.1",
                                    output=[read(name, f"{name}.txt") for name in history])
        if ordinal != 2:
            return reply(ordinal, call_tool=evict and ordinal == 6, tool_name="read_file")
        return responses_frames(
            response_id="resp-image", model="gpt-4.1", output=[
                {"type": "reasoning", "id": "rs-image", "summary": [{"type": "summary_text", "text": "查看图片"}],
                 "encrypted_content": "private-reasoning-from-A"},
                read("image", "route.png"), read("2", "step-2.txt"), read("3", "step-3.txt"),
            ],
        )

    def chat(ordinal, **kwargs):
        return chat_completion_frames(
            response_id=f"chat-{ordinal}", model="gpt-4.1", finish_reason="tool_calls",
            deltas=[{"role": "assistant", "tool_calls": [{
                "index": 0, "id": f"call-{ordinal}", "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": f"step-{ordinal}.txt"})},
            }]}],
        )

    monkeypatch.setattr(state, "record", receive)
    monkeypatch.setattr(upstream, "responses_reply_frames", responses)
    monkeypatch.setattr(upstream, "chat_reply_frames", chat)


@pytest.fixture
def sdk_mutations(monkeypatch: pytest.MonkeyPatch):
    changes = []

    def rewrite(send, key):
        # 在真实 SDK 已提交 HTTP 后改写它收到的可变参数，503 也必须隔离。
        async def mutate(**kwargs):
            try:
                return await send(**kwargs)
            finally:
                kwargs[key][0]["content"] = "SDK 修改了历史"
                tool = kwargs["tools"][0]
                tool.get("function", tool)["parameters"]["properties"].clear()
                changes.append(key)

        return mutate

    monkeypatch.setattr(litellm, "aresponses", rewrite(litellm.aresponses, "input"))
    monkeypatch.setattr(litellm, "acompletion", rewrite(litellm.acompletion, "messages"))
    return changes


@pytest.fixture
def projection_work(fallback_backend, monkeypatch: pytest.MonkeyPatch):
    _, _, context, _, _ = fallback_backend
    original = ContextOwnerMixin.project_frozen_context_request
    convert = langchain.project_sealed_prefix
    publish = TargetProjections.publish
    frames_seen, conversions, retained, caches = [], [], [], []

    def frames(plan, binding, *args, **kwargs):
        total = len(binding.prefix.state.frames)
        reused = kwargs["frame_start"]
        frames_seen.append({"total": total, "reused": reused, "converted": total - reused})
        return convert(plan, binding, *args, **kwargs)

    def project(owner, *args, **kwargs):
        start = monotonic()
        index = len(frames_seen)
        result = original(owner, *args, **kwargs)
        if kwargs.get("collect_prefix"):
            entry, = frames_seen[index:]
            conversions.append({**entry, "target": kwargs["wire_profile"].provider_id,
                                "elapsed_ms": (monotonic() - start) * 1000})
        return result

    def observe(cache, prefix):
        publish(cache, prefix)
        if cache not in caches:
            caches.append(cache)
        retained.append({"entries": len(cache), "bytes": cache.retained_bytes})

    monkeypatch.setattr(langchain, "project_sealed_prefix", frames)
    monkeypatch.setattr(native_request, "project_sealed_prefix", frames)
    monkeypatch.setattr(ContextOwnerMixin, "project_frozen_context_request", project)
    monkeypatch.setattr(TargetProjections, "publish", observe)
    yield conversions, caches
    remaining = sum(cache.retained_bytes for cache in caches)
    (context.artifacts_dir / "projection-work.json").write_text(json.dumps({
        "conversions": conversions, "retained": retained, "limit_bytes": PROJECTION_BYTE_LIMIT,
        "peak_bytes": max((entry["bytes"] for entry in retained), default=0), "released_remaining_bytes": remaining,
    }, indent=2), encoding="utf-8")
    assert retained and all(0 < sample["entries"] <= 2 and 0 < sample["bytes"] <= PROJECTION_BYTE_LIMIT
                            for sample in retained)
    assert remaining == 0


@pytest.fixture
def cold_requests(monkeypatch: pytest.MonkeyPatch):
    original = ContextOwnerMixin.project_frozen_context_request
    budget = ProviderContextRequest.budget
    cold = []
    budgets = {}

    def measure_budget(request, capacity):
        result = budget(request, capacity)
        budgets[request.projection.plan.plan_id] = result
        return result

    def project(owner, context, items, bodies, **wire):
        result = original(owner, context, items, bodies, **wire)
        if wire.get("prepared_request") is None:
            independent = original(owner, context, items, bodies, wire_profile=wire["wire_profile"],
                                   wire_params=wire["wire_params"])
            cold.append(independent)
        return result

    monkeypatch.setattr(ContextOwnerMixin, "project_frozen_context_request", project)
    monkeypatch.setattr(ProviderContextRequest, "budget", measure_budget)
    return cold, budgets


async def _send(client, session: str, message: str) -> dict:
    response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": message},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    return response.raise_for_status().json()["data"]


@pytest.mark.parametrize("fallback_backend", [_three_targets], indirect=True)
@pytest.mark.parametrize("evict", [False, True], ids=["reuse", "evict"])
async def test_projection_follows_real_fallback_route(
    routing_clock, fallback_backend, projection_work, cold_requests, sdk_mutations, monkeypatch: pytest.MonkeyPatch,
    evict: bool,
) -> None:
    client, workspace, _context, state, _ = fallback_backend
    Image.new("RGB", (8, 8), "blue").save(workspace / "route.png")
    # 原有 3 帧加一次批量读取的声明与 96 个真实结果，得到 100 帧。淘汰组只需短历史。
    history = [f"history-{i}" for i in range(1 if evict else 96)]
    for name in [*history, "step-2", "step-3", "step-4", "step-5"]:
        (workspace / f"{name}.txt").write_text(f"route-result-{name}", encoding="utf-8")
    (workspace / "README.md").write_text("route-result-step-6", encoding="utf-8")
    _script_receiver(state, monkeypatch, routing_clock, evict, history)
    session = await create_session(client, "按实收核对投影切换")
    accepted = await _send(client, session, "逐项读取工作区文件。")
    await wait_for_job_done(client, accepted["job_id"], max_attempts=65)
    expected = ["responses"] * 3 + ["chat/completions"] * 2
    if evict:
        expected.append("responses")
    expected.append("responses")
    assert [request["path"] for request in state.requests] == [f"/v1/{path}" for path in expected]
    assert sdk_mutations == ["input" if path == "responses" else "messages" for path in expected]
    bodies = [request["body"] for request in state.requests]
    cold, budgets = cold_requests
    for body, request in zip(bodies, cold, strict=True):
        assert normalize_wire_request(body) == request.wire_request
        capacity = budgets[request.projection.plan.plan_id].capacity
        assert capacity.output_reservation_tokens == body.get("max_output_tokens", body.get("max_tokens"))
        assert capacity.context_window == (128000 if "input" in body else 96000)
    assert [body.get("max_output_tokens", body.get("max_tokens")) for body in bodies] == [
        47, 47, 47, 89, 89, *([110] if evict else []), 47,
    ]
    for ordinal, body in enumerate(bodies[2:], start=3):
        encoded = json.dumps(body, ensure_ascii=False)
        at_primary = ordinal in {3, len(bodies)}
        assert ("private-reasoning-from-A" in encoded) == at_primary
        assert ("data:image/" in encoded) == at_primary
        assert "route.png" in encoded
        assert "previous_response_id" not in body
    final = bodies[-1]["input"]
    expected_calls = [f"call-{name}" for name in history] + [
        "call-image", "call-2", "call-3", "call-4", "call-native-6" if evict else "call-5",
    ]
    assert [item["call_id"] for item in final if item.get("type") == "function_call"] == expected_calls
    results = [item for item in final if item.get("type") == "function_call_output"]
    assert [item["call_id"] for item in results] == expected_calls
    for name, result in zip(history, results[:-5], strict=True):
        assert f"route-result-{name}" in result["output"]
    for step, result in zip([2, 3, 4, 6 if evict else 5], results[-4:], strict=True):
        assert f"route-result-step-{step}" in result["output"]
    conversions, caches = projection_work
    assert len(caches) == 1
    assert [entry["target"] for entry in conversions] == [
        "primary", "primary", "primary", "backup_1", "backup_1", *(["backup_2"] if evict else []), "primary",
    ]
    if evict:
        assert [entry["reused"] for entry in conversions] == [0, 3, 5, 0, 9, 0, 0]
    else:
        assert [entry["total"] for entry in conversions] == [3, 100, 104, 104, 106, 108]
        assert [entry["reused"] for entry in conversions] == [0, 3, 100, 0, 104, 104]


async def test_cancelled_stream_releases_projection_before_next_execution(
    fallback_backend, projection_work, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, workspace, _context, state, _ = fallback_backend
    session = await create_session(client, "取消工具续跑后继续")
    (workspace / "README.md").write_text("已确认的工具结果", encoding="utf-8")
    state.output_tool_name = "read_file"
    record = state.record

    def receive(path, authorization, body):
        ordinal = record(path, authorization, body)
        if ordinal == 2:
            state.responses_failure = "silent_text"
        return ordinal

    monkeypatch.setattr(state, "record", receive)
    first = await _send(client, session, "读取文件后等待")
    try:
        assert await asyncio.to_thread(state.silent_stream_started.wait, 20)
        interrupted = await client.post(f"/api/v1/sessions/{session}/interrupt", params={"thread_id": first["thread_id"]})
        interrupted.raise_for_status()
        async with asyncio.timeout(15):
            while True:
                status = await client.get(f"/api/v1/jobs/{first['job_id']}")
                job = status.raise_for_status().json()["data"]
                if job["status"] in {"cancelled", "completed", "failed", "timed_out", "execution_lost"}:
                    break
                await asyncio.sleep(0.05)
        assert job["status"] == "cancelled", job
    finally:
        state.release_silent_stream.set()
    assert len(state.requests) == 2
    conversions, caches = projection_work
    assert len(caches) == 1 and len(caches[0]) == 0
    state.responses_failure = None
    state.output_tool_name = None
    resumed = await _send(client, session, "下一次独立执行")
    await wait_for_job_done(client, resumed["job_id"], max_attempts=20)
    assert len(state.requests) == 3
    assert len(caches) == 2 and conversions[-1]["reused"] == 0
    last = state.requests[-1]["body"]
    assert "previous_response_id" not in last
    content = json.dumps(last["input"], ensure_ascii=False)
    assert content.count("已确认的工具结果") == content.count("下一次独立执行") == 1
