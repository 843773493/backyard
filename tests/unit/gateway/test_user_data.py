"""生效偏好与原连接目录共同决定个人资源绑定。"""

from contextlib import closing
from dataclasses import replace

import pytest
from fastapi import FastAPI, Request

from app.core.gateway_credentials import get_gateway_local_token
from app.gateway.auth import GatewayAuthContext
from app.gateway.config import GatewayUserDataConfig, GatewayUserDataSource
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.control.gateway_state.user_data_writes import (
    UserDataWrite,
    UserDataWrites,
)
from app.gateway.control.user_data import GatewayUserDataManagement, UserDataRequest
from app.gateway.federation import FEDERATION_PROTOCOL_VERSION, RemoteGatewayConnection
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes.workspaces import management_directory
from app.gateway.runtime.user_files import GatewayUserFiles
from app.gateway.user_data import (
    GatewayUserData,
    UserDataDisabled,
    UserDataUnavailable,
    validate_user_data_source,
)
from app.schemas.gateway.management_targets import (
    GatewayConnectionStateDTO,
    GatewayUserDataResourceDTO,
)
from app.schemas.gateway.user_data import GatewayUserDataImportConfirmRequest
from app.services.infrastructure.agent_memory.store import AgentMemoryStore


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "home"))
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json", gateway_id="gateway_" + "a" * 32)
    try:
        yield registry
    finally:
        registry.close()


@pytest.fixture
def source(registry):
    source = GatewayUserData(registry, GatewayUserDataConfig())
    try:
        yield source
    finally:
        source.close()


@pytest.fixture
def remote(registry):
    connection = RemoteGatewayConnection(
        connection_id="rgw_b1", name="B", host="example.test", port=22, username="user",
        private_key_path=None, ssh_config_host=None, remote_gateway_port=8014,
        remote_gateway_id="gateway_" + "b" * 32, protocol_version=FEDERATION_PROTOCOL_VERSION,
        source_owner="manual",
    )
    registry.upsert_remote_gateway(connection)
    _publish_connection(registry, connection, "connected")
    return connection


def _publish_connection(registry, connection, status):
    connection_id = connection.connection_id
    registry.publish_connection_state(connection_id, GatewayConnectionStateDTO(
        generation=registry.connection_generation(connection_id), status=status, actions=[], attempt=0,
    ))


def test_effective_binding_is_independent_of_category_and_does_not_revive_on_rollback(registry, source, remote):
    ready = GatewayUserDataResourceDTO(enabled=True, state="ready", readable=True, writable=False, reason=None)
    local = source.resolve("memory")
    assert local.gateway_id == registry.gateway_id and local.connection_id is None
    assert source.publish("memory", local, ready)
    original_skill = source.resolve("skills")
    changes = []
    release = source.subscribe("memory", lambda: changes.append(source.resolve("skills")))
    source.apply(GatewayUserDataConfig.model_validate({"memory": {"enabled": False}}))
    with pytest.raises(UserDataDisabled):
        source.resolve("memory")
    assert not source.publish("memory", local, ready)
    assert changes == [original_skill]
    source.apply(GatewayUserDataConfig())
    assert source.resolve("memory") != local
    assert source.resolve("skills") == original_skill
    selected = GatewayUserDataConfig(shared_source=GatewayUserDataSource(gateway_id=remote.remote_gateway_id))
    source.apply(selected)
    first = source.resolve("memory")
    assert first.connection_id == remote.connection_id
    assert source.publish("memory", first, ready)
    source.apply(selected)
    assert len(changes) == 3
    assert changes[-1] == source.resolve("skills") != original_skill
    assert source.status(management_directory(registry)).memory == ready
    release()
    source.apply(GatewayUserDataConfig())
    source.apply(selected)
    assert not source.publish("memory", first, ready)
    assert len(changes) == 3
    assert source.status(management_directory(registry)).memory.state == "pending"


def test_implicit_route_is_not_chosen_by_connectivity_and_never_fails_over(registry, source, remote):
    selection = GatewayUserDataSource(gateway_id=remote.remote_gateway_id)
    source.apply(GatewayUserDataConfig(shared_source=selection))
    before = source.resolve("skills")
    other = replace(remote, connection_id="rgw_b2", host="b2.test")
    registry.upsert_remote_gateway(other)
    with pytest.raises(UserDataUnavailable, match="唯一"):
        source.resolve("skills")
    with pytest.raises(ValueError, match="唯一"):
        validate_user_data_source(registry, selection)
    explicit = selection.model_copy(update={"connection_id": remote.connection_id})
    validate_user_data_source(registry, explicit)
    source.apply(GatewayUserDataConfig(shared_source=explicit))
    current = source.resolve("skills")
    assert current != before
    _publish_connection(registry, other, "connected")
    assert source.resolve("skills") == current
    _publish_connection(registry, remote, "offline")
    with pytest.raises(UserDataUnavailable):
        source.resolve("skills")
    assert source.status(management_directory(registry)).skills.state == "unavailable"
    _publish_connection(registry, remote, "connected")
    assert source.resolve("skills") != current
    for gateway_id in (None, registry.gateway_id, "gateway_" + "c" * 32):
        with pytest.raises(ValueError):
            validate_user_data_source(registry, GatewayUserDataSource(gateway_id=gateway_id, connection_id=remote.connection_id))
    registry.remove_remote_gateway(remote.connection_id)
    with pytest.raises(UserDataUnavailable):
        source.resolve("skills")
    registry.upsert_remote_gateway(remote)
    _publish_connection(registry, remote, "connected")
    assert source.resolve("skills") != current
    source.apply(GatewayUserDataConfig())
    assert source.resolve("skills").gateway_id == registry.gateway_id


@pytest.fixture
def management(registry, source, tmp_path):
    app = FastAPI()
    app.state.registry = registry
    with (
        GatewayStateStore(path=tmp_path / "operations.sqlite") as state,
        closing(AgentMemoryStore.personal(tmp_path, registry.gateway_id)) as memory,
    ):
        app.state.user_data_management = GatewayUserDataManagement(
            registry.gateway_id, source, memory, GatewayUserFiles(tmp_path, registry.gateway_id), UserDataWrites(state),
        )
        request = Request({"type": "http", "app": app, "headers": [(b"x-local-token", get_gateway_local_token().encode())]})
        yield UserDataRequest(request, GatewayAuthContext(kind="local"))


@pytest.mark.asyncio
async def test_rebuilt_connection_never_acquires_a_route_for_unknown_import(management, registry, remote, monkeypatch):
    operation = "import_pending"
    original = UserDataWrite("memory", remote.remote_gateway_id, remote.connection_id,
                             registry.connection_registration_id(remote.connection_id), "revision")
    assert management.owner.writes.begin(management.actor, operation, original)
    registry.remove_remote_gateway(remote.connection_id)
    registry.upsert_remote_gateway(remote)
    _publish_connection(registry, remote, "connected")
    assert registry.connection_registration_id(remote.connection_id) != original.registration_id

    def unexpected_route(*args, **kwargs):
        pytest.fail("不能拿新登记核验旧回执")

    monkeypatch.setattr(registry, "acquire_remote_gateway_reference", unexpected_route)
    assert (await management.receipt(operation)).state == "unknown"
    duplicate = GatewayUserDataImportConfirmRequest(operation_id=operation, preview_token="old", replace=False)
    assert (await management.confirm(duplicate)).state == "unknown"
    assert management.owner.writes.lookup(management.actor, operation) == original


def test_explicit_read_does_not_override_unavailable_observation(source, registry):
    binding = source.resolve("skills")
    source.publish_file_access("skills", binding, writable=True)
    assert source.file_writable("skills")
    unavailable = GatewayUserDataResourceDTO(enabled=True, state="unavailable", readable=False, writable=False, reason="失效")
    source.publish("skills", binding, unavailable)
    source.publish_file_access("skills", binding, writable=True)
    assert source.status(management_directory(registry)).skills == unavailable
