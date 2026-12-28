"""监听任务的原生清理仍在执行时，原 owner 不能丢弃或再次取消它。"""

from __future__ import annotations

import asyncio
import multiprocessing
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from watchfiles import Change

import app.services.infrastructure.workspace_file_watch_service as watch_module
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileChangeBatch,
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files.watch_runtime import _serve


@pytest.mark.parametrize("disconnect", [False, True], ids=["shutdown", "peer-closed"])
def test_native_watch_shutdown_only_acknowledges_connected_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disconnect: bool,
) -> None:
    failures = []
    monkeypatch.setattr(threading, "excepthook", failures.append)
    peer, child = multiprocessing.Pipe()
    server = threading.Thread(target=_serve, args=(child,))
    server.start()
    try:
        options = {"yield_on_timeout": True, "rust_timeout": 50}
        peer.send(("start", 1, ((tmp_path,), options)))
        assert peer.poll(5) and peer.recv() == ("batch", 1, set())
        if not disconnect:
            peer.send(("shutdown", 0, None))
            assert peer.poll(5) and peer.recv() == ("stopped", 1, None)
    finally:
        peer.close()
        server.join(timeout=5)
    assert not server.is_alive() and child.closed
    assert not [failure.exc_value for failure in failures]


@dataclass
class NativeWatch:
    initialized: asyncio.Event = field(default_factory=asyncio.Event)
    cleaning: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    interrupted: bool = False
    starts: int = 0
    failures: dict[Path, RuntimeError] = field(default_factory=dict)


@dataclass
class WatchCase:
    service: WorkspaceFileWatchService
    roots: tuple[Path, ...]
    native: NativeWatch
    queue: asyncio.Queue[WorkspaceFileChangeBatch]


@pytest.fixture
async def watch_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[WatchCase]:
    root = tmp_path / "workspace"
    root.mkdir()
    native = NativeWatch()
    native.initialized.set()

    async def watch(_runtime, _root: Path, **_options: object) -> AsyncIterator[set[tuple[Change, str]]]:
        native.starts += 1
        try:
            await native.initialized.wait()
            yield set()
            await asyncio.Event().wait()
        finally:
            native.cleaning.set()
            try:
                await native.release.wait()
            except asyncio.CancelledError:
                native.interrupted = True
                raise
            finally:
                native.finished.set()
                if error := native.failures.get(_root):
                    raise error

    monkeypatch.setattr(watch_module.FileWatchRuntime, "watch", watch)
    service = WorkspaceFileWatchService(workspace_root=root)
    queue: asyncio.Queue[WorkspaceFileChangeBatch] = asyncio.Queue()
    await service._acquire((root,), queue)
    try:
        yield WatchCase(service, (root,), native, queue)
    finally:
        native.release.set()
        await service.shutdown()


async def _turns() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.parametrize("release_subscription", [False, True], ids=["shutdown", "last-subscriber"])
async def test_original_watcher_stays_registered_until_cleanup_finishes(
    watch_case: WatchCase, release_subscription: bool,
) -> None:
    service, native = watch_case.service, watch_case.native
    key = service._watcher_key(watch_case.roots[0], None)
    original = service._watchers[key].task
    close = asyncio.create_task(
        service._release(watch_case.roots, watch_case.queue) if release_subscription else service.shutdown()
    )
    try:
        await asyncio.wait_for(native.cleaning.wait(), 2)
        assert not original.done() and not close.done()
        assert service._watchers[key].task is original
    finally:
        native.release.set()
        await close
    assert native.finished.is_set() and not native.interrupted
    assert service._watchers == {}


@pytest.mark.parametrize("cancel_first", [False, True], ids=["overlap", "cancelled-waiter"])
async def test_repeated_shutdown_waits_for_original_cleanup_without_recancelling(
    watch_case: WatchCase, cancel_first: bool,
) -> None:
    service, native = watch_case.service, watch_case.native
    first = asyncio.create_task(service.shutdown())
    second: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(native.cleaning.wait(), 2)
        if cancel_first:
            first.cancel("只取消关闭观察者")
            with pytest.raises(asyncio.CancelledError, match="只取消关闭观察者"):
                await first
        second = asyncio.create_task(service.shutdown())
        await _turns()
        assert not second.done(), "重试不能将尚未完成的原生清理当作已经关闭"
        assert not native.finished.is_set() and not native.interrupted
        assert native.starts == 1
    finally:
        native.release.set()
        await asyncio.gather(first, *([second] if second is not None else []), return_exceptions=True)
    assert service._watchers == {} and not native.interrupted


async def test_new_subscription_waits_for_last_subscriber_cleanup(watch_case: WatchCase) -> None:
    service, native = watch_case.service, watch_case.native
    close = asyncio.create_task(service._release(watch_case.roots, watch_case.queue))
    replacement_queue: asyncio.Queue[WorkspaceFileChangeBatch] = asyncio.Queue()
    replacement: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(native.cleaning.wait(), 2)
        replacement = asyncio.create_task(service._acquire(
            watch_case.roots, replacement_queue,
        ))
        await _turns()
        assert not replacement.done() and native.starts == 1
        native.release.set()
        await asyncio.wait_for(asyncio.gather(close, replacement), 2)
        assert native.starts == 2
        key = service._watcher_key(watch_case.roots[0], None)
        assert set(service._watchers[key].subscribers) == {replacement_queue}
    finally:
        native.release.set()
        await asyncio.gather(close, *([replacement] if replacement is not None else []), return_exceptions=True)


async def test_shutdown_rejects_new_subscriptions_and_ready_waits(watch_case: WatchCase) -> None:
    service, native = watch_case.service, watch_case.native
    close = asyncio.create_task(service.shutdown())
    try:
        await asyncio.wait_for(native.cleaning.wait(), 2)
        with pytest.raises(RuntimeError, match="文件监听服务.*停止.*订阅"):
            await service._acquire(watch_case.roots, asyncio.Queue())
        with pytest.raises(RuntimeError, match="文件监听服务.*停止.*订阅"):
            await service.wait_until_ready(watch_case.roots)
        assert native.starts == 1
    finally:
        native.release.set()
        await close
    with pytest.raises(RuntimeError, match="文件监听服务.*停止.*订阅"):
        await service._acquire(watch_case.roots, asyncio.Queue())


async def test_cancelling_subscription_before_ready_releases_its_registered_watcher(watch_case: WatchCase) -> None:
    service, native = watch_case.service, watch_case.native
    root = watch_case.roots[0].parent / "initializing"
    root.mkdir()
    native.initialized.clear()
    stream = service.subscribe_roots((root,))
    pending = asyncio.create_task(anext(stream))
    try:
        await _turns()
        assert native.starts == 2 and not pending.done()
        pending.cancel("取消未就绪订阅")
        await asyncio.wait_for(native.cleaning.wait(), 2)
        assert not pending.done(), "原生清理完成前仍由本次订阅收尾持有"
        native.release.set()
        with pytest.raises(asyncio.CancelledError, match="取消未就绪订阅"):
            await pending
        assert set(service._watchers) == {service._watcher_key(watch_case.roots[0], None)}
        assert service._watchers[next(iter(service._watchers))].subscribers == {watch_case.queue}
        assert not native.interrupted
    finally:
        native.release.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await stream.aclose()


async def test_other_root_can_subscribe_while_original_root_is_cleaning(watch_case: WatchCase) -> None:
    service, native = watch_case.service, watch_case.native
    root = watch_case.roots[0].parent / "peer"
    root.mkdir()
    close = asyncio.create_task(service._release(watch_case.roots, watch_case.queue))
    try:
        await asyncio.wait_for(native.cleaning.wait(), 2)
        await asyncio.wait_for(service._acquire((root,), asyncio.Queue()), 2)
        assert native.starts == 2 and not close.done()
        assert not native.finished.is_set()
    finally:
        native.release.set()
        await close


@pytest.mark.parametrize("failure_count", [1, 2])
@pytest.mark.parametrize("last_subscriber", [False, True], ids=["shutdown", "last-subscriber"])
async def test_stop_keeps_original_cleanup_failures_visible_on_retry(
    watch_case: WatchCase, failure_count: int, last_subscriber: bool,
) -> None:
    root = watch_case.roots[0].parent / "failing-close"
    roots = tuple(root / str(index) for index in range(3))
    for directory in roots:
        directory.mkdir(parents=True)
    service = WorkspaceFileWatchService(workspace_root=root)
    failures = {directory: RuntimeError(f"原监听清理失败-{index}")
                for index, directory in enumerate(roots[:failure_count])}
    watch_case.native.failures.update(failures)
    watch_case.native.release.set()
    queue: asyncio.Queue[WorkspaceFileChangeBatch] = asyncio.Queue()
    await service._acquire(roots, queue)
    starts = watch_case.native.starts
    for _ in range(2):
        with pytest.raises((RuntimeError, BaseExceptionGroup)) as caught:
            await (service._release(roots, queue) if last_subscriber else service.shutdown())
        errors = caught.value.exceptions if isinstance(caught.value, BaseExceptionGroup) else (caught.value,)
        assert errors == tuple(failures.values())
        assert set(service._watchers) == {service._watcher_key(directory, None) for directory in failures}
        assert all(watcher.task.done() for watcher in service._watchers.values())
        assert watch_case.native.starts == starts
