"""通过真实 Agent 审批入口验证工具调用的装具。"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.support.api_helpers import (
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.model_stream.debug_tool_calls import _tool_call
from tests.support.rollout.request_snapshots import read_retained_request_snapshots
from tests.support.sealed_request_audit import (
    assert_captured_inputs,
    sealed_request_inputs,
)

APPROVAL_RESULT = "已核对本次工具结果。"


def assert_approval_requests(workspace, session, thread, records):
    with RolloutCheckpointSaver(workspace / ".bkyd/sessions") as saver:
        assemblies = read_retained_request_snapshots(saver._storage, session, thread)
        for assembly, record in zip(assemblies, records, strict=True):
            assert record["identity"] == {
                "session_id": session, "thread_id": thread, "model_call_id": assembly.model_call_id,
            }
            assert_captured_inputs(assembly, sealed_request_inputs(saver, session, thread, assembly), record["request"])


@pytest.fixture
def approval_plan():
    def plan(replay, session, thread, *, direct_calls=None, complete=True, call_offset=0, model="control-replay-model", discover=False):
        calls = direct_calls if direct_calls is not None else [_tool_call(
            call_index=index, name="invoke_extension_tool",
            arguments={"tool_name": "mcp__schema__probe", "arguments": {"proof": f"approval-{index}"}},
        ) for index in (call_offset + 1, call_offset + 2)]
        deltas: list[dict[str, object]] = [] if direct_calls is not None else [{"tool_calls": [_tool_call(
            call_index=call_offset, name="search_tools", arguments={"tool_ids": ["mcp__schema__probe"]},
        )]}]
        deltas.append({"tool_calls": calls})
        if discover:
            deltas.append({"tool_calls": [_tool_call(
                call_index=call_offset, name="search_tools", arguments={"tool_ids": ["connections.manage"]},
            )]})
        if complete:
            deltas.append({"content": APPROVAL_RESULT})
        interactions = []
        for index, delta in enumerate(deltas):
            entries = build_cassette(
                asset_id=f"mcp-approval-{index}", model=model,
                url="https://provider.invalid/v1/chat/completions",
                frames=chat_completion_frames(
                    response_id=f"chatcmpl-mcp-approval-{index}", model=model,
                    deltas=({"role": "assistant", **delta},), finish_reason="tool_calls" if "tool_calls" in delta else "stop",
                ),
            ).raw["interactions"]
            assert isinstance(entries, list) and isinstance(entries[0], dict)
            interactions.append(entries[0])
        return replay.control.plan_model_calls(session, thread, interactions), calls
    return plan


@pytest.fixture
def read_approvals():
    async def read(client, job):
        for _ in range(400):
            response = await client.get(f"/api/v1/jobs/{job}/approvals")
            assert response.status_code == 200, response.text
            requests = response.json()["data"]
            if requests:
                return requests
            state = (await client.get(f"/api/v1/jobs/{job}")).json()["data"]
            assert state["status"] not in {"failed", "completed", "cancelled"}, state
            await asyncio.sleep(0.1)
        raise TimeoutError("真实 Agent 尚未进入工具审批")
    return read


@pytest.fixture
def registration_invoker(approval_plan):
    def bind(client, replay, *, model="control-replay-model"):
        def result(model_call, tool_call, error):
            record = json.loads((replay.artifacts / f"{model_call}.json").read_bytes())
            messages = record["request"]["messages"]
            reply, = [item for item in messages if item.get("tool_call_id") == tool_call["id"]]
            content = reply["content"]
            if isinstance(content, list):
                content = "\n".join(part["text"] for part in content if part["type"] == "text")
            if error:
                assert error in content, content
                return content
            response = json.loads(content)
            assert response["status"] == "success", response
            return response["result"]

        async def invoke(session, index, request, *, submit=False, error=None, before_submit=None, tool="connections.manage"):
            thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]

            def plan(step, args, *, name=tool, discover=False):
                if name == "run_code":
                    call = _tool_call(call_index=step, name=name, arguments=args)
                else:
                    call = _tool_call(call_index=step, name="invoke_extension_tool",
                                      arguments={"tool_name": name, "arguments": {"request": args} if name == "connections.manage" else args})
                calls, _ = approval_plan(replay, session, thread, direct_calls=[call], model=model,
                                         complete=not discover, discover=discover, call_offset=step + 1)
                return calls[-1], call

            final, call = plan(index, request, discover=submit)
            barrier = (final, "model.response_ready")
            if submit:
                replay.control.arm(*barrier)
            accepted = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
                "message": {"content": f"管理 MCP 测试服务，步骤 {index}"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            job = (await wait_for_opened_message(client, accepted.raise_for_status().json()["data"]))["job_id"]
            if submit:
                # 读取实际送入下一模型请求的预览，只为同一执行尚未发生的调用安排回放。
                try:
                    await asyncio.to_thread(replay.control.acknowledged, *barrier, 45)
                    preview = result(final, call, None)
                    settings = tool == "preview_settings"
                    change = {"preview_id": preview["preview_id"]} if settings else preview["request"]
                    if before_submit:
                        await before_submit(change)
                    final, call = plan(index + 2, change, name="apply_settings" if settings else tool)
                finally:
                    replay.control.release(*barrier)
            await wait_for_job_done(client, job, max_attempts=160)
            assert not (await client.get(f"/api/v1/jobs/{job}/approvals")).raise_for_status().json()["data"]
            return result(final, call, error)

        return invoke
    return bind
