"""冻结 rollout 的原字节安装；历史 scope 与目标存储 owner 分开。"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.filesystem import fsync_directory, fsync_file, native_io_path
from app.core.identifier import create_uuid_hex
from app.core.resource_uri import parse_resource_uri
from app.core.sqlite_state import sqlite_file_uri, utc_now_text
from app.services.infrastructure.rollout_context.fork.copy_items import (
    prune_view_prefix,
    select_view_prefix,
)
from app.services.infrastructure.rollout_context.fork.lineage.materialization_journal import (
    fork_installation_identity,
    read_installation_journal,
    write_staged_fork_journal,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    HistoricalNamespaceBinding,
    bind_captured_namespace,
    current_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.unreferenced_content import (
    collect_unreferenced_content,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    clone_members,
    insert_ordered_members,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_lineage import (
    rebuild_checkpoint_rewind_indexes,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_state_values import (
    require_checkpoint_state_values,
)
from app.services.infrastructure.rollout_context.storage.migrations.v42_sqlite_to_v43_sqlite import (
    upgrade_rollout_v42,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    _storage_failure,
    _storage_io,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    HISTORY_NAMESPACE_SCHEMA_SQL,
    ROLLOUT_SCHEMA_VERSION,
    ensure_fork_indexes,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
)

if TYPE_CHECKING:
    from app.domain.session_catalog import ForkSourceCaptureRecord
    from app.services.infrastructure.rollout_context.fork.source_snapshot import (
        ForkSourceSnapshot,
    )
    from app.services.infrastructure.rollout_context.fork.store import RolloutForkStore
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )

_COPY_BUFFER_BYTES = 1024 * 1024


def stage_captured_rollout(
    snapshot: ForkSourceSnapshot, *, target_root: Path, materialization_id: str,
) -> Path:
    """逐文件验证并复制已捕获产物，内存不随文件正文长度增长。"""
    stage = target_root.with_name(f".fork-{materialization_id}.rollout")
    with _storage_io(stage, "source-mismatch: fork 目标暂存目录创建失败", "staging", artifact="fork_target"):
        native_io_path(stage).mkdir(mode=0o700, exist_ok=False)
    try:
        with _storage_io(stage, "source-mismatch: fork 目标暂存复制失败", "staging_copy", artifact="fork_target"):
            source_root = snapshot.rollout.captured_root / "rollout"
            for captured in snapshot.rollout.files:
                relative = Path(captured.relative_path)
                if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                    raise ValueError("source-mismatch: captured rollout 文件 locator 非法")
                source = native_io_path(source_root / relative)
                if source.is_symlink() or not source.is_file():
                    raise _storage_failure(source, RuntimeError("source-mismatch: captured rollout 不是普通文件"),
                        "staging_copy", artifact="fork_target")
                destination = native_io_path(stage / relative)
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                digest = hashlib.sha256()
                length = 0
                with source.open("rb") as reader, destination.open("xb") as writer:
                    while chunk := reader.read(_COPY_BUFFER_BYTES):
                        writer.write(chunk)
                        digest.update(chunk)
                        length += len(chunk)
                    writer.flush()
                    os.fsync(writer.fileno())
                if (length, digest.hexdigest()) != (captured.size_bytes, captured.sha256):
                    raise _storage_failure(source, RuntimeError("source-mismatch: captured rollout 文件 hash/length 不一致"),
                        "staging_copy", artifact="fork_target")
        return stage
    except BaseException:
        with _storage_io(stage, "source-mismatch: fork 目标暂存清理失败", "staging_cleanup", artifact="fork_target"):
            shutil.rmtree(native_io_path(stage))
        raise


def install_captured_rollout(
    storage: RolloutStorage, snapshot: ForkSourceSnapshot, capture: ForkSourceCaptureRecord, *,
    fork_store: RolloutForkStore, source_uri: str, source_view_id: str, checkpoint_ns: str,
    prefix: bool, anchor_item_id: str | None, anchor_mode: str,
    source_view_revision: int | None, source_checkpoint_id: str | None,
) -> str:
    """在同一个目标写锁下读取恢复状态、准备暂存库并发布。"""
    if snapshot.snapshot_sha256 != capture.snapshot_sha256:
        raise RuntimeError("fork 安装制品与冻结 capture 不一致")
    identity = fork_installation_identity(capture, source_checkpoint_id)
    session, thread = capture.target_session_id, capture.target_thread_id
    materialization_id = capture.materialization_id
    lock_scope = (session, thread, checkpoint_ns)
    with storage._lock(thread, checkpoint_ns, session_id=session):
        target = storage.root(session, checkpoint_ns, thread_id=thread)
        recover_target_snapshot_publication(
            storage, target_session_id=session, target_thread_id=thread,
            checkpoint_ns=checkpoint_ns, materialization_id=materialization_id,
        )
        view_id, target_meta = _inspect_install_target(
            storage, target, capture, checkpoint_ns=checkpoint_ns, identity=identity,
        )
        storage._active_fork_materializations.add(lock_scope)
        if view_id is not None:
            return view_id
        stage = target.with_name(f".fork-{materialization_id}.rollout")
        try:
            stage_captured_rollout(snapshot, target_root=target, materialization_id=materialization_id)
            view_id = prepare_target_snapshot(
                storage, snapshot, stage=stage, fork_store=fork_store, journal_identity=identity,
                target_meta=target_meta, target_session_id=session, target_thread_id=thread,
                source_uri=source_uri, source_view_id=source_view_id, checkpoint_ns=checkpoint_ns,
                materialization_id=materialization_id, prefix=prefix, anchor_item_id=anchor_item_id,
                anchor_mode=anchor_mode, source_view_revision=source_view_revision,
                source_checkpoint_id=source_checkpoint_id,
            )
            publish_target_snapshot(
                storage, stage=stage, target_session_id=session, target_thread_id=thread,
                checkpoint_ns=checkpoint_ns, materialization_id=materialization_id,
            )
            return view_id
        except BaseException:
            storage._active_fork_materializations.discard(lock_scope)
            with _storage_io(stage, "source-mismatch: fork 目标暂存清理失败", "staging_cleanup", artifact="fork_target"):
                if native_io_path(stage).exists():
                    shutil.rmtree(native_io_path(stage))
            raise


def prepare_target_snapshot(
    storage: RolloutStorage, snapshot: ForkSourceSnapshot, *, stage: Path,
    fork_store: RolloutForkStore, journal_identity: tuple,
    target_meta: tuple[str, int] | None,
    target_session_id: str, target_thread_id: str, source_uri: str,
    source_view_id: str, checkpoint_ns: str, materialization_id: str,
    prefix: bool, anchor_item_id: str | None, anchor_mode: str,
    source_view_revision: int | None,
    source_checkpoint_id: str | None,
) -> str:
    """只创建目标协调事实与 view；历史业务行、封存 hash 和 bytes 不重写。"""
    parsed = parse_resource_uri(source_uri)
    if parsed.scope != "workspace" or parsed.kind != "session" or parsed.tail_segments != (
        snapshot.source_session_id, "threads", snapshot.source_thread_id,
    ):
        raise ValueError("source-mismatch: namespace binding 必须使用精确来源 Thread URI")
    with closing(sqlite3.connect(sqlite_file_uri(stage / "index.sqlite"), uri=True)) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        if current_scope(connection) != (snapshot.source_session_id, snapshot.source_thread_id):
            raise ValueError("source-mismatch: captured SQLite 与精确 source Thread 不一致")
        version = connection.execute("SELECT schema_version FROM database_meta WHERE singleton_id=1").fetchone()[0]
        # TODO: 0.0.77 的冻结制品移出支持窗口后，删除此处的 v42 转换。
        # 只转换已按冻结 hash 验证的目标私有副本，保留来源制品原字节。
        if version == 42:
            upgrade_rollout_v42(connection, jsonl=stage / "rollout.jsonl")
        elif version != ROLLOUT_SCHEMA_VERSION:
            raise ValueError(f"source-mismatch: captured SQLite schema v{version} 不受支持")
        connection.execute(HISTORY_NAMESPACE_SCHEMA_SQL)
        connection.execute("BEGIN IMMEDIATE")
        ensure_fork_indexes(connection)
        # 队列/claim 属于当前执行控制，不能随历史复制到目标。
        connection.execute("DELETE FROM user_questions")
        connection.execute("UPDATE user_question_state SET revision=0 WHERE singleton_id=1")
        connection.execute("DELETE FROM execution_queue_pause")
        connection.execute("DELETE FROM composer_input_payloads")
        connection.execute("DELETE FROM execution_queue")
        connection.execute("UPDATE execution_queue_revision SET revision=0 WHERE singleton_id=1")
        source_rollout_id = connection.execute(
            "SELECT rollout_id FROM database_meta WHERE singleton_id = 1",
        ).fetchone()[0]
        bind_captured_namespace(connection, HistoricalNamespaceBinding(
            session_id=snapshot.source_session_id, thread_id=snapshot.source_thread_id,
            source_uri=parsed.display_uri, source_rollout_id=source_rollout_id,
            source_snapshot_sha256=snapshot.snapshot_sha256,
        ))
        if prefix and not snapshot.rollout.selected_prefix:
            select_view_prefix(
                storage, connection, stage=stage, source_view_id=source_view_id,
                anchor_item_id=anchor_item_id, anchor_mode=anchor_mode,
                source_view_revision=source_view_revision,
                source_checkpoint_id=source_checkpoint_id, checkpoint_ns=checkpoint_ns,
            )
        # 候选记录属于来源 Thread 的任务，已采用记录也不能成为目标的任务。
        # 历史摘要、provenance 与封存正文仍由各自不可变引用保留。
        connection.execute("DELETE FROM context_compaction_candidates")
        connection.execute("DELETE FROM retention_refs WHERE reference_kind='compaction_candidate'")
        # now 是目标 fork 安装时新建 view/branch 的记账时刻，不是来源执行事件时间。
        # 来源 item/message 的业务时间由复制的历史事实保留。
        now = utc_now_text()
        target_database_created_at, rollback_offset = target_meta or (now, 0)
        connection.execute(
            "UPDATE database_meta SET session_id = ?, thread_id = ?, rollout_id = ?, "
            "created_at = ?, updated_at = ?, history_view_revision = history_view_revision + 1 "
            "WHERE singleton_id = 1",
            (target_session_id, target_thread_id, create_uuid_hex(), target_database_created_at, now),
        )
        write_staged_fork_journal(connection, journal_identity, rollback_offset=rollback_offset, created_at=now)
        namespaces = connection.execute(
            "SELECT n.checkpoint_ns, b.head_view_id FROM checkpoint_namespace_state n "
            "JOIN branches b ON b.branch_id = n.active_branch_id ORDER BY n.checkpoint_ns",
        )
        requested_view = None
        for namespace, old_view in namespaces:
            frozen_view = source_view_id if namespace == checkpoint_ns else old_view
            view_id = _new_target_view(
                connection, source_view_id=frozen_view, now=now,
                selected_prefix=prefix and namespace == checkpoint_ns,
            )
            branch_id = connection.execute(
                "SELECT branch_id FROM context_views WHERE view_id = ?", (view_id,),
            ).fetchone()[0]
            connection.execute(
                "UPDATE checkpoint_namespace_state SET active_branch_id = ?, "
                "projection_epoch = projection_epoch + 1, updated_at = ? WHERE checkpoint_ns = ?",
                (branch_id, now, namespace),
            )
            if namespace == checkpoint_ns:
                requested_view = view_id
                connection.execute(
                    "UPDATE database_meta SET active_branch_id = ?, projection_epoch = projection_epoch + 1 "
                    "WHERE singleton_id = 1", (branch_id,),
                )
        if requested_view is None:
            raise ValueError("source-mismatch: captured SQLite 缺少请求的 checkpoint namespace")
        if prefix:
            if snapshot.rollout.selected_prefix:
                require_checkpoint_state_values(connection)
            # 原 checkpoint 仍完整时由唯一 owner 复制非消息状态；新 head 的
            # messages 只引用目标 selection。随后只保留依赖齐全的历史 checkpoint。
            target_checkpoint_id = fork_store.materialize_fork_checkpoint(
                materialization_id=materialization_id, target_session_id=target_session_id,
                target_thread_id=target_thread_id, checkpoint_ns=checkpoint_ns,
                view_id=requested_view, staging_connection=connection,
            )
            if snapshot.rollout.selected_prefix:
                connection.execute("DROP TABLE fork_selected_items")
                connection.execute("DROP TABLE fork_visible_messages")
            elif target_checkpoint_id is not None:
                connection.execute(
                    "INSERT INTO fork_selected_checkpoints(checkpoint_id) VALUES (?)",
                    (target_checkpoint_id,),
                )
            if not snapshot.rollout.selected_prefix:
                prune_view_prefix(connection, stage=stage)
                # 只有在此处实际裁剪过保留根，才需要回收变成无引用的正文。
                collect_unreferenced_content(connection)
            rebuild_checkpoint_rewind_indexes(connection)
        connection.commit()
    _fsync_tree(stage)
    return requested_view


def _new_target_view(
    connection: sqlite3.Connection, *, source_view_id: str, now: str,
    selected_prefix: bool,
) -> str:
    if connection.execute(
        "SELECT 1 FROM context_views WHERE view_id = ?", (source_view_id,),
    ).fetchone() is None:
        raise ValueError("source-mismatch: captured SQLite 缺少冻结 source view")
    branch_id, view_id = create_uuid_hex(), create_uuid_hex()
    connection.execute(
        "INSERT INTO branches (branch_id, branch_kind, status, head_view_id, "
        "head_checkpoint_id, parent_branch_id, created_at, updated_at) "
        "VALUES (?, 'fork', 'active', ?, NULL, NULL, ?, ?)",
        (branch_id, view_id, now, now),
    )
    if selected_prefix:
        header = connection.execute(
            "SELECT (SELECT item.turn_id FROM fork_selected_items selected "
            "JOIN item_catalog item ON item.item_id=selected.item_id "
            "WHERE selected.visible_ordinal IS NOT NULL ORDER BY selected.visible_ordinal DESC LIMIT 1),"
            "COALESCE((SELECT MAX(message_sequence) FROM fork_visible_messages),0),"
            "(SELECT COUNT(DISTINCT item.turn_id) FROM fork_selected_items selected "
            "JOIN item_catalog item ON item.item_id=selected.item_id WHERE selected.visible_ordinal IS NOT NULL)",
        ).fetchone()
    else:
        header = connection.execute(
            "SELECT head_turn_id,head_message_sequence,logical_turn_count FROM context_views WHERE view_id=?",
            (source_view_id,),
        ).fetchone()
    connection.execute(
        "INSERT INTO context_views (view_id, branch_id, parent_view_id, view_kind, "
        "head_turn_id, head_message_sequence, logical_turn_count, control_sequence, created_at) "
        "VALUES (?, ?, NULL, 'fork', ?, ?, ?, NULL, ?)", (view_id, branch_id, *header, now),
    )
    if selected_prefix:
        members = connection.execute(
            "SELECT selected.item_id,selected.visible_ordinal,1,member.source_kind,member.context_selected,"
            "CASE WHEN member.context_selected=1 THEN SUM(member.context_selected) OVER "
            "(ORDER BY CASE WHEN member.context_selected=1 THEN member.context_ordinal END NULLS LAST)-1 END "
            "FROM fork_selected_items selected JOIN context_view_items member "
            "ON member.item_id=selected.item_id AND member.view_id=? "
            "WHERE selected.visible_ordinal IS NOT NULL UNION ALL "
            "SELECT selected.item_id,member.logical_item_ordinal,0,member.source_kind,0,NULL "
            "FROM fork_selected_items selected JOIN context_view_items member "
            "ON member.item_id=selected.item_id AND member.view_id=? "
            "WHERE selected.visible_ordinal IS NULL ORDER BY 2", (source_view_id, source_view_id),
        )
        insert_ordered_members(connection, view_id, members)
        connection.execute(
            "INSERT INTO context_view_turns(view_id,turn_id,logical_turn_ordinal,user_message_sequence,"
            "final_message_sequence,root_input_item_id,fork_lineage_json) "
            "SELECT ?,turn_id,logical_turn_ordinal,user_message_sequence,"
            "CASE WHEN final_message_sequence IN (SELECT message_sequence FROM fork_visible_messages) "
            "THEN final_message_sequence END,root_input_item_id,fork_lineage_json "
            "FROM context_view_turns old WHERE view_id=? AND EXISTS "
            "(SELECT 1 FROM fork_selected_items selected JOIN item_catalog item "
            "ON item.item_id=selected.item_id WHERE item.turn_id=old.turn_id "
            "AND selected.visible_ordinal IS NOT NULL)", (view_id, source_view_id),
        )
        connection.execute(
            "INSERT INTO context_view_ranges(view_id,range_index,source_kind,start_message_sequence,end_message_sequence) "
            "SELECT ?,ROW_NUMBER() OVER (ORDER BY MIN(message_sequence))-1,'messages',"
            "MIN(message_sequence),MAX(message_sequence) FROM "
            "(SELECT message_sequence,message_sequence-ROW_NUMBER() OVER "
            "(ORDER BY message_sequence) AS island FROM fork_visible_messages) GROUP BY island",
            (view_id,),
        )
    else:
        clone_members(connection, source_view_id, view_id)
        for table, columns in (
            ("context_view_turns", ("turn_id,logical_turn_ordinal,user_message_sequence,"
                                   "final_message_sequence,root_input_item_id,fork_lineage_json")),
        ):
            connection.execute(
                f"INSERT INTO {table}(view_id,{columns}) SELECT ?,{columns} "
                f"FROM {table} WHERE view_id=?", (view_id, source_view_id),
            )
        columns = tuple(row[1] for row in connection.execute("PRAGMA table_info(context_view_ranges)") if row[1] != "view_id")
        names = ",".join(columns)
        connection.execute(
            f"INSERT INTO context_view_ranges(view_id,{names}) SELECT ?,{names} "
            "FROM context_view_ranges WHERE view_id=?", (view_id, source_view_id),
        )
    return view_id


def _inspect_install_target(
    storage: RolloutStorage, target: Path, capture: ForkSourceCaptureRecord, *,
    checkpoint_ns: str, identity: tuple,
) -> tuple[str | None, tuple[str, int] | None]:
    """没有目标时直接装库；既有目标只允许同一 journal 或真正的空 rollout。"""
    target_path = native_io_path(target)
    if not target_path.exists() and not target_path.is_symlink():
        return None, None
    session, thread = capture.target_session_id, capture.target_thread_id
    with storage._connect(thread, checkpoint_ns, session_id=session, read_only=True) as connection:
        storage._require_rollout_readable(connection)
        if current_scope(connection) != (session, thread):
            raise RuntimeError("snapshot 恢复当前目标 owner 不一致")
        status = read_installation_journal(connection, identity)
        row = connection.execute(
            "SELECT b.branch_kind,b.head_view_id FROM checkpoint_namespace_state n "
            "JOIN branches b ON b.branch_id=n.active_branch_id WHERE n.checkpoint_ns=?",
            (checkpoint_ns,),
        ).fetchone()
        if row is not None and row[0] == "fork":
            if status is None:
                raise RuntimeError("snapshot 恢复与冻结目标 journal 不一致")
            return row[1], None
        if status in {"target_committed", "committed"} or connection.execute(
            "SELECT 1 FROM fork_materializations WHERE target_session_id=? AND target_thread_id=? "
            "AND status IN ('prepared','target_committed') AND materialization_id<>? LIMIT 1",
            (session, thread, capture.materialization_id),
        ).fetchone() is not None:
            raise RuntimeError("目标 Thread 已存在冲突的 fork 物化")
        if connection.execute("SELECT 1 FROM item_catalog LIMIT 1").fetchone() is not None or (
            connection.execute("SELECT 1 FROM checkpoints LIMIT 1").fetchone() is not None
        ):
            raise ValueError("fork target Thread 必须是本次创建的空目标")
        created_at, offset = connection.execute(
            "SELECT created_at,committed_jsonl_offset FROM database_meta WHERE singleton_id=1",
        ).fetchone()
        return None, (created_at, strict_non_negative_int(offset, field="database_meta.committed_jsonl_offset"))


def recover_target_snapshot_publication(
    storage: RolloutStorage, *, target_session_id: str, target_thread_id: str,
    checkpoint_ns: str, materialization_id: str,
) -> None:
    """两次 rename 之间退出时按 intent 定点还原空目标，随后重放冻结 capture。"""
    target = storage.root(target_session_id, checkpoint_ns, thread_id=target_thread_id)
    stage = target.with_name(f".fork-{materialization_id}.rollout")
    rollback = target.with_name(f".fork-{materialization_id}.rollback")
    with storage._lock(target_thread_id, checkpoint_ns, session_id=target_session_id), _storage_io(
        target, "source-mismatch: fork 目标发布恢复失败", "publication_recovery", artifact="fork_target",
    ):
        if native_io_path(rollback).exists():
            if not native_io_path(target).exists():
                native_io_path(rollback).rename(native_io_path(target))
                if native_io_path(stage).exists():
                    shutil.rmtree(native_io_path(stage))
                fsync_directory(target.parent)
            elif native_io_path(stage).exists():
                raise RuntimeError("fork 发布恢复出现冲突的 target/stage/rollback")
        elif native_io_path(stage).exists():
            shutil.rmtree(native_io_path(stage))
            fsync_directory(target.parent)


def publish_target_snapshot(
    storage: RolloutStorage, *, stage: Path, target_session_id: str,
    target_thread_id: str, checkpoint_ns: str, materialization_id: str,
) -> None:
    """新目标直接安装；已有空目标的 rollback 保留至本次 journal 完成。"""
    target = storage.root(target_session_id, checkpoint_ns, thread_id=target_thread_id)
    rollback = target.with_name(f".fork-{materialization_id}.rollback")
    with storage._lock(target_thread_id, checkpoint_ns, session_id=target_session_id), _storage_io(
        target, "source-mismatch: fork 目标发布失败", "publication", artifact="fork_target",
    ):
        if native_io_path(target).exists():
            native_io_path(target).rename(native_io_path(rollback))
            fsync_directory(target.parent)
        try:
            native_io_path(stage).rename(native_io_path(target))
            fsync_directory(target.parent)
        except BaseException:
            if native_io_path(target).exists():
                shutil.rmtree(native_io_path(target))
            if native_io_path(rollback).exists():
                native_io_path(rollback).rename(native_io_path(target))
            fsync_directory(target.parent)
            raise


def finalize_target_snapshot_publication(
    storage: RolloutStorage, *, target_session_id: str, target_thread_id: str,
    checkpoint_ns: str, materialization_id: str,
) -> None:
    target = storage.root(target_session_id, checkpoint_ns, thread_id=target_thread_id)
    rollback = target.with_name(f".fork-{materialization_id}.rollback")
    with storage._lock(target_thread_id, checkpoint_ns, session_id=target_session_id), _storage_io(
        rollback, "source-mismatch: fork 目标发布清理失败", "publication_finalize", artifact="fork_target",
    ):
        if native_io_path(rollback).exists():
            shutil.rmtree(native_io_path(rollback))
            fsync_directory(target.parent)


def _fsync_tree(root: Path) -> None:
    def fail_walk(error: OSError) -> None:
        raise error

    with _storage_io(root, "source-mismatch: fork 目标准备同步失败", "preparation_sync", artifact="fork_target"):
        root = native_io_path(root)
        if root.is_symlink() or not root.is_dir():
            raise _storage_failure(root, RuntimeError("source-mismatch: fork 目标暂存不是普通目录"),
                "preparation_sync", artifact="fork_target")
        for directory, directories, names in os.walk(root, topdown=False, onerror=fail_walk):
            current = Path(directory)
            for name in directories:
                child = current / name
                if child.is_symlink():
                    raise _storage_failure(child, RuntimeError("source-mismatch: fork 目标暂存含符号链接目录"),
                        "preparation_sync", artifact="fork_target")
            for name in names:
                child = current / name
                if child.is_symlink() or not child.is_file():
                    raise _storage_failure(child, RuntimeError("source-mismatch: fork 目标暂存含非普通文件"),
                        "preparation_sync", artifact="fork_target")
                fsync_file(child)
            fsync_directory(current)
