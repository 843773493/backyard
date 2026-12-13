"""真实 Gateway 与正式 Workbench 的自有命令、菜单和快捷键纵向验收。"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path

import commentjson
import psutil
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.gateway_config import prepare_test_home
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import native_plugin_target
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import wait_for_http_ok
from tests.support.workspaces import (
    clear_test_provider_api_keys,
    install_test_workspace_config,
    prepare_test_workspace,
)

ENTRY = '''
import os, asyncio, json
from fastapi import FastAPI
import uvicorn
from boxteam_plugin_sdk.logging import configure_application_logging
from boxteam_plugin_sdk.commands import plugin_command_router
configure_application_logging(service='command-ui-proof')
async def execute(arguments, context):
    await context.progress(1, 2, '真实插件进度')
    if arguments.get('wait'): await asyncio.Event().wait()
    with open(context.parameters['output'], 'a', encoding='utf-8') as log:
        log.write(json.dumps({'call_id': context.call.call_id, 'version': 'VERSION', 'request_id': context.request_id}) + '\\n')
    return {'value': arguments.get('value', 'ui-default'), 'pid': os.getpid(), 'version': 'VERSION'}
async def shutdown(): server.should_exit = True
app = FastAPI()
app.include_router(plugin_command_router({'execute': execute}, shutdown=shutdown))
server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=int(os.environ['BOXTEAM_PLUGIN_PORT']), log_config=None))
asyncio.run(server.serve())
'''


@pytest.fixture
def plugin_commands_port(request: pytest.FixtureRequest) -> Iterator[int]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = integration_ports_for_file(Path(request.node.path)).port(20)
    (context.artifacts_dir / "port-allocation.json").write_text(
        json.dumps({"gateway": port}) + "\n", encoding="utf-8",
    )
    yield port


def test_workbench_plugin_commands_lifecycle(request: pytest.FixtureRequest, plugin_commands_port: int) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    assets = source_workbench_assets(request, os.getenv("BOXTEAM_SOURCE_WEB_ASSETS"))
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable, "自有命令 Workbench 验收需要 Chromium"
    workspace = prepare_test_workspace(workspace_root=context.workspace_root,
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace", template_items=())
    install_test_workspace_config(workspace_root=workspace, config_path=context.project_root / "configs/tests/workspace/default.jsonc",
        schema_path=context.project_root / "configs/workspace_schema.jsonc")
    configuration = workspace / ".boxteam/workspace.jsonc"
    config = commentjson.loads(configuration.read_text())
    clear_test_provider_api_keys(config)
    base_url = f"http://127.0.0.1:{plugin_commands_port}"
    config["settings"]["workspace"].setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})[
        "url"
    ] = base_url
    configuration.write_text(json.dumps(config), encoding="utf-8")
    command = {"id": "execute", "handler": "execute", "title": "命令验收：执行", "category": "插件验收",
        "arguments_schema": {"type": "object", "additionalProperties": False,
            "properties": {"value": {"type": "string"}, "wait": {"type": "boolean"}}},
        "result_schema": {"type": "object", "required": ["value", "pid", "version"],
            "properties": {"value": {"type": "string"}, "pid": {"type": "integer"}, "version": {"type": "string"}}},
        "required_capabilities": ["read"]}
    manifest = {"package_id": "proof.command-ui", "version": "1.0.0", "name": "Command UI proof",
        "target": native_plugin_target("python"), "plugins": [{"id": "commands", "name": "Commands", "instance_scope": "gateway",
            "runtime": "python", "entrypoint": ["entry.py"], "management_protocol_version": 1,
            "requires": [{"extension_point": point, "version": 1} for point in ("commands", "menus", "keybindings", "configuration")],
            "contributes": {"commands": [command],
                "menus": [{"id": "editor-menu", "location": "editor/context", "command_id": "execute", "group": "navigation"}],
                "keybindings": [{"id": "execute-key", "command_id": "execute", "key": "ctrl+alt+shift+9",
                    "mac": "cmd+alt+shift+9", "win": "ctrl+alt+shift+w"}],
                "configuration": {"type": "object", "required": ["output"], "additionalProperties": False,
                    "properties": {"output": {"type": "string"}}}}}]}
    packages = {}
    for version, title, key in (("1.0.0", "命令验收：执行", "9"), ("2.0.0", "命令验收：新版执行", "8")):
        manifest["version"] = version
        contributions = manifest["plugins"][0]["contributes"]
        contributions["commands"][0]["title"] = title
        win_key = "w" if key == "9" else "e"
        contributions["keybindings"][0].update(key=f"ctrl+alt+shift+{key}", mac=f"cmd+alt+shift+{key}",
            win=f"ctrl+alt+shift+{win_key}")
        archive_path = context.artifacts_dir / f"command-ui-{version}.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("plugin.jsonc", json.dumps(manifest))
            archive.writestr("entry.py", ENTRY.replace("VERSION", version))
        packages[version] = str(archive_path.resolve())
    (workspace / "command-ui.txt").write_text("命令菜单验收\n", encoding="utf-8")
    gateway_home = context.boxteam_home_for_node(request.node.nodeid)
    gateway_configuration = prepare_test_home(gateway_home)
    gateway_config = commentjson.loads(gateway_configuration.read_text(encoding="utf-8"))
    # 启动时打开现有 Trace 日志，与之后的插件绑定结算分开。
    gateway_config["settings"]["gateway"]["logging"] = {"runtime": {"level": "debug", "pretty": True}}
    gateway_configuration.write_text(json.dumps(gateway_config), encoding="utf-8")
    gateway = start_gateway_process(workspace_root=workspace, default_backend_url=None, port=plugin_commands_port,
        boxteam_home=gateway_home, artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BOXTEAM_WEB_ASSETS": str(assets),
                   "LITELLM_LOCAL_MODEL_COST_MAP": "true",
                   "BOXTEAM_DEFAULT_BACKEND_PORT": str(integration_ports_for_file(Path(request.node.path)).port(10))})
    try:
        # 冷启动有独立边界。Workbench 操作与暖读从真实工作区就绪后开始量测。
        wait_for_http_ok(f"{base_url}/api/v1/health", gateway.process, headers=LOCAL_TOKEN_HEADERS)
        node = shutil.which("node")
        assert node, "Workbench Playwright 驱动需要发行 Node"
        supervisor = context.project_root / "app/runtime" / ("windows_job.py" if os.name == "nt" else "posix_job.py")
        command_line = [sys.executable, str(supervisor), "--memory-limit-kb", "4194304", "--timeout-seconds", "150", "--",
            node, "tests/integration/clients/web/plugin_commands_workbench.mjs"]
        output = context.artifacts_dir / "executions.txt"
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            result = subprocess.run(command_line, cwd=context.project_root, timeout=165, check=False, capture_output=True,
                env={**os.environ, **temporary, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                    "BOXTEAM_COMMAND_UI_INPUT": json.dumps({"baseUrl": base_url,
                        "artifacts": str(context.artifacts_dir), "packagePaths": packages, "output": str(output.resolve()),
                        "userAgent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                     "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"})})
        (context.artifacts_dir / "browser.stdout.raw").write_bytes(result.stdout)
        (context.artifacts_dir / "browser.stderr.raw").write_bytes(result.stderr)
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command_line, "exit_code": result.returncode}), encoding="utf-8")
        assert result.returncode == 0, result.stdout.decode("utf-8", errors="replace") + result.stderr.decode("utf-8", errors="replace")
        receipt = json.loads((context.artifacts_dir / "command-ui.json").read_text())
        assert receipt["phase"] == "complete" and receipt["pageErrors"] == [], receipt
        executions = [json.loads(line) for line in output.read_text().splitlines()]
        sample_count = receipt["workload"]["commandSamples"]
        assert sample_count == 20
        assert [item["version"] for item in executions] == ["1.0.0"] * (4 + sample_count) + ["2.0.0"] * 4, receipt
        assert len({item["call_id"] for item in executions}) == 8 + sample_count
        assert all(item["request_id"] for item in executions)
        trace = (context.artifacts_dir / "gateway/gateway.stderr.log").read_text(encoding="utf-8")
        durations = {request_id: float(seconds) * 1000 for seconds, request_id in re.findall(
            r"\[TRACE\] method=\S+ path=\S+ status=200 duration=([\d.]+)s request_id=(\S+)", trace)}
        operations = {"command": receipt["warmCommands"]}
        for operation in ("status", "settings"):
            operations[operation] = [sample for sample in receipt["warmReads"] if sample["operation"] == operation]
        summaries = {}
        for operation, samples in operations.items():
            assert len(samples) == sample_count
            for sample in samples:
                assert sample["requestId"] in durations, (operation, sample, "缺少原 Gateway Trace")
                sample["gatewayMilliseconds"] = durations[sample["requestId"]]
                # 沿客户端既有15秒完整请求预算，不另设每层独立等待期限。
                assert 0 < sample["milliseconds"] < 15_000, sample
            elapsed = sorted(sample["milliseconds"] for sample in samples)
            internal = sorted(sample["gatewayMilliseconds"] for sample in samples)
            summaries[operation] = {"samples": sample_count, "p50Ms": elapsed[math.ceil(sample_count * .5) - 1],
                "p95Ms": elapsed[math.ceil(sample_count * .95) - 1],
                "maxMs": elapsed[-1], "gatewayP95Ms": internal[math.ceil(sample_count * .95) - 1],
                "gatewayMaxMs": internal[-1]}
        (context.artifacts_dir / "warm-request-measurements.json").write_text(json.dumps({
            "workload": receipt["workload"], "summaries": summaries, "samples": operations,
            "first_reads": receipt["firstReads"], "http_requests_per_sample": 1,
            "boundary": "command包含Workbench命令入口至完整结果；reads为浏览器fetch至完整JSON；Gateway为原Trace中间件总耗时，含插件HTTP及日志，不称内部handler耗时",
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for operation in ("status", "settings"):
            assert all(sample["bytes"] <= 512 * 1024 for sample in operations[operation])
            assert summaries[operation]["p95Ms"] <= 500 and summaries[operation]["maxMs"] <= 1500, summaries[operation]
        assert receipt["windowReopenedSameInstance"] and receipt["installedVersionKeptBinding"]
        assert receipt["clientPlatform"] == "Windows 浏览器 User-Agent 模拟；Gateway 仍运行在 Linux"
        assert receipt["userOverrideTookPrecedence"]
        assert receipt["uninstalledVersions"] == ["1.0.0", "2.0.0"]
        assert all(not psutil.pid_exists(pid) for pid in receipt["exitedPids"])
        assert not (context.boxteam_home_for_node(request.node.nodeid) / "plugins/packages/proof.command-ui").exists()
    finally:
        close_gateway_process(gateway)
