"""显式迁移用户授权的 dev 模型方案来源，复用配置维护的备份与发布。"""

import argparse
import json
import sqlite3
from collections.abc import Callable
from contextlib import ExitStack, closing
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

import portalocker

from app.core.config_sources import parse_stable_config_file, read_stable_config_file
from app.core.identifier import validate_thread_id
from app.core.session_catalog_store.migrations.v12_sqlite_to_v13_sqlite import (
    # boxteam.migrations:session.catalog.sqlite:12:13
    # boxteam.plan:model-plans
    # boxteam.source:_SOURCE_COMMIT
    upgrade_catalog_v12,
)
from app.core.session_catalog_store.validators import validate_session_storage_identity
from app.core.session_control_store.migrations.v21_sqlite_to_v22_sqlite import (
    # boxteam.migrations:session.control.sqlite:21:22
    # boxteam.plan:model-plans
    # boxteam.source:_SOURCE_COMMIT
    upgrade_control_v21,
)
from app.core.workspace_identity import read_workspace_id
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.rollout_context.storage.migrations.v35_sqlite_to_v36_sqlite import (
    upgrade_rollout_v35,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ROLLOUT_SCHEMA_VERSION,
)
from configs.installer import atomic_write
from configs.maintenance.runtime_logging_commit import (
    MigrationAsset,
    _backup_database,
    _connection,
    _database_digest,
    _digest,
    _json_bytes,
    _lock_databases,
    _publish,
)
from configs.maintenance.session_history import _checkpoint, _readonly
from configs.maintenance.startup import _registry
from configs.migrations.workspace.v4_jsonc_to_v5_jsonc import (
    # boxteam.migrations:workspace.config:4:5
    # boxteam.plan:model-plans
    # boxteam.source:_SOURCE_COMMIT
    # boxteam.artifact:jsonc
    migrate_workspace_document,
)
from configs.migrations.workspace.v4_sqlite_to_v5_sqlite import (
    document_bytes,
    # boxteam.migrations:workspace.config:4:5
    # boxteam.plan:model-plans
    # boxteam.source:_SOURCE_COMMIT
    # boxteam.artifact:sqlite-snapshot
    upgrade_workspace_snapshot,
)
from configs.runtime import read_jsonc_object, validate_config_document_payload

_SOURCE_COMMIT = "436395bfd48c5558ea8acdd14d7cfdeb11292f69"
# 候选顺序和身份来自固定 v4 来源，当前开发模板可独立调整。
_SOURCE_DEFAULT_PLAN = {
    "name": "通用方案",
    "primary": {"provider_id": "primary", "model_id": "default"},
    "fallbacks": [
        {"provider_id": "backup_1", "model_id": "default"},
        {"provider_id": "backup_2", "model_id": "default"},
        {"provider_id": "backup_3", "model_id": "default"},
        {"provider_id": "backup_4", "model_id": "default"},
        {"provider_id": "newapi_deepseek", "model_id": "default"},
        {"provider_id": "DeepSeek-V4.1-Flash", "model_id": "default"},
    ],
}
ROLLOUT_MIGRATIONS: Annotated[
    dict[tuple[int, int], Callable[..., None]],
    "boxteam.migrations:rollout.schema",
    "boxteam.plan:model-plans", "boxteam.source:_SOURCE_COMMIT",
] = {
    (35, 36): upgrade_rollout_v35,
}


def _upgrade_rollout(
    connection: sqlite3.Connection, *, jsonl_path: Path, session_id: str, thread_id: str, primary: dict,
) -> None:
    row = connection.execute("SELECT schema_version FROM database_meta WHERE singleton_id=1").fetchone()
    if row is None:
        raise ValueError(f"rollout 缺少 schema 版本: {jsonl_path}")
    source = row[0]
    upgrade = ROLLOUT_MIGRATIONS.get((source, ROLLOUT_SCHEMA_VERSION))
    if upgrade is None:
        raise ValueError(f"模型方案维护未登记 rollout {source}→{ROLLOUT_SCHEMA_VERSION} 转换: {jsonl_path}")
    upgrade(connection, jsonl_path=jsonl_path, session_id=session_id, thread_id=thread_id, primary=primary)


def _require_settled_source_fanout(connection: sqlite3.Connection) -> None:
    # 已失败的回执属于历史；只有尚可投递的代次阻止切换。
    if connection.execute("SELECT 1 FROM config_source_fanout WHERE status IN ('pending','applying')").fetchone():
        raise ValueError("共享配置投递尚未结算，须先由原运行时处理")


def _history(root: Path, primary: dict) -> list[tuple[Path, Callable[[sqlite3.Connection], None]]]:
    box = root / ".boxteam"
    catalog = box / "navigation/session-catalog.sqlite"
    if not catalog.exists():
        return []
    workspace_id = read_workspace_id(root)
    assets = [(catalog, partial(upgrade_catalog_v12, primary=primary))]
    with closing(_readonly(catalog)) as connection:
        for session_id, thread_id, created, locator, owner in connection.execute(
            "SELECT node_id,main_thread_id,created_at,storage_relative_locator,workspace_id FROM nodes WHERE kind='session'"
        ):
            validate_session_storage_identity(session_id, datetime.fromisoformat(created), locator)
            node = box / locator
            if owner != workspace_id or not node.is_dir() or node.resolve() != node:
                raise ValueError(f"会话定位与登记来源不符: {node}")
            control = node / "session-control.sqlite"
            assets.append((control, upgrade_control_v21))
            with closing(_readonly(control)) as state:
                threads = [row[0] for row in state.execute("SELECT thread_id FROM thread_catalog")]
            if thread_id not in threads:
                raise ValueError(f"catalog 主 Thread 未登记: {session_id}")
            for actual_thread in threads:
                validate_thread_id(actual_thread)
                index = node / "threads" / actual_thread / "rollout/index.sqlite"
                if index.exists():
                    if index.resolve() != index:
                        raise ValueError(f"Thread 索引路径被替换: {index}")
                    assets.append((index, partial(_upgrade_rollout, jsonl_path=index.with_name("rollout.jsonl"),
                                                  session_id=session_id, thread_id=actual_thread, primary=primary)))
    return assets


def _prepare(home: Path, project: Path, workspaces: list[Path], backup: Path, *, preview: bool) -> list[MigrationAsset]:
    inline = project / "configs/workspace_inline.jsonc"
    schema_file = project / "configs/workspace_schema.jsonc"
    schema = read_jsonc_object(schema_file)
    default = _SOURCE_DEFAULT_PLAN
    user = home / "config/workspace.jsonc"
    local = home / "config/workspace_local.jsonc"
    files = [user, local, *(root / ".boxteam/workspace.jsonc" for root in workspaces)]
    assets: list[MigrationAsset] = []
    frozen: dict[Path, tuple[bytes, bytes]] = {}
    backup.mkdir(mode=0o700, parents=True, exist_ok=False)

    def record(path: Path, before: Path, after: Path, kind: Literal["file", "database"],
               before_digest: str | None, after_digest: str | None) -> None:
        assets.append({"path": str(path), "before": str(before), "after": str(after), "kind": kind,
                       "before_digest": before_digest, "after_digest": after_digest})

    for path in files:
        source = read_stable_config_file(path)
        old = parse_stable_config_file(source)
        if old is None or source.raw_bytes is None:
            raise FileNotFoundError(f"dev 配置来源不存在: {path}")
        payload = migrate_workspace_document(old, default)
        validate_config_document_payload(payload, schema=schema)
        frozen[path] = (source.raw_bytes, document_bytes(payload))
    installed_schema = home / "config/workspace_schema.jsonc"
    frozen[installed_schema] = (installed_schema.read_bytes(), schema_file.read_bytes())
    for path, (original, content) in frozen.items():
        before, after = backup / f"{len(assets)}.before", backup / f"{len(assets)}.after"
        atomic_write(before, original, 0o600)
        atomic_write(after, content, 0o600)
        record(path, before, after, "file", _digest(before), _digest(after))

    for root in workspaces:
        if (root / ".boxteam/settings/session_defaults.json").exists():
            raise ValueError(f"此 dev 来源未登记 SessionDefaults 转换，保留原件: {root}")
        read_workspace_id(root)
        service = ConfigService(config_path=user, workspace_root=root, inline_config_path=inline)
        service._schema = schema
        documents = {service._source_uri_for_path(path): json.loads(frozen[path][1])
                     for path in (user, local, root / ".boxteam/workspace.jsonc")}
        documents[service._source_uri_for_path(inline)] = read_jsonc_object(inline)
        graph = service._build_source_graph(source_documents=documents)
        for agent in graph.resolve_scope().settings["workspace"]["agents"].values():
            if agent.get("model_plan_id") != "default":
                raise ValueError(f"dev 配置的 Agent 指向未登记迁移方案: {root}")
        service._llm_resolution.list_models(graph)

        path = root / ".boxteam/state/workspace.sqlite"
        before, after = backup / f"{len(assets)}.before.sqlite", backup / f"{len(assets)}.after.sqlite"
        _backup_database(path, before)
        atomic_write(after, before.read_bytes(), 0o600)
        with closing(_connection(before)) as original, closing(_connection(after)) as candidate:
            candidate.execute("BEGIN IMMEDIATE")
            upgrade_workspace_snapshot(candidate, service, default)
            candidate.commit()
            record(path, before, after, "database", _database_digest(original), _database_digest(candidate))

        for path, convert in _history(root, default["primary"]):
            before, after = backup / f"{len(assets)}.before.sqlite", backup / f"{len(assets)}.after.sqlite"
            if preview:
                _backup_database(path, before)
            else:
                _checkpoint(path)
                atomic_write(before, path.read_bytes(), 0o600)
            atomic_write(after, before.read_bytes(), 0o600)
            with closing(sqlite3.connect(after)) as candidate:
                convert(candidate)
            record(path, before, after, "file", _digest(before), _digest(after))
    return assets


def migrate(home: Path, project: Path, *, preview: Path | None = None, restore: bool = False) -> dict:
    home, project = home.resolve(), project.resolve()
    config = home / "config"
    gateway_root = home / "state/gateway"
    journal_path = config / ".model-plans-migration.json"
    def registered_workspaces() -> list[Path]:
        registry = _registry(gateway_root)
        if registry is None:
            raise ValueError("找不到 dev Gateway 的工作区登记")
        return sorted({Path(item["root_path"]).resolve() for item in registry["targets"]
                       if item.get("connection_kind") == "local"})

    if preview:
        if journal_path.exists():
            raise ValueError("已有迁移 journal，请沿原计划继续或恢复")
        workspaces = registered_workspaces()
        with closing(_readonly(config / "workspace-source.sqlite")) as shared:
            _require_settled_source_fanout(shared)
        assets = _prepare(home, project, workspaces, preview, preview=True)
        return {"state": "preview", "assets": len(assets), "workspaces": len(workspaces)}
    with ExitStack() as stack:
        lock = stack.enter_context((config / ".model-plans-migration.lock").open("a+b"))
        portalocker.lock(lock, portalocker.LOCK_EX | portalocker.LOCK_NB)
        stack.callback(portalocker.unlock, lock)
        journal = json.loads(journal_path.read_bytes()) if journal_path.exists() else None
        if journal is not None and journal["source_commit"] != _SOURCE_COMMIT:
            raise ValueError("模型方案迁移 journal 来源不匹配")
        if journal is not None and journal["state"] == "completed" and not restore:
            return {"state": "completed", "backup_root": journal["backup_root"]}
        if journal is None and restore or journal is not None and journal["state"] == "restored":
            raise ValueError("没有待恢复的迁移，已回退数据不会自动重新转换")
        if journal is None:
            workspaces = registered_workspaces()
            paths = [gateway_root / "gateway.sqlite", *(root / ".boxteam/state/workspace.sqlite" for root in workspaces)]
        else:
            paths = [Path(path) for path in journal["databases"]]
        connections = _lock_databases(paths, stack)
        shared = stack.enter_context(closing(_connection(config / "workspace-source.sqlite")))
        shared.execute("BEGIN IMMEDIATE")
        backup = config / "model-plans-migrations" / uuid4().hex
        if journal is None:
            if registered_workspaces() != workspaces:
                raise ValueError("取得 owner 锁前工作区登记已变化，须重新预检")
            _require_settled_source_fanout(shared)
            assets = _prepare(home, project, workspaces, backup, preview=False)
            journal = {"state": "prepared", "workspaces": [str(root) for root in workspaces],
                       "source_commit": _SOURCE_COMMIT, "assets": assets, "backup_root": str(backup),
                       "project_root": str(project),
                       "settings": None, "guards": [str(path) for path in paths], "databases": [str(path) for path in paths],
                       "format_notice": "配置原字节和完整 SQLite 已备份，rollout JSONL 与日志保留原位。"}
            atomic_write(journal_path, _json_bytes(journal), 0o600)
        else:
            for asset in journal["assets"]:
                path = Path(asset["path"])
                if asset["kind"] == "file" and path.suffix == ".sqlite":
                    _checkpoint(path)
        _publish(journal_path, journal, connections, restore=restore or journal["state"] == "restoring")
    return {"state": journal["state"], "backup_root": journal["backup_root"], "assets": len(journal["assets"])}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--project", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", type=Path)
    mode.add_argument("--restore", action="store_true")
    args = parser.parse_args()
    print(json.dumps(migrate(args.home, args.project, preview=args.preview, restore=args.restore), ensure_ascii=False))
