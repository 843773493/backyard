"""从消息入口验证本地上下文工具发现、参数拒绝及纠正后的真实查询。"""

from __future__ import annotations

import json

from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_uri,
    workspace_session_inventory_uri,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _send,
    _tool_reply,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 复用产品装具，按本文件隔离工作区与产物。
)
from tests.support.api_helpers import create_session
from tests.support.api_waiters import wait_for_job_done
from tests.support.rollout.request_snapshots import read_retained_request_snapshots
from tests.support.sealed_request_audit import assert_ordinary_dispatch


async def test_context_tools_publish_closed_schema_and_pair_argument_errors(
    source_case: RuntimeSourceCase,
) -> None:
    case = source_case
    marker = "context-argument-correction-target"
    target_session = await create_session(case.client, marker)
    session = await create_session(case.client, "上下文工具参数纠正")
    response = await case.client.get(f"/api/v1/sessions/{session}/main-thread")
    assert response.status_code == 200, response.text
    thread = response.json()["data"]["thread_id"]
    workspace_id = case.container.session_context_query_service.workspace_id
    uri = f"backyard://workspace/{workspace_id}"
    valid_read = {"uri": uri, "limit": "7"}
    valid_search = {"uri": uri, "query": marker, "sources": ["session_catalog"], "max_results": "7"}
    unknown_key = "/private/context/argument.json"
    operations = [
        ("search_tools", {"tool_ids": ["read_context", "search_context"]}),
        ("invoke_extension_tool", {"tool_name": "read_context", "arguments": {**valid_read, unknown_key: "private-value"}}),
        ("invoke_extension_tool", {"tool_name": "read_context", "arguments": valid_read}),
        ("invoke_extension_tool", {"tool_name": "search_context", "arguments": {**valid_search, unknown_key: "private-value"}}),
        ("invoke_extension_tool", {"tool_name": "search_context", "arguments": valid_search}),
    ]
    raw_ids = [f"context-arguments-{index}" for index in range(len(operations))]
    calls = await case.plan(session, [
        *[_tool_reply(name, arguments, call_id) for (name, arguments), call_id in zip(operations, raw_ids, strict=True)],
        {"content": "已拒绝未知参数，纠正后读取和搜索成功。"},
    ])
    accepted = await _send(case, session, "发现上下文工具，拒绝未知参数后使用合法参数继续查询。")
    job_id = accepted["job_id"]
    assert isinstance(job_id, str)
    await wait_for_job_done(case.client, job_id, max_attempts=120)
    job_response = await case.client.get(f"/api/v1/jobs/{job_id}")
    assert job_response.status_code == 200, job_response.text
    assert job_response.json()["data"]["status"] == "completed", job_response.text
    requests = [case.request(call) for call in calls]
    messages = requests[-1]["messages"]
    assert isinstance(messages, list)
    results = [message for message in messages if message["role"] == "tool"]
    expected_ids = [f"{call}:tool-call:{raw}" for call, raw in zip(calls[:-1], raw_ids, strict=True)]
    assert [(message["name"], message["tool_call_id"]) for message in results] == [
        (operation[0], call_id) for operation, call_id in zip(operations, raw_ids, strict=True)
    ]
    definitions = json.loads(results[0]["content"])["result"]["results"]
    assert len(definitions) == 2
    for definition in definitions:
        assert definition["schema_state"] == "inline_complete"
        assert definition["input_schema"]["additionalProperties"] is False
        assert not {"scope", "resource_identity"} & definition["input_schema"]["properties"].keys()
    for index in (1, 3):
        envelope = json.loads(results[index]["content"])
        assert envelope["error"]["code"] == "invalid_arguments"
        error = envelope["result"]
        assert "参数校验失败" in error and "stage=extension-tool-arguments" in error
        assert json.loads(error.split("issues=", 1)[1]) == [
            {"parameter": None, "depth": 1, "rule": "extra_forbidden"},
        ]
        assert "private" not in error and "argument.json" not in error
    read_result = json.loads(results[2]["content"])["result"]
    inventory = workspace_session_inventory_uri(workspace_id, gateway_authority=case.gateway_id)
    target_uri = session_resource_uri(workspace_id, target_session, gateway_authority=case.gateway_id)
    assert read_result["uri"] == inventory and read_result["view"] == "inventory"
    item, = [item for item in read_result["items"] if item["uri"] == target_uri]
    assert not {"session_id", "workspace_id"} & item["data"].keys()
    search_result = json.loads(results[4]["content"])["result"]
    assert search_result["uri"] == inventory and search_result["query"] == marker
    match, = [match for match in search_result["matches"] if marker in match["preview"]]
    assert match["uri"] == item["uri"]
    for reference in (read_result, item, search_result, match):
        assert not {"resource_identity", "scope"} & reference.keys()

    # 只冷读产品实际生成的 canonical 与 assembly，不替产品补建执行状态。
    with RolloutCheckpointSaver(case.workspace / ".bkyd/sessions") as cold:
        items = cold._storage.storage.read_items(session, thread)
        attempts = [item for item in items if item.semantic_kind == "tool_result"
                    and item.projection_identity is not None
                    and item.projection_identity.projection_message_id is None]
        assert len(attempts) == len(results)
        for item, message, call_id, outcome in zip(
            attempts, results, expected_ids, ["success", "failure", "success", "failure", "success"], strict=True,
        ):
            assert isinstance(item.payload, dict)
            assert item.payload["tool_call_id"] == call_id
            assert item.payload["content"] == message["content"]
            assert item.payload["tool_outcome"] == outcome
        assemblies = read_retained_request_snapshots(cold._storage, session, thread)
        assert len(assemblies) == len(requests) == len(operations) + 1
        for assembly, request in zip(assemblies, requests, strict=True):
            assert (assembly.session_id, assembly.thread_id) == (session, thread)
            assert_ordinary_dispatch(cold, assembly, request)
