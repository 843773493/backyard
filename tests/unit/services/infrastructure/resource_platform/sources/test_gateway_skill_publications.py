"""真实认证路由与文件 owner 配合 ASGI transport，验证发布通知及唯一快照消费链路。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from fastapi import FastAPI

import app.services.infrastructure.resource_platform.sources.gateway_skill_sources as gateway_sources
from app.core.gateway_credentials import get_gateway_local_token
from app.core.trace_middleware import TraceMiddleware
from app.gateway.federation.skill_sources import GatewaySkillSourcePort
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.routes.skill_sources import router
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.schemas.gateway.skill_sources import (
    GatewaySkillPublicationDTO,
    GatewaySkillPublicationRequest,
)
from app.services.infrastructure.gateway_client_common import (
    GatewayRequests,
    GatewayTransportConnection,
)
from app.services.infrastructure.resource_platform.observation.resource_observation_channel import (
    ResourceObservationChannel,
)
from app.services.infrastructure.resource_platform.observation.source_update_policy import (
    SourceUpdatePolicy,
)
from app.services.infrastructure.resource_platform.sources.gateway_skill_sources import (
    GatewaySkillSources,
)

GATEWAY = "gateway_0123456789abcdef0123456789abcdef"
WORKSPACE = "11111111-1111-4111-8111-111111111111"
BASE = f"/api/gateway/skill-source-connections/{GATEWAY}/workspaces/{WORKSPACE}"


@dataclass
class PublicationCase:
    owner: GatewaySkillSourceOwner
    source: GatewaySkillSources
    skill: Path
    client: httpx.AsyncClient
    registry: GatewayWorkspaceRegistry
    requests: list[httpx.Request] = field(default_factory=list)
    notification_failures: int = 0
    change_after_initial_fetch: bool = False
    corrupt_notification: str | None = None

    @property
    def snapshot_requests(self) -> list[httpx.Request]:
        return [request for request in self.requests if request.method == "GET"]


async def _until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.fixture
async def publication_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "gateway-home"))
    skill = tmp_path / "gateway-home/skills/demo/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("已发布的初版\n")
    owner = GatewaySkillSourceOwner(gateway_id=GATEWAY, skills_root=skill.parent.parent)
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json", gateway_id=GATEWAY)
    registry.upsert(WorkspaceTarget(
        gateway_id=GATEWAY, workspace_id=WORKSPACE, name="test", root_path=str(tmp_path / "workspace"),
        backend_url="http://unused.test", connection_kind="local", managed=False,
    ))
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.include_router(router)
    app.state.skill_source_owner, app.state.registry = owner, registry
    app.state.skill_source_port = GatewaySkillSourcePort(owner=owner, registry=registry)
    await owner.start()
    token = get_gateway_local_token()
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://gateway.test", headers={"X-Local-Token": token})
    source = GatewaySkillSources(
        workspace_id=WORKSPACE, requests=GatewayRequests(
            GatewayTransportConnection(gateway_url="http://gateway.test", timeout_seconds=1), client, lambda: token,
        ), observation_channel=ResourceObservationChannel(),
        update_policy=getattr(request, "param", SourceUpdatePolicy()),
    )
    case = PublicationCase(owner, source, skill, client, registry)

    async def send(request: httpx.Request) -> httpx.Response:
        case.requests.append(request)
        if request.method == "POST" and case.notification_failures:
            case.notification_failures -= 1
            raise httpx.ConnectError("测试通知断线", request=request)
        response = await transport.handle_async_request(request)
        await response.aread()
        if request.method == "POST" and case.corrupt_notification is not None:
            payload = response.json()
            headers = dict(response.headers)
            if case.corrupt_notification == "header":
                headers.pop("x-request-id")
            elif case.corrupt_notification == "envelope":
                payload["request_id"] = "wrong-response-identity"
            else:
                values = {"gateway_id": "another-owner", "workspace_id": "another-workspace", "cursor": "invalid",
                          "changed": False, "gap": True}
                payload["data"][case.corrupt_notification] = values[case.corrupt_notification]
                if case.corrupt_notification == "gap":
                    payload["data"]["changed"] = False
            # 只替换传输回执；真实 owner 发布和认证步骤已执行。
            return httpx.Response(200, json=payload, headers={key: value for key, value in headers.items() if key != "content-length"})
        if request.method == "GET" and case.change_after_initial_fetch:
            case.change_after_initial_fetch = False
            old_revision = owner.snapshot(workspace_id=WORKSPACE).revision
            skill.write_text("获取与订阅之间发布的新版\n")
            await _until(lambda: owner.snapshot(workspace_id=WORKSPACE).revision != old_revision)
        return response

    source._state(GATEWAY).client = httpx.AsyncClient(transport=httpx.MockTransport(send))
    identity = set_current_request_id("publication-binding")
    try:
        yield case
    finally:
        await source.close()
        await client.aclose()
        await owner.close()
        registry.close()
        reset_current_request_id(identity)


async def test_notification_is_authenticated_lightweight_and_follows_publication(publication_case):
    case = publication_case
    for headers in ({}, {"X-Local-Token": "wrong"}):
        request = httpx.Request("POST", "http://gateway.test" + BASE + "/publications/wait", headers=headers, json={})
        assert (await case.client.send(request)).status_code == 401
    outside = BASE.replace(WORKSPACE, "outside-workspace")
    assert (await case.client.post(outside + "/publications/wait", json={})).status_code == 403
    first = await case.client.post(BASE + "/publications/wait", json={})
    assert first.status_code == 200
    assert first.headers["X-Request-ID"] == first.json()["request_id"]
    notice = first.json()["data"]
    assert set(notice) == {"gateway_id", "workspace_id", "cursor", "revision", "available", "changed", "gap"}
    assert notice["changed"] and notice["gap"] and notice["available"]
    assert notice["revision"] == (await case.client.get(BASE)).json()["data"]["revision"]
    case.owner._publish()  # 同一已接受版本重复发布不能制造新位置。
    heartbeat = await case.client.post(BASE + "/publications/wait", json={"after_cursor": notice["cursor"], "wait_ms": 1})
    assert heartbeat.json()["data"] == {**notice, "changed": False, "gap": False}
    case.skill.write_text("真实文件观察触发的新版\n")
    changed = await case.client.post(BASE + "/publications/wait", json={"after_cursor": notice["cursor"]})
    assert changed.status_code == 200
    latest = changed.json()["data"]
    assert latest["changed"] and not latest["gap"] and latest["revision"] != notice["revision"]
    snapshot = (await case.client.get(BASE)).json()["data"]
    assert snapshot["revision"] == latest["revision"]
    assert snapshot["entries"][0]["content"] == case.skill.read_text()
    assert str(case.skill) not in changed.text and "正文" not in changed.text


async def test_event_observation_closes_fetch_subscribe_window_without_periodic_snapshot(publication_case):
    case = publication_case
    case.change_after_initial_fetch = True
    await case.source.ensure_bound(GATEWAY)
    assert case.source.snapshot(gateway_id=GATEWAY).entries[0].content == "已发布的初版\n"
    await _until(lambda: case.source.snapshot(gateway_id=GATEWAY).entries[0].content == "获取与订阅之间发布的新版\n")
    assert len(case.snapshot_requests) == 2
    # 跨过多个真实通知保活，正文接口不应被每轮保活重新获取。
    await _until(lambda: len([r for r in case.requests if r.method == "POST"]) >= 4)
    assert len(case.snapshot_requests) == 2
    await case.source.close()
    assert case.source._state(GATEWAY).task is None


async def test_stopping_publication_waits_is_explicit_and_keeps_snapshot_available(
    publication_case: PublicationCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = publication_case
    path = BASE + "/publications/wait"
    notice = (await case.client.post(path, json={})).json()["data"]
    snapshot = (await case.client.get(BASE)).json()["data"]
    initial_wait = case.owner.wait_for_publication
    both_entered = asyncio.Event()
    entries = 0

    async def observe_wait(query: GatewaySkillPublicationRequest, *, workspace_id: str) -> GatewaySkillPublicationDTO:
        nonlocal entries
        entries += 1
        if entries == 2:
            both_entered.set()
        return await initial_wait(query, workspace_id=workspace_id)

    monkeypatch.setattr(case.owner, "wait_for_publication", observe_wait)
    body = {"after_cursor": notice["cursor"], "wait_ms": 4000}
    async with asyncio.TaskGroup() as group:
        first = group.create_task(case.client.post(path, json=body))
        second = group.create_task(case.client.post(path, json=body))
        await asyncio.wait_for(both_entered.wait(), 2)
        assert not first.done() and not second.done()
        case.owner.stop_publication_waits()
        await asyncio.wait_for(asyncio.gather(first, second), 1)
    for reply in (first.result(), second.result(), await case.client.post(path, json={})):
        assert reply.status_code == 503
        assert reply.json()["detail"] == "Gateway 已停止等待 Skill 发布"
        assert reply.headers["X-Request-ID"]
    assert (await case.client.get(BASE)).json()["data"] == snapshot


async def test_notification_disconnect_blocks_dispatch_and_reconciles_on_reconnect(publication_case):
    case = publication_case
    case.notification_failures = 1
    await case.source.ensure_bound(GATEWAY)
    retained = case.source.snapshot(gateway_id=GATEWAY)
    await _until(lambda: case.source._state(GATEWAY).error == "ConnectError")
    with pytest.raises(RuntimeError, match="ConnectError"):
        case.source.snapshot(gateway_id=GATEWAY)
    assert case.source._state(GATEWAY).snapshot is retained
    case.skill.write_text("断线期间的新正文\n")
    await _until(lambda: case.source._state(GATEWAY).error is None)
    assert case.source.snapshot(gateway_id=GATEWAY).entries[0].content == "断线期间的新正文\n"
    assert len(case.snapshot_requests) == 2


@pytest.mark.parametrize("failure", ["header", "envelope", "gateway_id", "workspace_id", "cursor", "changed", "gap"])
async def test_invalid_notification_never_accepts_another_owner_or_silently_switches_to_poll(publication_case, failure):
    case = publication_case
    case.corrupt_notification = failure
    await case.source.ensure_bound(GATEWAY)
    retained = case.source.snapshot(gateway_id=GATEWAY)
    await _until(lambda: case.source._state(GATEWAY).error is not None)
    assert case.source._state(GATEWAY).snapshot is retained
    assert len(case.snapshot_requests) == 1
    with pytest.raises(RuntimeError, match="ValueError|ValidationError"):
        case.source.snapshot(gateway_id=GATEWAY)


async def test_old_cursor_gap_and_restarted_owner_reconcile_current_publication(publication_case):
    case = publication_case
    first = await case.owner.wait_for_publication(GatewaySkillPublicationRequest(), workspace_id=WORKSPACE)
    for text in ("中间版\n", "最终版\n"):
        previous = case.owner.snapshot(workspace_id=WORKSPACE).revision
        case.skill.write_text(text)
        await _until(lambda previous=previous: case.owner.snapshot(workspace_id=WORKSPACE).revision != previous)
    latest = await case.owner.wait_for_publication(GatewaySkillPublicationRequest(after_cursor=first.cursor), workspace_id=WORKSPACE)
    assert latest.gap and latest.changed
    retained = await case.client.get(BASE)
    assert retained.json()["data"]["revision"] == latest.revision
    await case.owner.close()
    restarted = GatewaySkillSourceOwner(gateway_id=GATEWAY, skills_root=case.skill.parent.parent)
    try:
        await restarted.start()
        after_restart = await restarted.wait_for_publication(GatewaySkillPublicationRequest(after_cursor=latest.cursor), workspace_id=WORKSPACE)
        assert after_restart.changed and after_restart.gap
        assert after_restart.revision == latest.revision and after_restart.cursor != latest.cursor
    finally:
        await restarted.close()


@pytest.mark.parametrize("publication_case", [SourceUpdatePolicy(mode="manual")], indirect=True)
async def test_manual_mode_has_one_initial_fetch_and_only_explicit_reconciliation(publication_case):
    case = publication_case
    await case.source.ensure_bound(GATEWAY)
    await case.source.ensure_bound(GATEWAY)
    old = case.source.snapshot(gateway_id=GATEWAY)
    case.skill.write_text("只在显式对账后接受\n")
    await _until(lambda: case.owner.snapshot(workspace_id=WORKSPACE).revision != old.revision)
    assert case.source.snapshot(gateway_id=GATEWAY) is old
    assert len(case.requests) == 1 and case.source._state(GATEWAY).task is None
    await case.source.reconcile(gateway_id=GATEWAY)
    assert case.source.snapshot(gateway_id=GATEWAY).entries[0].content == case.skill.read_text()
    assert len(case.requests) == 2 and all(r.method == "GET" for r in case.requests)


@pytest.mark.parametrize("publication_case", [SourceUpdatePolicy(mode="poll", poll_interval="1h")], indirect=True)
async def test_poll_mode_uses_configured_interval_and_same_snapshot_endpoint(publication_case, monkeypatch):
    case = publication_case
    original_sleep = asyncio.sleep
    release = asyncio.Event()
    intervals: list[float] = []

    async def controlled_sleep(delay: float) -> None:
        if asyncio.current_task() is case.source._state(GATEWAY).task:
            intervals.append(delay)
            if len(intervals) == 1:
                await release.wait()
            else:
                await asyncio.Event().wait()
        else:
            await original_sleep(delay)

    monkeypatch.setattr(gateway_sources.asyncio, "sleep", controlled_sleep)
    await case.source.ensure_bound(GATEWAY)
    old = case.source.snapshot(gateway_id=GATEWAY)
    await _until(lambda: bool(intervals))
    case.skill.write_text("轮询接受的新正文\n")
    await _until(lambda: case.owner.snapshot(workspace_id=WORKSPACE).revision != old.revision)
    assert case.source.snapshot(gateway_id=GATEWAY) is old and len(case.requests) == 1
    release.set()
    await _until(lambda: len(intervals) == 2)
    assert intervals == [3600, 3600]
    assert case.source.snapshot(gateway_id=GATEWAY).entries[0].content == case.skill.read_text()
    assert len(case.requests) == 2 and all(r.url.path == BASE for r in case.requests)


@pytest.mark.parametrize("publication_case", [SourceUpdatePolicy(mode="event_poll", poll_interval="5m")], indirect=True)
async def test_explicit_event_poll_reconciles_on_deadline_without_source_event(publication_case, monkeypatch):
    case = publication_case
    clock = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(gateway_sources, "time", SimpleNamespace(monotonic=lambda: clock.value))
    await case.source.ensure_bound(GATEWAY)
    await _until(lambda: len(case.snapshot_requests) == 2)
    await _until(lambda: len([r for r in case.requests if r.method == "POST"]) >= 3)
    assert len(case.snapshot_requests) == 2
    clock.value += 301
    await _until(lambda: len(case.snapshot_requests) == 3)
    assert case.snapshot_requests[-1].headers["If-None-Match"] == '"' + case.source.snapshot(gateway_id=GATEWAY).revision + '"'


@pytest.mark.parametrize("bind_after_prepare", [False, True])
async def test_policy_candidate_rollback_then_manual_and_event_switch_share_accepted_owner(
    publication_case, bind_after_prepare: bool,
):
    case = publication_case
    aborted = LifetimeScope("aborted-policy")
    manual = LifetimeScope("manual-policy")
    event = LifetimeScope("event-policy")
    try:
        if not bind_after_prepare:
            await case.source.ensure_bound(GATEWAY)
        case.source.prepare_update_policy(SourceUpdatePolicy(mode="manual"), aborted)
        if bind_after_prepare:
            await case.source.ensure_bound(GATEWAY)
        await _until(lambda: len(case.snapshot_requests) == 2)
        state = case.source._state(GATEWAY)
        old_task, client = state.task, state.client
        accepted = case.source.snapshot(gateway_id=GATEWAY)
        await aborted.close()
        assert state.task is old_task and old_task is not None and not old_task.done()
        activate_manual = case.source.prepare_update_policy(SourceUpdatePolicy(mode="manual"), manual)
        assert state.task is old_task and case.source.snapshot(gateway_id=GATEWAY) is accepted
        activate_manual()
        await _until(old_task.done)
        assert state.task is None and state.client is client and state.bound
        case.skill.write_text("手动期间的新版本\n")
        await _until(lambda: case.owner.snapshot(workspace_id=WORKSPACE).revision != accepted.revision)
        assert case.source.snapshot(gateway_id=GATEWAY) is accepted
        count = len(case.snapshot_requests)
        case.source.prepare_update_policy(SourceUpdatePolicy(), event)()
        await manual.close()
        await _until(lambda: case.source.snapshot(gateway_id=GATEWAY).revision != accepted.revision)
        assert len(case.snapshot_requests) == count + 1
        assert state.client is client and case.source.snapshot(gateway_id=GATEWAY).entries[0].content == case.skill.read_text()
        await event.close()
        assert state.task is None
    finally:
        await aborted.close()
        await manual.close()
        await event.close()


@pytest.mark.parametrize("stage", ["notification", "snapshot"])
async def test_retired_generation_cannot_publish_late_transport_error(publication_case, monkeypatch, stage: str):
    case = publication_case
    entered, release = asyncio.Event(), asyncio.Event()
    manual = LifetimeScope("manual-after-late-response")

    async def wait_ignoring_cancel() -> None:
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # 模拟第三方传输已接收响应后不再响应取消；generation fence 仍必须阻止发布。
            await release.wait()

    if stage == "notification":
        async def late_notification(*_args, **_kwargs):
            await wait_ignoring_cancel()
            raise ValueError("退役通知的错误")

        monkeypatch.setattr(case.source, "_wait_for_publication", late_notification)
    else:
        client = case.source._state(GATEWAY).client
        get = client.get

        async def late_snapshot(*args, **kwargs):
            if "X-Request-ID" not in kwargs["headers"]:
                await wait_ignoring_cancel()
                return httpx.Response(401, request=httpx.Request("GET", "http://gateway.test" + BASE))
            return await get(*args, **kwargs)

        monkeypatch.setattr(client, "get", late_snapshot)
    try:
        await case.source.ensure_bound(GATEWAY)
        await asyncio.wait_for(entered.wait(), 2)
        state = case.source._state(GATEWAY)
        accepted, old_task, etag = state.snapshot, state.task, state.etag
        case.source.prepare_update_policy(SourceUpdatePolicy(mode="manual"), manual)()
        release.set()
        await _until(old_task.done)
        assert state.error is None and state.snapshot is accepted and state.etag == etag
        assert case.source.snapshot(gateway_id=GATEWAY) is accepted
    finally:
        release.set()
        await manual.close()


@pytest.mark.parametrize("publication_case", [
    SourceUpdatePolicy(mode="manual"), SourceUpdatePolicy(mode="poll", poll_interval="1h"),
    SourceUpdatePolicy(mode="event"),
], indirect=True)
async def test_user_binding_invalidation_is_independent_of_content_policy(publication_case, tmp_path: Path):
    case = publication_case
    remote = "gateway_" + "b" * 32
    path = tmp_path / "remote/skills/demo/SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("远端初版")
    owner = GatewaySkillSourceOwner(gateway_id=remote, skills_root=tmp_path / "remote/skills",
                                    update_policy=SourceUpdatePolicy(mode="manual"))
    async with owner.lifespan():
        case.owner.bind_user_skills(gateway_id=remote, generation="first")
        assert case.owner.accept_user_skills(owner.user_snapshot(), generation="first")
        await case.source.ensure_bound(GATEWAY)
        await _until(lambda: any(request.method == "POST" for request in case.requests))
        first = case.source.snapshot(gateway_id=GATEWAY)
        assert first.user_gateway_id == remote and first.user_binding_cursor
        assert first.entries == owner.user_snapshot().entries
        initial = await owner.wait_for_user_publication(GatewaySkillPublicationRequest())
        path.write_text("远端新版")
        query = GatewaySkillPublicationRequest(after_cursor=initial.cursor, wait_ms=1)
        assert not (await owner.wait_for_user_publication(query)).changed
        await owner.refresh()
        notice = await owner.wait_for_user_publication(query)
        assert notice.changed and not notice.gap and notice.revision == owner.user_snapshot().revision
        assert case.owner.accept_user_skills(owner.user_snapshot(), generation="first")
        assert case.owner.snapshot(workspace_id=WORKSPACE).user_binding_cursor == first.user_binding_cursor
        if case.source._generation.policy.uses_events:
            await _until(lambda: case.source.snapshot(gateway_id=GATEWAY).entries[0].content == "远端新版")
        else:
            # 跨一次控制通道保活；手动与周期消费者均不订阅远端内容。
            await _until(lambda: sum(r.method == "POST" for r in case.requests) >= 2)
            assert all(GatewaySkillPublicationRequest.model_validate_json(r.content).binding_only
                       for r in case.requests if r.method == "POST")
            assert len(case.snapshot_requests) == 1
            assert case.source.snapshot(gateway_id=GATEWAY) is first
        case.owner.bind_user_skills(gateway_id=remote, generation="revoked")
        assert not case.owner.accept_user_skills(owner.user_snapshot(), generation="first")
        state = case.source._state(GATEWAY)
        await _until(lambda: state.snapshot is not None and not state.snapshot.available)
        assert state.snapshot.user_binding_cursor != first.user_binding_cursor and not state.snapshot.entries
        case.owner.bind_user_skills(gateway_id=None, generation="disabled")
        await _until(lambda: state.snapshot.available and state.snapshot.user_gateway_id is None)
        assert not state.snapshot.entries
        case.owner.bind_user_skills(gateway_id=GATEWAY, generation="local")
        await _until(lambda: state.snapshot.user_gateway_id == GATEWAY)
        assert state.snapshot.entries == case.owner.user_snapshot().entries
        assert state.snapshot.entries[0].content == case.skill.read_text()


@pytest.mark.parametrize("publication_case", [SourceUpdatePolicy(mode="manual")], indirect=True)
async def test_manual_binding_reconnect_does_not_reload_content_when_authority_is_continuous(publication_case):
    case = publication_case
    case.owner.bind_user_skills(gateway_id=GATEWAY, generation="local")
    case.notification_failures = 1
    await case.source.ensure_bound(GATEWAY)
    first = case.source.snapshot(gateway_id=GATEWAY)
    state = case.source._state(GATEWAY)
    await _until(lambda: state.error == "binding-disconnected")
    with pytest.raises(RuntimeError, match="binding-disconnected"):
        case.source.snapshot(gateway_id=GATEWAY)
    case.skill.write_text("本机文件已发布但当前工作区未刷新")
    await _until(lambda: case.owner.user_snapshot().entries != first.entries)
    await _until(lambda: state.error is None)
    assert case.source.snapshot(gateway_id=GATEWAY) is first
    assert len(case.snapshot_requests) == 1
    await case.source.reconcile(gateway_id=GATEWAY)
    assert case.source.snapshot(gateway_id=GATEWAY).entries == case.owner.user_snapshot().entries


@pytest.fixture
async def manual_workspace(publication_case: PublicationCase, tmp_path: Path):
    workspace_id = "22222222-2222-4222-8222-222222222222"
    publication_case.registry.upsert(WorkspaceTarget(
        gateway_id=GATEWAY, workspace_id=workspace_id, name="manual", root_path=str(tmp_path / "manual"),
        backend_url="http://manual.test", connection_kind="local", managed=False,
    ))
    source = GatewaySkillSources(
        workspace_id=workspace_id, requests=GatewayRequests(
            GatewayTransportConnection(gateway_url="http://gateway.test", timeout_seconds=1), publication_case.client, get_gateway_local_token,
        ), observation_channel=ResourceObservationChannel(),
        update_policy=SourceUpdatePolicy(mode="manual"),
    )
    source._state(GATEWAY).client = httpx.AsyncClient(transport=httpx.MockTransport(publication_case.client.send))
    try:
        yield source
    finally:
        await source.close()


async def test_remote_event_wakes_once_and_never_advances_a_manual_binding(
    publication_case, manual_workspace: GatewaySkillSources, tmp_path: Path,
):
    case = publication_case
    root = tmp_path / "remote/skills"
    path = root / "demo/SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("旧版")
    remote = GatewaySkillSourceOwner(gateway_id="gateway_" + "b" * 32, skills_root=root,
                                     update_policy=SourceUpdatePolicy(mode="manual"))
    async with remote.lifespan():
        case.owner.bind_user_skills(gateway_id=remote.gateway_id, generation="remote")
        case.owner.accept_user_skills(remote.user_snapshot(), generation="remote")
        accepted = case.owner.snapshot(workspace_id=WORKSPACE)
        await asyncio.gather(case.source.ensure_bound(GATEWAY), manual_workspace.ensure_bound(GATEWAY))
        manual = manual_workspace.snapshot(gateway_id=GATEWAY)
        assert manual.entries == accepted.entries and manual.workspace_id != accepted.workspace_id
        first = await case.owner.wait_for_publication(GatewaySkillPublicationRequest(), workspace_id=WORKSPACE)
        path.write_text("新版")
        await remote.refresh()
        notice = await remote.wait_for_user_publication(GatewaySkillPublicationRequest())
        case.owner.notify_user_publication(notice, generation="remote")
        changed = await case.owner.wait_for_publication(
            GatewaySkillPublicationRequest(after_cursor=first.cursor, wait_ms=1), workspace_id=WORKSPACE,
        )
        assert changed.changed and changed.gap
        assert case.owner.snapshot(workspace_id=WORKSPACE) == accepted
        case.owner.accept_user_skills(remote.user_snapshot(), generation="remote")
        current = case.owner.snapshot(workspace_id=WORKSPACE)
        assert current.user_binding_cursor == accepted.user_binding_cursor
        assert current.entries[0].content == "新版"
        await _until(lambda: case.source._state(GATEWAY).snapshot == current)
        assert case.source.snapshot(gateway_id=GATEWAY) == current
        assert manual_workspace.snapshot(gateway_id=GATEWAY) is manual
        assert not (await case.owner.wait_for_publication(
            GatewaySkillPublicationRequest(after_cursor=changed.cursor, wait_ms=1), workspace_id=WORKSPACE,
        )).changed
        case.owner.invalidate_user_skills(generation="stale")
        assert case.owner.snapshot(workspace_id=WORKSPACE) == current
        case.owner.invalidate_user_skills(generation="remote")
        assert not case.owner.snapshot(workspace_id=WORKSPACE).available
        consumers = (case.source, manual_workspace)
        await _until(lambda: all(not source._state(GATEWAY).snapshot.available for source in consumers))
        for source in consumers:
            assert not source.snapshot(gateway_id=GATEWAY).entries
