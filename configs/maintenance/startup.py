"""在服务开放写入前调用原迁移 owner，不在普通 loader 中兼容旧格式。"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Mapping
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from typing import cast

from backyard_plugin_sdk.logging_contract import load_runtime_log_contract

from app.core.config_migration_guard import (
    ROLLOUT_V85_MIGRATION_JOURNAL,
    ROLLOUT_V86_MIGRATION_JOURNAL,
    ROLLOUT_V91_MIGRATION_JOURNAL,
    require_settled_migration_journal,
)
from app.core.sqlite_state import Migration, SQLiteStateDatabase, sqlite_file_uri
from app.core.workspace_identity import read_workspace_id
from app.gateway.control.gateway_registry.snapshot import read_workspace_registry
from app.gateway.control.gateway_state import _GATEWAY_MIGRATIONS
from app.gateway.credentials import load_or_create_gateway_id
from app.gateway.registry import REGISTRY_SCHEMA_VERSION, GatewayWorkspaceRegistry
from app.gateway.registry.migrations.v14_json_to_v15_json import (
    register_migrated_connections,
)
from app.services.business.workspace_resources.migrations.v1_json_to_v2_json import (
    upgrade_resource_records,
)
from app.services.infrastructure.agent_memory import store as memory
from app.services.infrastructure.config.recovery import live_gateway_generations
from app.services.infrastructure.external_resource_leases.database import (
    retire_empty_legacy_ledger,
)
from app.services.infrastructure.rollout_context.operations.history_schedule import (
    HISTORY_PRUNE_SCHEMA_VERSION,
    history_schedule_path,
    preview_history_schedule,
    upgrade_history_schedule,
)
from app.services.infrastructure.workspace_state_store import (
    _WORKSPACE_MIGRATIONS,
)
from app.services.infrastructure.workspace_state_store import (
    validate_upgrade_source as validate_workspace_upgrade_source,
)
from configs.maintenance.runtime_logging_commit import (
    _lock_databases,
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
    ROLLOUT_V84_MIGRATION_JOURNAL,
    SESSION_ARCHIVE_JOURNAL,
    SESSION_NAMING_JOURNAL,
    SESSION_SIBLING_ORDER_JOURNAL,
    THREAD_COLLABORATION_JOURNAL,
    THREAD_DELETION_JOURNAL,
    THREAD_NOTICES_JOURNAL,
    THREAD_REASONING_EFFORT_JOURNAL,
    TURNLESS_EXECUTION_INDEX_JOURNAL,
    V33_PENDING_DELETE_CONTROL_JOURNAL,
    V33_THREAD_DELETION_JOURNAL,
    WORKSPACE_COPY_JOURNAL,
    UnsupportedHistorySchemaError,
    migrate_session_history,
    preview_pending_delete_controls,
    preview_rollout_schema_upgrades,
    preview_session_archive,
    preview_session_control_versions,
    preview_session_sibling_order,
    preview_thread_deletion,
    preview_thread_reasoning_effort,
    preview_workspace_copy,
    validate_frozen_rollout_storage_target,
)
from configs.maintenance.workspace_identity_commit import (
    commit_connection_registrations,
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
    stored = None
    if database.exists():
        with closing(sqlite3.connect(sqlite_file_uri(database) + "?mode=ro", uri=True)) as connection:
            connection.execute("BEGIN")
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='gateway_config'").fetchone():
                stored = read_workspace_registry(connection)
    source = root / "workspaces.json"
    if stored is None and source.exists():
        stored = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(stored, dict):
            raise TypeError("工作区注册表必须是对象，保留原件")
    if stored is not None:
        version = stored.get("schema_version")
        if type(version) is not int or version not in {13, 14, REGISTRY_SCHEMA_VERSION}:
            raise ValueError("工作区登记版本未知，保留原件；需要用户决定支持的升级来源")
        if version == REGISTRY_SCHEMA_VERSION:
            GatewayWorkspaceRegistry.registered_connections(stored)
    return stored


def _sqlite_upgrade(path: Path, migrations: tuple[Migration, ...]) -> dict[str, object] | None:
    try:
        current = SQLiteStateDatabase.preview_upgrade(
            path, migrations,
            validate_source=validate_workspace_upgrade_source if migrations is _WORKSPACE_MIGRATIONS else None,
        )
    except RuntimeError as error:
        raise _StartupSQLiteSchemaError(f"SQLite 升级预检失败，保留原件: {path}: {error}") from error
    return {"path": str(path), "current_schema_version": current, "target_schema_version": len(migrations)} if current is not None else None


def prepare_startup_migrations(
    *, backyard_home: Path, project_root: Path,
    gateway_root: Path, workspaces: tuple[Path, ...] = (),
    preview: bool = False,
    allow_incompatible_workspaces: bool = False,
    include_deferred_rollouts: bool = False,
    planned_files: Mapping[Path, bytes] | None = None,
) -> dict[str, object]:
    """自动升级受支持来源；不替 Workspace 的控制库 owner 决定能否就绪。"""
    reports: dict[str, object] = {}
    model_journal = backyard_home / "config/.model-plans-migration.json"
    if _journal_state(model_journal) not in {None, "completed"}:
        require_settled_migration_journal(model_journal)
    logging_state = _journal_state(backyard_home / "config/.runtime-logging-migration.json")
    identity_state = _journal_state(gateway_root / ".workspace-identity-migration.json")
    if preview and (logging_state not in {None, "completed"} or identity_state not in {None, "completed"}):
        return {"recovery": {"state": "migration_required"}}
    if logging_state not in {None, "completed"}:
        # 原冻结计划包含工作区集合；恢复原方向，不从部分发布的登记重建计划。
        reports["configuration"] = commit_runtime_logging_migration(
            backyard_home=backyard_home, project_root=project_root,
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
    registration_candidate = None
    if registry is not None:
        if registry["schema_version"] == 14:
            if registry.get("gateway_id") != load_or_create_gateway_id(gateway_root / "identity.json", read_only=True):
                raise ValueError("原 Gateway 注册身份缺失或不一致，保留原件")
            registration_candidate = register_migrated_connections(registry)
            GatewayWorkspaceRegistry.registered_connections(registration_candidate)
        targets = registry["targets"]
        if not isinstance(targets, list):
            raise TypeError("Gateway registry targets 必须是数组")
        roots.extend(Path(item["root_path"]) for item in cast(list[dict[str, str]], targets)
                     if item.get("connection_kind") == "local")
    roots = list(dict.fromkeys(path.expanduser().resolve() for path in roots))
    gateway_database = (gateway_root / "gateway.sqlite", _GATEWAY_MIGRATIONS)
    gateway_upgrade = _sqlite_upgrade(*gateway_database)
    memory_databases = [
        (backyard_home / memory.PERSONAL_DATABASE, "home", gateway_database[0],
         lambda: load_or_create_gateway_id(gateway_root / "identity.json", read_only=True)),
        *((root / memory.WORKSPACE_DATABASE, "workspace", root / ".bkyd/state/workspace.sqlite",
           lambda root=root: read_workspace_id(root)) for root in roots),
    ]
    memory_upgrades = [
        (upgrade, owner, read_owner)
        for path, scope, owner, read_owner in memory_databases
        if (upgrade := memory.plan_memory_upgrade(path, scope, read_owner)) is not None
    ]
    session_upgrades: list[Path] = []
    session_recoveries: list[Path] = []
    # 旧索引阶段只恢复已经冻结的 journal，不以中间版本作为本次启动目标。
    history_journals = {
        "thread_collaboration": THREAD_COLLABORATION_JOURNAL,
        "workspace_copy": WORKSPACE_COPY_JOURNAL,
        "session_sibling_order": SESSION_SIBLING_ORDER_JOURNAL,
        "session_naming": SESSION_NAMING_JOURNAL,
        "thread_notices": THREAD_NOTICES_JOURNAL,
        "legacy_rollout_manifests": LEGACY_ROLLOUT_MANIFESTS_JOURNAL,
        "legacy_rollout_storage": LEGACY_ROLLOUT_STORAGE_JOURNAL,
        "rollout_storage_v84": ROLLOUT_V84_MIGRATION_JOURNAL,
        "rollout_storage_v85": ROLLOUT_V85_MIGRATION_JOURNAL,
        "rollout_storage_v86": ROLLOUT_V86_MIGRATION_JOURNAL,
        "rollout_storage_v91": ROLLOUT_V91_MIGRATION_JOURNAL,
        "rollout_storage": ROLLOUT_STORAGE_JOURNAL,
        "thread_reasoning_effort": THREAD_REASONING_EFFORT_JOURNAL,
        "legacy_thread_deletion": LEGACY_THREAD_DELETION_JOURNAL,
        "legacy_pending_delete_control": LEGACY_PENDING_DELETE_CONTROL_JOURNAL,
        "v33_thread_deletion": V33_THREAD_DELETION_JOURNAL,
        "v33_pending_delete_control": V33_PENDING_DELETE_CONTROL_JOURNAL,
        "thread_deletion": THREAD_DELETION_JOURNAL,
        "pending_delete_control": PENDING_DELETE_CONTROL_JOURNAL,
        "fork_indexes": FORK_INDEX_JOURNAL,
        "replay_header_index": REPLAY_HEADER_INDEX_JOURNAL,
        "turnless_execution_index": TURNLESS_EXECUTION_INDEX_JOURNAL,
    }
    current_history_upgrades: dict[str, list[Path]] = {
        "workspace_copy": [], "session_sibling_order": [], "session_naming": [],
        "thread_reasoning_effort": [], "thread_deletion": [],
        "pending_delete_control": [],
    }
    index_recoveries: dict[str, list[Path]] = {key: [] for key in history_journals}
    compatible_roots: list[Path] = []
    workspace_sql_upgrades: list[dict[str, object]] = []
    deferred_rollouts: list[str] = []
    prune_upgrades: list[tuple[Path, int]] = []
    for root in roots:
        for name in (".session-task-turns-migration.json", ".session-thread-selection-migration.json",
                     ".session-queue-dispatch-migration.json",
                     ".session-history-migration.json", REQUEST_BUDGET_INDEX_JOURNAL):
            journal = root / ".bkyd" / name
            if _journal_state(journal) not in {None, "completed"}:
                require_settled_migration_journal(journal)
        state = _journal_state(root / ".bkyd" / SESSION_ARCHIVE_JOURNAL)
        index_states = {key: _journal_state(root / ".bkyd" / journal) for key, journal in history_journals.items()}
        try:
            for key in ("rollout_storage_v84", "rollout_storage_v85", "rollout_storage_v86", "rollout_storage_v91", "rollout_storage"):
                if index_states[key] not in {None, "completed"}:
                    validate_frozen_rollout_storage_target(root / ".bkyd" / history_journals[key])
            sql_upgrade = _sqlite_upgrade(root / ".bkyd/state/workspace.sqlite", _WORKSPACE_MIGRATIONS)
            sessions = root / ".bkyd/sessions"
            try:
                prune_version = preview_history_schedule(sessions)
            except RuntimeError as error:
                raise _StartupSQLiteSchemaError(f"历史清理索引升级预检失败，保留原件: {history_schedule_path(sessions)}: {error}") from error
            archive_upgrade = state in {None, "completed"} and preview_session_archive(root) is not None
            copy_upgrade = index_states["workspace_copy"] in {None, "completed"} and (
                archive_upgrade or state not in {None, "completed"}
                or index_states["thread_collaboration"] not in {None, "completed"}
                or preview_workspace_copy(root) is not None
            )
            sibling_order_upgrade = index_states["workspace_copy"] in {None, "completed"} and (
                index_states["session_sibling_order"] in {None, "completed"}
                and preview_session_sibling_order(root) is not None
            )
            control_sources = preview_session_control_versions(root)
            settings_upgrade = index_states["session_naming"] in {None, "completed"} and (
                preview_thread_reasoning_effort(root, sources=control_sources) is not None
            )
            naming_upgrade = index_states["session_naming"] is None and (
                copy_upgrade or index_states["workspace_copy"] not in {None, "completed"}
                or (settings_upgrade and all(value in {None, "completed"} for value in index_states.values()))
            )
            reasoning_upgrade = index_states["thread_reasoning_effort"] in {None, "completed"} and (
                settings_upgrade and not naming_upgrade
            )
            thread_deletion_upgrade = index_states["thread_deletion"] in {None, "completed"} and (
                not naming_upgrade and not reasoning_upgrade
                and index_states["session_naming"] in {None, "completed"}
                and index_states["legacy_thread_deletion"] in {None, "completed"}
                and index_states["v33_thread_deletion"] in {None, "completed"}
                and index_states["thread_reasoning_effort"] in {None, "completed"}
                and preview_thread_deletion(root, sources=control_sources) is not None
            )
            if preview and not archive_upgrade and not copy_upgrade and all(
                value in {None, "completed"} for value in index_states.values()
            ):
                # 显式预检可诊断未知 Thread 版本，旧正文放到实际使用时核验。
                rollout = preview_rollout_schema_upgrades(root, startup_preview=True)
                if include_deferred_rollouts and rollout.requires_upgrade:
                    deferred_rollouts.append(str(root))
            delete_control_upgrade = (
                index_states["pending_delete_control"] in {None, "completed"}
                and index_states["legacy_pending_delete_control"] in {None, "completed"}
                and index_states["v33_pending_delete_control"] in {None, "completed"}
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
        if prune_version is not None:
            prune_upgrades.append((sessions, prune_version))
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
            elif ((key == "workspace_copy" and copy_upgrade)
                  or (key == "session_sibling_order" and sibling_order_upgrade)
                  or (key == "session_naming" and naming_upgrade)
                  or (key == "thread_reasoning_effort" and reasoning_upgrade)
                  or (key == "thread_deletion" and thread_deletion_upgrade)
                  or (key == "pending_delete_control" and delete_control_upgrade)):
                if index_state == "completed":
                    raise ValueError(f"已完成 {key} 升级的会话目录又变回旧版，须核对原备份: {root}")
                current_history_upgrades[key].append(root)
    roots = compatible_roots
    resource_record_roots = [root for root in roots if upgrade_resource_records(root, preview=True)]
    if deferred_rollouts:
        reports["deferred_rollouts"] = {"state": "migration_required", "workspaces": deferred_rollouts}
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
        return {"recovery": {"state": "migration_required"}, "session_history": {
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
            if key in {
                "rollout_storage_v84", "rollout_storage_v85", "rollout_storage_v86", "rollout_storage_v91",
                "legacy_thread_deletion", "legacy_pending_delete_control", "legacy_rollout_manifests",
                "v33_thread_deletion", "v33_pending_delete_control",
            }:
                report = migrate_session_history(root, frozen_history_journal=history_journals[key])
            else:
                migration = "rollout_storage" if key == "legacy_rollout_storage" else key
                report = migrate_session_history(root, **{migration: True})
            if report is not None:
                if report["state"] == "restored":
                    raise RuntimeError("Rollout 索引维护已完成原回退，本次不启动新版本")
                index_reports[key].append(report)
    empty_resource_roots = [root for root in roots if retire_empty_legacy_ledger(root, preview=True)]
    databases = (
        gateway_database,
        *((root / ".bkyd/state/workspace.sqlite", _WORKSPACE_MIGRATIONS) for root in roots),
    )
    sql_upgrades = ([gateway_upgrade] if gateway_upgrade is not None else []) + workspace_sql_upgrades
    if sql_upgrades:
        reports["sqlite"] = {
            "state": "migration_required" if preview else "pending_owner_startup",
            "databases": sql_upgrades,
        }
    plan = preview_runtime_logging_migration(
        backyard_home=backyard_home, project_root=project_root, workspaces=tuple(roots),
        gateway_sqlite_path=gateway_root / "gateway.sqlite", planned_files=planned_files,
    )
    from configs.maintenance.credentials import migrate_credentials

    plan, credentials = migrate_credentials(
        plan, backyard_home=backyard_home, gateway_root=gateway_root, project_root=project_root,
        workspaces=tuple(roots), preview=preview, registry=_registry,
    )
    if credentials is not None:
        reports["credentials"] = credentials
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
            log_dir=load_runtime_log_contract().root_for(backyard_home),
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
                    "可用 configs.backyard migrate-runtime-config --preview 查看全部来源"
                )
            if credentials is None or not preview:
                validate_runtime_logging_plan(plan, project_root=project_root)
            configuration = {"state": "migration_required"} if preview else commit_runtime_logging_migration(
                backyard_home=backyard_home, project_root=project_root, workspaces=tuple(roots),
                gateway_sqlite_path=gateway_root / "gateway.sqlite",
            )
            retired_team_sources = [item.identity for item in plan.inputs if item.retires_workspace_team]
            if retired_team_sources:
                configuration["retired_workspace_team_sources"] = retired_team_sources
            retired_naming_sources = [item.identity for item in plan.inputs if item.retires_workspace_naming]
            if retired_naming_sources:
                configuration["retired_workspace_naming_sources"] = retired_naming_sources
            reports["configuration"] = configuration
        elif preview and credentials is None:
            # schema 版本号不变也可能退休字段，试启动前仍须验证已冻结的有效配置。
            validate_runtime_logging_plan(plan, project_root=project_root)
    if identity is not None:
        if preview:
            reports["workspace_identity"] = {"state": "migration_required"}
        else:
            reports["workspace_identity"] = commit_workspace_identity_migration(
                gateway_root=gateway_root, project_root=project_root, verified_preview=identity,
            )
    if registration_candidate is not None and registry is not None:
        reports["connection_registrations"] = (
            {"state": "migration_required"} if preview else
            commit_connection_registrations(gateway_root, registry, registration_candidate)
        )
    if memory_upgrades:
        if not preview:
            with ExitStack() as stack:
                _lock_databases([owner for _, owner, _ in memory_upgrades], stack)
                for upgrade, _, read_owner in memory_upgrades:
                    stack.enter_context(upgrade.commit(read_owner))
        reports["agent_memory"] = {
            "state": "migration_required" if preview else "completed",
            "databases": [
                {"path": str(upgrade.path), "scope": upgrade.scope, "current_schema_version": upgrade.version,
                 "target_schema_version": memory.MEMORY_SCHEMA_VERSION}
                for upgrade, _, _ in memory_upgrades
            ],
        }
    if not preview and ("configuration" in reports or "workspace_identity" in reports):
        # 前序 owner 可能已推进 SQL 账本；只报告服务启动时仍待执行的部分。
        remaining = [upgrade for path, target in databases if (upgrade := _sqlite_upgrade(path, target)) is not None]
        if remaining:
            reports["sqlite"] = {"state": "pending_owner_startup", "databases": remaining}
        else:
            reports.pop("sqlite", None)
    if prune_upgrades:
        if not preview:
            for sessions, _ in prune_upgrades:
                with ExitStack() as stack:
                    _lock_databases([sessions.parent / "state/workspace.sqlite"], stack)
                    upgrade_history_schedule(sessions)
        reports["rollout_history_prune"] = {
            "state": "migration_required" if preview else "completed",
            "databases": [
                {"path": str(history_schedule_path(sessions)), "current_schema_version": version,
                 "target_schema_version": HISTORY_PRUNE_SCHEMA_VERSION}
                for sessions, version in prune_upgrades
            ],
        }
    if empty_resource_roots:
        if not preview:
            for root in empty_resource_roots:
                retire_empty_legacy_ledger(root)
        reports["empty_resource_ledgers"] = {
            "state": "migration_required" if preview else "completed",
            "workspaces": [str(root) for root in empty_resource_roots],
        }
    if resource_record_roots:
        if not preview:
            for root in resource_record_roots:
                upgrade_resource_records(root, preview=False)
        reports["workspace_resource_records"] = {
            "state": "migration_required" if preview else "completed",
            "workspaces": [str(root) for root in resource_record_roots],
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
                report = migrate_session_history(root, include_naming_rollouts=False, **{key: True})
                if report is not None:
                    index_reports[key].append(report)
        # 只有刚发布跨库阶段的工作区需要重新探测后续控制库。
        changed_controls = tuple(dict.fromkeys((
            *session_recoveries, *session_upgrades,
            *(root for key, paths in index_recoveries.items() if key in {
                "thread_collaboration", "workspace_copy", "session_naming", "thread_reasoning_effort",
                "legacy_thread_deletion", "legacy_pending_delete_control",
                "v33_thread_deletion", "v33_pending_delete_control",
            } for root in paths),
            *current_history_upgrades["workspace_copy"], *current_history_upgrades["session_naming"],
            *current_history_upgrades["thread_reasoning_effort"],
        )))
        for key, plan in (
            ("session_sibling_order", preview_session_sibling_order),
            ("thread_reasoning_effort", preview_thread_reasoning_effort),
            ("thread_deletion", preview_thread_deletion),
            ("pending_delete_control", preview_pending_delete_controls),
        ):
            for root in changed_controls:
                journal = root / ".bkyd" / history_journals[key]
                if journal.exists() or plan(root) is None:
                    continue
                report = migrate_session_history(root, include_naming_rollouts=False, **{key: True})
                if report is not None:
                    index_reports[key].append(report)
                    current_history_upgrades[key].append(root)
    for key, migrations in index_reports.items():
        planned = current_history_upgrades.get(key, [])
        if (preview and planned) or migrations:
            reports[key] = {
                "state": "migration_required" if preview else "completed",
                "workspaces": [str(root) for root in (*index_recoveries[key], *planned)],
                "migrations": migrations,
            }
    return reports
