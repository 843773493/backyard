"""精确历史取材经真实 Gateway 路由和目标的读权限。"""

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from xml.etree import ElementTree

import commentjson
import pytest
from boxteam_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.core.resource_uri import thread_resource_uri
from app.domain.itemized.hashing import sha256_jcs
from app.schemas.internal_v2.history_evidence import (
    HistorySourceDirectoryPage,
    HistorySourceDirectoryRequest,
)
from app.services.infrastructure.agent_memory.store import (
    AgentMemoryStore,
    MemorySource,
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
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.communication.cases import (
    FederatedCommunicationCase,
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_triad as communication_triad,  # noqa: PLC0414 - 复用真实联邦装具
)
from tests.support.e2e_control.harness import control_request
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS
from tests.support.session_navigation.http_operations import submit_navigation_operation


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
async def test_history_evidence_uses_the_selected_route_and_checks_read_permission(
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
        "X-BoxTeam-Target-Gateway-Id": target.gateway_id,
        "X-BoxTeam-Workspace-Id": target.workspace_id,
        "X-BoxTeam-Gateway-Connection-Id": "rgw_c3_c",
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
        "connection_id": headers["X-BoxTeam-Gateway-Connection-Id"],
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
            history, memory = json.loads(found["content"])["results"]
            assert history["tool_id"] == "read_thread_evidence" and history["status"] == "available"
            assert "query" in history["input_schema"]["properties"] and not history["skill_names"]
            assert memory["tool_id"] == "manage_memory" and memory["error"]["code"] == "tool-disabled"
            assert "extract_thread_memory" not in _wire_text(case.request(calls[1])["messages"])
        return case.tool_result(reader, f"{calls[-2]}:tool-call:{call_id}")

    read = await use_evidence("remote-evidence", discover=True)
    assert json.loads(read["content"]) == second_data

    assert target.gateway_home is not None
    config_path = target.gateway_home / "config/gateway.jsonc"
    configuration = commentjson.loads(config_path.read_text(encoding="utf-8"))
    permissions = configuration.setdefault("settings", {}).setdefault("gateway", {}).setdefault("permissions", {})
    permissions.setdefault("federation", {})["rules"] = [{"capability": "read", "effect": "deny"}]
    config_path.write_text(json.dumps(configuration, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    async with asyncio.timeout(20):
        while True:
            denied = await entrance.client.post(endpoint, json=payload, headers=headers)
            if denied.status_code == 403:
                break
            assert denied.status_code == 200, denied.text
            await asyncio.sleep(0.05)
    assert "真实历史取材回答" not in denied.text
    validation = await entrance.client.post(validate, json={"boundary": data["boundary"]}, headers=headers)
    assert validation.status_code == 403, validation.text
    with pytest.raises(WorkspaceSessionContextAccessError, match="request_id=history-evidence-boundary-validation") as denied_boundary:
        await validate_through_transport(data["boundary"])
    assert denied_boundary.value.status_code == 403
    with pytest.raises(WorkspaceSessionContextAccessError, match="request_id=history-evidence-directory") as denied_catalog:
        await list_sources()
    assert denied_catalog.value.status_code == 403
    empty_validation = await entrance.client.post(validate, json={"boundary": empty["boundary"]}, headers=headers)
    assert empty_validation.status_code == 403, empty_validation.text
    rejected = await use_evidence("remote-evidence-revoked")
    assert "status=403" in rejected["content"]
    assert "真实历史取材回答" not in rejected["content"]


@pytest.mark.asyncio
async def test_persistent_history_resumes_accepted_batch_and_excludes_revoked_source(
    communication_triad: FederatedCommunicationCase,
) -> None:
    case = communication_triad
    entrance, remote = case.nodes["a"], case.nodes["c"]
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
                {"gateway_id": remote.gateway_id, "workspace_id": remote.workspace_id, "connection_id": "rgw_c3_c"},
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
    with closing(AgentMemoryStore(entrance.gateway_home)) as memories:
        revision = memories.history_publication_revision(memory_run["run_id"])
        view = memories.read_view(entrance.workspace_id)
        assert revision and {entry.text for entry in view.entries} == {"本地工作约定", "远端工作约定"}
        assert not memories.read_view(remote.workspace_id).entries
        assert memories.extraction_receipt(MemorySource(
            remote.gateway_id, remote.workspace_id, remote_session, remote_thread,
        )).revision == 0
    await asyncio.to_thread(entrance.restart_backend, "kill")
    control_request(json.loads(control.environment["BOXTEAM_E2E_TEST_CONTROL"]), {
        "action": "release_match", "barrier_id": memory_barrier,
    })
    await asyncio.to_thread(entrance.restart_backend, "start")
    memory_result = await _run(entrance, memory_task, memory_run)
    assert memory_result["delivery"]["source_revision"] == revision
    with closing(AgentMemoryStore(entrance.gateway_home)) as memories:
        assert memories.read_view(entrance.workspace_id) == view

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
    control_request(json.loads(control.environment["BOXTEAM_E2E_TEST_CONTROL"]), {"action": "release_match", "barrier_id": barrier})

    assert remote.gateway_home is not None
    path = remote.gateway_home / "config/gateway.jsonc"
    config = commentjson.loads(path.read_text(encoding="utf-8"))
    config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("permissions", {}).setdefault(
        "federation", {},
    )["rules"] = [{"capability": "read", "effect": "deny"}]
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    headers = {"X-BoxTeam-Target-Gateway-Id": remote.gateway_id, "X-BoxTeam-Workspace-Id": remote.workspace_id,
               "X-BoxTeam-Gateway-Connection-Id": "rgw_c3_c"}
    async with asyncio.timeout(20):
        while (await entrance.client.post("/api/v1/sessions/history/evidence/sources", headers=headers, json={})).status_code != 403:
            await asyncio.sleep(0.05)

    await asyncio.to_thread(entrance.restart_backend, "start")
    with closing(AgentMemoryStore(entrance.gateway_home)) as memories:
        async with asyncio.timeout(20):
            while {entry.text for entry in memories.read_view(entrance.workspace_id).entries} != {"本地工作约定"}:
                await asyncio.sleep(0.05)
        assert memories.history_publication_revision(memory_run["run_id"]) == revision
    accepted = await asyncio.to_thread(control.acknowledged_match, delivery_barrier)
    assert accepted["details"]["delivery_state"] == "saved"
    await asyncio.to_thread(entrance.restart_backend, "kill")
    control_request(json.loads(control.environment["BOXTEAM_E2E_TEST_CONTROL"]), {
        "action": "release_match", "barrier_id": delivery_barrier,
    })
    await asyncio.to_thread(entrance.restart_backend, "start")
    settled = await _run(entrance, task, run)
    assert settled["delivery"]["state"] == "saved"
    assert settled["delivery"]["item_id"] == accepted["details"]["item_id"]
    with closing(AgentMemoryStore(entrance.gateway_home)) as memories:
        assert not memories.history_publication_revision(run["run_id"])
        assert {entry.text for entry in memories.read_view(entrance.workspace_id).entries} == {"本地工作约定"}
    history = settled["decision"]["result"]["history"]
    assert not history["complete"]
    by_source = {entry["thread_uri"]: entry for entry in history["sources"]}
    revoked_source = by_source[remote_uri]
    assert revoked_source["accepted_pages"] == 2
    assert revoked_source["summary"] is None and "status=403" in revoked_source["gap"]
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
        control_request(json.loads(control.environment["BOXTEAM_E2E_TEST_CONTROL"]), {
            "action": "release_match", "barrier_id": before_publication,
        })
    after_delete = await _run(entrance, delete_task, delete_run)
    assert after_delete["delivery"]["state"] == "saved"
    history_after_delete = after_delete["decision"]["result"]["history"]
    assert not history_after_delete["complete"]
    local_result, = [entry for entry in history_after_delete["sources"] if entry["thread_uri"] == local_uri]
    assert local_result["accepted_pages"] == 1 and local_result["summary"] is None
    assert "status=404" in local_result["gap"]
    with closing(AgentMemoryStore(entrance.gateway_home)) as memories:
        assert not memories.read_view(entrance.workspace_id).entries

    # 一页已发往 Provider 后撤销既有读权限。迟到的模型失败不能覆盖原来源失效事实。
    config["settings"]["gateway"]["permissions"]["federation"].pop("rules")
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    evidence_path = f"/api/v1/sessions/{remote_session}/threads/{remote_thread}/history/evidence"
    async with asyncio.timeout(20):
        while True:
            eligible = await entrance.client.post(evidence_path, json={"mode": "time_range", **window}, headers=headers)
            if eligible.status_code == 200:
                page = eligible.json()["data"]
                break
            assert eligible.status_code == 403, eligible.text
            await asyncio.sleep(0.05)
    batch_key = sha256_jcs({"source": remote_uri, "boundary": page["boundary"], "input": page["input_id"], "cursor": None})
    configuration["condition"]["model"]["history"]["targets"] = [{
        "gateway_id": remote.gateway_id, "workspace_id": remote.workspace_id, "connection_id": "rgw_c3_c",
    }]
    [in_flight] = await case.plan(entrance, judge, [{"content": json.dumps({"batch_key": batch_key, "summary": "不得接受"})}],
                                  finish_reason="length")
    control.arm(in_flight, "model.response_ready")
    in_flight_task = await _create(entrance, configuration, "history-in-flight-revoke")
    in_flight_run = await _check(entrance, in_flight_task, "history-in-flight-revoke")
    await asyncio.to_thread(control.acknowledged, in_flight, "model.response_ready")
    try:
        config["settings"]["gateway"]["permissions"]["federation"]["rules"] = [{"capability": "read", "effect": "deny"}]
        path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        async with asyncio.timeout(20):
            while True:
                inaccessible = await entrance.client.post(evidence_path, json={"mode": "time_range", **window}, headers=headers)
                if inaccessible.status_code == 403:
                    break
                assert inaccessible.status_code == 200, inaccessible.status_code
                await asyncio.sleep(0.1)
    finally:
        control.release(in_flight, "model.response_ready")
    settled = await _run(entrance, in_flight_task, in_flight_run)
    receipt = settled["decision"]["result"]["history"]
    assert not receipt["complete"]
    [source] = receipt["sources"]
    assert source["thread_uri"] == remote_uri and source["accepted_pages"] == 0 and source["summary"] is None
    assert "status=403" in source["gap"]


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
    route_headers = {"X-BoxTeam-Target-Gateway-Id": remote.gateway_id, "X-BoxTeam-Workspace-Id": remote.workspace_id,
                     "X-BoxTeam-Gateway-Connection-Id": connection_id}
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
    task = await _create(entrance, configuration, "history-before-unbind")
    started = await _check(entrance, task, "history-before-unbind")
    settled = await _run(entrance, task, started)
    revision = settled["delivery"]["source_revision"]

    with closing(AgentMemoryStore(entrance.gateway_home)) as memories:
        assert {entry.text for entry in memories.read_view(entrance.workspace_id).entries} == {"将删除的来源", "解绑后撤回的来源"}
        deleted = await submit_navigation_operation(remote.client, "delete_session", target_node_id=source_paths[0][0], wait_for_settlement=True)
        assert deleted["state"] == "committed" and deleted["settlement"] == "settled"
        async with asyncio.timeout(20):
            while {entry.text for entry in memories.read_view(entrance.workspace_id).entries} != {"解绑后撤回的来源"}:
                await asyncio.sleep(0.05)

        removed = await entrance.client.delete(f"/api/gateway/remote-gateways/{connection_id}")
        removed.raise_for_status()
        source_path = source_paths[-1][1]
        body = {"mode": "time_range", **window}
        assert (await entrance.client.post(source_path, headers=route_headers, json=body)).status_code == 404
        retained_route = {**route_headers, "X-BoxTeam-Gateway-Connection-Id": "rgw_c3_c"}
        assert (await entrance.client.post(source_path, headers=retained_route, json=body)).status_code == 200
        async with asyncio.timeout(20):
            while memories.read_view(entrance.workspace_id).entries:
                await asyncio.sleep(0.05)
        assert memories.history_publication_revision(started["run_id"]) == revision

    # 在真实 SQLite 写入点注入发布错误。工作台可查结果和原因，任务不能报告已保存或自动重放。
    database = entrance.gateway_home / "state/agent-memory.sqlite"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TRIGGER test_reject_history_publish BEFORE INSERT ON history_publications "
                           "BEGIN SELECT RAISE(ABORT,'模拟发布写入失败'); END")
    try:
        configuration["condition"]["model"]["history"]["targets"][0]["connection_id"] = "rgw_c3_c"
        await case.plan(entrance, judge, [responses[-1]])
        failed_task = await _create(entrance, configuration, "history-publication-fault")
        failed_run = await _check(entrance, failed_task, "history-publication-fault")
        failed = await _run(entrance, failed_task, failed_run, "failed")
        assert failed["delivery"] is None and "长期记忆动作结果未确认" in failed["error"]
        [kept] = failed["decision"]["result"]["history"]["sources"]
        assert kept["summary"] == "解绑后撤回的来源"
    finally:
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("DROP TRIGGER test_reject_history_publish")
    await asyncio.to_thread(entrance.restart_backend)
    assert await _run(entrance, failed_task, failed_run, "failed") == failed
    with closing(AgentMemoryStore(entrance.gateway_home)) as memories:
        assert memories.history_publication_revision(failed_run["run_id"]) is None
        assert not memories.read_view(entrance.workspace_id).entries
