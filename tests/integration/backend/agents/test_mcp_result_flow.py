"""真实 Gateway／Session／Agent／MCP 插件结果链，模型响应复用 model_stream。"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace

import commentjson
import httpx
import pytest

from app.core.checkpoint_config import build_checkpoint_config
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.identity.tool_call_identity import software_tool_operation_id
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.mcp import McpInvocationReceipt
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    acheckpoint_messages,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.mcp.plugin_lifecycle import (
    _package,
    _plugin,
    _publish,
)
from tests.support.mcp.schema_server import (
    RESULT_AUDIO_BASE64,
    RESULT_IMAGE_BASE64,
)
from tests.support.model_stream.debug_tool_calls import _tool_call
from tests.support.model_stream.developer_tools import (
    ScriptedGatewayState,
    ScriptedModelState,
)
from tests.support.model_stream.developer_tools import (
    scripted_client as scripted_client,  # noqa: PLC0414 - pytest fixture
)
from tests.support.model_stream.developer_tools import (
    scripted_debug_backend_port as scripted_debug_backend_port,  # noqa: PLC0414 - pytest fixture
)
from tests.support.model_stream.developer_tools import (
    scripted_debug_gateway_port as scripted_debug_gateway_port,  # noqa: PLC0414 - pytest fixture
)
from tests.support.model_stream.developer_tools import (
    scripted_gateway_process as scripted_gateway_process,  # noqa: PLC0414 - pytest fixture
)
from tests.support.model_stream.developer_tools import (
    scripted_model_replay as scripted_model_replay,  # noqa: PLC0414 - pytest fixture
)
from tests.support.plugin_package import install_plugin_async
from tests.support.resource_owners.lease_storage import read_lease_snapshot
from tests.support.sealed_request_audit import assert_ordinary_dispatch


@pytest.fixture(scope="module")
def scripted_model_info() -> dict[str, bool]:
    return {"supports_function_calling": True, "supports_reasoning": True,
            "supports_audio_input": True, "supports_vision": True}


@pytest.fixture(scope="module")
def result_server_receipts_path(request: pytest.FixtureRequest) -> Path:
    # Server 跨用例共享，收据归本次模块运行。
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.run_root / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    return artifacts / "receipts.jsonl"


@pytest.fixture(scope="module")
def integration_workspace_config_path(
    integration_workspace_config_path: str, result_server_receipts_path: Path,
    scripted_debug_gateway_port: int,
) -> Iterator[str]:
    """在原工作区配置安装后、真实后端启动前清空 MCP 配置。"""
    definitions = result_server_receipts_path.with_name("definitions.json")
    definitions.write_text(json.dumps({"probe": {"type": "object"}}), encoding="utf-8")
    config_path = Path(integration_workspace_config_path)
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    # 会话测试的 Gateway 装具登记本组唯一回放 Provider；不解析无关真实密钥。
    workspace_settings = config["settings"]["workspace"]
    workspace_settings["llm"]["providers"] = {}
    workspace_settings["mcp"] = {"servers": {}}
    runtime = workspace_settings.setdefault("runtime", {})
    runtime.setdefault("debug", {}).setdefault("launch_profiles", {})
    runtime.setdefault("gateway", {}).setdefault("connection", {})
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # 目标后端反向查询 Gateway Skill 来源也必须指向本测试控制面。
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("BACKYARD_GATEWAY_URL", f"http://127.0.0.1:{scripted_debug_gateway_port}")
        yield str(config_path)


@pytest.fixture
async def result_client(
    scripted_gateway_process: ScriptedGatewayState,
    scripted_client: httpx.AsyncClient,
    request: pytest.FixtureRequest,
    result_server_receipts_path: Path, prepared_mcp_stdio_package: Path,
    prepared_mcp_stdio_version: str,
) -> AsyncIterator[httpx.AsyncClient]:
    client = scripted_client
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    package = _package(context.artifacts_dir / "mcp-bridge.zip", prepared_mcp_stdio_package)
    gateway_id, workspace_id = scripted_gateway_process.gateway_id, scripted_gateway_process.workspace_id
    target = SimpleNamespace(client=client, gateway_id=gateway_id, workspace_id=workspace_id)
    await install_plugin_async(
        lambda path, payload: client.post(path, json=payload),
        gateway_id=gateway_id,
        path=str(package),
        expected_digest=hashlib.sha256(package.read_bytes()).hexdigest(),
    )
    definitions = result_server_receipts_path.with_name("definitions.json")
    plugin_configuration = {
        "runtime": {"entries": [{"package_id": "backyard.mcp-stdio", "package_version": prepared_mcp_stdio_version,
                                   "plugin_id": "stdio", "enabled": True}]},
        "configuration": {"values": {"backyard.mcp-stdio": {"stdio": {
            "command": sys.executable,
            "args": [str(Path.cwd() / "tests/support/mcp/schema_server.py"),
                     str(definitions), str(result_server_receipts_path)],
            "cwd": str(Path.cwd()),
        }}}},
    }
    await _publish(target, {"plugins": plugin_configuration, "mcp": {"servers": {"result": {
        "enabled": True, "transport": "plugin", "service": {
            "gateway_id": gateway_id, "workspace_id": workspace_id,
            "package_id": "backyard.mcp-stdio", "package_version": prepared_mcp_stdio_version,
            "plugin_id": "stdio", "service_id": "mcp",
        },
    }}}}, f"mcp-result-plugin-{request.node.name}")
    await _plugin(target, state="ready")
    yield client


async def test_product_discovery_parallel_results_and_cold_checkpoint(
    result_client, scripted_model_replay: ScriptedModelState,
    integration_workspace_root_path: str, result_server_receipts_path: Path,
) -> None:
    client = result_client
    state = scripted_model_replay
    session = await create_session(client, "MCP 结果保真")
    response = await client.get(f"/api/v1/sessions/{session}/main-thread")
    assert response.status_code == 200, response.text
    thread = response.json()["data"]["thread_id"]
    search = _tool_call(call_index=0, name="search_tools", arguments={"tool_ids": ["mcp__result__probe"]})
    calls = [_tool_call(
        call_index=index, name="invoke_extension_tool",
        arguments={"tool_name": "mcp__result__probe", "arguments": {"result_mode": mode}},
    ) for index, mode in enumerate(("success", "error"), start=1)]
    deltas = [{"tool_calls": [search]}, {"tool_calls": calls}, {"content": "MCP_RESULT_FLOW_OK"}]
    interactions = [build_cassette(
        asset_id=f"mcp-result-{index}", model="debug-e2e-model",
        url="https://provider.invalid/v1/chat/completions",
        frames=chat_completion_frames(
            response_id=f"chatcmpl-mcp-result-{index}", model="debug-e2e-model",
            deltas=({"role": "assistant", **delta},),
            finish_reason="tool_calls" if "tool_calls" in delta else "stop",
        ),
    ).raw["interactions"][0] for index, delta in enumerate(deltas)]
    state.call_ids = state.control.plan_model_calls(session, thread, interactions)
    accepted = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "发现 MCP probe，然后并发执行 success 与 error，读取回执后结束。"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert accepted.status_code == 200, accepted.text
    await wait_for_job_done(client, accepted.json()["data"]["job_id"], max_attempts=120)
    records = [json.loads((state.artifacts / f"{call_id}.json").read_text()) for call_id in state.call_ids]
    assert len(records) == 3
    last_request = records[-1]["request"]
    results = [message for message in last_request["messages"] if message.get("role") == "tool"
               and message.get("tool_call_id") in {call["id"] for call in calls}]
    assert len(results) == 2
    for result, status in zip(results, ("success", "error"), strict=True):
        assert [block["type"] for block in result["content"]] == ["text"] * 4
        envelope = json.loads(result["content"][0]["text"])
        assert envelope["status"] == status and envelope["result"] is None
        assert "https://example.invalid/report" in result["content"][2]["text"]
    media = last_request["messages"][-1]
    assert media["role"] == "user"
    assert [block["type"] for block in media["content"]] == ["text", "image_url", "input_audio"] * 2
    for offset, call in zip((0, 3), calls, strict=True):
        assert call["id"] in media["content"][offset]["text"]
        assert media["content"][offset + 1]["image_url"]["url"] == f"data:image/png;base64,{RESULT_IMAGE_BASE64}"
        assert media["content"][offset + 2]["input_audio"] == {"data": RESULT_AUDIO_BASE64, "format": "wav"}
    workspace = Path(integration_workspace_root_path)
    with RolloutCheckpointSaver(workspace / ".bkyd/sessions") as cold:
        items = cold._storage.storage.read_items(session, thread)
        for record in records:
            identity = record["identity"]
            with cold._storage.storage.read_connection(session, thread) as connection:
                assembly_id, = connection.execute(
                    "SELECT assembly_id FROM context_assemblies WHERE model_call_id=?", (identity["model_call_id"],),
                ).fetchone()
            assembly = cold.get_context_assembly(session, thread, assembly_id=assembly_id)
            assert_ordinary_dispatch(cold, assembly, record["request"])
        with session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread):
            messages = await acheckpoint_messages(cold, await cold.aget_tuple(build_checkpoint_config(thread)))
        for index, outcome in enumerate(("success", "failure"), start=1):
            call_id = calls[index - 1]["id"]
            matching = [item for item in items if item.semantic_kind == "tool_result" and item.tool_call_id.endswith(call_id)]
            assert matching and {item.payload["tool_outcome"] for item in matching} == {outcome}
            for item in matching:
                assert [block["type"] for block in item.payload["content"]] == ["text", "text", "image", "audio", "file", "text"]
                assert item.payload["artifact"] == {"structured_content": {"receipt": {"name": "probe", "arguments": {"result_mode": "success" if outcome == "success" else "error"}}}}
            restored = next(message for message in messages if getattr(message, "tool_call_id", None) == call_id)
            assert restored.content == matching[0].payload["content"] and restored.artifact == matching[0].payload["artifact"]
            assert restored.status == ("success" if outcome == "success" else "error")
        counts = {item.projection_identity.model_call_id for item in items if item.semantic_kind == "tool_result"
                  and item.tool_call_id.endswith(calls[0]["id"])}
        assert counts == {records[1]["identity"]["model_call_id"]}
    receipts = [json.loads(line) for line in result_server_receipts_path.read_text().splitlines()]
    assert sorted(receipt["arguments"]["result_mode"] for receipt in receipts) == ["error", "success"]
    ledger = read_lease_snapshot(workspace / ".bkyd/resources.sqlite")
    qualifications = [lease for lease in ledger["leases"] if lease["holder_session_id"] == session
                      and lease["lease_id"].startswith(("mcp-prepared:", "mcp-execution:"))]
    assert len(qualifications) == 1 and qualifications[0]["lease_id"].startswith("mcp-execution:")
    assert qualifications[0]["operation_id"] == assembly.execution_id
    assert {lease["status"] for lease in qualifications} == {"released"}
    assert all(lease["expires_at"] and lease["holder_thread_id"] == thread for lease in qualifications)
    leases = [lease for lease in ledger["leases"] if lease["holder_session_id"] == session and lease["lease_id"].startswith("mcp-invocation:")]
    assert len(leases) == 2
    assert {lease["status"] for lease in leases} == {"released"}
    assert {lease["holder_thread_id"] for lease in leases} == {thread}
    assert all(lease["turn_stream_id"] == lease["operation_id"] for lease in leases)
    expected_operations = set()
    for call in calls:
        call_id = call["id"]
        assert isinstance(call_id, str)
        expected_operations.add(software_tool_operation_id("mcp_call", session, thread, records[1]["identity"]["model_call_id"], call_id))
    assert {lease["operation_id"] for lease in leases} == expected_operations
    connections = {record["resource_id"]: record for record in ledger["records"]}
    assert {connections[lease["resource_id"]]["kind"] for lease in leases} == {"mcp_connection"}
    assert {connections[lease["resource_id"]]["lifetime_scope"] for lease in leases} == {"workspace"}
    assert {connections[lease["resource_id"]]["status"] for lease in leases} == {"running"}


async def test_product_progress_then_disconnect_keeps_unknown_in_cold_history(
    result_client, scripted_model_replay: ScriptedModelState,
    integration_workspace_root_path: str, result_server_receipts_path: Path,
) -> None:
    client, state = result_client, scripted_model_replay
    session = await create_session(client, "MCP 断线结果未确认")
    thread_response = await client.get(f"/api/v1/sessions/{session}/main-thread")
    assert thread_response.status_code == 200, thread_response.text
    thread = thread_response.json()["data"]["thread_id"]
    calls = [_tool_call(
        call_index=index, name="invoke_extension_tool",
        arguments={"tool_name": "mcp__result__probe", "arguments": {"call_mode": mode}},
    ) for index, mode in enumerate(("progress", "disconnect"))]
    deltas = [{"tool_calls": [calls[0]]}, {"tool_calls": [calls[1]]}, {"content": "远端结果未确认，不能自动重发。"}]
    interactions = [build_cassette(
        asset_id=f"mcp-lifecycle-{index}", model="debug-e2e-model",
        url="https://provider.invalid/v1/chat/completions",
        frames=chat_completion_frames(
            response_id=f"chatcmpl-mcp-lifecycle-{index}", model="debug-e2e-model",
            deltas=({"role": "assistant", **delta},),
            finish_reason="tool_calls" if "tool_calls" in delta else "stop",
        ),
    ).raw["interactions"][0] for index, delta in enumerate(deltas)]
    state.call_ids = state.control.plan_model_calls(session, thread, interactions)
    accepted = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "先调用进度工具，再验证断线回执；不要重试断线调用。"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert accepted.status_code == 200, accepted.text
    admission = accepted.json()["data"]
    await wait_for_job_done(client, admission["job_id"], max_attempts=90)
    event_response = await client.get(f"/api/v1/sessions/{session}/turns/{admission['turn_id']}/message-stream/events")
    assert event_response.status_code == 200, event_response.text
    events = event_response.json()["data"]
    progress_events = [event for event in events if event["type"] == "activity.updated"
                       and "progress" in event["payload"].get("detail", {})]
    assert [event["payload"]["detail"]["progress"] for event in progress_events] == [1, 2]
    assert {event["payload"]["detail"]["total"] for event in progress_events} == {2}
    assert "/private/" not in json.dumps(events)
    assert any(event["type"] == "activity.failed" and event["payload"]["outcome"] == "outcome_unknown" for event in events)
    records = [json.loads((state.artifacts / f"{call_id}.json").read_text()) for call_id in state.call_ids]
    last_result = next(message for message in records[-1]["request"]["messages"]
                       if message.get("role") == "tool" and message.get("tool_call_id") == calls[1]["id"])
    assert json.loads(last_result["content"])["result"]["retryable"] is False
    workspace = Path(integration_workspace_root_path)
    with RolloutCheckpointSaver(workspace / ".bkyd/sessions") as cold:
        items = cold._storage.storage.read_items(session, thread)
        results = [item for item in items if item.semantic_kind == "tool_result" and item.tool_call_id.endswith(calls[1]["id"])]
        # 现有合同分别保存 request projection 与执行 attempt，不能合并两者身份。
        assert len(results) == 2
        assert {item.projection_identity.projection_message_id is not None for item in results} == {False, True}
        assert {item.projection_identity.model_call_id for item in results} == {records[1]["identity"]["model_call_id"]}
        assert {item.payload["tool_outcome"] for item in results} == {"unknown"}
        assert {item.payload["execution_confirmed"] for item in results} == {False}
        assert results[0].payload["content"] == results[1].payload["content"]
        assert results[0].payload["artifact"] == results[1].payload["artifact"]
        receipt = McpInvocationReceipt.from_artifact(results[0].payload["artifact"])
        assert receipt is not None and receipt.effect == "unknown" and receipt.retryable is False
        with session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread):
            messages = await acheckpoint_messages(cold, await cold.aget_tuple(build_checkpoint_config(thread)))
        restored = next(message for message in messages if getattr(message, "tool_call_id", None) == calls[1]["id"])
        assert restored.content == results[0].payload["content"] and restored.artifact == results[0].payload["artifact"]
        assert restored.status == "error"
        for record in records:
            with cold._storage.storage.read_connection(session, thread) as connection:
                assembly_id, = connection.execute("SELECT assembly_id FROM context_assemblies WHERE model_call_id=?",
                                                  (record["identity"]["model_call_id"],)).fetchone()
            assembly = cold.get_context_assembly(session, thread, assembly_id=assembly_id)
            assert_ordinary_dispatch(cold, assembly, record["request"])
    received = [json.loads(line) for line in result_server_receipts_path.read_text().splitlines()]
    assert len([row for row in received if row["arguments"].get("call_mode") == "disconnect"]) == 1
    ledger = read_lease_snapshot(workspace / ".bkyd/resources.sqlite")
    qualifications = [lease for lease in ledger["leases"] if lease["holder_session_id"] == session
                      and lease["lease_id"].startswith(("mcp-prepared:", "mcp-execution:"))]
    # 断线后的最后一个模型请求仍能说明失败；失效连接已无新的执行资格。
    assert len(qualifications) == 1 and qualifications[0]["lease_id"].startswith("mcp-execution:")
    assert qualifications[0]["operation_id"] == assembly.execution_id
    assert {lease["status"] for lease in qualifications} == {"released"}
    assert all(lease["expires_at"] and lease["holder_thread_id"] == thread for lease in qualifications)
    leases = {lease["operation_id"]: lease for lease in ledger["leases"] if lease["holder_session_id"] == session
              and lease["lease_id"].startswith("mcp-invocation:")}
    expected = []
    for record, call in zip(records[:2], calls, strict=True):
        call_id = call["id"]
        assert isinstance(call_id, str)
        expected.append(software_tool_operation_id("mcp_call", session, thread, record["identity"]["model_call_id"], call_id))
    assert set(leases) == set(expected)
    assert leases[expected[0]]["status"] == "released"
    assert leases[expected[1]]["status"] == "reconcile_required"
    assert {lease["holder_thread_id"] for lease in leases.values()} == {thread}
    assert all(lease["turn_stream_id"] == lease["operation_id"] for lease in leases.values())
