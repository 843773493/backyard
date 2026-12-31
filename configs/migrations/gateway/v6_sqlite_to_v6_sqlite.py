"""转换 Gateway v6 快照的正文及冻结来源。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid5

from app.core.config_sources import parse_stable_config_file, read_stable_config_file
from app.core.distribution_identity import bundled_plugin_source
from app.core.resource_uri import parse_resource_uri
from app.gateway.plugins.packages import PluginPackageStore
from app.schemas.gateway.secrets import SecretUse
from app.services.infrastructure.config.plugin_private_inputs import (
    plugin_secret_use,
    validate_private_input,
)
from app.services.infrastructure.config.source_uri import inline_config_source_uri
from configs.installer import resolve_config_resource_source
from configs.migrations.gateway.v6_jsonc_to_v6_jsonc import (
    _FROZEN_0_0_65_SKILL_DEFAULT,
    _SKILL_DEFAULT,
    _gateway_nodes,
    _skill_groups,
    has_retired_gateway_v6_fields,
    migrate_v6_jsonc_to_v6_jsonc,
    plugin_reference_locations,
    retire_default_values,
)
from configs.plugin_parameters import PluginPrivateInputReference, plugin_parameters
from configs.plugin_versions import follows_bundled, resolve_plugin_version

if TYPE_CHECKING:
    from app.gateway.secrets.vault import SecretVault
    from configs.maintenance.runtime_logging_migration import LoggingMigrationInput


_CHANNELS_PACKAGE = "backyard.gateway-channels"
_CHANNELS_PLUGIN = "channels"
_INSIDERS_134_CHANNEL_SOURCE = "40433e39f1abc4cb3ed06db6f67bd27edc1ea329"
_INSIDERS_140_CHANNEL_SOURCE = "76441755d878cd8825fcf8b1bd622094b2563510"
_GATEWAY_FILES = {
    "gateway.jsonc": "gateway_mutable_override", "gateway_local.jsonc": "gateway_local_mutable_override",
}


def _channel_inputs(node: dict) -> Iterator[tuple[str, dict, dict]]:
    parameters = plugin_parameters(node).get(_CHANNELS_PACKAGE, {}).get(_CHANNELS_PLUGIN, {})
    for pointer, raw in plugin_reference_locations(parameters, "plugin_secret"):
        yield pointer, raw, parameters


def _channel_reference(raw: dict, pointer: str, gateway_id: str, source: str | None) -> PluginPrivateInputReference:
    reference = PluginPrivateInputReference.model_validate(raw)
    if (reference.gateway_id, reference.workspace_id, reference.package_id, reference.plugin_id,
            reference.parameter_pointer, reference.source_key) != (
            gateway_id, None, _CHANNELS_PACKAGE, _CHANNELS_PLUGIN, pointer, source or reference.source_key,
    ):
        raise ValueError("通道凭据与原 Gateway、来源、插件或参数位置不一致，保留原件")
    return reference


# backyard.migrations:gateway.config:6:6
# backyard.plan:channel-bundle-credentials
# backyard.artifact:sqlite-snapshot
# backyard.source:_INSIDERS_134_CHANNEL_SOURCE
# backyard.source:_INSIDERS_140_CHANNEL_SOURCE
def project_channel_bundle_credentials(
    inputs: tuple[LoggingMigrationInput, ...], *, home: Path, vault: SecretVault,
) -> tuple[list[LoggingMigrationInput], dict[SecretUse, SecretUse]]:
    """只迁移当前或待生效配置已证明归属的随发行通道凭据。"""
    successors: dict[PluginPrivateInputReference, PluginPrivateInputReference] = {}
    retained: set[PluginPrivateInputReference] = set()
    schemas = {}
    for item in inputs:
        if item.domain != "gateway" or item.kind not in {"active", "pending"} or item.payload is None:
            continue
        values = list(_channel_inputs(item.payload))
        if not values:
            continue
        entries = [entry for entry in item.payload["plugins"].get("runtime", {}).get("entries", ())
                   if (entry["package_id"], entry["plugin_id"]) == (_CHANNELS_PACKAGE, _CHANNELS_PLUGIN)]
        if len(entries) != 1:
            raise ValueError("通道凭据的生效绑定不唯一，保留原件")
        entry, = entries
        following = follows_bundled(entry)
        selected = str(resolve_plugin_version(entry)["package_version"])
        for pointer, raw, parameters in values:
            reference = _channel_reference(raw, pointer, vault.gateway_id, None)
            if not following or reference.package_version == selected:
                retained.add(reference)
                continue
            detail = (item.source_baseline or {}).get(reference.source_key)
            if (item.config_version != 6 or not isinstance(detail, dict)
                    or detail.get("presence") != "present" or not isinstance(document := detail.get("document"), dict)
                    or not any(value == raw and location == pointer
                               for node in _gateway_nodes(document) for location, value, _ in _channel_inputs(node))):
                raise ValueError("通道凭据没有精确匹配的原冻结来源，保留原件")
            for version in (reference.package_version, selected):
                if version in schemas:
                    continue
                if version == selected:
                    path, archived = bundled_plugin_source(_CHANNELS_PACKAGE, version)
                    inspect = PluginPackageStore.inspect_zip if archived else PluginPackageStore.inspect_directory
                    manifest, _ = inspect(path)
                else:
                    package_root = home / "plugins/packages"
                    if not package_root.is_dir():
                        raise ValueError("缺少原通道插件的确切制品，保留原件")
                    manifest = PluginPackageStore(package_root).installed_metadata(_CHANNELS_PACKAGE, version).manifest
                declaration = next((plugin for plugin in manifest.plugins if plugin.id == _CHANNELS_PLUGIN), None)
                if ((manifest.package_id, manifest.version) != (_CHANNELS_PACKAGE, version)
                        or declaration is None or declaration.instance_scope != "gateway"):
                    raise ValueError("通道插件制品或 Gateway 实例范围不匹配，保留原件")
                schemas[version] = declaration.contributes.configuration
            use = plugin_secret_use(reference)
            secret = json.loads(vault.resolve([use])[use.id].value.get_secret_value())
            for version in (reference.package_version, selected):
                validate_private_input(schemas[version], parameters, pointer, secret)
            successors[reference] = reference.model_copy(update={
                "package_version": selected, "version": uuid5(UUID(reference.version), selected).hex,
            })
    if not successors:
        return list(inputs), {}
    if retained.intersection(successors):
        raise ValueError("固定绑定和随发行绑定共用通道凭据，需先分开其配置来源，保留原件")

    candidates = [deepcopy(item) if item.domain == "gateway" else item for item in inputs]
    for item in candidates:
        if item.domain != "gateway" or item.payload is None or item.kind == "connection_identity":
            continue
        if item.kind in {"file", "source_layer"}:
            documents = [(node, _GATEWAY_FILES.get(item.key, item.key)) for node in _gateway_nodes(item.payload)]
        else:
            documents = [(item.payload, None)]
            for source, detail in (item.source_baseline or {}).items():
                if isinstance(detail, dict) and isinstance(document := detail.get("document"), dict):
                    documents.extend((node, source) for node in _gateway_nodes(document))
        for node, source in documents:
            for pointer, raw, _ in _channel_inputs(node):
                reference = _channel_reference(raw, pointer, vault.gateway_id, source)
                if (successor := successors.get(reference)) is not None:
                    if item.config_version != 6:
                        raise ValueError("通道凭据来源配置版本未核实，保留原件")
                    raw.update(package_version=successor.package_version, version=successor.version)
    return candidates, {plugin_secret_use(old): plugin_secret_use(new) for old, new in successors.items()}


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
