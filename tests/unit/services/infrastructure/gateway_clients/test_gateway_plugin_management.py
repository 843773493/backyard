from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.protocol.http_operations import lookup_operation
from app.schemas.gateway.plugin_installation import (
    FrozenPluginInstallArtifact,
    InstallPluginRequest,
    PluginInstallOperationDTO,
    PluginInstallOperationRequest,
    PluginInventoryResultDTO,
    PluginSourceStatusDTO,
    RuntimePluginCatalog,
)
from app.schemas.gateway.service_plugin import (
    PluginBinding,
    PluginRuntimeStatusDTO,
    PluginSlotStatusDTO,
    PluginTarget,
    PluginUninstallRequest,
    PluginUninstallResultDTO,
    RestartPluginRequest,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.gateway_client_common import GatewayRequests
from app.services.infrastructure.gateway_plugin_management import (
    GatewayPluginManagementClient,
    PluginOperationUnknown,
)

GATEWAY_ID = "gateway_11111111111111111111111111111111"
OPERATION_ID = "operation-123"
PACKAGE_ID = "example.plugin"
VERSION = "1.2.3"
INSTALLATION_ID = "sha256:" + "a" * 64 + ":0"


@pytest.fixture
def requests() -> AsyncMock:
    return AsyncMock(spec=GatewayRequests)


def _response(request_id: str, model: type, data: object) -> httpx.Response:
    return httpx.Response(200, headers={"X-Request-ID": request_id}, content=APIResponse[model](
        data=data, request_id=request_id,
    ).model_dump_json(), request=httpx.Request("POST", "http://gateway.test"))


@pytest.mark.anyio
async def test_inventory_and_status_keep_exact_target(requests: AsyncMock) -> None:
    target = PluginTarget(gateway_id=GATEWAY_ID)
    inventory = PluginInventoryResultDTO(gateway_id=GATEWAY_ID,
        packages=[], sources=PluginSourceStatusDTO(configured=True, message="ok", entries=[]),
        runtime_catalog=RuntimePluginCatalog(items=[], errors=[]),
    )
    status = PluginRuntimeStatusDTO(plugins=[], configured_bindings=[], workspace_configurations=[])

    async def answer(call, path, *, json_body, request_id, **kwargs):
        expected = target.model_dump(exclude_none=True)
        if path.endswith("/inventory"):
            expected["compatible_only"] = False
        assert json_body == expected
        selected = inventory if path.endswith("/inventory") else status
        result_type = PluginInventoryResultDTO if selected is inventory else PluginRuntimeStatusDTO
        return _response(request_id, result_type, selected), request_id

    requests.request.side_effect = answer
    token = set_current_request_id("plugin-management-read")
    try:
        client = GatewayPluginManagementClient(requests)
        assert await client.inventory(target) == inventory
        assert await client.status(target) == status
    finally:
        reset_current_request_id(token)
    assert [call.args[1] for call in requests.request.await_args_list] == [
        "/api/gateway/service-plugins/inventory", "/api/gateway/service-plugins/status",
    ]


@pytest.mark.anyio
async def test_install_and_receipt_use_same_operation_identity(requests: AsyncMock) -> None:
    request = InstallPluginRequest(gateway_id=GATEWAY_ID, operation_id=OPERATION_ID,
                                   runtime_digest="sha256:" + "b" * 64)
    artifact = FrozenPluginInstallArtifact(source_kind="local_zip", package_id=PACKAGE_ID,
        package_version=VERSION, digest="sha256:" + "b" * 64)
    operation = PluginInstallOperationDTO(gateway_id=GATEWAY_ID, operation_id=OPERATION_ID,
        status="running", artifact=artifact)

    async def answer(call, path, *, json_body, request_id, **kwargs):
        assert json_body["operation_id"] == OPERATION_ID
        return _response(request_id, PluginInstallOperationDTO, operation), request_id

    requests.request.side_effect = answer
    token = set_current_request_id("plugin-management-install")
    try:
        client = GatewayPluginManagementClient(requests)
        assert await client.install(request) == operation
        assert await client.installation(PluginInstallOperationRequest(gateway_id=GATEWAY_ID,
                                                                        operation_id=OPERATION_ID)) == operation
    finally:
        reset_current_request_id(token)
    assert requests.request.await_count == 2
    call, path = requests.request.await_args_list[1].args
    assert lookup_operation(call.method, path)[1] == "receipt"


@pytest.mark.anyio
async def test_restart_requires_correlated_operation_and_instance(requests: AsyncMock) -> None:
    request = RestartPluginRequest(gateway_id=GATEWAY_ID, package_id=PACKAGE_ID, package_version=VERSION,
        plugin_id="worker", revision="revision-8", expected_instance_id="instance-old", operation_id=OPERATION_ID)
    binding = PluginBinding(package_id=PACKAGE_ID, package_version=VERSION, plugin_id="worker",
                            enabled=True, workspace_id=None)
    slot = PluginSlotStatusDTO(gateway_id=GATEWAY_ID, binding=binding, instance_scope="gateway",
        revision="revision-9", state="ready", declarative=False, operation_id=OPERATION_ID)

    async def answer(call, path, *, json_body, request_id, **kwargs):
        assert json_body["expected_instance_id"] == "instance-old"
        return _response(request_id, PluginSlotStatusDTO, slot), request_id

    requests.request.side_effect = answer
    token = set_current_request_id("plugin-management-restart")
    try:
        assert await GatewayPluginManagementClient(requests).restart(request) == slot
    finally:
        reset_current_request_id(token)


@pytest.mark.anyio
async def test_restart_mismatched_operation_receipt_is_rejected(requests: AsyncMock) -> None:
    request = RestartPluginRequest(gateway_id=GATEWAY_ID, package_id=PACKAGE_ID, package_version=VERSION,
        plugin_id="worker", revision="revision-8", expected_instance_id="instance-old", operation_id=OPERATION_ID)
    slot = PluginSlotStatusDTO(gateway_id=GATEWAY_ID,
        binding=PluginBinding(package_id=PACKAGE_ID, package_version=VERSION, plugin_id="worker", enabled=True),
        instance_scope="gateway", revision="revision-9", state="ready", declarative=False,
        operation_id="another-operation")

    async def answer(call, path, *, json_body, request_id, **kwargs):
        return _response(request_id, PluginSlotStatusDTO, slot), request_id

    requests.request.side_effect = answer
    with pytest.raises(PluginOperationUnknown, match="原 Gateway、实例或操作") as raised:
        await GatewayPluginManagementClient(requests).restart(request)
    assert raised.value.operation_id == OPERATION_ID
    assert requests.request.await_count == 1


@pytest.mark.anyio
async def test_uninstall_freezes_installation_and_echoes_operation(requests: AsyncMock) -> None:
    request = PluginUninstallRequest(gateway_id=GATEWAY_ID, package_id=PACKAGE_ID, package_version=VERSION,
        installation_id=INSTALLATION_ID, operation_id=OPERATION_ID)
    receipt = PluginUninstallResultDTO(gateway_id=GATEWAY_ID, operation_id=OPERATION_ID,
        package_id=PACKAGE_ID, package_version=VERSION, uninstalled=True)

    async def answer(call, path, *, json_body, request_id, **kwargs):
        assert json_body["installation_id"] == INSTALLATION_ID
        assert json_body["operation_id"] == OPERATION_ID
        return _response(request_id, PluginUninstallResultDTO, receipt), request_id

    requests.request.side_effect = answer
    token = set_current_request_id("plugin-management-uninstall")
    try:
        assert await GatewayPluginManagementClient(requests).uninstall(request) == receipt
    finally:
        reset_current_request_id(token)


@pytest.mark.anyio
async def test_uninstall_preflight_is_a_read_and_returns_no_operation_receipt(requests: AsyncMock) -> None:
    request = PluginUninstallRequest(gateway_id=GATEWAY_ID, package_id=PACKAGE_ID, package_version=VERSION,
        installation_id=INSTALLATION_ID, operation_id=OPERATION_ID)

    async def answer(call, path, *, json_body, request_id, **kwargs):
        assert lookup_operation(call.method, path)[1] == "read"
        assert path == "/api/gateway/service-plugins/uninstall/preflight"
        assert json_body["installation_id"] == INSTALLATION_ID
        assert json_body["operation_id"] == OPERATION_ID
        response = httpx.Response(200, headers={"X-Request-ID": request_id}, content=APIResponse[None](
            data=None, request_id=request_id,
        ).model_dump_json(), request=httpx.Request("POST", "http://gateway.test"))
        return response, request_id

    requests.request.side_effect = answer
    token = set_current_request_id("plugin-management-uninstall-preflight")
    try:
        assert await GatewayPluginManagementClient(requests).preflight_uninstall(request) is None
    finally:
        reset_current_request_id(token)
    requests.request.assert_awaited_once()


@pytest.mark.anyio
async def test_write_timeout_is_unknown_and_never_retried(requests: AsyncMock) -> None:
    request = PluginUninstallRequest(gateway_id=GATEWAY_ID, package_id=PACKAGE_ID, package_version=VERSION,
        installation_id=INSTALLATION_ID, operation_id=OPERATION_ID)
    requests.request.side_effect = TimeoutError("response lost")
    with pytest.raises(PluginOperationUnknown) as error:
        await GatewayPluginManagementClient(requests).uninstall(request)
    assert error.value.operation_id == OPERATION_ID
    assert error.value.gateway_id == GATEWAY_ID
    assert "不会自动重发" in str(error.value)
    assert requests.request.await_count == 1
