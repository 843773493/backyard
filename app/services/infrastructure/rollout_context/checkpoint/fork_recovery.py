"""Checkpoint fork 的prepared journal 与 retention 恢复 owner。"""


from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.session_catalog_store import SessionCreationRecord
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.session_control_store.fork_retention_release import (
    read_fork_retention_lease,
)
from app.core.session_creation import ForkCompletionProof
from app.core.session_lifecycle_gate import (
    NavigationTopologyGate,
    SessionDeletionPendingError,
    SessionLifecycleGate,
)
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.session_catalog import ForkSourceCaptureRecord
from app.services.infrastructure.rollout_context.checkpoint.fork_source import (
    CheckpointForkSource,
    RolloutForkResult,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.checkpoint.saver import (
        RolloutCheckpointSaver,
    )


class CheckpointForkRecovery:
    def __init__(self, *, storage, checkpoint: RolloutCheckpointSaver) -> None:
        self._storage = storage
        self._checkpoint = checkpoint

    async def begin_pinned_fork_retention_claim(self, capture: ForkSourceCaptureRecord) -> int:
        """capture identity 已预分配；在 source 短 gate 内建立同一 preparing claim。"""
        storage = self._storage
        async with (
            NavigationTopologyGate(storage.storage.sessions_dir).shared(),
            SessionLifecycleGate(storage.storage.sessions_dir).exclusive(capture.source_session_id),
        ):
            catalog = storage.forks._catalog_store()
            if catalog.get_fork_source_capture(copy_operation_id=capture.copy_operation_id) != capture:
                raise RuntimeError("fork retention claim 与冻结 capture record 不一致")
            node = catalog.get_node(capture.source_session_id)
            if node.state != "active":
                raise SessionDeletionPendingError("session_deletion_pending: fork retention source 正在删除")
            storage.storage._path_resolver.resolve_readable_thread_node(capture.source_session_id, capture.source_thread_id)
            generation = storage.forks._source_lifecycle_generation(capture.source_session_id)
            claim = storage.forks.begin_pinned_fork_retention_claim(
                claim_id=capture.fork_id, source_session_id=capture.source_session_id,
                target_session_id=capture.target_session_id,
                source_lifecycle_generation=generation,
            )
            if claim.state not in {"preparing", "active"}:
                raise RuntimeError("fork retention claim 已 released，禁止重新准入")
            # catalog blocker 先 durable；只有同 capture 的 source lease 随后
            # 提交成功才允许 capture。两库事务顺序执行，崩溃由原 target 恢复。
            control = SessionControlStore(storage.storage.fork_paths.session_node(capture.source_session_id) / CONTROL_DATABASE_NAME)
            try:
                lease = control.create_or_get_lease(
                    operation_kind="fork_retention", operation_identity="fork-retention:" + capture.fork_id,
                    preimage_hash=capture.preimage_hash, expected_generation=generation,
                    recovery_ref=capture.copy_operation_id,
                )
                if lease.state != "active":
                    raise RuntimeError("fork retention source lease 已进入释放，禁止新 capture")
            finally:
                control.close()
        return generation

    async def activate_pinned_fork_retention(self, capture: ForkSourceCaptureRecord) -> None:
        """先关闭 target journal reader，再单独取得 source gate 激活原 claim/ref。"""
        storage = self._storage
        source_checkpoint_id, source_view_id, checkpoint_ns = storage.forks.read_pinned_retention_source(capture)
        async with (
            NavigationTopologyGate(storage.storage.sessions_dir).shared(),
            SessionLifecycleGate(storage.storage.sessions_dir).exclusive(capture.source_session_id),
        ):
            node = storage.forks._catalog_store().get_node(capture.source_session_id)
            if node.state != "active":
                raise SessionDeletionPendingError("session_deletion_pending: pinned fork source 正在删除")
            claim = storage.forks._catalog_store().get_fork_retention_claim(capture.fork_id)
            control = SessionControlStore(storage.storage.fork_paths.session_node(capture.source_session_id) / CONTROL_DATABASE_NAME, read_only=True)
            try:
                lease = read_fork_retention_lease(control, capture, expected_generation=claim.source_lifecycle_generation)
                if lease is None or lease.state != "active":
                    raise RuntimeError("pinned fork activation 缺少原 active source lease")
            finally:
                control.close()
            storage.forks._retain_fork_source(
                source_session_id=capture.source_session_id, source_thread_id=capture.source_thread_id,
                source_checkpoint_id=source_checkpoint_id, source_view_id=source_view_id,
                fork_id=capture.fork_id,
                owner_session_id=capture.target_session_id, checkpoint_ns=checkpoint_ns,
            )


    async def release_prepared_fork_retentions(
        self,
        record: SessionCreationRecord,
    ) -> None:
        """在 abort/quarantine 前按 prepared target capability 释放所有引用。"""
        with self._storage.storage.fork_paths.prepared_fork_target_scope(record):
            await self._storage.forks.release_fork_retentions(record.session_id)


    def read_committed_fork_completion_proof(
        self,
        *,
        record: SessionCreationRecord,
        source_session_id: str,
        source_owner: MutationIntentOwner,
        result: RolloutForkResult,
        mode: str,
        relationship: str,
        checkpoint_ns: str,
    ) -> ForkCompletionProof:
        """只从 target 的 committed journal 构造 provider 可接受的窄证明。"""
        if (
            result.fork_id is None
            or result.materialization_id is None
            or result.source_snapshot_sha256 is None
        ):
            raise RuntimeError("fork 物化结果缺少 committed journal identity/hash")
        # 路径作用域已核验 preparing 记录及主 Thread 目录。控制库仍独立复核，
        # journal 与上下文只读取一份已提交的目标快照。
        storage = self._storage.storage
        with storage.fork_paths.prepared_fork_target_scope(record) as session_path:
            CheckpointForkSource.verify_prepared_control(record, session_path)
            with storage.open_read_snapshot(record.session_id, record.main_thread_id, checkpoint_ns) as snapshot:
                materialization_id, fork_id = self._storage.forks.read_committed_fork_materialization(
                    target_session_id=record.session_id,
                    source_session_id=source_session_id,
                    source_thread_id=source_owner.thread_id,
                    target_thread_id=record.main_thread_id, snapshot=snapshot,
                    source_checkpoint_id=result.source_checkpoint_id,
                    source_view_id=result.source_view_id,
                    fork_mode=mode,
                    relationship=relationship,
                    checkpoint_ns=checkpoint_ns,
                    fork_id=result.fork_id,
                    materialization_id=result.materialization_id,
                    source_snapshot_sha256=result.source_snapshot_sha256,
                )
                self._checkpoint.reconcile_context(
                    record.session_id, record.main_thread_id, operation="fork",
                    checkpoint_ns=checkpoint_ns, snapshot=snapshot,
                )
        return ForkCompletionProof(
            target_session_id=record.session_id,
            fork_id=fork_id,
            materialization_id=materialization_id,
        )
