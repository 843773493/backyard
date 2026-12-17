from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

import portalocker

from app.core.filesystem import native_io_path
from app.core.session_lifecycle_gate import OperationHolderGate
from app.core.sqlite_state import backup_sqlite_for_upgrade, load_sql

if TYPE_CHECKING:
    from app.services.infrastructure.workspace_files.store import WorkspaceFileStore

logger = logging.getLogger(__name__)


def migrate(store: WorkspaceFileStore, workspace: Path, index_assets: tuple[str, ...]) -> None:
    # TODO：0.0.43 工作区使用 v4；该来源退出受支持升级范围后移除此步骤。
    holder = OperationHolderGate(workspace / ".boxteam/sessions", namespace="workspace_files")
    path = native_io_path(holder.lock_for(store.workspace_id).path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    try:
        with portalocker.Lock(path, mode="r+b", timeout=0), store.transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 5:
                return
            if version != 4:
                raise RuntimeError(f"文件导航库来源版本已改变，原库保留: workspace_id={store.workspace_id}, version={version}")
            store._require_layout("events")
            backup = backup_sqlite_for_upgrade(store.path, version)
            db.execute(load_sql(__package__, "v4_sqlite_to_v5_sqlite.sql"))
            for asset in index_assets:
                db.execute(load_sql(__package__, asset))
            if tuple(row[0] for row in db.execute("PRAGMA integrity_check")) != ("ok",):
                logger.error("文件导航库升级校验失败，原件备份: %s", backup)
                raise RuntimeError(f"文件导航库升级校验失败: workspace_id={store.workspace_id}")
            db.execute("PRAGMA user_version=5")
    except portalocker.AlreadyLocked as error:
        raise RuntimeError("文件导航库 v4 仍由旧运行实例持有，须先停止原实例再升级") from error
