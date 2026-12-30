"""通过实际工具中间件验证授权、取消和异步观察边界。"""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
    ToolInvocationContextMiddleware,
)
from app.schemas.gateway.plugin_hooks import (
    PluginHookAuthorization,
    PluginHookContribution,
)
from app.schemas.gateway.service_plugin import ServicePluginManifest
from app.services.infrastructure import plugin_hooks
from app.services.infrastructure.gateway_client_common import (
    GatewayRequests,
    GatewayTransportConnection,
)
from app.services.infrastructure.plugin_hooks import WorkspacePluginHooks
from app.services.orchestration.workspace_residency import WorkspaceRuntimeResidency

WORKSPACE = "12345678-1234-5678-1234-567812345678"
THREAD = "thr_01a100c4a1897a2d8d40b568d23fcbe6"
PLUGIN = {"package_id": "sample-tools", "plugin_id": "probe", "package_version": "1.2.0"}


def grant(name="review", event="tool.before", state="enabled"):
    return PluginHookAuthorization(**PLUGIN, package_digest="a" * 64, state=state, hook=PluginHookContribution(
        version=1, id=name, event=event, service_id="checks", purpose="检查写入",
        tool_ids=["write_file"] if event.startswith("tool.") else [],
    ))


@pytest.fixture
async def runtime(tmp_path):
    config = Mock()
    config.get_active_snapshot.return_value.read_only = {
        "plugins": {"runtime": {"entries": [{**PLUGIN, "enabled": True}]}},
    }
    config.get_workspace_plugin_schemas = AsyncMock(return_value=Mock(plugins=[Mock(package_digest="a" * 64, hooks=[
        grant().hook, grant("alpha").hook, grant("observe", "tool.finished").hook,
        grant("compress", "compaction.finished").hook,
    ])]))
    events = []
    response = AsyncMock(return_value={"decision": "continue"})

    async def dispatch(request):
        assert request.headers["X-Backyard-Plugin-Package-Digest"] == "a" * 64
        payload = json.loads(request.content)
        events.append(payload)
        data = await response(payload)
        return httpx.Response(200, json=data, headers={"X-Backyard-Plugin-Instance-Id": "instance",
                                                      "X-Backyard-Plugin-Gateway-Id": "gateway"})

    config.gateway_requests = GatewayRequests(
        GatewayTransportConnection(gateway_url="http://gateway.invalid"),
        httpx.AsyncClient(transport=httpx.MockTransport(dispatch)), lambda: "test-token",
    )
    hooks = WorkspacePluginHooks(WORKSPACE, tmp_path, config, WorkspaceRuntimeResidency().use_resource)
    hooks.start()
    try:
        yield hooks, config, events, response
    finally:
        await hooks.close()
        await config.gateway_requests.client.aclose()


@pytest.fixture
def invoke():
    effects = []

    async def execute(hooks, *, name="write_file", approve=True, extension=False):
        context = ToolInvocationContext(thread_binding=ThreadRuntimeBinding("session", THREAD))
        middleware = ToolInvocationContextMiddleware(context, hooks)
        args = {"path": "/secret/input", "content": "secret"}
        request = ToolCallRequest(tool_call={
            "name": "invoke_extension_tool" if extension else name, "id": "call", "type": "tool_call",
            "args": {"tool_name": name, "arguments": args} if extension else args,
        }, tool=None, state={}, runtime=None)

        async def handler(current):
            if not approve:
                return ToolMessage(content="审批拒绝", tool_call_id="call", status="error")
            effects.append(current.tool_call)
            return ToolMessage(content="secret result", tool_call_id="call")

        return await middleware.awrap_tool_call(request, handler)

    return execute, effects


@pytest.mark.asyncio
async def test_hooks_order_approval_privacy_restart_and_revocation(runtime, invoke, tmp_path):
    hooks, config, events, response = runtime
    execute, effects = invoke
    await execute(hooks, approve=False)
    assert not events
    await hooks.update(grant())
    await hooks.update(grant("alpha"))
    await hooks.update(grant("observe", "tool.finished"))
    restored = WorkspacePluginHooks(WORKSPACE, tmp_path, config, WorkspaceRuntimeResidency().use_resource)
    restored.start()
    try:
        result = await execute(restored, approve=False, extension=True)
        assert result.status == "error" and not effects
        async with asyncio.timeout(2):
            while len(events) < 3:
                await asyncio.sleep(0)
        assert [item["hook_id"] for item in events] == ["alpha", "review", "observe"]
        assert events[-1]["status"] == "failed"
        assert "secret" not in json.dumps(events)
        assert all(item["tool_id"] == "write_file" for item in events)
        await restored.update(grant("alpha", state="revoked"))
        response.side_effect = httpx.ConnectError("exited")
        assert "不可用" in (await execute(restored)).content
        assert not effects
        await restored.update(grant(state="disabled"))
        await execute(restored)
        assert len(effects) == 1
    finally:
        await restored.close()


@pytest.mark.asyncio
async def test_reinstalled_package_requires_new_approval_and_rejects_stale_revocation(runtime):
    hooks, config, _, _ = runtime
    old = grant()
    await hooks.update(old)
    new = old.model_copy(update={"package_digest": "b" * 64})
    config.get_workspace_plugin_schemas.return_value.plugins[0].package_digest = new.package_digest
    with pytest.raises(ValueError, match="重新查看后授权"):
        await hooks.update(old)
    await hooks.update(new)
    with pytest.raises(ValueError, match="原 Hook 授权不存在"):
        await hooks.update(grant(state="revoked"))
    assert hooks.list().items == [new]


@pytest.mark.parametrize("invalid", [
    {"decision": "deny", "reason": "禁止操作"}, {"decision": "approve"},
    {"decision": "continue", "arguments": {}}, {"decision": "deny"}, {},
])
@pytest.mark.asyncio
async def test_tool_refusal_and_malformed_response_have_no_side_effects(runtime, invoke, invalid):
    hooks, _, _, response = runtime
    execute, effects = invoke
    await hooks.update(grant())
    response.return_value = invalid
    result = await execute(hooks)
    assert result.status == "error" and not effects
    if "reason" in invalid:
        assert invalid["reason"] in result.content


@pytest.mark.parametrize("change", ["cancel", "disable", "version"])
@pytest.mark.asyncio
async def test_late_reply_never_resumes_or_blocks_unrelated_tools(runtime, invoke, change):
    hooks, config, _, response = runtime
    execute, effects = invoke
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(payload):
        entered.set()
        await release.wait()
        return {"decision": "continue"}

    response.side_effect = hold
    await hooks.update(grant())
    task = asyncio.create_task(execute(hooks))
    await asyncio.wait_for(entered.wait(), 2)
    await execute(hooks, name="read_file")
    if change == "disable":
        await hooks.update(grant(state="disabled"))
    elif change == "version":
        config.get_active_snapshot.return_value = Mock()
        config.get_active_snapshot.return_value.read_only = {
            "plugins": {"runtime": {"entries": [{**PLUGIN, "package_version": "2", "enabled": True}]}},
        }
    else:
        task.cancel()
    release.set()
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert (await task).status == "error"
    assert [item["name"] for item in effects] == ["read_file"]


@pytest.mark.asyncio
async def test_shared_deadline_and_bounded_delivery(runtime, invoke, monkeypatch, caplog):
    hooks, _, events, response = runtime
    execute, effects = invoke
    await hooks.update(grant())
    await hooks.update(grant("alpha"))
    monkeypatch.setattr(plugin_hooks, "CHECK_TIMEOUT", 0.2)

    async def slow(payload):
        await asyncio.sleep(0.13)
        return {"decision": "continue"}

    response.side_effect = slow
    assert "TimeoutError" in (await execute(hooks)).content
    assert not effects and len(events) == 2
    await hooks.update(grant("compress", "compaction.finished"))
    for i in range(plugin_hooks.MAX_OBSERVATIONS + 1):
        hooks.notify("compaction.finished", "session", THREAD, str(i), status="failed")
    assert "过载" in caplog.text
    await asyncio.sleep(0)
    await hooks.update(grant("compress", "compaction.finished", "disabled"))
    await asyncio.sleep(0)
    assert len(events) == 2


@pytest.mark.parametrize("change", [{"version": 2}, {"tool_ids": []}, {"service_id": "sibling"}, {"event": "raw"}])
def test_hook_declaration_rejects_unknown_and_unowned_handlers(change):
    with pytest.raises(ValueError):
        ServicePluginManifest.model_validate({
            "id": "probe", "name": "probe", "instance_scope": "workspace", "runtime": "python",
            "entrypoint": ["start.py"], "management_protocol_version": 1,
            "requires": [{"extension_point": point, "version": 1} for point in ("services", "hooks")],
            "contributes": {"services": [{"service_id": "checks", "service_type": "hook", "protocol": "http"}],
                            "hooks": [{**grant().hook.model_dump(), **change}]},
        })


@pytest.mark.parametrize("error,status", [(ValueError, "failed"), (asyncio.CancelledError, "cancelled")])
@pytest.mark.asyncio
async def test_compaction_observations_share_original_task(runtime, monkeypatch, error, status):
    from app.services.orchestration.background_work.compaction import (
        CompactionTaskHandler,
    )

    hooks, config, events, _ = runtime
    config.get_workspace_plugin_schemas.return_value.plugins[0].hooks.append(grant("start", "compaction.started").hook)
    await hooks.update(grant("start", "compaction.started"))
    await hooks.update(grant("compress", "compaction.finished"))
    handler = CompactionTaskHandler(
        saver=Mock(), config=config, activation=Mock(), registry=Mock(), workspace_id=WORKSPACE,
        workspace_root=Mock(), session_catalog=Mock(), trace_sink=Mock(), plugin_hooks=hooks,
    )
    monkeypatch.setattr(handler, "_generate", AsyncMock(side_effect=error("private input")))
    with pytest.raises(error):
        await handler.step(Mock(session_id="session", thread_id=THREAD, task_id="summary-operation"))
    async with asyncio.timeout(2):
        while len(events) < 2:
            await asyncio.sleep(0)
    assert [(item["event"], item["operation_id"], item.get("status")) for item in events] == [
        ("compaction.started", "summary-operation", None), ("compaction.finished", "summary-operation", status),
    ]
    assert "private input" not in json.dumps(events)
