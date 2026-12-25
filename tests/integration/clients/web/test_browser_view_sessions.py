from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from app.core.workspace_identity import read_workspace_id
from app.domain.itemized.enums import CanonicalItemStatus, PayloadKind, SemanticKind
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式 Workbench 产物
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.rollout.web_boundary_seeding import (
    boundary_item,
    seed_boundary_turn,
    tool_call_payload,
    tool_result_payload,
)
from tests.support.session_catalog_owner import fixture_catalog_scope
from tests.support.workbench.view_backend import (
    browser_backend as browser_backend,  # noqa: PLC0414
)


def _seed_rollout(workspace_root: Path, session_id: str, count: int, *, failed_turn: int | None = None) -> None:
    """只准备浏览器视图恢复需要的展示历史；后台通知仍通过真实消息入口执行。"""
    sessions_dir = workspace_root / ".bkyd/sessions"
    with fixture_catalog_scope():
        for turn_index in range(1, count + 1):
            turn_id = f"job-{turn_index:04d}"
            if turn_index == failed_turn:
                seed_boundary_turn(sessions_dir, session_id=session_id, turn_id=turn_id,
                    user_content=f"用户问题 {turn_index}", items=(), outcome="failed", turn_status="failed")
                continue
            call_id = f"call-{turn_index:04d}"
            model_call_id = f"model-call-{turn_id}"
            name = "read_fixture"
            call = tool_call_payload(call_id, name, {"path": f"fixture/{turn_index:04d}.json"}, model_call_id=model_call_id)
            result = tool_result_payload(call_id, name, json.dumps({"turn": turn_index, "result": "fixture result"}), model_call_id=model_call_id)
            final_id = f"item-assistant-final-{turn_index:04d}"
            items = (
                boundary_item(item_id=f"item-assistant-tool-{turn_index:04d}", semantic_kind=SemanticKind.TOOL_CALL,
                    payload_kind=PayloadKind.TOOL_CALL, status=CanonicalItemStatus.COMPLETED,
                    payload=call, turn_id=turn_id, projection_identity=ItemProjectionIdentity(
                        model_call_id=model_call_id, block_id=call["tool_call_id"], block_index=0)),
                boundary_item(item_id=f"item-tool-result-{turn_index:04d}", semantic_kind=SemanticKind.TOOL_RESULT,
                    payload_kind=PayloadKind.TOOL_RESULT, status=CanonicalItemStatus.COMPLETED,
                    payload=result, turn_id=turn_id, wire_role="tool"),
                boundary_item(item_id=final_id, semantic_kind=SemanticKind.ASSISTANT_OUTPUT,
                    payload_kind=PayloadKind.TEXT, status=CanonicalItemStatus.COMPLETED,
                    payload=f"模型最终响应 {turn_index}", turn_id=turn_id),
            )
            seed_boundary_turn(sessions_dir, session_id=session_id, turn_id=turn_id,
                user_content=f"用户问题 {turn_index}", items=items, outcome="completed",
                turn_status="completed", final_item_id=final_id)


@pytest.fixture
async def browser_backend_client(
    browser_backend: tuple[str, Path, ModelStreamReplay],
) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=browser_backend[0],
        headers={"X-Local-Token": "local-dev-token", "X-Backyard-Workspace-Id": read_workspace_id(browser_backend[1])},
        timeout=60,
    ) as client:
        yield client


async def _create_session(client: httpx.AsyncClient, title: str) -> str:
    response = await client.post("/api/v1/sessions", json={"title": title})
    assert response.status_code == 200, response.text
    return str(response.json()["data"]["session_id"])




@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["views", "cached-composer"])
async def test_browser_views_restore_locally_and_isolate_browser_contexts(
    request: pytest.FixtureRequest,
    browser_backend: tuple[str, Path, ModelStreamReplay],
    browser_backend_client: httpx.AsyncClient,
    scenario: str,
) -> None:
    project_root = Path.cwd().resolve()
    web_workbench_assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    chromium_path = (
        os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
        or shutil.which("google-chrome")
    )
    if chromium_path is None:
        pytest.fail("浏览器持久视图集成需要 Chromium")
    scope = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    session_id = await _create_session(browser_backend_client, "浏览器本地视图会话")
    notification_session_id = await _create_session(browser_backend_client, "后台回复会话")
    _seed_rollout(browser_backend[1], session_id, count=8, failed_turn=7 if scenario == "cached-composer" else None)
    session = await browser_backend_client.get(f"/api/v1/sessions/{session_id}")
    assert session.status_code == 200, session.text
    session_owner = session.json()["data"]
    main_thread = await browser_backend_client.get(f"/api/v1/sessions/{notification_session_id}/main-thread")
    assert main_thread.status_code == 200, main_thread.text
    notification_thread_id = main_thread.json()["data"]["thread_id"]
    history = await browser_backend_client.post(
        f"/api/v1/sessions/{notification_session_id}/threads/{notification_thread_id}/history", json={},
    )
    assert history.status_code == 200, history.text
    assert history.json()["data"]["items"] == [], "通知会话的执行状态必须由后续真实消息产生"
    port_block = integration_ports_for_file(Path(request.node.fspath))
    replay = browser_backend[2]
    model_url = f"http://127.0.0.1:{port_block.port(10)}/v1/chat/completions"
    interactions = [build_cassette(
        asset_id=f"browser-view-background-notification-{stage}", model="e2e-stub-model",
        url=model_url,
        frames=chat_completion_frames(response_id=f"chatcmpl-browser-view-{stage}", model="e2e-stub-model",
            deltas=({"role": "assistant", "content": reply},), finish_reason="stop"),
    ).raw["interactions"][0] for stage, reply in (
        ("unopened", "未打开时生成的回复。"), ("background", "已打开会话的后台回复。"),
    )]
    call_ids = replay.control.plan_model_calls(notification_session_id, notification_thread_id, interactions)
    gateway = start_gateway_process(
        workspace_root=browser_backend[1], default_backend_url=browser_backend[0], port=port_block.port(20),
        extra_env={"BACKYARD_WEB_ASSETS": str(web_workbench_assets)},
    )
    artifacts = scope.artifacts_dir
    result_path = artifacts / "browser-view-sessions-result.json"
    screenshot_path = artifacts / "browser-view-sessions-failure.png"
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS, timeout=60) as client:
            workspaces = await client.get("/api/gateway/workspaces")
            assert workspaces.status_code == 200, workspaces.text
            active = workspaces.json()["data"]["active_workspace"]
            workspace_id = active["workspace_id"]
            gateway_id = active["gateway_id"]
            assert workspace_id == session_owner["workspace_id"]
            health = await client.get("/api/gateway/health")
            assert health.status_code == 200, health.text
            assert health.json()["data"]["gateway_id"] == gateway_id
        environment = os.environ | {
            "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
            "BACKYARD_BROWSER_VIEW_SCENARIO": scenario,
            "BACKYARD_BROWSER_WORKSPACE_ID": workspace_id,
            "BACKYARD_BROWSER_GATEWAY_ID": gateway_id,
            "BACKYARD_BROWSER_OWNER": json.dumps(session_owner),
            "BACKYARD_BROWSER_NOTIFICATION_SESSION_ID": notification_session_id,
            "BACKYARD_BROWSER_NOTIFICATION_THREAD_ID": notification_thread_id,
            "BACKYARD_BROWSER_MODEL_URL": model_url,
            "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
            "BACKYARD_BROWSER_SCREENSHOT_PATH": str(screenshot_path),
            "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium_path,
        }
        with chromium_temporary_environment(scope.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary_environment:
            browser_result = await asyncio.to_thread(
                subprocess.run, ["bun", "tests/integration/clients/web/browser_view_sessions.mjs"],
                cwd=project_root, env=environment | temporary_environment | replay.control.environment, capture_output=True, text=True,
                timeout=180, check=False,
            )
        (artifacts / "browser-process.json").write_text(json.dumps({"exit_code": browser_result.returncode}) + "\n", encoding="utf-8")
        (artifacts / "browser.stdout.log").write_text(browser_result.stdout, encoding="utf-8")
        (artifacts / "browser.stderr.log").write_text(browser_result.stderr, encoding="utf-8")
        assert browser_result.returncode == 0, f"浏览器视图集成失败:\n{browser_result.stdout}\n{browser_result.stderr}\n{result_path}\n{screenshot_path}"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        assert result["classification"] == "Integration"
        recovery = result["historyRecovery"]
        assert [item["expectCache"] for item in recovery] == [False, True]
        for item in recovery:
            assert item["sessionId"] == session_id
            assert item["workspaceId"] == session_owner["workspace_id"]
            assert item["threadId"] == session_owner["thread_id"]
            assert item["heldRequests"]
            assert all(held["workspaceId"] == workspace_id and held["gatewayId"] == gateway_id
                       for held in item["heldRequests"])
            assert all(held["threadId"] == session_owner["thread_id"] for held in item["heldRequests"])
            assert item["requestId"]
            assert item["liveAfterSync"] is True
        assert recovery[0]["cachedTurnIds"] == []
        assert recovery[0]["cachedActionsDisabled"] is None
        assert recovery[1]["cachedActionsDisabled"] is True
        assert recovery[1]["draftPreserved"] is True
        assert recovery[1]["cachedControlCount"] > 0
        assert recovery[1]["cachedTurnIds"]
        assert set(recovery[1]["cachedTurnIds"]) <= {f"job-{index:04d}" for index in range(1, 9)}
        assert result["pageErrors"] == []
        if scenario == "cached-composer":
            return
        for key in ("localCredentialAccess", "viewRestoredAfterReload", "viewRestoredInNewPage", "browserContextsIsolated",
                    "historyCacheBeforeSync", "historyCacheContextsIsolated", "unopenedSessionUnread",
                    "backgroundReplyUnread", "unreadPagesIsolated",
                    "noPrivateActivityContent", "noServerViewWrites"):
            assert result[key] is True, key
        read_proof = result["unreadReadProof"]
        assert read_proof["unopenedEventId"]
        for proof in (read_proof["opened"], read_proof["search"]):
            assert proof["requestId"]
            assert proof["workspaceId"] == workspace_id
            assert proof["gatewayId"] == gateway_id
            assert proof["sessionId"] == notification_session_id
        assert read_proof["opened"]["threadId"] == notification_thread_id
        recordings = {path.stem: path for path in replay.artifacts.glob("*.json")}
        live = result["sharedBodyObservation"]
        assert live["subscriptions"] == [1, 1]
        assert live["cancellations"] == [1, 0]
        assert live["restored"] is True
        settlement = read_proof["streamSettlement"]
        assert [(proof["returnBeforeSettlement"], proof["unreadOnSettlement"]) for proof in settlement] == [
            (False, True), (True, False),
        ]
        assert all(proof["jobId"] for proof in settlement)
        assert set(recordings) == {*call_ids, live["toolCallId"], live["callId"], *(proof["callId"] for proof in settlement)}
        for call_id, content in zip(call_ids, ("未打开会话的保密正文", "已打开但在后台的测试消息"), strict=True):
            recorded = json.loads(recordings[call_id].read_text())
            assert recorded["identity"] == {
                "session_id": notification_session_id, "thread_id": notification_thread_id, "model_call_id": call_id,
            }
            assert recorded["request"]["stream"] is True
            assert content in json.dumps(recorded["request"]["messages"], ensure_ascii=False)
    finally:
        close_gateway_process(gateway)
