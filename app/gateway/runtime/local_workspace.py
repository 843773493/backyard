from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from app.core.backend_identity import load_or_create_backend_id, read_backend_id
from app.core.gateway_credentials import get_gateway_local_token
from app.core.mounted_workspaces import (
    MountedWorkspace,
    mounted_workspace_manifest_digest,
)
from app.core.path_utils import get_backyard_home
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_identity import validate_workspace_id
from app.gateway.runtime.diagnostic_events import process_log_identity
from app.gateway.runtime.logging_control import RuntimeLoggingProcessControl
from app.gateway.runtime.managed_backend import (
    ManagedBackendContract,
    ManagedBackendMember,
    ManagedBackendOwner,
)
from app.gateway.runtime.process_lifecycle import AdoptedManagedProcess, ManagedProcess
from app.gateway.runtime.process_logs import ProcessLogOwnership, ProcessLogStore
from app.gateway.runtime.process_ports import (
    allocate_local_port,
    is_local_port_available,
)
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.runtime.workspace_process import (
    GATEWAY_PROCESS_READY_TIMEOUT_SECONDS,
    resolve_backend_workspace_ids,
    start_local_backend_process,
)
from app.schemas.internal_v2.config import (
    ConfigPendingHealthProofRequest,
    ConfigStartupContractDTO,
)
from app.schemas.runtime_control import RuntimeShutdownAccepted, RuntimeShutdownRequest

if TYPE_CHECKING:
    from app.gateway.registry import GatewayWorkspaceRegistry

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class VerifiedBackendGroup:
    process_id: int
    config_proofs: dict[str, ConfigPendingHealthProofRequest]


@dataclass(frozen=True, slots=True)
class ManagedBackendStartup:
    contract: ManagedBackendContract
    runtimes: dict[str, WorkspaceRuntime]
    config_proofs: dict[str, ConfigPendingHealthProofRequest]


def validate_workspace_health_identity(
    payload: object, workspace_id: str,
) -> dict[str, object]:
    """健康身份校验只公开已绑定的 UUID，响应原值留在 Gateway 诊断。"""

    if not isinstance(payload, dict):
        raise TypeError("Workspace 健康响应必须是 JSON 对象")
    actual_workspace_id = payload.get("workspace_id")
    if actual_workspace_id != workspace_id:
        logger.error(
            "Workspace 健康响应 backend UUID 不匹配: expected=%s, actual=%r",
            workspace_id, actual_workspace_id,
        )
        raise RuntimeError(
            f"Workspace 健康响应 backend UUID 不匹配: expected={workspace_id}"
        )
    return payload


async def wait_for_workspace_health(
    url: str,
    workspace_id: str,
    process: object | None = None,
    *,
    request_timeout_seconds: float = 2,
    poll_interval_seconds: float = 0.5,
) -> dict[str, object]:
    """等待显式寻址的 Workspace API 健康，并核对后端 UUID。"""

    _validate_workspace_id(workspace_id)
    deadline = asyncio.get_running_loop().time() + GATEWAY_PROCESS_READY_TIMEOUT_SECONDS
    last_error: Exception | None = None
    async with httpx.AsyncClient(timeout=request_timeout_seconds, trust_env=False) as client:
        while asyncio.get_running_loop().time() < deadline:
            poll = getattr(process, "poll", None)
            if callable(poll) and (returncode := poll()) is not None:
                raise RuntimeError(f"进程提前退出: returncode={returncode}, url={url}")
            try:
                response = await client.get(
                    url,
                    headers=_workspace_backend_headers(workspace_id),
                )
            except httpx.HTTPError as error:
                last_error = error
            else:
                if response.status_code != 200:
                    logger.error("Workspace 健康检查失败: url=%s, status=%s, body=%s", url, response.status_code, response.text)
                    last_error = RuntimeError(f"健康检查返回 {response.status_code}")
                else:
                    return validate_workspace_health_identity(response.json(), workspace_id)
            await asyncio.sleep(poll_interval_seconds)
    detail = f"，最后错误: {last_error}" if last_error else ""
    raise TimeoutError(
        f"Workspace backend UUID 健康检查在 "
        f"{GATEWAY_PROCESS_READY_TIMEOUT_SECONDS} 秒内未通过: {url}{detail}"
    )


def _validate_workspace_id(workspace_id: str) -> str:
    try:
        return validate_workspace_id(workspace_id)
    except RuntimeError as error:
        raise ValueError(str(error)) from error


def _workspace_backend_headers(workspace_id: str) -> dict[str, str]:
    return {
        "X-Local-Token": "local-dev-token",
        "X-Backyard-Workspace-Id": _validate_workspace_id(workspace_id),
    }


async def _adopt_process_log(
    service_url: str, role: Literal["backend"], process_id: int, port: int, *, log_dir: Path,
) -> ProcessLogOwnership:
    """健康证明之后核对受认证进程的实际文件去向，不重开存活日志。"""
    async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
        proof = await RuntimeLoggingProcessControl(client=client, token=get_gateway_local_token()).status(
            base_url=service_url, service=role, pid=process_id,
        )
    return ProcessLogStore(log_dir).adopt(role, port, proof.model_dump(mode="json"))


def _validate_group_health(
    payload: dict[str, object], contract: ManagedBackendContract, mount: MountedWorkspace,
    *, backend_id: str, manifest_digest: str, process_id: int | None = None,
) -> int:
    expected = {
        "backend_id": backend_id,
        "workspace_id": mount.workspace_id, "backend_generation": contract.generation,
        "mount_manifest_digest": manifest_digest, "status": "ok",
    }
    mismatches = {key: (value, payload.get(key)) for key, value in expected.items() if payload.get(key) != value}
    if mismatches:
        logger.error("Backend 完整组健康证明不匹配: %r", mismatches)
        raise RuntimeError("Backend 完整组健康证明不匹配: " + ", ".join(mismatches))
    actual_pid = payload.get("process_id")
    if isinstance(actual_pid, bool) or not isinstance(actual_pid, int) or actual_pid <= 0:
        raise TypeError("Backend 健康证明缺少合法 process_id")
    if process_id is not None and actual_pid != process_id:
        raise RuntimeError("Backend 完整组响应来自不同进程")
    return actual_pid


def _validate_config_proof(
    proof: object, expected: ConfigPendingHealthProofRequest,
) -> ConfigPendingHealthProofRequest:
    if not isinstance(proof, dict):
        raise TypeError("Workspace 健康响应缺少 config_proof")
    mismatch = {key: (value, proof.get(key)) for key, value in expected.model_dump().items() if proof.get(key) != value}
    if mismatch:
        logger.error("Workspace config proof 不匹配: %r", mismatch)
        raise RuntimeError("Workspace config proof 不匹配: " + ", ".join(mismatch))
    return ConfigPendingHealthProofRequest.model_validate(proof)


def _request_runtime_shutdown(
    url: str, payload: RuntimeShutdownRequest, token: str,
) -> int:
    with httpx.Client(timeout=2, trust_env=False) as client:
        response = client.post(url,
            json=payload.model_dump(), headers={"X-Local-Token": token})
        response.raise_for_status()
        accepted = RuntimeShutdownAccepted.model_validate(response.json()["data"])
    if (accepted.process_id, accepted.backend_generation) != (payload.process_id, payload.backend_generation):
        raise RuntimeError("受管服务未确认原进程身份的关闭请求")
    return accepted.grace_period_seconds


def _bind_backend_shutdown(process: ManagedProcess | AdoptedManagedProcess, contract: ManagedBackendContract) -> None:
    # 所有平台先请求根服务结清 owner，不能用进程组 SIGTERM 提前杀掉文件监听等子进程。
    # PID 来自完整健康合同与原生进程身份核验；超时后的整组强制回收仍归原 ManagedProcess。
    process.shutdown_request = partial(_request_runtime_shutdown, f"{contract.backend_url.rstrip('/')}/api/internal/runtime/shutdown",
        RuntimeShutdownRequest(process_id=process.pid, backend_generation=contract.generation), get_gateway_local_token())


async def verify_managed_backend_group(
    contract: ManagedBackendContract, *, mounts: tuple[MountedWorkspace, ...], process: ManagedProcess | None = None,
    startup_contracts: dict[str, ConfigStartupContractDTO] | None = None,
    backend_id: str | None = None,
    request_timeout_seconds: float = 2, poll_interval_seconds: float = 0.5,
) -> VerifiedBackendGroup:
    """只在完整集合的 UUID、根摘要、generation、健康与候选 proof 全部通过后返回。"""
    if tuple(mount.workspace_id for mount in mounts) != tuple(member.workspace_id for member in contract.members):
        raise RuntimeError("Backend 启动输入与完整成员身份不匹配")
    manifest_digest = mounted_workspace_manifest_digest(mounts)
    if backend_id is None:
        backend_id = await asyncio.to_thread(read_backend_id, get_backyard_home())
    process_id = None
    config_proofs = {}
    for member, mount in zip(contract.members, mounts, strict=True):
        payload = await wait_for_workspace_health(
            f"{contract.backend_url.rstrip('/')}/api/v1/health", mount.workspace_id,
            process.process if process is not None else None, request_timeout_seconds=request_timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )
        process_id = _validate_group_health(
            payload, contract, mount, backend_id=backend_id, manifest_digest=manifest_digest, process_id=process_id,
        )
        startup = startup_contracts.get(member.workspace_id) if startup_contracts else None
        if startup is not None:
            config_proofs[member.workspace_id] = _validate_config_proof(payload.get("config_proof"), startup.expected_proof)
    if process_id is None:
        raise RuntimeError("managed Backend 完整组没有成员")
    if process is not None:
        process.confirm_service_identity(process_id)
        _bind_backend_shutdown(process, contract)
    return VerifiedBackendGroup(process_id, config_proofs)


async def _adopt_workspace_backend(
    *, contract: ManagedBackendContract, mounts: tuple[MountedWorkspace, ...],
    log_dir: Path, for_shutdown: bool = False,
) -> AdoptedManagedProcess | None:
    parsed = urlparse(contract.backend_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.port is None:
        raise ValueError(f"持久化 Workspace API URL 必须是本机 HTTP 地址: {contract.backend_url}")
    process_id = None
    backend_id = None
    manifest_digest = mounted_workspace_manifest_digest(mounts)
    async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
        for mount in mounts:
            try:
                response = await client.get(
                    f"{contract.backend_url.rstrip('/')}/api/v1/health",
                    headers=_workspace_backend_headers(mount.workspace_id),
                )
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # Windows 的空闲回环端口也可能先触发客户端的连接超时；仍须核对原 owner 和独占绑定。
                log_path = ProcessLogStore(log_dir).path_for("backend", parsed.port).absolute()
                ownership = ProcessLogOwnership(log_path, "")
                if ownership.record_path.exists():
                    with ownership.guard():
                        if ownership.writer_is_alive():
                            raise RuntimeError("原 Backend 仍持有日志但未接受连接；不能启动第二个进程")
                if not is_local_port_available(parsed.port):
                    raise RuntimeError("原 Backend 端口仍被占用；不能确认原进程已退出")
                return None
            if for_shutdown and response.status_code in {404, 503}:
                continue
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise TypeError("Backend 健康响应必须是 JSON 对象")
            if backend_id is None:
                backend_id = await asyncio.to_thread(read_backend_id, get_backyard_home())
            if for_shutdown:
                # 冷启动只回收经原代次核实的写入者，不把未发布的实际挂载接纳为权威。
                if not isinstance(payload.get("mount_manifest_digest"), str):
                    raise RuntimeError("原 Backend 健康证明缺少挂载摘要")
                manifest_digest = payload["mount_manifest_digest"]
            process_id = _validate_group_health(payload, contract, mount, backend_id=backend_id,
                manifest_digest=manifest_digest, process_id=process_id)
            if for_shutdown:
                break
    if process_id is None:
        raise RuntimeError("不能核实原 Backend 的进程身份")
    ownership = await _adopt_process_log(
        contract.backend_url, "backend", process_id, parsed.port, log_dir=log_dir,
    )
    process = AdoptedManagedProcess(pid=process_id, log_ownership=ownership)
    _bind_backend_shutdown(process, contract)
    return process


async def validate_managed_backend_bindings(
    mounts: tuple[MountedWorkspace, ...], project_root: Path, *, check_mount_access: bool = False,
) -> None:
    """从 Workspace 原入口核验完整登记集合。"""
    actual_ids = await asyncio.to_thread(
        resolve_backend_workspace_ids, project_root, tuple(mount.workspace_root for mount in mounts),
        initialize=False, check_mount_access=check_mount_access,
    )
    for mount, actual_id in zip(mounts, actual_ids, strict=True):
        if actual_id != mount.workspace_id:
            raise RuntimeError(f"mount 根的 Backend UUID 不匹配: expected={mount.workspace_id}, actual={actual_id}")


async def settle_backend_before_consolidation(
    owner: ManagedBackendOwner, *, registry: GatewayWorkspaceRegistry, log_dir: Path,
) -> None:
    contract = owner.contract
    if owner.process is None and contract.backend_url:
        adopted = await _adopt_workspace_backend(
            contract=contract, mounts=registry.resolve_backend_mounts(contract), log_dir=log_dir, for_shutdown=True,
        )
        if adopted is not None:
            owner.set_process(adopted, adopted=True)
    await run_sync_shielded(owner.close)


async def start_managed_backend_runtime(
    *, owner: ManagedBackendOwner, registry: GatewayWorkspaceRegistry, project_root: Path, log_dir: Path,
    reusable_runtimes: dict[str, WorkspaceRuntime] | None = None,
    mount_contract: ManagedBackendContract | None = None,
    adopt_existing_backend: bool = False,
    preferred_backend_port: int | None = None,
    health_request_timeout_seconds: float = 2, health_poll_interval_seconds: float = 0.5,
    connection_drain_timeout_seconds: float = 2,
    startup_contracts: dict[str, ConfigStartupContractDTO] | None = None,
    preserve_adopted_processes_on_failure: bool = False,
    preserve_generation: bool = False,
    start_drained: bool = False,
) -> ManagedBackendStartup:
    """唯一 owner 持有启动句柄；完整候选合同仅由 registry 公布。"""
    previous = mount_contract or owner.contract
    if previous.gateway_id != registry.gateway_id:
        raise RuntimeError("managed Backend 完整组不属于当前 Gateway")
    mounts = registry.resolve_backend_mounts(previous)
    await validate_managed_backend_bindings(
        mounts, project_root,
        check_mount_access=not (adopt_existing_backend and owner.contract.backend_url),
    )
    if owner.process is not None or owner.unpublished_runtimes:
        raise ValueError("managed Backend 仍持有句柄；先完成唯一 owner 的回收")
    if preferred_backend_port is not None and (
        isinstance(preferred_backend_port, bool) or not 1 <= preferred_backend_port <= 65535
    ):
        raise ValueError(f"Backend 首选端口非法: {preferred_backend_port}")
    backend_id = await asyncio.to_thread(load_or_create_backend_id, get_backyard_home())
    if owner.backend_id is not None and owner.backend_id != backend_id:
        raise RuntimeError("Backend 安装域与原 owner 不匹配，不能隐式改绑")
    original = owner.contract
    adopted = await _adopt_workspace_backend(
        contract=original, mounts=registry.resolve_backend_mounts(original), log_dir=log_dir,
        for_shutdown=not adopt_existing_backend,
    ) if original.backend_url else None
    if adopted is not None and adopt_existing_backend and preferred_backend_port is not None and urlparse(previous.backend_url).port != preferred_backend_port:
        adopted.detach()
        raise RuntimeError(
            "持久化 Backend 端口与首选端口不匹配: "
            f"preferred={preferred_backend_port}, actual={urlparse(previous.backend_url).port}"
        )
    if adopted is not None:
        owner.set_process(adopted, adopted=True)
        if not adopt_existing_backend:
            await run_sync_shielded(owner.close)
            adopted = None
    port = urlparse(previous.backend_url).port if adopted is not None else preferred_backend_port or allocate_local_port()
    if port is None:
        raise ValueError("Backend URL 缺少端口")
    if adopted is None and not is_local_port_available(port):
        raise RuntimeError(f"Backend 端口已被占用: 127.0.0.1:{port}")
    runtimes = dict(reusable_runtimes or {})
    started = None
    try:
        ready_mounts = list(mounts)
        for member, mount in zip(previous.members, mounts, strict=True):
            runtime = runtimes.get(member.workspace_id)
            if runtime is None:
                runtime = WorkspaceRuntime(service_urls={}, workspace_id=member.workspace_id)
                owner.unpublished_runtimes[member.workspace_id] = runtime
                runtimes[member.workspace_id] = runtime
        contract = replace(
            previous, backend_url=f"http://127.0.0.1:{port}",
            generation=previous.generation if adopted is not None or preserve_generation else f"backend_generation_{uuid4().hex}",
        )
        owner.starting_contract = contract
        startup_mounts = []
        for member, mount in zip(contract.members, ready_mounts, strict=True):
            startup = (startup_contracts or {}).get(member.workspace_id)
            startup_mounts.append(
                replace(mount, config_candidate_ref=startup.candidate_ref, config_generation=startup.target_generation,
                        config_fencing_token=startup.fencing_token)
                if startup is not None else mount
            )
        if adopted is None:
            started = start_local_backend_process(
                project_root=project_root, mounts=tuple(startup_mounts), backend_generation=contract.generation,
                port=port, log_dir=log_dir,
                logging_startup=registry.runtime_logging_startup(),
                extra_env={
                    "BACKYARD_GATEWAY_ID": contract.gateway_id,
                    **({"BACKYARD_BACKEND_START_DRAINED": "1"} if start_drained else {}),
                },
                debug_port=contract.debug_port, connection_drain_timeout_seconds=connection_drain_timeout_seconds,
            )
            owner.set_process(started)
        verified = await verify_managed_backend_group(
            contract, mounts=tuple(ready_mounts), process=started, startup_contracts=startup_contracts, backend_id=backend_id,
            request_timeout_seconds=health_request_timeout_seconds, poll_interval_seconds=health_poll_interval_seconds,
        )
        owner.backend_id = backend_id
        if registry.diagnostic_events is not None:
            await registry.diagnostic_events.recovered("backend", contract.owner_id)
            owner.watch_exit(registry.diagnostic_events, contract, port)
        for member in contract.members:
            runtime = runtimes[member.workspace_id]
            runtime.service_urls = {"workspace_api": contract.backend_url}
            runtime.backend_owner = owner
        return ManagedBackendStartup(
            contract, {member.workspace_id: runtimes[member.workspace_id] for member in contract.members}, verified.config_proofs,
        )
    except BaseException as error:
        if (registry.diagnostic_events is not None and owner.starting_contract is not None
                and adopted is None and isinstance(error, Exception)):
            await registry.diagnostic_events.record(
                "backend", previous.owner_id, owner.starting_contract.generation,
                restart_failed=True, log_instance=str(port) if started is not None else None,
                log_identity=process_log_identity(started),
            )
        try:
            if preserve_adopted_processes_on_failure:
                if owner.adopted:
                    owner.detach()
                for runtime in owner.unpublished_runtimes.values():
                    runtime.detach_adopted_processes()
            await run_sync_shielded(owner.close)
        except BaseException as cleanup_error:  # noqa: BLE001 — 保持原启动失败，未清句柄仍归唯一 owner。
            error.add_note(f"Backend 完整组清理失败: {cleanup_error!r}")
        raise
    finally:
        owner.starting_contract = None


async def rebuild_managed_backend_runtime(
    *, owner: ManagedBackendOwner, registry: GatewayWorkspaceRegistry, desired_members: tuple[ManagedBackendMember, ...],
    runtimes: dict[str, WorkspaceRuntime], project_root: Path, log_dir: Path,
    health_request_timeout_seconds: float = 2, health_poll_interval_seconds: float = 0.5,
    connection_drain_timeout_seconds: float = 2,
    startup_contracts: dict[str, ConfigStartupContractDTO] | None = None,
) -> ManagedBackendStartup:
    """关闭旧进程后在同一 owner 上启动候选；完整恢复由组控制器统一执行。"""
    desired_contract = replace(owner.contract, members=desired_members, backend_url="")
    await run_sync_shielded(owner.close)
    return await start_managed_backend_runtime(
        owner=owner, registry=registry, mount_contract=desired_contract,
        project_root=project_root, log_dir=log_dir, reusable_runtimes=runtimes,
        health_request_timeout_seconds=health_request_timeout_seconds,
        health_poll_interval_seconds=health_poll_interval_seconds,
        connection_drain_timeout_seconds=connection_drain_timeout_seconds,
        startup_contracts=startup_contracts,
    )
