"""真实 Gateway MCP 插件装配、配置及模型回放探针。"""


from __future__ import annotations

import asyncio
import json
import zipfile
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import commentjson
import httpx
import pytest

from app.prompting.validation import parse_root_section
from app.services.infrastructure.mcp.extension_catalog import extension_schema_hash
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_workspace_ready
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 唯一真实 HTTP MCP 装具
)
from tests.support.mcp.schema_server import (
    RESULT_AUDIO_BASE64,
    RESULT_IMAGE_BASE64,
)
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.trace import get_trace_payload
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)

SKILL_NAME = "mcp-plugin-probe-guide"


@dataclass(frozen=True)
class McpPluginCase:
    client: httpx.AsyncClient
    context: TestRunContext
    replay: ModelStreamReplay
    gateway_id: str
    workspace_id: str
    workspace_root: Path
    restart_gateway: Callable[[], None]
    package_version: str


@pytest.fixture
def mcp_plugin_tool_restrictions() -> dict[str, list[str]]:
    return {}


@pytest.fixture
def mcp_plugin_custom_tools() -> list[str]:
    return []


@pytest.fixture
def mcp_plugin_vision() -> bool:
    return True


@pytest.fixture
def mcp_gateway_app() -> str:
    return "tests.support.e2e_control.gateway_app:app"


@pytest.fixture
async def mcp_plugin_case(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    mcp_plugin_tool_restrictions: dict[str, list[str]],
    mcp_plugin_custom_tools: list[str],
    mcp_plugin_vision: bool,
    mcp_gateway_app: str,
    prepared_mcp_stdio_version: str,
) -> AsyncIterator[McpPluginCase]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    # 此装具每项使用独立 Home，业务库也必须一并重建，不能继承上一参数化场景的 active 快照。
    prepare_default_test_workspace(workspace_root=Path(integration_workspace_root_path),
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        shared_skill_root=Path.cwd() / "resources/skills")
    install_test_workspace_config(workspace_root=Path(integration_workspace_root_path),
        config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc")
    ports = integration_ports_for_file(Path(request.node.path))
    backend_port, gateway_port = ports.port(0), ports.port(20)
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    config_path = Path(integration_workspace_config_path)
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    if hasattr(request, "param"):
        config["extends"] = request.param
    workspace_settings = config["settings"]["workspace"]
    workspace_settings["llm"]["providers"] = {"mcp-plugin-replay": {
        "models": {"default": {"model": "mcp-plugin-model", "config_ref": "context:provider/mcp-plugin-replay"}},
        "config_ref": "#/profiles/provider.mcp-plugin-replay",
    }}
    config["profiles"]["provider.mcp-plugin-replay"] = {"extends": "context:workspace", "settings": {
        "model_options": {
            "endpoint": "https://provider.invalid/v1", "api_key": "${MCP_PLUGIN_REPLAY_KEY}",
            "custom_llm_provider": "openai",
            "api_mode": {"protocol": "chat_completions", "supports_reasoning": {"reasoning_content": False}, "model_info": {
                "supports_function_calling": True, "supports_vision": mcp_plugin_vision,
                "supports_audio_input": True,
            }},
        },
    }}
    workspace_settings["llm"]["model_plans"] = {"default": {
        "name": "默认方案", "primary": {"provider_id": "mcp-plugin-replay", "model_id": "default"}, "fallbacks": [],
    }}
    # 只隔离测试实际调用的 Agent，保留产品内置派生执行的工具策略。
    workspace_settings["agents"]["default"].setdefault("tools", {})["custom"] = [
        {"tool_id": name} for name in mcp_plugin_custom_tools
    ]
    if mcp_plugin_tool_restrictions:
        workspace_settings["agents"]["default"]["tools"].setdefault("policy", {})["restrictions"] = mcp_plugin_tool_restrictions
    workspace_settings["mcp"] = {"servers": {}}
    workspace_settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = gateway_url
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    home = context.backyard_home_for_node(request.node.nodeid)
    with model_stream_replay(
        context.artifacts_dir, runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="mcp-plugin-lifecycle",
    ) as replay:
        def start_gateway():
            return start_gateway_process(
                workspace_root=Path(integration_workspace_root_path), default_backend_url=None,
                port=gateway_port, backyard_home=home,
                artifacts_dir=context.artifacts_dir / "gateway",
                extra_env={"BACKYARD_DEFAULT_BACKEND_PORT": str(backend_port),
                    "MCP_PLUGIN_REPLAY_KEY": "replay-only-not-a-credential", **replay.environment,
                    "BACKYARD_TEST_DROP_PLUGIN_CANDIDATE_RESPONSE": str(
                        context.artifacts_dir / "drop-plugin-candidate-response",
                    )},
                asgi_app=mcp_gateway_app,
            )

        gateway = start_gateway()

        def restart_gateway() -> None:
            nonlocal gateway
            close_gateway_process(gateway)
            gateway = start_gateway()
        try:
            async with httpx.AsyncClient(
                base_url=gateway_url, headers=LOCAL_TOKEN_HEADERS, timeout=90, trust_env=False,
            ) as client:
                (await client.get("/api/gateway/health")).raise_for_status()
                response = await client.get("/api/gateway/workspaces")
                response.raise_for_status()
                active = response.json()["data"]["active_workspace"]
                gateway_id, workspace_id = active["gateway_id"], active["workspace_id"]
                client.headers.update({
                    "X-Backyard-Target-Gateway-Id": gateway_id,
                    "X-Backyard-Gateway-Id": gateway_id,
                    "X-Backyard-Workspace-Id": workspace_id,
                })
                await wait_for_workspace_ready(client, workspace_id)
                yield McpPluginCase(
                    client, context, replay, gateway_id, workspace_id,
                    Path(integration_workspace_root_path), restart_gateway, prepared_mcp_stdio_version,
                )
        finally:
            # 工作区关闭期间仍会向当前事件循环内的 HTTP MCP 服务发送 DELETE。
            await asyncio.to_thread(close_gateway_process, gateway)


def _package(path: Path, prepared_package: Path) -> Path:
    path.write_bytes(prepared_package.read_bytes())
    return path


def _skill_package(path: Path, prepared_package: Path) -> Path:
    # 复用完整运行依赖，仅在测试包声明中加入真实服务工具关联。
    with zipfile.ZipFile(prepared_package) as source, zipfile.ZipFile(path, "w") as archive:
        manifest = commentjson.loads(source.read("plugin.jsonc").decode())
        plugin, = manifest["plugins"]
        plugin["requires"].append({"extension_point": "skills", "version": 1})
        plugin["contributes"]["skills"] = [{"id": "probe-guide", "path": "guides/probe", "tool_bindings": [{
            "tool_id": "mcp__probe__probe", "service_id": "mcp", "contract_version": 1,
            "schema_hash": extension_schema_hash({"type": "object", "description": "完整输入契约"}),
        }]}]
        for entry in source.infolist():
            archive.writestr(entry, json.dumps(manifest).encode() if entry.filename == "plugin.jsonc" else source.read(entry))
        archive.writestr("guides/probe/SKILL.md", f"---\nname: {SKILL_NAME}\ndescription: MCP plugin tool guide\n---\nFrozen probe instructions.\n")
    return path


async def _publish(case: McpPluginCase, changes: dict[str, object], key: str) -> None:
    path = "/api/v1/config/sources/workspace_root_mutable_override"
    response = await case.client.get(path)
    response.raise_for_status()
    document = response.json()["data"]
    source = commentjson.loads(document["jsonc"])
    workspace_settings = source["settings"]["workspace"]
    remaining_changes = dict(changes)
    for domain in ("plugins", "mcp"):
        if domain not in remaining_changes:
            continue
        value = remaining_changes.pop(domain)
        assert isinstance(value, dict)
        workspace_settings[domain] = {**workspace_settings.get(domain, {}), **value}
    workspace_settings.update(remaining_changes)
    response = await case.client.put(path, json={
        "gateway_id": case.gateway_id, "workspace_id": case.workspace_id,
        "source_key": "workspace_root_mutable_override", "jsonc": json.dumps(source, ensure_ascii=False),
        "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
        "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
        "expected_active_digest": document["active_digest"], "idempotency_key": key,
    })
    assert response.status_code == 200, response.text
    assert response.json()["data"]["edit"]["state"] == "active", response.text


async def _publish_expect_failure(case: McpPluginCase, changes: dict[str, object], key: str) -> dict:
    path = "/api/v1/config/sources/workspace_root_mutable_override"
    response = await case.client.get(path)
    response.raise_for_status()
    document = response.json()["data"]
    source = commentjson.loads(document["jsonc"])
    workspace_settings = source["settings"]["workspace"]
    remaining_changes = dict(changes)
    for domain in ("plugins", "mcp"):
        if domain not in remaining_changes:
            continue
        value = remaining_changes.pop(domain)
        assert isinstance(value, dict)
        workspace_settings[domain] = {**workspace_settings.get(domain, {}), **value}
    workspace_settings.update(remaining_changes)
    response = await case.client.put(path, json={
        "gateway_id": case.gateway_id, "workspace_id": case.workspace_id,
        "source_key": "workspace_root_mutable_override", "jsonc": json.dumps(source, ensure_ascii=False),
        "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
        "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
        "expected_active_digest": document["active_digest"], "idempotency_key": key,
    })
    assert response.status_code == 500, response.text
    result_document = await case.client.get(path, params={"idempotency_key": key})
    result_document.raise_for_status()
    result = result_document.json()["data"]["edit"]
    assert result["state"] == "recovery_required", result
    return result


async def _plugin(case: McpPluginCase, *, state: str | None = None) -> dict:
    deadline = asyncio.get_running_loop().time() + 60
    while True:
        response = await case.client.post("/api/gateway/service-plugins/status", json={"gateway_id": case.gateway_id})
        response.raise_for_status()
        snapshot = response.json()["data"]
        plugin = next((item for item in snapshot["plugins"]
                       if item["binding"]["package_id"] == "backyard.mcp-stdio"
                       and item["binding"].get("workspace_id") == case.workspace_id), None)
        if plugin is not None and (state is None or plugin["state"] == state):
            return plugin
        assert plugin is None or plugin["state"] != "failed", plugin
        assert asyncio.get_running_loop().time() < deadline, snapshot
        await asyncio.sleep(0.1)


async def _catalog(case: McpPluginCase) -> dict:
    response = await case.client.get("/api/v1/mcp/servers", params={"refresh": "false"})
    response.raise_for_status()
    assert response.json()["target"]["workspace_id"] == case.workspace_id
    server = next(item for item in response.json()["data"] if item["server_id"] == "probe")
    assert server["status"] == "ready", response.text
    assert server["transport"] == "streamable_http", response.text
    assert "provider_definition" not in server
    assert server["service"] == {
        "gateway_id": case.gateway_id, "workspace_id": case.workspace_id,
        "package_id": "backyard.mcp-stdio", "package_version": case.package_version,
        "plugin_id": "stdio", "service_id": "mcp",
    }
    assert {tool["remote_name"] for tool in server["tools"]} == {"probe", "second"}
    return server


async def _agent_call(case: McpPluginCase, *, phase: str, load_skill: bool = False, team_name: str | None = None) -> list[dict]:
    client = case.client
    session = await create_session(client, f"MCP 插件 {phase}")
    if team_name is not None:
        response = await client.post(f"/api/v1/sessions/{session}/teams", json={"name": team_name})
        assert response.status_code == 201, response.text
    response = await client.get(f"/api/v1/sessions/{session}/main-thread")
    response.raise_for_status()
    thread = response.json()["data"]["thread_id"]
    tool_calls = [{
        "id": f"mcp-plugin-{phase}-{index}", "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    } for index, (name, arguments) in enumerate((
        ("search_tools", {"tool_ids": ["mcp__probe__probe"]}),
        ("invoke_extension_tool", {"tool_name": "mcp__probe__probe", "arguments": {"result_mode": "success", "phase": phase, "call_mode": "progress"}}),
        ("invoke_extension_tool", {"tool_name": "mcp__probe__probe", "arguments": {"result_mode": "error", "phase": phase}}),
    ))]
    discovery = tool_calls[:1]
    if load_skill:
        discovery = [{"id": f"mcp-plugin-{phase}-skill", "type": "function", "function": {
            "name": "skill_load", "arguments": json.dumps({"name": SKILL_NAME}),
        }}, *discovery]
    deltas = [{"tool_calls": discovery}, {"tool_calls": tool_calls[1:]}, {"content": f"MCP_PLUGIN_{phase}_OK"}]
    interactions = [cast(dict[str, list[dict[str, object]]], build_cassette(
        asset_id=f"mcp-plugin-{phase}-{index}", model="mcp-plugin-model",
        url="https://provider.invalid/v1/chat/completions",
        frames=chat_completion_frames(
            response_id=f"chatcmpl-mcp-plugin-{phase}-{index}", model="mcp-plugin-model",
            deltas=({"role": "assistant", **delta},),
            finish_reason="tool_calls" if "tool_calls" in delta else "stop",
        ),
    ).raw)["interactions"][0] for index, delta in enumerate(deltas)]
    ids = case.replay.control.plan_model_calls(session, thread, interactions)
    request_id = f"mcp-plugin-execute-{phase}"
    response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "发现 probe，并发调用 success 和 error，读取进度、结构化与媒体回执后结束。"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }), headers={"X-Request-ID": request_id})
    response.raise_for_status()
    assert response.headers["X-Request-ID"] == request_id
    assert response.json()["request_id"] == request_id
    admission = response.json()["data"]
    # 原始流在 Turn 结算后会回收，必须在活动期采样，不能结算后再读历史。
    events: list[dict] = []
    async with asyncio.timeout(120):
        while True:
            status = await client.get(f"/api/v1/jobs/{admission['job_id']}")
            status.raise_for_status()
            job = status.json()["data"]
            if job["status"] in {"completed", "succeeded"}:
                break
            if job["status"] in {"failed", "cancelled", "timed_out"}:
                raise AssertionError(f"MCP plugin Job failed: {job}")
            activity = await client.get(
                f"/api/v1/sessions/{session}/turns/{admission['turn_id']}/message-stream/events"
            )
            if activity.is_success:
                events = activity.json()["data"]
            elif activity.status_code not in {410, 503}:
                activity.raise_for_status()
            await asyncio.sleep(0.05)
    progress = [event["payload"]["detail"] for event in events
                if event["type"] == "activity.updated" and "progress" in event["payload"].get("detail", {})]
    assert [(detail["progress"], detail["total"]) for detail in progress] == [(1, 2), (2, 2)]
    records = [json.loads((case.replay.artifacts / f"{call_id}.json").read_text(encoding="utf-8")) for call_id in ids]
    if team_name is not None:
        assert any(team_name in message["content"] and "团队工具通过 search_tools 发现" in message["content"]
                   for message in records[0]["request"]["messages"]
                   if message.get("role") == "user" and isinstance(message.get("content"), str))
    if load_skill:
        loaded = next(message for message in records[1]["request"]["messages"]
            if message.get("role") == "tool" and message.get("tool_call_id") == f"mcp-plugin-{phase}-skill")
        result = json.loads(loaded["content"])
        assert result["status"] == "loaded" and result["name"] == SKILL_NAME and result["error"] is None
        sources = [parse_root_section(message["content"], tag="context_sources") for message in records[1]["request"]["messages"]
            if message.get("role") == "user" and isinstance(message.get("content"), str)
            and message["content"].startswith('<context_sources ')]
        assert any(source["name"] == SKILL_NAME and source["body"].strip() == "Frozen probe instructions."
            for envelope in sources for source in envelope["sources"])
    messages = records[-1]["request"]["messages"]
    for call in tool_calls[1:]:
        result = next(message for message in messages
                      if message.get("role") == "tool" and message.get("tool_call_id") == call["id"])
        assert "完整协议回执" in json.dumps(result, ensure_ascii=False)
        assert "https://example.invalid/report" in json.dumps(result)
        assert phase in json.dumps(result)
    media = messages[-1]
    assert media["role"] == "user"
    assert [block["type"] for block in media["content"]] == ["text", "image_url", "input_audio"] * 2
    for offset, call in zip((0, 3), tool_calls[1:], strict=True):
        assert call["id"] in media["content"][offset]["text"]
        assert media["content"][offset + 1]["image_url"]["url"] == f"data:image/png;base64,{RESULT_IMAGE_BASE64}"
        assert media["content"][offset + 2]["input_audio"] == {"data": RESULT_AUDIO_BASE64, "format": "wav"}
    with RolloutCheckpointSaver(case.workspace_root / ".bkyd/sessions") as cold:
        index_path = cold._storage.storage.index_path(session, thread_id=thread)
        assert index_path.is_file() and index_path.is_relative_to(case.workspace_root / ".bkyd")
        if load_skill:
            skill_catalog = cold.load_tool_call_skill_catalog(session, thread_id=thread,
                tool_call_id=f"mcp-plugin-{phase}-skill", model_call_id=ids[0], skill_name=SKILL_NAME)
            skill = skill_catalog.entries[SKILL_NAME]
            assert skill.body.strip() == "Frozen probe instructions."
            assert skill.plugin is not None and skill.plugin.workspace_id == case.workspace_id
            assert skill.plugin.package_id == "backyard.mcp-stdio" and skill.plugin.package_version == case.package_version
        items = cold._storage.storage.read_items(session, thread)
        for mode, call in zip(("success", "error"), tool_calls[1:], strict=True):
            matching = [item for item in items if item.semantic_kind == "tool_result"
                        and item.tool_call_id is not None and item.tool_call_id.endswith(call["id"])]
            assert matching
            for item in matching:
                assert isinstance(item.payload, dict)
                assert item.payload["tool_outcome"] == ("success" if mode == "success" else "failure")
                assert item.payload["artifact"] == {"structured_content": {"receipt": {
                    "name": "probe", "arguments": {"result_mode": mode, "phase": phase,
                        **({"call_mode": "progress"} if mode == "success" else {})},
                }}}
                assert item.projection_identity is not None
                assert item.projection_identity.model_call_id == records[1]["identity"]["model_call_id"]
    return records


async def _assert_tool_skill_source(case: McpPluginCase, records: list[dict], *, phase: str,
                                   source: dict[str, object] | None) -> None:
    identity = records[1]["identity"]
    session, thread = identity["session_id"], identity["thread_id"]
    client = case.client
    search_call_id = f"mcp-plugin-{phase}-0"
    search_result = next(message for message in records[1]["request"]["messages"]
        if message.get("role") == "tool" and message.get("tool_call_id") == search_call_id)
    discovered, = json.loads(search_result["content"])["results"]
    association, = discovered["skill_associations"]
    assert association["skill_name"] == SKILL_NAME
    assert association["status"] == ("available" if source else "unavailable")
    if source:
        assert association["tool_source"] == source
        assert discovered["skill_names"] == [SKILL_NAME]
    else:
        assert association["reason"] == "plugin-service-source-unverified"
        assert discovered["skill_names"] == []
    traces = await client.get(f"/api/v1/sessions/{session}/traces")
    traces.raise_for_status()
    tool_events = [item for item in traces.json()["data"]["items"]
        if item["type"] in {"tool_call_start", "tool_call_end"}
        and get_trace_payload(item).get("tool_name") == "mcp__probe__probe"]
    assert len(tool_events) == 4
    assert all(item["skill_names"] == ([SKILL_NAME] if source else []) for item in tool_events)
    with RolloutCheckpointSaver(case.workspace_root / ".bkyd/sessions") as cold:
        frozen = cold.load_tool_call_extension_catalog(session, thread_id=thread,
            tool_call_id=f"mcp-plugin-{phase}-1", model_call_id=identity["model_call_id"])
        definition, = (item for item in frozen.definitions if item.metadata.tool_id == "mcp__probe__probe")
        frozen_association, = definition.skill_associations
        assert frozen_association.to_dict() == association
