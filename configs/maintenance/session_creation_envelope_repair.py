"""一次性修复：移除旧开发构建冻结在创建 journal 里的 ``generation_origin`` 字段。

会话生成动作已下线，当前创建意图字段闭集不再接受 ``generation_origin``；旧构建
（0.0.63/0.0.64）写入的冻结记录会让启动校验判定 envelope 损坏并拒绝打开 catalog。
修复只处理已冻结记录：先核验原 canonical JSON 与原 preimage，再移除该字段、重算
preimage，用产品校验器复核后按 key 更新；写库前备份整库并写 journal，重复执行无
副作用，也不改动当前结构或其它表。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.session_catalog_store import (
    SessionCatalogStore,
    catalog_database_path,
    preview_schema_version,
)
from app.core.session_catalog_store.creation_envelope import (
    compute_session_creation_preimage_hash,
    validate_session_creation_envelope,
)
from app.core.session_catalog_store.creation_record_rows import (
    session_creation_record_from_row,
)
from app.core.sqlite_state import sqlite_file_uri

LEGACY_FIELD = "generation_origin"
JOURNAL_NAME = ".session-creation-envelope-repair.json"


def _catalog_path(workspace_root: Path) -> Path:
    return catalog_database_path(workspace_root / ".boxteam/sessions")


def _canonical(metadata: dict[str, Any]) -> str:
    return json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _preimage(record: Any, metadata: dict[str, Any], request_intent: Any) -> str:
    return compute_session_creation_preimage_hash(
        workspace_id=record.workspace_id,
        parent_node_id=record.parent_node_id,
        title=record.display_name,
        title_source=record.title_source,
        purpose=record.purpose,
        graph_binding=record.graph_binding,
        session_metadata=metadata,
        request_intent=request_intent,
    )


def _write_journal(journal: Path, *, repaired: int, database: Path, backup: Path | None) -> None:
    journal.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "state": "completed",
        "repaired": repaired,
        "database": str(database),
        "backup": None if backup is None else str(backup),
        "completed_at": datetime.now(UTC).isoformat(),
    }
    journal.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def preview_legacy_creation_records(workspace_root: Path) -> int | None:
    """只读统计仍带旧字段的冻结记录；库不存在或结构未到当前版本时返回 None。"""
    database = _catalog_path(workspace_root)
    if not database.exists() or preview_schema_version(database) != SessionCatalogStore.SCHEMA_VERSION:
        return None
    with closing(sqlite3.connect(sqlite_file_uri(database) + "?mode=ro", uri=True)) as connection:
        return sum(
            1
            for (metadata_json,) in connection.execute(
                "SELECT session_metadata_json FROM session_creation_records"
            )
            if LEGACY_FIELD in json.loads(metadata_json)
        )


def repair_legacy_creation_records(*, workspace_root: Path) -> dict[str, object]:
    """移除旧字段并重算 preimage；任何核验不一致都保留原件并显式失败。"""
    database = _catalog_path(workspace_root)
    journal = workspace_root / ".boxteam" / JOURNAL_NAME
    if not database.exists():
        _write_journal(journal, repaired=0, database=database, backup=None)
        return {"state": "completed", "repaired": 0}
    if preview_schema_version(database) != SessionCatalogStore.SCHEMA_VERSION:
        raise ValueError(f"catalog 结构版本不是当前版本，拒绝修复 envelope: {database}")
    updates: list[tuple[str, str, str]] = []
    backup: Path | None = None
    with closing(sqlite3.connect(sqlite_file_uri(database), uri=True, isolation_level=None)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        for row in connection.execute("SELECT * FROM session_creation_records").fetchall():
            record = session_creation_record_from_row(row)
            metadata = json.loads(record.session_metadata_json)
            if LEGACY_FIELD not in metadata:
                continue
            request_intent = (
                json.loads(record.request_intent_json)
                if record.request_intent_json is not None
                else None
            )
            if _canonical(metadata) != record.session_metadata_json:
                raise ValueError(f"原 metadata 不是 canonical JSON，保留原件: {record.session_creation_idempotency_key}")
            if _preimage(record, metadata, request_intent) != record.preimage_hash:
                raise ValueError(f"原 preimage 与 envelope 不一致，保留原件: {record.session_creation_idempotency_key}")
            stripped = {key: value for key, value in metadata.items() if key != LEGACY_FIELD}
            stripped_json = _canonical(stripped)
            stripped_hash = _preimage(record, stripped, request_intent)
            validate_session_creation_envelope(
                replace(record, session_metadata_json=stripped_json, preimage_hash=stripped_hash)
            )
            updates.append((stripped_json, stripped_hash, record.session_creation_idempotency_key))
        if updates:
            # 先落 WAL 再备份，备份文件本身即可独立恢复。
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            backup = database.with_name(
                f"{database.name}.before-{LEGACY_FIELD}-{datetime.now(UTC):%Y%m%dT%H%M%S}"
            )
            shutil.copy2(database, backup)
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.executemany(
                    "UPDATE session_creation_records SET session_metadata_json = ?, preimage_hash = ? "
                    "WHERE session_creation_idempotency_key = ?",
                    updates,
                )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
    _write_journal(journal, repaired=len(updates), database=database, backup=backup)
    return {
        "state": "completed",
        "repaired": len(updates),
        "backup": None if backup is None else str(backup),
    }
