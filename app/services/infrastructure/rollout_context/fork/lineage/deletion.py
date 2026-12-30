"""在会话独占生命周期内释放 Fork 引用并删除目标 Thread 的本地历史。"""

from __future__ import annotations

import shutil
from contextlib import AsyncExitStack, closing
from typing import TYPE_CHECKING

from app.core.session_lifecycle_gate import SessionLifecycleGate
from app.core.shielded_cleanup import run_sync_shielded
from app.services.infrastructure.rollout_context.operations.history_schedule import (
    RolloutHistorySchedule,
    history_schedule_path,
)

if TYPE_CHECKING:
    from app.services.infrastructure.attachment_blob_catalog.store import (
        AttachmentBlobStore,
    )


class RolloutForkDeletionMixin:
    async def delete_thread(self, session_id: str, *, thread_id: str, attachment_store: AttachmentBlobStore | None) -> None:
        await self.release_fork_retentions(session_id, target_thread_id=thread_id)
        self._storage._active_fork_materializations.difference_update(
            key
            for key in tuple(self._storage._active_fork_materializations)
            if key[:2] == (session_id, thread_id)
        )

        def remove_history() -> None:
            if attachment_store is not None:
                attachment_store.release_thread_references(session_id, thread_id)
            rollout = self._storage.root(session_id, thread_id=thread_id)
            with self._storage._lock(thread_id, "", session_id=session_id):
                if rollout.exists():
                    shutil.rmtree(rollout)
                with closing(RolloutHistorySchedule(history_schedule_path(self._storage.sessions_dir))) as schedule:
                    schedule.release_outputs(session_id, thread_id)

        async with AsyncExitStack() as cleanup:
            # 上传按 holder → Session gate 发布；删除必须按同一锁序先排空正文 I/O。
            if attachment_store is not None:
                await cleanup.enter_async_context(attachment_store.deletion_holder.lock_for(session_id))
            async with SessionLifecycleGate(self._storage.sessions_dir).exclusive(session_id):
                await run_sync_shielded(remove_history)
        if attachment_store is not None:
            await attachment_store.process_pending_directories()
