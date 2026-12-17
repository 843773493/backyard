"""配置载体共用的只读打开方式与有界投影。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from app.core.sqlite_state import Migration, SQLiteStateDatabase, sqlite_file_uri

_SECTIONS = ("sources", "source_journal", "source_fanout", "source_owner", "active", "pending", "apply_journals", "events")


def inspect_config_database(
    path: Path, project: Callable[[sqlite3.Connection], dict[str, object]], *,
    migrations: tuple[Migration, ...] | None = None,
    recognize: Callable[[sqlite3.Connection], bool] | None = None,
) -> dict[str, object]:
    resolved = path.expanduser().resolve()
    result: dict[str, object] = {
        "path": str(resolved), "available": resolved.is_file(), "read_only": True,
        "schema_version": None, "tables": [], "conflicts": [],
        **{section: [] for section in _SECTIONS},
    }
    if not resolved.exists():
        return {**result, "format_status": "missing"}

    stage = "sqlite_open"
    try:
        # 停机且已 checkpoint 的库无需创建 WAL 辅助文件。已有 WAL 时必须读取其中的已提交页。
        mode = "?mode=ro" if resolved.with_name(resolved.name + "-wal").exists() else "?mode=ro&immutable=1"
        with closing(sqlite3.connect(sqlite_file_uri(resolved) + mode, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")
            stage = "sqlite_schema_version"
            tables = sorted(row[0] for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'"))
            result["tables"] = tables
            if migrations is not None:
                current = SQLiteStateDatabase.read_registered_schema_version(connection, path=resolved, target=len(migrations))
                result["schema_version"] = current if "schema_migrations" in tables else None
                stage = "sqlite_structure"
                SQLiteStateDatabase.require_migrated_tables(connection, current, path=resolved, migrations=migrations)
                if current < len(migrations):
                    return {**result, "format_status": "upgrade_required"}
            elif recognize is not None and not recognize(connection):
                return {**result, "format_status": "unknown_format", "error": "stage=sqlite_schema_version, 共享配置来源格式未知"}
            stage = "sqlite_projection"
            result.update(project(connection))
            result["conflicts"] = _conflicts(result)
            return {**result, "format_status": "supported"}
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as error:
        status = {"sqlite_open": "unreadable", "sqlite_schema_version": "unknown_format",
                  "sqlite_structure": "invalid_structure", "sqlite_projection": "invalid_structure"}[stage]
        label = f"stage={stage}, error={type(error).__name__}"
        if sqlite_name := getattr(error, "sqlite_errorname", None):
            label += f", sqlite_errorname={sqlite_name}"
        return {**result, "format_status": status, "error": label}


def config_diagnostic_rows(
    connection: sqlite3.Connection, table: str, fields: str, *, order_by: str | None = None,
) -> list[dict[str, object]]:
    """字段由载体 owner 明确选取，缺列由 SQLite 直接报告。"""
    selected = ", ".join(f'source."{name}"' for name in fields.split())
    order = f' ORDER BY source."{order_by}" DESC' if order_by is not None else ""
    rows = []
    for row in connection.execute(f'SELECT {selected} FROM "{table}" AS source{order} LIMIT 100'):
        item = dict(row)
        if "secret_bindings_json" in item:
            value = item.pop("secret_bindings_json")
            bindings = json.loads(value) if isinstance(value, str) else {}
            if not isinstance(bindings, dict) or not all(isinstance(binding, dict) for binding in bindings.values()):
                raise TypeError("配置密钥绑定结构无效")
            item["secret_bindings"] = {
                path: {key: binding[key] for key in ("secret_ref", "secret_version", "binding_digest") if key in binding}
                for path, binding in bindings.items()
            }
        if "fencing_token" in item:
            token = item.pop("fencing_token")
            item["fencing_token_digest"] = None if token is None else hashlib.sha256(token.encode()).hexdigest()
        rows.append(item)
    return rows


def config_source_projection(connection: sqlite3.Connection, *, include_fanout: bool) -> dict[str, object]:
    projection = {
        "source_owner": config_diagnostic_rows(connection, "config_source_owner", "source_key next_generation"),
        "source_journal": config_diagnostic_rows(connection, "config_source_journal",
            "source_key source_generation source_event_id uri presence layer_revision layer_digest previous_digest origin fanout_id created_at",
            order_by="source_generation"),
    }
    if include_fanout:
        projection["source_fanout"] = config_diagnostic_rows(connection, "config_source_fanout",
            "source_key source_generation workspace_id status layer_revision layer_digest result error updated_at", order_by="updated_at")
    return projection


def config_state_projection(
    connection: sqlite3.Connection, *, include_fanout: bool, pending_fields: str = "",
) -> dict[str, object]:
    return {
        **config_source_projection(connection, include_fanout=include_fanout),
        "sources": config_diagnostic_rows(connection, "config_source_layers",
            "config_key uri presence config_version layer_revision layer_digest source_generation previous_digest updated_at", order_by="updated_at"),
        "active": config_diagnostic_rows(connection, "config_active_snapshot",
            "config_domain active_revision candidate_id source_generation layer_revisions_json layer_digests_json effective_digest "
            "secret_bindings_json schema_version promoted_generation promoted_apply_id promoted_at state last_error", order_by="promoted_at"),
        "pending": config_diagnostic_rows(connection, "config_pending_candidate",
            "config_domain candidate_id idempotency_key pending_revision candidate_digest effective_digest secret_bindings_json "
            "target_generation fencing_token state last_error created_at last_attempt_id last_apply_id base_active_revision source_generation "
            + pending_fields, order_by="created_at"),
        "apply_journals": config_diagnostic_rows(connection, "config_apply_journal",
            "config_domain apply_id candidate_id attempt_id owner base_active_revision pending_revision registry_revision state last_error "
            "created_at updated_at", order_by="updated_at"),
        "events": config_diagnostic_rows(connection, "config_events",
            "event_seq event_id config_domain candidate_id attempt_id apply_id idempotency_key commit_revision active_revision pending_revision "
            "source result changed_paths_json applied_paths_json deferred_paths_json error occurred_at", order_by="event_seq"),
    }


def _conflicts(state: dict[str, object]) -> list[dict[str, object]]:
    results = []
    for category in ("pending", "active", "apply_journals", "events"):
        rows = state[category]
        assert isinstance(rows, list)
        for row in rows:
            if (row.get("state") in {"conflict", "recovery_required", "failed"}
                or row.get("result") in {"conflict", "recovery_required", "apply_failed", "restart_failed"}):
                results.append({"category": category,
                    **{key: row.get(key) for key in ("candidate_id", "attempt_id", "apply_id", "state", "result")},
                    "error": row.get("last_error", row.get("error"))})
    return results
