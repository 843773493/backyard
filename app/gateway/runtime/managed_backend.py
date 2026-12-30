"""managed Backend 的唯一句柄、generation 与完整成员合同。"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from app.core.identifier import validate_gateway_id
from app.core.process_exit import wait_process_exit
from app.core.workspace_identity import validate_workspace_id
from app.gateway.runtime.diagnostic_events import DiagnosticEvents, process_log_identity
from app.gateway.runtime.process_lifecycle import (
    ManagedProcess,
    ManagedProcessHandle,
)

if TYPE_CHECKING:
    from app.gateway.runtime.workspace import WorkspaceRuntime

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ManagedBackendMember:
    workspace_id: str

    def to_payload(self) -> dict[str, object]:
        return {"workspace_id": self.workspace_id}


@dataclass(frozen=True, slots=True)
class ManagedBackendContract:
    gateway_id: str
    owner_id: str
    generation: str
    members: tuple[ManagedBackendMember, ...]
    backend_url: str
    debug_port: int | None = None

    def __post_init__(self) -> None:
        validate_gateway_id(self.gateway_id)
        if not self.owner_id or not self.generation or not self.members:
            raise ValueError("managed Backend 必须有 owner、generation 和完整非空成员")
        if not isinstance(self.owner_id, str) or not isinstance(self.generation, str):
            raise TypeError("managed Backend owner 与 generation 必须为字符串")
        if self.debug_port is not None and (
            isinstance(self.debug_port, bool) or not isinstance(self.debug_port, int) or not 1 <= self.debug_port <= 65535
        ):
            raise ValueError("managed Backend debug_port 必须为合法端口或 null")
        if self.backend_url:
            parsed = urlparse(self.backend_url)
            if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.port is None:
                raise ValueError(f"managed Backend URL 必须为带端口的本机 HTTP 地址: {self.backend_url}")
        for member in self.members:
            validate_workspace_id(member.workspace_id)
        if len(self.workspace_ids) != len(set(self.workspace_ids)):
            raise ValueError("managed Backend 完整成员合同含重复身份")

    @property
    def workspace_ids(self) -> tuple[str, ...]:
        return tuple(member.workspace_id for member in self.members)

    def to_payload(self) -> dict[str, object]:
        return {
            "gateway_id": self.gateway_id,
            "owner_id": self.owner_id, "generation": self.generation,
            "members": [member.to_payload() for member in self.members],
            "backend_url": self.backend_url, "debug_port": self.debug_port,
        }


class ManagedBackendUnavailableError(RuntimeError):
    """当前 Backend 无法接受工作区请求。"""


class ManagedBackendExitedError(ManagedBackendUnavailableError):
    """原进程句柄已经确认服务进程退出。"""


class ManagedBackendOwner:
    """成员 runtime 只引用本对象；停止后保留最近公布合同供整组恢复。"""

    def __init__(self, contract: ManagedBackendContract) -> None:
        self.contract = contract
        # 仅供启动中的认证配置交接；健康验证后仍由 registry 发布正式合同。
        self.starting_contract: ManagedBackendContract | None = None
        self.process: ManagedProcessHandle | None = None
        self.exit_waiter: asyncio.Future[object] | None = None
        self.adopted = False
        self.gateway_generation: str | None = None
        self.error: str | None = None
        self.backend_id: str | None = None
        self.lock = asyncio.Lock()
        self.editing_member: str | None = None
        self.sealed_member: str | None = None
        self.unsettled_mount: str | None = None
        self.unpublished_runtimes: dict[str, WorkspaceRuntime] = {}

    def watch_exit(self, events: DiagnosticEvents, contract: ManagedBackendContract, port: int) -> None:
        process = self.process
        assert process is not None
        started_by = time.time()
        log_identity = process_log_identity(process)

        async def observe() -> None:
            try:
                await wait_process_exit(process.pid, started_by=started_by)
            except Exception:
                logger.exception("Backend 退出通知失败")
                return
            if self.exit_waiter is not waiter:
                return
            code = None
            if isinstance(process, ManagedProcess) and process.process.pid == process.pid:
                try:
                    code = process.process.poll()
                except Exception:
                    logger.exception("无法读取已退出 Backend 的退出码")
            await events.record("backend", contract.owner_id, f"{contract.generation}_{process.pid}",
                                exit_code=code, log_instance=str(port), log_identity=log_identity)

        waiter = events.scope.start_task(observe, label="backend-exit")
        self.exit_waiter = waiter

    def _stop_watching(self) -> None:
        # close 也由 worker 执行，先撤销本代退出观察，再交还事件循环释放系统句柄。
        waiter, self.exit_waiter = self.exit_waiter, None
        if waiter is not None and not waiter.done():
            waiter.get_loop().call_soon_threadsafe(waiter.cancel)

    def assert_healthy(self) -> None:
        if self.error is not None:
            raise ManagedBackendUnavailableError(self.error)
        if self.process is None:
            raise ManagedBackendUnavailableError(f"managed Backend 未运行: owner={self.contract.owner_id}")
        if not self.process.is_alive():
            raise ManagedBackendExitedError(
                f"managed Backend 进程已退出: owner={self.contract.owner_id}, generation={self.contract.generation}"
            )

    def set_process(self, process: ManagedProcessHandle, *, adopted: bool = False) -> None:
        if self.process is not None:
            raise RuntimeError("managed Backend 已有唯一进程句柄")
        self.process = process
        self.adopted = adopted
        self.error = None

    def close(self, *, timeout_seconds: float = 8, for_start: bool = False) -> None:
        # 这里只提供进程退出余量。应用排空期限通过原 Backend 的关闭回执取得。
        # 失败时保留同一句柄与全部辅助服务，下一次仍从这个关闭边界重试。
        self._stop_watching()
        if self.process is not None:
            # 显式启动只需核实原组退出，不把原关闭结果改写为成功。
            if not (for_start and self.process.release_if_exited()):
                self.process.close(timeout_seconds=timeout_seconds)
            self.process = None
            self.adopted = False
        self.unsettled_mount = None
        self.sealed_member = None
        errors = []
        for workspace_id, runtime in tuple(self.unpublished_runtimes.items()):
            try:
                runtime.close()
            except Exception as error:  # noqa: BLE001 — 失败句柄留在唯一 owner 中供下一次回收。
                errors.append(f"{workspace_id}: {error}")
            else:
                self.unpublished_runtimes.pop(workspace_id)
        if errors:
            raise RuntimeError("未发布成员辅助服务清理失败: " + "; ".join(errors))

    def detach(self) -> None:
        self._stop_watching()
        if self.process is not None:
            self.process.detach()
            self.process = None
            self.adopted = False
