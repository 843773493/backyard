from __future__ import annotations

import asyncio
import errno
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import psutil
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.core.identifier import create_prefixed_id
from app.gateway.control.storage import atomic_write_json, read_json_object
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.runtime.consumer_protocol import GatewayRuntimeHealthProof
from app.gateway.runtime.ssh_process import start_ssh_port_forward_process
from app.schemas.gateway.port_forwarding import (
    CreatePortForwardRequest,
    PortForwardDTO,
    PortForwardListDTO,
    PortForwardProcessDTO,
    PortForwardServiceError,
    PortForwardStatus,
)

from .hosts import resolve_host
from .processes import Endpoint, inspect_processes
from .tunnels import ProcessStarter, SshForwardStartError, Tunnel, start_tunnel

logger = logging.getLogger(__name__)
_SCHEMA_VERSION = 3
_RETRY_DELAYS = (5, 10, 20, 30, 60)
_STABLE_CONNECTION_SECONDS = 60
_PROCESS_SAMPLE_SECONDS = 10


def port_forward_failure(error: Exception, *, stage: str) -> str:
    details = [f"stage={stage}", f"error_type={type(error).__name__}"]
    for name in ("errno", "winerror"):
        value = getattr(error, name, None)
        if isinstance(value, int):
            details.append(f"{name}={value}")
    reason = "端口转发失败"
    if isinstance(error, SshForwardStartError):
        reason = error.summary
    elif isinstance(error, TimeoutError):
        reason = "等待端口转发就绪超时"
    elif isinstance(error, OSError) and error.errno in {errno.EADDRINUSE, 10048}:
        reason = "监听端口已被占用"
    elif stage == "process_exit":
        reason = "SSH 连接已断开"
    return f"{reason}: {', '.join(details)}；请查看 Gateway 原始诊断日志"


class Definition(CreatePortForwardRequest):
    forward_id: str


@dataclass(slots=True)
class Runtime:
    tunnel: Tunnel
    status: PortForwardStatus = "stopped"
    error: str | None = None
    supervisor: asyncio.Task[None] | None = None
    service_error: PortForwardServiceError | None = None


class PortForwardManager:
    def __init__(self, *, registry: GatewayWorkspaceRegistry, storage_path: Path,
                 log_dir: Path, process_starter: ProcessStarter = start_ssh_port_forward_process,
                 wait_for_previous_owner: Callable[[], Awaitable[None]] | None = None) -> None:
        self._registry = registry
        self._storage_path = storage_path
        self._log_dir = log_dir
        self._process_starter = process_starter
        self._definitions: dict[str, Definition] = {}
        self._runtimes: dict[str, Runtime] = {}
        self._runtime_generation: str | None = None
        self._lock = asyncio.Lock()
        self._revision = 0
        self._observers: set[asyncio.Event] = set()
        self._scan_wake = asyncio.Event()
        self._refresh_processes = False
        self._scan_hosts: set[str] = set()
        self._sampler: asyncio.Task[None] | None = None
        self._processes: dict[Endpoint, PortForwardProcessDTO] = {}
        self._wait_for_previous_owner = wait_for_previous_owner
        self._restoration: asyncio.Future[None] | None = (
            asyncio.get_running_loop().create_future() if wait_for_previous_owner is not None else None
        )
        if self._restoration is None:
            self._load_definitions()
        else:
            self._restoration.add_done_callback(lambda result: None if result.cancelled() else result.exception())

    def _load_definitions(self) -> None:
        payload = read_json_object(self._storage_path, default={"schema_version": _SCHEMA_VERSION, "items": []})
        if payload.get("schema_version") != _SCHEMA_VERSION:
            raise ValueError("端口转发规则版本不匹配，请显式转换旧工作区规则；原文件未修改")
        for item in payload["items"]:
            definition = Definition.model_validate(item)
            if definition.forward_id in self._definitions:
                raise ValueError(f"转发规则 ID 重复: {definition.forward_id}")
            self._assert_listener_available(definition)
            self._definitions[definition.forward_id] = definition

    async def restore(self) -> None:
        try:
            async with self._lock:
                if self._wait_for_previous_owner is not None:
                    # Launcher 最多等待 120 秒关闭旧 Gateway，超出后明确报告交接失败。
                    async with asyncio.timeout(130):
                        await self._wait_for_previous_owner()
                    self._load_definitions()
                semaphore = asyncio.Semaphore(8)

                async def restore_one(definition: Definition) -> None:
                    async with semaphore:
                        await self._start(definition)

                async with asyncio.TaskGroup() as group:
                    for definition in self._definitions.values():
                        if definition.enabled:
                            group.create_task(restore_one(definition))
        except asyncio.CancelledError:
            if self._restoration is not None:
                self._restoration.cancel()
            raise
        except Exception as error:
            if self._restoration is not None:
                self._restoration.set_exception(error)
            raise
        else:
            if self._restoration is not None:
                self._restoration.set_result(None)

    async def _wait_for_restoration(self) -> None:
        if self._restoration is not None:
            await asyncio.shield(self._restoration)

    def assert_healthy(self) -> None:
        """确认恢复已结算；单条规则失败由面板展示，不阻断 Gateway 管理入口。"""

        if self._restoration is not None:
            if not self._restoration.done():
                return  # 候选可接管 Gateway 监听，转发由前代持有至退出。
            self._restoration.result()
        errors: list[str] = []
        for definition in self._definitions.values():
            if not definition.enabled:
                continue
            runtime = self._runtimes.get(definition.forward_id)
            if runtime is None:
                errors.append(f"{definition.forward_id}: 运行时未恢复")
                continue
            if runtime.status == "starting":
                errors.append(
                    f"{definition.forward_id}: {runtime.error or runtime.status}"
                )
        if errors:
            raise RuntimeError("Gateway SSH 端口转发健康检查失败: " + "; ".join(errors))

    def runtime_health_proof(
        self,
        *,
        generation: str,
        fencing_token_digest: str | None = None,
    ) -> GatewayRuntimeHealthProof:
        """为 SSH tunnel/proxy 消费者生成不含连接信息的健康证明。"""

        self.assert_healthy()
        if self._runtime_generation not in {None, generation}:
            raise RuntimeError(
                "SSH tunnel/proxy runtime generation 不匹配: "
                f"expected={generation}, actual={self._runtime_generation}"
            )
        active_count = sum(
            1
            for runtime in self._runtimes.values()
            if runtime.status == "active"
        )
        return GatewayRuntimeHealthProof(
            consumer_id="ssh-tunnel-proxy",
            generation=generation,
            state="healthy",
            details={
                "runtime_generation": self._runtime_generation,
                **({"forward_restore": "waiting_for_previous_owner"}
                   if self._restoration is not None and not self._restoration.done()
                   else {"defined_forward_count": len(self._definitions), "active_forward_count": active_count}),
            },
            fencing_token_digest=fencing_token_digest,
        )

    def prepare_runtime_generation(self, generation: str) -> str | None:
        """校验 SSH tunnel/proxy 可转移到新的 Gateway generation。"""

        if not generation.strip():
            raise ValueError("SSH tunnel/proxy generation 不能为空")
        self.assert_healthy()
        return self._runtime_generation

    def apply_runtime_generation(self, generation: str) -> str | None:
        previous_generation = self.prepare_runtime_generation(generation)
        self._runtime_generation = generation
        return previous_generation

    def promote_runtime_generation(self, generation: str) -> None:
        if self._runtime_generation != generation:
            raise RuntimeError(
                "SSH tunnel/proxy generation promotion 不匹配: "
                f"expected={generation}, actual={self._runtime_generation}"
            )

    def rollback_runtime_generation(
        self,
        generation: str,
        previous_generation: str | None,
    ) -> None:
        if self._runtime_generation == previous_generation:
            return
        if self._runtime_generation != generation:
            raise RuntimeError(
                "SSH tunnel/proxy generation 回退发现当前 lease 已被替换: "
                f"expected={generation}, actual={self._runtime_generation}"
            )
        self._runtime_generation = previous_generation

    async def list(self) -> list[PortForwardDTO]:
        await self._wait_for_restoration()
        # 快照不等待 SSH 握手或其它规则启停；状态由同一事件循环写入。
        return [self._dto(item) for item in self._definitions.values()]

    async def snapshot(self) -> PortForwardListDTO:
        return PortForwardListDTO(gateway_id=self._registry.gateway_id, items=await self.list(), revision=self._revision)

    async def observe(self) -> AsyncGenerator[PortForwardListDTO]:
        changed = asyncio.Event()
        first = not self._observers
        self._observers.add(changed)
        if first:
            self.request_process_refresh()
            if self._sampler is None:
                self._sampler = asyncio.create_task(self._sample_processes())
        try:
            while True:
                changed.clear()
                yield await self.snapshot()
                await changed.wait()
        finally:
            self._observers.remove(changed)
            if not self._observers:
                if self._processes:
                    self._processes.clear()
                    self._publish()
                self._scan_wake.set()

    def request_process_refresh(self) -> None:
        if self._observers:
            self._refresh_processes = True
            self._scan_wake.set()

    def _publish(self) -> None:
        self._revision += 1
        for observer in self._observers:
            observer.set()

    @staticmethod
    def _endpoint(definition: Definition) -> Endpoint:
        destination = definition.destination
        return destination.host_id, destination.address, destination.port

    async def _sample_processes(self) -> None:
        limit = asyncio.Semaphore(4)

        async def sample(host_id: str, endpoints: set[Endpoint]) -> None:
            async with limit:
                if not self._observers:
                    return
                try:
                    host = await asyncio.to_thread(resolve_host, self._registry, host_id)
                    current = await inspect_processes(host, endpoints)
                except (LookupError, OSError, ValueError, psutil.Error) as error:
                    logger.debug("无法读取端口目标进程: host_id=%s", host_id, exc_info=error)
                    current = {}
                if not self._observers:
                    return
                before = {key: self._processes[key] for key in endpoints if key in self._processes}
                if before != current:
                    for key in before:
                        del self._processes[key]
                    self._processes.update(current)
                    self._publish()

        try:
            while self._observers:
                self._scan_wake.clear()
                refresh, self._refresh_processes = self._refresh_processes, False
                pending, self._scan_hosts = self._scan_hosts, set()
                active = {self._endpoint(item) for item in self._definitions.values()
                          if (runtime := self._runtimes.get(item.forward_id)) is not None and runtime.status == "active"}
                self._processes = {key: value for key, value in self._processes.items() if key in active}
                targets: dict[str, set[Endpoint]] = {}
                for endpoint in active:
                    host_id = endpoint[0]
                    # 本机可低频刷新；独立 SSH 登录只在首次观察、手动刷新或转发就绪后发生。
                    if refresh or host_id == "local" or host_id in pending:
                        targets.setdefault(host_id, set()).add(endpoint)
                async with asyncio.TaskGroup() as group:
                    for host_id, endpoints in targets.items():
                        group.create_task(sample(host_id, endpoints))
                if self._observers:
                    try:
                        async with asyncio.timeout(_PROCESS_SAMPLE_SECONDS if "local" in targets else None):
                            await self._scan_wake.wait()
                    except TimeoutError:
                        pass
        finally:
            self._sampler = None

    async def create(self, payload: CreatePortForwardRequest) -> PortForwardDTO:
        await self._wait_for_restoration()
        async with self._lock:
            await self._validate_hosts(payload)
            self._assert_listener_available(payload)
            definition = Definition(**payload.model_dump(), forward_id=create_prefixed_id("pf"))
            self._definitions[definition.forward_id] = definition
            self._save()
            if definition.enabled:
                await self._start(definition)
            else:
                self._publish()
            return self._dto(definition)

    async def update(self, forward_id: str, payload: CreatePortForwardRequest) -> PortForwardDTO:
        await self._wait_for_restoration()
        async with self._lock:
            previous = self._owned(forward_id)
            await self._validate_hosts(payload)
            self._assert_listener_available(payload, excluding=forward_id)
            await self._stop(forward_id)
            definition = Definition(**payload.model_dump(), forward_id=previous.forward_id)
            self._definitions[forward_id] = definition
            self._save()
            if definition.enabled:
                await self._start(definition)
            else:
                self._publish()
            return self._dto(definition)

    async def set_running(self, forward_id: str, enabled: bool) -> PortForwardDTO:
        await self._wait_for_restoration()
        async with self._lock:
            definition = self._owned(forward_id)
            await self._stop(forward_id)
            definition = definition.model_copy(update={"enabled": enabled})
            self._definitions[forward_id] = definition
            self._save()
            if enabled:
                await self._start(definition)
            else:
                self._publish()
            return self._dto(definition)

    async def delete(self, forward_id: str) -> None:
        await self._wait_for_restoration()
        async with self._lock:
            self._owned(forward_id)
            await self._stop(forward_id)
            del self._definitions[forward_id]
            self._runtimes.pop(forward_id, None)
            self._save()
            self._publish()

    async def disconnect_host(self, host_id: str) -> None:
        """停用或删除连接时回收其隧道；保留规则供用户编辑。"""
        await self._wait_for_restoration()
        async with self._lock:
            for definition in self._definitions.values():
                if host_id in {definition.listener.host_id, definition.destination.host_id}:
                    await self._stop(definition.forward_id)
                    self._runtimes[definition.forward_id].status = "error"
                    self._runtimes[definition.forward_id].error = "Host 连接不可用，请检查连接设置或编辑规则"
                    self._publish()

    async def close(self) -> None:
        async with self._lock:
            if self._restoration is not None and not self._restoration.done():
                self._restoration.cancel()
            if self._sampler is not None:
                self._sampler.cancel()
                await asyncio.gather(self._sampler, return_exceptions=True)
            for forward_id in list(self._runtimes):
                await self._stop(forward_id)

    async def _validate_hosts(self, payload: CreatePortForwardRequest) -> None:
        for host_id in {payload.listener.host_id, payload.destination.host_id}:
            await asyncio.to_thread(resolve_host, self._registry, host_id)

    def _assert_listener_available(self, payload: CreatePortForwardRequest, *, excluding: str | None = None) -> None:
        for item in self._definitions.values():
            listener, other = payload.listener, item.listener
            if (item.forward_id != excluding and listener.host_id == other.host_id
                and listener.port == other.port
                and (listener.address == other.address or listener.address in {"0.0.0.0", "::"}
                     or other.address in {"0.0.0.0", "::"})):
                raise ValueError(f"监听端口已被规则 {item.forward_id} 使用")

    async def _start(self, definition: Definition) -> None:
        runtime = Runtime(Tunnel(), status="starting")
        self._runtimes[definition.forward_id] = runtime
        self._publish()
        try:
            supervise = await self._try_start(definition, runtime)
        except asyncio.CancelledError:
            await self._stop(definition.forward_id)
            raise
        if supervise:
            runtime.supervisor = asyncio.create_task(self._supervise(definition, runtime))
        self._publish()

    async def _try_start(self, definition: Definition, runtime: Runtime) -> bool:
        """返回是否需要继续监视或重试 SSH；失败时先结清本轮已有的隧道。"""
        uses_ssh = False
        try:
            listener = await asyncio.to_thread(resolve_host, self._registry, definition.listener.host_id)
            destination = await asyncio.to_thread(resolve_host, self._registry, definition.destination.host_id)
            uses_ssh = listener is not None or destination is not None
            await start_tunnel(runtime.tunnel, definition, listener_host=listener, destination_host=destination,
                               log_dir=self._log_dir, forward_id=definition.forward_id,
                               process_starter=self._process_starter,
                               destination_result=lambda error: self._destination_result(runtime, error))
        except Exception as error:
            logger.exception("端口转发启动失败: forward_id=%s", definition.forward_id)
            runtime.status = "error"
            runtime.error = port_forward_failure(error, stage="start")
            await runtime.tunnel.close()
            return uses_ssh and isinstance(error, (OSError, RuntimeError))
        runtime.status = "active"
        runtime.error = None
        if self._observers:
            self._scan_hosts.add(definition.destination.host_id)
        self._scan_wake.set()
        return uses_ssh

    def _destination_result(self, runtime: Runtime, error: PortForwardServiceError | None) -> None:
        if runtime.service_error != error:
            runtime.service_error = error
            self._publish()

    async def _supervise(self, definition: Definition, runtime: Runtime) -> None:
        # 管理操作先取消并等待这个任务，再关闭或替换隧道；后台任务不获取管理锁。
        clock = asyncio.get_running_loop()
        delays = iter(_RETRY_DELAYS)
        try:
            while True:
                if runtime.status == "active":
                    connected_at = clock.time()
                    error = await runtime.tunnel.wait_for_exit()
                    if clock.time() - connected_at >= _STABLE_CONNECTION_SECONDS:
                        delays = iter(_RETRY_DELAYS)
                    runtime.status = "error"
                    runtime.error = port_forward_failure(error, stage="process_exit")
                    self._scan_wake.set()
                    self._publish()
                    await runtime.tunnel.close()
                delay = next(delays, None)
                if delay is None:
                    logger.warning("端口转发已用完自动恢复次数: forward_id=%s", definition.forward_id)
                    return
                await asyncio.sleep(delay)
                supervise = await self._try_start(definition, runtime)
                self._publish()
                if not supervise:
                    return
        except Exception as error:
            logger.exception("端口转发自动恢复失败: forward_id=%s", definition.forward_id)
            runtime.status = "error"
            runtime.error = port_forward_failure(error, stage="recovery")
        finally:
            runtime.supervisor = None
            self._publish()

    async def _stop(self, forward_id: str) -> None:
        runtime = self._runtimes.setdefault(forward_id, Runtime(Tunnel()))

        async def stop() -> None:
            if runtime.supervisor is not None:
                runtime.supervisor.cancel()
                await asyncio.gather(runtime.supervisor, return_exceptions=True)
                runtime.supervisor = None
            await runtime.tunnel.close()

        try:
            await run_cleanup_shielded(stop)
        except Exception as error:
            runtime.status = "error"
            runtime.error = port_forward_failure(error, stage="stop")
            self._publish()
            raise
        runtime.status = "stopped"
        runtime.error = None
        runtime.service_error = None
        self._scan_wake.set()

    def _owned(self, forward_id: str) -> Definition:
        if forward_id not in self._definitions:
            raise LookupError(f"端口转发规则不存在: {forward_id}")
        return self._definitions[forward_id]

    def _dto(self, definition: Definition) -> PortForwardDTO:
        runtime = self._runtimes.get(definition.forward_id)
        active = runtime is not None and runtime.status == "active"
        return PortForwardDTO(**definition.model_dump(), gateway_id=self._registry.gateway_id,
                              status=runtime.status if runtime else "stopped",
                              error=runtime.error if runtime else None,
                              retrying=bool(runtime and runtime.status == "error" and runtime.supervisor),
                              service_process=self._processes.get(self._endpoint(definition)) if active else None,
                              service_error=runtime.service_error if active and runtime else None)

    def _save(self) -> None:
        atomic_write_json(self._storage_path, {
            "schema_version": _SCHEMA_VERSION,
            "items": [item.model_dump(mode="json") for item in self._definitions.values()],
        })

