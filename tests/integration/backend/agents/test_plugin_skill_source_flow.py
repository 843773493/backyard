"""真实安装、配置 owner、认证来源及模型入口验证插件 Skill 的单链路。"""

from __future__ import annotations

import asyncio
import json
import time
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

import commentjson
import httpx
import pytest

from app.core.text_diff import apply_source_unified_diff
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.e2e_control.harness import E2ETestControlHarness
from tests.support.mcp.approvals import (
    read_approvals as read_approvals,  # noqa: PLC0414 - 原 Job 审批入口
)
from tests.support.model_stream.config import model_stream_replay
from tests.support.model_stream.debug_tool_calls import _tool_call
from tests.support.plugin_package import (
    install_plugin_async,
    native_plugin_target,
    plugin_uninstall_payload,
)
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    start_gateway_process,
    wait_for_gateway_json,
)
from tests.support.skill_sources.plugin_source import (
    BODIES,
    NAME,
    PACKAGE,
    PLUGIN,
    _archive,
    _bind,
    _data,
    _published,
)
from tests.support.trace import get_trace_payload
from tests.support.workspace_plugin_probe import HOOK_PLUGIN
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)

MODEL = "plugin-skill-model"
ENDPOINT = "https://provider.invalid/v1"


@dataclass
class ModelCase:
    control: E2ETestControlHarness
    environment: dict[str, str]
    artifacts: Path
    calls: list[str] = field(default_factory=list)

    def plan(self, session_id: str, thread_id: str, *, load: bool, tool_id: str | None = None,
             mode: Literal["snapshot", "tracked", "untrack"] = "snapshot",
             skill_call_id: str = "call_plugin_skill", batch: list[dict[str, object]] | None = None) -> list[str]:
        replies: list[tuple[dict[str, object], str]] = [({"role": "assistant", "content": "PLUGIN_SKILL_OK"}, "stop")]
        if batch:
            replies.insert(0, ({"role": "assistant", "tool_calls": [{"index": i, **call} for i, call in enumerate(batch)]}, "tool_calls"))
        if tool_id is not None:
            replies.insert(0, ({"role": "assistant", "tool_calls": [{
                "index": 0, "id": "call_plugin_tool", "type": "function",
                "function": {"name": "invoke_extension_tool", "arguments": json.dumps({
                    "tool_name": tool_id, "arguments": {},
                })},
            }]}, "tool_calls"))
        if load:
            replies.insert(0, ({"role": "assistant", "tool_calls": [{
                "index": 0, "id": skill_call_id, "type": "function",
                "function": {"name": "skill_load", "arguments": json.dumps({
                    "name": NAME, **({"mode": mode} if mode != "snapshot" else {}),
                })},
            }]}, "tool_calls"))
        interactions = [cast(list[dict[str, object]], build_cassette(
            asset_id="plugin-skill-response", model=MODEL, url=f"{ENDPOINT}/chat/completions",
            frames=chat_completion_frames(response_id="chatcmpl-plugin-skill", model=MODEL,
                                          deltas=(delta,), finish_reason=reason),
        ).raw["interactions"])[0] for delta, reason in replies]
        calls = self.control.plan_model_calls(session_id, thread_id, interactions)
        self.calls.extend(calls)
        return calls

    def request(self, call_id: str) -> dict:
        return json.loads((self.artifacts / f"{call_id}.json").read_text())["request"]

    def request_text(self, call_id: str) -> str:
        return json.dumps(self.request(call_id), ensure_ascii=False)

    def skill_receipt(self, call_id: str, tool_call_id: str = "call_plugin_skill") -> dict:
        messages = self.request(call_id)["messages"]
        result, = [message for message in messages if message.get("role") == "tool"
                   and message.get("tool_call_id") == tool_call_id]
        return json.loads(result["content"])["result"]


@pytest.fixture
def plugin_model(request: pytest.FixtureRequest) -> Iterator[ModelCase]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with model_stream_replay(context.artifacts_dir,
        runtime_root=context.runtime_root_for_node(request.node.nodeid), business_assertion="plugin-skill-source-flow",
    ) as replay:
        yield ModelCase(replay.control, replay.environment, replay.artifacts)


def _configure_model(path: Path, gateway_url: str, *, confirm_write: bool = False) -> None:
    config = commentjson.loads(path.read_text())
    workspace_settings = config["settings"]["workspace"]
    workspace_settings["llm"]["providers"] = {
        "plugin-skill": {
            "config_ref": "#/profiles/provider.plugin-skill",
            "models": {"default": {"model": MODEL, "config_ref": "context:provider/plugin-skill"}},
        }
    }
    config["profiles"]["provider.plugin-skill"] = {
        "extends": "context:workspace",
        "settings": {"model_options": {
                "endpoint": ENDPOINT,
                "api_key": "",
                "custom_llm_provider": "openai",
                "api_mode": {
                    "protocol": "chat_completions",
                    "model_info": {
                        "supports_function_calling": True,
                        "supports_reasoning": False,
                    },
                    "supports_reasoning": {"reasoning_content": False},
                },
            },
        }}
    workspace_settings["llm"]["model_plans"] = {"default": {
        "name": "默认方案", "primary": {"provider_id": "plugin-skill", "model_id": "default"}, "fallbacks": [],
    }}
    if confirm_write:
        workspace_settings["agents"]["default"]["tools"]["confirmation_required"] = ["write_file"]
    workspace_settings["agents"]["default"]["tools"]["custom"] = [{"tool_id": "test_tool_2", "skills": [NAME]}]
    workspace_settings.setdefault("runtime", {}).setdefault("gateway", {})["connection"] = {
        "url": gateway_url, "timeout_seconds": 5,
    }
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")


async def _wait_workspace(gateway: GatewayProcess, workspace: Path) -> str:
    workspace_id = json.loads((workspace / ".bkyd/workspace-identity.json").read_text())["workspace_id"]
    await asyncio.to_thread(
        wait_for_gateway_json, f"http://127.0.0.1:{gateway.port}/api/v1/workspace",
        LOCAL_TOKEN_HEADERS["X-Local-Token"], gateway.process,
        lambda response: isinstance(response.get("data"), dict) and response["data"].get("workspace_id") == workspace_id,
        timeout_seconds=60,
    )
    return workspace_id


async def _session(client: httpx.AsyncClient, workspace_id: str) -> tuple[str, str]:
    headers = {"X-Backyard-Workspace-Id": workspace_id}
    session = await _data(await client.post("/api/v1/sessions", headers=headers, json={"title": "Plugin Skill source"}))
    session_id = session["session_id"]
    thread = await _data(await client.get(f"/api/v1/sessions/{session_id}/main-thread", headers=headers))
    return session_id, thread["thread_id"]


async def _send(client: httpx.AsyncClient, workspace_id: str, session_id: str) -> str:
    accepted = await _data(await client.post(f"/api/v1/sessions/{session_id}/messages",
        headers={"X-Backyard-Workspace-Id": workspace_id}, json=with_message_run_operation_id({
            "message": {"content": "加载插件说明"}, "run": {"mode": "single_agent", "agent_id": "default"},
        })))
    return accepted["job_id"]


async def _completed(client: httpx.AsyncClient, workspace_id: str, job_id: str,
                     *, failed: bool = False) -> dict:
    async with asyncio.timeout(40):
        while True:
            job = await _data(await client.get(f"/api/v1/jobs/{job_id}", headers={"X-Backyard-Workspace-Id": workspace_id}))
            if job["status"] in {"completed", "succeeded", "failed", "cancelled", "timed_out"}:
                assert job["status"] in ({"failed"} if failed else {"completed", "succeeded"}), job
                return job
            await asyncio.sleep(0.05)


async def test_plugin_skill_install_binding_navigation_frozen_call_and_uninstall(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
    integration_workspace_config_path: str, plugin_model: ModelCase,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path))
    artifacts, workspace = context.artifacts_dir, Path(integration_workspace_root_path)
    port = integration_ports_for_file(Path(request.node.path)).port(15)
    base_url = f"http://127.0.0.1:{port}"
    _configure_model(Path(integration_workspace_config_path), base_url)
    second = prepare_default_test_workspace(workspace_root=workspace / "second-project",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace", fresh_identity=True)
    install_test_workspace_config(workspace_root=second, config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc")
    _configure_model(second / ".bkyd/workspace.jsonc", base_url)
    gateway = start_gateway_process(workspace_root=workspace, default_backend_url=None, port=port,
        backyard_home=context.backyard_home_for_node(request.node.nodeid), artifacts_dir=artifacts / "gateway",
        asgi_app="tests.support.e2e_control.gateway_app:app", extra_env=plugin_model.environment)
    try:
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=75, trust_env=False) as client:
            gateway_id = (await _data(await client.get("/api/gateway/health")))["gateway_id"]
            workspace_id = await _wait_workspace(gateway, workspace)
            managed = await _data(await client.post("/api/gateway/managed-workspaces", json={
                "root_path": str(second), "name": "Plugin Skill second", "create_directory": False,
            }))
            second_id = next(item["workspace_id"] for item in managed["items"] if item["name"] == "Plugin Skill second")
            documents = {}
            for version in BODIES:
                archive = artifacts / f"skill-{version}.zip"
                documents[version] = _archive(archive, version)
                await install_plugin_async(
                    lambda path, payload: client.post(path, json=payload),
                    gateway_id=gateway_id,
                    path=str(archive.resolve()),
                )
            await _published(client, gateway_id, workspace_id, None)
            await _bind(client, gateway_id, workspace_id, "1.0.0")
            first = await _published(client, gateway_id, workspace_id, "1.0.0")
            entry, = [entry for entry in first["entries"] if entry.get("plugin")]
            assert entry["content"] == documents["1.0.0"]
            assert entry["plugin"]["workspace_id"] == workspace_id
            assert str(context.backyard_home_for_node(request.node.nodeid)) not in json.dumps(first)
            await _published(client, gateway_id, second_id, None)
            source_path = f"/api/gateway/skill-sources/{gateway_id}/workspaces/{workspace_id}/navigation"
            sibling_path = source_path.replace(workspace_id, second_id)
            assert (await client.post(sibling_path, json={"uri": entry["display_uri"], "operation": "read"})).status_code == 404
            root_uri = entry["display_uri"].removesuffix("/SKILL.md")
            timings = []
            for operation, extra in (("read", {}), ("list", {}), ("search", {"query": "REFERENCE", "search_mode": "content"})):
                started = time.monotonic()
                nav = await _data(await client.post(source_path, json={
                    "uri": entry["display_uri"] if operation == "read" else root_uri, "operation": operation, **extra,
                }))
                timings.append({"operation": operation, "elapsed_ms": (time.monotonic() - started) * 1000})
                if operation == "read":
                    assert nav["content"] == documents["1.0.0"]
                elif operation == "list":
                    assert {item["uri"].rsplit("/", 1)[1] for item in nav["entries"]} == {"SKILL.md", "reference.txt"}
                else:
                    assert nav["matches"][0]["text"] == "REFERENCE_1.0.0"
            status = await _data(await client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id}))
            slot, = [item for item in status["plugins"] if item["binding"]["plugin_id"] == PLUGIN]
            assert slot["declarative"] and slot["instance"] is None and slot["binding"]["enabled"]
            session_id, thread_id = await _session(client, workspace_id)
            calls = plugin_model.plan(session_id, thread_id, load=True, tool_id="test_tool_2")
            plugin_model.control.arm(calls[0], "model.response_ready")
            job_id = await _send(client, workspace_id, session_id)
            try:
                await asyncio.to_thread(plugin_model.control.acknowledged, calls[0], "model.response_ready")
                await _bind(client, gateway_id, workspace_id, "2.0.0")
                updated = await _published(client, gateway_id, workspace_id, "2.0.0")
                assert updated["revision"] != first["revision"]
            finally:
                plugin_model.control.release(calls[0], "model.response_ready")
            await _completed(client, workspace_id, job_id)
            assert "Plugin source description" in plugin_model.request_text(calls[0])
            assert BODIES["1.0.0"].strip() in plugin_model.request_text(calls[1])
            assert BODIES["2.0.0"].strip() not in plugin_model.request_text(calls[1])
            traces = await _data(await client.get(f"/api/v1/sessions/{session_id}/traces",
                headers={"X-Backyard-Workspace-Id": workspace_id}))
            tool_events = [item for item in traces["items"] if item["type"] in {"tool_call_start", "tool_call_end"}
                and get_trace_payload(item).get("tool_name") == "test_tool_2"]
            assert [item["type"] for item in tool_events] == ["tool_call_start", "tool_call_end"]
            assert all(item["skill_names"] == [NAME] for item in tool_events)
            assert json.loads(get_trace_payload(tool_events[-1])["result"]) == {"status": "success", "result": "4568"}
            # 原调用缺少工具时，由原信封返回错误，归因读取不能抢先中止执行流。
            unknown_session, unknown_thread = await _session(client, workspace_id)
            plugin_model.plan(unknown_session, unknown_thread, load=False, tool_id="unknown_plugin_tool")
            await _completed(client, workspace_id, await _send(client, workspace_id, unknown_session))
            unknown_traces = await _data(await client.get(f"/api/v1/sessions/{unknown_session}/traces",
                headers={"X-Backyard-Workspace-Id": workspace_id}))
            unknown_end, = [get_trace_payload(item) for item in unknown_traces["items"]
                if item["type"] == "tool_call_end" and get_trace_payload(item).get("tool_name") == "unknown_plugin_tool"]
            assert unknown_end["status"] == "error"
            new_session, new_thread = await _session(client, workspace_id)
            new_calls = plugin_model.plan(new_session, new_thread, load=True)
            await _completed(client, workspace_id, await _send(client, workspace_id, new_session))
            assert BODIES["2.0.0"].strip() in plugin_model.request_text(new_calls[1])
            await _bind(client, gateway_id, second_id, "1.0.0")
            sibling = await _published(client, gateway_id, second_id, "1.0.0")
            assert sibling["entries"][0]["display_uri"] != entry["display_uri"]
            await _bind(client, gateway_id, workspace_id, "2.0.0", enabled=False)
            await _published(client, gateway_id, workspace_id, None)
            current_entry = next(item for item in updated["entries"] if item.get("plugin"))
            assert (await client.post(source_path, json={"uri": current_entry["display_uri"], "operation": "read"})).status_code == 404
            inventory = await _data(await client.post("/api/gateway/service-plugins/inventory",
                json={"gateway_id": gateway_id}))
            uninstall = plugin_uninstall_payload(inventory, package_id=PACKAGE, package_version="2.0.0")
            blocked = await client.post("/api/gateway/service-plugins/uninstall", json={
                **uninstall,
            })
            assert blocked.status_code == 409 and "configuration" in blocked.text
            await _bind(client, gateway_id, workspace_id, None)
            uninstall = plugin_uninstall_payload(inventory, package_id=PACKAGE, package_version="2.0.0")
            await _data(await client.post("/api/gateway/service-plugins/uninstall", json=uninstall))
            retained_calls = plugin_model.plan(new_session, new_thread, load=False)
            await _completed(client, workspace_id, await _send(client, workspace_id, new_session))
            assert BODIES["2.0.0"].strip() in plugin_model.request_text(retained_calls[0])
            # 通过产品生成的原调用冷读封存来源；不依赖已卸载包或当前目录。
            cold = RolloutCheckpointSaver(workspace / ".bkyd/sessions")
            restored = cold.load_tool_call_skill_catalog(new_session, thread_id=new_thread,
                tool_call_id="call_plugin_skill", model_call_id=new_calls[0], skill_name=NAME)
            tool_catalog = cold.load_tool_call_extension_catalog(session_id, thread_id=thread_id,
                tool_call_id="call_plugin_tool", model_call_id=calls[1])
            tool_definition, = (item for item in tool_catalog.definitions if item.metadata.tool_id == "test_tool_2")
            association, = tool_definition.skill_associations
            assert association.status == "available" and association.skill_name == NAME
            assert association.entry_identity == entry["entry_identity"]
            assert association.display_uri == entry["display_uri"]
            frozen = restored.entries[NAME]
            assert frozen.body == BODIES["2.0.0"]
            assert frozen.plugin is not None and frozen.plugin.package_version == "2.0.0"
            assert frozen.plugin.package_id == PACKAGE and frozen.plugin.contribution_id == "guide"
            assert frozen.plugin.workspace_id == workspace_id
            (artifacts / "skill-navigation-timings.json").write_text(json.dumps(timings, indent=2) + "\n")
    finally:
        close_gateway_process(gateway)


def _plugin_project(context: TestRunContext, root: Path, *, confirm_write: bool = False) -> tuple[Path, int, str]:
    workspace = prepare_default_test_workspace(
        workspace_root=root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace", fresh_identity=True,
    )
    configuration = install_test_workspace_config(
        workspace_root=workspace, config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    port = integration_ports_for_file(context.test_file).port(15)
    base_url = f"http://127.0.0.1:{port}"
    _configure_model(configuration, base_url, confirm_write=confirm_write)
    return workspace, port, base_url


async def test_plugin_skill_tracked_version_switch_untrack_and_cold_uninstalled_history(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
    plugin_model: ModelCase,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path))
    artifacts = context.artifacts_dir
    workspace, port, base_url = _plugin_project(context, Path(integration_workspace_root_path) / "tracked-project")
    home = context.backyard_home_for_node(request.node.nodeid)

    def start(label: str):
        return start_gateway_process(
            workspace_root=workspace, default_backend_url=None, port=port, backyard_home=home,
            artifacts_dir=artifacts / label, asgi_app="tests.support.e2e_control.gateway_app:app",
            extra_env=plugin_model.environment,
        )

    gateway = start("gateway-first")
    try:
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=75, trust_env=False) as client:
            gateway_id = (await _data(await client.get("/api/gateway/health")))["gateway_id"]
            workspace_id = await _wait_workspace(gateway, workspace)
            archive = artifacts / "tracked-v1.zip"
            _archive(archive, "1.0.0")
            await install_plugin_async(lambda path, payload: client.post(path, json=payload),
                                       gateway_id=gateway_id, path=str(archive.resolve()))
            await _bind(client, gateway_id, workspace_id, "1.0.0")
            first = await _published(client, gateway_id, workspace_id, "1.0.0")
            old_entry, = [entry for entry in first["entries"] if entry.get("plugin")]
            session_id, thread_id = await _session(client, workspace_id)
            old_calls = plugin_model.plan(session_id, thread_id, load=True, mode="tracked")
            await _completed(client, workspace_id, await _send(client, workspace_id, session_id))
            old_receipt = plugin_model.skill_receipt(old_calls[1])
            assert old_receipt["tracked"] is True and old_receipt["display_uri"] == old_entry["display_uri"]
            cold_request = plugin_model.request_text(old_calls[0])
            assert cold_request.count("Available skills:") == 1
            assert "Plugin source description" in cold_request
            assert "匹配后调用" not in cold_request
            assert "do not reload it just because a new turn starts" in cold_request
            assert BODIES["1.0.0"].strip() not in cold_request
            assert BODIES["1.0.0"].strip() in plugin_model.request_text(old_calls[1])

            # 安装新包仅增加库存，不改变原绑定及追踪来源。
            archive = artifacts / "tracked-v2.zip"
            _archive(archive, "2.0.0")
            await install_plugin_async(lambda path, payload: client.post(path, json=payload),
                                       gateway_id=gateway_id, path=str(archive.resolve()))
            assert await _published(client, gateway_id, workspace_id, "1.0.0") == first
            retained = plugin_model.plan(session_id, thread_id, load=False)
            await _completed(client, workspace_id, await _send(client, workspace_id, session_id))
            warm_request = plugin_model.request_text(retained[0])
            # 不再发起 Skill 调用也能沿封存前缀复用已生效正文；不追加第二份。
            assert warm_request.count(BODIES["1.0.0"].strip()) == 1
            assert BODIES["2.0.0"].strip() not in warm_request

            await _bind(client, gateway_id, workspace_id, "2.0.0")
            second = await _published(client, gateway_id, workspace_id, "2.0.0")
            new_entry, = [entry for entry in second["entries"] if entry.get("plugin")]
            assert new_entry["entry_identity"] == old_entry["entry_identity"]
            assert new_entry["display_uri"] == old_entry["display_uri"]
            switched, = plugin_model.plan(session_id, thread_id, load=False)
            await _completed(client, workspace_id, await _send(client, workspace_id, session_id))
            updates = [block for msg in plugin_model.request(switched)["messages"]
                       if isinstance(msg["content"], str) and msg["content"].startswith("<context_sources")
                       for block in parse_source_blocks(msg["content"])
                       if block.source_kind == "skill" and block.name == NAME]
            original, change = updates
            assert original.body == BODIES["1.0.0"] and change.representation == "unified_diff"
            assert apply_source_unified_diff(original.body, change.body) == BODIES["2.0.0"]
            untrack = await _data(await client.post(
                f"/api/v1/sessions/{session_id}/threads/{thread_id}/skills/untrack",
                headers={"X-Backyard-Workspace-Id": workspace_id}, json={"name": NAME},
            ))
            assert untrack["status"] == "loaded" and untrack["tracked"] is False and untrack["error"] is None
            assert untrack["revision"] != old_receipt["revision"]

            new_calls = plugin_model.plan(session_id, thread_id, load=True, mode="tracked",
                                          skill_call_id="call_plugin_skill_v2")
            await _completed(client, workspace_id, await _send(client, workspace_id, session_id))
            new_receipt = plugin_model.skill_receipt(new_calls[1], "call_plugin_skill_v2")
            assert new_receipt["tracked"] is True and new_receipt["display_uri"] == new_entry["display_uri"]
            assert BODIES["2.0.0"].strip() in plugin_model.request_text(new_calls[1])
            untrack_calls = plugin_model.plan(session_id, thread_id, load=True, mode="untrack",
                                              skill_call_id="call_plugin_skill_untrack")
            await _completed(client, workspace_id, await _send(client, workspace_id, session_id))
            frozen_receipt = plugin_model.skill_receipt(untrack_calls[1], "call_plugin_skill_untrack")
            assert frozen_receipt["tracked"] is False and frozen_receipt["append_status"] == "none"
            assert frozen_receipt["revision"] == new_receipt["revision"]
            assert BODIES["2.0.0"].strip() in plugin_model.request_text(untrack_calls[1])

            async def read_context_markers() -> tuple[list[dict], list[list[dict]]]:
                headers = {"X-Backyard-Workspace-Id": workspace_id}
                path = f"/api/v1/sessions/{session_id}/threads/{thread_id}"
                history = await _data(await client.post(f"{path}/history", headers=headers,
                    json={"direction": "tail", "turns": 20, "include": ["metadata"]}))
                assert history["has_before"] is False
                markers = [part for turn in history["items"] for part in turn["response_items"]
                    if part["kind"] == "context_notice"]
                assert markers and all(not marker.get("context_cursor") for marker in markers)
                contents = [(await _data(await client.post(f"{path}/items/inspect", headers=headers,
                    json={"operation": "content", "content_ref": marker["context_content_ref"]})))["contents"]
                    for marker in markers]
                return markers, contents

            frozen_markers = await read_context_markers()
            assert any(marker["context_source_id"].startswith("skill:") for marker in frozen_markers[0])
            for body in BODIES.values():
                assert body.strip() in json.dumps(frozen_markers[1], ensure_ascii=False)
            await _bind(client, gateway_id, workspace_id, None)
            await _published(client, gateway_id, workspace_id, None)
            for version in BODIES:
                inventory = await _data(await client.post("/api/gateway/service-plugins/inventory",
                    json={"gateway_id": gateway_id}))
                uninstall = plugin_uninstall_payload(inventory, package_id=PACKAGE, package_version=version)
                await _data(await client.post("/api/gateway/service-plugins/uninstall", json=uninstall))
                assert not (home / "plugins/packages" / PACKAGE / version).exists()

        close_gateway_process(gateway)
        gateway = start("gateway-restarted")
        await _wait_workspace(gateway, workspace)
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=75, trust_env=False) as client:
            assert await read_context_markers() == frozen_markers
            retained = plugin_model.plan(session_id, thread_id, load=False)
            await _completed(client, workspace_id, await _send(client, workspace_id, session_id))
            assert BODIES["2.0.0"].strip() in plugin_model.request_text(retained[0])
            cold = RolloutCheckpointSaver(workspace / ".bkyd/sessions")
            for version, calls, tool_call_id in (("1.0.0", old_calls, "call_plugin_skill"),
                                                ("2.0.0", new_calls, "call_plugin_skill_v2")):
                frozen = cold.load_tool_call_skill_catalog(
                    session_id, thread_id=thread_id, tool_call_id=tool_call_id,
                    model_call_id=calls[0], skill_name=NAME,
                ).entries[NAME]
                assert frozen.body == BODIES[version]
                assert frozen.plugin is not None and frozen.plugin.package_version == version
            (artifacts / "tracked-version-lifecycle.json").write_text(json.dumps({
                "gateway_id": gateway_id, "workspace_id": workspace_id, "session_id": session_id,
                "thread_id": thread_id, "original": old_receipt, "replacement": new_receipt,
                "tracked_switch": switched, "untrack": frozen_receipt,
                "cold_model_call_id": retained[0], "uninstalled_versions": list(BODIES),
            }, ensure_ascii=False, indent=2) + "\n")
    finally:
        close_gateway_process(gateway)


@pytest.mark.parametrize("confirm_write", [False, True], ids=["default", "explicit"])
async def test_setup_skill_and_plugin_check_follow_original_approval_policy(
    request: pytest.FixtureRequest, integration_workspace_root_path: str, plugin_model: ModelCase,
    read_approvals, confirm_write: bool,
) -> None:
    """真实插件检查、配置 Skill 和异步留言。仅模型回复由固定协议帧驱动。"""
    context = TestRunContext.from_test_file(Path(request.node.path))
    workspace, port, url = _plugin_project(
        context, Path(integration_workspace_root_path) / f"hook-{confirm_write}", confirm_write=confirm_write,
    )
    version = "1.0.0"
    hooks = [{"id": name, "service_id": "checks", "version": 1, "event": "tool.before",
              "purpose": "检查写入", "tool_ids": ["write_file"]}
             for name in (["allow"] if confirm_write else ["allow", "deny", "wait", "timeout"])]
    archive = context.artifacts_dir / "setup-hook.zip"
    guide = "PLUGIN_SETUP_PROOF 请等待用户确认后再继续配置。"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("plugin.jsonc", json.dumps({
            "package_id": PACKAGE, "version": version, "name": "Plugin setup", "target": native_plugin_target("python"),
            "plugins": [{"id": PLUGIN, "name": "Plugin setup", "instance_scope": "workspace", "runtime": "python",
                "entrypoint": ["entry.py"], "management_protocol_version": 1,
                "requires": [{"extension_point": key, "version": 1} for key in ("services", "hooks", "skills", "presentation")],
                "contributes": {"services": [{"service_id": "checks", "service_type": "hook", "protocol": "http"}],
                                "hooks": hooks, "skills": [{"id": "guide", "path": "guide"}],
                                "presentation": {"setup_skill_id": "guide"}}}],
        }))
        package.writestr("entry.py", HOOK_PLUGIN)
        package.writestr("guide/SKILL.md", f"---\nname: {NAME}\ndescription: Plugin setup\n---\n{guide}\n")
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=None, port=port,
        backyard_home=context.backyard_home_for_node(request.node.nodeid), artifacts_dir=context.artifacts_dir / "gateway",
        asgi_app="tests.support.e2e_control.gateway_app:app", extra_env=plugin_model.environment,
    )
    try:
        async with httpx.AsyncClient(base_url=url, headers=LOCAL_TOKEN_HEADERS, timeout=75, trust_env=False) as client:
            gateway_id = (await _data(await client.get("/api/gateway/health")))["gateway_id"]
            workspace_id = await _wait_workspace(gateway, workspace)
            receipt = await install_plugin_async(lambda path, payload: client.post(path, json=payload),
                                                 gateway_id=gateway_id, path=str(archive.resolve()))
            await _bind(client, gateway_id, workspace_id, version)
            # 配置绑定不唤醒休眠中的工作区进程。先经真实 Thread 准入取得插件服务。
            wake_session, wake_thread = await _session(client, workspace_id)
            plugin_model.plan(wake_session, wake_thread, load=False)
            await _completed(client, workspace_id, await _send(client, workspace_id, wake_session))
            await _published(client, gateway_id, workspace_id, version)
            identity = {"package_id": PACKAGE, "plugin_id": PLUGIN, "package_version": version,
                        "package_digest": receipt.artifact.digest.removeprefix("sha256:")}
            async with asyncio.timeout(30):
                while True:
                    status = await _data(await client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id}))
                    if any(row["binding"]["package_id"] == PACKAGE and row["state"] == "ready" for row in status["plugins"]):
                        break
                    await asyncio.sleep(0.1)
            client.headers["X-Backyard-Workspace-Id"] = workspace_id
            skill = await _data(await client.post("/api/v1/resources/composer-skills/setup",
                json={**identity, "workspace_id": workspace_id, "contribution_id": "guide"}))
            for hook in hooks:
                grant = {**identity, "hook": hook}
                await _data(await client.post("/api/v1/plugin-hooks", json={**grant, "state": "enabled"}))
                mode = hook["id"]
                session, thread = await _session(client, workspace_id)
                target = workspace / f"{mode}.txt"
                rejected = workspace / "rejected.txt"
                batch = [_tool_call(call_index=0, name="write_file", arguments={"file_path": target.name, "content": mode}),
                         _tool_call(call_index=1, name="ask_user_async", arguments={"markdown": "请登录后继续配置。"})]
                if confirm_write:
                    batch.append(_tool_call(call_index=2, name="write_file",
                                            arguments={"file_path": rejected.name, "content": "不要写入"}))
                first, following = plugin_model.plan(session, thread, load=False, batch=batch)
                accepted = await _data(await client.post(f"/api/v1/sessions/{session}/messages",
                    json=with_message_run_operation_id({
                        "message": {"content": "使用配置引导", "skill_selection": {"skill_refs": [skill["id"]]}},
                        "run": {"mode": "single_agent", "agent_id": "default"},
                    })))
                job = accepted["job_id"]
                if confirm_write:
                    approval, = await read_approvals(client, job)
                    assert [item["tool_call_id"] for item in approval["actions"]] == [batch[0]["id"], batch[2]["id"]]
                    assert not target.exists() and not rejected.exists()
                    await _data(await client.post(f"/api/v1/jobs/{job}/approvals", json={
                        "command_id": "confirm-write", "checkpoint_id": approval["checkpoint_id"],
                        "responses": [{"approval_id": approval["approval_id"], "decisions": [
                            {"tool_call_id": batch[0]["id"], "type": "approve"},
                            {"tool_call_id": batch[2]["id"], "type": "reject", "message": "用户拒绝第二次写入"},
                        ]}],
                    }))
                await _completed(client, workspace_id, job)
                assert await _data(await client.get(f"/api/v1/jobs/{job}/approvals")) == []
                assert guide in plugin_model.request_text(first)
                messages = plugin_model.request(following)["messages"]
                results = [item for item in messages if item["role"] == "tool"]
                assert [item["tool_call_id"] for item in results] == [call["id"] for call in batch]
                assert json.loads(results[1]["content"])["result"]["status"] == "saved"
                assert not rejected.exists()
                if confirm_write:
                    assert "用户拒绝第二次写入" in results[2]["content"]
                if mode == "allow":
                    assert target.read_text() == mode
                else:
                    assert not target.exists()
                    assert {"deny": "策略禁止此次写入", "wait": "ValidationError", "timeout": "TimeoutError"}[mode] in results[0]["content"]
                await _data(await client.post("/api/v1/plugin-hooks", json={**grant, "state": "revoked"}))
            observed = await client.get(f"/api/gateway/service-plugins/{PACKAGE}/{PLUGIN}/services/checks/observed",
                params={"workspace_id": workspace_id, "package_version": version})
            assert [event["hook_id"] for event in observed.raise_for_status().json()] == [hook["id"] for hook in hooks]
    finally:
        close_gateway_process(gateway)
