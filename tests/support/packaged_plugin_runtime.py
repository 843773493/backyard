"""发行插件验收使用的隔离 Launcher、Gateway 与模型回放装具。"""


from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from collections.abc import Iterator
from pathlib import Path

import commentjson
import httpx
import pytest

from app.runtime.windows_process import native_process_path
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.config import prepare_e2e_model_stream_config
from tests.support.processes.workspace import ensure_local_port_available
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)


def process_path(path: Path) -> str:
    """发行包放在正式测试目录深处时，用 Windows 短名启动子进程。"""
    return native_process_path(path) if sys.platform == "win32" else str(path)


@pytest.fixture
def distribution_model_stream(request: pytest.FixtureRequest) -> Path:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    runtime = context.runtime_root_for_node(request.node.nodeid)
    assets = runtime / "model-stream-assets"
    (assets / "scenarios").mkdir(parents=True)
    cassette = build_cassette(asset_id="distribution-session", model="distribution-session",
        url="http://distribution-model.invalid/v1/chat/completions",
        frames=chat_completion_frames(response_id="chatcmpl-distribution-session", model="distribution-session",
            deltas=[{"role": "assistant", "content": "发行会话恢复成功。"}], finish_reason="stop"))
    (assets / "session.json").write_text(json.dumps(cassette.raw, ensure_ascii=False), encoding="utf-8")
    (assets / "scenarios/basic-chat-tool-loop.jsonc").write_text(json.dumps({
        "scenario_id": "basic-chat-tool-loop", "asset": "session.json",
        "business_assertion": "relocated-distribution-session-reopen",
    }), encoding="utf-8")
    config_path = prepare_e2e_model_stream_config(
        Path.cwd() / "configs/tests/model_stream/model_stream_web_basic_chat_tool_loop.jsonc",
        runtime_root=runtime, artifacts_dir=context.artifacts_dir,
        mode="replay",
    ).resolve()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["model_stream"]["transport"]["fixture_root"] = str(assets)
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return config_path


@pytest.fixture
def distribution_gateway(request: pytest.FixtureRequest,
    distribution_model_stream: Path,
) -> Iterator[tuple[httpx.Client, TestRunContext, Path, Path]]:
    asset_input = os.environ.get("BOXTEAM_TEST_RUNTIME_ASSET")
    launcher_input = os.environ.get("BOXTEAM_TEST_PREPARED_LAUNCHER")
    if not asset_input or not launcher_input:
        pytest.skip("需要 BOXTEAM_TEST_RUNTIME_ASSET 与 BOXTEAM_TEST_PREPARED_LAUNCHER")
    gateway_port, backend_port = 8014, 8010
    ensure_local_port_available(gateway_port, service_name="发行 Gateway")
    ensure_local_port_available(backend_port, service_name="发行 Workspace Backend")
    asset = Path(asset_input).resolve(strict=True)
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    runtime = context.runtime_root_for_node(request.node.nodeid)
    initial = runtime / "installed"
    initial.mkdir(parents=True)
    # 安装阶段准备一次 Launcher 依赖；运行阶段仅复制不可变制品。
    shutil.copytree(Path(launcher_input).resolve(strict=True), initial / "launcher")
    with tarfile.open(asset) as archive:
        archive.extractall(initial, filter="data")
    relocated = runtime / "relocated distribution"
    initial.rename(relocated)
    package = relocated / "package"
    manifest_path = package / "runtime-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    application = package / manifest["application_root"]
    python = package / manifest["python_executable"]
    node = package / manifest["node"]["executable"]
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    readiness_seconds = 180 if sys.platform == "win32" else 60
    workspace = prepare_test_workspace(workspace_root=context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace", template_items=())
    config_path = install_test_workspace_config(workspace_root=workspace,
        config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=application / "configs/workspace_schema.jsonc")
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    workspace_settings = config["settings"]["workspace"]
    provider = workspace_settings["llm"]["providers"]["primary"]
    provider["models"]["default"]["model"] = "distribution-session"
    primary_options = config["profiles"]["provider.primary"]["settings"]["model_options"]
    primary_options.update(endpoint="http://distribution-model.invalid/v1", custom_llm_provider="openai")
    for profile in config["profiles"].values():
        options = profile["settings"].get("model_options", {})
        if "api_key" in options:
            options["api_key"] = ""
    workspace_settings["llm"]["model_plans"]["default"].update({"primary": {"provider_id": "primary", "model_id": "default"}, "fallbacks": []})
    workspace_settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = gateway_url
    config_path.write_text(json.dumps(config), encoding="utf-8")
    (workspace / "distribution-debug.mjs").write_text(
        "const state = { counter: 1 };\nstate.counter += 2;\nstate.counter += 3;\n"
        "console.log('distribution-debug-result', state.counter);\nsetInterval(() => {}, 1000);\n",
        encoding="utf-8",
    )
    # 公共装具会初始化开发版 Home；发行验收必须从发行物自己的初始化入口建新 Home。
    home = runtime / "distribution-home"
    empty_path = runtime / "empty-path"
    empty_path.mkdir()
    environment = {key: value for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME"} and not key.startswith(("BOXTEAM_", "UV_", "BUN_", "npm_"))}
    # 保留 System32 供 node-pty 调用 taskkill，其余宿主 PATH 仍隔离。
    runtime_path = os.pathsep.join((str(python.parent), str(python.parent / "DLLs"),
        str(Path(os.environ["SystemRoot"]) / "System32"), str(empty_path))) if sys.platform == "win32" else str(empty_path)
    environment.update({"BOXTEAM_HOME": str(home), "HOME": str(runtime / "user-home"),
        # Launcher 从 manifest 重建解释器路径，Windows 原生 DLL 也须沿同一短路径加载。
        "BOXTEAM_PROJECT_ROOT": str(application), "BOXTEAM_RUNTIME_MANIFEST": process_path(manifest_path),
        "BOXTEAM_DISTRIBUTION": manifest["distribution"], "BOXTEAM_NODE_BIN": str(node),
        "BOXTEAM_PYTHON_BIN": process_path(python), "BOXTEAM_WEB_ASSETS": str(package / manifest["web_assets"]),
        "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": str(package / manifest["chromium_executable"]),
        "BOXTEAM_DEFAULT_USER_WORKSPACE_ROOT": str(workspace), "WORKSPACE_ROOT": str(workspace),
        "BOXTEAM_GATEWAY_URL": gateway_url, "BOXTEAM_DEFAULT_BACKEND_PORT": str(backend_port),
        "PATH": runtime_path, "XDG_CACHE_HOME": str(runtime / "empty-cache"),
        "BOXTEAM_TEST_MODEL_STREAM_CONFIG": str(distribution_model_stream),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"})
    process_cwd = Path(process_path(application))
    assert not home.exists(), "发行 Launcher 必须独立初始化空 Home"
    with asset.open("rb") as stream:
        asset_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    (context.artifacts_dir / "distribution.json").write_text(json.dumps({
        "asset": str(asset), "sha256": asset_digest,
        "runtime_manifest": manifest, "application": str(application), "python": str(python), "node": str(node),
        "gateway_url": gateway_url, "path": str(empty_path), "home": str(home),
        "entrypoint": "launcher",
    }, indent=2) + "\n", encoding="utf-8")
    with (context.artifacts_dir / "gateway.stdout.raw").open("w") as stdout, (
        context.artifacts_dir / "gateway.stderr.raw"
    ).open("w") as stderr:
        runtime_node = process_path(node)
        launcher = relocated / "launcher/bin/boxteam.mjs"
        command = [runtime_node, process_path(launcher), "--no-open"]
        process = subprocess.Popen(command, cwd=process_cwd, env=environment,
            stdin=subprocess.PIPE, text=True, stdout=stdout, stderr=stderr)
        try:
            deadline = time.monotonic() + readiness_seconds
            with httpx.Client(timeout=1, trust_env=False) as readiness:
                while True:
                    assert process.poll() is None, "Launcher 在就绪前退出"
                    try:
                        response = readiness.get(gateway_url + "/api/gateway/health")
                    except httpx.TransportError:
                        assert time.monotonic() < deadline, "Launcher 的 Gateway 未在期限内就绪"
                        time.sleep(0.2)
                        continue
                    response.raise_for_status()
                    break
            with httpx.Client(base_url=gateway_url, timeout=90, trust_env=False) as client:
                credential = client.get("/api/gateway/auth/local-credential",
                    headers={"Sec-Fetch-Site": "same-origin"}).raise_for_status().json()["data"]["token"]
                client.headers["X-Local-Token"] = credential
                active = client.get("/api/gateway/workspaces").raise_for_status().json()["data"]["active_workspace"]
                client.headers.update({"X-BoxTeam-Target-Gateway-Id": active["gateway_id"],
                    "X-BoxTeam-Gateway-Id": active["gateway_id"], "X-BoxTeam-Workspace-Id": active["workspace_id"]})
                client.get("/api/v1/workspace").raise_for_status()
                yield client, context, package, home
        finally:
            # 正式停止命令等待 Launcher PID 消失；先收割本测试持有的 Popen。
            with subprocess.Popen([runtime_node, process_path(launcher), "stop"],
                cwd=process_cwd, env=environment, text=True, stdout=stdout, stderr=stderr) as stopper:
                process.wait(timeout=150)
                assert stopper.wait(timeout=20) == 0
