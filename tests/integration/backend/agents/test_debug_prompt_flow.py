from __future__ import annotations

import asyncio
import json
import socket
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import psutil
import pytest

from app.agents.tool_identity import EXTENSION_TOOL_INVOKER_NAME
from app.core.path_utils import get_session_path_resolver
from app.core.workspace_identity import read_workspace_id
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.schemas.internal_v2.node_debug import (
    NodeDebugSessionManifestDTO,
)
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import (
    read_llm_request_logs,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.developer_tools import enable_developer_tools_plugins
from tests.support.mcp.approvals import (
    read_approvals as read_approvals,  # noqa: PLC0414 - pytest fixture
)
from tests.support.messages import last_assistant_message
from tests.support.model_stream.developer_tools import (
    ScriptedGatewayState,
    ScriptedModelState,
    _json_array,
    _json_object,
    _plan_debug_calls,
    _session_main_thread_id,
    _string_array,
    _write_debug_fixture,
)
from tests.support.model_stream.developer_tools import (
    scripted_client as scripted_client,  # noqa: PLC0414 - pytest fixture
)
from tests.support.model_stream.developer_tools import (
    scripted_debug_backend_port as scripted_debug_backend_port,  # noqa: PLC0414 - pytest fixture
)
from tests.support.model_stream.developer_tools import (
    scripted_debug_gateway_port as scripted_debug_gateway_port,  # noqa: PLC0414 - pytest fixture
)
from tests.support.model_stream.developer_tools import (
    scripted_gateway_process as scripted_gateway_process,  # noqa: PLC0414 - pytest fixture
)
from tests.support.model_stream.developer_tools import (
    scripted_model_info as scripted_model_info,  # noqa: PLC0414 - pytest fixture
)
from tests.support.model_stream.developer_tools import (
    scripted_model_replay as scripted_model_replay,  # noqa: PLC0414 - pytest fixture
)
from tests.support.trace import get_trace_payload
from tests.support.workspaces import install_test_workspace_config

pytestmark = pytest.mark.parametrize(
    "scripted_gateway_process", [["evaluate_expression"]], indirect=True, scope="module", ids=["confirm-eval"],
)


async def _wait_for_debug_status(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    thread_id: str,
    expected: str,
) -> dict[str, object]:
    async with asyncio.timeout(10):
        while True:
            response = await client.get(
                "/api/v1/debug/node",
                params={"session_id": session_id, "thread_id": thread_id},
            )
            assert response.status_code == 200, response.text
            state = response.json()["data"]
            if state["status"] == expected:
                return state
            assert state["status"] not in {"failed", "reconcile_required"}, state
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_corrupt_debug_storage_http_errors_keep_owner_without_native_location(
    scripted_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
) -> None:
    """冷入口实际读取损坏原件，错误回执不能复制底层位置或原始输入。"""
    workspace_root = Path(integration_workspace_root_path)
    resolver = get_session_path_resolver(
        workspace_root / ".bkyd/sessions", workspace_id=read_workspace_id(workspace_root),
    )
    store = NodeDebugSessionStore(resolver)
    for corruption in ("json", "owner"):
        artifact = "manifest"
        created = await scripted_client.post("/api/v1/sessions", json={"title": "损坏调试数据诊断"})
        assert created.status_code == 200, created.text
        session_id = created.json()["data"]["session_id"]
        thread_id = await _session_main_thread_id(scripted_client, session_id)
        now = datetime.now(UTC)
        store.write_manifest(NodeDebugSessionManifestDTO(
            session_id=session_id, thread_id=thread_id, updated_at=now,
        ))
        directory = resolver.resolve_thread_node(session_id, thread_id) / "debug/node"
        path = directory / "manifest.json"
        original = path.read_bytes()
        payload = json.loads(original)
        private_input = str(directory / "private-input")
        payload["session_id"] = private_input
        corrupted = b"{" if corruption == "json" else json.dumps(payload).encode()
        path.write_bytes(corrupted)
        request_id = f"debug-storage-{artifact}-{corruption}"
        endpoint = "/api/v1/debug/node"
        response = await scripted_client.get(
            endpoint, params={"session_id": session_id, "thread_id": thread_id},
            headers={"X-Request-ID": request_id},
        )
        assert response.status_code == 500, response.text
        body = response.json()
        assert response.headers["X-Request-ID"] == body["request_id"] == request_id
        assert session_id in response.text and thread_id in response.text
        assert str(workspace_root) not in response.text
        assert private_input not in response.text
        assert path.read_bytes() == corrupted
        # 显式修复原件后沿同一真实入口重试，不能缓存失败或伪造空配置。
        path.write_bytes(original)
        repaired = await scripted_client.get(
            endpoint, params={"session_id": session_id, "thread_id": thread_id},
        )
        assert repaired.status_code == 200, repaired.text
        assert repaired.json()["data"]["thread_id"] == thread_id


@pytest.mark.asyncio
async def test_save_backyard_debug_configuration_without_starting(
    scripted_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    scripted_model_replay: ScriptedModelState,
) -> None:
    workspace_root = Path(integration_workspace_root_path)
    entry = workspace_root / "save-config-only.mjs"
    entry.write_text("console.log('not run by the save-only test');\n", encoding="utf-8")
    state = scripted_model_replay
    state.fixture_path = entry.name
    state.working_directory = "."
    created = await scripted_client.post("/api/v1/sessions", json={"title": "只保存调试配置"})
    assert created.status_code == 200, created.text
    session_id = created.json()["data"]["session_id"]
    thread_id = await _session_main_thread_id(scripted_client, session_id)
    _plan_debug_calls(state, session_id, thread_id, save_only=True)
    state.control.release(state.call_ids[1], "model.response_ready")
    submitted = await scripted_client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": f"给 {entry.name} 保存一个 Backyard 调试配置，不要运行。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }),
    )
    assert submitted.status_code == 200, submitted.text
    job = await wait_for_job_done(scripted_client, submitted.json()["data"]["job_id"], max_attempts=120)
    assert job["status"] in {"completed", "succeeded"}, job
    skill_source, = [
        source for message in state.requests[1]["messages"]
        if isinstance(content := message.get("content"), str) and content.startswith("<context_sources ")
        for source in parse_source_blocks(content)
        if source.source_kind == "skill" and source.name == "debugging"
    ]
    skill_message = skill_source.body
    assert isinstance(skill_message, str)
    assert "保存工作区调试配置" in skill_message
    assert '"tool_name":"create_debug_configuration"' in skill_message
    assert "`search_tools(" in skill_message and "`input_schema`" in skill_message
    assert '"arguments_schema"' not in skill_message
    assert ".bkyd" not in skill_message

    traces = await scripted_client.get(f"/api/v1/sessions/{session_id}/traces")
    assert traces.status_code == 200, traces.text
    calls = [get_trace_payload(trace) for trace in traces.json()["data"]["items"] if trace["type"] == "tool_call_end"]
    assert [call.get("tool_name") for call in calls] == [
        "skill_load", "list_debug_configurations", "create_debug_configuration",
    ]
    receipt = json.loads(str(calls[-1]["result"]))["result"]
    assert receipt["ok"] is True and receipt["scope"] == "workspace"
    configs = await scripted_client.get("/api/v1/debug/node/workspace/configurations", params={"query": entry.name})
    assert configs.status_code == 200, configs.text
    assert [item["configuration_id"] for item in configs.json()["data"]] == [receipt["created_configuration"]["configuration_id"]]
    debug_state = await _wait_for_debug_status(
        scripted_client, session_id=session_id, thread_id=thread_id, expected="idle",
    )
    assert debug_state["thread_id"] == thread_id
    assert debug_state["script_path"] is None
    assert debug_state["run_id"] is None and debug_state["pid"] is None
    assert debug_state["breakpoints"] == []
    assert not (workspace_root / ".vscode" / "launch.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("python", [False, True], ids=["javascript", "python"])
async def test_prompt_drives_agent_debug_tools_through_real_backend(
    scripted_client: httpx.AsyncClient,
    python: bool,
    read_approvals,
    integration_workspace_root_path: str,
    scripted_model_replay: ScriptedModelState,
) -> None:
    state = scripted_model_replay
    entry = "debug_prompt_fixture.py" if python else "debug-prompt-fixture.mjs"
    profile = "python-capability-entry" if python else "capability-entry"
    expression = "state.increment()" if python else "state.counter += 1"
    workspace_root = Path(integration_workspace_root_path).resolve()
    file_paths = WorkspaceFilePaths(
        workspace=workspace_root, workspace_id=read_workspace_id(workspace_root), bindings=None,
    )
    assert not (workspace_root / entry).exists()
    capabilities_response = await scripted_client.get("/api/v1/debug/node/capabilities")
    assert capabilities_response.status_code == 200, capabilities_response.text
    capabilities = capabilities_response.json()
    assert capabilities["request_id"] == capabilities_response.headers["X-Request-ID"]
    assert str(workspace_root) not in capabilities_response.text
    launch_profile = next(p for p in capabilities["data"]["launch_profiles"]
                          if p["name"] == profile)
    assert launch_profile["program"] == file_paths.resolve(entry)[1]
    assert launch_profile["working_directory"] == file_paths.workspace_uri
    fixture_path, worker_path = _write_debug_fixture(workspace_root, python=python)
    state.fixture_path = fixture_path.relative_to(workspace_root).as_posix()
    state.worker_path = worker_path.relative_to(workspace_root).as_posix()
    state.working_directory = "."

    skill_path = Path.cwd() / "plugins" / "developer-tools" / "skills" / "debugging" / "SKILL.md"
    assert skill_path.is_file()
    skill_text = skill_path.read_text(encoding="utf-8")
    assert "start_debugging" in skill_text
    assert "先看状态再行动" in skill_text
    assert "invalid_breakpoints" in skill_text
    assert "不需要先交接控制权" in skill_text
    assert ".bkyd" not in skill_text

    create_response = await scripted_client.post(
        "/api/v1/sessions",
        json={"title": "Debug prompt E2E"},
    )
    assert create_response.status_code == 200, create_response.text
    session_id = create_response.json()["data"]["session_id"]
    main_thread_id = await _session_main_thread_id(scripted_client, session_id)

    prompt = (
        f"请调试入口文件 {state.fixture_path} 及其依赖文件 {state.worker_path}，工作目录是 .。"
        "先使用 skill_load(name=debugging) 加载 debugging Skill 和可用调试方案；"
        "普通读取不能代替 Skill 激活；如果没有匹配的具名方案就自己创建。"
        "在入口累加和相关模块累加处设置断点并启动。每次真实停住后，先说明当前代码作用，"
        "再通过调试表达式把当前帧里的 state.counter 加一，然后继续到下一个断点，"
        "最后重新读取状态确认程序正常结束。不要修改源码来伪造计数变化。"
    )
    _plan_debug_calls(state, session_id, main_thread_id)
    message_response = await scripted_client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": prompt},
            "run": {
                "mode": "single_agent", "agent_id": "default",
                "max_steps": 20,
            },
        }),
    )
    assert message_response.status_code == 200, message_response.text
    job_id = message_response.json()["data"]["job_id"]
    try:
        await asyncio.to_thread(state.control.acknowledged, state.call_ids[1], "model.response_ready")
        skill_request = json.loads((state.artifacts / f"{state.call_ids[1]}.json").read_text())["request"]
        skill_content = json.dumps(skill_request, ensure_ascii=False)
        assert "# 源码调试工具" in skill_content
        assert "invoke_extension_tool" in skill_content
        assert "只保存配置的调用示例" in skill_content
        assert "保存工作区调试配置" in skill_content
        assert "不以 `.vscode/launch.json` 代替" in skill_content
        # Agent 暂停由原推进门管理，查看停止快照也不能启动源码调试。
        owner = {"session_id": session_id, "thread_id": main_thread_id}
        control = "/api/v1/jobs/control"
        pausing = await scripted_client.post(control, params=owner, json={
            "action": "pause", "operation_id": uuid4().hex,
        })
        assert pausing.status_code == 200, pausing.text
        snapshot = (await scripted_client.get(control, params=owner)).raise_for_status().json()["data"]
        assert snapshot["advancement_paused"] and snapshot["job_id"] == job_id
        idle = await _wait_for_debug_status(scripted_client, **owner, expected="idle")
        assert idle["run_id"] is None and idle["pid"] is None
        resumed = await scripted_client.post(control, params=owner, json={
            "action": "resume", "expected_execution_id": snapshot["execution_id"], "expected_pause_id": snapshot["pause_id"],
        })
        assert not resumed.raise_for_status().json()["data"]["advancement_paused"]
    finally:
        state.control.release(state.call_ids[1], "model.response_ready")
    checkpoints = set()
    for index in range(2):
        approval, = await read_approvals(scripted_client, job_id)
        action, = approval["actions"]
        assert action["args"]["expression"] == expression
        assert approval["checkpoint_id"] not in checkpoints
        checkpoints.add(approval["checkpoint_id"])
        paused = await _wait_for_debug_status(
            scripted_client, session_id=session_id, thread_id=main_thread_id, expected="paused",
        )
        assert len(_json_array(paused["evaluations"])) == index
        approved = await scripted_client.post(f"/api/v1/jobs/{job_id}/approvals", json={
            "command_id": f"debug-eval-{index}", "checkpoint_id": approval["checkpoint_id"],
            "responses": [{"approval_id": approval["approval_id"], "decisions": [
                {"tool_call_id": action["tool_call_id"], "type": "approve"},
            ]}],
        })
        assert approved.status_code == 200, approved.text
    job = await wait_for_job_done(scripted_client, job_id, max_attempts=120)
    assert job["status"] in {"completed", "succeeded"}

    messages_response = await scripted_client.get(
        f"/api/v1/sessions/{session_id}/messages"
    )
    assert messages_response.status_code == 200, messages_response.text
    message_items = messages_response.json()["data"]["items"]
    assert "DEBUG_PROMPT_FLOW_OK" in last_assistant_message(message_items)

    traces_response = await scripted_client.get(
        f"/api/v1/sessions/{session_id}/traces"
    )
    assert traces_response.status_code == 200, traces_response.text
    traces = traces_response.json()["data"]["items"]
    rendered_traces = json.dumps(traces, ensure_ascii=False)
    assert "入口断点停在 state.counter += 2 之前" in rendered_traces
    assert "worker 断点停在 state.counter += 10 之前" in rendered_traces
    tool_names = [
        str(get_trace_payload(trace).get("tool_name"))
        for trace in traces
        if trace.get("type") == "tool_call_start"
    ]
    expected_order = [
        "skill_load",
        "list_debug_configurations",
        "list_breakpoints",
        "create_debug_configuration",
        "start_debugging",
        "evaluate_expression",
        "continue_execution",
        "evaluate_expression",
        "continue_execution",
        "list_breakpoints",
    ]
    assert tool_names == expected_order
    debug_tool_names = {
        "list_debug_configurations",
        "list_breakpoints",
        "create_debug_configuration",
        "start_debugging",
        "evaluate_expression",
        "continue_execution",
    }
    debug_start_traces = [
        trace
        for trace in traces
        if trace.get("type") == "tool_call_start"
        and get_trace_payload(trace).get("tool_name") in debug_tool_names
    ]
    assert debug_start_traces
    assert all(
        get_trace_payload(trace).get("invocation_tool_name")
        == EXTENSION_TOOL_INVOKER_NAME
        for trace in debug_start_traces
    )
    assert "read_file" not in tool_names
    assert "invoke_custom_tool" not in json.dumps(traces, ensure_ascii=False)

    skill_load_starts = [
        trace
        for trace in traces
        if trace.get("type") == "tool_call_start"
        and get_trace_payload(trace).get("tool_name") == "skill_load"
    ]
    assert len(skill_load_starts) == 1
    skill_load_args = get_trace_payload(skill_load_starts[0]).get("args")
    assert isinstance(skill_load_args, dict)
    assert skill_load_args.get("name") == "debugging"
    # mode 是可选参数；未传入时由 SkillLoadInput 的默认值生效。
    assert skill_load_args.get("mode", "snapshot") == "snapshot"
    skill_load_ends = [
        trace
        for trace in traces
        if trace.get("type") == "tool_call_end"
        and get_trace_payload(trace).get("tool_name") == "skill_load"
    ]
    assert len(skill_load_ends) == 1
    skill_load_result = get_trace_payload(skill_load_ends[0])
    assert skill_load_result.get("status") == "success"
    skill_load_receipt = json.loads(str(skill_load_result.get("result")))
    assert skill_load_receipt["mode"] == "snapshot"
    assert skill_load_receipt["name"] == "debugging"
    assert skill_load_receipt["queued"] is True
    assert skill_load_receipt["tracked"] is False
    assert skill_load_receipt["revision"]

    debug_end_traces = [
        trace
        for trace in traces
        if trace.get("type") == "tool_call_end"
        and get_trace_payload(trace).get("tool_name") in debug_tool_names
    ]
    assert debug_end_traces
    end_payloads_by_name = {
        name: [get_trace_payload(trace) for trace in debug_end_traces
               if get_trace_payload(trace).get("tool_name") == name]
        for name in debug_tool_names
    }
    assert all(end_payloads_by_name.values()), end_payloads_by_name
    assert all(
        payload.get("status") == "success"
        for payloads in end_payloads_by_name.values()
        for payload in payloads
    ), end_payloads_by_name
    decoded_results = {
        name: json.loads(str(payloads[-1]["result"]))["result"]
        for name, payloads in end_payloads_by_name.items()
    }
    assert all(isinstance(result, dict) and result.get("ok") is True
               for result in decoded_results.values()), decoded_results
    for name, result in decoded_results.items():
        serialized = json.dumps(result, ensure_ascii=False)
        for private_field in (
            "inspector_url", "inspector_id", "call_frame_id", "object_id",
            '"pid"', '"session_id"', '"tool_call_id"',
        ):
            assert private_field not in serialized, (name, private_field)
    start_state = decoded_results["start_debugging"]["state"]
    created = decoded_results["create_debug_configuration"]["created_configuration"]
    assert decoded_results["create_debug_configuration"]["scope"] == "workspace"
    assert created["name"] == ("Python 计数流程调试" if python else "计数流程调试")
    assert start_state["scope"] == "thread"
    assert not (workspace_root / ".vscode" / "launch.json").exists()
    assert start_state["status"] == "paused", start_state
    assert start_state["call_stack"], start_state
    evaluation_state = decoded_results["evaluate_expression"]["state"]
    assert evaluation_state["status"] == "paused", evaluation_state
    assert evaluation_state["last_evaluation"]["expression"] == expression
    assert evaluation_state["last_evaluation"]["value"] == "5"
    successful_results = [
        str(get_trace_payload(trace)["result"])
        for trace in debug_end_traces
        if get_trace_payload(trace).get("status") != "error"
    ]
    assert successful_results
    assert any(
        '"status":"paused"' in result
        for result in successful_results
    )
    for result in successful_results:
        assert "file://" not in result
        assert str(workspace_root) not in result
    assert any(file_paths.reference(fixture_path) in result for result in successful_results)
    assert any(file_paths.reference(worker_path) in result for result in successful_results)

    debug_state = await _wait_for_debug_status(
        scripted_client, session_id=session_id, thread_id=main_thread_id, expected="exited",
    )
    assert debug_state["thread_id"] == main_thread_id
    evaluations = [_json_object(item) for item in _json_array(debug_state["evaluations"])]
    last_stopped_frame = _json_object(debug_state["last_stopped_frame"])
    assert [item["value"] for item in evaluations] == ["2", "5"]
    assert last_stopped_frame["path"] == worker_path.name
    assert last_stopped_frame["url"] == file_paths.reference(worker_path)
    assert last_stopped_frame["line"] == 2
    assert any('{"result":15}' in line for line in _string_array(debug_state["output"]))

    model_requests = state.requests
    assert len(model_requests) >= len(expected_order) + 1
    first_request_text = json.dumps(model_requests[0], ensure_ascii=False)
    assert prompt in first_request_text
    assert "debugging" in first_request_text
    first_tools = model_requests[0].get("tools")
    assert isinstance(first_tools, list)
    model_tool_names = {
        tool["function"]["name"]
        for tool in first_tools
        if isinstance(tool, dict)
        and isinstance(tool.get("function"), dict)
        and isinstance(tool["function"].get("name"), str)
    }
    assert "invoke_extension_tool" in model_tool_names
    assert {"glob", "read_file"} <= model_tool_names
    assert not debug_tool_names & model_tool_names
    request_history = json.dumps(model_requests, ensure_ascii=False)
    assert "入口断点停在 state.counter += 2 之前" in request_history
    assert "worker 断点停在 state.counter += 10 之前" in request_history

    logs = await read_llm_request_logs(scripted_client, session_id)
    assert logs
    logged_requests = [log["request"] for log in logs]
    assert {request["model_name"] for request in logged_requests} == {"debug-e2e-model"}
    exposed_tool_names = [
        {tool.get("name", tool.get("function", {}).get("name"))
         for tool in request["tools"]}
        for request in logged_requests
    ]
    assert any(EXTENSION_TOOL_INVOKER_NAME in names for names in exposed_tool_names)
    assert all(not debug_tool_names & names for names in exposed_tool_names), exposed_tool_names

    human_start = await scripted_client.post(
        "/api/v1/debug/node/start",
        json={
            "session_id": session_id,
            "thread_id": main_thread_id,
            **({"launch_profile_name": profile} if python else {"path": launch_profile["program"]}),
            "working_directory": launch_profile["working_directory"],
            "breakpoints": [{"path": fixture_path.name, "line": 3}, {"path": worker_path.name, "line": 2}],
        },
    )
    assert human_start.status_code == 200, human_start.text
    human_state = _json_object(human_start.json()["data"])
    assert human_state["status"] == "paused"
    call_stack = [_json_object(item) for item in _json_array(human_state["call_stack"])]
    assert call_stack[0]["path"] == fixture_path.name
    assert call_stack[0]["url"] == file_paths.reference(fixture_path)
    assert call_stack[0]["line"] == 3

    for index, (expected_path, expected_line) in enumerate((
        (fixture_path.name, 3),
        (worker_path.name, 2),
    )):
        call_stack = [_json_object(item) for item in _json_array(human_state["call_stack"])]
        assert call_stack[0]["path"] == expected_path
        assert call_stack[0]["line"] == expected_line
        evaluation_response = await scripted_client.post(
            "/api/v1/debug/node/action",
            json={
                "session_id": session_id,
                "thread_id": main_thread_id,
                "action": "evaluate",
                "params": {"expression": expression},
            },
        )
        assert evaluation_response.status_code == 200, evaluation_response.text
        human_state = _json_object(evaluation_response.json()["data"])
        continue_response = await scripted_client.post(
            "/api/v1/debug/node/action",
            json={
                "session_id": session_id,
                "thread_id": main_thread_id,
                "action": "continue",
                "params": {},
            },
        )
        assert continue_response.status_code == 200, continue_response.text
        human_state = await _wait_for_debug_status(
            scripted_client,
            session_id=session_id,
            thread_id=main_thread_id,
            expected="paused" if index == 0 else "exited",
        )

    evaluations = [_json_object(item) for item in _json_array(human_state["evaluations"])]
    last_stopped_frame = _json_object(human_state["last_stopped_frame"])
    assert [item["value"] for item in evaluations] == ["2", "5"]
    assert last_stopped_frame["path"] == worker_path.name
    output = _string_array(human_state["output"])
    assert any('{"result":15}' in line for line in output)
    actions = [_json_object(item) for item in _json_array(human_state["actions"])]
    human_debug_actions = [
        action
        for action in actions
        if action["action"] in {"start", "evaluate", "continue"}
        and action["actor"] == "human"
    ]
    assert [action["action"] for action in human_debug_actions[-5:]] == [
        "start",
        "evaluate",
        "continue",
        "evaluate",
        "continue",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("python", [False, True], ids=["javascript", "python"])
async def test_debug_run_recovers_after_backend_process_crash_without_relaunch(
    python: bool,
    scripted_client: httpx.AsyncClient,
    scripted_gateway_process: ScriptedGatewayState,
    integration_workspace_root_path: str,
) -> None:
    workspace_root = Path(integration_workspace_root_path).resolve()
    script_path = workspace_root / ("debug_backend_recovery.py" if python else "debug-backend-recovery.mjs")
    source = (
        "state = 41\nstate += 1\nprint(state)\n" if python else
        "const state = { value: 41 };\nstate.value += 1;\nsetInterval(() => {}, 1000);\n"
    )
    script_path.write_text(source, encoding="utf-8")
    created = await scripted_client.post("/api/v1/sessions", json={"title": "Debug Backend 崩溃恢复"})
    assert created.status_code == 200, created.text
    session_id = created.json()["data"]["session_id"]
    thread_id = await _session_main_thread_id(scripted_client, session_id)
    owner = {"session_id": session_id, "thread_id": thread_id}
    started = await scripted_client.post("/api/v1/debug/node/start", json={
        **owner, "path": script_path.name,
        "breakpoints": [{"path": script_path.name, "line": 2}],
    })
    assert started.status_code == 200, started.text
    original = started.json()["data"]
    assert original["status"] == "paused", original
    assert original["call_stack"][0]["line"] == 2
    target_pid = original["pid"]
    run_id = original["run_id"]
    binding = original["debugger_binding"]
    assert isinstance(target_pid, int) and isinstance(run_id, str) and isinstance(binding, dict)

    health = await scripted_client.get("/api/v1/health")
    assert health.status_code == 200, health.text
    backend_pid = health.json()["process_id"]
    backend_process = psutil.Process(backend_pid)
    backend_started = backend_process.create_time()
    assert backend_started > 0
    backend_process.kill()
    gone, alive = await asyncio.to_thread(psutil.wait_procs, [backend_process], timeout=10)
    assert all(item.pid == backend_pid for item in gone)
    assert all(item.status() == psutil.STATUS_ZOMBIE for item in alive), [
        (item.pid, item.status()) for item in alive
    ]

    recovered_runtime = await scripted_client.post(
        f"/api/gateway/workspaces/{scripted_gateway_process.workspace_id}/runtime/start",
    )
    assert recovered_runtime.status_code == 200, recovered_runtime.text
    restarted_health = await scripted_client.get("/api/v1/health")
    assert restarted_health.status_code == 200, restarted_health.text
    assert restarted_health.json()["process_id"] != backend_pid
    assert psutil.Process(restarted_health.json()["process_id"]).create_time() != backend_started

    recovered = await _wait_for_debug_status(
        scripted_client, session_id=session_id, thread_id=thread_id, expected="paused",
    )
    frames = cast(list[dict[str, object]], recovered["call_stack"])
    variables = cast(list[dict[str, object]], frames[0]["variables"])
    async with asyncio.timeout(10):
        while not any(item["name"] == "state" for item in variables):
            response = await scripted_client.get("/api/v1/debug/node", params=owner)
            assert response.status_code == 200, response.text
            recovered = _json_object(response.json()["data"])
            assert recovered["status"] == "paused", recovered
            frames = cast(list[dict[str, object]], recovered["call_stack"])
            variables = cast(list[dict[str, object]], frames[0]["variables"])
            await asyncio.sleep(0.05)
    assert recovered["run_id"] == run_id
    assert recovered["pid"] == target_pid
    assert recovered["debugger_binding"] == binding
    assert frames[0]["line"] == 2
    assert recovered["evaluations"] == []

    evaluated = await scripted_client.post("/api/v1/debug/node/action", json={
        **owner,
        "action": "evaluate",
        "params": {"expression": "state + 1" if python else "state.value += 1"},
    })
    assert evaluated.status_code == 200, evaluated.text
    evaluation_state = evaluated.json()["data"]
    assert evaluation_state["run_id"] == run_id
    assert len(evaluation_state["evaluations"]) == 1
    assert evaluation_state["evaluations"][0]["value"] == "42"

    stopped = await scripted_client.post("/api/v1/debug/node/action", json={**owner, "action": "stop"})
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["data"]["status"] == "exited"
    assert not psutil.pid_exists(target_pid)


@pytest.mark.asyncio
async def test_python_workspace_close_stops_only_its_own_debug_tree(
    request: pytest.FixtureRequest,
    scripted_client: httpx.AsyncClient,
    scripted_gateway_process: ScriptedGatewayState,
    integration_workspace_root_path: str,
    prepared_developer_tools_package: Path,
    integration_workspace_config_path: str,
) -> None:
    context = TestRunContext.from_test_file(request.node.path)
    sibling = context.runtime_root_for_node(request.node.nodeid) / "sibling"
    sibling.mkdir(parents=True)
    config_path = install_test_workspace_config(
        workspace_root=sibling, config_path=Path(integration_workspace_config_path),
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    config = json.loads(config_path.read_text(encoding="utf-8"))
    workspace = config["settings"]["workspace"]
    workspace.pop("plugins", None)
    workspace["runtime"].pop("debug", None)
    config_path.write_text(json.dumps(config), encoding="utf-8")
    registered = await scripted_client.post("/api/gateway/managed-workspaces", json={
        "root_path": str(sibling), "name": "Python sibling", "create_directory": False,
    })
    assert registered.status_code == 200, registered.text
    workspace_id = next(item["workspace_id"] for item in registered.json()["data"]["items"]
                        if item["name"] == "Python sibling")
    await enable_developer_tools_plugins(
        scripted_client, gateway_id=scripted_gateway_process.gateway_id, workspace_id=workspace_id,
        package_version=prepared_developer_tools_package.name, plugin_ids=("debugging",),
    )

    async def launch(client: httpx.AsyncClient, root: Path, initial: int):
        script = root / "same_entry.py"
        script.write_text(
            f"import socket\nlistener = socket.socket()\nlistener.bind(('127.0.0.1', 0))\n"
            f"listener.listen()\nvalue = {initial}\nprint(value)\n", encoding="utf-8",
        )
        created = await client.post("/api/v1/sessions", json={"title": "Python 隔离调试"})
        session = created.raise_for_status().json()["data"]["session_id"]
        owner = {"session_id": session, "thread_id": await _session_main_thread_id(client, session)}
        started = await client.post("/api/v1/debug/node/start", json={
            **owner, "path": script.name, "breakpoints": [{"path": script.name, "line": 6}],
        })
        assert started.status_code == 200, started.text
        state = started.json()["data"]
        assert state["status"] == "paused", state
        return owner, state

    async with httpx.AsyncClient(
        base_url=scripted_client.base_url, headers=scripted_client.headers, timeout=60,
    ) as other:
        other.headers["X-Backyard-Workspace-Id"] = workspace_id
        (owner, primary), (_, secondary) = await asyncio.gather(
            launch(scripted_client, Path(integration_workspace_root_path), 42), launch(other, sibling, 11),
        )
        assert primary["run_id"] != secondary["run_id"]
        adapter = psutil.Process(secondary["pid"])
        tree = [adapter, *adapter.children(recursive=True)]
        assert len(tree) >= 3
        ports = [c.laddr.port for p in tree for c in p.net_connections(kind="tcp")
                 if c.status == psutil.CONN_LISTEN and c.laddr.ip == "127.0.0.1"]
        assert ports
        stopped = await other.post(f"/api/gateway/workspaces/{workspace_id}/runtime/stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["data"]["affected_workspace_ids"] == [workspace_id]
        _, alive = await asyncio.to_thread(psutil.wait_procs, tree, timeout=10)
        assert not alive, alive
        for port in ports:
            with socket.socket() as probe:
                assert probe.connect_ex(("127.0.0.1", port)) != 0
        evaluated = await scripted_client.post("/api/v1/debug/node/action", json={
            **owner, "action": "evaluate", "params": {"expression": "value"},
        })
        current = evaluated.raise_for_status().json()["data"]
        assert current["run_id"] == primary["run_id"]
        assert current["evaluations"][-1]["value"] == "42"
        (context.artifacts_dir / "workspace-debug-close.json").write_text(json.dumps({
            "request_id": stopped.headers["X-Request-ID"], "workspace_id": workspace_id,
            "stopped_run": secondary["run_id"], "exited_pids": [item.pid for item in tree],
            "closed_ports": ports, "remaining_run": current["run_id"],
            "remaining_evaluation": current["evaluations"][-1]["value"],
        }, indent=2), encoding="utf-8")
        finished = await scripted_client.post("/api/v1/debug/node/action", json={**owner, "action": "stop"})
        assert finished.raise_for_status().json()["data"]["status"] == "exited"
