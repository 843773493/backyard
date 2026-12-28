"""A04 结构化资源 URI 的正式 Gateway/Workspace 星型链路验收。"""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict

import commentjson
import pytest

from app.core.path_utils import get_session_path_resolver, workspace_context
from app.core.resource_uri import thread_resource_uri
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.protocol.federation import (
    FEDERATION_AUTHORIZATION_REVOKED,
    FEDERATION_SESSION_MAIN_UNAVAILABLE,
    FEDERATION_TARGET_AMBIGUOUS,
    FEDERATION_TARGET_NOT_RESOLVABLE,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    gateway_session_inventory_identity,
    gateway_session_inventory_uri,
    session_resource_identity,
    session_resource_uri,
    workspace_session_inventory_identity,
    workspace_session_inventory_uri,
)
from tests.support.api_helpers import (
    create_session,
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.communication.cases import (
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_triad as communication_triad,  # noqa: PLC0414 - 正式 fixture 按当前测试路径隔离
)

AMBIGUOUS_SESSION = "ses_019c390d6a707c858709afddc785bf93"


def cold_materialization_counts(thread_node):
    """只读核验所有物化 owner，不能只用 executions=0 代替 cold 合同。"""
    database = thread_node / "rollout/index.sqlite"
    tables = ("executions", "model_calls", "context_assemblies", "source_overlays",
              "context_contributions", "context_source_control_states")
    if not database.exists():
        return {table: 0 for table in tables}
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert set(tables) <= existing, f"cold owner 数据库缺少表: {sorted(set(tables) - existing)}"
        return {table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables}


@pytest.mark.asyncio
async def test_a04_remote_session_inventory_search_and_durable_read(communication_triad) -> None:
    case = communication_triad
    nodes, artifacts = case.nodes, case.artifacts
    source, target = nodes["b"], nodes["c"]
    target_session = await create_session(target.client, "a04-uri-target")
    source_session = await create_session(source.client, "a04-uri-source")
    session_uri = session_resource_uri(
        target.workspace_id, target_session, gateway_authority=target.gateway_id,
    )
    assert workspace_session_inventory_uri(
        target.workspace_id, gateway_authority=target.gateway_id,
    ) == (
        f"backyard://{target.gateway_id}/workspace/{target.workspace_id}/resources/session"
    )
    refs = (
        (session_resource_identity(target.workspace_id, target_session), session_uri, "workspace", "information"),
        (workspace_session_inventory_identity(target.workspace_id), workspace_session_inventory_uri(
            target.workspace_id, gateway_authority=target.gateway_id,
        ), "workspace", "inventory"),
        (gateway_session_inventory_identity(target.gateway_id), gateway_session_inventory_uri(
            target.gateway_id, gateway_authority=target.gateway_id,
        ), "gateway", "inventory"),
    )
    evidence = []
    for identity, uri, scope, view in refs:
        request = {"resource_identity":str(identity), "uri":uri, "scope":scope, "view":view}
        response = await source.client.post("/api/v1/context/read", json=request)
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        result = response.json()["data"]
        assert (result["resource_identity"], result["uri"], result["scope"], result["view"]) == (
            str(identity), uri, scope, view,
        )
        assert result["items"] and result["returned_chars"] <= 16384
        evidence.append({"read":request, "result":result})
        if view == "information":
            request_id = "req_a04_stale_revision"
            stale = await source.client.post("/api/v1/context/read", json={**request, "revision": "stale-test-revision"},
                                             headers={"X-Request-ID": request_id})
            assert stale.status_code == 409, stale.text
            assert stale.headers["X-Request-ID"] == stale.json()["request_id"] == request_id
            refusal = stale.json()["detail"]
            assert refusal["code"] == "federation-target-owner-rejected"
            detail = refusal["detail"]
            assert detail["workspace_status"] == 409 and detail["owner"] == "context_revision" and detail["code"] == "snapshot_changed"
            assert detail["expected_revision"] == "stale-test-revision" and detail["actual_revision"] == result["revision"]
            assert detail["message"]
            evidence.append(stale.json())
        if scope == "gateway":
            # Gateway 集合搜索使用分支搜索合同，Workspace 精确查询继续使用原资源接口。
            resource_target = {"gateway_id": target.gateway_id, **{key: request[key] for key in ("resource_identity", "uri", "scope")}}
            for source_name in ("session_catalog", "session_information"):
                found = await source.client.post("/api/gateway/federation/relay", json={
                    "operation": "read", "resource_target": resource_target,
                    "body": {"source_gateway_id": source.gateway_id, "resource_target": resource_target,
                             "resource_search": {"scope": {"mode": "origin", "origin": {
                                 "gateway_id": target.gateway_id, "workspace_id": target.workspace_id,
                             }}, "queries": [{"category": "context", "operation": "content", "match_mode": "literal",
                                               "query": "a04-uri-target", "context": {"sources": [source_name]}}]}},
                })
                assert found.status_code == 200, found.text
                assert found.headers["X-Request-ID"] == found.json()["request_id"]
                events = found.json()["data"]["events"]
                page, = (event["page"] for event in events if event["type"] == "page")
                matches = page["context"]["matches"]
                assert matches and all(match["uri"] == session_uri for match in matches)
                assert events[-1]["summary"]["state"] == "complete"
                evidence.append({"gateway_search": source_name, "result": events})
            continue
        search = {key:request[key] for key in ("resource_identity","uri","scope")}
        for source_name in ("session_catalog", "session_information"):
            search.update({"query":"a04-uri-target", "sources":[source_name]})
            found = await source.client.post("/api/v1/context/search", json=search)
            assert found.status_code == 200, found.text
            assert found.headers["X-Request-ID"] == found.json()["request_id"]
            matches = found.json()["data"]
            assert matches["uri"] == uri and matches["matches"]
            assert all(match["uri"] == session_uri for match in matches["matches"])
            assert not matches["partial_errors"]
            evidence.append({"search":dict(search), "result":matches})

    missing_session = "ses_019c390d6a707c858709afddc785bf93"
    missing_workspace = "33333333-3333-4333-8333-333333333333"
    rejected = (
        (refs[0][0], session_uri, "inventory", "unsupported_view"),
        (session_resource_identity(target.workspace_id, missing_session), session_resource_uri(
            target.workspace_id, missing_session, gateway_authority=target.gateway_id,
        ), "information", "target_not_resolvable"),
        (workspace_session_inventory_identity(missing_workspace), workspace_session_inventory_uri(
            missing_workspace, gateway_authority=target.gateway_id,
        ), "inventory", "target_not_resolvable"),
        (session_resource_identity(target.workspace_id, target_session), session_resource_uri(
            target.workspace_id, target_session, gateway_authority="gateway_unknown",
        ), "information", "federation-unknown-peer"),
    )
    for identity, uri, view, code in rejected:
        query = {"resource_identity":str(identity), "uri":uri, "scope":"workspace", "view":view}
        response = await source.client.post("/api/v1/context/read", json=query)
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        if code == "unsupported_view":
            assert detail["code"] == "federation-target-owner-rejected"
            assert detail["detail"]["owner"] == "resource_uri_resolver"
            assert detail["detail"]["code"] == code and detail["detail"]["workspace_status"] == 400
        else:
            assert detail["code"] == code
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        evidence.append({"rejected":query, "code":code})

    calls = await case.plan(source, source_session, [
        _tool("invoke_extension_tool", {"tool_name": "read_context", "arguments": {
            "resource_identity": str(refs[0][0]), "uri": session_uri, "scope": "workspace", "view": "information",
        }}, "call_a04_remote_read"), {"content": "a04-uri-completed"},
    ])
    response = await source.client.post(f"/api/v1/sessions/{source_session}/messages", json=with_message_run_operation_id({
        "message":{"content":"a04-uri-source"}, "run":{"mode":"single_agent","agent_id":"default"},
    }))
    assert response.status_code == 200, response.text
    opened = await wait_for_opened_message(source.client, response.json()["data"])
    await _completed(source.client, opened["job_id"])
    tool_message, = [message for message in case.request(calls[-1])["messages"] if message["role"] == "tool"]
    tool_result = json.loads(tool_message["content"])
    assert tool_result["uri"] == session_uri and tool_result["items"]
    source_node = await source.session_node(source_session)
    with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME)) as store:
        observations = [item for item in store.list_remote_observations() if item.side == "source"]
        assert len(observations) == 1
        stored = observations[0].request
        frozen = stored["envelope"]
        target_main = await target.client.get(f"/api/v1/sessions/{target_session}/main-thread")
        assert target_main.status_code == 200, target_main.text
        assert frozen["target"] == {
            "gateway_id": target.gateway_id,
            "workspace_id": target.workspace_id,
            "session_id": target_session,
            "thread_id": target_main.json()["data"]["thread_id"],
        }
        assert frozen["operation"] == "read"
        assert stored["input"]["target_session_id"] == session_uri
        assert stored["input"]["target_workspace_id"] == target.workspace_id
        read = frozen["query"]["read"]
        assert {key: read[key] for key in ("resource_identity", "uri", "scope", "view")} == {
            "resource_identity": str(refs[0][0]), "uri": session_uri,
            "scope": "workspace", "view": "information",
        }
        assert read["cursor"] is None
        evidence.append({"durable_read": stored})
    resolver = get_session_path_resolver(target.workspace / ".bkyd/sessions")
    target_thread_node = resolver.resolve_thread_node(target_session, resolver.main_thread_id(target_session))
    assert all(count == 0 for count in cold_materialization_counts(target_thread_node).values())
    serialized = json.dumps([evidence, tool_result], ensure_ascii=False)
    assert str(source.workspace) not in serialized and str(target.workspace) not in serialized
    assert "backend_url" not in serialized and "private_key" not in serialized
    (artifacts / "a04-resource-uri-core.json").write_text(serialized + "\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_triad", [{
    "shared_session_ids": (AMBIGUOUS_SESSION,),
}], indirect=True)
async def test_federated_discovery_fences_the_target_workspace(communication_triad) -> None:
    hub, source, target = (communication_triad.nodes[name] for name in ("a", "b", "c"))
    source_session = await create_session(source.client, "定点发现来源")
    source_main = await source.client.get(f"/api/v1/sessions/{source_session}/main-thread")
    source_main.raise_for_status()
    target_main = await target.client.get(f"/api/v1/sessions/{AMBIGUOUS_SESSION}/main-thread")
    target_main.raise_for_status()
    expected_main = target_main.json()["data"]["thread_id"]
    origin = {"gateway_id": source.gateway_id, "workspace_id": source.workspace_id,
              "session_id": source_session, "thread_id": source_main.json()["data"]["thread_id"]}

    async def discover(stage: str, **selection):
        request_id = f"req_discovery_{stage}"
        response = await source.client.post(
            "/api/gateway/federation/discovery",
            json={"source": origin, "session_id": AMBIGUOUS_SESSION, **selection},
            headers={"X-Request-ID": request_id},
        )
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
        return response

    ambiguous = await discover("ambiguous")
    assert ambiguous.status_code == 409, ambiguous.text
    assert ambiguous.json()["detail"]["code"] == FEDERATION_TARGET_AMBIGUOUS

    missing = await discover("missing", gateway_id=target.gateway_id,
                             workspace_id=target.workspace_id, session_id=source_session)
    assert missing.status_code == 409, missing.text
    assert missing.json()["detail"]["code"] == FEDERATION_TARGET_NOT_RESOLVABLE

    # 将另一个真实 Backend 注册为目标 Gateway 的同机工作区，再注入不可达故障。
    sibling = await target.client.post("/api/gateway/workspaces/local", json={
        "root_path": str(hub.workspace), "name": "定点发现故障邻居",
        "backend_url": f"http://127.0.0.1:{hub.backend.port}",
    })
    assert sibling.status_code == 200, sibling.text
    assert any(item["workspace_id"] == hub.workspace_id for item in sibling.json()["data"]["items"])
    await asyncio.to_thread(hub.restart_backend, "kill")

    qualified = await discover("qualified", gateway_id=target.gateway_id, workspace_id=target.workspace_id)
    assert qualified.status_code == 200, qualified.text
    assert qualified.json()["data"]["main_thread_id"] == expected_main
    assert qualified.json()["data"]["target"]["workspace_id"] == target.workspace_id

    unavailable = await discover("candidate_failed", gateway_id=target.gateway_id)
    assert unavailable.status_code == 409, unavailable.text
    assert unavailable.json()["detail"]["code"] == FEDERATION_SESSION_MAIN_UNAVAILABLE

    config_file = hub.gateway_root.parent.parent / "config/gateway.jsonc"
    config = commentjson.loads(config_file.read_text(encoding="utf-8"))
    federation = config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("permissions", {}).setdefault("federation", {})
    federation["rules"] = [{"capability": "transit", "effect": "deny", "origin_gateway_id": source.gateway_id}]
    config_file.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    async with asyncio.timeout(20):
        while True:
            revoked = await discover("revoked", gateway_id=target.gateway_id, workspace_id=target.workspace_id)
            if revoked.status_code == 409:
                break
            assert revoked.status_code == 200, revoked.text
            await asyncio.sleep(0.1)
    assert revoked.json()["detail"]["code"] == FEDERATION_AUTHORIZATION_REVOKED


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_triad", [{
    "shared_session_ids": (AMBIGUOUS_SESSION,),
}], indirect=True)
async def test_a06_bare_and_uri_send_wait_read_share_frozen_target_across_activation_reconnect(communication_triad):
    case = communication_triad
    nodes, artifacts = case.nodes, case.artifacts
    source, target, hub = nodes["b"], nodes["c"], nodes["a"]
    # 全部业务请求固定原生 Gateway／workspace owner，不能依赖 active target。
    inventories = {}
    for name, node in nodes.items():
        response = await node.client.get("/api/gateway/workspaces")
        assert response.status_code == 200, response.text
        inventories[name] = response.json()["data"]
        own, = (item for item in inventories[name]["items"]
                if (item["gateway_id"], item["workspace_id"]) == (node.gateway_id, node.workspace_id))
        assert own["connection_kind"] == "local"
        node.client.headers.update({
            "X-Backyard-Target-Gateway-Id": own["gateway_id"],
            "X-Backyard-Workspace-Id": own["workspace_id"],
        })
    source_session = await create_session(source.client, "a06-uri-source")
    target_session = await create_session(target.client, "a06-uri-target")
    cold_session = await create_session(target.client, "a06-uri-cold")
    source_main = (await source.client.get(f"/api/v1/sessions/{source_session}/main-thread")).json()["data"]["thread_id"]
    target_main = (await target.client.get(f"/api/v1/sessions/{target_session}/main-thread")).json()["data"]["thread_id"]
    address = {"gateway_id": target.gateway_id, "workspace_id": target.workspace_id,
               "session_id": target_session, "thread_id": target_main}
    source_address = {"gateway_id": source.gateway_id, "workspace_id": source.workspace_id,
                      "session_id": source_session, "thread_id": source_main}
    uri = session_resource_uri(target.workspace_id, target_session, gateway_authority=target.gateway_id)
    thread_uri = thread_resource_uri(target.workspace_id, target_session, target_main, gateway_authority=target.gateway_id)
    cold_uri = session_resource_uri(target.workspace_id, cold_session, gateway_authority=target.gateway_id)
    cold_main = (await target.client.get(f"/api/v1/sessions/{cold_session}/main-thread")).json()["data"]["thread_id"]
    with workspace_context(target.workspace_id, target.workspace):
        resolver = get_session_path_resolver(target.workspace / ".bkyd/sessions")
        cold_thread_node = resolver.resolve_thread_node(cold_session, cold_main)
        target_thread_node = resolver.resolve_thread_node(target_session, target_main)
        assert cold_thread_node == resolver.resolve_session_node(cold_session) / "threads" / cold_main
    assert cold_thread_node.is_dir()
    before = cold_materialization_counts(cold_thread_node)
    assert not any(before.values())
    read_request = {"resource_identity": str(session_resource_identity(target.workspace_id, cold_session)),
                    "uri": cold_uri, "scope": "workspace", "view": "information"}
    target_headers = {"X-Backyard-Target-Gateway-Id": target.gateway_id,
                      "X-Backyard-Workspace-Id": target.workspace_id}
    read = await source.client.post("/api/v1/context/read", json=read_request, headers=target_headers)
    assert read.status_code == 200, read.text
    assert read.headers["X-Request-ID"] == read.json()["request_id"]
    assert read.json()["data"]["uri"] == cold_uri and read.json()["data"]["items"]
    assert cold_materialization_counts(cold_thread_node) == before
    rejected = await source.client.post("/api/v1/context/read", json={**read_request, "scope": "gateway"}, headers=target_headers)
    assert rejected.status_code == 400 and rejected.json()["detail"]["code"] == "scope_mismatch", rejected.text
    ambiguity = await source.client.post("/api/gateway/federation/discovery", json={
        "source": source_address, "session_id": AMBIGUOUS_SESSION,
    })
    assert ambiguity.status_code == 409 and ambiguity.json()["detail"]["code"] == "target_ambiguous", ambiguity.text
    unreachable = await source.client.post("/api/gateway/federation/discovery", json={
        "source": source_address, "session_id": "ses_019c390d6a707c858709afddc785bf94", "gateway_id": "gateway_unknown",
    })
    assert unreachable.status_code == 409, unreachable.text
    assert unreachable.json()["detail"]["code"] in {"federation-unknown-peer", "target_not_resolvable"}
    control = case.replay.control
    await case.plan(target, target_session, [{"content": "a06-target-completed"}, {"content": "a06-target-completed"}])
    first_call, = await case.plan(source, source_session, [
        _tool("send_message_to_thread", {"target_thread_uri": thread_uri,
              "content": "a06-message-0", "kind": "result"}, "call_a06_send_0"),
    ])
    send_call = first_call + ":tool-call:call_a06_send_0"
    control.arm(send_call, "test.tool_result.accepted")
    response = await source.client.post(f"/api/v1/sessions/{source_session}/messages", json=with_message_run_operation_id({
        "message": {"content": "a06-joint-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    try:
        await asyncio.to_thread(control.acknowledged, send_call, "test.tool_result.accepted", 40)
        accepted_event, = [event for event in control.events if event["operation_id"] == send_call
                           and event["phase"] == "test.tool_result.accepted"]
        # 与原模型屏障一致：durable accepted后只允许45秒完成activate/reconnect并释放。
        async with asyncio.timeout_at(accepted_event["at"] + 45):
            receipt = json.loads(case.tool_result(source_session, send_call)["content"])
            remote_b, = (item for item in inventories["a"]["items"]
                         if (item["gateway_id"], item["workspace_id"]) == (source.gateway_id, source.workspace_id))
            remote_c, = (item for item in inventories["a"]["items"]
                         if (item["gateway_id"], item["workspace_id"]) == (target.gateway_id, target.workspace_id))
            assert remote_b["connection_kind"] == remote_c["connection_kind"] == "remote_gateway"
            activation = await hub.client.post(
                f"/api/gateway/workspaces/{remote_b['workspace_id']}/activate",
                headers={"X-Backyard-Target-Gateway-Id": source.gateway_id,
                         "X-Backyard-Workspace-Id": source.workspace_id},
            )
            assert activation.status_code == 200, activation.text
            assert activation.json()["data"]["active_workspace"] == {
                "gateway_id": source.gateway_id, "workspace_id": source.workspace_id,
            }
            reconnection = await hub.client.post(
                f"/api/gateway/workspaces/{remote_c['workspace_id']}/reconnect",
                headers={"X-Backyard-Target-Gateway-Id": target.gateway_id,
                         "X-Backyard-Workspace-Id": target.workspace_id},
            )
            assert reconnection.status_code == 200, reconnection.text
            middle = await case.plan(source, source_session, [
                _tool("wait_for_thread", {"target_thread_uri": thread_uri,
                      "communication_id": receipt["communication_id"], "timeout_seconds": 30}, "call_a06_wait_0"),
                _tool("send_message_to_thread", {"target_thread_uri": thread_uri,
                      "content": "a06-message-1", "kind": "result"}, "call_a06_send_1"),
            ])
            second_send = middle[-1] + ":tool-call:call_a06_send_1"
            control.arm(second_send, "test.tool_result.accepted")
    finally:
        control.release(send_call, "test.tool_result.accepted")
    async with asyncio.timeout(60):
        try:
            await asyncio.to_thread(control.acknowledged, second_send, "test.tool_result.accepted", 30)
            second_receipt = json.loads(case.tool_result(source_session, second_send)["content"])
            following = await case.plan(source, source_session, [
                _tool("wait_for_thread", {"target_thread_uri": thread_uri,
                      "communication_id": second_receipt["communication_id"], "timeout_seconds": 30}, "call_a06_wait_1"),
                _tool("invoke_extension_tool", {"tool_name": "read_context", "arguments": {
                    "resource_identity": str(session_resource_identity(target.workspace_id, target_session)),
                    "uri": uri, "scope": "workspace", "view": "messages"}}, "call_a06_read"),
                {"content": "a06-source-completed"},
            ])
        finally:
            control.release(second_send, "test.tool_result.accepted")
        opened = await wait_for_opened_message(source.client, response.json()["data"])
        await _completed(source.client, opened["job_id"])
    tools = [message for message in case.request(following[-1])["messages"] if message["role"] == "tool"]
    assert len(tools) == 5
    keys = ("call_a06_send_0", "call_a06_wait_0", "call_a06_send_1", "call_a06_wait_1", "call_a06_read")
    result_calls = (first_call, middle[0], middle[1], following[0], following[1])
    assert [message["tool_call_id"] for message in tools] == list(keys)
    for call, key, message in zip(result_calls, keys, tools, strict=True):
        accepted_result = case.tool_result(source_session, call + ":tool-call:" + key)
        assert json.loads(accepted_result["content"]) == json.loads(message["content"])
    results = {key: json.loads(message["content"]) for key, message in zip(keys, tools, strict=True)}
    for index in range(2):
        assert results[f"call_a06_send_{index}"]["target"] == address
        assert results[f"call_a06_wait_{index}"]["target"] == address
        assert results[f"call_a06_wait_{index}"]["status"] == "completed"
    assert results["call_a06_read"]["uri"] == uri and results["call_a06_read"]["items"]
    source_node, target_node = await source.session_node(source_session), await target.session_node(target_session)
    with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME)) as outbox_owner, closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as inbox_owner:
        observations = [value for value in outbox_owner.list_remote_observations() if value.side == "source"]
        assert len(observations) == 3
        assert all(value.request["envelope"]["target"] == address for value in observations)
        inboxes = [inbox_owner.get_communication_inbox(results[f"call_a06_send_{index}"]["communication_id"]) for index in range(2)]
        for inbox in inboxes:
            assert (inbox.target_gateway_id, inbox.target_workspace_id, inbox.session_id, inbox.target_thread_id) == (
                target.gateway_id, target.workspace_id, target_session, target_main)
            assert inbox.state == "target_accepted"
            assert inbox.job_id is inbox.execution_id is inbox.turn_id is None
        database = target_thread_node / "rollout/index.sqlite"
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            deliveries = connection.execute(
                "SELECT q.composer_operation_id,q.composer_result,q.phase,e.outcome "
                "FROM execution_queue q JOIN executions e USING(execution_id) ORDER BY q.composer_received_commit_id"
            ).fetchall()
            assert deliveries == [(inbox.admission_id, "opened", "terminal", "completed") for inbox in inboxes]
        evidence = {"address": address, "tools": results, "inboxes": [asdict(value) for value in inboxes],
                    "frozen_observations": [value.request for value in observations], "cold_before": before,
                    "cold_after": cold_materialization_counts(cold_thread_node),
                    "ambiguity": ambiguity.json(), "unreachable": unreachable.json()}
    assert evidence["cold_after"] == before
    serialized = json.dumps(evidence, ensure_ascii=False, indent=2)
    assert str(source.workspace) not in serialized and str(target.workspace) not in serialized
    assert "backend_url" not in serialized and "private_key" not in serialized
    (artifacts / "a06-uri-send-wait-read-joint.json").write_text(serialized + "\n")
