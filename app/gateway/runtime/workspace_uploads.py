"""目标 Gateway 管理只挂载单一工作区私有接收区的 copyparty 进程。"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from weakref import WeakValueDictionary

import httpx

from app.core.filesystem import atomic_write_private, restrict_private_path_access
from app.core.logging_layout import get_runtime_log_root
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_upload_paths import upload_staging_root
from app.gateway.runtime.process_lifecycle import ManagedProcess, _spawn_logged_process
from app.gateway.runtime.process_logs import ProcessLogStore
from app.gateway.runtime.process_ports import allocate_local_port

COPY_PARTY_VERSION = "1.20.28"
COPY_PARTY_STARTUP_TIMEOUT_SECONDS = 30.0


@dataclass(slots=True)
class _WorkspaceProcess:
    process: ManagedProcess
    url: str
    password: str
    root: Path


class WorkspaceUploadProcesses:
    def __init__(self, state_path: Path) -> None:
        self._state_path = state_path
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._processes: dict[str, _WorkspaceProcess] = {}

    def _workspace_lock(self, workspace_id: str) -> asyncio.Lock:
        return self._locks.setdefault(workspace_id, asyncio.Lock())

    async def endpoint(self, workspace_id: str, workspace_root: Path) -> tuple[str, str]:
        root = upload_staging_root(workspace_root)
        async with self._workspace_lock(workspace_id):
            current = self._processes.get(workspace_id)
            if current is not None and (current.root != root or not current.process.is_alive()):
                await run_sync_shielded(current.process.close)
                del self._processes[workspace_id]
                current = None
            if current is None:
                current = await self._start(workspace_id, root)
            return current.url, current.password

    async def running_endpoint(self, workspace_id: str) -> tuple[str, str] | None:
        async with self._workspace_lock(workspace_id):
            current = self._processes.get(workspace_id)
            if current is not None and current.process.is_alive():
                return current.url, current.password
            return None

    async def _start(self, workspace_id: str, root: Path) -> _WorkspaceProcess:
        try:
            installed = version("copyparty")
        except PackageNotFoundError as error:
            raise RuntimeError("发行环境未安装固定版本 copyparty") from error
        if installed != COPY_PARTY_VERSION:
            raise RuntimeError(f"copyparty 版本不符，要求 {COPY_PARTY_VERSION}")
        if not root.is_dir() or root.is_symlink() or root.resolve() != root:
            raise RuntimeError("Workspace 私有上传卷尚未就绪或已变更")
        state = self._state_path / workspace_id
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        restrict_private_path_access(state, is_directory=True)
        password = secrets.token_urlsafe(36)
        config = state / "service.conf"
        atomic_write_private(config, f"[accounts]\n  backyard: {password}\n", inherit=True, sync_file=False, sync_directory=False)
        port = allocate_local_port()
        command = [
            sys.executable, "-B", "-u", "-m", "copyparty", "-c", str(config),
            "-i", "127.0.0.1", "-p", str(port), "--http-only", "--rproxy", "0", "--keep-qem",
            "--no-fpool", "--no-clone", "--dotpart", "--rm-partial",
            "--snap-wri", "1", "--snap-drop", "720", "--no-dav", "--no-zip",
            "--no-thumb", "--no-robots", "--no-logues", "--no-readme", "--no-mv",
            "--hist", str(state / "history"),
            "-v", f"{root}:/stage:rw,backyard",
        ]
        def spawn() -> None:
            log = ProcessLogStore(get_runtime_log_root()).open("workspace-up2k", port, inherited_stream=True)
            child = _spawn_logged_process(
                command, log_file=log, cwd=state, env={**os.environ, "XDG_CONFIG_HOME": str(state)},
                owned_by_gateway=True,
            )
            # 在取消可以释放工作区锁前，先将真实进程登记到原 owner。
            self._processes[workspace_id] = _WorkspaceProcess(
                ManagedProcess(child, log), f"http://127.0.0.1:{port}", password, root,
            )

        try:
            await run_sync_shielded(spawn)
            current = self._processes[workspace_id]
            async with asyncio.timeout(COPY_PARTY_STARTUP_TIMEOUT_SECONDS), httpx.AsyncClient(trust_env=False, timeout=1) as client:
                while current.process.is_alive():
                    try:
                        response = await client.get(current.url + "/stage/", params={"ls": ""},
                                                    headers={"PW": password})
                        if response.is_success:
                            return current
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.05)
            raise RuntimeError("copyparty 在私有监听就绪前退出")
        except BaseException as error:
            if current := self._processes.get(workspace_id):
                try:
                    await run_sync_shielded(current.process.close)
                except Exception as cleanup_error:  # noqa: BLE001 — 原启动错误仍为主异常，进程继续由 owner 持有。
                    error.add_note(f"copyparty 启动失败后的进程关闭失败: {cleanup_error}")
                else:
                    del self._processes[workspace_id]
            raise

    async def close(self) -> None:
        await self.reconcile(set())

    async def reconcile(self, workspace_ids: set[str]) -> None:
        for workspace_id in tuple(self._processes.keys() - workspace_ids):
            async with self._workspace_lock(workspace_id):
                current = self._processes.get(workspace_id)
                if current is not None:
                    await run_sync_shielded(current.process.close)
                    del self._processes[workspace_id]
