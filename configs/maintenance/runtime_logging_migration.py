"""显式日志迁移的只读计划；不通过运行时 loader 初始化或改变配置状态。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, cast

from backyard_plugin_sdk.logging_contract import (
    RuntimeLogContract,
    load_runtime_log_contract,
)

from app.core.config_sources import (
    StableConfigFile,
    config_revision,
    parse_stable_config_file,
    read_stable_config_file,
)
from app.gateway.config.connection_ids import _CONNECTION_ID_RECORD_VERSION
from app.gateway.credentials import FederationCredentialStore
from app.services.infrastructure.config.recovery import plan_stopped_config_recovery
from app.services.infrastructure.config.source_owner import WorkspaceSourceOwner
from app.services.infrastructure.config.state import CONFIG_LIFECYCLE_STATES
from configs import GATEWAY_CONFIG_VERSION, WORKSPACE_CONFIG_VERSION
from configs.migrations.gateway.v6_jsonc_to_v6_jsonc import (
    _FROZEN_0_0_65_SKILL_DEFAULT,
    RETIRED_GATEWAY_V6_PATHS,
    _gateway_nodes,
    _skill_groups,
    has_legacy_federation,
    has_retired_gateway_v6_fields,
)
from configs.migrations.workspace.v7_jsonc_to_v7_jsonc import (
    legacy_team_nodes,
    # backyard.migrations:workspace.config:7:7
    # backyard.plan:runtime-config
    # backyard.source:_CONFIG_0_0_83_SOURCE
    # backyard.artifact:jsonc
    retain_removed_inline_models,
    without_legacy_team,
)
from configs.migrations.workspace.v7_sqlite_to_v7_sqlite import (
    DEV_CONFIG_SOURCE,
    has_dev_request_log_snapshot,
    has_insiders_134_tool_defaults,
    has_insiders_memory_default,
    has_legacy_naming_snapshot,
    has_legacy_team_snapshot,
    legacy_naming_nodes,
)

ConfigDomain = Literal["gateway", "workspace"]
TARGET_CONFIG_VERSIONS = {"gateway": GATEWAY_CONFIG_VERSION, "workspace": WORKSPACE_CONFIG_VERSION}
_SOURCE_KEYS: dict[ConfigDomain, tuple[str, ...]] = {
    "gateway": ("gateway_mutable_override", "gateway_local_mutable_override"),
    "workspace": (
        "workspace_mutable_override", "workspace_local_mutable_override",
        "workspace_root_mutable_override",
    ),
}


def require_preserved_values(before: object, after: object, path: str = "") -> None:
    """转换校验只报告字段位置，不能将凭据或配置原值写进诊断。"""
    if isinstance(before, dict) and isinstance(after, dict):
        for key, value in before.items():
            if key not in after:
                raise ValueError(f"配置转换丢失字段，保留原件: {path}/{key}")
            require_preserved_values(value, after[key], f"{path}/{key}")
    elif before != after:
        raise ValueError(f"配置转换改变原值，保留原件: {path}")


@dataclass(frozen=True, slots=True)
class LoggingMigrationInput:
    domain: ConfigDomain
    path: Path
    kind: Literal["file", "source_layer", "active", "pending", "connection_identity"]
    key: str
    payload: dict[str, object] | None
    digest: str | None
    revision: int | None = None
    source_config_version: int | None = None
    source_baseline: dict[str, object] | None = None

    @property
    def identity(self) -> str:
        return f"{self.path}#{self.kind}:{self.key}"

    @property
    def config_version(self) -> object:
        if self.source_config_version is not None:
            return self.source_config_version
        return self.payload.get("config_version", 1) if self.payload is not None else None

    @property
    def target_version(self) -> int:
        return _CONNECTION_ID_RECORD_VERSION if self.kind == "connection_identity" else TARGET_CONFIG_VERSIONS[self.domain]

    def gateway_v6_contents(self) -> Iterator[tuple[dict[str, object], bool]]:
        if self.domain != "gateway" or self.config_version != 6:
            return
        if self.payload is not None:
            yield self.payload, self.kind in {"file", "source_layer"}
        for detail in (self.source_baseline or {}).values():
            if isinstance(detail, dict) and isinstance(document := detail.get("document"), dict):
                yield document, True

    @property
    def retires_gateway_fields(self) -> bool:
        return any(has_retired_gateway_v6_fields(payload, document=document)
                   for payload, document in self.gateway_v6_contents())

    @property
    def upgrades_dev_request_logs(self) -> bool:
        return (self.domain == "workspace" and self.kind in ("active", "pending")
                and self.config_version == 7 and has_dev_request_log_snapshot(self.source_baseline or {}))

    @property
    def retires_workspace_team(self) -> bool:
        return self.domain == "workspace" and self.payload is not None and has_legacy_team_snapshot(
            self.payload, self.source_baseline or {},
        )

    @property
    def retires_workspace_naming(self) -> bool:
        return (
            self.domain == "workspace" and self.kind in {"active", "pending"} and self.config_version == 7
            and self.payload is not None and has_legacy_naming_snapshot(self.payload, self.source_baseline or {})
        )

    @property
    def retires_memory_default(self) -> bool:
        return (self.domain == "workspace" and self.kind in {"active", "pending"} and self.config_version == 7
                and has_insiders_memory_default(self.source_baseline or {}))

    @property
    def maintains_workspace_v7(self) -> bool:
        return (self.upgrades_dev_request_logs or self.retires_workspace_team
                or self.retires_workspace_naming or self.retires_memory_default
                or (self.domain == "workspace" and self.kind in {"active", "pending"} and self.config_version == 7
                    and has_insiders_134_tool_defaults(self.source_baseline or {})))

    def settings(self, contract: RuntimeLogContract) -> dict[str, str | bool]:
        payload = self.payload or {}
        validate_retired_defaults(payload, self.domain, source=self.identity)
        if self.domain == "workspace":
            if self.kind in {"file", "source_layer"} and legacy_naming_nodes(payload):
                raise ValueError(f"Workspace 不再支持 llm.tasks.session_naming；请移除该声明，原件已保留: {self.identity}")
            if isinstance(workspace_logging := payload.get("logging"), dict) and "runtime" in workspace_logging:
                raise ValueError(f"Workspace 不能包含 Gateway logging 配置: {self.identity}")
            value = payload.get("logger", {})
        else:
            if self.config_version == 6 and self.kind in {"file", "source_layer"}:
                node = payload.get("settings", {})
                if not isinstance(node, dict):
                    raise TypeError(f"Gateway settings 必须是对象: {self.identity}")
                gateway = node.get("gateway", {})
                if not isinstance(gateway, dict):
                    raise TypeError(f"Gateway settings.gateway 必须是对象: {self.identity}")
                logging = gateway.get("logging", {})
            else:
                logging = payload.get("logging", {})
            if not isinstance(logging, dict):
                raise TypeError(f"logging 必须是对象: {self.identity}")
            value = logging.get("runtime", {})
        if not isinstance(value, dict) or set(value) - {"level", "pretty"}:
            raise ValueError(f"日志设置必须是仅含 level/pretty 的对象: {self.identity}")
        return _validated_settings(value, contract=contract, source=self.identity)


def validate_retired_defaults(payload: dict[str, object], domain: ConfigDomain, *, source: str) -> None:
    if domain == "gateway" and "ui" in payload:
        if payload.get("config_version", 1) >= 5:
            raise ValueError(f"当前 Gateway 配置不支持 ui；保留原件: {source}")
        if payload["ui"] != {"theme": {"default_theme_id": "warm", "custom_themes": []}}:
            raise ValueError(f"旧 Gateway 外观包含自定义值，需要用户决定；保留原件: {source}")
    runtime = payload.get("runtime")
    if (domain == "workspace" and isinstance(runtime, dict) and "auxiliary_services" in runtime
            and runtime["auxiliary_services"] != {
            "terminal_backend": {"url": "http://127.0.0.1:8012"},
            "browser_backend": {"url": "http://127.0.0.1:8015"},
            }):
        raise ValueError(f"已退役的辅助服务地址包含自定义值，需要用户决定；保留原件: {source}")


def without_retired_defaults(payload: dict[str, object], domain: ConfigDomain, *, source: str) -> dict[str, object]:
    """布局候选和最终发布共用退役规则，自定义值不能按默认值丢弃。"""
    validate_retired_defaults(payload, domain, source=source)
    result = deepcopy(payload)
    if domain == "gateway":
        result.pop("ui", None)
    elif isinstance(runtime := result.get("runtime"), dict):
        runtime.pop("auxiliary_services", None)
    return result


def _validated_settings(
    value: dict[str, object], *, contract: RuntimeLogContract, source: str,
) -> dict[str, str | bool]:
    settings: dict[str, str | bool] = {}
    if "level" in value:
        level = value["level"]
        if not isinstance(level, str) or level.strip().lower() not in contract.levels:
            raise ValueError(f"日志 level 非法: {source}")
        settings["level"] = level.strip().lower()
    if "pretty" in value:
        if not isinstance(value["pretty"], bool):
            raise TypeError(f"日志 pretty 必须是布尔值: {source}")
        settings["pretty"] = value["pretty"]
    return settings


@dataclass(frozen=True, slots=True)
class RuntimeLoggingMigrationPlan:
    inputs: tuple[LoggingMigrationInput, ...]
    settings: dict[str, str | bool] | None
    conflicts: tuple[dict[str, object], ...]
    unsettled: tuple[dict[str, str], ...]
    choices: dict[str, str | bool]
    contract: RuntimeLogContract
    databases: tuple[tuple[ConfigDomain, Path], ...] = ()
    recoveries: tuple[dict[str, str], ...] = ()
    workspace_v7_defaults: dict | None = None
    source_settlements: tuple[tuple[str, int, str], ...] = ()
    transfer_legacy_skills: bool = False
    retained_model_files: dict[Path, dict[str, object]] = field(default_factory=dict)
    ssh_peers: frozenset[str] = frozenset()

    @property
    def requires_upgrade(self) -> bool:
        return self.settings is not None or bool(self.retained_model_files) or any(
            (item.payload is not None or item.kind == "source_layer") and (
                item.config_version != item.target_version
                or item.retires_gateway_fields
                or item.maintains_workspace_v7
                or item.payload is not None and (
                    item.domain == "workspace" and "logger" in item.payload
                    or item.domain == "workspace" and isinstance(item.payload.get("runtime"), dict)
                    and "auxiliary_services" in item.payload["runtime"]
                    or item.domain == "gateway" and isinstance(item.payload.get("features"), dict)
                    and "session_generators" in item.payload["features"]
                )
            ) for item in self.inputs
        )

    @property
    def blockers(self) -> tuple[dict[str, str], ...]:
        # 当前格式的离线事务结算不改变共享来源，投递回执留给各 Workspace 处理。
        if self.requires_upgrade or not self.recoveries:
            return self.unsettled
        return tuple(item for item in self.unsettled if item["kind"] != "source_fanout")

    def report(self) -> dict[str, object]:
        # 只输出日志字段与来源身份，不能把模型密钥或完整业务配置带入预览。
        return {
            "validation_stage": "logging_preflight",
            "target_config_versions": dict(TARGET_CONFIG_VERSIONS),
            "retired_gateway_fields": ["/features/session_generators", "/ui/theme", *RETIRED_GATEWAY_V6_PATHS],
            "transfer_legacy_skills": self.transfer_legacy_skills,
            "retained_model_files": [str(path) for path in self.retained_model_files],
            "settings": self.settings,
            "preserve_gateway_layers": self.settings is None,
            "explicit_choices": self.choices,
            "conflicts": list(self.conflicts),
            "unsettled": list(self.unsettled),
            "recoveries": list(self.recoveries),
            "source_settlements": [
                {"source_key": key, "source_generation": generation, "workspace_id": workspace_id, "status": "superseded"}
                for key, generation, workspace_id in self.source_settlements
            ],
            "sources": [
                {
                    "source": item.identity, "domain": item.domain,
                    "presence": "present" if item.payload is not None else "absent",
                    "config_version": item.config_version,
                    "digest": item.digest, "revision": item.revision,
                    "legacy_logger": item.domain == "workspace" and "logger" in (item.payload or {}),
                    **({"request_log_retention_source": DEV_CONFIG_SOURCE} if item.upgrades_dev_request_logs else {}),
                    **({"retired_fields": ["/runtime/team/enabled"]} if item.retires_workspace_team else {}),
                    **({"retires_default_session_naming": True} if item.retires_workspace_naming else {}),
                    **({"retires_default_memory_confirmation": True} if item.retires_memory_default else {}),
                    "settings": item.settings(self.contract),
                }
                for item in self.inputs
            ],
            "format_notice": "写入阶段将格式化改动的 JSONC，并备份其原始字节；当前预览不写入。",
        }


def _json_payload(content: str, *, source: str) -> dict[str, object]:
    payload = json.loads(content)
    if not isinstance(payload, dict):
        raise TypeError(f"SQLite 配置正文必须是对象: {source}")
    return payload


def read_connection_identity(connection: sqlite3.Connection) -> tuple[int, dict[str, object]] | None:
    """离线读取可无损升级的身份账本；运行时仍只接受当前版本。"""
    row = connection.execute(
        "SELECT config_version,payload_json FROM gateway_config WHERE config_key='gateway_connection_ids'"
    ).fetchone()
    if row is None:
        return None
    version, content = row
    if version not in {3, _CONNECTION_ID_RECORD_VERSION}:
        raise ValueError(f"Gateway connection_id 账本版本不在离线迁移支持范围: {version}")
    payload = _json_payload(content, source="gateway_connection_ids")
    entries = payload.get("entries")
    if not isinstance(entries, list):
        raise TypeError("Gateway connection_id 账本 entries 必须是数组")
    identities: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise TypeError("Gateway connection_id 账本条目必须是对象")
        identity = entry.get("connection_id")
        if not isinstance(identity, str) or not identity or identity in identities:
            raise ValueError("Gateway connection_id 账本身份为空或重复，拒绝重新分配")
        if not isinstance(entry.get("fingerprint"), list):
            raise TypeError("Gateway connection_id 账本 fingerprint 必须是数组")
        identities.add(identity)
    migration = payload.get("migration")
    if migration is not None and (not isinstance(migration, dict) or "backup_path" in migration):
        raise ValueError("Gateway connection_id 账本含无法无损升级的迁移元数据，拒绝丢弃原备份路径")
    return version, payload


def _read_database(
    path: Path, domain: ConfigDomain,
) -> tuple[list[LoggingMigrationInput], list[dict[str, str]], list[dict[str, str]]]:
    if not path.exists():
        return [], [], []
    inputs: list[LoggingMigrationInput] = []
    unsettled: list[dict[str, str]] = []
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        connection.execute("BEGIN")
        for key, presence, content, revision, digest, version in connection.execute(
            "SELECT config_key, presence, payload_json, layer_revision, layer_digest, config_version FROM config_source_layers ORDER BY config_key"
        ):
            if key not in _SOURCE_KEYS[domain] and not key.startswith("source_"):
                continue
            if presence not in {"present", "absent"} or (presence == "present") != (content is not None):
                raise ValueError(f"SQLite 配置来源存在性与正文不一致: {path}#{key}")
            inputs.append(LoggingMigrationInput(
                domain, path, "source_layer", key,
                _json_payload(content, source=f"{path}#{key}") if content is not None else None,
                digest, revision, version,
            ))
        for content, revision, state, digest, version, baseline in connection.execute(
            "SELECT payload_json, active_revision, state, effective_digest, schema_version, source_baseline_json FROM config_active_snapshot WHERE config_domain = ?",
            (domain,),
        ):
            inputs.append(LoggingMigrationInput(
                domain, path, "active", domain,
                _json_payload(content, source=f"{path}#active"),
                digest, revision, version, source_baseline=json.loads(baseline),
            ))
            if state not in CONFIG_LIFECYCLE_STATES:
                raise ValueError(f"SQLite 配置 active 状态非法: {path}#{domain}")
            if state != "active":
                unsettled.append({"source": str(path), "kind": "active", "id": domain, "state": state})
        recovery = plan_stopped_config_recovery(connection, domain)
        discarded = {action["id"] for action in recovery.actions
                     if action["kind"] == "candidate" and action["state"] == "discarded"}
        for candidate_id, state, content, revision, digest, baseline, candidate_digest in connection.execute(
            "SELECT candidate_id, state, payload_json, pending_revision, effective_digest, source_baseline_json, candidate_digest "
            "FROM config_pending_candidate WHERE config_domain = ? ORDER BY candidate_id",
            (domain,),
        ):
            if state not in CONFIG_LIFECYCLE_STATES:
                raise ValueError(f"SQLite 配置候选状态非法: {path}#{candidate_id}")
            # 已被较新 active 替代的候选仅结算归档，原文不再作为待生效配置校验或转换。
            if state not in {"active", "rejected", "discarded"} and candidate_id not in discarded:
                item = LoggingMigrationInput(
                    domain, path, "pending", candidate_id,
                    _json_payload(content, source=f"{path}#pending:{candidate_id}"), digest, revision,
                    source_baseline=json.loads(baseline),
                )
                if candidate_digest != digest and item.retires_memory_default:
                    raise ValueError(f"Workspace 1.0.23 原快照摘要不一致，保留原件: {item.identity}")
                if not (item.upgrades_dev_request_logs and state in {"candidate_validated", "restart_required"}):
                    unsettled.append({"source": str(path), "kind": "candidate", "id": candidate_id, "state": state})
                inputs.append(item)
        for apply_id, state in connection.execute(
            "SELECT apply_id, state FROM config_apply_journal WHERE config_domain = ? ORDER BY apply_id",
            (domain,),
        ):
            if state not in {"applying", "committed", "failed", "recovery_required", "compensated"}:
                raise ValueError(f"SQLite 配置应用状态非法: {path}#{apply_id}")
            if state in {"applying", "recovery_required"}:
                unsettled.append({"source": str(path), "kind": "apply", "id": apply_id, "state": state})
        for apply_id in connection.execute(
            "SELECT apply_id FROM config_apply_claim WHERE config_domain = ?", (domain,),
        ):
            unsettled.append({"source": str(path), "kind": "claim", "id": apply_id[0], "state": "claimed"})
        recoveries = [{"source": str(path), **action} for action in recovery.actions]
        if not recovery.blockers:
            unsettled = []
        else:
            unsettled.extend({"source": str(path), **blocker} for blocker in recovery.blockers
                             if not any(item["kind"] == blocker["kind"] and item["id"] == blocker["id"] for item in unsettled))
        if domain == "gateway":
            identity = read_connection_identity(connection)
            if identity is not None:
                version, payload = identity
                inputs.append(LoggingMigrationInput(
                    domain, path, "connection_identity", "gateway_connection_ids",
                    payload, None, source_config_version=version,
                ))
                migration = payload.get("migration")
                if isinstance(migration, dict) and migration.get("state") == "planned":
                    unsettled.append({"source": str(path), "kind": "connection_id_migration", "id": "gateway_connection_ids", "state": "planned"})
    finally:
        connection.close()
    return inputs, unsettled, recoveries


def _read_shared_source_owner(
    path: Path, workspaces: tuple[Path, ...],
) -> tuple[list[dict[str, str]], tuple[tuple[str, int, str], ...]]:
    if not path.exists():
        return [], ()
    from app.core.workspace_identity import read_workspace_id, workspace_identity_path

    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        connection.execute("BEGIN")
        settlements: set[tuple[str, int, str]] = set()
        unsettled_workspaces = {row[0] for row in connection.execute(
            "SELECT DISTINCT workspace_id FROM config_source_fanout WHERE (status='applying' AND result='restart_required' OR status='failed' AND result='failed')"
        )}
        for root in workspaces if unsettled_workspaces else ():
            database = root / ".bkyd/state/workspace.sqlite"
            if not database.is_file() or not workspace_identity_path(root).is_file():
                continue
            workspace_id = read_workspace_id(root)
            if workspace_id not in unsettled_workspaces:
                continue
            with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as workspace:
                workspace.execute("BEGIN")
                if workspace.execute("SELECT 1 FROM config_apply_claim WHERE config_domain='workspace'").fetchone():
                    continue
                settlements.update(WorkspaceSourceOwner.plan_superseded_deliveries(connection, workspace, workspace_id))
        blockers = [
            {"source": str(path), "kind": "source_fanout", "id": f"{key}:{generation}:{workspace_id}", "state": state}
            for key, generation, workspace_id, state in connection.execute(
                "SELECT source_key,source_generation,workspace_id,status FROM config_source_fanout "
                "WHERE status NOT IN ('applied','superseded') ORDER BY source_key,source_generation,workspace_id"
            )
            if (key, generation, workspace_id) not in settlements
        ]
        return blockers, tuple(sorted(settlements))


def _transfers_gateway_skills(inputs: list[LoggingMigrationInput]) -> bool:
    """迁移 0.0.75 使用的显式两组配置；有歧义的层和 profile 留给用户决定。"""
    gateway_files = {item.key: item for item in inputs if item.kind == "file" and item.domain == "gateway"}
    legacy = _FROZEN_0_0_65_SKILL_DEFAULT
    if not any(
        item.config_version == 6 and _skill_groups((item.payload or {}).get("settings", {}).get("gateway", {})) == (True, legacy)
        for item in gateway_files.values()
    ):
        return False

    def check(document: dict, source: str) -> None:
        for gateway in _gateway_nodes(document):
            present, value = _skill_groups(gateway)
            if present and value != legacy:
                raise ValueError(f"旧 Gateway default_skill_groups 覆盖不一致，需要用户决定，保留原件: {source}")
        for profile in document.get("profiles", {}).values():
            if any(_skill_groups(gateway)[0] for gateway in _gateway_nodes(profile)):
                raise ValueError(f"旧 Gateway default_skill_groups 使用 profile，需要用户决定，保留原件: {source}")

    for item in inputs:
        if item.domain == "gateway" and item.config_version == 6 and item.payload is not None:
            if item.kind in {"file", "source_layer"}:
                check(item.payload, item.identity)
            else:
                if item.kind == "active" and _skill_groups(item.payload) != (True, legacy):
                    raise ValueError(f"旧 Gateway default_skill_groups 与 active 不一致，需要用户决定，保留原件: {item.identity}")
                for key, detail in (item.source_baseline or {}).items():
                    if isinstance(detail, dict) and detail.get("layer") != "inline" and isinstance(document := detail.get("document"), dict):
                        check(document, f"{item.identity}/{key}")
    user, local = (gateway_files[key].payload for key in ("gateway.jsonc", "gateway_local.jsonc"))
    if user is None or user.get("extends") != "builtin:gateway" or (
        local is not None and local.get("extends") != "user:gateway"
    ):
        raise ValueError("旧 Gateway default_skill_groups 的父链不明确，需要用户决定，保留原件")
    return True


def _workspace_dependencies(
    inputs: list[LoggingMigrationInput], *, home: Path, project_root: Path | None, defaults: dict | None,
    transfer_legacy_skills: bool,
) -> list[LoggingMigrationInput]:
    """按当前配置 owner 的显式引用解析依赖文件，不扫描工作区。"""
    from app.core.workspace_identity import read_workspace_id, workspace_identity_path
    from app.services.infrastructure.config_service import ConfigService
    from configs.inheritance.values import thaw
    from configs.installer import resolve_config_resource_source
    from configs.migrations.workspace.v6_jsonc_to_v7_jsonc import (
        migrate_v6_jsonc_to_v7_jsonc,
        require_preserved_team_rules,
        transfer_bundled_skill_source,
    )

    known = {item.path: item for item in inputs if item.domain == "workspace" and item.kind == "file"}
    user = home / "config/workspace.jsonc"
    local = home / "config/workspace_local.jsonc"
    inline = resolve_config_resource_source("workspace_inline.jsonc", project_root=project_root).resolve()
    schema = resolve_config_resource_source("workspace_schema.jsonc", project_root=project_root)
    found: dict[Path, LoggingMigrationInput] = {}

    def read(path: Path) -> StableConfigFile:
        snapshot = read_stable_config_file(path)
        planned = known.get(path) or found.get(path)
        document = planned.payload if planned is not None else parse_stable_config_file(snapshot)
        if document is None:
            return snapshot
        has_legacy_team = next(legacy_team_nodes(document), None) is not None
        if (defaults is not None or has_legacy_team) and path not in known and path != inline:
            found[path] = LoggingMigrationInput("workspace", path, "file", path.name, document, snapshot.digest)
        document = without_legacy_team(document, source=str(path))
        if defaults is not None and document.get("config_version") == 6:
            document = migrate_v6_jsonc_to_v7_jsonc(document, defaults=defaults)
        if transfer_legacy_skills and path == user:
            document = transfer_bundled_skill_source(document, groups=_FROZEN_0_0_65_SKILL_DEFAULT)
        # 解析器只读取转换后正文；发布仍使用 inputs 保存的原文件摘要。
        return StableConfigFile(path, "present", json.dumps(document).encode("utf-8"), None)

    for path, item in known.items():
        if item.payload is None or (path == user and known[local].payload is not None):
            continue
        if defaults is None and not isinstance(item.payload.get("extends"), str):
            continue
        root = path.parent.parent if item.key == "workspace_root_mutable_override" else None
        service = ConfigService(config_path=user, workspace_root=root, inline_config_path=inline)
        # 新挂载可有配置文件但尚无身份；只读预检使用当次解析的 scope ID。
        workspace_id = (read_workspace_id(root) if root is not None and workspace_identity_path(root).is_file()
                        else "00000000-0000-0000-0000-000000000000")
        graph = service._build_source_graph(
            entry=path, read_source=read, schema_path=schema, workspace_id=workspace_id,
        )
        scope = graph.resolve_scope()
        if defaults is not None:
            workspace = scope.settings["workspace"]
            if transfer_legacy_skills and thaw(workspace["resources"]["skill_sources"]["bundled_groups"]) != _FROZEN_0_0_65_SKILL_DEFAULT:
                raise ValueError(f"Workspace bundled_groups 未继承迁移值，需要用户决定，保留原件: {path}")
            service.prepare_workspace_connections(graph, workspace)
            service._resolve_source_declarations(graph, validate=False)
            if any((source_input := known.get(source) or found.get(source)) is not None and source_input.config_version == 6
                   for source in graph.source_locations.values()):
                require_preserved_team_rules(thaw(workspace))
        for uri, source in graph.source_locations.items():
            if source in found:
                found[source] = replace(found[source], key=graph.source_keys[uri])
    return list(found.values())


# TODO：停止支持该固定来源后移除这段离线维护。发行包无需分发旧模板。
_CONFIG_0_0_83_SOURCE = "05bf7059c5b0dcbae5c4351d874204f8896316fd"
_CONFIG_0_0_83_INLINE = "9d9a91d40dae6198a32601b437be22034bd9472b0f2a82084a5f9bfd5fcca843"
_CONFIG_0_0_83_FROZEN_INLINE = "14f18c3874aa02ef6008565857c83188b8509af8e8ff355347a7d2bc3819113c"
# 原团队开关维护已经执行时，内置层的摘要改用转换后文档的修订号。
_CONFIG_0_0_83_WITHOUT_TEAM = "46df31a07ae7facb77f21332603057d55444268ba9f0fc1ce548f6a534673370"


def _retained_workspace_model_files(
    inputs: list[LoggingMigrationInput], *, home: Path, project_root: Path | None,
) -> dict[Path, dict[str, object]]:
    recognized = {
        _CONFIG_0_0_83_INLINE: _CONFIG_0_0_83_FROZEN_INLINE,
        _CONFIG_0_0_83_WITHOUT_TEAM: _CONFIG_0_0_83_WITHOUT_TEAM,
    }
    old_scopes = [
        (item.path.parents[2], inline)
        for item in inputs if item.domain == "workspace" and item.kind == "active"
        and isinstance(inline := (item.source_baseline or {}).get("inline"), dict)
        and inline.get("layer_digest") in recognized
    ]
    if not old_scopes:
        return {}

    from app.core.workspace_identity import read_workspace_id
    from app.services.infrastructure.config.state import (
        restore_environment_secret_references,
    )
    from app.services.infrastructure.config_service import ConfigService
    from configs.installer import resolve_config_resource_source
    from configs.runtime import read_jsonc_object

    source = resolve_config_resource_source("workspace_inline.jsonc", project_root=project_root).resolve()
    current_document = read_jsonc_object(source)
    current = current_document["settings"]["workspace"]["llm"]
    live_profiles = set(current_document.get("profiles", {}))
    schema = resolve_config_resource_source("workspace_schema.jsonc", project_root=project_root)
    document_schema = read_jsonc_object(schema)
    known = {item.path: item for item in inputs if item.domain == "workspace" and item.kind == "file"}
    candidates: dict[Path, dict[str, object]] = {}

    def read(path: Path, *, migrated: bool = False) -> StableConfigFile:
        if path == source:
            return read_stable_config_file(path)
        item = known.get(path)
        if item is None:
            snapshot = read_stable_config_file(path)
            item = known[path] = LoggingMigrationInput(
                "workspace", path, "file", path.name, parse_stable_config_file(snapshot), snapshot.digest,
            )
        document = candidates.get(path, item.payload) if migrated else item.payload
        return StableConfigFile(path, "absent", None, None) if document is None else StableConfigFile(
            path, "present", json.dumps(without_legacy_team(document, source=str(path))).encode("utf-8"), None,
        )

    affected: list[ConfigService] = []
    for root, frozen in old_scopes:
        document = frozen.get("document")
        if not isinstance(document, dict) or config_revision(document) != recognized[frozen["layer_digest"]]:
            raise ValueError(f"Workspace 0.0.83 内置来源与冻结文档不符，保留原件: {root}")
        old = without_legacy_team(cast(dict, restore_environment_secret_references(document)), source=str(root))
        llm = old["settings"]["workspace"]["llm"]
        retired = {key: {name: value for name, value in llm[key].items() if name not in current[key]}
                   for key in ("providers", "model_plans")}
        if not any(retired.values()) and old["profiles"].keys() <= live_profiles:
            continue
        retired["profiles"] = old["profiles"]
        service = ConfigService(config_dir=home / "config", config_path=home / "config/workspace.jsonc",
                                workspace_root=root, inline_config_path=source)
        workspace_id = read_workspace_id(root)
        previous = service._build_source_graph(
            schema_path=schema, workspace_id=workspace_id, frozen_inline_uri=frozen["uri"],
            document_overrides={frozen["uri"]: old}, read_source=read,
        )
        chain = previous.resolve_scope().chain
        if all(node.location.path != source for node in chain):
            continue
        inherited: dict[str, set[str]] = {"providers": set(), "model_plans": set()}
        for node in chain:
            path = node.location.path
            if path == source or node.location.pointer:
                continue
            original = known[path].payload
            assert original is not None
            before = candidates.get(path, original)
            after = retain_removed_inline_models(before, retired=retired, inherited=inherited, schema=document_schema,
                                                inline_uri=frozen["uri"], live_profiles=live_profiles)
            if after != original:
                candidates[path] = after
            local_llm = cast(dict, after["settings"]).get("workspace", {}).get("llm", {})
            for key, seen in inherited.items():
                seen.update(local_llm.get(key, {}))
        affected.append(service)

    for service in affected:
        service._schema = document_schema
        candidate = service._build_candidate_snapshot(
            import_sources=False, frozen_files={path: read(path, migrated=True) for path in known},
        )
        graph = candidate.graph
        for uri, path in graph.source_locations.items():
            if path != source and path not in known:
                snapshot = graph.dependencies[path]
                known[path] = LoggingMigrationInput("workspace", path, "file", graph.source_keys[uri],
                                                    parse_stable_config_file(snapshot), snapshot.digest)
    if candidates:
        # CAS 与既有事务一起保护实际参与父链解析的来源，也覆盖显式引用文件。
        existing = {item.path for item in inputs if item.kind == "file"}
        inputs.extend(item for path, item in known.items() if path not in existing)
    return candidates


def preview_runtime_logging_migration(
    *, backyard_home: Path, workspaces: tuple[Path, ...] = (),
    level: str | None = None, pretty: bool | None = None,
    project_root: Path | None = None, gateway_sqlite_path: Path | None = None,
    planned_files: Mapping[Path, bytes] | None = None,
) -> RuntimeLoggingMigrationPlan:
    """读取显式输入；不扫描工作区、不打开可写 store、不改变 active/pending。"""
    contract = load_runtime_log_contract()
    choices = _validated_settings(
        {**({"level": level} if level is not None else {}), **({"pretty": pretty} if pretty is not None else {})},
        contract=contract, source="迁移命令显式选择",
    )
    home = backyard_home.expanduser().resolve()
    workspaces = tuple(dict.fromkeys(path.expanduser().resolve() for path in workspaces))
    files: list[tuple[ConfigDomain, Path]] = [
        ("gateway", home / "config/gateway.jsonc"),
        ("gateway", home / "config/gateway_local.jsonc"),
        ("workspace", home / "config/workspace.jsonc"),
        ("workspace", home / "config/workspace_local.jsonc"),
    ]
    databases: list[tuple[ConfigDomain, Path]] = [
        ("gateway", gateway_sqlite_path.expanduser().resolve() if gateway_sqlite_path is not None else home / "state/gateway/gateway.sqlite"),
    ]
    legacy_files = [home / "config/backyard.jsonc"]
    for root in workspaces:
        if not root.is_dir():
            raise NotADirectoryError(f"显式迁移工作区不存在: {root}")
        files.append(("workspace", root / ".bkyd/workspace.jsonc"))
        databases.append(("workspace", root / ".bkyd/state/workspace.sqlite"))
        legacy_files.append(root / ".bkyd/backyard.jsonc")
    inputs: list[LoggingMigrationInput] = []
    unsettled: list[dict[str, str]] = []
    recoveries: list[dict[str, str]] = []
    for path in legacy_files:
        if path.exists() and (planned_files is None or path.with_name("workspace.jsonc") not in planned_files):
            unsettled.append({"source": str(path), "kind": "legacy_layout", "id": path.name, "state": "migration_required"})
    for domain, path in files:
        snapshot = read_stable_config_file(path)
        candidate = (StableConfigFile(path, "present", planned_files[path], None)
                     if planned_files is not None and path in planned_files else snapshot)
        payload = parse_stable_config_file(candidate)
        key = "workspace_root_mutable_override" if domain == "workspace" and path.parent.name == ".bkyd" else path.name
        inputs.append(LoggingMigrationInput(domain, path, "file", key, payload, snapshot.digest))
    if any(item.domain == "gateway" and item.config_version == 5 for item in inputs):
        for index, item in enumerate(inputs):
            if item.domain == "gateway" and item.kind == "file" and item.payload is None and item.key == "gateway_local.jsonc":
                inputs[index] = LoggingMigrationInput(
                    item.domain, item.path, item.kind, item.key,
                    {"config_version": 6, "extends": "user:gateway", "settings": {}}, item.digest,
                )
    for domain, path in databases:
        stored, pending, recovery = _read_database(path, domain)
        inputs.extend(stored)
        unsettled.extend(pending)
        recoveries.extend(recovery)
    ssh_peers = frozenset()
    if any(has_legacy_federation(payload, document=document)
           for item in inputs for payload, document in item.gateway_v6_contents()):
        gateway_database = databases[0][1]
        store = FederationCredentialStore(storage_path=gateway_database.parent / "credentials/federation.json")
        ssh_peers = frozenset(credential.peer_gateway_id for credential in store.list_valid()
                              if credential.issued_via_ssh_pairing)
    retained_model_files = _retained_workspace_model_files(inputs, home=home, project_root=project_root)
    candidate_inputs = [replace(item, payload=retained_model_files[item.path])
                        if item.kind == "file" and item.path in retained_model_files else item for item in inputs]
    transfer_legacy_skills = _transfers_gateway_skills(inputs)
    workspace_defaults = None
    if transfer_legacy_skills or any(item.domain == "workspace" and item.config_version == 6 for item in inputs):
        from configs.installer import resolve_config_resource_source
        from configs.runtime import read_jsonc_object

        inline = read_jsonc_object(resolve_config_resource_source(
            "workspace_inline.jsonc", project_root=project_root,
        ))
        workspace_defaults = cast(dict, inline["settings"])["workspace"]
        if transfer_legacy_skills and not any(
            item.path == home / "config/workspace.jsonc" and item.payload is not None for item in inputs
        ):
            raise ValueError("旧 Gateway default_skill_groups 缺少 Workspace 用户层，需要用户决定，保留原件")
        inputs.extend(_workspace_dependencies(
            candidate_inputs, home=home, project_root=project_root, defaults=workspace_defaults,
            transfer_legacy_skills=transfer_legacy_skills,
        ))
    elif any(
        item.domain == "workspace" and item.kind == "file" and item.payload is not None
        and isinstance(parent := item.payload.get("extends"), str)
        and (item.retires_workspace_team or parent not in {"builtin:workspace", "user:workspace", "user:workspace_local"})
        for item in inputs
    ):
        inputs.extend(_workspace_dependencies(
            candidate_inputs, home=home, project_root=project_root, defaults=None, transfer_legacy_skills=False,
        ))
    shared_blockers, settlements = _read_shared_source_owner(home / "config/workspace-source.sqlite", workspaces)
    unsettled.extend(shared_blockers)
    observed: dict[str, list[tuple[str, str | bool]]] = {"level": [], "pretty": []}
    for item in inputs:
        if item.domain == "workspace" and (item.payload is not None or item.kind == "source_layer") \
                and (item.config_version not in (6, WORKSPACE_CONFIG_VERSION)
                     or item.payload is not None and item.payload.get("config_version") != item.config_version):
            raise ValueError(
                f"Workspace v{item.config_version} → v{WORKSPACE_CONFIG_VERSION} 缺少已验收升级基线，保留原件: {item.identity}"
            )
        if item.domain == "gateway" and item.kind in {"file", "source_layer"} and item.payload is not None \
                and item.config_version == 6 and not isinstance(item.payload.get("settings"), dict):
            raise ValueError(f"Gateway v6 来源缺少 settings 信封，保留原件: {item.identity}")
        versions = [item.config_version] if item.payload is not None or item.kind == "source_layer" else []
        if item.payload is not None and "config_version" in item.payload:
            versions.append(item.payload["config_version"])
        for version in versions:
            if type(version) is not int:
                raise ValueError(f"配置 config_version 必须是整数，保留原件: {item.identity}")
            if not 1 <= version <= item.target_version:
                raise ValueError(
                    f"配置版本不在日志迁移支持范围（实际 v{version}，目标 v{item.target_version}），保留原件: {item.identity}"
                )
        for name, value in item.settings(contract).items():
            observed[name].append((item.identity, value))
    has_legacy = any(item.domain == "workspace" and "logger" in (item.payload or {}) for item in inputs)
    conflicts: list[dict[str, object]] = []
    settings: dict[str, str | bool] | None = None
    if has_legacy or choices:
        settings = {"level": contract.default_level, "pretty": contract.default_pretty}
        for field, values in observed.items():
            unique = {value for _, value in values}
            if field in choices:
                settings[field] = choices[field]
            elif len(unique) > 1:
                settings.pop(field)
                conflicts.append({"field": field, "sources": [{"source": source, "value": value} for source, value in values]})
            elif values:
                settings[field] = values[0][1]
    return RuntimeLoggingMigrationPlan(
        tuple(inputs), settings, tuple(conflicts), tuple(unsettled), choices, contract,
        tuple(databases),
        tuple(recoveries),
        workspace_defaults,
        settlements,
        transfer_legacy_skills,
        retained_model_files,
        ssh_peers,
    )
