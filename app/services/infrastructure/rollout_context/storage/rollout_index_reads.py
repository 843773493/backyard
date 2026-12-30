"""rollout checkpoint index 的读取快照与维护。"""

from __future__ import annotations

import sqlite3
import stat
from collections.abc import (
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.config_migration_guard import (
    ROLLOUT_V91_MIGRATION_JOURNAL,
    ROLLOUT_V92_MIGRATION_JOURNAL,
)
from app.domain.itemized.errors import FormatDispatchError
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutCheckpointIndex,
    RolloutManifest,
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
    _path_status,
    _RolloutFileLock,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    rollout_index_body_version,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    ItemCommitCoordinator,
    strict_non_negative_int,
    strict_optional_text,
    strict_text,
    validate_commit_boundary,
)

__all__ = ["RolloutIndexMixin"]

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


class DeferredRolloutUpgrade(Exception):
    """先结束只读事务及共享锁，再进入 Thread 独占升级。"""


class RolloutIndexMixin:
    if TYPE_CHECKING:
        _host: RolloutStorage

    def read_lock(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str = "",
    ) -> _RolloutFileLock:
        """读取只借用既有锁文件，不物化缺失 rollout。"""
        root = self._host.root(session_id, checkpoint_ns, thread_id=thread_id)
        return self._read_lock_at(root, session_id, thread_id)

    def _read_lock_at(self, root: Path, session_id: str, thread_id: str) -> _RolloutFileLock:
        lock_path = root.parent / ".rollout.write.lock"
        lock = _path_status(lock_path)
        if lock is None and _path_status(root) is None:
            raise RolloutNotMaterializedError(
                f"rollout 尚未物化: session_id={session_id}, thread_id={thread_id}"
            )
        if lock is None or not stat.S_ISREG(lock.st_mode):
            raise RuntimeError(
                "recovery_required: rollout 缺少既有普通写锁文件: "
                f"session_id={session_id}, thread_id={thread_id}"
            )
        with self._host._locks_guard:
            writer = self._host._locks.get((session_id, thread_id))
        return _RolloutFileLock(lock_path, exclusive=False, writer=writer)

    def open_read_snapshot(
        self, session_id: str, thread_id: str, checkpoint_ns: str | None = "", *,
        validate_integrity: bool = False, stable_metadata: bool = False, allow_damaged_locator: bool = True,
        active_prefix: bool = False,
    ) -> RolloutReadSnapshot:
        try:
            return self._open_read_snapshot(
                session_id, thread_id, checkpoint_ns, validate_integrity=validate_integrity,
                stable_metadata=stable_metadata, allow_damaged_locator=allow_damaged_locator, active_prefix=active_prefix,
            )
        except DeferredRolloutUpgrade:
            self._host._upgrade_thread_rollout(session_id, thread_id, checkpoint_ns or "")
            return self._open_read_snapshot(
                session_id, thread_id, checkpoint_ns, validate_integrity=validate_integrity,
                stable_metadata=stable_metadata, allow_damaged_locator=allow_damaged_locator, active_prefix=active_prefix,
            )

    def _open_read_snapshot(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str | None = "",
        *,
        validate_integrity: bool = False,
        stable_metadata: bool = False,
        allow_damaged_locator: bool = True,
        active_prefix: bool = False,
    ) -> RolloutReadSnapshot:
        """打开只读事务；未指定 namespace 时从同库选择已发布的 manifest。"""
        if checkpoint_ns is not None and not isinstance(checkpoint_ns, str):
            raise TypeError("rollout checkpoint_ns 必须是字符串或 null")
        with self._host._path_resolver.thread_resolution_scope(), ExitStack() as cleanup:
            root = self._host.root(session_id, checkpoint_ns or "", thread_id=thread_id)
            jsonl_path = root / "rollout.jsonl"
            index_path = root / "index.sqlite"
            file_lock = self._read_lock_at(root, session_id, thread_id)
            # 只有活动前缀的纯读取可以与追加并发。可触发派生索引修复的常规历史读取仍独占其快照范围。
            execution = self._host._execution_connections.get() if active_prefix and not validate_integrity else None
            file_lock.acquire(execution=execution)
            cleanup.callback(file_lock.release)
            try:
                # 连接入口已检查目录和索引。正文的类型和长度须在同一次 lstat 中取得，
                # 且必须晚于读事务的首次查询，否则并发追加可能使文件长度落后于提交位置。
                connection = self._host._connect(
                    thread_id, checkpoint_ns or "", session_id=session_id, read_only=True,
                )
                cleanup.callback(connection.close)
                connection.execute("BEGIN")
                deferred = self._host._deferred_rollout_version(connection)
                body = _path_status(jsonl_path)
                if body is None or not stat.S_ISREG(body.st_mode):
                    raise RuntimeError(
                        "recovery_required: rollout 权威文件缺失或路径非法；禁止读取时重建: "
                        f"session_id={session_id}, thread_id={thread_id}"
                    )
                if not stable_metadata and self._host.fork_paths.source_snapshot(session_id) is None and (
                    deferred is not None or self._host._has_thread_rollout_journal(index_path)
                ):
                    raise DeferredRolloutUpgrade
                if deferred is not None and stable_metadata:
                    # 已登记旧库仅允许读取与正文格式无关的控制事实。
                    if self._host._rollout_format(connection) != rollout_index_body_version(deferred):
                        raise FormatDispatchError("旧 Rollout SQLite 与 JSONL 版本不一致，保留原件")
                else:
                    self._host._require_current_rollout_format(connection)
                if validate_integrity:
                    self._validate_schema_state(connection)
                    self._host._validate_reasoning_projection_connection(connection)
                else:
                    self._validate_open_schema(
                        connection, index_path, expected_version=deferred if stable_metadata else None,
                    )
                actual_owner = current_scope(connection, require_published=True)
                expected_owner = (session_id, thread_id)
                if actual_owner != expected_owner:
                    raise ValueError(
                        "source-mismatch: 读取方与目标 rollout catalog owner 不一致; "
                        f"expected={expected_owner!r}, actual={actual_owner!r}"
                    )
                if validate_integrity:
                    self._host._validate_commit_offsets(connection, jsonl_path)
                else:
                    # 完整审计已核对同一末尾边界，只有普通读取需要单独检查。
                    frozen = next((entry for name in (ROLLOUT_V91_MIGRATION_JOURNAL, ROLLOUT_V92_MIGRATION_JOURNAL)
                                   if stable_metadata and deferred is not None and deferred < 91
                                   and (entry := index_path.with_name(name)).exists()), None)
                    if frozen is not None:
                        # 正文可能已切换，旧索引只按本次计划的原件验证。读取控制事实不推进发布。
                        from configs.maintenance.session_history import (
                            frozen_rollout_body,
                        )

                        jsonl_path = frozen_rollout_body(index_path, frozen)
                        body = jsonl_path.lstat()
                        if not stat.S_ISREG(body.st_mode):
                            raise RuntimeError(f"rollout 升级原件不是安全普通文件: {jsonl_path}")
                    validate_commit_boundary(
                        connection, body.st_size,
                        allow_damaged_locator=allow_damaged_locator and not stable_metadata,
                    )
                integrity = (
                    connection.execute("PRAGMA integrity_check").fetchone()[0]
                    if validate_integrity
                    else "ok"
                )
                if integrity != "ok":
                    raise RuntimeError(
                        "recovery_required: rollout SQLite integrity_check 失败: "
                        f"session_id={session_id}, thread_id={thread_id}: {integrity}"
                    )
                if checkpoint_ns is None:
                    namespace = connection.execute(
                        "SELECT checkpoint_ns FROM checkpoint_namespace_state ORDER BY checkpoint_ns LIMIT 1"
                    ).fetchone()
                    if namespace is None:
                        raise RuntimeError("rollout 缺少已发布的 checkpoint namespace 状态")
                    checkpoint_ns = strict_text(namespace[0], field="checkpoint_namespace_state.checkpoint_ns", allow_empty=True)
                manifest = self._manifest_from_connection(connection, checkpoint_ns)
            except sqlite3.DatabaseError as error:
                raise RuntimeError(
                    "recovery_required: rollout SQLite 无法读取；"
                    "必须从已验证的 SQLite backup 执行显式恢复，禁止从 JSONL 重建: "
                    f"session_id={session_id}, thread_id={thread_id}"
                ) from error
            snapshot = RolloutReadSnapshot(
                session_id,
                thread_id,
                checkpoint_ns,
                manifest,
                connection,
                file_lock,
                thread_node=root.parent,
                sessions_root=self._host.sessions_dir,
            )
            cleanup.pop_all()
            return snapshot

    def validate_index(
        self, session_id: str, thread_id: str, checkpoint_ns: str = ""
    ) -> RolloutReadSnapshot:
        """执行完整 SQLite integrity_check。"""
        return self.open_read_snapshot(
            session_id,
            thread_id,
            checkpoint_ns,
            validate_integrity=True,
        )

    def repair_index(
        self,
        thread_id: str,
        checkpoint_ns: str = "",
        *,
        session_id: str,
        manifest: RolloutManifest | None = None,
    ) -> None:
        del manifest
        raise RuntimeError(
            "SQLite 是 rollout 控制状态的权威来源，不能从 rollout.jsonl 重建 index；请恢复 SQLite 备份"
        )

    def _append_records_transaction(
        self,
        connection: sqlite3.Connection,
        thread_id: str,
        checkpoint_ns: str,
        items: Sequence[CanonicalItemRecord],
        *,
        session_id: str,
        commit_kind: str,
        commit_mode: str | None = None,
        outcome: str | None = None,
        metadata: Mapping[str, object] | None = None,
        subject_id: str | None = None,
        idempotency_key: str | None = None,
        begin_transaction: bool = True,
        timestamp: str | None = None,
    ) -> tuple[int, int]:
        """原子提交一批 Item 及其目录和控制记录。"""
        path = self._host.jsonl_path(session_id, checkpoint_ns, thread_id=thread_id)
        coordinator = ItemCommitCoordinator(
            jsonl_path=path, observed_prefix=self._host._jsonl_prefixes.get(path),
            canonical_writer=self._host._insert_canonical_item,
        )
        return coordinator.append(
            connection,
            items,
            commit_kind=commit_kind,
            commit_mode=commit_mode,
            outcome=outcome,
            metadata=metadata,
            subject_id=subject_id,
            idempotency_key=idempotency_key,
            begin_transaction=begin_transaction,
            timestamp=timestamp,
        )

    def _checkpoint_index(self, row: Sequence[object]) -> RolloutCheckpointIndex:
        if len(row) != 16:
            raise RuntimeError(
                f"checkpoint index 列数非法: expected=16, got={len(row)}"
            )
        blobs = (row[13], row[15])
        if any(not isinstance(blob, bytes) for blob in blobs):
            raise RuntimeError("checkpoint index blob 字段必须是 bytes")
        return RolloutCheckpointIndex(
            strict_text(row[0], field="checkpoints.checkpoint_id"),
            strict_text(row[1], field="checkpoints.checkpoint_ns", allow_empty=True),
            strict_non_negative_int(row[2], field="checkpoints.commit_id"),
            strict_non_negative_int(
                row[3], field="checkpoints.message_sequence"
            ),
            strict_non_negative_int(row[4], field="checkpoints.message_count"),
            strict_optional_text(
                row[5], field="checkpoints.parent_checkpoint_id"
            ),
            strict_text(row[6], field="checkpoints.view_id"),
            strict_text(row[7], field="checkpoints.branch_id"),
            strict_non_negative_int(
                row[8], field="checkpoints.checkpoint_version"
            ),
            strict_text(row[9], field="checkpoints.checkpoint_timestamp"),
            strict_text(row[10], field="checkpoints.checkpoint_json"),
            strict_text(row[11], field="checkpoints.metadata_json"),
            strict_text(row[12], field="checkpoints.versions_seen_type"),
            blobs[0],
            strict_text(row[14], field="checkpoints.pending_sends_type"),
            blobs[1],
        )

    def rollout_id(
        self, thread_id: str, checkpoint_ns: str = "", *, session_id: str
    ) -> str:
        with self.open_read_snapshot(session_id, thread_id, checkpoint_ns) as snapshot:
            return snapshot.rollout_id

    @contextmanager
    def _existing_index_connection(
        self,
        thread_id: str,
        checkpoint_ns: str,
        *,
        session_id: str,
    ) -> Iterator[sqlite3.Connection]:
        """读取既有 authority；完全损坏时只报告恢复要求，不创建新库。"""
        try:
            with self._host._connect(
                thread_id,
                checkpoint_ns,
                session_id=session_id,
                read_only=True,
            ) as connection:
                index = self._host.index_path(session_id, checkpoint_ns, thread_id=thread_id)
                if self._host.fork_paths.source_snapshot(session_id) is not None or not (
                    self._host._has_thread_rollout_journal(index) or self._host._deferred_rollout_version(connection)
                ):
                    yield connection
                    return
            self._host._upgrade_thread_rollout(session_id, thread_id, checkpoint_ns)
            with self._host._connect(thread_id, checkpoint_ns, session_id=session_id, read_only=True) as connection:
                yield connection
        except sqlite3.DatabaseError as error:
            raise RuntimeError(
                "recovery_required: rollout SQLite 无法读取；"
                "必须从已验证的 SQLite backup 执行显式恢复，禁止从 JSONL 重建: "
                f"session_id={session_id}, thread_id={thread_id}"
            ) from error
