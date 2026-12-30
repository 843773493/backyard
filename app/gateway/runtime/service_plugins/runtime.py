"""自有插件绑定的进程句柄；复用 Gateway 原进程组、日志及接管。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sys
import sysconfig
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, Protocol, cast
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psutil
from backyard_plugin_sdk.commands import (
    PluginCommandRegistration,
    PluginCommandRegistrationsDTO,
    PluginRuntimeIdentity,
    PluginServiceDescriptor,
    PluginShutdownDTO,
)
from backyard_plugin_sdk.failures import bounded_failure_text, failure_message
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_plugin_sdk.observation import RuntimeObservationStatus
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.core.config_sources import config_revision
from app.core.env import get_project_root
from app.core.failures import report_failure
from app.core.filesystem import atomic_write_private, open_private_file
from app.core.process_exit import wait_process_exit
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_identity import plugin_workspace_paths
from app.gateway.plugins.dependencies import validate_gateway_runtime_target
from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.plugins.sources import plugin_sources
from app.gateway.runtime.diagnostic_events import DiagnosticEvents, process_log_identity
from app.gateway.runtime.process_lifecycle import (
    AdoptedManagedProcess,
    ManagedProcess,
    ProcessCloseDeadline,
    _spawn_logged_process,
)
from app.gateway.runtime.process_logs import ProcessLogStore, runtime_log_id
from app.gateway.runtime.process_ports import allocate_local_port
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.runtime.workspace_process import (
    _local_child_environment,
    resolve_python_executable,
)
from app.gateway.secrets.vault import SecretVault
from app.protocol.gateway_http import EXECUTION_BOUND_MCP_SERVICE
from app.runtime.windows_process import native_process_path
from app.schemas.gateway.diagnostics import PluginRuntimeObservationDTO
from app.schemas.gateway.plugin_commands import (
    PluginCommandPublication,
    PluginCommandSnapshotDTO,
)
from app.schemas.gateway.service_plugin import (
    PluginBinding,
    PluginInstanceStatus,
    PluginInstanceView,
    PluginSlotStatusDTO,
    RestartPluginRequest,
    ServicePluginManifest,
)
from app.schemas.gateway.service_plugin_workspace import WorkspacePluginCreation
from app.services.infrastructure.config.plugin_private_inputs import (
    PluginPrivateInputStore,
    requires_private_delivery,
    validate_plugin_parameters,
)
from configs.plugin_parameters import (
    PluginParameters,
    plugin_parameters,
)
from configs.plugin_versions import (
    follows_bundled,
    is_workspace_host_plugin,
    require_workspace_host_selection,
    resolve_plugin_version,
    with_workspace_bundled_defaults,
    workspace_host_binding,
)

logger = logging.getLogger(__name__)
Slot = tuple[str, str, str | None]
_DESKTOP_SLOT: Slot = (*EXECUTION_BOUND_MCP_SERVICE[:2], None)


@dataclass(frozen=True, slots=True)
class _StopWindow:
    """同批所有绑定共用起点；只有及时受理的实例才获得业务收尾时间。"""

    start: float = field(default_factory=time.monotonic)
    outer: float = float("inf")

    @property
    def deadline(self) -> float:
        return min(self.start + 44, self.outer)

    @property
    def short(self) -> float:
        return min(self.start + 8, self.outer)

    @property
    def response(self) -> float:
        return (self.start + self.short) / 2

    def process(self, accepted_at: float | None) -> ProcessCloseDeadline:
        if accepted_at is None:
            return ProcessCloseDeadline((time.monotonic() + self.short) / 2, self.short, False)
        graceful = min(accepted_at + 35, self.deadline - 5)
        return ProcessCloseDeadline(graceful, min(graceful + 5, self.deadline), True)


class PluginRuntimeHooks(Protocol):
    """进程 owner 与插件贡献的启动、原位应用及停止交接。"""

    def handles_parameter_change(
        self, instance: PluginRuntimeView, previous: dict[str, JsonValue], candidate: dict[str, JsonValue],
    ) -> bool: ...

    def needs_adoption_reconcile(self, instance: PluginRuntimeView) -> bool: ...

    async def activate(self, instance: PluginRuntimeView) -> bool: ...

    async def reconcile(
        self, instance: PluginRuntimeView, parameters: dict[str, JsonValue], revision: str,
    ) -> None: ...

    async def deactivate(self, instance: PluginRuntimeView) -> None: ...


class _ProcessRecord(BaseModel):
    """原句柄的接管材料，只用于找回实例，不能作为 enabled 来源。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    binding: PluginBinding
    revision: str
    parameters_revision: str
    process_id: int = Field(gt=0)
    created_at: float
    instance_id: str
    base_url: str
    token: str


def gateway_plugin_bindings(payload: dict[str, object], *, section: str = "runtime") -> list[PluginBinding]:
    plugins = payload.get("plugins", {})
    if not isinstance(plugins, dict):
        raise TypeError("plugins 必须是对象")
    runtime = plugins.get(section, {})
    if not isinstance(runtime, dict):
        raise TypeError(f"plugins.{section} 必须是对象")
    entries = runtime.get("entries", [])
    if section == "workspace_defaults":
        entries = with_workspace_bundled_defaults(entries)
    for entry in entries:
        if workspace_host_binding(entry):
            if section != "workspace_defaults":
                raise ValueError("团队插件只能绑定到 Workspace")
            require_workspace_host_selection(entry)
    bindings = [PluginBinding.model_validate(resolve_plugin_version(entry)) for entry in entries]
    keys = [(binding.package_id, binding.plugin_id) for binding in bindings]
    if len(keys) != len(set(keys)) or any(binding.workspace_id is not None for binding in bindings):
        raise ValueError("Gateway 插件绑定必须唯一且不能包含 workspace_id")
    return bindings


def workspace_default_bindings(payload: dict[str, object]) -> list[PluginBinding]:
    """模板沿原配置数组替换，不充当当前工作区绑定。"""
    return gateway_plugin_bindings(payload, section="workspace_defaults")


def freeze_workspace_plugin_defaults(
    payload: dict[str, object], *, revision: str, intent_id: str,
) -> WorkspacePluginCreation | None:
    bindings = workspace_default_bindings(payload)
    if not bindings:
        return None
    entries = with_workspace_bundled_defaults(payload["plugins"]["workspace_defaults"]["entries"])
    return WorkspacePluginCreation(intent_id=intent_id, revision=revision, bindings=bindings,
        follow_bundled=[f"{entry['package_id']}/{entry['plugin_id']}" for entry in entries
                        if follows_bundled(entry)])


@dataclass(frozen=True, slots=True)
class PluginRuntimeView:
    """供贡献 owner 消费的实例事实。失效信号继续由进程 owner 发布。"""

    _slot: PluginSlot = field(repr=False)

    @property
    def binding(self) -> PluginBinding:
        return self._slot.binding

    @property
    def declaration(self) -> ServicePluginManifest | None:
        return self._slot.declaration

    @property
    def gateway_id(self) -> str:
        return self._slot.gateway_id

    @property
    def instance_id(self) -> str | None:
        return self._slot.receipt.instance_id if self._slot.receipt is not None else None

    @property
    def error(self) -> str | None:
        return self._slot.error

    @property
    def state(self) -> str:
        return self._slot.state

    @property
    def ready(self) -> bool:
        return self._slot.ready


@dataclass(slots=True)
class PluginSlot:
    binding: PluginBinding
    revision: str
    declaration: ServicePluginManifest | None
    gateway_id: str
    package_digest: str | None = field(kw_only=True)
    attempt_id: str = field(default_factory=lambda: uuid4().hex)
    parameters: dict[str, JsonValue] = field(default_factory=dict)
    parameters_revision: str = field(init=False)
    process: ManagedProcess | AdoptedManagedProcess | None = None
    process_version: str | None = None
    receipt: PluginInstanceStatus | None = None
    log_id: str | None = None
    base_url: str | None = None
    token: str | None = None
    error: str | None = None
    state: str = "stopped"
    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    commands: dict[str, PluginCommandRegistration] = field(default_factory=dict)
    observation_error: str | None = None
    exit_waiter: asyncio.Task[None] | None = None
    starting: asyncio.Task[None] | None = None
    closing: asyncio.Task[None] | None = None
    close_deadline: float = 0
    contributions_released: bool = False
    adoption_unverified: bool = False
    in_flight_requests: int = 0
    pending_sleep: tuple[str, dict[str, JsonValue], str, PluginBinding] | None = None
    restart_receipt: tuple[RestartPluginRequest, PluginSlotStatusDTO] | None = None
    command_validators: dict[str, tuple[Draft202012Validator, Draft202012Validator]] = field(init=False)

    def __post_init__(self) -> None:
        self.parameters_revision = config_revision({"parameters": self.parameters})
        self.command_validators = {command.id: (Draft202012Validator(command.arguments_schema),
                                              Draft202012Validator(command.result_schema))
                                   for command in self.declaration.contributes.commands} if self.declaration else {}

    def complete_restart(self, request: RestartPluginRequest | None) -> dict[str, object]:
        if request is not None:
            result = PluginSlotStatusDTO.model_validate(self.describe() | {"operation_id": request.operation_id})
            self.restart_receipt = request, result
        return self.describe()

    def runtime_view(self) -> PluginRuntimeView:
        return PluginRuntimeView(self)

    @property
    def ready(self) -> bool:
        return self.binding.enabled and self.state == "ready" and self.receipt is not None and not self.stopped.is_set()

    def describe(self) -> dict[str, object]:
        return {"gateway_id": self.gateway_id, "instance_scope": "workspace" if self.binding.workspace_id is not None else "gateway",
                "binding": self.binding.model_dump(mode="json"), "revision": self.revision,
                "state": self.state, "error": self.error,
                "attempt_id": self.attempt_id,
                **({"operation_id": self.restart_receipt[0].operation_id} if self.restart_receipt else {}),
                "declarative": self.declaration is not None and self.declaration.runtime is None,
                "log_id": self.log_id,
                "instance": self.receipt.model_dump(mode="json", exclude={"log_sink"}) if self.receipt else None}


@dataclass(frozen=True, slots=True)
class PluginCommandEndpoint:
    url: httpx.URL
    headers: dict[str, str] = field(repr=False)
    stopped: asyncio.Event
    arguments_validator: Draft202012Validator
    result_validator: Draft202012Validator


@dataclass(frozen=True, slots=True)
class PluginServiceEndpoint:
    url: str
    token: str = field(repr=False)
    stopped: asyncio.Event
    instance_id: str
    package_digest: str


class PluginObservationUnavailable(LookupError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class GatewayPluginRuntime:
    """配置只在原 owner 持有；这里仅保有当前绑定投影和实际进程句柄。"""

    def __init__(self, *, home: Path, gateway_id: str, packages: PluginPackageStore,
                 settings: Callable[[], dict[str, object]], workspace_root: Callable[[str], Path],
                 skill_sources: GatewaySkillSourceOwner, secret_vault: SecretVault) -> None:
        self.gateway_id, self.packages, self.settings = gateway_id, packages, settings
        self.workspace_root = workspace_root
        self.skill_sources = skill_sources
        # Gateway 与调试宿主使用同代 Python。仅在换代时核查随包模块，暖读不探测项目解释器。
        debugpy = Path(sysconfig.get_path("purelib")) / "debugpy"
        self._debugpy_available = (
            sys.platform in {"win32", "linux"} and resolve_python_executable().is_file()
            and all((debugpy / module / "__main__.py").is_file() for module in ("adapter", "launcher"))
        )
        self.directory = home / "state/gateway/service-plugins"
        self.logs = ProcessLogStore(home / "state/logs")
        self.diagnostic_events: DiagnosticEvents | None = None
        self.slots: dict[Slot, PluginSlot] = {}
        self._locks: dict[Slot, asyncio.Lock] = {}
        self._shutdown_deadline: float | None = None
        self._closing = False
        # 插件服务观察流会长期占用到插件实例的连接。httpx 默认 100 条连接上限会让第 101 条
        # 观察排队到响应头期限之后（表现为 504），并与 /internal/plugin 控制调用抢同一额度。
        self.client = httpx.AsyncClient(trust_env=False, timeout=10, follow_redirects=False,
            limits=httpx.Limits(max_connections=1000, max_keepalive_connections=100))
        self.private_inputs = PluginPrivateInputStore(vault=secret_vault, workspace_id=None)
        self.workspace_parameters: Callable[[PluginBinding, str], Awaitable[dict[str, JsonValue]]] | None = None
        self._workspace_demand: dict[str, frozenset[Slot] | None] = {}
        self.contribution_hooks: PluginRuntimeHooks | None = None
        self.changed = asyncio.Event()

    def _publish(self) -> None:
        changed, self.changed = self.changed, asyncio.Event()
        changed.set()

    def set_workspace_active(
        self, workspace_id: str, active: bool, *, retained: Sequence[PluginBinding] = (),
    ) -> None:
        # None 表示整组激活，集合仅包含仍有使用者的槽位。
        self._workspace_demand[workspace_id] = None if active else frozenset(self.key(item) for item in retained)
        for slot in self.slots.values():
            if slot.binding.workspace_id == workspace_id and self._binding_active(slot.binding):
                slot.pending_sleep = None

    def _binding_active(self, binding: PluginBinding) -> bool:
        demand = self._workspace_demand.get(binding.workspace_id or "", frozenset())
        return demand is None or self.key(binding) in demand

    def remove_workspace_activity(self, workspace_id: str) -> None:
        self._workspace_demand.pop(workspace_id, None)

    def command_snapshot(self, workspace_id: str | None) -> PluginCommandSnapshotDTO:
        publications = []
        for slot in self.slots.values():
            if slot.declaration is None or not slot.binding.enabled or slot.binding.workspace_id not in {None, workspace_id}:
                continue
            contributes = slot.declaration.contributes
            if not (contributes.commands or contributes.menus or contributes.keybindings):
                continue
            publications.append(PluginCommandPublication(binding=slot.binding, revision=slot.revision,
                state=slot.state, error=slot.error,
                instance_id=slot.receipt.instance_id if slot.ready and slot.receipt is not None else None,
                commands=contributes.commands, registrations=list(slot.commands.values()) if slot.ready else [],
                menus=contributes.menus, keybindings=contributes.keybindings))
        return PluginCommandSnapshotDTO(gateway_id=self.gateway_id, workspace_id=workspace_id,
                                       publications=publications)

    def gateway_binding_views(self) -> tuple[PluginRuntimeView, ...]:
        return tuple(slot.runtime_view() for slot in self.slots.values() if slot.binding.workspace_id is None)

    @staticmethod
    def _service(key: Slot) -> str:
        return "/".join(part for part in key if part is not None)

    def _watch_exit(self, slot: PluginSlot) -> None:
        assert slot.receipt is not None
        process_id = slot.receipt.process_id
        instance_id = slot.receipt.instance_id
        log_identity = process_log_identity(slot.process)

        async def watch() -> None:
            try:
                await wait_process_exit(process_id)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — 原 owner 边界结算任意失败，并报告安全诊断。
                slot.error = bounded_failure_text(f"插件退出通知失败: {failure_message(error)}")
                report_failure(error, detail=f"插件退出等待失败: binding={slot.binding}", diagnostic_logger=logger)
            else:
                if slot.stopped.is_set():
                    return
                exit_code = None
                if isinstance(slot.process, ManagedProcess):
                    # 系统退出通知不收割 Popen 子进程；在发布 failed 前回收已退出的根。
                    exit_code = slot.process.process.poll()
                    slot.error = f"插件进程已退出: exit_code={exit_code}；需显式重启，不自动重放在途操作"
                else:
                    slot.error = "插件进程已退出；需显式重启，不自动重放在途操作"
                if self.diagnostic_events is not None:
                    await self.diagnostic_events.record("plugin", self._service(self.key(slot.binding)), instance_id,
                        exit_code=exit_code, log_instance=instance_id, log_identity=log_identity)
            slot.state = "failed"
            slot.stopped.set()
            self._publish()

        slot.exit_waiter = asyncio.create_task(watch())

    async def _release_exit_waiter(self, slot: PluginSlot) -> None:
        if slot.exit_waiter is not None:
            slot.exit_waiter.cancel()
            await asyncio.gather(slot.exit_waiter, return_exceptions=True)
            slot.exit_waiter = None

    @staticmethod
    def key(binding: PluginBinding) -> Slot:
        return binding.package_id, binding.plugin_id, binding.workspace_id

    def declaration(self, binding: PluginBinding) -> ServicePluginManifest:
        return self.declaration_with_digest(binding)[0]

    def declaration_with_digest(self, binding: PluginBinding) -> tuple[ServicePluginManifest, str]:
        """让声明、授权与运行槽位使用同一次安装读取的制品身份。"""
        package = self.packages.get(binding.package_id, binding.package_version)
        matches = [plugin for plugin in package.manifest.plugins if plugin.id == binding.plugin_id]
        if len(matches) != 1:
            raise ValueError(f"包不包含插件: {binding.package_id}/{binding.plugin_id}")
        plugin = matches[0]
        if (plugin.instance_scope == "workspace") != (binding.workspace_id is not None):
            raise ValueError("插件绑定与 manifest 固定范围不符")
        return plugin, package.digest

    def validate_target(self, binding: PluginBinding) -> None:
        package = self.packages.get(binding.package_id, binding.package_version)
        # 安装校验整包；运行准入只核当前插件，不能让兄弟插件的环境要求串扰。
        runtimes = {entry.runtime for entry in package.manifest.plugins
                    if entry.id == binding.plugin_id and entry.runtime is not None}
        if runtimes:
            validate_gateway_runtime_target(package.manifest.target, runtimes=runtimes)
            self.packages.validate_runtime_dependencies(binding.package_id, binding.package_version,
                plugin_id=binding.plugin_id)

    def validate(self, payload: dict[str, object]) -> None:
        plugin_sources(payload)
        self.validate_bindings(gateway_plugin_bindings(payload), workspace_id=None,
                               parameters=plugin_parameters(payload))
        self.validate_defaults(payload)

    def validate_defaults(self, payload: dict[str, object]) -> None:
        for binding in workspace_default_bindings(payload):
            package = self.packages.get(binding.package_id, binding.package_version)
            plugin = next((entry for entry in package.manifest.plugins if entry.id == binding.plugin_id), None)
            if plugin is None or plugin.instance_scope != "workspace":
                raise ValueError(f"新建工作区默认值只接受已安装的 workspace 插件: {binding.package_id}/{binding.plugin_id}")

    def validate_bindings(self, bindings: list[PluginBinding], *, workspace_id: str | None,
                          parameters: PluginParameters | None = None,
                          delivered: PluginParameters | None = None) -> None:
        for binding in bindings:
            declaration = self.declaration(binding)
            if declaration.workspace_host_contract_version is not None:
                raise ValueError("进程内团队绑定由原 Workspace 配置 owner 校验")
            previous = self.slots.get(self.key(binding))
            # 关闭旧绑定仍可脱困；新绑定或切版必须在保存前核实制品兼容。
            if declaration.runtime is not None and (binding.enabled or previous is None
                    or previous.binding.package_version != binding.package_version):
                self.validate_target(binding)
            values = (parameters or {}).get(binding.package_id, {}).get(binding.plugin_id, {})
            resolved = (self.private_inputs.resolve(values, package_id=binding.package_id, plugin_id=binding.plugin_id,
                        package_version=binding.package_version,
                        schema=declaration.contributes.configuration)
                        if workspace_id is None else
                        delivered.get(binding.package_id, {}).get(binding.plugin_id, {})
                        if delivered is not None else None)
            validate_plugin_parameters(declaration.contributes.configuration, values, resolved)
        self.skill_sources.validate_plugin_bindings(bindings, self.packages, workspace_id=workspace_id)

    async def apply(self, payload: dict[str, object], revision: str) -> None:
        await self.apply_scope(gateway_plugin_bindings(payload), revision=revision, workspace_id=None,
                               parameters=plugin_parameters(payload))
        await self.apply_observation()

    async def _observation(self, slot: PluginSlot, *, apply: bool = False) -> RuntimeObservationStatus:
        assert slot.receipt is not None and slot.base_url is not None and slot.token is not None
        url = slot.base_url + "/internal/plugin/observation"
        headers = {"X-Local-Token": slot.token}
        desired = ({"instance_id": slot.receipt.instance_id,
            **cast(dict[str, object], self.settings()["observation"])} if apply else None)
        if desired is not None:
            response = await self.client.post(url, headers=headers, json=desired)
        else:
            response = await self.client.get(url, headers=headers)
        response.raise_for_status()
        actual = RuntimeObservationStatus.model_validate(response.json())
        if actual.instance_id != slot.receipt.instance_id:
            raise ValueError("诊断回执不属于原插件实例")
        if desired is not None and (actual.applied_revision != desired["revision"]
            or actual.telemetry.model_dump() != desired["telemetry"]
            or actual.statistics.model_dump() != desired["statistics"]):
            raise ValueError("插件诊断回执没有采用已提交的设置与 revision")
        return actual

    async def apply_observation(self) -> None:
        # 只有配置提交／接管边界发送；逐实例结算，不回滚成功项或重启失败插件。
        for key in tuple(self.slots):
            async with self._locks.setdefault(key, asyncio.Lock()):
                slot = self.slots.get(key)
                if slot is None or slot.state != "ready" or slot.receipt is None:
                    continue
                try:
                    await self._observation(slot, apply=True)
                except (httpx.HTTPError, ValueError, RuntimeError) as error:
                    slot.observation_error = bounded_failure_text(f"诊断应用失败: {failure_message(error)}")
                    report_failure(error, detail=f"插件诊断配置应用失败: slot={key}", diagnostic_logger=logger)
                else:
                    slot.observation_error = None

    async def observation_status(self, workspace_id: str | None) -> list[PluginRuntimeObservationDTO]:
        result = []
        for key in tuple(self.slots):
            async with self._locks.setdefault(key, asyncio.Lock()):
                slot = self.slots.get(key)
                if slot is None or slot.receipt is None or (
                    workspace_id is not None and slot.binding.workspace_id != workspace_id
                ):
                    continue
                actual, error = None, slot.observation_error
                try:
                    if slot.state != "ready":
                        raise RuntimeError(f"插件诊断尚不可用: state={slot.state}")
                    actual = await self._observation(slot)
                except (httpx.HTTPError, ValueError, RuntimeError) as read_error:
                    error = bounded_failure_text(f"诊断状态读取失败: {failure_message(read_error)}")
                result.append(PluginRuntimeObservationDTO(
                    instance=PluginInstanceView.model_validate(slot.receipt.model_dump(exclude={"log_sink"})),
                    observation=actual, error=error,
                ))
        return result

    def workspace_scopes(self) -> set[str]:
        return {scope for _, _, scope in self.slots if scope is not None}

    async def apply_scope(self, entries: list[PluginBinding], *, revision: str, workspace_id: str | None,
                          parameters: PluginParameters | None = None) -> list[PluginSlotStatusDTO]:
        bindings = {self.key(binding): binding for binding in entries}
        if len(bindings) != len(entries) or any(binding.workspace_id != workspace_id for binding in entries):
            raise ValueError("插件绑定必须唯一且属于当前配置 owner 的范围")
        self._require_active()
        window = _StopWindow()
        removed = [key for key in self.slots if key[2] == workspace_id and key not in bindings]

        async def remove(key: Slot) -> PluginSlotStatusDTO | None:
            async with self._binding_lock(key, window):
                # 已提交移除作用于当前绑定；旧实例的迟到回执不能移除其替换者。
                slot = self.slots.get(key)
                if slot is None:
                    return None
                self.skill_sources.remove_plugin(key)
                try:
                    await self._stop(key, slot, window)
                except Exception as error:  # noqa: BLE001 — 已提交移除仍须报告未结清的原句柄。
                    slot.state, slot.error = "failed", failure_message(error)
                    report_failure(error, detail=f"配置已删除，插件原实例尚未完成停止: slot={key}", diagnostic_logger=logger)
                else:
                    slot.state, slot.error = "stopped", None
                    if self.slots.get(key) is slot:
                        del self.slots[key]
                finally:
                    self._publish()
                return PluginSlotStatusDTO.model_validate(slot.describe() | {"revision": revision})

        async def apply_one(binding: PluginBinding) -> PluginSlotStatusDTO:
            values = (parameters or {}).get(binding.package_id, {}).get(binding.plugin_id, {})
            try:
                if (binding.enabled and binding.workspace_id is not None
                        and not self._binding_active(binding)):
                    status = await self._sleep_binding(binding, revision=revision, parameters=values, window=window)
                else:
                    status = await self.apply_binding(binding, revision=revision, parameters=values, window=window)
            except TimeoutError:
                raise
            except (OSError, LookupError, ValueError, RuntimeError, httpx.HTTPError) as error:
                self._require_active()
                # 原来源期望已经提交；恢复失败只撤销本绑定，继续处理兄弟绑定。
                key = self.key(binding)
                previous = self.slots.get(key)
                self.skill_sources.remove_plugin(key)
                slot = (replace(previous, binding=binding, revision=revision, declaration=None,
                    parameters=values, package_digest=None, commands={}) if previous is not None else
                    PluginSlot(binding, revision, None, self.gateway_id, parameters=values, package_digest=None))
                slot.state, slot.error = "failed", bounded_failure_text(f"绑定不可用: {failure_message(error)}")
                slot.stopped.set()
                self.slots[key] = slot
                report_failure(error, detail=f"已提交插件绑定无法恢复: slot={key}", diagnostic_logger=logger)
                self._publish()
                status = slot.describe()
            return PluginSlotStatusDTO.model_validate(status)

        results = await asyncio.gather(*(remove(key) for key in removed),
            *(apply_one(binding) for binding in bindings.values()), return_exceptions=True)
        errors = [item for item in results if isinstance(item, BaseException)]
        if errors:
            raise BaseExceptionGroup("插件配置应用未完成", errors)
        return [item for item in results if isinstance(item, PluginSlotStatusDTO)]

    async def _sleep_binding(self, binding: PluginBinding, *, revision: str,
                             parameters: dict[str, JsonValue], window: _StopWindow,
                             expected_slot: PluginSlot | None = None,
                             expected_sleep_id: str | None = None) -> dict[str, object]:
        """保留已核实的启用绑定，释放空闲 Workspace 的独立插件实例。"""
        key = self.key(binding)
        declaration, digest = self.declaration_with_digest(binding)
        if declaration.runtime is None:
            return await self.apply_binding(binding, revision=revision, parameters=parameters, window=window)
        activated = False
        sleeping_status: dict[str, object] | None = None
        async with self._binding_lock(key, window):
            self._require_active()
            previous = self.slots.get(key)
            if expected_slot is not None and (
                previous is not expected_slot or previous.pending_sleep is None
                or previous.pending_sleep[2] != expected_sleep_id
            ):
                if previous is None:
                    raise RuntimeError("插件休眠候选已被替换")
                return previous.describe()
            if expected_sleep_id is not None and previous is not None:
                previous.pending_sleep = None
            if self._binding_active(binding):
                activated = True
            else:
                parameters_revision = config_revision({"parameters": parameters})
                if (previous is not None and previous.binding.same_execution(binding)
                        and previous.parameters_revision == parameters_revision
                        and previous.state in {"failed", "sleeping"}):
                    # 旧故障只由显式恢复结算。已休眠实例没有活动服务可以探测。
                    previous.binding, previous.revision = binding, revision
                    return previous.describe()
                if previous is not None and previous.in_flight_requests:
                    previous.pending_sleep = revision, parameters.copy(), uuid4().hex, binding
                    sleeping_status = previous.describe()
                elif previous is not None:
                    try:
                        resource_busy = await self._has_user_resources(previous)
                    except (OSError, TypeError, ValueError, RuntimeError, httpx.HTTPError) as error:
                        resource_busy = True
                        previous.error = bounded_failure_text(
                            f"插件资源无法核实，保持实例运行: {failure_message(error)}")
                        report_failure(error, detail=f"插件休眠前资源核验失败: slot={key}", diagnostic_logger=logger)
                    else:
                        if resource_busy:
                            previous.error = "仍有由此插件管理的活动资源，保持实例运行"
                    if self._shutdown_deadline is not None or self._binding_active(binding):
                        return previous.describe()
                    if resource_busy:
                        self._publish()
                        sleeping_status = previous.describe()
                    else:
                        sleeping_status = await self._stop_for_sleep(key, previous, binding, revision,
                            declaration, parameters, digest, window)
                else:
                    slot = PluginSlot(binding, revision, declaration, self.gateway_id, parameters=parameters,
                        package_digest=digest)
                    slot.state = "sleeping"
                    slot.stopped.set()
                    self.slots[key] = slot
                    self._publish()
                    sleeping_status = slot.describe()
        if activated:
            return await self.apply_binding(binding, revision=revision, parameters=parameters, window=window)
        assert sleeping_status is not None
        return sleeping_status

    async def _stop_for_sleep(
        self, key: Slot, previous: PluginSlot, binding: PluginBinding, revision: str,
        declaration: ServicePluginManifest, parameters: dict[str, JsonValue], digest: str,
        window: _StopWindow,
    ) -> dict[str, object]:
        slot = PluginSlot(binding, revision, declaration, self.gateway_id, parameters=parameters,
            package_digest=digest)
        self.skill_sources.remove_plugin(key)
        previous.error = None
        try:
            await self._stop(key, previous, window)
        except Exception as error:
            previous.state = "failed"
            previous.error = bounded_failure_text(f"插件休眠失败: {failure_message(error)}")
            self._publish()
            raise
        slot.state = "sleeping"
        slot.stopped.set()
        self.slots[key] = slot
        self._publish()
        return slot.describe()

    async def _has_user_resources(self, slot: PluginSlot) -> bool:
        if slot.state == "sleeping":
            return False
        binding = slot.binding
        endpoint = None
        path = None
        if (binding.package_id, binding.plugin_id) == ("backyard.developer-tools", "terminal"):
            endpoint, path = self._service_endpoint(slot, "http", websocket=False), "/api/terminals"
        elif (binding.package_id, binding.plugin_id) == ("backyard.developer-tools", "browser"):
            endpoint, path = self._service_endpoint(slot, "http", websocket=False), "/api/browsers"
        if endpoint is None or path is None:
            return False
        response = await self.client.get(endpoint.url + path,
            headers={"X-Local-Token": endpoint.token, "X-Backyard-Workspace-Id": binding.workspace_id or ""},
            timeout=6)
        response.raise_for_status()
        data = response.json().get("data")
        if not isinstance(data, list):
            raise TypeError(f"插件资源清单格式无效: {binding.package_id}/{binding.plugin_id}")
        return any(
            not isinstance(item, dict)
            or item.get("status") not in {"deleted", "closed"}
            or item.get("reconciliation_status") not in {None, "verified"}
            for item in data
        )

    async def hold_service_request(self, binding: PluginBinding, instance_id: str) -> Callable[[], None]:
        """阻止休眠提交切断已准入的插件服务请求。"""
        key = self.key(binding)
        async with self._binding_lock(key, _StopWindow()):
            slot = self._ready_slot(binding, instance_id)
            slot.in_flight_requests += 1
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            slot.in_flight_requests -= 1
            if (slot.in_flight_requests == 0 and slot.pending_sleep is not None
                    and self._shutdown_deadline is None and not self._binding_active(slot.binding)):
                revision, parameters, sleep_id, target = slot.pending_sleep
                asyncio.create_task(self._finish_deferred_sleep(slot, target, revision, parameters, sleep_id),
                    name=f"plugin-idle-release-{slot.binding.plugin_id}")

        return release

    async def _finish_deferred_sleep(
        self, slot: PluginSlot, target: PluginBinding, revision: str, parameters: dict[str, JsonValue], sleep_id: str,
    ) -> None:
        try:
            await self._sleep_binding(target, revision=revision, parameters=parameters, window=_StopWindow(),
                expected_slot=slot, expected_sleep_id=sleep_id)
        except (OSError, LookupError, RuntimeError, TimeoutError, httpx.HTTPError) as error:
            report_failure(error, detail=f"插件迟到的空闲释放失败: slot={self.key(slot.binding)}", diagnostic_logger=logger)

    @asynccontextmanager
    async def _binding_lock(self, key: Slot, window: _StopWindow) -> AsyncIterator[None]:
        lock = self._locks.setdefault(key, asyncio.Lock())
        if time.monotonic() >= window.response:
            raise TimeoutError(f"插件绑定受理期限已到: {key}")
        try:
            async with asyncio.timeout(window.response - time.monotonic()):
                await lock.acquire()
        except TimeoutError as error:
            raise TimeoutError(f"插件绑定排队超时，原实例未结清: {key}") from error
        try:
            yield
        finally:
            lock.release()

    def begin_shutdown(self, deadline: float) -> None:
        self._shutdown_deadline = min(deadline, self._shutdown_deadline or deadline)

    def _require_active(self) -> None:
        if self._closing or self._shutdown_deadline is not None:
            raise RuntimeError("Gateway 正在关闭，不再启动或发布插件")

    async def apply_binding(self, binding: PluginBinding, *, revision: str, restart: RestartPluginRequest | None = None,
                            parameters: dict[str, JsonValue],
                            delivered_parameters: dict[str, JsonValue] | None = None,
                            window: _StopWindow | None = None,
                            verify_restart: Callable[[], Awaitable[None]] | None = None) -> dict[str, object]:
        if is_workspace_host_plugin(binding.package_id, binding.plugin_id):
            raise ValueError("随应用发行的进程内插件由 Workspace 生命周期应用")
        key = self.key(binding)
        window = window or _StopWindow()
        original = self.slots.get(key)
        original_revision = original.revision if original else None
        async with self._binding_lock(key, window):
            self._require_active()
            previous = self.slots.get(key)
            if restart is not None:
                if previous is None or not previous.binding.same_execution(binding):
                    raise ValueError("重启基线已失效，请读取原绑定")
                accepted = previous.restart_receipt
                if accepted and accepted[0].operation_id == restart.operation_id:
                    if accepted[0] != restart:
                        raise ValueError("同一重启操作不能更换目标或实例身份")
                    return accepted[1].model_dump(mode="json")
                if previous.closing is not None and not previous.closing.done():
                    raise ValueError("原插件正在停止，拒绝重复重启")
                if (previous is not original or previous.revision != original_revision
                        or (restart.gateway_id, restart.workspace_id, restart.package_id, restart.package_version,
                            restart.plugin_id, restart.revision) != (self.gateway_id, binding.workspace_id,
                            binding.package_id, binding.package_version, binding.plugin_id, previous.revision)
                        or revision != restart.revision):
                    raise ValueError("插件实例或配置修订已变化，拒绝重启")
                if restart.expected_instance_id is not None:
                    if not previous.ready or previous.receipt is None or previous.receipt.instance_id != restart.expected_instance_id:
                        raise ValueError("插件实际实例已变化，拒绝重启")
                elif previous.state != "failed" or previous.attempt_id != restart.expected_attempt_id:
                    raise ValueError("插件失败尝试已变化，拒绝恢复")
            values = parameters
            parameters_revision = config_revision({"parameters": values})
            same_parameters = (
                previous is not None
                and previous.binding.same_execution(binding)
                and previous.parameters_revision == parameters_revision
                and previous.state != "sleeping"
                and not restart
            )
            hooks = self.contribution_hooks
            current = previous.runtime_view() if previous is not None and hooks is not None else None
            reconcile = (
                current is not None and current.ready and current.binding.same_execution(binding)
                and not restart and hooks is not None
                and (hooks.needs_adoption_reconcile(current) if same_parameters
                     else hooks.handles_parameter_change(current, previous.parameters, values))
            )
            # revision 已由原配置 owner 核验；无关配置提交不要求给插件重复交接。
            if same_parameters:
                assert previous is not None
                # 接管的 ready 实例在此恢复贡献；失败绑定不能借无关配置提交补发。
                if previous.state == "ready":
                    self.skill_sources.publish_plugin(binding, self.packages)
                if not reconcile:
                    previous.binding = binding
                    previous.parameters = values
                    previous.revision = revision
                    self._publish()
                    return previous.describe()
            declaration, package_digest = self.declaration_with_digest(binding)
            if restart and (not binding.enabled or declaration.runtime is None):
                raise ValueError("只有已开启的代码插件可以重启")
            if reconcile:
                assert hooks is not None and previous is not None and current is not None
                candidate = PluginSlot(binding, revision, declaration, self.gateway_id, parameters=values,
                    package_digest=previous.package_digest)
                runtime_parameters = await self._start_parameters(candidate, delivered_parameters)
                try:
                    await hooks.reconcile(current, runtime_parameters, revision)
                except (httpx.HTTPError, ValueError, RuntimeError) as error:
                    previous.error = bounded_failure_text(f"插件贡献协调失败: {failure_message(error)}")
                    report_failure(error, detail=f"插件贡献协调失败: slot={key}", diagnostic_logger=logger)
                else:
                    previous.error = None
                previous.binding = binding
                previous.parameters = values
                previous.parameters_revision = parameters_revision
                previous.revision = revision
                self._persist_record(key, previous)
                self._publish()
                return previous.describe()
            slot = PluginSlot(binding, revision, declaration, self.gateway_id, parameters=values,
                package_digest=package_digest,
                log_id=previous.log_id if previous is not None and not binding.enabled else None)
            runtime_parameters: dict[str, JsonValue] = {}
            # 在撤旧准入和停旧之前校验；同一份解析结果只交给本次新进程。
            if previous is not None and binding.enabled and declaration.runtime is not None:
                runtime_parameters = await self._start_parameters(slot, delivered_parameters)
            if verify_restart is not None:
                await verify_restart()
                self._require_active()
                if self.slots.get(key) is not previous:
                    raise ValueError("原插件实例已变化，拒绝停止替换实例")
            if previous is not None:
                if not previous.binding.same_execution(binding):
                    self.skill_sources.remove_plugin(key)
                previous_version = previous.process_version or previous.binding.package_version
                try:
                    await self._stop(key, previous, window)
                except Exception as error:  # noqa: BLE001 — 原 owner 边界结算任意失败，并报告安全诊断。
                    # 期望已提交，实际句柄／回执仍属于旧实例；同一输入不得再次尝试替换。
                    # 原生关闭可能仍在途，沿用同一对象接收迟到的原句柄结算。
                    if restart is not None:
                        previous.attempt_id = slot.attempt_id
                    slot = previous
                    slot.binding, slot.revision, slot.declaration = binding, revision, declaration
                    slot.parameters, slot.parameters_revision = values, parameters_revision
                    slot.state, slot.commands = "failed", {}
                    slot.error = bounded_failure_text(
                        f"停止原实例失败（原运行版本 {previous_version}；未启动新实例）: {failure_message(error)}")
                    report_failure(error, detail=f"插件旧实例停止失败，拒绝并行启动: slot={key}", diagnostic_logger=logger)
                    self._publish()
                    return slot.complete_restart(restart)
            self._require_active()
            if verify_restart is not None:
                await verify_restart()
                self._require_active()
                if self.slots.get(key) is not original:
                    raise ValueError("原插件实例已变化，拒绝重启替换实例")
            self.slots[key] = slot
            private_values: tuple[str, ...] = ()
            stage = "启动实例" if binding.enabled and declaration.runtime is not None else "发布贡献"
            try:
                if binding.enabled and declaration.runtime is not None:
                    # 冷恢复的失败属于这个绑定，不阻断 Gateway 或其它插件。
                    if previous is None:
                        runtime_parameters = await self._start_parameters(slot, delivered_parameters)
                    private_values = tuple(value for value in runtime_parameters.values() if isinstance(value, str))
                    if key == _DESKTOP_SLOT:
                        await self._require_desktop_available()
                    self._require_active()
                    slot.starting = asyncio.create_task(self._start(key, slot, parameters=runtime_parameters))
                    try:
                        await slot.starting
                    finally:
                        slot.starting = None
                self._require_active()
                stage = "发布贡献"
                self.skill_sources.publish_plugin(binding, self.packages)
            except asyncio.CancelledError:
                slot.state, slot.error = "failed", f"{stage}被取消；需显式重启"
                raise
            except BaseExceptionGroup as error:
                private_values += (slot.token,) if slot.token else ()
                slot.state, slot.error = "failed", bounded_failure_text(f"{stage}失败: {failure_message(error, secrets=private_values)}")
                report_failure(error, detail=f"插件启动及清理失败: slot={key}", diagnostic_logger=logger, secrets=private_values)
                raise
            except Exception as error:  # noqa: BLE001 — 原 owner 边界结算任意失败，并报告安全诊断。
                private_values += (slot.token,) if slot.token else ()
                slot.state, slot.error = "failed", bounded_failure_text(f"{stage}失败: {failure_message(error, secrets=private_values)}")
                report_failure(error, detail=f"插件启动或贡献发布失败: slot={key}", diagnostic_logger=logger, secrets=private_values)
            finally:
                self._publish()
            return slot.complete_restart(restart)

    def _record(self, key: Slot) -> Path:
        # 标识编码固定，包版本不参与槽位或进程发现身份。
        from hashlib import sha256

        identity = sha256(json.dumps([self.gateway_id, *key]).encode()).hexdigest()
        return self.directory / f"{identity}.json"

    def _persist_record(self, key: Slot, slot: PluginSlot) -> None:
        if slot.receipt is None or slot.base_url is None or slot.token is None:
            raise RuntimeError("插件实例缺少持久接管身份")
        record = _ProcessRecord(
            binding=slot.binding,
            revision=slot.revision,
            parameters_revision=slot.parameters_revision,
            process_id=slot.receipt.process_id,
            created_at=psutil.Process(slot.receipt.process_id).create_time(),
            instance_id=slot.receipt.instance_id,
            base_url=slot.base_url,
            token=slot.token,
        )
        atomic_write_private(self._record(key), record.model_dump_json(), sync_file=False, sync_directory=False)

    def _check_receipt(self, slot: PluginSlot, receipt: PluginInstanceStatus, instance_id: str) -> None:
        assert slot.declaration is not None
        binding, plugin = slot.binding, slot.declaration
        expected = (self.gateway_id, binding.package_id, binding.package_version, binding.plugin_id, plugin.instance_scope,
                    binding.workspace_id, instance_id, 1, 1, "ready")
        actual = (receipt.gateway_id, receipt.package_id, receipt.package_version, receipt.plugin_id, receipt.instance_scope,
                  receipt.workspace_id, receipt.instance_id, receipt.management_protocol_version,
                  receipt.extension_contract_version, receipt.status)
        expected_services = {
            service.service_id: PluginServiceDescriptor.model_validate(service.model_dump()).model_dump()
            for service in plugin.contributes.services
        }
        actual_services = {service.service_id: service.model_dump() for service in receipt.services}
        if actual != expected or actual_services != expected_services:
            raise ValueError("插件 ready 身份、合同或服务清单与精确绑定不符")
        missing = {"status", "shutdown", "observation"} - set(receipt.capabilities)
        if missing:
            raise ValueError("插件缺少必需管理能力: " + ", ".join(sorted(missing)))

    async def _start_parameters(
        self, slot: PluginSlot, delivered_parameters: dict[str, JsonValue] | None,
    ) -> dict[str, JsonValue]:
        assert slot.declaration is not None
        self.validate_target(slot.binding)
        values = slot.parameters
        if slot.binding.workspace_id is None:
            values = self.private_inputs.resolve(values, package_id=slot.binding.package_id,
                plugin_id=slot.binding.plugin_id, package_version=slot.binding.package_version, schema=slot.declaration.contributes.configuration)
        elif requires_private_delivery(values, slot.declaration.contributes.configuration):
            if delivered_parameters is not None:
                values = delivered_parameters
            else:
                if self.workspace_parameters is None:
                    raise RuntimeError("Workspace 插件私有参数尚未接入原配置 owner")
                values = await self.workspace_parameters(slot.binding, slot.revision)
        validate_plugin_parameters(slot.declaration.contributes.configuration, slot.parameters, values)
        return values

    @asynccontextmanager
    async def website_fill_delivery(self) -> AsyncIterator[None]:
        # 与桌面插件的启停共用原槽锁。停止未结清时，即使已撤销路由也不可交付秘密。
        async with self._locks.setdefault(_DESKTOP_SLOT, asyncio.Lock()):
            desktop = self.slots.get(_DESKTOP_SLOT)
            if desktop is not None and (desktop.process is not None or desktop.ready):
                raise PermissionError("电脑操作插件仍在运行，请先关闭并确认它已停止，再填充网站账号")
            yield

    async def _require_desktop_available(self) -> None:
        # 只在桌面进程启动前查询原浏览器 owner。隔离期覆盖填充完成后到原 Context 关闭。
        for browser in tuple(self.slots.values()):
            binding = browser.binding
            if (binding.package_id, binding.plugin_id) != ("backyard.developer-tools", "browser") or browser.process is None:
                continue
            if not browser.ready or not binding.workspace_id:
                raise RuntimeError("无法核实浏览器的登录隔离状态，请先确认浏览器进程已停止")
            endpoint = self._service_endpoint(browser, "http", websocket=False)
            response = await self.client.get(endpoint.url + "/api/browsers/website-fill",
                headers={"X-Local-Token": endpoint.token, "X-Backyard-Workspace-Id": binding.workspace_id,
                         "X-Backyard-Resource-Owner": "gateway-website-fill"}, timeout=6)
            response.raise_for_status()
            if response.json()["data"]["isolated"] is not False:
                raise RuntimeError("浏览器仍在独占登录，请停止该浏览器后重启电脑操作插件")

    async def _start(self, key: Slot, slot: PluginSlot, *, parameters: dict[str, JsonValue]) -> None:
        assert slot.declaration is not None
        record_path = self._record(key)
        if record_path.exists():
            raise RuntimeError("原插件进程发现记录尚未接管，拒绝重复启动；需重启所属运行时")
        instance_id, token = uuid4().hex, secrets.token_urlsafe(32)
        port = allocate_local_port()
        slot.state, slot.base_url, slot.token = "starting", f"http://127.0.0.1:{port}", token
        self._publish()
        environment = _local_child_environment()
        environment["BACKYARD_PROJECT_ROOT"] = str(get_project_root())
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment["BACKYARD_RUNTIME_CONTROL_TOKEN"] = token
        environment["BACKYARD_PLUGIN_GATEWAY_PID"] = str(os.getpid())
        environment["BACKYARD_PLUGIN_PORT"] = str(port)
        for key_name in ("WORKSPACE_ROOT", "BACKYARD_WORKSPACE_ID", "BACKYARD_PLUGIN_WORKSPACE"):
            environment.pop(key_name, None)
        if slot.binding.workspace_id is not None:
            root = self.workspace_root(slot.binding.workspace_id)
            if slot.binding.package_id == "backyard.developer-tools" and slot.binding.plugin_id in {"terminal", "browser"}:
                environment["BACKYARD_PLUGIN_WORKSPACE"] = plugin_workspace_paths(
                    root, workspace_id=slot.binding.workspace_id, plugin_id=slot.binding.plugin_id, instance_id=instance_id,
                )
            environment["WORKSPACE_ROOT"] = str(root)
            environment["BACKYARD_WORKSPACE_ID"] = slot.binding.workspace_id
        environment["BACKYARD_PLUGIN_INSTANCE"] = PluginRuntimeIdentity.model_validate({
            **slot.binding.model_dump(exclude={"enabled", "pinned"}), "gateway_id": self.gateway_id,
            "instance_scope": slot.declaration.instance_scope,
            "instance_id": instance_id, "management_protocol_version": 1, "extension_contract_version": 1,
            "services": [service.model_dump() for service in slot.declaration.contributes.services]}).model_dump_json()
        # v1 保留既有必需字段；SDK 只提取执行描述，展示与权限仍由宿主负责。
        environment["BACKYARD_PLUGIN_COMMANDS"] = json.dumps([
            command.model_dump(mode="json") for command in slot.declaration.contributes.commands
        ])
        environment["BACKYARD_PLUGIN_CHANNELS"] = json.dumps([
            channel.model_dump(mode="json") for channel in slot.declaration.contributes.channels
        ], ensure_ascii=False)
        environment["BACKYARD_PLUGIN_PARAMETERS"] = json.dumps(parameters, ensure_ascii=False)
        environment["BACKYARD_RUNTIME_LOGGING"] = json.dumps(self.settings()["logging"])
        environment["BACKYARD_RUNTIME_OBSERVATION"] = json.dumps({"instance_id": instance_id,
            **cast(dict[str, object], self.settings()["observation"])})
        root = self.packages.package_root(slot.binding.package_id, slot.binding.package_version)
        python_executable = resolve_python_executable()
        if slot.binding.package_id == "backyard.developer-tools" and slot.binding.plugin_id == "debugging":
            environment["BACKYARD_PYTHON_BIN"] = (
                native_process_path(python_executable) if os.name == "nt" else str(python_executable)
            )
        working_directory = self.directory / instance_id
        working_directory.mkdir(parents=True, exist_ok=True)
        entrypoint = slot.declaration.entrypoint
        assert entrypoint is not None
        if slot.declaration.runtime == "python":
            executable = (
                native_process_path(python_executable) if os.name == "nt" else str(python_executable)
            )
            site_packages = self.packages.python_site_packages(
                slot.binding.package_id, slot.binding.package_version, plugin_id=slot.binding.plugin_id,
            )
            environment.pop("PYTHONPATH", None)
            if site_packages is not None:
                environment["PYTHONPATH"] = (
                    native_process_path(site_packages) if os.name == "nt" else str(site_packages)
                )
            environment["PYTHONNOUSERSITE"] = "1"
        else:
            node_executable = os.environ.get("BACKYARD_NODE_BIN")
            if not node_executable or not Path(node_executable).is_absolute():
                raise ValueError("Node 插件需要已配置的绝对 BACKYARD_NODE_BIN，不临时发现或下载")
            executable = node_executable or ""
            environment.pop("NODE_PATH", None)
        log_file = self.logs.open("service-plugin", instance_id)
        slot.log_id = runtime_log_id(self.logs.path_for("service-plugin", instance_id))
        script_path = root / entrypoint[0]
        if slot.declaration.runtime == "python" and os.name == "nt":
            script_path = Path(native_process_path(script_path))
        process = _spawn_logged_process([executable, str(script_path), *entrypoint[1:]],
            log_file=log_file, cwd=working_directory, env=environment, detached=True)
        del environment["BACKYARD_PLUGIN_PARAMETERS"]
        slot.process = ManagedProcess(process, log_file)
        slot.process_version = slot.binding.package_version
        deadline = time.monotonic() + 10
        try:
            while True:
                if not slot.process.is_alive():
                    raise RuntimeError(f"插件在 ready 前退出: exit_code={process.poll()}")
                try:
                    response = await self.client.get(slot.base_url + "/internal/plugin/status",
                        headers={"X-Local-Token": token}, timeout=max(0.01, deadline - time.monotonic()))
                except httpx.ConnectError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("插件未在启动期限内 ready") from None
                    await asyncio.sleep(0.025)
                    continue
                response.raise_for_status()
                receipt = PluginInstanceStatus.model_validate(response.json())
                self._check_receipt(slot, receipt, instance_id)
                slot.commands = await self._command_registrations(slot, instance_id, slot.base_url, token)
                slot.process.confirm_service_identity(receipt.process_id)
                slot.receipt = receipt
                self._require_active()
                slot.state = "ready"
                hooks = self.contribution_hooks
                if hooks is not None:
                    instance = slot.runtime_view()
                    if await hooks.activate(instance):
                        await hooks.reconcile(instance, parameters, slot.revision)
                self._require_active()
                self._persist_record(key, slot)
                if self.diagnostic_events is not None:
                    await self.diagnostic_events.recovered("plugin", self._service(key))
                self._watch_exit(slot)
                return
        except BaseException as error:
            if self.diagnostic_events is not None and isinstance(error, Exception):
                await self.diagnostic_events.record("plugin", self._service(key), instance_id, restart_failed=True,
                    exit_code=process.poll(), log_instance=instance_id, log_identity=process_log_identity(slot.process))
            try:
                await run_cleanup_shielded(lambda: self._stop(key, slot))
            except Exception as cleanup_error:  # noqa: BLE001 — 保留启动与回收两个原始失败。
                raise BaseExceptionGroup(
                    f"插件启动失败: {error}；原进程回收失败: {cleanup_error}；目标进程未结清",
                    [error, cleanup_error]) from None
            raise

    async def _adopt(self, record: _ProcessRecord) -> PluginSlot | None:
        address = urlsplit(record.base_url)
        if (address.scheme != "http" or address.hostname != "127.0.0.1" or address.port is None
            or address.username or address.password or address.path not in {"", "/"}
            or address.query or address.fragment):
            raise ValueError("插件接管记录不属于精确本机实例")
        try:
            process = psutil.Process(record.process_id)
            created_at = process.create_time()
        except psutil.NoSuchProcess:
            return None
        if created_at != record.created_at:
            logger.info("插件原进程已退出，退役接管记录: pid=%d instance_id=%s",
                        record.process_id, record.instance_id)
            return None
        original = AdoptedManagedProcess(record.process_id)
        if not original.is_alive():
            return None
        declaration, digest = self.declaration_with_digest(record.binding)
        slot = PluginSlot(record.binding, record.revision, declaration, self.gateway_id, package_digest=digest)
        slot.parameters_revision = record.parameters_revision
        try:
            response = await self.client.get(record.base_url + "/internal/plugin/status",
                headers={"X-Local-Token": record.token})
            response.raise_for_status()
            receipt = PluginInstanceStatus.model_validate(response.json())
            if receipt.process_id != record.process_id:
                raise ValueError("插件回执 PID 与原创建进程不符")
            if receipt.status != "ready":
                raise ValueError(f"插件尚不可接管: {receipt.status}")
            self._check_receipt(slot, receipt, record.instance_id)
            slot.commands = await self._command_registrations(slot, record.instance_id, record.base_url, record.token)
        except (ValueError, httpx.HTTPError) as error:
            if original.release_if_exited():
                return None
            # 发现记录只能保留占用；管理身份未确认前无权发信号或发布贡献。
            slot.process, slot.process_version = original, record.binding.package_version
            slot.state, slot.adoption_unverified = "failed", True
            slot.stopped.set()
            slot.error = bounded_failure_text(f"原插件接管未核实: {failure_message(error)}")
            report_failure(error, detail=f"未接管插件: {record.instance_id}", diagnostic_logger=logger)
            return slot
        ownership = self.logs.adopt("service-plugin", receipt.instance_id,
            {"pid": receipt.process_id, "log_sink": receipt.log_sink})
        slot.log_id = runtime_log_id(ownership.path)
        slot.process = AdoptedManagedProcess(receipt.process_id, ownership)
        slot.process_version = record.binding.package_version
        slot.receipt, slot.base_url, slot.token, slot.state = receipt, record.base_url, record.token, "ready"
        if self.contribution_hooks is not None:
            await self.contribution_hooks.activate(slot.runtime_view())
        self._watch_exit(slot)
        return slot

    async def _command_registrations(self, slot: PluginSlot, instance_id: str, base_url: str,
                                     token: str) -> dict[str, PluginCommandRegistration]:
        assert slot.declaration is not None
        if not slot.declaration.contributes.commands:
            return {}
        response = await self.client.get(base_url + "/internal/plugin/commands", headers={"X-Local-Token": token})
        response.raise_for_status()
        registered = PluginCommandRegistrationsDTO.model_validate(response.json())
        expected = {command.id: command.handler for command in slot.declaration.contributes.commands}
        if (registered.instance_id != instance_id or len(registered.commands) != len(expected)
            or {item.command_id: item.handler for item in registered.commands} != expected
            or len({item.registration_id for item in registered.commands}) != len(expected)):
            raise ValueError("插件命令实际注册与精确清单或实例不符")
        return {item.command_id: item for item in registered.commands}

    async def adopt(self) -> None:
        """只恢复原 owner 交付的进程句柄，之后按当前配置处理停用或移除。"""
        if not self.directory.exists():
            return
        adopted: dict[Slot, PluginSlot] = {}
        try:
            for path in self.directory.glob("*.json"):
                with open_private_file(path) as stream:
                    record = _ProcessRecord.model_validate_json(stream.read())
                key = self.key(record.binding)
                if path != self._record(key):
                    raise ValueError("插件进程发现记录与原槽位不符")
                slot = await self._adopt(record)
                if slot is None:
                    path.unlink()
                else:
                    adopted[key] = slot
        except BaseException:
            # 候选未完成接管，不关闭旧 Gateway 仍持有的实例。
            for slot in adopted.values():
                await self._release_exit_waiter(slot)
                assert slot.process is not None
                slot.process.detach()
            raise
        self.slots.update(adopted)
        self._publish()

    async def _stop(self, key: Slot, slot: PluginSlot, window: _StopWindow | None = None) -> None:
        window = window or _StopWindow(outer=self._shutdown_deadline or float("inf"))
        if time.monotonic() >= window.deadline:
            raise TimeoutError(f"插件关闭总期限已到，退出尚未核实: {key}")
        if slot.closing is None or slot.closing.done():
            slot.stopped.set()
            slot.close_deadline = window.short
            slot.closing = asyncio.create_task(self._stop_process(key, slot, window))
            slot.closing.add_done_callback(self._report_stop_failure)
        closing = slot.closing

        async def observe() -> None:
            # 到期仅结束观察；正在执行的原生操作仍占用原槽位。
            while not closing.done():
                # 初始按短期限等待。原实例及时受理后才改用业务收尾期限。
                remaining = min(window.deadline, slot.close_deadline) - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"插件关闭总期限已到，退出尚未核实: {key}")
                await asyncio.wait({closing}, timeout=remaining)
            closing.result()

        await run_cleanup_shielded(observe, propagate_cancel=True)

    @staticmethod
    def _report_stop_failure(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            report_failure(error, detail="原插件停止任务失败", diagnostic_logger=logger)

    async def _stop_process(self, key: Slot, slot: PluginSlot, window: _StopWindow) -> None:
        retry = slot.state == "failed"
        if slot.process is not None:
            slot.state = "stopping"
        self._publish()
        errors: list[Exception] = []
        if self.contribution_hooks is not None and slot.receipt is not None and not slot.contributions_released:
            try:
                async with asyncio.timeout(window.response - time.monotonic()):
                    await self.contribution_hooks.deactivate(slot.runtime_view())
                    slot.contributions_released = True
            except Exception as error:  # noqa: BLE001 — 撤销失败仍需回收原进程。
                errors.append(RuntimeError(f"插件贡献释放失败: {failure_message(error)}"))
                errors[-1].__cause__ = error
        try:
            async with asyncio.timeout(window.response - time.monotonic()):
                await self._release_exit_waiter(slot)
        except TimeoutError as error:
            errors.append(TimeoutError("插件退出观察释放超时"))
            errors[-1].__cause__ = error

        process = slot.process
        if process is not None:
            shutdown_error: Exception | None = None
            accepted_at = None
            released = retry and process.release_if_exited()
            if slot.adoption_unverified and not released:
                slot.state = "failed"
                raise RuntimeError("原插件接管身份未核实，保留占用并拒绝终止")
            if not released and not (retry and process.close_failure is not None) and process.is_alive() and slot.receipt is not None:
                try:
                    if time.monotonic() >= window.response:
                        raise TimeoutError("插件关闭受理期限已到")
                    async with asyncio.timeout(window.response - time.monotonic()):
                        response = await self.client.post(str(slot.base_url) + "/internal/plugin/shutdown",
                            headers={"X-Local-Token": str(slot.token)}, timeout=None)
                        response.raise_for_status()
                        receipt = PluginShutdownDTO.model_validate(response.json())
                        if (receipt.accepted, receipt.process_id, receipt.instance_id) != (
                            True, slot.receipt.process_id, slot.receipt.instance_id,
                        ):
                            raise ValueError("插件 shutdown 回执与原实例不符")
                        now = time.monotonic()
                        if now > window.response:
                            raise TimeoutError("插件 shutdown 回执迟到")
                        accepted_at = now
                except (httpx.HTTPError, TimeoutError, ValueError) as error:
                    shutdown_error = error
            try:
                if not released:
                    budget = window.process(accepted_at)
                    slot.close_deadline = budget.final
                    await run_sync_shielded(process.close, budget=budget)
            except Exception as error:  # noqa: BLE001 — 核实失败时保留原进程引用。
                errors.append(error)
            else:
                slot.process = None
                slot.process_version = None
                if self.slots.get(key) is slot:
                    self._record(key).unlink(missing_ok=True)
            if shutdown_error is not None:
                result = "已核实退出" if slot.process is None else "尚未核实退出"
                errors.append(RuntimeError(f"插件 shutdown 回执失败；原进程{result}"))
                errors[-1].__cause__ = shutdown_error
        slot.state = "failed" if errors or slot.state == "failed" and slot.error else "stopped"
        self._publish()
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup(f"插件停止多个阶段失败: {key}", errors)

    def _ready_slot(self, binding: PluginBinding, instance_id: str | None) -> PluginSlot:
        slot = self.slots.get(self.key(binding))
        if slot is None or not slot.binding.same_execution(binding):
            raise LookupError("插件绑定不可用或版本已切换")
        if not slot.ready or slot.receipt is None:
            raise LookupError(f"插件尚未就绪: state={slot.state}, error={slot.error}")
        if instance_id is not None and slot.receipt.instance_id != instance_id:
            raise LookupError("插件实例已失效，不改投同名新实例")
        return slot

    def gateway_plugin_instance(self, package_id: str, plugin_id: str) -> PluginRuntimeView:
        slot = self.slots.get((package_id, plugin_id, None))
        if slot is None:
            raise LookupError("当前 Gateway 插件绑定不存在")
        return self._ready_slot(slot.binding, None).runtime_view()

    @staticmethod
    def _channel_endpoint(instance: PluginRuntimeView, suffix: str, request_id: str | None) -> tuple[str, dict[str, str]]:
        if not instance.ready:
            raise LookupError("原通道插件实例已失效")
        slot = instance._slot
        assert slot.base_url is not None and slot.token is not None
        headers = {"X-Local-Token": slot.token}
        if request_id is not None:
            headers["X-Request-ID"] = request_id
        return slot.base_url + "/internal/plugin/channels" + suffix, headers

    async def request_channel_plugin(
        self, instance: PluginRuntimeView, endpoint: Literal["registrations", "accounts/reconcile", "registration-flows"],
        *, payload: dict[str, object] | None = None, request_id: str | None = None,
    ) -> httpx.Response:
        suffix = "" if endpoint == "registrations" else "/" + endpoint
        url, headers = self._channel_endpoint(instance, suffix, request_id)
        if endpoint == "registrations":
            return await self.client.get(url, headers=headers)
        return await self.client.post(url, headers=headers, json=payload, timeout=None)

    @asynccontextmanager
    async def stream_channel_plugin(
        self, instance: PluginRuntimeView, endpoint: Literal["events", "send"],
        *, payload: dict[str, object] | None = None, request_id: str | None = None,
    ) -> AsyncIterator[httpx.Response]:
        url, headers = self._channel_endpoint(instance, "/" + endpoint, request_id)
        async with self.client.stream("GET" if endpoint == "events" else "POST", url,
                                      headers=headers, json=payload, timeout=None) as response:
            yield response

    def command_registrations(self, binding: PluginBinding, instance_id: str) -> PluginCommandRegistrationsDTO:
        slot = self._ready_slot(binding, instance_id)
        return PluginCommandRegistrationsDTO(instance_id=instance_id, commands=list(slot.commands.values()))

    def command_endpoint(
        self, binding: PluginBinding, *, instance_id: str, command_id: str,
        registration_id: str, request_id: str, cancel: bool,
    ) -> PluginCommandEndpoint:
        slot = self._ready_slot(binding, instance_id)
        registered = slot.commands.get(command_id)
        if registered is None or registered.registration_id != registration_id:
            raise LookupError("原具名命令注册已失效或未声明")
        assert slot.declaration is not None and slot.base_url is not None and slot.token is not None
        arguments_validator, result_validator = slot.command_validators[command_id]
        operation = "cancel" if cancel else "call"
        return PluginCommandEndpoint(
            httpx.URL(f"{slot.base_url}/internal/plugin/commands/{operation}"),
            {"X-Local-Token": slot.token, "X-Request-ID": request_id},
            slot.stopped,
            arguments_validator, result_validator,
        )

    @staticmethod
    def _service_endpoint(slot: PluginSlot, service_id: str, *, websocket: bool) -> PluginServiceEndpoint:
        assert slot.receipt is not None
        service = next((service for service in slot.receipt.services if service.service_id == service_id), None)
        if service is None:
            raise LookupError("插件未导出此服务")
        if websocket != (service.protocol in {"websocket", "dap"}):
            raise LookupError("连接传输与插件声明的服务协议不符")
        assert slot.base_url is not None and slot.token is not None and slot.package_digest is not None
        return PluginServiceEndpoint(slot.base_url + "/services/" + service_id, slot.token,
            slot.stopped, slot.receipt.instance_id, slot.package_digest)

    def service_endpoint(self, binding: PluginBinding, *, service_id: str, instance_id: str | None,
                         websocket: bool = False) -> PluginServiceEndpoint:
        return self._service_endpoint(self._ready_slot(binding, instance_id), service_id, websocket=websocket)

    async def wait_for_service_endpoint(self, binding: PluginBinding, *, service_id: str) -> PluginServiceEndpoint:
        """观察者等原生命周期发布端点，不启动实例或改投其它版本。"""
        key = self.key(binding)
        seen = False
        while True:
            changed = self.changed
            slot = self.slots.get(key)
            if slot is None:
                if seen:
                    raise LookupError("插件绑定已移除")
            else:
                seen = True
                if (not slot.binding.same_execution(binding)
                        or slot.state not in {"starting", "stopping", "stopped"}
                        or slot.declaration is not None and slot.declaration.runtime is None):
                    return self.service_endpoint(binding, service_id=service_id, instance_id=None)
            await changed.wait()

    def observation_endpoint(
        self, key: Slot, *, service_id: str, observation_id: str,
    ) -> tuple[PluginServiceEndpoint, list[str]]:
        slot = self.slots.get(key)
        if slot is None or not slot.binding.enabled:
            raise PluginObservationUnavailable(404, "插件观察未找到当前启用的安装绑定")
        if slot.state in {"stopped", "stopping", "waiting", "starting"} or slot.stopped.is_set():
            raise PluginObservationUnavailable(503, "插件观察的运行实例尚未就绪")
        if slot.declaration is None:
            raise PluginObservationUnavailable(409, "插件观察的安装声明不可用")
        declaration = next((item for service in slot.declaration.contributes.services if service.service_id == service_id
                            for item in service.observations if item.id == observation_id), None)
        if declaration is None:
            raise PluginObservationUnavailable(404, "插件服务未声明该观察入口")
        if not slot.ready:
            raise LookupError(f"插件尚未就绪: state={slot.state}, error={slot.error}")
        return self._service_endpoint(slot, service_id, websocket=False), declaration.query

    def debugger_contributions(self, workspace_id: str) -> list[dict[str, object]]:
        debuggers: list[dict[str, object]] = []
        for slot in self.slots.values():
            binding, receipt = slot.binding, slot.receipt
            if (binding.workspace_id != workspace_id or not slot.ready or slot.declaration is None
                    or slot.process is None or not slot.process.is_alive() or receipt is None):
                continue
            services = {item.service_id for item in receipt.services
                        if item.service_type == "debug" and item.protocol == "dap"}
            for debugger in slot.declaration.contributes.debuggers:
                if debugger.service_id in services and (debugger.type != "debugpy" or self._debugpy_available):
                    debuggers.append({
                        **debugger.model_dump(mode="json"),
                        "registration_id": f"node-debugger:{receipt.instance_id}:{slot.revision}:{debugger.type}",
                        "gateway_id": self.gateway_id, "workspace_id": workspace_id,
                        "package_id": binding.package_id, "plugin_id": binding.plugin_id,
                        "package_version": binding.package_version, "package_digest": slot.package_digest,
                        "instance_id": receipt.instance_id, "contract_version": 1,
                        "declaration_revision": slot.revision,
                    })
        return sorted(debuggers, key=lambda item: (str(item["package_id"]), str(item["plugin_id"]), str(item["type"])))

    def debug_control_endpoint(
        self, binding: PluginBinding, instance_id: str | None,
    ) -> tuple[PluginServiceEndpoint, dict[str, object]]:
        slot = self._ready_slot(binding, instance_id)
        endpoint = self._service_endpoint(slot, "dap", websocket=True)
        assert slot.receipt is not None and slot.declaration is not None and slot.base_url is not None
        debuggers = [item for item in slot.declaration.contributes.debuggers
                     if item.type != "debugpy" or self._debugpy_available]
        if not any(item.service_id == "dap" for item in debuggers):
            raise LookupError("插件未声明可用的 DAP 调试器服务")
        return replace(endpoint, url=slot.base_url + "/debug-runtime"), {
            "version": 1, "type": "ready", "gateway_id": self.gateway_id,
            "workspace_id": binding.workspace_id, "package_id": binding.package_id,
            "plugin_id": binding.plugin_id, "package_version": binding.package_version,
            "package_digest": endpoint.package_digest,
            "extension_contract_version": slot.receipt.extension_contract_version,
            "declaration_revision": slot.revision,
            "instance_id": endpoint.instance_id, "service_id": "dap", "contract_version": 1,
            "debuggers": [debugger.model_dump(mode="json") for debugger in debuggers],
        }

    def references(self, package_id: str, version: str) -> list[str]:
        return [
            f"runtime:{slot.binding.plugin_id}:{slot.binding.workspace_id or 'gateway'}"
            for slot in self.slots.values()
            if slot.process is not None and slot.binding.package_id == package_id
            and slot.process_version == version]

    def release_uninstalled(self, package_id: str, version: str) -> None:
        # 卸载已核全部真实引用；释放无进程的旧诊断，不能阻断以后重新绑定同一版本。
        for key, slot in tuple(self.slots.items()):
            if (slot.binding.package_id == package_id and slot.binding.package_version == version
                    and slot.process is None):
                del self.slots[key]
        self._publish()

    async def close(self, *, preserve: Literal["none", "adopted", "all"] = "none") -> None:
        self._closing = True
        window = _StopWindow(outer=self._shutdown_deadline or float("inf"))
        self.begin_shutdown(window.deadline)
        for slot in self.slots.values():
            slot.stopped.set()

        async def settle(key: Slot, slot: PluginSlot) -> None:
            if slot.starting is not None and not slot.starting.done():
                slot.starting.cancel()
                async with asyncio.timeout(window.deadline - time.monotonic()):
                    result, = await asyncio.gather(asyncio.shield(slot.starting), return_exceptions=True)
                if isinstance(result, BaseExceptionGroup):
                    raise result
            if slot.closing is not None and not slot.closing.done():
                await self._stop(key, slot, window)
                return
            async with self._binding_lock(key, window):
                if self.slots.get(key) is not slot:
                    return
                if preserve == "all" or (
                    preserve == "adopted" and isinstance(slot.process, AdoptedManagedProcess)
                ):
                    async with asyncio.timeout(window.deadline - time.monotonic()):
                        await self._release_exit_waiter(slot)
                    if slot.process is not None:
                        slot.process.detach()
                else:
                    await self._stop(key, slot, window)

        results = await asyncio.gather(*(settle(key, slot) for key, slot in tuple(self.slots.items())),
                                       return_exceptions=True)
        errors = [item for item in results if isinstance(item, BaseException)]
        try:
            async with asyncio.timeout(window.deadline - time.monotonic()):
                await self.client.aclose()
        except Exception as error:  # noqa: BLE001 — 客户端关闭不能覆盖各实例错误。
            errors.append(error)
        if errors:
            raise BaseExceptionGroup("插件完整停止未完成", errors)


@asynccontextmanager
async def plugin_runtime_lifespan(*, home: Path, gateway_id: str,
    payload: Callable[[], dict[str, object]], revision: Callable[[], str],
    preserve: Callable[[], Literal["none", "adopted", "all"]], workspace_root: Callable[[str], Path],
    skill_sources: GatewaySkillSourceOwner, secret_vault: SecretVault,
) -> AsyncIterator[GatewayPluginRuntime]:
    packages = PluginPackageStore(home / "plugins/packages")
    owner = GatewayPluginRuntime(home=home, gateway_id=gateway_id, packages=packages, workspace_root=workspace_root,
        skill_sources=skill_sources, secret_vault=secret_vault,
        settings=lambda: {"logging": {"revision": revision(),
            **cast(dict[str, dict[str, object]], payload()["logging"])["runtime"]},
            "observation": {"revision": revision(), **{name: cast(dict[str, object], payload()[name])["runtime"]
                for name in ("telemetry", "statistics")}}})
    try:
        yield owner
    finally:
        await owner.close(preserve=preserve())
