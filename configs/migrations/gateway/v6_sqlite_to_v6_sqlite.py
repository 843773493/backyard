"""转换 Gateway v6 快照的正文及冻结来源。"""

from pathlib import Path

from app.core.config_sources import parse_stable_config_file, read_stable_config_file
from app.core.resource_uri import parse_resource_uri
from app.services.infrastructure.config.source_uri import inline_config_source_uri
from configs.installer import resolve_config_resource_source
from configs.migrations.gateway.v6_jsonc_to_v6_jsonc import (
    _FROZEN_0_0_65_SKILL_DEFAULT,
    _SKILL_DEFAULT,
    _gateway_nodes,
    _skill_groups,
    has_retired_gateway_v6_fields,
    migrate_v6_jsonc_to_v6_jsonc,
    retire_default_values,
)


def _snapshot_skill_default(baseline: dict[str, object]) -> list[str]:
    inline = baseline.get("inline:0")
    if (not isinstance(inline, dict) or inline.get("layer") != "inline" or inline.get("presence") != "present"
            or not isinstance(uri := inline.get("uri"), str)
            or not isinstance(document := inline.get("document"), dict) or document.get("config_version") != 6):
        return _SKILL_DEFAULT
    address = parse_resource_uri(uri)
    if (address.scope, address.scope_id, address.kind, address.logical_name) != (
        "inline", "standalone-0_0_65", "config", "gateway_inline",
    ):
        return _SKILL_DEFAULT
    if not any(_skill_groups(gateway) == (True, _FROZEN_0_0_65_SKILL_DEFAULT)
               for gateway in _gateway_nodes(document)):
        return _SKILL_DEFAULT
    for key, detail in baseline.items():
        if key == "inline:0" or not isinstance(detail, dict):
            continue
        other = detail.get("document")
        if (detail.get("presence") == "present" and not isinstance(other, dict)
                or isinstance(other, dict) and any(_skill_groups(gateway)[0] for gateway in _gateway_nodes(other))):
            raise ValueError(f"旧 Gateway 内置 Skill 组的覆盖来源需要用户决定，保留原件: {key}/runtime/workspace/default_skill_groups")
    return _FROZEN_0_0_65_SKILL_DEFAULT


def migrate_gateway_v6_snapshot_payload(
    payload: dict, *, source: str, baseline: dict[str, object], transfer_legacy_skills: bool = False,
    ssh_peers: frozenset[str] = frozenset(),
) -> dict:
    if not has_retired_gateway_v6_fields(payload, document=False):
        return payload
    return retire_default_values(
        payload, source=source, skill_default=_SKILL_DEFAULT if transfer_legacy_skills else _snapshot_skill_default(baseline),
        transfer_legacy_skills=transfer_legacy_skills, ssh_peers=ssh_peers,
    )


def migrate_gateway_v6_baseline(
    baseline: dict[str, object], *, project_root: Path | None,
    file_digests: dict[str | None, str | None] | None = None,
    transfer_legacy_skills: bool = False,
    ssh_peers: frozenset[str] = frozenset(),
) -> dict[str, object]:
    skill_default = _SKILL_DEFAULT if transfer_legacy_skills else _snapshot_skill_default(baseline)
    for key, source in baseline.items():
        if not isinstance(source, dict) or not isinstance(document := source.get("document"), dict):
            continue
        converted = migrate_v6_jsonc_to_v6_jsonc(
            document, source=key, skill_default=skill_default, transfer_legacy_skills=transfer_legacy_skills,
            ssh_peers=ssh_peers,
        )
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
