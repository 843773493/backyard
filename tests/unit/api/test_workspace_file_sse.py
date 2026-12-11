"""POST /workspace/files/events SSE 适配层单元测试。

沿用 tests/unit/api 既有规范：直接调用公开处理函数隔离依赖，
不启动真实 Workspace 后端进程。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from app.api import workspace as workspace_api
from app.api.deps import (
    get_config_service,
    get_session_catalog_service,
    get_session_service,
    get_workspace_activity_service,
    get_workspace_file_watch_service,
    get_workspace_service,
    verify_local_token,
)
from app.api.workspace import stream_workspace_file_events
from app.core.trace_middleware import TraceMiddleware
from app.schemas.internal_v2.workspace import WorkspaceFileWatchRequest
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileChange,
    WorkspaceFileChangeBatch,
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_service import WorkspaceService


class _Source:
    """先产出固定批次、随后阻塞的订阅源，并在关闭时记录状态。"""

    def __init__(self, batches: list[WorkspaceFileChangeBatch]) -> None:
        self._batches = list(batches)
        self.release = asyncio.Event()
        self.release.set()
        self.closed = False

    def __aiter__(self) -> _Source:
        return self

    async def __anext__(self) -> WorkspaceFileChangeBatch:
        await self.release.wait()
        if self._batches:
            return self._batches.pop(0)
        await asyncio.Event().wait()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


class _WatchService:
    """只实现端点需要的根解析与订阅入口。"""

    def __init__(self, source: _Source, root: Path) -> None:
        self._source = source
        self._root = root

    def resolve_watch_roots(self, extra_paths: list[str], *, include_workspace: bool) -> tuple[Path, ...]:
        return (self._root,)

    def subscribe_roots(
        self,
        roots: tuple[Path, ...],
        *,
        ready: asyncio.Event,
    ) -> _Source:
        ready.set()
        return self._source


async def _open_stream(
    monkeypatch: pytest.MonkeyPatch,
    source: _Source,
    workspace_service: WorkspaceService,
) -> tuple[object, _Source]:
    # 端点内联使用模块级常量，这里缩短间隔以观测空闲窗口。
    monkeypatch.setattr(workspace_api, "EVENT_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    response = await stream_workspace_file_events(
        WorkspaceFileWatchRequest(paths=[]),
        "local-dev-token",
        watch_service=_WatchService(source, Path(workspace_service.root_path)),
        workspace_service=workspace_service,
    )
    return response.body_iterator, source


@pytest.mark.asyncio
async def test_workspace_file_sse_uses_shared_no_cache_headers(
    monkeypatch: pytest.MonkeyPatch,
    workspace_service: WorkspaceService,
) -> None:
    """文件流与其它 SSE 端点必须发出同一份反缓存响应头。"""
    monkeypatch.setattr(workspace_api, "EVENT_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    response = await stream_workspace_file_events(
        WorkspaceFileWatchRequest(paths=[]),
        "local-dev-token",
        watch_service=_WatchService(_Source([]), Path(workspace_service.root_path)),
        workspace_service=workspace_service,
    )

    try:
        assert response.headers["Cache-Control"] == "no-cache"
        assert response.headers["X-Accel-Buffering"] == "no"
        assert response.media_type == "application/x-ndjson"
    finally:
        await response.body_iterator.aclose()


@pytest.mark.asyncio
async def test_workspace_file_sse_emits_heartbeat_while_idle(
    monkeypatch: pytest.MonkeyPatch,
    workspace_service: WorkspaceService,
) -> None:
    """无文件变更时在心跳间隔后收到 SSE 注释心跳。"""
    stream, source = await _open_stream(monkeypatch, _Source([]), workspace_service)

    assert json.loads(await asyncio.wait_for(anext(stream), timeout=0.5))["event"] == "ready"
    frame = await asyncio.wait_for(anext(stream), timeout=0.5)

    assert frame == '{"type":"heartbeat"}\n'
    # 心跳必须是 SSE 注释，不得伪装成业务事件。
    assert "event:" not in frame
    assert "data:" not in frame
    await stream.aclose()
    assert source.closed is True


@pytest.mark.asyncio
async def test_workspace_file_sse_emits_changes_frame(
    monkeypatch: pytest.MonkeyPatch,
    workspace_service: WorkspaceService,
) -> None:
    """有变更时输出完整 changes 事件帧，且不掺入心跳。"""
    source = _Source(
        [
            WorkspaceFileChangeBatch(
                changes=(WorkspaceFileChange(kind="create", path=str(Path(workspace_service.root_path) / "a.txt")),),
            )
        ]
    )
    stream, _ = await _open_stream(monkeypatch, source, workspace_service)

    assert json.loads(await asyncio.wait_for(anext(stream), timeout=0.5))["event"] == "ready"
    frame = await asyncio.wait_for(anext(stream), timeout=0.5)

    assert json.loads(frame)["event"] == "changes"
    assert '"kind":"create"' in frame
    assert frame.endswith("\n")
    assert ": heartbeat" not in frame
    await stream.aclose()


@pytest.mark.asyncio
async def test_workspace_file_sse_error_frame_closes_source(
    monkeypatch: pytest.MonkeyPatch,
    workspace_service: WorkspaceService,
) -> None:
    """监听错误产出 error 帧后收尾，并额外关闭源订阅。"""
    source = _Source([WorkspaceFileChangeBatch(error="监听失败")])
    source.release.clear()
    stream, _ = await _open_stream(monkeypatch, source, workspace_service)

    assert json.loads(await asyncio.wait_for(anext(stream), timeout=0.5))["event"] == "ready"
    source.release.set()
    frame = await asyncio.wait_for(anext(stream), timeout=0.5)

    assert json.loads(frame)["event"] == "error"
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(stream), timeout=0.5)
    # workspace 流与 trace/message 流的差异：收尾必须主动 aclose 源迭代器。
    assert source.closed is True


@pytest.mark.asyncio
async def test_workspace_file_sse_closes_source_on_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
    workspace_service: WorkspaceService,
) -> None:
    """源耗尽时停止并关闭源订阅，不泄漏任务。"""

    class _Exhausted(_Source):
        async def __anext__(self) -> WorkspaceFileChangeBatch:
            raise StopAsyncIteration

    source = _Exhausted([])
    stream, _ = await _open_stream(monkeypatch, source, workspace_service)

    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(stream), timeout=0.5)
    assert source.closed is True


@pytest.fixture
async def workspace_service(empty_workspace_scope: tuple[str, Path]):
    root = empty_workspace_scope[1]
    config = Mock(spec=ConfigService)
    config.get_workspace_file_default_limit.return_value = 500
    service = WorkspaceService(config_service=config, workspace_root=root)
    await service.start()
    yield service
    await service.stop()
    service.close()


@pytest.mark.asyncio
async def test_real_watch_failure_reports_native_diagnostic(
    monkeypatch: pytest.MonkeyPatch, workspace_service: WorkspaceService, caplog: pytest.LogCaptureFixture,
) -> None:
    import app.services.infrastructure.workspace_file_watch_service as watch_module

    root = Path(workspace_service.root_path)
    async def failing_watch(_runtime, *_roots, **_options):
        yield set()
        raise PermissionError(13, "Permission denied", str(root / "private.txt"))

    monkeypatch.setattr(watch_module.FileWatchRuntime, "watch", failing_watch)
    watcher = watch_module.WorkspaceFileWatchService(workspace_root=root)
    response = await stream_workspace_file_events(
        WorkspaceFileWatchRequest(paths=[]), "local-dev-token",
        watch_service=watcher, workspace_service=workspace_service,
    )
    try:
        frame = await asyncio.wait_for(anext(response.body_iterator), timeout=3)
        if json.loads(frame)["event"] == "ready":
            frame = await asyncio.wait_for(anext(response.body_iterator), timeout=3)
        assert json.loads(frame)["event"] == "error"
        assert "PermissionError" in frame and "errno=13" in frame
        assert str(root / "private.txt") in frame
        assert str(root / "private.txt") in caplog.text
    finally:
        await response.body_iterator.aclose()
        await watcher.shutdown()


@pytest.fixture
async def file_observation_client(workspace_service: WorkspaceService):
    watcher = WorkspaceFileWatchService(workspace_root=Path(workspace_service.root_path))
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.include_router(workspace_api.router, prefix="/api/v1")
    app.dependency_overrides[get_workspace_service] = lambda: workspace_service
    app.dependency_overrides[get_workspace_file_watch_service] = lambda: watcher
    app.dependency_overrides[get_config_service] = lambda: object()
    app.dependency_overrides[get_session_service] = lambda: object()
    app.dependency_overrides[get_session_catalog_service] = lambda: object()
    app.dependency_overrides[get_workspace_activity_service] = lambda: object()
    app.dependency_overrides[verify_local_token] = lambda: "local-test"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://files.test") as client:
            yield client
    finally:
        await watcher.shutdown()


@pytest.mark.parametrize("stage", ["open", "stream"])
@pytest.mark.parametrize("failure_kind", ["filesystem", "unexpected"])
async def test_file_observation_failure_serialization_preserves_native_diagnostic(
    file_observation_client: httpx.AsyncClient, workspace_service: WorkspaceService,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    stage: str, failure_kind: str,
) -> None:
    root = Path(workspace_service.root_path)
    filename = str(root / "private-observer-sentinel.sqlite")
    error = OSError(5, "Input/output error", filename) if failure_kind == "filesystem" else RuntimeError(
        "损坏的文件观察状态: " + filename,
    )

    def fail(*_args, **_kwargs):
        raise error

    if stage == "open":
        monkeypatch.setattr(workspace_service.file_paths, "resolve", fail)
    else:
        async def fail_subscribe(*_args, **_kwargs):
            raise error
            yield

        monkeypatch.setattr(WorkspaceFileWatchService, "subscribe_roots", fail_subscribe)
    response = await file_observation_client.post(
        "/api/v1/workspace/files/events",
        json={"paths": []},
        headers={"X-Request-ID": "file-observation-failure"},
    )
    assert response.status_code == (500 if stage == "open" else 200)
    assert response.headers["X-Request-ID"] == "file-observation-failure"
    assert type(error).__name__ in response.text
    assert filename in response.text
    assert filename in caplog.text
    origin = "in fail" if stage == "open" else "in fail_subscribe"
    assert any(str(error) in record.getMessage() and origin in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_open_deep_file_registers_only_its_parent_and_rebinds_missing_directory(
    workspace_service: WorkspaceService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(workspace_service.root_path)
    parent = root / "visible/deep"
    parent.parent.mkdir()
    hidden = root / "out/unused/large"
    hidden.mkdir(parents=True)
    path = parent / "notes.txt"
    watcher = WorkspaceFileWatchService(workspace_root=root)
    native = watcher._runtime.watch
    registered: list[Path] = []

    def record(directory: Path, **options):
        assert options["recursive"] is False
        registered.append(directory)
        return native(directory, **options)

    monkeypatch.setattr(watcher._runtime, "watch", record)
    uri = workspace_service.file_paths.reference(path)
    stream = workspace_api._directory_event_source([uri], watcher, workspace_service)
    try:
        async with asyncio.timeout(8):
            assert (await anext(stream)).ready
            assert registered == [parent.parent]
            parent.mkdir()
            path.write_text("created outside Workbench\n")
            while parent not in registered:
                await anext(stream)
            path.write_text("edited after native registration\n")
            while True:
                result = await anext(stream)
                if any(item.path == uri and item.kind == "edit" for item in result.changes):
                    break
            assert registered == [parent.parent, parent]
    finally:
        await stream.aclose()
        await watcher.shutdown()
