"""在服务开放写入前调用原迁移 owner，不在普通 loader 中兼容旧格式。"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import cast

from boxteam_plugin_sdk.logging_contract import load_runtime_log_contract

from app.core.config_migration_guard import require_settled_migration_journal
from app.core.session_catalog_store import (
    SessionCatalogStore,
    catalog_database_path,
    preview_schema_version,
)
from app.core.sqlite_state import Migration, SQLiteStateDatabase, sqlite_file_uri
from app.gateway.control.gateway_registry.snapshot import read_workspace_registry
from app.gateway.control.gateway_state import _GATEWAY_MIGRATIONS
from app.services.infrastructure.attachment_blob_catalog.maintenance import (
    AttachmentMaintenanceLock,
)
from app.services.infrastructure.config.recovery import live_gateway_generations
from app.services.infrastructure.external_resource_leases.database import (
    retire_empty_legacy_ledger,
)
from app.services.infrastructure.session_trace.trace_database import (
    TRACE_SCHEMA_VERSION,
    preview_trace_schema_upgrade,
    upgrade_trace_schema,
)
from app.services.infrastructure.workspace_state_store import _WORKSPACE_MIGRATIONS
from configs.maintenance.runtime_logging_commit import (
    commit_runtime_logging_migration,
    validate_runtime_logging_plan,
)
from configs.maintenance.runtime_logging_migration import (
    preview_runtime_logging_migration,
)
from configs.maintenance.session_creation_envelope_repair import (
    preview_legacy_creation_records,
    repair_legacy_creation_records,
)
from configs.maintenance.session_history import (
    FORK_INDEX_JOURNAL,
    LEGACY_PENDING_DELETE_CONTROL_JOURNAL,
    LEGACY_ROLLOUT_MANIFESTS_JOURNAL,
    LEGACY_ROLLOUT_STORAGE_JOURNAL,
    LEGACY_THREAD_DELETION_JOURNAL,
    PENDING_DELETE_CONTROL_JOURNAL,
    REPLAY_HEADER_INDEX_JOURNAL,
    REQUEST_BUDGET_INDEX_JOURNAL,
    ROLLOUT_STORAGE_JOURNAL,
    SESSION_ARCHIVE_JOURNAL,
    SESSION_NAMING_JOURNAL,
    THREAD_COLLABORATION_JOURNAL,
    THREAD_DELETION_JOURNAL,
    THREAD_NOTICES_JOURNAL,
    THREAD_REASONING_EFFORT_JOURNAL,
    TURNLESS_EXECUTION_INDEX_JOURNAL,
    WORKSPACE_COPY_JOURNAL,
    UnsupportedHistorySchemaError,
    migrate_session_history,
    preview_pending_delete_controls,
    preview_rollout_schema_upgrades,
    preview_rollout_storage,
    preview_session_archive,
    preview_session_naming,
    preview_thread_deletion,
    preview_thread_notices,
    preview_thread_reasoning_effort,
    preview_workspace_copy,
)
from configs.maintenance.workspace_identity_commit import (
    commit_workspace_identity_migration,
)
from configs.maintenance.workspace_identity_migration import (
    preview_workspace_identity_migration,
    verify_remote_workspace_identities,
)

logger = logging.getLogger(__name__)


class _StartupSQLiteSchemaError(ValueError):
    """原 SQLite owner 拒绝了未知或不完整的账本。"""


def _journal_state(path: Path) -> str | None:
    state = json.loads(path.read_text(encoding="utf-8"))["state"] if path.exists() else None
    if state not in {None, "prepared", "applying", "restoring", "completed", "restored"}:
        raise ValueError(f"迁移 journal 状态未知，保留原件: {path}")
    if state == "restored":
        raise RuntimeError("原迁移已显式回退；须由用户选择旧程序或重新执行原迁移，不自动反转恢复方向")
    return state


def _registry(root: Path) -> dict[str, object] | None:
    database = root / "gateway.sqlite"
    if database.exists():
        with closing(sqlite3.connect(sqlite_file_uri(database) + "?mode=ro", uri=True)) as connection:
            # 新空库没有登记；存量登记只由原 owner 解释，不扫描磁盘补身份。
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='gateway_config'").fetchone():
                stored = read_workspace_registry(connection)
                if stored is not None:
                    if stored.get("schema_version") not in {13, 14}:
                        raise ValueError("工作区登记版本未知，保留原件；需要用户决定支持的升级来源")
                    return stored
    source = root / "workspaces.json"
    stored = json.loads(source.read_text(encoding="utf-8")) if source.exists() else None
    if stored is not None and stored.get("schema_version") not in {13, 14}:
        raise ValueError("工作区登记版本未知，保留原件；需要用户决定支持的升级来源")
    return stored


def _sqlite_upgrade(path: Path, migrations: tuple[Migration, ...]) -> dict[str, object] | None:
    try:
        current = SQLiteStateDatabase.preview_upgrade(path, migrations)
    except RuntimeError as error:
        raise _StartupSQLiteSchemaError(f"SQLite 升级预检失败，保留原件: {path}: {error}") from error
    return {"path": str(path), "current_schema_version": current, "target_schema_version": len(migrations)} if current is not None else None


def _trace_upgrades(root: Path) -> dict[Path, int]:
    sessions = root / ".boxteam" / "sessions"
    catalog_path = catalog_database_path(sessions)
    if preview_schema_version(catalog_path) != SessionCatalogStore.SCHEMA_VERSION:
        # 更早的目录由前序维护负责，发布后再按新 locator 定位。
        return {}
    planned: dict[Path, int] = {}
    with closing(SessionCatalogStore(catalog_path, sessions, read_only=True)) as catalog:
        _, nodes = catalog.read_nodes_snapshot(kind="session")
        for node in nodes:
            if node.storage_relative_locator is None:
                raise _StartupSQLiteSchemaError(f"会话缺少 Trace locator: {node.node_id}")
            path = catalog.resolve_session_locator(node.storage_relative_locator) / "logs/traces/trace.sqlite"
            if path.resolve() != path:
                raise _StartupSQLiteSchemaError(f"会话 Trace 路径已被替换，保留原件: {path}")
            try:
                current = preview_trace_schema_upgrade(path)
            except RuntimeError as error:
                raise _StartupSQLiteSchemaError(f"Trace 升级预检失败，保留原件: {path}: {error}") from error
            if current is not None:
                if current != 3:
                    raise _StartupSQLiteSchemaError(
                        f"Trace 自动升级仅接受 SQLite v3，实际 v{current}，保留原件: {path}"
                    )
                planned[path] = current
    return planned


def prepare_startup_migrations(
    *, boxteam_home: Path, project_root: Path,
    gateway_root: Path, workspaces: tuple[Path, ...] = (),
    preview: bool = False,
    allow_incompatible_workspaces: bool = False,
    planned_files: Mapping[Path, bytes] | None = None,
) -> dict[str, object]:
    """自动升级受支持来源；不替 Workspace 的控制库 owner 决定能否就绪。"""
    reports: dict[str, object] = {}
    model_journal = boxteam_home / "config/.model-plans-migration.json"
    if _journal_state(model_journal) not in {None, "completed"}:
        require_settled_migration_journal(model_journal)
    logging_state = _journal_state(boxteam_home / "config/.runtime-logging-migration.json")
    identity_state = _journal_state(gateway_root / ".workspace-identity-migration.json")
    if preview and (logging_state not in {None, "completed"} or identity_state not in {None, "completed"}):
        return {"recovery": {"state": "migration_required"}}
    if logging_state not in {None, "completed"}:
        # 原冻结计划包含工作区集合；恢复原方向，不从部分发布的登记重建计划。
        reports["configuration"] = commit_runtime_logging_migration(
            boxteam_home=boxteam_home, project_root=project_root,
            gateway_sqlite_path=gateway_root / "gateway.sqlite", restore=logging_state == "restoring",
        )
        if logging_state == "restoring":
            raise RuntimeError("已完成原配置回退；保留恢复方向，本次不启动新版本服务")
    if identity_state not in {None, "completed"}:
        reports["workspace_identity"] = commit_workspace_identity_migration(
            gateway_root=gateway_root, project_root=project_root, restore=identity_state == "restoring",
        )
        if identity_state == "restoring":
            raise RuntimeError("已完成原身份回退；保留恢复方向，本次不启动新版本服务")
    registry = _registry(gateway_root)
    roots = list(workspaces)
    if registry is not None:
        targets = registry["targets"]
        if not isinstance(targets, list):
            raise TypeError("Gateway registry targets 必须是数组")
        roots.extend(Path(item["root_path"]) for item in cast(list[dict[str, str]], targets)
                     if item.get("connection_kind") == "local")
    roots = list(dict.fromkeys(path.expanduser().resolve() for path in roots))
    gateway_database = (gateway_root / "gateway.sqlite", _GATEWAY_MIGRATIONS)
    gateway_upgrade = _sqlite_upgrade(*gateway_database)
    session_upgrades: list[Path] = []
    session_recoveries: list[Path] = []
    # 旧索引阶段只恢复已经冻结的 journal，不以中间版本作为本次启动目标。
    history_journals = {
        "thread_collaboration": THREAD_COLLABORATION_JOURNAL,
        "workspace_copy": WORKSPACE_COPY_JOURNAL,
        "session_naming": SESSION_NAMING_JOURNAL,
        "thread_notices": THREAD_NOTICES_JOURNAL,
        "legacy_rollout_manifests": LEGACY_ROLLOUT_MANIFESTS_JOURNAL,
        "legacy_rollout_storage": LEGACY_ROLLOUT_STORAGE_JOURNAL,
        "rollout_storage": ROLLOUT_STORAGE_JOURNAL,
        "thread_reasoning_effort": THREAD_REASONING_EFFORT_JOURNAL,
        "legacy_thread_deletion": LEGACY_THREAD_DELETION_JOURNAL,
        "legacy_pending_delete_control": LEGACY_PENDING_DELETE_CONTROL_JOURNAL,
        "thread_deletion": THREAD_DELETION_JOURNAL,
        "pending_delete_control": PENDING_DELETE_CONTROL_JOURNAL,
        "fork_indexes": FORK_INDEX_JOURNAL,
        "replay_header_index": REPLAY_HEADER_INDEX_JOURNAL,
        "turnless_execution_index": TURNLESS_EXECUTION_INDEX_JOURNAL,
    }
    current_history_upgrades: dict[str, list[Path]] = {
        "workspace_copy": [], "session_naming": [], "thread_reasoning_effort": [], "thread_deletion": [],
        "pending_delete_control": [], "thread_notices": [], "rollout_storage": [],
    }
    index_recoveries: dict[str, list[Path]] = {key: [] for key in history_journals}
    compatible_roots: list[Path] = []
    workspace_sql_upgrades: list[dict[str, object]] = []
    trace_upgrades: dict[Path, dict[Path, int]] = {}
    for root in roots:
        for name in (".session-task-turns-migration.json", ".session-thread-selection-migration.json",
                     ".session-queue-dispatch-migration.json",
                     ".session-history-migration.json", REQUEST_BUDGET_INDEX_JOURNAL):
            journal = root / ".boxteam" / name
            if _journal_state(journal) not in {None, "completed"}:
                require_settled_migration_journal(journal)
        state = _journal_state(root / ".boxteam" / SESSION_ARCHIVE_JOURNAL)
        index_states = {key: _journal_state(root / ".boxteam" / journal) for key, journal in history_journals.items()}
        try:
            sql_upgrade = _sqlite_upgrade(root / ".boxteam/state/workspace.sqlite", _WORKSPACE_MIGRATIONS)
            trace_plan = _trace_upgrades(root)
            archive_upgrade = state in {None, "completed"} and preview_session_archive(root) is not None
            copy_upgrade = index_states["workspace_copy"] in {None, "completed"} and (
                archive_upgrade or state not in {None, "completed"}
                or index_states["thread_collaboration"] not in {None, "completed"}
                or preview_workspace_copy(root) is not None
            )
            naming_upgrade = index_states["session_naming"] is None and (
                copy_upgrade or index_states["workspace_copy"] not in {None, "completed"}
                or (all(value in {None, "completed"} for value in index_states.values())
                    and preview_session_naming(root) is not None)
            )
            reasoning_upgrade = index_states["thread_reasoning_effort"] in {None, "completed"} and (
                index_states["session_naming"] in {None, "completed"}
                and preview_thread_reasoning_effort(root) is not None
            )
            thread_deletion_upgrade = index_states["thread_deletion"] in {None, "completed"} and (
                index_states["legacy_thread_deletion"] in {None, "completed"}
                and index_states["thread_reasoning_effort"] in {None, "completed"}
                and preview_thread_deletion(root) is not None
            )
            notice_plan, storage_plan = (
                preview_rollout_schema_upgrades(root, check_detail_access=preview)
                if not archive_upgrade and not copy_upgrade
                and all(value in {None, "completed"} for value in index_states.values())
                else (None, None)
            )
            notice_upgrade = index_states["thread_notices"] in {None, "completed"} and (
                naming_upgrade or notice_plan is not None
            )
            rollout_upgrade = index_states["rollout_storage"] in {None, "completed"} and (
                notice_upgrade or storage_plan is not None
            )
            delete_control_upgrade = (
                index_states["pending_delete_control"] in {None, "completed"}
                and index_states["legacy_pending_delete_control"] in {None, "completed"}
                and preview_pending_delete_controls(root) is not None
            )
        except (_StartupSQLiteSchemaError, UnsupportedHistorySchemaError) as error:
            # 显式预检仍报告拒绝；已开始的转换也不能跳过冻结计划。
            if not allow_incompatible_workspaces or preview or state not in {None, "completed"} or any(
                index_state not in {None, "completed"} for index_state in index_states.values()
            ):
                raise
            logger.error("Workspace 存储版本不兼容，保留原件并由该 Backend 拒绝就绪: root=%s: %s", root, error)
            continue
        compatible_roots.append(root)
        if trace_plan:
            trace_upgrades[root] = trace_plan
        if sql_upgrade is not None:
            workspace_sql_upgrades.append(sql_upgrade)
        if state not in {None, "completed"}:
            session_recoveries.append(root)
        elif archive_upgrade:
            if state == "completed":
                raise ValueError(f"已完成归档升级的会话目录又变回旧版，须核对原备份: {root}")
            session_upgrades.append(root)
        for key, index_state in index_states.items():
            if index_state not in {None, "completed"}:
                index_recoveries[key].append(root)
            elif ((key == "workspace_copy" and copy_upgrade) or (key == "session_naming" and naming_upgrade)
                  or (key == "thread_reasoning_effort" and reasoning_upgrade)
                  or (key == "thread_deletion" and thread_deletion_upgrade)
                  or (key == "pending_delete_control" and delete_control_upgrade)
                  or (key == "thread_notices" and notice_upgrade)
                  or (key == "rollout_storage" and rollout_upgrade)):
                if index_state == "completed":
                    raise ValueError(f"已完成 {key} 升级的会话目录又变回旧版，须核对原备份: {root}")
                current_history_upgrades[key].append(root)
    roots = compatible_roots
    # 旧开发构建冻结的创建意图带已下线功能字段；当前闭集校验会拒绝启动，按数据
    # owner 的核验口径一次性修复，结果写 journal，重复启动无副作用。
    envelope_roots = [root for root in roots if preview_legacy_creation_records(root)]
    if envelope_roots:
        if preview:
            reports["session_creation_envelopes"] = {
                "state": "migration_required",
                "workspaces": [str(root) for root in envelope_roots],
            }
        else:
            reports["session_creation_envelopes"] = {
                "state": "completed",
                "workspaces": [
                    {"workspace": str(root), **repair_legacy_creation_records(workspace_root=root)}
                    for root in envelope_roots
                ],
            }
    recovering = (*session_recoveries, *(root for paths in index_recoveries.values() for root in paths))
    if preview and recovering:
        # 部分发布的工作区配置由同一个 journal 保护，先恢复原计划。
        return {"session_history": {
            "state": "migration_required",
            "workspaces": [str(root) for root in dict.fromkeys(recovering)],
        }}
    session_reports = []
    for root in session_recoveries:
        report = migrate_session_history(root, archive=True)
        if report is not None:
            if report["state"] == "restored":
                raise RuntimeError("会话升级已完成原回退，本次不启动新版本")
            session_reports.append(report)
    index_reports: dict[str, list[dict[str, object]]] = {key: [] for key in history_journals}
    for key, roots_to_recover in index_recoveries.items():
        for root in roots_to_recover:
            migration = "rollout_storage" if key == "legacy_rollout_storage" else key
            report = migrate_session_history(root, **{migration: True})
            if report is not None:
                if report["state"] == "restored":
                    raise RuntimeError("Rollout 索引维护已完成原回退，本次不启动新版本")
                index_reports[key].append(report)
    empty_resource_roots = [root for root in roots if retire_empty_legacy_ledger(root, preview=True)]
    databases = (
        gateway_database,
        *((root / ".boxteam/state/workspace.sqlite", _WORKSPACE_MIGRATIONS) for root in roots),
    )
    sql_upgrades = ([gateway_upgrade] if gateway_upgrade is not None else []) + workspace_sql_upgrades
    if sql_upgrades:
        reports["sqlite"] = {
            "state": "migration_required" if preview else "pending_owner_startup",
            "databases": sql_upgrades,
        }
    plan = preview_runtime_logging_migration(
        boxteam_home=boxteam_home, project_root=project_root, workspaces=tuple(roots),
        gateway_sqlite_path=gateway_root / "gateway.sqlite", planned_files=planned_files,
    )
    identity = None
    if registry is not None and registry["schema_version"] == 13:
        identity = preview_workspace_identity_migration(gateway_root=gateway_root, project_root=project_root)
        # 仅只读预览允许存活运行代沿原停旧流程结算；崩溃残留不能推迟到配置发布后才拒绝。
        live_generations: set[str] = set()
        if preview and (gateway_root / "gateway.sqlite").exists():
            with closing(sqlite3.connect(sqlite_file_uri(gateway_root / "gateway.sqlite") + "?mode=ro", uri=True)) as connection:
                live_generations = {
                    f"gateway_runtime_generation:{generation}"
                    for generation, _ in live_gateway_generations(connection)
                }
        connection_upgrades = {item.key for item in plan.inputs if item.kind == "connection_identity" and item.config_version == 3}
        identity = replace(identity, blockers=tuple(
            item for item in identity.blockers
            if not (item.code == "unsupported_connection_record" and item.source in connection_upgrades)
            and not (item.code == "unsettled_control_state" and item.source in live_generations)
            and not (item.code == "active_route_references" and live_generations)
        ))
        identity = asyncio.run(verify_remote_workspace_identities(
            identity, gateway_root=gateway_root,
            log_dir=load_runtime_log_contract().root_for(boxteam_home),
        ))
        if identity.blockers or not all(item.verified for item in identity.mappings):
            raise ValueError("身份迁移存在冲突或未结算来源，原件未改写: " + ", ".join(item.code for item in identity.blockers))
    if "configuration" not in reports:
        # 升级器在停旧前做只读预检；存活运行代仍由原停止流程结算，写入时必须重新取得 ownership。
        blockers = tuple(item for item in plan.blockers if not (preview and item["kind"] == "runtime"))
        # 共享配置投递由各 Workspace 处理；当前格式不为投递回执迁移，未结算控制面操作仍须阻断。
        if plan.requires_upgrade or plan.recoveries or any(item["kind"] != "source_fanout" for item in blockers):
            if plan.conflicts or blockers:
                details = [
                    f'{item["kind"]} {item["id"]} ({item["state"]}) · {item["source"]}'
                    for item in blockers
                ] + [f'日志设置 {item["field"]} 在多个来源中不一致' for item in plan.conflicts]
                excerpt = "\n".join(details[:8])
                if len(details) > 8:
                    excerpt += f"\n另有 {len(details) - 8} 项"
                raise ValueError(
                    f"自动升级需要用户决定配置取舍或结算未完成操作，原件未改写。\n{excerpt}\n"
                    "可用 configs.boxteam migrate-runtime-config --preview 查看全部来源"
                )
            validate_runtime_logging_plan(plan, project_root=project_root)
            reports["configuration"] = {"state": "migration_required"} if preview else commit_runtime_logging_migration(
                boxteam_home=boxteam_home, project_root=project_root, workspaces=tuple(roots),
                gateway_sqlite_path=gateway_root / "gateway.sqlite",
            )
    if identity is not None:
        if preview:
            reports["workspace_identity"] = {"state": "migration_required"}
        else:
            reports["workspace_identity"] = commit_workspace_identity_migration(
                gateway_root=gateway_root, project_root=project_root, verified_preview=identity,
            )
    if not preview and ("configuration" in reports or "workspace_identity" in reports):
        # 前序 owner 可能已推进 SQL 账本；只报告服务启动时仍待执行的部分。
        remaining = [upgrade for path, target in databases if (upgrade := _sqlite_upgrade(path, target)) is not None]
        if remaining:
            reports["sqlite"] = {"state": "pending_owner_startup", "databases": remaining}
        else:
            reports.pop("sqlite", None)
    if empty_resource_roots:
        if not preview:
            for root in empty_resource_roots:
                retire_empty_legacy_ledger(root)
        reports["empty_resource_ledgers"] = {
            "state": "migration_required" if preview else "completed",
            "workspaces": [str(root) for root in empty_resource_roots],
        }
    if not preview:
        for root in session_upgrades:
            report = migrate_session_history(root, archive=True)
            if report is not None:
                session_reports.append(report)
    if session_upgrades or session_reports:
        reports["session_history"] = {
            "state": "migration_required" if preview else "completed",
            "workspaces": [str(root) for root in (*session_recoveries, *session_upgrades)],
            "migrations": session_reports,
        }
    if not preview:
        for key, eligible_roots in current_history_upgrades.items():
            for root in eligible_roots:
                report = migrate_session_history(root, **{key: True})
                if report is not None:
                    index_reports[key].append(report)
        # 冻结的旧索引恢复只结算原计划，其数据版本仍由独立预检裁决。
        legacy_index_roots = set().union(*(index_recoveries[key] for key in (
            "fork_indexes", "replay_header_index", "turnless_execution_index",
        )))
        # 前序阶段刚发布新目录时，同次启动补齐当前结构。
        recovered_rollout_roots = [root for root in dict.fromkeys(recovering) if root not in legacy_index_roots]
        for key, plan, candidates in (
            ("thread_reasoning_effort", preview_thread_reasoning_effort, roots),
            ("thread_deletion", preview_thread_deletion, roots),
            ("pending_delete_control", preview_pending_delete_controls, roots),
            ("thread_notices", preview_thread_notices, recovered_rollout_roots),
            ("rollout_storage", preview_rollout_storage, recovered_rollout_roots),
        ):
            for root in candidates:
                journal = root / ".boxteam" / history_journals[key]
                if journal.exists() or plan(root) is None:
                    continue
                report = migrate_session_history(root, **{key: True})
                if report is not None:
                    index_reports[key].append(report)
    for key, migrations in index_reports.items():
        planned = current_history_upgrades.get(key, [])
        if (preview and planned) or migrations:
            reports[key] = {
                "state": "migration_required" if preview else "completed",
                "workspaces": [str(root) for root in (*index_recoveries[key], *planned)],
                "migrations": migrations,
            }
    if not preview:
        # 目录转换可能刚发布 locator。已预检过的旧库在互斥区内重查。
        changed_roots = dict.fromkeys((*recovering, *session_upgrades, *current_history_upgrades["workspace_copy"]))
        for root in changed_roots:
            if root not in trace_upgrades and (trace_plan := _trace_upgrades(root)):
                trace_upgrades[root] = trace_plan
        for root, planned in tuple(trace_upgrades.items()):
            with AttachmentMaintenanceLock(root / ".boxteam/attachments", exclusive=True):
                current = _trace_upgrades(root)
                if current != planned:
                    raise RuntimeError(f"停写期间 Trace 升级来源发生变化，保留原件: {root}")
                for path in current:
                    upgrade_trace_schema(path)
    if trace_upgrades:
        reports["session_trace"] = {
            "state": "migration_required" if preview else "completed",
            "databases": [
                {"path": str(path), "current_schema_version": version, "target_schema_version": TRACE_SCHEMA_VERSION}
                for planned in trace_upgrades.values() for path, version in planned.items()
            ],
        }
    return reports
