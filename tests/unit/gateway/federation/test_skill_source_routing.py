"""真实 owner、凭据和 replay store 配合内存 channel 的 Skill 路由边界。"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import httpx
import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from fastapi import Response
from pydantic import ValidationError

from app.gateway.config import GatewayUserDataConfig
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation import FEDERATION_PROTOCOL_VERSION, RemoteGatewayConnection
from app.gateway.federation.channel import ChannelHandshake, FederationChannelSession
from app.gateway.federation.identity import FederationPeerIdentity
from app.gateway.federation.policy import FederationPolicyStore
from app.gateway.federation.ports import FederationSpoke
from app.gateway.federation.protocol import METHOD_DISCOVERY, METHOD_SKILL_SOURCES
from app.gateway.federation.rpc import FederationRpcService
from app.gateway.federation.skill_sources import (
    GatewaySkillSourcePort,
    GatewayUserSkillLink,
    relay_gateway_skill_sources,
)
from app.gateway.federation.store import (
    FederationControlStore,
    federation_control_database,
)
from app.gateway.federation.workspace_port import (
    WorkspaceSessionMainPort,
)
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.routes.skill_sources import _snapshot_response
from app.gateway.runtime.skill_sources import (
    GatewaySkillPublicationsClosed,
    GatewaySkillSourceOwner,
)
from app.gateway.user_data import GatewayUserData
from app.protocol.federation import (
    FEDERATION_AUTHORIZATION_REVOKED,
    FEDERATION_CAPABILITY_DENIED,
    FEDERATION_GRANT_REPLAY,
    FEDERATION_MALFORMED_FRAME,
    FEDERATION_TARGET_AMBIGUOUS,
    FEDERATION_UNKNOWN_PEER,
    FederationError,
)
from app.schemas.gateway.management_targets import GatewayConnectionStateDTO
from app.schemas.gateway.skill_sources import (
    GatewaySkillPublicationDTO,
    GatewaySkillSourcesDTO,
    GatewaySkillSourcesMetadataDTO,
)

WORKSPACE_ID = "11111111-1111-4111-8111-111111111111"
HUB = "gateway_0123456789abcdef0123456789abcdef"
SPOKE = "gateway_fedcba9876543210fedcba9876543210"


class _Directory:
    def __init__(self) -> None:
        self.spokes = (FederationSpoke(SPOKE, "registered-b"),)

    def active_spokes(self) -> tuple[FederationSpoke, ...]:
        return self.spokes


class _UnusedTransport:
    async def send_text(self, message: str) -> None:
        raise AssertionError("单元测试不建立网络连接")

    async def receive_text(self) -> str | None:
        raise AssertionError("单元测试不建立网络连接")

    async def close(self, *, code: int, reason: str) -> None:
        pass


class _DirectChannel(FederationChannelSession):
    """只替换 transport，服务自身仍校验真实 channel/credential/epoch。"""

    remote_service: FederationRpcService
    remote_session: FederationChannelSession
    requests: list[dict[str, object]]
    receipt_drift: str | None = None
    after_response: Callable[[], None] | None = None

    async def request(self, *, method, request, timeout, deadline_at):
        assert method == METHOD_SKILL_SOURCES and timeout > 0
        self.requests.append(request)
        result = await self.remote_service.handle_request(
            method=method, request=request, session=self.remote_session, deadline_at=deadline_at,
        )
        if self.after_response is not None:
            self.after_response()
        if self.receipt_drift is not None:
            result[self.receipt_drift] = "another-owner"
        return result


@dataclass
class _Case:
    hub: FederationRpcService
    spoke: FederationRpcService
    directory: _Directory
    outbound: _DirectChannel
    inbound: FederationChannelSession
    registries: list[GatewayWorkspaceRegistry]

    def request(self, **updates: object) -> dict[str, object]:
        return {"gateway_id": SPOKE, "workspace_id": WORKSPACE_ID,
                "request_id": "skill-owner-request", "kind": "snapshot", **updates}


@pytest.fixture
async def skill_route_case(tmp_path: Path):
    directory = _Directory()
    client = httpx.AsyncClient(trust_env=False)
    services = []
    registries = []
    owners = []
    try:
        for gateway_id in (HUB, SPOKE):
            root = tmp_path / gateway_id
            skill = root / "skills/shared/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("正文 " + gateway_id)
            owner = GatewaySkillSourceOwner(gateway_id=gateway_id, skills_root=root / "skills")
            owner._publish()
            owners.append(owner)
            registry = GatewayWorkspaceRegistry(storage_path=root / "registry.json", gateway_id=gateway_id)
            registry.upsert(WorkspaceTarget(
                gateway_id=gateway_id, workspace_id=WORKSPACE_ID, name="shared", root_path=str(tmp_path / "workspace"),
                backend_url="http://unused.test",
                connection_kind="local", managed=False,
            ))
            registries.append(registry)
            services.append(FederationRpcService(
                gateway_id=gateway_id, policy_store=FederationPolicyStore(),
                control_store=FederationControlStore(database=federation_control_database(gateway_root=root)),
                signing_key=object(),
                session_main=WorkspaceSessionMainPort(http_client=client),
                credential_store=FederationCredentialStore(storage_path=root / "credentials.json"),
                spoke_directory=directory if gateway_id == HUB else None,
                gateway_skill_sources=GatewaySkillSourcePort(owner=owner, registry=registry),
            ))
        hub, spoke = services
        inbound_credential = spoke.credential_store.issue(connection_id="hub-a", peer_gateway_id=HUB, issued_via_ssh_pairing=True)
        hub.credential_store.put(replace(inbound_credential, connection_id="registered-b", issued_via_ssh_pairing=False))

        def channel(service, peer, connection_id, role):
            return _DirectChannel(
                transport=_UnusedTransport(),
                handshake=ChannelHandshake(
                    channel_instance_id="chan_" + role, channel_epoch=1,
                    local_gateway_id=service.gateway_id,
                    peer=FederationPeerIdentity(gateway_id=peer, connection_id=connection_id, public_key_pem="unused"),
                    credential_digest=hashlib.sha256(inbound_credential.token.encode()).hexdigest(),
                    local_role=role,
                ), handler=service.request_handler(),
            )

        outbound = channel(hub, SPOKE, "registered-b", "hub")
        inbound = channel(spoke, HUB, "hub-a", "spoke")
        outbound.remote_service, outbound.remote_session, outbound.requests = spoke, inbound, []
        await hub.adopt_outbound_channel(outbound)
        await spoke.register_channel(inbound)
        yield _Case(hub, spoke, directory, outbound, inbound, registries)
    finally:
        for service in services:
            await service.close_channels()
            service.control_store.close()
        for registry in registries:
            registry.close()
        for owner in owners:
            await owner.close()
        await client.aclose()


async def test_registered_direct_owner_returns_its_bytes_and_conditional_revision(skill_route_case):
    case = skill_route_case
    first = await relay_gateway_skill_sources(case.hub, case.request())
    assert first["status"] == 200 and first["gateway_id"] == SPOKE
    assert first["data"]["entries"][0]["content"] == "正文 " + SPOKE
    second = await relay_gateway_skill_sources(case.hub, case.request(if_none_match=first["etag"]))
    assert second["status"] == 304 and second["etag"] == first["etag"]
    assert case.outbound.requests[0]["nonce"] != case.outbound.requests[1]["nonce"]


@pytest.mark.parametrize("relay", [False, True])
async def test_metadata_projects_published_owner_without_body_or_source_mutation(skill_route_case, relay):
    case = skill_route_case
    owner = case.spoke.gateway_skill_sources.owner
    original = owner.snapshot(workspace_id=WORKSPACE_ID)
    result = await (relay_gateway_skill_sources(case.hub, case.request(kind="metadata")) if relay
                    else case.spoke.gateway_skill_sources.execute(case.request(kind="metadata")))
    assert result["status"] == 200
    metadata = GatewaySkillSourcesMetadataDTO.model_validate(result["data"])
    data = metadata.model_dump(mode="json")
    assert data == {**original.model_dump(mode="json", exclude={"plugins", "user_gateway_id", "user_binding_cursor"}), "entries": [{
        key: value for key, value in entry.model_dump(mode="json").items()
        if key in {"name", "display_uri", "available", "error_code", "layer", "priority", "plugin"}
    } for entry in original.entries]}
    assert owner.snapshot(workspace_id=WORKSPACE_ID) == original
    assert all("正文" not in str(entry) and "content" not in entry for entry in data["entries"])
    rejected = await case.spoke.gateway_skill_sources.execute(case.request(kind="metadata", workspace_id="outside"))
    assert rejected["status"] == 403 and "data" not in rejected


@pytest.mark.parametrize("uri", [
    "/private-skills/demo/SKILL.md", r"C:\private-skills\demo\SKILL.md",
    r"\\server\private-skills\demo\SKILL.md", "file:///private-skills/demo/SKILL.md",
    "demo/SKILL.md", "", "backyard://workspace/ws/resources/session",
    "backyard://workspace/ws/resources/skills/demo",
    "backyard://workspace/ws/resources/skills/demo/examples/SKILL.md",
    "backyard://workspace/ws/resources/files/root/SKILL.md",
])
async def test_snapshot_response_rejects_non_skill_document_addresses(
    skill_route_case, uri: str, caplog: pytest.LogCaptureFixture,
):
    case = skill_route_case
    receipt = await relay_gateway_skill_sources(case.hub, case.request())
    snapshot = GatewaySkillSourcesDTO.model_validate(receipt["data"])
    payload = snapshot.model_dump(mode="json")
    payload["entries"][0]["display_uri"] = uri
    receipt["data"] = payload
    with pytest.raises(ValidationError) as rejected:
        _snapshot_response(receipt, Response(), "skill-owner-request")
    assert rejected.value.errors(include_input=False)[0]["loc"] == ("entries", 0, "display_uri")
    assert "input_value=" not in str(rejected.value)
    if uri:
        assert uri not in str(rejected.value)
    assert any(record.args == (uri,) for record in caplog.records)
    # 失败的转发回执不改 owner 已发布的版本或下一次读取。
    recovered = await relay_gateway_skill_sources(case.hub, case.request())
    assert GatewaySkillSourcesDTO.model_validate(recovered["data"]) == snapshot
    response = _snapshot_response(recovered, Response(), "skill-owner-request")
    assert not isinstance(response, Response)
    assert response.data == GatewaySkillSourcesDTO.model_validate(recovered["data"])
    assert response.request_id == "skill-owner-request"


async def test_publication_notice_uses_same_authenticated_direct_owner_and_deadline(skill_route_case):
    case = skill_route_case
    first = await relay_gateway_skill_sources(case.hub, case.request(kind="publication", publication={}))
    assert first["status"] == 200
    notice = GatewaySkillPublicationDTO.model_validate(first["data"])
    assert notice.gateway_id == SPOKE and notice.workspace_id == WORKSPACE_ID
    assert notice.changed and notice.gap
    snapshot = await relay_gateway_skill_sources(case.hub, case.request())
    assert GatewaySkillSourcesDTO.model_validate(snapshot["data"]).revision == notice.revision
    assert "entries" not in notice.model_dump() and "content" not in notice.model_dump()
    heartbeat = await relay_gateway_skill_sources(case.hub, case.request(kind="publication",
        publication={"after_cursor": notice.cursor, "wait_ms": 1}))
    assert heartbeat["data"] == {**notice.model_dump(), "changed": False, "gap": False}
    with pytest.raises(TimeoutError):
        await relay_gateway_skill_sources(case.hub, case.request(kind="publication",
            publication={"after_cursor": notice.cursor, "wait_ms": 4000}), deadline_at=time.time() + 0.02)
    case.spoke.gateway_skill_sources.owner.stop_publication_waits()
    stopped = await relay_gateway_skill_sources(case.hub, case.request(kind="publication",
        publication={"after_cursor": notice.cursor, "wait_ms": 4000}))
    assert stopped == {"status": 503, "detail": "Gateway 已停止等待 Skill 发布",
                       "gateway_id": SPOKE, "workspace_id": WORKSPACE_ID,
                       "request_id": case.request()["request_id"]}
    assert (await relay_gateway_skill_sources(case.hub, case.request()))["status"] == 200


@pytest.mark.parametrize("failure", ["unknown", "duplicate", "connection", "credential"])
async def test_relay_rejects_untrusted_or_changed_connection_before_disclosure(skill_route_case, failure):
    case = skill_route_case
    expected = FEDERATION_UNKNOWN_PEER
    if failure == "unknown":
        case.directory.spokes = ()
    elif failure == "duplicate":
        case.directory.spokes *= 2
    elif failure == "connection":
        case.directory.spokes = (FederationSpoke(SPOKE, "different-connection"),)
    elif failure == "credential":
        case.hub.credential_store.issue(connection_id="registered-b", peer_gateway_id=HUB)
        expected = FEDERATION_AUTHORIZATION_REVOKED
    with pytest.raises(FederationError) as caught:
        await relay_gateway_skill_sources(case.hub, case.request())
    assert caught.value.code == expected
    assert case.outbound.requests == []


@pytest.mark.parametrize("field", ["gateway_id", "workspace_id", "request_id"])
async def test_relay_rejects_receipt_identity_drift(skill_route_case, field):
    case = skill_route_case
    case.outbound.receipt_drift = field
    with pytest.raises(FederationError) as caught:
        await relay_gateway_skill_sources(case.hub, case.request())
    assert caught.value.code == FEDERATION_MALFORMED_FRAME


@pytest.mark.parametrize("failure", ["connection", "credential"])
async def test_relay_rechecks_current_connection_after_owner_reply(skill_route_case, failure):
    case = skill_route_case

    def change_authority() -> None:
        if failure == "connection":
            case.directory.spokes = (FederationSpoke(SPOKE, "replacement-connection"),)
        elif failure == "credential":
            case.hub.credential_store.issue(connection_id="registered-b", peer_gateway_id=HUB)

    case.outbound.after_response = change_authority
    with pytest.raises(FederationError) as caught:
        await relay_gateway_skill_sources(case.hub, case.request())
    assert caught.value.code == (FEDERATION_UNKNOWN_PEER if failure == "connection" else FEDERATION_AUTHORIZATION_REVOKED)
    assert len(case.outbound.requests) == 1


async def test_spoke_rejects_transit_replay_and_outside_workspace_audience(skill_route_case):
    case = skill_route_case
    outside = await case.spoke.gateway_skill_sources.execute(case.request(workspace_id="outside-workspace"))
    assert outside["status"] == 403 and "data" not in outside
    envelope = case.request(origin_gateway_id=HUB, nonce="one-use-only")
    first = await case.spoke.handle_request(
        method=METHOD_SKILL_SOURCES, request=envelope, session=case.inbound, deadline_at=time.time() + 5,
    )
    assert first["status"] == 200
    with pytest.raises(FederationError) as replay:
        await case.spoke.handle_request(
            method=METHOD_SKILL_SOURCES, request=envelope, session=case.inbound, deadline_at=time.time() + 5,
        )
    assert replay.value.code == FEDERATION_GRANT_REPLAY
    with pytest.raises(FederationError) as transit:
        await case.spoke.handle_request(
            method=METHOD_SKILL_SOURCES, request={**envelope, "origin_gateway_id": "third-gateway"},
            session=case.inbound, deadline_at=time.time() + 5,
        )
    assert transit.value.code == FEDERATION_UNKNOWN_PEER
    with pytest.raises(FederationError) as reversed_channel:
        await case.hub.handle_request(
            method=METHOD_SKILL_SOURCES, request=envelope, session=case.outbound, deadline_at=time.time() + 5,
        )
    assert reversed_channel.value.code == FEDERATION_CAPABILITY_DENIED


async def test_skill_navigation_consumes_original_federation_deadline(skill_route_case, monkeypatch):
    case = skill_route_case
    uri = f"backyard://gateway/{SPOKE}/resources/skills/shared/SKILL.md"
    owner = case.spoke.gateway_skill_sources.owner
    original = owner._navigation._navigate_local
    seen = []

    def inspect_deadline(parsed, query, gateway_id, deadline, artifact_reader=None, pre_read_version=None):
        seen.append((query.timeout_ms, deadline - time.monotonic()))
        return original(parsed, query, gateway_id, deadline, artifact_reader, pre_read_version)

    monkeypatch.setattr(owner._navigation, "_navigate_local", inspect_deadline)
    result = await relay_gateway_skill_sources(case.hub, case.request(kind="navigation",
        navigation={"uri": uri, "operation": "read", "timeout_ms": 1234}), deadline_at=time.time() + 0.5)
    assert result["status"] == 200 and result["data"]["content"] == "正文 " + SPOKE
    query_timeout, remaining = seen.pop()
    assert query_timeout == 1234 and 0 < remaining <= 0.5


@pytest.fixture
async def two_entry_case(skill_route_case):
    case = skill_route_case
    other_gateway = "gateway_" + "3" * 32
    credential = case.spoke.credential_store.issue(connection_id="hub-c", peer_gateway_id=other_gateway, issued_via_ssh_pairing=True)
    other = FederationChannelSession(
        transport=_UnusedTransport(), handler=case.spoke.request_handler(),
        handshake=replace(case.inbound.handshake,
            channel_instance_id="chan_other_entry",
            peer=FederationPeerIdentity(gateway_id=other_gateway, connection_id="hub-c", public_key_pem="unused"),
            credential_digest=hashlib.sha256(credential.token.encode()).hexdigest()),
    )
    await case.spoke.register_channel(other)
    return case, other_gateway, other


@pytest.mark.parametrize("change", ["close", "replace", "revoke"])
async def test_two_entries_keep_direct_reads_and_lifecycles_independent(two_entry_case, change):
    case, other_gateway, other = two_entry_case
    assert not case.inbound.closed and not other.closed
    # 多入口不影响直达本机的读；只有未明确中继的协作查询存在歧义。
    assert (await relay_gateway_skill_sources(case.hub, case.request()))["status"] == 200
    with pytest.raises(FederationError) as ambiguous:
        _ = case.spoke.hub_channel
    assert ambiguous.value.code == FEDERATION_TARGET_AMBIGUOUS
    if change == "close":
        await case.inbound.close()
        assert case.spoke.hub_channel is other
        case.spoke.unregister_channel(case.inbound.channel_instance_id)
        assert case.spoke.hub_channel is other
    elif change == "replace":
        replacement = FederationChannelSession(
            transport=_UnusedTransport(), handler=case.spoke.request_handler(),
            handshake=replace(case.inbound.handshake, channel_instance_id="chan_replacement", channel_epoch=2),
        )
        await case.spoke.register_channel(replacement)
        assert case.inbound.closed
    else:
        case.spoke.credential_store.issue(connection_id="hub-a", peer_gateway_id=HUB, issued_via_ssh_pairing=True)
    with pytest.raises(FederationError) as stale:
        await case.spoke.handle_request(method=METHOD_SKILL_SOURCES,
            request=case.request(origin_gateway_id=HUB, nonce="stale-entry"),
            session=case.inbound, deadline_at=time.time() + 5)
    assert stale.value.code == FEDERATION_AUTHORIZATION_REVOKED
    result = await case.spoke.handle_request(method=METHOD_SKILL_SOURCES,
        request=case.request(origin_gateway_id=other_gateway, nonce="surviving-entry"),
        session=other, deadline_at=time.time() + 5)
    assert result["status"] == 200 and not other.closed


async def test_qualified_discovery_uses_named_entry_even_when_target_also_manages_peers(two_entry_case, monkeypatch):
    case, _, other = two_entry_case
    case.spoke.spoke_directory = case.directory
    target = {"gateway_id": HUB, "workspace_id": WORKSPACE_ID, "session_id": "session", "thread_id": "thread", "main_thread_id": "thread"}
    requests = []

    async def reply(*, method, request, timeout, deadline_at):
        assert method == METHOD_DISCOVERY and timeout > 0
        requests.append(request)
        return target

    monkeypatch.setattr(case.inbound, "request", reply)
    token = set_current_request_id("named-entry-discovery")
    try:
        result = await case.spoke.resolve_session_target(session_id="session", gateway_id=HUB, workspace_id=WORKSPACE_ID)
    finally:
        reset_current_request_id(token)
    assert result == target and len(requests) == 1
    assert requests[0]["gateway_id"] == HUB and not other.closed


@pytest.fixture
async def personal_skill_route(skill_route_case, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "home"))
    case = skill_route_case
    registry, peer_registry = case.registries
    peer_registry.remove((SPOKE, WORKSPACE_ID))
    assert not peer_registry.targets()
    connection = RemoteGatewayConnection(
        connection_id="registered-b", name="B", host="example.test", port=22, username="user",
        private_key_path=None, ssh_config_host=None, remote_gateway_port=8014,
        remote_gateway_id=SPOKE, protocol_version=FEDERATION_PROTOCOL_VERSION, source_owner="manual",
    )
    registry.upsert_remote_gateway(connection)
    registry.upsert_remote_gateway(replace(connection, connection_id="other", host="other.test"))
    case.directory.spokes += (FederationSpoke(SPOKE, "other"),)
    registry.publish_connection_state(connection.connection_id, GatewayConnectionStateDTO(
        generation=registry.connection_generation(connection.connection_id), status="connected", actions=[], attempt=0,
    ))
    config = GatewayUserDataConfig.model_validate({
        "shared_source": {"gateway_id": SPOKE, "connection_id": connection.connection_id},
    })
    user_data = GatewayUserData(registry, config)
    port = case.hub.gateway_skill_sources
    port.user_skills = GatewayUserSkillLink(port.owner, case.hub, user_data)
    try:
        yield case, user_data, config
    finally:
        await port.user_skills.close()
        user_data.close()


async def test_personal_files_need_no_peer_workspace_and_only_event_wait_reads_upstream(personal_skill_route):
    case, _, _ = personal_skill_route
    port = case.hub.gateway_skill_sources
    peer = case.spoke.gateway_skill_sources.owner
    peer.bind_user_skills(gateway_id=None, generation="disabled")
    snapshot, duplicate = await asyncio.gather(*(
        port.execute(case.request(gateway_id=HUB, request_id=f"read-{index}")) for index in range(2)
    ))
    assert snapshot["data"] == duplicate["data"]
    assert snapshot["data"]["entries"][0]["content"] == "正文 " + SPOKE
    assert not peer.snapshot(workspace_id=WORKSPACE_ID).entries
    await port.execute(case.request(gateway_id=HUB, kind="metadata"))
    wait = case.request(gateway_id=HUB, kind="publication")
    manual = await port.execute({**wait, "publication": {
        "after_cursor": snapshot["data"]["user_binding_cursor"], "binding_only": True, "wait_ms": 1,
    }})
    assert not manual["data"]["changed"]
    assert [item["kind"] for item in case.outbound.requests] == ["user_snapshot"]
    initial = await port.execute({**wait, "publication": {}})
    query = {"after_cursor": initial["data"]["cursor"], "wait_ms": 20}
    notices = await asyncio.gather(*(port.execute({**wait, "publication": query}) for _ in range(2)))
    assert all(not item["data"]["changed"] for item in notices)
    assert all("workspace_id" not in item for item in case.outbound.requests)
    assert [item["kind"] for item in case.outbound.requests] == ["user_snapshot", "user_publication", "user_publication"]


async def test_personal_files_drop_late_read_after_switch_and_reject_revoked_cache(personal_skill_route):
    case, selection, config = personal_skill_route
    port = case.hub.gateway_skill_sources
    request = case.request(gateway_id=HUB)
    await port.execute(request)

    def switch() -> None:
        selection.apply(GatewayUserDataConfig())
        assert port.owner.snapshot(workspace_id=WORKSPACE_ID).entries[0].content == "正文 " + HUB
        selection.apply(config)

    case.outbound.after_response = switch
    with pytest.raises(GatewaySkillPublicationsClosed):
        await port.execute(request)
    assert not port.owner.snapshot(workspace_id=WORKSPACE_ID).entries
    case.outbound.after_response = None
    await port.execute(request)
    case.hub.credential_store.issue(connection_id="registered-b", peer_gateway_id=HUB)
    with pytest.raises(FederationError) as stale:
        await port.execute({**request, "kind": "metadata"})
    assert stale.value.code == FEDERATION_AUTHORIZATION_REVOKED
    assert not port.owner.snapshot(workspace_id=WORKSPACE_ID).entries


async def test_cached_user_skills_do_not_bypass_third_gateway_authorization(personal_skill_route):
    case, _, _ = personal_skill_route
    port = case.hub.gateway_skill_sources
    await port.execute(case.request(gateway_id=HUB))
    third = "gateway_" + "3" * 32
    credential = case.hub.credential_store.issue(connection_id="hub-c", peer_gateway_id=third, issued_via_ssh_pairing=True)
    incoming = FederationChannelSession(
        transport=_UnusedTransport(), handler=case.hub.request_handler(),
        handshake=replace(case.inbound.handshake, local_gateway_id=HUB, channel_instance_id="chan_c",
            peer=FederationPeerIdentity(gateway_id=third, connection_id="hub-c", public_key_pem="unused"),
            credential_digest=hashlib.sha256(credential.token.encode()).hexdigest()),
    )
    await case.hub.register_channel(incoming)
    with pytest.raises(FederationError) as denied:
        await case.hub.handle_request(method=METHOD_SKILL_SOURCES, session=incoming, deadline_at=time.time() + 5,
            request=case.request(gateway_id=HUB, origin_gateway_id=third, nonce="untrusted-c"))
    assert denied.value.code == FEDERATION_AUTHORIZATION_REVOKED
    assert len(case.outbound.requests) == 1
    assert port.owner.snapshot(workspace_id=WORKSPACE_ID).entries[0].content == "正文 " + SPOKE


async def test_recreated_registration_reuses_content_revision_but_never_a_conditional_response(personal_skill_route):
    case, _, _ = personal_skill_route
    port = case.hub.gateway_skill_sources
    request = case.request(gateway_id=HUB)
    first = await port.execute(request)
    conditional = {**request, "if_none_match": first["etag"]}
    assert (await port.execute(conditional))["status"] == 304
    registry = case.registries[0]
    route = registry.connection_for_gateway(SPOKE, connection_id="registered-b")
    registry.remove_remote_gateway(route.connection_id)
    unavailable = await port.execute(conditional)
    assert unavailable["status"] == 200 and not unavailable["data"]["available"]
    assert unavailable["data"]["user_gateway_id"] == SPOKE and not unavailable["data"]["entries"]
    registry.upsert_remote_gateway(route)
    registry.publish_connection_state(route.connection_id, GatewayConnectionStateDTO(
        generation=registry.connection_generation(route.connection_id), status="connected", actions=[], attempt=0,
    ))
    current = await port.execute(conditional)
    assert current["status"] == 200 and current["etag"] != first["etag"]
    assert current["data"]["user_binding_cursor"] != first["data"]["user_binding_cursor"]
    assert current["data"]["revision"] == first["data"]["revision"]
