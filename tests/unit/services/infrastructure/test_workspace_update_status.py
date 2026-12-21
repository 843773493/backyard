"""工作区升级单元装配与只读预检测试。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from app.core.session_catalog_store import (
    SessionCatalogStore,
    catalog_database_path,
    preview_schema_version,
)
from app.services.infrastructure.update_status import build_workspace_update_registry


def _sessions_root(workspace_root: Path) -> Path:
    sessions_root = workspace_root / ".boxteam" / "sessions"
    sessions_root.mkdir(parents=True)
    return sessions_root


def test_registry_declares_workspace_and_catalog_units(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    registry = build_workspace_update_registry(
        workspace_root=workspace_root, sessions_root=_sessions_root(workspace_root),
    )
    statuses = {status.owner_id: status for status in registry.statuses()}
    assert set(statuses) == {"workspace_config", "workspace_state", "workspace_files", "compaction_policy", "resource_leases", "attachment_catalog", "session_catalog", "rollout_history_prune"}
    for owner_id, status in statuses.items():
        # 存储都不存在时没有待升级项，不能报成 pending；当前版本按目标版本投影。
        assert status.state == "current", owner_id
        if owner_id == "workspace_config":
            assert status.current == "settled"
        else:
            assert status.current == status.target
            assert status.target is not None and status.target.isdigit()
    assert statuses["session_catalog"].target == str(SessionCatalogStore.SCHEMA_VERSION)
    assert statuses["workspace_config"].state == "current"
    assert statuses["workspace_state"].blocked_by == ()


def test_catalog_preview_reads_user_version_without_creating(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    sessions_root = _sessions_root(workspace_root)
    database_path = catalog_database_path(sessions_root)
    database_path.parent.mkdir(parents=True)
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA user_version = 3")
    assert preview_schema_version(database_path) == 3
    status = {status.owner_id: status for status in build_workspace_update_registry(
        workspace_root=workspace_root, sessions_root=sessions_root,
    ).statuses()}["session_catalog"]
    assert status.state == "pending"
    assert status.current == "3"


def test_missing_catalog_database_is_not_created(tmp_path: Path) -> None:
    sessions_root = tmp_path / "workspace" / ".boxteam" / "sessions"
    sessions_root.mkdir(parents=True)
    database_path = catalog_database_path(sessions_root)
    assert preview_schema_version(database_path) is None
    assert not database_path.exists()
    assert not database_path.parent.exists()


def test_unsettled_config_migration_blocks_schema_units(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    (workspace_root / ".boxteam").mkdir(parents=True)
    sessions_root = _sessions_root(workspace_root)
    config_path = workspace_root / ".boxteam" / "workspace.jsonc"
    config_path.write_text("{}", encoding="utf-8")
    journal = workspace_root / ".boxteam" / "runtime-logging-migrations" / "journal.json"
    journal.parent.mkdir(parents=True)
    journal.write_text(json.dumps({"state": "applying", "action": "migrate-runtime-config"}), encoding="utf-8")
    config_path.with_name(f".{config_path.name}.runtime-logging-migration.json").write_text(
        json.dumps({"journal": str(journal)}), encoding="utf-8")
    statuses = {status.owner_id: status for status in build_workspace_update_registry(
        workspace_root=workspace_root, sessions_root=sessions_root, config_paths=(config_path,),
    ).statuses()}
    assert statuses["workspace_config"].state == "pending"
    assert statuses["workspace_state"].blocked_by == ("workspace_config",)
    assert statuses["session_catalog"].blocked_by == ("workspace_config",)
    assert statuses["rollout_history_prune"].blocked_by == ("workspace_config",)

def test_workspace_files_preview_reports_pending_without_writing(tmp_path: Path) -> None:
    from app.services.infrastructure.workspace_files.store import (
        WORKSPACE_FILES_SCHEMA_VERSION,
    )
    from app.services.infrastructure.workspace_files.store import (
        preview_schema_version as preview_workspace_files,
    )

    workspace_root = tmp_path / "workspace"
    (workspace_root / ".boxteam" / "navigation").mkdir(parents=True)
    database_path = workspace_root / ".boxteam" / "navigation" / "workspace-files.sqlite"
    with sqlite3.connect(database_path) as connection:
        connection.execute(f"PRAGMA user_version = {WORKSPACE_FILES_SCHEMA_VERSION - 1}")
    assert preview_workspace_files(workspace_root) == WORKSPACE_FILES_SCHEMA_VERSION - 1
    status = {status.owner_id: status for status in build_workspace_update_registry(
        workspace_root=workspace_root, sessions_root=_sessions_root(workspace_root),
    ).statuses()}["workspace_files"]
    assert status.state == "pending"
    assert status.current == str(WORKSPACE_FILES_SCHEMA_VERSION - 1)
    assert status.target == str(WORKSPACE_FILES_SCHEMA_VERSION)

def test_compaction_policy_preview_reports_pending_without_creating(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    (workspace_root / ".boxteam" / "state").mkdir(parents=True)
    database_path = workspace_root / ".boxteam" / "state" / "compaction-policy.sqlite"
    sqlite3.connect(database_path).close()  # 空库：账本无版本
    status = {status.owner_id: status for status in build_workspace_update_registry(
        workspace_root=workspace_root, sessions_root=_sessions_root(workspace_root),
    ).statuses()}["compaction_policy"]
    assert status.state == "pending"
    assert status.current == "0"


def test_resource_ledger_preview_reports_legacy_json(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    (workspace_root / ".boxteam").mkdir(parents=True)
    (workspace_root / ".boxteam" / "resources.json").write_text('{"records": [], "leases": []}', encoding="utf-8")
    status = {status.owner_id: status for status in build_workspace_update_registry(
        workspace_root=workspace_root, sessions_root=workspace_root / ".boxteam" / "sessions",
    ).statuses()}["resource_leases"]
    assert status.state == "pending"
    assert status.current == "legacy"

def test_attachment_catalog_preview_reports_pending_without_writing(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    (workspace_root / ".boxteam" / "attachments").mkdir(parents=True)
    database_path = workspace_root / ".boxteam" / "attachments" / "catalog.sqlite"
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA user_version = 4")
    status = {status.owner_id: status for status in build_workspace_update_registry(
        workspace_root=workspace_root, sessions_root=_sessions_root(workspace_root),
    ).statuses()}["attachment_catalog"]
    assert status.state == "pending"
    assert status.current == "4"
    assert status.target == "5"
