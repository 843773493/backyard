"""为固定 dev v7 快照补齐新增的请求日志额度，保留冻结覆盖。"""

from copy import deepcopy
from pathlib import Path
from typing import cast

from app.core.config_sources import (
    config_revision,
    parse_stable_config_file,
    read_stable_config_file,
)
from app.services.infrastructure.config.state import (
    prepare_config_for_persistence,
    restore_environment_secret_references,
)
from configs.inheritance.values import thaw
from configs.installer import resolve_config_resource_source
from configs.runtime import merge_json_objects

DEV_CONFIG_SOURCE = "acd717d86b0882b348cf3653ec3399c027472726"
_DEV_INLINE_DOCUMENT = "c7a5b01f7ddff9951f36d257675ac0487f66266c9a7a58054616ef75f1dfd045"


def has_dev_request_log_snapshot(baseline: dict[str, object]) -> bool:
    return any(isinstance(source, dict) and source.get("layer") == "inline"
               and isinstance(document := source.get("document"), dict)
               and config_revision(prepare_config_for_persistence(document)) == _DEV_INLINE_DOCUMENT
               for source in baseline.values())


def migrate_v7_request_log_snapshot(
    payload: dict[str, object], baseline: dict[str, object], *,
    workspace_root: Path, user: Path, project_root: Path | None,
) -> tuple[dict[str, object], dict[str, object], str]:
    from app.services.infrastructure.config_service import ConfigService

    result = deepcopy(baseline)
    source, = (layer for layer in result.values() if isinstance(layer, dict) and layer.get("layer") == "inline")
    inline = resolve_config_resource_source("workspace_inline.jsonc", project_root=project_root)
    file = read_stable_config_file(inline)
    document = parse_stable_config_file(file)
    settings = document["settings"]["workspace"]
    logging = settings.pop("logging")
    if config_revision(prepare_config_for_persistence(document)) != _DEV_INLINE_DOCUMENT:
        raise ValueError("旧 dev Workspace 的内置来源有其它变化，需要分别迁移，原件已保留")
    settings["logging"] = logging
    source["document"] = document
    source["layer_digest"] = file.digest
    candidate = deepcopy(payload)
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
