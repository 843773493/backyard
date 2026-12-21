"""DAP 协议的准入顺序、失效引用与断点替换失败边界。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from app.schemas.internal_v2.node_debug import (
    NodeDebugControlActionRequest,
    NodeDebugEvaluateActionRequest,
    NodeDebugEvaluateParams,
    NodeDebugStackFrameDTO,
)
from app.services.infrastructure.node_debug.runtime_state import (
    DebugDelivery,
    NodeDebugRuntime,
    publish_dap_event,
)
from app.services.infrastructure.node_debug.service import NodeDebugService
from app.services.infrastructure.node_debug.session.action_dispatch import (
    NodeDebugActionDispatchMixin,
)
from app.services.infrastructure.node_debug.session.dap_protocol import (
    NodeDebugDAPSession,
)
from tests.support.node_debug_dependencies import TEST_THREAD_ID, node_debug_file_paths


@pytest.fixture
def dap_owner(tmp_path: Path):
    runtime = NodeDebugRuntime(
        session_id="ses_00000000000070008000000000000001", thread_id=TEST_THREAD_ID,
        configuration_id="dbgcfg_test", workspace_root=tmp_path,
        script_path=tmp_path / "main.mjs", relative_script_path="main.mjs", status="paused",
    )
    owner = (runtime.session_id, runtime.thread_id)
    phases: list[str] = []
    lock = asyncio.Lock()

    @asynccontextmanager
    async def admission(*key: str) -> AsyncIterator[tuple[str, str]]:
        assert key == owner
        assert not lock.locked(), "必须先取得 Session 准入，再取得 owner 锁"
        phases.append("admitted")
        try:
            yield owner
        finally:
            assert not lock.locked()
            phases.append("released")

    async def action(key: tuple[str, str], **_kwargs: object):
        assert key == owner and lock.locked() and phases[-1] == "admitted"
        return SimpleNamespace(breakpoints=[], status="exited")

    service = SimpleNamespace(
        _admit_mutation=admission, _owner_lock=lambda key: lock,
        _runtimes={owner: runtime},
        _apply_action_admitted=AsyncMock(side_effect=action),
        _get_state_admitted=AsyncMock(return_value=SimpleNamespace(breakpoints=[
            SimpleNamespace(path="main.mjs", breakpoint_id="existing"),
        ])),
        _file_paths=node_debug_file_paths(tmp_path),
    )
    return NodeDebugDAPSession(cast(NodeDebugService, service), runtime), service, runtime, phases


@pytest.fixture
async def attached_dap(dap_owner):
    dap, _service, runtime, phases = dap_owner
    runtime.configuration_done = True
    assert (await dap.dispatch({"type": "request", "seq": 1, "command": "attach"}))["success"]
    assert (await dap.dispatch({"type": "request", "seq": 2, "command": "configurationDone"}))["success"]
    phases.clear()
    return dap_owner


async def test_dap_uses_one_admission_before_owner_lock_and_same_action_chain(attached_dap):
    dap, service, _runtime, phases = attached_dap
    response = await dap.dispatch({"type": "request", "seq": 1, "command": "terminate"})
    assert response["success"] is True
    assert phases == ["admitted", "released"]
    service._apply_action_admitted.assert_awaited_once()
    assert service._apply_action_admitted.await_args.kwargs["command"].action == "stop"


@pytest.mark.parametrize("command,arguments", [
    ("terminate", {}), ("disconnect", {"terminateDebuggee": True}),
])
async def test_dap_does_not_acknowledge_unconfirmed_stop_as_success(attached_dap, command, arguments):
    dap, service, _runtime, _phases = attached_dap
    service._apply_action_admitted.side_effect = None
    service._apply_action_admitted.return_value = SimpleNamespace(
        status="reconcile_required", error_message="原目标停止结果未知",
    )
    response = await dap.dispatch({"type": "request", "seq": 1, "command": command, "arguments": arguments})
    assert response["success"] is False and response["message"] == "原目标停止结果未知"
    service._apply_action_admitted.assert_awaited_once()


async def test_dap_stop_finishes_under_owner_lock_when_observer_disconnects(attached_dap):
    dap, service, runtime, phases = attached_dap
    admitted = asyncio.Event()
    finish = asyncio.Event()

    async def stop(*_args, **_kwargs):
        admitted.set()
        await finish.wait()
        runtime.status = "exited"
        return runtime

    service._apply_action_admitted.side_effect = stop
    request = asyncio.create_task(dap.dispatch({
        "type": "request", "seq": 1, "command": "disconnect", "arguments": {"terminateDebuggee": True},
    }))
    await admitted.wait()
    request.cancel()
    await asyncio.sleep(0)
    assert phases == ["admitted"] and not request.done()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert runtime.status == "exited" and phases == ["admitted", "released"]
    service._apply_action_admitted.assert_awaited_once()


@pytest.mark.parametrize("arguments", [{}, {"terminateDebuggee": False}])
async def test_dap_disconnect_without_termination_keeps_shared_target(dap_owner, arguments):
    dap, service, runtime, _phases = dap_owner
    response = await dap.dispatch({"type": "request", "seq": 1, "command": "disconnect", "arguments": arguments})
    assert response["success"] is True and runtime.status == "paused"
    service._apply_action_admitted.assert_not_awaited()


async def test_dap_distinguishes_frame_function_from_navigable_source(attached_dap, tmp_path):
    dap, service, runtime, _phases = attached_dap
    source_uri = service._file_paths.reference(tmp_path / "脚本.mjs")
    runtime.call_stack = [
        NodeDebugStackFrameDTO(call_frame_id="1", function_name="<anonymous>", url=source_uri, line=3, column=1),
        NodeDebugStackFrameDTO(call_frame_id="2", function_name="run", url="node:internal/main", line=1, column=1),
    ]
    response = await dap.dispatch({"type": "request", "seq": 1, "command": "stackTrace"})
    assert response["success"] is True
    first, second = response["body"]["stackFrames"]
    assert first["name"] == "<anonymous>" and first["line"] == 3
    assert first["source"] == {"path": source_uri, "sourceReference": 0}
    assert second["name"] == "run" and "source" not in second


async def test_dap_rejects_old_pause_handles_and_replaced_run_without_mutation(attached_dap):
    dap, service, runtime, _phases = attached_dap
    dap._frames[1] = ("old-frame", runtime.pause_generation)
    dap._scopes[2] = ("local", 1, runtime.pause_generation)
    runtime.pause_generation += 1
    for command, arguments in [
        ("variables", {"variablesReference": 2}),
        ("evaluate", {"frameId": 1, "expression": "state.counter++"}),
    ]:
        response = await dap.dispatch({"type": "request", "seq": 1, "command": command, "arguments": arguments})
        assert response["success"] is False and "已失效" in response["message"]
    service._runtimes[(runtime.session_id, runtime.thread_id)] = object()
    response = await dap.dispatch({"type": "request", "seq": 2, "command": "terminate"})
    assert response["success"] is False and "run 已更换" in response["message"]
    service._apply_action_admitted.assert_not_awaited()


@pytest.mark.parametrize("entry", ["dap", "agent"])
@pytest.mark.parametrize("command", ["next", "evaluate"])
@pytest.mark.parametrize("change", ["pause", "run"])
@pytest.mark.parametrize("boundary", ["admission", "owner_lock"])
async def test_queued_action_keeps_original_run_and_pause(attached_dap, entry, command, change, boundary):
    dap, service, runtime, _phases = attached_dap
    owner = (runtime.session_id, runtime.thread_id)
    lock = service._owner_lock(owner)
    admitted = asyncio.Event()
    release_admission = asyncio.Event()

    @asynccontextmanager
    async def admission(*_key: str):
        admitted.set()
        if boundary == "admission":
            await release_admission.wait()
        yield owner

    async def apply(key, **kwargs):
        return await NodeDebugActionDispatchMixin._apply_action_admitted(service, key, **kwargs)

    service._admit_mutation = admission
    service._resolve_owner = lambda *_: owner
    service._apply_action_admitted = apply
    service._session_state = SimpleNamespace(ensure_loaded=lambda *_: None)
    service._reconcile_run_sources = AsyncMock()
    service._inspector = SimpleNamespace(debugger_command=AsyncMock())
    service._evaluation = SimpleNamespace(evaluate=AsyncMock())
    args = {"expression": "state.counter++"} if command == "evaluate" else {"threadId": 1}
    args["backyardPauseGeneration"] = runtime.pause_generation
    request = (
        NodeDebugEvaluateActionRequest(action="evaluate", session_id=owner[0], thread_id=owner[1],
            params=NodeDebugEvaluateParams(expression="state.counter++"))
        if command == "evaluate" else
        NodeDebugControlActionRequest(action="step_over", session_id=owner[0], thread_id=owner[1])
    )
    async with lock:
        pending = asyncio.create_task(
            dap.dispatch({"type": "request", "seq": 1, "command": command, "arguments": args})
            if entry == "dap" else
            NodeDebugActionDispatchMixin.apply_action(service, command=request, actor="ai")
        )
        await admitted.wait()
        if change == "pause":
            runtime.pause_generation += 1
        else:
            service._runtimes[owner] = object()
        release_admission.set()
    expected = "暂停代际已失效" if change == "pause" else "run 已更换"
    if entry == "dap":
        response = await pending
        assert isinstance(response, dict)
        assert response["success"] is False and expected in response["message"]
    else:
        with pytest.raises((ValueError, RuntimeError), match=expected):
            await pending
    service._inspector.debugger_command.assert_not_awaited()
    service._evaluation.evaluate.assert_not_awaited()


@pytest.mark.parametrize("breakpoints", [
    [{"line": 0}],
    [{"line": 1}, {"line": 2, "hitCondition": "0"}],
    [{"line": 1, "column": 0}],
    [{"line": 1, "logMessage": ""}],
])
async def test_invalid_breakpoint_projection_input_does_not_change_source_breakpoints(attached_dap, breakpoints):
    dap, service, runtime, _phases = attached_dap
    response = await dap.dispatch({"type": "request", "seq": 1, "command": "setBreakpoints", "arguments": {
        "source": {"path": service._file_paths.reference(runtime.script_path)}, "breakpoints": breakpoints,
    }})
    assert response["success"] is False
    service._get_state_admitted.assert_not_awaited()
    service._apply_action_admitted.assert_not_awaited()


async def test_attach_reads_current_pause_and_keeps_existing_breakpoints(dap_owner):
    dap, service, runtime, _phases = dap_owner
    runtime.configuration_done = True
    runtime.paused_breakpoint_ids = {"agent"}
    runtime.breakpoints["agent"] = SimpleNamespace(
        path="main.mjs", line=4, actual_line=5, verified=True, breakpoint_id="agent", relocation_message=None,
    )
    other = DebugDelivery()
    runtime.dap_subscribers.add(other)

    async def request(command, arguments=None):
        result = await dap.dispatch({
            "type": "request", "seq": 1, "command": command, "arguments": arguments or {},
        })
        assert result["success"], result
        return result["body"]

    source = {"path": service._file_paths.reference(runtime.script_path)}
    with dap:
        await request("attach")
        assert await request("setBreakpoints", {"source": source, "breakpoints": []}) == {
            "breakpoints": [],
        }
        assert await request("setBreakpoints", {"source": source, "breakpoints": [{"line": 4}]}) == {
            "breakpoints": [{"verified": True, "line": 5}],
        }
        runtime.pause_generation += 1  # 握手期间后端的新暂停必须体现在首帧。
        assert (await request("configurationDone"))["backyardBreakpoints"] == [{
            "backyardBreakpointId": "agent", "breakpoint": {"verified": True, "line": 5, "message": None},
        }]
        assert await request("configurationDone") == {}
        assert other.pending_count == 0
        assert set(runtime.breakpoints) == {"agent"}
        publish_dap_event(runtime, "output", {"output": "after snapshot"})
        events = dap.events()
        stopped = await anext(events)
        output = await anext(events)
        await events.aclose()
        assert stopped["event"] == "stopped"
        assert stopped["body"] == {
            "reason": "breakpoint", "threadId": 1, "allThreadsStopped": True,
            "backyardPauseGeneration": runtime.pause_generation,
        }
        assert output["body"] == {"output": "after snapshot"} and other.pending_count == 1
        service._apply_action_admitted.assert_not_awaited()
    assert runtime.dap_subscribers == {other}
    assert runtime.status == "paused"


async def test_attached_action_carries_pause_known_to_the_operator(dap_owner):
    dap, service, runtime, _phases = dap_owner
    runtime.configuration_done = True

    async def dispatch(command, arguments=None):
        return await dap.dispatch({
            "type": "request", "seq": 1, "command": command, "arguments": arguments or {},
        })

    async def apply(key, **kwargs):
        return await NodeDebugActionDispatchMixin._apply_action_admitted(service, key, **kwargs)

    service._apply_action_admitted = apply
    service._inspector = SimpleNamespace(debugger_command=AsyncMock())
    service._session_state = SimpleNamespace(ensure_loaded=lambda *_: None)
    service._reconcile_run_sources = AsyncMock()
    with dap:
        assert (await dispatch("attach"))["success"]
        assert (await dispatch("configurationDone"))["success"]
        seen = runtime.pause_generation
        runtime.pause_generation += 1
        missing = await dispatch("next")
        late = await dispatch("next", {"backyardPauseGeneration": seen})
    assert not missing["success"] and "backyardPauseGeneration" in missing["message"]
    assert not late["success"] and "暂停代际已失效" in late["message"]
    service._inspector.debugger_command.assert_not_awaited()


@pytest.mark.parametrize("command,arguments", [
    ("source", {"sourceReference": 7}),
    ("setExceptionBreakpoints", {"filters": ["uncaught"]}),
    ("attach", {}), ("restart", {}), ("cancel", {"requestId": 1}),
])
async def test_unsupported_dap_capabilities_fail_explicitly_without_actions(dap_owner, command, arguments):
    dap, service, _runtime, _phases = dap_owner
    response = await dap.dispatch({"type": "request", "seq": 3, "command": command, "arguments": arguments})
    assert response["success"] is False and response["message"]
    service._apply_action_admitted.assert_not_awaited()
