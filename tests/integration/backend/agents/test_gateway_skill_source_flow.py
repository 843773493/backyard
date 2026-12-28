"""真实 Gateway→受管 Workspace→Provider→skill_load；模型由共享 model_stream 精确回放驱动。"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import commentjson
import httpx
import pytest

from app.core.path_utils import get_session_path_resolver
from app.core.workspace_identity import read_workspace_id
from app.domain.itemized.runtime_wakeup import runtime_source_operation_digest
from app.services.orchestration.session_subagent_service import _derive_delegation_id
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.api_waiters import wait_for_workspace_ready
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.skill_sources.model_replay import (
    ENDPOINT,
    FRONTMATTER,
    SKILL_NAME,
    ModelState,
    _configure_model,
    _job,
    _skill_reply,
    _text_reply,
    _wait_job,
)
from tests.support.skill_sources.model_replay import (
    scripted_model as scripted_model,  # noqa: PLC0414
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)

OLD_BODY = "Gateway 冻结正文 Ω 001  \r\n"
NEW_BODY = "Gateway 新版正文 Ω 002  \r\n"


@pytest.fixture
def skill_workspace(request: pytest.FixtureRequest, integration_config_path: str) -> tuple[Path, Path, Path]:
    # 工作区计量区间归属于原 Gateway。每例独立创建两者，冷启动沿用本例身份。
    context = TestRunContext.from_test_file(Path(request.node.path))
    workspace = prepare_default_test_workspace(
        workspace_root=context.runtime_root_for_node(request.node.nodeid) / "workspace",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        shared_skill_root=Path.cwd() / "resources/skills", fresh_identity=True,
    )
    config_path = install_test_workspace_config(
        workspace_root=workspace, config_path=Path(integration_config_path),
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    _configure_model(config_path, ENDPOINT)
    return workspace, config_path, context.backyard_home_for_node(request.node.nodeid)


async def _assert_skill_tool_schema(client: httpx.AsyncClient) -> dict:
    response = await client.get("/api/v1/tools")
    assert response.status_code == 200, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    tools = response.json()["data"]
    skill = next(item for item in tools if item["tool_id"] == "skill_load")
    assert skill["name"] == "skill_load" and skill["origin"] == "builtin"
    schema = skill["parameters"]
    assert schema["type"] == "object"
    assert schema["required"] == ["name"]
    assert set(schema["properties"]) == {"name", "mode"}
    assert schema["properties"]["name"]["type"] == "string"
    assert schema["properties"]["name"]["minLength"] == 1
    assert schema["properties"]["mode"]["enum"] == ["snapshot", "tracked", "untrack"]
    assert schema["properties"]["mode"]["default"] == "snapshot"
    return response.json()


async def test_gateway_authenticated_raw_sources_drive_frozen_skill_and_restart(
    request: pytest.FixtureRequest, skill_workspace, scripted_model,
):
    state = scripted_model
    workspace, config_path, home = skill_workspace
    artifacts = TestRunContext.from_test_file(Path(request.node.path)).artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)
    port = integration_ports_for_file(Path(request.node.fspath)).port(11)
    skill_file = home / "skills" / SKILL_NAME / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_bytes((FRONTMATTER + OLD_BODY).encode())
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=None, port=port,
        backyard_home=home, artifacts_dir=artifacts / "gateway-first", asgi_app="tests.support.e2e_control.gateway_app:app",
        extra_env=state.environment,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=60, trust_env=False) as client:
            workspace_id = read_workspace_id(workspace)
            await wait_for_workspace_ready(client, workspace_id)
            health = await client.get("/api/gateway/health")
            gateway_id = health.json()["data"]["gateway_id"]
            workspace_info = await client.get("/api/v1/workspace")
            assert workspace_info.status_code == 200, workspace_info.text
            tool_catalog = await _assert_skill_tool_schema(client)
            (artifacts / "tools-available.json").write_text(json.dumps(tool_catalog, ensure_ascii=False, indent=2) + "\n")
            raw_path = f"/api/gateway/skill-sources/{gateway_id}/workspaces/{workspace_id}"
            publication_path = raw_path.replace("/skill-sources/", "/skill-source-connections/") + "/publications/wait"
            for headers in ({}, {"X-Local-Token": "wrong"}, {"X-Backyard-Federation-Token": "unrelated"}):
                async with httpx.AsyncClient(base_url=base_url, headers=headers, trust_env=False) as denied:
                    assert (await denied.get(raw_path)).status_code == 401
            assert (await client.get(raw_path.replace(gateway_id, "gateway_wrong"))).status_code == 409
            assert (await client.get(raw_path.replace(workspace_id, str(uuid4())))).status_code == 403
            raw = await client.get(raw_path)
            assert raw.status_code == 200, raw.text
            assert raw.headers["X-Request-ID"] == raw.json()["request_id"]
            original = raw.json()["data"]
            assert original["gateway_id"] == gateway_id and original["workspace_id"] == workspace_id
            assert original["entries"][0]["content"] == FRONTMATTER + OLD_BODY
            assert str(home) not in raw.text and "local-dev-token" not in raw.text
            assert (await client.get(raw_path, headers={"If-None-Match": raw.headers["ETag"]})).status_code == 304
            first_publication = await client.post(publication_path, json={})
            assert first_publication.status_code == 200, first_publication.text
            assert first_publication.headers["X-Request-ID"] == first_publication.json()["request_id"]
            first_notice = first_publication.json()["data"]
            assert first_notice["revision"] == original["revision"] and first_notice["gap"]

            def switch_policy(mode: str, interval: str | None = None) -> None:
                with httpx.Client(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, cookies=client.cookies, timeout=6, trust_env=False) as probe:
                    initial_status = probe.get("/api/v1/config/reload-status")
                    assert initial_status.status_code == 200, initial_status.text
                    before = initial_status.json()["data"]
                    config = commentjson.loads(config_path.read_text())
                    config["settings"]["workspace"].setdefault("resources", {}).setdefault("skill_sources", {})["gateway_updates"] = {
                        "mode": mode, "poll_interval": interval,
                    }
                    candidate = config_path.with_suffix(".candidate")
                    candidate.write_text(json.dumps(config, ensure_ascii=False))
                    candidate.replace(config_path)
                    deadline = time.monotonic() + 6
                    while time.monotonic() < deadline:
                        response = probe.get("/api/v1/config/reload-status")
                        assert response.status_code == 200, response.text
                        assert response.headers["X-Request-ID"] == response.json()["request_id"]
                        status = response.json()["data"]
                        if status["revision"] != before["revision"]:
                            assert status["healthy"] and not status["restart_required"], status
                            assert not status["deferred_paths"]
                            events = probe.get("/api/v1/config/events")
                            assert events.status_code == 200, events.text
                            event, = [event for event in events.json()["data"]["events"]
                                      if event["active_revision"] == status["active_revision"]
                                      and "/resources/skill_sources/gateway_updates/mode" in event["changed_paths"]]
                            assert event["result"] == "applied" and event["activation_scope"] == "current"
                            assert event["applied_paths"] == event["changed_paths"] and not event["deferred_paths"]
                            return
                        time.sleep(0.05)
                    raise AssertionError(f"策略未通过真实配置监听发布: {mode}")

            def change_after_model_capture() -> None:
                switch_policy("manual")
                skill_file.write_bytes((FRONTMATTER + NEW_BODY).encode())
                with httpx.Client(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=6, trust_env=False) as probe:
                    notified = probe.post(publication_path, json={"after_cursor": first_notice["cursor"]})
                    assert notified.status_code == 200, notified.text
                    notice = notified.json()["data"]
                    assert notice["changed"] and notice["revision"] != original["revision"]
                    publication = probe.get(raw_path).json()["data"]
                    assert publication["revision"] == notice["revision"]
                    assert publication["entries"][0]["content"] == FRONTMATTER + NEW_BODY
                    # 通知后的后台获取不改变本轮已冻结的 Skill；下一 Turn 使用 accepted 新版。
                    time.sleep(1.2)

            created = await client.post("/api/v1/sessions", json={"title": "Gateway frozen Skill"})
            assert created.status_code == 200, created.text
            session_id = created.json()["data"]["session_id"]
            thread_reply = await client.get(f"/api/v1/sessions/{session_id}/main-thread")
            thread_id = thread_reply.json()["data"]["thread_id"]
            calls = state.plan(session_id, thread_id, _skill_reply("call_gateway_skill", tracked=True),
                               _text_reply("GATEWAY_SKILL_OK"))
            state.control.arm(calls[0], "model.response_ready")
            accepted = await client.post(f"/api/v1/sessions/{session_id}/messages", json=with_message_run_operation_id({
                "message": {"content": "继续验证已登记的 Skill 来源"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            assert accepted.status_code == 200, accepted.text
            try:
                await asyncio.to_thread(state.control.acknowledged, calls[0], "model.response_ready")
                await asyncio.to_thread(change_after_model_capture)
            finally:
                state.control.release(calls[0], "model.response_ready")
            job = await _wait_job(client, accepted.json()["data"]["job_id"])
            assert job["status"] in {"completed", "succeeded"}, job
            assert len(state.requests) == 2
            first_text = json.dumps(state.requests[0], ensure_ascii=False)
            second_text = json.dumps(state.requests[1], ensure_ascii=False)
            assert "Gateway raw snapshot proof" in first_text
            assert OLD_BODY.strip() not in first_text and NEW_BODY.strip() not in first_text
            assert OLD_BODY.strip() in second_text and NEW_BODY.strip() not in second_text
            tool_messages = [item for item in state.requests[1]["messages"] if item["role"] == "tool"]
            assert tool_messages and "loaded" in json.dumps(tool_messages)
            # Gateway 已发布新版，但 manual 禁止后台获取；真实下一轮继续消费原 accepted 正文。
            state.plan(session_id, thread_id, _text_reply("MANUAL_SNAPSHOT_OK"))
            manual_job = await _job(client, session_id)
            assert manual_job["status"] in {"completed", "succeeded"}, manual_job
            manual_wire = json.dumps(state.requests[-1], ensure_ascii=False)
            assert OLD_BODY.strip() in manual_wire and NEW_BODY.strip() not in manual_wire
            await asyncio.to_thread(switch_policy, "poll", "1h")
            await asyncio.to_thread(switch_policy, "event")
            await asyncio.sleep(1.2)
            state.plan(session_id, thread_id, _text_reply("GATEWAY_SKILL_OK"))
            job = await _job(client, session_id)
            assert job["status"] in {"completed", "succeeded"}, job
            assert NEW_BODY.strip() in json.dumps(state.requests[-1], ensure_ascii=False)
            refreshed = (await client.get(raw_path)).json()["data"]
            assert refreshed["revision"] != original["revision"]
            assert refreshed["entries"][0]["entry_identity"] == original["entries"][0]["entry_identity"]

            skill_file.write_bytes(b"\xff")
            async with asyncio.timeout(6):
                while True:
                    unavailable = (await client.get(raw_path)).json()["data"]
                    if not unavailable["available"]:
                        break
                    await asyncio.sleep(0.05)
            assert unavailable["error_code"] == "source-unavailable"
            assert str(home) not in json.dumps(unavailable)
            await asyncio.sleep(1.2)
            unavailable_tools = await _assert_skill_tool_schema(client)
            assert unavailable_tools["data"] == tool_catalog["data"]
            (artifacts / "tools-source-unavailable.json").write_text(json.dumps(unavailable_tools, ensure_ascii=False, indent=2) + "\n")
            before_failure = len(state.requests)
            failed = await _job(client, session_id)
            assert failed["status"] == "failed" and "unavailable" in failed["error_message"], failed
            assert len(state.requests) == before_failure
            skill_file.write_bytes((FRONTMATTER + NEW_BODY).encode())

        close_gateway_process(gateway)
        gateway = start_gateway_process(
            workspace_root=workspace, default_backend_url=None, port=port, backyard_home=home,
            artifacts_dir=artifacts / "gateway-restarted", asgi_app="tests.support.e2e_control.gateway_app:app",
            extra_env=state.environment,
        )
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=60, trust_env=False) as client:
            await wait_for_workspace_ready(client, workspace_id)
            restarted_health = await client.get("/api/gateway/health")
            assert restarted_health.json()["data"]["gateway_id"] == gateway_id
            rebuilt = (await client.get(raw_path)).json()["data"]
            assert rebuilt["revision"] == refreshed["revision"]
            assert rebuilt["entries"] == refreshed["entries"]
            state.plan(session_id, thread_id, _text_reply("GATEWAY_SKILL_OK"))
            # TODO: 冷启动 runtime 曾耗时约25秒并触发原30秒 Job期限；保留期限，后续定位性能。
            restored = await _job(client, session_id)
            assert restored["status"] in {"completed", "succeeded"}, restored
            assert NEW_BODY.strip() in json.dumps(state.requests[-1], ensure_ascii=False)
            assert len(state.requests) == len(state.call_ids) == 5
            receipt = await client.post(f"/api/v1/sessions/{session_id}/threads/{thread_id}/skills/untrack", json={"name": SKILL_NAME})
            assert receipt.status_code == 200, receipt.text
            assert receipt.json()["data"]["tracked"] is False
        (artifacts / "model-requests.json").write_text(json.dumps(state.requests, ensure_ascii=False, indent=2) + "\n")
    finally:
        close_gateway_process(gateway)


def _rows(database: Path, query: str, parameters: tuple[str, ...] = ()) -> list[dict]:
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(query, parameters)]


async def test_gateway_local_update_policy_drives_workspace_skill_and_cold_restart(
    request: pytest.FixtureRequest, skill_workspace, scripted_model: ModelState,
):
    """真实管理配置、分钟轮询和手动刷新，经过原发布链路驱动真实 Agent。"""
    state = scripted_model
    workspace, _, home = skill_workspace
    artifacts = TestRunContext.from_test_file(Path(request.node.path)).artifacts_dir / "gateway-local-updates"
    artifacts.mkdir(parents=True, exist_ok=True)
    port = integration_ports_for_file(Path(request.node.fspath)).port(13)
    base_url = f"http://127.0.0.1:{port}"
    skill = home / "skills" / SKILL_NAME / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_bytes((FRONTMATTER + OLD_BODY).encode())
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=None, port=port, backyard_home=home,
        artifacts_dir=artifacts / "gateway-first", extra_env=state.environment,
        asgi_app="tests.support.e2e_control.gateway_app:app",
    )
    receipts: dict[str, object] = {}
    try:
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=60, trust_env=False) as client:
            workspace_id = read_workspace_id(workspace)
            await wait_for_workspace_ready(client, workspace_id)
            health = await client.get("/api/gateway/health")
            gateway_id = health.json()["data"]["gateway_id"]
            workspace_reply = await client.get("/api/v1/workspace")
            assert workspace_reply.status_code == 200, workspace_reply.text
            raw_path = f"/api/gateway/skill-sources/{gateway_id}/workspaces/{workspace_id}"
            notice_path = raw_path.replace("/skill-sources/", "/skill-source-connections/") + "/publications/wait"

            async def policy(mode: str, interval: str | None = None) -> None:
                status_path = "/api/gateway/config/reload-status"
                before = (await client.get(status_path)).json()["data"]
                path = home / "config/gateway.jsonc"
                config = commentjson.loads(path.read_text())
                config["settings"]["gateway"].setdefault("resources", {}).setdefault("skill_sources", {})["local_updates"] = {"mode": mode, "poll_interval": interval}
                candidate = path.with_suffix(".candidate")
                candidate.write_text(json.dumps(config, ensure_ascii=False))
                candidate.replace(path)
                async with asyncio.timeout(8):
                    while True:
                        reply = await client.get(status_path)
                        assert reply.status_code == 200, reply.text
                        assert reply.headers["X-Request-ID"] == reply.json()["request_id"]
                        status = reply.json()["data"]
                        if status["revision"] != before["revision"]:
                            assert status["healthy"] and not status["restart_required"], status
                            assert status["state"] == "active" and not status["deferred_paths"], status
                            receipts[mode] = status
                            return
                        await asyncio.sleep(0.05)

            original = (await client.get(raw_path)).json()["data"]
            notice = (await client.post(notice_path, json={})).json()["data"]
            await policy("manual")
            skill.write_bytes((FRONTMATTER + NEW_BODY).encode())
            heartbeat = await client.post(notice_path, json={"after_cursor": notice["cursor"], "wait_ms": 500})
            assert heartbeat.status_code == 200 and not heartbeat.json()["data"]["changed"], heartbeat.text
            assert (await client.get(raw_path)).json()["data"] == original
            for headers in ({"X-Local-Token": "wrong"}, {"X-Local-Token": "", "X-Backyard-Federation-Token": "read-only-peer"}):
                assert (await client.post("/api/gateway/skill-sources/refresh", headers=headers)).status_code == 401
            refreshed = await client.post("/api/gateway/skill-sources/refresh")
            assert refreshed.status_code == 200, refreshed.text
            assert refreshed.headers["X-Request-ID"] == refreshed.json()["request_id"]
            changed = (await client.post(notice_path, json={"after_cursor": notice["cursor"], "wait_ms": 500})).json()["data"]
            assert changed["changed"] and changed["revision"] == refreshed.json()["data"]["revision"]
            assert str(home) not in refreshed.text
            created = await client.post("/api/v1/sessions", json={"title": "Gateway local update policy"})
            assert created.status_code == 200, created.text
            session_id = created.json()["data"]["session_id"]
            thread_id = (await client.get(f"/api/v1/sessions/{session_id}/main-thread")).json()["data"]["thread_id"]
            state.plan(session_id, thread_id, _skill_reply("manual_skill_load", tracked=True), _text_reply("MANUAL_SOURCE_OK"))
            job = await _job(client, session_id)
            assert job["status"] in {"completed", "succeeded"}, job
            assert NEW_BODY.strip() in json.dumps(state.requests[-1], ensure_ascii=False)

            await policy("poll", "1m")
            poll_body = "Gateway 真实一分钟轮询正文 Ω 003\n"
            skill.write_text(FRONTMATTER + poll_body)
            started = time.monotonic()
            async with asyncio.timeout(75):
                while True:
                    current = (await client.get(raw_path)).json()["data"]
                    if current["entries"][0]["content"] == FRONTMATTER + poll_body:
                        break
                    await asyncio.sleep(0.2)
            elapsed = time.monotonic() - started
            assert elapsed >= 50, "poll 不得残留事件监听而提前更新"
            receipts["poll_elapsed_seconds"] = elapsed
            assert current["entries"][0]["entry_identity"] == original["entries"][0]["entry_identity"]
            state.plan(session_id, thread_id, _text_reply("POLL_SOURCE_OK"))
            job = await _job(client, session_id)
            assert job["status"] in {"completed", "succeeded"}, job
            assert poll_body.strip() in json.dumps(state.requests[-1], ensure_ascii=False)
            await policy("manual")
        close_gateway_process(gateway)
        gateway = start_gateway_process(
            workspace_root=workspace, default_backend_url=None, port=port, backyard_home=home,
            artifacts_dir=artifacts / "gateway-restarted", extra_env=state.environment,
            asgi_app="tests.support.e2e_control.gateway_app:app",
        )
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=60, trust_env=False) as client:
            await wait_for_workspace_ready(client, workspace_id)
            assert (await client.get("/api/v1/workspace")).status_code == 200
            restored = (await client.get(raw_path)).json()["data"]
            assert restored["user_binding_cursor"] != current["user_binding_cursor"]
            assert restored == {**current, "user_binding_cursor": restored["user_binding_cursor"]}
            skill.write_bytes((FRONTMATTER + OLD_BODY).encode())
            heartbeat = await client.post(notice_path, json={})
            cursor = heartbeat.json()["data"]["cursor"]
            unchanged = await client.post(notice_path, json={"after_cursor": cursor, "wait_ms": 500})
            assert not unchanged.json()["data"]["changed"]
            assert (await client.get(raw_path)).json()["data"] == restored
            state.plan(session_id, thread_id, _text_reply("RESTORED_MANUAL_POLICY_OK"))
            job = await _job(client, session_id)
            assert job["status"] in {"completed", "succeeded"}, job
            assert poll_body.strip() in json.dumps(state.requests[-1], ensure_ascii=False)
            assert len(state.requests) == len(state.call_ids) == 4
    finally:
        close_gateway_process(gateway)
        (artifacts / "policy-receipts.json").write_text(json.dumps(receipts, ensure_ascii=False, indent=2) + "\n")
        (artifacts / "model-requests.json").write_text(json.dumps(state.requests, ensure_ascii=False, indent=2) + "\n")


async def test_cold_child_dispatch_and_result_keep_creation_gateway_source(
    request: pytest.FixtureRequest, skill_workspace, scripted_model,
):
    """真实 task 发布后硬杀；冷恢复 child 与结果 reply 保留原 HTTP 请求身份及 Skill 来源。"""
    state = scripted_model
    workspace, _, home = skill_workspace
    artifacts = TestRunContext.from_test_file(Path(request.node.path)).artifacts_dir / "cold-child"
    artifacts.mkdir(parents=True, exist_ok=True)
    port = integration_ports_for_file(Path(request.node.fspath)).port(12)
    skill_file = home / "skills" / SKILL_NAME / "SKILL.md"
    skill_file.parent.mkdir(parents=True, exist_ok=True)
    skill_file.write_bytes((FRONTMATTER + OLD_BODY).encode())
    control = state.control
    gateway = None
    phase = "thread.creation.published"
    delegation_id = None
    try:
        gateway = start_gateway_process(
            workspace_root=workspace, default_backend_url=None, port=port, backyard_home=home,
            artifacts_dir=artifacts / "gateway-first", asgi_app="tests.support.e2e_control.gateway_app:app",
            extra_env=state.environment,
        )
        base_url = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=60, trust_env=False) as client:
            workspace_id = read_workspace_id(workspace)
            await wait_for_workspace_ready(client, workspace_id)
            gateway_id = (await client.get("/api/gateway/health")).json()["data"]["gateway_id"]
            assert (await client.get("/api/v1/workspace")).status_code == 200
            await _assert_skill_tool_schema(client)
            created = await client.post("/api/v1/sessions", json={"title": "Cold Gateway child"})
            assert created.status_code == 200, created.text
            session_id = created.json()["data"]["session_id"]
            main_thread_id = (await client.get(f"/api/v1/sessions/{session_id}/main-thread")).json()["data"]["thread_id"]
            first_call = state.plan(session_id, main_thread_id, ({"role": "assistant", "tool_calls": [{
                "index": 0, "id": "call_cold_child", "type": "function",
                "function": {"name": "task", "arguments": json.dumps({"description": "COLD_CHILD_SKILL_TASK：显式加载 Gateway Skill 并返回结果。"})},
            }]}, "tool_calls"))[0]
            control.arm(first_call, "model.response_ready")
            accepted = await client.post(f"/api/v1/sessions/{session_id}/messages", json=with_message_run_operation_id({
                "message": {"content": "创建独立子线程并验证 Gateway Skill 来源"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }), headers={"X-Request-ID": "request-cold-child-original"})
            assert accepted.status_code == 200, accepted.text
            request_id = accepted.headers["X-Request-ID"]
            assert request_id == accepted.json()["request_id"] == "request-cold-child-original"
            parent_job_id = accepted.json()["data"]["job_id"]
            delegation_id = _derive_delegation_id(
                parent_session_id=session_id, parent_job_id=parent_job_id,
                parent_tool_call_id="call_cold_child", subagent_type="general-purpose",
            )
            control.arm(delegation_id, phase)
            control.release(first_call, "model.response_ready")
            await asyncio.to_thread(control.acknowledged, delegation_id, phase)
            published_event = next(event for event in control.events if event["operation_id"] == delegation_id and event["phase"] == phase)
            crashed_pid = published_event["pid"]
            locator = _rows(
                workspace / ".bkyd" / "navigation" / "session-catalog.sqlite",
                "SELECT storage_relative_locator FROM nodes WHERE node_id = ?", (session_id,),
            )[0]["storage_relative_locator"]
            session_node = workspace / ".bkyd" / locator
            creation_database = session_node / "session-control.sqlite"
            record = _rows(creation_database, "SELECT * FROM thread_creation_records WHERE thread_creation_idempotency_key = ?", (delegation_id,))[0]
            intent = _rows(creation_database, "SELECT * FROM thread_execution_intents WHERE admission_idempotency_key = ?", (delegation_id,))[0]
            assert record["state"] == "published" and intent["state"] == "pending"
            assert json.loads(record["task_seed"])["gateway_id"] == gateway_id
            assert json.loads(record["task_seed"])["request_id"] == request_id
            assert len(state.requests) == 1, "初次 child 只能在冷启动后进入真实 Runner"
            (artifacts / "published-before-crash.json").write_text(json.dumps({"record": record, "intent": intent, "phase": published_event}, ensure_ascii=False, indent=2) + "\n")
            # 关键 child/intent 由真实 task 发布；只在观察到 owner 后计划后续模型响应。
            state.plan(session_id, record["child_thread_id"], _skill_reply("call_child_skill"),
                       _text_reply("COLD_CHILD_DONE"))
            state.plan(session_id, main_thread_id, _skill_reply("call_reply_skill"),
                       _text_reply("COLD_REPLY_DONE"))
            os.kill(crashed_pid, signal.SIGKILL)
        close_gateway_process(gateway)
        gateway = None
        control.release(delegation_id, phase)

        gateway = start_gateway_process(
            workspace_root=workspace, default_backend_url=None, port=port, backyard_home=home,
            artifacts_dir=artifacts / "gateway-restarted", asgi_app="tests.support.e2e_control.gateway_app:app",
            extra_env=state.environment,
        )
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=60, trust_env=False) as client:
            await wait_for_workspace_ready(client, workspace_id)
            assert (await client.get("/api/v1/workspace")).status_code == 200
            child_job = await _wait_job(client, intent["job_id"])
            assert child_job["status"] in {"completed", "succeeded"}, child_job
            assert child_job["thread_id"] == record["child_thread_id"]
            digest = runtime_source_operation_digest(session_id, main_thread_id, f"subagent-result:{delegation_id}")
            resolver = get_session_path_resolver(workspace / ".bkyd/sessions")
            thread_node = resolver.resolve_thread_node(session_id, main_thread_id)
            async with asyncio.timeout(30):
                while True:
                    # opened 仅表示输入已入队，尚不能证明结果 Job 已发布。
                    results = _rows(thread_node / "rollout" / "index.sqlite",
                        "SELECT job_id,composer_operation_id FROM execution_queue "
                        "WHERE composer_operation_id=? AND composer_result='opened' AND phase='terminal'", (f"result:{digest}",))
                    if results:
                        result, = results
                        break
                    await asyncio.sleep(0.05)
            reply = await _wait_job(client, result["job_id"])
            assert reply["status"] in {"completed", "succeeded"}, reply
            assert reply["thread_id"] == main_thread_id
            compiled_child = [event for event in control.events if event["phase"] == "agent.graph.compiled" and event.get("details", {}).get("thread_id") == record["child_thread_id"]]
            assert compiled_child and all(event["pid"] != crashed_pid for event in compiled_child)
            from tests.support.trace_storage import trace_bytes
            traces = [json.loads(line) for line in trace_bytes(session_node / "logs/traces/trace.sqlite").splitlines()]
            jobs = {event["job_id"]: event for event in traces if event["type"] == "job_created"}
            assert jobs[parent_job_id]["payload"]["request_id"] == request_id
            assert jobs[intent["job_id"]]["payload"]["gateway_id"] == gateway_id
            assert jobs[intent["job_id"]]["payload"]["request_id"] == request_id
            assert jobs[result["job_id"]]["payload"]["gateway_id"] == gateway_id
            assert jobs[result["job_id"]]["payload"]["request_id"] == request_id
            requests = [json.dumps(payload["messages"], ensure_ascii=False) for payload in state.requests]
            child_requests = [payload for payload in requests if "<delegated_task " in payload]
            reply_requests = [payload for payload in requests if "<generated_session_result " in payload]
            assert len(child_requests) == 2 and OLD_BODY.strip() in child_requests[1]
            assert len(reply_requests) == 2 and "COLD_CHILD_DONE" in reply_requests[0]
            assert OLD_BODY.strip() in reply_requests[1]
            assert len(state.requests) == len(state.call_ids) == 5
            assert all(request_id not in payload for payload in requests), "请求身份不得进入 Provider 正文"
            (artifacts / "restored-dispatch-and-reply.json").write_text(json.dumps({"child_job": child_job, "reply_job": reply, "result": result, "job_created": jobs, "compiled_child": compiled_child}, ensure_ascii=False, indent=2) + "\n")
    finally:
        if delegation_id is not None:
            control.release(delegation_id, phase)
        if gateway is not None:
            close_gateway_process(gateway)
        (artifacts / "model-requests.json").write_text(json.dumps(state.requests, ensure_ascii=False, indent=2) + "\n")
