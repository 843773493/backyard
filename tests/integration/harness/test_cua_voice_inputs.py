"""独立桌面装具的焦点、窗口及本次工具引用。"""

import json
import subprocess
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from app.core.workspace_identity import read_workspace_id
from app.testing.model_stream.errors import ModelStreamMatchError
from tests.e2e.clients.web.cua_voice_inputs import desktop_inputs, desktop_target
from tests.e2e.clients.web.test_cua_voice import (
    configure_desktop,
    verify_public_history,
)
from tests.harness.python.run_context import TestRunContext
from tests.integration.gateway.test_cua_driver_runtime import (
    isolated_desktop as isolated_desktop,  # noqa: PLC0414 - 复用隔离显示
)
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done, wait_for_workspace_ready
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.model_stream.config import model_stream_replay
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.voice_exchange import digest


@pytest.fixture
def mcp_plugin_vision():
    return True


def test_desktop_inputs_require_original_focus_and_geometry(isolated_desktop, monkeypatch):
    targets, _ = isolated_desktop
    title, window, receipts = targets[0]
    target = desktop_target(title, window)
    wid = str(window["window_id"])

    def check():
        return desktop_inputs({"messages": [], "parallel_tool_calls": False}, None, target=target, searches={})

    assert check() == ()
    subprocess.run(["xdotool", "windowactivate", "--sync", wid], check=True, timeout=5)
    with pytest.raises(ModelStreamMatchError):
        check()
    subprocess.run(["xdotool", "windowactivate", "--sync", str(target["foreground"]),
                    "windowmove", "--sync", wid, "150", "150"], check=True, timeout=5)
    with pytest.raises(ModelStreamMatchError):
        check()
    monkeypatch.delenv("DISPLAY")
    with pytest.raises(ModelStreamMatchError):
        check()
    assert not receipts.exists()


async def test_desktop_tool_request_is_serial(request):
    """真实工作区以原模型方案构造 Chat 请求，只有 SDK 的 HTTP 响应来自手写回放。"""
    context = TestRunContext.from_test_file(request.node.path).prepare()
    runtime = context.runtime_root_for_node(request.node.nodeid)
    port = integration_ports_for_file(request.node.path).port
    workspace = prepare_communication_workspace(
        replace(context, workspace_root=runtime / "workspace"), port(10), port(1), fresh_identity=True,
    )
    template = Path("tests/fixtures/model_stream/handwritten/openai_chat/cua-voice.json")
    entry, = json.loads(template.read_bytes())["interactions"]
    model = entry["request"]["match"]["model"]
    configure_desktop(workspace, model)
    with ExitStack() as stack:
        replay = stack.enter_context(model_stream_replay(
            context.artifacts_dir, runtime_root=runtime, business_assertion="cua-voice-tool-parameters",
        ))
        gateway = start_gateway_process(
            workspace_root=workspace, port=port(1), default_backend_url=None,
            backyard_home=context.backyard_home_for_node(request.node.nodeid),
            artifacts_dir=context.artifacts_dir / "gateway", asgi_app="tests.support.e2e_control.gateway_app:app",
            extra_env={**replay.environment, "OPENAI_API_KEY": "synthetic-voice", "LITELLM_LOCAL_MODEL_COST_MAP": "true",
                       "BACKYARD_DEFAULT_BACKEND_PORT": str(port(0))},
        )
        stack.callback(close_gateway_process, gateway)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port(1)}", headers=LOCAL_TOKEN_HEADERS,
                                     trust_env=False, timeout=90) as client:
            gateway_id = (await client.get("/api/gateway/health")).raise_for_status().json()["data"]["gateway_id"]
            workspace_id = read_workspace_id(workspace)
            client.headers.update({"X-Backyard-Target-Gateway-Id": gateway_id, "X-Backyard-Gateway-Id": gateway_id,
                                   "X-Backyard-Workspace-Id": workspace_id})
            await wait_for_workspace_ready(client, workspace_id)
            session = await create_session(client, "Serial desktop tools")
            thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]
            call, = replay.control.plan_model_calls(session, thread["thread_id"], [entry])
            response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
                "message": {"content": "测试串行工具参数"}, "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            await wait_for_job_done(client, response.raise_for_status().json()["data"]["job_id"])
            body = json.loads((replay.artifacts / f"{call}.json").read_bytes())["request"]
            assert body["model"] == model and body["stream"] and body["parallel_tool_calls"] is False
            assert {tool["function"]["name"] for tool in body["tools"]} == {"search_tools", "invoke_extension_tool"}
            assert await verify_public_history(client, session, thread["thread_id"], {
                **response.json()["data"], "model_call_id": call, "public_sha256": digest("基础回放"),
            })


def test_desktop_playback_requires_one_unambiguous_phrase():
    subprocess.run(["bun", "--no-env-file", "-e", """
        import assert from 'node:assert/strict';
        import { desktopMarker } from './tests/e2e/clients/web/voice_playback.mjs';
        const segment = text => 'lavfi.asr.text=' + text;
        for (const color of ['orange', 'yellow', 'purple', 'silver']) {
          for (const noun of ['apple', 'garden', 'river', 'window']) {
            const phrase = color + ' ' + noun;
            assert.equal(desktopMarker(segment('the two words are ' + phrase)), phrase);
          }
        }
        for (const text of ['', 'yellow apples', 'xyellow apple', 'yellow', 'apple',
                            'yellow apple purple river', 'yellow\\n' + segment('apple')]) {
          assert.equal(desktopMarker(segment(text)), null);
        }
    """], check=True, timeout=10)
