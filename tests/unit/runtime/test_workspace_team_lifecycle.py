"""团队实例退出与切换的所有权。"""

import asyncio
from pathlib import Path
from threading import RLock
from types import SimpleNamespace

import pytest

from app.schemas.gateway.service_plugin import PluginBinding, RestartPluginRequest
from app.services.infrastructure.config.state import ConfigConflictError
from app.workspace_team_lifecycle import WorkspaceTeamLifecycle


@pytest.fixture
def failed_team_start(monkeypatch):
    binding = PluginBinding(package_id="backyard.team", package_version="1.0.0", plugin_id="team", enabled=True)
    owner = WorkspaceTeamLifecycle(binding, RLock())
    release_entered = asyncio.Event()
    release_allowed = asyncio.Event()
    trace = []

    async def start(_notify):
        raise RuntimeError("团队注册后初始化失败")

    async def stop():
        trace.append("releasing")
        release_entered.set()
        await release_allowed.wait()
        trace.append("released")

    async def unexpected(*_args):
        pytest.fail("退出中的 Workspace 启动了新的团队转换")

    instance = SimpleNamespace(
        fanout=SimpleNamespace(start=start),
        stop=stop, close_admission=unexpected, revoke_admission=lambda: None,
    )
    monkeypatch.setattr("app.workspace_team_lifecycle.verified_workspace_plugin_entrypoint", lambda _: Path("entry.py"))
    owner.wire(lambda *_: (instance, unexpected), unexpected, unexpected)
    return owner, binding, release_entered, release_allowed, trace


@pytest.mark.asyncio
async def test_close_waits_for_previous_instance_when_new_transition_never_runs(failed_team_start):
    owner, binding, release_entered, release_allowed, trace = failed_team_start
    startup = owner.start(lambda: None)
    assert startup is not None

    async def allow_release():
        await asyncio.sleep(0)
        assert trace == ["releasing"]
        release_allowed.set()

    try:
        await asyncio.wait_for(release_entered.wait(), timeout=2)
        owner.publish(binding.model_copy(update={"enabled": False}))
        release = asyncio.create_task(allow_release())
        await owner.stop()
        await release
    finally:
        release_allowed.set()
        await asyncio.gather(startup, return_exceptions=True)
    assert trace == ["releasing", "released"]
    assert owner.instance is None


@pytest.fixture
def invalid_team_artifact(monkeypatch):
    binding = PluginBinding(package_id="backyard.team", package_version="1.0.0", plugin_id="team", enabled=True)
    owner = WorkspaceTeamLifecycle(binding, RLock())

    def verify(_binding):
        raise ValueError("制品校验失败")

    def unexpected(*_args):
        pytest.fail("制品校验失败时不应装配团队")

    monkeypatch.setattr("app.workspace_team_lifecycle.verified_workspace_plugin_entrypoint", verify)
    owner.wire(unexpected, unexpected, unexpected)
    return owner


@pytest.mark.asyncio
async def test_failed_recovery_keeps_original_receipt_and_rejects_new_request_for_old_attempt(invalid_team_artifact):
    owner = invalid_team_artifact
    revision, commit_revision = "same-content", 5
    gateway_id = "gateway_a"
    failed = asyncio.Event()

    def on_change():
        if owner.status()[0] == "failed":
            failed.set()

    startup = owner.start(on_change)
    assert startup is not None
    await startup
    first = owner.slot(gateway_id, revision, commit_revision)
    assert first.state == "failed" and first.workspace_instance_id is None
    assert first.workspace_attempt_id is not None
    request = RestartPluginRequest(
        gateway_id=gateway_id, package_id=first.binding.package_id, plugin_id=first.binding.plugin_id,
        package_version=first.binding.package_version, revision=revision,
        workspace_config_revision=str(commit_revision), workspace_attempt_id=first.workspace_attempt_id,
        operation_id="retry-first-attempt",
    )
    try:
        failed.clear()
        accepted = owner.recover(request, revision, commit_revision)
        assert accepted.state == "starting" and accepted.workspace_attempt_id != first.workspace_attempt_id
        await asyncio.wait_for(failed.wait(), timeout=2)
        second = owner.slot(gateway_id, revision, commit_revision)
        assert second.state == "failed" and second.workspace_attempt_id == accepted.workspace_attempt_id
        assert owner.recover(request, revision, commit_revision) == accepted
        stale = request.model_copy(update={"operation_id": "different-operation"})
        with pytest.raises(ConfigConflictError, match="失败尝试已变化"):
            owner.recover(stale, revision, commit_revision)
        assert owner.slot(gateway_id, revision, commit_revision) == second
        current = stale.model_copy(update={"workspace_attempt_id": second.workspace_attempt_id})
        next_attempt = owner.recover(current, revision, commit_revision)
        assert next_attempt.state == "starting" and next_attempt.workspace_attempt_id != second.workspace_attempt_id
    finally:
        await owner.stop()
