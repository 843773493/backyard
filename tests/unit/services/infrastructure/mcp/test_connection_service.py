"""连接操作指纹包含当前 MCP 配置及精确私有 header 引用。"""

from __future__ import annotations

import asyncio
import time
from contextlib import aclosing
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from unittest.mock import Mock

import pytest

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
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore


@dataclass
class ConnectionCase:
    service: McpConnectionService
    owner: Mock
    operations: Mock
    server: McpServerConfig
    operation: McpConnectionOperationDTO


@pytest.fixture
def connection_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ConnectionCase:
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
    service = McpConnectionService(owner=owner, store=state, workspace_id="workspace")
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

    async def publish(server_id, server):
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
