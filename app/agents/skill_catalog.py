"""Skill catalog 与 AGENTS.md 指令链的来源捕获和发布；中间件只消费冻结结果。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.agents.agents_md_publication import (
    publish_agents_md_chain,
    register_workspace_agents_md_file,
)
from app.core.distribution_identity import load_distribution_identity
from app.core.env import get_project_root
from app.core.execution_identity import get_current_gateway_id
from app.core.failures import failure_detail
from app.core.path_utils import get_workspace_root
from app.core.workspace_identity import load_or_create_workspace_id
from app.schemas.gateway.skill_sources import PluginSkillSourceDTO, PublishedPluginDTO
from app.services.business.resource_derivations.skills import (
    SkillCatalogLoader,
    SkillDerivationEntry,
    SkillFacetLoader,
)
from app.services.infrastructure.resource_platform.derivation.graph import (
    ResourceDerivationGraph,
)
from app.services.infrastructure.resource_platform.derivation.types import (
    ResourceSnapshot,
    SemanticResourceDescriptor,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.resource_platform.sources.configured_skill_sources import (
    ConfiguredSkillSources,
)
from app.services.infrastructure.resource_platform.sources.gateway_skill_sources import (
    GatewaySkillSources,
)
from app.services.infrastructure.resource_platform.sources.skill_source_identity import (
    CODEX_WORKSPACE_SKILL_ROOT,
    plugin_mention_id,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    SkillCatalogActivationSnapshot,
    SkillCatalogSnapshotConflict,
)


@dataclass(frozen=True, slots=True)
class SkillCatalogEntry:
    """有效 catalog entry 的已发布事实;模型可见内容只有 metadata_view。"""

    name: str
    description: str
    layer: str
    entry_identity: str
    display_uri: str
    metadata_resource_id: str
    activation_resource_id: str
    metadata_revision: str
    activation_revision: str

    def metadata_view(self) -> dict[str, Any]:
        """Skill metadata 只暴露名称和描述。"""
        return {
            "name": self.name,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class SkillCatalogSource:
    """当前 accepted 候选；保留被高层遮蔽的来源及其冻结身份。"""

    layer: str
    name: str
    path: Path | None
    display_uri: str
    entry_identity: str
    source_id: str
    directory_id: str
    priority: int = 0
    plugin: PluginSkillSourceDTO | None = None
    codex_frontmatter: bool = False
    distribution_id: str | None = None


@dataclass(frozen=True, slots=True)
class PublishedSkillCatalog:
    """ResourceRegistry 发布的 immutable SkillCatalog revision 快照。

    source_paths 是服务端装配数据,用于把 entry 绑定到 C1 文件来源的
    稳定读取/监视链;它不是模型可见 catalog 的一部分。
    """

    catalog_snapshot: ResourceSnapshot
    entries: tuple[SkillCatalogEntry, ...]
    source_paths: Mapping[str, Path]
    activation_bodies: Mapping[str, str]
    sources: tuple[SkillCatalogSource, ...]
    directory_ids: Mapping[str, str]
    gateway_id: str | None
    agents_md_file_uris: tuple[str, ...]
    workspace_id: str | None = None
    plugins: Mapping[str, PublishedPluginDTO] = field(default_factory=dict)

    @property
    def catalog_revision(self) -> str:
        return self.catalog_snapshot.revision

    def source_path(self, name: str) -> Path | None:
        return self.source_paths.get(name)


class _SkillSourceError(RuntimeError):
    """已登记 Skill 来源尚不能派生新的语义快照。"""


def require_current_user_skill_access(catalog: SkillCatalogActivationSnapshot, *, registry: ResourceRegistry) -> None:
    """新激活只核实原用户来源仍可用，不按当前优先级或新正文改写冻结调用。"""
    for binding in catalog.entries.values():
        if not binding.entry_identity.startswith("skill-entry:gateway:") or ":http:" in binding.entry_identity:
            continue
        try:
            current = registry.snapshot(binding.resource_id)
        except KeyError as error:
            raise SkillCatalogSnapshotConflict("冻结的用户 Skill 来源已撤出") from error
        if not current.available or current.display_uri != binding.display_uri:
            raise SkillCatalogSnapshotConflict("冻结的用户 Skill 来源已不可用")


@dataclass(frozen=True, slots=True)
class _AcceptedSkillRevision:
    """一次发布读取的 owner accepted 事实；没有读取或重试能力。"""

    revision: str
    content: str
    available: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class _SkillSourceBatch:
    """固定来源向量，供同一次 graph 求值消费；不是第二个来源 registry。"""

    revisions: Mapping[str, _AcceptedSkillRevision]
    sources: tuple[SkillCatalogSource, ...]
    diagnostic: str | None
    plugins: Mapping[str, PublishedPluginDTO]
    workspace_id: str | None

    def observed_revision(self, source_id: str) -> _AcceptedSkillRevision:
        return self.revisions[source_id]


def build_workspace_skill_catalog(
    workspace_root: Path | None = None,
    *,
    registry: ResourceRegistry,
    file_registry: WorkspaceFileResourceRegistry,
    bundled_skill_groups: tuple[str, ...] = (),
    project_root: Path | None = None,
    gateway_id: str | None = None,
    gateway_sources: GatewaySkillSources | None = None,
    configured_sources: ConfiguredSkillSources | None = None,
    include_agents_md: bool = True,
) -> PublishedSkillCatalog:
    """登记 AGENTS.md 指令链，构建四层 SkillCatalog 并发布 immutable revision。

    按 workspace > gateway > network > inline 解析唯一 entry;同名高优先级
    层覆盖低优先级层,origin provenance 保留在 entry identity 中。
    """
    resolved_workspace_root = workspace_root or get_workspace_root()
    workspace_id = load_or_create_workspace_id(resolved_workspace_root)
    agents_md_file_uris = ()
    if include_agents_md:
        agents_md_file_uris = register_workspace_agents_md_file(file_registry, workspace_id=workspace_id)
        publish_agents_md_chain(registry=registry, file_registry=file_registry, file_uris=agents_md_file_uris)
    roots: dict[str, tuple[Path, str | None, tuple[str, ...] | None]] = {
        "workspace": (resolved_workspace_root / ".bkyd" / "skills", workspace_id, None),
        "workspace-codex": (resolved_workspace_root / CODEX_WORKSPACE_SKILL_ROOT, workspace_id, None),
    }
    distribution = load_distribution_identity() if bundled_skill_groups else None
    if distribution is not None:
        roots["inline"] = (
            (project_root or get_project_root()) / "resources" / "skills",
            distribution.distribution, bundled_skill_groups,
        )
    directory_ids = {
        layer: file_registry.register_skill_directory(
            root=root, scope="workspace" if layer == "workspace-codex" else layer,
            scope_id=scope_id, declared_entries=names,
            distribution_id=distribution.distribution_id if layer == "inline" and distribution else None,
        ).directory_id
        for layer, (root, scope_id, names) in roots.items()
    }
    resolved_gateway_id = gateway_id if gateway_id is not None else get_current_gateway_id()
    if configured_sources is not None:
        if configured_sources.owner_id != workspace_id:
            raise _SkillSourceError("配置 Skill source Workspace owner mismatch")
        directory_ids["network"] = configured_sources.directory_id
    if gateway_sources is not None and resolved_gateway_id is None:
        raise _SkillSourceError("Gateway Skill source 缺少请求级 Gateway 身份绑定")
    if resolved_gateway_id is not None:
        if gateway_sources is None:
            raise _SkillSourceError("Gateway Skill 来源必须由认证 Gateway source owner 发布")
        directory_ids["gateway"] = gateway_sources.directory_id(gateway_id=resolved_gateway_id)
    batch = _accepted_skill_sources(
        directory_ids, file_registry=file_registry, gateway_sources=gateway_sources, gateway_id=resolved_gateway_id, configured_sources=configured_sources,
    )
    catalog = _publish_workspace_skill_catalog(
        batch,
        registry=registry, directory_ids=directory_ids, gateway_id=resolved_gateway_id,
        agents_md_file_uris=agents_md_file_uris,
    )
    if not catalog.catalog_snapshot.available:
        raise _SkillSourceError(batch.diagnostic or catalog.catalog_snapshot.error)
    return catalog


def _accepted_skill_sources(
    directory_ids: Mapping[str, str], *, file_registry: WorkspaceFileResourceRegistry,
    gateway_sources: GatewaySkillSources | None = None,
    gateway_id: str | None = None,
    configured_sources: ConfiguredSkillSources | None = None,
    previous_sources: tuple[SkillCatalogSource, ...] = (),
) -> _SkillSourceBatch:
    """一次性捕获 typed owner 已接受的目录和 raw revision；零 I/O、零解析。"""
    revisions: dict[str, _AcceptedSkillRevision] = {}
    sources: list[SkillCatalogSource] = []
    workspace_id = None
    plugins: dict[str, PublishedPluginDTO] = {}
    diagnostics: list[str] = []
    for layer, directory_id in directory_ids.items():
        if layer == "network":
            if configured_sources is None or configured_sources.directory_id != directory_id:
                raise _SkillSourceError("配置 Skill source owner mismatch")
            entries = configured_sources.entries()
            available = all(entry.available for entry in entries)
            revisions[directory_id] = _AcceptedSkillRevision(configured_sources.publication_revision, "", available,
                                                           None if available else "Workspace 配置 Skill source unavailable")
            for entry in entries:
                source = SkillCatalogSource(entry.layer, entry.name, None, entry.display_uri, entry.entry_identity, entry.source_id, directory_id, entry.priority)
                sources.append(source)
                revisions[source.source_id] = _AcceptedSkillRevision(entry.revision or "", entry.content, entry.available,
                                                                    None if entry.available else "Workspace 配置 Skill source unavailable")
        elif layer == "gateway":
            if gateway_sources is None or gateway_id is None or gateway_sources.directory_id(gateway_id=gateway_id) != directory_id:
                raise _SkillSourceError("Gateway Skill source owner mismatch")
            try:
                remote = gateway_sources.snapshot(gateway_id=gateway_id)
            except RuntimeError as error:
                diagnostics.append(str(error))
                revisions[directory_id] = _AcceptedSkillRevision("", "", False, "Gateway Skill source unavailable")
            else:
                revisions[directory_id] = _AcceptedSkillRevision(remote.revision, "", remote.available, remote.error_code)
                workspace_id = remote.workspace_id
                for plugin in remote.plugins:
                    key = plugin_mention_id(gateway_id, remote.workspace_id, plugin)
                    if key in plugins:
                        raise _SkillSourceError("Gateway 发布了重复插件引用")
                    plugins[key] = plugin
                for entry in remote.entries:
                    source = SkillCatalogSource(
                        entry.layer, entry.name, None, entry.display_uri, entry.entry_identity, entry.source_id, directory_id, entry.priority,
                        entry.plugin,
                    )
                    sources.append(source)
                    revisions[source.source_id] = _AcceptedSkillRevision(
                        entry.revision or "", entry.content, entry.available and entry.revision is not None,
                        f"Skill 来源不可用: uri={entry.display_uri} error={entry.error_code}" if not entry.available or entry.revision is None else None,
                    )
        else:
            codex = layer == "workspace-codex"
            directory = file_registry.skill_directory_snapshot(directory_id)
            if not directory.available:
                diagnostics.append(f"Skill 固定目录不可用: layer={layer} error={directory.error}")
            revisions[directory_id] = _AcceptedSkillRevision(
                directory.revision, "", directory.available,
                f"Skill 固定目录不可用: layer={layer}" if not directory.available else None,
            )
            for entry in directory.entries:
                source = SkillCatalogSource(
                    "workspace" if codex else layer, entry.name, entry.path, entry.uri,
                    entry.entry_identity, entry.source_id, directory_id,
                    priority=-1 if codex else 0, codex_frontmatter=codex, distribution_id=entry.distribution_id,
                )
                sources.append(source)
                raw = file_registry.snapshot(entry.uri)
                if not raw.available or raw.revision is None:
                    diagnostics.append(f"Skill 来源不可用: uri={entry.uri} error={raw.error}")
                revisions[source.source_id] = _AcceptedSkillRevision(
                    raw.revision or "", raw.content, raw.available and raw.revision is not None,
                    f"Skill 来源不可用: uri={entry.uri}" if not raw.available or raw.revision is None else None,
                )
        boundary = revisions[directory_id]
        if not boundary.available:
            # 目录失败不能把 partial entries 或上一批正文冒充当前有效来源。
            known = {source.source_id: source for source in (*previous_sources, *sources) if source.directory_id == directory_id}
            for source in known.values():
                if source not in sources:
                    sources.append(source)
                revisions[source.source_id] = _AcceptedSkillRevision("", "", False, boundary.error)
    return _SkillSourceBatch(MappingProxyType(revisions), tuple(sources), "; ".join(diagnostics) or None, MappingProxyType(plugins), workspace_id)


def _publish_workspace_skill_catalog(
    batch: _SkillSourceBatch,
    *,
    registry: ResourceRegistry,
    directory_ids: Mapping[str, str],
    gateway_id: str | None,
    agents_md_file_uris: tuple[str, ...],
) -> PublishedSkillCatalog:
    """唯一 Skill 发布链：accepted vector → graph facets → catalog。"""
    derivations = tuple(SkillDerivationEntry(
        source.name, source.layer, source.entry_identity, source.source_id, source.display_uri,
        source.priority, source.plugin, codex_frontmatter=source.codex_frontmatter,
        distribution_id=source.distribution_id,
    ) for source in batch.sources)
    catalog_id = "skill-entry:workspace:catalog:catalog"
    with registry.publication():
        graph = ResourceDerivationGraph(reconciler=batch, registry=registry)
        for entry in derivations:
            for facet in ("metadata", "activation"):
                graph.register(SemanticResourceDescriptor(
                    resource_id=entry.resource_id(facet), resource_kind="skill", facet=facet,
                    display_uri=entry.display_uri, source_ids=(entry.source_id,),
                    loader_version=SkillFacetLoader.version,
                ), SkillFacetLoader(entry, facet))
        current_ids = {spec.resource_id for spec in graph.specs()}
        for descriptor in registry.descriptors():
            if descriptor.resource_kind == "skill" and descriptor.facet in {"metadata", "activation"} and descriptor.resource_id not in current_ids:
                registry.withdraw(descriptor.resource_id)
        try:
            previous_descriptor = registry.descriptor(catalog_id)
        except KeyError:
            previous_descriptor = None
        graph.register(SemanticResourceDescriptor(
            resource_id=catalog_id, resource_kind="skill", facet="catalog", display_uri=None,
            source_ids=tuple(sorted(directory_ids.values())),
            dependency_resource_ids=tuple(sorted(current_ids)),
            loader_version=SkillCatalogLoader.version,
        ), SkillCatalogLoader(derivations, tuple(sorted(batch.plugins))), expected=previous_descriptor)
        graph.publish_all()
        catalog_snapshot = registry.snapshot(catalog_id)
        entries: list[SkillCatalogEntry] = []
        source_paths: dict[str, Path] = {}
        activation_bodies: dict[str, str] = {}
        if catalog_snapshot.available:
            payload = cast(dict[str, list[dict[str, str]]], catalog_snapshot.payload)
            paths = {source.entry_identity: source.path for source in batch.sources}
            for item in payload["entries"]:
                metadata = cast(dict[str, str], registry.snapshot(item["metadata_resource_id"]).payload)
                activation = cast(dict[str, str], registry.snapshot(item["activation_resource_id"]).payload)
                entries.append(SkillCatalogEntry(description=metadata["description"], **item))
                path = paths[item["entry_identity"]]
                if path is not None:
                    source_paths[item["name"]] = path
                activation_bodies[item["name"]] = activation["body"]
    return PublishedSkillCatalog(
        catalog_snapshot=catalog_snapshot, entries=tuple(entries),
        source_paths=source_paths, activation_bodies=activation_bodies,
        sources=batch.sources, directory_ids=directory_ids, gateway_id=gateway_id, plugins=batch.plugins,
        workspace_id=batch.workspace_id,
        agents_md_file_uris=agents_md_file_uris,
    )


def start_workspace_skill_catalog_publication(
    catalog: PublishedSkillCatalog,
    *,
    registry: ResourceRegistry,
    file_registry: WorkspaceFileResourceRegistry,
    lifetime_scope: LifetimeScope,
    gateway_sources: GatewaySkillSources | None = None,
    configured_sources: ConfiguredSkillSources | None = None,
) -> None:
    """在应用 loop 消费既有来源通知，生命周期严格归当前 generation。"""
    loop = asyncio.get_running_loop()
    subscription = file_registry.subscribe_observation(label=f"Skill catalog:{lifetime_scope.name}")
    directory_ids = frozenset(catalog.directory_ids.values())
    task: asyncio.Task[None] | None = None
    closed = False

    def publish_current() -> None:
        nonlocal catalog
        if closed or lifetime_scope.state != "open":
            return
        publish_agents_md_chain(
            registry=registry, file_registry=file_registry, file_uris=catalog.agents_md_file_uris,
        )
        batch = _accepted_skill_sources(
            catalog.directory_ids, file_registry=file_registry, gateway_sources=gateway_sources,
            gateway_id=catalog.gateway_id, previous_sources=catalog.sources,
            configured_sources=configured_sources,
        )
        catalog = _publish_workspace_skill_catalog(
            batch, registry=registry, directory_ids=catalog.directory_ids, gateway_id=catalog.gateway_id,
            agents_md_file_uris=catalog.agents_md_file_uris,
        )
        if not catalog.catalog_snapshot.available:
            failure_detail(
                _SkillSourceError(batch.diagnostic or catalog.catalog_snapshot.error),
                stage="skill-catalog-publish", label="Skill catalog 刷新失败",
            )

    async def consume() -> None:
        while not closed and lifetime_scope.state == "open":
            observation = await subscription.next()
            if observation.gap or observation.uri in catalog.agents_md_file_uris or observation.directory_id in directory_ids or any(
                observation.uri == source.display_uri for source in catalog.sources
            ):
                publish_current()

    def report_failure(finished: asyncio.Task[None]) -> None:
        if finished.cancelled():
            return
        error = finished.exception()
        if error is not None:
            if not closed and lifetime_scope.state == "open":
                registry.publish(replace(
                    catalog.catalog_snapshot, payload=None, available=False,
                    error=f"Skill catalog publication 任务失败: {type(error).__name__}", error_code="loader-error",
                    retained_revision=catalog.catalog_revision,
                ))
            loop.call_exception_handler({
                "message": "Skill catalog publication 任务失败", "exception": error, "task": finished,
            })

    async def close() -> None:
        nonlocal closed
        closed = True
        file_registry.unsubscribe_observation(subscription)
        if task is not None:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    try:
        lifetime_scope.register(close, label="Skill catalog publication")
    except BaseException:
        file_registry.unsubscribe_observation(subscription)
        raise
    # 先订阅再读取内存 accepted 快照，补齐 worker 编译到首次 capture 之间的窗口。
    publish_current()
    task = asyncio.create_task(consume(), name=f"backyard-skill-catalog:{lifetime_scope.name}")
    task.add_done_callback(report_failure)
