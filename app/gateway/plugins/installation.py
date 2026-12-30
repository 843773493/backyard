"""Gateway 自有插件包的唯一目标安装操作。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from pathlib import Path
from typing import Literal

import httpx
import psutil
from backyard_plugin_sdk.failures import bounded_failure_text, failure_message

from app.core.async_channel import run_channel
from app.core.distribution_identity import optional_plugin_archives
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.plugins.dependencies import compatible_package_target
from app.gateway.plugins.packages import PluginInstallCancelled, PluginPackageStore
from app.gateway.plugins.sources import enabled_source, read_catalog
from app.schemas.gateway.plugin_installation import (
    FrozenPluginInstallArtifact,
    InstallPluginRequest,
    PluginInstallOperationDTO,
    PluginSourceCatalogRequest,
)
from app.services.infrastructure.config.state import ConfigConflictError

_MAX_DOWNLOAD_BYTES = 256 * 1024 * 1024
_CANCEL_CHECK_INTERVAL_SECONDS = 0.25


class PluginInstallations:
    def __init__(
        self,
        gateway_id: str,
        packages: PluginPackageStore,
        state_store: GatewayStateStore,
        client: httpx.AsyncClient,
        configuration: Callable[[], dict[str, object]],
    ) -> None:
        self.gateway_id = gateway_id
        self.packages = packages
        self.state_store = state_store
        self.client = client
        self.configuration = configuration
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closed = False
        self._owner_created_at = psutil.Process(os.getpid()).create_time()

    async def start(self, request: InstallPluginRequest, *,
                    shared_stream: Callable[[], AsyncGenerator[bytes]] | None = None) -> PluginInstallOperationDTO:
        if self._closed:
            raise RuntimeError("插件安装操作 owner 已关闭")
        if request.gateway_id != self.gateway_id:
            raise ValueError("插件安装目标 Gateway 不匹配")
        request_json = _request_identity(request)
        existing = self.state_store.get_plugin_install_operation(
            gateway_id=self.gateway_id, operation_id=request.operation_id,
        )
        if existing is not None:
            if _dump(existing["request"]) != request_json:
                raise ConfigConflictError(f"插件安装 operation_id 已绑定不同输入: {request.operation_id}")
            return self.get(request.operation_id)
        source_kind: Literal["local_zip", "development_directory"]
        if request.shared is not None:
            item = request.shared.item
            if shared_stream is None or not await asyncio.to_thread(compatible_package_target, item.target):
                raise ValueError("共享制品来源不可用或与目标平台、架构及运行时不兼容")
            frozen = FrozenPluginInstallArtifact(source_kind="shared", package_id=item.package_id,
                package_version=item.package_version, digest=item.digest, target=item.target,
                source_id=request.shared.gateway_id)
        elif request.source_id is None:
            if request.runtime_digest:
                paths = [path for path, digest in await asyncio.to_thread(optional_plugin_archives)
                         if digest == request.runtime_digest]
                if len(paths) != 1:
                    raise ValueError("当前目标发行清单未唯一选中该插件制品，请刷新库存")
                path = paths[0]
            else:
                path = Path(request.path)
            if request.development_directory:
                manifest, digest = await asyncio.to_thread(self.packages.inspect_directory, path)
                if request.expected_digest and request.expected_digest.lower().removeprefix("sha256:") != digest:
                    raise ValueError("开发插件目录已在预览后变化，请重新核对制品")
                source_kind = "development_directory"
            else:
                manifest, digest = await asyncio.to_thread(self.packages.inspect_zip, path,
                                                         request.runtime_digest or request.expected_digest)
                source_kind = "local_zip"
            frozen = FrozenPluginInstallArtifact(
                source_kind=source_kind, package_id=manifest.package_id,
                package_version=manifest.version, target=manifest.target,
                digest=f"sha256:{digest}", path=str(path.resolve(strict=True)),
            )
        else:
            artifact = request.artifact
            if artifact is None:
                raise ValueError("来源安装缺少目录制品")
            # 只有新操作复核原目录页。已受理的同一输入只读取回执，不重新访问来源。
            selected = self.configuration()
            source = enabled_source(selected, request.source_id)
            if source.base_url != request.source_base_url:
                raise ConfigConflictError("插件来源地址已变化，请重新读取来源目录")
            catalog = await read_catalog(self.client, gateway_id=self.gateway_id, source=source,
                request=PluginSourceCatalogRequest(gateway_id=self.gateway_id, source_id=request.source_id,
                    query=request.source_query, cursor=request.source_cursor))
            current = self.configuration()
            if (current is not selected or enabled_source(current, request.source_id) != source
                    or catalog.catalog_revision != request.catalog_revision or artifact not in catalog.items):
                raise ConfigConflictError("插件来源或所选制品已变化，请重新预览")
            frozen = FrozenPluginInstallArtifact(
                source_kind="source", package_id=artifact.package_id,
                package_version=artifact.package_version, target=artifact.target,
                digest=artifact.digest, source_id=request.source_id,
                catalog_revision=request.catalog_revision,
                filename=artifact.filename,
            )
        from configs.plugin_versions import TEAM_PLUGIN_PACKAGE
        if frozen.package_id == TEAM_PLUGIN_PACKAGE:
            raise ValueError("团队插件随应用发行，不能独立安装")
        artifact_json = _dump(frozen.model_dump(mode="json"))
        record, created = self.state_store.create_plugin_install_operation(
            gateway_id=self.gateway_id, operation_id=request.operation_id,
            request_json=request_json, artifact_json=artifact_json,
            owner_pid=os.getpid(), owner_created_at=self._owner_created_at,
        )
        if created:
            task = asyncio.create_task(self._execute(request, frozen, shared_stream), name=f"plugin-install:{request.operation_id}")
            self._tasks[request.operation_id] = task
        return self._dto(record)

    def get(self, operation_id: str) -> PluginInstallOperationDTO:
        record = self.state_store.get_plugin_install_operation(gateway_id=self.gateway_id, operation_id=operation_id)
        if record is None:
            raise KeyError(f"插件安装操作不存在: {operation_id}")
        if record["status"] == "running" and not _process_identity_alive(record.get("owner_pid"), record.get("owner_created_at")):
            owner_pid = record.get("owner_pid")
            owner_created_at = record.get("owner_created_at")
            if not isinstance(owner_pid, int) or not isinstance(owner_created_at, (int, float)):
                raise RuntimeError(f"插件安装操作缺少有效执行者身份: {operation_id}")
            self.state_store.finish_plugin_install_operation(
                gateway_id=self.gateway_id, operation_id=operation_id,
                owner_pid=owner_pid, owner_created_at=float(owner_created_at),
                status="unknown", error="执行者已退出；发布结果未确认，不会自动重放",
            )
            record = self.state_store.get_plugin_install_operation(gateway_id=self.gateway_id, operation_id=operation_id)
            if record is None:
                raise RuntimeError("插件安装操作状态更新后无法读取")
        return self._dto(record)

    def cancel(self, operation_id: str) -> PluginInstallOperationDTO:
        record = self.state_store.request_plugin_install_cancel(gateway_id=self.gateway_id, operation_id=operation_id)
        return self._dto(record)

    async def close(self) -> None:
        self._closed = True
        for operation_id, task in tuple(self._tasks.items()):
            if not task.done():
                self.state_store.request_plugin_install_cancel(
                    gateway_id=self.gateway_id, operation_id=operation_id,
                )
        tasks = tuple(self._tasks.values())
        if tasks:
            pending = asyncio.gather(*tasks, return_exceptions=True)
            try:
                await asyncio.wait_for(asyncio.shield(pending), timeout=60)
            except TimeoutError as error:
                raise RuntimeError("关闭插件安装 owner 超时；在途下载或实际安装线程仍未结清") from error

    async def _execute(self, request: InstallPluginRequest, artifact: FrozenPluginInstallArtifact,
                       shared_stream: Callable[[], AsyncGenerator[bytes]] | None) -> None:
        operation_id = request.operation_id
        temporary: Path | None = None
        publication_started = False

        def commit(publish: Callable[[], None]) -> bool:
            nonlocal publication_started
            publication_started = True
            return self.state_store.commit_plugin_install_publication(
                gateway_id=self.gateway_id, operation_id=operation_id, owner_pid=os.getpid(),
                owner_created_at=self._owner_created_at, publish=publish,
            )

        try:
            if artifact.source_kind in {"source", "shared"}:
                if artifact.source_kind == "shared":
                    if shared_stream is None:
                        raise RuntimeError("共享安装缺少已确认来源")
                    stream = shared_stream()
                else:
                    if request.artifact is None:
                        raise RuntimeError("来源安装操作缺少已冻结的来源制品")
                    stream = self._source_stream(request.artifact.url)
                temporary = await self._download(stream, operation_id)
                self._require_not_cancelled(operation_id)
                path = temporary
            else:
                if artifact.path is None:
                    raise RuntimeError("本地插件安装操作缺少已冻结路径")
                path = Path(artifact.path)
            install = (
                self.packages.install_directory
                if artifact.source_kind == "development_directory"
                else self.packages.install_zip
            )
            await asyncio.to_thread(
                install,
                path,
                artifact.digest,
                expected_package_id=artifact.package_id,
                expected_package_version=artifact.package_version,
                expected_target=artifact.target,
                commit_publication=commit,
            )
            record = self.state_store.get_plugin_install_operation(gateway_id=self.gateway_id, operation_id=operation_id)
            if record is not None and record["status"] == "running":
                self.state_store.finish_plugin_install_operation(
                    gateway_id=self.gateway_id, operation_id=operation_id,
                    owner_pid=os.getpid(), owner_created_at=self._owner_created_at,
                    status="unknown", error="包安装结束但终态未能在发布事务中确认；不会自动重放",
                )
        except PluginInstallCancelled:
            self.state_store.finish_plugin_install_operation(
                gateway_id=self.gateway_id, operation_id=operation_id,
                owner_pid=os.getpid(), owner_created_at=self._owner_created_at,
                status="cancelled", error=None,
            )
        except Exception as error:  # noqa: BLE001 - 必须把任何执行失败结清为可查询终态
            record = self.state_store.get_plugin_install_operation(gateway_id=self.gateway_id, operation_id=operation_id)
            if record is not None and record["status"] == "running":
                status = "failed"
                detail: str | None = _operation_error(error)
                if publication_started:
                    try:
                        published = self.packages.get(artifact.package_id, artifact.package_version)
                    except FileNotFoundError:
                        pass
                    else:
                        if f"sha256:{published.digest}" == artifact.digest:
                            status = "unknown"
                            detail = "包原子发布已发生，但操作终态未确认；不会自动重放"
                if record["cancel_requested"] and status == "failed":
                    status = "cancelled"
                    detail = None
                self.state_store.finish_plugin_install_operation(
                    gateway_id=self.gateway_id, operation_id=operation_id,
                    owner_pid=os.getpid(), owner_created_at=self._owner_created_at,
                    status=status, error=detail,
                )
        finally:
            if temporary is not None:
                # TODO: 硬杀进程会跳过此处而留下部分 ZIP；只在能证明原 owner 已退出后做定向清理。
                temporary.unlink(missing_ok=True)
            self._tasks.pop(operation_id, None)

    async def _source_stream(self, url: str) -> AsyncGenerator[bytes]:
        async with self.client.stream("GET", url) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                yield chunk

    async def _download(self, stream: AsyncGenerator[bytes], operation_id: str) -> Path:
        descriptor, name = tempfile.mkstemp(prefix=".source-download-", suffix=".zip", dir=self.packages.root)
        path = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as output:
                async def transfer() -> None:
                    total = 0
                    async for chunk in stream:
                        total += len(chunk)
                        if total > _MAX_DOWNLOAD_BYTES:
                            raise ValueError("插件来源 ZIP 下载超过 256 MiB")
                        output.write(chunk)

                async def observe_cancel() -> None:
                    # 取消沿原SQLite意图，也覆盖等待响应头和停滞响应体；不取消兄弟操作。
                    while True:
                        self._require_not_cancelled(operation_id)
                        await asyncio.sleep(_CANCEL_CHECK_INTERVAL_SECONDS)

                async with aclosing(stream):
                    await run_channel(transfer(), observe_cancel())
                output.flush()
                os.fsync(output.fileno())
            return path
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def _require_not_cancelled(self, operation_id: str) -> None:
        record = self.state_store.get_plugin_install_operation(gateway_id=self.gateway_id, operation_id=operation_id)
        if record is not None and record["cancel_requested"]:
            raise PluginInstallCancelled("插件安装已取消")

    def _dto(self, record: dict[str, object]) -> PluginInstallOperationDTO:
        return PluginInstallOperationDTO.model_validate({
            "gateway_id": self.gateway_id,
            "operation_id": record["operation_id"],
            "status": record["status"],
            "artifact": record["artifact"],
            "cancel_requested": record["cancel_requested"],
            "error": record["error"],
        })

def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _request_identity(request: InstallPluginRequest) -> str:
    omitted = {key for key in ("runtime_digest", "shared") if getattr(request, key) is None}
    request_json = _dump(request.model_dump(mode="json", exclude=omitted))
    digest = hashlib.sha256(request_json.encode("utf-8")).hexdigest()
    return _dump({"sha256": digest})


def _operation_error(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        return bounded_failure_text(f"插件来源请求失败: HTTP {error.response.status_code}: {failure_message(error)}", max_bytes=2000)
    if isinstance(error, httpx.HTTPError):
        return bounded_failure_text(f"插件来源传输失败: {type(error).__name__}: {failure_message(error)}", max_bytes=2000)
    return failure_message(error, max_bytes=2000)


def _process_identity_alive(pid: object, created_at: object) -> bool:
    if not isinstance(pid, int) or not isinstance(created_at, (float, int)):
        return False
    try:
        process = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return False
    return (
        process.create_time() == float(created_at)
        and process.status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}
    )


__all__ = ["PluginInstallations"]
