"""方案写入成功才发布缓存，返回正文必须与冷读一致。"""

from __future__ import annotations

import errno
import hashlib
import os
from datetime import UTC, datetime
from typing import Literal

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_node_debug_service, verify_local_token
from app.api.node_debug import router
from app.core.trace_middleware import TraceMiddleware
from app.schemas.internal_v2.node_debug import (
    NodeDebugConfigurationDraftRequest,
    NodeDebugConfigurationDTO,
    NodeDebugStackFrameDTO,
    NodeDebugVariableDTO,
)
from app.services.infrastructure.node_debug.configuration import (
    configuration_factory,
    configuration_registry,
)
from app.services.infrastructure.node_debug.runtime_state import NodeDebugRuntime
from tests.support.node_debug_dependencies import node_debug_binding_snapshot
from tests.unit.services.infrastructure.node_debug.test_node_debug_launch_errors import (
    DebugLaunchContext,
    debug_launch_context,
)

__all__ = ["debug_launch_context"]

Mutation = Literal["create", "update", "import", "copy"]
_PUBLISHED_AT = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def store_clock(monkeypatch: pytest.MonkeyPatch) -> type[datetime]:
    class StoreClock(datetime):
        current = _PUBLISHED_AT

        @classmethod
        def now(cls, tz=None):
            assert tz == UTC
            return cls.current

    monkeypatch.setattr(configuration_registry, "datetime", StoreClock)
    monkeypatch.setattr(configuration_factory, "datetime", StoreClock)
    return StoreClock


@pytest.fixture
def original(debug_launch_context: DebugLaunchContext) -> NodeDebugConfigurationDTO:
    return debug_launch_context.service.create_workspace_configuration(
        NodeDebugConfigurationDraftRequest(name="原方案", script_path="entry.mjs"),
    )


def _mutate(fixture: DebugLaunchContext, original: NodeDebugConfigurationDTO, operation: Mutation) -> NodeDebugConfigurationDTO:
    service = fixture.service
    if operation == "create":
        return service.create_workspace_configuration(NodeDebugConfigurationDraftRequest(name="新方案", script_path="entry.mjs"))
    if operation == "update":
        return service._configuration_registry.update(
            original.configuration_id,
            NodeDebugConfigurationDraftRequest(name="修改方案", script_path="entry.mjs", args=["updated"]),
            expected_revision=original.revision,
        )
    if operation == "import":
        return service.import_workspace_configuration(original, name="导入方案")
    return service.copy_workspace_configuration(original.configuration_id, "复制方案")


@pytest.mark.parametrize("operation", ["create", "update", "import", "copy"])
def test_saved_return_and_cache_match_complete_cold_configuration(
    debug_launch_context: DebugLaunchContext, original: NodeDebugConfigurationDTO,
    operation: Mutation,
) -> None:
    fixture = debug_launch_context
    result = _mutate(fixture, original, operation)
    cold = fixture.cold_service().get_workspace_configuration(result.configuration_id)
    assert cold.updated_at == result.updated_at
    assert result == cold == fixture.service.get_workspace_configuration(result.configuration_id)


@pytest.mark.parametrize("operation", ["create", "update", "import", "copy"])
@pytest.mark.parametrize("phase", ["write", "replace"])
def test_native_write_failure_does_not_publish_unsaved_configuration(
    debug_launch_context: DebugLaunchContext, original: NodeDebugConfigurationDTO,
    operation: Mutation, phase: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = debug_launch_context
    registry = fixture.service._configuration_registry
    before = registry.list()
    directory = fixture.workspace.workspace_root / ".bkyd/debug/node/configurations"
    raw = {path: path.read_bytes() for path in directory.glob("*.json")}
    native = PermissionError(errno.EACCES, "不能发布方案", str(directory))

    def denied(*_args, **_kwargs):
        raise native

    with monkeypatch.context() as patch:
        if phase == "write":
            fdopen = os.fdopen

            def denied_stream(*args, **kwargs):
                handle = fdopen(*args, **kwargs)
                handle.write = denied
                return handle

            patch.setattr(os, "fdopen", denied_stream)
        else:
            patch.setattr(os, "replace", denied)
        with pytest.raises(PermissionError) as caught:
            _mutate(fixture, original, operation)
    assert caught.value.__cause__ is native and caught.value.errno == errno.EACCES
    assert registry.list() == before
    assert {path: path.read_bytes() for path in directory.glob("*.json")} == raw
    saved = _mutate(fixture, original, operation)
    assert saved == fixture.cold_service().get_workspace_configuration(saved.configuration_id)


@pytest.fixture
async def configuration_client(debug_launch_context: DebugLaunchContext):
    application = FastAPI()
    application.add_middleware(TraceMiddleware)
    application.include_router(router)
    application.dependency_overrides[get_node_debug_service] = lambda: debug_launch_context.service
    application.dependency_overrides[verify_local_token] = lambda: "test-local"
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        yield client


async def test_workspace_configuration_api_orders_real_edits_and_searches(
    configuration_client: AsyncClient, original: NodeDebugConfigurationDTO, store_clock,
) -> None:
    client = configuration_client
    route = "/debug/node/workspace/configurations"
    store_clock.current = datetime(2026, 12, 2, tzinfo=UTC)
    draft = {"name": "新方案", "script_path": "entry.mjs"}
    assert (await client.post(route, json={**draft, "session_id": "legacy"})).status_code == 422
    created = await client.post(route, json=draft)
    assert created.status_code == 200, created.text
    other = created.json()["data"]
    original_json = original.model_dump(mode="json")
    original_draft = {**draft, "name": original.name}
    edit_route = f"{route}/{original.configuration_id}?expected_revision={original.revision}"
    assert (await client.put(edit_route, json=original_draft)).json()["data"] == original_json
    assert [item["configuration_id"] for item in (await client.get(route)).json()["data"]] == [
        other["configuration_id"], original.configuration_id,
    ]
    store_clock.current = datetime(2026, 12, 3, tzinfo=UTC)
    updated = await client.put(edit_route, json={**original_draft, "args": ["updated"]})
    current = updated.json()["data"]
    assert current["revision"] == original.revision + 1
    assert datetime.fromisoformat(current["updated_at"]) == store_clock.current
    assert (await client.put(edit_route, json=original_draft)).status_code == 409
    assert (await client.delete(edit_route)).status_code == 409
    assert (await client.get(route, params={"query": " ENTRY.MJS "})).json()["data"] == [current, other]
    assert (await client.get(route, params={"query": "新方案"})).json()["data"] == [other]
    assert (await client.get("/debug/node/configurations")).status_code == 404


async def test_shared_breakpoint_patch_respects_source_and_revision(
    debug_launch_context: DebugLaunchContext, configuration_client: AsyncClient,
    original: NodeDebugConfigurationDTO,
) -> None:
    client = configuration_client
    path = debug_launch_context.workspace.workspace_root / "entry.mjs"
    url = f"/debug/node/workspace/configurations/{original.configuration_id}/breakpoints"
    patch = {
        "expected_revision": original.revision,
        "source_digest": hashlib.sha256(path.read_bytes()).hexdigest(),
        "add": [{"path": "entry.mjs", "line": 1, "condition": "true"}],
    }
    stale = await client.patch(url, json={**patch, "source_digest": "0" * 64})
    assert stale.status_code == 409 and "断点源码版本已变化" in stale.text
    created = await client.patch(url, json=patch)
    assert created.status_code == 200, created.text
    saved = created.json()["data"]
    assert created.headers["x-request-id"] == created.json()["request_id"]
    assert saved["revision"] == original.revision + 1
    point, = saved["breakpoints"]
    assert point["source_digest"] == patch["source_digest"] and point["condition"] == "true"
    assert (await client.patch(url, json=patch)).status_code == 409
    disabled = await client.patch(url, json={
        "expected_revision": saved["revision"],
        "update": [{"breakpoint_id": point["breakpoint_id"], "enabled": False}],
    })
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["data"]["breakpoints"] == [{**point, "enabled": False}]
    cold = debug_launch_context.cold_service().get_workspace_configuration(original.configuration_id)
    assert cold.model_dump(mode="json") == disabled.json()["data"]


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
