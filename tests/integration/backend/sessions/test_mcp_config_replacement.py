"""真实工作区 watcher、模型封存、HTTP MCP 及兄弟工作区隔离。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest

from app import main
from app.core.path_utils import get_boxteam_home, workspace_context
from app.core.text_diff import apply_source_unified_diff
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.domain.itemized.serialization import normalize_wire_request
from app.schemas.internal_v2.common import JobStatus
from app.services.infrastructure.mcp.extension_catalog import MCP_GUIDANCE_SOURCE_ID
from app.testing.model_stream import build_cassette, chat_completion_frames
from configs.runtime import read_jsonc_object
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 复用真实 HTTP/MCP 协议 Server
)
from tests.support.mcp.http_endpoint import (
    mcp_gateway_url as mcp_gateway_url,  # noqa: PLC0414 - 复用正式 Gateway HTTP 转发路由
)
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS
from tests.support.resource_owners.lease_storage import read_lease_snapshot
from tests.support.resource_owners.workspace_lifespan import (
    MountedCase,
    assert_closed,
)
from tests.support.resource_owners.workspace_lifespan import (
    mounted_case as mounted_case,  # noqa: PLC0414 - 沿用当前正式测试路径的真实双挂载装具
)
from tests.support.rollout.execution import (
    RunnerCase,
    _session,
    _start_job,
)


async def wait_status(service, predicate):
    async def observe():
        while True:
            status = service.get_reload_status()
            if predicate(status):
                return status
            await asyncio.sleep(0.05)
    return await asyncio.wait_for(observe(), 15)


def plan_tool_loop(replay, container, session_id, thread_id, marker, *, invoke=True):
    selected = container.session_service.path_resolver.thread_selection(session_id, thread_id)
    provider = container.config_service.get_agent_runtime_config(selected.agent_id, selected.model_plan_id)["models"][0]
    interactions = []
    deltas = (
        {"tool_calls": [{"index": 0, "id": f"call-{marker}", "type": "function", "function": {
            "name": "invoke_extension_tool", "arguments": json.dumps({"tool_name": "mcp__schema__probe", "arguments": {"marker": marker}}),
        }}]},
        {"content": f"完成 {marker}"},
    )
    for index, delta in enumerate(deltas if invoke else deltas[1:]):
        cassette = build_cassette(
            asset_id=f"replacement-{marker}-{index}", model=provider["model"],
            url=provider["endpoint"].rstrip("/") + "/chat/completions",
            frames=chat_completion_frames(response_id=f"replacement-{marker}-{index}", model=provider["model"],
                deltas=({"role": "assistant", **delta},), finish_reason="tool_calls" if "tool_calls" in delta else "stop"),
        )
        rows = cassette.raw["interactions"]
        assert isinstance(rows, list)
        interactions.append(rows[0])
    return replay.control.plan_model_calls(session_id, thread_id, interactions)


def mcp_servers(payload):
    mcp = payload["settings"]["workspace"]["mcp"]
    assert isinstance(mcp, dict)
    servers = mcp["servers"]
    assert isinstance(servers, dict)
    return servers


def _wire_guidance(messages):
    return [
        block for message in messages
        if isinstance(content := message.get("content"), str) and content.startswith("<context_sources")
        for block in parse_source_blocks(content) if block.source_identity == MCP_GUIDANCE_SOURCE_ID
    ]


@pytest.fixture
def replacement_case(mounted_case: MountedCase, mcp_gateway_url: str, monkeypatch: pytest.MonkeyPatch) -> MountedCase:
    monkeypatch.setenv("BOXTEAM_GATEWAY_URL", mcp_gateway_url)
    monkeypatch.delenv("BOXTEAM_GATEWAY_ROOT", raising=False)
    monkeypatch.setenv("BOXTEAM_E2E_MODEL_KEY", "e2e-local-model-key")
    payload = read_jsonc_object(Path.cwd() / "configs/tests/workspace/default.jsonc")
    workspace = payload["settings"]["workspace"]
    workspace["mcp"] = {"servers": {}}
    workspace["llm"]["model_plans"]["default"]["fallbacks"] = []
    payload["profiles"]["provider.primary"]["settings"]["model_options"].update(
        endpoint="https://mcp-guidance-replay.invalid/v1", api_key="${BOXTEAM_E2E_MODEL_KEY}",
    )
    for root in mounted_case.roots.values():
        (root / ".boxteam/workspace.jsonc").write_text(json.dumps(payload), encoding="utf-8")
    return mounted_case


@pytest.fixture
def start_workspace_message():
    async def start(container, session_id, content):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://workspace.test",
            headers=LOCAL_TOKEN_HEADERS,
        ) as client:
            response = await client.post(
                f"/api/v1/workspaces/{container.workspace_id}/sessions/{session_id}/messages",
                json=with_message_run_operation_id({"message": {"content": content}, "run": {"mode": "single_agent", "agent_id": "default"}}),
            )
            assert response.status_code == 200, response.text
            return container.job_service._jobs[response.json()["data"]["job_id"]]
    return start


@pytest.fixture
def source_config_writer():
    async def save(container, payload, key, expected_status=200):
        path = f"/api/v1/workspaces/{container.workspace_id}/config/sources/workspace_root_mutable_override"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workspace.test",
            headers={**LOCAL_TOKEN_HEADERS, "X-BoxTeam-Gateway-Id": "gateway_" + "9" * 32, "X-Request-ID": key}) as client:
            current = await client.get(path)
            assert current.status_code == 200, current.text
            document = current.json()["data"]
            response = await client.put(path, json={
                "gateway_id": document["gateway_id"], "workspace_id": document["workspace_id"],
                "source_key": document["source_key"], "jsonc": json.dumps(payload),
                "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
                "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
                "expected_active_digest": document["active_digest"], "idempotency_key": key,
            })
            assert response.status_code == expected_status, response.text
            assert response.headers["X-Request-ID"] == response.json()["request_id"] == key
            return response
    return save


async def test_watcher_replacement_preserves_sealed_network_target_and_publishes_new_calls(
    replacement_case: MountedCase, inprocess_model_replay, http_schema_endpoint_factory, monkeypatch,
    start_workspace_message, bundled_workspace_team,
):
    replay, controller = inprocess_model_replay
    bundled_workspace_team(get_boxteam_home())
    ready, release = asyncio.Event(), asyncio.Event()
    blocked_call = None

    async def observe_phase(call_id, phase):
        if phase == "model.response_ready" and call_id == blocked_call:
            ready.set()
            await release.wait()

    monkeypatch.setattr("app.testing.model_stream.transport.observe_phase", observe_phase)
    async with http_schema_endpoint_factory("old") as old, http_schema_endpoint_factory("new") as new:
        for root in replacement_case.roots.values():
            path = root / ".boxteam/workspace.jsonc"
            payload = read_jsonc_object(path)
            mcp_servers(payload)["schema"] = {"enabled": True, "transport": "streamable_http", "url": old.url}
            path.write_text(json.dumps(payload), encoding="utf-8")
        async with main.lifespan(main.app) as _main_lifespan_state:
            await _main_lifespan_state["after_http_startup"]()
            first, sibling = replacement_case.containers
            service, owner = first.config_service, first.mcp_catalog_owner
            previous, sibling_binding = owner.binding_snapshot(), sibling.mcp_catalog_owner.binding_snapshot()
            original_target = previous.resolve("mcp__schema__probe")
            sibling_target = sibling_binding.resolve("mcp__schema__probe")
            assert original_target.schema_hash == sibling_target.schema_hash
            assert original_target.connection_ref != sibling_target.connection_ref
            path = first.workspace_root / ".boxteam/workspace.jsonc"
            with workspace_context(first.workspace_id, first.workspace_root, session_catalog=first.session_catalog):
                runner = RunnerCase(first, first.workspace_root)
                session_id, thread_id = await _session(runner)
                assert first.team_service is not None and first.team_plugin is not None
                board = await first.team_service.create_team(
                    requester_session_id=session_id, requester_thread_id=thread_id, name="并行更新的团队",
                )
                await first.team_plugin.fanout.reconcile(session_id)
                calls = plan_tool_loop(replay, first, session_id, thread_id, "sealed-old")
                blocked_call = calls[0]
                job = await start_workspace_message(first, session_id, "使用替换前封存的连接。")
                try:
                    await asyncio.wait_for(ready.wait(), 30)
                    payload = read_jsonc_object(path)
                    mcp_servers(payload)["schema"]["url"] = new.url
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    assigned = await first.team_service.assign_task(
                        requester_session_id=session_id, requester_thread_id=thread_id, team_id=board.team_id,
                        assignee_thread_id=thread_id, title="同时发布团队任务", description="与 MCP 连接替换共用封存边界",
                        phase="review", cycle=1, depends_on_task_ids=[], start_assignee=False,
                    )
                    await first.team_plugin.fanout.reconcile(session_id)
                    status = await wait_status(service, lambda status: status.healthy and owner.binding_snapshot() != previous)
                    current = owner.binding_snapshot()
                    assert current.catalog_revision == previous.catalog_revision and current.generation == previous.generation
                    assert current.resolve("mcp__schema__probe").connection_ref != previous.resolve("mcp__schema__probe").connection_ref
                    assert status.state == "active" and status.applied_paths == ("/mcp/servers/schema/url",)
                    assert not status.deferred_paths and not status.restart_required
                    assert sibling.mcp_catalog_owner.binding_snapshot() == sibling_binding
                    assert sibling.config_service.get_snapshot().to_dict()["mcp"]["servers"]["schema"]["url"] == old.url
                finally:
                    release.set()
                await asyncio.wait_for(asyncio.shield(job.task), 30)
                assert job.status == JobStatus.completed, job.error_message
                assert [json.loads(line) for line in old.receipts.read_text().splitlines()] == [{"name": "probe", "arguments": {"marker": "sealed-old"}}]
                assert not new.receipts.exists()
                new_calls = plan_tool_loop(replay, first, session_id, thread_id, "current-new")
                job = await start_workspace_message(first, session_id, "使用当前连接发起新的独立调用。")
                await asyncio.wait_for(asyncio.shield(job.task), 30)
                assert job.status == JobStatus.completed, job.error_message
                assert [json.loads(line) for line in new.receipts.read_text().splitlines()] == [{"name": "probe", "arguments": {"marker": "current-new"}}]
                assert controller.transport.call_count == 4
                old_request = json.loads((replay.artifacts / f"{calls[0]}.json").read_text(encoding="utf-8"))["request"]
                new_request = json.loads((replay.artifacts / f"{new_calls[0]}.json").read_text(encoding="utf-8"))["request"]
                assert _wire_guidance(old_request["messages"]) and _wire_guidance(new_request["messages"])
                assert board.team_id in json.dumps(old_request["messages"])
                assert assigned.task.task_id not in json.dumps(old_request["messages"])
                assert assigned.task.task_id in json.dumps(new_request["messages"])
            # 兄弟工作区也必须真实执行；同名、同 schema 和同 URL 不构成共享连接。
            with workspace_context(sibling.workspace_id, sibling.workspace_root, session_catalog=sibling.session_catalog):
                sibling_runner = RunnerCase(sibling, sibling.workspace_root)
                sibling_session, sibling_thread = await _session(sibling_runner)
                sibling_calls = plan_tool_loop(replay, sibling, sibling_session, sibling_thread, "sibling-original")
                sibling_job = await start_workspace_message(sibling, sibling_session, "在兄弟工作区独立调用同名工具。")
                await asyncio.wait_for(asyncio.shield(sibling_job.task), 30)
                assert sibling_job.status == JobStatus.completed, sibling_job.error_message
                assert sibling.mcp_catalog_owner.binding_snapshot() == sibling_binding
            assert [json.loads(line) for line in old.receipts.read_text().splitlines()] == [
                {"name": "probe", "arguments": {"marker": "sealed-old"}},
                {"name": "probe", "arguments": {"marker": "sibling-original"}},
            ]
            assert [json.loads(line) for line in new.receipts.read_text().splitlines()] == [
                {"name": "probe", "arguments": {"marker": "current-new"}},
            ]
            assert controller.transport.call_count == 6
            resource_sets = []
            for container, session, thread, model_calls in (
                (first, session_id, thread_id, (*calls, *new_calls)),
                (sibling, sibling_session, sibling_thread, sibling_calls),
            ):
                with workspace_context(container.workspace_id, container.workspace_root, session_catalog=container.session_catalog):
                    # 每个实际模型请求均能由其 owner 的历史 assembly 精确重建。
                    for call_id in model_calls:
                        record = json.loads((replay.artifacts / f"{call_id}.json").read_text(encoding="utf-8"))
                        assert record["identity"]["session_id"] == session and record["identity"]["thread_id"] == thread
                        with container.checkpointer._storage.storage.read_connection(session, thread) as connection:
                            assembly_id, = connection.execute(
                                "SELECT assembly_id FROM context_assemblies WHERE model_call_id=?", (call_id,),
                            ).fetchone()
                        assembly = container.checkpointer.get_context_assembly(session, thread, assembly_id=assembly_id)
                        assert assembly.request_hash_preimage == normalize_wire_request(record["request"])
                        assembly.validate_hashes()
                    ledger = read_lease_snapshot(container.workspace_root / ".boxteam/resources.sqlite")
                    resources = {record["resource_id"] for record in ledger["records"] if record["kind"] == "mcp_connection"}
                    assert resources
                    assert {lease["holder_session_id"] for lease in ledger["leases"]} == {session}
                    assert {lease["holder_thread_id"] for lease in ledger["leases"]} == {thread}
                    assert {lease["status"] for lease in ledger["leases"]} == {"released"}
                    assert {lease["resource_id"] for lease in ledger["leases"]} <= resources
                    resource_sets.append(resources)
            assert resource_sets[0].isdisjoint(resource_sets[1])
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://workspace.test",
                headers=LOCAL_TOKEN_HEADERS,
            ) as client:
                response = await client.get(f"/api/v1/workspaces/{first.workspace_id}/config/reload-status")
                assert response.status_code == 200, response.text
                assert response.json()["data"]["state"] == "active"
            # 同候选第一个连接可建、第二个真实 HTTP initialize 失败，不能半切换。
            mcp_servers(payload)["schema"]["url"] = old.url
            mcp_servers(payload)["zz_failure"] = {"enabled": True, "transport": "streamable_http", "url": old.url.replace("/mcp/", "/missing/")}
            path.write_text(json.dumps(payload), encoding="utf-8")
            failed = await wait_status(service, lambda status: not status.healthy)
            assert failed.reason == "rejected" and failed.state == "rejected"
            assert failed.candidate_id is not None
            event = first.workspace_activity_service.store.latest_config_attempt_event(
                config_domain="workspace", candidate_id=failed.candidate_id, attempt_id=failed.attempt_id,
            )
            assert event is not None and event.result == "apply_failed"
            assert owner.binding_snapshot() == current
            assert service.get_snapshot().to_dict()["mcp"]["servers"]["schema"]["url"] == new.url
            assert sibling.mcp_catalog_owner.binding_snapshot() == sibling_binding
            assert first.team_plugin_status() == ("ready", None)
            # 仍需重启的监督参数与 HTTP 变更整体延后，不能提前应用连接部分。
            mcp_servers(payload).pop("zz_failure")
            mcp_config = payload["settings"]["workspace"]["mcp"]
            assert isinstance(mcp_config, dict)
            mcp_config["supervision"] = {"sealed_call_timeout_seconds": 300}
            path.write_text(json.dumps(payload), encoding="utf-8")
            pending = await wait_status(service, lambda status: status.restart_required)
            assert pending.state == "pending_restart" and pending.applied_paths == ()
            assert pending.deferred_paths == ("/mcp/servers/schema/url", "/mcp/supervision/sealed_call_timeout_seconds")
            assert pending.candidate_id is not None
            event = first.workspace_activity_service.store.latest_config_attempt_event(
                config_domain="workspace", candidate_id=pending.candidate_id, attempt_id=pending.attempt_id,
            )
            assert event is not None and event.result == "restart_required" and event.activation_scope == "restart_workspace"
            assert owner.binding_snapshot() == current
    assert_closed(replacement_case)


async def test_source_api_add_header_reference_replace_disable_remove_and_reenable_use_real_connections(
    replacement_case: MountedCase, inprocess_model_replay, http_schema_endpoint_factory, monkeypatch, source_config_writer,
):
    replay, controller = inprocess_model_replay
    monkeypatch.setenv("MCP_TEST_OLD_CREDENTIAL", "test-old-credential")
    monkeypatch.setenv("MCP_TEST_NEW_CREDENTIAL", "test-new-credential")
    async with (
        http_schema_endpoint_factory("headers-old", required_headers={"Authorization": "Bearer test-old-credential"}) as old,
        http_schema_endpoint_factory("headers-new", required_headers={"Authorization": "Bearer test-new-credential"}) as new,
    ):
        root, _ = replacement_case.roots.values()
        path = root / ".boxteam/workspace.jsonc"
        payload = read_jsonc_object(path)
        mcp_servers(payload)["schema"] = {
            "enabled": True, "transport": "streamable_http", "url": old.url,
            "headers": {"Authorization": "Bearer ${MCP_TEST_OLD_CREDENTIAL}"},
        }
        async with main.lifespan(main.app) as _main_lifespan_state:
            await _main_lifespan_state["after_http_startup"]()
            first, sibling = replacement_case.containers
            service, owner = first.config_service, first.mcp_catalog_owner
            sibling_binding = sibling.mcp_catalog_owner.binding_snapshot()
            with workspace_context(first.workspace_id, root, session_catalog=first.session_catalog):
                runner = RunnerCase(first, root)
                session_id, thread_id = await _session(runner)
                for marker, endpoint, credential in (
                    ("header-added", old, "MCP_TEST_OLD_CREDENTIAL"),
                    ("header-replaced", new, "MCP_TEST_NEW_CREDENTIAL"),
                ):
                    previous = owner.binding_snapshot()
                    server = mcp_servers(payload)["schema"]
                    server["url"] = endpoint.url
                    server["headers"] = {"Authorization": "Bearer ${" + credential + "}"}
                    await source_config_writer(first, payload, marker)
                    status = await wait_status(service, lambda status, previous=previous:
                        status.healthy and owner.binding_snapshot() != previous)
                    assert status.state == "active" and not status.deferred_paths and not status.restart_required
                    assert status.applied_paths == (("/mcp/servers/schema",) if marker == "header-added" else (
                        "/mcp/servers/schema/headers/Authorization", "/mcp/servers/schema/url",
                    ))
                    plan_tool_loop(replay, first, session_id, thread_id, marker)
                    job = await _start_job(runner, "user", session_id, thread_id)
                    await asyncio.wait_for(asyncio.shield(job.task), 30)
                    assert job.status == JobStatus.completed, job.error_message
                    assert [json.loads(line) for line in endpoint.receipts.read_text().splitlines()] == [
                        {"name": "probe", "arguments": {"marker": marker}},
                    ]
                generation = owner.binding_snapshot().resolve("mcp__schema__probe").connection_ref
                mcp_servers(payload)["schema"]["enabled"] = False
                await source_config_writer(first, payload, "header-disabled")
                status = await wait_status(service, lambda status: status.healthy and not owner.get_tool_ids())
                assert status.applied_paths == ("/mcp/servers/schema/enabled",) and not status.deferred_paths
                mcp_servers(payload).pop("schema")
                await source_config_writer(first, payload, "header-removed")
                status = await wait_status(service, lambda status: status.healthy
                    and "schema" not in service.get_snapshot().to_dict()["mcp"]["servers"])
                assert status.applied_paths == ("/mcp/servers/schema",) and not status.deferred_paths
                mcp_servers(payload)["schema"] = {"enabled": True, "transport": "streamable_http", "url": new.url,
                    "headers": {"Authorization": "Bearer ${MCP_TEST_NEW_CREDENTIAL}"}}
                await source_config_writer(first, payload, "header-reenabled")
                status = await wait_status(service, lambda status: status.healthy and bool(owner.get_tool_ids()))
                assert status.applied_paths == ("/mcp/servers/schema",) and not status.deferred_paths
                current = owner.binding_snapshot()
                assert current.resolve("mcp__schema__probe").connection_ref != generation
                # 拒绝入口前先收束已提交文件的独立 watcher 对账，保留对象身份断言。
                await service.stop_watching()
                # 未知字段必须在候选校验阶段拒绝，不得借 Server 根规则获得热应用。
                active_snapshot = service.get_snapshot()
                events = service.list_config_events()
                source_bytes = path.read_bytes()
                mcp_servers(payload)["schema"]["unknown"] = True
                rejected = await source_config_writer(first, payload, "header-invalid", 422)
                details = rejected.json()["detail"]["details"]
                issue, = details["issues"]
                assert issue["code"] == "oneOf"
                assert issue["path"][-3:] == ["mcp", "servers", "schema"]
                assert issue["path_exact"] is False  # 合并后配置路径不能当作原文坐标。
                assert details["source_uri"].endswith(f"/{first.workspace_id}/resources/config/workspace_root_mutable_override")
                assert path.read_bytes() == source_bytes
                assert service.get_reload_status().active_revision == status.active_revision
                assert service.get_snapshot() is active_snapshot and service.list_config_events() == events
                assert owner.binding_snapshot() is current
                assert sibling.mcp_catalog_owner.binding_snapshot() == sibling_binding
                assert controller.transport.call_count == 4
    assert_closed(replacement_case)


@pytest.mark.parametrize("boundary", ["turn", "model_call"])
async def test_disabled_sealed_call_commits_failure_and_releases_qualification_before_next_model(
    replacement_case: MountedCase, inprocess_model_replay, http_schema_endpoint_factory, monkeypatch, boundary, start_workspace_message,
):
    replay, controller = inprocess_model_replay
    ready, release = asyncio.Event(), asyncio.Event()
    calls: Sequence[str] = ()
    first = None
    original_resource = None

    async def observe_phase(call_id, phase):
        if phase != "model.response_ready":
            return
        if call_id == calls[0]:
            ready.set()
            await release.wait()
        elif call_id == calls[1]:
            # 真实后继请求已经取得 canonical 拒绝结果；不等 Job 结束或资格到期。
            assert first is not None and original_resource is not None
            leases = first.external_resource_leases.leases_for_resource(original_resource)
            assert not any(lease.lease_id.startswith("mcp-prepared:") for lease in leases)
            assert not any(lease.lease_id.startswith("mcp-invocation:") for lease in leases)

    monkeypatch.setattr("app.testing.model_stream.transport.observe_phase", observe_phase)
    async with http_schema_endpoint_factory(f"disabled-{boundary}") as endpoint:
        root, _ = replacement_case.roots.values()
        path = root / ".boxteam/workspace.jsonc"
        payload = read_jsonc_object(path)
        mcp_servers(payload)["schema"] = {"enabled": True, "transport": "streamable_http", "url": endpoint.url}
        settings = payload["settings"]["workspace"]
        settings["context"] = {"resource_activation": {"overrides": {"mcp_tool_catalog": boundary}}}
        # 自动定义可精确核对目标。分组摘要有上限，新增默认工具组可能把该组排在摘要之外。
        policies = settings.setdefault("tooling", {}).setdefault("policy_rules", {}).setdefault("by_tool", {})
        policies["mcp__schema__probe"] = {"model_visible": True}
        path.write_text(json.dumps(payload), encoding="utf-8")
        async with main.lifespan(main.app) as _main_lifespan_state:
            await _main_lifespan_state["after_http_startup"]()
            first, _sibling = replacement_case.containers
            owner = first.mcp_catalog_owner
            original_resource = owner.binding_snapshot().resolve("mcp__schema__probe").connection_ref
            assert original_resource is not None
            with workspace_context(first.workspace_id, root, session_catalog=first.session_catalog):
                runner = RunnerCase(first, root)
                session_id, thread_id = await _session(runner)
                marker = f"disabled-{boundary.replace('_', '-')}"
                calls = plan_tool_loop(replay, first, session_id, thread_id, marker)
                job = await _start_job(runner, "user", session_id, thread_id)
                try:
                    await asyncio.wait_for(ready.wait(), 30)
                    assert any(lease.lease_id.startswith("mcp-prepared:")
                               for lease in first.external_resource_leases.leases_for_resource(original_resource))
                    mcp_servers(payload)["schema"]["enabled"] = False
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    await wait_status(first.config_service, lambda status: status.healthy and not owner.get_tool_ids())
                finally:
                    release.set()
                await asyncio.wait_for(asyncio.shield(job.task), 30)
                assert job.status == JobStatus.completed, job.error_message
                results = [item for item in first.checkpointer._storage.storage.read_items(session_id, thread_id)
                           if item.semantic_kind == "tool_result" and item.tool_call_id is not None
                           and item.tool_call_id.endswith(f"call-{marker}")]
                assert results
                for item in results:
                    assert isinstance(item.payload, dict)
                    assert item.payload["tool_outcome"] == "failure"
                    assert item.payload["execution_confirmed"] is True
                    assert "原连接" in item.payload["content"]
                assert not endpoint.receipts.exists()
                assert not first.external_resource_leases.leases_for_resource(original_resource)
                assert controller.transport.call_count == 2
                initial, followup = (
                    json.loads((replay.artifacts / f"{call_id}.json").read_text(encoding="utf-8"))["request"]["messages"]
                    for call_id in calls
                )
                assert followup[:len(initial)] == initial
                old, = _wire_guidance(initial)
                assert old.representation == "full"
                previous_guidance = json.loads(old.body)
                previous_tools = previous_guidance["automatic_definitions"]
                assert any(entry["tool_name"] == "mcp__schema__probe" for entry in previous_tools)
                next_call, = plan_tool_loop(replay, first, session_id, thread_id, f"next-{marker}", invoke=False)
                next_job = await start_workspace_message(first, session_id, "工具目录现状")
                await asyncio.wait_for(asyncio.shield(next_job.task), 30)
                assert next_job.status == JobStatus.completed, next_job.error_message
                next_messages = json.loads(
                    (replay.artifacts / f"{next_call}.json").read_text(encoding="utf-8"),
                )["request"]["messages"]
                assert next_messages[:len(followup)] == followup
                if boundary == "model_call":
                    update, = _wire_guidance(followup[len(initial):])
                    assert _wire_guidance(followup[-1:]) == [update]
                    assert _wire_guidance(next_messages[len(followup):]) == []
                else:
                    assert _wire_guidance(followup) == [old]
                    update, = _wire_guidance(next_messages[len(followup):])
                    assert _wire_guidance(next_messages[-1:]) == [update]
                assert update.representation == "unified_diff"
                assert update.base_revision == old.revision and update.revision != old.revision
                assert any(ref.source_identity == MCP_GUIDANCE_SOURCE_ID and ref.revision == old.revision
                           for ref in update.replaces)
                updated = json.loads(apply_source_unified_diff(old.body, update.body))
                assert updated["automatic_definitions"] == [
                    entry for entry in previous_tools if entry["tool_name"] != "mcp__schema__probe"
                ]
                assert all(entry["group"] != "mcp:schema" for entry in updated["navigation"])
                if boundary == "model_call":
                    replay_call, = plan_tool_loop(replay, first, session_id, thread_id, f"replay-{marker}", invoke=False)
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=main.app), base_url="http://workspace.test",
                        headers=LOCAL_TOKEN_HEADERS,
                    ) as client:
                        replay_response = await client.post(
                            f"/api/v1/workspaces/{first.workspace_id}/sessions/{session_id}/messages/{next_job.message_id}/replay",
                            json={"action": "edit_and_continue", "content": "编辑后的目录问题", "acknowledge_context_only": True},
                        )
                    assert replay_response.status_code == 200, replay_response.text
                    replay_job = first.job_service._jobs[replay_response.json()["data"]["job_id"]]
                    await asyncio.wait_for(asyncio.shield(replay_job.task), 30)
                    assert replay_job.status == JobStatus.completed, replay_job.error_message
                    replayed = json.loads(
                        (replay.artifacts / f"{replay_call}.json").read_text(encoding="utf-8"),
                    )["request"]["messages"]
                    assert replayed[:len(followup)] == followup
                    assert _wire_guidance(replayed) == [old, update]
    assert_closed(replacement_case)
