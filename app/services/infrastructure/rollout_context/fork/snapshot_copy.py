"""冻结 rollout 的原字节安装；历史 scope 与目标存储 owner 分开。"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING

from app.core.filesystem import fsync_directory, native_io_path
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
from app.services.infrastructure.rollout_context.fork.source_snapshot import (
    sync_capture_files,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    HistoricalNamespaceBinding,
    bind_captured_namespace,
    current_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.turn_coordinates import (
    freeze_turn_coordinates,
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
from app.services.infrastructure.rollout_context.storage.migrations.v42_sqlite_to_v86_sqlite import (
    ROLLOUT_STORAGE_UPGRADES,
)
from app.services.infrastructure.rollout_context.storage.migrations.v86_sqlite_to_v92_sqlite import (
    finish_rollout_upgrade,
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
    synced_links: set[Path] | None = None,
) -> Path:
    """交接已同步的私有不可变正文，其余文件按有界缓冲复制。"""
    stage = target_root.with_name(f".fork-{materialization_id}.rollout")
    with _storage_io(stage, "source-mismatch: fork 目标暂存目录创建失败", "staging", artifact="fork_target"):
        native_io_path(stage).mkdir(mode=0o700, exist_ok=False)
    try:
        with _storage_io(stage, "source-mismatch: fork 目标暂存复制失败", "staging_copy", artifact="fork_target"):
            source_root = snapshot.rollout.captured_root / "rollout"
            created_directories: set[Path] = set()
            for captured in snapshot.rollout.files:
                relative = Path(captured.relative_path)
                if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                    raise ValueError("source-mismatch: captured rollout 文件 locator 非法")
                source = native_io_path(source_root / relative)
                if not S_ISREG(source.lstat().st_mode):
                    raise _storage_failure(source, RuntimeError("source-mismatch: captured rollout 不是普通文件"),
                        "staging_copy", artifact="fork_target")
                destination = native_io_path(stage / relative)
                if destination.parent not in created_directories:
                    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    created_directories.add(destination.parent)
                if captured.sha256 is None:
                    if source.stat().st_size != captured.size_bytes:
                        raise ValueError("source-mismatch: frozen rollout 正文长度不一致")
                    # 只链接私有捕获的不可变文件，目标目录仍须同步新链接。
                    try:
                        os.link(source, destination)
                    except OSError as error:
                        if error.errno not in {errno.EXDEV, errno.ENOTSUP, errno.EMLINK, errno.ENOSYS}:
                            raise
                        shutil.copyfile(source, destination)
                        continue
                    else:
                        if synced_links is not None:
                            synced_links.add(destination)
                        continue
                digest = hashlib.sha256()
                length = 0
                with source.open("rb") as reader, destination.open("xb") as writer:
                    while chunk := reader.read(_COPY_BUFFER_BYTES):
                        writer.write(chunk)
                        digest.update(chunk)
                        length += len(chunk)
                # 暂存可在中断后重建，目标准备完成时统一同步文件和目录。
                if (length, digest.hexdigest()) != (captured.size_bytes, captured.sha256):
                    raise _storage_failure(source, RuntimeError("source-mismatch: captured rollout 文件 hash/length 不一致"),
                        "staging_copy", artifact="fork_target")
        for captured in snapshot.rollout.files:
            if captured.sha256 is None and captured.relative_path != "rollout.jsonl":
                index = stage / Path(captured.relative_path).with_name("index.sqlite")
                with closing(sqlite3.connect(sqlite_file_uri(index) + "?mode=rw", uri=True)) as connection, connection:
                    connection.execute("DROP TABLE IF EXISTS fork_export_extents")
        return stage
    except BaseException:
        with _storage_io(stage, "source-mismatch: fork 目标暂存清理失败", "staging_cleanup", artifact="fork_target"):
            shutil.rmtree(native_io_path(stage))
        raise


def install_captured_rollout(
    storage: RolloutStorage, snapshot: ForkSourceSnapshot, capture: ForkSourceCaptureRecord, *,
    fork_store: RolloutForkStore, source_uri: str, source_view_id: str, checkpoint_ns: str,
    prefix: bool, anchor_item_id: str | None, context_cutoff: int | None,
    source_checkpoint_id: str | None,
) -> tuple[str, bool]:
    """返回目标 view 及是否仍需结清 prepared journal。"""
    if snapshot.snapshot_sha256 != capture.snapshot_sha256:
        raise RuntimeError("fork 安装制品与冻结 capture 不一致")
    identity = fork_installation_identity(capture, source_checkpoint_id)
    session, thread = capture.target_session_id, capture.target_thread_id
    materialization_id = capture.materialization_id
    lock_scope = (session, thread, checkpoint_ns)
    with storage._lock(thread, checkpoint_ns, session_id=session):
        target = storage.root(session, checkpoint_ns, thread_id=thread)
        direct = capture.marker_sha256 is None
        if direct:
            if not snapshot.rollout.selected_prefix or snapshot.captured_root / "rollout" != target:
                raise RuntimeError("本地前缀只允许写入本次准备的目标 rollout")
            stage, view_id, status, target_meta = target, None, None, None
        else:
            recover_target_snapshot_publication(
                storage, target_session_id=session, target_thread_id=thread,
                checkpoint_ns=checkpoint_ns, materialization_id=materialization_id,
            )
            view_id, status, target_meta = _inspect_install_target(
                storage, target, capture, checkpoint_ns=checkpoint_ns, identity=identity,
            )
            stage = target.with_name(f".fork-{materialization_id}.rollout")
        storage._active_fork_materializations.add(lock_scope)
        if view_id is not None:
            return view_id, status == "prepared"
        try:
            synced_links: set[Path] = set()
            if not direct:
                stage_captured_rollout(
                    snapshot, target_root=target, materialization_id=materialization_id, synced_links=synced_links,
                )
            view_id = prepare_target_snapshot(
                storage, snapshot, stage=stage, fork_store=fork_store, journal_identity=identity,
                target_meta=target_meta, target_session_id=session, target_thread_id=thread,
                source_uri=source_uri, source_view_id=source_view_id, checkpoint_ns=checkpoint_ns,
                materialization_id=materialization_id, prefix=prefix, anchor_item_id=anchor_item_id,
                context_cutoff=context_cutoff,
                source_checkpoint_id=source_checkpoint_id, synced_links=synced_links,
            )
            if direct:
                fsync_directory(target.parent)
            else:
                publish_target_snapshot(
                    storage, stage=stage, target_session_id=session, target_thread_id=thread,
                    checkpoint_ns=checkpoint_ns, materialization_id=materialization_id,
                )
            return view_id, bool(snapshot.attachments)
        except BaseException:
            storage._active_fork_materializations.discard(lock_scope)
            with _storage_io(stage, "source-mismatch: fork 目标暂存清理失败", "staging_cleanup", artifact="fork_target"):
                if not direct and native_io_path(stage).exists():
                    shutil.rmtree(native_io_path(stage))
            raise


def prepare_target_snapshot(
    storage: RolloutStorage, snapshot: ForkSourceSnapshot, *, stage: Path,
    fork_store: RolloutForkStore, journal_identity: tuple,
    target_meta: tuple[str, int] | None,
    target_session_id: str, target_thread_id: str, source_uri: str,
    source_view_id: str, checkpoint_ns: str, materialization_id: str,
    prefix: bool, anchor_item_id: str | None, context_cutoff: int | None,
    source_checkpoint_id: str | None, synced_links: set[Path],
) -> str:
    """只创建目标协调事实与 view；历史业务行、封存 hash 和 bytes 不重写。"""
    parsed = parse_resource_uri(source_uri)
    if parsed.scope != "workspace" or parsed.kind != "session" or parsed.tail_segments != (
        snapshot.source_session_id, "threads", snapshot.source_thread_id,
    ):
        raise ValueError("source-mismatch: namespace binding 必须使用精确来源 Thread URI")
    with closing(sqlite3.connect(sqlite_file_uri(stage / "index.sqlite"), uri=True)) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        logical_owner = (snapshot.source_session_id, snapshot.source_thread_id)
        physical_owner = snapshot.rollout.physical_owner or logical_owner
        if current_scope(connection) != physical_owner:
            raise ValueError("source-mismatch: captured SQLite 与精确 source Thread 不一致")
        version = connection.execute("SELECT schema_version FROM database_meta WHERE singleton_id=1").fetchone()[0]
        # TODO: 0.0.77／0.0.78 的冻结制品移出支持窗口后，删除私有副本升级入口。
        if version != ROLLOUT_SCHEMA_VERSION:
            registered = ROLLOUT_STORAGE_UPGRADES.get(version)
            if registered is None:
                raise ValueError(f"source-mismatch: captured SQLite schema v{version} 不受支持")
            _, upgrade = registered
            original = stage / "rollout.jsonl"
            candidate = stage / "rollout-v5.jsonl"
            upgrade(connection, jsonl=original)
            if version < 91:
                finish_rollout_upgrade(connection, jsonl=original, destination=candidate)
                candidate.replace(original)
                synced_links.discard(original)
                old_details = stage / "context-plan-details"
                if old_details.exists():
                    shutil.rmtree(old_details)
        connection.execute(HISTORY_NAMESPACE_SCHEMA_SQL)
        if prefix and not snapshot.rollout.selected_prefix:
            # 旧冻结制品可能携带整库。当前前缀由 source owner 直接捕获选集。
            # 裁剪会替换成员块；文本定位随块引用级联删除，完整闭包在提交时校验。
            connection.execute("PRAGMA foreign_keys=ON")
        # 目录尚未发布，任何中断都可由原 capture 重建。提交后统一同步最终文件。
        connection.execute("PRAGMA journal_mode=MEMORY")
        connection.execute("PRAGMA synchronous=OFF")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DROP TABLE IF EXISTS fork_export_extents")
        if prefix and not snapshot.rollout.selected_prefix:
            connection.execute("PRAGMA defer_foreign_keys=ON")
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
            session_id=physical_owner[0], thread_id=physical_owner[1],
            source_uri=parsed.display_uri, source_rollout_id=source_rollout_id,
            source_snapshot_sha256=snapshot.snapshot_sha256,
        ))
        if prefix and not snapshot.rollout.selected_prefix:
            select_view_prefix(
                storage, connection, source_view_id=source_view_id, source_jsonl=stage / "rollout.jsonl",
                anchor_item_id=anchor_item_id, context_cutoff=context_cutoff,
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
                view_id=requested_view, connection=connection, staged_prefix=True,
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
        if not snapshot.attachments:
            fork_store.commit_fork_target(connection, journal_identity, view_id=requested_view)
        connection.commit()
    _fsync_tree(stage, synced_links=synced_links)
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
        "head_turn_id, head_message_sequence, logical_turn_count, control_sequence, created_at, turn_set_sequence) "
        "VALUES (?, ?, NULL, 'fork', ?, ?, ?, NULL, ?, "
        "(SELECT turn_set_sequence FROM context_views WHERE view_id=?))",
        (view_id, branch_id, *header, now, None if selected_prefix else source_view_id),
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
        coordinates = connection.execute(
            "SELECT turn_id,logical_turn_ordinal,user_message_sequence,"
            "CASE WHEN final_message_sequence IN (SELECT message_sequence FROM fork_visible_messages) "
            "THEN final_message_sequence END,root_input_item_id "
            "FROM context_view_turns old WHERE view_id=? AND EXISTS "
            "(SELECT 1 FROM fork_selected_items selected JOIN item_catalog item "
            "ON item.item_id=selected.item_id WHERE item.turn_id=old.turn_id "
            "AND selected.visible_ordinal IS NOT NULL) ORDER BY logical_turn_ordinal", (source_view_id,),
        )
        freeze_turn_coordinates(connection, view_id, coordinates)
    else:
        clone_members(connection, source_view_id, view_id)
    return view_id


def _inspect_install_target(
    storage: RolloutStorage, target: Path, capture: ForkSourceCaptureRecord, *,
    checkpoint_ns: str, identity: tuple,
) -> tuple[str | None, str | None, tuple[str, int] | None]:
    """没有目标时直接装库；既有目标只允许同一 journal 或真正的空 rollout。"""
    target_path = native_io_path(target)
    if not target_path.exists() and not target_path.is_symlink():
        return None, None, None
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
            return row[1], status, None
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
        return None, None, (created_at, strict_non_negative_int(offset, field="database_meta.committed_jsonl_offset"))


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


def _fsync_tree(root: Path, *, synced_links: set[Path] | None = None) -> None:
    with _storage_io(root, "source-mismatch: fork 目标准备同步失败", "preparation_sync", artifact="fork_target"):
        root = native_io_path(root)
        if root.is_symlink() or not root.is_dir():
            raise _storage_failure(root, RuntimeError("source-mismatch: fork 目标暂存不是普通目录"),
                "preparation_sync", artifact="fork_target")
        files: list[Path] = []
        directories_to_sync: list[Path] = []
        pending = [root]
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    child = directory / entry.name
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(child)
                    elif not entry.is_file(follow_symlinks=False):
                        raise _storage_failure(child, RuntimeError("source-mismatch: fork 目标暂存含非普通文件"),
                            "preparation_sync", artifact="fork_target")
                    elif synced_links is None or child not in synced_links:
                        files.append(child)
            directories_to_sync.append(directory)
        sync_capture_files(files)
        for directory in reversed(directories_to_sync):
            fsync_directory(directory)
