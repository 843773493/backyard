"""停止失败保留实际句柄，并独立报告已提交的绑定期望。"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import psutil
import pytest
from pydantic import JsonValue

from app.core.filesystem import atomic_write_private
from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.runtime.process_lifecycle import ManagedProcess
from app.gateway.runtime.service_plugins.runtime import (
    GatewayPluginRuntime,
    PluginSlot,
    _ProcessRecord,
    _StopWindow,
)
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.secrets.vault import SecretVault
from app.schemas.gateway.service_plugin import (
    PluginBinding,
    PluginInstanceStatus,
    PluginSlotStatusDTO,
    RestartPluginRequest,
    ServicePluginManifest,
)
from tests.support.plugin_package import native_plugin_target


def _restart(owner: GatewayPluginRuntime, binding: PluginBinding) -> RestartPluginRequest:
    slot = owner.slots[owner.key(binding)]
    return RestartPluginRequest(
        gateway_id=owner.gateway_id, package_id=binding.package_id, plugin_id=binding.plugin_id,
        package_version=binding.package_version, workspace_id=binding.workspace_id, revision=slot.revision,
        operation_id=f"restart-{slot.attempt_id}",
        expected_instance_id=slot.receipt.instance_id if slot.ready and slot.receipt else None,
        expected_attempt_id=slot.attempt_id if not slot.ready else None,
    )


@pytest.fixture
async def blocked_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[GatewayPluginRuntime, list[Mock], PluginBinding]]:
    packages = PluginPackageStore(tmp_path / "packages")
    for version in ("1.0.0", "2.0.0"):
        source = tmp_path / version
        source.mkdir()
        (source / "plugin.jsonc").write_text(json.dumps({
            "package_id": "stop.probe", "version": version, "name": "Stop probe",
            "target": native_plugin_target("python"),
            "plugins": [{"id": "probe", "name": "Probe", "instance_scope": "gateway",
                "runtime": "python", "entrypoint": ["entry.py"], "management_protocol_version": 1,
                "requires": [{"extension_point": "services", "version": 1},
                    {"extension_point": "configuration", "version": 1}],
                "contributes": {"configuration": {"type": "object", "additionalProperties": False}, "services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]}}],
        }))
        (source / "entry.py").write_text("# 本例只替换进程边界。\n")
        packages.install_directory(source)
    skills = GatewaySkillSourceOwner(gateway_id="gateway_" + "a" * 32, skills_root=tmp_path / "skills")
    await skills.start()
    owner = GatewayPluginRuntime(secret_vault=SecretVault(tmp_path / "secrets", gateway_id=skills.gateway_id), home=tmp_path / "home", gateway_id=skills.gateway_id,
        packages=packages, settings=dict, workspace_root=lambda _: tmp_path, skill_sources=skills)
    await owner.client.aclose()
    processes: list[Mock] = []

    def shutdown(request: httpx.Request) -> httpx.Response:
        slot, = (slot for slot in owner.slots.values() if slot.receipt is not None
            and slot.base_url is not None and slot.base_url + "/internal/plugin/shutdown" == str(request.url))
        assert slot.receipt is not None
        return httpx.Response(200, json={"accepted": True, "instance_id": slot.receipt.instance_id,
            "process_id": slot.receipt.process_id})

    owner.client = httpx.AsyncClient(transport=httpx.MockTransport(shutdown))

    async def start(_key, slot: PluginSlot, *, parameters) -> None:
        assert parameters == slot.parameters
        assert slot.declaration is not None
        process = Mock(spec=ManagedProcess)
        process.close_failure = None
        process.is_alive.return_value = True
        process.release_if_exited.return_value = False
        processes.append(process)
        slot.process, slot.process_version = process, slot.binding.package_version
        slot.base_url, slot.token, slot.state = "http://127.0.0.1:12345", "private", "ready"
        slot.receipt = PluginInstanceStatus(gateway_id=owner.gateway_id,
            **slot.binding.model_dump(exclude={"enabled"}), instance_scope="gateway",
            instance_id=f"instance-{len(processes)}", process_id=len(processes), status="ready",
            management_protocol_version=1, extension_contract_version=1,
            services=slot.declaration.contributes.services)

    monkeypatch.setattr(owner, "_start", start)
    binding = PluginBinding(package_id="stop.probe", package_version="1.0.0", plugin_id="probe", enabled=True)
    await owner.apply_binding(binding, revision="v1", parameters={})
    processes[0].close.side_effect = TimeoutError("原进程仍未退出")
    try:
        yield owner, processes, binding
    finally:
        for process in processes:
            process.close.side_effect = None
        try:
            await owner.close()
        finally:
            await skills.close()


async def test_status_reads_use_exit_notification_without_polling_process(
    blocked_plugin: tuple[GatewayPluginRuntime, list[Mock], PluginBinding],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, processes, binding = blocked_plugin
    slot = owner.slots[owner.key(binding)]
    process = processes[0]
    process.is_alive.side_effect = AssertionError("状态读取不应重复探活")
    process.process = Mock()
    process.process.poll.return_value = 23
    exited = asyncio.Event()

    async def wait_exit(process_id: int) -> None:
        assert slot.receipt is not None and process_id == slot.receipt.process_id
        await exited.wait()

    monkeypatch.setattr("app.gateway.runtime.service_plugins.runtime.wait_process_exit", wait_exit)
    owner._watch_exit(slot)
    try:
        for _ in range(3):
            assert PluginSlotStatusDTO.model_validate(slot.describe()).state == "ready"
        changed = owner.changed
        exited.set()
        assert slot.exit_waiter is not None
        await slot.exit_waiter
        status = PluginSlotStatusDTO.model_validate(slot.describe())
        assert status.state == "failed" and status.instance is not None
        assert status.instance.instance_id == "instance-1"
        assert status.error == "插件进程已退出: exit_code=23；需显式重启，不自动重放在途操作"
        assert slot.stopped.is_set() and changed.is_set()
        process.process.poll.assert_called_once_with()
    finally:
        process.is_alive.side_effect = None


async def test_ready_checks_runtime_services_independent_of_display_and_order(blocked_plugin):
    owner, _, binding = blocked_plugin
    slot = owner.slots[owner.key(binding)]
    declaration = slot.declaration.model_dump()
    services = [
        {"service_id": "echo", "service_type": "terminal", "protocol": "http"},
        {"service_id": "socket", "service_type": "terminal", "protocol": "websocket"},
    ]
    declaration["contributes"]["services"] = [{**service, "ui": {"tools": {
        "inspect": {"activity": {"running": {"en": "Inspecting"}}},
    }}} for service in services]
    slot.declaration = ServicePluginManifest.model_validate(declaration)
    payload = {**slot.receipt.model_dump(), "services": list(reversed(services)),
        "capabilities": ["status", "shutdown", "observation"]}
    receipt = PluginInstanceStatus.model_validate(payload)
    owner._check_receipt(slot, receipt, receipt.instance_id)
    for change in (
        {"gateway_id": "other"}, {"instance_id": "other"}, {"package_version": "9.0.0"},
        {"services": services[:1]}, {"services": [*services, {**services[0], "service_id": "extra"}]},
        {"services": [services[0], {**services[1], "protocol": "http"}]},
        {"capabilities": ["status", "shutdown"]},
    ):
        with pytest.raises(ValueError, match="身份、合同或服务清单|必需管理能力"):
            owner._check_receipt(slot, PluginInstanceStatus.model_validate({**payload, **change}), receipt.instance_id)


async def test_command_registrations_allow_extensions_and_order_but_check_routes(blocked_plugin):
    owner, _, binding = blocked_plugin
    slot = owner.slots[owner.key(binding)]
    declaration = slot.declaration.model_dump()
    declaration["requires"].append({"extension_point": "commands", "version": 1})
    declaration["contributes"]["commands"] = [{"id": key, "title": key, "handler": key,
        "arguments_schema": {}, "result_schema": {}} for key in ("first", "second")]
    slot.declaration = ServicePluginManifest.model_validate(declaration)
    commands = [{"command_id": key, "handler": key, "registration_id": key,
        "future_optional": {"hint": key}} for key in ("second", "first")]
    payload = {"instance_id": slot.receipt.instance_id, "commands": commands, "future_optional": True}
    original_client = owner.client
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))) as client:
        owner.client = client
        try:
            actual = await owner._command_registrations(slot, slot.receipt.instance_id, "http://plugin", "private")
            assert set(actual) == {"first", "second"}
            assert actual["first"].registration_id == "first"
            for change in (
                {"instance_id": "other"}, {"commands": commands[:1]}, {"commands": commands * 2},
                {"commands": [{**command, "registration_id": "duplicate"} for command in commands]},
                {"commands": [{**command, "handler": "wrong"} for command in commands]},
            ):
                payload = {"instance_id": slot.receipt.instance_id, "commands": commands, **change}
                with pytest.raises(ValueError, match="实际注册与精确清单或实例不符"):
                    await owner._command_registrations(slot, slot.receipt.instance_id, "http://plugin", "private")
        finally:
            owner.client = original_client


@pytest.mark.parametrize("workspace_id", [None, "workspace-owner"])
@pytest.mark.parametrize("operation", ["disable", "new-disabled", "switch-disabled"])
async def test_disabled_candidate_checks_compatibility_except_when_closing_original_binding(
    blocked_plugin: tuple[GatewayPluginRuntime, list[Mock], PluginBinding],
    monkeypatch: pytest.MonkeyPatch, workspace_id: str | None, operation: str,
) -> None:
    owner, processes, original = blocked_plugin
    previous = owner.slots.pop(owner.key(original))
    previous.binding = original.model_copy(update={"workspace_id": workspace_id})
    assert previous.declaration is not None
    previous.declaration = previous.declaration.model_copy(update={
        "instance_scope": "workspace" if workspace_id else "gateway"})
    owner.slots[owner.key(previous.binding)] = previous
    desired = previous.binding.model_copy(update={"enabled": False,
        "package_version": "2.0.0" if operation == "switch-disabled" else "1.0.0"})
    if operation == "new-disabled":
        owner.slots.clear()
    monkeypatch.setattr(owner, "declaration", lambda _binding: previous.declaration)
    validate = Mock(side_effect=ValueError("插件目标 Node ABI 不匹配"))
    monkeypatch.setattr(owner, "validate_target", validate)
    try:
        if operation == "disable":
            owner.validate_bindings([desired], workspace_id=workspace_id)
            validate.assert_not_called()
        else:
            with pytest.raises(ValueError, match="Node ABI 不匹配"):
                owner.validate_bindings([desired], workspace_id=workspace_id)
            validate.assert_called_once_with(desired)
        processes[0].close.assert_not_called()
        assert previous.binding.enabled and previous.binding.package_version == "1.0.0"
    finally:
        # fixture 仍负责释放其实际句柄；候选校验没有触碰已持有进程。
        owner.slots.clear()
        previous.binding = original
        owner.slots[owner.key(original)] = previous


@pytest.mark.parametrize("operation", ["disable", "switch"])
@pytest.mark.parametrize("ready_receipt", [False, True], ids=["before-ready", "after-ready"])
async def test_failed_stop_keeps_actual_version_and_does_not_retry_unchanged_desired_binding(
    blocked_plugin: tuple[GatewayPluginRuntime, list[Mock], PluginBinding], operation: str, ready_receipt: bool,
) -> None:
    owner, processes, original = blocked_plugin
    previous = owner.slots[owner.key(original)]
    if not ready_receipt:
        # 启动未取得 ready，且原进程回收也失败时，仍须保留其包版本。
        previous.receipt, previous.state = None, "failed"
    actual = previous.receipt.model_dump(mode="json", exclude={"log_sink"}) if previous.receipt else None
    desired = original.model_copy(update={"enabled": False} if operation == "disable" else {"package_version": "2.0.0"})
    result = await owner.apply_binding(desired, revision="committed", parameters={})
    assert result["state"] == "failed" and result["binding"] == desired.model_dump(mode="json")
    assert result["instance"] == actual
    assert result["error"] == "停止原实例失败（原运行版本 1.0.0；未启动新实例）: 原进程仍未退出" and result["revision"] == "committed"
    current = owner.slots[owner.key(desired)]
    assert current.process is processes[0] and current.stopped.is_set()
    assert owner.references("stop.probe", "1.0.0"), "旧进程未结清仍保护原版本"
    assert owner.references("stop.probe", "2.0.0") == [], "期望版本由配置引用保护，运行引用只保护实际未结清的进程"
    with pytest.raises(LookupError):
        owner.service_endpoint(original, service_id="echo", instance_id="instance-1")
    with pytest.raises(LookupError):
        owner.service_endpoint(desired, service_id="echo", instance_id="instance-1")
    unchanged = await owner.apply_binding(desired, revision="unrelated", parameters={})
    assert unchanged["state"] == "failed" and unchanged["instance"] == result["instance"]
    assert len(processes) == 1 and processes[0].close.call_count == 1
    if operation == "disable":
        with pytest.raises(ValueError):
            await owner.apply_binding(desired, revision="unrelated", restart=_restart(owner, desired), parameters={})
        assert processes[0].close.call_count == 1
    else:
        processes[0].close.side_effect = None
        restarted = PluginSlotStatusDTO.model_validate(await owner.apply_binding(
            desired, revision="unrelated", restart=_restart(owner, desired), parameters={}))
        assert restarted.state == "ready" and restarted.instance is not None
        assert restarted.instance.package_version == "2.0.0"
        assert restarted.instance.instance_id == "instance-2" and len(processes) == 2
        assert owner.references("stop.probe", "1.0.0") == []


async def test_scope_removal_closes_instance_installed_while_waiting_for_binding_lock(
    blocked_plugin: tuple[GatewayPluginRuntime, list[Mock], PluginBinding],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, processes, original = blocked_plugin
    processes[0].close.side_effect = None
    entered_stop = asyncio.Event()
    finish_stop = asyncio.Event()
    stop = owner._stop

    async def wait_before_stopping(key, slot: PluginSlot, window) -> None:
        entered_stop.set()
        await finish_stop.wait()
        await stop(key, slot, window)

    monkeypatch.setattr(owner, "_stop", wait_before_stopping)
    desired = original.model_copy(update={"package_version": "2.0.0"})
    async with asyncio.TaskGroup() as tasks:
        replacing = tasks.create_task(owner.apply_binding(desired, revision="replace", parameters={}))
        await entered_stop.wait()
        removing = tasks.create_task(owner.apply_scope([], revision="remove", workspace_id=None))
        await asyncio.sleep(0)
        assert not removing.done()
        finish_stop.set()

    assert replacing.result()["state"] == "ready"
    removed, = removing.result()
    assert removed.state == "stopped" and removed.binding == desired and removed.revision == "remove"
    assert len(processes) == 2
    for process in processes:
        process.close.assert_called_once()
    assert not owner.slots


async def test_adopted_instance_reconciles_current_contribution_once(
    blocked_plugin: tuple[GatewayPluginRuntime, list[Mock], PluginBinding],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, _, binding = blocked_plugin
    slot = owner.slots[owner.key(binding)]
    hooks = Mock()
    hooks.needs_adoption_reconcile.side_effect = [True, False]
    hooks.reconcile = AsyncMock()
    hooks.deactivate = AsyncMock()
    owner.contribution_hooks = hooks
    persist = Mock()
    monkeypatch.setattr(owner, "_persist_record", persist)

    await owner.apply_binding(binding, revision="adopted-current", parameters={})
    await owner.apply_binding(binding, revision="unrelated", parameters={})

    hooks.reconcile.assert_awaited_once_with(slot.runtime_view(), {}, "adopted-current")
    assert slot.revision == "unrelated"
    persist.assert_called_once_with(owner.key(binding), slot)


@pytest.mark.parametrize("stage", ["start", "publish"])
async def test_failed_replacement_reports_stage_and_does_not_restore_or_repeat(
    blocked_plugin: tuple[GatewayPluginRuntime, list[Mock], PluginBinding],
    monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    owner, processes, original = blocked_plugin
    processes[0].close.side_effect = None
    desired = original.model_copy(update={"package_version": "2.0.0"})
    if stage == "start":
        async def fail_start(_key, _slot, *, parameters):
            raise RuntimeError("新入口不可用")
        monkeypatch.setattr(owner, "_start", fail_start)
    else:
        monkeypatch.setattr(owner.skill_sources, "publish_plugin", Mock(side_effect=ValueError("Skill 来源冲突")))
    failed = PluginSlotStatusDTO.model_validate(await owner.apply_binding(desired, revision="changed", parameters={}))
    assert failed.binding == desired and failed.state == "failed"
    assert failed.error == ("启动实例失败: 新入口不可用" if stage == "start" else "发布贡献失败: Skill 来源冲突")
    assert processes[0].close.call_count == 1
    assert len(processes) == (1 if stage == "start" else 2)
    if stage == "start":
        assert failed.instance is None
    else:
        assert failed.instance is not None and failed.instance.package_version == "2.0.0"
        with pytest.raises(LookupError):
            owner.service_endpoint(desired, service_id="echo", instance_id=failed.instance.instance_id)
    unchanged = await owner.apply_binding(desired, revision="unrelated", parameters={})
    assert unchanged["error"] == failed.error and len(processes) == (1 if stage == "start" else 2)


async def test_cancelled_start_with_cleanup_failure_publishes_failed_slot_and_preserves_group(
    blocked_plugin: tuple[GatewayPluginRuntime, list[Mock], PluginBinding], monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, processes, original = blocked_plugin
    processes[0].close.side_effect = None
    desired = original.model_copy(update={"package_version": "2.0.0"})
    process = Mock(spec=ManagedProcess)
    process.is_alive.return_value = True
    cancellation = asyncio.CancelledError("启动任务取消")
    cleanup = RuntimeError("新进程未能回收")
    failure = BaseExceptionGroup(
        f"插件启动失败: {cancellation}；原进程回收失败: {cleanup}；目标进程未结清",
        [cancellation, cleanup],
    )

    async def fail_after_cleanup(_key, slot: PluginSlot, *, parameters) -> None:
        slot.process, slot.process_version = process, slot.binding.package_version
        raise failure

    monkeypatch.setattr(owner, "_start", fail_after_cleanup)
    with pytest.raises(BaseExceptionGroup) as caught:
        await owner.apply_binding(desired, revision="changed", parameters={})

    assert caught.value is failure
    assert caught.value.exceptions == (cancellation, cleanup)
    slot = owner.slots[owner.key(desired)]
    assert slot.binding == desired and slot.state == "failed"
    assert "启动任务取消" in (slot.error or "") and "新进程未能回收" in (slot.error or "")
    assert "目标进程未结清" in (slot.error or "")
    assert slot.process is process and slot.process_version == "2.0.0"

    unchanged = await owner.apply_binding(desired, revision="unrelated", parameters={})
    assert unchanged["state"] == "failed" and unchanged["error"] == slot.error
    assert unchanged["binding"] == desired.model_dump(mode="json")
    assert processes[0].close.call_count == 1 and process.close.call_count == 0


@pytest.mark.parametrize("failure", ["missing-package", "missing-plugin", "parameters"])
async def test_committed_binding_failure_retires_old_access_without_blocking_other_bindings(
    blocked_plugin: tuple[GatewayPluginRuntime, list[Mock], PluginBinding], failure: str,
) -> None:
    owner, processes, original = blocked_plugin
    desired = original.model_copy(update={
        "package_version": "9.0.0" if failure == "missing-package" else "2.0.0",
        "plugin_id": "missing" if failure == "missing-plugin" else original.plugin_id,
    })
    parameters: dict[str, JsonValue] = {"unexpected": "value"} if failure == "parameters" else {}
    previous = owner.slots[owner.key(original)]
    if failure == "missing-plugin":
        processes[0].close.side_effect = None
    results = await owner.apply_scope([desired], revision="committed", workspace_id=None,
        parameters={desired.package_id: {desired.plugin_id: parameters}})
    failed, = [result for result in results if result.binding == desired]
    assert failed.binding == desired and failed.revision == "committed" and failed.state == "failed"
    assert failed.error and "绑定不可用" in failed.error
    assert previous.stopped.is_set()
    assert len(processes) == 1
    with pytest.raises(LookupError):
        owner.service_endpoint(original, service_id="echo", instance_id="instance-1")
    assert owner.command_snapshot(None).publications == []
    if failure != "missing-plugin":
        assert owner.references("stop.probe", "1.0.0"), "旧进程仍未结清时保护真实运行版本"
        assert processes[0].close.call_count == 0
    # 相同已提交输入不能借无关配置变化自动重试；独立绑定仍可正常发布。
    sibling = original.model_copy(update={"enabled": False}) if failure == "missing-plugin" else None
    repeated = await owner.apply_binding(desired, revision="unrelated", parameters=parameters)
    assert repeated["state"] == "failed" and repeated["error"] == failed.error
    if sibling is not None:
        assert (await owner.apply_binding(sibling, revision="sibling", parameters={}))['state'] == 'stopped'


@pytest.mark.parametrize("scope", [None, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_missing_saved_package_keeps_failed_slot_and_recovers_remaining_scope(
    blocked_plugin: tuple[GatewayPluginRuntime, list[Mock], PluginBinding], scope: str | None, enabled: bool, tmp_path: Path,
) -> None:
    owner, processes, original = blocked_plugin
    processes[0].close.side_effect = None
    source = tmp_path / "healthy"
    source.mkdir()
    (source / "plugin.jsonc").write_text(json.dumps({
        "package_id": "healthy.probe", "version": "1.0.0", "name": "Healthy probe",
        "plugins": [{"id": "settings", "name": "Settings", "instance_scope": "workspace" if scope else "gateway",
            "requires": [{"extension_point": "configuration", "version": 1}],
            "contributes": {"configuration": {"type": "object"}}}],
    }))
    owner.packages.install_directory(source)
    missing = original.model_copy(update={"package_id": "missing.probe", "workspace_id": scope})
    healthy = PluginBinding(package_id="healthy.probe", plugin_id="settings", package_version="1.0.0",
        enabled=enabled, workspace_id=scope)
    results = await owner.apply_scope([missing, healthy], revision="cold-recovery", workspace_id=scope)
    failed, = [result for result in results if result.binding == missing]
    assert failed.binding == missing and failed.state == "failed" and failed.instance is None
    assert failed.error and "missing.probe@1.0.0" in failed.error
    assert failed.instance_scope == ("workspace" if scope else "gateway")
    assert failed.declarative is False, "缺失声明不能伪称纯声明插件"
    valid, = [result for result in results if result.binding == healthy]
    assert valid.state == "stopped" and valid.declarative and valid.error is None
    if scope is None:
        await owner.apply({"plugins": {"runtime": {"entries": [healthy.model_dump(mode="json")]},
            "workspace_defaults": {"entries": [missing.model_dump(mode="json")]}}}, revision="unrelated-template")
        assert owner.key(missing) not in owner.slots, "无运行绑定的模板不阻断应用启动或创建实例"
    assert owner.command_snapshot(scope).publications == []
    assert len(processes) == 1, "不因缺包恢复隐式创建进程"
    await owner.apply_scope([healthy], revision="unbound", workspace_id=scope)
    assert owner.key(missing) not in owner.slots


@pytest.mark.parametrize("process_state", ["exited", "reused-pid", "alive-missing-package"])
async def test_adoption_checks_process_identity_before_loading_saved_package(
    blocked_plugin: tuple[GatewayPluginRuntime, list[Mock], PluginBinding],
    monkeypatch: pytest.MonkeyPatch, process_state: str,
) -> None:
    owner, processes, original = blocked_plugin
    binding = original.model_copy(update={"package_id": "missing.probe"})
    record = _ProcessRecord(binding=binding, revision="saved", parameters_revision="saved-parameters",
        process_id=12345, created_at=1.0, instance_id="old-instance",
        base_url="http://127.0.0.1:12346", token="private")
    path = owner._record(owner.key(binding))
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_private(path, record.model_dump_json().encode("utf-8"))
    adopt_process = Mock()
    adopt_process.return_value.is_alive.return_value = True
    monkeypatch.setattr("app.gateway.runtime.service_plugins.runtime.AdoptedManagedProcess", adopt_process)
    identity = Mock()
    identity.create_time.return_value = 2.0 if process_state == "reused-pid" else record.created_at
    inspect_identity = Mock(return_value=identity)
    if process_state == "exited":
        inspect_identity.side_effect = psutil.NoSuchProcess(record.process_id)
    monkeypatch.setattr("app.gateway.runtime.service_plugins.runtime.psutil.Process", inspect_identity)
    if process_state != "alive-missing-package":
        await owner.adopt()
        assert not path.exists(), "原实例已退出，接管记录可以退役"
        adopt_process.assert_not_called()
    else:
        with pytest.raises(FileNotFoundError, match="missing.probe"):
            await owner.adopt()
        assert path.exists(), "不能清理仍存活的原实例发现记录"
    assert owner.key(binding) not in owner.slots
    assert owner.slots[owner.key(original)].state == "ready"
    assert len(processes) == 1 and processes[0].close.call_count == 0


@pytest.fixture
async def noisy_plugin(tmp_path: Path) -> AsyncIterator[tuple[GatewayPluginRuntime, PluginBinding, bytes, Path]]:
    """真实子进程输出大块第三方 stderr；原日志不参与公共失败摘要。"""
    source = tmp_path / "noisy-package"
    source.mkdir()
    head = b"third-party-stderr-head https://user:raw-secret@host/path\n"
    tail = b"\nthird-party-stderr-tail\n"
    payload = head + b"x" * (2 * 1024 * 1024) + tail
    (source / "entry.py").write_text(
        "import os\n"
        f"payload = {head!r} + b'x' * {2 * 1024 * 1024} + {tail!r}\n"
        "while payload:\n"
        "    written = os.write(2, payload)\n"
        "    payload = payload[written:]\n"
        "raise SystemExit(42)\n",
        encoding="utf-8",
    )
    (source / "plugin.jsonc").write_text(json.dumps({
        "package_id": "stderr.probe", "version": "1.0.0", "name": "Stderr probe",
        "target": native_plugin_target("python"),
        "plugins": [{"id": "probe", "name": "Probe", "instance_scope": "gateway",
                     "runtime": "python", "entrypoint": ["entry.py"], "management_protocol_version": 1,
                     "requires": [{"extension_point": "services", "version": 1},
                                  {"extension_point": "configuration", "version": 1}],
                     "contributes": {"configuration": {"type": "object", "additionalProperties": False},
                                     "services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]}}],
    }), encoding="utf-8")
    packages = PluginPackageStore(tmp_path / "packages")
    packages.install_directory(source)
    skills = GatewaySkillSourceOwner(gateway_id="gateway_" + "b" * 32, skills_root=tmp_path / "skills")
    await skills.start()
    home = tmp_path / "home"
    owner = GatewayPluginRuntime(secret_vault=SecretVault(tmp_path / "secrets", gateway_id=skills.gateway_id), home=home, gateway_id=skills.gateway_id, packages=packages,
        settings=lambda: {"logging": {}, "observation": {}}, workspace_root=lambda _: tmp_path, skill_sources=skills)
    try:
        yield owner, PluginBinding(package_id="stderr.probe", package_version="1.0.0", plugin_id="probe", enabled=True), payload, home / "state/logs"
    finally:
        await owner.close()
        await skills.close()


async def test_large_stderr_is_not_read_or_copied_into_failure_status(
    noisy_plugin: tuple[GatewayPluginRuntime, PluginBinding, bytes, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, binding, payload, logs = noisy_plugin
    original_open = Path.open
    reads: list[Path] = []

    def open_without_reading_raw_log(path: Path, mode: str = "r", *args, **kwargs):
        if path.is_relative_to(logs) and path.suffix == ".log" and ("r" in mode or "+" in mode):
            reads.append(path)
            raise AssertionError("公共失败状态不得读取第三方原日志")
        return original_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", open_without_reading_raw_log)
        status = await owner.apply_binding(binding, revision="noisy-exit", parameters={})
        reread = owner.slots[owner.key(binding)].describe()
    assert reads == []
    assert status == reread
    assert status["state"] == "failed"
    assert status["error"] == "启动实例失败: 插件在 ready 前退出: exit_code=42"
    assert isinstance(status["log_id"], str) and status["log_id"].startswith("gateway:file:")
    assert len(json.dumps(status, ensure_ascii=False).encode()) < 8192
    assert "third-party-stderr" not in str(status) and "raw-secret" not in str(status)
    raw_logs = list(logs.rglob("*.log"))
    assert len(raw_logs) == 1
    assert raw_logs[0].read_bytes() == payload


@pytest.fixture
def desktop_binding(blocked_plugin, tmp_path):
    owner, _, probe = blocked_plugin
    owner.slots[owner.key(probe)].base_url = "http://127.0.0.1:12346"
    source = Path.cwd() / "plugins/cua-driver"
    package = tmp_path / "desktop"
    package.mkdir()
    manifest = json.loads((source / "plugin.jsonc").read_text())
    manifest["target"] = native_plugin_target("python")
    (package / "plugin.jsonc").write_text(json.dumps(manifest))
    shutil.copyfile(source / "bridge.py", package / "bridge.py")
    shutil.copytree(source / "skills", package / "skills")
    owner.packages.install_directory(package)
    return PluginBinding(package_id=manifest["package_id"], package_version=manifest["version"],
                         plugin_id="desktop", enabled=True)


async def test_desktop_setting_failure_revokes_old_endpoint_until_explicit_restart(blocked_plugin, desktop_binding):
    owner, processes, _ = blocked_plugin
    enabled = {"allow_foreground_control": True}
    disabled = {"allow_foreground_control": False}
    active = await owner.apply_binding(desktop_binding, revision="on", parameters=enabled)
    assert active["state"] == "ready", active
    instance = active["instance"]["instance_id"]
    endpoint = owner.service_endpoint(desktop_binding, service_id="mcp", instance_id=instance)
    previous = processes[-1]
    previous.close.side_effect = TimeoutError("旧实例尚在运行")
    failed = await owner.apply_binding(desktop_binding, revision="off", parameters=disabled)
    assert failed["state"] == "failed" and "旧实例尚在运行" in failed["error"]
    assert failed["instance"] == active["instance"] and endpoint.stopped.is_set()
    with pytest.raises(LookupError):
        owner.service_endpoint(desktop_binding, service_id="mcp", instance_id=instance)
    unchanged = await owner.apply_binding(desktop_binding, revision="unrelated", parameters=disabled)
    assert unchanged["state"] == "failed" and processes[-1] is previous and previous.close.call_count == 1
    previous.close.side_effect = None
    restored = await owner.apply_binding(desktop_binding, revision="unrelated", parameters=disabled, restart=_restart(owner, desktop_binding))
    assert restored["state"] == "ready" and restored["instance"]["instance_id"] != instance
    assert owner.slots[owner.key(desktop_binding)].parameters == disabled


def test_desktop_setting_is_not_an_agent_or_template_permission(blocked_plugin, desktop_binding):
    from app.agents.tools.workbench_ui import WorkbenchUI
    from app.schemas.gateway.plugin_templates import PluginTemplateContribution
    from app.services.infrastructure.config.assisted_plugins import (
        describe_plugin_fields,
    )
    from app.services.infrastructure.config.setting_fields import declared_fields

    owner, _, _ = blocked_plugin
    declaration = owner.declaration(desktop_binding)
    schema = declaration.contributes.configuration
    assert schema["properties"]["allow_foreground_control"]["default"] is False
    field = describe_plugin_fields(declared_fields(schema), writable=True)["allow_foreground_control"]
    assert not field["writable"] and field["reason"] == "user_action_required"
    with pytest.raises(ValueError, match="setting"):
        WorkbenchUI(action="open", page="plugins", setting="allow_foreground_control", value=True)
    with pytest.raises(ValueError, match="只接受已安装的 workspace 插件"):
        owner.validate_defaults({"plugins": {"workspace_defaults": {"entries": [
            desktop_binding.model_dump(exclude_none=True),
        ]}}})
    with pytest.raises(ValueError, match="allow_foreground_control"):
        PluginTemplateContribution(id="desktop", name="电脑操作", format_version=1, kind="configuration",
                                   values={"auto_summarize": True, "allow_foreground_control": True})


async def test_desktop_activation_excludes_protected_website_delivery(blocked_plugin, monkeypatch):
    owner, processes, probe = blocked_plugin
    original = owner.slots[owner.key(probe)]
    original.base_url = "http://127.0.0.1:12346"
    desktop = PluginBinding(package_id="backyard.cua-driver", package_version="1.0.0", plugin_id="desktop", enabled=True)
    browser = PluginBinding(package_id="backyard.developer-tools", package_version="1.0.0", plugin_id="browser",
                            workspace_id="00000000-0000-4000-8000-000000000001", enabled=True)
    monkeypatch.setitem(owner.slots, owner.key(browser), replace(original, binding=browser, base_url="http://browser"))
    monkeypatch.setattr(owner, "declaration_with_digest", lambda _: (original.declaration, original.package_digest))
    monkeypatch.setattr(owner, "_start_parameters", AsyncMock(return_value={}))
    monkeypatch.setattr(owner.skill_sources, "publish_plugin", Mock())
    endpoint = Mock(url="http://browser/services/http", token="browser-token")
    monkeypatch.setattr(owner, "_service_endpoint", lambda *args, **kwargs: endpoint)
    isolated = True
    reading = asyncio.Event()
    resume = asyncio.Event()

    async def status(url, *, headers, timeout):
        assert url == endpoint.url + "/api/browsers/website-fill"
        assert headers["X-Backyard-Resource-Owner"] == "gateway-website-fill"
        assert headers["X-Backyard-Workspace-Id"] == browser.workspace_id
        reading.set()
        await resume.wait()
        return httpx.Response(200, request=httpx.Request("GET", url), json={"data": {"isolated": isolated}})

    monkeypatch.setattr(owner.client, "get", status)

    async def fill():
        async with owner.website_fill_delivery():
            pytest.fail("不能在桌面插件启动后交付秘密")

    try:
        async with asyncio.timeout(5), owner.website_fill_delivery():
            activation = asyncio.create_task(owner.apply_binding(desktop, revision="start", parameters={}))
            await asyncio.sleep(0)
            assert not reading.is_set() and not activation.done()
        resume.set()
        blocked = await activation
        assert blocked["state"] == "failed" and "独占登录" in blocked["error"] and len(processes) == 1
        isolated = False
        reading.clear()
        resume.clear()
        async with asyncio.timeout(5):
            activation = asyncio.create_task(owner.apply_binding(desktop, revision="start", parameters={}, restart=_restart(owner, desktop)))
            await reading.wait()
            delivery = asyncio.create_task(fill())
            await asyncio.sleep(0)
            assert not delivery.done()
            resume.set()
            assert (await activation)["state"] == "ready"
            with pytest.raises(PermissionError, match="电脑操作插件"):
                await delivery
        # 停止失败必须继续拒绝；只有确认原实例退出才恢复填充资格。
        processes[-1].close.side_effect = TimeoutError("停止失败")
        disabled = desktop.model_copy(update={"enabled": False})
        assert (await owner.apply_binding(disabled, revision="off", parameters={}))["state"] == "failed"
        with pytest.raises(PermissionError, match="电脑操作插件"):
            await fill()
        processes[-1].close.side_effect = None
        await owner.apply_scope([], workspace_id=None, revision="removed")
        async with owner.website_fill_delivery():
            assert owner.key(desktop) not in owner.slots
    finally:
        resume.set()
        owner.slots.pop(owner.key(browser), None)


async def test_explicit_retry_releases_verified_group_without_replaying_stop(blocked_plugin):
    owner, processes, binding = blocked_plugin
    first = await owner.apply_binding(binding, revision="v1", restart=_restart(owner, binding), parameters={})
    assert first["state"] == "failed"
    processes[0].close_failure = TimeoutError("首次强制结束")
    processes[0].release_if_exited.return_value = True
    second = await owner.apply_binding(binding, revision="v1", restart=_restart(owner, binding), parameters={})
    assert second["state"] == "ready" and len(processes) == 2
    processes[0].close.assert_called_once()
    assert first["state"] == "failed" and "原进程仍未退出" in first["error"]


async def test_shutdown_joins_cancelled_restart_and_rejects_late_start(blocked_plugin):
    owner, processes, binding = blocked_plugin
    process, = processes
    process.close.side_effect = None
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def accept(request):
        calls.append(str(request.url))
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"accepted": True, "instance_id": "instance-1", "process_id": 1})

    await owner.client.aclose()
    owner.client = httpx.AsyncClient(transport=httpx.MockTransport(accept))
    restart = asyncio.create_task(owner.apply_binding(binding, revision="v1", restart=_restart(owner, binding), parameters={}))
    await asyncio.wait_for(entered.wait(), 2)
    assert owner.references(binding.package_id, "1.0.0")
    restart.cancel()
    owner.begin_shutdown(time.monotonic() + 12)
    shutdown = asyncio.create_task(owner.close())
    await asyncio.sleep(0)
    release.set()
    await shutdown
    with pytest.raises(asyncio.CancelledError):
        await restart
    assert len(calls) == len(processes) == 1
    process.close.assert_called_once()
    assert not owner.references(binding.package_id, "1.0.0")


async def test_short_outer_window_charges_queue_and_reserves_force_time(blocked_plugin):
    owner, processes, binding = blocked_plugin
    key = owner.key(binding)
    slot = owner.slots[key]
    now = time.monotonic()
    window = _StopWindow(start=now, outer=now + 12)
    budget = window.process(now + 3)
    assert (budget.graceful, budget.final) == (now + 7, now + 12)
    async with owner._locks[key]:
        with pytest.raises(TimeoutError, match="排队超时"):
            async with owner._binding_lock(key, _StopWindow(outer=time.monotonic() + 0.1)):
                pytest.fail("不可越过绑定锁")
    assert not processes[0].close.called and slot.process is processes[0]


async def test_unverified_adoption_cannot_republish_or_kill(blocked_plugin, monkeypatch):
    owner, processes, binding = blocked_plugin
    original = owner.slots[owner.key(binding)]
    record = _ProcessRecord(binding=binding, revision="v1", parameters_revision=original.parameters_revision,
        process_id=12345, created_at=1.0, instance_id="old-instance",
        base_url="http://127.0.0.1:12346", token="private")
    process = Mock()
    process.is_alive.return_value = True
    process.release_if_exited.return_value = False
    monkeypatch.setattr("app.gateway.runtime.service_plugins.runtime.AdoptedManagedProcess", Mock(return_value=process))
    monkeypatch.setattr("app.gateway.runtime.service_plugins.runtime.psutil.Process",
                        Mock(return_value=Mock(create_time=Mock(return_value=1.0))))
    stopping = original.receipt.model_dump(mode="json") | {"process_id": 12345, "status": "stopping"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=stopping))) as client:
        saved_client, owner.client = owner.client, client
        slot = await owner._adopt(record)
        assert slot and slot.adoption_unverified and not slot.ready
        key = owner.key(binding)
        owner.slots[key] = slot
        try:
            result = await owner.apply_binding(binding, revision="v1", restart=_restart(owner, binding), parameters={})
            assert result["state"] == "failed" and owner.references(binding.package_id, "1.0.0")
            process.close.assert_not_called()
            assert len(processes) == 1
        finally:
            owner.slots[key] = original
            owner.client = saved_client


async def test_close_blocks_replacement_during_config_change(blocked_plugin):
    owner, processes, binding = blocked_plugin
    process, = processes
    process.close.side_effect = None
    key = owner.key(binding)
    first = owner.slots[key]
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(_view):
        entered.set()
        await release.wait()

    owner.contribution_hooks = Mock(deactivate=hold)
    restart = asyncio.create_task(owner.apply_binding(binding, revision="v1", restart=_restart(owner, binding), parameters={}))
    await asyncio.wait_for(entered.wait(), 2)
    disabled = binding.model_copy(update={"enabled": False})
    change = asyncio.create_task(owner.apply_binding(disabled, revision="v2", parameters={}))
    await asyncio.sleep(0)
    shutting_down = asyncio.create_task(owner.close())
    await asyncio.sleep(0)
    release.set()
    await shutting_down
    for task in (restart, change):
        with pytest.raises(RuntimeError, match="Gateway 正在关闭"):
            await task
    process.close.assert_called_once()
    assert len(processes) == 1
    assert not first.ready and first.process is None
    owner.contribution_hooks = None


async def test_late_native_close_cannot_unlink_replacement(blocked_plugin):
    owner, processes, binding = blocked_plugin
    key = owner.key(binding)
    original = owner.slots[key]
    entered, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    def late_close(*, budget):
        loop.call_soon_threadsafe(entered.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=3)

    processes[0].close.side_effect = late_close
    closing = asyncio.create_task(owner._stop(key, original, _StopWindow(outer=time.monotonic() + 0.4)))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(TimeoutError, match="尚未核实"):
        await closing
    assert owner.references(binding.package_id, binding.package_version)
    replacement = PluginSlot(binding, "other", None, owner.gateway_id, package_digest=None)
    owner.slots[key] = replacement
    path = owner._record(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_private(path, b"replacement")
    release.set()
    await original.closing
    assert original.process is None and path.read_bytes() == b"replacement"

async def test_restart_replay_is_bound_to_one_replacement_in_the_same_revision(blocked_plugin):
    owner, processes, binding = blocked_plugin
    processes[0].close.side_effect = None
    request = _restart(owner, binding)
    first, repeated = await asyncio.gather(*(
        owner.apply_binding(binding, revision="v1", parameters={}, restart=request) for _ in range(2)
    ))
    assert first == repeated and first["operation_id"] == request.operation_id
    assert first["instance"]["instance_id"] == "instance-2"
    assert len(processes) == 2 and processes[0].close.call_count == 1
    for stale in (request.model_copy(update={"operation_id": "late"}),
                  request.model_copy(update={"expected_instance_id": "instance-2"})):
        with pytest.raises(ValueError):
            await owner.apply_binding(binding, revision="v1", parameters={}, restart=stale)
    processes[1].close.assert_not_called()
    assert len(processes) == 2
