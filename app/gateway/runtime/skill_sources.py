"""Gateway 控制面 Skill 文件的原始快照 owner，不解释 Skill 语义。"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.core.resource_uri import ParsedResourceUri, parse_resource_uri
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.skill_frontmatter import (
    parse_skill_frontmatter,
)
from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.runtime.consumer_protocol import (
    GatewayRuntimeConsumerStage,
    GatewayRuntimeHealthProof,
)
from app.schemas.gateway.service_plugin import PluginBinding
from app.schemas.gateway.skill_sources import (
    GatewaySkillPublicationDTO,
    GatewaySkillPublicationRequest,
    GatewaySkillRefreshDTO,
    GatewaySkillSourceEntryDTO,
    GatewaySkillSourcesDTO,
    PluginSkillSourceDTO,
    PublishedPluginDTO,
)
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationRequest,
    ResourceNavigationResultDTO,
)
from app.services.infrastructure.resource_platform.observation.source_update_policy import (
    SourceUpdatePolicy,
)
from app.services.infrastructure.resource_platform.sources.configured_skill_sources import (
    ConfiguredSkillGeneration,
    ConfiguredSkillSources,
)
from app.services.infrastructure.resource_platform.sources.http_skill_fetch import (
    HttpSkillFetch,
)
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    ResourceNavigation,
)
from app.services.infrastructure.resource_platform.sources.skill_source_config import (
    SkillSourceConfig,
)
from app.services.infrastructure.resource_platform.sources.skill_source_identity import (
    gateway_skill_revision,
    plugin_skill_identity,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    FileSourceObservation,
    WorkspaceFileResourceRegistry,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)

PluginSkillKey = tuple[str, str, str | None]


@dataclass(frozen=True, slots=True)
class _PluginSkills:
    binding: PluginBinding
    entries: tuple[GatewaySkillSourceEntryDTO, ...]
    roots: dict[str, Path]
    plugin: PublishedPluginDTO


@dataclass(frozen=True, slots=True)
class _GatewaySkillPublication:
    revision: str
    entries: tuple[GatewaySkillSourceEntryDTO, ...]
    available: bool
    plugins: tuple[PublishedPluginDTO, ...] = ()


class GatewaySkillPublicationsClosed(RuntimeError):
    """本代 Gateway 已停止等待 Skill 发布，快照仍由原 owner 提供。"""


class GatewaySkillSourceOwner:
    """只从已接受文件事实派生可跨进程传输的无路径快照。"""

    def __init__(self, *, gateway_id: str, skills_root: Path, update_policy: SourceUpdatePolicy | None = None,
                 sources: tuple[SkillSourceConfig, ...] = (), external_http_client: httpx.AsyncClient | None = None) -> None:
        self.gateway_id = gateway_id
        self._skills_root = skills_root
        self._scope = LifetimeScope("gateway-skill-sources")
        watcher = WorkspaceFileWatchService(workspace_root=skills_root)
        self.file_registry = WorkspaceFileResourceRegistry(
            workspace_root=None, gateway_skills_root=skills_root, watch_service=watcher,
            update_policy=update_policy,
        )
        self._scope.register(watcher.shutdown, label="gateway-skill-file-watcher")
        self._scope.register(self.file_registry.stop, label="gateway-skill-files")
        self.configured_sources = ConfiguredSkillSources(
            scope="gateway", scope_id=gateway_id, channel=self.file_registry.observation_channel,
            runtimes={"http": HttpSkillFetch(external_http_client)} if external_http_client is not None else None,
        )
        self._source_configs = sources
        self._scope.register(self.configured_sources.close, label="gateway-http-skills")
        self._navigation = ResourceNavigation(gateway_id=gateway_id, gateway_skills_root=skills_root,
                                              network_skill_reader=self.configured_sources.read)
        self._directory_id = self.file_registry.register_skill_directory(
            root=skills_root, scope="gateway", scope_id=gateway_id,
        ).directory_id
        self._publication: _GatewaySkillPublication | None = None
        self._publication_changed: asyncio.Event | None = asyncio.Event()
        self._publication_generation = secrets.token_hex(16)
        self._publication_sequence = 0
        self._task: asyncio.Task[None] | None = None
        self._plugin_skills: dict[PluginSkillKey, _PluginSkills] = {}
        self._audience_publications: dict[str, _GatewaySkillPublication] = {}
        self._reads: dict[tuple[str, str], int] = {}

    def _plugin_candidate(self, binding: PluginBinding, packages: PluginPackageStore) -> _PluginSkills:
        installed = packages.get(binding.package_id, binding.package_version)
        declaration = next(plugin for plugin in installed.manifest.plugins if plugin.id == binding.plugin_id)
        entries = []
        roots = {}
        if binding.enabled:
            for skill in declaration.contributes.skills:
                root = installed.root / skill.path
                content = (root / "SKILL.md").read_bytes().decode("utf-8")
                metadata = parse_skill_frontmatter(content)
                source = PluginSkillSourceDTO(
                    package_id=binding.package_id, plugin_id=binding.plugin_id,
                    package_version=binding.package_version, package_digest=installed.digest,
                    contribution_id=skill.id, workspace_id=binding.workspace_id,
                    tool_bindings=skill.tool_bindings,
                )
                source_id, entry_identity, uri = plugin_skill_identity(self.gateway_id, source)
                raw = content.encode("utf-8")
                entries.append(GatewaySkillSourceEntryDTO(
                    name=metadata.name, source_id=source_id, entry_identity=entry_identity,
                    display_uri=uri, revision="sha256:" + hashlib.sha256(raw).hexdigest(),
                    byte_length=len(raw), content=content, available=True, plugin=source,
                ))
                roots[parse_resource_uri(uri).tail_segments[0]] = root
        return _PluginSkills(binding, tuple(entries), roots, PublishedPluginDTO(
            package_id=binding.package_id, plugin_id=binding.plugin_id,
            package_version=binding.package_version, package_digest=installed.digest,
            name=declaration.name, scope=declaration.instance_scope,
        ))

    def _validate_plugin_candidates(self, candidates: dict[PluginSkillKey, _PluginSkills],
                                    existing: tuple[GatewaySkillSourceEntryDTO, ...] | None = None) -> None:
        if existing is None:
            existing = self._publication.entries if self._publication is not None else ()
        names: dict[str, list[str | None]] = {
            entry.name: [None] for entry in existing if entry.layer == "gateway" and entry.priority == 0
        }
        for (_package_id, _plugin_id, workspace_id), skills in candidates.items():
            for entry in skills.entries:
                audiences = names.setdefault(entry.name, [])
                if any(owner is None or workspace_id is None or owner == workspace_id for owner in audiences):
                    raise ValueError(f"插件 Skill 同层名称冲突: {entry.name}")
                audiences.append(workspace_id)

    def validate_plugin_bindings(self, bindings: list[PluginBinding], packages: PluginPackageStore,
                                 *, workspace_id: str | None) -> None:
        candidates = {key: value for key, value in self._plugin_skills.items() if key[2] != workspace_id}
        for binding in bindings:
            key = binding.package_id, binding.plugin_id, binding.workspace_id
            current = self._plugin_skills.get(key)
            candidates[key] = (current if current is not None and current.binding.same_execution(binding)
                               else self._plugin_candidate(binding, packages))
        self._validate_plugin_candidates(candidates)

    def publish_plugin(self, binding: PluginBinding, packages: PluginPackageStore) -> None:
        key = binding.package_id, binding.plugin_id, binding.workspace_id
        previous = self._plugin_skills.get(key)
        if previous is not None and previous.binding.same_execution(binding):
            return
        candidate = self._plugin_candidate(binding, packages)
        candidates = {**self._plugin_skills, key: candidate}
        self._validate_plugin_candidates(candidates)
        if self._plugin_skills.get(key) != candidate:
            self._plugin_skills = candidates
            self._notify_publication()

    def remove_plugin(self, key: PluginSkillKey) -> None:
        if self._plugin_skills.pop(key, None) is not None:
            self._notify_publication()

    def _notify_publication(self) -> None:
        self._audience_publications.clear()
        self._publication_sequence += 1
        # 等待者只需在版本变化时回读权威快照，不需要各自的通知队列。
        if (changed := self._publication_changed) is not None:
            self._publication_changed = asyncio.Event()
            changed.set()

    def stop_publication_waits(self) -> None:
        changed, self._publication_changed = self._publication_changed, None
        if changed is not None:
            changed.set()

    def read_references(self, package_id: str, version: str) -> list[str]:
        return [f"skill-read:{package_id}:{version}"] if self._reads.get((package_id, version), 0) else []

    def policy_stage(
        self, *, policy: SourceUpdatePolicy, generation: str,
        fencing_token_digest: str | None, fence_check: Callable[[], None] | None,
    ) -> GatewayRuntimeConsumerStage:
        previous = self.file_registry.observation
        candidate: FileSourceObservation | None = None

        async def prepare() -> None:
            nonlocal candidate
            candidate = await self.file_registry.prepare_update_policy(policy)

        def apply() -> None:
            if candidate is None:
                raise RuntimeError("Gateway Skill 更新策略尚未准备")
            self.file_registry.activate_update_policy(candidate)
            self._publish()

        def health() -> GatewayRuntimeHealthProof:
            if self.file_registry.observation is not candidate:
                raise RuntimeError("Gateway Skill 更新策略代次不一致")
            return GatewayRuntimeHealthProof(
                consumer_id="gateway-skill-sources", generation=generation, state="healthy",
                details={"policy": policy.model_dump(mode="json")}, fencing_token_digest=fencing_token_digest,
            )

        def rollback() -> None:
            if candidate is not None and self.file_registry.is_current_observation(candidate):
                self.file_registry.activate_update_policy(previous)
                self._publish()

        async def finalize() -> None:
            if candidate is not None:
                stale = previous if self.file_registry.is_current_observation(candidate) else candidate
                await self.file_registry.close_observation(stale)

        return GatewayRuntimeConsumerStage(
            consumer_id="gateway-skill-sources", generation=generation, prepare=prepare, apply=apply,
            health=health, promote=lambda: None, rollback=rollback, finalize=finalize,
            fencing_token_digest=fencing_token_digest, fence_check=fence_check,
        )

    def sources_stage(
        self, *, sources: tuple[SkillSourceConfig, ...], generation: str,
        fencing_token_digest: str | None, fence_check: Callable[[], None] | None,
        prepare_http_client: Callable[[], AbstractAsyncContextManager[httpx.AsyncClient]] | None = None,
    ) -> GatewayRuntimeConsumerStage:
        previous = self.configured_sources.current
        candidate: ConfiguredSkillGeneration | None = None

        async def prepare() -> None:
            nonlocal candidate
            if prepare_http_client is None:
                candidate = await self.configured_sources.prepare(sources)
            else:
                async with prepare_http_client() as client:
                    candidate = await self.configured_sources.prepare(sources, initial_runtimes={"http": HttpSkillFetch(client)})

        def apply() -> None:
            if candidate is None:
                raise RuntimeError("配置 Skill 来源候选尚未准备")
            self.configured_sources.activate(candidate)
            self._publish()

        def health() -> GatewayRuntimeHealthProof:
            if self.configured_sources.current is not candidate:
                raise RuntimeError("配置 Skill 来源代次不一致")
            self.configured_sources.entries()
            return GatewayRuntimeHealthProof(
                consumer_id="gateway-http-skills", generation=generation, state="healthy",
                details={"source_ids": [source.id for source in sources]}, fencing_token_digest=fencing_token_digest,
            )

        def rollback() -> None:
            if candidate is not None and self.configured_sources.current is candidate and previous is not None:
                self.configured_sources.activate(previous)
                self._publish()

        async def finalize() -> None:
            stale = previous if self.configured_sources.current is candidate else candidate
            if stale is not None:
                await self.configured_sources.close_generation(stale)

        return GatewayRuntimeConsumerStage(
            consumer_id="gateway-http-skills", generation=generation, prepare=prepare, apply=apply, health=health,
            promote=lambda: None, rollback=rollback, finalize=finalize,
            fencing_token_digest=fencing_token_digest, fence_check=fence_check,
        )

    async def refresh(self) -> GatewaySkillRefreshDTO:
        self.file_registry.check_running()
        self.file_registry.reconcile()
        await self.configured_sources.refresh()
        self._publish()
        if self._publication is None:
            raise RuntimeError("Gateway Skill source owner 尚未就绪")
        return GatewaySkillRefreshDTO(
            gateway_id=self.gateway_id, revision=self._publication.revision, available=self._publication.available,
        )

    def _publish(self) -> None:
        directory = self.file_registry.skill_directory_snapshot(self._directory_id)
        entries = []
        for entry in directory.entries:
            raw = self.file_registry.snapshot(entry.uri)
            entries.append(GatewaySkillSourceEntryDTO(
                name=entry.name,
                entry_identity=f"skill-entry:gateway:{self.gateway_id}:{entry.name}",
                source_id=f"gateway-skill-source:{self.gateway_id}:{entry.name}",
                display_uri=entry.uri, revision=raw.revision,
                byte_length=len(raw.content.encode("utf-8")), content=raw.content,
                available=raw.available,
                error_code=None if raw.available else "source-unavailable",
            ))
        if self.configured_sources.current is not None:
            entries.extend(self.configured_sources.entries())
        available = directory.available and all(entry.available for entry in entries)
        # revision 只组合 owner 已接受的原始 revision，不重新读取或 hash 全套正文。
        revision = gateway_skill_revision(self.gateway_id, available, entries)
        publication = _GatewaySkillPublication(revision, tuple(entries), available)
        if publication == self._publication:
            return
        self._validate_plugin_candidates(self._plugin_skills, publication.entries)
        self._publication = publication
        self._notify_publication()

    async def wait_for_publication(
        self, request: GatewaySkillPublicationRequest, *, workspace_id: str,
    ) -> GatewaySkillPublicationDTO:
        wake = self._publication_changed
        # 同一事件循环内读取唤醒句柄与位置；发布先更新快照，再唤醒旧位置。
        if wake is not None and request.after_cursor == f"{self._publication_generation}:{self._publication_sequence}":
            try:
                async with asyncio.timeout(request.wait_ms / 1000):
                    await wake.wait()
            except TimeoutError:
                pass  # 有界长轮询保活；没有变化时不要求消费者获取正文。
        if self._publication_changed is None:
            raise GatewaySkillPublicationsClosed("Gateway 已停止等待 Skill 发布")
        snapshot = self.snapshot(workspace_id=workspace_id)
        cursor = f"{self._publication_generation}:{self._publication_sequence}"
        changed = request.after_cursor != cursor
        previous = f"{self._publication_generation}:{self._publication_sequence - 1}"
        return GatewaySkillPublicationDTO(
            gateway_id=self.gateway_id, workspace_id=workspace_id, cursor=cursor,
            revision=snapshot.revision, available=snapshot.available, changed=changed,
            gap=changed and request.after_cursor != previous,
        )

    async def navigate(self, request: ResourceNavigationRequest, *, deadline: float | None = None,
                       workspace_id: str | None = None) -> ResourceNavigationResultDTO:
        parsed = parse_resource_uri(request.uri, local_gateway_id=self.gateway_id)
        if parsed.kind != "skills" or not parsed.tail_segments[0].startswith("plugin_"):
            return await self._navigation.navigate(request, local_gateway_id=self.gateway_id, deadline=deadline)
        root_name = parsed.tail_segments[0]
        selected = next(((key, skills) for key, skills in self._plugin_skills.items()
                         if key[2] in {None, workspace_id} and root_name in skills.roots), None)
        if selected is None:
            raise ResourceUriResolveError("unknown_resource", "插件 Skill 未开启或不属于本工作区")
        key, skills = selected
        entry = next(entry for entry in skills.entries
                     if parse_resource_uri(entry.display_uri).tail_segments[0] == root_name)
        assert entry.plugin is not None
        reference = entry.plugin.package_id, entry.plugin.package_version

        def resolve_root(target: ParsedResourceUri) -> Path | None:
            if target.scope != "gateway" or target.scope_id != self.gateway_id:
                raise ResourceUriResolveError("scope_mismatch", "插件 Skill 与原生 Gateway 不符")
            root = skills.roots.get(target.tail_segments[0])
            if root is None:
                raise ResourceUriResolveError("unknown_resource", "插件 Skill 文件根未登记")
            return root

        navigation = ResourceNavigation(gateway_skills_root=self._skills_root,
            gateway_id=self.gateway_id, skill_root_resolver=resolve_root)
        self._reads[reference] = self._reads.get(reference, 0) + 1
        try:
            # 取消也等待实际文件操作结清后释放引用，不能提前允许卸载包。
            result = await run_sync_shielded(navigation.navigate_sync, request,
                                            local_gateway_id=self.gateway_id, deadline=deadline)
            if self._plugin_skills.get(key) is not skills:
                raise ResourceUriResolveError("unknown_resource", "插件 Skill 读取期间绑定已撤销或替换")
            return result
        finally:
            self._reads[reference] -= 1
            if not self._reads[reference]:
                del self._reads[reference]

    async def start(self) -> None:
        subscription = self.file_registry.subscribe_observation(label="Gateway raw Skill publication")

        def unsubscribe() -> None:
            self.file_registry.unsubscribe_observation(subscription)

        self._scope.register(
            unsubscribe,
            label="gateway-skill-observation",
        )
        await self.file_registry.start()
        self.configured_sources.activate(await self.configured_sources.prepare(self._source_configs))
        self._publish()

        async def observe() -> None:
            while True:
                await subscription.next()
                self._publish()

        task = asyncio.create_task(observe(), name="gateway-raw-skill-publication")

        async def stop_publication() -> None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        self._scope.register(stop_publication, label="gateway-skill-publication")
        self._task = task

    def snapshot(self, *, workspace_id: str) -> GatewaySkillSourcesDTO:
        if self._publication is None:
            raise RuntimeError("Gateway Skill source owner 尚未就绪")
        if self._task is not None and self._task.done():
            self._task.result()
            raise RuntimeError("Gateway Skill source publication 意外退出")
        if self._task is not None:
            self.file_registry.check_running()
            self.configured_sources.entries()
        publication = self._publication
        if self._plugin_skills:
            accepted = self._audience_publications.get(workspace_id)
            if accepted is None:
                visible = tuple(skills for key, skills in self._plugin_skills.items()
                                if key[2] in {None, workspace_id} and skills.binding.enabled)
                entries = (*publication.entries, *(entry for skills in visible for entry in skills.entries))
                plugins = tuple(skills.plugin for skills in visible)
                accepted = _GatewaySkillPublication(
                    gateway_skill_revision(self.gateway_id, publication.available, entries, plugins),
                    entries, publication.available, plugins)
                self._audience_publications[workspace_id] = accepted
            publication = accepted
        return GatewaySkillSourcesDTO(
            gateway_id=self.gateway_id, workspace_id=workspace_id,
            revision=publication.revision, entries=publication.entries, plugins=publication.plugins,
            available=publication.available,
            error_code=None if publication.available else "source-unavailable",
        )

    async def close(self) -> None:
        self.stop_publication_waits()
        await self._scope.close()

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[GatewaySkillSourceOwner]:
        try:
            await self.start()
            yield self
        finally:
            await self.close()
