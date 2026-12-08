"""方案写入成功才发布缓存，返回正文必须与冷读一致。"""

from __future__ import annotations

import errno
import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_node_debug_service, verify_local_token
from app.api.node_debug import router
from app.core.trace_middleware import TraceMiddleware
from app.schemas.internal_v2.node_debug import (
    NodeDebugConfigurationCreateRequest,
    NodeDebugConfigurationDraftRequest,
    NodeDebugConfigurationDTO,
    NodeDebugConfigurationUpdateRequest,
    NodeDebugStackFrameDTO,
    NodeDebugVariableDTO,
)
from app.services.infrastructure.node_debug.runtime_state import NodeDebugRuntime
from app.services.infrastructure.node_debug.session import session_store
from tests.support.node_debug_dependencies import node_debug_binding_snapshot
from tests.unit.services.infrastructure.node_debug.test_node_debug_launch_errors import (
    DebugLaunchContext,
    debug_launch_context,
)

__all__ = ["debug_launch_context"]

Mutation = Literal["create", "update", "import", "copy"]
_PUBLISHED_AT = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def store_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    class StoreClock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz == UTC
            return _PUBLISHED_AT

    monkeypatch.setattr(session_store, "datetime", StoreClock)


@pytest.fixture
def original(debug_launch_context: DebugLaunchContext) -> NodeDebugConfigurationDTO:
    fixture = debug_launch_context
    return fixture.service._configuration_registry.create(NodeDebugConfigurationCreateRequest(
        session_id=fixture.session_id, thread_id=fixture.thread_id,
        name="原方案", script_path="entry.mjs", activate=False,
    ), session_id=fixture.session_id, thread_id=fixture.thread_id)


def _mutate(
    fixture: DebugLaunchContext, original: NodeDebugConfigurationDTO, operation: Mutation,
) -> NodeDebugConfigurationDTO:
    registry = fixture.service._configuration_registry
    owner = {"session_id": fixture.session_id, "thread_id": fixture.thread_id}
    if operation == "create":
        return registry.create(NodeDebugConfigurationCreateRequest(
            **owner, name="新方案", script_path="entry.mjs", activate=False,
        ), **owner)
    if operation == "update":
        return registry.update(original.configuration_id, NodeDebugConfigurationUpdateRequest(
            **owner, name="修改方案", script_path="entry.mjs", args=["updated"],
        ), **owner)
    if operation == "import":
        return registry.import_configuration(
            fixture.session_id, original.model_copy(update={
                "configuration_id": "dbgcfg_" + "1" * 32, "name": "导入方案",
                "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
            }), thread_id=fixture.thread_id,
        )
    return registry.copy_configuration(
        source_configuration=original, target_session_id=fixture.session_id,
        target_thread_id=fixture.thread_id, name="复制方案",
    )


@pytest.mark.parametrize("operation", ["create", "update", "import", "copy"])
def test_saved_return_and_cache_match_complete_cold_configuration(
    debug_launch_context: DebugLaunchContext, original: NodeDebugConfigurationDTO,
    operation: Mutation,
) -> None:
    fixture = debug_launch_context
    result = _mutate(fixture, original, operation)
    cold = fixture.store.read_configuration(fixture.session_id, result.configuration_id, fixture.thread_id)
    assert cold is not None and cold.updated_at == _PUBLISHED_AT
    assert result == cold
    assert fixture.service.get_configuration(fixture.session_id, result.configuration_id, fixture.thread_id) == cold
    registry = fixture.cold_service()._configuration_registry
    registry.ensure_loaded(fixture.session_id, fixture.thread_id)
    assert registry.get(fixture.session_id, fixture.thread_id, result.configuration_id) == cold


@pytest.mark.parametrize("entrypoint", ["start_selection", "breakpoint"])
def test_implicit_configuration_publishes_saved_body(
    debug_launch_context: DebugLaunchContext, entrypoint: str,
) -> None:
    fixture = debug_launch_context
    registry = fixture.service._configuration_registry
    registry.ensure_loaded(fixture.session_id, fixture.thread_id)
    if entrypoint == "start_selection":
        registry.select_for_start(
            session_id=fixture.session_id, thread_id=fixture.thread_id, configuration_id=None,
            path="entry.mjs", working_directory="", launch_profile_name="node-default", args=[],
        )
    else:
        registry.ensure_configuration_for_breakpoint(fixture.session_id, fixture.thread_id, path="entry.mjs")
    configuration_id = registry.active_id(fixture.session_id, fixture.thread_id)
    assert configuration_id is not None
    cold = fixture.store.read_configuration(fixture.session_id, configuration_id, fixture.thread_id)
    assert cold is not None and cold.updated_at == _PUBLISHED_AT
    assert registry.get(fixture.session_id, fixture.thread_id, configuration_id) == cold


def test_store_returns_written_copy_without_mutating_input(
    debug_launch_context: DebugLaunchContext, original: NodeDebugConfigurationDTO,
) -> None:
    fixture = debug_launch_context
    replacement = original.model_copy(update={"name": "更新正文", "updated_at": datetime(2026, 1, 1, tzinfo=UTC)})
    before = replacement.model_dump_json()
    result = fixture.store.write_configuration(fixture.session_id, replacement, fixture.thread_id)
    assert result == fixture.store.read_configuration(fixture.session_id, original.configuration_id, fixture.thread_id)
    assert result.updated_at == _PUBLISHED_AT and replacement.model_dump_json() == before


@pytest.mark.parametrize("operation", ["create", "update", "import", "copy"])
@pytest.mark.parametrize("phase", ["write", "replace"])
def test_native_write_failure_does_not_publish_unsaved_configuration(
    debug_launch_context: DebugLaunchContext, original: NodeDebugConfigurationDTO,
    operation: Mutation, phase: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = debug_launch_context
    registry = fixture.service._configuration_registry
    before = registry.list(fixture.session_id, fixture.thread_id)
    directory = fixture.workspace.resolver.resolve_thread_node(fixture.session_id, fixture.thread_id) / "debug/node/configurations"
    raw = {path: path.read_bytes() for path in directory.glob("*.json")}
    native = PermissionError(errno.EACCES, "不能发布方案", str(directory))

    def denied(*_args, **_kwargs):
        raise native

    with monkeypatch.context() as patch:
        patch.setattr(Path if phase == "write" else os, "write_text" if phase == "write" else "replace", denied)
        with pytest.raises(PermissionError) as caught:
            _mutate(fixture, original, operation)
    assert caught.value.__cause__ is native and caught.value.errno == errno.EACCES
    assert registry.list(fixture.session_id, fixture.thread_id) == before
    assert registry.active_id(fixture.session_id, fixture.thread_id) is None
    assert {path: path.read_bytes() for path in directory.glob("*.json")} == raw
    saved = _mutate(fixture, original, operation)
    assert saved == fixture.store.read_configuration(fixture.session_id, saved.configuration_id, fixture.thread_id)


async def test_workspace_configuration_api_keeps_thread_sources_and_checks_revisions(
    debug_launch_context: DebugLaunchContext, original: NodeDebugConfigurationDTO,
) -> None:
    fixture = debug_launch_context
    application = FastAPI()
    application.add_middleware(TraceMiddleware)
    application.include_router(router)
    application.dependency_overrides[get_node_debug_service] = lambda: fixture.service
    application.dependency_overrides[verify_local_token] = lambda: "test-local"
    draft = {"name": original.name, "script_path": "entry.mjs", "breakpoints": [{"path": "entry.mjs", "line": 1}]}
    route = "/debug/node/workspace/configurations"
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        assert (await client.get(route)).json()["data"] == []
        invalid = await client.post(route, json={**draft, "session_id": fixture.session_id})
        assert invalid.status_code == 422
        created = await client.post(route, json=draft)
        assert created.status_code == 200, created.text
        value = created.json()["data"]
        configuration_id = value["configuration_id"]
        assert configuration_id != original.configuration_id
        assert value["breakpoints"][0]["path"] == "entry.mjs"
        assert (await client.get(f"{route}/{original.configuration_id}")).status_code == 404
        edit_route = f"{route}/{configuration_id}?expected_revision={value['revision']}"
        updated = await client.put(edit_route, json={**draft, "args": ["updated"]})
        assert updated.status_code == 200, updated.text
        assert (await client.put(edit_route, json=draft)).status_code == 409
        assert (await client.delete(edit_route)).status_code == 409
        copied = await client.post(f"{route}/{configuration_id}/copy", params={"name": "复制工作区方案"})
        assert copied.status_code == 200, copied.text
        source = updated.json()["data"]
        assert copied.json()["data"]["configuration_id"] != configuration_id
        assert copied.json()["data"]["breakpoints"] == source["breakpoints"]
        cold = fixture.cold_service()
        assert [item.name for item in cold.list_workspace_configurations()] == [original.name, "复制工作区方案"]
        assert cold.get_workspace_configuration(configuration_id).model_dump(mode="json") == source
        deleted = await client.delete(f"{route}/{configuration_id}", params={"expected_revision": source["revision"]})
        assert deleted.status_code == 200, deleted.text

    assert fixture.store.read_configuration(None, configuration_id, None) is None
    assert fixture.store.read_configuration(fixture.session_id, original.configuration_id, fixture.thread_id) == original


async def test_breakpoint_patch_respects_source_and_revision_for_each_scope(
    debug_launch_context: DebugLaunchContext, original: NodeDebugConfigurationDTO,
) -> None:
    fixture = debug_launch_context
    owner = {"session_id": fixture.session_id, "thread_id": fixture.thread_id}
    application = FastAPI()
    application.add_middleware(TraceMiddleware)
    application.include_router(router)
    application.dependency_overrides[get_node_debug_service] = lambda: fixture.service
    application.dependency_overrides[verify_local_token] = lambda: "test-local"
    path = fixture.workspace.workspace_root / "entry.mjs"
    draft = {"name": original.name, "script_path": "entry.mjs"}
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        workspace = (await client.post("/debug/node/workspace/configurations", json=draft)).json()["data"]
        workspace_url = f"/debug/node/configurations/{workspace['configuration_id']}/breakpoints"
        thread_url = f"/debug/node/configurations/{original.configuration_id}/breakpoints"
        patch = {
            "expected_revision": workspace["revision"],
            "source_digest": hashlib.sha256(path.read_bytes()).hexdigest(),
            "add": [{"path": "entry.mjs", "line": 1, "condition": "true"}],
        }

        stale_source = {**patch, "source_digest": "0" * 64}
        conflict = await client.patch(workspace_url, json=stale_source)
        assert conflict.status_code == 409, conflict.text
        assert "断点源码版本已变化" in conflict.text
        assert (await client.patch(workspace_url, params=owner, json=patch)).status_code == 404
        assert (await client.patch(thread_url, json=patch)).status_code == 404
        created = await client.patch(workspace_url, json=patch)
        assert created.status_code == 200, created.text
        saved = created.json()["data"]
        assert created.headers["x-request-id"] == created.json()["request_id"]
        assert saved["revision"] == workspace["revision"] + 1
        point, = saved["breakpoints"]
        assert point["source_digest"] == patch["source_digest"]
        assert point["condition"] == "true"

        thread_patch = {**patch, "expected_revision": original.revision}
        assert (await client.patch(thread_url, params=owner, json=thread_patch)).status_code == 200
        assert (await client.patch(workspace_url, json=patch)).status_code == 409

        disabled = await client.patch(workspace_url, json={
            "expected_revision": saved["revision"],
            "update": [{"breakpoint_id": point["breakpoint_id"], "enabled": False}],
        })
        assert disabled.status_code == 200, disabled.text
        edited, = disabled.json()["data"]["breakpoints"]
        assert edited == {**point, "enabled": False}

    cold = fixture.cold_service()
    stored = cold.get_workspace_configuration(workspace["configuration_id"])
    assert stored.breakpoints[0].enabled is False
    thread = cold.get_configuration(fixture.session_id, original.configuration_id, fixture.thread_id)
    assert thread.breakpoints[0].enabled is True
    assert thread.breakpoints[0].breakpoint_id != point["breakpoint_id"]

async def test_selected_workspace_run_must_not_follow_a_replacement_or_another_gateway(
    debug_launch_context: DebugLaunchContext,
) -> None:
    fixture = debug_launch_context
    service = fixture.service
    caller = fixture.session_id, fixture.thread_id
    draft = service.create_workspace_configuration(
        NodeDebugConfigurationDraftRequest(name="工作区调试", script_path="entry.mjs")
    )
    binding = node_debug_binding_snapshot()

    def new_run() -> NodeDebugRuntime:
        return NodeDebugRuntime(session_id=None, thread_id=None, configuration_id=draft.configuration_id,
            debugger_binding=binding, workspace_root=fixture.workspace.workspace_root,
            script_path=fixture.workspace.workspace_root / "entry.mjs", relative_script_path="entry.mjs",
            status="paused", configuration_done=True, pause_generation=2)

    first = new_run()
    service._runtimes[first.owner] = first
    try:
        assert await service.list_debug_runs(caller, "foreign-gateway") == []
        with pytest.raises(ValueError, match="不在当前权限范围"):
            await service.select_debug_run(caller, "foreign-gateway", first.run_id)
        selected = await service.select_debug_run(caller, binding.gateway_id, first.run_id)
        assert selected is not None and selected.run_id == first.run_id
        with pytest.raises(RuntimeError, match="授权已撤销"):
            await service.read_selected_debug_state(caller, "foreign-gateway")

        first.call_stack = [NodeDebugStackFrameDTO(
            call_frame_id="first-frame", function_name="main", url="node:main", line=1, column=1,
            variables=[NodeDebugVariableDTO(name="counter", value="1")],
        )]
        with pytest.raises(ValueError, match="找不到指定变量"):
            await service.read_selected_debug_variables(
                caller, binding.gateway_id, scope="local", variable_names=["missing"],
                tool_name="get_variables_values", tool_call_id="missing-variable",
                extension_catalog_binding=None,
            )
        assert first.actions[-1].tool_call_id == "missing-variable"
        assert first.actions[-1].result == "error"
        variables, paused = await service.read_selected_debug_variables(
            caller, binding.gateway_id, scope="local", variable_names=["counter"],
            tool_name="get_variables_values", tool_call_id="known-variable",
            extension_catalog_binding=None,
        )
        assert paused.status == "paused" and paused.run_id == first.run_id
        assert [item.value for item in variables] == ["1"]
        assert first.actions[-1].tool_call_id == "known-variable"
        assert first.actions[-1].result == "success"

        first.status = "exited"
        first.target_exited = True
        finished = await service.read_selected_debug_state(caller, binding.gateway_id)
        assert finished.status == "exited"
        assert finished.run_id == first.run_id
        with pytest.raises(RuntimeError, match="不能再控制"):
            await service.act_on_selected_debug_run(
                caller, binding.gateway_id, "clear_all",
                tool_name="clear_all_breakpoints", tool_call_id="terminal-control",
            )

        second = new_run()
        service._runtimes[first.owner] = second
        with pytest.raises(RuntimeError, match="运行已失效"):
            await service.read_selected_debug_state(caller, binding.gateway_id)
        assert service.has_debug_run_selection(caller)
        assert not second.actions
        assert await service.select_debug_run(caller, binding.gateway_id, None) is None
        assert not service.has_debug_run_selection(caller)
    finally:
        # 这两个投影没有创建进程，不能让 fixture 用它们冒充待停止的真实运行。
        service._runtimes.pop(first.owner)
