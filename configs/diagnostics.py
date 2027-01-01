from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import NamedTuple, cast

import jsonschema

from app.core.config_sources import (
    StableConfigFile,
    config_revision,
    parse_stable_config_file,
    read_stable_config_file,
)
from app.core.distribution_identity import load_distribution_id
from app.core.user_identity import user_scope_id
from app.core.workspace_identity import read_workspace_id
from app.gateway.control.gateway_state import GatewayStateStore
from app.services.infrastructure.config.source_owner import WorkspaceSourceOwner
from app.services.infrastructure.config.source_uri import config_file_uri
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs.inheritance.values import ConfigValue, thaw


class _DiagnosticConfigFile(NamedTuple):
    path: Path
    scope: str
    logical_name: str
    layer: str
    source_key: str | None


def diagnostic_error(error: BaseException, *, stage: str) -> str:
    """只发布错误事实；异常原文与用户配置值不属于离线诊断输出。"""
    facts = [f"stage={stage}", f"error={type(error).__name__}"]
    for field in ("errno", "winerror", "sqlite_errorcode", "sqlite_errorname"):
        value = getattr(error, field, None)
        if value is not None:
            facts.append(f"{field}={value}")
    cause: BaseException | None = error
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, (jsonschema.SchemaError, jsonschema.ValidationError)):
            rule = cause.validator
            if isinstance(rule, str) and rule in jsonschema.Draft202012Validator.VALIDATORS:
                facts.append(f"rule={rule}")
        for field in ("lineno", "colno", "line", "column", "start", "end"):
            value = getattr(cause, field, None)
            if isinstance(value, int):
                facts.append(f"{field}={value}")
        cause = cause.__cause__ or cause.__context__
    return ", ".join(facts)


def _read_diagnostic_identity(
    loader: Callable[[], str], *, artifact: str
) -> tuple[str | None, str | None]:
    try:
        return loader(), None
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        return None, f"artifact={artifact}, {diagnostic_error(error, stage='identity')}"


def _file_address(
    *,
    scope: str,
    logical_name: str,
    identities: dict[str, tuple[str | None, str | None]],
) -> dict[str, object]:
    scope_id, error = identities[scope]
    return {
        "uri": config_file_uri(
            scope=scope, scope_id=scope_id, logical_name=logical_name
        )
        if scope_id is not None
        else None,
        "address_error": error,
    }


def _inspect_jsonc_source(
    *,
    path: Path,
    layer: str,
    precedence: int,
    source_key: str | None,
    address: dict[str, object],
    snapshot: StableConfigFile | None = None,
) -> dict[str, object]:
    result: dict[str, object] = {
        **address,
        "path": str(path.absolute()),
        "layer": layer,
        "precedence": precedence,
        "source_key": source_key,
        "presence": None,
        "digest": None,
        "config_version": None,
        "parse_error": None,
    }
    stage = "read"
    try:
        if snapshot is None:
            snapshot = read_stable_config_file(path)
        result["presence"] = snapshot.presence
        result["digest"] = snapshot.digest
        stage = "parse"
        payload = parse_stable_config_file(snapshot)
        if payload is not None:
            version = payload.get("config_version")
            if version is not None and type(version) is not int:
                stage = "config_version"
                raise TypeError("config_version 必须为整数")
            result["config_version"] = version
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        result["parse_error"] = diagnostic_error(error, stage=stage)
    return result


def _jsonc_domain_diagnostic(
    *,
    domain: str,
    layers: tuple[_DiagnosticConfigFile, ...],
    schema_path: Path,
    schema_scope: str,
    identities: dict[str, tuple[str | None, str | None]],
    workspace_root: Path | None = None,
) -> dict[str, object]:
    sources: list[dict[str, object]] = []
    effective_result: dict[str, object] = {
        "valid": False,
        "digest": None,
        "error": None,
    }
    schema_address = _file_address(
        scope=schema_scope, logical_name=f"{domain}_schema", identities=identities
    )
    result: dict[str, object] = {
        "schema_uri": schema_address["uri"],
        "schema_path": str(schema_path.absolute()),
        "schema_address_error": schema_address["address_error"],
        "sources": sources,
        "effective": effective_result,
    }
    if domain == "gateway":
        from app.gateway.config import load_gateway_config

        inline, user, local = (source.path for source in layers)
        dependencies: dict[Path, StableConfigFile] = {}
        try:
            config = load_gateway_config(
                config_path=user, entry_path=local, local_config_path=local,
                inline_config_path=inline, schema_path=schema_path, persist_migrations=False,
                dependencies=dependencies,
            )
            if config.graph is None:
                raise RuntimeError("Gateway 诊断缺少配置父链")
            for detail in config.source_details:
                path = config.graph.source_locations[detail.uri]
                sources.append({
                    "uri": detail.uri, "address_error": None, "path": str(path),
                    "layer": detail.layer, "precedence": detail.precedence,
                    "source_key": detail.source_key, "presence": detail.presence,
                    "digest": detail.layer_digest, "config_version": 6, "parse_error": None,
                })
            effective_result.update(valid=True, digest=config.revision)
        except (OSError, RuntimeError, TypeError, ValueError, jsonschema.SchemaError, jsonschema.ValidationError) as error:
            effective_result["error"] = diagnostic_error(error, stage="resolve_gateway")
            # 这里可能正处理符号链接环；诊断归类只用声明路径，不再次解析失败来源。
            known = {source.path.absolute(): source for source in layers}
            # 失败仍报告这次实际读取的依赖；使用原稳定字节，不重读改变中的文件。
            for path, snapshot in reversed(dependencies.items()):
                source = known.get(path)
                parse_error = None
                version = None
                try:
                    document = parse_stable_config_file(snapshot)
                    raw_version = document.get("config_version") if document is not None else None
                    version = raw_version if type(raw_version) is int else None
                except (TypeError, ValueError) as parse_failure:
                    parse_error = diagnostic_error(parse_failure, stage="parse")
                address = (_file_address(scope=source.scope, logical_name=source.logical_name, identities=identities)
                           if source is not None else {"uri": None, "address_error": "候选来源解析未完成"})
                sources.append({**address, "path": str(path), "layer": source.layer if source else "source",
                                "source_key": source.source_key if source else None, "precedence": len(sources),
                                "presence": snapshot.presence, "digest": snapshot.digest,
                                "config_version": version, "parse_error": parse_error})
        return result
    from app.services.infrastructure.config_service import ConfigService

    entry = layers[-1]
    inline, user = layers[:2]
    inline_id, inline_error = identities["inline"]
    workspace_id, workspace_error = identities["workspace"]
    if inline_id is None or (workspace_root is not None and workspace_id is None):
        effective_result["error"] = inline_error or workspace_error
        sources.append(_inspect_jsonc_source(
            path=entry.path, layer=entry.layer, precedence=0, source_key=entry.source_key,
            address=_file_address(scope=entry.scope, logical_name=entry.logical_name, identities=identities),
        ))
        return result
    graph = None
    ordered: list[Path] = []
    try:
        service = ConfigService(config_dir=user.path.parent, config_path=user.path,
                                workspace_root=workspace_root, inline_config_path=inline.path)
        graph = service.configuration_file_graph(
            schema_path=schema_path, workspace_id=workspace_id,
            inline_uri=config_file_uri(scope="inline", scope_id=inline_id, logical_name=inline.logical_name),
        )
        scope = graph.resolve_scope()
        workspace = cast(dict[str, ConfigValue], scope.settings["workspace"])
        models = service.prepare_workspace_connections(graph, workspace)
        ordered = list(dict.fromkeys([node.location.path for node in scope.chain] + list(graph.dependencies)))
        effective_result.update(valid=True, digest=config_revision({
            "settings": thaw(scope.settings), "model_settings": {key: thaw(node.settings) for key, node in models.items()},
            "tool_network": {key: thaw(graph.resolve_tool_network(key).settings["network"])
                             for key in workspace.get("tooling", {}).get("network", {}).get("profiles", {})},
        }))
    except (
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        jsonschema.SchemaError,
        jsonschema.ValidationError,
    ) as error:
        effective_result["error"] = diagnostic_error(error, stage="resolve_workspace")
        if graph is not None:
            ordered = list(reversed(graph.dependencies))
    if graph is not None:
        known = {source.source_key or source.layer: source for source in layers}
        uris = {path: uri for uri, path in graph.source_locations.items()}
        for precedence, path in enumerate(ordered):
            uri = uris[path]
            source_key = graph.source_keys[uri]
            source = known.get(source_key)
            sources.append(_inspect_jsonc_source(
                path=path, layer=source.layer if source else "source", precedence=precedence,
                source_key=source_key, snapshot=graph.dependencies[path],
                address={"uri": uri, "address_error": None},
            ))
    return result


def diagnose_configuration(
    *,
    config_root: Path,
    gateway_inline_path: Path,
    gateway_schema_path: Path,
    workspace_inline_path: Path,
    workspace_schema_path: Path,
    gateway_sqlite_path: Path,
    workspace_root: Path | None = None,
    workspace_source_owner_path: Path | None = None,
) -> dict[str, object]:
    """只读收集配置文件与状态库诊断；此函数不创建目录、不迁移、不备份。"""

    resolved_config_root = config_root.expanduser().resolve()
    gateway_layers = (
        _DiagnosticConfigFile(
            gateway_inline_path, "inline", "gateway_inline", "inline", None
        ),
        _DiagnosticConfigFile(
            resolved_config_root / "gateway.jsonc",
            "user",
            "gateway",
            "user",
            "gateway_mutable_override",
        ),
        _DiagnosticConfigFile(
            resolved_config_root / "gateway_local.jsonc",
            "user",
            "gateway_local",
            "user_local",
            "gateway_local_mutable_override",
        ),
    )
    workspace_layers = [
        _DiagnosticConfigFile(
            workspace_inline_path, "inline", "workspace_inline", "inline", None
        ),
        _DiagnosticConfigFile(
            resolved_config_root / "workspace.jsonc",
            "user",
            "workspace",
            "user",
            "workspace_mutable_override",
        ),
        _DiagnosticConfigFile(
            resolved_config_root / "workspace_local.jsonc",
            "user",
            "workspace_local",
            "user_local",
            "workspace_local_mutable_override",
        ),
    ]
    resolved_workspace = (
        workspace_root.expanduser().resolve() if workspace_root is not None else None
    )
    if resolved_workspace is not None:
        workspace_layers.append(
            _DiagnosticConfigFile(
                resolved_workspace / ".bkyd" / "workspace.jsonc",
                "workspace",
                "workspace",
                "workspace",
                "workspace_root_mutable_override",
            )
        )

    identities: dict[str, tuple[str | None, str | None]] = {
        "inline": _read_diagnostic_identity(
            load_distribution_id, artifact="runtime_manifest"
        ),
        "user": (user_scope_id(), None),
        "workspace": _read_diagnostic_identity(
            partial(read_workspace_id, resolved_workspace),
            artifact="workspace_identity",
        )
        if resolved_workspace is not None
        else (None, "未选择工作区"),
    }
    gateway_jsonc = _jsonc_domain_diagnostic(
        domain="gateway",
        layers=gateway_layers,
        schema_path=gateway_schema_path,
        schema_scope="user"
        if gateway_schema_path == resolved_config_root / "gateway_schema.jsonc"
        else "inline",
        identities=identities,
    )
    workspace_jsonc = _jsonc_domain_diagnostic(
        domain="workspace",
        layers=tuple(workspace_layers),
        schema_path=workspace_schema_path,
        schema_scope="user"
        if workspace_schema_path == resolved_config_root / "workspace_schema.jsonc"
        else "inline",
        identities=identities,
        workspace_root=resolved_workspace,
    )
    gateway_sqlite = GatewayStateStore.inspect_configuration(gateway_sqlite_path)
    workspace_sqlite = (
        WorkspaceStateStore.inspect_configuration(resolved_workspace)
        if resolved_workspace is not None
        else {
            "selected": False,
            "read_only": True,
            "reason": "未提供 --workspace，未选择 Workspace SQLite",
        }
    )
    workspace_source_owner = WorkspaceSourceOwner.inspect_configuration(
        (
            workspace_source_owner_path
            or resolved_config_root / "workspace-source.sqlite"
        ),
    )
    return {
        "action": "diagnose",
        "read_only": True,
        "migration": {
            "executed": False,
            "backup_created": False,
            "user_layout_migration": "not_run",
            "workspace_layout_migration": (
                "not_selected" if resolved_workspace is None else "not_run"
            ),
        },
        "gateway": {
            "jsonc": gateway_jsonc,
            "sqlite": gateway_sqlite,
        },
        "workspace": {
            "jsonc": workspace_jsonc,
            "sqlite": workspace_sqlite,
            "source_owner": workspace_source_owner,
        },
    }
