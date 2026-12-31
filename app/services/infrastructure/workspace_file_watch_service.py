from __future__ import annotations

import asyncio
import errno
import os
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from watchfiles import Change

from app.core.failures import failure_detail
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceDirectoryRevisionDTO,
)
from app.services.infrastructure.workspace_files.watch_runtime import FileWatchRuntime

FILE_WATCH_DEBOUNCE_MS = 200
FILE_WATCH_STEP_MS = 50
FILE_WATCH_QUEUE_SIZE = 32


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
    operation_ids: tuple[str, ...] = ()
    ready: bool = False


WorkspaceFileChangeFilter = Callable[[WorkspaceFileChange], bool]
_WatchRoot = Path | tuple[Path, ...]
_WatcherKey = tuple[_WatchRoot, int | None]


@dataclass(slots=True)
class _SharedWatcher:
    task: asyncio.Task[None]
    subscribers: set[asyncio.Queue[WorkspaceFileChangeBatch]]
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
            if not path.exists():
                raise FileNotFoundError(errno.ENOENT, "文件监听路径不存在", str(path))
            if not path.is_dir():
                raise NotADirectoryError(errno.ENOTDIR, "文件监听路径不是目录", str(path))
            roots.append(path)
        return tuple(roots)

    async def subscribe_roots(
        self,
        roots: tuple[Path, ...],
        *,
        change_filter: WorkspaceFileChangeFilter | None = None,
        ready: asyncio.Event | None = None,
        grouped: bool = False,
    ) -> AsyncGenerator[WorkspaceFileChangeBatch, None]:
        queue: asyncio.Queue[WorkspaceFileChangeBatch] = asyncio.Queue(
            maxsize=FILE_WATCH_QUEUE_SIZE,
        )
        targets = self._targets(roots, grouped)
        await self._acquire(
            targets,
            queue,
            change_filter=change_filter,
        )
        try:
            if ready is not None:
                ready.set()
            while True:
                yield await queue.get()
        finally:
            # 订阅者通过 starlette StreamingResponse 驱动；客户端断开时后续 await
            # 会被二次取消。释放必须屏蔽取消跑完，否则 watchfiles 任务与订阅队列
            # 永久泄漏。
            await run_cleanup_shielded(
                lambda: self._release(
                    targets, queue, change_filter=change_filter,
                )
            )

    async def watch_git_plan(self, roots: tuple[Path, ...]) -> AsyncGenerator[WorkspaceFileChangeBatch, None]:
        # Git owner 为每个实际工作树持有一组已经剪枝的浅注册，共用原监听进程。
        async with aclosing(self._runtime.watch(
            roots[0], *roots[1:], recursive=False, force_polling=False, watch_filter=None,
            debounce=FILE_WATCH_DEBOUNCE_MS, step=FILE_WATCH_STEP_MS, rust_timeout=FILE_WATCH_STEP_MS,
            yield_on_timeout=True,
        )) as source:
            ready = True
            async for raw in source:
                if ready:
                    yield WorkspaceFileChangeBatch(ready=True)
                    ready = False
                if raw is None:
                    yield WorkspaceFileChangeBatch(overflow=True)
                elif raw:
                    yield WorkspaceFileChangeBatch(changes=tuple(
                        WorkspaceFileChange(kind=self._change_kind(change), path=os.path.abspath(path))
                        for change, path in raw
                    ))

    async def wait_until_ready(
        self,
        roots: tuple[Path, ...],
        *,
        change_filter: WorkspaceFileChangeFilter | None = None,
        grouped: bool = False,
    ) -> None:
        """等待指定共享 watcher 已完成首次底层监听初始化。"""
        for root in self._targets(roots, grouped):
            key = self._watcher_key(root, change_filter)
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

    @staticmethod
    def _targets(roots: tuple[Path, ...], grouped: bool) -> tuple[_WatchRoot, ...]:
        # 共同增删的浅层目录共用一次原生注册。独立订阅仍按单个根共享。
        if grouped:
            # 原 owner 已核验并冻结实际路径，建立和等待就绪必须使用同一个键。
            if not all(path.is_absolute() for path in roots):
                raise ValueError("分组监听需要已核验的绝对目录")
            return (tuple(sorted(set(roots))),) if len(roots) > 1 else roots
        return tuple(dict.fromkeys(path.resolve() for path in roots))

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
        roots: tuple[_WatchRoot, ...],
        queue: asyncio.Queue[WorkspaceFileChangeBatch],
        *,
        change_filter: WorkspaceFileChangeFilter | None = None,
    ) -> None:
        keys = tuple(dict.fromkeys(self._watcher_key(root, change_filter)
                                  for root in roots))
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
                            subscribers = {queue}
                            ready = asyncio.Event()
                            label = key[0] if isinstance(key[0], Path) else f"{key[0][0]}:{len(key[0])}"
                            task = asyncio.create_task(
                                self._watch_root(
                                    key[0], subscribers, ready,
                                    change_filter=change_filter,
                                ),
                                name=f"backyard-file-watch:{label}",
                            )
                            watcher = _SharedWatcher(task=task, subscribers=subscribers, ready=ready)
                            self._watchers[key] = watcher
                        else:
                            watcher.subscribers.add(queue)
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
                    roots, queue, change_filter=change_filter,
                ))
            except BaseException as release_error:  # noqa: BLE001 - 同时保留订阅原错和清理失败。
                raise BaseExceptionGroup("文件监听订阅与清理均失败", [error, release_error]) from None
            raise

    async def _release(
        self,
        roots: tuple[_WatchRoot, ...],
        queue: asyncio.Queue[WorkspaceFileChangeBatch],
        *,
        change_filter: WorkspaceFileChangeFilter | None = None,
    ) -> None:
        watchers_to_stop: dict[_WatcherKey, _SharedWatcher] = {}
        async with self._lock:
            for root in roots:
                key = self._watcher_key(root, change_filter)
                watcher = self._watchers.get(key)
                if watcher is None:
                    continue
                watcher.subscribers.discard(queue)
                if watcher.subscribers:
                    continue
                self._stop_watcher(watcher)
                watchers_to_stop[key] = watcher
        await self._drain_watchers(tuple(watchers_to_stop.items()))

    async def _watch_root(
        self,
        root: _WatchRoot,
        subscribers: set[asyncio.Queue[WorkspaceFileChangeBatch]],
        ready: asyncio.Event,
        *,
        change_filter: WorkspaceFileChangeFilter | None,
    ) -> None:
        try:
            first_iteration = True
            roots = (root,) if isinstance(root, Path) else root
            async for raw_changes in self._runtime.watch(
                roots[0], *roots[1:],
                recursive=False,
                watch_filter=None,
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
                    self._publish(subscribers, WorkspaceFileChangeBatch(changes=changes))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._publish(
                subscribers,
                WorkspaceFileChangeBatch(error=failure_detail(
                    error, stage="workspace-file-watch", label="文件监听失败",
                    include_reason=not isinstance(error, OSError) or error.filename is not None,
                )),
            )
            # 取消后的原生收尾失败必须返回 owner，不能以错误帧代替停止证明。
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
        finally:
            ready.set()

    def _watcher_key(
        self,
        root: _WatchRoot,
        change_filter: WorkspaceFileChangeFilter | None,
    ) -> _WatcherKey:
        return (root, id(change_filter) if change_filter is not None else None)

    @staticmethod
    def _publish(
        subscribers: set[asyncio.Queue[WorkspaceFileChangeBatch]],
        batch: WorkspaceFileChangeBatch,
    ) -> None:
        for queue in tuple(subscribers):
            if queue.full():
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(
                    batch
                    if batch.error is not None
                    else WorkspaceFileChangeBatch(overflow=True)
                )
                continue
            queue.put_nowait(batch)

    @staticmethod
    def _change_kind(change: Change) -> Literal["create", "edit", "delete"]:
        if change == Change.added:
            return "create"
        if change == Change.deleted:
            return "delete"
        if change == Change.modified:
            return "edit"
        raise ValueError(f"未知文件变更类型: {change}")
