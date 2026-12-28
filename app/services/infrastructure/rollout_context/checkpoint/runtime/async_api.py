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
    get_checkpoint_id,
)

from app.core.session_thread_context import require_current_session_thread_owner
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.compaction import ApplyCompactionCandidateIntent
from app.services.infrastructure.rollout_context.checkpoint.runtime.langgraph_api import (
    _checkpoint_identity,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutTurnAnchor,
)


class RolloutLangGraphAsyncMixin:
    """异步等待 Saver port 的真实准入，不复制 checkpoint 业务规则。"""

    def _graph_writes(self, config: RunnableConfig, *, for_write: bool = False):
        queue = self.active_writes()
        if queue is None:
            return None
        thread_id, namespace = _checkpoint_identity(config, for_write=for_write)
        if namespace or "history_view_id" in config["configurable"]:
            return None
        owner = require_current_session_thread_owner(langgraph_thread_id=thread_id)
        if queue.owner != (owner.session_id, thread_id):
            raise RuntimeError("活动图与 SessionThread owner 不一致")
        return queue

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        queue = self._graph_writes(config)
        if queue is None:
            return await run_sync_shielded(self.get_tuple, config)
        async with queue.graph_lock:
            if (value := queue.graph.read(get_checkpoint_id(config))) is not None:
                return value
            if queue.graph.checkpoint_id is None:
                return await queue.graph.load(config)
            await queue.flush()
            return await run_sync_shielded(self.get_tuple, config)

    async def wait_for_compaction_parent(self, config: RunnableConfig) -> None:
        """采用只依赖图的父检查点。其后的独立槽位仍由原队列结清。"""
        queue = self._graph_writes(config)
        if queue is not None:
            queue.check()
            await queue.flush(queue.graph.checkpoint_position)

    async def aadopt_candidate(self, config: RunnableConfig, intent: ApplyCompactionCandidateIntent) -> CheckpointTuple:
        await self.wait_for_compaction_parent(config)
        result = await run_sync_shielded(self.adopt_candidate, config, intent)
        self.accept_adopted_checkpoint(config, result)
        return result

    def accept_adopted_checkpoint(self, config: RunnableConfig, adopted: CheckpointTuple) -> None:
        """同步授权采用和异步采用均在原提交成功后更新活动基准。"""
        if (queue := self._graph_writes(config)) is not None:
            if (self._graph_writes(adopted.config) is not queue or adopted.parent_config is None
                    or get_checkpoint_id(config) != get_checkpoint_id(adopted.parent_config)):
                raise RuntimeError("压缩采用与活动 checkpoint 的归属或父链不一致")
            queue.graph.adopt(config, adopted)

    async def aget_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str],
    ) -> dict[str, DeltaChannelHistory]:
        if (queue := self._graph_writes(config)) is not None:
            if set(channels) == {"messages"} and (head := queue.graph.read(get_checkpoint_id(config))) is not None:
                history: DeltaChannelHistory = {"writes": []}
                if "messages" in head.checkpoint["channel_values"]:
                    history["seed"] = head.checkpoint["channel_values"]["messages"]
                return {"messages": history}
            await queue.flush()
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
        queue = self._graph_writes(config, for_write=True)
        if queue is None:
            return await run_sync_shielded(self.put, config, checkpoint, metadata, new_versions)
        async with queue.graph_lock:
            if queue.graph.checkpoint_id is None and get_checkpoint_id(config):
                await queue.graph.load(config)
            return await queue.graph.put(config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        queue = self._graph_writes(config, for_write=True)
        if queue is None:
            await run_sync_shielded(self.put_writes, config, writes, task_id, task_path)
            return
        checkpoint_id = get_checkpoint_id(config)
        if not checkpoint_id:
            raise ValueError("put_writes 缺少 checkpoint_id")
        async with queue.graph_lock:
            if queue.graph.checkpoint_id is None:
                await queue.graph.load(config)
            await queue.graph.put_writes(checkpoint_id, writes, task_id, task_path)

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
