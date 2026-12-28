"""控制真实消息流维护的触发时刻和过期交接屏障。"""

import asyncio
from dataclasses import asdict
from threading import Event
from typing import Annotated

from backyard_plugin_sdk.maintenance import MaintenanceTask
from fastapi import Depends, Header

import app.workspace_lifecycle as lifecycle
from app.api.deps import verify_local_token, workspace_container_scope
from app.services.infrastructure.message_stream_index import MessageStreamIndex
from app.services.infrastructure.message_stream_store import MessageStreamStore
from tests.support.e2e_control.backend_app import app

_start_maintenance = lifecycle.start_maintenance
_finish_cleanup = MessageStreamIndex.finish_cleanup
_registered: dict[str, MaintenanceTask] = {}
_cleanup_entered = Event()
_allow_cleanup = Event()
_target: str | None = None


def _observe_registration(tasks, *, identity, **kwargs):
    task, = (task for task in tasks if task.id == "workspace-message-stream-retire")
    assert task.interval_ms == 60_000 and not task.run_immediately
    _registered[identity] = task
    # 由浏览器在离线后触发这项原回调，使后台时钟不与删除屏障竞争。
    return _start_maintenance((item for item in tasks if item is not task), identity=identity, **kwargs)


def _pause_one_cleanup(index, stream_id):
    if stream_id == _target:
        assert index.stream(stream_id).required_files == 0
        _cleanup_entered.set()
        if not _allow_cleanup.wait(30):
            raise TimeoutError("浏览器未释放过期交接屏障")
    return _finish_cleanup(index, stream_id)


def _reject_file_cleanup(*_args):
    raise AssertionError("内存流回收不应启动文件删除")


lifecycle.start_maintenance = _observe_registration
MessageStreamIndex.finish_cleanup = _pause_one_cleanup
MessageStreamStore._remove_process_files = _reject_file_cleanup


@app.post(
    "/api/internal/test-message-stream-retirement", include_in_schema=False,
    dependencies=[Depends(verify_local_token), Depends(workspace_container_scope)],
)
async def run_retirement(
    turn_stream_id: str,
    workspace_id: Annotated[str, Header(alias="X-Backyard-Workspace-Id")],
):
    global _target
    _target = turn_stream_id
    _cleanup_entered.clear()
    _allow_cleanup.clear()
    try:
        # 若原维护回调跳过了占用项，触发下一批复检。
        batches = []
        for _ in range(5):
            batch = asdict(await _registered[workspace_id].run())
            batches.append(batch)
            if _cleanup_entered.is_set():
                return {**batch, "batches": batches}
            await asyncio.sleep(0.1)
        raise RuntimeError(f"后续回收周期均未进入目标流清理: {batches}")
    finally:
        _target = None


@app.get("/api/internal/test-message-stream-retirement", include_in_schema=False)
async def retirement_status(_: Annotated[str, Depends(verify_local_token)]):
    return {"retiring": _cleanup_entered.is_set()}


@app.put("/api/internal/test-message-stream-retirement", include_in_schema=False)
async def release_retirement(_: Annotated[str, Depends(verify_local_token)]):
    _allow_cleanup.set()
    return {"released": True}
