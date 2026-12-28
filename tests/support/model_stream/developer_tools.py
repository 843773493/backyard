"""真实开发工具 Gateway、确定性模型流和调试入口装具。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Generator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import commentjson
import httpx
import pytest

from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.e2e_control.harness import E2ETestControlHarness
from tests.support.model_stream.config import model_stream_replay
from tests.support.model_stream.debug_tool_calls import _tool_call
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    start_gateway_process,
)


@dataclass(slots=True)
class ScriptedModelState:
    control: E2ETestControlHarness
    config_path: Path
    artifacts: Path
    call_ids: list[str] = field(default_factory=list)
    fixture_path: str = ""
    worker_path: str = ""
    working_directory: str = ""

    @property
    def requests(self) -> list[dict[str, object]]:
        return [json.loads((self.artifacts / f"{call_id}.json").read_text())["request"]
                for call_id in self.call_ids]


@dataclass(slots=True)
class ScriptedGatewayState:
    process: GatewayProcess
    gateway_id: str
    workspace_id: str


def _json_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TypeError(f"模型请求必须是 JSON object: {value!r}")
    return cast(dict[str, object], value)


def _json_array(value: object) -> list[object]:
    if not isinstance(value, list):
        raise TypeError(f"模型请求必须是 JSON array: {value!r}")
    return value


def _string_array(value: object) -> list[str]:
    values = _json_array(value)
    if not all(isinstance(item, str) for item in values):
        raise TypeError(f"调试输出必须由字符串组成: {value!r}")
    return cast(list[str], values)


@pytest.fixture(scope="module")
def scripted_model_replay(request: pytest.FixtureRequest) -> Iterator[ScriptedModelState]:
    """普通调试业务复用现有 model_stream，不监听模型端口或绕过真实 SDK。"""
    context = TestRunContext.from_test_file(Path(request.node.path))
    with model_stream_replay(context.run_root / "artifacts", runtime_root=context.runtime_root_for_node(request.node.nodeid), business_assertion="debug-prompt-flow") as replay:
        yield ScriptedModelState(replay.control, replay.config_path, replay.artifacts)


def _plan_debug_calls(
    state: ScriptedModelState, session_id: str, thread_id: str, *, discover: bool = False, save_only: bool = False,
) -> None:
    python = state.fixture_path.endswith(".py")
    expression = "state.increment()" if python else "state.counter += 1"
    name = "Python 计数流程调试" if python else "计数流程调试"
    scripted_calls = (
        ("list_debug_configurations", {}, None),
        ("list_breakpoints", {}, None),
        (
            "create_debug_configuration",
            {
                "name": "仅保存调试配置" if save_only else name,
                "fileFullPath": state.fixture_path,
                "workingDirectory": state.working_directory,
                "configurationName": "python-default" if python else "node-default",
                "arguments": [],
            },
            None,
        ),
        (
            "start_debugging",
            {
                "fileFullPath": state.fixture_path,
                "workingDirectory": state.working_directory,
                "breakpoints": [
                    {"path": state.fixture_path, "line": 3},
                    {"path": state.worker_path, "line": 2},
                ],
            },
            None,
        ),
        (
            "evaluate_expression",
            {"expression": expression},
            "入口断点停在 state.counter += 2 之前，这里负责累加入口计数；先把当前计数加一。",
        ),
        ("continue_execution", {}, None),
        (
            "evaluate_expression",
            {"expression": expression},
            "worker 断点停在 state.counter += 10 之前，这里负责被调模块的增量；先把共享计数加一。",
        ),
        ("continue_execution", {}, None),
        ("list_breakpoints", {}, None),
    )
    completion = "两个断点均已解释并完成 counter 加一，目标程序已正常退出。DEBUG_PROMPT_FLOW_OK"
    if save_only:
        scripted_calls = tuple(
            call for call in scripted_calls if call[0] in {"list_debug_configurations", "create_debug_configuration"}
        )
        completion = "已保存工作区调试配置，未启动程序。"
    if discover:
        scripted_calls = (("search_tools", {
            "tool_ids": list(dict.fromkeys(name for name, _arguments, _text in scripted_calls)),
            "limit": 20,
        }, None), *scripted_calls)
    interactions: list[dict[str, object]] = []
    for index in range(len(scripted_calls) + 2):
        if index == 0:
            call = _tool_call(call_index=index, name="skill_load", arguments={"name": "debugging"})
            text = None
        elif index <= len(scripted_calls):
            name, arguments, text = scripted_calls[index - 1]
            call = _tool_call(call_index=index, name="search_tools" if name == "search_tools" else "invoke_extension_tool",
                              arguments=arguments if name == "search_tools" else {"tool_name": name, "arguments": arguments})
        else:
            call = None
            text = completion
        delta: dict[str, object] = {"role": "assistant"}
        if text is not None:
            delta["content"] = text
        if call is not None:
            delta["tool_calls"] = [call]
        cassette = build_cassette(
            asset_id=f"debug-prompt-{index}", model="debug-e2e-model",
            url="https://provider.invalid/v1/chat/completions",
            frames=chat_completion_frames(
                response_id=f"chatcmpl-debug-e2e-{index}", model="debug-e2e-model",
                deltas=(delta,), finish_reason="tool_calls" if call is not None else "stop",
            ),
        )
        raw_cassette = _json_object(cassette.raw)
        interaction = _json_array(raw_cassette["interactions"])[0]
        interactions.append(_json_object(interaction))
    state.call_ids = state.control.plan_model_calls(session_id, thread_id, interactions)
    # 首次 Skill 真实返回后、下一模型响应前核验请求，保留原来的先验收再执行顺序。
    state.control.arm(state.call_ids[1], "model.response_ready")


@pytest.fixture(scope="module")
def scripted_debug_backend_port(request: pytest.FixtureRequest) -> int:
    # 通过公共计划申请实际空闲端口，不回收未知进程。
    return integration_ports_for_file(Path(request.node.path)).port(20)


@pytest.fixture(scope="module")
def scripted_debug_gateway_port(request: pytest.FixtureRequest) -> int:
    return integration_ports_for_file(Path(request.node.path)).port(21)


@pytest.fixture(scope="module")
def scripted_model_info() -> dict[str, bool]:
    return {"supports_function_calling": True, "supports_reasoning": True}


@pytest.fixture(scope="module")
def scripted_gateway_process(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    scripted_debug_backend_port: int,
    scripted_debug_gateway_port: int,
    scripted_model_replay: ScriptedModelState,
    scripted_model_info: dict[str, bool],
    prepared_developer_tools_package: Path,
) -> Generator[ScriptedGatewayState, None, None]:
    state = scripted_model_replay
    endpoint = "https://provider.invalid/v1"
    config_path = Path(integration_workspace_config_path)
    config = _json_object(commentjson.loads(config_path.read_text(encoding="utf-8")))
    workspace_settings = _json_object(_json_object(config["settings"])["workspace"])
    if getattr(request, "param", None):
        agents = _json_object(workspace_settings.setdefault("agents", {}))
        default = _json_object(agents.setdefault("default", {}))
        _json_object(default.setdefault("tools", {}))["confirmation_required"] = request.param
    llm = _json_object(workspace_settings["llm"])
    providers = _json_object(llm["providers"])
    providers["debug-e2e"] = {
        "config_ref": "#/profiles/provider.debug-e2e",
        "models": {"default": {"model": "debug-e2e-model", "config_ref": "context:provider/debug-e2e"}},
    }
    _json_object(config["profiles"])["provider.debug-e2e"] = {
        "extends": "context:workspace",
        "settings": {"model_options": {
            "endpoint": endpoint,
            "api_key": "",
            "custom_llm_provider": "openai",
            "api_mode": {
                "protocol": "chat_completions",
                "model_info": scripted_model_info,
                "supports_reasoning": {"reasoning_content": True},
            },
        }},
    }
    _json_object(workspace_settings["llm"])["model_plans"] = {"default": {
        "name": "默认方案",
        "primary": {"provider_id": "debug-e2e", "model_id": "default"},
        "fallbacks": [],
    }}
    workspace_root = Path(integration_workspace_root_path)
    runtime = _json_object(workspace_settings.setdefault("runtime", {}))
    debug = _json_object(runtime.setdefault("debug", {}))
    launch_profiles = _json_object(debug.setdefault("launch_profiles", {}))
    launch_profiles["python-capability-entry"] = {
        "adapter": "debugpy", "runtime": "python",
        "program": str(workspace_root / "debug_prompt_fixture.py"),
        "working_directory": str(workspace_root), "args": [],
    }
    launch_profiles["capability-entry"] = {
        "adapter": "node_inspector", "runtime": "node",
        "program": str(workspace_root / "debug-prompt-fixture.mjs"),
        "working_directory": str(workspace_root), "args": [],
    }
    gateway_port = scripted_debug_gateway_port
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    gateway = _json_object(runtime.setdefault("gateway", {}))
    connection = _json_object(gateway.setdefault("connection", {}))
    connection.update(
        {"url": gateway_url, "timeout_seconds": 5}
    )
    config_path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.run_root / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    backyard_home = context.backyard_home_for_node("debug-prompt-flow")
    seed_developer_tools_package(prepared_developer_tools_package, backyard_home)
    gateway = start_gateway_process(
        workspace_root=workspace_root,
        default_backend_url=None,
        port=gateway_port,
        backyard_home=backyard_home,
        artifacts_dir=artifacts / "gateway",
        extra_env={
            "BACKYARD_DEFAULT_BACKEND_PORT": str(scripted_debug_backend_port),
            "BACKYARD_TEST_MODEL_STREAM_CONFIG": str(state.config_path),
            **state.control.environment,
        },
        asgi_app="tests.support.e2e_control.gateway_app:app",
    )
    try:
        async def install_debugger() -> tuple[str, str]:
            async with httpx.AsyncClient(
                base_url=gateway_url, headers=LOCAL_TOKEN_HEADERS, timeout=90,
            ) as client:
                response = await client.get("/api/gateway/workspaces")
                response.raise_for_status()
                active = response.json()["data"]["active_workspace"]
                gateway_id = active["gateway_id"]
                workspace_id = active["workspace_id"]
                await enable_developer_tools_plugins(
                    client, gateway_id=gateway_id, workspace_id=workspace_id,
                    package_version=prepared_developer_tools_package.name, plugin_ids=("debugging",),
                )
                return gateway_id, workspace_id

        gateway_id, workspace_id = asyncio.run(install_debugger())
        yield ScriptedGatewayState(gateway, gateway_id, workspace_id)
    finally:
        close_gateway_process(gateway)


@pytest.fixture
async def scripted_client(
    scripted_gateway_process: ScriptedGatewayState,
) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{scripted_gateway_process.process.port}",
        timeout=60,
        headers={
            "X-Local-Token": "local-dev-token",
            "X-Backyard-Target-Gateway-Id": scripted_gateway_process.gateway_id,
            "X-Backyard-Gateway-Id": scripted_gateway_process.gateway_id,
            "X-Backyard-Workspace-Id": scripted_gateway_process.workspace_id,
        },
    ) as client:
        yield client


def _write_debug_fixture(workspace_root: Path, *, python: bool = False) -> tuple[Path, Path]:
    if python:
        worker_path = workspace_root / "debug_prompt_worker.py"
        worker_path.write_text(
            """def compute(state):
    state.counter += 10
    return state.counter

class State:
    counter = 1

    def increment(self):
        self.counter += 1
        return self.counter
""",
            encoding="utf-8",
        )
        fixture_path = workspace_root / "debug_prompt_fixture.py"
        fixture_path.write_text(
            """from debug_prompt_worker import State, compute
state = State()
state.counter += 2
print('{"result":%d}' % compute(state))
""",
            encoding="utf-8",
        )
        return fixture_path, worker_path

    worker_path = workspace_root / "debug-prompt-worker.mjs"
    worker_path.write_text(
        """export function compute(state) {
  state.counter += 10;
  return state.counter;
}
""",
        encoding="utf-8",
    )
    fixture_path = workspace_root / "debug-prompt-fixture.mjs"
    fixture_path.write_text(
        """import { compute } from './debug-prompt-worker.mjs';
const state = { counter: 1 };
state.counter += 2;
const result = compute(state);
console.log(JSON.stringify({ result }));
""",
        encoding="utf-8",
    )
    return fixture_path, worker_path


async def _session_main_thread_id(
    client: httpx.AsyncClient,
    session_id: str,
) -> str:
    response = await client.get(f"/api/v1/sessions/{session_id}/main-thread")
    assert response.status_code == 200, response.text
    return response.json()["data"]["thread_id"]
