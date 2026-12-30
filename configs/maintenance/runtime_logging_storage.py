"""日志跨域迁移的 SQLite 正文转换；不创建运行时 store 或改写历史事件。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from functools import partial
from pathlib import Path

from app.core.config_sources import config_revision
from app.core.sqlite_state import utc_now_text
from app.gateway.config.connection_ids import (
    _CONNECTION_ID_RECORD_VERSION,
    _normalize_connection_ids,
)
from app.gateway.config.source_edit import GatewaySourceEditMixin
from app.services.infrastructure.config.recovery import recover_stopped_config_applies
from app.services.infrastructure.config.source_owner import shared_workspace_source_key
from app.services.infrastructure.config.state import (
    build_snapshot_secret_binding_summary,
)
from configs.maintenance.runtime_logging_migration import (
    TARGET_CONFIG_VERSIONS,
    ConfigDomain,
    LoggingMigrationInput,
    RuntimeLoggingMigrationPlan,
    read_connection_identity,
    without_retired_defaults,
)
from configs.migrations.gateway.v5_jsonc_to_v6_jsonc import (
    # backyard.migrations:gateway.config:5:6
    # backyard.plan:runtime-config
    # backyard.artifact:jsonc
    migrate_v5_jsonc_to_v6_jsonc,
)
from configs.migrations.gateway.v5_sqlite_to_v6_sqlite import (
    # backyard.migrations:gateway.config:5:6
    # backyard.plan:runtime-config
    # backyard.artifact:sqlite-snapshot
    prepare_v6_snapshot,
)
from configs.migrations.gateway.v6_jsonc_to_v6_jsonc import (
    _FROZEN_0_0_65_SKILL_DEFAULT,
)
from configs.migrations.gateway.v6_jsonc_to_v6_jsonc import (
    migrate_v6_jsonc_to_v6_jsonc as migrate_gateway_v6_jsonc,
)
from configs.migrations.gateway.v6_sqlite_to_v6_sqlite import (
    migrate_gateway_v6_baseline,
    migrate_gateway_v6_snapshot_payload,
)
from configs.migrations.workspace.v3_jsonc_to_v4_jsonc import (
    # backyard.migrations:workspace.config:3:4
    # backyard.plan:runtime-config
    # backyard.artifact:jsonc
    migrate_v3_jsonc_to_v4_jsonc,
)
from configs.migrations.workspace.v3_sqlite_to_v4_sqlite import (
    # backyard.migrations:workspace.config:3:4
    # backyard.plan:runtime-config
    # backyard.artifact:sqlite-snapshot
    migrate_v3_sqlite_to_v4_sqlite,
)
from configs.migrations.workspace.v6_jsonc_to_v7_jsonc import (
    # backyard.migrations:workspace.config:6:7
    # backyard.plan:runtime-config
    # backyard.source:_CONFIG_0_0_76_SOURCE
    # backyard.artifact:jsonc
    migrate_v6_jsonc_to_v7_jsonc,
    transfer_bundled_skill_source,
)
from configs.migrations.workspace.v6_sqlite_to_v7_sqlite import (
    # backyard.migrations:workspace.config:6:7
    # backyard.plan:runtime-config
    # backyard.source:_CONFIG_0_0_76_SOURCE
    # backyard.artifact:sqlite-snapshot
    migrate_v6_sqlite_to_v7_sqlite,
)
from configs.migrations.workspace.v7_jsonc_to_v7_jsonc import without_legacy_team
from configs.migrations.workspace.v7_sqlite_to_v7_sqlite import (
    has_dev_request_log_snapshot,
    has_insiders_134_tool_defaults,
    has_insiders_memory_default,
    has_legacy_naming_snapshot,
    has_legacy_team_snapshot,
    migrate_v7_request_log_snapshot,
    migrate_v7_workspace_snapshot,
    verified_snapshot_revision,
)
from configs.runtime import require_current_workspace_config

_CONFIG_0_0_76_SOURCE = "4123da12d38cb71a96152622ae95b4a4d658b22d"

INSIDERS_134_CONFIG_SOURCE = "40433e39f1abc4cb3ed06db6f67bd27edc1ea329"

MUTABLE_TABLES = (
    "config_source_layers", "config_active_snapshot", "config_revision_meta",
    "config_pending_candidate", "config_apply_journal", "config_apply_claim", "gateway_restart_intent",
    "config_source_fanout",
)


def migrated_payload(
    payload: dict[str, object], domain: ConfigDomain, plan: RuntimeLoggingMigrationPlan,
    connection_entries: list[dict[str, object]] | None = None,
    *, source_key: str | None = None,
) -> dict[str, object]:
    if domain == "workspace":
        payload = without_legacy_team(payload, source=source_key or "Workspace 来源")
        if payload.get("config_version") == 6:
            assert plan.workspace_v7_defaults is not None
            payload = migrate_v6_jsonc_to_v7_jsonc(payload, defaults=plan.workspace_v7_defaults)
        elif payload.get("config_version") == 3:
            if source_key is None:
                raise ValueError("Workspace v3 来源缺少明确层身份")
            return migrate_v3_jsonc_to_v4_jsonc(payload, source_key=source_key)
        require_current_workspace_config(payload)
        if plan.transfer_legacy_skills and source_key in {"workspace.jsonc", "workspace_mutable_override"}:
            return transfer_bundled_skill_source(payload, groups=_FROZEN_0_0_65_SKILL_DEFAULT)
        return payload
    if domain == "gateway" and payload.get("config_version") == 6:
        result = migrate_gateway_v6_jsonc(
            payload, source=source_key or "Gateway 来源", transfer_legacy_skills=plan.transfer_legacy_skills,
            ssh_peers=plan.ssh_peers,
        )
        if plan.settings is not None:
            result = dict(result)
            settings = result.get("settings")
            if not isinstance(settings, dict):
                raise TypeError("Gateway v6 settings 必须是对象")
            settings = dict(settings)
            gateway = settings.get("gateway", {})
            if not isinstance(gateway, dict):
                raise TypeError("Gateway v6 settings.gateway 必须是对象")
            gateway = dict(gateway)
            logging = gateway.get("logging", {})
            if not isinstance(logging, dict):
                raise TypeError("Gateway v6 logging 必须是对象")
            gateway["logging"] = {**logging, "runtime": dict(plan.settings)}
            settings["gateway"] = gateway
            result["settings"] = settings
        return result
    result = without_retired_defaults(payload, domain, source=f"{domain} configuration")
    features = result.get("features")
    if isinstance(features, dict):
        features.pop("session_generators", None)
    if "workspaces" in result:
        entries = _normalize_connection_ids(
            result, state_store=None, previous_entries=connection_entries,
            explicit_migration=True,
        )
        if connection_entries is not None:
            connection_entries[:] = entries
    logging = result.setdefault("logging", {}) if plan.settings is not None else result.get("logging")
    if isinstance(logging, dict):
        if plan.settings is not None:
            logging["runtime"] = dict(plan.settings)
        runtime = logging.get("runtime")
        if isinstance(runtime, dict) and isinstance(runtime.get("level"), str):
            runtime["level"] = runtime["level"].strip().lower()
    result["config_version"] = 5
    if source_key is None:
        raise ValueError("Gateway 平面来源缺少明确层身份，保留原件")
    user_layer_present = plan.settings is not None or any(
        item.domain == "gateway" and item.kind == "file" and item.key == "gateway.jsonc"
        and item.payload is not None for item in plan.inputs
    )
    return migrate_v5_jsonc_to_v6_jsonc(
        result, source_key=source_key, user_layer_present=user_layer_present,
    )


def migrated_active_payload(
    payload: dict[str, object], domain: ConfigDomain, plan: RuntimeLoggingMigrationPlan, *,
    baseline: dict[str, object],
) -> dict[str, object]:
    if domain == "gateway":
        if payload.get("config_version") != 6:
            raise ValueError("Gateway 旧 active/pending 快照缺少可恢复的逐层来源文档，保留原件并阻断升级")
        if plan.settings is not None:
            raise ValueError("Gateway v6 active/pending 已冻结；日志取舍需重新生成来源快照，保留原件")
        return migrate_gateway_v6_snapshot_payload(
            payload, source="Gateway active/pending", baseline=baseline, transfer_legacy_skills=plan.transfer_legacy_skills,
            ssh_peers=plan.ssh_peers,
        )
    require_current_workspace_config(payload)
    return payload


def prepare_workspace_v7_snapshot(
    plan: RuntimeLoggingMigrationPlan, source_path: Path,
    payload: dict[str, object], baseline: dict[str, object], *,
    project_root: Path | None,
    file_digests: dict[str | None, str | None] | None = None,
) -> tuple[dict[str, object], dict[str, object], str]:
    assert plan.workspace_v7_defaults is not None
    user = next(item.path for item in plan.inputs if item.domain == "workspace" and item.kind == "file"
                and item.key == "workspace.jsonc")
    return migrate_v6_sqlite_to_v7_sqlite(
        payload, baseline, workspace_root=source_path.parents[2], user=user,
        defaults=plan.workspace_v7_defaults, project_root=project_root, file_digests=file_digests,
        bundled_groups=_FROZEN_0_0_65_SKILL_DEFAULT if plan.transfer_legacy_skills else None,
    )


# backyard.migrations:workspace.config:7:7
# backyard.plan:runtime-config
# backyard.artifact:sqlite-snapshot
# backyard.source:INSIDERS_134_CONFIG_SOURCE
def prepare_workspace_v7_maintenance_snapshot(
    plan: RuntimeLoggingMigrationPlan, source_path: Path,
    payload: dict[str, object], baseline: dict[str, object], expected_digest: str | None, *, project_root: Path | None,
    file_digests: dict[str | None, str | None] | None = None,
) -> tuple[dict[str, object], dict[str, object], str]:
    user = next(item.path for item in plan.inputs if item.domain == "workspace" and item.kind == "file"
                and item.key == "workspace.jsonc")
    if has_insiders_memory_default(baseline) and verified_snapshot_revision(
        payload, baseline, workspace_root=source_path.parents[2], user=user, project_root=project_root,
    ) != expected_digest:
        raise ValueError(f"Workspace 1.0.23 原快照摘要不一致，保留原件: {source_path}")
    convert = migrate_v7_request_log_snapshot if has_dev_request_log_snapshot(baseline) else migrate_v7_workspace_snapshot
    return convert(
        payload, baseline, workspace_root=source_path.parents[2], user=user, project_root=project_root,
        file_digests=file_digests or {},
    )


def configuration_rows(connection: sqlite3.Connection) -> dict[str, list[dict[str, object]]]:
    """CAS 覆盖整个配置账本，不能在迁移期间跨过新增的候选或 claim。"""
    connection.row_factory = sqlite3.Row
    tables = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND "
        "(name GLOB 'config_*' OR name IN ('gateway_config','gateway_restart_intent')) ORDER BY name"
    ).fetchall()
    return {
        str(table[0]): sorted(
            [dict(row) for row in connection.execute(f'SELECT * FROM "{table[0]}"')],
            key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False),
        )
        for table in tables
    }


def migrate_database(
    connection: sqlite3.Connection, *, domain: ConfigDomain,
    source_path: Path, plan: RuntimeLoggingMigrationPlan,
    file_digests: dict[str, tuple[str | None, str | None]],
    connection_entries: list[dict[str, object]] | None = None,
    project_root: Path | None = None,
    private_inputs: dict[tuple[str, str], LoggingMigrationInput] | None = None,
) -> None:
    connection.row_factory = sqlite3.Row
    source_files = {str(item.path): item for item in plan.inputs if item.kind == "file" and item.domain == domain}
    file_digests = {path: digests for path, digests in file_digests.items() if path in source_files}
    recover_stopped_config_applies(connection, domain)
    workspace_upgrade = domain == "workspace" and any(
        item.path == source_path and item.config_version == 3 for item in plan.inputs
    )
    workspace_v6_upgrade = domain == "workspace" and any(
        item.path == source_path and item.config_version == 6 for item in plan.inputs
    )
    # 私有输入先独立提交已核验的引用，启动流程重读计划后才转换内置策略。
    workspace_v7_maintenance = not private_inputs and domain == "workspace" and any(
        item.path == source_path and item.maintains_workspace_v7 for item in plan.inputs
    )
    if not private_inputs and domain == "workspace" and not (workspace_upgrade or workspace_v6_upgrade or workspace_v7_maintenance):
        return
    identity = read_connection_identity(connection) if domain == "gateway" else None
    if identity is not None and identity[0] != _CONNECTION_ID_RECORD_VERSION:
        # v3 的 entries 与稳定 ID 原样保留，只升级格式标记；不触碰其它 Gateway 记录。
        connection.execute(
            "UPDATE gateway_config SET config_version=? WHERE config_key='gateway_connection_ids'",
            (_CONNECTION_ID_RECORD_VERSION,),
        )
    selected = {item.key for item in plan.inputs if item.path == source_path and item.kind == "source_layer"}
    references: dict[str, tuple[dict[str, object], dict[str, object]]] = {}
    for row in connection.execute("SELECT * FROM config_source_layers ORDER BY config_key").fetchall():
        old = dict(row)
        key = str(old["config_key"])
        if key not in selected:
            continue
        payload = json.loads(str(old["payload_json"])) if old["payload_json"] is not None else None
        if private_inputs:
            if ("source_layer", key) not in private_inputs:
                continue
            changed = private_inputs["source_layer", key].payload
        else:
            changed = migrated_payload(payload, domain, plan, connection_entries, source_key=key) if payload is not None else None
        version = TARGET_CONFIG_VERSIONS[domain]
        if changed == payload and old["config_version"] == version:
            continue
        digest = config_revision(changed) if changed is not None else None
        filenames = {"gateway_mutable_override": "gateway.jsonc", "gateway_local_mutable_override": "gateway_local.jsonc",
                     "workspace_mutable_override": "workspace.jsonc", "workspace_local_mutable_override": "workspace_local.jsonc",
                     "workspace_root_mutable_override": "workspace.jsonc"}
        filename = filenames.get(key)
        for file, (before, after) in file_digests.items():
            source = source_files[file]
            if key == "workspace_root_mutable_override":
                if (source.key != key or source.path.parent / "state/workspace.sqlite" != source_path):
                    continue
            elif source.key != (filename or key):
                continue
            if before == old["layer_digest"] and before is not None:
                digest = after
                break
        if private_inputs:
            digest = private_inputs["source_layer", key].digest
        revision = int(old["layer_revision"]) + 1
        shared_workspace_source = (
            workspace_v6_upgrade and key != "workspace_root_mutable_override"
            or workspace_v7_maintenance and shared_workspace_source_key(key) is not None
        )
        # 共享来源下一代由原观察 owner 在看到新文件时分配。
        generation = int(old["source_generation"]) + (not shared_workspace_source)
        connection.execute(
            "UPDATE config_source_layers SET config_version=?, payload_json=?, layer_revision=?, "
            "layer_digest=?, source_generation=?, previous_digest=?, previous_payload_json=?, updated_at=? WHERE config_key=?",
            (version, _dump(changed) if changed is not None else None, revision, digest, generation, old["layer_digest"], old["payload_json"], utc_now_text(), key),
        )
        references[key] = (old, {"layer_revision": revision, "layer_digest": digest, "source_generation": generation})
    if workspace_upgrade:
        migrate_v3_sqlite_to_v4_sqlite(connection, source_path=source_path, plan=plan, project_root=project_root)
        return
    convert_workspace_snapshot = None
    if workspace_v6_upgrade:
        convert_workspace_snapshot = partial(
            prepare_workspace_v7_snapshot, plan, source_path, project_root=project_root,
            file_digests={before: after for before, after in file_digests.values() if before is not None},
        )
    convert_v7_snapshot = partial(
        prepare_workspace_v7_maintenance_snapshot, plan, source_path, project_root=project_root,
        file_digests={before: after for before, after in file_digests.values() if before is not None},
    ) if workspace_v7_maintenance else None
    row = connection.execute(
        "SELECT * FROM config_active_snapshot WHERE config_domain=?", (domain,),
    ).fetchone()
    old_active_revision = int(row["active_revision"]) if row is not None else None
    if row is None:
        _migrate_pending(connection, domain, plan, references, file_digests,
                         old_active_revision, old_active_revision, project_root=project_root,
                         private_inputs=private_inputs, convert_workspace_snapshot=convert_workspace_snapshot,
                         convert_v7_snapshot=convert_v7_snapshot)
        return
    old = dict(row)
    payload = json.loads(str(old["payload_json"]))
    gateway_upgrade = domain == "gateway" and old["schema_version"] == 5
    retiring_gateway_fields = domain == "gateway" and any(
        item.path == source_path and item.kind == "active" and item.retires_gateway_fields for item in plan.inputs
    )
    if gateway_upgrade:
        active_input = next(item for item in plan.inputs if item.path == source_path and item.kind == "active")
        config = prepare_v6_snapshot(plan, item=active_input, project_root=project_root)
        baseline, _, revisions, digests = GatewaySourceEditMixin()._source_baseline(config)
        changed = config.payload
    else:
        baseline = json.loads(str(old["source_baseline_json"]))
        changed = (payload if convert_workspace_snapshot is not None and payload.get("config_version") == 6
                   else migrated_active_payload(payload, domain, plan, baseline=baseline))
        revisions = json.loads(str(old["layer_revisions_json"]))
        digests = json.loads(str(old["layer_digests_json"]))
    effective_digest = old["effective_digest"] if domain == "workspace" else config_revision(changed)
    converting_workspace = convert_workspace_snapshot is not None and payload.get("config_version") == 6
    converting_v7 = convert_v7_snapshot is not None and payload.get("config_version") == 7 and (
        has_dev_request_log_snapshot(baseline) or has_legacy_team_snapshot(payload, baseline)
        or has_legacy_naming_snapshot(payload, baseline) or has_insiders_memory_default(baseline)
        or has_insiders_134_tool_defaults(baseline)
    )
    projected = private_inputs.get(("active", domain)) if private_inputs else None
    if (projected is None and not converting_workspace and not converting_v7 and not retiring_gateway_fields and payload == changed and not references
            and old["schema_version"] == TARGET_CONFIG_VERSIONS[domain]
            and old["effective_digest"] == effective_digest):
        _migrate_pending(connection, domain, plan, references, file_digests,
                         old_active_revision, old_active_revision, project_root=project_root,
                         private_inputs=private_inputs, convert_workspace_snapshot=convert_workspace_snapshot,
                         convert_v7_snapshot=convert_v7_snapshot)
        return
    if projected:
        assert projected.payload is not None and projected.digest is not None
        changed, effective_digest = projected.payload, projected.digest
        _project_baseline(baseline, projected)
        digests.update({key: detail["layer_digest"] for key, detail in baseline.items() if isinstance(detail, dict)})
    for key, (prior, current) in references.items():
        bound = baseline.get(key)
        if isinstance(bound, dict) and (
            bound.get("layer_revision") == prior["layer_revision"]
            and bound.get("layer_digest") == (current if projected else prior)["layer_digest"]
        ):
            bound.update(current)
            revisions[key] = current["layer_revision"]
            digests[key] = current["layer_digest"]
    if convert_workspace_snapshot is not None and converting_workspace:
        changed, baseline, effective_digest = convert_workspace_snapshot(payload, baseline)
        digests.update({key: detail["layer_digest"] for key, detail in baseline.items() if isinstance(detail, dict)})
    if convert_v7_snapshot is not None and converting_v7:
        changed, baseline, effective_digest = convert_v7_snapshot(payload, baseline, old["effective_digest"])
        digests.update({key: detail["layer_digest"] for key, detail in baseline.items() if isinstance(detail, dict)})
    if retiring_gateway_fields:
        migrate_gateway_v6_baseline(
            baseline, project_root=project_root, file_digests=dict(file_digests.values()),
            transfer_legacy_skills=plan.transfer_legacy_skills, ssh_peers=plan.ssh_peers,
        )
        digests.update({key: detail["layer_digest"] for key, detail in baseline.items() if isinstance(detail, dict)})
    allocator = connection.execute(
        "SELECT next_revision FROM config_revision_meta WHERE config_domain=?", (domain,),
    ).fetchone()
    revision = max(int(old["active_revision"]) + 1, int(allocator[0]) if allocator else 1)
    connection.execute(
        "INSERT INTO config_revision_meta(config_domain,next_revision) VALUES (?,?) "
        "ON CONFLICT(config_domain) DO UPDATE SET next_revision=excluded.next_revision", (domain, revision + 1),
    )
    generations = [int(value["source_generation"]) for value in baseline.values()
                   if isinstance(value, dict) and value.get("source_generation") is not None]
    connection.execute(
        "UPDATE config_active_snapshot SET active_revision=?, payload_json=?, source_baseline_json=?, "
        "source_generation=?, layer_revisions_json=?, layer_digests_json=?, effective_digest=?, schema_version=?, secret_bindings_json=? "
        "WHERE config_domain=?",
        (revision, _dump(changed), _dump(baseline), max([int(old["source_generation"]), *generations]),
         _dump(revisions), _dump(digests), effective_digest, TARGET_CONFIG_VERSIONS[domain],
         _dump(build_snapshot_secret_binding_summary(changed, baseline)), domain),
    )
    _migrate_pending(connection, domain, plan, references, file_digests,
                     old_active_revision, revision, project_root=project_root,
                     convert_workspace_snapshot=convert_workspace_snapshot, convert_v7_snapshot=convert_v7_snapshot,
                     private_inputs=private_inputs, active_digest_change=(old["effective_digest"], effective_digest))


def _project_baseline(baseline: dict, item: LoggingMigrationInput) -> None:
    for key, detail in (item.source_baseline or {}).items():
        if isinstance(detail, dict):
            baseline[key].update(document=detail["document"], layer_digest=detail["layer_digest"])


def _migrate_pending(
    connection: sqlite3.Connection, domain: ConfigDomain, plan: RuntimeLoggingMigrationPlan,
    references: dict[str, tuple[dict[str, object], dict[str, object]]],
    file_digests: dict[str, tuple[str | None, str | None]],
    old_active_revision: int | None, active_revision: int | None,
    *, project_root: Path | None = None,
    convert_workspace_snapshot: Callable[
        [dict[str, object], dict[str, object]], tuple[dict[str, object], dict[str, object], str]
    ] | None = None,
    convert_v7_snapshot: Callable[
        [dict[str, object], dict[str, object], str], tuple[dict[str, object], dict[str, object], str]
    ] | None = None,
    active_digest_change: tuple[str, str] | None = None,
    private_inputs: dict[tuple[str, str], LoggingMigrationInput] | None = None,
) -> None:
    """待生效正文与 active 使用同一转换；不复用旧运行时的健康证明。"""
    for row in connection.execute(
        "SELECT * FROM config_pending_candidate WHERE config_domain=? "
        "AND state NOT IN ('active','rejected','discarded') ORDER BY pending_revision", (domain,),
    ).fetchall():
        original = json.loads(row["payload_json"])
        converting_workspace = convert_workspace_snapshot is not None and original.get("config_version") == 6
        if domain == "gateway" and original.get("config_version") == 5:
            item = next(item for item in plan.inputs if item.kind == "pending" and item.key == row["candidate_id"])
            config = prepare_v6_snapshot(plan, item=item, project_root=project_root)
            payload = config.payload
            baseline, _, _, _ = GatewaySourceEditMixin()._source_baseline(config)
        else:
            baseline = json.loads(row["source_baseline_json"])
            payload = original if converting_workspace else migrated_active_payload(original, domain, plan, baseline=baseline)
        digest = row["effective_digest"] if domain == "workspace" else config_revision(payload)
        for key, (prior, current) in references.items():
            bound = baseline.get(key)
            if isinstance(bound, dict) and bound.get("layer_revision") == prior["layer_revision"] and bound.get("layer_digest") == prior["layer_digest"]:
                bound.update(current)
        if private_inputs and (projected := private_inputs.get(("pending", row["candidate_id"]))):
            assert projected.payload is not None and projected.digest is not None
            payload, digest = projected.payload, projected.digest
            _project_baseline(baseline, projected)
        if convert_workspace_snapshot is not None and converting_workspace:
            payload, baseline, digest = convert_workspace_snapshot(original, baseline)
        converting_v7 = convert_v7_snapshot is not None and original.get("config_version") == 7 and (
            has_dev_request_log_snapshot(baseline) or has_legacy_team_snapshot(original, baseline)
            or has_legacy_naming_snapshot(original, baseline) or has_insiders_memory_default(baseline)
            or has_insiders_134_tool_defaults(baseline)
        )
        if convert_v7_snapshot is not None and converting_v7:
            payload, baseline, digest = convert_v7_snapshot(original, baseline, row["effective_digest"])
        if domain == "gateway" and original.get("config_version") == 6:
            migrate_gateway_v6_baseline(
                baseline, project_root=project_root, file_digests=dict(file_digests.values()),
                transfer_legacy_skills=plan.transfer_legacy_skills, ssh_peers=plan.ssh_peers,
            )
        source_edit = json.loads(row["source_edit_json"]) if row["source_edit_json"] is not None else None
        if source_edit is not None:
            old_file_digest = source_edit["file_digest"]
            old_base_digest = source_edit["base_layer_digest"]
            old_base_revision = source_edit["base_layer_revision"]
            target_revision = (old_base_revision or 0) + (old_base_digest != old_file_digest)
            for before, after in file_digests.values():
                if before is not None and source_edit.get("file_digest") == before:
                    source_edit["file_digest"] = after
                if before is not None and source_edit.get("base_file_digest") == before:
                    source_edit["base_file_digest"] = after
            if converting_workspace or converting_v7 or active_revision != old_active_revision or (
                domain == "gateway" and original.get("config_version") == 6
            ):
                source_reference = references.get(source_edit.get("source_key"))
                if source_reference is not None:
                    prior, current = source_reference
                    prior_layer = prior["layer_revision"], prior["layer_digest"]
                    if (target_revision, old_file_digest) == prior_layer and source_edit["file_digest"] == current["layer_digest"]:
                        # 导入已发生。重试继续绑定原候选，目标是迁移后的精确层版本。
                        source_edit["base_layer_revision"] = current["layer_revision"]
                        source_edit["base_layer_digest"] = current["layer_digest"]
                    elif (old_base_revision, old_base_digest) == prior_layer:
                        source_edit["base_layer_revision"] = current["layer_revision"]
                        source_edit["base_layer_digest"] = current["layer_digest"]
                if active_digest_change is not None and (
                    source_edit.get("expected_active_revision"), source_edit.get("expected_active_digest")
                ) == (old_active_revision, active_digest_change[0]):
                    source_edit["expected_active_revision"] = active_revision
                    source_edit["expected_active_digest"] = active_digest_change[1]
        base = active_revision if row["base_active_revision"] == old_active_revision else row["base_active_revision"]
        revision = row["pending_revision"]
        if active_revision is not None and revision <= active_revision:
            allocated = connection.execute("SELECT next_revision FROM config_revision_meta WHERE config_domain=?", (domain,)).fetchone()
            revision = max(active_revision + 1, allocated[0] if allocated else 1)
            connection.execute(
                "INSERT INTO config_revision_meta(config_domain,next_revision) VALUES (?,?) "
                "ON CONFLICT(config_domain) DO UPDATE SET next_revision=excluded.next_revision", (domain, revision + 1),
            )
        generations = [value["source_generation"] for value in baseline.values()
                       if isinstance(value, dict) and value.get("source_generation") is not None]
        connection.execute(
            "UPDATE config_pending_candidate SET payload_json=?,source_baseline_json=?,candidate_digest=?,"
            "effective_digest=?,base_active_revision=?,source_generation=?,source_edit_json=?,pending_revision=?,secret_bindings_json=? "
            "WHERE config_domain=? AND candidate_id=?",
            (_dump(payload), _dump(baseline), digest, digest, base, max([row["source_generation"] or 0, *generations]),
             _dump(source_edit) if source_edit is not None else None, revision,
             _dump(build_snapshot_secret_binding_summary(payload, baseline)), domain, row["candidate_id"]),
        )
        if domain == "gateway":
            connection.execute(
                "UPDATE gateway_restart_intent SET base_active_revision=?,health_proof_json=NULL WHERE candidate_id=? "
                "AND state NOT IN ('active','discarded')", (base, row["candidate_id"]),
            )


def replace_configuration_rows(connection: sqlite3.Connection, source: sqlite3.Connection) -> None:
    """替换可变配置表及单条连接身份；其它业务数据和不可变历史不受恢复影响。"""
    source.row_factory = sqlite3.Row
    if source.execute("SELECT 1 FROM sqlite_master WHERE name='gateway_config'").fetchone():
        identity = source.execute(
            "SELECT config_version,payload_json,updated_at FROM gateway_config WHERE config_key='gateway_connection_ids'"
        ).fetchone()
        if identity is not None:
            connection.execute(
                "INSERT INTO gateway_config(config_key,config_version,payload_json,updated_at) "
                "VALUES ('gateway_connection_ids',?,?,?) ON CONFLICT(config_key) DO UPDATE SET "
                "config_version=excluded.config_version,payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                tuple(identity),
            )
    for table in MUTABLE_TABLES:
        columns = list(source.execute(f'PRAGMA table_info("{table}")'))
        if not columns:
            continue
        names = [str(column[1]) for column in columns]
        primary = [str(column[1]) for column in columns if column[5]]
        rows = [dict(row) for row in source.execute(f'SELECT * FROM "{table}"')]
        current = [dict(row) for row in connection.execute(f'SELECT * FROM "{table}"')]
        for row in current:
            if not any(all(row[key] == target[key] for key in primary) for target in rows):
                connection.execute(
                    f'DELETE FROM "{table}" WHERE ' + " AND ".join(f'"{key}"=?' for key in primary),
                    tuple(row[key] for key in primary),
                )
        assignments = ",".join(f'"{name}"=excluded."{name}"' for name in names if name not in primary)
        sql = (f'INSERT INTO "{table}" (' + ",".join(f'"{name}"' for name in names)
               + ") VALUES (" + ",".join("?" for _ in names) + ") ON CONFLICT("
               + ",".join(f'"{key}"' for key in primary) + f") DO UPDATE SET {assignments}")
        connection.executemany(sql, [tuple(row[name] for name in names) for row in rows])


def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
