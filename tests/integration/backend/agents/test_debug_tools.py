from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import commentjson
import httpx
import pytest
from boxteam_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.agents.tool_identity import EXTENSION_TOOL_INVOKER_NAME
from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
)
from app.agents.tool_node_adapter import extract_agent_tools_by_name
from app.agents.tools.debugging import create_debugging_tools
from app.agents.tools.extension_invocation import (
    create_extension_catalog_resolver_from_tools,
    create_extension_tool_invoker_tool,
)
from app.core.trace_middleware import reset_current_gateway_id, set_current_gateway_id
from app.schemas.internal_v2.node_debug import (
    NodeDebugConfigurationCreateRequest,
    NodeDebugControlActionRequest,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.node_debug.service import NodeDebugService
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)
from tests.harness.python.developer_tools_gateway import (
    DeveloperToolsGateway,
    developer_tools_gateway_for_workspace,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.node_debug_dependencies import (
    TEST_THREAD_ID,
    node_debug_file_paths,
    permissive_node_debug_session_admission,
)
from tests.support.ports import integration_ports_for_file

TEST_SESSION_ID = "ses_e2e_debug"
DEBUG_TARGET_NAMES = frozenset(
    {
        "start_debugging",
        "stop_debugging",
        "step_over",
        "step_into",
        "step_out",
        "continue_execution",
        "pause_execution",
        "restart_debugging",
        "add_breakpoint",
        "add_logpoint",
        "remove_breakpoint",
        "clear_all_breakpoints",
        "list_breakpoints",
        "list_variable_names",
        "get_variables_values",
        "evaluate_expression",
    }
)
DEBUG_CONFIGURATION_TOOL_NAMES = frozenset(
    {
        "list_debug_configurations",
        "create_debug_configuration",
        "activate_debug_configuration",
        "delete_debug_configuration",
    }
)
FORBIDDEN_RUNTIME_FIELDS = frozenset(
    {
        "session_id",
        "sessionId",
        "thread_id",
        "threadId",
        "job_id",
        "jobId",
        "adapter",
        "launch",
        "runtime",
        "program",
        "inspectorPort",
        "debugpyPort",
        "vscodeSessionId",
        "frameId",
        "callFrameId",
    }
)


@pytest.fixture(scope="module", autouse=True)
def use_unused_model_provider(integration_workspace_config_path: str) -> None:
    """本文件不调用模型；避免健康检查依赖宿主机 API 凭据。"""
    config_path = Path(integration_workspace_config_path)
    source = commentjson.loads(config_path.read_text(encoding="utf-8"))
    workspace_settings = source["settings"]["workspace"]
    workspace_settings["llm"]["providers"] = {"primary": {
        "config_ref": "#/profiles/provider.primary",
        "models": {"default": {"model": "unused-debug-model", "config_ref": "context:provider/primary"}},
    }}
    source["profiles"]["provider.primary"]["settings"]["model_options"] = {
        "endpoint": "http://127.0.0.1:1/v1",
        "api_key": "",
        "custom_llm_provider": "openai",
        "api_mode": {
            "protocol": "chat_completions",
            "model_info": {"supports_function_calling": True, "supports_reasoning": False},
            "supports_reasoning": {"reasoning_content": False},
        },
    }
    workspace_settings["llm"]["model_plans"] = {"default": {
        "name": "默认方案", "primary": {"provider_id": "primary", "model_id": "default"}, "fallbacks": [],
    }}
    for agent in workspace_settings["agents"].values():
        for tool in agent.get("tools", {}).get("custom", []):
            embedding = tool.get("options", {}).get("embedding")
            if embedding is not None:
                embedding["model_ref"] = {"provider_id": "primary", "model_id": "default"}
    config_path.write_text(json.dumps(source, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

# 本文件的调试执行经真实 Gateway Debug 插件；工具 factory 仍保留适配器行为断言。


@pytest.fixture
async def debug_plugin_gateway(
    integration_workspace_root_path: str,
    request: pytest.FixtureRequest,
    prepared_developer_tools_package: Path,
) -> AsyncIterator[DeveloperToolsGateway]:
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    try:
        async with developer_tools_gateway_for_workspace(
            Path(integration_workspace_root_path),
            context.artifacts_dir / "debug-plugin",
            integration_ports_for_file(Path(__file__)).port(21),
            context.boxteam_home_for_node(request.node.nodeid),
            plugin_id="debugging",
            prepared_package_root=prepared_developer_tools_package,
        ) as gateway:
            gateway_token = set_current_gateway_id(gateway.gateway_id)
            try:
                yield gateway
            finally:
                reset_current_gateway_id(gateway_token)
    finally:
        context.close()


@pytest.fixture(autouse=True)
def debug_tool_request_context() -> AsyncIterator[None]:
    """为直接调用调试工具提供测试请求身份，不测 HTTP tracing。"""
    request_token = set_current_request_id(f"test-debug-plugin-{uuid4().hex}")
    try:
        yield
    finally:
        reset_current_request_id(request_token)


def _debug_service(
    workspace_root: Path,
    config_service: ConfigService,
    gateway: DeveloperToolsGateway,
    *,
    session_store: NodeDebugSessionStore | None = None,
) -> NodeDebugService:
    return NodeDebugService(
        workspace_root=workspace_root,
        workspace_id=gateway.workspace_id,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=config_service,
        session_store=session_store,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )


class _SessionCatalogResolverStub:
    def __init__(self, session_nodes_root: Path) -> None:
        self._session_nodes_root = session_nodes_root

    def resolve_session_node(self, session_id: str) -> Path:
        path = self._session_nodes_root / session_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def get_node(self, node_id: str) -> object:
        raise KeyError(node_id)

    def main_thread_id(self, session_id: str) -> str:
        return TEST_THREAD_ID

    def resolve_thread_node(self, session_id: str, thread_id: str) -> Path:
        path = self._session_nodes_root / session_id / "threads" / thread_id
        path.mkdir(parents=True, exist_ok=True)
        return path


def _write_debug_fixture(workspace_root: Path) -> tuple[Path, int]:
    source = """const globalValue = 11;
function compute(input) {
  const localValue = input + 1;
  const user = { name: 'Ada' };
  return { localValue, user };
}
const result = compute(41);
console.log(JSON.stringify(result));"""
    fixture_path = workspace_root / "debug-fixture.mjs"
    fixture_path.write_text(source + "\n", encoding="utf-8")
    return fixture_path, 3


def _write_secret_debug_fixture(workspace_root: Path) -> tuple[Path, int]:
    source = """function inspectSecrets() {
  const password = 'hunter2';
  const renamed = 'ghp_1234567890abcdefghijklmnopqrstuv';
  const tokenCount = 42;
  return { password, renamed, tokenCount };
}
console.log(inspectSecrets());"""
    fixture_path = workspace_root / "debug-secret-fixture.mjs"
    fixture_path.write_text(source + "\n", encoding="utf-8")
    return fixture_path, 5


def _write_cross_file_debug_fixture(
    workspace_root: Path,
) -> tuple[Path, Path, int, int]:
    worker_path = workspace_root / "debug-worker.mjs"
    worker_path.write_text(
        """export function transform(value) {
  const doubled = value * 2;
  return { value, doubled };
}
""",
        encoding="utf-8",
    )
    entry_path = workspace_root / "debug-entry.mjs"
    entry_path.write_text(
        """import { transform } from './debug-worker.mjs';
const input = 23;
const snapshot = transform(input);
console.log(JSON.stringify(snapshot));
""",
        encoding="utf-8",
    )
    return entry_path, worker_path, 3, 2


def _write_special_breakpoint_fixture(workspace_root: Path) -> tuple[Path, int]:
    fixture_path = workspace_root / "debug-special-breakpoints.mjs"
    fixture_path.write_text(
        """let total = 0;
for (let index = 1; index <= 4; index += 1) {
  total += index;
}
console.log(`total=${total}`);
""",
        encoding="utf-8",
    )
    return fixture_path, 3


async def _wait_for_debug_state(
    service: NodeDebugService,
    session_id: str,
    *,
    expected_status: str,
    output_fragment: str | None = None,
):
    state = await service.get_state(session_id, TEST_THREAD_ID)
    for _ in range(300):
        if state.status == expected_status and (
            output_fragment is None
            or any(output_fragment in line for line in state.output)
        ):
            return state
        await asyncio.sleep(0.01)
        state = await service.get_state(session_id, TEST_THREAD_ID)
    raise AssertionError(
        f"等待调试状态失败: status={state.status}, output={state.output!r}"
    )


def _debug_tools_by_name(
    service: NodeDebugService,
    *,
    session_id: str = TEST_SESSION_ID,
) -> dict[str, object]:
    binding = ThreadRuntimeBinding(
        session_id=session_id,
        thread_id=TEST_THREAD_ID,
    )
    return {
        tool.name: tool
        for tool in create_debugging_tools(
            session_id=session_id,
            node_debug_service=service,
            invocation_context=ToolInvocationContext(thread_binding=binding),
            thread_binding=binding,
        )
    }


def _payload(result: object) -> dict[str, object]:
    assert isinstance(result, str)
    return json.loads(result)


def _relative_path(workspace_root: Path, file_path: Path) -> str:
    return file_path.relative_to(workspace_root).as_posix()


@pytest.mark.asyncio
async def test_backend_catalog_exposes_debug_custom_tool_group(
    integration_client: httpx.AsyncClient,
) -> None:
    response = await integration_client.get(
        "/api/v1/tools", params={"agent_id": "default"}
    )

    assert response.status_code == 200, response.text
    tools = {item["tool_id"]: item for item in response.json()["data"]}
    expected_names = DEBUG_TARGET_NAMES | DEBUG_CONFIGURATION_TOOL_NAMES
    assert expected_names <= tools.keys()
    assert EXTENSION_TOOL_INVOKER_NAME not in tools
    catalog_text = json.dumps(response.json()["data"], ensure_ascii=False)
    assert "invoke_custom_tool" not in catalog_text

    for target_name in expected_names:
        definition = tools[target_name]
        assert definition["group_id"] == "debugging"
        assert definition["kind"] == "debugging"
        parameters = definition["parameters"]
        assert parameters["type"] == "object"
        assert parameters["additionalProperties"] is False
        properties = parameters.get("properties", {})
        assert isinstance(properties, dict)
        assert not FORBIDDEN_RUNTIME_FIELDS.intersection(properties)

    assert set(tools["start_debugging"]["parameters"]["properties"]) == {
        "fileFullPath",
        "workingDirectory",
        "testName",
        "configurationName",
        "debugConfigurationId",
    }


def test_provider_model_schema_keeps_only_fixed_extension_envelope(
    tmp_path: Path,
) -> None:
    """Provider 只看固定信封；调试目标只存在于内层目录。"""

    debug_tools = create_debugging_tools(
        session_id="ses_api_envelope",
        node_debug_service=MagicMock(),
        invocation_context=ToolInvocationContext(),
    )
    envelope = create_extension_tool_invoker_tool(
        debug_tools,
        catalog_binding_resolver=create_extension_catalog_resolver_from_tools(debug_tools),
    )
    provider_agent = create_agent(
        FakeListChatModel(responses=["ok"]),
        tools=[envelope],
    )
    provider_tools = extract_agent_tools_by_name(provider_agent)

    assert set(provider_tools) == {EXTENSION_TOOL_INVOKER_NAME}
    schema = provider_tools[EXTENSION_TOOL_INVOKER_NAME].tool_call_schema.model_json_schema()
    assert set(schema["properties"]) == {"tool_name", "arguments"}
    assert schema["required"] == ["tool_name", "arguments"]
    assert "invoke_custom_tool" not in json.dumps(schema, ensure_ascii=False)
    exposed_text = envelope.description + json.dumps(schema, ensure_ascii=False)
    assert all(target_name not in exposed_text for target_name in DEBUG_TARGET_NAMES)
    assert all(
        target_name not in exposed_text for target_name in DEBUG_CONFIGURATION_TOOL_NAMES
    )


@pytest.mark.asyncio
async def test_node_inspector_tool_adapter_integration_session(
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    debug_plugin_gateway: DeveloperToolsGateway,
) -> None:
    workspace_root = Path(integration_workspace_root_path).resolve()
    fixture_path, breakpoint_line = _write_debug_fixture(workspace_root)
    config_service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=Path(integration_workspace_config_path),
        workspace_root=workspace_root,
    )
    config_service.validate_workspace_config()
    service = NodeDebugService(
        workspace_root=workspace_root,
        workspace_id=debug_plugin_gateway.workspace_id,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=config_service,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )
    tools = _debug_tools_by_name(service)

    try:
        breakpoint_result = _payload(
            await tools["add_breakpoint"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "line": breakpoint_line,
                }
            )
        )
        assert breakpoint_result["ok"] is True
        assert breakpoint_result["state"]["status"] == "idle"

        start_result = _payload(
            await tools["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "workingDirectory": ".",
                }
            )
        )
        assert start_result["ok"] is True, start_result
        assert start_result["state"]["status"] == "paused"
        assert start_result["state"]["error_message"] is None
        assert "inspector_url" not in start_result["state"]
        assert "session_id" not in start_result["state"]
        assert "pid" not in start_result["state"]
        assert "call_frame_id" not in start_result["state"]["call_stack"][0]
        assert "actions" not in start_result["state"]
        assert "debugger_binding" not in start_result["state"]
        assert "variables" not in start_result["state"]["call_stack"][0]
        assert start_result["state"]["call_stack"][0]["path"] == (
            fixture_path.relative_to(workspace_root).as_posix()
        )
        assert start_result["state"]["call_stack"][0]["line"] == breakpoint_line
        started = await service.get_state(TEST_SESSION_ID, TEST_THREAD_ID)
        assert started.actions[-1].tool_name == "start_debugging"
        assert started.actions[-1].actor == "ai"
        assert not any(
            action.action == "start" and action.tool_name is None for action in started.actions
        )

        names_result = _payload(
            await tools["list_variable_names"].ainvoke({"scope": "local"})
        )
        names = {item["name"] for item in names_result["variables"]}
        assert "input" in names

        values_result = _payload(
            await tools["get_variables_values"].ainvoke(
                {"variableNames": ["input"], "scope": "local"}
            )
        )
        assert values_result["variables"][0]["value"] == "41"

        evaluation_result = _payload(
            await tools["evaluate_expression"].ainvoke({"expression": "input + 1"})
        )
        assert evaluation_result["ok"] is True
        assert evaluation_result["state"]["last_evaluation"]["value"] == "42"

        evaluation_failure = _payload(await tools["evaluate_expression"].ainvoke(
            {"expression": '(() => { throw new Error("debug-evaluation-failure") })()'},
        ))
        assert evaluation_failure["ok"] is False
        assert evaluation_failure["error"]["code"] == "DEBUG_EVALUATION_FAILED"
        assert evaluation_failure["state"]["status"] == "paused"
        assert "debug-evaluation-failure" in evaluation_failure["state"]["last_evaluation"]["error"]
        evaluated = await service.get_state(TEST_SESSION_ID, TEST_THREAD_ID)
        assert evaluated.actions[-1].tool_name == "evaluate_expression"
        assert evaluated.actions[-1].result == "error"

        step_result = _payload(await tools["step_over"].ainvoke({}))
        assert step_result["ok"] is True
        assert step_result["state"]["status"] == "paused"
        assert step_result["state"]["error_message"] is None
        stepped_names = _payload(
            await tools["get_variables_values"].ainvoke(
                {"variableNames": ["localValue"], "scope": "local"}
            )
        )
        assert stepped_names["variables"][0]["value"] == "42"

        continue_result = _payload(await tools["continue_execution"].ainvoke({}))
        assert continue_result["ok"] is True
        assert continue_result["state"]["status"] in {"running", "exited"}

        listed_result = _payload(await tools["list_breakpoints"].ainvoke({}))
        assert listed_result["ok"] is True
        assert listed_result["state"]["breakpoints"][0]["condition"] is None
        assert "actions" not in listed_result["state"]
        listed = await service.get_state(TEST_SESSION_ID, TEST_THREAD_ID)
        assert listed.actions[-1].tool_name == "list_breakpoints"

        restarted_from_start = _payload(
            await tools["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "workingDirectory": ".",
                }
            )
        )
        assert restarted_from_start["ok"] is True
        assert restarted_from_start["state"]["status"] == "paused"
        assert len(restarted_from_start["state"]["breakpoints"]) == 1
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_node_inspector_tool_adapter_integration_isolation(
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    debug_plugin_gateway: DeveloperToolsGateway,
) -> None:
    workspace_root = Path(integration_workspace_root_path).resolve()
    fixture_path, breakpoint_line = _write_debug_fixture(workspace_root)
    config_service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=Path(integration_workspace_config_path),
        workspace_root=workspace_root,
    )
    config_service.validate_workspace_config()
    service = _debug_service(workspace_root, config_service, debug_plugin_gateway)
    tools = create_debugging_tools(
        session_id="ses_e2e_debug_isolated",
        node_debug_service=service,
        invocation_context=ToolInvocationContext(
            thread_binding=ThreadRuntimeBinding(
                session_id="ses_e2e_debug_isolated",
                thread_id=TEST_THREAD_ID,
            )
        ),
    )
    by_name = {tool.name: tool for tool in tools}
    other_tools = {
        tool.name: tool
        for tool in create_debugging_tools(
            session_id="ses_other_debug_session",
            node_debug_service=service,
            invocation_context=ToolInvocationContext(
                thread_binding=ThreadRuntimeBinding(
                    session_id="ses_other_debug_session",
                    thread_id=TEST_THREAD_ID,
                )
            ),
        )
    }

    try:
        virtual_root_configuration = _payload(
            await by_name["create_debug_configuration"].ainvoke(
                {
                    "name": "Agent 虚拟根路径",
                    "fileFullPath": fixture_path.name,
                    "workingDirectory": ".",
                }
            )
        )
        assert virtual_root_configuration["ok"] is True
        assert virtual_root_configuration["state"]["script_path"] == fixture_path.name
        assert virtual_root_configuration["state"]["working_directory"] == ""
        assert virtual_root_configuration["state"]["status"] == "idle"
        assert virtual_root_configuration["created_configuration"] == {
            "scope": "thread", "configuration_id": virtual_root_configuration["state"]["active_configuration_id"],
            "name": "Agent 虚拟根路径",
        }

        unsupported_test_result = _payload(
            await by_name["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "workingDirectory": ".",
                    "testName": "compute",
                }
            )
        )
        assert unsupported_test_result["ok"] is False
        assert unsupported_test_result["error"]["code"] == "UNSUPPORTED_TEST_TARGET"

        invalid_path_result = _payload(
            await by_name["start_debugging"].ainvoke(
                {
                    "fileFullPath": "../outside.mjs",
                    "workingDirectory": ".",
                }
            )
        )
        assert invalid_path_result["ok"] is False
        assert invalid_path_result["error"]["code"] == "INVALID_DEBUG_ARGUMENT"

        logpoint_result = _payload(
            await by_name["add_logpoint"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "line": breakpoint_line,
                    "logMessage": "localValue={localValue}",
                }
            )
        )
        assert logpoint_result["ok"] is True
        assert logpoint_result["state"]["status"] == "idle"
        assert logpoint_result["state"]["breakpoints"][0]["log_message"] == (
            "localValue={localValue}"
        )
        assert "inspector_url" not in logpoint_result["state"]

        removed_logpoint = _payload(
            await by_name["remove_breakpoint"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "line": breakpoint_line,
                }
            )
        )
        assert removed_logpoint["ok"] is True

        other_session = await service.get_state(
            "ses_other_debug_session", TEST_THREAD_ID
        )
        assert other_session.status == "idle"
        assert other_session.breakpoints == []
        assert other_session.actions == []

        add_result = _payload(
            await by_name["add_breakpoint"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "line": breakpoint_line,
                    "condition": "input === 41",
                }
            )
        )
        assert add_result["state"]["breakpoints"][0]["path"] == (
            fixture_path.relative_to(workspace_root).as_posix()
        )
        assert "session_id" not in add_result["state"]
        assert "breakpoint_id" not in add_result["state"]["breakpoints"][0]
        assert "inspector_id" not in add_result["state"]["breakpoints"][0]
        start_result = _payload(
            await by_name["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "workingDirectory": ".",
                }
            )
        )
        assert start_result["ok"] is True
        assert start_result["state"]["status"] == "paused"
        assert start_result["state"]["breakpoints"][0]["condition"] == "input === 41"
        other_add_result = _payload(
            await other_tools["add_breakpoint"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "line": breakpoint_line,
                }
            )
        )
        assert other_add_result["ok"] is True
        other_start_result = _payload(
            await other_tools["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "workingDirectory": ".",
                }
            )
        )
        assert other_start_result["ok"] is True
        assert other_start_result["state"]["status"] == "paused"
        state = await service.get_state(
            "ses_e2e_debug_isolated", TEST_THREAD_ID
        )
        other_state = await service.get_state(
            "ses_other_debug_session", TEST_THREAD_ID
        )
        assert state.pid is not None
        assert other_state.pid is not None
        assert state.pid != other_state.pid
        assert "pid" not in start_result["state"]
        assert "pid" not in other_start_result["state"]
        stop_result = _payload(await by_name["stop_debugging"].ainvoke({}))
        assert stop_result["ok"] is True
        other_stop_result = _payload(await other_tools["stop_debugging"].ainvoke({}))
        assert other_stop_result["ok"] is True
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_node_inspector_hit_count_and_logpoint_runtime_semantics(
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    debug_plugin_gateway: DeveloperToolsGateway,
) -> None:
    workspace_root = Path(integration_workspace_root_path).resolve()
    fixture_path, breakpoint_line = _write_special_breakpoint_fixture(workspace_root)
    config_service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=Path(integration_workspace_config_path),
        workspace_root=workspace_root,
    )
    service = _debug_service(workspace_root, config_service, debug_plugin_gateway)
    tools = _debug_tools_by_name(service)

    try:
        added = _payload(
            await tools["add_breakpoint"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "line": breakpoint_line,
                    "hitCondition": 3,
                }
            )
        )
        assert added["ok"] is True
        assert added["state"]["breakpoints"][0]["hit_condition"] == 3

        started = _payload(
            await tools["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "workingDirectory": ".",
                }
            )
        )
        assert started["state"]["status"] == "paused"
        values = _payload(
            await tools["get_variables_values"].ainvoke(
                {"variableNames": ["index"], "scope": "local"}
            )
        )
        assert values["variables"][0]["value"] == "3"

        await tools["continue_execution"].ainvoke({})
        await _wait_for_debug_state(
            service,
            "ses_e2e_debug",
            expected_status="exited",
        )
        await tools["clear_all_breakpoints"].ainvoke({})
        logpoint = _payload(
            await tools["add_logpoint"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "line": breakpoint_line,
                    "logMessage": "index={index}",
                    "condition": "index % 2 === 0",
                    "hitCondition": 2,
                }
            )
        )
        assert logpoint["ok"] is True

        restarted = _payload(await tools["restart_debugging"].ainvoke({}))
        assert restarted["state"]["status"] in {"running", "exited"}
        completed = await _wait_for_debug_state(
            service,
            "ses_e2e_debug",
            expected_status="exited",
            output_fragment="[日志点] index=2",
        )
        assert completed.call_stack == []
        assert any(line == "total=10" for line in completed.output)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_node_logpoint_reports_invalid_interpolation_without_pausing(
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    debug_plugin_gateway: DeveloperToolsGateway,
) -> None:
    workspace_root = Path(integration_workspace_root_path).resolve()
    fixture_path, breakpoint_line = _write_special_breakpoint_fixture(workspace_root)
    config_service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=Path(integration_workspace_config_path),
        workspace_root=workspace_root,
    )
    service = _debug_service(workspace_root, config_service, debug_plugin_gateway)
    tools = _debug_tools_by_name(service)

    try:
        malformed = _payload(
            await tools["add_logpoint"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "line": breakpoint_line,
                    "logMessage": "index={",
                }
            )
        )
        assert malformed["ok"] is False
        assert malformed["error"]["code"] == "INVALID_DEBUG_ARGUMENT"
        assert malformed["state"]["breakpoints"] == []

        added = _payload(
            await tools["add_logpoint"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "line": breakpoint_line,
                    "logMessage": "missing={doesNotExist}",
                }
            )
        )
        assert added["ok"] is True

        started = _payload(
            await tools["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "workingDirectory": ".",
                }
            )
        )
        assert started["ok"] is True
        completed = await _wait_for_debug_state(
            service,
            "ses_e2e_debug",
            expected_status="exited",
            output_fragment="[日志点错误]",
        )
        assert completed.call_stack == []
        assert completed.error_message is not None
        assert "日志点求值失败" in completed.error_message
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_node_debug_rejects_unimplemented_adapter(
    integration_workspace_root_path: str,
    debug_plugin_gateway: DeveloperToolsGateway,
) -> None:
    workspace_root = Path(integration_workspace_root_path).resolve() / "adapter-fixture"
    workspace_root.mkdir(parents=True, exist_ok=True)
    fixture_path, _ = _write_debug_fixture(workspace_root)
    boxteam_root = workspace_root / ".boxteam"
    boxteam_root.mkdir(parents=True, exist_ok=True)
    config_path = workspace_root / "base.jsonc"
    config_path.write_text(
        json.dumps(
            {
                "runtime": {
                    "gateway": {
                        "connection": {"url": debug_plugin_gateway.gateway_url}
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    workspace_config_path = boxteam_root / "workspace.jsonc"
    workspace_config_path.write_text(
        json.dumps(
            {
                "runtime": {
                    "debug": {
                        "launch_profiles": {
                            "python-debugpy": {
                                "adapter": "debugpy",
                                "runtime": "python",
                                "program": "debug-fixture.py",
                                "working_directory": "",
                                "args": [],
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    config_service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=config_path,
        workspace_root=workspace_root,
    )
    config_service.validate_workspace_config()
    service = NodeDebugService(
        workspace_root=workspace_root,
        workspace_id=debug_plugin_gateway.workspace_id,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=config_service,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )
    binding = ThreadRuntimeBinding(
        session_id="ses_debugpy_rejection",
        thread_id=TEST_THREAD_ID,
    )
    tools = {
        tool.name: tool
        for tool in create_debugging_tools(
            session_id="ses_debugpy_rejection",
            node_debug_service=service,
            invocation_context=ToolInvocationContext(thread_binding=binding),
            thread_binding=binding,
        )
    }

    try:
        result = _payload(
            await tools["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "workingDirectory": ".",
                    "configurationName": "python-debugpy",
                }
            )
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "UNSUPPORTED_DEBUG_FEATURE"
        assert "debugpy" in result["error"]["message"]
        assert result["state"]["status"] == "idle"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_node_inspector_agent_results_enforce_least_privilege_and_redaction(
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    debug_plugin_gateway: DeveloperToolsGateway,
) -> None:
    workspace_root = Path(integration_workspace_root_path).resolve()
    fixture_path, breakpoint_line = _write_secret_debug_fixture(workspace_root)
    config_service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=Path(integration_workspace_config_path),
        workspace_root=workspace_root,
    )
    config_service.validate_workspace_config()
    service = _debug_service(workspace_root, config_service, debug_plugin_gateway)
    tools = _debug_tools_by_name(service)

    try:
        await tools["add_breakpoint"].ainvoke(
            {
                "fileFullPath": _relative_path(workspace_root, fixture_path),
                "line": breakpoint_line,
            }
        )
        start_result = _payload(
            await tools["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, fixture_path),
                    "workingDirectory": ".",
                }
            )
        )
        assert start_result["state"]["status"] == "paused"
        assert "variables" not in start_result["state"]["call_stack"][0]
        assert "hunter2" not in json.dumps(start_result)
        assert "ghp_" not in json.dumps(start_result)

        values_result = _payload(
            await tools["get_variables_values"].ainvoke(
                {
                    "variableNames": ["password", "renamed", "tokenCount"],
                    "scope": "local",
                }
            )
        )
        values = {item["name"]: item["value"] for item in values_result["variables"]}
        assert values == {
            "password": "<redacted: possible secret>",
            "renamed": "<redacted: possible secret>",
            "tokenCount": "42",
        }
        assert values_result["redaction_notice"]

        evaluation_result = _payload(
            await tools["evaluate_expression"].ainvoke({"expression": "password"})
        )
        assert evaluation_result["state"]["last_evaluation"]["value"] == (
            "<redacted: possible secret>"
        )
        assert evaluation_result["redaction_notice"]
        assert "hunter2" not in json.dumps(evaluation_result)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_human_and_agent_share_cross_file_debug_runtime(
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    debug_plugin_gateway: DeveloperToolsGateway,
) -> None:
    workspace_root = Path(integration_workspace_root_path).resolve()
    entry_path, worker_path, entry_line, worker_line = _write_cross_file_debug_fixture(
        workspace_root
    )
    config_service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=Path(integration_workspace_config_path),
        workspace_root=workspace_root,
    )
    config_service.validate_workspace_config()
    service = _debug_service(workspace_root, config_service, debug_plugin_gateway)
    tools = _debug_tools_by_name(service)

    try:
        await tools["add_breakpoint"].ainvoke(
            {
                "fileFullPath": _relative_path(workspace_root, entry_path),
                "line": entry_line,
            }
        )
        await tools["add_breakpoint"].ainvoke(
            {
                "fileFullPath": _relative_path(workspace_root, worker_path),
                "line": worker_line,
            }
        )
        started = _payload(
            await tools["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, entry_path),
                    "workingDirectory": ".",
                }
            )
        )
        assert started["state"]["status"] == "paused"
        assert started["state"]["call_stack"][0]["path"] == "debug-entry.mjs"
        assert started["state"]["call_stack"][0]["line"] == entry_line

        # 人类通过 Web API 使用的同一服务直接继续，不需要接管或交接。
        human_state = await service.apply_action(
            command=NodeDebugControlActionRequest(
                session_id="ses_e2e_debug",
                thread_id=TEST_THREAD_ID,
                action="continue",
            ),
        )
        assert human_state.status == "paused"
        assert human_state.call_stack[0].path == "debug-worker.mjs"
        assert human_state.call_stack[0].line == worker_line
        assert human_state.actions[-1].actor == "human"

        values = _payload(
            await tools["get_variables_values"].ainvoke(
                {"variableNames": ["value"], "scope": "local"}
            )
        )
        assert values["variables"][0]["value"] == "23"
        completed = _payload(await tools["continue_execution"].ainvoke({}))
        assert completed["state"]["status"] in {"running", "exited"}
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_active_debug_session_invalidates_changed_source_without_blocking_controls(
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    debug_plugin_gateway: DeveloperToolsGateway,
) -> None:
    workspace_root = Path(integration_workspace_root_path).resolve()
    entry_path, worker_path, _entry_line, worker_line = _write_cross_file_debug_fixture(
        workspace_root
    )
    config_service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=Path(integration_workspace_config_path),
        workspace_root=workspace_root,
    )
    config_service.validate_workspace_config()
    service = _debug_service(workspace_root, config_service, debug_plugin_gateway)
    tools = _debug_tools_by_name(service)

    try:
        configured = _payload(
            await tools["create_debug_configuration"].ainvoke(
                {
                    "name": "跨文件失效提醒",
                    "fileFullPath": _relative_path(workspace_root, entry_path),
                    "workingDirectory": ".",
                    "configurationName": "node-default",
                    "arguments": [],
                }
            )
        )
        assert configured["ok"] is True
        await tools["add_breakpoint"].ainvoke(
            {
                "fileFullPath": _relative_path(workspace_root, worker_path),
                "line": worker_line,
            }
        )
        started = _payload(
            await tools["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, entry_path),
                    "workingDirectory": ".",
                }
            )
        )
        assert started["state"]["call_stack"][0]["path"] == "debug-worker.mjs"

        original = worker_path.read_text(encoding="utf-8")
        worker_path.write_text("// 已插入说明\n" + original, encoding="utf-8")
        changed = await service.get_state("ses_e2e_debug", TEST_THREAD_ID)
        assert changed.requires_restart is True
        assert changed.source_changed_paths == ["debug-worker.mjs"]
        assert changed.breakpoints[0].line == worker_line
        assert changed.breakpoints[0].relocation_status == "pending_update"

        # 源码变化只让断点失效，不阻止人类继续当前已经加载的 Node 代码。
        continued = await service.apply_action(
            command=NodeDebugControlActionRequest(
                session_id="ses_e2e_debug",
                thread_id=TEST_THREAD_ID,
                action="continue",
            ),
        )
        if continued.status == "running":
            continued = await _wait_for_debug_state(
                service,
                "ses_e2e_debug",
                expected_status="exited",
            )
        assert continued.status == "exited"
        assert continued.breakpoints[0].relocation_status == "pending_update"

        restarted = _payload(await tools["restart_debugging"].ainvoke({}))
        assert restarted["state"]["status"] == "exited"
        assert restarted["state"]["requires_restart"] is False
        assert restarted["state"]["breakpoints"][0]["relocation_status"] == "pending_update"
        assert restarted["invalid_breakpoints"][0]["path"] == "debug-worker.mjs"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_start_and_finish_report_invalid_breakpoints_at_both_boundaries(
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    debug_plugin_gateway: DeveloperToolsGateway,
) -> None:
    workspace_root = Path(integration_workspace_root_path).resolve()
    entry_path, worker_path, entry_line, worker_line = _write_cross_file_debug_fixture(
        workspace_root
    )
    config_service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=Path(integration_workspace_config_path),
        workspace_root=workspace_root,
    )
    config_service.validate_workspace_config()
    service = _debug_service(workspace_root, config_service, debug_plugin_gateway)
    tools = _debug_tools_by_name(service)

    try:
        configured = _payload(
            await tools["create_debug_configuration"].ainvoke(
                {
                    "name": "开始结束失效反馈",
                    "fileFullPath": _relative_path(workspace_root, entry_path),
                    "workingDirectory": ".",
                    "configurationName": "node-default",
                    "arguments": [],
                }
            )
        )
        assert configured["ok"] is True
        await tools["add_breakpoint"].ainvoke(
            {
                "fileFullPath": _relative_path(workspace_root, entry_path),
                "line": entry_line,
            }
        )
        await tools["add_breakpoint"].ainvoke(
            {
                "fileFullPath": _relative_path(workspace_root, worker_path),
                "line": worker_line,
            }
        )

        # 启动前只修改 worker，让它的断点先失效；entry 断点仍应真实命中。
        worker_path.write_text(
            "// 启动前新增说明\n" + worker_path.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        started = _payload(
            await tools["start_debugging"].ainvoke(
                {
                    "fileFullPath": _relative_path(workspace_root, entry_path),
                    "workingDirectory": ".",
                }
            )
        )
        assert started["ok"] is True
        assert started["state"]["status"] == "paused"
        assert started["state"]["call_stack"][0]["path"] == "debug-entry.mjs"
        assert started["state"]["call_stack"][0]["line"] == entry_line
        assert started["invalid_breakpoints"] == [
            {
                "path": "debug-worker.mjs",
                "line": worker_line,
                "column": 1,
                "original_line": worker_line,
                "relocation_status": "pending_update",
                "relocation_message": (
                    "源码已变化，断点未自动重定位；请检查后重新设置 "
                    f"debug-worker.mjs:{worker_line}"
                ),
            }
        ]

        # 运行中再修改 entry，让第二个原本有效的断点也失效。
        entry_path.write_text(
            "// 运行中新增说明\n" + entry_path.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        changed = await service.get_state("ses_e2e_debug", TEST_THREAD_ID)
        assert changed.status == "paused"
        assert {breakpoint.relocation_status for breakpoint in changed.breakpoints} == {
            "pending_update"
        }
        assert {breakpoint.path for breakpoint in changed.breakpoints} == {
            "debug-entry.mjs",
            "debug-worker.mjs",
        }

        finished = _payload(await tools["continue_execution"].ainvoke({}))
        if finished["state"]["status"] == "running":
            # 目标进程可能在 continue 返回后才完成退出；停止动作作为最终
            # 控制调用仍必须返回同一组失效断点提醒。
            finished = _payload(await tools["stop_debugging"].ainvoke({}))
        assert finished["state"]["status"] == "exited"
        assert {
            item["path"] for item in finished["invalid_breakpoints"]
        } == {"debug-entry.mjs", "debug-worker.mjs"}
        assert all(
            item["relocation_status"] == "pending_update"
            for item in finished["invalid_breakpoints"]
        )
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_session_launch_configuration_is_restored_after_service_restart(
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    debug_plugin_gateway: DeveloperToolsGateway,
) -> None:
    workspace_root = Path(integration_workspace_root_path).resolve()
    entry_path, worker_path, _entry_line, worker_line = _write_cross_file_debug_fixture(
        workspace_root
    )
    config_service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=Path(integration_workspace_config_path),
        workspace_root=workspace_root,
    )
    config_service.validate_workspace_config()
    resolver = _SessionCatalogResolverStub(
        workspace_root / ".boxteam" / "test-debug-session-nodes"
    )
    store = NodeDebugSessionStore(resolver)
    session_id = "ses_persisted_debug_configuration"
    first = NodeDebugService(
        workspace_root=workspace_root,
        workspace_id=debug_plugin_gateway.workspace_id,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=config_service,
        session_store=store,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )

    try:
        configured = await first.create_configuration(
            NodeDebugConfigurationCreateRequest(
                session_id=session_id,
                thread_id=TEST_THREAD_ID,
                name="可恢复方案",
                script_path="debug-entry.mjs",
                working_directory="",
                launch_profile_name="node-default",
                args=["session-argument"],
                breakpoints=[
                    {
                        "path": "debug-worker.mjs",
                        "line": worker_line,
                    }
                ],
            )
        )
        configuration_id = configured.active_configuration_id
        assert configuration_id is not None
        started = await first.start(
            session_id=session_id,
                thread_id=TEST_THREAD_ID,
            configuration_id=configuration_id,
            path=str(worker_path),
            working_directory=str(workspace_root),
            launch_profile_name=None,
            args=["ignored-argument"],
            breakpoints=[],
        )
        assert started.status == "paused"
        assert started.script_path == entry_path.relative_to(workspace_root).as_posix()
        assert started.args == ["session-argument"]
    finally:
        await first.close()

    restored = NodeDebugService(
        workspace_root=workspace_root,
        workspace_id=debug_plugin_gateway.workspace_id,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=config_service,
        session_store=store,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )
    restored_state = await restored.get_state(session_id, TEST_THREAD_ID)
    assert restored_state.status == "idle"
    assert restored_state.script_path == "debug-entry.mjs"
    assert restored_state.working_directory == ""
    assert restored_state.launch_profile_name == "node-default"
    assert restored_state.args == ["session-argument"]
    assert restored_state.breakpoints[0].path == "debug-worker.mjs"
    assert "inspector_id" not in restored_state.breakpoints[0].model_dump()


@pytest.mark.asyncio
async def test_node_debug_config_integration_profile_override_and_legacy_compatibility(
    integration_workspace_root_path: str,
) -> None:
    workspace_root = (
        Path(integration_workspace_root_path).resolve() / "config-profile-fixture"
    )
    boxteam_root = workspace_root / ".boxteam"
    boxteam_root.mkdir(parents=True, exist_ok=True)
    base_config_path = workspace_root / "legacy.jsonc"
    base_config_path.write_text(json.dumps({"runtime": {}}), encoding="utf-8")
    (boxteam_root / "workspace.jsonc").write_text(
        json.dumps(
            {
                "runtime": {
                    "debug": {
                        "command_timeout_seconds": 2,
                        "launch_profiles": {
                            "node-test": {
                                "adapter": "node_inspector",
                                "runtime": "node",
                                "program": "debug-fixture.mjs",
                                "working_directory": "",
                                "args": ["--from-profile"],
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=base_config_path,
        workspace_root=workspace_root,
    )

    config = service.get_debug_runtime_config()

    assert config["command_timeout_seconds"] == 2.0
    assert config["launch_profiles"]["node-test"]["args"] == ["--from-profile"]
    assert config["node"]["inspector_port"] == 0

    legacy_config_path = workspace_root / "legacy-without-debug.jsonc"
    legacy_config_path.write_text(
        json.dumps({"runtime": {}}),
        encoding="utf-8",
    )
    legacy_service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=legacy_config_path,
    )
    legacy_config = legacy_service.get_debug_runtime_config()
    assert legacy_config["default_adapter"] == "node_inspector"
    assert legacy_config["node"]["inspector_port"] == 0
