from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
from contextlib import ExitStack
from pathlib import Path
from typing import cast

import commentjson
import httpx
import pytest

from app.gateway.runtime.workspace_process import resolve_backend_workspace_id
from app.testing.model_stream import build_cassette, chat_completion_frames
from configs.installer import install_bundled_plugins
from tests.harness.python.run_context import TestRunContext
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.model_stream.config import model_stream_replay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import TestFilePorts
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workbench.electron_package import (
    electron_service_ports as electron_service_ports,  # noqa: PLC0414
)
from tests.support.workbench.electron_package import (
    packaged_electron as packaged_electron,  # noqa: PLC0414
)
from tests.support.workbench.electron_package import (
    run_electron_process,
)

PROMPT = "ELECTRON_PACKAGED_USER_MESSAGE"
ANSWER = "ELECTRON_PACKAGED_AGENT_RESPONSE"


@pytest.mark.asyncio
async def test_packaged_electron_chat_files_and_restart_cache(
    request: pytest.FixtureRequest,
    packaged_electron: Path,
    electron_service_ports: TestFilePorts,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    prepared_developer_tools_package: Path,
) -> None:
    assert Path(integration_workspace_config_path).is_file()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    runtime = context.runtime_root_for_node(request.node.nodeid)
    artifacts = context.artifacts_dir
    workspace = Path(integration_workspace_root_path)
    expected_workspace_id = resolve_backend_workspace_id(context.project_root, workspace)
    await asyncio.to_thread(subprocess.run, ("git", "init"), cwd=workspace, check=True, capture_output=True, timeout=10)
    (workspace / "AGENTS.md").write_text("NATIVE_READONLY_AGENT_SPEC\n", encoding="utf-8")
    (workspace / "native-cache.png").write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC",
    ))
    ports = electron_service_ports
    config_path = Path(integration_workspace_config_path)
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    config["settings"]["workspace"].setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})[
        "url"
    ] = f"http://127.0.0.1:{ports.port(20)}"
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary = runtime / "tmp"
    node = shutil.which("node")
    assert node is not None, "Playwright 原生 Electron inspector 驱动需要 Node"
    with model_stream_replay(
        artifacts / "model-replay", runtime_root=runtime,
        business_assertion="packaged-native-electron-chat-vfs-and-restart-cache",
    ) as replay, ExitStack() as services:
        browser_temporary = services.enter_context(chromium_temporary_environment(temporary))
        server_home = runtime / "server-home"
        seed_developer_tools_package(prepared_developer_tools_package, server_home)
        theme_archive = artifacts / "alpine-lake.zip"
        theme_version = json.loads((context.project_root / "plugins/alpine-lake/plugin.jsonc").read_text())["version"]
        packed = await asyncio.to_thread(subprocess.run, ["bun", "scripts/plugins/pack-alpine-lake.mjs", "--output", str(theme_archive)],
            cwd=context.project_root, capture_output=True, text=True, timeout=30, check=False)
        assert packed.returncode == 0, packed.stderr
        assert install_bundled_plugins(backyard_home=server_home, packages=[{
            "package_id": "backyard.alpine-lake", "package_version": theme_version, "archive": str(theme_archive),
        }]) == [f"backyard.alpine-lake@{theme_version}"]
        gateway = start_gateway_process(
            workspace_root=workspace, default_backend_url=None,
            port=ports.port(20), backyard_home=server_home, artifacts_dir=artifacts,
            asgi_app="tests.support.e2e_control.gateway_app:app",
            extra_env=browser_temporary | replay.environment | {
                "TEST_REPLAY_API_KEY": "integration-replay-key",
                "BACKYARD_DEFAULT_BACKEND_PORT": str(ports.port(0)),
                "BACKYARD_E2E_WORKSPACE_STARTUP_PHASE": "1",
            },
        )
        services.callback(close_gateway_process, gateway)
        base_url = f"http://127.0.0.1:{gateway.port}"
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=60) as client:
            navigation = await client.get("/api/gateway/workspaces")
            assert navigation.status_code == 200, navigation.text
            active_owner = navigation.json()["data"]["active_workspace"]
            assert active_owner["workspace_id"] == expected_workspace_id
            await enable_developer_tools_plugins(
                client, gateway_id=active_owner["gateway_id"], workspace_id=active_owner["workspace_id"],
                package_version=prepared_developer_tools_package.name, plugin_ids=("terminal", "browser"),
            )
        history_content = "".join(f"NATIVE_HISTORY_LINE_{index:02d}\n" for index in range(1, 21))
        replies = [
            ({"tool_calls": [{"index": 0, "id": "native-write-history", "type": "function", "function": {
                "name": "write_file", "arguments": json.dumps({"file_path": "native-history.txt", "content": history_content}),
            }}]}, "tool_calls"),
            ({"content": f"{ANSWER}\n\n" + "原生窗口历史正文。" * 680 + f"\n\n{ANSWER}"}, "stop"),
        ]
        interactions = [cast(list[dict[str, object]], build_cassette(
            asset_id=f"packaged-electron-chat-{index}", model="fixture-chat",
            url="https://provider.invalid/v1/chat/completions",
            frames=chat_completion_frames(response_id=f"chatcmpl-packaged-electron-{index}", model="fixture-chat",
                deltas=({"role": "assistant"}, delta), finish_reason=reason),
        ).raw["interactions"])[0] for index, (delta, reason) in enumerate(replies)]
        result_path = artifacts / "native-result.json"
        environment = os.environ | replay.environment | {
            **browser_temporary,
            "BACKYARD_ELECTRON_EXECUTABLE": str(packaged_electron),
            "BACKYARD_ELECTRON_GATEWAY": base_url,
            "BACKYARD_ELECTRON_TEST_TOKEN": LOCAL_TOKEN_HEADERS["X-Local-Token"],
            "BACKYARD_ELECTRON_OWNER": json.dumps(active_owner),
            "BACKYARD_ELECTRON_PROXY_PORT": str(ports.port(21)),
            "BACKYARD_ELECTRON_RUNTIME": str(runtime),
            "BACKYARD_ELECTRON_ARTIFACTS": str(artifacts),
            "BACKYARD_ELECTRON_INTERACTIONS": json.dumps(interactions),
        }
        # TODO：Bun 1.3.11 的 Playwright inspector WebSocket 握手不完成，修复后再统一驱动。
        command = ["xvfb-run", "-a", node, "tests/integration/clients/electron/packaged_workbench.mjs"]
        driver_exit = await asyncio.to_thread(run_electron_process, command, cwd=context.project_root,
            environment=environment, log=artifacts / "driver.log", timeout=300)
        assert driver_exit == 0, f"Electron 原生验收失败：{artifacts}"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        assert result["classification"] == "Integration"
        assert result["pageErrors"] == []
        assert result["storageErrors"] == []
        assert result["proxyErrors"] == []
        for name in ("packagedAsar", "noRendererNode", "microphonePermission", "nativeClose", "stableOrigin",
                     "cacheBeforeSync", "cacheReadOnly", "liveAfterSync", "profileIsolation", "fileSaved",
                     "imageRevalidated", "imageCacheSurvivesRestart", "imageProfileIsolation",
                     "readonlyDiffShared", "readonlyDocumentsRestored", "readonlyProfileIsolation",
                     "themeAndOverlay", "pluginPresetAndContrast", "auxiliaryTheme", "attachedTheme", "themeRestored",
                     "attachedResourcesRestored", "startupReadiness", "startupUpdateEntry"):
            assert result["checks"][name] is True, name
        owner = result["owner"]
        assert owner["workspace_id"] == expected_workspace_id
        assert len(result["modelCallIds"]) == 2
        recordings = {path.stem: json.loads(path.read_text()) for path in replay.artifacts.glob("*.json")}
        assert set(recordings) == set(result["modelCallIds"])
        for call_id in result["modelCallIds"]:
            recorded = recordings[call_id]
            assert recorded["identity"] == {"session_id": owner["session_id"], "thread_id": owner["thread_id"], "model_call_id": call_id}
            assert recorded["request"]["stream"] is True
            assert PROMPT in json.dumps(recorded["request"]["messages"])
        final_messages = recordings[result["modelCallIds"][1]]["request"]["messages"]
        assert any(message["role"] == "tool" and message["tool_call_id"] == "native-write-history" for message in final_messages)
        assert (workspace / "native-history.txt").read_text() == history_content
        assert result["file"]["sha256"] == hashlib.sha256((workspace / "README.md").read_bytes()).hexdigest()
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS | {
            "X-Backyard-Target-Gateway-Id": active_owner["gateway_id"],
            "X-Backyard-Workspace-Id": active_owner["workspace_id"],
        }, timeout=60) as client:
            history = await client.post(f"/api/v1/sessions/{owner['session_id']}/threads/{owner['thread_id']}/history", json={})
            assert history.status_code == 200, history.text
            assert history.headers["X-Request-ID"] == history.json()["request_id"]
            value = history.json()["data"]
            assert value["thread_id"] == owner["thread_id"]
            assert len(value["items"]) == 1
            assert value["items"][0]["status"] == "completed"
            assert PROMPT in json.dumps(value["items"])
            assert ANSWER in json.dumps(value["items"])
            (artifacts / "authoritative-history.json").write_text(history.text, encoding="utf-8")
    # 后端释放附件绑定仍需访问回放时钟；正常关闭应发生在控制服务退出之前。
    shutdown_log = (server_home / "state/logs/backend" / f"local-backend-{ports.port(0)}.log").read_text(encoding="utf-8")
    assert "Application shutdown complete." in shutdown_log, artifacts
    assert "Application shutdown failed." not in shutdown_log, artifacts
