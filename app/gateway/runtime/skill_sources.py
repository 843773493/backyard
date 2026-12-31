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
    GatewayUserSkillPublicationDTO,
    GatewayUserSkillsDTO,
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
    user_skill_identity,
    validate_gateway_skill_snapshot,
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


class GatewaySkillPublicationsClosed(RuntimeError):
    """本代 Gateway 已停止等待 Skill 发布，快照仍由原 owner 提供。"""


class _PublicationCursor:
    """每个可见范围有自己的位置与唤醒句柄，等待者不持有正文。"""

    def __init__(self) -> None:
        self._generation = secrets.token_hex(16)
        self._sequence = 0
        self._wake: asyncio.Event | None = asyncio.Event()

    @property
    def cursor(self) -> str:
        return f"{self._generation}:{self._sequence}"

    def advance(self, *, rebind: bool = False) -> None:
        if rebind:
            self._generation = secrets.token_hex(16)
            self._sequence = 0
        self._sequence += 1
        if (wake := self._wake) is not None:
            self._wake = asyncio.Event()
            wake.set()

    def close(self) -> None:
        wake, self._wake = self._wake, None
        if wake is not None:
            wake.set()

    async def wait(self, query: GatewaySkillPublicationRequest) -> tuple[str, bool, bool]:
        if (wake := self._wake) is not None and query.after_cursor == self.cursor:
            try:
                async with asyncio.timeout(query.wait_ms / 1000):
                    await wake.wait()
            except TimeoutError:
                pass  # 有界长轮询保活，未变化不再获取正文。
        if self._wake is None:
            raise GatewaySkillPublicationsClosed("Gateway 已停止等待 Skill 发布")
        changed = query.after_cursor != self.cursor
        previous = f"{self._generation}:{self._sequence - 1}"
        return self.cursor, changed, changed and query.after_cursor != previous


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
        self._local_user: GatewayUserSkillsDTO | None = None
        self._remote_user: GatewayUserSkillsDTO | None = None
        self._notified_user_revision: str | None = None
        self._network: tuple[GatewaySkillSourceEntryDTO, ...] = ()
        self._user_gateway_id: str | None = gateway_id
        self._binding_generation: str | None = None
        self._user_publications = _PublicationCursor()
        self._user_observers: set[Callable[[GatewayUserSkillsDTO], None]] = set()
        self._binding_changes = _PublicationCursor()
        self._publications = _PublicationCursor()
        self._task: asyncio.Task[None] | None = None
        self._plugin_skills: dict[PluginSkillKey, _PluginSkills] = {}
        self._plugin_documents: dict[str, tuple[PluginSkillKey, GatewaySkillSourceEntryDTO]] = {}
        self._invalid_plugin_scopes: set[str | None] = set()
        self._audience_publications: dict[str, GatewaySkillSourcesDTO] = {}
        self._reads: dict[tuple[str, str], int] = {}

    def _plugin_candidate(self, binding: PluginBinding, packages: PluginPackageStore) -> _PluginSkills:
        installed = packages.get(binding.package_id, binding.package_version)
        declaration = next((plugin for plugin in installed.manifest.plugins if plugin.id == binding.plugin_id), None)
        if declaration is None or (declaration.instance_scope == "workspace") != (binding.workspace_id is not None):
            raise ValueError(f"插件声明缺失或范围不符: {binding.package_id}/{binding.plugin_id}")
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

    def _validate_plugin_candidates(self, candidates: dict[PluginSkillKey, _PluginSkills]) -> None:
        user = self._selected_user()
        names: dict[str, list[str | None]] = {
            entry.name: [None] for entry in (user.entries if user is not None else ())
        }
        for (_package_id, _plugin_id, workspace_id), skills in candidates.items():
            for entry in skills.entries:
                audiences = names.setdefault(entry.name, [])
                if any(owner is None or workspace_id is None or owner == workspace_id for owner in audiences):
                    raise ValueError(f"插件 Skill 同层名称冲突: {entry.name}")
                audiences.append(workspace_id)

    def prepare_plugin_bindings(self, bindings: list[PluginBinding], packages: PluginPackageStore,
                                *, workspace_id: str | None,
                                failures: dict[PluginSkillKey, Exception] | None = None) -> dict[PluginSkillKey, _PluginSkills]:
        """同一作用域整体准备，不在候选校验或进程状态变化时发布。"""
        candidates = {key: value for key, value in self._plugin_skills.items() if key[2] != workspace_id}
        for binding in bindings:
            if not binding.enabled:
                continue
            key = binding.package_id, binding.plugin_id, binding.workspace_id
            current = self._plugin_skills.get(key)
            try:
                candidates[key] = (current if current is not None and current.binding.same_execution(binding)
                                   else self._plugin_candidate(binding, packages))
            except (OSError, LookupError, ValueError, RuntimeError) as error:
                if failures is None:
                    raise
                # 冷恢复必须让其它服务继续启动。缺失制品不能生成可用的部分目录。
                failures[key] = error
        self._validate_plugin_candidates(candidates)
        return candidates

    def publish_plugin_bindings(self, bindings: list[PluginBinding], packages: PluginPackageStore,
                                *, workspace_id: str | None) -> dict[PluginSkillKey, Exception]:
        failures: dict[PluginSkillKey, Exception] = {}
        candidates = self.prepare_plugin_bindings(bindings, packages, workspace_id=workspace_id, failures=failures)
        if candidates != self._plugin_skills or bool(failures) != (workspace_id in self._invalid_plugin_scopes):
            self._plugin_documents = {
                parse_resource_uri(entry.display_uri).tail_segments[0]: (key, entry)
                for key, skills in candidates.items() for entry in skills.entries
            }
            self._plugin_skills = candidates
            if failures:
                self._invalid_plugin_scopes.add(workspace_id)
            else:
                self._invalid_plugin_scopes.discard(workspace_id)
            self._notify_publication()
        return failures

    def _notify_publication(self, *, rebind: bool = False) -> None:
        self._audience_publications.clear()
        if rebind:
            self._binding_changes.advance()
        self._publications.advance(rebind=rebind)

    def stop_publication_waits(self) -> None:
        self._publications.close()
        self._binding_changes.close()
        self._user_publications.close()

    def _selected_user(self) -> GatewayUserSkillsDTO | None:
        return self._local_user if self._user_gateway_id == self.gateway_id else self._remote_user

    def bind_user_skills(self, *, gateway_id: str | None, generation: str) -> None:
        """只在生效选择或授权变化时换代，停用或等待新来源时立即释放旧内容。"""
        if generation == self._binding_generation:
            if gateway_id != self._user_gateway_id:
                raise ValueError("同一代用户 Skill 绑定不能更换目标")
            return
        self._user_gateway_id, self._binding_generation = gateway_id, generation
        self._remote_user = None
        self._notified_user_revision = None
        self._notify_publication(rebind=True)

    def invalidate_user_skills(self, *, generation: str) -> None:
        """仅撤下仍属于本次观察的快照，避免旧连接报错影响新来源。"""
        if generation == self._binding_generation and self._remote_user is not None:
            self._remote_user = None
            self._notified_user_revision = None
            self._notify_publication(rebind=True)

    def subscribe_user_publication(self, callback: Callable[[GatewayUserSkillsDTO], None]) -> Callable[[], None]:
        self._user_observers.add(callback)
        return lambda: self._user_observers.discard(callback)

    def notify_user_publication(self, notice: GatewayUserSkillPublicationDTO, *, generation: str) -> None:
        """只唤醒事件消费者；正文仍由原快照请求取得并验证。"""
        if generation != self._binding_generation:
            return
        if notice.gateway_id != self._user_gateway_id or self._user_gateway_id == self.gateway_id:
            raise ValueError("用户 Skill 发布通知与绑定不符")
        if notice.gap or self._remote_user is None or notice.revision != self._remote_user.revision:
            self._notified_user_revision = notice.revision
            self._publications.advance(rebind=notice.gap)

    def accept_user_skills(self, snapshot: GatewayUserSkillsDTO, *, generation: str) -> bool:
        """只接收当前绑定的远端自有文件；本机和停用状态都不允许外部写入。"""
        if generation != self._binding_generation:
            return False
        if self._user_gateway_id in {None, self.gateway_id} or snapshot.gateway_id != self._user_gateway_id:
            raise ValueError("用户 Skill 快照来源与绑定不符")
        validate_gateway_skill_snapshot(snapshot)
        if self._remote_user != snapshot:
            # 新绑定首次就绪也通知 manual 与 poll，后续内容更新不走控制通知。
            first = self._remote_user is None
            self._remote_user = snapshot
            if not first and self._notified_user_revision == snapshot.revision:
                self._audience_publications.clear()
            else:
                self._notify_publication(rebind=first)
        self._notified_user_revision = None
        return True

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

    def publish_user_files(self) -> None:
        """管理入口确认文件写入后仅发布自有目录，不刷新网络来源。"""
        self.file_registry.check_running()
        self.file_registry.reconcile()
        self._publish()

    async def refresh(self) -> GatewaySkillRefreshDTO:
        self.file_registry.check_running()
        self.file_registry.reconcile()
        await self.configured_sources.refresh()
        self._publish()
        local = self.user_snapshot()
        entries = (*local.entries, *self._network)
        available = local.available and all(entry.available for entry in self._network)
        return GatewaySkillRefreshDTO(
            gateway_id=self.gateway_id, revision=gateway_skill_revision(self.gateway_id, available, entries),
            available=available,
        )

    def _publish(self) -> None:
        directory = self.file_registry.skill_directory_snapshot(self._directory_id)
        entries = []
        for entry in directory.entries:
            raw = self.file_registry.snapshot(entry.uri)
            source_id, entry_identity, uri = user_skill_identity(self.gateway_id, entry.name)
            entries.append(GatewaySkillSourceEntryDTO(
                name=entry.name, entry_identity=entry_identity, source_id=source_id,
                display_uri=uri, revision=raw.revision,
                byte_length=len(raw.content.encode("utf-8")), content=raw.content,
                available=raw.available,
                error_code=None if raw.available else "source-unavailable",
            ))
        available = directory.available and all(entry.available for entry in entries)
        local = GatewayUserSkillsDTO(
            gateway_id=self.gateway_id, revision=gateway_skill_revision(self.gateway_id, available, entries),
            entries=tuple(entries), available=available, error_code=None if available else "source-unavailable",
        )
        local_changed = local != self._local_user
        if local_changed:
            self._local_user = local
            self._user_publications.advance()
        network = self.configured_sources.entries() if self.configured_sources.current is not None else ()
        if network != self._network or (local_changed and self._user_gateway_id == self.gateway_id):
            self._network = network
            self._notify_publication()
        if local_changed:
            for callback in tuple(self._user_observers):
                callback(local)

    async def wait_for_user_publication(self, request: GatewaySkillPublicationRequest) -> GatewayUserSkillPublicationDTO:
        if request.binding_only:
            raise ValueError("自有用户 Skill 不对外发布本机消费配置")
        cursor, changed, gap = await self._user_publications.wait(request)
        snapshot = self.user_snapshot()
        return GatewayUserSkillPublicationDTO(
            gateway_id=self.gateway_id, cursor=cursor, revision=snapshot.revision,
            available=snapshot.available, changed=changed, gap=gap,
        )

    async def wait_for_publication(
        self, request: GatewaySkillPublicationRequest, *, workspace_id: str,
    ) -> GatewaySkillPublicationDTO:
        if request.binding_only and self._binding_generation is None:
            raise ValueError("用户 Skill 绑定观察尚未装配")
        publications = self._binding_changes if request.binding_only else self._publications
        cursor, changed, gap = await publications.wait(request)
        snapshot = self.snapshot(workspace_id=workspace_id)
        return GatewaySkillPublicationDTO(
            gateway_id=self.gateway_id, workspace_id=workspace_id, cursor=cursor,
            revision=snapshot.revision, available=snapshot.available, changed=changed, gap=gap,
        )

    async def navigate(self, request: ResourceNavigationRequest, *, deadline: float | None = None,
                       workspace_id: str | None = None) -> ResourceNavigationResultDTO:
        parsed = parse_resource_uri(request.uri, local_gateway_id=self.gateway_id)
        if parsed.kind != "skills" or not parsed.tail_segments[0].startswith("plugin_"):
            return await self._navigation.navigate(request, local_gateway_id=self.gateway_id, deadline=deadline)
        root_name = parsed.tail_segments[0]
        selected = self._plugin_documents.get(root_name)
        if selected is None or selected[0][2] not in {None, workspace_id}:
            raise ResourceUriResolveError("unknown_resource", "插件 Skill 未开启或不属于本工作区")
        key, entry = selected
        skills = self._plugin_skills[key]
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
            gateway_id=self.gateway_id, skill_root_resolver=resolve_root, plugin_revision=entry.plugin.binding_revision)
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

    def user_snapshot(self) -> GatewayUserSkillsDTO:
        """返回本机文件的已接受快照；无工作区依赖，不跟随本机的用户数据选择。"""
        if self._local_user is None:
            raise RuntimeError("Gateway Skill source owner 尚未就绪")
        if self._task is not None:
            if self._task.done():
                self._task.result()
                raise RuntimeError("Gateway Skill source publication 意外退出")
            self.file_registry.check_running()
        return self._local_user

    def snapshot(self, *, workspace_id: str) -> GatewaySkillSourcesDTO:
        self.user_snapshot()
        accepted = self._audience_publications.get(workspace_id)
        if accepted is not None:
            return accepted
        user = self._selected_user()
        available = self._user_gateway_id is None or (user is not None and user.available)
        available = available and all(entry.available for entry in self._network)
        available = available and not self._invalid_plugin_scopes.intersection((None, workspace_id))
        # 独立进程的就绪顺序不属于 Skill 版本，接管时沿稳定绑定身份排列。
        visible = tuple(skills for key, skills in sorted(self._plugin_skills.items(),
                        key=lambda item: (item[0][0], item[0][1], item[0][2] or ""))
                        if key[2] in {None, workspace_id} and skills.binding.enabled)
        entries = (*(user.entries if user is not None else ()), *self._network,
                   *(entry for skills in visible for entry in skills.entries))
        plugins = tuple(skills.plugin for skills in visible)
        binding = self._binding_changes.cursor if self._binding_generation is not None else None
        accepted = GatewaySkillSourcesDTO(
            gateway_id=self.gateway_id, workspace_id=workspace_id, user_gateway_id=self._user_gateway_id,
            user_binding_cursor=binding,
            revision=gateway_skill_revision(self.gateway_id, available, entries, plugins),
            entries=entries, plugins=plugins, available=available,
            error_code=None if available else "source-unavailable",
        )
        self._audience_publications[workspace_id] = accepted
        return accepted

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
