"""resource_platform bootstrap 固定装配与内置适配器的单元测试。"""

from __future__ import annotations

import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.core.workspace_identity import load_or_create_workspace_id
from app.services.infrastructure.events.event_channel_service import (
    EventChannelService,
)
from app.services.infrastructure.resource_platform.bootstrap import (
    bootstrap_resource_platform,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths


def test_bootstrap_assembles_platform_with_fixed_capabilities(tmp_path) -> None:
    """bootstrap 固定装配：scope、事件通道与 file 能力。"""
    platform = bootstrap_resource_platform(workspace_root=tmp_path)
    # 事件通道与 file registry 共用同一实例，不建第二套事件面。
    assert platform.observation_channel is platform.file_registry.observation_channel


@pytest.mark.asyncio
async def test_bootstrap_scope_close_releases_in_reverse_order(
    tmp_path,
    event_channel_service: EventChannelService,
) -> None:
    """进程根 scope 关闭时按登记逆序释放：registry -> watch。"""
    platform = bootstrap_resource_platform(
        workspace_root=tmp_path,
        event_service=event_channel_service,
    )
    watch_service = platform.file_watch_service
    registry = platform.file_registry
    subscription = event_channel_service.channel(
        "resource.state/workspace_resource_platform"
    ).subscribe(label="test")
    await platform.close()
    # 重复 close 幂等。
    await platform.process_root_scope.close()
    assert watch_service._watchers == {}
    assert registry._observation is None
    # 关闭后拒绝新登记。
    with pytest.raises(RuntimeError, match="不允许注册"):
        platform.process_root_scope.register(lambda: None)
    assert isinstance(platform.process_root_scope, LifetimeScope)
    deliveries = subscription.pending()
    assert [delivery.event.state for delivery in deliveries] == ["released"]


@pytest.mark.asyncio
async def test_bootstrap_close_publishes_release_failure(
    tmp_path,
    event_channel_service: EventChannelService,
) -> None:
    """释放失败保留原始错误，并由实际 owner 发布 release_failed。"""
    platform = bootstrap_resource_platform(
        workspace_root=tmp_path,
        event_service=event_channel_service,
    )
    subscription = event_channel_service.channel(
        "resource.state/workspace_resource_platform"
    ).subscribe(label="test")

    def fail_release() -> None:
        raise RuntimeError("release boom")

    platform.process_root_scope.register(fail_release, label="failing-resource")
    with pytest.raises(ExceptionGroup, match="LifetimeScope close"):
        await platform.close()
    deliveries = subscription.pending()
    assert [delivery.event.state for delivery in deliveries] == ["release_failed"]


@pytest.mark.asyncio
async def test_bootstrap_close_event_failure_is_explicit(
    tmp_path,
    event_channel_service: EventChannelService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """通知不可用不改变已释放事实，但 owner 必须显式抛出事件错误。"""
    platform = bootstrap_resource_platform(
        workspace_root=tmp_path,
        event_service=event_channel_service,
    )
    channel = event_channel_service.channel(
        "resource.state/workspace_resource_platform"
    )

    def fail_publish(_event) -> None:
        raise RuntimeError("event unavailable")

    monkeypatch.setattr(channel, "publish", fail_publish)
    with pytest.raises(RuntimeError, match="event unavailable"):
        await platform.close()
    assert platform.process_root_scope.snapshot().state == "closed"


@pytest.mark.asyncio
async def test_bootstrap_preserves_release_and_event_failure(
    tmp_path,
    event_channel_service: EventChannelService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform = bootstrap_resource_platform(
        workspace_root=tmp_path,
        event_service=event_channel_service,
    )
    release_error = OSError("resource still attached")
    event_error = RuntimeError("event unavailable")

    def fail_release() -> None:
        raise release_error

    def fail_publish(_event) -> None:
        raise event_error

    platform.process_root_scope.register(fail_release, label="failing-resource")
    channel = event_channel_service.channel(
        "resource.state/workspace_resource_platform"
    )
    monkeypatch.setattr(channel, "publish", fail_publish)
    with pytest.raises(ExceptionGroup) as captured:
        await platform.close()

    cleanup_group, notification_error = captured.value.exceptions
    assert isinstance(cleanup_group, ExceptionGroup)
    assert cleanup_group.exceptions[0].__cause__ is release_error
    assert notification_error is event_error
    assert platform.process_root_scope.state == "close_failed"
    assert platform.process_root_scope.snapshot().resource_count == 1


@pytest.mark.asyncio
async def test_private_sources_have_workspace_owner_without_gateway_transport(tmp_path) -> None:
    workspace_id = load_or_create_workspace_id(tmp_path)
    platform = bootstrap_resource_platform(workspace_root=tmp_path, workspace_id=workspace_id,
        file_paths=WorkspaceFilePaths(workspace=tmp_path, workspace_id=workspace_id, bindings=None))
    scope = LifetimeScope("workspace-config")
    try:
        assert platform.gateway_skill_sources is None
        assert platform.configured_skill_sources is not None
        activate = await platform.prepare_config({"resources": {"skill_sources": {
            "gateway_updates": {"mode": "event"}, "sources": [],
        }}}, scope)
        activate()
        assert platform.configured_skill_sources.owner_id == workspace_id
        assert platform.configured_skill_sources.entries() == ()
    finally:
        await scope.close()
        await platform.close()


@pytest.mark.asyncio
async def test_private_sources_require_explicit_workspace_owner(tmp_path) -> None:
    platform = bootstrap_resource_platform(workspace_root=tmp_path)
    scope = LifetimeScope("invalid-config")
    try:
        with pytest.raises(RuntimeError, match="精确 Workspace owner"):
            await platform.prepare_config({"resources": {"skill_sources": {
                "gateway_updates": {"mode": "event"}, "sources": [{
                    "id": "private", "name": "demo",
                    "fetch": {"protocol": "http", "url": "https://example.test/SKILL.md"},
                }],
            }}}, scope)
    finally:
        await scope.close()
        await platform.close()
