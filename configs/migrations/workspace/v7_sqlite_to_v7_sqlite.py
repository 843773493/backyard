"""维护 Workspace v7 冻结来源与有效配置。"""

from copy import deepcopy
from pathlib import Path
from typing import cast

from app.core.config_sources import (
    config_revision,
    parse_stable_config_file,
    read_stable_config_file,
)
from app.core.workspace_identity import read_workspace_id
from app.services.infrastructure.config.state import (
    prepare_config_for_persistence,
    restore_environment_secret_references,
)
from configs.inheritance.values import thaw
from configs.installer import resolve_config_resource_source
from configs.migrations.workspace.v7_jsonc_to_v7_jsonc import (
    legacy_team_nodes,
    without_legacy_team,
)
from configs.plugin_parameters import bound_plugin_configuration
from configs.runtime import merge_json_objects, read_jsonc_object

DEV_CONFIG_SOURCE = "acd717d86b0882b348cf3653ec3399c027472726"
_DEV_INLINE_DOCUMENT = "c7a5b01f7ddff9951f36d257675ac0487f66266c9a7a58054616ef75f1dfd045"
_DEV_INLINE_TEAM = {"enabled": True}


def is_dev_request_log_inline(source: dict) -> bool:
    return (source.get("layer") == "inline" and isinstance(document := source.get("document"), dict)
            and config_revision(prepare_config_for_persistence(document)) == _DEV_INLINE_DOCUMENT)


def has_dev_request_log_snapshot(baseline: dict[str, object]) -> bool:
    return any(isinstance(source, dict) and is_dev_request_log_inline(source) for source in baseline.values())


def has_legacy_team_snapshot(payload: dict, baseline: dict[str, object]) -> bool:
    return next(legacy_team_nodes(payload), None) is not None or any(
        isinstance(source, dict) and isinstance(document := source.get("document"), dict)
        and next(legacy_team_nodes(document), None) is not None for source in baseline.values()
    )


def _retire_team_sources(
    baseline: dict[str, object], *, inline: Path, file_digests: dict[str | None, str | None],
) -> None:
    for key, source in baseline.items():
        if not isinstance(source, dict) or not isinstance(document := source.get("document"), dict):
            raise TypeError(f"Workspace 快照缺少冻结来源文档，保留原件: {key}")
        candidate = without_legacy_team(document, source=key)
        if candidate is not document:
            source["document"] = candidate
            if source["layer"] == "inline":
                current = read_stable_config_file(inline)
                persisted = prepare_config_for_persistence(parse_stable_config_file(current))
                source["layer_digest"] = current.digest if candidate == persisted else config_revision(candidate)
            else:
                digest = source["layer_digest"]
                if digest not in file_digests.values():
                    source["layer_digest"] = file_digests.get(digest, config_revision(candidate))
        if isinstance(origins := source.get("value_origins"), dict):
            origins.pop("/runtime/team/enabled", None)


def migrate_v7_team_snapshot(
    payload: dict[str, object], baseline: dict[str, object], *,
    workspace_root: Path, user: Path, project_root: Path | None,
    file_digests: dict[str | None, str | None],
) -> tuple[dict[str, object], dict[str, object], str]:
    from app.services.infrastructure.config_service import ConfigService

    result = deepcopy(baseline)
    inline = resolve_config_resource_source("workspace_inline.jsonc", project_root=project_root)
    _retire_team_sources(result, inline=inline, file_digests=file_digests)
    candidate = without_legacy_team(payload, source="Workspace active/pending")
    read_workspace_id(workspace_root)
    service = ConfigService(config_path=user, workspace_root=workspace_root, inline_config_path=inline)
    service._schema = read_jsonc_object(resolve_config_resource_source("workspace_schema.jsonc", project_root=project_root))
    snapshot = service._build_frozen_snapshot(cast(dict, restore_environment_secret_references(candidate)), result)
    settings = thaw(snapshot.graph.resolve_scope().settings)
    graph_payload = {**settings["workspace"], "network": settings["network"], "config_version": 7}
    if prepare_config_for_persistence(bound_plugin_configuration(graph_payload)) != candidate:
        raise ValueError("Workspace 团队开关退役后正文与冻结来源不一致，保留原件")
    return candidate, result, snapshot.revision


def migrate_v7_request_log_snapshot(
    payload: dict[str, object], baseline: dict[str, object], *,
    workspace_root: Path, user: Path, project_root: Path | None,
    file_digests: dict[str | None, str | None] | None = None,
) -> tuple[dict[str, object], dict[str, object], str]:
    from app.services.infrastructure.config_service import ConfigService

    result = deepcopy(baseline)
    source, = (layer for layer in result.values() if isinstance(layer, dict) and is_dev_request_log_inline(layer))
    inline = resolve_config_resource_source("workspace_inline.jsonc", project_root=project_root)
    file = read_stable_config_file(inline)
    document = parse_stable_config_file(file)
    settings = document["settings"]["workspace"]
    historical = deepcopy(document)
    historical_settings = historical["settings"]["workspace"]
    historical_settings.pop("logging")
    historical_settings["runtime"]["team"] = _DEV_INLINE_TEAM
    if config_revision(prepare_config_for_persistence(historical)) != _DEV_INLINE_DOCUMENT:
        raise ValueError("旧 dev Workspace 的内置来源有其它变化，需要分别迁移，原件已保留")
    logging = settings["logging"]
    source["document"] = document
    source["layer_digest"] = file.digest
    _retire_team_sources(result, inline=inline, file_digests=file_digests or {})
    candidate = deepcopy(without_legacy_team(payload, source="固定 dev Workspace active/pending"))
    candidate["logging"] = merge_json_objects(logging, candidate.get("logging", {}))
    service = ConfigService(config_path=user, workspace_root=workspace_root, inline_config_path=inline)
    snapshot = service._build_frozen_snapshot(cast(dict, restore_environment_secret_references(candidate)), result)
    resolved = thaw(snapshot.graph.resolve_scope().settings)["workspace"]["logging"]
    if candidate["logging"] != resolved:
        raise ValueError("旧 dev Workspace 日志额度与冻结来源不一致，原件已保留")
    for origin in service._graph_origins(snapshot.graph):
        if origin["path"].startswith("/logging/"):
            detail = cast(dict, result[origin["source_key"]])
            detail.setdefault("value_origins", {})[origin["path"]] = origin["shadowed_sources"]
    return candidate, result, snapshot.revision
