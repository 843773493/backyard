"""rollout schema 自省与 commit-offset 校验；按已提交坐标核验正文。"""

from __future__ import annotations

import sqlite3
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.identifier import create_uuid_hex
from app.services.infrastructure.rollout_context.storage import (
    schema as storage_version,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
    read_local_scopes,
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.integrity import (
    read_catalog_body,
    validate_projection_membership,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    validate_block_order,
)
from app.services.infrastructure.rollout_context.storage.guards import (
    mark_jsonl_commit_attempted,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutManifest,
)
from app.services.infrastructure.rollout_context.storage.schema_upgrade import (
    validate_schema_journal,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    STORED_COMMIT_COLUMNS,
    strict_non_negative_int,
    strict_optional_non_negative_int,
    strict_optional_text,
    strict_text,
    validate_stored_commit,
)

_DEFAULT_NAMESPACE = ""


__all__ = ["RolloutSchemaIntrospectionMixin"]

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


class RolloutSchemaIntrospectionMixin:
    _host: RolloutStorage

    def _manifest_from_connection(
        self,
        connection: sqlite3.Connection,
        checkpoint_ns: str,
    ) -> RolloutManifest:
        # 同一次提交可能包含多个 checkpoint，只有当前命名空间的活动分支头才是恢复位置。
        row = connection.execute(
            "SELECT m.rollout_id,m.active_branch_id,m.last_message_sequence,m.projection_epoch,"
            "m.last_commit_id,m.database_state,m.rollout_format_version,m.history_view_revision,"
            "m.source_overlay_epoch,n.checkpoint_ns,n.active_branch_id,n.projection_epoch,c.checkpoint_id "
            "FROM database_meta m LEFT JOIN checkpoint_namespace_state n ON n.checkpoint_ns=? "
            "LEFT JOIN branches b ON b.branch_id=n.active_branch_id "
            "LEFT JOIN checkpoints c ON c.checkpoint_id=b.head_checkpoint_id "
            "AND c.checkpoint_ns=n.checkpoint_ns AND c.status='active' WHERE m.singleton_id=1",
            (checkpoint_ns,),
        ).fetchone()
        if row is None:
            raise RuntimeError("rollout database_meta 缺失")
        rollout_id = strict_text(row[0], field="database_meta.rollout_id")
        active_branch_id = strict_optional_text(
            row[1], field="database_meta.active_branch_id"
        )
        last_message_sequence = strict_non_negative_int(
            row[2], field="database_meta.last_message_sequence"
        )
        _projection_epoch = strict_non_negative_int(
            row[3], field="database_meta.projection_epoch"
        )
        _last_commit_id = strict_optional_non_negative_int(
            row[4], field="database_meta.last_commit_id"
        )
        database_state = strict_text(row[5], field="database_meta.database_state")
        if database_state != "active":
            raise RuntimeError(f"rollout SQLite 状态不可读取: {database_state}")
        if active_branch_id is None:
            raise RuntimeError("database_meta.active_branch_id 缺失")
        if row[9] is None:
            raise RuntimeError(
                f"rollout checkpoint namespace 状态缺失: {checkpoint_ns!r}"
            )
        namespace_branch_id = strict_text(
            row[10], field="checkpoint_namespace_state.active_branch_id"
        )
        namespace_projection_epoch = strict_non_negative_int(
            row[11], field="checkpoint_namespace_state.projection_epoch"
        )
        latest_checkpoint_id = strict_optional_text(row[12], field="checkpoints.checkpoint_id")
        rollout_format = strict_non_negative_int(
            row[6], field="database_meta.rollout_format_version"
        )
        history_view_revision = strict_non_negative_int(
            row[7], field="database_meta.history_view_revision"
        )
        source_overlay_epoch = strict_non_negative_int(
            row[8], field="database_meta.source_overlay_epoch"
        )

        return RolloutManifest(
            rollout_id,
            checkpoint_ns,
            namespace_branch_id,
            last_message_sequence,
            latest_checkpoint_id,
            namespace_projection_epoch,
            rollout_format,
            history_view_revision,
            source_overlay_epoch,
        )

    @staticmethod
    def _namespace_state(
        connection: sqlite3.Connection,
        checkpoint_ns: str,
    ) -> tuple[str, int]:
        row = connection.execute(
            "SELECT active_branch_id, projection_epoch FROM checkpoint_namespace_state WHERE checkpoint_ns = ?",
            (checkpoint_ns,),
        ).fetchone()
        if row is None:
            raise RuntimeError(
                f"rollout checkpoint namespace 状态缺失: {checkpoint_ns!r}"
            )
        return (
            strict_text(row[0], field="checkpoint_namespace_state.active_branch_id"),
            strict_non_negative_int(
                row[1], field="checkpoint_namespace_state.projection_epoch"
            ),
        )

    def _ensure_namespace_state(
        self,
        connection: sqlite3.Connection,
        checkpoint_ns: str,
        timestamp: str,
    ) -> None:
        existing = connection.execute(
            "SELECT n.active_branch_id,b.branch_id,b.head_view_id FROM checkpoint_namespace_state n "
            "LEFT JOIN branches b ON b.branch_id=n.active_branch_id AND b.status='active' "
            "WHERE n.checkpoint_ns=?",
            (checkpoint_ns,),
        ).fetchone()
        if existing is not None:
            strict_text(existing[0], field="checkpoint_namespace_state.active_branch_id")
            active_branch = existing[1:] if existing[1] is not None else None
        else:
            if checkpoint_ns == _DEFAULT_NAMESPACE:
                meta = connection.execute(
                    "SELECT active_branch_id FROM database_meta WHERE singleton_id = 1"
                ).fetchone()
                if meta is None or meta[0] is None:
                    raise RuntimeError(
                        "rollout 默认 checkpoint namespace 缺少 active branch"
                    )
                branch_id = strict_text(meta[0], field="database_meta.active_branch_id")
            else:
                branch_id = "branch-" + create_uuid_hex()
                branch_result = connection.execute(
                    "INSERT INTO branches(branch_id, branch_kind, status, head_view_id, head_checkpoint_id, created_at, updated_at) VALUES (?, 'root', 'active', NULL, NULL, ?, ?)",
                    (branch_id, timestamp, timestamp),
                )
                if branch_result.rowcount != 1:
                    raise RuntimeError(
                        f"rollout namespace branch 创建失败: {checkpoint_ns!r}"
                    )
            namespace_result = connection.execute(
                "INSERT INTO checkpoint_namespace_state(checkpoint_ns, active_branch_id, projection_epoch, created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
                (checkpoint_ns, branch_id, timestamp, timestamp),
            )
            if namespace_result.rowcount != 1:
                raise RuntimeError(f"rollout namespace state 创建失败: {checkpoint_ns!r}")

            active_branch = connection.execute(
                "SELECT branch_id,head_view_id FROM branches WHERE branch_id=? AND status='active'",
                (branch_id,),
            ).fetchone()
        if active_branch is None:
            raise RuntimeError(
                "active branch 缺失，不能创建 rollout context view"
            )
        active_branch_id = strict_text(
            active_branch[0], field="branches.branch_id"
        )
        active_head_view_id = strict_optional_text(
            active_branch[1], field="branches.head_view_id"
        )
        if active_head_view_id is None:
            # acceptance 可以先于第一个 LangGraph checkpoint 到达；
            # 为这个空但真实存在的 active branch 建立 root view，
            # 使 Turn/root 在 acceptance-time 就有稳定的 view-local
            # 索引，而不是等下一次 checkpoint 偶然补齐。
            initial_view_id = self._host._create_view(
                connection,
                active_branch_id,
                None,
                (),
                timestamp,
                view_kind="root",
            )
            head_result = connection.execute(
                "UPDATE branches SET head_view_id = ?, updated_at = ? WHERE branch_id = ?",
                (initial_view_id, timestamp, active_branch_id),
            )
            if head_result.rowcount != 1:
                raise RuntimeError(
                    f"rollout active branch head view 更新失败: {active_branch_id}"
                )

    @staticmethod
    def _is_removed_rollout_layout(root: Path) -> bool:
        """判断目录是否仍是已经移除的旧 rollout 布局。"""
        return (root / "manifest.json").exists() or any(root.glob("segment-*.jsonl"))

    # 仅记最近一次成功的结构校验，不持有连接、事务或业务行。
    _verified_layout: tuple[Path, int, int, int, int] | None = None

    def _validate_open_schema(
        self, connection: sqlite3.Connection, index: Path, *, expected_version: int | None = None,
    ) -> None:
        """普通读写在原文件锁内复用未变的 DDL。初始化、迁移和离线审计仍完整自检。"""
        version = storage_version.ROLLOUT_SCHEMA_VERSION if expected_version is None else expected_version
        stat = index.stat()
        cookie = connection.execute("PRAGMA main.schema_version").fetchone()[0]
        identity = (index, stat.st_dev, stat.st_ino, cookie, version)
        if stat.st_ino and self._verified_layout == identity:
            self._validate_schema_rows(connection, version, check_removed_journal=False)
            self._validate_schema_history(connection, version)
            return
        self._validate_schema_state(connection, expected_version=version)
        self._host._validate_reasoning_projection_connection(connection)
        # DDL 不变时，无需对每次读取扫描 sqlite_master。若旧空表仍存在则必须继续核对内容。
        legacy = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='compaction_runs'").fetchone()
        self._verified_layout = identity if legacy is None else None

    @staticmethod
    def _validate_schema_rows(
        connection: sqlite3.Connection, expected_version: int, *, check_removed_journal: bool = True,
    ) -> None:
        # SQLite 的 schema cookie 不覆盖数据变更，版本、迁移记录及视图顺序仍逐次核实。
        if check_removed_journal and connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'compaction_runs'"
        ).fetchone() is not None and connection.execute(
            "SELECT 1 FROM compaction_runs LIMIT 1"
        ).fetchone() is not None:
            raise RuntimeError(
                "recovery-required: 检测到已移除的物理 compaction journal；"
                "保留原始 JSONL/SQLite/备份，禁止自动替换已提交事实"
            )
        row = connection.execute(
            "SELECT schema_version, message_format_version FROM database_meta WHERE singleton_id = 1"
        ).fetchone()
        if row is None:
            raise RuntimeError("rollout database_meta 缺失")
        schema_version = strict_non_negative_int(
            row[0], field="database_meta.schema_version"
        )
        message_format_version = strict_non_negative_int(
            row[1], field="database_meta.message_format_version"
        )
        if schema_version > expected_version:
            raise RuntimeError(
                "rollout SQLite schema 版本高于当前程序支持范围: "
                f"database={row[0]}, supported={expected_version}"
            )
        if schema_version < expected_version:
            if schema_version == 39 and expected_version == 40:
                # 只为拒绝旧待发输入注明原身份；不读旧载荷、不改绑，也不跳过恢复。
                pending = connection.execute(
                    "SELECT e.session_id,e.thread_id,q.job_id,e.turn_id FROM execution_queue q "
                    "JOIN executions e ON e.execution_id=q.execution_id "
                    "JOIN database_meta m ON m.singleton_id=1 "
                    "AND e.session_id=m.session_id AND e.thread_id=m.thread_id "
                    "WHERE q.checkpoint_ns='' AND q.phase IN ('queued','claimed') AND e.turn_id IS NOT NULL "
                    "ORDER BY q.admission_commit_id LIMIT 1",
                ).fetchone()
                if pending is not None:
                    session_id, thread_id, job_id, turn_id = pending
                    raise RuntimeError(
                        "旧队列已有未结算的公开 Turn 绑定，请在原版本结算；不取消或改绑，保留原件: "
                        f"session={session_id} thread={thread_id} job={job_id} turn={turn_id}"
                    )
            raise RuntimeError(
                "schema-incompatible: rollout SQLite 旧版本须显式迁移，禁止仅修改版本号，原件保留；"
                f"current={schema_version}, target={expected_version}"
            )
        if message_format_version != storage_version.MESSAGE_FORMAT_VERSION:
            raise RuntimeError(
                "rollout JSONL message format 版本不受支持: "
                f"database={row[1]}, supported={storage_version.MESSAGE_FORMAT_VERSION}"
            )

    @staticmethod
    def _validate_schema_history(connection: sqlite3.Connection, schema_version: int) -> None:
        if schema_version >= 26 and connection.execute(
            "SELECT 1 FROM context_views WHERE creation_sequence<=0 LIMIT 1"
        ).fetchone() is not None:
            raise RuntimeError("source-mismatch: context view 缺少已提交创建顺序")
        validate_schema_journal(connection, schema_version)

    @staticmethod
    def _validate_schema_state(
        connection: sqlite3.Connection,
        *, expected_version: int | None = None,
    ) -> None:
        expected_version = storage_version.ROLLOUT_SCHEMA_VERSION if expected_version is None else expected_version
        # 普通读写仍检查实时结构；只取所需列名，不把全部列定义搬入 Python 再筛选。
        for table in ("item_catalog", "context_contributions", "context_assembly_contributions"):
            if connection.execute(
                "SELECT 1 FROM pragma_table_info(?) WHERE name='metadata_json'", (table,),
            ).fetchone() is not None:
                raise RuntimeError(
                    "schema-incompatible: 检测到旧实验 v2 metadata 字段形态；"
                    f"table={table}。原始 JSONL/SQLite 保留，请重建对应 rollout/。"
                )
        owner_columns = {
            row[0] for row in connection.execute(
                "SELECT name FROM pragma_table_info('database_meta') "
                "WHERE name IN ('thread_id','history_view_revision','source_overlay_epoch')"
            )
        }
        if "thread_id" not in owner_columns:
            raise RuntimeError(
                "schema-incompatible: rollout SQLite 缺少真实 Thread owner；原始 JSONL/SQLite 保留"
            )
        for required_meta_column in ("history_view_revision", "source_overlay_epoch"):
            if required_meta_column not in owner_columns:
                raise RuntimeError(
                    f"v2 rollout database_meta 缺少必需字段: {required_meta_column}"
                )
        RolloutSchemaIntrospectionMixin._validate_schema_rows(connection, expected_version)
        schema_version = expected_version
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' "
            "AND name='item_catalog_background_result_identity'"
        ).fetchone() is None:
            raise RuntimeError(
                "schema-incompatible: rollout 缺少必需的 canonical ToolResult identity 索引"
            )
        if schema_version >= 26:
            creation_column = connection.execute(
                "SELECT 1 FROM pragma_table_info('context_views') WHERE name='creation_sequence'"
            ).fetchone()
            required = {"context_views_creation_sequence", "context_views_assign_creation_sequence", "context_views_preserve_creation_sequence"}
            registered = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE tbl_name='context_views' AND type IN ('index','trigger')",
            )}
            if creation_column is None or not required <= registered:
                raise RuntimeError("schema-incompatible: rollout 缺少 view 创建顺序结构")
        if schema_version >= 38 and connection.execute(
            "SELECT 1 FROM pragma_table_info('checkpoints') "
            "WHERE name='rewind_base_control_sequence' AND EXISTS ("
            "SELECT COUNT(*) FROM pragma_table_info('context_view_item_blocks') "
            "WHERE name IN ('rewind_root_headers_json','rewind_root_headers_control_sequence') "
            "HAVING COUNT(*)=2)",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少 Replay header 定位结构")
        if schema_version >= 39 and connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='index' AND name='item_catalog_turnless_execution_index'",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少无 Turn Item 的执行索引")
        if schema_version >= 40 and connection.execute(
            "SELECT 1 FROM pragma_table_info('execution_queue') WHERE name='composer_received_commit_id' "
            "AND EXISTS (SELECT 1 FROM sqlite_schema WHERE type='table' AND name='composer_input_payloads')",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少 Composer 队列接收结构")
        if schema_version >= 41 and connection.execute(
            "SELECT 1 FROM pragma_table_info('execution_queue') WHERE name='human_text_admitted' "
            "AND (SELECT COUNT(*) FROM sqlite_schema WHERE name IN "
            "('execution_queue_first_human_text','context_text_members','context_block_text_bounds',"
            "'context_block_text_insert','context_view_text_final',"
            "?,?))=7 "
            "AND EXISTS (SELECT 1 FROM sqlite_schema WHERE type='index' AND name=?) "
            "AND EXISTS (SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?)",
            (
                "context_block_page_replaced" if schema_version >= 77 else "context_view_text_insert",
                "context_block_page_removed" if schema_version >= 77 else "context_view_text_update",
                "block_directory_question_seek" if schema_version >= 81 else (
                    "context_view_question_seek" if schema_version >= 65 else "context_view_text_seek"
                ),
                "context_block_page_refs" if schema_version >= 81 else (
                    "context_block_set_pages" if schema_version >= 77 else "context_view_blocks" if schema_version >= 65 else (
                        "context_view_text_locations" if schema_version >= 50 else "context_view_text_bounds"
                    )
                ),
            ),
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少会话命名查询结构")
        if schema_version >= 65 and connection.execute(
            "SELECT COUNT(*) FROM sqlite_schema WHERE type='index' AND name IN "
            "(?,?) HAVING COUNT(*)=2",
            ("block_directory_summary_seek", "block_directory_previous_reply_seek") if schema_version >= 81
            else ("context_view_summary_seek", "context_view_previous_reply_seek"),
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少命名上下文索引")
        if schema_version >= 42 and connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='thread_notice_acknowledgements'",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少提示确认表")
        if schema_version >= 82 and connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='tool_calls_fork_missing_result_item' AND type='index'",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少分支工具结果缺失关系")
        if schema_version >= 82 and connection.execute(
            "SELECT COUNT(*) FROM sqlite_schema WHERE type='index' AND name IN "
            "('execution_queue_pending_result_batch','execution_queue_pending_result_boundary') HAVING COUNT(*)=2",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少后台结果队列索引")
        if schema_version >= 82 and connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='index' AND name='item_catalog_created_at_seek'",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少 Item 时间索引")
        if schema_version >= 83 and connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='item_tool_output_refs'",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少独立工具输出定位索引")
        if schema_version >= 84 and connection.execute(
            "SELECT 1 FROM pragma_table_info('context_plan_details') WHERE name='payload' AND type='BLOB'",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少 detail 正文列")
        if schema_version >= 46 and connection.execute(
            "SELECT 1 FROM pragma_table_info('context_assembly_selections') WHERE name='ref_item_sequence'",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少封存 Item 坐标")
        if schema_version >= 49 and connection.execute(
            "SELECT 1 FROM pragma_table_info('context_plans') WHERE name='draft_manifest' AND type='BLOB'",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少紧凑草稿清单")
        if 50 <= schema_version < 74 and connection.execute(
            "SELECT 1 FROM pragma_table_info('context_view_jumps') WHERE name='ancestor_sequence' "
            "AND EXISTS (SELECT 1 FROM sqlite_schema WHERE type='index' AND name='view_block_context_cutoff')",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少视图定位索引")
        if schema_version >= 76 and connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='index' AND name='checkpoint_context_source_identity' "
            "AND EXISTS (SELECT 1 FROM pragma_table_info('checkpoint_context_source_uses') "
            "WHERE name='source_version_id')",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少 checkpoint 冻结来源版本")
        if schema_version >= 75 and connection.execute(
            "SELECT 1 FROM pragma_table_info('compaction_history_range_index') WHERE name='item_sequence'",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少压缩原文位置索引")
        if schema_version >= 80 and connection.execute(
            "SELECT 1 FROM pragma_table_info('checkpoints') WHERE name='control_sequence' "
            "AND EXISTS (SELECT 1 FROM sqlite_schema WHERE type='index' AND name='checkpoints_control_sequence') "
            "AND EXISTS (SELECT 1 FROM sqlite_schema WHERE type='view' AND name='canonical_item_relation_targets') "
            "AND EXISTS (SELECT 1 FROM pragma_table_info('context_assemblies') WHERE name='retired_plan_creation_key') "
            "AND EXISTS (SELECT 1 FROM pragma_table_info('checkpoint_channel_bindings') "
            "WHERE name='checkpoint_sequence')",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少当前检查点、退役请求或来源关系结构")
        if schema_version >= 74 and connection.execute(
            "SELECT 1 FROM pragma_table_info('context_views') WHERE name='lineage_skip_sequence' "
            "AND EXISTS (SELECT 1 FROM sqlite_schema WHERE type='index' AND name=?)",
            ("block_directory_context_cutoff" if schema_version >= 81 else "view_block_context_cutoff",),
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少视图祖先坐标")
        if schema_version >= 64 and connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='index' AND name='context_assemblies_seal_sequence' "
            "AND EXISTS (SELECT 1 FROM pragma_table_info('context_assembly_selection_uses') WHERE name='seal_sequence') "
            "AND EXISTS (SELECT 1 FROM pragma_table_info('context_assembly_contribution_uses') WHERE name='seal_sequence')",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少封存明细整数键")
        if 72 <= schema_version < 88 and connection.execute(
            "SELECT 1 FROM pragma_table_xinfo('item_catalog') WHERE name='source_revision' AND hidden=2",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少生成的 Item 来源版本")
        if schema_version >= 88 and connection.execute(
            "SELECT 1 FROM pragma_table_xinfo('item_catalog') WHERE name='source_revision' AND hidden=0 "
            "AND NOT EXISTS (SELECT 1 FROM pragma_table_xinfo('item_catalog') WHERE name IN ('content_hash','source_revision_override'))",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少显式 Item 来源版本结构")
        if schema_version >= 89 and connection.execute(
            "SELECT 1 WHERE (SELECT count(*) FROM pragma_table_info('context_assemblies') "
            "WHERE name IN ('plan_hash','request_hash') AND [notnull]=0)=2 "
            "AND EXISTS (SELECT 1 FROM pragma_table_info('context_plans') WHERE name='draft_manifest' AND [notnull]=0) "
            "AND NOT EXISTS (SELECT 1 FROM pragma_table_info('messages') WHERE name IN ('content_hash','content_length')) "
            "AND NOT EXISTS (SELECT 1 FROM pragma_table_info('tool_calls') "
            "WHERE name IN ('argument_hash','argument_length','result_hash','result_length'))",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 普通请求采用或消息投影结构不匹配")
        if schema_version >= 92 and connection.execute(
            "SELECT 1 FROM pragma_table_info('derived_outputs') WHERE name='ordinal'",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少派生执行结果")
        if schema_version >= 91 and connection.execute(
            "SELECT 1 FROM pragma_table_info('context_range_roots') WHERE name='max_span' "
            "AND EXISTS (SELECT 1 FROM pragma_table_info('context_range_segments') WHERE name='directory') "
            "AND EXISTS (SELECT 1 FROM sqlite_schema WHERE type='view' AND name='context_assembly_all_ranges')",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 冻结选段目录结构不匹配")
        if schema_version >= 90 and connection.execute(
            "SELECT 1 FROM pragma_table_info('model_calls') WHERE name='provider_received' "
            "AND (SELECT count(*) FROM pragma_table_info('context_assembly_ranges') "
            "WHERE name IN ('context_start','run_length','gap_length'))=3 "
            "AND EXISTS (SELECT 1 FROM sqlite_schema WHERE type='view' AND name='context_assembly_range_members') "
            "AND EXISTS (SELECT 1 FROM sqlite_schema WHERE type='view' AND name='context_assembly_explicit_selections')",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 选集范围或实际派发回执结构不匹配")
        if schema_version >= 73 and connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='canonical_item_relations' AND type='table'",
        ).fetchone() is None:
            raise RuntimeError("schema-incompatible: rollout 缺少 canonical 关系索引")
        RolloutSchemaIntrospectionMixin._validate_schema_history(connection, schema_version)

    @staticmethod
    def _validate_commit_offsets(
        connection: sqlite3.Connection,
        jsonl_path: Path,
        *,
        validate_jsonl_items: bool = True,
    ) -> None:
        """校验 committed offset 的单一权威和 storage commit 链。"""
        # 完整历史审计只用于恢复、迁移与显式完整校验；普通快照只检查当前提交边界。
        # 必须先审计成功再回收未提交尾部，损坏历史不得触发截断。
        if connection.execute(
            "SELECT 1 FROM pragma_table_info('database_meta') WHERE name='rollout_format_version'"
        ).fetchone() is None:
            return
        row = connection.execute(
            "SELECT rollout_format_version, committed_jsonl_offset, last_commit_id, schema_version, last_item_sequence "
            "FROM database_meta WHERE singleton_id = 1"
        ).fetchone()
        if row is None or strict_non_negative_int(
            row[0], field="database_meta.rollout_format_version"
        ) != storage_version.ROLLOUT_FORMAT_VERSION:
            return
        database_offset = strict_non_negative_int(
            row[1], field="database_meta.committed_jsonl_offset"
        )
        database_last_commit_id = strict_optional_non_negative_int(
            row[2], field="database_meta.last_commit_id"
        )
        jsonl_size = jsonl_path.stat().st_size
        commits = connection.execute(
            "SELECT " + STORED_COMMIT_COLUMNS
            + "FROM storage_commits commit_record ORDER BY commit_record.commit_id"
        )
        previous = 0
        last_seen_commit_id: int | None = None
        validated_metadata: set[str] = set()
        # item_sequence 是 INTEGER PRIMARY KEY；合法历史的序号与物理 offset 必须同序。
        # 沿主键扫描后逐条核 offset 连续性，避免完整审计按未索引的 offset 全量排序。
        item_rows = connection.execute(
            "SELECT item.item_sequence,item.item_id,item.jsonl_offset,item.jsonl_length,"
            "item.commit_id,item.payload_length,item.source_revision,"
            "execution.session_id,execution.thread_id,turn.session_id,turn.thread_id "
            "FROM item_catalog item "
            "LEFT JOIN executions execution ON execution.execution_id=item.execution_id "
            "LEFT JOIN turn_records turn ON turn.turn_id=item.turn_id ORDER BY item.item_sequence"
        )
        expected_item_offset = 0
        storage_owner = current_scope(connection)
        # 完整审计核验全部冻结来源；逐 item 只检查归属成员，不随 owner 切换重算 binding hash。
        local_scopes = read_local_scopes(connection)
        expected_item_sequence = 1
        # 合法 locator 连续且 commit 边界不重叠，item 的 commit 归属必与提交顺序一致。
        # 两个主键有序流同步前进：在当前 commit 内核 catalog 数量及 locator，
        # 不再先 GROUP BY 全表，也不保存全部 commit 边界；每条正文仍按原字节复验。
        with (jsonl_path.open("rb") if validate_jsonl_items else nullcontext()) as stream:
            catalog_items = (
                (strict_non_negative_int(row[4], field=f"item_catalog.commit_id: {row[1]}"), row)
                for row in item_rows
            )
            pending_item = next(catalog_items, None)
            for commit in commits:
                commit_id, start, end, record_count = validate_stored_commit(
                    commit, validated_metadata=validated_metadata,
                )
                if start != previous:
                    raise RuntimeError(
                        "storage commit JSONL offset 链断裂: "
                        f"commit_id={commit_id}, previous={previous}, start={start}, end={end}"
                    )
                commit_start, commit_end = start, end
                catalog_count = 0
                while pending_item is not None and pending_item[0] == commit_id:
                    item_commit_id_value, item_row = pending_item
                    catalog_count += 1
                    if catalog_count > record_count:
                        raise RuntimeError(
                            "storage commit 的 item catalog 数量不一致: "
                            f"commit_id={commit_id}, catalog>={catalog_count}, record_count={record_count}"
                        )
                    (
                        item_sequence,
                        item_id,
                        item_offset,
                        item_length,
                        _item_commit_id,
                        logical_length,
                        source_revision,
                        execution_session_id,
                        execution_thread_id,
                        turn_session_id,
                        turn_thread_id,
                    ) = item_row
                    item_id = strict_text(item_id, field="item_catalog.item_id")
                    logical_length = strict_non_negative_int(
                        logical_length, field=f"item_catalog.payload_length: {item_id}"
                    )
                    source_revision = strict_optional_text(
                        source_revision, field=f"item_catalog.source_revision: {item_id}"
                    )
                    sequence = strict_non_negative_int(
                        item_sequence, field=f"item_catalog.item_sequence: {item_id}"
                    )
                    offset = strict_non_negative_int(
                        item_offset, field=f"item_catalog.jsonl_offset: {item_id}"
                    )
                    length = strict_non_negative_int(
                        item_length, field=f"item_catalog.jsonl_length: {item_id}"
                    )
                    if length == 0:
                        raise RuntimeError(
                            f"item_catalog.jsonl_length 必须大于 0: {item_id}"
                        )
                    execution_scope = (execution_session_id, execution_thread_id) if execution_session_id is not None else None
                    turn_scope = (turn_session_id, turn_thread_id) if turn_session_id is not None else None
                    if execution_scope is not None and turn_scope is not None and execution_scope != turn_scope:
                        raise ValueError(f"source-mismatch: canonical item 的 Turn/execution 历史 owner 不一致: {item_id}")
                    item_owner = execution_scope or turn_scope or storage_owner
                    if item_owner not in local_scopes:
                        require_historical_scope(connection, *item_owner, current_owner=storage_owner)
                    # 历史 prefix 可跳过未继承的原序号；当前 owner 的新事实仍逐项连续。
                    if sequence < expected_item_sequence or (sequence != expected_item_sequence and item_owner == storage_owner):
                        raise RuntimeError(
                            "item catalog item_sequence 不连续或顺序非法，拒绝使用派生索引: "
                            f"item_id={item_id}, sequence={sequence}, "
                            f"expected={expected_item_sequence}"
                        )
                    if offset != expected_item_offset or length <= 0:
                        raise RuntimeError(
                            "item catalog JSONL locator 不连续或非法: "
                            f"item_id={item_id}, sequence={sequence}, offset={offset}, "
                            f"length={length}, expected_offset={expected_item_offset}"
                        )
                    end = offset + length
                    if end > database_offset:
                        raise RuntimeError(
                            f"item catalog JSONL locator 越界: item_id={item_id}"
                        )
                    if stream is not None:
                        read_catalog_body(
                            stream.read(length),
                            sequence=sequence,
                            item_id=item_id,
                            payload_length=logical_length,
                            source_revision=source_revision,
                        )
                    if (
                        item_offset < commit_start
                        or end > commit_end
                    ):
                        raise RuntimeError(
                            "storage commit 的 item catalog offset 不在 commit 边界内: "
                            f"commit_id={item_commit_id_value}, item_id={item_id}, "
                            f"item_start={item_offset}, item_end={end}, "
                            f"start={commit_start}, end={commit_end}"
                        )
                    expected_item_offset = end
                    expected_item_sequence = sequence + 1
                    pending_item = next(catalog_items, None)
                if catalog_count != record_count:
                    raise RuntimeError(
                        "storage commit 的 item catalog 数量不一致: "
                        f"commit_id={commit_id}, catalog={catalog_count}, "
                        f"record_count={record_count}"
                    )
                previous = commit_end
                last_seen_commit_id = commit_id
            if pending_item is not None:
                raise RuntimeError(
                    f"item catalog 指向不存在或顺序非法的 storage commit: item_id={pending_item[1][1]}"
                )
        if last_seen_commit_id is not None and database_last_commit_id != last_seen_commit_id:
            raise RuntimeError(
                "database_meta.last_commit_id 与 storage_commits 不一致: "
                f"meta={database_last_commit_id}, commits={last_seen_commit_id}"
            )
        if last_seen_commit_id is None and database_last_commit_id is not None:
            raise RuntimeError(
                "database_meta.last_commit_id 指向不存在的 storage commit: "
                f"{database_last_commit_id}"
            )
        # 即使调用方省略逐 item 正文校验，commit chain 仍必须与 meta
        # 等值。尾部尚未收敛的字节可以存在，但不得用于选择另一边界。
        if previous != database_offset or jsonl_size < database_offset:
            raise RuntimeError(
                "database_meta.committed_jsonl_offset 与 storage_commits 不一致: "
                f"meta={database_offset}, commits={previous}, file={jsonl_size}"
            )
        if expected_item_offset != database_offset:
            raise RuntimeError(
                "database_meta.committed_jsonl_offset 与 storage_commits 不一致: "
                f"meta={database_offset}, commits={previous}, "
                f"catalog_end={expected_item_offset}, file={jsonl_size}"
            )
        # 复用本次审计的末尾序号；恢复前必须核对 meta，不能再按损坏边界截尾。
        database_last_item_sequence = strict_non_negative_int(
            row[4], field="database_meta.last_item_sequence"
        )
        if database_last_item_sequence != expected_item_sequence - 1:
            raise RuntimeError(
                "database_meta.last_item_sequence 与 item_catalog 不一致: "
                f"meta={database_last_item_sequence}, catalog={expected_item_sequence - 1}"
            )
        schema_version = strict_non_negative_int(row[3], field="database_meta.schema_version")
        validate_projection_membership(connection, schema_version=schema_version)
        # TODO：旧库显式升级链路移除后，取消 schema 23 的分界；旧表尚未使用成员块。
        if schema_version >= 23:
            validate_block_order(connection)

    def _commit_connection(self, connection: sqlite3.Connection) -> None:
        """提交已经完成 JSONL durability barrier 的 SQLite 事务。"""
        connection.commit()
        mark_jsonl_commit_attempted(connection)
