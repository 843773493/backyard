"""无人操作时在同一 Thread 核对工具整组交接和非交互策略。"""

import asyncio
import json
from contextlib import aclosing
from unittest.mock import patch
from uuid import uuid4

import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.prompting import PromptSection, internal_message_factory
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _tool_reply,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 沿本文件隔离工作区
)
from tests.support.api_helpers import create_session, with_message_run_operation_id


@pytest.mark.parametrize("source_case", [{
    "managed_gateway": True, "agent_tools": {"custom": [{"tool_id": "workspace_management"}]},
}], indirect=True)
@pytest.mark.parametrize("source", ["composer", "communication"])
async def test_unattended_mixed_batch(source_case: RuntimeSourceCase, source: str) -> None:
    case = source_case
    session = await create_session(case.client, "同组结果无需人机往返")
    thread = await case.container.session_service.resolve_main_thread(session)
    protected = case.workspace / "protected.txt"
    protected.write_text("原文")
    created = case.workspace / "generated.txt"
    (await case.client.patch("/api/v1/tools/selection", json={"agent_id": "default", "changes": [
        {"tool_id": "edit_file", "execution_enabled": False, "model_visible": False},
    ]})).raise_for_status()
    batch = [
        _tool_reply("write_file", {"file_path": created.name, "content": "写入一次"}, "allowed"),
        _tool_reply("edit_file", {"file_path": protected.name, "old_string": "原文", "new_string": "不应写入"}, "denied"),
        _tool_reply("invoke_extension_tool", {"tool_name": "workspace_management",
                                              "arguments": {"action": "gateway_connections"}}, "personal"),
    ]
    calls = [{**value["tool_calls"][0], "index": index} for index, value in enumerate(batch)]
    _, following = await case.plan(session, [{"tool_calls": calls}, {"content": "收到所有结果。"}])
    actions = case.container.session_orchestrator.client_actions
    approvals = case.container.agent_execution_service.tool_approvals
    writes = case.container.text_mutations
    token = set_current_gateway_id(case.gateway_id)
    try:
        async with aclosing(actions.subscribe()) as stream:
            channel = json.loads(await anext(stream))["data"]["channel"]
            with patch.object(approvals, "wait", wraps=approvals.wait) as waiting, \
                    patch.object(writes, "execute_async", wraps=writes.execute_async) as mutations:
                if source == "composer":
                    accepted = await case.client.post(f"/api/v1/sessions/{session}/messages",
                        headers={"X-Backyard-Client-Channel": channel}, json=with_message_run_operation_id({
                            "message": {"content": "写入文件、尝试受限编辑并查看连接管理。"},
                            "run": {"mode": "single_agent", "agent_id": "default"},
                        }))
                    job = accepted.raise_for_status().json()["data"]["job_id"]
                else:
                    prepared = internal_message_factory.build(
                        kind="session_message", control="来自另一会话的交接",
                        sections=[PromptSection("control_context", {"source_id": "batch"}),
                                  PromptSection("session_message", "处理本次交接。")],
                        metadata={"source": "send_message_to_thread", "kind": "result"},
                    )
                    request = set_current_request_id(str(uuid4()))
                    try:
                        submitted = await case.container.runtime_source_dispatcher.submit(
                            session, thread, prepared, source_id="batch", idempotency_key="batch",
                            task_trigger="communication",
                        )
                    finally:
                        reset_current_request_id(request)
                    job = submitted.job_id
                task = case.container.job_service._jobs[job].task
                assert task is not None
                await asyncio.wait_for(asyncio.shield(task), timeout=45)
                assert (await case.container.job_service.get(job)).status == "completed"
                waiting.assert_not_called()
                mutations.assert_awaited_once()
                assert actions._channels[channel].events.empty() and not actions._channels[channel].pending
    finally:
        reset_current_gateway_id(token)

    assert case.call_count(session, thread) == len(case.requests()) == 2
    results = [item for item in case.request(following)["messages"] if item["role"] == "tool"]
    assert [item["tool_call_id"] for item in results] == ["allowed", "denied", "personal"]
    written, denied, personal = [item["content"] for item in results]
    assert protected.read_text() == "原文" and "禁用" in denied
    assert created.read_text() == "写入一次" and json.loads(written)["status"] == "success"
    result = json.loads(personal)
    assert result["state"] == ("user_action_required" if source == "composer" else "unavailable")
    assert "本人" in result["reason"] and result["entry"] == "设置 → 连接管理"
    assert case.sql(session, thread, "SELECT execution_origin FROM executions") == [("turn",)]


@pytest.mark.parametrize(("source_case", "confirm"), [
    ({"managed_gateway": True}, False),
    ({"managed_gateway": True, "agent_tools": {"confirmation_required": ["read_file"]}}, True),
], indirect=["source_case"])
async def test_noninteractive_derived_tool_policy(source_case: RuntimeSourceCase, confirm: bool) -> None:
    case = source_case
    session = await create_session(case.client, "非交互派生执行")
    thread = await case.container.session_service.resolve_main_thread(session)
    (case.workspace / "derived.txt").write_text("仅来自原文件的证据")
    if not confirm:
        _, following = await case.plan(session, [
            _tool_reply("read_file", {"path": "derived.txt"}, "read"), {"content": "读取完成。"},
        ])
    submitted = await case.client.post("/api/v1/derived-executions", json={
        "session_id": session, "thread_id": thread, "idempotency_key": "unattended", "instruction": "读取指定文件",
        "allowed_tool_ids": ["read_file"], "max_model_calls": 2, "timeout_seconds": 40,
    })
    if confirm:
        assert submitted.status_code == 400, submitted.text
        assert "derived-tool-denied" in submitted.text and "需要审批: read_file" in submitted.text
        assert not case.requests()
        root = case.container.checkpointer._storage.storage.root(session, thread_id=thread)
        assert not (root / "index.sqlite").exists()
        return
    task = submitted.raise_for_status().json()["data"]["task_id"]
    response = await case.client.get(f"/api/v1/derived-executions/{task}", params={
        "session_id": session, "thread_id": thread, "wait_seconds": 30,
    })
    result = response.raise_for_status().json()["data"]
    assert result["status"] == "completed", result
    assert len(case.requests()) == 2
    assert case.sql(session, thread, "SELECT execution_origin FROM executions") == [("internal",)]
    reply, = [item for item in case.request(following)["messages"] if item["role"] == "tool"]
    assert reply["tool_call_id"] == "read" and "仅来自原文件的证据" in str(reply["content"])
