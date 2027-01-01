"""真实 Workbench 设置链路：普通工具对照及手工 SSE 编排。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import commentjson
import httpx
import pytest
from backyard_process_runtime import bounded_command_args

from app.services.infrastructure.rollout_context.store import RolloutContextStore
from app.services.infrastructure.tool_output_store import read_program_calls
from tests.harness.python.run_context import TestRunContext
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend as chat_backend,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend_backyard_home as chat_backend_backyard_home,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_loop_web_assets as chat_loop_web_assets,  # noqa: PLC0414
)
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)


@pytest.fixture(scope="module", autouse=True)
def installed_source_chain(integration_workspace_config_path: str) -> None:
    # 通用测试配置直接继承内置层。此处显式走安装时的用户父链，才有权编辑共享来源。
    path = Path(integration_workspace_config_path)
    document = commentjson.loads(path.read_text(encoding="utf-8"))
    document["extends"] = "user:workspace_local"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


@pytest.fixture(scope="module")
def settings_plugin_package(prepared_developer_tools_package: Path, chat_backend_backyard_home: Path) -> Path:
    return seed_developer_tools_package(prepared_developer_tools_package, chat_backend_backyard_home)


@pytest.fixture
async def network_probe(scenario):
    if scenario != "network":
        yield {}
        return
    requests = []
    release = asyncio.Event()

    async def respond(reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            method, url, _ = request.split(b"\r\n", 1)[0].decode().split()
            requests.append([method, url])
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 502 Test proxy does not tunnel\r\nConnection: close\r\n\r\n")
            else:
                if url == "/old/start":
                    await asyncio.wait_for(release.wait(), 100)
                if url == "/resume":
                    release.set()
                body = b"verified proxy" if url.startswith("http://") else b"verified direct"
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
        except asyncio.IncompleteReadError as error:
            assert not error.partial
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        try:
            yield {"url": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", "requests": requests}
        finally:
            release.set()


@pytest.mark.parametrize("scenario", ["settings", "summary", "naming", "defaults", "actions", "network"])
@pytest.mark.parametrize(
    "chat_backend",
    [pytest.param({"assisted_settings": True, "naming_suggestion": True, "tool_continuation": True,
                   "asgi_app": "tests.support.e2e_control.derived_write_backend_app:app"}, id="manual-sse")],
    indirect=True,
    scope="module",
)
async def test_manual_sse_programmatic_settings_through_workbench(
    scenario: str, network_probe: dict,
    request: pytest.FixtureRequest,
    chat_backend: tuple[str, Path, object],
    chat_backend_backyard_home: Path,
    chat_loop_web_assets: Path,
    settings_plugin_package: Path,
) -> None:
    backend_url, workspace, replay = chat_backend
    if scenario == "actions":
        (workspace / "action-proof.txt").write_text("verified download", encoding="utf-8")
    test_file = Path(request.node.path)
    run = TestRunContext.from_test_file(test_file).prepare()
    ports = integration_ports_for_file(test_file)
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "需要真实 Chromium"
    gateway = start_gateway_process(
        workspace_root=workspace,
        default_backend_url=backend_url,
        port=ports.port(20),
        backyard_home=chat_backend_backyard_home,
        artifacts_dir=run.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
    )
    command = [
        *bounded_command_args(run.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "235", "--",
        "bun", "tests/integration/clients/web/programmatic_settings_sse.mjs",
    ]
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS, timeout=60) as client:
            owner = (await client.get("/api/gateway/workspaces")).json()["data"]["active_workspace"]
            await enable_developer_tools_plugins(
                client, gateway_id=owner["gateway_id"], workspace_id=owner["workspace_id"],
                package_version=settings_plugin_package.name, plugin_ids=("terminal", "browser") if scenario == "network" else ("terminal",),
            )
        with chromium_temporary_environment(run.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            completed = await asyncio.to_thread(
                subprocess.run,
                command,
                cwd=run.project_root,
                capture_output=True,
                text=True,
                timeout=250,
                check=False,
                env={
                    **os.environ,
                    **temporary,
                    **replay.environment,
                    "BACKYARD_ACTIVITY_SCENARIO": scenario,
                    "BACKYARD_TEST_NETWORK_URL": network_probe.get("url", ""),
                    "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                    "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                    "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
                    "BACKYARD_BROWSER_CDP_PORT": str(ports.port(22)),
                    "BACKYARD_BROWSER_ARTIFACT_ROOT": str(run.artifacts_dir),
                },
            )
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)

    backend_log_dir = workspace / ".bkyd" / "logs"
    for stream in ("stderr", "stdout"):
        source = backend_log_dir / f"basic-chat-tool-loop-browser-backend.{stream}.log"
        (run.artifacts_dir / f"backend.{stream}.raw").write_text(
            source.read_text(encoding="utf-8") if source.exists() else f"缺少后端 {stream} 日志: {source}\n",
            encoding="utf-8",
        )
    (run.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (run.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (run.artifacts_dir / "browser-process.json").write_text(
        json.dumps({"command": command, "exit_code": completed.returncode}, indent=2), encoding="utf-8",
    )
    if scenario == "network":
        (run.artifacts_dir / "network-probe.json").write_text(json.dumps(network_probe, indent=2), encoding="utf-8")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    evidence = json.loads((run.artifacts_dir / "browser-result.json").read_text(encoding="utf-8"))
    captures = [json.loads(path.read_text(encoding="utf-8")) for path in replay.artifacts.glob("*.json")]
    records = {
        record["identity"]["model_call_id"]: record["request"]
        for record in captures if record["identity"]["session_id"] in evidence["sessions"]
    }
    assert set(records) == set(evidence["planned"])
    if scenario in {"network", "settings"}:
        reads = evidence["reads"]
        assert reads["warm_count"] == 20
        assert len(reads["request_ids"]) == 21
        assert all(read_id and len(read_id) == 36 for read_id in reads["request_ids"])
        assert len(set(reads["request_ids"])) == 21
        assert len(reads["response_bytes"]) == 21 and min(reads["response_bytes"]) > 0
        # 浏览器开始取本机凭据到解析完整来源正文，保留每次请求及其计时。
        assert len(reads["samples"]) == 21 and max(reads["response_bytes"]) <= 512 * 1024
        assert reads["first"]["elapsed_ms"] <= 3000
        assert 0 <= reads["warm_p50_ms"] <= reads["warm_p95_ms"] <= 500
        assert reads["warm_p95_ms"] <= reads["warm_max_ms"] <= 1500
    if scenario == "network":
        assert evidence["controls"] >= 3
        assert evidence["settings"][0]["ms"] <= 3000
        assert evidence["settingsP95"] <= 500 and evidence["settingsMax"] <= 1500
        assert len(evidence["reopen"]) == 20
        target = network_probe["url"]
        methods = network_probe["requests"]
        assert any(method == "CONNECT" and url.endswith(":443") for method, url in methods), methods
        for path in ("/old/start", "/old/after", "/new", "/fetch", "/browser-direct", "/resume"):
            assert methods.count(["GET", path]) == 1, (path, methods)
        for path in ("/once", "/ptc", "/browser", "/shell"):
            assert methods.count(["GET", target + path]) == 1 and ["GET", path] not in methods, methods
        assert not any(url.endswith("/forbidden") or "/api/" in url or "/v1/chat" in url for _, url in methods)
        assert target not in json.dumps(records[evidence["planned"][2]])
        final = records[evidence["planned"][-1]]
        results = {m["tool_call_id"]: m["content"] for m in final["messages"] if m["role"] == "tool"}
        assert "/tooling/network" in results["find-routes"]
        assert target in results["read-routes"] and "tool_network" in results["read-routes"]
        assert "verified direct" in results["fetch"] and "verified proxy" in results["once"]
        assert "office" in results["ptc"] and "verified proxy" in results["ptc"]
        assert "offline" in results["bad"] and "web-fetch" in results["bad"]
        assert "offline" in results["ptc-bad"] and "web-fetch" in results["ptc-bad"]
        assert "office" in results["browser"] and "direct" in results["browser-direct"]
        assert "network_profile" not in next(t for t in final["tools"] if t["function"]["name"] == "exec_command")["function"]["parameters"]["properties"]
        return
    if scenario == "actions":
        assert len(records) == 4
        tools = [m for m in records[evidence["planned"][-1]]["messages"] if m["role"] == "tool"]
        assert len(tools) == 3 and all("ui" not in m and "presentation" not in m["content"] for m in tools)
        terminal, failed, download = (json.loads(m["content"])["result"] for m in tools)
        assert terminal["exit_code"] == 0 and failed["exit_code"] == 7
        assert [terminal["terminal_id"], failed["terminal_id"]] == [item["resource_id"] for item in evidence["terminals"]]
        assert download["download"] == evidence["download"]
        assert (run.artifacts_dir / "downloaded.txt").read_text(encoding="utf-8") == "verified download"
        return
    if scenario == "defaults":
        assert len(records) == 8
        for index, (scope, pointer, value) in enumerate((
            ("gateway", "/logging/runtime/pretty", False), ("workspace", "/logging/llm_requests/retention/max_records", 3),
        )):
            messages = records[evidence["planned"][index * 4 + 3]]["messages"]
            results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
            assert len(results) == 3 and all(r["status"] == "success" for r in results), results
            read, preview, saved = [r["result"] for r in results]
            assert "安装新包" in read["source_notice"]
            assert preview["preview_id"] == evidence[scope]
            path = chat_backend_backyard_home / "config" / f"{scope}.jsonc"
            current = commentjson.loads(path.read_text(encoding="utf-8"))["settings"][scope]
            for part in pointer.strip("/").split("/"):
                current = current[part]
            assert current == value and saved
        return
    if scenario == "naming":
        assert len(records) == 3 and evidence["allocated"]["sequence"] == 6
        naming, first, resumed = (records[key] for key in evidence["planned"])
        assert naming["model"] == "browser-naming-test-stub" and not naming.get("tools")
        assert first["model"] == resumed["model"] == "browser-chat-tool-loop-stub"
        tools = [m for m in resumed["messages"] if m["role"] == "tool"]
        assert sorted(m["tool_call_id"] for m in tools) == ["naming-preview", "naming-read"]
        assert "派生思考不占主历史" not in json.dumps(resumed, ensure_ascii=False)
        storage = RolloutContextStore(workspace / ".bkyd" / "sessions").storage
        items = storage.read_items(evidence["sessions"][0], evidence["thread_id"])
        assert items[5].item_id == evidence["allocated"]["item_id"] and items[5].item_sequence == 6
        assert all("派生思考不占主历史" not in str(item.payload) and "交错命名验收" not in str(item.payload) for item in items)
        (run.artifacts_dir / "history.json").write_text(json.dumps(
            [item.to_dict() for item in items], ensure_ascii=False, indent=2), encoding="utf-8")
        return
    if scenario == "summary":
        assert len(records) == 16 and len(evidence["children"]) == 8
        for index, count in ((8, 16), (10, 4)):
            tools = [m for m in records[evidence["planned"][index]]["messages"] if m["role"] == "tool"]
            assert len(tools) == count
            assert all("target_field" not in m["content"] and "tool_ui" not in m for m in tools)
        program, = [json.loads(m["content"]) for m in tools if m["tool_call_id"] == "eight"]
        assert program["status"] == "partial" and program["result"] == ["success"] * 7 + ["error"]
        return
    assert len(evidence["planned"]) == 13 and len(evidence["reversed"]) == 3
    terminal = [
        (msg["tool_call_id"], json.loads(msg["content"]))
        for msg in records[evidence["planned"][9]]["messages"] if msg["role"] == "tool"
    ]
    assert [key for key, _ in terminal] == ["terminal-list", "terminal-assign", "terminal-summary"]
    plain, assigned, summary = (value for _, value in terminal)
    assert plain == {"status": "success", "result": {"sessions": [], "truncated": False}}
    assert assigned["status"] == summary["status"] == "success"
    assert assigned["result"] is None and summary["result"] == {"count": 0, "sessions": []}
    assert set(assigned) == set(summary) == {"status", "result"}
    for model_call in evidence["planned"][10:12]:
        assert [(msg["tool_call_id"], json.loads(msg["content"])) for msg in records[model_call]["messages"]
                if msg["role"] == "tool"] == terminal
    assert evidence["ordinary_tool_rows"] == 3
    ordinary_request = records[evidence["planned"][3]]
    results = [message for message in ordinary_request["messages"] if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in results] == ["ordinary-preview", "ordinary-apply", "ordinary-read"]
    assert all(json.loads(message["content"])["status"] == "success" for message in results)
    preview, applied, read = (json.loads(message["content"])["result"] for message in results)
    assert preview["preview_id"] == evidence["ordinary"]["preview_id"]
    assert preview["source_changes"]["after"] == preview["effective_changes"]["after"] == {
        "llm/model_plans/default/name": "日常方案", "llm/model_plans/naming/name": "普通命名验收",
    }
    assert applied["state"] == "active" and applied["saved"] and applied["operation_id"]
    assert applied["source_key"] == "workspace_root_mutable_override" and applied["scope"] == "当前项目"
    assert read["items"][0]["effective"]["name"] == "日常方案"
    assert evidence["ordinary"]["source_edits"] == 1
    assert evidence["programmatic"]["source_edits"] == 1
    before_commit = evidence["programmatic"]["before_commit"]
    assert before_commit["source_writes"] == 0
    assert before_commit["revision"] == evidence["programmatic"]["before_layer_revision"]
    assert evidence["resources"]["sampled_chromium_peak_rss_bytes"] > 0
    assert evidence["resources"]["chromium_processes"]
    assert evidence["resources"]["node_max_rss_kb"] > 0
    assert evidence["resources"]["chromium_closed"] is True
    next_request = records[evidence["planned"][5]]
    parent_results = [
        message for message in next_request["messages"]
        if message.get("role") == "tool" and message.get("tool_call_id") == "parent-program-call"
    ]
    assert len(parent_results) == 1
    parent_result = json.loads(parent_results[0]["content"])
    assert parent_result["status"] == "success"
    assert set(parent_result) == {"status", "result"}
    storage = RolloutContextStore(workspace / ".bkyd" / "sessions").storage
    session_id = evidence["sessions"][1]
    thread_id = evidence["programmatic"]["thread_id"]
    items = storage.read_items(session_id, thread_id)
    actual, = [item for item in items if item.semantic_kind == "tool_result" and item.producer_ref["producer_kind"] == "tool"]
    details = actual.payload["artifact"]["calls"]
    child_records = read_program_calls(storage.root(session_id, thread_id=thread_id), details)
    assert len(child_records) == 7
    assert all({"operation_id", "sequence", "tool_name", "status"}.issubset(call) for call in child_records)
    assert [call["sequence"] for call in child_records] == list(range(7))
    assert all(call["elapsed_ms"] >= 0 and "error" not in call for call in child_records)
    assert all("result" not in call and "arguments" not in call for call in child_records[1:6])
    assert not any(key in json.dumps(child_records) for key in ("draft_id", "preview_id"))
    assert child_records[0]["result"]["items"][0]["id"] == "default"
    assert sum(call["target"] == "apply_settings" for call in child_records) == 1
    assert sum(call["target"] == "read_settings" for call in child_records) == 3
    assert sum(call["target"] == "preview_settings" for call in child_records) == 3
    assert all(call["status"] == "success" for call in child_records)
    assert all(record["model"] == "browser-chat-tool-loop-stub" for record in records.values())
    assert evidence["mode"] == "handwritten-sse"
    assert len([message for message in next_request["messages"] if message.get("role") == "tool"]) == 1
    receipt, = [call["receipt"] for call in child_records if call["target"] == "apply_settings"]
    assert receipt["state"] == "active" and receipt["saved"] and receipt["operation_id"] != applied["operation_id"]
    assert parent_result["result"]["draft_revision"] == 2
    assert len({call["operation_id"] for call in child_records}) == len(child_records)
    events = replay.control.events
    comparison = {}
    for name, session, expected in zip(("ordinary", "programmatic"), evidence["sessions"][:2], (4, 2), strict=True):
        calls = [record["identity"]["model_call_id"] for record in captures if record["identity"]["session_id"] == session]
        received = [event for event in events if event["phase"] == "model.request_received" and event["operation_id"] in calls]
        assert len(received) == len(calls) == expected
        dispatches = [event for event in events if event["phase"] == "programmatic.before_dispatch"
                      and event["details"]["session_id"] == session]
        assert len(dispatches) == (0 if name == "ordinary" else len(child_records))
        comparison[name] = {
            **evidence[name], "model_calls": len(received), "model_requests": [
                {"id": event["operation_id"], "at": event["at"], "bytes": event["details"]["requestBytes"]}
                for event in received
            ],
            "business_calls": len(results) if name == "ordinary" else len(dispatches),
        }
    (run.artifacts_dir / "tool-comparison.json").write_text(
        json.dumps(comparison, indent=2, ensure_ascii=False), encoding="utf-8",
    )
