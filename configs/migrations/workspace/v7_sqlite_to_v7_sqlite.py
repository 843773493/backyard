"""维护 Workspace v7 冻结来源与有效配置。"""

from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, cast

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
from configs.inheritance import ConfigGraph
from configs.inheritance.values import thaw
from configs.installer import resolve_config_resource_source
from configs.migrations.workspace.v7_jsonc_to_v7_jsonc import (
    legacy_team_nodes,
    without_legacy_team,
)
from configs.plugin_parameters import bound_plugin_configuration
from configs.runtime import (
    merge_json_objects,
    read_jsonc_object,
    workspace_config_nodes,
)

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService

# TODO(1.0.34-insiders): 该来源退出支持后移除旧内置工具转换。
# 待重启候选可冻结更早的发行内置层。每组同时匹配文件字节（LF/CRLF）及持久化正文。
_INSIDERS_134_INLINE_DOCUMENTS = {
    # 40433e39f 的活动快照。
    "6500bf73b30f55e0c465dff5c4c95f85ba4b04e2da8a1837489c0982e528c1c2": {
        "e03390bad3862e6249f7dec08327e5419826907283569e867e11c4cd0d9afe91",
        "e7b082e89c22ef907357856aaebcb7f9bdeed435f230e3fd524d18011725557e",
    },
    # Insiders 1.0.26（5caafe2f8）的内置配置，由 1.0.34 Home 的待重启候选保留。
    "28c20debfe0719e6d86551824b835ce07e7ecf15ed553b4f7d852ad30f044d5d": {
        "1a5eb42f3bffd4d5d351149db95093938ccbc4db3754d8218608bf3e4e19fee8",
        "c0412765faf3531ea4154a656de7a264e91a7eea318f33e34d74927458eb4dbb",
    },
}
_RETIRED_INLINE_TOOLS = {"workbench_settings", "workspace_management"}

DEV_CONFIG_SOURCE = "acd717d86b0882b348cf3653ec3399c027472726"
_DEV_INLINE_DOCUMENT = "c7a5b01f7ddff9951f36d257675ac0487f66266c9a7a58054616ef75f1dfd045"
# TODO(1.0.23-insiders): 该来源退出支持后移除冻结内置策略转换。文件摘要分别对应 LF 和 CRLF。
_INSIDERS_INLINE_DIGESTS = {
    "b0aa63b038f656a43662e9d04c117193c768d6f07f6ca47ad9576a22ea186eb9",
    "33733a2e4506440caa2ef095d5726666efd3d376e171236860f734e387d95961",
}
_INSIDERS_INLINE_DOCUMENT = "175a18b3c2323cc64b99f737345bc6c090c2fcc20a863f197278e237ae8a31d7"


def has_insiders_memory_default(baseline: dict[str, object]) -> bool:
    source = baseline.get("inline")
    if not isinstance(source, dict) or source.get("layer") != "inline" or source.get("layer_digest") not in _INSIDERS_INLINE_DIGESTS:
        return False
    if not isinstance(document := source.get("document"), dict) or config_revision(document) != _INSIDERS_INLINE_DOCUMENT:
        raise ValueError("Workspace 1.0.23 内置来源与冻结文档不一致，保留原件")
    return True


def has_insiders_134_tool_defaults(baseline: dict[str, object]) -> bool:
    source = baseline.get("inline")
    if not isinstance(source, dict) or source.get("layer") != "inline":
        return False
    digest = source.get("layer_digest")
    expected = next((document for document, digests in _INSIDERS_134_INLINE_DOCUMENTS.items() if digest in digests), None)
    if expected is None:
        return False
    if not isinstance(document := source.get("document"), dict) or config_revision(document) != expected:
        raise ValueError("Workspace 1.0.34 内置来源与冻结文档不一致，保留原件")
    return True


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


def legacy_naming_nodes(payload: dict) -> list[dict]:
    return [
        llm for node in workspace_config_nodes(payload)
        if isinstance(llm := node.get("llm"), dict) and "tasks" in llm
    ]


def has_legacy_naming_snapshot(payload: dict, baseline: dict[str, object]) -> bool:
    return bool(legacy_naming_nodes(payload)) or any(
        isinstance(source, dict) and isinstance(document := source.get("document"), dict)
        and legacy_naming_nodes(document)
        for source in baseline.values()
    )


def _retire_workspace_sources(
    baseline: dict[str, object], *, inline: Path, file_digests: dict[str | None, str | None],
    retire_naming: bool = False,
) -> None:
    retired_inline = False
    for key, source in baseline.items():
        if not isinstance(source, dict) or not isinstance(document := source.get("document"), dict):
            raise TypeError(f"Workspace 快照缺少冻结来源文档，保留原件: {key}")
        candidate = without_legacy_team(document, source=key)
        if retire_naming and (nodes := legacy_naming_nodes(candidate)):
            # 1.0.5 把关闭的内置开关冻结进工作区快照。用户声明的旧字段不做转换。
            if (source["layer"] != "inline" or candidate.get("config_version") != 7 or len(nodes) != 1
                    or nodes[0]["tasks"] != {"session_naming": {"mode": "off"}}):
                raise ValueError(f"Workspace 旧 llm.tasks.session_naming 来自自定义或未知来源，保留原件: {key}")
            if candidate is document:
                candidate = deepcopy(document)
            del legacy_naming_nodes(candidate)[0]["tasks"]
            retired_inline = True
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
            if retire_naming:
                for pointer in tuple(origins):
                    if pointer == "/llm/tasks" or pointer.startswith("/llm/tasks/"):
                        del origins[pointer]
    if retire_naming and not retired_inline:
        raise ValueError("Workspace 旧 llm.tasks.session_naming 缺少冻结内置来源，保留原件")


def _retire_workspace_snapshot(
    payload: dict[str, object], baseline: dict[str, object], *, inline: Path,
    file_digests: dict[str | None, str | None],
) -> tuple[dict[str, object], dict[str, object]]:
    result = deepcopy(baseline)
    retire_naming = has_legacy_naming_snapshot(payload, baseline)
    _retire_workspace_sources(result, inline=inline, file_digests=file_digests, retire_naming=retire_naming)
    candidate = without_legacy_team(payload, source="Workspace active/pending")
    if retire_naming:
        if candidate.get("llm", {}).get("tasks") != {"session_naming": {"mode": "off"}}:
            raise ValueError("Workspace 旧 llm.tasks.session_naming 与内置默认值不一致，保留原件")
        if candidate is payload:
            candidate = deepcopy(payload)
        del candidate["llm"]["tasks"]
    if has_dev_request_log_snapshot(baseline):
        source = cast(dict, result["inline"])
        document = source["document"]
        document["settings"]["workspace"]["tooling"]["restrictions"]["confirmation_required"] = []
        source["layer_digest"] = config_revision(document)
        # 同值覆盖仍属于用户。只替换原本由 inline 提供的有效值，再以冻结图核对所有层。
        if "/tooling/restrictions/confirmation_required" in source["value_origins"]:
            if candidate["tooling"]["restrictions"]["confirmation_required"] != ["manage_memory"]:
                raise ValueError("Workspace 内置确认策略与冻结正文不一致，保留原件")
            candidate = deepcopy(candidate)
            candidate["tooling"]["restrictions"]["confirmation_required"] = []
    return candidate, result


def _migration_service(*, user: Path, workspace_root: Path, inline: Path, project_root: Path | None) -> "ConfigService":
    from app.services.infrastructure.config_service import ConfigService

    read_workspace_id(workspace_root)
    service = ConfigService(config_path=user, workspace_root=workspace_root, inline_config_path=inline)
    # 安装预检发生在用户目录的旧 schema 更新前，转换与核验都必须使用目标发行包的策略表。
    service._schema = read_jsonc_object(resolve_config_resource_source("workspace_schema.jsonc", project_root=project_root))
    return service


def migrate_v7_workspace_snapshot(
    payload: dict[str, object], baseline: dict[str, object], *,
    workspace_root: Path, user: Path, project_root: Path | None,
    file_digests: dict[str | None, str | None],
) -> tuple[dict[str, object], dict[str, object], str]:
    inline = resolve_config_resource_source("workspace_inline.jsonc", project_root=project_root)
    candidate, result = _retire_workspace_snapshot(payload, baseline, inline=inline, file_digests=file_digests)
    retire_tools = has_insiders_134_tool_defaults(baseline)
    retire_memory = has_insiders_memory_default(baseline)
    if retire_tools or retire_memory:
        service = _migration_service(user=user, workspace_root=workspace_root, inline=inline, project_root=project_root)
        source = cast(dict, result["inline"])
        if retire_tools:
            # 只退役固定来源的工具条目。旧授权不转换成 workbench_ui，显式旧声明仍由原校验拒绝。
            document = source["document"]
            inline_tools = document["settings"]["workspace"]["agents"]["default"]["tools"]
            inline_tools["custom"] = [tool for tool in inline_tools["custom"] if tool.get("tool_id") not in _RETIRED_INLINE_TOOLS]
            source["layer_digest"] = config_revision(document)
            candidate = deepcopy(candidate)
            tools = candidate["agents"]["default"]["tools"]
            tools["custom"] = [tool for tool in tools["custom"] if tool.get("tool_id") not in _RETIRED_INLINE_TOOLS]
        else:
            # 只替换已核实的发行内置层，用户同值覆盖也沿原冻结图生效。
            current = read_stable_config_file(inline)
            source.update(document=prepare_config_for_persistence(parse_stable_config_file(current)),
                          layer_digest=current.digest, uri=service._inline_source_uri())
        graph = service._build_frozen_snapshot(cast(dict, restore_environment_secret_references(candidate)), result).graph
        resolved = _graph_payload(graph)
        if retire_tools and resolved != candidate:
            raise ValueError("Workspace 1.0.34 生效配置与冻结来源不一致，保留原件")
        candidate = resolved
        for layer in result.values():
            cast(dict, layer).pop("value_origins", None)
        for origin in service._graph_origins(graph):
            layer = cast(dict, result[origin["source_key"]])
            layer.setdefault("value_origins", {})[origin["path"]] = origin["shadowed_sources"]
    revision = verified_snapshot_revision(candidate, result, workspace_root=workspace_root, user=user, project_root=project_root)
    return candidate, result, revision


def _graph_payload(graph: ConfigGraph) -> dict[str, object]:
    settings = thaw(graph.resolve_scope().settings)
    payload = {**settings["workspace"], "network": settings["network"], "config_version": 7}
    return cast(dict, prepare_config_for_persistence(bound_plugin_configuration(payload)))


def verified_snapshot_revision(
    candidate: dict[str, object], baseline: dict[str, object], *,
    workspace_root: Path, user: Path, project_root: Path | None,
    previous: tuple[dict[str, object], str | None] | None = None,
) -> str:
    inline = resolve_config_resource_source("workspace_inline.jsonc", project_root=project_root)
    service = _migration_service(user=user, workspace_root=workspace_root, inline=inline, project_root=project_root)
    snapshot = service._build_frozen_snapshot(cast(dict, restore_environment_secret_references(candidate)), baseline)
    if _graph_payload(snapshot.graph) != candidate:
        raise ValueError("Workspace 维护后正文与冻结来源不一致，保留原件")
    if previous is not None:
        # 私有引用转换不改变 Provider/Model 选项，用冻结图的有效投影反核旧摘要。
        payload, digest = previous
        effective = thaw(snapshot.effective_values)
        for key in ("mcp", "plugins"):
            if key in payload:
                effective[key] = restore_environment_secret_references(payload[key])
        if config_revision(effective) != digest:
            raise ValueError("Workspace 私有输入原快照摘要不一致，保留原件")
    return snapshot.revision


def migrate_v7_request_log_snapshot(
    payload: dict[str, object], baseline: dict[str, object], *,
    workspace_root: Path, user: Path, project_root: Path | None,
    file_digests: dict[str | None, str | None] | None = None,
) -> tuple[dict[str, object], dict[str, object], str]:
    key, = (key for key, layer in baseline.items() if isinstance(layer, dict) and is_dev_request_log_inline(layer))
    inline = resolve_config_resource_source("workspace_inline.jsonc", project_root=project_root)
    # 旧文档已按固定来源完整核验，仅引入日志额度，不用当前模板替换其它冻结设置。
    logging = read_jsonc_object(inline)["settings"]["workspace"]["logging"]
    candidate, result = _retire_workspace_snapshot(
        payload, baseline, inline=inline, file_digests=file_digests or {},
    )
    source = result[key]
    source["document"]["settings"]["workspace"]["logging"] = logging
    source["layer_digest"] = config_revision(source["document"])
    if candidate is payload:
        candidate = deepcopy(payload)
    candidate["logging"] = merge_json_objects(logging, candidate.get("logging", {}))
    service = _migration_service(user=user, workspace_root=workspace_root, inline=inline, project_root=project_root)
    snapshot = service._build_frozen_snapshot(cast(dict, restore_environment_secret_references(candidate)), result)
    resolved = thaw(snapshot.graph.resolve_scope().settings)["workspace"]["logging"]
    if candidate["logging"] != resolved:
        raise ValueError("旧 dev Workspace 日志额度与冻结来源不一致，原件已保留")
    for origin in service._graph_origins(snapshot.graph):
        if origin["path"].startswith("/logging/"):
            detail = cast(dict, result[origin["source_key"]])
            detail.setdefault("value_origins", {})[origin["path"]] = origin["shadowed_sources"]
    return candidate, result, snapshot.revision
