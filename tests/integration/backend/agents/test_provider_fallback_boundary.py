"""真实 HTTP/SDK 流失败后保留故障事实，后续请求只携带已采用的工具消息。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import AsyncIterator
from contextlib import ExitStack, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import ceil
from pathlib import Path
from time import monotonic
from typing import Literal

import commentjson
import httpx
import pytest

from app import main
from app.agents import model_retry_policy
from app.api.message_stream import _public_event_json
from app.core.path_utils import get_session_path_resolver
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.serialization import normalize_wire_request
from app.runtime import provider_errors
from app.services.infrastructure.message_stream_store import MessageStreamStore
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.itemized_dispatch_helpers import (
    NativeHTTPState,
)
from tests.integration.backend.sessions.itemized_dispatch_helpers import (
    native_http_server as native_http_server,  # noqa: PLC0414 - 复用 HTTP 服务及唯一 SSE 编码
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    _managed_gateway_skill_source,
)
from tests.support.api_helpers import (
    create_session,
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.http_server import running_http_server
from tests.support.model_stream.workspace import prepare_source_workspace
from tests.support.ports import integration_ports_for_file
from tests.support.rollout.request_snapshots import read_retained_request_snapshots


@pytest.fixture
async def fallback_backend(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
    native_http_server: tuple[NativeHTTPState, str],
    unused_tcp_port: int,
) -> AsyncIterator[tuple[httpx.AsyncClient, Path, TestRunContext, NativeHTTPState, tuple[list[str], ...]]]:
    """独立工作区装配真实后端；本测试专门保留 TCP 与 SDK 的失败边界。"""
    state, endpoint = native_http_server
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = httpx.URL(endpoint).port
    assert port is not None
    workspace = prepare_source_workspace(context, port)
    config_path = workspace / ".bkyd/workspace.jsonc"
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    proxy_requests: tuple[list[str], ...] = ([], [])
    with ExitStack() as proxy_servers:
        for index, provider_id in enumerate(("primary", "backup_1")):
            provider = config["settings"]["workspace"]["llm"]["providers"][provider_id]
            profile = config["profiles"][provider["config_ref"].removeprefix("#/profiles/")]
            # 真 HTTP 用 SDK 已登记的原生流模型，避免虚构名称触发 LiteLLM fake_stream。
            options = profile["settings"]["model_options"]
            options.update(endpoint=endpoint, api_key="${FALLBACK_MODEL_KEY}")
            provider["models"]["default"]["model"] = "openai/gpt-4.1"
            options["api_mode"]["protocol"] = "responses" if provider_id == "primary" else "chat_completions"
            if provider_id == "primary":
                options["api_mode"]["supports_reasoning"] = {"reasoning_items": {"summary": True, "encrypted_content": False}}
            if getattr(request, "param", None) is True:
                captured = proxy_requests[index]

                class Proxy(BaseHTTPRequestHandler):
                    def do_POST(self):
                        self.server.captured.append(self.path)
                        body = self.rfile.read(int(self.headers["Content-Length"]))
                        path = httpx.URL(self.path).path
                        with httpx.Client(trust_env=False) as upstream:
                            response = upstream.post(endpoint.removesuffix("/v1") + path, content=body,
                                headers={"Authorization": self.headers["Authorization"], "Content-Type": "application/json"}, timeout=10)
                        self.send_response(response.status_code)
                        self.send_header("Content-Type", response.headers["Content-Type"])
                        self.send_header("Content-Length", str(len(response.content)))
                        if "x-should-retry" in response.headers:
                            self.send_header("x-should-retry", response.headers["x-should-retry"])
                        self.end_headers()
                        self.wfile.write(response.content)

                    def log_message(self, _format, *args):
                        pass

                port = integration_ports_for_file(Path(request.node.path)).port(f"fallback-proxy-{index}")
                proxy = proxy_servers.enter_context(running_http_server(ThreadingHTTPServer(("127.0.0.1", port), Proxy)))
                proxy.captured = captured
                profile["settings"]["network"] = {"proxy": {"mode": "explicit", "url": f"http://127.0.0.1:{proxy.server_port}"}}
        config["settings"]["workspace"]["llm"]["model_plans"]["default"].update({
            "primary": {"provider_id": "primary", "model_id": "default",
                        "request_options": {"parameters": {"max_output_tokens": 47}}},
            "fallbacks": [] if getattr(request, "param", None) == "no_backup" else [
                {"provider_id": "backup_1", "model_id": "default",
                 "request_options": {"parameters": {"max_output_tokens": 89}}},
            ],
        })
        if callable(configure := getattr(request, "param", None)):
            configure(config)
        config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        workspace_id = load_or_create_workspace_id(workspace)
        monkeypatch.setenv("FALLBACK_MODEL_KEY", state.api_key)
        monkeypatch.setenv("WORKSPACE_ROOT", str(workspace))
        home = context.backyard_home_for_node(request.node.nodeid)
        monkeypatch.setenv("BACKYARD_HOME", str(home))
        monkeypatch.delenv("BACKYARD_GATEWAY_ROOT", raising=False)
        monkeypatch.delenv("BACKYARD_GATEWAY_URL", raising=False)
        monkeypatch.delenv("BACKYARD_TEST_MODEL_STREAM_CONFIG", raising=False)
        monkeypatch.setattr(main, "_model_stream_controller", None)
        monkeypatch.setenv("BACKYARD_MOUNTED_WORKSPACES", json.dumps([{
            "workspace_id": workspace_id, "workspace_root": str(workspace),
            "config_candidate_ref": None, "config_generation": None, "config_fencing_token": None,
        }]))
        async with _managed_gateway_skill_source(
            workspace=workspace, workspace_id=workspace_id, backyard_home=home,
            port=unused_tcp_port, artifacts_dir=context.artifacts_dir,
            backend_url=f"http://127.0.0.1:{unused_tcp_port}",
        ) as (gateway_id, _owner):
            monkeypatch.setenv("BACKYARD_GATEWAY_URL", f"http://127.0.0.1:{unused_tcp_port}")
            async with main.lifespan(main.app) as _main_lifespan_state, httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://workspace.test",
                headers={"X-Local-Token": "local-dev-token", "X-Backyard-Workspace-Id": workspace_id,
                         "X-Backyard-Gateway-Id": gateway_id}, timeout=30,
            ) as client:
                await _main_lifespan_state["after_http_startup"]()
                yield client, workspace, context, state, proxy_requests


@pytest.mark.parametrize("failure", ["http", "stream", "partial_tool"])
async def test_product_fallback_keeps_failed_attempt_outside_wire_history(
    fallback_backend: tuple[httpx.AsyncClient, Path, TestRunContext, NativeHTTPState, tuple[list[str], ...]],
    caplog: pytest.LogCaptureFixture, failure: Literal["http", "stream", "partial_tool"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, workspace, context, state, _ = fallback_backend
    state.responses_failure = failure
    # 普通请求不落盘正文，在每次封存时记录交付值，与接收端的实际请求逐一对照。
    frozen = []
    seal = RolloutCheckpointSaver.seal_context_for_provider

    def observe(saver, *args, **kwargs):
        result = seal(saver, *args, **kwargs)
        frozen.append((result["assembly_id"], dict(result["wire_request"])))
        return result

    monkeypatch.setattr(RolloutCheckpointSaver, "seal_context_for_provider", observe)
    session = await create_session(client, "工具参数流失败的备用派发边界")
    with caplog.at_level(logging.ERROR):
        sent = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "保留候选失败事实；不要执行未完成的工具调用。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        assert sent.status_code == 200, sent.text
        assert sent.headers["X-Request-ID"] == sent.json()["request_id"]
        opened = await wait_for_opened_message(client, sent.json()["data"])
        async with asyncio.timeout(45):
            while True:
                result = await client.get(f"/api/v1/jobs/{opened['job_id']}")
                assert result.status_code == 200, result.text
                job = result.json()["data"]
                if job["status"] in {"completed", "failed", "cancelled", "timed_out", "execution_lost"}:
                    break
                await asyncio.sleep(0.05)
    assert job["status"] == "completed", job
    thread = str(opened["thread_id"])
    response = await client.get(
        f"/api/v1/sessions/{session}/turns/{opened['turn_id']}/message-stream/events",
        params={"thread_id": thread},
    )
    assert response.status_code == 200, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    events = response.json()["data"]
    failed, = [event for event in events if event["type"] == "model.failed"]
    primary_call = failed["payload"]["model_call_id"]
    assert failed["payload"]["outcome"] == "upstream_error"
    assert "provider_id=primary" in failed["payload"]["message"]
    assert failed["payload"]["error_code"] != "ToolProtocolBoundaryConflict"
    assert all(event["session_id"] == session and event["thread_id"] == thread for event in events)
    assert not any(event["type"] in {"tool.started", "tool.completed"} for event in events)
    resolver = get_session_path_resolver(workspace / ".bkyd/sessions")
    rollout = resolver.resolve_thread_node(session, thread) / "rollout"
    original = (rollout / "rollout.jsonl").read_bytes()
    items = [json.loads(line) for line in original.splitlines()]
    logs = [json.loads(path.read_text(encoding="utf-8"))
            for path in (resolver.resolve_session_node(session) / "logs/llm_requests").glob("*.json")]
    log, = [log for log in logs if log["job_id"] == opened["job_id"]]
    assert log["upstream"]["attempts"][0]["error"]
    assert not any(item["semantic_kind"] == "tool_result" for item in items)
    assert [request["path"] for request in state.requests] == ["/v1/responses", "/v1/chat/completions"]
    assert state.requests[0]["body"]["max_output_tokens"] == 47
    fallback_body = state.requests[1]["body"]
    assert fallback_body["max_tokens"] == 89
    assert not any("tool_calls" in message or message["role"] == "tool" for message in fallback_body["messages"])
    with RolloutCheckpointSaver(workspace / ".bkyd/sessions") as cold:
        assemblies = read_retained_request_snapshots(cold._storage, session, thread)
        assert len(assemblies) == 2
        assert assemblies[0].model_call_id == primary_call
        for assembly, (assembly_id, wire), request in zip(assemblies, frozen, state.requests, strict=True):
            assert assembly.assembly_id == assembly_id
            assert assembly.request_hash_preimage is assembly.request_hash is None
            assert wire == normalize_wire_request(request["body"])
    with closing(sqlite3.connect((rollout / "index.sqlite").as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        calls = [dict(row) for row in connection.execute("SELECT * FROM model_calls ORDER BY attempt")]
    assert calls[0]["outcome"] == "failed" and calls[0]["model_call_id"] == primary_call
    assert all((call["session_id"], call["thread_id"], call["execution_id"]) ==
               (session, thread, assemblies[0].execution_id) for call in calls)
    assert len(log["upstream"]["attempts"]) == 2
    for attempt in log["upstream"]["attempts"]:
        assert "request" not in attempt
        assert not ({"input", "instructions", "tools", "choices", "output"} & (attempt["response"] or {}).keys())
    assert log["upstream"]["attempts"][-1]["error"] is None
    assert events[-1]["type"] == "stream.completed"
    assert calls[-1]["outcome"] == "completed" and len(calls) == 2
    assert "failure" not in (await main.app.state.workspace_container_registry.get(
        load_or_create_workspace_id(workspace)).message_stream_store.get_state(failed["turn_stream_id"]))
    history = await client.post(f"/api/v1/sessions/{session}/threads/{thread}/history",
        json={"turn_ids": [opened["turn_id"]]})
    assert history.status_code == 200, history.text
    assert history.json()["data"]["items"][0].get("failure") is None
    if failure == "partial_tool":
        call, = [item for item in items if item["semantic_kind"] == "tool_call"]
        assert call["status"] == "incomplete" and call["payload"]["name"] == "read_file"
        assert call["projection_identity"]["model_call_id"] == primary_call
        unfinished, = [event for event in events if event["type"] == "tool_call.completed"]
        assert unfinished["payload"]["arguments_complete"] is False
        assert unfinished["payload"]["status"] == "incomplete"
        assert events.index(failed) < events.index(unfinished)
    else:
        assert not any(item["semantic_kind"] == "tool_call" for item in items)
    diagnostics = [record for record in caplog.records if record.name == "app.core.failures"
                   and failed["payload"]["error_code"] in record.getMessage()]
    assert diagnostics and all(record.exc_info is None for record in diagnostics)
    live_store = main.app.state.workspace_container_registry.get(load_or_create_workspace_id(workspace)).message_stream_store
    stored = await live_store.list_events(session_id=session, turn_stream_id=failed["turn_stream_id"])
    assert list(map(_public_event_json, stored)) == events
    cold_stream = MessageStreamStore(path_resolver=resolver)
    await cold_stream.open_existing(
        session_id=session, thread_id=thread, turn_id=str(opened["turn_id"]),
        turn_stream_id=failed["turn_stream_id"],
    )
    # 实时重播窗口随进程释放。冷开应从原执行恢复唯一终态，候选失败仍由上面的调用记录核验。
    restored, = await cold_stream.list_events(session_id=session, turn_stream_id=failed["turn_stream_id"])
    for key in ("type", "session_id", "thread_id", "turn_id", "turn_stream_id", "job_id", "execution_id", "payload"):
        assert restored[key] == stored[-1][key]
    assert restored["payload"]["terminal_outcome"] == "completed"
    assert (rollout / "rollout.jsonl").read_bytes() == original
    assert str(workspace) not in json.dumps([job, events], ensure_ascii=False)
    (context.artifacts_dir / f"fallback-{failure}-actual.json").write_text(json.dumps({
        "job": job, "events": events, "canonical_items": items,
        "model_calls": calls,
        "assemblies": [assembly.to_dict() for assembly in assemblies],
        "requests": state.requests,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize("fallback_backend", ["no_backup"], indirect=True)
async def test_turn_after_failed_tool_stream_uses_the_same_thread(
    fallback_backend: tuple[httpx.AsyncClient, Path, TestRunContext, NativeHTTPState, tuple[list[str], ...]],
) -> None:
    client, _, _, state, _ = fallback_backend
    state.responses_failure = "partial_tool"
    session = await create_session(client, "工具参数流失败后同会话续聊")

    async def send(text: str) -> dict:
        response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": text}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        return await wait_for_opened_message(client, response.raise_for_status().json()["data"])

    first = await send("第一条用户输入")
    async with asyncio.timeout(30):
        while True:
            result = await client.get(f"/api/v1/jobs/{first['job_id']}")
            job = result.raise_for_status().json()["data"]
            if job["status"] in {"completed", "failed", "cancelled", "timed_out", "execution_lost"}:
                break
            await asyncio.sleep(0.05)
    assert job["status"] == "failed", job
    assert "完成参数不是有效 JSON" in job["error_message"]
    assert [entry["path"] for entry in state.requests] == ["/v1/responses"]

    state.responses_failure = None
    successor = await send("第二条用户输入")
    assert successor["thread_id"] == first["thread_id"]
    await wait_for_job_done(client, successor["job_id"], max_attempts=12)

    assert [entry["path"] for entry in state.requests] == ["/v1/responses", "/v1/responses"]
    items = state.requests[1]["body"]["input"]
    assert not any(item.get("type") in {"function_call", "function_call_output"} for item in items)
    assert all(text in json.dumps(items, ensure_ascii=False) for text in ("第一条用户输入", "第二条用户输入"))


@pytest.mark.parametrize("fallback_backend", [True], indirect=True)
async def test_product_fallback_switches_to_target_model_proxy(
    fallback_backend: tuple[httpx.AsyncClient, Path, TestRunContext, NativeHTTPState, tuple[list[str], ...]],
) -> None:
    client, _workspace, _context, state, proxy_requests = fallback_backend
    state.responses_failure = "http"
    session = await create_session(client, "模型回退使用各自代理")
    sent = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "验证回退目标独立代理。"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert sent.status_code == 200, sent.text
    assert sent.headers["X-Request-ID"] == sent.json()["request_id"]
    opened = await wait_for_opened_message(client, sent.json()["data"])
    async with asyncio.timeout(45):
        while True:
            response = await client.get(f"/api/v1/jobs/{opened['job_id']}")
            assert response.status_code == 200, response.text
            job = response.json()["data"]
            if job["status"] in {"completed", "failed", "cancelled", "timed_out", "execution_lost"}:
                break
            await asyncio.sleep(0.05)
    assert job["status"] == "completed", job
    assert len(proxy_requests[0]) == len(proxy_requests[1]) == 1
    assert all(path.endswith("/v1/responses") for path in proxy_requests[0])
    assert proxy_requests[1][0].endswith("/v1/chat/completions")
    assert proxy_requests[0][0] != proxy_requests[1][0]
    assert [request["path"] for request in state.requests] == ["/v1/responses", "/v1/chat/completions"]


@pytest.mark.parametrize(
    ("fallback_backend", "primary_failure", "expected_paths", "expected_status"),
    [
        (False, (429, "insufficient_quota", None), ["responses", "chat/completions"] * 2, "completed"),
        (False, (429, "rate_limit_exceeded", None), ["responses", "chat/completions", "chat/completions"], "completed"),
        ("no_backup", (503, "server_error", "5"), ["responses", "responses"], "failed"),
        (False, "partial_text", ["responses", "chat/completions"], "failed"),
    ],
    indirect=["fallback_backend"],
    ids=["quota", "rate-limit", "retry-after", "published-text"],
)
async def test_product_uses_shared_cooldown_across_sessions(
    fallback_backend: tuple[httpx.AsyncClient, Path, TestRunContext, NativeHTTPState, tuple[list[str], ...]],
    monkeypatch: pytest.MonkeyPatch,
    primary_failure: tuple[int, str, str | None] | Literal["partial_text"],
    expected_paths: list[str],
    expected_status: str,
) -> None:
    client, _workspace, _context, state, _ = fallback_backend
    headers_read = []
    original_clock = provider_errors.monotonic
    waits_for_retry_after = isinstance(primary_failure, tuple) and primary_failure[2] is not None

    def capture_header_time() -> float:
        received = original_clock()
        headers_read.append(received)
        return received

    if primary_failure == "partial_text":
        state.responses_failure = primary_failure
    else:
        state.responses_http_error = primary_failure
        monkeypatch.setattr(provider_errors, "monotonic", capture_header_time)
        if waits_for_retry_after:
            monkeypatch.setattr(model_retry_policy, "_FAST", (1,))

    for session_ordinal in range(2):
        session = await create_session(client, f"共享候选冷却 {session_ordinal}")
        sent = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "验证真实上游发送次数。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        assert sent.status_code == 200, sent.text
        accepted = sent.json()["data"]
        if waits_for_retry_after and session_ordinal:
            response = await client.get(f"/api/v1/sessions/{session}/pending-requests")
            assert response.status_code == 200, response.text
            pending = response.json()["data"]
            assert pending["active_job_id"] is None
            request, = pending["requests"]
            assert (request["job_id"], request["waiting_reason"]) == (accepted["job_id"], "等待模型恢复")
            assert request["model_wait"]["retry_at"] is not None
            assert request["message_id"] == accepted["message_id"]
            assert len(state.requests) == 1
        async with asyncio.timeout(30):
            opened = await wait_for_opened_message(client, accepted)
            job_id = opened["job_id"]
            while True:
                response = await client.get(f"/api/v1/jobs/{job_id}")
                assert response.status_code == 200, response.text
                job = response.json()["data"]
                if job["status"] in {"completed", "failed", "cancelled", "timed_out", "execution_lost"}:
                    break
                await asyncio.sleep(0.05)
        if session_ordinal and (primary_failure == "partial_text" or waits_for_retry_after):
            assert job["status"] == "completed", job
        else:
            assert job["status"] == expected_status, job
        if primary_failure == "partial_text" and session_ordinal == 0:
            assert [request["path"] for request in state.requests] == ["/v1/responses"]
            response = await client.get(
                f"/api/v1/sessions/{session}/turns/{opened['turn_id']}/message-stream/events",
                params={"thread_id": opened["thread_id"]},
            )
            assert response.status_code == 200, response.text
            assert state.response_text in response.text
        if waits_for_retry_after and session_ordinal == 0:
            received, = headers_read
            notice = re.search(r"约 (\d+) 秒后可重试", job["error_message"])
            assert notice and 0 < ceil(received + 5 - monotonic()) <= int(notice[1]) <= 5, job
            assert "native contract injected HTTP failure" in job["error_message"], job
            state.responses_http_error = None

    assert [request["path"] for request in state.requests] == [f"/v1/{path}" for path in expected_paths]


async def test_model_stream_silence_preserves_partial_text_and_releases_queue(
    fallback_backend: tuple[httpx.AsyncClient, Path, TestRunContext, NativeHTTPState, tuple[list[str], ...]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _workspace, _context, state, _ = fallback_backend
    monkeypatch.setattr(
        "app.services.orchestration.event_stream.reader.DEFAULT_MODEL_IDLE_TIMEOUT_SECONDS", 2.0,
    )
    state.response_text = "可保留的模型正文"
    state.responses_failure = "silent_text"
    session = await create_session(client, "真实 SSE 静默时释放队首")

    async def send(text: str) -> dict:
        response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": text},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        return await wait_for_opened_message(client, response.raise_for_status().json()["data"], timeout=12)

    first = await send("输出第一段后保持连接静默")
    assert await asyncio.to_thread(state.silent_stream_started.wait, 12)
    state.responses_failure = None
    state.response_text = "后续消息完成"
    successor = await send("请继续下一条")
    await wait_for_job_done(client, successor["job_id"], max_attempts=12)

    response = await client.get(
        f"/api/v1/sessions/{session}/turns/{first['turn_id']}/message-stream/events",
        params={"thread_id": first["thread_id"]},
    )
    assert response.status_code == 200, response.text
    assert "可保留的模型正文" in response.text
    snapshot = await client.get(
        f"/api/v1/sessions/{session}/turns/{first['turn_id']}/message-stream/snapshot",
        params={"thread_id": first["thread_id"]},
    )
    terminal = snapshot.raise_for_status().json()["data"]
    assert terminal["stream_status"] == "failed"
    assert terminal["failure"]["code"] == "model_idle_timeout"
    assert [request["path"] for request in state.requests] == ["/v1/responses", "/v1/responses"]
