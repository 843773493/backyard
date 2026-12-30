"""连接操作指纹包含当前 MCP 配置及精确私有 header 引用。"""

from __future__ import annotations

import asyncio
import time
from contextlib import aclosing, nullcontext
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.agents.policy import ToolPolicyResolver
from app.domain.itemized.hashing import sha256_jcs
from app.schemas.internal_v2.mcp import (
    McpConnectionOperationDTO,
    McpPrivateHeaderRefDTO,
    McpRegistrationRequestDTO,
    McpServerDTO,
    McpWorkspaceTargetDTO,
)
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.mcp import connection_service
from app.services.infrastructure.mcp.catalog_owner import (
    McpCatalogOwner,
    McpManagementSnapshot,
)
from app.services.infrastructure.mcp.config import (
    McpOAuthConfig,
    McpServerConfig,
    parse_mcp_server_configs,
)
from app.services.infrastructure.mcp.connection_service import McpConnectionService
from app.services.infrastructure.mcp.operation_store import McpConnectionOperationStore
from app.services.infrastructure.mcp.registrations import (
    AgentRegistrationOrigin,
    RegistrationNotActive,
)
from app.services.infrastructure.tool_selection_store import ToolSelectionStore
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore


@dataclass
class ConnectionCase:
    service: McpConnectionService
    owner: Mock
    operations: Mock
    server: McpServerConfig
    operation: McpConnectionOperationDTO


@pytest.fixture
def selection(tmp_path: Path) -> ToolSelectionStore:
    return ToolSelectionStore(backyard_root=tmp_path / ".bkyd")


@pytest.fixture
def connection_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: ToolSelectionStore) -> ConnectionCase:
    server = McpServerConfig(
        server_id="remote",
        enabled=True,
        transport="streamable_http",
        connection={"transport": "streamable_http", "url": "http://localhost/mcp", "headers": {}},
    )
    now = time.time()
    operation = McpConnectionOperationDTO(
        operation_id="original",
        connection_id="mcp-server:v1:workspace:remote",
        server_id="remote",
        action="connect",
        status="pending",
        stage="queued",
        created_at=now,
        deadline=now + 60,
        updated_at=now,
    )
    owner = Mock(spec=McpCatalogOwner)
    owner.connected_route.return_value = None
    owner.server_configuration.return_value = server
    owner.list_servers.return_value = [
        McpServerDTO(server_id="remote", transport="streamable_http", enabled=True, status="ready",
                     registration_id="registration", created_by="config", display_name="remote", persistent=True,
                     available_actions=["disconnect"])
    ]
    operations = Mock(spec=McpConnectionOperationStore)
    operations.get.return_value = operation
    operations.active.return_value = (operation,)
    server_ref = asdict(server)
    server_ref.pop("private_headers")
    operations.configuration_ref.return_value = sha256_jcs(server_ref)
    monkeypatch.setattr(connection_service, "McpConnectionOperationStore", lambda _store: operations)
    state = Mock(spec=WorkspaceStateStore)
    state.workspace_root = tmp_path
    service = McpConnectionService(
        owner=owner, store=state, workspace_id="workspace",
        selection=selection,
    )
    return ConnectionCase(service, owner, operations, server, operation)


def test_connection_configuration_fingerprint_covers_parsed_http_configuration(connection_case: ConnectionCase) -> None:
    server = replace(
        connection_case.server,
        oauth=McpOAuthConfig(redirect_uri="http://localhost/callback"),
    )
    connection_case.owner.server_configuration.return_value = server
    expected = asdict(server)
    expected.pop("private_headers")
    assert connection_case.service._configuration_ref("remote") == sha256_jcs(expected)


def test_private_header_exact_version_participates_in_original_operation_admission(
    connection_case: ConnectionCase,
) -> None:
    case = connection_case
    reference = McpPrivateHeaderRefDTO(
        gateway_id="gateway_" + "a" * 32,
        workspace_id="00000000-0000-4000-8000-000000000001",
        server_id="remote",
        header_name="X-Secret",
        endpoint="https://service.test/mcp",
        version="a" * 32,
    )
    server = replace(case.server, private_headers=(reference,))
    case.owner.server_configuration.return_value = server
    case.operations.configuration_ref.return_value = case.service._configuration_ref("remote")
    case.service._admit(case.operation.operation_id)
    case.owner.server_configuration.return_value = replace(
        server,
        private_headers=(reference.model_copy(update={"version": "b" * 32}),),
    )
    with pytest.raises(PermissionError, match="配置已改变"):
        case.service._admit(case.operation.operation_id)


def test_restart_reconciles_operation_against_current_server_configuration(
    connection_case: ConnectionCase,
) -> None:
    case = connection_case
    case.service.start()
    case.operations.advance.assert_called_once_with(
        case.operation.operation_id,
        status="succeeded",
        stage="reconcile",
        error_code=None,
        error_message=None,
    )


@pytest.mark.parametrize(("change", "reason"), [
    (None, None),
    ("failed", "operation_failed"),
    ("removed", "connection_not_ready"),
    ("replaced", "connection_replaced"),
    ("configuration", "connection_configuration_changed"),
])
def test_continuation_uses_the_original_operation_and_current_publication(
    connection_case: ConnectionCase, change: str | None, reason: str | None,
) -> None:
    case = connection_case
    operation = case.operation.model_copy(update={"status": "succeeded", "stage": "complete"})
    if change == "failed":
        operation = operation.model_copy(update={"status": "failed"})
    elif change == "removed":
        case.owner.list_servers.return_value = []
    elif change == "configuration":
        case.owner.server_configuration.return_value = replace(case.server, enabled=False)
    case.operations.continuation_operation.return_value = (
        operation, case.operations.configuration_ref.return_value, change == "replaced",
    )

    assert case.service.continuation_block_reason(
        operation.operation_id, connection_id=operation.connection_id,
    ) == reason


async def test_management_observers_share_baseline_and_read_only_changed_connection(
    connection_case: ConnectionCase,
) -> None:
    case = connection_case
    case.operations.active.return_value = ()
    case.service.start()
    case.owner.server_ids.return_value = ("remote",)
    catalog = McpManagementSnapshot("initial", 1, tuple(case.owner.list_servers()))
    case.owner.management_snapshot.return_value = catalog
    case.operations.latest.return_value = [case.operation]
    async with (
        aclosing(case.service.changes()) as left,
        aclosing(case.service.changes()) as right,
    ):
        assert await asyncio.gather(anext(left), anext(right)) == [catalog, catalog]
        assert await asyncio.gather(anext(left), anext(right)) == [[case.operation], [case.operation]]
        case.owner.management_snapshot.assert_called_once_with()
        case.operations.latest.assert_called_once()
        assert tuple(case.operations.latest.call_args.args[0]) == (case.operation.connection_id,)
        case.operations.latest.reset_mock()

        advanced = case.operation.model_copy(update={"status": "succeeded", "stage": "complete"})
        case.operations.latest.return_value = [advanced]
        case.service._operation_changed(advanced)
        assert await asyncio.gather(anext(left), anext(right)) == [advanced, advanced]
        case.owner.management_snapshot.assert_called_once_with()
        case.operations.latest.assert_called_once_with((advanced.connection_id,))


async def test_management_baseline_settles_cancelled_waiters_failure_and_owner_close(
    connection_case: ConnectionCase,
) -> None:
    case = connection_case
    case.operations.active.return_value = ()
    case.service.start()
    catalog = McpManagementSnapshot("initial", 1, tuple(case.owner.list_servers()))
    case.owner.server_ids.return_value = ("remote",)
    case.owner.management_snapshot.return_value = catalog
    case.operations.latest.return_value = [case.operation]
    loop = asyncio.get_running_loop()
    async with aclosing(case.service.changes()) as left, aclosing(case.service.changes()) as right:
        abandoned = asyncio.create_task(anext(left))
        retained = asyncio.create_task(anext(right))
        loop.call_soon(abandoned.cancel)
        with pytest.raises(asyncio.CancelledError):
            await abandoned
        assert await retained == catalog
        assert await anext(right) == [case.operation]
    case.owner.management_snapshot.assert_called_once_with()
    case.operations.latest.assert_called_once()

    case.owner.management_snapshot.side_effect = [OSError("读取 MCP 基线失败"), catalog]
    async with aclosing(case.service.changes()) as failed:
        with pytest.raises(OSError, match="读取 MCP 基线失败"):
            await anext(failed)
    async with aclosing(case.service.changes()) as retry:
        assert await anext(retry) == catalog

    case.owner.management_snapshot.reset_mock(side_effect=True)
    async with aclosing(case.service.changes()) as stopping:
        pending = asyncio.create_task(anext(stopping))
        await asyncio.sleep(0)
        await case.service.close()
        with pytest.raises(asyncio.CancelledError):
            await pending
    case.owner.management_snapshot.assert_not_called()
    assert not case.service._baseline_reads


@pytest.fixture
def registration_case(connection_case: ConnectionCase):
    target = McpWorkspaceTargetDTO(gateway_id="gateway_" + "a" * 32, workspace_id="00000000-0000-4000-8000-000000000001")
    case = connection_case
    case.service._workspace_id = target.workspace_id
    case.owner.server_ids.return_value = ()
    case.owner.parse_registration.side_effect = lambda key, raw: parse_mcp_server_configs({"servers": {key: raw}}, workspace_root=None)[0]
    body = McpRegistrationRequestDTO.model_validate({
        "target": target, "action": "register", "operation_id": "issue", "server_id": "remote", "persistent": False,
        "definition": {"transport": "streamable_http", "enabled": False, "url": "https://service.test/mcp"},
    })
    return case, target, body


async def test_registration_cancellation_after_admission_preserves_exact_receipt(registration_case):
    case, target, body = registration_case
    entered, release = asyncio.Event(), asyncio.Event()

    async def publish(server_id, server, *, admit):
        admit()
        entered.set()
        await release.wait()

    case.owner.publish_temporary.side_effect = publish
    service = case.service.registrations
    preview = await service.preview(body, target)
    confirmed = body.model_copy(update={"preview_id": preview.preview_id})
    pending = asyncio.create_task(service.submit(confirmed, target))
    await asyncio.wait_for(entered.wait(), timeout=5)
    pending.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert service.receipt(body.operation_id, target) == preview == await service.submit(confirmed, target)
    case.owner.publish_temporary.assert_awaited_once()


async def test_registration_cannot_overwrite_inherited_service(registration_case):
    case, target, body = registration_case
    document = case.owner.registration_config.get_source_document.return_value
    document.source_inherited = {"mcp": {"servers": {"remote": {"enabled": False}}}}
    with pytest.raises(ConfigConflictError, match="上层来源"):
        await case.service.registrations.preview(body.model_copy(update={"persistent": True}), target)
    case.owner.registration_config.save_source_edit.assert_not_called()
    case.owner.publish_temporary.assert_not_awaited()


@pytest.fixture
def registration_agent(registration_case):
    case, _, _ = registration_case
    config = case.owner.registration_config
    config.use_snapshot.side_effect = nullcontext
    config.resolve_agent_tool_policy.return_value.enabled_extension_names = {"connections.manage"}
    config.get_tool_policy_resolver.return_value = ToolPolicyResolver(policy_defaults={}, policy_rules={}, restrictions={})
    return AgentRegistrationOrigin("default", "session", "thread", "execution")


async def test_agent_registration_rechecks_runtime_selection_and_locked_policy(registration_case, registration_agent, selection):
    case, target, body = registration_case
    service = case.service.registrations
    config = case.owner.registration_config
    config.get_tool_policy_resolver.return_value = ToolPolicyResolver(
        policy_defaults={"execution_enabled": False}, policy_rules={}, restrictions={},
    )
    with pytest.raises(PermissionError, match="无权"):
        await service.preview(body, target, agent=registration_agent)
    selection.apply_changes(agent_id="default", changes={"connections.manage": (True, False)})
    preview = await service.preview(body, target, agent=registration_agent)
    request = body.model_copy(update={"preview_id": preview.preview_id})
    selection.apply_changes(agent_id="default", changes={"connections.manage": (False, False)})
    config.get_tool_policy_resolver.return_value = ToolPolicyResolver(policy_defaults={}, policy_rules={}, restrictions={})
    with pytest.raises(PermissionError, match="无权"):
        await service.submit(request, target, agent=registration_agent)
    selection.apply_changes(agent_id="default", changes={"connections.manage": (True, True)})
    config.get_tool_policy_resolver.return_value = ToolPolicyResolver(
        policy_defaults={}, policy_rules={}, restrictions={"execution_disabled": ["group:extension:connections"]},
    )
    with pytest.raises(PermissionError, match="无权"):
        await service.submit(request, target, agent=registration_agent)
    config.get_tool_policy_resolver.return_value = ToolPolicyResolver(policy_defaults={}, policy_rules={}, restrictions={})
    config.resolve_agent_tool_policy.return_value.enabled_extension_names = set()
    with pytest.raises(PermissionError, match="无权"):
        await service.submit(request, target, agent=registration_agent)
    case.owner.publish_temporary.assert_not_awaited()
    config.save_source_edit.assert_not_called()
    with pytest.raises(LookupError, match="未能核实"):
        service.receipt(body.operation_id, target)


async def test_temporary_registration_revoked_during_catalog_preparation(registration_case, registration_agent, selection):
    case, target, body = registration_case
    service = case.service.registrations
    preview = await service.preview(body, target, agent=registration_agent)
    request = body.model_copy(update={"preview_id": preview.preview_id})
    publish = Mock()

    async def prepare(*args, **kwargs):
        selection.apply_changes(agent_id=registration_agent.agent_id, changes={"connections.manage": (False, False)})
        return publish, frozenset()

    case.owner._plugin_bindings = ()
    case.owner.prepare_config.side_effect = prepare
    case.owner.publish_temporary.side_effect = partial(McpCatalogOwner.publish_temporary, case.owner)
    with pytest.raises(PermissionError, match="无权"):
        await service.submit(request, target, agent=registration_agent)
    publish.assert_not_called()
    with pytest.raises(LookupError, match="未能核实"):
        service.receipt(body.operation_id, target)


async def test_agent_preview_rejects_identity_and_definition_changes(registration_case, registration_agent):
    case, target, body = registration_case
    service = case.service.registrations
    preview = await service.preview(body, target, agent=registration_agent)
    request = body.model_copy(update={"preview_id": preview.preview_id})
    for other in (None, *(registration_agent._replace(**{key: "other"}) for key in ("agent_id", "session_id", "thread_id", "execution_id"))):
        with pytest.raises(ConfigConflictError, match="重新预览"):
            await service.submit(request, target, agent=other)
    altered = request.model_copy(update={"definition": request.definition.model_copy(update={"enabled": True})})
    with pytest.raises(ConfigConflictError, match="重新预览"):
        await service.submit(altered, target, agent=registration_agent)
    case.owner.publish_temporary.assert_not_awaited()
    assert await service.submit(request, target, agent=registration_agent) == preview
    with pytest.raises(ConfigConflictError, match="已绑定"):
        await service.submit(request, target, agent=registration_agent._replace(execution_id="later"))
    case.owner.publish_temporary.assert_awaited_once()


@pytest.mark.parametrize("state", ["active", "restart_required"])
async def test_agent_persistent_registration_lost_response_and_stale_baseline(registration_case, registration_agent, selection, state):
    case, target, body = registration_case
    service = case.service.registrations
    config = case.owner.registration_config
    config.get_source_document.return_value = document = Mock(
        jsonc='{"settings":{"workspace":{}}}', source_inherited={}, file_digest="file", layer_revision=1,
        layer_digest="layer", active_revision=1, active_digest="active",
    )
    config.preflight_source_snapshot = AsyncMock(return_value=Mock(revision="candidate"))
    case.owner.writing_registration.side_effect = nullcontext
    entered, release = asyncio.Event(), asyncio.Event()

    async def save(**kwargs):
        entered.set()
        await release.wait()
        return Mock(edit=Mock(state="active"))

    config.save_source_edit = AsyncMock(side_effect=AssertionError("预检失效不得提交"))
    body = body.model_copy(update={"persistent": True})
    with pytest.raises(PermissionError, match="持久服务"):
        await service.preview(body, target, agent=registration_agent)
    registration_agent = registration_agent._replace(settings=True)
    with pytest.raises(PermissionError, match="无权"):
        await service.preview(body, target, agent=registration_agent)
    config.resolve_agent_tool_policy.return_value.enabled_extension_names = {
        "connections.manage", "read_settings", "preview_settings", "apply_settings",
    }
    preview = await service.preview(body, target, agent=registration_agent)
    request = body.model_copy(update={"preview_id": preview.preview_id})
    document.file_digest = "external-change"
    with pytest.raises(ConfigConflictError, match="重新预览"):
        await service.submit(request, target, agent=registration_agent)
    config.save_source_edit.assert_not_awaited()
    preview = await service.preview(body, target, agent=registration_agent)
    request = body.model_copy(update={"preview_id": preview.preview_id})
    async def revoke_during_preflight(**kwargs):
        selection.apply_changes(agent_id=registration_agent.agent_id, changes={"connections.manage": (False, False)})
        return Mock(revision="candidate")

    config.preflight_source_snapshot.side_effect = revoke_during_preflight
    with pytest.raises(PermissionError, match="无权"):
        await service.submit(request, target, agent=registration_agent)
    config.save_source_edit.assert_not_awaited()
    config.preflight_source_snapshot.side_effect = None
    selection.apply_changes(agent_id=registration_agent.agent_id, changes={"connections.manage": (True, True)})
    if state == "restart_required":
        config.save_source_edit.side_effect = None
        config.save_source_edit.return_value = Mock(edit=Mock(state=state))
        with pytest.raises(RegistrationNotActive, match=state):
            await service.submit(request, target, agent=registration_agent)
        config.save_source_edit.assert_awaited_once()
        with pytest.raises(LookupError, match="未能核实"):
            service.receipt(body.operation_id, target)
        case.owner.publish_temporary.assert_not_awaited()
        return
    config.save_source_edit.side_effect = save
    pending = asyncio.create_task(service.submit(request, target, agent=registration_agent))
    await asyncio.wait_for(entered.wait(), timeout=5)
    pending.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert service.receipt(body.operation_id, target) == preview == await service.submit(request, target, agent=registration_agent)
    config.save_source_edit.assert_awaited_once()
    assert config.save_source_edit.await_args.kwargs["request"].idempotency_key == f"mcp-registration:{body.operation_id}"
    assert config.save_source_edit.await_args.kwargs["expected_candidate_digest"] == "candidate"
