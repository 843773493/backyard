"""Gateway 与 Workspace 共用的单库记忆操作，不依赖 Thread 或模型运行时。"""

from dataclasses import asdict

from app.core.phase_observer import observe_phase
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.agent_memory import (
    HistoryMemoryPublication,
    MemoryMutation,
)
from app.services.infrastructure.agent_memory.store import (
    AgentMemoryStore,
    MemoryWriteConflict,
)


class MemoryReceiver:
    def __init__(self, store: AgentMemoryStore) -> None:
        self._store = store

    async def read(self, memory_id: str | None) -> dict[str, object]:
        if memory_id is not None:
            return asdict(await run_sync_shielded(self._store.read, memory_id))
        return asdict(await run_sync_shielded(self._store.read_view))

    async def accept_write(self, actor: str, operation_id: str, payload: MemoryMutation) -> dict[str, object]:
        result = await run_sync_shielded(self._store.apply_write, actor, operation_id, payload)
        if self._store.workspace_id is not None:
            await observe_phase(operation_id, "memory.write.committed_before_receipt",
                                details={"workspace_id": self._store.workspace_id})
        return result

    async def write_receipt(self, actor: str, operation_id: str) -> dict[str, object] | None:
        return await run_sync_shielded(self._store.write_receipt, actor, operation_id)

    async def receive_publication(self, actor: str, action_id: str, payload: HistoryMemoryPublication) -> str:
        if (payload.audience == "home") != (self._store.workspace_id is None):
            raise MemoryWriteConflict("历史记忆发布的受众与目标库不一致")
        return await run_sync_shielded(self._store.publish_forwarded_history, actor, action_id, payload.entries)

    async def receive_publication_revision(self, actor: str, action_id: str) -> str | None:
        return await run_sync_shielded(self._store.forwarded_publication_revision, actor, action_id)

    async def receive_withdrawal(self, actor: str, action_id: str, contribution_id: str) -> None:
        await run_sync_shielded(self._store.retire_forwarded_publication, actor, action_id, contribution_id)

    async def withdrawal_receipt(self, actor: str, action_id: str, contribution_id: str) -> bool:
        return await run_sync_shielded(self._store.forwarded_withdrawal_receipt, actor, action_id, contribution_id)
