"""控制真实消息流维护的触发时刻和文件清理屏障。"""

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Annotated

from boxteam_plugin_sdk.maintenance import MaintenanceTask
from fastapi import Depends, Header

import app.workspace_lifecycle as lifecycle
from app.api.deps import verify_local_token, workspace_container_scope
from app.services.infrastructure.message_stream_store import MessageStreamStore
from tests.support.e2e_control.backend_app import app

_start_maintenance = lifecycle.start_maintenance
_remove_process_files = MessageStreamStore._remove_process_files
_registered: dict[str, MaintenanceTask] = {}
_deletion_entered = Event()
_allow_deletion = Event()
_target: str | None = None


def _observe_registration(tasks, *, identity, **kwargs):
    task, = (task for task in tasks if task.id == "workspace-message-stream-retire")
    assert task.interval_ms == 3_600_000 and not task.run_immediately
    _registered[identity] = task
    return _start_maintenance(tasks, identity=identity, **kwargs)


def _pause_one_deletion(store, session_id, stream_id):
    if stream_id == _target:
        _deletion_entered.set()
        if not _allow_deletion.wait(30):
            raise TimeoutError("浏览器未释放文件清理屏障")
    return _remove_process_files(store, session_id, stream_id)


lifecycle.start_maintenance = _observe_registration
MessageStreamStore._remove_process_files = _pause_one_deletion


@app.post(
    "/api/internal/test-message-stream-retirement", include_in_schema=False,
    dependencies=[Depends(verify_local_token), Depends(workspace_container_scope)],
)
async def run_retirement(
    turn_stream_id: str,
    workspace_id: Annotated[str, Header(alias="X-BoxTeam-Workspace-Id")],
):
    global _target
    _target = turn_stream_id
    _deletion_entered.clear()
    _allow_deletion.clear()
    try:
        # 只推进回收时钟。若正常周期跳过了占用项，触发后续周期复检。
        now = datetime.now(UTC) + timedelta(days=8)
        batches = []
        for _ in range(5):
            batch = asdict(await _registered[workspace_id].run(now=now))
            batches.append(batch)
            if _deletion_entered.is_set():
                return {**batch, "batches": batches}
            await asyncio.sleep(0.1)
        raise RuntimeError(f"后续回收周期均未进入目标流清理: {batches}")
    finally:
        _target = None


@app.get("/api/internal/test-message-stream-retirement", include_in_schema=False)
async def retirement_status(_: Annotated[str, Depends(verify_local_token)]):
    return {"deleting": _deletion_entered.is_set()}


@app.put("/api/internal/test-message-stream-retirement", include_in_schema=False)
async def release_retirement(_: Annotated[str, Depends(verify_local_token)]):
    _allow_deletion.set()
    return {"released": True}
