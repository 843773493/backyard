"""rollout 的唯一追加写入入口。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from langgraph.checkpoint.base import ChannelVersions, Checkpoint, CheckpointMetadata

from app.domain.itemized.compaction import ApplyCompactionCandidateIntent
from app.domain.itemized.mutation_intents import RebuildContextEpochIntent
from app.services.infrastructure.rollout_context.store import RolloutContextStore


class RolloutAppendWriter:
    """协调 canonical message、checkpoint 和 Turn finalization 的追加。

    业务层不直接组合 JSONL offset、SQLite transaction 或控制表；所有追加
    都从这里进入 ``RolloutContextStore``。消息是否稳定、角色是否合法以及跨文件
    提交顺序仍由 storage 在同一把 session 锁内校验。
    """

    def __init__(
        self,
        sessions_dir: str | Path,
        *,
        storage: RolloutContextStore | None = None,
    ) -> None:
        self._storage = storage or RolloutContextStore(sessions_dir)

    def append_checkpoint(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        parent_checkpoint_id: str | None,
        current_messages: list[object] | None,
        messages_state: str = "view",
        new_versions: ChannelVersions,
        branch_id: str | None = None,
        consume_epoch_intent: Callable[[RebuildContextEpochIntent, sqlite3.Connection], None] | None = None,
        compaction_intent: ApplyCompactionCandidateIntent | None = None,
        writer_connection: sqlite3.Connection | None = None,
    ) -> None:
        self._storage.checkpoints.append_checkpoint(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            checkpoint=checkpoint,
            metadata=metadata,
            parent_checkpoint_id=parent_checkpoint_id,
            current_messages=current_messages,
            messages_state=messages_state,
            branch_id=branch_id,
            consume_epoch_intent=consume_epoch_intent,
            compaction_intent=compaction_intent, writer_connection=writer_connection,
            new_versions=new_versions,
        )

    def append_writes(
        self,
        *,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
        writes: Iterable[tuple[str, object]],
        task_id: str,
        task_path: str,
    ) -> None:
        self._storage.checkpoints.append_writes(
            session_id=session_id,
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            checkpoint_id=checkpoint_id,
            writes=writes,
            task_id=task_id,
            task_path=task_path,
        )
    def mark_turn_terminal_status(
        self,
        *,
        session_id: str,
        thread_id: str,
        turn_id: str,
        status: str,
        checkpoint_ns: str = "",
    ) -> bool:
        """持久化失败、取消或超时 Turn 的终态。"""
        return self._storage.executions.mark_turn_terminal_status(
            session_id=session_id,
            thread_id=thread_id,
            turn_id=turn_id,
            status=status,
            checkpoint_ns=checkpoint_ns,
        )

    def mark_job_terminal_status(
        self,
        *,
        session_id: str,
        thread_id: str,
        job_id: str,
        status: str,
        checkpoint_ns: str = "",
        interrupt_request_id: str | None = None,
        failure: Mapping[str, object] | None = None,
    ) -> bool:
        return self._storage.executions.mark_job_terminal_status(
            session_id=session_id, thread_id=thread_id,
            job_id=job_id, status=status, checkpoint_ns=checkpoint_ns,
            interrupt_request_id=interrupt_request_id,
            failure=failure,
        )
