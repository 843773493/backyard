"""真实双端听写与发送。仅麦克风、外部转写 HTTP 和编程模型 SSE 为受控输入。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

import commentjson
import httpx
import pytest

from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workbench.view_backend import (
    browser_backend as browser_backend,  # noqa: PLC0414
)


@pytest.fixture(scope="module")
def transcription() -> Iterator[tuple[str, str, list[bytes]]]:
    # 手写 OpenAI 文件转写响应。保留内存中的 WebM 片段，仅用来检查是否意外落盘。
    recordings: list[bytes] = []
    release = Event()
    key = uuid4().hex
    draft = uuid4().hex

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            if self.path == "/release":
                release.set()
                self.send_response(204)
                self.end_headers()
                return
            body = self.rfile.read(int(self.headers["Content-Length"]))
            start = body.find(b"\x1aE\xdf\xa3")
            if not (self.path == "/v1/audio/transcriptions" and self.headers.get("Authorization") == f"Bearer {key}"
                    and b"gpt-transcribe" in body and b"dictation.webm" in body and start > 0):
                self.send_error(400)
                return
            recordings.append(body[start:start + 64])
            if not release.wait(20):
                self.send_error(504)
                return
            data = json.dumps({"text": draft}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, pytest.MonkeyPatch.context() as patch:
        patch.setenv("BACKYARD_TEST_MODEL_API_KEY", key)
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", draft, recordings
        finally:
            release.set()
            server.shutdown()
            worker.join()


@pytest.fixture(scope="module")
def integration_workspace_config_path(integration_workspace_config_path: str, transcription) -> str:
    path = Path(integration_workspace_config_path)
    config = commentjson.loads(path.read_text(encoding="utf-8"))
    dev = commentjson.loads(Path("configs/workspace_dev.jsonc").read_text(encoding="utf-8"))
    workspace = config["settings"]["workspace"]
    template = dev["settings"]["workspace"]
    workspace["voice"] = template["voice"]
    workspace["llm"]["providers"]["openai"] = template["llm"]["providers"]["openai"]
    for profile in ("provider.openai", "model.openai.gpt-transcribe", "model.openai.gpt-live-1.2"):
        config["profiles"][profile] = dev["profiles"][profile]
    provider = config["profiles"]["provider.openai"]["settings"]
    provider["network"] = {"proxy": {"mode": "direct"}}
    provider["model_options"].update(endpoint=transcription[0] + "/v1", api_key="${BACKYARD_TEST_MODEL_API_KEY}")
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    return str(path)


async def test_composer_voice(
    request: pytest.FixtureRequest, browser_backend: tuple[str, Path, ModelStreamReplay], transcription,
) -> None:
    backend, root, replay = browser_backend
    endpoint, draft, recordings = transcription
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.artifacts_dir
    ports = integration_ports_for_file(Path(request.node.path))
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable
    gateway = await asyncio.to_thread(start_gateway_process, workspace_root=root, default_backend_url=backend,
                                      port=ports.port(20), extra_env={"BACKYARD_WEB_ASSETS": str(assets)})
    base = f"http://127.0.0.1:{gateway.port}"
    try:
        async with httpx.AsyncClient(base_url=base, headers=LOCAL_TOKEN_HEADERS, timeout=30) as client:
            owner = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]["active_workspace"]
            client.headers.update({"X-Backyard-Workspace-Id": owner["workspace_id"],
                                   "X-Backyard-Target-Gateway-Id": owner["gateway_id"]})
            sessions = []
            for title in ("听写", "切换目标"):
                sid = (await client.post("/api/v1/sessions", json={"title": title})).raise_for_status().json()["data"]["session_id"]
                tid = (await client.get(f"/api/v1/sessions/{sid}/main-thread")).raise_for_status().json()["data"]["thread_id"]
                sessions.append({"session_id": sid, "thread_id": tid})
        model = "e2e-stub-model"
        cassette = build_cassette(
            asset_id="composer-voice", model=model, url=f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
            frames=chat_completion_frames(response_id="chatcmpl-voice", model=model,
                deltas=({"role": "assistant", "content": "编辑后的消息已收到。"},), finish_reason="stop"),
        )
        [call] = replay.control.plan_model_calls(sessions[0]["session_id"], sessions[0]["thread_id"], cassette.raw["interactions"])
        command = ["bun", "tests/integration/clients/web/composer_voice.mjs"]
        with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
            result = await asyncio.to_thread(
                subprocess.run, command, capture_output=True, text=True, timeout=180,
                env=os.environ | temporary | {"PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                    "BACKYARD_BROWSER_FIXTURE": json.dumps({
                        **owner, "sessions": sessions, "base": base, "artifacts": str(artifacts),
                        "cdp": ports.port("voice-cdp"), "endpoint": endpoint, "draft": draft,
                    })},
            )
        (artifacts / "browser.stderr.raw").write_text(result.stderr.replace(draft, "[redacted]"), encoding="utf-8")
        (artifacts / "browser-process.json").write_text(json.dumps({
            "command": command, "exit_code": result.returncode, "transcriptions": len(recordings),
        }), encoding="utf-8")
        assert result.returncode == 0, f"{result.stderr.replace(draft, '[redacted]')}\n{artifacts}"
        assert len(recordings) == 1
        assert [p.stem for p in replay.artifacts.glob("*.json")] == [call]
        recorded = json.loads((replay.artifacts / f"{call}.json").read_text())
        assert recorded["identity"] == {**sessions[0], "model_call_id": call}
        assert "只发送编辑后的内容" in json.dumps(recorded["request"]["messages"], ensure_ascii=False)
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)
    for path in context.run_root.rglob("*"):
        if path.is_file() and (path.suffix in {".log", ".json", ".jsonl", ".raw"} or "trace" in path.parts):
            content = path.read_bytes()
            assert not any(marker in content for marker in (draft.encode(), os.environ["BACKYARD_TEST_MODEL_API_KEY"].encode(), *recordings)), path
