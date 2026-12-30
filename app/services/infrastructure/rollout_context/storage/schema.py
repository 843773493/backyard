"""rollout 当前格式 SQLite schema 的唯一建表 owner。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Annotated

from app.core.sqlite_state import _execute_migration_sql, load_sql
from app.domain.itemized.records import CANONICAL_ITEM_FORMAT_VERSION
from app.services.infrastructure.rollout_context.storage.schema_assembly_refs import (
    ASSEMBLY_REF_SCHEMA_SQL,
)
from app.services.infrastructure.rollout_context.storage.schema_channel_versions import (
    CHANNEL_VALUES_SCHEMA_SQL,
)
from app.services.infrastructure.rollout_context.storage.schema_plans import (
    PLAN_REGISTRY_SCHEMA_SQL,
    TOOL_SET_SNAPSHOT_SCHEMA_SQL,
)
from app.services.infrastructure.rollout_context.storage.schema_wakeup import (
    RUNTIME_WAKEUP_SCHEMA_SQL,
)

ROLLOUT_SCHEMA_VERSION: Annotated[
    int,
    "backyard.version:rollout.schema",
    "backyard.contract-files:schema_*.py",
    "backyard.contract-files:migrations/*.sql",
] = 92
# 现有维护入口支持的独立 Thread 来源，启动阶段只结算已冻结的迁移。
DEFERRED_ROLLOUT_SCHEMA_VERSIONS = frozenset({40, 41, 42, 43, 82, 84, 85, 86, 91})
RETIRED_CHECKPOINT_ENVELOPE_FIELDS = load_sql(__package__, "migrations/checkpoint/retired_checkpoint_envelope_fields.sql")
THREAD_NOTICE_SCHEMA_SQL = load_sql(__package__, "migrations/v41_sqlite_to_v42_sqlite.sql")
BOUNDED_VIEW_TEXT_SQL = load_sql(__package__, "migrations/views/bounded_view_text.sql")
FIRST_HUMAN_TEXT_INDEX_SQL = load_sql(__package__, "migrations/execution/first_human_text_index.sql")
CHECKPOINT_REWIND_SCHEMA_SQL = load_sql(__package__, "migrations/v37_sqlite_to_v38_sqlite.sql")
TURNLESS_EXECUTION_INDEX_SQL = load_sql(__package__, "migrations/v38_sqlite_to_v39_sqlite.sql")
COMPACTION_CANDIDATES_SCHEMA_SQL = load_sql(__package__, "migrations/context_sources/compaction_candidates.sql")
ITEM_CATALOG_LOCATOR_INDEX_SQL = load_sql(__package__, "migrations/catalog/item_catalog_locator_index.sql")
COMMIT_IDEMPOTENCY_INDEX_SQL = load_sql(__package__, "migrations/catalog/commit_idempotency_index.sql")
ITEM_CATALOG_MODEL_TOOL_INDEX_SQL = load_sql(__package__, "migrations/catalog/item_catalog_model_tool_index.sql")
REPORTED_INPUT_INDEX_SQL = load_sql(__package__, "migrations/catalog/item_catalog_reported_input_index.sql")
MODEL_CALLS_ASSEMBLY_INDEX_SQL = load_sql(__package__, "migrations/assembly/model_calls_assembly_index.sql")
CONTEXT_CONTRIBUTIONS_SOURCE_REF_INDEX_SQL = load_sql(__package__, "migrations/context_sources/context_contributions_source_ref_index.sql")
CONTEXT_CONTRIBUTIONS_OVERLAY_INDEX_SQL = load_sql(__package__, "migrations/context_sources/context_contributions_overlay_index.sql")
SOURCE_OVERLAY_LOCATOR_INDEXES_SQL = load_sql(__package__, "migrations/context_sources/source_overlay_locator_indexes.sql")
TOOL_CALLS_MESSAGE_INDEX_SQL = load_sql(__package__, "migrations/catalog/tool_calls_message_index.sql")
EXECUTION_QUEUE_SCHEMA_SQL = load_sql(__package__, "migrations/execution/execution_queue.sql")
TASK_TURN_SCHEMA_SQL = load_sql(__package__, "migrations/execution/task_turns.sql")
EXECUTION_PAUSE_SCHEMA_SQL = load_sql(__package__, "migrations/execution/v28_sqlite_to_v29_sqlite.sql")
EXECUTION_SCHEDULING_MIGRATION_SQL = load_sql(__package__, "migrations/execution/execution_queue_026_027.sql")
TEAM_OBSERVATIONS_MIGRATION_SQL = load_sql(__package__, "migrations/context_sources/team_observations_027_028.sql")
SKILL_SELECTION_MIGRATION_SQL = load_sql("app.services.infrastructure.rollout_context.storage", "migrations/context_sources/skill_selection_024_025.sql")
VIEW_CREATION_SCHEMA_SQL = load_sql(__package__, "migrations/views/view_creation.sql")
VIEW_CREATION_MIGRATION_SQL = load_sql(__package__, "migrations/views/view_creation_025_026.sql") + VIEW_CREATION_SCHEMA_SQL

ROLLOUT_PAGE_SIZE = 2048
MESSAGE_FORMAT_VERSION = 1
ROLLOUT_FORMAT_VERSION = CANONICAL_ITEM_FORMAT_VERSION


def rollout_index_body_version(schema_version: int) -> int:
    if schema_version == ROLLOUT_SCHEMA_VERSION:
        return ROLLOUT_FORMAT_VERSION
    return 5 if schema_version == 91 else 4


ASSEMBLY_CONTENT_SCHEMA_SQL = load_sql(__package__, "migrations/assembly/assembly_content.sql")
VIEW_MEMBERSHIP_SCHEMA_SQL = load_sql(__package__, "migrations/views/view_membership.sql")
VIEW_MEMBERSHIP_MIGRATION_SQL = load_sql(__package__, "migrations/views/view_membership_022_023_prepare.sql") + VIEW_MEMBERSHIP_SCHEMA_SQL

MESSAGES_SCHEMA_SQL = load_sql(__package__, "migrations/checkpoint/messages.sql")
MESSAGE_PROJECTIONS_SCHEMA_SQL = load_sql(__package__, "migrations/checkpoint/message_projections.sql")
RESPONSE_OUTLINE_MIGRATION_SQL = (
    load_sql(__package__, "migrations/checkpoint/v29_sqlite_to_v30_sqlite.sql")
)
MESSAGES_VERSION_MIGRATION_SQL = (
    load_sql(__package__, "migrations/checkpoint/messages_020_021_prepare.sql")
    + MESSAGES_SCHEMA_SQL
    + load_sql(__package__, "migrations/checkpoint/messages_020_021.sql")
)

HISTORY_NAMESPACE_SCHEMA_SQL = load_sql(__package__, "migrations/history/history_namespace.sql")
"""复制历史的冻结 namespace；正文与历史业务 hash 不因当前归属改变。"""

ITEM_RESOURCE_REFERENCES_SCHEMA_SQL = load_sql(__package__, "migrations/catalog/item_resource_references.sql")
"""canonical item 的 typed 引用索引；资源生命周期仍由各资源 owner 管理。"""

CONTEXT_SOURCE_CONTROL_STATE_SCHEMA_STATEMENTS: tuple[str, ...] = (
    load_sql(__package__, "migrations/context_sources/context_source_control_states.sql"),
    load_sql(__package__, "migrations/context_sources/context_source_control_states_owner_index.sql"),
)
"""CSM 控制状态的 DDL 由 rollout 存储 owner 统一加载。"""

CONTEXT_SOURCE_CONTROL_STATE_SCHEMA_SQL = "\n".join(
    CONTEXT_SOURCE_CONTROL_STATE_SCHEMA_STATEMENTS
)

CONTEXT_SOURCE_VERSION_SCHEMA_SQL = load_sql(__package__, "migrations/context_sources/context_source_versions.sql")
"""checkpoint 控制状态版本与未应用的真实 view rebuild 事实。"""


def ensure_query_indexes(connection: sqlite3.Connection) -> None:
    """新库、初始化与停写升级共用现行查询索引，不改变正文事实。"""
    for script in (
        ITEM_CATALOG_LOCATOR_INDEX_SQL, COMMIT_IDEMPOTENCY_INDEX_SQL,
        ITEM_CATALOG_MODEL_TOOL_INDEX_SQL, REPORTED_INPUT_INDEX_SQL, MODEL_CALLS_ASSEMBLY_INDEX_SQL,
        CONTEXT_CONTRIBUTIONS_OVERLAY_INDEX_SQL,
        SOURCE_OVERLAY_LOCATOR_INDEXES_SQL, TOOL_CALLS_MESSAGE_INDEX_SQL,
        load_sql(__package__, "migrations/execution/item_catalog_background_result_identity.sql"),
        load_sql(__package__, "migrations/catalog/runtime_state_locator_index.sql"),
    ):
        _execute_migration_sql(connection, script)
    # 较早的停写转换也调用本入口，当时尚未创建候选表。
    if connection.execute("SELECT 1 FROM sqlite_schema WHERE name='context_compaction_candidates'").fetchone():
        _execute_migration_sql(connection, load_sql(__package__, "migrations/context_sources/compaction_candidate_query_indexes.sql"))


def has_fork_indexes(connection: sqlite3.Connection) -> bool:
    # 前缀范围索引与成员引用一同发布。
    return connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='index' AND name IN ('block_directory_context_cutoff','view_block_context_cutoff')",
    ).fetchone() is not None


def ensure_fork_indexes(connection: sqlite3.Connection) -> None:
    """新建库、停写维护和冻结制品物化共用派生索引。"""
    _execute_migration_sql(connection, load_sql(__package__, "migrations/views/fork_locator_indexes.sql"))
    if not has_fork_indexes(connection):
        _execute_migration_sql(connection, load_sql(__package__, "migrations/views/fork_member_bounds.sql"))


def configure_rollout_pages(connection: sqlite3.Connection) -> None:
    """在新文件或停写候选上启用有界回收，已有文件由 VACUUM 一次性应用。"""
    connection.execute(f"PRAGMA page_size={ROLLOUT_PAGE_SIZE}")
    connection.execute("PRAGMA auto_vacuum=INCREMENTAL")


def initialize_rollout_schema(
    connection: sqlite3.Connection,
    *,
    initialize_activation: Callable[[sqlite3.Connection], None],
) -> None:
    """用共享 DDL 在一笔事务内建立当前结构，由调用方连同 owner metadata 提交。"""
    connection.executescript(
        "BEGIN IMMEDIATE;\n"
        + PLAN_REGISTRY_SCHEMA_SQL
        + TOOL_SET_SNAPSHOT_SCHEMA_SQL
        + CONTEXT_SOURCE_CONTROL_STATE_SCHEMA_SQL
        + CONTEXT_SOURCE_VERSION_SCHEMA_SQL
        + RUNTIME_WAKEUP_SCHEMA_SQL
        + HISTORY_NAMESPACE_SCHEMA_SQL
        + ITEM_RESOURCE_REFERENCES_SCHEMA_SQL
        + ASSEMBLY_REF_SCHEMA_SQL
        + CHANNEL_VALUES_SCHEMA_SQL
        + MESSAGES_SCHEMA_SQL
        + MESSAGE_PROJECTIONS_SCHEMA_SQL
        + TASK_TURN_SCHEMA_SQL
        + load_sql(__package__, "migrations/rollout.sql")
        + VIEW_CREATION_SCHEMA_SQL
        + VIEW_MEMBERSHIP_SCHEMA_SQL
        + CHECKPOINT_REWIND_SCHEMA_SQL
        + TURNLESS_EXECUTION_INDEX_SQL
        + load_sql(__package__, "migrations/execution/execution_queue_current.sql")
        + FIRST_HUMAN_TEXT_INDEX_SQL
        + BOUNDED_VIEW_TEXT_SQL
        + load_sql(__package__, "migrations/execution/execution_steers.sql")
        + load_sql(__package__, "migrations/execution/user_questions.sql")
        + THREAD_NOTICE_SCHEMA_SQL
        + EXECUTION_PAUSE_SCHEMA_SQL
        + COMPACTION_CANDIDATES_SCHEMA_SQL
        + load_sql(__package__, "migrations/v43_sqlite_to_v44_sqlite.sql")
        + load_sql(__package__, "migrations/v44_sqlite_to_v45_sqlite.sql")
        + load_sql(__package__, "migrations/v45_sqlite_to_v46_sqlite.sql")
        + load_sql(__package__, "migrations/views/fork_member_bounds.sql")
        + load_sql(__package__, "migrations/v46_sqlite_to_v47_sqlite.sql")
        + load_sql(__package__, "migrations/v47_sqlite_to_v48_sqlite.sql")
        + load_sql(__package__, "migrations/v48_sqlite_to_v49_sqlite.sql")
        + load_sql(__package__, "migrations/v49_sqlite_to_v50_sqlite.sql")
        + load_sql(__package__, "migrations/v50_sqlite_to_v51_sqlite.sql")
        + load_sql(__package__, "migrations/v51_sqlite_to_v52_sqlite.sql")
        + load_sql(__package__, "migrations/v52_sqlite_to_v53_sqlite.sql")
        + load_sql(__package__, "migrations/v53_sqlite_to_v54_sqlite.sql")
        + load_sql(__package__, "migrations/v54_sqlite_to_v55_sqlite.sql")
        + load_sql(__package__, "migrations/v55_sqlite_to_v56_sqlite.sql")
        + load_sql(__package__, "migrations/v56_sqlite_to_v57_sqlite.sql")
        + load_sql(__package__, "migrations/v59_sqlite_to_v60_sqlite.sql")
        + load_sql(__package__, "migrations/v62_sqlite_to_v63_sqlite.sql")
        + load_sql(__package__, "migrations/v63_sqlite_to_v64_sqlite.sql")
        + load_sql(__package__, "migrations/v64_sqlite_to_v65_sqlite.sql")
        + load_sql(__package__, "migrations/v65_sqlite_to_v66_sqlite.sql")
        + load_sql(__package__, "migrations/v66_sqlite_to_v67_sqlite.sql")
        + load_sql(__package__, "migrations/v67_sqlite_to_v68_sqlite.sql")
        + load_sql(__package__, "migrations/v68_sqlite_to_v69_sqlite.sql")
        + load_sql(__package__, "migrations/v69_sqlite_to_v70_sqlite.sql")
        + load_sql(__package__, "migrations/v70_sqlite_to_v71_sqlite.sql")
        + load_sql(__package__, "migrations/v71_sqlite_to_v72_sqlite.sql")
        + load_sql(__package__, "migrations/v72_sqlite_to_v73_sqlite.sql")
        + load_sql(__package__, "migrations/v73_sqlite_to_v74_sqlite.sql")
        + load_sql(__package__, "migrations/v74_sqlite_to_v75_sqlite.sql")
        + load_sql(__package__, "migrations/v75_sqlite_to_v76_sqlite.sql")
        + load_sql(__package__, "migrations/v76_sqlite_to_v77_sqlite.sql")
        + load_sql(__package__, "migrations/v77_sqlite_to_v78_sqlite.sql")
        + load_sql(__package__, "migrations/v78_sqlite_to_v79_sqlite.sql")
        + load_sql(__package__, "migrations/v79_sqlite_to_v80_sqlite.sql")
        + load_sql(__package__, "migrations/v80_sqlite_to_v81_sqlite.sql")
        + load_sql(__package__, "migrations/v81_sqlite_to_v82_sqlite.sql")
        + load_sql(__package__, "migrations/v82_sqlite_to_v83_sqlite.sql")
        + load_sql(__package__, "migrations/v84_sqlite_to_v85_sqlite.sql")
        + load_sql(__package__, "migrations/v85_sqlite_to_v86_sqlite.sql")
        + load_sql(__package__, "migrations/v86_sqlite_to_v87_sqlite.sql")
        + load_sql(__package__, "migrations/v87_sqlite_to_v88_sqlite.sql")
        + load_sql(__package__, "migrations/v88_sqlite_to_v89_sqlite.sql")
        + load_sql(__package__, "migrations/v89_sqlite_to_v90_sqlite.sql")
        + load_sql(__package__, "migrations/v90_sqlite_to_v91_sqlite.sql")
        + load_sql(__package__, "migrations/v91_sqlite_to_v92_sqlite.sql")
    )

    ensure_query_indexes(connection)
    ensure_fork_indexes(connection)
    initialize_activation(connection)


__all__ = [
    "CONTEXT_SOURCE_CONTROL_STATE_SCHEMA_SQL",
    "CONTEXT_SOURCE_CONTROL_STATE_SCHEMA_STATEMENTS",
    "MESSAGE_FORMAT_VERSION",
    "ROLLOUT_FORMAT_VERSION",
    "ROLLOUT_SCHEMA_VERSION",
    "initialize_rollout_schema",
]
