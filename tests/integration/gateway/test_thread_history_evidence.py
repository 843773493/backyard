"""精确历史取材经真实 Gateway 连接和目标归属。"""

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree

import commentjson
import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.core.resource_uri import thread_resource_uri
from app.domain.agent_memory import MemorySource
from app.domain.itemized.hashing import sha256_jcs
from app.schemas.internal_v2.history_evidence import (
    HistorySourceDirectoryPage,
    HistorySourceDirectoryRequest,
)
from app.services.infrastructure.agent_memory.store import (
    AgentMemoryStore,
    MemoryWriteConflict,
)
from app.services.infrastructure.gateway_session_context_client import (
    GatewaySessionContextClient,
)
from tests.integration.backend.sessions.test_persistent_tasks import (
    _check,
    _configuration,
    _create,
    _run,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import _wire_text
from tests.integration.gateway.test_gateway_config_source_network import _edit_request
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.communication.cases import (
    FederatedCommunicationCase,
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_triad as communication_triad,  # noqa: PLC0414 - 复用真实联邦装具
)
from tests.support.communication.federation import CommunicationNode
from tests.support.e2e_control.harness import control_request
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS, close_gateway_process
from tests.support.session_navigation.http_operations import submit_navigation_operation


async def _add_history_connection(entrance, target, original: str) -> str:
    assert target.gateway is not None
    response = await entrance.client.post("/api/gateway/remote-gateways", json={
        "name": "历史来源专用连接", "connection_id": original, "remote_gateway_port": target.gateway.port,
    })
    workspace, = [item for item in response.raise_for_status().json()["data"]["items"]
                  if (item["gateway_id"], item["workspace_id"]) == (target.gateway_id, target.workspace_id)]
    connection_id, = [route["gateway_connection_id"] for route in workspace["remote_gateways"]
                      if route["gateway_connection_id"] != original]
    return connection_id


@pytest.fixture
async def history_transport(
    communication_triad: FederatedCommunicationCase,
) -> AsyncIterator[GatewaySessionContextClient]:
    transport = GatewaySessionContextClient(
        gateway_url=str(communication_triad.nodes["a"].client.base_url),
        local_token_supplier=lambda: LOCAL_TOKEN_HEADERS["X-Local-Token"],
    )
    try:
        yield transport
    finally:
        await transport.aclose()


@pytest.mark.asyncio
async def test_history_evidence_uses_the_selected_route(
    communication_triad: FederatedCommunicationCase,
    history_transport: GatewaySessionContextClient,
) -> None:
    case = communication_triad
    entrance, target = case.nodes["a"], case.nodes["c"]
    session = await create_session(target.client, "历史证据")
    dialogues = [
        ("真实历史取材问题", "真实历史取材回答"),
        ("冻结范围中的第二问", "冻结范围中的第二答"),
        ("冻结之后才新增的问题", "冻结之后才新增的回答"),
    ]
    call, *_ = await case.plan(target, session, [{"content": answer} for _, answer in dialogues])
    thread = case.planned_calls[call]["thread_id"]
    thread_uri = thread_resource_uri(target.workspace_id, session, thread, gateway_authority=target.gateway_id)

    async def validate_through_transport(boundary: str) -> None:
        token = set_current_request_id("history-evidence-boundary-validation")
        try:
            await history_transport.validate_history_evidence_boundary(thread_uri, boundary, "rgw_c3_c")
        finally:
            reset_current_request_id(token)

    async def list_sources(cursor: str | None = None) -> HistorySourceDirectoryPage:
        token = set_current_request_id("history-evidence-directory")
        try:
            return await history_transport.list_history_sources(
                target.gateway_id, target.workspace_id, HistorySourceDirectoryRequest(limit=1, cursor=cursor), "rgw_c3_c",
            )
        finally:
            reset_current_request_id(token)

    async def append(content: str) -> None:
        accepted = await target.client.post(f"/api/v1/sessions/{session}/threads/{thread}/messages",
            json=with_message_run_operation_id({
                "message": {"content": content}, "run": {"mode": "single_agent", "agent_id": "default"},
            }))
        await _completed(target.client, accepted.raise_for_status().json()["data"]["job_id"])

    history_path = f"/api/v1/workspaces/{target.workspace_id}/sessions/{session}/threads/{thread}/history"
    endpoint = f"{history_path}/evidence"
    headers = {
        "X-Backyard-Target-Gateway-Id": target.gateway_id,
        "X-Backyard-Workspace-Id": target.workspace_id,
        "X-Backyard-Gateway-Connection-Id": "rgw_c3_c",
    }
    payload = {"mode": "time_range", "start": "2000-01-01T00:00:00Z", "end": "2100-01-01T00:00:00Z", "limit": 1}
    validate = endpoint + "/validate"
    empty = (await entrance.client.post(endpoint, json=payload, headers=headers)).raise_for_status().json()["data"]
    assert empty["boundary"] and empty["complete"] and not empty["items"]
    empty_validation = await entrance.client.post(validate, json={"boundary": empty["boundary"]}, headers=headers)
    assert empty_validation.raise_for_status().json()["data"] == {"valid": True}
    other = await create_session(target.client, "另一个空历史")
    other_thread = (await target.client.get(f"/api/v1/sessions/{other}")).raise_for_status().json()["data"]["thread_id"]
    first_sources = await list_sources()
    assert len(first_sources.thread_uris) == 1 and first_sources.next_cursor
    second_sources = await list_sources(first_sources.next_cursor)
    assert second_sources.catalog_revision == first_sources.catalog_revision
    assert set(first_sources.thread_uris + second_sources.thread_uris) == {
        thread_uri,
        thread_resource_uri(target.workspace_id, other, other_thread, gateway_authority=target.gateway_id),
    }
    assert second_sources.next_cursor is None
    await create_session(target.client, "枚举开始后新增的会话")
    with pytest.raises(WorkspaceSessionContextAccessError, match="request_id=history-evidence-directory") as stale:
        await list_sources(first_sources.next_cursor)
    assert stale.value.status_code == 409
    wrong_owner = await entrance.client.post(
        f"/api/v1/workspaces/{target.workspace_id}/sessions/{other}/threads/{other_thread}/history/evidence/validate",
        json={"boundary": empty["boundary"]}, headers=headers,
    )
    assert wrong_owner.status_code == 400, wrong_owner.text
    for question, _ in dialogues[:2]:
        await append(question)

    empty_retry = await entrance.client.post(endpoint, json={**payload, "cursor": empty["boundary"]}, headers=headers)
    assert empty_retry.raise_for_status().json()["data"] == empty
    empty_validation = await entrance.client.post(validate, json={"boundary": empty["boundary"]}, headers=headers)
    assert empty_validation.raise_for_status().json()["data"] == {"valid": True}
    changed_interval = await entrance.client.post(endpoint, json={
        **payload, "start": "2001-01-01T00:00:00Z", "cursor": empty["boundary"],
    }, headers=headers)
    assert changed_interval.status_code == 400, changed_interval.text

    first = await entrance.client.post(endpoint, json=payload, headers=headers)
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert first.headers["X-Request-ID"] == first.json()["request_id"]
    assert [item["text"] for item in data["items"]] == ["真实历史取材问题"]
    assert data["next_cursor"] and not data["complete"]
    chat_page = (await entrance.client.post(history_path, headers=headers,
        json={"direction": "head", "turns": 1})).raise_for_status().json()["data"]
    assert chat_page["after_cursor"]
    await append(dialogues[-1][0])

    validation = await entrance.client.post(validate, json={"boundary": data["boundary"]}, headers=headers)
    assert validation.raise_for_status().json()["data"] == {"valid": True}
    assert validation.headers["X-Request-ID"] == validation.json()["request_id"]
    await validate_through_transport(data["boundary"])
    invalid = await entrance.client.post(validate, json={"boundary": data["next_cursor"]}, headers=headers)
    assert invalid.status_code == 400, invalid.text

    stale_chat = await entrance.client.post(history_path, headers=headers, json={
        "direction": "after", "turns": 1, "cursor": chat_page["after_cursor"],
    })
    assert stale_chat.status_code == 409, stale_chat.text
    payload["cursor"] = data["next_cursor"]
    second = await entrance.client.post(endpoint, json=payload, headers=headers)
    assert second.status_code == 200, second.text
    assert [item["text"] for item in second.json()["data"]["items"]] == ["真实历史取材回答"]
    second_data = second.json()["data"]
    assert second_data["boundary"] == data["boundary"] and second_data["next_cursor"]
    final = await entrance.client.post(endpoint, json={**payload, "cursor": second_data["next_cursor"], "limit": 8},
                                       headers=headers)
    final_data = final.raise_for_status().json()["data"]
    assert final_data["boundary"] == data["boundary"] and final_data["complete"] and not final_data["next_cursor"]
    assert [item["text"] for item in final_data["items"]] == list(dialogues[1])
    fresh = (await entrance.client.post(endpoint, json={**payload, "cursor": None, "limit": 8},
                                       headers=headers)).raise_for_status().json()["data"]
    assert [item["text"] for item in fresh["items"]] == [text for dialogue in dialogues for text in dialogue]

    disabled = await entrance.client.patch("/api/v1/tools/selection", json={
        "agent_id": "default",
        "changes": [{"tool_id": name, "execution_enabled": False, "model_visible": False}
                    for name in ("read_memory", "extract_thread_memory", "manage_memory")],
    })
    assert disabled.status_code == 200, disabled.text
    reader = (await entrance.client.post("/api/v1/sessions", json={
        "title": "普通助手跨端选读", "agent_id": "default",
    })).raise_for_status().json()["data"]["session_id"]
    tool_arguments = {
        "query": payload,
        "target_thread_uri": thread_uri,
        "connection_id": headers["X-Backyard-Gateway-Connection-Id"],
    }

    async def use_evidence(call_id: str, *, discover: bool = False) -> dict[str, object]:
        responses = [
            _tool("invoke_extension_tool", {"tool_name": "read_thread_evidence", "arguments": tool_arguments}, call_id),
            {"content": "本轮取材结束"},
        ]
        if discover:
            responses.insert(0, _tool("search_tools", {"tool_ids": ["read_thread_evidence", "manage_memory"]}, "find-history"))
        calls = await case.plan(entrance, reader, responses)
        accepted = (await entrance.client.post(f"/api/v1/sessions/{reader}/messages",
            json=with_message_run_operation_id({
                "message": {"content": "按原来源继续选读"}, "run": {"agent_id": "default"},
            }))).raise_for_status().json()["data"]
        await _completed(entrance.client, accepted["job_id"])
        if discover:
            found = case.tool_result(reader, f"{calls[0]}:tool-call:find-history")
            history, memory = json.loads(found["content"])["result"]["results"]
            assert history["tool_id"] == "read_thread_evidence" and history["status"] == "available"
            assert "query" in history["input_schema"]["properties"] and not history["skill_names"]
            assert memory["tool_id"] == "manage_memory" and memory["error"]["code"] == "tool-disabled"
            assert "extract_thread_memory" not in _wire_text(case.request(calls[1])["messages"])
        return case.tool_result(reader, f"{calls[-2]}:tool-call:{call_id}")

    read = await use_evidence("remote-evidence", discover=True)
    assert json.loads(read["content"])["result"] == second_data

    await create_session(entrance.client, "历史证据")
    assert target.gateway is not None
    registered = await entrance.client.post("/api/gateway/remote-gateways", json={
        "name": "同一远端的第二条连接", "connection_id": "rgw_c3_c", "remote_gateway_port": target.gateway.port,
    })
    owner = {"gateway_id": target.gateway_id, "workspace_id": target.workspace_id}
    [remote] = [item for item in registered.raise_for_status().json()["data"]["items"]
                if {key: item[key] for key in owner} == owner]
    [explicit] = [route["gateway_connection_id"] for route in remote["remote_gateways"]
                  if route["gateway_connection_id"] != "rgw_c3_c"]
    selected = (await entrance.client.post("/api/v1/sessions", json={
        "title": "记忆助手按选定连接取材", "agent_id": "memory",
    })).raise_for_status().json()["data"]["session_id"]
    target_uri = f"backyard://{target.gateway_id}/workspace/{target.workspace_id}"
    discover, search, evidence, _ = await case.plan(entrance, selected, [
        _tool("invoke_extension_tool", {"tool_name": "discover_workspaces", "arguments": {}}, "discover-target"),
        _tool("invoke_extension_tool", {"tool_name": "search_resources", "arguments": {
            "scope": {"mode": "selected", "uris": [target_uri]},
            "queries": [{"category": "thread", "query": "历史证据"}, {
                "category": "message", "operation": "content", "query": dialogues[0][1], "match_mode": "literal",
            }],
            "connection_id": explicit,
        }}, "search-target"),
        _tool("invoke_extension_tool", {"tool_name": "read_thread_evidence", "arguments": {
            **tool_arguments, "connection_id": explicit,
        }}, "read-target"),
        {"content": "已定位你指定的远端会话"},
    ])
    ran = await entrance.client.post(f"/api/v1/sessions/{selected}/messages", json=with_message_run_operation_id({
        "message": {"content": "找出远端同名会话的那段对话"}, "run": {"mode": "single_agent", "agent_id": "memory"},
    }))
    await _completed(entrance.client, ran.raise_for_status().json()["data"]["job_id"])
    found = json.loads(case.tool_result(selected, f"{discover}:tool-call:discover-target")["content"])["result"]
    assert target_uri in [item["uri"] for item in found["items"]]
    searched = json.loads(case.tool_result(selected, f"{search}:tool-call:search-target")["content"])["result"]
    page_events = [event for event in searched if event["type"] == "page"]
    assert len(page_events) == 2 and all(event["branch"]["branch"]["uri"] == target_uri for event in page_events)
    pages = [event["page"] for event in page_events]
    [matching] = [item for page in pages if page.get("threads") for item in page["threads"]["items"]
                  if item["thread_uri"] == thread_uri]
    assert not {"workspace_id", "session_id", "thread_id"} & matching.keys()
    [message] = [item for page in pages if page.get("messages") for item in page["messages"]["items"]]
    assert message["thread"]["thread_uri"] == thread_uri and dialogues[0][1] in message["match"]["preview"]
    selected_read = json.loads(case.tool_result(selected, f"{evidence}:tool-call:read-target")["content"])["result"]
    assert selected_read == second_data

    (await entrance.client.delete(f"/api/gateway/remote-gateways/{explicit}")).raise_for_status()
    retired_headers = {**headers, "X-Backyard-Gateway-Connection-Id": explicit}
    denied = await entrance.client.post(endpoint, json=payload, headers=retired_headers)
    assert denied.status_code == 404 and "真实历史取材回答" not in denied.text, denied.text
    assert (await entrance.client.post(validate, json={"boundary": data["boundary"]}, headers=headers)).status_code == 200
    await validate_through_transport(data["boundary"])
    assert (await list_sources()).thread_uris


@pytest.mark.asyncio
async def test_program_evidence_follows_item_owner_without_reexecuting(communication_triad: FederatedCommunicationCase) -> None:
    case = communication_triad
    entrance, target = case.nodes["a"], case.nodes["c"]

    async def invoke(node, tool, arguments, call_id):
        session = await create_session(node.client, call_id)
        first, _ = await case.plan(node, session, [_tool(tool, arguments, call_id), {"content": "已结束"}])
        accepted = await node.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": call_id}, "run": {"agent_id": "default"},
        }))
        await _completed(node.client, accepted.raise_for_status().json()["data"]["job_id"])
        return session, case.planned_calls[first]["thread_id"], case.tool_result(session, f"{first}:tool-call:{call_id}")

    session, thread, _ = await invoke(target, "run_code", {
        "code": 'item = await call("search_tools", {"tool_ids":["read_settings"]})\nitem["status"]',
    }, "program-source")
    endpoint = f"/api/v1/sessions/{session}/threads/{thread}/history/evidence"
    recent = await target.client.post(endpoint, json={"mode": "recent", "include_tool_results": True})
    item, = (row for row in recent.raise_for_status().json()["data"]["items"] if row["role"] == "tool")
    query = {"mode": "program_calls", "item_uri": item["item_uri"], "sequence": 0}
    disabled = await target.client.patch("/api/v1/tools/selection", json={
        "agent_id": "default", "changes": [{"tool_id": "run_code", "execution_enabled": False, "model_visible": False}],
    })
    disabled.raise_for_status()
    connection = await _add_history_connection(entrance, target, "rgw_c3_c")
    arguments = {"tool_name": "read_thread_evidence", "arguments": {"query": query, "connection_id": connection}}
    _, _, result = await invoke(entrance, "invoke_extension_tool", arguments, "program-read")
    data = json.loads(result["content"])["result"]
    child, = data["program_calls"]
    assert child["sequence"] == 0 and child["tool_name"] == "search_tools" and child["status"] == "success"
    stale = dict(data["version"])
    stale["history_view_revision"] += 1
    response = await target.client.post(endpoint, json={**query, "expected_version": stale})
    assert response.status_code == 409, response.text
    await _retire_after_history_reads(entrance, connection)
    _, _, rejected = await invoke(entrance, "invoke_extension_tool", arguments, "program-revoked")
    assert child["operation_id"] not in rejected["content"] and "program_calls" not in rejected["content"]
    assert len(case.requests()) == 6


@pytest.mark.asyncio
async def test_memory_write_and_receipt_use_target_home_without_approval(communication_triad: FederatedCommunicationCase) -> None:
    case = communication_triad
    entrance, target = case.nodes["a"], case.nodes["c"]
    assert entrance.gateway_home is not None and target.gateway_home is not None
    assert target.gateway is not None
    registered = await entrance.client.post("/api/gateway/remote-gateways", json={
        "name": "记忆写入的显式连接", "connection_id": "rgw_c3_c", "remote_gateway_port": target.gateway.port,
    })
    assert registered.is_success, registered.text
    [remote] = [item for item in registered.json()["data"]["items"]
                if (item["gateway_id"], item["workspace_id"]) == (target.gateway_id, target.workspace_id)]
    [connection] = [route["gateway_connection_id"] for route in remote["remote_gateways"]
                    if route["gateway_connection_id"] != "rgw_c3_c"]
    owner = {"gateway_id": target.gateway_id, "connection_id": connection}
    headers = {"X-Backyard-Target-Gateway-Id": target.gateway_id, "X-Backyard-Memory-Workspace-Id": entrance.workspace_id,
               "X-Backyard-Gateway-Connection-Id": connection}
    body = {"action": "create", "audience": "home", "text": "目标 Home 中的工作约定"}
    endpoint = "/api/gateway/agent-memory"
    await asyncio.to_thread(target.restart_backend, "kill")
    assert (await entrance.client.post(endpoint + "/read", json={}, headers=headers)).raise_for_status().json()["data"]["entries"] == []
    created = await entrance.client.post("/api/v1/sessions", json={"title": "跨端记忆写入", "agent_id": "memory"})
    assert created.is_success, created.text
    session = created.json()["data"]["session_id"]
    write, read, local, _ = await case.plan(entrance, session, [
        _tool("invoke_extension_tool", {"tool_name": "manage_memory", "arguments": {**body, "target": owner}}, "create-memory"),
        _tool("invoke_extension_tool", {"tool_name": "read_memory", "arguments": {"target": owner}}, "read-memory"),
        _tool("invoke_extension_tool", {"tool_name": "read_memory", "arguments": {}}, "read-local-memory"),
        {"content": "已核对目标记忆"},
    ])
    accepted = await entrance.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "把约定记在指定工作区所属的 Home"}, "run": {"mode": "single_agent", "agent_id": "memory"},
    }))
    job = accepted.raise_for_status().json()["data"]["job_id"]
    await _completed(entrance.client, job)
    committed = json.loads(case.tool_result(session, write + ":tool-call:create-memory")["content"])["result"]
    assert committed["status"] == "committed" and committed["target"] == owner and "text" not in committed
    seen = json.loads(case.tool_result(session, read + ":tool-call:read-memory")["content"])["result"]
    assert seen["entries"] == [{"memory_id": committed["memory_id"], "version": committed["version"],
                                "text": body["text"], "target": owner}]
    assert json.loads(case.tool_result(session, local + ":tool-call:read-local-memory")["content"])["result"]["entries"] == []

    with closing(sqlite3.connect(entrance.workspace / ".bkyd/agent-memory.sqlite")) as database:
        [(identity,)] = database.execute("SELECT operation_id FROM memory_write_routes")
    assert identity == committed["operation_id"]
    receipt = {key: committed[key] for key in ("status", "memory_id", "version")}
    original = endpoint + "/writes/" + identity
    responses = await asyncio.gather(*(entrance.client.post(original, headers=headers, json=body) for _ in range(2)))
    assert [response.raise_for_status().json()["data"] for response in responses] == [receipt, receipt]
    conflict = await entrance.client.post(original, headers=headers, json={**body, "text": "冲突正文"})
    assert conflict.status_code == 409, conflict.text
    bad_headers = {**headers, "X-Backyard-Gateway-Connection-Id": "rgw_c3_b"}
    rejected = await entrance.client.post(original, headers=bad_headers, json=body)
    assert rejected.status_code == 404, rejected.text
    local_headers = {"X-Backyard-Target-Gateway-Id": target.gateway_id}
    forged = await target.client.get(original, headers={**local_headers, "X-Backyard-Memory-Actor": entrance.gateway_id})
    assert forged.raise_for_status().json()["data"] == {"status": "unknown"}
    assert (await entrance.client.get(original, headers=headers)).raise_for_status().json()["data"] == receipt
    await asyncio.to_thread(target.restart_backend, "start")
    assert (await entrance.client.get(original, headers=headers)).raise_for_status().json()["data"] == receipt

    version = receipt["version"]
    for operation in ({"action": "update", "text": "修正后的工作约定"}, {"action": "delete"}):
        changed = await entrance.client.post(endpoint + "/writes/" + uuid4().hex, headers=headers,
                                             json={**operation, "memory_id": committed["memory_id"], "expected_version": version})
        version = changed.raise_for_status().json()["data"]["version"]
        assert changed.raise_for_status().json()["data"]["memory_id"] == committed["memory_id"]
        reread = await entrance.client.post(endpoint + "/read", json={"memory_id": committed["memory_id"]}, headers=headers)
        if operation["action"] == "update":
            assert reread.raise_for_status().json()["data"]["text"] == operation["text"]
        else:
            assert reread.status_code == 404, reread.text

    # 目标 Workspace 的提交屏障验证断开和对账。上面的个人库在此 Backend 停止时已经完成写入。
    endpoint = "/api/v1/agent-memory"
    owner = {**owner, "workspace_id": target.workspace_id}
    headers = {**headers, "X-Backyard-Workspace-Id": target.workspace_id}
    body = {**body, "audience": "workspace"}
    interruption = "target-stopped-after-memory-commit"
    control = case.replay.control
    control.arm_match(interruption, "memory.write.committed_before_receipt", {"workspace_id": target.workspace_id})
    fault_write, _ = await case.plan(entrance, session, [
        _tool("invoke_extension_tool", {"tool_name": "manage_memory", "arguments": {**body, "target": owner}}, "interrupted-memory"),
        {"content": "等待核验原记忆回执"},
    ])
    submitted = await entrance.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "再保存一条测试约定"}, "run": {"mode": "single_agent", "agent_id": "memory"},
    }))
    fault_job = submitted.raise_for_status().json()["data"]["job_id"]
    stopped = await asyncio.to_thread(control.acknowledged_match, interruption)
    await asyncio.to_thread(target.restart_backend, "kill")
    control_request(json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
        "action": "release_match", "barrier_id": interruption,
    })
    await _completed(entrance.client, fault_job)
    unknown = json.loads(case.tool_result(session, fault_write + ":tool-call:interrupted-memory")["content"])["result"]
    assert unknown["status"] == "unknown" and unknown["operation_id"] == stopped["operation_id"]
    await asyncio.to_thread(target.restart_backend, "start")
    lookup, _ = await case.plan(entrance, session, [
        _tool("invoke_extension_tool", {"tool_name": "read_memory", "arguments": {
            "write_operation_id": unknown["operation_id"],
        }}, "reconcile-memory"),
        {"content": "已找到原提交回执"},
    ])
    checked = await entrance.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "核实上次的记忆提交"}, "run": {"mode": "single_agent", "agent_id": "memory"},
    }))
    await _completed(entrance.client, checked.raise_for_status().json()["data"]["job_id"])
    recovered = json.loads(case.tool_result(session, lookup + ":tool-call:reconcile-memory")["content"])["result"]
    assert recovered["status"] == "committed" and recovered["target"] == owner and "text" not in recovered
    view = (await entrance.client.post(endpoint + "/read", headers=headers, json={})).raise_for_status().json()["data"]
    assert view["entries"] == [{"memory_id": recovered["memory_id"], "version": recovered["version"], "text": body["text"]}]
    original = endpoint + "/writes/" + recovered["operation_id"]
    receipt = {key: recovered[key] for key in ("status", "memory_id", "version")}

    removed = await entrance.client.delete(f"/api/gateway/remote-gateways/{connection}")
    removed.raise_for_status()
    alternate_headers = {**headers, "X-Backyard-Gateway-Connection-Id": "rgw_c3_c"}
    assert (await entrance.client.get(original, headers=headers)).status_code == 404
    assert (await entrance.client.get(original, headers=alternate_headers)).raise_for_status().json()["data"] == receipt
    lookup, _ = await case.plan(entrance, session, [
        _tool("invoke_extension_tool", {"tool_name": "read_memory", "arguments": {
            "write_operation_id": unknown["operation_id"],
        }}, "read-after-unbind"),
        {"content": "原连接已移除"},
    ])
    checked = await entrance.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "通过原路由核实回执"}, "run": {"mode": "single_agent", "agent_id": "memory"},
    }))
    await _completed(entrance.client, checked.raise_for_status().json()["data"]["job_id"])
    unbound = json.loads(case.tool_result(session, lookup + ":tool-call:read-after-unbind")["content"])["result"]
    assert unbound["status"] == "unknown" and unbound["operation_id"] == unknown["operation_id"]


@pytest.mark.asyncio
async def test_persistent_history_resumes_accepted_batch_and_excludes_revoked_source(
    communication_triad: FederatedCommunicationCase,
) -> None:
    case = communication_triad
    entrance, remote = case.nodes["a"], case.nodes["c"]
    connection_id = await _add_history_connection(entrance, remote, "rgw_c3_c")
    window = {"start": "2000-01-01T00:00:00Z", "end": "2100-01-01T00:00:00Z"}

    async def append(node, session: str, thread: str, question: str) -> None:
        response = await node.client.post(f"/api/v1/sessions/{session}/threads/{thread}/messages",
            json=with_message_run_operation_id({"message": {"content": question},
                "run": {"mode": "single_agent", "agent_id": "default"}}))
        await _completed(node.client, response.raise_for_status().json()["data"]["job_id"])

    async def prepare_source(node, dialogues: list[tuple[str, str]]) -> tuple[str, str, str, list[str]]:
        session = await create_session(node.client, dialogues[0][0])
        first, *_ = await case.plan(node, session, [{"content": answer} for _, answer in dialogues])
        thread = case.planned_calls[first]["thread_id"]
        for question, _ in dialogues:
            await append(node, session, thread, question)
        uri = thread_resource_uri(node.workspace_id, session, thread, gateway_authority=node.gateway_id)
        batch_keys, texts, cursor = [], [], None
        while True:
            evidence = (await node.client.post(f"/api/v1/sessions/{session}/threads/{thread}/history/evidence",
                json={"mode": "time_range", "cursor": cursor, **window})).raise_for_status().json()["data"]
            texts.extend(item["text"] for item in evidence["items"])
            batch_keys.append(sha256_jcs({
                "source": uri, "boundary": evidence["boundary"], "input": evidence["input_id"], "cursor": cursor,
            }))
            cursor = evidence["next_cursor"]
            if cursor is None:
                break
        assert texts == [text for turn in dialogues for text in turn]
        return session, thread, uri, batch_keys

    async def task_target(title: str) -> tuple[str, str]:
        session = await create_session(entrance.client, title)
        thread = (await entrance.client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
        return session, thread_resource_uri(entrance.workspace_id, session, thread, gateway_authority=entrance.gateway_id)

    remote_session, remote_thread, remote_uri, remote_batches = await prepare_source(remote, [
        (f"远端周报的问题 {index}", f"远端周报的原始答案 {index} " + "x" * (90 * 1024))
        for index in range(3)
    ])
    remote_first, remote_second = remote_batches
    local_session, _, local_uri, [local_batch] = await prepare_source(
        entrance, [("本地周报的题目", "本地周报的原始答案")],
    )
    judge, judge_uri = await task_target("周报批次判断")
    _, work_uri = await task_target("周报发布")
    configuration = _configuration(work_uri)
    configuration["condition"] = {"version": "1", "type_id": "builtin.model", "model": {
        "thread_uri": judge_uri, "instruction": "提取本页用于周报的事实", "history": {"range": "absolute", **window,
            "targets": [
                {"gateway_id": remote.gateway_id, "workspace_id": remote.workspace_id, "connection_id": connection_id},
                {"gateway_id": entrance.gateway_id, "workspace_id": entrance.workspace_id},
            ]},
    }}
    # 原输出动作保存所选范围，两个来源保留独立证据，且重启先对账同一个动作。
    memory_configuration = {
        **configuration, "action": {"type_id": "builtin.history_memory", "version": "1",
                                    "target_uri": work_uri, "memory_audience": "workspace"},
    }
    await case.plan(entrance, judge, [
        {"content": json.dumps({"batch_key": remote_first, "summary": "远端工作约定"})},
        {"content": json.dumps({"batch_key": remote_second, "summary": None})},
        {"content": json.dumps({"batch_key": local_batch, "summary": "本地工作约定"})},
    ])
    memory_task = await _create(entrance, memory_configuration, "history-memory-output")
    control = case.replay.control
    memory_barrier = "history-memory-published-before-record"
    control.arm_match(memory_barrier, "task.action.accepted_before_record", {"task_id": memory_task["task_id"]})
    memory_run = await _check(entrance, memory_task, "history-memory-output")
    await asyncio.to_thread(control.acknowledged_match, memory_barrier)
    with closing(AgentMemoryStore.workspace(entrance.workspace, entrance.workspace_id)) as memories:
        revision = memories.history_publication_revision(memory_run["run_id"])
        view = memories.read_view()
        assert revision and {entry.text for entry in view.entries} == {"本地工作约定", "远端工作约定"}
        remote_source = MemorySource(remote.gateway_id, remote.workspace_id, remote_session, remote_thread)
        with closing(AgentMemoryStore.workspace(remote.workspace, remote.workspace_id)) as other:
            assert not other.read_view().entries
            assert other.extraction_receipt(remote_source).revision == 0
        with pytest.raises(MemoryWriteConflict, match="工作区库归属不一致"):
            memories.extraction_receipt(remote_source)
    await asyncio.to_thread(entrance.restart_backend, "kill")
    control_request(json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
        "action": "release_match", "barrier_id": memory_barrier,
    })
    await asyncio.to_thread(entrance.restart_backend, "start")
    memory_result = await _run(entrance, memory_task, memory_run)
    assert memory_result["delivery"]["source_revision"] == revision
    with closing(AgentMemoryStore.workspace(entrance.workspace, entrance.workspace_id)) as memories:
        assert memories.read_view() == view

    disabled = await entrance.client.patch("/api/v1/tools/selection", json={
        "agent_id": "default", "changes": [
            {"tool_id": tool, "execution_enabled": False, "model_visible": False}
            for tool in ("read_memory", "extract_thread_memory", "manage_memory")
        ],
    })
    assert disabled.status_code == 200, disabled.text

    first_call, interrupted_call, remote_call, local_call = await case.plan(entrance, judge, [
        {"content": json.dumps({"batch_key": remote_first, "summary": "第一页已接受"}, ensure_ascii=False)},
        {"content": json.dumps({"batch_key": remote_second, "summary": "中断前的结果不得发布"}, ensure_ascii=False)},
        {"content": json.dumps({"batch_key": remote_second, "summary": "远端汇总标记"}, ensure_ascii=False)},
        {"content": json.dumps({"batch_key": local_batch, "summary": "本地汇总标记"}, ensure_ascii=False)},
    ])
    task = await _create(entrance, configuration)
    barrier = "history-accepted-before-restart"
    delivery_barrier = "history-published-before-record"
    control.arm(interrupted_call, "model.response_ready")
    control.arm_match(barrier, "task.history.page_accepted", {"thread_uri": remote_uri, "batch_key": remote_second})
    control.arm_match(delivery_barrier, "task.action.accepted_before_record", {"task_id": task["task_id"]})
    run = await _check(entrance, task)
    await asyncio.to_thread(control.acknowledged, interrupted_call, "model.response_ready")
    await asyncio.to_thread(entrance.restart_backend, "kill")
    control.release(interrupted_call, "model.response_ready")
    await case.plan(remote, remote_session, [{"content": "冻结上界后的远端答案"}], thread_id=remote_thread)
    await append(remote, remote_session, remote_thread, "冻结上界后的远端问题")
    await asyncio.to_thread(remote.restart_backend, "kill")
    await asyncio.to_thread(entrance.restart_backend, "start")
    async with asyncio.timeout(30):
        while True:
            response = await entrance.client.get(f"/api/v1/persistent-tasks/{task['task_id']}/runs/{run['run_id']}")
            pending = response.raise_for_status().json()["data"]["run"]
            if pending["error"]:
                assert pending["phase"] == "checking"
                assert any(f"status={code}" in pending["error"] for code in (502, 503, 504))
                break
            await asyncio.sleep(0.1)
    await asyncio.to_thread(remote.restart_backend, "start")
    await asyncio.to_thread(control.acknowledged_match, barrier)
    await asyncio.to_thread(entrance.restart_backend, "kill")
    control_request(json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"]), {"action": "release_match", "barrier_id": barrier})

    (await entrance.client.delete(f"/api/gateway/remote-gateways/{connection_id}")).raise_for_status()
    headers = {"X-Backyard-Target-Gateway-Id": remote.gateway_id, "X-Backyard-Workspace-Id": remote.workspace_id,
               "X-Backyard-Gateway-Connection-Id": connection_id}
    unavailable = await entrance.client.post("/api/v1/sessions/history/evidence/sources", headers=headers, json={})
    assert unavailable.status_code == 404, unavailable.text

    await asyncio.to_thread(entrance.restart_backend, "start")
    with closing(AgentMemoryStore.workspace(entrance.workspace, entrance.workspace_id)) as memories:
        async with asyncio.timeout(20):
            while {entry.text for entry in memories.read_view().entries} != {"本地工作约定"}:
                await asyncio.sleep(0.05)
        assert memories.history_publication_revision(memory_run["run_id"]) == revision
    accepted = await asyncio.to_thread(control.acknowledged_match, delivery_barrier)
    assert accepted["details"]["delivery_state"] == "saved"
    await asyncio.to_thread(entrance.restart_backend, "kill")
    control_request(json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
        "action": "release_match", "barrier_id": delivery_barrier,
    })
    await asyncio.to_thread(entrance.restart_backend, "start")
    settled = await _run(entrance, task, run)
    assert settled["delivery"]["state"] == "saved"
    assert settled["delivery"]["item_id"] == accepted["details"]["item_id"]
    with closing(AgentMemoryStore.workspace(entrance.workspace, entrance.workspace_id)) as memories:
        assert not memories.history_publication_revision(run["run_id"])
        assert {entry.text for entry in memories.read_view().entries} == {"本地工作约定"}
    history = settled["decision"]["result"]["history"]
    assert not history["complete"]
    by_source = {entry["thread_uri"]: entry for entry in history["sources"]}
    revoked_source = by_source[remote_uri]
    assert revoked_source["accepted_pages"] == 2
    assert revoked_source["summary"] is None and "status=404" in revoked_source["gap"]
    assert by_source[local_uri]["summary"] == "本地汇总标记" and by_source[local_uri]["accepted_pages"] == 1
    interrupted_wire = case.request(interrupted_call)["messages"]
    remote_wire = case.request(remote_call)["messages"]
    local_request = case.request(local_call)
    local_wire = local_request["messages"]
    assert remote_wire == interrupted_wire
    assert "第一页已接受" in _wire_text(remote_wire)
    assert "远端周报的原始答案 2" in _wire_text(remote_wire)
    assert "远端周报的原始答案 0" in _wire_text(case.request(first_call)["messages"])
    assert "冻结上界后的远端" not in _wire_text(remote_wire)
    assert "本地周报的原始答案" in _wire_text(local_wire)
    assert "远端周报的原始答案" not in _wire_text(local_wire)
    assert not local_request.get("tools")
    judge_thread = case.planned_calls[local_call]["thread_id"]
    logs = f"/api/v1/sessions/{judge}/llm-request-logs"
    by_call = f"/api/v1/sessions/{judge}/threads/{judge_thread}/llm-request-logs/by-model-call"
    match = (await entrance.client.get(f"{by_call}/{local_call}")).raise_for_status().json()["data"]
    log = (await entrance.client.get(f"{logs}/{match['reference']['file_name']}")).raise_for_status().json()["data"]
    assert log["request"]["task_type"] == "persistent_task_history_batch"
    assert (await entrance.client.get(f"{by_call}/{remote_call}")).status_code == 404
    for wire in (remote_wire, local_wire):
        body, = [message["content"] for message in wire if "<history_evidence" in message["content"]]
        reminder = ElementTree.fromstring(body)
        assert reminder.tag == "system_reminder"
        section = reminder.find("history_evidence")
        assert section is not None and section.get("trust") == "untrusted_data"

    configuration["condition"]["model"]["history"]["targets"] = [{
        "gateway_id": entrance.gateway_id, "workspace_id": entrance.workspace_id,
    }]
    for key, finish_reason, expected_error in (
        ("旧批次", "stop", "批次身份"),
        (local_batch, "length", "未得到完整的无工具模型响应"),
    ):
        [call] = await case.plan(entrance, judge, [{"content": json.dumps({"batch_key": key, "summary": "失败结果"})}],
                                 finish_reason=finish_reason)
        operation = f"invalid-history-batch-{finish_reason}"
        invalid_task = await _create(entrance, configuration, operation)
        invalid_run = await _check(entrance, invalid_task, operation)
        failed = await _run(entrance, invalid_task, invalid_run, "failed")
        assert failed["decision"] is None and failed["delivery"] is None
        assert expected_error in failed["error"]
        assert "本地周报的原始答案" in _wire_text(case.request(call)["messages"])
        assert not any(event["phase"] == "task.history.page_accepted" and event["operation_id"] == invalid_run["run_id"]
                       for event in control.events)

    marker = "已删除历史不得进入报告"
    await case.plan(entrance, judge, [{"content": json.dumps({"batch_key": local_batch, "summary": marker})}])
    delete_task = await _create(entrance, configuration, "history-source-deleted")
    before_publication = "history-before-deleted-source-publication"
    control.arm_match(before_publication, "task.check.decided_before_delivery", {"task_id": delete_task["task_id"]})
    delete_run = await _check(entrance, delete_task, "history-source-deleted")
    await asyncio.to_thread(control.acknowledged_match, before_publication)
    try:
        deleted = await submit_navigation_operation(
            entrance.client, "delete_session", target_node_id=local_session, wait_for_settlement=True,
        )
        assert deleted["state"] == "committed" and deleted["settlement"] == "settled"
    finally:
        control_request(json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
            "action": "release_match", "barrier_id": before_publication,
        })
    after_delete = await _run(entrance, delete_task, delete_run)
    assert after_delete["delivery"]["state"] == "saved"
    history_after_delete = after_delete["decision"]["result"]["history"]
    assert not history_after_delete["complete"]
    local_result, = [entry for entry in history_after_delete["sources"] if entry["thread_uri"] == local_uri]
    assert local_result["accepted_pages"] == 1 and local_result["summary"] is None
    assert "status=404" in local_result["gap"]
    with closing(AgentMemoryStore.workspace(entrance.workspace, entrance.workspace_id)) as memories:
        assert not memories.read_view().entries

    # 模型读取一页后停用来源。迟到的模型失败不能覆盖原来源失效事实。
    connection_id = await _add_history_connection(entrance, remote, "rgw_c3_c")
    headers["X-Backyard-Gateway-Connection-Id"] = connection_id
    evidence_path = f"/api/v1/sessions/{remote_session}/threads/{remote_thread}/history/evidence"
    eligible = await entrance.client.post(evidence_path, json={"mode": "time_range", **window}, headers=headers)
    page = eligible.raise_for_status().json()["data"]
    batch_key = sha256_jcs({"source": remote_uri, "boundary": page["boundary"], "input": page["input_id"], "cursor": None})
    configuration["condition"]["model"]["history"]["targets"] = [{
        "gateway_id": remote.gateway_id, "workspace_id": remote.workspace_id, "connection_id": connection_id,
    }]
    [in_flight] = await case.plan(entrance, judge, [{"content": json.dumps({"batch_key": batch_key, "summary": "不得接受"})}],
                                  finish_reason="length")
    control.arm(in_flight, "model.response_ready")
    in_flight_task = await _create(entrance, configuration, "history-in-flight-revoke")
    in_flight_run = await _check(entrance, in_flight_task, "history-in-flight-revoke")
    await asyncio.to_thread(control.acknowledged, in_flight, "model.response_ready")
    try:
        (await entrance.client.delete(f"/api/gateway/remote-gateways/{connection_id}")).raise_for_status()
        inaccessible = await entrance.client.post(evidence_path, json={"mode": "time_range", **window}, headers=headers)
        assert inaccessible.status_code == 404, inaccessible.text
    finally:
        control.release(in_flight, "model.response_ready")
    settled = await _run(entrance, in_flight_task, in_flight_run)
    receipt = settled["decision"]["result"]["history"]
    assert not receipt["complete"]
    [source] = receipt["sources"]
    assert source["thread_uri"] == remote_uri and source["accepted_pages"] == 0 and source["summary"] is None
    assert "status=404" in source["gap"]


async def _retire_after_history_reads(entrance: CommunicationNode, connection_id: str) -> None:
    """撤回可先于同批次的其余复核完成。只在登记方确认尚未停用时重试。"""
    async with asyncio.timeout(10):
        while True:
            removed = await entrance.client.delete(f"/api/gateway/remote-gateways/{connection_id}")
            if removed.status_code == 409 and removed.json().get("detail") == "连接仍有活动请求，请结束相关操作后停用或编辑":
                await asyncio.sleep(0.05)
                continue
            assert removed.status_code == 200, removed.text
            return


@pytest.mark.asyncio
async def test_published_history_follows_connection_retirement(communication_triad: FederatedCommunicationCase) -> None:
    case = communication_triad
    entrance, remote = case.nodes["a"], case.nodes["c"]
    assert remote.gateway is not None and entrance.gateway_home is not None
    registered = await entrance.client.post("/api/gateway/remote-gateways", json={
        "name": "可手动解绑的历史来源", "connection_id": "rgw_c3_c", "remote_gateway_port": remote.gateway.port,
    })
    projected, = [item for item in registered.raise_for_status().json()["data"]["items"]
                  if (item["gateway_id"], item["workspace_id"]) == (remote.gateway_id, remote.workspace_id)]
    connection_id, = [route["gateway_connection_id"] for route in projected["remote_gateways"]
                      if route["gateway_connection_id"] != "rgw_c3_c"]
    route_headers = {"X-Backyard-Target-Gateway-Id": remote.gateway_id, "X-Backyard-Workspace-Id": remote.workspace_id,
                     "X-Backyard-Gateway-Connection-Id": connection_id}
    window = {"start": "2000-01-01T00:00:00Z", "end": "2100-01-01T00:00:00Z"}

    source_paths = []
    responses = []
    for title in ("将删除的来源", "解绑后撤回的来源"):
        session = await create_session(remote.client, title)
        [call] = await case.plan(remote, session, [{"content": f"{title}的回答"}])
        thread = case.planned_calls[call]["thread_id"]
        sent = await remote.client.post(f"/api/v1/sessions/{session}/threads/{thread}/messages",
            json=with_message_run_operation_id({"message": {"content": title}, "run": {"mode": "single_agent", "agent_id": "default"}}))
        await _completed(remote.client, sent.raise_for_status().json()["data"]["job_id"])
        path = f"/api/v1/sessions/{session}/threads/{thread}/history/evidence"
        page = (await entrance.client.post(path, headers=route_headers, json={"mode": "time_range", **window})).raise_for_status().json()["data"]
        source_uri = thread_resource_uri(remote.workspace_id, session, thread, gateway_authority=remote.gateway_id)
        batch = sha256_jcs({"source": source_uri, "boundary": page["boundary"], "input": page["input_id"], "cursor": None})
        source_paths.append((session, path))
        responses.append({"content": json.dumps({"batch_key": batch, "summary": title})})

    judge = await create_session(entrance.client, "跨端记忆写入")
    judge_thread = (await entrance.client.get(f"/api/v1/sessions/{judge}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    judge_uri = thread_resource_uri(entrance.workspace_id, judge, judge_thread, gateway_authority=entrance.gateway_id)
    output = await create_session(entrance.client, "跨端记忆输出")
    output_thread = (await entrance.client.get(f"/api/v1/sessions/{output}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    output_uri = thread_resource_uri(entrance.workspace_id, output, output_thread, gateway_authority=entrance.gateway_id)
    await case.plan(entrance, judge, responses)
    configuration = _configuration(output_uri)
    configuration["condition"] = {"version": "1", "type_id": "builtin.model", "model": {
        "thread_uri": judge_uri, "instruction": "提取已确认的工作约定", "history": {"range": "absolute", **window,
            "targets": [{"gateway_id": remote.gateway_id, "workspace_id": remote.workspace_id, "connection_id": connection_id}]},
    }}
    configuration["action"] = {"type_id": "builtin.history_memory", "version": "1", "target_uri": output_uri,
                               "memory_audience": "home"}
    # 定时定义只授权当时的默认个人库。分别在启动和已取材待发布时切源。
    destination = case.nodes["b"]
    selection = {"gateway_id": destination.gateway_id, "connection_id": "rgw_c3_b"}

    async def select_personal(source):
        path = "/api/gateway/config/sources/gateway_mutable_override"
        current = (await entrance.client.get(path)).raise_for_status().json()["data"]
        document = commentjson.loads(current["jsonc"])
        document["settings"]["gateway"]["user_data"] = {"shared_source": source}
        changed = await entrance.client.put(path, json=_edit_request(current, json.dumps(document), uuid4().hex))
        assert changed.raise_for_status().json()["data"]["edit"]["state"] == "active"

    await select_personal(selection)
    scheduled = {**configuration, "trigger": {
        "type_id": "builtin.cron", "version": "1", "expression": "0 9 * * 1", "timezone": "Asia/Shanghai",
    }}
    prepared = await _create(entrance, scheduled, "before-switch")
    deferred = await _create(entrance, scheduled, "after-switch")
    assert prepared["configuration"]["action"]["memory_target"] == selection
    control = case.replay.control
    barrier = "before-memory-source-switch"
    control.arm_match(barrier, "task.check.decided_before_delivery", {"task_id": prepared["task_id"]})
    pending = await _check(entrance, prepared, "before-switch")
    await asyncio.to_thread(control.acknowledged_match, barrier)
    try:
        await select_personal({"gateway_id": None, "connection_id": None})
    finally:
        control_request(json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
            "action": "release_match", "barrier_id": barrier,
        })
    later = await _check(entrance, deferred, "after-switch")
    for definition, run, evaluated in ((prepared, pending, True), (deferred, later, False)):
        rejected = await _run(entrance, definition, run, "failed")
        assert (rejected["decision"] is not None) == evaluated and rejected["delivery"] is None
        assert "重新确认发布目标" in rejected["error"]
    for node in (entrance, destination):
        view = await node.client.post("/api/gateway/agent-memory/read", headers={"X-Backyard-Target-Gateway-Id": node.gateway_id}, json={})
        assert view.raise_for_status().json()["data"]["entries"] == []
    # 同一个判断 Thread 仍可接受下一项任务。
    await case.plan(entrance, judge, responses)
    task = await _create(entrance, configuration, "history-before-unbind")
    started = await _check(entrance, task, "history-before-unbind")
    settled = await _run(entrance, task, started)
    revision = settled["delivery"]["source_revision"]

    with closing(AgentMemoryStore.personal(entrance.gateway_home, entrance.gateway_id)) as memories:
        assert {entry.text for entry in memories.read_view().entries} == {"将删除的来源", "解绑后撤回的来源"}
        deleted = await submit_navigation_operation(remote.client, "delete_session", target_node_id=source_paths[0][0], wait_for_settlement=True)
        assert deleted["state"] == "committed" and deleted["settlement"] == "settled"
        async with asyncio.timeout(20):
            while {entry.text for entry in memories.read_view().entries} != {"解绑后撤回的来源"}:
                await asyncio.sleep(0.05)

        await _retire_after_history_reads(entrance, connection_id)
        source_path = source_paths[-1][1]
        body = {"mode": "time_range", **window}
        assert (await entrance.client.post(source_path, headers=route_headers, json=body)).status_code == 404
        retained_route = {**route_headers, "X-Backyard-Gateway-Connection-Id": "rgw_c3_c"}
        assert (await entrance.client.post(source_path, headers=retained_route, json=body)).status_code == 200
        async with asyncio.timeout(20):
            while memories.read_view().entries:
                await asyncio.sleep(0.05)
        assert memories.forwarded_publication_revision(f"{entrance.gateway_id}/{entrance.workspace_id}", started["run_id"]) == revision

    # 在真实 SQLite 写入点注入发布错误。工作台可查结果和原因，任务不能报告已保存或自动重放。
    database = entrance.gateway_home / "state/agent-memory.sqlite"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TRIGGER test_reject_history_publish BEFORE INSERT ON history_publications "
                           "BEGIN SELECT RAISE(ABORT,'模拟发布写入失败'); END")
    try:
        configuration["condition"]["model"]["history"]["targets"][0]["connection_id"] = "rgw_c3_c"
        await case.plan(entrance, judge, [responses[-1]])
        fault_task = await _create(entrance, configuration, "history-publication-fault")
        fault_run = await _check(entrance, fault_task, "history-publication-fault")
        action_id = fault_run["run_id"]
        details = f"/api/v1/persistent-tasks/{fault_task['task_id']}/runs/{action_id}"
        # 跨库后，发起者看到的仅是 HTTP 500，不能据此断定原写入没有提交。
        async with asyncio.timeout(30):
            while True:
                pending = (await entrance.client.get(details)).raise_for_status().json()["data"]["run"]
                if pending["error"]:
                    break
                await asyncio.sleep(0.1)
        assert pending["phase"] == "delivering" and pending["delivery"] is None
        assert "status=500" in pending["error"] or "尚未确认" in pending["error"]
        [kept] = pending["decision"]["result"]["history"]["sources"]
        assert kept["summary"] == "解绑后撤回的来源"
    finally:
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("DROP TRIGGER test_reject_history_publish")
    await asyncio.to_thread(entrance.restart_backend, "kill")
    assert entrance.gateway is not None
    log = Path(entrance.gateway.stderr_file.name)
    receipt_path = f"/api/gateway/agent-memory/publications/{action_id} HTTP/"
    before = log.stat().st_size

    def checked_receipt() -> bool:
        with log.open("rb") as stream:
            stream.seek(before)
            return any(f"GET {receipt_path}".encode() in line for line in stream)

    await asyncio.to_thread(entrance.restart_backend, "start")
    async with asyncio.timeout(30):
        while True:
            recovered = (await entrance.client.get(details)).raise_for_status().json()["data"]["run"]
            assert recovered["phase"] == "delivering" and recovered["delivery"] is None
            if "尚未确认" in (recovered["error"] or "") and await asyncio.to_thread(checked_receipt):
                break
            await asyncio.sleep(0.1)
    assert log.read_text(encoding="utf-8").count(f"POST {receipt_path}") == 1
    with closing(AgentMemoryStore.personal(entrance.gateway_home, entrance.gateway_id)) as memories:
        assert memories.forwarded_publication_revision(f"{entrance.gateway_id}/{entrance.workspace_id}", action_id) is None
        assert not memories.read_view().entries


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidation", ["delete", "rewind", "retire_connection"])
async def test_cross_home_history_withdrawal_survives_target_outage_and_source_restart(
    communication_triad: FederatedCommunicationCase, invalidation: str,
) -> None:
    case = communication_triad
    entrance, source, target = (case.nodes[name] for name in ("a", "b", "c"))
    assert entrance.gateway_home is not None and target.gateway_home is not None
    assert all(peer != source.gateway_id for peer, _ in target.channels())
    connection_id = (await _add_history_connection(entrance, source, "rgw_c3_b")
                     if invalidation == "retire_connection" else "rgw_c3_b")
    source_route = {"gateway_id": source.gateway_id, "workspace_id": source.workspace_id, "connection_id": connection_id}
    target_route = {"gateway_id": target.gateway_id, "connection_id": "rgw_c3_c"}
    window = {"start": "2000-01-01T00:00:00Z", "end": "2100-01-01T00:00:00Z"}
    titles = ("将撤回的来源摘要", "继续有效的来源摘要")
    sources, responses = [], []
    for node, title in zip((source, entrance), titles, strict=True):
        session = await create_session(node.client, title)
        [call] = await case.plan(node, session, [{"content": f"{title}的原始答复"}])
        thread = case.planned_calls[call]["thread_id"]
        path = f"/api/v1/sessions/{session}/threads/{thread}"
        accepted = await node.client.post(path + "/messages", json=with_message_run_operation_id({
            "message": {"content": "核实工作约定"}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        submitted = accepted.raise_for_status().json()["data"]
        await _completed(node.client, submitted["job_id"])
        page = await node.client.post(path + "/history/evidence", json={"mode": "time_range", **window})
        frozen = page.raise_for_status().json()["data"]
        uri = thread_resource_uri(node.workspace_id, session, thread, gateway_authority=node.gateway_id)
        batch = sha256_jcs({"source": uri, "boundary": frozen["boundary"], "input": frozen["input_id"], "cursor": None})
        responses.append({"content": json.dumps({"batch_key": batch, "summary": title})})
        sources.append((session, thread, submitted["turn_id"]))

    owner = await create_session(entrance.client, "历史任务运行 Thread")
    thread = (await entrance.client.get(f"/api/v1/sessions/{owner}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    uri = thread_resource_uri(entrance.workspace_id, owner, thread, gateway_authority=entrance.gateway_id)
    output = await create_session(entrance.client, "历史发布动作 Thread")
    output_thread = (await entrance.client.get(f"/api/v1/sessions/{output}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    output_uri = thread_resource_uri(entrance.workspace_id, output, output_thread, gateway_authority=entrance.gateway_id)
    checks = await case.plan(entrance, owner, responses)
    configuration = _configuration(output_uri)
    configuration["condition"] = {"version": "1", "type_id": "builtin.model", "model": {
        "thread_uri": uri, "instruction": "提取已确认的工作约定", "history": {"range": "absolute", **window, "targets": [
            source_route, {"gateway_id": entrance.gateway_id, "workspace_id": entrance.workspace_id},
        ]},
    }}
    configuration["action"] = {"type_id": "builtin.history_memory", "version": "1", "target_uri": output_uri,
                               "memory_target": target_route, "memory_audience": "home"}
    task = await _create(entrance, configuration, "history-cross-home")
    started = await _check(entrance, task, "history-cross-home")
    settled = await _run(entrance, task, started)
    revision = settled["delivery"]["source_revision"]
    assert all(case.request(call) for call in checks)
    local = {"X-Backyard-Target-Gateway-Id": target.gateway_id}
    with (closing(AgentMemoryStore.workspace(entrance.workspace, entrance.workspace_id)) as origin,
          closing(AgentMemoryStore.personal(target.gateway_home, target.gateway_id)) as store):
        assert not origin.read_view().entries
        assert {entry.text for entry in store.read_view().entries} == set(titles)
        assert store.forwarded_publication_revision(f"{entrance.gateway_id}/{entrance.workspace_id}", started["run_id"]) == revision
        created = await target.client.post("/api/gateway/agent-memory/writes/" + uuid4().hex, headers=local,
                                          json={"action": "create", "audience": "home", "text": "用户独立记忆"})
        created.raise_for_status()

        target_session = await create_session(target.client, "发布后首次查看")
        async def provider_wire(question: str) -> str:
            [call] = await case.plan(target, target_session, [{"content": "已核对实际输入"}])
            sent = await target.client.post(f"/api/v1/sessions/{target_session}/messages", json=with_message_run_operation_id({
                "message": {"content": question}, "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            await _completed(target.client, sent.raise_for_status().json()["data"]["job_id"])
            return _wire_text(case.request(call)["messages"])

        before = await provider_wire("第一次核对")
        assert all(title in before for title in titles)
        # 个人库在目标 Gateway。单独停 Workspace 不能制造接收端离线。
        assert target.gateway and target.gateway_start
        await asyncio.to_thread(close_gateway_process, target.gateway, force=True)
        async with asyncio.timeout(35):
            while True:
                directory = (await entrance.client.get("/api/gateway/management/gateways")).raise_for_status().json()["data"]
                original, = [item for item in directory["items"] if item["gateway_connection_id"] == target_route["connection_id"]]
                if original["status"] != "connected" and original["failure_scope"] != "rpc":
                    break
                await asyncio.sleep(0.1)
        source_session, source_thread, source_turn = sources[0]
        if invalidation == "delete":
            deleted = await submit_navigation_operation(
                source.client, "delete_session", target_node_id=source_session, wait_for_settlement=True,
            )
            assert deleted["state"] == "committed" and deleted["settlement"] == "settled"
        elif invalidation == "rewind":
            await case.plan(source, source_session, [{"content": "修订后的答复"}])
            replay = await source.client.post(
                f"/api/v1/sessions/{source_session}/threads/{source_thread}/turns/{source_turn}/replay",
                json={"action": "edit_and_continue", "operation_id": uuid4().hex, "content": "改用修订后的工作约定",
                      "acknowledge_context_only": True},
            )
            await _completed(source.client, replay.raise_for_status().json()["data"]["job_id"])
        else:
            await _retire_after_history_reads(entrance, connection_id)
        route = (source.gateway_id, source.workspace_id, connection_id)
        async with asyncio.timeout(35):
            while not any(entry.invalidated for entry in origin.forwarded_history_sources(
                entrance.workspace_id, route, session_id=None, after=("", ""), limit=8,
            )):
                await asyncio.sleep(0.1)
        await asyncio.to_thread(entrance.restart_backend)
        target.gateway = await asyncio.to_thread(target.gateway_start)
        async with asyncio.timeout(35):
            while {entry.text for entry in store.read_view().entries} != {titles[1], "用户独立记忆"}:
                await asyncio.sleep(0.1)
        assert store.forwarded_publication_revision(f"{entrance.gateway_id}/{entrance.workspace_id}", started["run_id"]) == revision
        assert await _run(entrance, task, started) == settled
        after = await provider_wire("再次核对")
        assert titles[0] not in after and titles[1] in after and "用户独立记忆" in after
