"""真实通话委派给原工作区的工具模型，读取隔离桌面的单次提交回执。"""

import asyncio
import json
import os
import secrets
import shutil
import subprocess
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.core.workspace_identity import read_workspace_id
from tests.e2e.clients.web.cua_voice_inputs import desktop_target
from tests.e2e.clients.web.test_live_voice import configure_voice
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 工作台正式装具
)
from tests.integration.gateway.test_cua_driver_runtime import (
    _connected,
    _enable,
)
from tests.integration.gateway.test_cua_driver_runtime import (
    isolated_desktop as isolated_desktop,  # noqa: PLC0414 - 共用隔离显示
)
from tests.support.api_helpers import create_session
from tests.support.api_waiters import wait_for_workspace_ready
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.e2e_control.harness import E2ETestControlHarness
from tests.support.paths import chromium_temporary_environment
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.voice_exchange import digest


async def verify_public_history(client, session, thread, receipt):
    response = await client.post(f"/api/v1/sessions/{session}/threads/{thread}/history", json={
        "turn_ids": [receipt["turn_id"]], "include": ["final_response"],
    })
    data = response.raise_for_status().json()["data"]
    turn, = data["items"]
    assert data["thread_id"] == thread and turn["session_id"] == session and turn["turn_id"] == receipt["turn_id"]
    assert turn["composer_operation_id"] == receipt["operation_id"]
    final, = [item for item in turn["response_items"] if item["kind"] == "final_text"]
    assert final["status"] == "completed" and final["source"]["model_call_id"] == receipt["model_call_id"]
    assert digest(final["text"]) == receipt["public_sha256"]
    return turn["execution_id"]


def _verify_observation(events: list[dict], owner: dict, answer: str) -> dict:
    execution, = [event["details"] for event in events if event["phase"] == "execution.queue.started"]
    assert (execution["session_id"], execution["thread_id"]) == (owner["sessionId"], owner["threadId"])
    actions = []
    observations = []
    for event in events:
        if event["phase"] != "test.tool_result.accepted":
            continue
        details = event["details"]
        assert (details["session_id"], details["thread_id"]) == (owner["sessionId"], owner["threadId"])
        payload = details["item"]["payload"]
        assert event["operation_id"] == payload["tool_call_id"] and payload["execution_confirmed"]
        if payload["name"] == "search_tools":
            continue
        assert payload["name"] == "invoke_extension_tool"
        structured = payload["artifact"]["structured_content"]
        if "delivery" in structured:
            actions.append(event["operation_id"])
        if "elements" in structured and answer in json.dumps(payload["content"]):
            assert len(actions) == 2
            observations.append(event["operation_id"])
    assert len(actions) == 2 and observations
    return {"execution": execution["execution_id"], "actions": actions, "observations": observations}


@pytest.fixture
def mcp_plugin_vision():
    return True


def configure_desktop(workspace: Path, model_plan: str) -> dict:
    source = workspace / ".bkyd/workspace.jsonc"
    config = json.loads(source.read_bytes())
    configure_voice(config)
    settings = config["settings"]["workspace"]
    # 与语音共用隔离 Home 的官方凭据，录制仅接受无私有推理的工具流。
    settings["llm"]["providers"]["openai"]["models"][model_plan] = {
        "model": model_plan, "config_ref": "#/profiles/model.openai.desktop",
    }
    config["profiles"]["model.openai.desktop"] = {
        "extends": "context:provider/openai",
        "settings": {"model_options": {"api_mode": {
            "protocol": "chat_completions", "model_info": {"supports_function_calling": True, "supports_vision": True},
            "supports_reasoning": {"reasoning_content": False},
        }}},
    }
    # 仅此隔离场景一次返回一个工具调用，使下一次桌面操作能消费上一项的真实回执。
    primary = {"provider_id": "openai", "model_id": model_plan,
               "request_options": {"parameters": {"parallel_tool_calls": False}}}
    settings["llm"]["model_plans"]["default"]["primary"] = primary
    settings["mcp"] = {"servers": {}}
    agent = settings["agents"]["default"]
    agent["tools"].update(custom=[], denylist=["all"], allowlist=["search_tools", "extensions"])
    agent["instructions"]["system_prompt"] = (
        "Use one tool per response. Only background access to the single Cua- window is authorized. "
        "Never change focus, use coordinates, approve actions yourself or repeat an uncertain action.\n"
        'First call search_tools directly with {"tool_ids":["mcp__desktop__list_windows",'
        '"mcp__desktop__get_window_state","mcp__desktop__set_value","mcp__desktop__click"]}. '
        "Each subsequent invoke_extension_tool call requires exactly two top-level keys, tool_name and arguments. "
        "Put all fields including pid inside arguments. Never batch calls. Wait for each result. "
        "Replace P, W and R with observed integers, "
        "T with the complete element_token from the latest snapshot and V with the requested text.\n"
        '1. {"tool_name":"mcp__desktop__list_windows","arguments":{}}. Select the unique Cua- title, '
        "its pid P and window_id W. Ignore the Foreground- window.\n"
        '2. {"tool_name":"mcp__desktop__get_window_state","arguments":{"pid":P,"window_id":W}}. '
        'Find text "Message". Take its token T and ui_tree_revision R.\n'
        '3. {"tool_name":"mcp__desktop__set_value","arguments":{"pid":P,"window_id":W,'
        '"element_token":"T","ui_tree_revision":R,"value":"V"}}.\n'
        '4. Repeat step 2. Verify the Message value. Find push button "Submit" and take its NEW T and R.\n'
        '5. Click once with {"tool_name":"mcp__desktop__click","arguments":{"pid":P,"window_id":W,'
        '"element_token":"T","ui_tree_revision":R}}.\n'
        '6. Repeat step 2 and read the label that replaced "Waiting". Reply only with its two lowercase '
        "English words, no punctuation."
    )
    source.write_text(json.dumps(config, ensure_ascii=False))
    return {"window": [340, 180], "agent": agent["instructions"]["system_prompt"], "primary": primary}


@pytest.mark.upstream("voice", "model", model_plan="gpt-4.1-mini")
async def test_call_controls_desktop(
    request, e2e_service_ports, live_voice_upstream, upstream, isolated_desktop, tmp_path,
):
    live = live_voice_upstream
    context = TestRunContext.from_test_file(request.node.path).prepare()
    runtime = context.runtime_root_for_node(request.node.nodeid)
    port = e2e_service_ports.port
    base = f"http://127.0.0.1:{port(1)}"
    workspace = prepare_communication_workspace(
        replace(context, workspace_root=runtime / "workspace"), port(10), port(1), fresh_identity=True,
    )
    inputs = configure_desktop(workspace, upstream.model_plan)
    targets, verify = isolated_desktop
    title, window, receipts = targets[0]
    target = desktop_target(title, window)
    phrase = ("Ask the coding agent to use the desktop tools to type lemon in the message box. "
              "Click submit once and say the two new words.")
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    with ExitStack() as stack:
        audio = runtime / "microphone.wav"
        stack.callback(audio.unlink, missing_ok=True)
        await asyncio.to_thread(subprocess.run, [
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"flite=text='{phrase}':voice=slt",
            "-af", "adelay=12000:all=1,apad=pad_dur=1", "-ar", "48000", str(audio),
        ], check=True, timeout=20)
        # 场景的合成种子只交给窗口装具和播报断言。模型只能在点击之后看到回执。
        seed = secrets.randbelow(16)
        env, seed = live.scenario(request, upstream, operation="call", phrase=phrase, answer="",
            audio_sha256=sha256(audio.read_bytes()).hexdigest(), seed=seed,
            inputs=inputs,
            model_source=Path("configs/tests/model_stream/model_stream_cua_voice.jsonc"))
        receipts.with_suffix(".seed").write_text(str(seed))
        answer = ("orange", "yellow", "purple", "silver")[seed % 4] + " " + ("apple", "garden", "river", "window")[seed // 4]
        voice = json.loads(env["BACKYARD_TEST_VOICE_EXCHANGE"])
        env["BACKYARD_TEST_VOICE_EXCHANGE"] = json.dumps({**voice, "answer": answer, "tool_model": True, "desktop": target})
        control = E2ETestControlHarness(runtime / "control")
        control.start()
        stack.callback(control.close)
        with live.trace_start():
            gateway = await asyncio.to_thread(start_gateway_process, workspace_root=workspace, port=port(1),
                default_backend_url=None, backyard_home=live.home, artifacts_dir=live.artifacts_dir / "gateway",
                asgi_app="tests.support.e2e_control.gateway_app:app",
                extra_env={**control.environment, **env, "BACKYARD_WEB_ASSETS": str(assets),
                           "BACKYARD_DEFAULT_BACKEND_PORT": str(port(0)), "LITELLM_LOCAL_MODEL_COST_MAP": "true"})
        stack.callback(close_gateway_process, gateway)
        async with httpx.AsyncClient(base_url=base, headers=LOCAL_TOKEN_HEADERS, trust_env=False, timeout=90) as client:
            gateway_id = (await client.get("/api/gateway/health")).raise_for_status().json()["data"]["gateway_id"]
            workspace_id = read_workspace_id(workspace)
            client.headers.update({"X-Backyard-Target-Gateway-Id": gateway_id, "X-Backyard-Gateway-Id": gateway_id,
                                   "X-Backyard-Workspace-Id": workspace_id})
            await wait_for_workspace_ready(client, workspace_id)
            _, identity, process, *_ = await _enable(SimpleNamespace(client=client, gateway_id=gateway_id), tmp_path)
            catalog = "/api/v1/mcp/servers?refresh=false"
            intent = {"action": "register", "persistent": False, "server_id": "desktop", "operation_id": "voice-desktop",
                      "target": (await client.get(catalog)).raise_for_status().json()["target"],
                      "definition": {"transport": "plugin", "enabled": True,
                                     "service": {**identity, "gateway_id": gateway_id, "service_id": "mcp"}}}
            path = "/api/v1/mcp/registrations"
            preview = (await client.post(path + "/preview", json=intent)).raise_for_status().json()["data"]
            (await client.post(path, json={**intent, "preview_id": preview["preview_id"]})).raise_for_status()
            assert len((await _connected(client, catalog))["tools"]) == 5
            session = await create_session(client, "Voice desktop")
            thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]
            owner = {"gatewayId": gateway_id, "workspaceId": workspace_id, "sessionId": session,
                     "threadId": thread["thread_id"]}
            checkpoint = live.egress_checkpoint()
            temporary = stack.enter_context(chromium_temporary_environment(runtime / "browser-tmp"))
            browser = await asyncio.to_thread(subprocess.run, ["bun", "--no-env-file", "tests/e2e/clients/web/live_voice.mjs"],
                timeout=230, capture_output=True, env={key: os.environ[key] for key in ("HOME", "PATH", "LANG")
                    if key in os.environ} | temporary | {"BACKYARD_BROWSER_FIXTURE": json.dumps({
                        "mode": upstream.mode, "base": base, "owner": owner, "calling": True, "audio": str(audio),
                        "browser": shutil.which("chromium"), "answer": answer, "artifacts": str(live.artifacts_dir),
                        "desktop": True,
                    })})
            voice_receipt = json.loads((live.artifacts_dir / "voice-receipt.json").read_bytes())
            if voice_receipt["sent"]:
                live.verify_egress(checkpoint, "call")
            assert browser.returncode == 0, f"浏览器驱动退出 {browser.returncode}，请检查 live-result.json"
            assert receipts.read_text().splitlines() == ["lemon " + answer]
            verify(live.artifacts_dir)
            evidence = _verify_observation(control.events, owner, answer)
            (live.artifacts_dir / "desktop.json").write_text(json.dumps({**owner, **evidence, "answer": answer, "clicks": 1}))
            assert voice_receipt.get("confirmed") is True, "未收到与预期公开正文对应的同通话确认，见 voice-receipt.json"
            assert voice_receipt["accepted"] and voice_receipt["execution_id"] == evidence["execution"]
            assert await verify_public_history(client, session, thread["thread_id"], voice_receipt) == evidence["execution"]
            children = process.children(recursive=True)
    assert not process.is_running() and not any(child.is_running() for child in children)
