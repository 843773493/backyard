"""从已停写的共享配置来源库准备 URI 结构候选，原库留作备份。"""

from __future__ import annotations

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.filesystem import fsync_directory, fsync_file
from app.core.sqlite_state import _execute_migration_sql, load_sql, sqlite_file_uri

_ASSETS = "app.services.infrastructure.config"
_LEGACY_COLUMNS = (
    "source_key", "source_generation", "source_event_id", "source_path", "presence",
    "layer_revision", "layer_digest", "previous_digest", "origin", "fanout_id", "created_at",
)


def _validate_source(connection: sqlite3.Connection) -> None:
    if tuple(row[1] for row in connection.execute("PRAGMA table_info(config_source_journal)")) != _LEGACY_COLUMNS:
        raise ValueError("共享配置来源库结构不是已知 source_path 格式，保留原件")
    if connection.execute("SELECT 1 FROM config_source_fanout WHERE status IN ('pending','applying') LIMIT 1").fetchone():
        raise RuntimeError("旧共享配置投递尚未结算，须先由原 owner 处理")


def prepare_source_owner_uri(source: Path, destination: Path) -> None:
    source = source.resolve(strict=True)
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"共享配置来源候选已存在，拒绝覆盖: {destination}")
    with (
        closing(sqlite3.connect(sqlite_file_uri(source) + "?mode=rw", uri=True, timeout=0)) as original,
        closing(sqlite3.connect(sqlite_file_uri(source) + "?mode=ro", uri=True, timeout=0)) as reader,
        TemporaryDirectory(dir=destination.parent) as staging,
    ):
        # 新旧 workspace 使用同一个 SQLite 写入边界，复制期间不能再提交来源调整。
        original.execute("BEGIN IMMEDIATE")
        _validate_source(original)
        candidate = Path(staging) / "workspace-source.sqlite"
        candidate.touch(mode=0o600)
        with closing(sqlite3.connect(candidate)) as converted, converted:
            reader.backup(converted)
            converted.execute("BEGIN IMMEDIATE")
            _execute_migration_sql(converted, load_sql(_ASSETS, "migrations/source_owner_uri_migration.sql"))
            _execute_migration_sql(converted, load_sql(_ASSETS, "migrations/source_owner.sql"))
            if (converted.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                    or converted.execute("PRAGMA foreign_key_check").fetchone() is not None):
                raise ValueError("共享配置来源候选完整性校验失败，保留原件")
        fsync_file(candidate)
        os.link(candidate, destination)
        fsync_directory(destination.parent)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--destination", type=Path)
    mode.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    if args.preview:
        with closing(sqlite3.connect(sqlite_file_uri(args.source) + "?mode=ro", uri=True)) as connection:
            connection.execute("BEGIN")
            _validate_source(connection)
        print("共享配置来源库可转换；实际转换前停止使用同一 Home 的所有 Workspace 服务。")
    else:
        prepare_source_owner_uri(args.source, args.destination)
