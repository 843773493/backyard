"""无人操作时在同一 Thread 核对工具整组交接和非交互策略。"""

import asyncio
import json
import os
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.core.gateway_credentials import get_gateway_local_token
from app.prompting import PromptSection, internal_message_factory
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _tool_reply,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 沿本文件隔离工作区
)
from tests.support.api_helpers import create_session, with_message_run_operation_id


@pytest.fixture
async def online_window(source_case):
    """用真实 Gateway 动作通道记录派发，页面操作另由 Web 和 Electron 驱动验收。"""
    root = "/api/gateway/client-actions"
    operations = []
    async with httpx.AsyncClient(base_url=os.environ["BACKYARD_GATEWAY_URL"], trust_env=False, timeout=40,
                                 headers={"X-Local-Token": get_gateway_local_token()}) as client, client.stream(
        "POST", root + "/events", json={"host": "web", "platform": "linux", "browser": "Chrome",
                                         "profile": "test", "capabilities": ["ui"]},
    ) as stream:
        events = stream.raise_for_status().aiter_lines()
        channel = json.loads(await anext(events))["data"]["channel"]

        async def reply():
            async for line in events:
                event = json.loads(line)
                if event.get("event") != "action":
                    continue
                action = event["data"]
                operations.append(action)
                payload = action["payload"]
                if payload["action"] == "open":
                    assert payload.get("mode", "isolated") == "isolated"
                    result = {"state": "opened", "mode": "isolated", "view_ref": uuid4().hex}
                elif payload["action"] == "snapshot":
                    result = {"state": "snapshot", "items": []}
                else:
                    assert payload["action"] == "close"
                    result = {"state": "closed"}
                (await client.post(root + "/reply", json={"channel": channel, "action_id": action["action_id"],
                                                          "phase": "finish", "result": result})).raise_for_status()

        listener = asyncio.create_task(reply())
        try:
            yield operations
        finally:
            listener.cancel()
            with pytest.raises(asyncio.CancelledError):
                await listener


@pytest.mark.parametrize("source_case", [{
    "managed_gateway": True, "agent_tools": {"custom": [{"tool_id": "workbench_ui"}]},
}], indirect=True)
@pytest.mark.parametrize("source", ["composer", "communication", "goal", "follow_up", "persistent_task"])
async def test_unattended_mixed_batch(source_case: RuntimeSourceCase, source: str, online_window) -> None:
    case = source_case
    session = await create_session(case.client, "同组结果无需人机往返")
    thread = await case.container.session_service.resolve_main_thread(session)
    protected = case.workspace / "protected.txt"
    protected.write_text("原文")
    created = case.workspace / "generated.txt"
    (await case.client.patch("/api/v1/tools/selection", json={"agent_id": "default", "changes": [
        {"tool_id": "edit_file", "execution_enabled": False, "model_visible": False},
    ]})).raise_for_status()
    code = """async def ui(args):
    reply = await call("invoke_extension_tool", {"tool_name":"workbench_ui","arguments":args})
    return reply["result"]
opened = await ui({"action":"open","page":"connections"})
snapshot = await ui({"action":"snapshot","view_ref":opened["view_ref"]})
gone = await ui({"action":"open","page":"connections","client_ref":"00000000000000000000000000000000"})
blocked = await call("edit_file", {"file_path":"protected.txt","old_string":"原文","new_string":"不应写入"})
[opened["mode"],snapshot["state"],gone["state"],blocked["error"]["code"],blocked["result"]]"""
    batch = [
        _tool_reply("write_file", {"file_path": created.name, "content": "写入一次"}, "allowed"),
        _tool_reply("edit_file", {"file_path": protected.name, "old_string": "原文", "new_string": "不应写入"}, "denied"),
        _tool_reply("invoke_extension_tool", {"tool_name": "workbench_ui",
                                              "arguments": {"action": "open", "page": "connections"}}, "personal"),
        _tool_reply("run_code", {"code": code}, "program"),
    ]
    calls = [{**value["tool_calls"][0], "index": index} for index, value in enumerate(batch)]
    _, following = await case.plan(session, [{"tool_calls": calls}, {"content": "收到所有结果。"}])
    approvals = case.container.agent_execution_service.tool_approvals
    writes = case.container.text_mutations
    token = set_current_gateway_id(case.gateway_id)
    try:
        with patch.object(approvals, "wait", wraps=approvals.wait) as waiting, \
                patch.object(writes, "execute_async", wraps=writes.execute_async) as mutations:
            if source == "composer":
                accepted = await case.client.post(f"/api/v1/sessions/{session}/messages",
                    json=with_message_run_operation_id({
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
                        task_trigger=source,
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
    finally:
        reset_current_gateway_id(token)

    assert case.call_count(session, thread) == len(case.requests()) == 2
    results = [item for item in case.request(following)["messages"] if item["role"] == "tool"]
    assert [item["tool_call_id"] for item in results] == ["allowed", "denied", "personal", "program"]
    written, denied, personal, program = [json.loads(item["content"]) for item in results]
    assert protected.read_text() == "原文" and "edit_file" in denied["error"]["message"]
    assert denied["error"]["code"] == "permission_denied" and denied["result"] is None
    assert created.read_text() == "写入一次" and written["status"] == "success"
    assert personal["result"]["state"] == "opened"
    assert sorted(action["payload"]["action"] for action in online_window) == ["close", "close", "open", "open", "snapshot"]
    assert len({action["operation_id"] for action in online_window}) == 5
    assert program["status"] == "partial" and program["result"] == ["isolated", "snapshot", "unavailable", "permission_denied", None]
    affected, = program["error"]["affected"]
    assert affected["tool_name"] == "edit_file" and affected["error"]["code"] == "permission_denied"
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
