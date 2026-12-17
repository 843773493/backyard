"""LangGraph CheckpointSaver 的异步适配层。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any

from langchain_core.messages import BaseMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    DeltaChannelHistory,
)

from app.core.session_thread_context import require_current_session_thread_owner
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.compaction import ApplyCompactionCandidateIntent
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutTurnAnchor,
)


class RolloutLangGraphAsyncMixin:
    """异步等待 Saver port 的真实准入，不复制 checkpoint 业务规则。"""

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return await run_sync_shielded(self.get_tuple, config)

    async def aadopt_candidate(self, config: RunnableConfig, intent: ApplyCompactionCandidateIntent) -> CheckpointTuple:
        return await run_sync_shielded(self.adopt_candidate, config, intent)

    async def aget_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str],
    ) -> dict[str, DeltaChannelHistory]:
        return await run_sync_shielded(self.get_delta_channel_history, config=config, channels=channels)

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        owners, checkpoint_ns = self._checkpoint_list_owners(config, before=before)
        yielded = 0
        for owner in owners:
            items = self._list_owner_checkpoint_tuples(
                owner, checkpoint_ns, filter=filter, before=before, limit=limit,
            )
            while True:
                async with self._context_reader.read_lease(
                    owner.session_id, owner.thread_id, checkpoint_ns or "",
                    allow_unmaterialized=True,
                ):
                    item = next(items, None)
                if item is None:
                    break
                yield item
                yielded += 1
                if limit is not None and yielded >= limit:
                    return

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return await asyncio.to_thread(
            self.put, config, checkpoint, metadata, new_versions
        )

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        owner = require_current_session_thread_owner(langgraph_thread_id=thread_id)
        await self.delete_thread_history(owner.session_id, owner.thread_id)

    async def delete_thread_history(self, session_id: str, thread_id: str) -> None:
        await self._storage.forks.delete_thread(session_id, thread_id=thread_id, attachment_store=self._attachment_store)
        if self._attachment_store is not None:
            await self._attachment_store.recover_idle_session(session_id, messages=self)

    async def arewind(
        self,
        config: RunnableConfig,
        *,
        checkpoint_id: str,
        source_anchor: str | None = None,
        anchor_mode: str = "inclusive",
    ) -> RunnableConfig:
        return await asyncio.to_thread(
            self.rewind,
            config,
            checkpoint_id=checkpoint_id,
            source_anchor=source_anchor,
            anchor_mode=anchor_mode,
        )

    async def aresolve_turn_anchor(
        self,
        config: RunnableConfig,
        *,
        turn_id: str,
        anchor_mode: str = "inclusive",
        require_completed: bool = False,
    ) -> RolloutTurnAnchor:
        return await asyncio.to_thread(
            self.resolve_turn_anchor,
            config,
            turn_id=turn_id,
            anchor_mode=anchor_mode,
            require_completed=require_completed,
        )

    async def aresolve_latest_completed_turn_anchor(
        self,
        config: RunnableConfig,
        *,
        anchor_mode: str = "inclusive",
    ) -> RolloutTurnAnchor | None:
        return await asyncio.to_thread(
            self.resolve_latest_completed_turn_anchor,
            config,
            anchor_mode=anchor_mode,
        )

    async def amaterialize_turn_anchor(
        self,
        config: RunnableConfig,
        *,
        turn_id: str,
        anchor_mode: str = "inclusive",
    ) -> tuple[RolloutTurnAnchor, list[BaseMessage]]:
        return await asyncio.to_thread(
            self.materialize_turn_anchor,
            config,
            turn_id=turn_id,
            anchor_mode=anchor_mode,
        )

    async def arewind_to_turn(
        self,
        config: RunnableConfig,
        *,
        turn_id: str,
        anchor_mode: str = "inclusive",
        frozen_anchor: RolloutTurnAnchor | None = None,
    ) -> RunnableConfig:
        return await asyncio.to_thread(
            self.rewind_to_turn,
            config,
            turn_id=turn_id,
            anchor_mode=anchor_mode,
            frozen_anchor=frozen_anchor,
        )

    async def ahistory_replay(
        self,
        config: RunnableConfig,
        *,
        turn_id: str,
        anchor_mode: str = "inclusive",
    ) -> RunnableConfig:
        return await asyncio.to_thread(
            self.history_replay,
            config,
            turn_id=turn_id,
            anchor_mode=anchor_mode,
        )


__all__ = ["RolloutLangGraphAsyncMixin"]
