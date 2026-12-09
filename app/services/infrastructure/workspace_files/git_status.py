"""一个 Workspace owner 共享 Git 状态和原生变化观察；无订阅不留缓存。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing
from pathlib import Path

from boxteam_plugin_sdk.lifecycle import run_cleanup_shielded

from app.core.failures import failure_detail, report_failure
from app.core.resource_uri import parse_resource_uri
from app.core.shielded_cleanup import run_sync_shielded
from app.core.trace_middleware import get_current_gateway_id
from app.schemas.internal_v2.workspace import (
    WorkspaceGitComparison,
    WorkspaceGitComparisonDTO,
    WorkspaceGitStatusDTO,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileChangeBatch,
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files.git_changes import (
    GitComparisonChanged,
    WorkspaceGitRepository,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths

_CONTROL_FILES = ("HEAD", "index", "packed-refs", "config", "config.worktree")


class WorkspaceGitStatus:
    def __init__(self, paths: WorkspaceFilePaths) -> None:
        self.paths = paths
        self._subscribers = 0
        self._generation = 0
        self._changed = asyncio.Event()
        self._ready = asyncio.Event()
        self._failure: str | None = None
        self._monitor: asyncio.Task[None] | None = None
        self._lifecycle = asyncio.Lock()
        self._reads = asyncio.Lock()
        self._snapshot: WorkspaceGitStatusDTO | None = None

    def _invalidate(self) -> None:
        self._generation += 1
        self._snapshot = None
        self._changed.set()
        self._changed = asyncio.Event()

    def _read(self) -> WorkspaceGitStatusDTO:
        if repo := WorkspaceGitRepository.open(self.paths.workspace):
            return repo.changes(self.paths.workspace_id, self.paths.workspace_uri)
        return WorkspaceGitStatusDTO(workspace_id=self.paths.workspace_id, root_uri=self.paths.workspace_uri, repository_id=None, changes=[])

    async def status(self, *, refresh: bool = False) -> WorkspaceGitStatusDTO:
        async with self._reads:
            if refresh:
                self._snapshot = None
            for _ in range(3):
                if self._snapshot is not None:
                    return self._snapshot
                generation = self._generation
                snapshot = await run_sync_shielded(self._read)
                if generation == self._generation:
                    if self._subscribers and self._ready.is_set() and self._failure is None:
                        self._snapshot = snapshot
                    return snapshot
            raise RuntimeError("Git 状态持续变化，未发布过期快照，请重试")

    async def compare(self, repository_id: str, path: str, comparison: WorkspaceGitComparison) -> WorkspaceGitComparisonDTO:
        parsed = parse_resource_uri(path, local_gateway_id=get_current_gateway_id())
        if (parsed.scope, parsed.scope_id, parsed.kind, parsed.gateway_authority) != (
            "workspace", self.paths.workspace_id, "files", None,
        ) or parsed.tail_segments[:1] != ("root",) or len(parsed.tail_segments) < 2:
            raise ValueError("Git 比较必须指定固定工作区内的规范文件 URI")
        parts = parsed.tail_segments[1:]
        if parts[0].casefold() == ".boxteam" or any(part.casefold() == ".git" for part in parts):
            raise ValueError("Git 管理目录不是可比较文件")

        def read() -> WorkspaceGitComparisonDTO:
            repo = WorkspaceGitRepository.open(self.paths.workspace)
            if repo is None or repo.repository_id != repository_id:
                raise GitComparisonChanged("原 Git 工作树已不可用，请刷新后重新选择")
            return repo.compare(self.paths.workspace_id, uri=parsed.display_uri, parts=parts, comparison=comparison)

        return await run_sync_shielded(read)

    async def events(self, watcher: WorkspaceFileWatchService) -> AsyncIterator[WorkspaceFileChangeBatch]:
        async with self._lifecycle:
            self._subscribers += 1
            if self._monitor is None:
                self._ready.clear()
                self._failure = None
                self._monitor = asyncio.create_task(self._observe(watcher), name="workspace-git-observation")
        try:
            await self._ready.wait()
            ready = True
            while True:
                if self._failure is not None:
                    yield WorkspaceFileChangeBatch(error=self._failure)
                    return
                changed = self._changed
                yield WorkspaceFileChangeBatch(ready=ready)
                ready = False
                await changed.wait()
        finally:
            await run_cleanup_shielded(self._release)

    async def _release(self) -> None:
        async with self._lifecycle:
            self._subscribers -= 1
            if self._subscribers == 0 and self._monitor is not None:
                self._monitor.cancel()
                await asyncio.gather(self._monitor, return_exceptions=True)
                self._monitor = None
                self._invalidate()

    async def _observe(self, watcher: WorkspaceFileWatchService) -> None:
        try:
            while True:
                repo = await run_sync_shielded(WorkspaceGitRepository.open, self.paths.workspace)
                await self._observe_layout(watcher, repo)
        except (OSError, RuntimeError, ValueError) as error:
            self._failure = report_failure(error, detail=failure_detail(error, stage="workspace-git-watch", label="Git 状态观察失败"))
            self._invalidate()
        finally:
            self._ready.set()

    async def _observe_layout(self, watcher: WorkspaceFileWatchService, repo: WorkspaceGitRepository | None) -> None:
        workspace = self.paths.workspace
        markers = {(repo.root if repo else workspace) / ".git", workspace / ".git"}
        controls = {path.parent for path in markers}
        metadata = set(markers)
        topology = set(markers)
        control_dirs = {repo.git_dir, repo.common_dir} if repo else set()
        recursive: set[Path] = set()
        if repo:
            for directory in {repo.git_dir, repo.common_dir}:
                controls.add(directory)
                metadata.update(directory / name for name in _CONTROL_FILES)
                for name in ("refs", "reftable", "info"):
                    root = directory / name
                    topology.add(root)
                    if root.is_dir():
                        (controls if name == "info" else recursive).add(root)
                        if name == "info":
                            metadata.add(root / "exclude")

        async with AsyncExitStack() as stack:
            async def subscribe(paths: tuple[Path, ...], *, recursive: bool, git_metadata: bool):
                ready = asyncio.Event()
                source = await stack.enter_async_context(aclosing(watcher.subscribe_roots(
                    paths, recursive=recursive, ready=ready, git_metadata=git_metadata,
                    git_worktree=not git_metadata,
                )))
                task = asyncio.create_task(anext(source))
                wait = asyncio.create_task(ready.wait())
                waiters.extend((task, wait))
                await asyncio.wait((task, wait), return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    if (batch := task.result()).error:
                        raise RuntimeError(batch.error)
                    self._invalidate()
                    task = asyncio.create_task(anext(source))
                    waiters.append(task)
                return task, source

            waiters: list[asyncio.Task] = []
            pending: dict[asyncio.Task, tuple[AsyncIterator[WorkspaceFileChangeBatch], bool, bool]] = {}
            try:
                for paths, deep, git_metadata in (
                    ((workspace,), True, False),
                    (tuple(controls), False, True),
                    (tuple(recursive), True, True),
                ):
                    if paths:
                        task, source = await subscribe(paths, recursive=deep, git_metadata=git_metadata)
                        pending[task] = (source, deep, git_metadata)
                # 发现和监听建立之间如果仓库被移走或重建，重绑而不是发布错误范围。
                actual = await run_sync_shielded(WorkspaceGitRepository.open, workspace)
                if actual != repo:
                    return
                self._invalidate()
                self._ready.set()
                while True:
                    done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                    changed = False
                    for task in done:
                        source, deep, git_metadata = pending.pop(task)
                        batch = task.result()
                        layout_changed = batch.error and any(not directory.is_dir() for directory in control_dirs | recursive)
                        paths = {Path(change.path) for change in batch.changes}
                        # 只用非递归监听识别控制文件，避免同一工作树事件被计算两次。
                        if layout_changed or batch.overflow or (git_metadata and paths.intersection(topology)):
                            self._ready.clear()
                            self._invalidate()
                            return
                        if batch.error:
                            raise RuntimeError(batch.error)
                        if git_metadata:
                            changed |= bool(paths if deep else paths.intersection(metadata))
                        else:
                            changed |= any(not path.is_relative_to(workspace / ".boxteam") for path in paths)
                        pending[asyncio.create_task(anext(source))] = (source, deep, git_metadata)
                    if changed:
                        self._invalidate()
            finally:
                tasks = set(waiters) | pending.keys()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
