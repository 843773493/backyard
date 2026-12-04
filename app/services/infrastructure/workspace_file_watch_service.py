from __future__ import annotations

import asyncio
import errno
import os
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from boxteam_plugin_sdk.lifecycle import run_cleanup_shielded
from watchfiles import Change
from watchfiles.filters import DefaultFilter

from app.core.failures import failure_detail
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceDirectoryRevisionDTO,
)
from app.services.infrastructure.workspace_files.watch_runtime import FileWatchRuntime

FILE_WATCH_DEBOUNCE_MS = 200
FILE_WATCH_STEP_MS = 50
FILE_WATCH_QUEUE_SIZE = 32
WORKSPACE_FILE_WATCH_FILTER = DefaultFilter(
    ignore_dirs=[*DefaultFilter.ignore_dirs, ".boxteam"],
)
# 底层共享 watcher 必须能看到 ResourceRegistry 登记的内部资源；是否向
# 订阅者暴露由 `_publish` 按订阅选项决定。
_RESOURCE_FILE_WATCH_FILTER = DefaultFilter(
    ignore_dirs=list(DefaultFilter.ignore_dirs),
)


@dataclass(frozen=True, slots=True)
class WorkspaceFileChange:
    kind: Literal["create", "edit", "delete"]
    path: str


@dataclass(frozen=True, slots=True)
class WorkspaceFileChangeBatch:
    changes: tuple[WorkspaceFileChange, ...] = ()
    overflow: bool = False
    error: str | None = None
    directories: tuple[WorkspaceDirectoryRevisionDTO, ...] = ()
    invalidated_roots: tuple[str, ...] = ()
    ready: bool = False


WorkspaceFileChangeFilter = Callable[[WorkspaceFileChange], bool]
_WatcherKey = tuple[Path, bool, int | None]


@dataclass(slots=True)
class _SharedWatcher:
    task: asyncio.Task[None]
    subscribers: dict[asyncio.Queue[WorkspaceFileChangeBatch], bool]
    ready: asyncio.Event
    stopping: bool = False


class WorkspaceFileWatchService:
    """按路径和监听选项复用底层 watcher，并分发筛选后的变更批次。"""

    def __init__(self, *, workspace_root: Path) -> None:
        self._workspace_root = workspace_root.resolve()
        self._watchers: dict[_WatcherKey, _SharedWatcher] = {}
        self._lock = asyncio.Lock()
        self._closing = False
        self._runtime = FileWatchRuntime()

    def resolve_watch_roots(self, extra_paths: Iterable[str], *, include_workspace: bool = True) -> tuple[Path, ...]:
        candidates = [self._workspace_root] if include_workspace else []
        for value in extra_paths:
            candidate = Path(value).expanduser()
            if not candidate.is_absolute():
                raise ValueError("文件监听路径必须是绝对目录")
            candidates.append(candidate.resolve())
        unique = sorted(set(candidates), key=lambda path: (len(path.parts), str(path)))
        roots: list[Path] = []
        for path in unique:
            if path == Path(path.anchor):
                raise ValueError("禁止递归监听文件系统根目录")
            if not path.exists():
                raise FileNotFoundError(errno.ENOENT, "文件监听路径不存在", str(path))
            if not path.is_dir():
                raise NotADirectoryError(errno.ENOTDIR, "文件监听路径不是目录", str(path))
            if any(path == root or path.is_relative_to(root) for root in roots):
                continue
            roots.append(path)
        return tuple(roots)

    async def subscribe(
        self,
        extra_paths: Iterable[str],
        *,
        include_internal_paths: bool = False,
        recursive: bool = True,
        change_filter: WorkspaceFileChangeFilter | None = None,
    ) -> AsyncIterator[WorkspaceFileChangeBatch]:
        async for batch in self.subscribe_roots(
            self.resolve_watch_roots(extra_paths),
            include_internal_paths=include_internal_paths,
            recursive=recursive,
            change_filter=change_filter,
        ):
            yield batch

    async def subscribe_roots(
        self,
        roots: tuple[Path, ...],
        *,
        include_internal_paths: bool = False,
        recursive: bool = True,
        change_filter: WorkspaceFileChangeFilter | None = None,
        ready: asyncio.Event | None = None,
    ) -> AsyncGenerator[WorkspaceFileChangeBatch, None]:
        queue: asyncio.Queue[WorkspaceFileChangeBatch] = asyncio.Queue(
            maxsize=FILE_WATCH_QUEUE_SIZE,
        )
        await self._acquire(
            roots,
            queue,
            include_internal_paths=include_internal_paths,
            recursive=recursive,
            change_filter=change_filter,
        )
        try:
            if ready is not None:
                await self.wait_until_ready(roots, recursive=recursive, change_filter=change_filter)
                ready.set()
            while True:
                yield await queue.get()
        finally:
            # 订阅者通过 starlette StreamingResponse 驱动；客户端断开时后续 await
            # 会被二次取消。释放必须屏蔽取消跑完，否则 watchfiles 任务与订阅队列
            # 永久泄漏。
            await run_cleanup_shielded(
                lambda: self._release(
                    roots, queue, recursive=recursive, change_filter=change_filter,
                )
            )

    async def wait_until_ready(
        self,
        roots: tuple[Path, ...],
        *,
        recursive: bool = True,
        change_filter: WorkspaceFileChangeFilter | None = None,
    ) -> None:
        """等待指定共享 watcher 已完成首次底层监听初始化。"""
        resolved_roots = tuple(path.resolve() for path in roots)
        for root in resolved_roots:
            key = self._watcher_key(root, recursive, change_filter)
            while True:
                async with self._lock:
                    self._require_open()
                    watcher = self._watchers.get(key)
                if watcher is None:
                    await asyncio.sleep(0)
                    continue
                await watcher.ready.wait()
                if watcher.task.done():
                    watcher.task.result()
                break

    async def shutdown(self) -> None:
        async with self._lock:
            self._closing = True
            watchers = tuple(self._watchers.items())
            for _, watcher in watchers:
                if not watcher.stopping:
                    self._publish(
                        watcher.subscribers,
                        WorkspaceFileChangeBatch(error="文件监听服务已停止"),
                    )
                    self._stop_watcher(watcher)
        await self._drain_watchers(watchers)
        await self._runtime.close()

    def _require_open(self) -> None:
        if self._closing:
            raise RuntimeError("文件监听服务已停止接受订阅")

    @staticmethod
    def _stop_watcher(watcher: _SharedWatcher) -> None:
        if not watcher.stopping:
            watcher.stopping = True
            watcher.task.cancel()

    async def _drain_watchers(self, watchers: tuple[tuple[_WatcherKey, _SharedWatcher], ...]) -> None:
        # 原监听任务持有实际清理；取消观察者不能再次打断该任务的 finally。
        results = await asyncio.shield(asyncio.gather(
            *(watcher.task for _, watcher in watchers), return_exceptions=True,
        ))
        errors: list[BaseException] = []
        async with self._lock:
            for (key, watcher), result in zip(watchers, results, strict=True):
                if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                    errors.append(result)
                elif self._watchers.get(key) is watcher:
                    del self._watchers[key]
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("文件监听任务清理失败，保留原任务供核实", errors)

    async def _acquire(
        self,
        roots: tuple[Path, ...],
        queue: asyncio.Queue[WorkspaceFileChangeBatch],
        *,
        include_internal_paths: bool,
        recursive: bool = True,
        change_filter: WorkspaceFileChangeFilter | None = None,
    ) -> None:
        keys = tuple(dict.fromkeys(self._watcher_key(root.resolve(), recursive, change_filter) for root in roots))
        while True:
            async with self._lock:
                self._require_open()
                stopping = tuple((key, watcher) for key in keys
                                 if (watcher := self._watchers.get(key)) is not None and watcher.stopping)
                watchers_to_ready: list[_SharedWatcher] = []
                if not stopping:
                    # 先核全批已有结果，再登记订阅，避免失败到一半遗留部分订阅。
                    for key in keys:
                        watcher = self._watchers.get(key)
                        if watcher is not None and watcher.task.done():
                            watcher.task.result()
                    for key in keys:
                        watcher = self._watchers.get(key)
                        if watcher is None or watcher.task.done():
                            subscribers = {queue: include_internal_paths}
                            ready = asyncio.Event()
                            task = asyncio.create_task(
                                self._watch_root(
                                    key[0], subscribers, ready,
                                    recursive=recursive, change_filter=change_filter,
                                ),
                                name=f"boxteam-file-watch:{key[0]}",
                            )
                            watcher = _SharedWatcher(task=task, subscribers=subscribers, ready=ready)
                            self._watchers[key] = watcher
                        else:
                            watcher.subscribers[queue] = include_internal_paths
                        watchers_to_ready.append(watcher)
            if not stopping:
                break
            # 新订阅必须先等同 key 的原生清理结束，不能与旧监听重叠运行。
            await self._drain_watchers(stopping)
        try:
            for watcher in watchers_to_ready:
                await watcher.ready.wait()
                if watcher.task.done():
                    watcher.task.result()
        except BaseException as error:
            try:
                await run_cleanup_shielded(lambda: self._release(
                    roots, queue, recursive=recursive, change_filter=change_filter,
                ))
            except BaseException as release_error:  # noqa: BLE001 - 同时保留订阅原错和清理失败。
                raise BaseExceptionGroup("文件监听订阅与清理均失败", [error, release_error]) from None
            raise

    async def _release(
        self,
        roots: tuple[Path, ...],
        queue: asyncio.Queue[WorkspaceFileChangeBatch],
        *,
        recursive: bool = True,
        change_filter: WorkspaceFileChangeFilter | None = None,
    ) -> None:
        watchers_to_stop: dict[_WatcherKey, _SharedWatcher] = {}
        async with self._lock:
            for root in roots:
                key = self._watcher_key(root.resolve(), recursive, change_filter)
                watcher = self._watchers.get(key)
                if watcher is None:
                    continue
                watcher.subscribers.pop(queue, None)
                if watcher.subscribers:
                    continue
                self._stop_watcher(watcher)
                watchers_to_stop[key] = watcher
        await self._drain_watchers(tuple(watchers_to_stop.items()))

    async def _watch_root(
        self,
        root: Path,
        subscribers: dict[asyncio.Queue[WorkspaceFileChangeBatch], bool],
        ready: asyncio.Event,
        *,
        recursive: bool,
        change_filter: WorkspaceFileChangeFilter | None,
    ) -> None:
        try:
            first_iteration = True
            async for raw_changes in self._runtime.watch(
                root,
                recursive=recursive,
                # 先接收内部资源，再按订阅者过滤；否则 ResourceRegistry
                # 永远收不到 `.boxteam/skills` 的变化。
                watch_filter=_RESOURCE_FILE_WATCH_FILTER,
                debounce=FILE_WATCH_DEBOUNCE_MS,
                step=FILE_WATCH_STEP_MS,
                rust_timeout=FILE_WATCH_STEP_MS,
                yield_on_timeout=True,
            ):
                if first_iteration:
                    ready.set()
                    first_iteration = False
                if raw_changes is None:
                    self._publish(subscribers, WorkspaceFileChangeBatch(overflow=True))
                    continue
                changes = tuple(
                    WorkspaceFileChange(
                        kind=self._change_kind(change),
                        path=os.path.abspath(path),
                    )
                    for change, path in sorted(raw_changes, key=lambda item: item[1])
                )
                if changes:
                    if change_filter is not None:
                        changes = tuple(change for change in changes if change_filter(change))
                        if not changes:
                            continue
                    self._publish(
                        subscribers,
                        WorkspaceFileChangeBatch(changes=changes),
                        internal_root=self._workspace_root / ".boxteam",
                    )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._publish(
                subscribers,
                WorkspaceFileChangeBatch(error=failure_detail(
                    error, stage="workspace-file-watch", label="文件监听失败",
                )),
            )
            # 取消后的原生收尾失败必须返回 owner，不能以错误帧代替停止证明。
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
        finally:
            ready.set()

    @staticmethod
    def _watcher_key(
        root: Path,
        recursive: bool,
        change_filter: WorkspaceFileChangeFilter | None,
    ) -> _WatcherKey:
        return (root, recursive, id(change_filter) if change_filter is not None else None)

    @staticmethod
    def _publish(
        subscribers: (
            Mapping[asyncio.Queue[WorkspaceFileChangeBatch], bool]
            | set[asyncio.Queue[WorkspaceFileChangeBatch]]
        ),
        batch: WorkspaceFileChangeBatch,
        *,
        internal_root: Path | None = None,
    ) -> None:
        if isinstance(subscribers, set):
            subscriber_items = tuple((queue, True) for queue in subscribers)
        else:
            subscriber_items = tuple(subscribers.items())
        public_batch = batch
        if (
            internal_root is not None
            and batch.error is None
            and not batch.overflow
            and any(not include_internal_paths for _, include_internal_paths in subscriber_items)
        ):
            public_changes = tuple(
                change
                for change in batch.changes
                if not _is_path_under(change.path, internal_root)
            )
            public_batch = (
                WorkspaceFileChangeBatch(changes=public_changes)
                if public_changes
                else None
            )
        for queue, include_internal_paths in subscriber_items:
            batch_for_subscriber = batch if include_internal_paths else public_batch
            if batch_for_subscriber is None:
                continue
            if queue.full():
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(
                    batch_for_subscriber
                    if batch_for_subscriber.error is not None
                    else WorkspaceFileChangeBatch(overflow=True)
                )
                continue
            queue.put_nowait(batch_for_subscriber)

    @staticmethod
    def _change_kind(change: Change) -> Literal["create", "edit", "delete"]:
        if change == Change.added:
            return "create"
        if change == Change.deleted:
            return "delete"
        if change == Change.modified:
            return "edit"
        raise ValueError(f"未知文件变更类型: {change}")

def _is_path_under(path: str, root: Path) -> bool:
    try:
        Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(root)))
    except ValueError:
        return False
    return True
