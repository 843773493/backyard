from __future__ import annotations

import asyncio
import errno
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from multiprocessing.reduction import ForkingPickler
from pathlib import Path

import pytest
from watchfiles import Change
from watchfiles._rust_notify import WatchfilesRustInternalError

import app.services.infrastructure.workspace_file_watch_service as watch_module
from app.services.infrastructure.workspace_file_watch_service import (
    FILE_WATCH_QUEUE_SIZE,
    WORKSPACE_FILE_WATCH_FILTER,
    WorkspaceFileChange,
    WorkspaceFileChangeBatch,
    WorkspaceFileWatchService,
)

_WorkspaceWatchStarter = Callable[
    [],
    Awaitable[asyncio.Task[WorkspaceFileChangeBatch]],
]


@pytest.fixture(params=[False, True], ids=["logging", "logging-unavailable"])
def watch_diagnostic_sink(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog):
    blocked = tmp_path / "blocked-log-parent"
    blocked.write_text("不是目录", encoding="utf-8")
    original = logging.Logger.callHandlers

    def call_handlers(logger: logging.Logger, record: logging.LogRecord) -> None:
        original(logger, record)
        if request.param and record.name in {watch_module.__name__, "app.core.failures"}:
            with (blocked / "service.log").open("a", encoding="utf-8"):
                pass

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(logging.Logger, "callHandlers", call_handlers)
    return bool(request.param), blocked


@pytest.mark.asyncio
async def test_watch_failure_publishes_original_error_and_releases_subscribers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, watch_diagnostic_sink,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    failure = PermissionError(errno.EACCES, "原监听拒绝", str(root))
    release_failure = asyncio.Event()
    stream_closed = asyncio.Event()

    async def failing_watch(_runtime, _root: Path, **_options):
        try:
            yield set()
            await release_failure.wait()
            raise failure
        finally:
            stream_closed.set()

    monkeypatch.setattr(watch_module.FileWatchRuntime, "watch", failing_watch)
    service = WorkspaceFileWatchService(workspace_root=root)
    stream = service.subscribe_roots((root,))
    next_batch = asyncio.create_task(anext(stream))
    try:
        await asyncio.wait_for(service.wait_until_ready((root,)), timeout=2)
        release_failure.set()
        batch = await asyncio.wait_for(next_batch, timeout=2)
        assert batch.changes == () and not batch.overflow
        assert batch.error is not None
        assert "PermissionError" in batch.error and f"errno={errno.EACCES}" in batch.error
        assert str(root) in batch.error and "原监听拒绝" in batch.error
        broken_logging, blocked = watch_diagnostic_sink
        assert str(blocked) not in batch.error
        if broken_logging:
            assert "diagnostic_sink_error=NotADirectoryError" in batch.error
            assert str(blocked) in "\n".join(failure.__notes__)
        logged, = [record.getMessage() for record in caplog.records
                   if record.name == "app.core.failures" and record.levelno == logging.ERROR]
        assert "stage=workspace-file-watch" in logged
        assert f"PermissionError: {failure}" in logged
        assert stream_closed.is_set()
        await stream.aclose()
        assert service._watchers == {}
    finally:
        release_failure.set()
        next_batch.cancel()
        await asyncio.gather(next_batch, return_exceptions=True)
        await stream.aclose()
        await service.shutdown()


def test_watch_roots_deduplicate_nested_shortcuts(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    nested = workspace / "nested"
    external = tmp_path / "external"
    nested.mkdir(parents=True)
    external.mkdir()
    service = WorkspaceFileWatchService(workspace_root=workspace)

    roots = service.resolve_watch_roots([str(nested), str(external), str(external)])

    assert roots == (external.resolve(), workspace.resolve())


async def test_native_initialization_error_survives_process_transport(tmp_path: Path, caplog) -> None:
    service = WorkspaceFileWatchService(workspace_root=tmp_path)
    missing = tmp_path / "missing"
    stream = service.subscribe_roots((missing,))
    try:
        batch = await asyncio.wait_for(anext(stream), 5)
        assert batch.error is not None and "FileNotFoundError" in batch.error
        assert str(missing) not in batch.error
        assert str(missing) in caplog.text
    finally:
        await stream.aclose()
        await service.shutdown()


def test_native_extension_error_preserves_type_and_diagnostic_across_transport() -> None:
    error = WatchfilesRustInternalError("原生监听失败")
    error.add_note("原生错误详情")
    transported = ForkingPickler.loads(ForkingPickler.dumps(error))
    assert type(transported) is type(error)
    assert transported.args == error.args and transported.__notes__ == error.__notes__


async def test_native_process_death_is_reported_and_reaped(tmp_path: Path, caplog) -> None:
    service = WorkspaceFileWatchService(workspace_root=tmp_path)
    stream = service.subscribe_roots((tmp_path,))
    pending = asyncio.create_task(anext(stream))
    try:
        await asyncio.wait_for(service.wait_until_ready((tmp_path,)), 5)
        process = service._runtime._process
        assert process is not None
        process.kill()
        batch = await asyncio.wait_for(pending, 5)
        assert batch.error is not None and "error=RuntimeError" in batch.error
        assert "文件监听进程意外断开" in caplog.text
        await stream.aclose()
        retry = service.subscribe_roots((tmp_path,))
        try:
            repeated = await asyncio.wait_for(anext(retry), 5)
            assert repeated.error is not None and "error=RuntimeError" in repeated.error
        finally:
            await retry.aclose()
        with pytest.raises(RuntimeError, match="文件监听进程退出失败"):
            await asyncio.wait_for(service.shutdown(), 5)
        with pytest.raises(ValueError, match="process object is closed"):
            process.is_alive()
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await stream.aclose()
        await asyncio.gather(service.shutdown(), return_exceptions=True)


def test_watch_roots_reject_filesystem_root(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = WorkspaceFileWatchService(workspace_root=workspace)

    with pytest.raises(ValueError, match="禁止递归监听文件系统根目录"):
        service.resolve_watch_roots([str(Path(tmp_path.anchor))])

    with pytest.raises(ValueError, match="必须是绝对目录"):
        service.resolve_watch_roots(["relative/path"])


@pytest.fixture
async def live_workspace_watch(
    tmp_path: Path,
) -> AsyncIterator[
    tuple[Path, _WorkspaceWatchStarter]
]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = WorkspaceFileWatchService(workspace_root=workspace)
    streams: list[AsyncIterator[WorkspaceFileChangeBatch]] = []
    pending_batches: list[asyncio.Task[WorkspaceFileChangeBatch]] = []

    async def start_watching() -> asyncio.Task[WorkspaceFileChangeBatch]:
        stream = service.subscribe([])
        streams.append(stream)
        next_batch = asyncio.create_task(anext(stream))
        pending_batches.append(next_batch)
        await asyncio.wait_for(
            service.wait_until_ready(service.resolve_watch_roots([])),
            timeout=10,
        )
        return next_batch

    try:
        yield workspace, start_watching
    finally:
        for next_batch in pending_batches:
            if not next_batch.done():
                next_batch.cancel()
        await asyncio.gather(*pending_batches, return_exceptions=True)
        for stream in streams:
            await stream.aclose()
        await service.shutdown()


def test_watcher_filters_boxteam_runtime_before_watch_batches(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    internal_file = workspace / ".boxteam" / "sessions" / "stream.state.json"
    source_file = workspace / "parry_arena" / "main.gd"

    assert WORKSPACE_FILE_WATCH_FILTER(Change.modified, str(internal_file)) is False
    assert WORKSPACE_FILE_WATCH_FILTER(Change.modified, str(source_file)) is True


def test_queue_overflow_is_reported_instead_of_silently_dropping() -> None:
    queue: asyncio.Queue[WorkspaceFileChangeBatch] = asyncio.Queue(
        maxsize=FILE_WATCH_QUEUE_SIZE,
    )
    subscribers = {queue}
    batch = WorkspaceFileChangeBatch(
        changes=(WorkspaceFileChange(kind="edit", path="/tmp/example"),),
    )
    for _ in range(FILE_WATCH_QUEUE_SIZE):
        WorkspaceFileWatchService._publish(subscribers, batch)

    WorkspaceFileWatchService._publish(subscribers, batch)

    assert queue.qsize() == 1
    assert queue.get_nowait().overflow is True

    for _ in range(FILE_WATCH_QUEUE_SIZE):
        WorkspaceFileWatchService._publish(subscribers, batch)
    WorkspaceFileWatchService._publish(
        subscribers,
        WorkspaceFileChangeBatch(error="watch stopped"),
    )
    assert queue.qsize() == 1
    assert queue.get_nowait().error == "watch stopped"


def test_internal_path_filter_is_shared_across_subscribers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    internal_root = tmp_path / ".boxteam"
    internal_change = WorkspaceFileChange(
        kind="edit",
        path=str(internal_root / "state.json"),
    )
    workspace_change = WorkspaceFileChange(
        kind="edit",
        path=str(tmp_path / "main.py"),
    )
    batch = WorkspaceFileChangeBatch(changes=(internal_change, workspace_change))
    public_queue_a = _watch_queue()
    public_queue_b = _watch_queue()
    internal_queue = _watch_queue()
    subscribers = {
        public_queue_a: False,
        public_queue_b: False,
        internal_queue: True,
    }
    path_checks: list[str] = []
    is_path_under = watch_module._is_path_under

    def count_path_check(path: str, root: Path) -> bool:
        path_checks.append(path)
        return is_path_under(path, root)

    monkeypatch.setattr(watch_module, "_is_path_under", count_path_check)

    WorkspaceFileWatchService._publish(
        subscribers,
        batch,
        internal_root=internal_root,
    )

    public_batch_a = public_queue_a.get_nowait()
    public_batch_b = public_queue_b.get_nowait()
    assert path_checks == [internal_change.path, workspace_change.path]
    assert public_batch_a is public_batch_b
    assert public_batch_a.changes == (workspace_change,)
    assert internal_queue.get_nowait() is batch


@pytest.mark.asyncio
async def test_live_watcher_delivers_external_file_change(
    live_workspace_watch: tuple[Path, _WorkspaceWatchStarter],
) -> None:
    workspace, start_watching = live_workspace_watch
    next_batch = await start_watching()
    changed_file = workspace / "external.txt"
    changed_file.write_text("changed", encoding="utf-8")
    batch = await asyncio.wait_for(next_batch, timeout=2)

    assert any(
        change.kind == "create" and change.path == str(changed_file.resolve())
        for change in batch.changes
    )


@pytest.mark.asyncio
async def test_live_watcher_preserves_lexical_path_when_file_becomes_symlink(
    live_workspace_watch: tuple[Path, _WorkspaceWatchStarter],
) -> None:
    workspace, start_watching = live_workspace_watch
    source = workspace / "same-name.txt"
    source.write_text("original", encoding="utf-8")
    target = workspace.parent / "external-target.txt"
    target.write_text("external", encoding="utf-8")
    next_batch = await start_watching()
    source.unlink()
    source.symlink_to(target)
    batch = await asyncio.wait_for(next_batch, timeout=2)

    assert any(change.path == str(source) for change in batch.changes)
    assert all(change.path != str(target) for change in batch.changes)


@pytest.mark.asyncio
async def test_live_watcher_hides_internal_symlink_to_external_target(
    live_workspace_watch: tuple[Path, _WorkspaceWatchStarter],
) -> None:
    workspace, start_watching = live_workspace_watch
    internal = workspace / ".boxteam"
    internal.mkdir(parents=True)
    target = workspace.parent / "external-target.txt"
    target.write_text("external", encoding="utf-8")
    next_batch = await start_watching()
    (internal / "external-link.txt").symlink_to(target)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(next_batch, timeout=0.5)


@pytest.mark.asyncio
async def test_live_watcher_ignores_workspace_internal_state(
    live_workspace_watch: tuple[Path, _WorkspaceWatchStarter],
) -> None:
    workspace, start_watching = live_workspace_watch
    internal = workspace / ".boxteam"
    internal.mkdir(parents=True)
    first_batch = await start_watching()
    internal_file = internal / "rollout" / "index.sqlite-shm"
    internal_file.parent.mkdir()
    internal_file.write_bytes(b"internal")
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(first_batch, timeout=0.5)


def _watch_queue() -> asyncio.Queue[WorkspaceFileChangeBatch]:
    return asyncio.Queue(maxsize=FILE_WATCH_QUEUE_SIZE)


@pytest.mark.asyncio
async def test_same_root_subscribers_share_single_watcher_task(
    tmp_path: Path,
) -> None:
    """同一 root 的多个订阅者必须共享同一条底层 watcher 任务。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = WorkspaceFileWatchService(workspace_root=workspace)
    roots = service.resolve_watch_roots([])
    queue_a = _watch_queue()
    queue_b = _watch_queue()
    try:
        await service._acquire(roots, queue_a, include_internal_paths=False)
        await service.wait_until_ready(roots)
        key = service._watcher_key(roots[0], True, None)
        task_a = service._watchers[key].task

        await service._acquire(roots, queue_b, include_internal_paths=False)

        assert len(service._watchers) == 1
        assert service._watchers[key].task is task_a
        assert len(service._watchers[key].subscribers) == 2
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_last_subscriber_release_stops_underlying_watcher(
    tmp_path: Path,
) -> None:
    """非末位释放保留底层 watcher；末位释放才停止并移除它。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = WorkspaceFileWatchService(workspace_root=workspace)
    roots = service.resolve_watch_roots([])
    queue_a = _watch_queue()
    queue_b = _watch_queue()
    try:
        await service._acquire(roots, queue_a, include_internal_paths=False)
        await service.wait_until_ready(roots)
        await service._acquire(roots, queue_b, include_internal_paths=False)
        key = service._watcher_key(roots[0], True, None)
        task_a = service._watchers[key].task

        await service._release(roots, queue_b)
        # 仍有订阅者：底层 watcher 必须存活。
        assert len(service._watchers) == 1
        assert task_a.done() is False

        await service._release(roots, queue_a)
        # 末位释放：底层 watcher 停止并移除。
        assert service._watchers == {}
        assert task_a.done() is True
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_different_roots_do_not_share_watcher(tmp_path: Path) -> None:
    """不同 root 各持有独立 watcher 任务，不互相共享。"""
    workspace = tmp_path / "workspace"
    external = tmp_path / "external"
    workspace.mkdir()
    external.mkdir()
    service = WorkspaceFileWatchService(workspace_root=workspace)
    workspace_roots = service.resolve_watch_roots([])
    external_roots = service.resolve_watch_roots([str(external)])
    try:
        await service._acquire(
            workspace_roots, _watch_queue(), include_internal_paths=False
        )
        await service.wait_until_ready(workspace_roots)
        workspace_key = service._watcher_key(workspace_roots[0], True, None)
        await service._acquire(
            external_roots, _watch_queue(), include_internal_paths=False
        )
        await service.wait_until_ready(external_roots)
        external_key = service._watcher_key(external_roots[0], True, None)

        assert len(service._watchers) == 2
        assert (
            service._watchers[workspace_key].task
            is not service._watchers[external_key].task
        )
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_watcher_options_define_sharing_boundary(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = WorkspaceFileWatchService(workspace_root=workspace)
    root = workspace.resolve()
    queue_recursive = _watch_queue()
    queue_shallow = _watch_queue()
    queue_filtered = _watch_queue()
    def root_filter(change: WorkspaceFileChange) -> bool:
        return change.path.endswith("wanted.txt")

    try:
        await service._acquire((root,), queue_recursive, include_internal_paths=False)
        await service._acquire(
            (root,), queue_shallow, include_internal_paths=False, recursive=False,
        )
        await service._acquire(
            (root,), queue_filtered, include_internal_paths=False,
            recursive=True, change_filter=root_filter,
        )

        assert len(service._watchers) == 3
        assert service._watcher_key(root, True, None) in service._watchers
        assert service._watcher_key(root, False, None) in service._watchers
        assert service._watcher_key(root, True, root_filter) in service._watchers
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_change_filter_drops_irrelevant_changes_before_queue_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "watch-root"
    root.mkdir()
    irrelevant = root / "unrelated.txt"
    queue: asyncio.Queue[WorkspaceFileChangeBatch] = asyncio.Queue(maxsize=1)
    queued_batch = WorkspaceFileChangeBatch(
        changes=(WorkspaceFileChange(kind="edit", path=str(root / "kept.txt")),),
    )
    queue.put_nowait(queued_batch)

    async def fake_awatch(_runtime, _root: Path, **_options):
        yield {(Change.modified, str(irrelevant))}
        yield {(Change.modified, str(irrelevant))}

    monkeypatch.setattr(watch_module.FileWatchRuntime, "watch", fake_awatch)

    def only_kept_changes(change: WorkspaceFileChange) -> bool:
        return change.path.endswith("kept.txt")

    service = WorkspaceFileWatchService(workspace_root=root)
    await service._watch_root(
        root.resolve(), {queue: True}, asyncio.Event(),
        recursive=False, change_filter=only_kept_changes,
    )

    assert queue.qsize() == 1
    assert queue.get_nowait() is queued_batch
