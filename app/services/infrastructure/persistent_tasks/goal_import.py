"""goal.json 的显式一次性导入；生产读写不再访问旧文件。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

from app.core.atomic_fs import atomic_write_bytes, fsync_directory, native_io_path
from app.core.session_catalog_components import build_session_catalog_components
from app.core.session_catalog_resolver import (
    SessionCatalogPathResolver,
    SessionCatalogSessionProjection,
)
from app.core.session_catalog_store import SessionCreationRecord
from app.core.sqlite_state import sqlite_file_uri
from app.core.workspace_identity import read_workspace_id
from app.schemas.internal_v2.goal import SessionGoalStateDTO
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore

from .store import PersistentTaskStore


def _goal_candidates(
    paths: SessionCatalogPathResolver,
) -> Iterator[tuple[str, str, Path, SessionCreationRecord | None]]:
    for node in paths.list_nodes(kind="session"):
        if isinstance(node, SessionCatalogSessionProjection) and node.state == "active":
            directory = paths.sessions_root / node.storage_relative_path
            path = native_io_path(directory / "goal.json")
            if path.exists() or path.is_symlink():
                yield node.node_id, node.main_thread_id, native_io_path(paths.resolve_session_node(node.node_id) / "goal.json"), None
    for record in paths.catalog_store.list_preparing_creation_records(workspace_id=paths.workspace_id, purpose="context_fork"):
        # record 可能先于物理准备提交；没有旧文件的记录仍交给原 creation owner 恢复。
        locations = (paths.sessions_root / ".staging" / record.session_id,
                     paths.catalog_store.resolve_session_locator(record.storage_relative_locator))
        if any((directory / "goal.json").exists() or (directory / "goal.json").is_symlink() for directory in locations):
            yield record.session_id, record.main_thread_id, native_io_path(paths.resolve_prepared_session_node(record) / "goal.json"), record


def require_current_goals(paths: SessionCatalogPathResolver) -> None:
    legacy = next(_goal_candidates(paths), None)
    if legacy is not None:
        raise RuntimeError(
            f"会话 {legacy[0]} 有旧 Goal 数据，原件保持不变。停写后使用 "
            "uv run python -m app.services.infrastructure.persistent_tasks.goal_import "
            "--workspace <工作区> 显式导入。"
        )


def _read_legacy_goals(
    paths: SessionCatalogPathResolver,
) -> Iterator[tuple[SessionGoalStateDTO, Path, bytes, SessionCreationRecord | None]]:
    for session_id, thread_id, path, creation in _goal_candidates(paths):
        if path.is_symlink():
            raise RuntimeError(f"Goal 迁移拒绝符号链接: session_id={session_id}")
        try:
            payload = path.read_bytes()
        except FileNotFoundError:
            continue
        raw = json.loads(payload)
        if raw.get("session_id") != session_id:
            raise RuntimeError(f"Goal 旧文件 Session 归属冲突: session_id={session_id}")
        goal = SessionGoalStateDTO.model_validate({**raw, "thread_id": thread_id})
        archive = path.with_name("goal.json.migrated.bak")
        if archive.is_symlink() or archive.exists() and archive.read_bytes() != payload:
            raise RuntimeError(f"Goal 旧文件与已备份指纹冲突: session_id={session_id}")
        yield goal, path, payload, creation


def import_legacy_goals(store: PersistentTaskStore) -> int:
    candidates = list(_read_legacy_goals(store._goal_paths()))
    with closing(store._store.connection()) as connection:
        _check_candidates(connection, store.workspace_id, candidates)
    for goal, path, payload, creation in candidates:
        archive = path.with_name("goal.json.migrated.bak")
        if not archive.exists():
            atomic_write_bytes(archive, payload)
        store.goal_import(goal, hashlib.sha256(payload).hexdigest(), creation=creation)
        # SQL 事实和指纹先提交；删除失败可重试，不能重新覆盖已编辑/清除的 Goal。
        if path.is_symlink() or path.read_bytes() != payload:
            raise RuntimeError(f"Goal 旧文件在迁移期间变化，拒绝删除: session_id={goal.session_id}")
        path.unlink()
        fsync_directory(path.parent)
    return len(candidates)


def _check_candidates(
    connection: sqlite3.Connection,
    workspace_id: str,
    candidates: list[tuple[SessionGoalStateDTO, Path, bytes, SessionCreationRecord | None]],
) -> None:
    connection.execute("BEGIN")
    goal_ids: set[str] = set()
    for goal, _, payload, _ in candidates:
        if goal.goal_id in goal_ids:
            raise RuntimeError(f"不同旧文件使用相同 Goal 身份: goal_id={goal.goal_id}")
        goal_ids.add(goal.goal_id)
        PersistentTaskStore.check_goal_import(connection, workspace_id, goal, hashlib.sha256(payload).hexdigest())


def preview_legacy_goals(paths: SessionCatalogPathResolver, state_path: Path) -> int:
    candidates = list(_read_legacy_goals(paths))
    with closing(sqlite3.connect(sqlite_file_uri(state_path) + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        _check_candidates(connection, paths.workspace_id, candidates)
    return len(candidates)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    workspace = args.workspace.resolve(strict=True)
    root = workspace / ".boxteam"
    state_path = root / "state/workspace.sqlite"
    if not (root / "navigation/session-catalog.sqlite").is_file() or not state_path.is_file():
        raise ValueError("Goal 导入需要已存在的会话目录和 Workspace 状态库")
    workspace_id = read_workspace_id(workspace)
    if args.preview:
        with closing(build_session_catalog_components(root / "sessions", workspace_id, read_only=True)) as catalog:
            print(json.dumps({"state": "preview", "goals": preview_legacy_goals(catalog.resolver, state_path)}))
    else:
        with (WorkspaceStateStore(workspace_root=workspace, require_current=True) as state,
              closing(build_session_catalog_components(root / "sessions", workspace_id, read_only=True)) as catalog):
            store = PersistentTaskStore(state, workspace_id=workspace_id, paths=catalog.resolver)
            print(json.dumps({"state": "completed", "goals": import_legacy_goals(store)}))
