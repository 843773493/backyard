"""转换冻结的 Workspace v6 配置正文及来源文档。"""

from copy import deepcopy
from pathlib import Path
from typing import cast

from app.core.config_sources import parse_stable_config_file, read_stable_config_file
from app.core.workspace_identity import read_workspace_id
from app.services.infrastructure.config.source_uri import inline_config_source_uri
from app.services.infrastructure.config.state import (
    prepare_config_for_persistence,
    restore_environment_secret_references,
)
from configs.inheritance.values import thaw
from configs.installer import resolve_config_resource_source
from configs.migrations.workspace.v6_jsonc_to_v7_jsonc import (
    apply_v7_workspace_defaults,
    migrate_team_tool_policy,
    migrate_v6_jsonc_to_v7_jsonc,
    remove_agent_run_mode,
    require_preserved_team_rules,
    transfer_bundled_skill_source,
)
from configs.runtime import read_jsonc_object, validate_config_document_payload

_RETIRED_ORIGIN = "/runtime/agent/run/mode"


def migrate_v6_sqlite_to_v7_sqlite(
    payload: dict[str, object], baseline: dict[str, object], *,
    workspace_root: Path, user: Path, defaults: dict, project_root: Path | None,
    file_digests: dict[str | None, str | None] | None = None,
    bundled_groups: list[str] | None = None,
) -> tuple[dict[str, object], dict[str, object], str]:
    from app.services.infrastructure.config_service import ConfigService

    inline = resolve_config_resource_source("workspace_inline.jsonc", project_root=project_root)
    inline_file = read_stable_config_file(inline)
    inline_document = parse_stable_config_file(inline_file)
    schema = read_jsonc_object(resolve_config_resource_source("workspace_schema.jsonc", project_root=project_root))
    result = deepcopy(baseline)
    for key, source in result.items():
        if not isinstance(source, dict) or not isinstance(document := source.get("document"), dict):
            raise TypeError(f"Workspace v6 快照缺少冻结来源文档，保留原件: {key}")
        if key == "workspace_runtime_override":
            # 此层只存 UI 覆盖，沿用独立的无文件格式。
            continue
        if document.get("config_version") == 6:
            document = migrate_v6_jsonc_to_v7_jsonc(document, defaults=defaults)
            if bundled_groups is not None and key == "workspace_mutable_override":
                document = transfer_bundled_skill_source(document, groups=bundled_groups)
            source["document"] = document
            if source["layer"] == "inline" and document == inline_document:
                source["uri"] = inline_config_source_uri(logical_name=inline.stem)
                source["layer_digest"] = inline_file.digest
            elif file_digests is not None and source["layer_digest"] in file_digests:
                source["layer_digest"] = file_digests[source["layer_digest"]]
        validate_config_document_payload(cast(dict, restore_environment_secret_references(document)), schema=schema)
        if isinstance(origins := source.get("value_origins"), dict):
            origins.pop(_RETIRED_ORIGIN, None)

    candidate = deepcopy(payload)
    remove_agent_run_mode(candidate)
    migrate_team_tool_policy(candidate)
    apply_v7_workspace_defaults(candidate, defaults)
    if bundled_groups is not None:
        candidate["resources"]["skill_sources"]["bundled_groups"] = list(bundled_groups)
    candidate["config_version"] = 7
    read_workspace_id(workspace_root)
    service = ConfigService(config_path=user, workspace_root=workspace_root, inline_config_path=inline)
    service._schema = schema
    snapshot = service._build_frozen_snapshot(cast(dict, restore_environment_secret_references(candidate)), result)
    settings = thaw(snapshot.graph.resolve_scope().settings)
    require_preserved_team_rules(settings["workspace"])
    graph_payload = {**settings["workspace"], "network": settings["network"], "config_version": 7}
    if prepare_config_for_persistence(graph_payload) != candidate:
        raise ValueError("Workspace v7 正文与冻结来源不一致，保留原件")
    for origin in service._graph_origins(snapshot.graph):
        source = cast(dict, result[origin["source_key"]])
        source.setdefault("value_origins", {})[origin["path"]] = origin["shadowed_sources"]
    return candidate, result, snapshot.revision
