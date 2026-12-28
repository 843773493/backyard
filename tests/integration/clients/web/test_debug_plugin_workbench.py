"""正式 Workbench／Gateway 的源码调试与原 Agent 工具共享运行。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from xml.etree import ElementTree
from zipfile import ZIP_STORED, ZipFile

import commentjson
import psutil
import pytest
from backyard_process_runtime import bounded_command_args

from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.support.developer_tools import seed_developer_tools_package
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)


@pytest.fixture
def debug_model(request: pytest.FixtureRequest) -> Iterator[ModelStreamReplay]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with model_stream_replay(context.artifacts_dir,
        runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="workbench-debug-agent-shared-run",
    ) as replay:
        yield replay


@pytest.fixture
def debug_gateway_port(request: pytest.FixtureRequest) -> Iterator[int]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = integration_ports_for_file(Path(request.node.path)).port(20)
    (context.artifacts_dir / "port-allocation.json").write_text(
        json.dumps({"gateway": port}) + "\n", encoding="utf-8",
    )
    yield port


def _extension_call(tool: str, **arguments: object) -> tuple[str, dict[str, object]]:
    return ("invoke_extension_tool", {"tool_name": tool, "arguments": arguments})


def _native_collaboration_interactions(python: bool) -> dict[str, list[dict[str, object]]]:
    entry = "main.py" if python else "debug-ui.mjs"
    step = "step_into" if python else "step_over"
    return {
        "workspace": _model_interactions([
            ("search_tools", {"tool_ids": ["list_debug_runs", "select_debug_run", "get_variables_values", step, "evaluate_expression"], "limit": 10}),
            _extension_call("list_debug_runs"),
            _extension_call("select_debug_run", runReference="WORKSPACE_RUN_REFERENCE"),
            _extension_call("get_variables_values", variableNames=["value" if python else "state"], scope="local"),
            _extension_call(step),
            *([_extension_call("evaluate_expression", expression="value + 1")] if python else []),
            _extension_call("select_debug_run", runReference=None),
        ], prefix="debug-native-workspace"),
        "thread": _model_interactions([
            ("search_tools", {"tool_ids": ["start_debugging"], "limit": 10}),
            _extension_call("start_debugging", fileFullPath=entry, workingDirectory=".",
                breakpoints=[{"path": entry, "line": 2}]),
        ], prefix="debug-native-thread"),
        "afterStop": _model_interactions([], prefix="debug-native-after-stop"),
        "unchanged": _model_interactions([], prefix="debug-native-unchanged"),
    }


def _model_interactions(
    calls: list[tuple[str, dict[str, object]]] | None = None, *, prefix: str = "debug-ui-agent",
) -> list[dict[str, object]]:
    if calls is None:
        calls = [
            ("skill_load", {"name": "debugging"}),
            ("search_tools", {"tool_ids": ["get_variables_values", "evaluate_expression"], "limit": 10}),
            ("invoke_extension_tool", {"tool_name": "get_variables_values", "arguments": {"variableNames": ["state"], "scope": "local"}}),
            ("invoke_extension_tool", {"tool_name": "evaluate_expression", "arguments": {"expression":
                "(() => { console.log('debug-race-entered'); const end = Date.now() + 1200; "
                "while (Date.now() < end) {} console.log('debug-race-leaving'); return state.counter += 10; })()"}}),
        ]
    interactions = []
    for index in range(len(calls) + 1):
        if index < len(calls):
            name, arguments = calls[index]
            delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": f"{prefix}-{index}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)}}]}
        else:
            delta = {"role": "assistant", "content": "DEBUG_SHARED_RUN_OK"}
        asset = build_cassette(asset_id=f"{prefix}-{index}", model="debug-ui-model",
            url="https://provider.invalid/v1/chat/completions",
            frames=chat_completion_frames(response_id=f"chatcmpl-{prefix}-{index}", model="debug-ui-model",
                deltas=(delta,), finish_reason="tool_calls" if index < len(calls) else "stop"))
        encoded = cast(list[dict[str, object]], asset.raw["interactions"])
        interactions.append(encoded[0])
    return interactions


@pytest.mark.parametrize("scenario", ["base", "native-collaboration", "native-ux", "python", "summary", "python-collaboration"])
def test_workbench_debug_ui_and_agent_share_plugin_run(
    request: pytest.FixtureRequest, scenario: str, debug_model: ModelStreamReplay,
    debug_gateway_port: int, prepared_developer_tools_package: Path,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable, "Debug Workbench 验收需要真实 Chromium"
    web_workbench_assets = source_workbench_assets(request, os.environ.get("BACKYARD_TEST_WEB_ASSETS"))
    port = debug_gateway_port
    base_url = f"http://127.0.0.1:{port}"
    workspace = prepare_test_workspace(workspace_root=context.workspace_root,
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace", template_items=())
    install_test_workspace_config(workspace_root=workspace,
        config_path=context.project_root / "configs/tests/workspace/default.jsonc",
        schema_path=context.project_root / "configs/workspace_schema.jsonc")
    configuration = workspace / ".bkyd/workspace.jsonc"
    source = commentjson.loads(configuration.read_text(encoding="utf-8"))
    workspace_settings = source["settings"]["workspace"]
    workspace_settings["llm"]["providers"] = {"debug-ui": {
        "config_ref": "#/profiles/provider.debug-ui",
        "models": {"default": {"model": "debug-ui-model", "config_ref": "context:provider/debug-ui"}},
    }}
    source["profiles"]["provider.debug-ui"] = {
        "extends": "context:workspace",
        "settings": {"model_options": {"endpoint": "https://provider.invalid/v1", "api_key": "",
            "custom_llm_provider": "openai",
            "api_mode": {"protocol": "chat_completions", "model_info": {"supports_function_calling": True, "supports_reasoning": False},
                "supports_reasoning": {"reasoning_content": False}}}},
    }
    workspace_settings["llm"]["model_plans"] = {"default": {
        "name": "默认方案", "primary": {"provider_id": "debug-ui", "model_id": "default"}, "fallbacks": [],
    }}
    for agent in workspace_settings["agents"].values():
        if "custom" in agent.get("tools", {}):
            agent["tools"]["custom"] = [tool for tool in agent["tools"]["custom"]
                if tool.get("name") in {"get_variables_values", "evaluate_expression", *(
                    ("list_debug_runs", "select_debug_run", "step_over", "step_into", "start_debugging")
                    if scenario in {"native-collaboration", "python-collaboration"} else ()
                )}]
    workspace_settings.setdefault("runtime", {}).setdefault("gateway", {})["connection"] = {"url": base_url, "timeout_seconds": 5}
    configuration.write_text(json.dumps(source, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (workspace / "debug-ui.mjs").write_text(
        "const state = { counter: 1 };\nstate.counter += 2;\nstate.counter += 3;\nconsole.log('debug-result', state.counter);\nsetInterval(() => {}, 1000);\n",
        encoding="utf-8",
    )
    if scenario in {"python", "python-collaboration"}:
        (workspace / "main.py").write_text(
            "from helper import increment\nvalue = 41\nanswer = increment(value)\nprint(answer)\n", encoding="utf-8",
        )
        (workspace / "helper.py").write_text(
            "def increment(value):\n    result = value + 1\n    return result\n", encoding="utf-8",
        )
    legacy_launch = workspace / ".vscode" / "launch.json"
    legacy_document = json.dumps({"version": "0.2.0", "configurations": [
        {"name": "Legacy launch file sentinel", "type": "node", "request": "launch", "program": "debug-ui.mjs"},
    ]})
    if scenario == "native-ux":
        legacy_launch.parent.mkdir(exist_ok=True)
        legacy_launch.write_text(legacy_document, encoding="utf-8")
    sibling_workspace = prepare_test_workspace(workspace_root=workspace / "sibling",
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace", template_items=())
    install_test_workspace_config(workspace_root=sibling_workspace,
        config_path=context.project_root / "configs/tests/workspace/default.jsonc",
        schema_path=context.project_root / "configs/workspace_schema.jsonc")
    (sibling_workspace / ".bkyd/workspace.jsonc").write_text(json.dumps(source), encoding="utf-8")
    (sibling_workspace / "debug-ui.mjs").write_text(
        (workspace / "debug-ui.mjs").read_text(encoding="utf-8").replace("setInterval(() => {}, 1000);\n", ""),
        encoding="utf-8",
    )
    gateway_home = context.backyard_home_for_node(request.node.nodeid)
    seed_developer_tools_package(prepared_developer_tools_package, gateway_home)
    # 复用已准备原件构造确切新版，不重新下载／编译；安装与换绑仍走产品入口。
    upgraded_archive = context.artifacts_dir / "developer-tools-0.2.0.zip"
    if scenario == "base":
        upgraded_manifest = commentjson.loads((prepared_developer_tools_package / "plugin.jsonc").read_text(encoding="utf-8"))
        upgraded_manifest["version"] = "0.2.0"
        debugging = next(plugin for plugin in upgraded_manifest["plugins"] if plugin["id"] == "debugging")
        debugger = next(item for item in debugging["contributes"]["debuggers"] if item["type"] == "node")
        debugger["label"] = "Node.js v2"
        debugger["configuration_schema"]["properties"]["v2Only"] = {"type": "string"}
        with ZipFile(upgraded_archive, "w", compression=ZIP_STORED) as archive:
            archive.writestr("plugin.jsonc", json.dumps(upgraded_manifest))
            for path in sorted(prepared_developer_tools_package.rglob("*")):
                relative = path.relative_to(prepared_developer_tools_package).as_posix()
                if path.is_file() and relative not in {"plugin.jsonc", ".backyard-plugin.json"}:
                    archive.write(path, relative)
    gateway = start_gateway_process(workspace_root=workspace, default_backend_url=None, port=port,
        backyard_home=gateway_home, artifacts_dir=context.artifacts_dir / "gateway",
        asgi_app="tests.support.e2e_control.gateway_app:app",
        extra_env={**debug_model.environment, "BACKYARD_WEB_ASSETS": str(web_workbench_assets)})
    try:
        command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "180", "--",
            "bun", "tests/integration/clients/web/debug_plugin_workbench.mjs"]
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            result = subprocess.run(command, cwd=context.project_root, timeout=195, check=False, capture_output=True, text=True,
                env={**os.environ, **debug_model.environment, **temporary, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                    "BACKYARD_DEBUG_UI_INPUT": json.dumps({"baseUrl": base_url, "artifacts": str(context.artifacts_dir),
                        "modelInteractions": _model_interactions(), "upgradedPackage": str(upgraded_archive),
                        "scenario": scenario,
                        "cdpPort": integration_ports_for_file(Path(request.node.path)).port(21)
                        if scenario == "native-ux" else None,
                        "collaborationInteractions": _native_collaboration_interactions(scenario == "python-collaboration"),
                        "installedVersion": prepared_developer_tools_package.name,
                        "siblingWorkspace": str(sibling_workspace)})})
        (context.artifacts_dir / "browser.stdout.raw").write_text(result.stdout, encoding="utf-8")
        (context.artifacts_dir / "browser.stderr.raw").write_text(result.stderr, encoding="utf-8")
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": result.returncode}), encoding="utf-8")
        assert result.returncode == 0, result.stdout + result.stderr
        receipt = json.loads((context.artifacts_dir / "debug-ui.json").read_text(encoding="utf-8"))
        assert receipt["phase"] == "complete" and receipt["pageErrors"] == []
        if scenario == "summary":
            assert receipt["summary"]["subscriptions"] == 3
            assert receipt["summary"]["runs"][0] != receipt["summary"]["runs"][1]
            return
        if scenario == "python":
            assert receipt["python"]["files"] == ["main.py", "helper.py"]
            assert receipt["python"]["bindings"] == ["debugpy", "node"]
            return
        if scenario == "native-ux":
            assert legacy_launch.read_text(encoding="utf-8") == legacy_document
            stages = receipt["ux"]["stages"]
            stopped = next(stage for stage in stages if stage["step"] == "显式停止后核对终态")
            assert any(stage["step"] == "删除后禁止写入，显式重新选择恢复" for stage in stages)
            assert stages[-1]["step"] == "配置切换后旧条件断点草稿不得改写新配置"
            assert receipt["ux"]["largeList"]["pinAfterReload"]
            claim = json.loads((workspace / ".bkyd/debug/node/launch-claims"
                / f"{stopped['configurationId']}.json").read_text(encoding="utf-8"))
            assert claim["run_id"] == stopped["runId"] and claim["phase"] == "settled"
            assert not psutil.pid_exists(claim["pid"])
            return
        if scenario in {"native-collaboration", "python-collaboration"}:
            assert receipt["workspaceExited"] and receipt["workspaceRun"]["duplicateReused"]
            assert receipt["nativeCollaboration"]["breakpointWritesAtAttach"] == 0
            assert receipt["nativeCollaboration"]["retainedAfterWindowClosed"]
            assert receipt["nativeCollaboration"]["concurrentWorkspaceRun"]
            assert not psutil.pid_exists(receipt["nativeCollaboration"]["threadPid"])
            captures = receipt["manualControlModelCalls"]

            def debug_notices(call_id: str) -> list[str]:
                captured = json.loads((debug_model.artifacts / f"{call_id}.json").read_text(encoding="utf-8"))
                return [
                    notice for message in captured["request"]["messages"] if isinstance(message.get("content"), str)
                    for notice in re.findall(r"<system_reminder>.*?</system_reminder>", message["content"], re.DOTALL)
                    if "node_debug_human_control" in notice
                ]

            assert all(not debug_notices(call_id) for call_id in captures["otherOwner"])
            first_notices = debug_notices(captures["afterStop"])
            assert len(first_notices) == 1
            assert json.loads(ElementTree.fromstring(first_notices[0]).findtext("control_context") or "") == {
                "source": "node_debug_human_control", "action": "stop", "outcome": "success",
            }
            assert debug_notices(captures["unchanged"]) == first_notices
            claim = json.loads((workspace / ".bkyd/debug/node/launch-claims"
                / f"{receipt['workspaceRun']['configurationId']}.json").read_text(encoding="utf-8"))
            assert claim["run_id"] == receipt["workspaceRun"]["runId"] and claim["phase"] == "settled"
            assert not psutil.pid_exists(claim["pid"])
            assert "session_id" not in claim and "thread_id" not in claim
            return
        assert receipt["initialBreakpoint"] and receipt["stepOver"] and receipt["agentSharedRun"] and receipt["actualExit"]
        assert receipt["readOnlyAttach"]["paused"] and receipt["readOnlyAttach"]["runId"] == receipt["runId"]
        assert receipt["continueResponseLoss"]["response"]["success"]
        assert receipt["continueResponseLoss"]["requestCount"] == 1
        assert receipt["agentRace"]["uiRequestDuringEvaluation"]
        assert receipt["launchResponseLoss"]["requestCount"] == 1 and receipt["launchResponseLoss"]["stopped"]
        assert not psutil.pid_exists(receipt["launchResponseLoss"]["pid"])
        assert receipt["staleLaunch"]["status"] == 400 and receipt["staleLaunch"]["ownerIdle"]
        assert receipt["staleLaunch"]["newVersion"] == "0.2.0"
        assert not psutil.pid_exists(receipt["staleLaunch"]["oldPluginPid"])
        assert not psutil.pid_exists(receipt["instance"]["process_id"])
        assert len(receipt["uninstalled"]) == 2
        for version in (prepared_developer_tools_package.name, "0.2.0"):
            assert not (gateway_home / "plugins/packages/backyard.developer-tools" / version).exists()
        assert isinstance(receipt["pid"], int) and not psutil.pid_exists(receipt["pid"]), receipt
        assert not psutil.pid_exists(receipt["parallelThread"]["pid"]), receipt
        assert not psutil.pid_exists(receipt["siblingAfterUnbind"]["pid"]), receipt
        assert not psutil.pid_exists(receipt["siblingAfterUnbind"]["pluginPid"]), receipt
        assert receipt["siblingAfterUnbind"]["originalInstanceKept"]
        assert not psutil.pid_exists(receipt["siblingRestart"]["oldPid"]), receipt
        assert receipt["siblingRestart"]["newRun"] == receipt["naturalExit"]["runId"]
    finally:
        close_gateway_process(gateway)
