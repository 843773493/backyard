"""真实附件上传、模型处理与 Web 目录编辑；模型边界复用 model_stream。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import cast
from uuid import uuid4

import commentjson
import httpx
import pytest
from backyard_process_runtime import bounded_command_args

from app.core.resource_uri import file_uri_child, parse_resource_uri
from app.core.workspace_identity import read_workspace_id
from app.services.infrastructure.file_transfers.up2k import wire_chunk_hash
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 完整 Workbench 产物
)
from tests.integration.backend.sessions.rollout_context.test_execution_history_storage import (
    history_target as history_target,  # noqa: PLC0414
)
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS


@pytest.fixture(autouse=True)
def attachment_web_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = os.getenv("BACKYARD_SOURCE_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    assert (assets / "version.json").is_file(), assets
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))

@pytest.fixture
async def attachment_case(history_target, request) -> AsyncIterator[tuple]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{history_target.gateway_port}",
                                 headers=LOCAL_TOKEN_HEADERS, timeout=60) as client:
        yield client, context, history_target.workspace, history_target.replay


@pytest.fixture
def integration_workspace_config_path(integration_workspace_config_path: str) -> str:
    path = Path(integration_workspace_config_path)
    config = commentjson.loads(path.read_text(encoding="utf-8"))
    llm = config["settings"]["workspace"]["llm"]
    llm["providers"]["primary"]["models"]["replay"] = {
        "model": "e2e-replay-review-model", "config_ref": "context:provider/primary",
    }
    llm["model_plans"]["replay"] = {
        "name": "历史审查方案", "primary": {"provider_id": "primary", "model_id": "replay"},
    }
    model_info = config["profiles"]["provider.primary"]["settings"]["model_options"]["api_mode"]["model_info"]
    model_info["supports_vision"] = True
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return str(path)


@pytest.mark.asyncio
async def test_composer_uploads_before_send_and_replaces_reference_on_replay(attachment_case, request) -> None:
    client, context, workspace, replay = attachment_case
    health = (await client.get("/api/gateway/health")).json()["data"]
    active = (await client.get("/api/gateway/workspaces")).json()["data"]["active_workspace"]
    client.headers["X-Backyard-Target-Gateway-Id"] = health["gateway_id"]
    client.headers["X-Backyard-Workspace-Id"] = active["workspace_id"]
    session = await create_session(client, "附件独立上传验收")
    thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]
    other_session = await create_session(client, "切换后不接收原草稿")
    other_thread = (await client.get(f"/api/v1/sessions/{other_session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    config = commentjson.loads((workspace / ".bkyd/workspace.jsonc").read_text())
    provider = config["settings"]["workspace"]["llm"]["providers"]["primary"]
    model = provider["models"]["default"]["model"]
    replay_model = provider["models"]["replay"]["model"]
    endpoint = config["profiles"]["provider.primary"]["settings"]["model_options"]["endpoint"]
    call_ids = replay.control.plan_model_calls(session, thread, [
        cast(list[dict[str, object]], build_cassette(
            asset_id="composer-preupload", model=model, url=endpoint + "/chat/completions",
            frames=chat_completion_frames(response_id=f"chatcmpl-preupload-{index}", model=model,
                deltas=({"role": "assistant", "content": reply},), finish_reason="stop"),
        ).raw["interactions"])[0]
        for index, (model, reply) in enumerate((
            (model, "附件已通过独立上传进入消息。"),
            (model, "第二轮附件已收到。"),
            (replay_model, "替换的图片已收到。"),
        ))
    ])
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "附件上传 Web 验收需要 Chromium"
    environment = {**os.environ, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
        "BACKYARD_BROWSER_BASE_URL": str(client.base_url).rstrip("/"),
        "BACKYARD_BROWSER_FIXTURE": json.dumps({"gatewayId": health["gateway_id"], "workspaceId": active["workspace_id"],
            "sessionId": session, "threadId": thread, "otherSessionId": other_session, "otherThreadId": other_thread}),
        "BACKYARD_BROWSER_WORKSPACE": str(workspace),
        "BACKYARD_BROWSER_RESULT_PATH": str(context.artifacts_dir / "preupload.json"),
        "BACKYARD_BROWSER_SCREENSHOT_PATH": str(context.artifacts_dir / "preupload.png"),
    }
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "240", "--",
               "bun", "tests/integration/clients/web/attachment_uploads.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        process = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            env={**environment, **temporary}, capture_output=True, text=True, check=False)
    (context.artifacts_dir / "preupload.stdout.raw").write_text(process.stdout)
    (context.artifacts_dir / "preupload.stderr.raw").write_text(process.stderr)
    assert process.returncode == 0, process.stdout + process.stderr
    result = json.loads((context.artifacts_dir / "preupload.json").read_text())
    assert result["restored"] and result["removed"] and result["replayed"] and result["pageErrors"] == []
    await wait_for_job_done(client, result["jobId"])
    job = await client.get(f'/api/v1/jobs/{result["jobId"]}')
    assert job.status_code == 200, job.text
    assert job.json()["data"]["entry_agent"] == "reviewer"
    wire = json.loads((replay.artifacts / f"{call_ids[-1]}.json").read_text())["request"]
    assert wire["model"] == replay_model
    media_input, = [
        message for message in wire["messages"]
        if message["role"] == "user" and isinstance(message["content"], list)
        and any(block["type"] == "image_url" for block in message["content"])
    ]
    assert any(
        block["type"] == "image_url" and block["image_url"]["url"].startswith("data:image/")
        for block in media_input["content"]
    )
    assert "replacement.jpg" in json.dumps(media_input, ensure_ascii=False)
    wire_text = json.dumps(wire["messages"], ensure_ascii=False)
    assert "source.txt" not in wire_text and "later.txt" not in wire_text


@pytest.mark.asyncio
async def test_queued_attachment_edit_reuses_references_across_browsers(attachment_case, request) -> None:
    client, context, workspace, replay = attachment_case
    health = (await client.get("/api/gateway/health")).raise_for_status().json()["data"]
    active = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]["active_workspace"]
    client.headers["X-Backyard-Target-Gateway-Id"] = health["gateway_id"]
    client.headers["X-Backyard-Workspace-Id"] = active["workspace_id"]
    session = await create_session(client, "跨端编辑排队附件")
    thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    config = commentjson.loads((workspace / ".bkyd/workspace.jsonc").read_text())
    model = config["settings"]["workspace"]["llm"]["providers"]["primary"]["models"]["default"]["model"]
    endpoint = config["profiles"]["provider.primary"]["settings"]["model_options"]["endpoint"]
    queued_calls = replay.control.plan_model_calls(session, thread, [
        build_cassette(
            asset_id="composer-queue-edit", model=model, url=endpoint + "/chat/completions",
            frames=chat_completion_frames(response_id=f"chatcmpl-queue-edit-{index}", model=model,
                deltas=({"role": "assistant", "content": reply},), finish_reason="stop"),
        ).raw["interactions"][0]
        for index, reply in enumerate(("开始排空队列。", "已收到保留的图片。"))
    ])
    ports = integration_ports_for_file(Path(request.node.path))
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "排队附件跨端编辑验收需要 Chromium"
    result_path = context.artifacts_dir / "queue-attachment-edit.json"
    environment = {**os.environ, **replay.environment, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
        "BACKYARD_BROWSER_BASE_URL": str(client.base_url).rstrip("/"),
        "BACKYARD_BROWSER_FIXTURE": json.dumps({"gatewayId": health["gateway_id"], "workspaceId": active["workspace_id"],
            "sessionId": session, "threadId": thread, "queueGate": queued_calls[0]}),
        "BACKYARD_BROWSER_CDP_PORT": str(ports.port(22)),
        "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
    }
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "240", "--",
               "bun", "tests/integration/clients/web/queued_attachment_edit.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        process = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            env={**environment, **temporary}, capture_output=True, text=True, check=False)
    (context.artifacts_dir / "queue-attachment-edit.stdout.raw").write_text(process.stdout)
    (context.artifacts_dir / "queue-attachment-edit.stderr.raw").write_text(process.stderr)
    assert process.returncode == 0, process.stdout + process.stderr
    result = json.loads(result_path.read_text())
    assert result["stage"] == "completed" and result["pageErrors"] == []
    queue_wire = json.loads((replay.artifacts / f"{queued_calls[-1]}.json").read_text())["request"]
    queue_text = json.dumps(queue_wire["messages"], ensure_ascii=False)
    assert "queued-image.jpg" in queue_text and "queued-drop.txt" not in queue_text


@pytest.mark.asyncio
async def test_attachment_directory_shortcut_and_derived_edit_survive_web_reload(attachment_case, request) -> None:
    client, context, workspace, replay = attachment_case
    health = await client.get("/api/gateway/health")
    assert health.status_code == 200, health.text
    gateway_id = health.json()["data"]["gateway_id"]
    listing = await client.get("/api/gateway/workspaces")
    assert listing.status_code == 200, listing.text
    active = listing.json()["data"]["active_workspace"]
    workspace_id = active["workspace_id"]
    assert active == {"gateway_id": gateway_id, "workspace_id": read_workspace_id(workspace)}
    client.headers["X-Backyard-Target-Gateway-Id"] = gateway_id
    client.headers["X-Backyard-Workspace-Id"] = workspace_id
    session = await create_session(client, "附件目录浏览与编辑")
    main = await client.get(f"/api/v1/sessions/{session}/main-thread")
    assert main.status_code == 200, main.text
    thread = main.json()["data"]["thread_id"]
    config = commentjson.loads((workspace / ".bkyd/workspace.jsonc").read_text())
    provider = config["settings"]["workspace"]["llm"]["providers"]["primary"]
    model = provider["models"]["default"]["model"]
    endpoint = config["profiles"]["provider.primary"]["settings"]["model_options"]["endpoint"]

    def plan(replies: list[dict[str, object]]) -> list[str]:
        return replay.control.plan_model_calls(session, thread, [cast(list[dict[str, object]], build_cassette(
            asset_id="attachment-directory-web", model=model,
            url=endpoint + "/chat/completions",
            frames=chat_completion_frames(
                response_id=f"chatcmpl-directory-{index}", model=model,
                deltas=({"role": "assistant", **reply},),
                finish_reason="tool_calls" if "tool_calls" in reply else "stop",
            ),
        ).raw["interactions"])[0] for index, reply in enumerate(replies)])

    original = "上传原件保持不变 Ω\n"
    calls = plan([{"content": "附件目录已收到。"}])
    sent = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "读取目录说明，保留原件。", "attachments": [{
            "file_id": "inline:source", "name": "source.txt", "content_type": "text/plain",
            "data_url": "data:text/plain;base64," + base64.b64encode(original.encode()).decode(),
        }]}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert sent.status_code == 200, sent.text
    await wait_for_job_done(client, sent.json()["data"]["job_id"])
    history = await client.post(f"/api/v1/sessions/{session}/history", json={"direction": "head", "turns": 10})
    assert history.status_code == 200, history.text
    attachment, = history.json()["data"]["items"][0]["user_messages"][0]["attachments"]
    derived = file_uri_child(attachment["directory_uri"], "derived", "result.txt")
    content = "模型生成的派生文件 Ω\n"
    edited = "浏览器修改后的派生文件 Ω\n"
    calls += plan([{"tool_calls": [{"index": 0, "id": "write-directory-result", "type": "function", "function": {
        "name": "write_file", "arguments": json.dumps({"file_path": derived, "content": content}),
    }}]}, {"content": "派生文件已生成。"}])
    sent = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "在附件目录的派生区写入处理结果。"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert sent.status_code == 200, sent.text
    await wait_for_job_done(client, sent.json()["data"]["job_id"])
    wire = json.loads((replay.artifacts / (calls[0] + ".json")).read_text())["request"]
    manifest = json.dumps(wire, ensure_ascii=False)
    for value in (attachment["directory_uri"], attachment["file_id"], file_uri_child(attachment["directory_uri"], "derived"), "保留原件"):
        assert value in manifest
    assert str(workspace) not in manifest
    normalized = parse_resource_uri(attachment["directory_uri"], local_gateway_id=gateway_id).display_uri
    files = (await client.get("/api/v1/workspace/files/roots")).raise_for_status().json()["data"]
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium") or shutil.which("chromium-browser")
    assert chromium is not None, "附件目录 Web 验收需要 Chromium"
    result_path = context.artifacts_dir / "attachment-directory-browser.json"
    environment = {**os.environ,
        "BACKYARD_BROWSER_BASE_URL": str(client.base_url).rstrip("/"),
        "BACKYARD_BROWSER_FIXTURE": json.dumps({"gatewayId": gateway_id, "workspaceId": workspace_id, "sessionId": session, "threadId": thread,
            "directoryUri": normalized, "workspaceUri": files["workspace_uri"], "workspacePath": str(workspace),
            "attachment": attachment, "content": content, "edited": edited}),
        "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
        "BACKYARD_BROWSER_SCREENSHOT_PATH": str(context.artifacts_dir / "attachment-directory-browser.png"),
        "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
    }
    temporary = context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp"
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "220", "--",
               "bun", "tests/integration/clients/web/attachment_directory.mjs"]
    with chromium_temporary_environment(temporary) as temporary_environment:
        process = await asyncio.to_thread(subprocess.run,
            command, cwd=context.project_root, env={**environment, **temporary_environment},
            capture_output=True, text=True, check=False, timeout=235,
        )
    (context.artifacts_dir / "browser.stdout.raw").write_text(process.stdout)
    (context.artifacts_dir / "browser.stderr.raw").write_text(process.stderr)
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": process.returncode}) + "\n")
    assert process.returncode == 0, process.stdout + process.stderr
    proof = json.loads(result_path.read_text())
    assert proof["reopened"] and proof["saved"] and proof["viewRestored"]
    assert proof["ordinaryFiles"] == {"dualObservation": True, "recovered": True, "afterPeerClose": True}
    assert proof["idle"]["durationMs"] >= 60_000
    assert proof["pageErrors"] == proof["settingsFailures"] == []
    settings = await client.get(f"/api/v1/sessions/{session}/file-tree-settings")
    assert settings.status_code == 200, settings.text
    shortcut, = settings.json()["data"]["session_shortcuts"]
    assert shortcut["path"] == normalized
    fresh = await create_session(client, "附件快捷路径不扩散")
    other = await client.get(f"/api/v1/sessions/{fresh}/file-tree-settings")
    assert other.status_code == 200 and other.json()["data"]["session_shortcuts"] == [], other.text
    for uri, expected in ((attachment["file_id"], original), (derived, edited)):
        response = await client.get("/api/v1/workspace/files/content", params={"path": uri})
        assert response.status_code == 200 and response.json()["data"]["content"] == expected, response.text


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="验证目标 Backend 硬退出")
async def test_attachment_ingest_publication_survives_lost_transfer_receipt(history_target, attachment_case) -> None:
    client, context, workspace, replay = attachment_case
    active = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]["active_workspace"]
    client.headers.update({"X-Backyard-Target-Gateway-Id": active["gateway_id"], "X-Backyard-Workspace-Id": active["workspace_id"]})
    session = await create_session(client, "附件交付后硬退出")
    thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    phase = "attachment.ingest.published"
    root = "/api/v1/workspace/files/transfers"
    operation = "op_" + uuid4().hex
    task = f"{root}/{operation}"
    raw = "原件已持久化，响应仍在等待".encode()
    chunk = wire_chunk_hash(raw)
    key = uuid4().hex
    client_id = uuid4().hex
    manifest = {"path": "hard-restart.txt", "size": len(raw), "hashes": [chunk]}
    start = {"operation_id": operation, "result_key": key, "client_id": client_id, "session_id": session,
             "thread_id": thread, "file": manifest, "content_type": "text/plain"}
    (await client.post(root + "/attachments", json=start)).raise_for_status()
    claim = (await client.post(task + "/claim", json={"client_id": client_id, "files": [manifest]})).raise_for_status().json()
    sender = {"X-Backyard-Upload-Sender": claim["data"]["sender"]}
    (await client.post(task + "/parts/0/handshake", headers=sender)).raise_for_status()
    (await client.post(task + "/parts/0/chunk", content=raw,
                       headers={**sender, "X-Backyard-Upload-Hash": chunk})).raise_for_status()
    ingest_id = "attkey_" + hashlib.sha256(f"{session}|{thread}|draft_{operation}|0".encode()).hexdigest()
    replay.control.arm(ingest_id, phase)
    in_flight = asyncio.create_task(client.post(task + "/complete", headers=sender))
    cancellation = None
    try:
        await asyncio.to_thread(replay.control.acknowledged, ingest_id, phase, 12)
        cancellation = asyncio.create_task(client.post(task + "/cancel"))
        before = (await client.get(task)).raise_for_status().json()["data"]
        assert before["state"] == "processing"
        assert not cancellation.done(), "并发取消必须先等原交付结算"
        assert history_target.backend is not None
        history_target.backend.process.kill()
        await asyncio.to_thread(history_target.backend.process.wait, 8)
    finally:
        replay.control.release(ingest_id, phase)
        lost = await in_flight
        if cancellation is not None:
            await cancellation
    assert lost.status_code >= 500, lost.text
    await asyncio.to_thread(history_target.restart)
    result = (await client.get(task, headers={"X-Backyard-Attachment-Result-Key": key})).raise_for_status().json()["data"]
    assert result["state"] == "committed" and result["queue_seq"] == before["queue_seq"]
    cancelled_after_recovery = (await client.post(task + "/cancel")).raise_for_status().json()["data"]
    assert cancelled_after_recovery["state"] == "committed" and cancelled_after_recovery["queue_seq"] == result["queue_seq"]
    content = await client.get(f"/api/v1/sessions/{session}/attachments/content",
                               params={"file_id": result["result"]["file_id"]})
    assert content.status_code == 200 and content.content == raw
    assert not (workspace / ".bkyd/navigation/workspace-up2k" / operation).exists()
    (context.artifacts_dir / "attachment-delivery-recovery.json").write_text(json.dumps({
        "processing": before, "recovered": result, "original_sha256": hashlib.sha256(content.content).hexdigest(),
    }), encoding="utf-8")
