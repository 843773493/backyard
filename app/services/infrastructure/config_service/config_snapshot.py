"""工作区配置快照的构建、发布态读取与待重启候选管理。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from app.core.config_sources import (
    ConfigSource,
    StableConfigFile,
    parse_stable_config_file,
    read_stable_config_file,
    verify_stable_config_file,
)
from app.schemas.gateway.plugin_installation import PluginCleanupVersion
from app.schemas.gateway.service_plugin import PluginBinding
from app.schemas.gateway.service_plugin_workspace import WorkspacePluginPackageReference
from app.schemas.internal_v2.config import (
    ConfigPendingHealthProofRequest,
    ConfigRestartCandidateDTO,
    ConfigSourceOriginDTO,
    ConfigStartupContractDTO,
)
from app.services.infrastructure.config import (
    ConfigReloadStatus,
    ConfigSnapshot,
    build_config_snapshot,
)
from app.services.infrastructure.config.source_uri import (
    installed_inline_change,
    installed_upgrade_inline_uri,
)
from app.services.infrastructure.config.state import (
    ConfigActiveSnapshotRecord,
    ConfigConflictError,
    ConfigPendingCandidateRecord,
    build_snapshot_secret_binding_summary,
    prepare_config_for_persistence,
    restore_environment_secret_references,
)
from app.services.infrastructure.config.workspace_plugins import (
    verified_workspace_plugin_entrypoint,
    workspace_host_binding_for,
    workspace_plugin_bindings_for_root,
)
from app.services.infrastructure.resource_platform.sources.skill_source_config import (
    validate_skill_sources,
)
from configs import WORKSPACE_CONFIG_VERSION
from configs.inheritance import ConfigGraph
from configs.inheritance.values import thaw
from configs.plugin_parameters import bound_plugin_configuration
from configs.runtime import require_current_workspace_config, validate_config_payload

if TYPE_CHECKING:
    from app.services.infrastructure.config.instruction_inputs import (
        InstructionFileInputs,
    )
    from app.services.infrastructure.config.store import ConfigSnapshotStore
    from app.services.infrastructure.config_service import ConfigService


class ConfigSnapshotMixin:
    if TYPE_CHECKING:
        _snapshot_store: ConfigSnapshotStore
        _instruction_inputs: InstructionFileInputs

    _installed_defaults: tuple[ConfigActiveSnapshotRecord, ConfigSnapshot, StableConfigFile] | None = None

    def prepare_installed_defaults(self) -> None:
        """仅由挂载入口调用。容器按新默认装配，资源准备完成后才允许提交。"""
        service = cast("ConfigService", self)
        previous = self.get_active_snapshot()
        if self._loaded_source != "active":
            return
        uri = installed_upgrade_inline_uri(previous.source_details, logical_name=service._inline_logical_name)
        if uri is None:
            return
        store = service._workspace_state_store
        active = store.get_active_config_snapshot(self._CONFIG_DOMAIN)
        if active is None or active.effective_digest != previous.revision or active.source_baseline != service._source_baseline(previous)[0]:
            raise ConfigConflictError("Workspace 内置配置升级时 active 已变化，请重新打开工作区")
        if store.get_config_apply_claim(config_domain=self._CONFIG_DOMAIN) is not None:
            raise ConfigConflictError("Workspace 内置配置升级遇到在途应用，请先在设置中核对原配置操作")
        source = next(item for item in previous.source_details if item.layer == "inline")
        inline = read_stable_config_file(service._inline_config_path)
        document = parse_stable_config_file(inline)
        if not source.uri or not source.layer_digest or document is None:
            raise ConfigConflictError("Workspace 发行内置配置或冻结来源缺失，请核对安装包和配置来源")
        # 只替换原图中已继承的发行输入。其它层来自已验证的冻结文档，不读取尚未应用的磁盘编辑。
        documents = dict(previous.graph.source_documents)
        del documents[source.uri]
        documents[uri] = document
        runtime = active.source_baseline.get(self._RUNTIME_OVERRIDE_CONFIG_KEY)
        graph = self._build_source_graph(
            source_documents=documents, frozen_inline_uri=uri,
            runtime_override=runtime["document"]["settings"]["workspace"]["ui"] if runtime else {},
        )
        settings = thaw(graph.resolve_scope().settings)
        service.prepare_workspace_connections(graph, settings["workspace"])
        service._resolve_source_declarations(graph, validate=True)
        config = {**settings["workspace"], "network": settings["network"], "config_version": WORKSPACE_CONFIG_VERSION}
        details = tuple(replace(item, uri=uri, layer_digest=inline.digest) if item is source else item
                        for item in previous.source_details)
        candidate = self._candidate_snapshot_from_graph(
            config, tuple(graph.source_locations.values()), details, self._resolve_schema_path(), graph,
            validate_schema=True, import_sources=False,
        )
        service._validate_agent_tool_policies(candidate.to_dict())
        self._installed_defaults = active, previous, inline
        self._snapshot_store.initialize(candidate)

    def _build_candidate_snapshot(
        self,
        *,
        validate_schema: bool = True,
        source_override: tuple[str, dict[str, object]] | None = None,
        import_sources: bool = True,
        frozen_files: Mapping[Path, StableConfigFile] | None = None,
    ) -> ConfigSnapshot:
        layers: dict[str, dict[str, object]] = {}
        config, source_paths, source_details, schema_path, graph = self._read_effective_config(
            source_override=source_override, mode="import" if import_sources else "candidate",
            source_payloads=layers, frozen_files=frozen_files,
        )
        return self._candidate_snapshot_from_graph(
            config, source_paths, source_details, schema_path, graph,
            validate_schema=validate_schema, import_sources=import_sources,
        )

    def _candidate_snapshot_from_graph(
        self, config: dict[str, Any], source_paths: tuple[Path, ...], source_details: tuple[ConfigSource, ...],
        schema_path: Path, graph: ConfigGraph, *, validate_schema: bool, import_sources: bool,
    ) -> ConfigSnapshot:
        try:
            require_current_workspace_config(config)
            schema = self._load_schema(schema_path)
            if validate_schema:
                validate_config_payload(config, schema=schema)
                models = self._llm_resolution.list_models(graph, expand_credentials=False)
            workspace_plugin_bindings_for_root(config, workspace_root=cast("ConfigService", self)._workspace_root)
            original = config
            config = bound_plugin_configuration(original)
            resources = cast(dict[str, object], config["resources"])
            skill_sources = cast(dict[str, object], resources["skill_sources"])
            validate_skill_sources(skill_sources.get("sources", []))
            # 文件解析可能需要候选中的 Gateway 连接参数；只在本次读取的 Context
            # 固定原始候选，不发布它，也不递归触发一次尚未完成的配置构建。
            origins = self._graph_origins(graph)
            snapshot = build_config_snapshot(
                config, source_paths=source_paths, source_details=source_details, schema_path=schema_path, graph=graph,
                origins=origins,
            )
            with self.use_snapshot(snapshot):
                instruction_paths = (self._instruction_inputs.load if import_sources else self._instruction_inputs.preview)(config, schema=schema)
            if validate_schema and (instruction_paths or config is not original):
                validate_config_payload(config, schema=schema)
            if instruction_paths:
                snapshot = build_config_snapshot(
                    config, graph=graph, source_paths=tuple(dict.fromkeys((*source_paths, *instruction_paths))),
                    source_details=source_details, schema_path=schema_path, origins=origins,
                )
            if validate_schema:
                self._validate_agent_definition_references(snapshot, models=models)
            return snapshot
        except Exception as error:
            if import_sources:
                cast("ConfigService", self)._record_shared_source_application(
                    sources=source_details,
                    result="failed",
                    error=f"Workspace 配置候选构建失败: error={type(error).__name__}",
                )
            raise

    def validate_workspace_config(self) -> None:
        snapshot = self._require_snapshot()
        try:
            validate_config_payload(snapshot.to_dict(), schema=self._load_schema())
            models = self._llm_resolution.list_models(snapshot.graph, expand_credentials=False)
            self._validate_agent_definition_references(snapshot, models=models)
            self._validate_agent_tool_policies(snapshot.to_dict())
        except Exception as error:
            if self._loaded_source == "source":
                cast("ConfigService", self)._record_shared_source_application(sources=snapshot.source_details,
                    result="failed", error=f"Workspace 初始配置校验失败: error={type(error).__name__}")
            raise
        if self._workspace_state_store is None:
            return
        active = self._workspace_state_store.get_active_config_snapshot(
            self._CONFIG_DOMAIN
        )
        if active is None and self._loaded_source == "source":
            self._persist_initial_active_snapshot()

    def _require_snapshot(self) -> ConfigSnapshot:
        pinned = self._pinned_snapshot.get()
        if pinned is not None:
            return pinned
        return self.get_active_snapshot()

    def get_active_snapshot(self) -> ConfigSnapshot:
        """读取已发布配置；与其它 owner 联合捕获时由调用方持原 publication_lock。"""
        if not self._snapshot_store.has_snapshot():
            candidate_ref = (
                self._startup_mount.config_candidate_ref if self._startup_mount is not None else None
            )
            if candidate_ref:
                self._snapshot_store.initialize(
                    self._build_startup_pending_snapshot(candidate_ref),
                )
            elif self._workspace_state_store is not None:
                active = self._workspace_state_store.get_active_config_snapshot(
                    self._CONFIG_DOMAIN
                )
                if active is not None:
                    if active.state != "active":
                        raise ConfigConflictError(
                            "active snapshot 当前需要恢复，禁止从损坏记录启动: "
                            f"state={active.state}, error={active.last_error}"
                        )
                    self._snapshot_store.initialize(
                        self._build_persisted_snapshot(active, loaded_source="active")
                    )
                    self._loaded_source = "active"
                else:
                    # 首次启动没有 active snapshot 时才从 JSONC/source layers
                    # 建立初始快照；后续启动不得因为 source 已有 pending 就越过 active。
                    self._loaded_source = "source"
                    self._snapshot_store.initialize(
                        self._build_candidate_snapshot(validate_schema=False),
                    )
            else:
                self._loaded_source = "source"
                self._snapshot_store.initialize(
                    self._build_candidate_snapshot(validate_schema=False),
                )
        return self._snapshot_store.current()

    def _build_startup_pending_snapshot(self, candidate_ref: str) -> ConfigSnapshot:
        if self._workspace_state_store is None:
            raise ConfigConflictError(
                "Workspace candidate_ref 只能由 Workspace-owned SQLite loader 处理"
            )
        pending = self._workspace_state_store.load_pending_config_candidate(
            candidate_ref=candidate_ref
        )
        generation = self._startup_mount.config_generation
        fencing_token = self._startup_mount.config_fencing_token
        if not generation or not fencing_token:
            raise ConfigConflictError(
                "Workspace pending 启动缺少 generation 或 fencing token"
            )
        if pending.target_generation != generation:
            raise ConfigConflictError(
                "Workspace pending candidate 的 target generation 不匹配: "
                f"expected={pending.target_generation}, actual={generation}"
            )
        if pending.fencing_token != fencing_token:
            raise ConfigConflictError("Workspace pending candidate 的 fencing token 不匹配")
        self._require_current_restart_defaults(pending)
        snapshot = self._build_persisted_snapshot(pending, loaded_source="pending")
        self._validate_pending_workspace_host(pending.payload)
        if pending.source_edit is not None:
            self._validate_agent_definition_references(snapshot)
        self._loaded_source = "pending"
        return snapshot

    def _build_persisted_snapshot(
        self,
        record: object,
        *,
        loaded_source: str,
    ) -> ConfigSnapshot:
        if not isinstance(record, (ConfigActiveSnapshotRecord, ConfigPendingCandidateRecord)):
            raise TypeError("持久化配置记录类型无效")
        if isinstance(record, ConfigActiveSnapshotRecord) and record.schema_version != WORKSPACE_CONFIG_VERSION:
            raise ConfigConflictError("Workspace active 配置版本不受支持；原件保持不变，不能读取当前文件补齐旧快照")
        prepare_config_for_persistence(
            record.payload,
            # 普通 active 恢复先保持旧运行时；只有用户确认的 pending
            # generation 才必须在启动证明阶段解析全部 secret reference。
            resolve_environment=loaded_source == "pending",
        )
        restored = restore_environment_secret_references(record.payload)
        if not isinstance(restored, dict):
            raise TypeError("持久化配置恢复结果必须是对象")
        snapshot = self._build_frozen_snapshot(restored, record.source_baseline)
        expected_digest = record.effective_digest
        if snapshot.revision != expected_digest:
            raise ConfigConflictError(
                "持久化配置 digest 校验失败: "
                f"source={loaded_source}, expected={expected_digest}, actual={snapshot.revision}"
            )
        if (
            isinstance(record, ConfigPendingCandidateRecord)
            and record.candidate_digest != snapshot.revision
        ):
            raise ConfigConflictError("pending candidate digest 与 payload 不匹配")
        return snapshot

    def _build_frozen_snapshot(
        self, restored: dict[str, object], baseline: dict[str, object],
    ) -> ConfigSnapshot:
        """从有效正文与冻结来源构建快照，也用于离线升级验证候选。"""
        validate_config_payload(restored, schema=self._load_schema())
        self._validate_agent_tool_policies(restored)
        source_details, _ = self._persisted_source_details(baseline)
        documents = {}
        runtime_override = {}
        for key, raw in baseline.items():
            if not isinstance(raw, dict) or not isinstance(raw.get("document"), dict):
                raise ConfigConflictError("配置快照缺少冻结来源文档，不能读取当前文件补齐旧历史")
            if key == self._RUNTIME_OVERRIDE_CONFIG_KEY:
                runtime_override = raw["document"]["settings"]["workspace"]["ui"]
            else:
                documents[raw["uri"]] = raw["document"]
        frozen_inline_uri = next((source.uri for source in source_details if source.layer == "inline"), None)
        graph = self._build_source_graph(
            source_documents=documents, runtime_override=runtime_override, frozen_inline_uri=frozen_inline_uri,
        )
        graph.resolve_scope()
        source_paths = tuple(graph.source_locations.values())
        return build_config_snapshot(
            restored,
            graph=graph,
            source_paths=source_paths,
            source_details=source_details,
            schema_path=self._resolve_schema_path(),
            origins=[ConfigSourceOriginDTO(path=path, source_key=source_key, shadowed_sources=shadowed).model_dump()
                for source_key, detail in baseline.items()
                for path, shadowed in cast(dict[str, list[str]], cast(dict, detail).get("value_origins", {})).items()],
        )

    def _verify_snapshot_sources(self, snapshot: ConfigSnapshot) -> None:
        """发布核磁盘真实依赖；固定历史定义不能冒充当前 CAS。"""
        if snapshot.graph.dependencies:
            for file in snapshot.graph.dependencies.values():
                verify_stable_config_file(file)
            return
        _, _, details, _, current = self._read_effective_config(mode="inspect")
        expected = {source.source_key: source.layer_digest for source in snapshot.source_details}
        actual = {source.source_key: source.layer_digest for source in details}
        if actual != expected:
            raise ConfigConflictError("配置来源文件或父依赖已变化，拒绝发布原候选")
        for file in current.dependencies.values():
            verify_stable_config_file(file)

    @staticmethod
    def _persisted_source_details(
        baseline: dict[str, object],
    ) -> tuple[tuple[ConfigSource, ...], tuple[Path, ...]]:
        details: list[ConfigSource] = []
        for source_key, raw_value in sorted(baseline.items()):
            if not isinstance(raw_value, dict):
                raise TypeError(f"source baseline 必须是对象: key={source_key}")
            raw_uri = raw_value.get("uri")
            raw_presence = raw_value.get("presence")
            if raw_uri is not None and (
                not isinstance(raw_uri, str) or not raw_uri
            ):
                raise ValueError(f"source baseline uri 必须是非空字符串或 None: key={source_key}")
            if raw_presence not in {"present", "absent"}:
                raise ValueError(f"source baseline presence 无效: key={source_key}")
            # source_key=None 的层（inline）在 `_source_baseline` 里退化成
            # `f"{layer}:{precedence}"`，故这里把权威表反查成 `"{layer}:{precedence}"`
            # 一并匹配，保证同一份权威表能逐字还原真层。**禁止兜底**：未登记的持久化键
            # 一律 fail-closed（见 `_source_baseline`），绝不静默映射成其它逻辑层。
            layer, precedence = raw_value["layer"], raw_value["precedence"]
            details.append(
                ConfigSource(
                    uri=raw_uri,
                    layer=layer,
                    precedence=precedence,
                    loaded=raw_presence == "present",
                    source_key=source_key,
                    presence=raw_presence,
                    layer_revision=(
                        int(raw_value["layer_revision"])
                        if raw_value.get("layer_revision") is not None
                        else None
                    ),
                    layer_digest=(
                        str(raw_value["layer_digest"])
                        if raw_value.get("layer_digest") is not None
                        else None
                    ),
                    source_generation=(
                        int(raw_value["source_generation"])
                        if raw_value.get("source_generation") is not None
                        else None
                    ),
                )
            )
        # real path 不再持久化，故恢复路径时无 source_paths 可作为监听候选；
        # 监听候选取自显式配置路径（见 start_watching）。
        return tuple(details), ()

    def get_loaded_config_proof(self) -> dict[str, object]:
        """返回可供 Gateway 校验的加载证明，不包含秘密或候选完整 payload。"""

        snapshot = self._require_snapshot()
        active = (
            self._workspace_state_store.get_active_config_snapshot(self._CONFIG_DOMAIN)
            if self._workspace_state_store is not None
            else None
        )
        pending = (
            self._workspace_state_store.get_pending_config_candidate(
                config_domain=self._CONFIG_DOMAIN
            )
            if self._workspace_state_store is not None
            else None
        )
        loaded_pending = (
            pending
            if self._loaded_source == "pending"
            and pending is not None
            and pending.candidate_ref
            else None
        )
        secret_bindings = build_snapshot_secret_binding_summary(
            snapshot.to_dict(), self._source_baseline(snapshot)[0],
            resolve_environment=loaded_pending is not None,
        )
        secret_binding_digest = hashlib.sha256(
            json.dumps(
                secret_bindings,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        fencing_token = (
            loaded_pending.fencing_token if loaded_pending is not None else None
        )
        return {
            "config_domain": self._CONFIG_DOMAIN,
            "loaded_source": "pending" if loaded_pending is not None else "active",
            "candidate_id": (
                loaded_pending.candidate_id if loaded_pending is not None else None
            ),
            "loaded_commit_revision": (
                loaded_pending.pending_revision
                if loaded_pending is not None
                else active.active_revision if active is not None else None
            ),
            "effective_digest": snapshot.revision,
            "candidate_digest": (
                loaded_pending.candidate_digest if loaded_pending is not None else None
            ),
            "secret_binding_digest": secret_binding_digest,
            "generation_id": self._runtime_generation,
            "fencing_token_digest": (
                hashlib.sha256(fencing_token.encode("utf-8")).hexdigest()
                if fencing_token
                else None
            ),
        }

    def _restart_defaults_changed(self, pending: ConfigPendingCandidateRecord) -> bool:
        details, _ = self._persisted_source_details(pending.source_baseline)
        return installed_inline_change(details, logical_name=self._inline_logical_name) is not None

    def _require_current_restart_defaults(self, pending: ConfigPendingCandidateRecord) -> None:
        if self._restart_defaults_changed(pending):
            raise ConfigConflictError("Workspace 发行来源已变化，请在设置中对原来源重新预检后保存")

    def prepare_managed_restart(self) -> ConfigRestartCandidateDTO | None:
        def preflight(pending: ConfigPendingCandidateRecord) -> None:
            self._require_current_restart_defaults(pending)
            self._validate_pending_workspace_host(pending.payload)

        return self._pending_restart.prepare_managed_restart(preflight=preflight)

    def start_managed_restart(self, candidate: ConfigRestartCandidateDTO) -> ConfigStartupContractDTO:
        return self._pending_restart.start_managed_restart(candidate, revalidate=self._validate_pending_restart_source)

    def managed_restart_committed(self, *, candidate_ref: str, proof: ConfigPendingHealthProofRequest) -> bool:
        committed = self._pending_restart.managed_restart_committed(candidate_ref=candidate_ref, proof=proof)
        if committed and (listener := self._restart_commit_listener) is not None:
            listener()
        return committed

    def set_restart_commit_listener(self, listener: Callable[[], None]) -> None:
        self._restart_commit_listener = listener

    def _validate_pending_restart_source(self, pending: ConfigPendingCandidateRecord) -> None:
        self._require_current_restart_defaults(pending)
        snapshot = self._build_persisted_snapshot(pending, loaded_source="pending")
        self._validate_pending_workspace_host(pending.payload)
        if pending.source_edit is not None:
            self._validate_agent_definition_references(snapshot)

    def _validate_pending_workspace_host(self, payload: Mapping[str, object]) -> None:
        service = cast("ConfigService", self)
        binding = workspace_host_binding_for(workspace_plugin_bindings_for_root(
            payload, workspace_root=service._workspace_root,
        ))
        store = service._workspace_state_store
        current = store.get_active_config_snapshot(self._CONFIG_DOMAIN) if store is not None else None
        current_binding = None if current is None else workspace_host_binding_for(workspace_plugin_bindings_for_root(
            current.payload, workspace_root=service._workspace_root,
        ))
        if binding is not None and binding != current_binding and (binding.enabled or current_binding is None):
            try:
                verified_workspace_plugin_entrypoint(binding)
            except (OSError, ValueError) as error:
                raise ConfigConflictError(f"随附团队制品预检失败: {error}") from error

    def record_pending_restart_failure(
        self,
        *,
        candidate_ref: str,
        error: str,
        old_runtime_recovered: bool = True,
    ) -> ConfigReloadStatus:
        """记录重启失败，并根据旧 generation 是否恢复选择恢复状态。"""

        return self._pending_restart.record_pending_restart_failure(
            candidate_ref=candidate_ref,
            error=error,
            old_runtime_recovered=old_runtime_recovered,
        )

    def retry_pending_restart(self, *, candidate_ref: str) -> ConfigReloadStatus:
        """为 Workspace pending candidate 创建新的受控重启 generation。"""

        if self._workspace_state_store is not None:
            pending = self._workspace_state_store.load_pending_config_candidate(candidate_ref=candidate_ref, allow_recovery=True)
            self._validate_pending_restart_source(pending)
        return self._pending_restart.retry_pending_restart(candidate_ref=candidate_ref)

    def resolve_pending_restart(
        self,
        *,
        candidate_ref: str,
        health_proof: dict[str, object],
    ) -> ConfigReloadStatus:
        """用新 generation 的完整 proof 提升已成功启动的 Workspace candidate。"""

        service = cast("ConfigService", self)
        store = service._workspace_state_store
        candidate = None
        if store is not None:
            pending = store.load_pending_config_candidate(candidate_ref=candidate_ref, allow_recovery=True)
            self._require_current_restart_defaults(pending)
            candidate = service._build_persisted_snapshot(pending, loaded_source="pending")

        def after_promotion(payload: dict[str, object]) -> None:
            if store is None:
                raise ConfigConflictError("Workspace pending resolve 缺少状态库")
            active = store.get_active_config_snapshot(service._CONFIG_DOMAIN)
            if active is None or active.candidate_id != health_proof.get("candidate_id"):
                raise ConfigConflictError("Workspace pending promotion 的 active candidate 不匹配")
            if (listener := self._restart_commit_listener) is not None:
                listener()
            try:
                service._record_shared_source_application(
                    sources=self._persisted_source_details(active.source_baseline)[0], result="applied")
            finally:
                # 已完成发布。远端退役不占发布锁，仍由原 apply claim 排除其它 writer。
                publication.close()
                service._remove_released_plugin_private_inputs(payload)

        with ExitStack() as publication:
            publication.enter_context(service.publication_lock)
            if candidate is not None:
                service._verify_snapshot_sources(candidate)
                service._validate_workspace_session_defaults(candidate)
            return self._pending_restart.resolve_pending_restart(
                candidate_ref=candidate_ref,
                health_proof=health_proof,
                after_promotion=after_promotion,
            )

    def discard_pending_restart(
        self,
        *,
        candidate_ref: str,
        expected_active_revision: int,
        expected_active_digest: str,
    ) -> ConfigReloadStatus:
        """仅在旧 active/source 基线可证明安全时丢弃 pending。"""

        service = cast("ConfigService", self)
        store = service._workspace_state_store
        pending = (store.load_pending_config_candidate(candidate_ref=candidate_ref, allow_recovery=True,
                                                       allow_discarded=True) if store is not None else None)
        status = self._pending_restart.discard_pending_restart(
            candidate_ref=candidate_ref,
            expected_active_revision=expected_active_revision,
            expected_active_digest=expected_active_digest,
        )
        if pending is not None:
            service._remove_released_plugin_private_inputs(pending.payload)
        return status

    @contextmanager
    def use_snapshot(self, snapshot: ConfigSnapshot) -> Iterator[None]:
        token = self._pinned_snapshot.set(snapshot)
        try:
            yield
        finally:
            self._pinned_snapshot.reset(token)

    def get_snapshot(self) -> ConfigSnapshot:
        return self._require_snapshot()

    def _workspace_plugin_bindings(self) -> list[PluginBinding]:
        """执行只读本次快照的绑定，待发布候选仅用于核对插件引用。"""
        return workspace_plugin_bindings_for_root(
            self._require_snapshot().read_only, workspace_root=cast("ConfigService", self)._workspace_root,
        )

    def get_workspace_plugin_binding_snapshot(self) -> tuple[list[PluginBinding], list[PluginBinding]]:
        """返回 active 绑定与仍未结清候选引用，不把 pending 当作启用事实。"""
        active, pending = self._workspace_plugin_reference_sources()
        referenced = {
            (binding.package_id, binding.plugin_id, binding.package_version): binding
            for binding in chain(active, (binding for _, binding in pending))
        }
        return active, list(referenced.values())

    def get_workspace_plugin_package_references(
        self, versions: list[PluginCleanupVersion],
    ) -> list[WorkspacePluginPackageReference]:
        selected = {(version.package_id, version.package_version) for version in versions}
        active, pending = self._workspace_plugin_reference_sources()
        return [
            WorkspacePluginPackageReference(package_id=binding.package_id, package_version=binding.package_version,
                                            plugin_id=binding.plugin_id, candidate_id=candidate_id)
            for candidate_id, binding in chain(((None, binding) for binding in active), pending)
            if (binding.package_id, binding.package_version) in selected
        ]

    def _workspace_plugin_reference_sources(self) -> tuple[list[PluginBinding], list[tuple[str, PluginBinding]]]:
        service = cast("ConfigService", self)
        with self._snapshot_store.publication_lock:
            active = self._workspace_plugin_bindings()
            store = service._workspace_state_store
            pending = [
                (candidate_id, binding)
                for candidate_id, entries in store.list_pending_plugin_entries(config_domain=service._CONFIG_DOMAIN)
                for binding in workspace_plugin_bindings_for_root(
                    {"plugins": {"runtime": {"entries": entries}}}, workspace_root=service._workspace_root,
                )
            ] if store is not None else []
        return active, pending

    def get_revision(self) -> str:
        return self._require_snapshot().revision

    def get_active_commit_revision(self) -> int | None:
        store = self._workspace_state_store
        active = store.get_active_config_snapshot(self._CONFIG_DOMAIN) if store is not None else None
        return active.active_revision if active is not None else None

    def get_reload_status(self) -> ConfigReloadStatus:
        with self._snapshot_store.publication_lock:
            status, _ = self._reload_status.read_with_active_digest()
            return status

    def get_source_details(self) -> tuple[ConfigSource, ...]:
        return self._require_snapshot().source_details

    def get_source_diagnostics(
        self,
    ) -> tuple[str, Path, tuple[ConfigSource, ...]]:
        """只读返回配置来源诊断，不初始化快照或迁移 source layer。"""

        if self._snapshot_store.has_snapshot():
            snapshot = self._snapshot_store.current()
            return (
                snapshot.revision,
                snapshot.schema_path or self._resolve_schema_path(),
                snapshot.source_details,
            )
        if self._workspace_state_store is not None:
            active = self._workspace_state_store.get_active_config_snapshot(
                self._CONFIG_DOMAIN
            )
            if active is not None:
                source_details, _ = self._persisted_source_details(
                    active.source_baseline
                )
                return (
                    active.effective_digest,
                    self._resolve_schema_path(),
                    source_details,
                )

        _, _, sources, schema, _ = self._read_effective_config(mode="inspect")
        return "uninitialized", schema, sources

    def get_runtime_override_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self._runtime_config_overrides))

    def config_from_snapshot(self, snapshot: ConfigSnapshot) -> dict[str, Any]:
        return snapshot.to_dict()


__all__ = ["ConfigSnapshotMixin"]
