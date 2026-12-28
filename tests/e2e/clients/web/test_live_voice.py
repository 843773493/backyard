"""真实 Composer 到原 Thread，语音按本次场景录放，编程模型固定回放。"""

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

import commentjson
import httpx
import pytest

from app.core.workspace_identity import read_workspace_id
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.upstream import UpstreamSelection
from tests.harness.python.web_workbench import source_workbench_assets
from tests.support.api_helpers import create_session
from tests.support.communication.cases import CommunicationCase, _tool
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.model_stream.config import model_stream_replay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import TestFilePorts
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.voice_live_upstream import LiveVoiceUpstream


def configure_voice(config: dict) -> None:
    dev = commentjson.loads(Path("configs/workspace_dev.jsonc").read_text(encoding="utf-8"))
    settings = config["settings"]["workspace"]
    original = dev["settings"]["workspace"]
    settings["voice"] = original["voice"]
    settings["llm"]["providers"]["openai"] = original["llm"]["providers"]["openai"]
    for key in ("provider.openai", "model.openai.gpt-transcribe", "model.openai.gpt-live-1.2"):
        config["profiles"][key] = dev["profiles"][key]
    assert config["profiles"]["provider.openai"]["settings"]["model_options"]["endpoint"] == "https://api.openai.com/v1"
    config["settings"]["network"] = {"proxy": {"mode": "environment"}}


@pytest.mark.upstream("voice")
@pytest.mark.parametrize("operation", ["transcription", "call"])
async def test_live_voice(
    request: pytest.FixtureRequest, live_voice_upstream: LiveVoiceUpstream, e2e_service_ports: TestFilePorts,
    operation: str, upstream: UpstreamSelection,
) -> None:
    live = live_voice_upstream
    context = TestRunContext.from_test_file(request.node.path).prepare()
    runtime = context.runtime_root_for_node(request.node.nodeid)
    port = e2e_service_ports.port
    workspace = prepare_communication_workspace(
        replace(context, workspace_root=runtime / "workspace"), port(10), port(1), fresh_identity=True,
    )
    source = workspace / ".bkyd/workspace.jsonc"
    config = json.loads(source.read_text(encoding="utf-8"))
    configure_voice(config)
    source.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    browser = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert browser and shutil.which("ffmpeg"), "真实语音验收需要 Chromium 和带 flite 的 ffmpeg"
    base = f"http://127.0.0.1:{port(1)}"
    calling = operation == "call"
    marker = secrets.choice(["orange", "yellow", "purple", "silver"]) + " " + secrets.choice(["apple", "garden", "river", "window"])
    phrase = ("Ask the coding agent to read the file voice dot text in this workspace and say the two English words."
              if calling else "Please check the silver window.")
    with ExitStack() as stack:
        audio = runtime / "utterance.wav"
        stack.callback(audio.unlink, missing_ok=True)
        await asyncio.to_thread(subprocess.run, [
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"flite=text='{phrase}':voice=slt",
            "-af", f"adelay={12000 if calling else 400}:all=1,apad=pad_dur=1", "-ar", "48000", str(audio),
        ], check=True, timeout=20)
        answer = marker if calling else "edited text received"
        voice_environment, _ = live.scenario(
            request, upstream, operation=operation, phrase=phrase, answer=answer,
            audio_sha256=sha256(audio.read_bytes()).hexdigest(),
        )
        assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
        replay = stack.enter_context(model_stream_replay(
            live.artifacts_dir, runtime_root=runtime, business_assertion="live-voice-composer-to-original-thread",
        ))
        with live.trace_start("workspace"):
            backend = await asyncio.to_thread(
                start_backend_process, workspace_root=str(workspace), port=port(0), backyard_home=live.home,
                log_name="voice-backend", asgi_app="tests.support.e2e_control.voice_backend_app:app",
                env_overrides={**voice_environment, **replay.environment, "BACKYARD_GATEWAY_URL": base, "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
            )
        stack.callback(close_backend_process, backend)
        gateway = await asyncio.to_thread(
            start_gateway_process, workspace_root=workspace, port=port(1), backyard_home=live.home,
            default_backend_url=f"http://127.0.0.1:{backend.port}", extra_env={"BACKYARD_WEB_ASSETS": str(assets)},
        )
        stack.callback(close_gateway_process, gateway)
        await live.verify_loopback(base + "/api/gateway/health", headers=LOCAL_TOKEN_HEADERS)
        async with httpx.AsyncClient(base_url=base, headers=LOCAL_TOKEN_HEADERS, trust_env=False, timeout=30) as client:
            gateway_id = (await client.get("/api/gateway/health")).raise_for_status().json()["data"]["gateway_id"]
            case = CommunicationCase(client, replay, workspace, live.artifacts_dir, backend, gateway, gateway_id)
            session = await create_session(client, "Voice test")
            responses = [{"content": answer}]
            if calling:
                (workspace / "voice.txt").write_text(marker, encoding="utf-8")
                responses.insert(0, _tool("read_file", {"path": "voice.txt"}, "voice-read"))
            calls = await case.plan(session, responses)
            owner = {
                "gatewayId": gateway_id, "workspaceId": read_workspace_id(workspace),
                "sessionId": session, "threadId": case.planned_calls[calls[0]]["thread_id"],
            }
            case.record("voice-owner", owner)
            history = None
            if calling and upstream.mode_for("voice") == "replay":
                cache = context.output_root / "upstream"
                history = {
                    **owner, "modelCallId": calls[0],
                    "cacheBytes": sum(path.stat().st_size for path in cache.rglob("*") if path.is_file()),
                }
            checkpoint = live.egress_checkpoint()
            temporary = stack.enter_context(chromium_temporary_environment(runtime / "browser-tmp"))
            process = await asyncio.to_thread(
                subprocess.run, ["bun", "--no-env-file", "tests/e2e/clients/web/live_voice.mjs"], timeout=160, capture_output=True,
                env={key: os.environ[key] for key in ("HOME", "PATH", "LANG", "DISPLAY", "XDG_RUNTIME_DIR")
                     if key in os.environ} | temporary | {"BACKYARD_BROWSER_FIXTURE": json.dumps({
                    "mode": upstream.mode_for("voice"), "history": history,
                    "base": base, "owner": owner, "calling": calling, "audio": str(audio), "browser": browser,
                    "answer": answer, "artifacts": str(live.artifacts_dir),
                })},
            )
            live.verify_egress(checkpoint, operation)
            assert process.returncode == 0, f"语音验收失败，请查看 {live.artifacts_dir}/live-result.json"
            assert sorted(p.stem for p in replay.artifacts.glob("*.json")) == sorted(calls)
            messages = json.dumps(case.request(calls[-1])["messages"], ensure_ascii=False)
            if calling:
                assert marker in json.dumps(case.tool_result(session, calls[0] + ":tool-call:voice-read"))
                assert marker in messages
            else:
                assert "only send edited words" in messages and "silver window" not in messages.casefold()
