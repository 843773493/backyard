"""工作区独立插件的首次唤醒、休眠与运行代次切换。"""

from __future__ import annotations

import asyncio
import hashlib
import time
from pathlib import Path

import psutil
import pytest

from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.runtime.service_plugins.runtime import GatewayPluginRuntime
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.secrets.vault import SecretVault
from app.schemas.gateway.service_plugin import PluginBinding
from tests.support.workspace_plugin_probe import _package


@pytest.mark.asyncio
async def test_workspace_binding_wakes_on_activity_and_sleeps_after_last_request(
    tmp_path: Path,
) -> None:
    gateway_id = "gateway_" + "a" * 32
    workspace_id = "12345678-1234-5678-1234-567812345678"
    packages = PluginPackageStore(tmp_path / "packages")
    archive = _package(tmp_path / "probe.zip", package_id="probe.tools")
    packages.install_zip(archive, hashlib.sha256(archive.read_bytes()).hexdigest(),
        expected_package_id="probe.tools", expected_package_version="1.0.0")
    skill_sources = GatewaySkillSourceOwner(gateway_id=gateway_id, skills_root=tmp_path / "skills")
    await skill_sources.start()
    runtime = GatewayPluginRuntime(home=tmp_path / "home", gateway_id=gateway_id, packages=packages,
        settings=lambda: {
            "logging": {"revision": "test-r1", "level": "INFO", "pretty": False},
            "observation": {
                    "revision": "test-r1",
                    "telemetry": {"enabled": False, "sample_ratio": 1, "sample_buffer_limit": 256},
                    "statistics": {"enabled": False, "collection_interval_ms": 5000},
            },
        },
        workspace_root=lambda _workspace_id: tmp_path,
        skill_sources=skill_sources, secret_vault=SecretVault(tmp_path / "secrets", gateway_id=gateway_id))
    binding = PluginBinding(package_id="probe.tools", plugin_id="probe", package_version="1.0.0",
        enabled=True, workspace_id=workspace_id)
    try:
        runtime.set_workspace_active(workspace_id, False)
        sleeping = await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)
        assert sleeping[0].state == "sleeping" and sleeping[0].instance is None
        assert runtime.slots[runtime.key(binding)].process is None

        runtime.set_workspace_active(workspace_id, True)
        active = await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)
        assert active[0].state == "ready" and active[0].instance is not None
        first_instance = active[0].instance.instance_id
        first_pid = active[0].instance.process_id

        extra = _package(tmp_path / "extra.zip", package_id="extra.tools")
        packages.install_zip(extra, hashlib.sha256(extra.read_bytes()).hexdigest(),
            expected_package_id="extra.tools", expected_package_version="1.0.0")
        unrelated = binding.model_copy(update={"package_id": "extra.tools"})
        both = await runtime.apply_scope([binding, unrelated], revision="r1", workspace_id=workspace_id)
        extra_pid = next(item.instance.process_id for item in both if item.binding == unrelated)
        runtime.set_workspace_active(workspace_id, False, retained=[binding])
        partial = await runtime.apply_scope([binding, unrelated], revision="r1", workspace_id=workspace_id)
        assert {item.binding.package_id: item.state for item in partial} == {
            "probe.tools": "ready", "extra.tools": "sleeping",
        }
        assert psutil.pid_exists(first_pid) and not psutil.pid_exists(extra_pid)
        runtime.set_workspace_active(workspace_id, True)
        resumed = await runtime.apply_scope([binding, unrelated], revision="r1", workspace_id=workspace_id)
        assert all(item.state == "ready" for item in resumed)
        assert next(item.instance.instance_id for item in resumed if item.binding == binding) == first_instance

        other_workspace = "22345678-1234-5678-1234-567812345678"
        other_binding = binding.model_copy(update={"workspace_id": other_workspace})
        runtime.set_workspace_active(other_workspace, True)
        other = await runtime.apply_scope([other_binding], revision="r1", workspace_id=other_workspace)
        assert other[0].state == "ready" and other[0].instance is not None
        assert other[0].instance.instance_id != first_instance
        assert runtime.key(other_binding) != runtime.key(binding)

        release_request = await runtime.hold_service_request(binding, first_instance)
        runtime.set_workspace_active(workspace_id, False)
        retained = await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)
        held = next(item for item in retained if item.binding == binding)
        assert held.state == "ready" and held.instance.instance_id == first_instance
        assert psutil.pid_exists(first_pid)

        runtime.set_workspace_active(workspace_id, True)
        resumed = await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)
        assert resumed[0].state == "ready" and resumed[0].instance.instance_id == first_instance
        runtime.set_workspace_active(workspace_id, False)
        await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)

        release_request()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and runtime.slots[runtime.key(binding)].state != "sleeping":
            await asyncio.sleep(0.05)
        asleep = runtime.slots[runtime.key(binding)]
        assert asleep.state == "sleeping" and asleep.receipt is None
        assert not psutil.pid_exists(first_pid)

        runtime.set_workspace_active(workspace_id, True)
        second = await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)
        assert second[0].state == "ready" and second[0].instance is not None
        assert second[0].instance.instance_id != first_instance
        assert second[0].attempt_id != active[0].attempt_id

        # 完整停机已接管回收时，最后一个请求释放不能再排一个独立休眠。
        release = await runtime.hold_service_request(binding, second[0].instance.instance_id)
        runtime.set_workspace_active(workspace_id, False)
        await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)
        runtime.begin_shutdown(time.monotonic() + 30)
        release()
        assert not any(task.get_name() == "plugin-idle-release-probe" for task in asyncio.all_tasks())
    finally:
        await runtime.close()
        await skill_sources.close()


@pytest.mark.asyncio
async def test_workspace_sleep_preserves_user_resources_and_reports_stop_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway_id = "gateway_" + "b" * 32
    workspace_id = "32345678-1234-5678-1234-567812345678"
    packages = PluginPackageStore(tmp_path / "packages")
    archive = _package(tmp_path / "probe.zip", package_id="probe.tools")
    packages.install_zip(archive, hashlib.sha256(archive.read_bytes()).hexdigest(),
        expected_package_id="probe.tools", expected_package_version="1.0.0")
    skill_sources = GatewaySkillSourceOwner(gateway_id=gateway_id, skills_root=tmp_path / "skills")
    await skill_sources.start()
    runtime = GatewayPluginRuntime(home=tmp_path / "home", gateway_id=gateway_id, packages=packages,
        settings=lambda: {
            "logging": {"revision": "test-r1", "level": "INFO", "pretty": False},
            "observation": {"revision": "test-r1", "telemetry": {"enabled": False, "sample_ratio": 1,
                "sample_buffer_limit": 256}, "statistics": {"enabled": False, "collection_interval_ms": 5000}},
        }, workspace_root=lambda _workspace_id: tmp_path, skill_sources=skill_sources,
        secret_vault=SecretVault(tmp_path / "secrets", gateway_id=gateway_id))
    binding = PluginBinding(package_id="probe.tools", plugin_id="probe", package_version="1.0.0",
        enabled=True, workspace_id=workspace_id)
    try:
        runtime.set_workspace_active(workspace_id, True)
        running = await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)
        instance = running[0].instance
        assert instance is not None

        release_request = await runtime.hold_service_request(binding, instance.instance_id)
        runtime.set_workspace_active(workspace_id, False)
        await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)
        runtime.set_workspace_active(workspace_id, True)
        release_request()
        assert not any(task.get_name() == "plugin-idle-release-probe" for task in asyncio.all_tasks())
        assert psutil.pid_exists(instance.process_id)

        async def busy(_slot):
            return True

        monkeypatch.setattr(runtime, "_has_user_resources", busy)
        runtime.set_workspace_active(workspace_id, False)
        retained = await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)
        assert retained[0].state == "ready" and retained[0].instance.instance_id == instance.instance_id
        assert psutil.pid_exists(instance.process_id)

        async def fail_stop(*_args, **_kwargs):
            raise RuntimeError("探针停止失败")

        monkeypatch.setattr(runtime, "_has_user_resources", lambda _slot: _false_async())
        monkeypatch.setattr(runtime, "_stop_for_sleep", fail_stop)
        failed = await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)
        assert failed[0].state == "failed"
        for active in (False, True):
            runtime.set_workspace_active(workspace_id, active)
            again = await runtime.apply_scope([binding], revision="r1", workspace_id=workspace_id)
            assert again[0] == failed[0]
        assert runtime.slots[runtime.key(binding)].process is not None
        assert psutil.pid_exists(instance.process_id)
    finally:
        await runtime.close()
        await skill_sources.close()


async def _false_async() -> bool:
    return False
