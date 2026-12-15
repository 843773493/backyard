"""转换 0.0.76 Gateway v6 快照的正文及冻结来源。"""

from pathlib import Path

from app.core.config_sources import parse_stable_config_file, read_stable_config_file
from app.services.infrastructure.config.source_uri import inline_config_source_uri
from configs.installer import resolve_config_resource_source
from configs.migrations.gateway.v6_jsonc_to_v6_jsonc import (
    has_retired_gateway_v6_fields,
    migrate_v6_jsonc_to_v6_jsonc,
    retire_default_values,
)


def migrate_gateway_v6_snapshot_payload(payload: dict, *, source: str) -> dict:
    if not has_retired_gateway_v6_fields(payload, document=False):
        return payload
    return retire_default_values(payload, source=source)


def migrate_gateway_v6_baseline(
    baseline: dict[str, object], *, project_root: Path | None,
    file_digests: dict[str | None, str | None] | None = None,
) -> dict[str, object]:
    for key, source in baseline.items():
        if not isinstance(source, dict) or not isinstance(document := source.get("document"), dict):
            continue
        converted = migrate_v6_jsonc_to_v6_jsonc(document, source=key)
        if converted is document:
            continue
        source["document"] = converted
        if source.get("layer") == "inline":
            inline = resolve_config_resource_source("gateway_inline.jsonc", project_root=project_root)
            file = read_stable_config_file(inline)
            if parse_stable_config_file(file) == converted:
                source["uri"] = inline_config_source_uri(logical_name=inline.stem)
                source["layer_digest"] = file.digest
        elif file_digests is not None and source.get("layer_digest") in file_digests:
            source["layer_digest"] = file_digests[source["layer_digest"]]
    return baseline
