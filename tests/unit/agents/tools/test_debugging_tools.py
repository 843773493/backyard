from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
)
from app.agents.tools.debug_redaction import REDACTION_PLACEHOLDER
from app.agents.tools.debugging import create_debugging_tools
from app.core.resource_uri import resource_display_uri
from app.core.workspace_identity import bind_workspace_id
from app.schemas.internal_v2.node_debug import (
    NodeDebugBreakpointDTO,
    NodeDebugConfigurationDTO,
    NodeDebugConfigurationSummaryDTO,
    NodeDebugEvaluationDTO,
    NodeDebugSetBreakpointActionRequest,
    NodeDebugSetBreakpointParams,
    NodeDebugStackFrameDTO,
    NodeDebugStateDTO,
    NodeDebugVariableDTO,
)
from app.services.infrastructure.node_debug.configuration.configuration_factory import (
    NodeDebugConfigurationFactory,
)
from tests.support.node_debug_dependencies import node_debug_file_paths

_MAIN_THREAD_ID = "thr_00000000700070008000000000000001"
_CHILD_THREAD_ID = "thr_00000000700070008000000000000002"
_MISSING_CONFIGURATION_ID = "dbgcfg_" + "b" * 32


@pytest.fixture
def debug_service_factory() -> Callable[[Path], MagicMock]:
    def create(root: Path) -> MagicMock:
        service = MagicMock()
        factory = NodeDebugConfigurationFactory(file_paths=node_debug_file_paths(root))
        service.workspace_relative_path.side_effect = factory.workspace_relative_path
        return service
    return create


@pytest.mark.asyncio
@pytest.mark.parametrize("input_kind", ["relative", "absolute", "uri", "outside"])
async def test_debugging_source_targets_share_workspace_resolution(tmp_path: Path, input_kind: str, debug_service_factory) -> None:
    workspace = tmp_path / "workspace"
    workspace_id = bind_workspace_id(workspace, "019d1b4a-1111-7000-8000-000000000001")
    session_id = "ses_debug_target"
    state = NodeDebugStateDTO(session_id=session_id, thread_id=_MAIN_THREAD_ID, status="idle")
    service = debug_service_factory(workspace)
    service.get_state = AsyncMock(return_value=state)
    service.record_tool_action = AsyncMock()
    service.apply_action = AsyncMock(return_value=state)
    context = ToolInvocationContext(thread_binding=ThreadRuntimeBinding(session_id=session_id, thread_id=_MAIN_THREAD_ID))
    context.set_tool_call_id("call_source_target")
    tools = create_debugging_tools(session_id=session_id, node_debug_service=service, invocation_context=context)
    target = {
        "relative": "source.mjs",
        "absolute": str(workspace / "source.mjs"),
        "uri": resource_display_uri(scope="workspace", scope_id=workspace_id, kind="files", tail_segments=("root", "source.mjs")),
        "outside": str(tmp_path / "outside.mjs"),
    }[input_kind]
    result = await next(tool for tool in tools if tool.name == "add_breakpoint").ainvoke({"fileFullPath": target, "line": 2})
    assert json.loads(result)["ok"] is (input_kind != "outside")
    if input_kind == "outside":
        service.apply_action.assert_not_awaited()
    else:
        command = service.apply_action.await_args.kwargs["command"]
        assert (command.session_id, command.thread_id, command.params.path) == (session_id, _MAIN_THREAD_ID, "source.mjs")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["reconcile_required", "execution_lost"])
async def test_debugging_stop_unknown_does_not_report_success(tmp_path: Path, debug_service_factory, status) -> None:
    state = NodeDebugStateDTO(
        session_id="ses_debug_target", thread_id=_MAIN_THREAD_ID,
        status=status, error_message="未能核实原调试进程退出",
    )
    service = debug_service_factory(tmp_path)
    service.has_debug_run_selection.return_value = False
    service.apply_action = AsyncMock(return_value=state)
    service.record_tool_action = AsyncMock()
    context = ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
        session_id=state.session_id, thread_id=state.thread_id,
    ))
    tools = create_debugging_tools(session_id=state.session_id, node_debug_service=service, invocation_context=context)
    result = json.loads(await next(tool for tool in tools if tool.name == "stop_debugging").ainvoke({}))
    assert result["ok"] is False
    assert result["error"] == {"code": "DEBUG_STOP_RESULT_UNKNOWN", "message": state.error_message}
    assert result["state"]["status"] == status
    service.apply_action.assert_awaited_once()
    assert service.record_tool_action.await_args.kwargs["result"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_name", "arguments", "service_method"), [
    ("create_debug_configuration", {"name": "fixture", "fileFullPath": "fixture.mjs", "workingDirectory": "."}, "create_configuration"),
    ("activate_debug_configuration", {"debugConfigurationId": _MISSING_CONFIGURATION_ID}, "activate_configuration"),
    ("start_debugging", {"fileFullPath": "fixture.mjs", "workingDirectory": "."}, "start"),
    ("restart_debugging", {}, "restart"),
])
async def test_attached_run_does_not_implicitly_switch_to_thread(
    tmp_path: Path, debug_service_factory, tool_name, arguments, service_method,
) -> None:
    service = debug_service_factory(tmp_path)
    service.has_debug_run_selection.return_value = True
    tools = create_debugging_tools(
        session_id="ses_debug_attached", node_debug_service=service,
        invocation_context=ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
            session_id="ses_debug_attached", thread_id=_MAIN_THREAD_ID,
        )),
    )
    payload = json.loads(await next(tool for tool in tools if tool.name == tool_name).ainvoke(arguments))
    assert payload["ok"] is False
    assert payload["error"]["code"] == (
        "DEBUG_ACTION_NOT_SUPPORTED" if tool_name == "restart_debugging" else "DEBUG_THREAD_TARGET_REQUIRED"
    )
    getattr(service, service_method).assert_not_called()
    service.select_debug_run.assert_not_called()


def _debug_configuration(
    *,
    configuration_id: str = "dbgcfg_" + "a" * 32,
    name: str = "调试 debug-fixture.mjs",
    script_path: str = "debug-fixture.mjs",
    working_directory: str = "",
    launch_profile_name: str | None = "node-default",
) -> NodeDebugConfigurationDTO:
    now = datetime.now(UTC)
    return NodeDebugConfigurationDTO(
        configuration_id=configuration_id,
        name=name,
        script_path=script_path,
        working_directory=working_directory,
        launch_profile_name=launch_profile_name,
        created_at=now,
        updated_at=now,
    )


def _configuration_summary(
    configuration: NodeDebugConfigurationDTO,
) -> NodeDebugConfigurationSummaryDTO:
    return NodeDebugConfigurationSummaryDTO(
        configuration_id=configuration.configuration_id,
        name=configuration.name,
        script_path=configuration.script_path,
        launch_profile_name=configuration.launch_profile_name,
        breakpoint_count=len(configuration.breakpoints),
        revision=configuration.revision,
        updated_at=configuration.updated_at,
    )


def _service_for_launch(
    *,
    service: MagicMock,
    state: NodeDebugStateDTO,
    configurations: list[NodeDebugConfigurationDTO] | None = None,
) -> MagicMock:
    service.get_state = AsyncMock(return_value=state)
    service.list_configurations = MagicMock(
        return_value=list(configurations or []),
    )
    service.start = AsyncMock(return_value=state)
    service.record_tool_action = AsyncMock()
    service.resolve_launch_profile_name = MagicMock(
        side_effect=lambda value: value or "node-default",
    )
    return service


def _debugging_tool_map(service: MagicMock) -> dict[str, object]:
    return {
        tool.name: tool
        for tool in create_debugging_tools(
            session_id="ses_debug_launch",
            node_debug_service=service,
            invocation_context=ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
                session_id="ses_debug_launch", thread_id=_MAIN_THREAD_ID,
            )),
        )
    }


def test_debug_tool_names_and_model_schemas_match_debug_mcp_shape() -> None:
    tools = create_debugging_tools(
        session_id="ses_debug_schema",
        node_debug_service=MagicMock(),
        invocation_context=ToolInvocationContext(),
    )
    by_name = {tool.name: tool for tool in tools}

    assert list(by_name) == [
        "list_debug_configurations",
        "list_debug_runs",
        "select_debug_run",
        "create_debug_configuration",
        "activate_debug_configuration",
        "delete_debug_configuration",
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
    ]
    assert set(by_name["start_debugging"].args) == {
        "fileFullPath",
        "workingDirectory",
        "testName",
        "configurationName",
        "debugConfigurationId",
    }
    assert set(by_name["add_breakpoint"].args) == {
        "fileFullPath",
        "line",
        "condition",
        "hitCondition",
    }
    assert set(by_name["add_logpoint"].args) == {
        "fileFullPath",
        "line",
        "logMessage",
        "condition",
        "hitCondition",
    }
    assert set(by_name["remove_breakpoint"].args) == {
        "fileFullPath",
        "line",
    }
    assert set(by_name["get_variables_values"].args) == {
        "variableNames",
        "scope",
    }
    assert set(by_name["evaluate_expression"].args) == {"expression"}
    hidden_fields = {
        "session_id",
        "job_id",
        "adapter",
        "launch",
        "runtime",
        "program",
        "inspectorPort",
        "debugpyPort",
        "vscodeSessionId",
        "threadId",
        "frameId",
    }
    for tool in tools:
        assert hidden_fields.isdisjoint(tool.args)
    start_schema = by_name["start_debugging"].tool_call_schema.model_json_schema()
    path_description = start_schema["properties"]["fileFullPath"]["description"]
    assert "优先使用工作区相对路径" in path_description
    assert "已有方案时以其保存的入口" in by_name["start_debugging"].description
    assert "不启动程序" in by_name["create_debug_configuration"].description
    assert "失效断点不会阻止继续" in by_name["continue_execution"].description
    assert "重点查看 relocation_status" in by_name["list_breakpoints"].description


@pytest.mark.asyncio
async def test_logpoint_maps_to_non_pausing_breakpoint_definition(
    tmp_path: Path,
    debug_service_factory,
) -> None:
    state = NodeDebugStateDTO(
        session_id="ses_debug_logpoint",
        thread_id=_MAIN_THREAD_ID,
        status="idle",
    )
    service = debug_service_factory(tmp_path)
    service.get_state = AsyncMock(return_value=state)
    service.record_tool_action = AsyncMock()
    service.apply_action = AsyncMock(return_value=state)
    tools = create_debugging_tools(
        session_id="ses_debug_logpoint",
        node_debug_service=service,
        invocation_context=ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
            session_id=state.session_id, thread_id=state.thread_id,
        )),
    )

    result = await next(tool for tool in tools if tool.name == "add_logpoint").ainvoke(
        {
            "fileFullPath": "fixture.mjs",
            "line": 2,
            "logMessage": "value={value}",
            "condition": "value > 0",
            "hitCondition": 3,
        }
    )
    payload = json.loads(result)

    assert payload["ok"] is True
    service.apply_action.assert_awaited_once_with(
        command=NodeDebugSetBreakpointActionRequest(
            session_id="ses_debug_logpoint",
            thread_id=_MAIN_THREAD_ID,
            action="set_breakpoint",
            params=NodeDebugSetBreakpointParams(
                path="fixture.mjs",
                line=2,
                condition="value > 0",
                hit_condition=3,
                log_message="value={value}",
            ),
        ),
        actor="ai",
        tool_name="add_logpoint",
        tool_call_id="direct-backend-test",
    )


@pytest.mark.asyncio
async def test_start_and_final_control_result_include_invalid_breakpoints(
    tmp_path: Path,
    debug_service_factory,
) -> None:
    invalid_breakpoint = NodeDebugBreakpointDTO(
        breakpoint_id="node-bp-invalid",
        path="fixture.mjs",
        line=3,
        original_line=3,
        created_at=datetime.now(UTC),
        relocation_status="pending_update",
        relocation_message="源码已变化，断点未自动重定位",
    )
    started_state = NodeDebugStateDTO(
        session_id="ses_debug_invalid_breakpoint",
        thread_id=_MAIN_THREAD_ID,
        status="paused",
        breakpoints=[invalid_breakpoint],
    )
    finished_state = started_state.model_copy(update={"status": "exited"})
    service = debug_service_factory(tmp_path)
    service.start = AsyncMock(return_value=started_state)
    service.apply_action = AsyncMock(return_value=finished_state)
    service.get_state = AsyncMock(return_value=started_state)
    service.record_tool_action = AsyncMock()
    tools = create_debugging_tools(
        session_id=started_state.session_id,
        node_debug_service=service,
        invocation_context=ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
            session_id=started_state.session_id, thread_id=started_state.thread_id,
        )),
    )
    by_name = {tool.name: tool for tool in tools}

    start_result = json.loads(
        await by_name["start_debugging"].ainvoke(
            {"fileFullPath": "fixture.mjs", "workingDirectory": "."}
        )
    )
    assert start_result["invalid_breakpoints"] == [
        {
            "path": "fixture.mjs",
            "line": 3,
            "column": 1,
            "original_line": 3,
            "relocation_status": "pending_update",
            "relocation_message": "源码已变化，断点未自动重定位",
        }
    ]

    service.get_state = AsyncMock(return_value=finished_state)
    finish_result = json.loads(
        await by_name["continue_execution"].ainvoke({})
    )
    assert len(finish_result["invalid_breakpoints"]) == 1

    query_result = json.loads(
        await by_name["list_breakpoints"].ainvoke({})
    )
    assert "invalid_breakpoints" not in query_result


@pytest.fixture
def paused_debug_state() -> NodeDebugStateDTO:
    return NodeDebugStateDTO(
        session_id="ses_debug_redaction",
        thread_id=_MAIN_THREAD_ID,
        status="paused",
        pid=43210,
        call_stack=[
            NodeDebugStackFrameDTO(
                call_frame_id="frame-1",
                function_name="main",
                url="boxteam://workspace/22222222-2222-4222-8222-222222222222/resources/files/root/fixture.mjs",
                path="fixture.mjs",
                line=3,
                column=1,
                variables=[
                    NodeDebugVariableDTO(name="password", value="hunter2"),
                    NodeDebugVariableDTO(name="tokenCount", value="42"),
                    NodeDebugVariableDTO(
                        name="renamed",
                        value="ghp_1234567890abcdefghijklmnopqrstuv",
                    ),
                ],
            )
        ],
    )


@pytest.mark.asyncio
async def test_model_state_does_not_leak_unrequested_variable_values(
    tmp_path: Path,
    paused_debug_state: NodeDebugStateDTO,
    debug_service_factory,
) -> None:
    service = debug_service_factory(tmp_path)
    service.get_state = AsyncMock(return_value=paused_debug_state.model_copy(update={"status": "exited"}))
    service.get_variables = AsyncMock(
        return_value=(paused_debug_state.call_stack[0].variables, paused_debug_state)
    )
    service.record_tool_action = AsyncMock(return_value=paused_debug_state)
    tools = create_debugging_tools(
        session_id=paused_debug_state.session_id,
        node_debug_service=service,
        invocation_context=ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
            session_id=paused_debug_state.session_id, thread_id=paused_debug_state.thread_id,
        )),
    )

    result = await next(
        tool for tool in tools if tool.name == "list_variable_names"
    ).ainvoke({"scope": "local"})
    payload = json.loads(result)

    assert {item["name"] for item in payload["variables"]} == {
        "password",
        "tokenCount",
        "renamed",
    }
    assert "call_stack" not in payload["state"]
    assert payload["state"]["status"] == "paused"
    service.get_state.assert_not_awaited()
    assert "session_id" not in payload["state"]
    assert "pid" not in payload["state"]
    assert "hunter2" not in result
    assert "ghp_" not in result


@pytest.mark.asyncio
async def test_control_receipt_shows_only_recent_program_output(
    tmp_path: Path, paused_debug_state: NodeDebugStateDTO, debug_service_factory,
) -> None:
    state = paused_debug_state.model_copy(update={
        "output": [
            "Debugger listening on ws://private-inspector",
            *(f"log {number}" for number in range(10)),
            "test stdout " + "z" * 6000,
            "token Bearer abcdef1234567890",
            "Debugger attached.",
        ],
        "args": ["not-for-the-model"],
    })
    service = debug_service_factory(tmp_path)
    service.apply_action = AsyncMock(return_value=state)
    service.get_state = AsyncMock()
    service.record_tool_action = AsyncMock()
    tools = create_debugging_tools(
        session_id=state.session_id, node_debug_service=service,
        invocation_context=ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
            session_id=state.session_id, thread_id=state.thread_id,
        )),
    )
    raw = await next(tool for tool in tools if tool.name == "step_over").ainvoke({})
    payload = json.loads(raw)
    projected = payload["state"]
    assert payload["ok"] is True
    assert projected["output_omitted"] == 4
    assert projected["output"][:6] == [f"log {number}" for number in range(4, 10)]
    assert len(projected["output"][6]) < 600 and projected["output"][6].endswith("…")
    assert projected["output"][7] == f"token {REDACTION_PLACEHOLDER}"
    assert payload["redaction_notice"]
    assert projected["call_stack"][0]["path"] == "fixture.mjs"
    assert {"args", "actions", "configurations", "evaluations"}.isdisjoint(projected)
    assert {"call_frame_id", "variables"}.isdisjoint(projected["call_stack"][0])
    assert "private-inspector" not in raw and "abcdef1234567890" not in raw
    service.get_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_requested_variable_values_are_redacted_before_model_response(
    tmp_path: Path,
    paused_debug_state: NodeDebugStateDTO,
    debug_service_factory,
) -> None:
    service = debug_service_factory(tmp_path)
    service.get_state = AsyncMock()
    service.get_variables = AsyncMock(
        return_value=(paused_debug_state.call_stack[0].variables, paused_debug_state)
    )
    service.record_tool_action = AsyncMock(return_value=paused_debug_state)
    tools = create_debugging_tools(
        session_id=paused_debug_state.session_id,
        node_debug_service=service,
        invocation_context=ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
            session_id=paused_debug_state.session_id, thread_id=paused_debug_state.thread_id,
        )),
    )

    result = await next(
        tool for tool in tools if tool.name == "get_variables_values"
    ).ainvoke(
        {
            "variableNames": ["password", "tokenCount", "renamed"],
            "scope": "local",
        }
    )
    payload = json.loads(result)
    values = {item["name"]: item["value"] for item in payload["variables"]}

    assert values == {
        "password": REDACTION_PLACEHOLDER,
        "tokenCount": "42",
        "renamed": REDACTION_PLACEHOLDER,
    }
    assert payload["redaction_notice"]
    assert all("object_id" not in item for item in payload["variables"])
    assert "hunter2" not in result
    assert "ghp_" not in result
    service.get_state.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, "JavaScript Error: hunter2"])
async def test_evaluate_expression_redacts_sensitive_expression_result(
    tmp_path: Path,
    paused_debug_state: NodeDebugStateDTO,
    debug_service_factory,
    error: str | None,
) -> None:
    evaluated_state = paused_debug_state.model_copy(
        update={
            "last_evaluation": NodeDebugEvaluationDTO(
                expression="process.env.PASSWORD",
                value="hunter2",
                description="hunter2",
                error=error,
                evaluated_at="2026-08-12T00:00:00Z",
            )
        }
    )
    service = debug_service_factory(tmp_path)
    service.apply_action = AsyncMock(return_value=evaluated_state)
    service.get_state = AsyncMock(return_value=evaluated_state)
    service.record_tool_action = AsyncMock(return_value=evaluated_state)
    tools = create_debugging_tools(
        session_id=paused_debug_state.session_id,
        node_debug_service=service,
        invocation_context=ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
            session_id=paused_debug_state.session_id, thread_id=paused_debug_state.thread_id,
        )),
    )

    result = await next(
        tool for tool in tools if tool.name == "evaluate_expression"
    ).ainvoke({"expression": "process.env.PASSWORD"})
    payload = json.loads(result)

    assert payload["ok"] is (error is None)
    if error is None:
        assert payload["state"]["last_evaluation"]["value"] == REDACTION_PLACEHOLDER
        assert payload["state"]["last_evaluation"]["description"] == REDACTION_PLACEHOLDER
    else:
        assert payload["error"]["code"] == "DEBUG_EVALUATION_FAILED"
        assert payload["state"]["last_evaluation"]["error"] == REDACTION_PLACEHOLDER
        assert "value" not in payload["state"]["last_evaluation"]
        assert service.record_tool_action.await_args.kwargs["result"] == "error"
    assert payload["redaction_notice"]
    assert "hunter2" not in result
    service.get_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_evaluation_does_not_echo_an_earlier_result(
    tmp_path: Path, paused_debug_state: NodeDebugStateDTO, debug_service_factory,
) -> None:
    current = paused_debug_state.model_copy(update={
        "status": "running",
        "last_evaluation": NodeDebugEvaluationDTO(
            expression="earlier_expression", value="earlier_result", evaluated_at=datetime.now(UTC),
        ),
    })
    service = debug_service_factory(tmp_path)
    service.apply_action = AsyncMock(side_effect=RuntimeError("只有暂停在源码断点时才能求值"))
    service.get_state = AsyncMock(return_value=current)
    service.record_tool_action = AsyncMock()
    tools = create_debugging_tools(
        session_id=current.session_id, node_debug_service=service,
        invocation_context=ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
            session_id=current.session_id, thread_id=current.thread_id,
        )),
    )
    raw = await next(tool for tool in tools if tool.name == "evaluate_expression").ainvoke({"expression": "n + 1"})
    receipt = json.loads(raw)
    assert receipt["ok"] is False
    assert receipt["error"]["code"] == "DEBUG_CONTEXT_REQUIRED"
    assert receipt["state"]["status"] == "running"
    assert "last_evaluation" not in receipt["state"]
    assert "earlier_result" not in raw


@pytest.mark.asyncio
async def test_tools_resolve_owner_from_trusted_thread_binding(tmp_path: Path, debug_service_factory) -> None:
    state = NodeDebugStateDTO(
        session_id="ses_child_debug",
        thread_id=_MAIN_THREAD_ID,
        status="idle",
    )
    service = debug_service_factory(tmp_path)
    service.get_state = AsyncMock(return_value=state)
    service.record_tool_action = AsyncMock()
    tools = create_debugging_tools(
        session_id="ses_child_debug",
        node_debug_service=service,
        invocation_context=ToolInvocationContext(
            thread_binding=ThreadRuntimeBinding(
                session_id="ses_child_debug",
                thread_id=_MAIN_THREAD_ID,
            )
        ),
    )

    result = json.loads(
        await next(tool for tool in tools if tool.name == "list_breakpoints").ainvoke(
            {}
        )
    )

    assert result["ok"] is True
    service.get_state.assert_awaited_once_with("ses_child_debug", _MAIN_THREAD_ID)
    assert all(
        call_args.kwargs["thread_id"] == _MAIN_THREAD_ID
        for call_args in service.record_tool_action.await_args_list
    )


@pytest.mark.asyncio
async def test_child_binding_passes_precise_session_thread_owner_to_service(
    tmp_path: Path,
    debug_service_factory,
) -> None:
    state = NodeDebugStateDTO(
        session_id="ses_parent_debug",
        thread_id=_CHILD_THREAD_ID,
        status="idle",
    )
    service = debug_service_factory(tmp_path)
    service.get_state = AsyncMock(return_value=state)
    service.record_tool_action = AsyncMock()
    tools = create_debugging_tools(
        session_id="ses_parent_debug",
        node_debug_service=service,
        invocation_context=ToolInvocationContext(
            thread_binding=ThreadRuntimeBinding(
                session_id="ses_parent_debug",
                thread_id=_CHILD_THREAD_ID,
            )
        ),
    )

    await next(tool for tool in tools if tool.name == "list_breakpoints").ainvoke({})

    # 工具层传递受信的精确 child 归属，不再使用 Session ID 别名。
    assert {
        call_args.args for call_args in service.get_state.await_args_list
    } == {("ses_parent_debug", _CHILD_THREAD_ID)}


@pytest.mark.asyncio
async def test_model_state_and_tool_schemas_hide_runtime_identity(
    tmp_path: Path,
    debug_service_factory,
) -> None:
    state = NodeDebugStateDTO(
        session_id="ses_hidden_identity",
        thread_id=_CHILD_THREAD_ID,
        status="idle",
    )
    service = debug_service_factory(tmp_path)
    service.get_state = AsyncMock(return_value=state)
    service.record_tool_action = AsyncMock()
    tools = create_debugging_tools(
        session_id="ses_hidden_identity",
        node_debug_service=service,
        invocation_context=ToolInvocationContext(thread_binding=ThreadRuntimeBinding(
            session_id=state.session_id, thread_id=state.thread_id,
        )),
    )
    by_name = {tool.name: tool for tool in tools}

    result = json.loads(await by_name["list_breakpoints"].ainvoke({}))

    assert "thread_id" not in result["state"]
    assert "session_id" not in result["state"]
    runtime_fields = {
        "session_id",
        "sessionId",
        "thread_id",
        "threadId",
        "port",
        "inspectorPort",
        "debugpyPort",
        "frameId",
        "callFrameId",
        "vscodeSessionId",
        "adapter",
        "runtime",
        "program",
        "launch",
    }
    for tool in tools:
        properties = tool.tool_call_schema.model_json_schema()["properties"]
        assert runtime_fields.isdisjoint(properties), tool.name

    with pytest.raises(ValidationError, match="threadId"):
        await by_name["add_breakpoint"].ainvoke(
            {"fileFullPath": "fixture.mjs", "line": 1, "threadId": "child"}
        )


@pytest.mark.asyncio
async def test_start_debugging_reports_missing_explicit_configuration_first(
    tmp_path: Path,
    debug_service_factory,
) -> None:
    state = NodeDebugStateDTO(
        session_id="ses_debug_launch",
        thread_id=_MAIN_THREAD_ID,
        status="idle",
    )
    service = _service_for_launch(service=debug_service_factory(tmp_path), state=state, configurations=[])
    tools = _debugging_tool_map(service)

    payload = json.loads(
        await tools["start_debugging"].ainvoke(
            {
                "fileFullPath": "debug-fixture.mjs",
                "workingDirectory": ".",
                "debugConfigurationId": _MISSING_CONFIGURATION_ID,
            }
        )
    )

    assert payload["ok"] is False
    assert payload["error"]["code"] == "debug_configuration_not_found"
    assert payload["error"]["configuration_id"] == _MISSING_CONFIGURATION_ID
    assert payload["error"]["available_configuration_ids"] == []
    service.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_debugging_reports_missing_id_before_invalid_paths(
    tmp_path: Path,
    debug_service_factory,
) -> None:
    state = NodeDebugStateDTO(
        session_id="ses_debug_launch",
        thread_id=_MAIN_THREAD_ID,
        status="idle",
    )
    service = _service_for_launch(service=debug_service_factory(tmp_path), state=state, configurations=[])
    tools = _debugging_tool_map(service)

    payload = json.loads(
        await tools["start_debugging"].ainvoke(
            {
                "fileFullPath": "",
                "workingDirectory": "../outside",
                "debugConfigurationId": _MISSING_CONFIGURATION_ID,
            }
        )
    )

    assert payload["ok"] is False
    assert payload["error"]["code"] == "debug_configuration_not_found"
    assert payload["error"]["configuration_id"] == _MISSING_CONFIGURATION_ID
    service.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_debugging_rejects_launch_parameter_conflict_with_fields(
    tmp_path: Path,
    debug_service_factory,
) -> None:
    configuration = _debug_configuration(
        script_path="debug-entry.mjs",
        working_directory="src",
        launch_profile_name="node-test",
    )
    state = NodeDebugStateDTO(
        session_id="ses_debug_launch",
        thread_id=_MAIN_THREAD_ID,
        status="idle",
        active_configuration_id=configuration.configuration_id,
        active_configuration_name=configuration.name,
        configurations=[_configuration_summary(configuration)],
    )
    service = _service_for_launch(service=debug_service_factory(tmp_path), state=state, configurations=[configuration])
    tools = _debugging_tool_map(service)

    payload = json.loads(
        await tools["start_debugging"].ainvoke(
            {
                "fileFullPath": "other.mjs",
                "workingDirectory": ".",
                "configurationName": "node-default",
            }
        )
    )

    assert payload["ok"] is False
    assert payload["error"]["code"] == "debug_launch_parameter_conflict"
    assert payload["error"]["fields"] == [
        "configurationName",
        "fileFullPath",
        "workingDirectory",
    ]
    assert payload["error"]["conflicts"]["fileFullPath"] == {
        "provided": "other.mjs",
        "expected": "debug-entry.mjs",
    }
    assert payload["error"]["conflicts"]["workingDirectory"] == {
        "provided": "",
        "expected": "src",
    }
    assert payload["error"]["conflicts"]["configurationName"] == {
        "provided": "node-default",
        "expected": "node-test",
    }
    service.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_debugging_accepts_normalized_paths_matching_active_configuration(
    tmp_path: Path,
    debug_service_factory,
) -> None:
    configuration = _debug_configuration()
    state = NodeDebugStateDTO(
        session_id="ses_debug_launch",
        thread_id=_MAIN_THREAD_ID,
        status="idle",
        active_configuration_id=configuration.configuration_id,
        configurations=[_configuration_summary(configuration)],
    )
    service = _service_for_launch(service=debug_service_factory(tmp_path), state=state, configurations=[configuration])
    tools = _debugging_tool_map(service)

    payload = json.loads(
        await tools["start_debugging"].ainvoke(
            {
                # 工作区内绝对路径与 `.` 必须与方案保存的相对形式归一相等。
                "fileFullPath": str(tmp_path / "debug-fixture.mjs"),
                "workingDirectory": str(tmp_path),
                "configurationName": "node-default",
            }
        )
    )

    assert payload["ok"] is True, payload
    service.start.assert_awaited_once()
    start_kwargs = service.start.await_args.kwargs
    assert start_kwargs["session_id"] == "ses_debug_launch"
    assert start_kwargs["thread_id"] == _MAIN_THREAD_ID
    assert start_kwargs["configuration_id"] == configuration.configuration_id
    assert start_kwargs["path"] == "debug-fixture.mjs"
    assert start_kwargs["working_directory"] == ""


@pytest.mark.asyncio
async def test_start_debugging_prefers_explicit_id_then_active_configuration(
    tmp_path: Path,
    debug_service_factory,
) -> None:
    active = _debug_configuration(
        configuration_id="dbgcfg_" + "a" * 32,
        name="活动方案",
    )
    explicit = _debug_configuration(
        configuration_id="dbgcfg_" + "c" * 32,
        name="显式方案",
    )
    state = NodeDebugStateDTO(
        session_id="ses_debug_launch",
        thread_id=_MAIN_THREAD_ID,
        status="idle",
        active_configuration_id=active.configuration_id,
        configurations=[
            _configuration_summary(active),
            _configuration_summary(explicit),
        ],
    )
    service = _service_for_launch(service=debug_service_factory(tmp_path), state=state, configurations=[active, explicit])
    tools = _debugging_tool_map(service)

    explicit_payload = json.loads(
        await tools["start_debugging"].ainvoke(
            {
                "fileFullPath": "debug-fixture.mjs",
                "workingDirectory": ".",
                "debugConfigurationId": explicit.configuration_id,
            }
        )
    )
    assert explicit_payload["ok"] is True, explicit_payload
    assert (
        service.start.await_args.kwargs["configuration_id"]
        == explicit.configuration_id
    )

    service.start.reset_mock()
    active_payload = json.loads(
        await tools["start_debugging"].ainvoke(
            {"fileFullPath": "debug-fixture.mjs", "workingDirectory": "."}
        )
    )
    assert active_payload["ok"] is True, active_payload
    assert service.start.await_args.kwargs["configuration_id"] == active.configuration_id


@pytest.mark.asyncio
async def test_start_debugging_without_configuration_uses_safe_creation_path(
    tmp_path: Path,
    debug_service_factory,
) -> None:
    state = NodeDebugStateDTO(
        session_id="ses_debug_launch",
        thread_id=_MAIN_THREAD_ID,
        status="idle",
    )
    service = _service_for_launch(service=debug_service_factory(tmp_path), state=state, configurations=[])
    tools = _debugging_tool_map(service)

    payload = json.loads(
        await tools["start_debugging"].ainvoke(
            {"fileFullPath": "debug-fixture.mjs", "workingDirectory": "."}
        )
    )

    assert payload["ok"] is True, payload
    start_kwargs = service.start.await_args.kwargs
    assert start_kwargs["configuration_id"] is None
    assert start_kwargs["thread_id"] == _MAIN_THREAD_ID
    assert start_kwargs["path"] == "debug-fixture.mjs"
    assert start_kwargs["working_directory"] == ""
