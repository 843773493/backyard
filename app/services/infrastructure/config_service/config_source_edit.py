"""精确 workspace 来源的观测、无副作用预检与原候选链保存。"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast, overload
from uuid import uuid4

import portalocker

from app.agents.providers.request_parameters import REQUEST_PARAMETER_PROTOCOL_ALIASES
from app.core.config_migration_guard import require_settled_config_migration
from app.core.config_sources import (
    ConfigSourceLayer,
    StableConfigFile,
    config_revision,
    read_stable_config_file,
    verify_stable_config_file,
)
from app.core.env import get_project_root
from app.core.filesystem import atomic_write
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_identity import read_workspace_id
from app.schemas.internal_v2.config import (
    ConfigDefinitionCopyDTO,
    ConfigDefinitionCopyEditDTO,
    ConfigDefinitionDraft,
    ConfigDefinitionSourcesDTO,
    ConfigDefinitionSyncExportDTO,
    ConfigDefinitionSyncPreviewDTO,
    ConfigDefinitionSyncRequest,
    ConfigPlanModelOptionsDTO,
    ConfigSourceDocumentDTO,
    ConfigSourceEditDTO,
    ConfigSourceEditRequest,
    ConfigSourceFanoutDTO,
    ConfigSourceFanoutWorkspaceDTO,
    ConfigSourceLayerViewDTO,
    ConfigSourceOriginDTO,
    ConfigSourcePreflightDTO,
    ConfigSourceValues,
)
from app.schemas.internal_v2.model_reference import ModelReferenceDTO
from app.services.infrastructure.config import (
    ConfigRestartRequiredError,
    ConfigSnapshot,
)
from app.services.infrastructure.config.definition_sync import (
    export_definition_sync,
    plan_definition_sync,
)
from app.services.infrastructure.config.llm_catalog import CHATGPT_TEMPLATE
from app.services.infrastructure.config.policy import workspace_config_policy
from app.services.infrastructure.config.source_document import (
    copy_model_profile,
    inspect_config_nodes,
    parse_source_text,
    redact_source_payload,
    redact_source_text,
    restore_source_text,
)
from app.services.infrastructure.config.state import (
    ConfigConflictError,
    ConfigPendingCandidateRecord,
    prepare_config_for_persistence,
)
from app.services.infrastructure.config.workspace_plugins import (
    project_workspace_plugin_versions,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    skill_entry_path,
)
from configs.inheritance.values import ResolvedNode, json_pointer, thaw

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService
    from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
    from configs.inheritance import ConfigGraph

_WORKSPACE_SOURCE = "workspace_root_mutable_override"


class ConfigSourceEditMixin:
    def _candidate_waiting_for_explicit_action(self) -> bool:
        service = cast("ConfigService", self)
        store = service._workspace_state_store
        if store is None:
            return False
        candidate = store.get_pending_config_candidate(config_domain=service._CONFIG_DOMAIN)
        if candidate is None or candidate.state in {"candidate_validated", "active", "discarded"}:
            return False
        if candidate.state in {"pending_restart", "recovery_required"} and service._restart_defaults_changed(candidate):
            return True
        if candidate.source_edit is None:
            return False
        source_key = candidate.source_edit.get("source_key")
        if not isinstance(source_key, str) or not self._source_writable(source_key):
            return False
        for key, detail in candidate.source_baseline.items():
            if not isinstance(detail, dict):
                return False
            if detail["layer"] == "inline":
                continue
            path, _, _ = self._source_target(key)
            if path is None:
                continue
            file = read_stable_config_file(path)
            if (file.presence, file.digest) != (detail.get("presence"), detail.get("layer_digest")):
                return False
            if key == source_key and file.digest != candidate.source_edit.get("file_digest"):
                return False
        return True

    def _source_fanout(self, source_key: str, generation: int | None = None) -> ConfigSourceFanoutDTO | None:
        service = cast("ConfigService", self)
        owner = service._source_owner
        shared_key = service._shared_source_key(source_key)
        if shared_key is None or owner is None:
            return None
        generation = generation if generation is not None else owner.high_water_mark(source_key=shared_key)
        if generation == 0:
            return None
        records = owner.list_fanout(source_generation=generation, source_key=shared_key)
        workspaces = [ConfigSourceFanoutWorkspaceDTO(workspace_id=record.workspace_id,
            status=record.status, layer_revision=record.layer_revision, layer_digest=record.layer_digest,
            result=record.result, error=record.error) for record in records]
        return ConfigSourceFanoutDTO(source_generation=generation,
            fanout_id=owner.get(source_key=shared_key, source_generation=generation).fanout_id,
            result=("unobserved" if not records else "applied" if all(record.status == "applied" for record in records)
                    else "fanout_partial"), workspaces=workspaces)

    def _saved_source_edit_candidate(self, snapshot: ConfigSnapshot) -> ConfigPendingCandidateRecord | None:
        """watcher 只认领原文件中已有、且完整基线仍吻合的来源意图。"""
        service = cast("ConfigService", self)
        root, store = service._workspace_root, service._workspace_state_store
        if root is None or store is None:
            return None
        pending = store.list_unfinished_source_edit_candidates(config_domain=service._CONFIG_DOMAIN, candidate_digest=snapshot.revision)
        if not pending:
            return None
        active = store.get_active_config_snapshot(service._CONFIG_DOMAIN)
        baseline, _, _, _ = service._source_baseline(snapshot)
        if active is None:
            return None
        payload = prepare_config_for_persistence(snapshot.to_dict())
        for candidate in pending:
            intent = candidate.source_edit
            if intent is None or not self._source_writable(str(intent.get("source_key"))):
                continue
            source_key = str(intent["source_key"])
            path, _, _ = self._source_target(source_key)
            assert path is not None
            file = read_stable_config_file(path)
            selected = baseline.get(source_key)
            if not isinstance(selected, dict) or file.digest != intent["file_digest"]:
                continue
            base_revision = intent["base_layer_revision"]
            target_revision = (int(base_revision) if isinstance(base_revision, int) else 0) + (intent["base_layer_digest"] != intent["file_digest"])
            if (active.active_revision, active.effective_digest) != (intent["expected_active_revision"], intent["expected_active_digest"]):
                continue
            if (selected.get("layer_revision"), selected.get("layer_digest")) != (target_revision, intent["file_digest"]):
                continue
            if candidate.payload == payload and candidate.matches_source_edit_import(baseline, source_key=source_key):
                verify_stable_config_file(file)
                service._validate_workspace_session_defaults(snapshot)
                return candidate
        return None

    def _source_target(
        self, source_key: str, *, locations: Mapping[Path, tuple[str, ConfigSourceLayer]] | None = None,
    ) -> tuple[Path | None, Path, WorkspaceStateStore]:
        service = cast("ConfigService", self)
        root, store = service._workspace_root, service._workspace_state_store
        if root is None or store is None or store.workspace_root != root:
            raise ValueError("来源编辑需要已绑定精确工作区的配置 owner")
        if source_key == service._RUNTIME_OVERRIDE_CONFIG_KEY:
            return None, root, store
        # 固定入口按当前路径解析，旧候选图只用于定位引用引入的额外来源。
        if locations is None:
            locations = service._source_locations()
        for path, (key, _) in locations.items():
            if key == source_key:
                return path, root, store
        candidate = getattr(service, "_candidate_source_graph", None)
        active = service._require_snapshot().graph if service._snapshot_store.has_snapshot() else None
        for graph in (candidate, active):
            if graph is not None:
                for uri, path in graph.source_locations.items():
                    if graph.source_keys[uri] == source_key:
                        return path, root, store
        raise ValueError("未知配置来源")

    def _source_writable(self, source_key: str, *, snapshot: ConfigSnapshot | None = None) -> bool:
        service = cast("ConfigService", self)
        snapshot = snapshot if snapshot is not None else service._require_snapshot()
        return source_key not in {"inline", service._RUNTIME_OVERRIDE_CONFIG_KEY} and any(
            detail.source_key == source_key for detail in snapshot.source_details)

    def get_settings_submission(self, gateway_id: str, operation_id: str) -> ConfigSourceDocumentDTO | None:
        """预览已消费时，仅按原操作定位来源，再由文档入口核验完整目标身份。"""
        service = cast("ConfigService", self)
        store = service._workspace_state_store
        if store is None:
            raise ValueError("设置回执需要已绑定的工作区")
        candidate = store.get_pending_config_candidate(config_domain=service._CONFIG_DOMAIN, idempotency_key=operation_id)
        if candidate is None or candidate.source_edit is None:
            return None
        return self.get_source_document(gateway_id=gateway_id, source_key=str(candidate.source_edit["source_key"]),
                                        idempotency_key=operation_id)

    def settings_receipt(self, gateway_id: str, operation_id: str, source_key: str) -> dict[str, object]:
        """只读核实原工作区设置提交。没有证据时不尝试写入或推断成功。"""
        document = self.get_source_document(
            gateway_id=gateway_id, source_key=source_key, idempotency_key=operation_id,
        )
        edit = document.edit
        if edit is None:
            return {"operation_id": operation_id, "state": "unknown"}
        return {"operation_id": operation_id, "state": edit.state, "saved": edit.source_saved,
                "imported": edit.layer_imported, "restart_required": document.status.restart_required}

    def setting_schema(self) -> dict:
        """设置页和只读字段查找共用实际约束，查找不组装编辑文档。"""
        service = cast("ConfigService", self)
        schema = service._load_schema()
        definitions = schema["$defs"]
        parameter_schema = {**definitions["modelRequestParameters"],
                            "x-protocol-key-aliases": REQUEST_PARAMETER_PROTOCOL_ALIASES}
        return {**schema, "$defs": {**definitions, "modelRequestParameters": parameter_schema}}

    @overload
    def get_source_document(
        self, *, source_key: str, gateway_id: str, values_only: Literal[True],
    ) -> ConfigSourceValues: ...

    @overload
    def get_source_document(
        self, *, source_key: str, gateway_id: str, idempotency_key: str | None = None,
        values_only: Literal[False] = False,
    ) -> ConfigSourceDocumentDTO: ...

    def get_source_document(
        self, *, source_key: str, gateway_id: str, idempotency_key: str | None = None, values_only: bool = False,
    ) -> ConfigSourceValues:
        if values_only and idempotency_key is not None:
            raise ValueError("查询提交回执需要完整来源文档")
        service = cast("ConfigService", self)
        locations = service._source_locations()
        _, root, store = self._source_target(source_key, locations=locations)
        if not service._snapshot_store.has_snapshot():
            raise RuntimeError("来源读取要求工作区已完成初始化")
        workspace_id = read_workspace_id(root)
        source_effective, source_payloads, files, baseline, graph = service._read_saved_source_view(
            values_only=values_only, locations=locations,
        )
        if source_key not in files and source_key != service._RUNTIME_OVERRIDE_CONFIG_KEY:
            raise ConfigConflictError("配置来源已不在当前入口实际依赖中")
        file = files.get(source_key)
        path = file.path if file is not None else None
        selected = next((node for node in graph.resolve_scope().chain
                         if node.location.path == path and not node.location.pointer), None)
        inherited = selected.parent.settings if selected is not None and selected.parent is not None else {}
        inherited_payload = {**inherited.get("workspace", {}),
            **({"network": inherited["network"]} if "network" in inherited else {})}
        with service.publication_lock:
            # 工具可能仍固定着提交前的执行快照。来源回读必须使用已发布版本及其实际来源。
            snapshot = service.get_active_snapshot()
            status, active_digest = service._read_status_document()
        values = {
            "gateway_id": gateway_id, "workspace_id": workspace_id, "source_key": source_key,
            "writable": self._source_writable(source_key, snapshot=snapshot),
            "active_digest": active_digest,
            "effective": redact_source_payload(project_workspace_plugin_versions(dict(snapshot.read_only))),
            "source_effective": redact_source_payload(project_workspace_plugin_versions(source_effective)),
            "source_inherited": redact_source_payload(inherited_payload),
            "active_origins": snapshot.source_origins(),
            "tool_network": snapshot.tool_network_summary(),
            "status": status,
        }
        if values_only:
            return ConfigSourceValues(**values)
        details = {key: (service._source_identity(item.path, locations=locations)[1], index)
                   for index, (key, item) in enumerate(files.items())}
        details[service._RUNTIME_OVERRIDE_CONFIG_KEY] = ("runtime_override", len(details))
        layer, _ = details[source_key]
        text = (file.raw_bytes.decode("utf-8") if file is not None and file.raw_bytes is not None
                else json.dumps({"ui": service._runtime_config_overrides}) if path is None else "{}\n")
        record = store.get_source_layer(source_key)
        edit = None
        fanout_generation = None
        if idempotency_key is not None:
            pending = store.get_pending_config_candidate(
                config_domain=service._CONFIG_DOMAIN, idempotency_key=idempotency_key,
            )
            if pending is not None and pending.source_edit is not None:
                intent = pending.source_edit
                if (intent.get("gateway_id"), intent.get("workspace_id"), intent.get("source_key")) != (gateway_id, workspace_id, source_key):
                    raise ConfigConflictError("来源提交身份不属于请求的 Gateway／工作区／来源")
                edit = ConfigSourceEditDTO(
                    idempotency_key=pending.idempotency_key, candidate_id=pending.candidate_id,
                    state=pending.state, file_digest=str(intent["file_digest"]),
                    source_saved=intent.get("stage") == "imported" or (file is not None and file.digest == intent["file_digest"]),
                    layer_imported=intent.get("stage") == "imported" or (record is not None and record.layer_digest == intent["file_digest"]),
                )
                submitted_source = pending.source_baseline.get(source_key)
                if intent.get("stage") == "imported" and isinstance(submitted_source, dict):
                    generation = submitted_source.get("source_generation")
                    if isinstance(generation, int):
                        fanout_generation = generation
        inherited_origins = []
        if selected is not None and selected.parent is not None:
            def task_leaf_paths(value: object, path: tuple[str, ...]) -> Iterator[tuple[str, ...]]:
                if not isinstance(value, Mapping) or not value:
                    yield path
                else:
                    for name, child in value.items():
                        yield from task_leaf_paths(child, (*path, name))

            workspace = cast(Mapping[str, object], inherited.get("workspace", {}))
            llm = cast(Mapping[str, object], workspace.get("llm", {}))
            for prefix, definitions in (
                (("agents",), cast(Mapping[str, Mapping], workspace.get("agents", {}))),
                (("llm", "providers"), cast(Mapping[str, Mapping], llm.get("providers", {}))),
                (("llm", "model_plans"), cast(Mapping[str, Mapping], llm.get("model_plans", {}))),
            ):
                for identity in definitions:
                    path = (*prefix, identity)
                    fields = [path]
                    if prefix == ("llm", "model_plans"):
                        fields.extend((*path, field) for field in ("primary", "fallbacks") if field in definitions[identity])
                    if prefix == ("agents",):
                        if "model_plan_id" in definitions[identity]:
                            fields.append((*path, "model_plan_id"))
                        if "derived_tasks" in definitions[identity]:
                            tasks_path = (*path, "derived_tasks")
                            fields.extend(task_leaf_paths(definitions[identity]["derived_tasks"], tasks_path))
                    for field_path in fields:
                        origin = selected.parent.origins.locate(("workspace", *field_path))
                        inherited_origins.append(ConfigSourceOriginDTO(
                            path=json_pointer(field_path), source_key=graph.source_keys[origin.source_uri], shadowed_sources=[],
                        ))
        return ConfigSourceDocumentDTO(
            **values, layer=layer,
            jsonc=redact_source_text(text, payload=source_payloads[source_key] if file is not None else None),
            file_presence=file.presence if file is not None else "absent",
            file_digest=file.digest if file is not None else None,
            layer_revision=record.layer_revision if record is not None else None,
            layer_digest=record.layer_digest if record is not None else None,
            source_generation=record.source_generation if record is not None else None,
            active_revision=status.active_revision,
            json_schema=self.setting_schema(),
            source_inherited_origins=inherited_origins,
            voice_models=service._llm_resolution.list_configured_voice_models(graph.at_scope(selected) if selected else graph),
            nodes=inspect_config_nodes(graph, graph.nodes),
            layers=[ConfigSourceLayerViewDTO(
                source_key=key, layer=details[key][0], precedence=details[key][1],
                writable=self._source_writable(key, snapshot=snapshot),
                payload=cast(dict[str, object], redact_source_payload(payload)),
            ) for key, payload in source_payloads.items()],
            origins=[ConfigSourceOriginDTO.model_validate(origin) for origin in service._graph_origins(graph)],
            source_baseline=baseline,
            edit=edit, fanout=self._source_fanout(source_key, fanout_generation),
        )

    def _check_source_edit(
        self, source_key: str, gateway_id: str, request: ConfigSourceEditRequest,
        accepted: ConfigPendingCandidateRecord | None = None,
    ) -> StableConfigFile:
        service = cast("ConfigService", self)
        path, root, store = self._source_target(source_key)
        if path is None:
            raise ValueError("配置来源没有文件正文")
        if (request.gateway_id != gateway_id or request.workspace_id != read_workspace_id(root)
                or request.source_key != source_key):
            raise ConfigConflictError("编辑目标与请求的 Gateway／工作区／来源不一致")
        file = read_stable_config_file(path)
        baseline = (file.digest, *store.get_source_edit_baseline(source_key, service._CONFIG_DOMAIN))
        expected = (request.base_file_digest, request.base_layer_revision, request.base_layer_digest,
                    request.expected_active_revision, request.expected_active_digest)
        if accepted is not None and accepted.source_edit is not None:
            intent = accepted.source_edit
            base_revision, base_digest = intent["base_layer_revision"], intent["base_layer_digest"]
            target_revision = (int(base_revision) if isinstance(base_revision, int) else 0) + (base_digest != intent["file_digest"])
            allowed_layers = {(base_revision, base_digest), (target_revision, intent["file_digest"])}
            allowed_files = {intent["base_file_digest"], intent["file_digest"]}
            if intent.get("stage") == "imported":
                allowed_layers = {(target_revision, intent["file_digest"])}
                allowed_files = {intent["file_digest"]}
            if (baseline[0] in allowed_files and baseline[1:3] in allowed_layers
                    and baseline[3:] == (intent["expected_active_revision"], intent["expected_active_digest"])):
                return file
        elif baseline == expected:
            return file
        raise ConfigConflictError("来源文件、层或 active 的 CAS 基线已改变，请重新读取原目标")

    def _preflight_source_edit(
        self, source_key: str, gateway_id: str, request: ConfigSourceEditRequest,
        accepted: ConfigPendingCandidateRecord | None = None,
    ) -> tuple[str, ConfigSnapshot]:
        service = cast("ConfigService", self)
        if not self._source_writable(source_key):
            raise ValueError("此来源未提供文件 writer，只允许读取")
        file = self._check_source_edit(source_key, gateway_id, request, accepted)
        original = file.raw_bytes.decode("utf-8") if file.raw_bytes is not None else "{}\n"
        # 已接受的同一请求在 replace 后恢复时，原文件就是已保存正文；不再用旧下标重放草稿。
        text = (original if accepted is not None and accepted.source_edit is not None
                and file.digest == accepted.source_edit["file_digest"] else restore_source_text(
                    request.jsonc, original,
                ))
        candidate = service._build_candidate_snapshot(source_override=(source_key, parse_source_text(text)),
            import_sources=False)
        if not any(source.source_key == source_key for source in candidate.source_details):
            raise ConfigConflictError("编辑后来源已不在实际父链中，拒绝写入退役来源")
        # 按实际生效的连接核对目的地。未变更的绑定不阻塞其他设置，模型覆盖和间接引用同样核对。
        active = service.get_active_snapshot()
        previous = service.prepare_workspace_connections(active.graph, active.read_only)
        for identity, node in service.prepare_workspace_connections(candidate.graph, candidate.read_only).items():
            options = node.settings["model_options"]
            if not options.get("auth") or options["endpoint"].rstrip("/") == CHATGPT_TEMPLATE[0]:
                continue
            prior = previous[identity].settings["model_options"] if identity in previous else {}
            if any(prior.get(key) != options.get(key) for key in ("endpoint", "auth", "custom_llm_provider")):
                raise ValueError("Codex 登录凭据只可用于官方服务地址")
        groups = candidate.read_only["resources"]["skill_sources"]["bundled_groups"]
        added = set(groups).difference(service.get_bundled_skill_groups())
        if added:
            root = get_project_root() / "resources" / "skills"
            if root.is_symlink():
                raise ValueError("发行包 Skill 根目录不允许 symlink")
            for group in sorted(added):
                try:
                    skill_entry_path(root / group, reference=f"skill={group}", required=True)
                except RuntimeError as exc:
                    raise ValueError(str(exc)) from exc
        verify_stable_config_file(file)
        return text, candidate

    def inspect_source_plan_models(
        self, *, source_key: str, plan_id: str, gateway_id: str, request: ConfigSourceEditRequest | None,
    ) -> list[ConfigPlanModelOptionsDTO]:
        """读取所选方案的成员模型参数；继承范围止于该来源。"""
        service = cast("ConfigService", self)
        graph = self._definition_graph(source_key, gateway_id, request)
        result = service._llm_resolution.inspect_plan_models(graph, plan_id)
        for dependency in graph.dependencies.values():
            verify_stable_config_file(dependency)
        return result

    def _definition_graph(
        self, source_key: str, gateway_id: str, request: ConfigSourceEditRequest | None,
        *, locations: Mapping[Path, tuple[str, ConfigSourceLayer]] | None = None,
    ) -> ConfigGraph:
        """在实际写入层合并本批定义，允许本批补齐草稿中尚未满足的引用。"""
        service = cast("ConfigService", self)
        if locations is None:
            locations = service._source_locations()
        overrides = {}
        if request is None:
            path, _, _ = self._source_target(source_key, locations=locations)
            if path is None:
                raise ValueError("配置来源没有文件正文")
            require_settled_config_migration(path)
            file = read_stable_config_file(path)
            if file.raw_bytes is None:
                raise ValueError("配置来源尚未保存")
        else:
            if not self._source_writable(source_key):
                raise ValueError("此来源只允许读取已保存的定义")
            file = self._check_source_edit(source_key, gateway_id, request)
            original = file.raw_bytes.decode("utf-8") if file.raw_bytes is not None else "{}\n"
            if request.jsonc != original or file.raw_bytes is None:
                overrides[service._source_uri_for_path(file.path, locations=locations)] = parse_source_text(restore_source_text(request.jsonc, original))

        def read_source(path: Path) -> StableConfigFile:
            require_settled_config_migration(path)
            return file if path == file.path else read_stable_config_file(path)

        return service._build_source_graph(
            entry=file.path, runtime_override={}, locations=locations,
            document_overrides=overrides,
            read_source=read_source,
        )

    def _verify_definition_sources(
        self, graph: ConfigGraph, locations: Mapping[Path, tuple[str, ConfigSourceLayer]],
    ) -> None:
        service = cast("ConfigService", self)
        for uri, source in graph.source_documents.items():
            path = graph.source_locations[uri]
            key, layer = service._source_identity(path, locations=locations)
            service._validate_source_layer(source, key, layer)
            verify_stable_config_file(graph.dependencies[path])

    def list_definition_sources(self, *, gateway_id: str) -> ConfigDefinitionSourcesDTO:
        """仅列出可选择的已保存来源，不向选择器传输配置正文、profile 或本机目录。"""
        service = cast("ConfigService", self)
        locations = service._source_locations()
        _, root, _ = self._source_target(_WORKSPACE_SOURCE, locations=locations)
        graph = self._definition_graph(_WORKSPACE_SOURCE, gateway_id, None, locations=locations)
        chain = [node for node in graph.resolve_scope().chain if not node.location.pointer]
        nodes = inspect_config_nodes(graph, chain)
        layers = {}
        for node, member in zip(nodes, chain, strict=True):
            file = graph.dependencies[member.location.path]
            node.reference = file.path.name
            if file.presence == "present":
                layers[node.source_key] = service._source_identity(file.path, locations=locations)[1]
        self._verify_definition_sources(graph, locations)
        return ConfigDefinitionSourcesDTO(gateway_id=gateway_id, workspace_id=read_workspace_id(root),
                                          nodes=nodes, layer_by_key=layers)

    def read_definition_sync(
        self, *, source_key: str, gateway_id: str, selections: list[str], expected_revision: str | None,
    ) -> ConfigDefinitionSyncExportDTO:
        service = cast("ConfigService", self)
        locations = service._source_locations()
        _, root, _ = self._source_target(_WORKSPACE_SOURCE, locations=locations)
        # 导入只解析已保存父链和选中层的模型引用，不展开其它层的方案或运行时覆盖。
        saved = self._definition_graph(_WORKSPACE_SOURCE, gateway_id, None, locations=locations)
        scope = next((node for node in saved.resolve_scope().chain
                      if not node.location.pointer and saved.source_keys[node.origins.origin.source_uri] == source_key), None)
        if scope is None:
            raise ValueError("请选择实际声明工作区设置的配置来源")
        graph = saved.at_scope(scope)
        # 目录和选择共用同一组依赖，包含父链外由 config_ref 引用的文件。
        service.prepare_workspace_connections(graph, graph.resolve_scope().settings["workspace"])
        paths = {node.location.path for node in graph.nodes}
        revision = config_revision({uri: graph.dependencies[path].digest for uri, path in graph.source_locations.items()
                                    if path in paths})
        if (selections or expected_revision is not None) and expected_revision != revision:
            raise ConfigConflictError("导入来源或其父级在选择后发生变化，请重新选择配置")
        labels, definitions, omitted = (export_definition_sync(graph, selections)
                                        if selections or expected_revision is None else ({}, {}, []))
        self._verify_definition_sources(graph, locations)
        return ConfigDefinitionSyncExportDTO(gateway_id=gateway_id, workspace_id=read_workspace_id(root),
                                             source_key=source_key, labels=labels, definitions=definitions,
                                             source_revision=revision, omitted_paths=omitted)

    async def preview_definition_sync(
        self, *, source_key: str, gateway_id: str, request: ConfigDefinitionSyncRequest,
    ) -> ConfigDefinitionSyncPreviewDTO:
        def prepare() -> tuple[ConfigDefinitionDraft, tuple[StableConfigFile, ...]]:
            graph = self._definition_graph(source_key, gateway_id, request.intent)
            batch = {request.kind: request.definitions, **request.related_definitions}
            result = plan_definition_sync(graph, batch, request.intent.jsonc)
            return result, tuple(graph.dependencies.values())

        result, inputs = await run_sync_shielded(prepare)
        # 只消费候选校验，不向预览重新生成整份来源编辑器、Schema、语音目录。
        intent = request.intent.model_copy(update={"jsonc": result.jsonc})
        candidate = await self.preflight_source_snapshot(source_key=source_key, gateway_id=gateway_id, request=intent)

        def verify_preview() -> ConfigDefinitionSyncPreviewDTO:
            active = cast("ConfigService", self).get_active_snapshot()
            self._check_source_edit(source_key, gateway_id, intent)
            if active.revision != intent.expected_active_digest:
                raise ConfigConflictError("预览期间目标生效版本已改变，请重新预览")
            # 计划与最终候选可能经由不同的引用读到不同的依赖，须同时核对。
            for dependency in dict.fromkeys((*inputs, *candidate.graph.dependencies.values())):
                verify_stable_config_file(dependency)
            policy = workspace_config_policy()
            paths = policy.changed_paths(thaw(active.effective_values), thaw(candidate.effective_values))
            # 来源编辑可能写入整个新对象，按最终逐叶来源展示实际被下层覆盖的成员。
            edited = {path.removeprefix("/settings/workspace") for path in result.changed_paths}
            shadowed = [
                item["path"] for item in candidate.source_origins()
                if source_key in item["shadowed_sources"]
                and any(item["path"] == path or item["path"].startswith(path + "/") for path in edited)
            ]
            return ConfigDefinitionSyncPreviewDTO(
                **result.model_dump(), candidate_digest=candidate.revision, shadowed_paths=shadowed,
                effective_paths=paths, restart_paths=policy.restart_paths(paths),
            )

        return await run_sync_shielded(verify_preview)

    def _build_probe_draft_snapshot(self, *, source_key: str, jsonc: str, expected_source_baseline) -> ConfigSnapshot:
        service = cast("ConfigService", self)
        _, _, files, baseline, _ = service._read_saved_source_view()
        if expected_source_baseline != baseline:
            raise ConfigConflictError("参与来源的文件或版本已改变，请重新读取原来源后显式重试")
        if source_key not in files:
            raise ValueError("草稿探测必须选择实际参与的文件来源")
        file = files[source_key]
        original = file.raw_bytes.decode("utf-8") if file.raw_bytes is not None else "{}\n"
        frozen = {item.path: item for item in files.values()}
        snapshot = service._build_candidate_snapshot(import_sources=False,
            source_override=(source_key, parse_source_text(restore_source_text(jsonc, original))), frozen_files=frozen)
        for dependency in snapshot.graph.dependencies.values():
            verify_stable_config_file(dependency)
        return snapshot

    async def preflight_source_snapshot(
        self, *, source_key: str, gateway_id: str, request: ConfigSourceEditRequest,
    ) -> ConfigSnapshot:
        """来源编辑与受限设置预览共享同一次候选校验，正文只在配置模块使用。"""
        service = cast("ConfigService", self)
        _, candidate = await run_sync_shielded(self._preflight_source_edit, source_key, gateway_id, request)
        await service._validate_gateway_workspace_plugin_bindings(
            previous=service._require_snapshot(), candidate=candidate, candidate_id=request.idempotency_key,
            gateway_id=gateway_id,
        )
        with service._mcp_configuration_guard(service._require_snapshot().to_dict(), candidate.to_dict()):
            pass
        return candidate

    async def preflight_source_edit(
        self, *, source_key: str, gateway_id: str, request: ConfigSourceEditRequest,
        model_ref: ModelReferenceDTO | None = None, provider_id: str | None = None,
    ) -> ConfigSourcePreflightDTO:
        service = cast("ConfigService", self)
        candidate = await self.preflight_source_snapshot(source_key=source_key, gateway_id=gateway_id, request=request)
        document = await run_sync_shielded(self.get_source_document, source_key=source_key, gateway_id=gateway_id)
        active = service.get_active_snapshot()
        # 预检和回读之间可以有其它编辑，不能把旧候选的差异挂在新的提交基线上。
        if (document.file_digest, document.layer_revision, document.layer_digest,
            document.active_revision, document.active_digest) != (
            request.base_file_digest, request.base_layer_revision, request.base_layer_digest,
            request.expected_active_revision, request.expected_active_digest,
        ) or active.revision != document.active_digest:
            raise ConfigConflictError("预检期间来源文件、层或 active 的 CAS 基线已改变，请重新读取原目标")
        active_config = active.to_dict()
        if provider_id is None and model_ref is not None:
            provider_id = model_ref.provider_id
        active_models = (active_config["llm"]["providers"].get(model_ref.provider_id, {}).get("models", {})
                         if model_ref is not None else {})
        candidate_graph = candidate.graph
        path, _, _ = self._source_target(source_key)
        scope = next((node for node in candidate_graph.resolve_scope().chain
                      if node.location.path == path and not node.location.pointer), None)
        return ConfigSourcePreflightDTO(
            document=document,
            candidate=cast(dict[str, object], redact_source_payload(candidate.to_dict())),
            candidate_digest=candidate.revision,
            changed_paths=list(workspace_config_policy().changed_paths(
                thaw(active.effective_values), thaw(candidate.effective_values)
            )),
            model_options=service._llm_resolution.inspect_model_reference(candidate.graph, model_ref)
                if model_ref is not None else None,
            active_model_options=service._llm_resolution.inspect_model_reference(active.graph, model_ref)
                if model_ref is not None and model_ref.model_id in active_models else None,
            provider_options=service._llm_resolution.inspect_provider(candidate.graph, provider_id)
                if provider_id is not None else None,
            active_provider_options=service._llm_resolution.inspect_provider(active.graph, provider_id)
                if provider_id is not None and provider_id in active_config["llm"]["providers"] else None,
            voice_models=service._llm_resolution.list_configured_voice_models(
                candidate_graph.at_scope(scope) if scope else candidate_graph),
        )

    def prepare_definition_copy(
        self, *, source_key: str, gateway_id: str, request: ConfigSourceEditRequest,
        provider_id: str, model_id: str | None, name: str,
    ) -> ConfigDefinitionCopyDTO:
        """从同一候选图生成一次可撤销的草稿编辑。"""
        name = name.strip()
        if not name:
            raise ValueError("复制名称不能为空")
        _, candidate = self._preflight_source_edit(source_key, gateway_id, request)
        graph = candidate.graph
        providers = graph.resolve_scope().settings["workspace"]["llm"]["providers"]
        if provider_id not in providers:
            raise ValueError(f"Provider 不存在: {provider_id}")
        provider = providers[provider_id]
        provider_path = ["settings", "workspace", "llm", "providers"]
        edits: list[ConfigDefinitionCopyEditDTO] = []
        copied_provider = provider_id if model_id is not None else f"provider-{uuid4()}"

        def profile_ref(node: ResolvedNode, config_ref: str, prefix: str) -> str:
            settings = copy_model_profile(graph, node, config_ref, source_key)
            if model_id is None and settings.get("extends") == f"context:provider/{provider_id}":
                settings["extends"] = f"context:provider/{copied_provider}"
            profile = f"{prefix}-{uuid4()}"
            edits.append(ConfigDefinitionCopyEditDTO(path=["profiles", profile], value=settings))
            return f"#/profiles/{profile}"

        def copy_model(key: str) -> dict[str, object]:
            model = cast(dict[str, object], thaw(provider["models"][key]))
            model["config_ref"] = profile_ref(graph.resolve_model(provider_id, key), model["config_ref"], "model")
            return model

        copied_model = None
        if model_id is not None:
            if model_id not in provider["models"]:
                raise ValueError(f"模型不存在: {provider_id}/{model_id}")
            copied_model = (name if re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", name) and name not in provider["models"]
                            else f"model-{uuid4()}")
            path = [*provider_path, provider_id, "models", copied_model]
            value = {**copy_model(model_id), "name": name}
        else:
            path = [*provider_path, copied_provider]
            value = {
                "name": name,
                "config_ref": profile_ref(graph.resolve_provider(provider_id), provider["config_ref"], "provider"),
                "models": {key: copy_model(key) for key in provider["models"]},
            }
        edits.append(ConfigDefinitionCopyEditDTO(path=path, value=value))
        for dependency in graph.dependencies.values():
            verify_stable_config_file(dependency)
        return ConfigDefinitionCopyDTO(provider_id=copied_provider, model_id=copied_model, edits=edits)

    async def save_source_edit(
        self, *, source_key: str, gateway_id: str, request: ConfigSourceEditRequest,
        expected_candidate_digest: str | None = None,
        expected_model_plan_overrides: tuple[tuple[str, str | None], ...] = (),
    ) -> ConfigSourceDocumentDTO:
        service = cast("ConfigService", self)
        path, _, store = self._source_target(source_key)
        if not self._source_writable(source_key) or path is None:
            raise ValueError("此来源未提供文件 writer，只允许读取")
        request_digest = config_revision(request.model_dump())
        pending = store.get_pending_config_candidate(
            config_domain=service._CONFIG_DOMAIN, idempotency_key=request.idempotency_key,
        )
        if pending is not None:
            if pending.source_edit is None or pending.source_edit.get("request_digest") != request_digest:
                raise ConfigConflictError("来源编辑幂等键已绑定其它请求")
            if pending.state != "candidate_validated" or store.get_config_apply_claim(config_domain=service._CONFIG_DOMAIN) is not None:
                return await run_sync_shielded(self.get_source_document, source_key=source_key,
                                               gateway_id=gateway_id, idempotency_key=request.idempotency_key)
        previous_file = read_stable_config_file(path)
        previous_source = parse_source_text(
            previous_file.raw_bytes.decode("utf-8") if previous_file.raw_bytes is not None else "{}\n"
        )
        text, candidate = await run_sync_shielded(self._preflight_source_edit, source_key, gateway_id, request, pending)
        if expected_candidate_digest is not None and candidate.revision != expected_candidate_digest:
            raise ConfigConflictError("预览候选已变化，请重新预览")
        verify_stable_config_file(previous_file)

        # 原校验入口按绑定／参数变化判断；空参数也不能绕过写文件前的版本准入。
        previous = service._require_snapshot()
        await service._validate_gateway_workspace_plugin_bindings(
            previous=previous, candidate=candidate, candidate_id=request.idempotency_key,
            gateway_id=gateway_id,
        )
        intent: dict[str, object] = pending.source_edit if pending is not None else {
                  "gateway_id": gateway_id, "workspace_id": request.workspace_id,
                  "source_key": source_key, "request_digest": request_digest, "file_digest": sha256(text.encode("utf-8")).hexdigest(),
                  "stage": "accepted", "base_file_digest": request.base_file_digest,
                  "base_layer_revision": request.base_layer_revision, "base_layer_digest": request.base_layer_digest,
                  "expected_active_revision": request.expected_active_revision, "expected_active_digest": request.expected_active_digest}
        assert intent is not None

        saved = False

        def save() -> bool:
            nonlocal saved
            # 继承方案的预览还需阻止工作区默认值在复核与写入之间被切换。
            with (
                portalocker.Lock(str(path) + ".lock", mode="a", flags=portalocker.LOCK_EX | portalocker.LOCK_NB),
                service.publication_lock if expected_model_plan_overrides else nullcontext(),
            ):
                accepted = store.get_pending_config_candidate(config_domain=service._CONFIG_DOMAIN, idempotency_key=request.idempotency_key)
                claim = store.get_config_apply_claim(config_domain=service._CONFIG_DOMAIN)
                if accepted is not None:
                    if accepted.source_edit is None or accepted.source_edit.get("request_digest") != request_digest:
                        raise ConfigConflictError("来源编辑幂等键已绑定其它请求")
                    if accepted.state != "candidate_validated" or claim is not None:
                        return False
                elif claim is not None:
                    raise ConfigConflictError("已有配置 apply claim，禁止接受另一来源 intent")
                # 配置图已冻结并预检；提交前只重查期间可能变化的本地默认值。
                service._validate_workspace_session_defaults(candidate, expected_model_plan_overrides)
                file = self._check_source_edit(source_key, gateway_id, request, accepted)
                if file.path != path:
                    raise ConfigConflictError("配置来源路径已改变，请重新读取原目标")
                if expected_candidate_digest is not None:
                    service._verify_snapshot_sources(candidate)
                if accepted is None:
                    service._prepare_candidate(service._require_snapshot(), candidate, idempotency_key=request.idempotency_key, source_edit=intent)
                verify_stable_config_file(file)
                if file.digest != intent["file_digest"]:
                    atomic_write(file.path, text.encode("utf-8"))
                shared_key = service._shared_source_key(source_key)
                if shared_key is not None and service._source_owner is not None:
                    service._source_owner.observe(uri=service._source_uri_for_path(file.path), presence="present",
                        layer_digest=str(intent["file_digest"]), origin="source-writer", source_key=shared_key)
                saved = True
                return True

        try:
            with service._mcp_configuration_guard(previous.to_dict(), candidate.to_dict()):
                if service._mcp_plugin_preparation is not None:
                    self._check_source_edit(source_key, gateway_id, request, pending)
                    service._cancel_disabled_plugin_preparation(candidate)
                await service.reload(candidate_applier=service._candidate_applier, idempotency_key=request.idempotency_key,
                                  before_build=save, source_edit=intent)
        except ConfigRestartRequiredError:
            # 来源保存已完成；pending/restart 仍由原状态机持有，不伪造 active。
            pass
        finally:
            if saved:
                # 移出文件锁和配置提交区，按实际生效、待应用及来源重新核对引用。
                await run_sync_shielded(service._remove_released_plugin_private_inputs, previous_source)
        return await run_sync_shielded(self.get_source_document, source_key=source_key,
                                       gateway_id=gateway_id, idempotency_key=request.idempotency_key)

    async def retry_source_edit(
        self, *, source_key: str, gateway_id: str, idempotency_key: str,
    ) -> ConfigSourceDocumentDTO:
        """显式重试原来源候选；不改写文件，也不重放结果未知的副作用。"""
        service = cast("ConfigService", self)
        _, root, store = self._source_target(source_key)
        pending = store.get_pending_config_candidate(config_domain=service._CONFIG_DOMAIN, idempotency_key=idempotency_key)
        if pending is None or pending.source_edit is None or pending.state not in {"rejected", "candidate_validated"}:
            raise ConfigConflictError("仅可显式重试原来源的未应用候选")
        intent = pending.source_edit
        if (intent.get("gateway_id"), intent.get("workspace_id"), intent.get("source_key")) != (gateway_id, read_workspace_id(root), source_key):
            raise ConfigConflictError("来源重试不属于请求的 Gateway／工作区／来源")

        def retry() -> bool:
            if store.get_config_apply_claim(config_domain=service._CONFIG_DOMAIN) is not None:
                raise ConfigConflictError("已有配置 apply claim，不能重试来源候选")
            snapshot = service._build_candidate_snapshot(import_sources=False)
            saved = self._saved_source_edit_candidate(snapshot)
            if saved is None or saved.candidate_id != pending.candidate_id:
                raise ConfigConflictError("原来源候选的文件、层或 active 基线已改变，不能重试")
            if saved.state == "rejected":
                store.update_pending_config_candidate_state(config_domain=service._CONFIG_DOMAIN,
                    candidate_id=saved.candidate_id, expected_state="rejected", state="candidate_validated", last_error=None)
            elif saved.state != "candidate_validated":
                raise ConfigConflictError("原来源候选状态已改变，不能重试")
            return True

        await service.reload(candidate_applier=service._candidate_applier, idempotency_key=idempotency_key,
            before_build=retry, source_edit=intent)
        return await run_sync_shielded(self.get_source_document, source_key=source_key,
                                       gateway_id=gateway_id, idempotency_key=idempotency_key)
