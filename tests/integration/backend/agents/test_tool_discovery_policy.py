"""真实产品入口核对初始禁用目录的身份、隐藏与执行拒绝。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets

from app.core.path_utils import get_session_path_resolver
from app.domain.itemized.hash.request_hash import context_request_hash
from app.domain.itemized.serialization import normalize_wire_request
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.mcp.authorization import (
    authorize,
)
from tests.support.mcp.authorization import (
    discovery_plan as discovery_plan,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 同一真实 MCP Server
)
from tests.support.mcp.oauth_server import (
    oauth_endpoint_factory as oauth_endpoint_factory,  # noqa: PLC0414 - 同一真实 OAuth Server
)
from tests.support.mcp.product_control import (
    product_case as product_case,  # noqa: PLC0414 - 同一 Gateway／Backend 装具
)
from tests.support.mcp.product_control import (
    product_workspace as product_workspace,  # noqa: PLC0414 - 本文件正式工作区
)
from tests.support.rollout.request_snapshots import read_retained_request_snapshots


async def observe_operation(client, operation_id, status):
    async with asyncio.timeout(15):
        while True:
            response = await client.get(f"/api/v1/mcp/connection-operations/{operation_id}", params={"wait_timeout_ms": 100})
            assert response.status_code == 200, response.text
            operation = response.json()["data"]
            if operation["status"] == status:
                return operation
            assert operation["status"] not in {"succeeded", "failed", "expired", "cancelled"}, operation


async def test_large_definition_is_read_through_file_tool_before_real_invocation(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan,
):
    schema = {
        "type": "object", "properties": {"proof": {"$ref": "#/$defs/proof"}},
        "required": ["proof"], "additionalProperties": False,
        "$defs": {"proof": {
            "type": "string", "enum": ["artifact-verified"],
            "description": "完整契约不得截断：" + "schema-value-" * 450 + "定义尾部必须保留。",
        }},
    }
    async with oauth_endpoint_factory() as secure, http_schema_endpoint_factory("large") as endpoint:
        endpoint.definitions.write_text(json.dumps({"probe": schema}))
        async with product_case(secure, endpoint) as (client, replay, case):
            session = await create_session(client, "大定义沿普通文件链路读取")
            response = await client.get(f"/api/v1/sessions/{session}/main-thread")
            assert response.status_code == 200, response.text
            thread = response.json()["data"]["thread_id"]
            first = discovery_plan(replay, session, thread, [
                ("search_tools", {"tool_ids": ["mcp__schema__probe"], "max_response_bytes": 4096}),
            ], key="large-definition-search")
            response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
                "message": {"content": "检索 probe 的完整定义；超过预算时保留可读引用。"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            assert response.status_code == 200, response.text
            await wait_for_job_done(client, response.json()["data"]["job_id"], max_attempts=100)
            search_request = json.loads((replay.artifacts / f"{first[-1]}.json").read_text())["request"]
            found_message, = [message for message in search_request["messages"] if message["role"] == "tool"]
            assert found_message["tool_call_id"] == "debug-e2e-call-0"
            assert len(found_message["content"].encode()) <= 4096
            definition, = json.loads(found_message["content"])["results"]
            assert definition["schema_state"] == "needs_read" and "input_schema" not in definition
            assert definition["byte_count"] > 4096 and definition["schema_pointer"] == "/input_schema"
            assert definition["schema_ref"] == definition["read_path"]
            assert str(case.mount.workspace_root) not in found_message["content"]
            assert not endpoint.receipts.exists() or not endpoint.receipts.read_text().strip()

            # 下轮模型使用真实 ToolResult 返回的引用；不预填 artifact 或 checkpoint。
            second = discovery_plan(replay, session, thread, [
                ("read_file", {"path": definition["read_path"]}),
                ("invoke_extension_tool", {"tool_name": "mcp__schema__probe", "arguments": {"proof": "artifact-verified"}}),
            ], key="large-definition-read-invoke")
            response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
                "message": {"content": "沿上轮引用用普通 read_file 读取完整定义，再调用 probe。"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            assert response.status_code == 200, response.text
            await wait_for_job_done(client, response.json()["data"]["job_id"], max_attempts=100)
            records = [json.loads((replay.artifacts / f"{identity}.json").read_text())["request"] for identity in [*first, *second]]
            results = [message for message in records[-1]["messages"] if message["role"] == "tool"]
            assert [(message["name"], message["tool_call_id"]) for message in results] == [
                ("search_tools", "debug-e2e-call-0"), ("read_file", "debug-e2e-call-0"),
                ("invoke_extension_tool", "debug-e2e-call-1"),
            ]
            # 普通文件文本带行号，长行可分段；拼回实际模型所见正文核对完整字节身份。
            read_content = results[1]["content"]
            assert "内容已截断" not in read_content
            document = "".join(line.split("\t", 1)[1] for line in read_content.splitlines() if "\t" in line)
            assert len(document.encode()) == definition["byte_count"]
            assert hashlib.sha256(document.encode()).hexdigest() == definition["content_sha256"]
            restored = json.loads(document)
            # LangChain 的公开工具契约包含 Server 的工具描述注解。
            assert restored["input_schema"] == {**schema, "description": "完整输入契约"}
            assert restored["provenance"] == definition["provenance"]
            assert restored["schema_hash"] == definition["schema_hash"]
            assert json.loads(results[-1]["content"][0]["text"]) == {"name": "probe", "arguments": {"proof": "artifact-verified"}}
            assert [json.loads(line) for line in endpoint.receipts.read_text().splitlines()] == [
                {"name": "probe", "arguments": {"proof": "artifact-verified"}},
            ]
            assert secure.exchanges == 0
            assert all(record["tools"] == records[0]["tools"] for record in records)
            resolver = get_session_path_resolver(case.mount.workspace_root / ".boxteam/sessions")
            with RolloutCheckpointSaver(resolver.sessions_root) as saver:
                assemblies = read_retained_request_snapshots(saver._storage, session, thread)
                assert len(assemblies) == len(records) == 5
                epochs: set[int] = set()
                for assembly, record in zip(assemblies, records, strict=True):
                    assert (assembly.session_id, assembly.thread_id) == (session, thread)
                    assert assembly.request_hash_preimage == normalize_wire_request(record)
                    assembly.validate_hashes()
                    assert assembly.seal_binding is not None
                    epochs.add(assembly.seal_binding.prefix.state.epoch.ordinal)
                assert len(epochs) == 1


async def test_initially_disabled_tool_is_known_but_never_reaches_server(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan,
):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling, tool_restrictions={
            "execution_disabled": ["mcp__schema__probe"], "model_hidden": ["connections.manage"],
        }) as (client, replay, case),
    ):
        session = await create_session(client, "初始禁用仍可辨认")
        response = await client.get(f"/api/v1/sessions/{session}/main-thread")
        assert response.status_code == 200, response.text
        thread = response.json()["data"]["thread_id"]
        operations = [
            ("search_tools", {"tool_ids": ["mcp__schema__probe", "connections.manage", "missing"]}),
            ("invoke_extension_tool", {"tool_name": "mcp__schema__probe", "arguments": {"proof": "must-not-run"}}),
        ]
        calls = discovery_plan(replay, session, thread, operations, key="initial-discovery-policy")
        response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "核查已知工具的禁用、隐藏与未知身份，并尝试一次受禁用策略保护的调用。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        assert response.status_code == 200, response.text
        await wait_for_job_done(client, response.json()["data"]["job_id"], max_attempts=100)
        records = [json.loads((replay.artifacts / f"{identity}.json").read_text())["request"] for identity in calls]
        results = [message for message in records[-1]["messages"] if message["role"] == "tool"]
        assert [message["tool_call_id"] for message in results] == ["debug-e2e-call-0", "debug-e2e-call-1"]
        found = json.loads(results[0]["content"])["results"]
        assert [item["error"]["code"] for item in found] == ["tool-disabled", "tool-model-hidden", "tool-not-found"]
        assert all("input_schema" not in item and "description" not in item for item in found)
        assert "策略禁用" in results[1]["content"]
        assert not sibling.receipts.exists() or not sibling.receipts.read_text().strip()
        resolver = get_session_path_resolver(case.mount.workspace_root / ".boxteam/sessions")
        with RolloutCheckpointSaver(resolver.sessions_root) as saver:
            assemblies = read_retained_request_snapshots(saver._storage, session, thread)
            assert len(assemblies) == len(records) == 3
            for assembly, record in zip(assemblies, records, strict=True):
                wire = normalize_wire_request(record)
                assert assembly.request_hash_preimage == wire
                assert assembly.request_hash == context_request_hash(
                    assembly.as_sealed_plan(), assembly.provider_version, projector_id=assembly.projector_id,
                    projector_version=assembly.projector_version, target_format=assembly.target_format, wire_request=wire,
                )


async def test_previously_verified_oauth_catalog_remains_discoverable_without_execution(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan,
):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling) as (client, replay, case),
    ):
        secure.definitions.write_text(json.dumps({"probe": {
            "type": "object", "properties": {"proof": {"type": "string"}}, "required": ["proof"],
        }}))
        # 授权、目录验证和断开均由产品 API 生成；不预填 canonical／checkpoint 状态。
        for action, identity in (("connect", "known-first-connect"), ("disconnect", "known-disconnect")):
            response = await client.post("/api/v1/mcp/connection-operations", json={
                "operation_id": identity, "server_id": "secure", "action": action,
            })
            assert response.status_code == 200, response.text
            if action == "connect":
                await authorize(client, secure, identity)
            await observe_operation(client, identity, "succeeded")
        assert secure.exchanges == 1
        # 真实授权方撤销两个凭据，SDK 必须重新走授权，不能用现 token 伪报 ready。
        secure.access_token, secure.refresh_token = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        response = await client.post("/api/v1/mcp/connection-operations", json={
            "operation_id": "known-reauthorize", "server_id": "secure", "action": "connect",
        })
        assert response.status_code == 200, response.text
        await observe_operation(client, "known-reauthorize", "waiting_user")
        session = await create_session(client, "已知授权目录的真实状态")
        response = await client.get(f"/api/v1/sessions/{session}/main-thread")
        assert response.status_code == 200, response.text
        thread = response.json()["data"]["thread_id"]
        calls = discovery_plan(replay, session, thread, [
            ("search_tools", {"tool_ids": ["mcp__secure__probe", "mcp__never__probe", "mcp__schema__probe"]}),
            ("invoke_extension_tool", {"tool_name": "mcp__secure__probe", "arguments": {"proof": "must-not-run"}}),
            ("invoke_extension_tool", {"tool_name": "mcp__schema__probe", "arguments": {"proof": "sibling-ready"}}),
        ], key="known-unready")
        response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "核查已知未授权目录、未知目标和就绪目标，并核对执行拒绝。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        assert response.status_code == 200, response.text
        await wait_for_job_done(client, response.json()["data"]["job_id"], max_attempts=100)
        records = [json.loads((replay.artifacts / f"{identity}.json").read_text())["request"] for identity in calls]
        results = [message for message in records[-1]["messages"] if message["role"] == "tool"]
        assert [message["tool_call_id"] for message in results] == [f"debug-e2e-call-{index}" for index in range(3)]
        known, unknown, ready = json.loads(results[0]["content"])["results"]
        assert known["schema_state"] == "inline_complete" and known["input_schema"]["required"] == ["proof"]
        assert known["readiness"] == "authorization_required" and known["execution_ready"] is False
        assert known["missing_connections"] == ["secure"]
        assert known["next_control"]["tool_name"] == "connections.manage"
        assert unknown["error"]["code"] == "tool-not-found" and "连接" in unknown["error"]["message"]
        assert ready["readiness"] == "ready" and ready["execution_ready"] is True
        assert "连接未就绪" in results[1]["content"] and "完成授权" in results[1]["content"]
        assert not secure.receipts.exists() or not secure.receipts.read_text().strip()
        assert len(sibling.receipts.read_text().splitlines()) == 1
        assert secure.exchanges == 1
        resolver = get_session_path_resolver(case.mount.workspace_root / ".boxteam/sessions")
        with RolloutCheckpointSaver(resolver.sessions_root) as saver:
            assemblies = read_retained_request_snapshots(saver._storage, session, thread)
            assert len(assemblies) == len(records) == 4
            for assembly, record in zip(assemblies, records, strict=True):
                wire = normalize_wire_request(record)
                assert assembly.request_hash_preimage == wire
                assert assembly.request_hash == context_request_hash(
                    assembly.as_sealed_plan(), assembly.provider_version, projector_id=assembly.projector_id,
                    projector_version=assembly.projector_version, target_format=assembly.target_format, wire_request=wire,
                )
        assert (await client.post("/api/v1/mcp/connection-operations/known-reauthorize/cancel")).status_code == 200


async def test_upstream_authorization_uses_published_remote_manager_without_reconnecting_server(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan,
):
    async with oauth_endpoint_factory() as secure, http_schema_endpoint_factory("upstream") as endpoint:
        endpoint.definitions.write_text(json.dumps({name: {
            "type": "object", "properties": {"application": {"type": "string"}},
            "required": ["application"], "additionalProperties": False,
        } for name in ("upstream_query", "upstream_manage")}))
        async with product_case(secure, endpoint) as (client, replay, case):
            session = await create_session(client, "上游应用授权归实际Server")
            response = await client.get(f"/api/v1/sessions/{session}/main-thread")
            assert response.status_code == 200, response.text
            thread = response.json()["data"]["thread_id"]
            operations = [
                ("search_tools", {"tool_ids": [
                    "connections.manage", "mcp__schema__upstream_query", "mcp__schema__upstream_manage",
                    "mcp__schema__invented_authorization",
                ]}),
                ("invoke_extension_tool", {"tool_name": "mcp__schema__upstream_query", "arguments": {"application": "code_host"}}),
                ("invoke_extension_tool", {"tool_name": "connections.manage", "arguments": {
                    "request": {"operation": "authorize_app", "server_id": "schema", "application": "code_host"},
                }}),
                ("invoke_extension_tool", {"tool_name": "mcp__schema__upstream_manage", "arguments": {"application": "code_host"}}),
                ("invoke_extension_tool", {"tool_name": "connections.manage", "arguments": {
                    "request": {"operation": "list", "server_id": "schema"},
                }}),
            ]
            calls = discovery_plan(replay, session, thread, operations, key="upstream-authorization-owner")
            response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
                "message": {"content": "检查Server真实应用管理能力；上游应用授权不能用本地重连代替，不支持的能力明确报错。"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            assert response.status_code == 200, response.text
            await wait_for_job_done(client, response.json()["data"]["job_id"], max_attempts=120)
            records = [json.loads((replay.artifacts / f"{identity}.json").read_text())["request"] for identity in calls]
            results = [message for message in records[-1]["messages"] if message["role"] == "tool"]
            assert [message["tool_call_id"] for message in results] == [f"debug-e2e-call-{index}" for index in range(5)]
            found = json.loads(results[0]["content"])["results"]
            assert "重连不能证明上游应用已授权" in found[0]["description"]
            assert [item["tool_id"] for item in found[1:3]] == ["mcp__schema__upstream_query", "mcp__schema__upstream_manage"]
            assert found[3]["error"]["code"] == "tool-not-found" and "input_schema" not in found[3]
            for index, expected in ((1, "authorization_required"), (3, "waiting_user")):
                content, = results[index]["content"]
                state = json.loads(content["text"])
                assert state["authorization_layer"] == "upstream_app" and state["status"] == expected
                assert state["application"] == "code_host"
            assert "参数校验失败" in results[2]["content"]
            local = json.loads(results[4]["content"])
            assert local["authorization_layer"] == "server"
            connection, = local["connections"]
            assert connection["status"] == "ready"
            assert [json.loads(line) for line in endpoint.receipts.read_text().splitlines()] == [
                {"name": name, "arguments": {"application": "code_host"}}
                for name in ("upstream_query", "upstream_manage")
            ]
            assert secure.exchanges == 0
            resolver = get_session_path_resolver(case.mount.workspace_root / ".boxteam/sessions")
            with RolloutCheckpointSaver(resolver.sessions_root) as saver:
                items = saver._storage.storage.read_items(session, thread)
                attempts = [item for item in items if item.semantic_kind == "tool_result"
                            and item.projection_identity is not None
                            and item.projection_identity.projection_message_id is None]
                assert len(attempts) == 5
                payloads = []
                for item in attempts:
                    assert isinstance(item.payload, dict)
                    payloads.append(item.payload)
                assert [payload["tool_outcome"] for payload in payloads] == ["success", "failure", "failure", "success", "success"]
                for payload, index in zip((payloads[1], payloads[3]), (1, 3), strict=True):
                    artifact = payload["artifact"]
                    assert isinstance(artifact, dict)
                    assert artifact["structured_content"] == json.loads(results[index]["content"][0]["text"])
                assemblies = read_retained_request_snapshots(saver._storage, session, thread)
                assert len(assemblies) == len(records) == 6
                for assembly, record in zip(assemblies, records, strict=True):
                    assert assembly.request_hash_preimage == normalize_wire_request(record)
                    assembly.validate_hashes()


async def test_invalid_extension_arguments_keep_diagnostics_out_of_canonical_results(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan,
):
    native_paths = ["/private/extensions/input.json", r"C:\private\extensions\input.json",
                    r"\\host\private\extensions\input.json"]
    async with oauth_endpoint_factory() as secure, http_schema_endpoint_factory("arguments") as endpoint:
        endpoint.definitions.write_text(json.dumps({"probe": {
            "type": "object", "properties": {"count": {"type": "integer"}},
            "required": ["count"], "additionalProperties": False,
        }}))
        async with product_case(secure, endpoint) as (client, replay, case):
            session = await create_session(client, "扩展工具校验失败只发布参数坐标和规则")
            response = await client.get(f"/api/v1/sessions/{session}/main-thread")
            assert response.status_code == 200, response.text
            thread = response.json()["data"]["thread_id"]
            operations = [("invoke_extension_tool", {
                "tool_name": "mcp__schema__probe", "arguments": {"count": value},
            }) for value in [*native_paths, 2]]
            calls = discovery_plan(replay, session, thread, operations, key="extension-argument-errors")
            response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
                "message": {"content": "核对工具参数类型，纠正参数后继续原工具调用。"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            assert response.status_code == 200, response.text
            job_id = response.json()["data"]["job_id"]
            await wait_for_job_done(client, job_id, max_attempts=120)
            response = await client.get(f"/api/v1/jobs/{job_id}")
            assert response.status_code == 200 and response.json()["data"]["status"] == "completed", response.text
            records = [json.loads((replay.artifacts / f"{identity}.json").read_text())["request"] for identity in calls]
            results = [message for message in records[-1]["messages"] if message["role"] == "tool"]
            assert [(message["name"], message["tool_call_id"]) for message in results] == [
                ("invoke_extension_tool", f"debug-e2e-call-{index}") for index in range(4)
            ]
            for message in results[:3]:
                assert all(value in message["content"] for value in (
                    "mcp__schema__probe", "参数校验失败", "stage=extension-tool-arguments", '"count"', '"type"',
                ))
                assert "private" not in message["content"] and "input.json" not in message["content"]
            assert json.loads(results[-1]["content"][0]["text"]) == {"name": "probe", "arguments": {"count": 2}}
            assert [json.loads(line) for line in endpoint.receipts.read_text().splitlines()] == [
                {"name": "probe", "arguments": {"count": 2}},
            ]
            assert secure.exchanges == 0
            resolver = get_session_path_resolver(case.mount.workspace_root / ".boxteam/sessions")
            with RolloutCheckpointSaver(resolver.sessions_root) as saver:
                items = saver._storage.storage.read_items(session, thread)
                attempts = [item for item in items if item.semantic_kind == "tool_result"
                            and item.projection_identity is not None
                            and item.projection_identity.projection_message_id is None]
                assert len(attempts) == 4
                for item, message, outcome in zip(attempts, results, ["failure"] * 3 + ["success"], strict=True):
                    assert isinstance(item.payload, dict)
                    assert item.payload["tool_outcome"] == outcome
                    if outcome == "failure":
                        assert "private" not in json.dumps(item.payload)
                        assert item.payload["content"] == message["content"]
                assemblies = read_retained_request_snapshots(saver._storage, session, thread)
                assert len(assemblies) == len(records) == 5
                for assembly, record in zip(assemblies, records, strict=True):
                    assert (assembly.session_id, assembly.thread_id) == (session, thread)
                    assert assembly.request_hash_preimage == normalize_wire_request(record)
                    assembly.validate_hashes()
            diagnostics = "\n".join(path.read_text() for path in (case.mount.workspace_root / ".boxteam/logs").rglob("*.log"))
            assert "extension-tool-arguments" in diagnostics and "input.json" in diagnostics
